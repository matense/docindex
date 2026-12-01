"""Tests for synced drives: local folder mirroring, read-only, on-demand sync."""

import io
import os
import shutil

import pytest

from app.extensions import db
from app.models import Drive, Folder, StoredFile, User, utcnow
from app.services import agent_service, file_service, search_service, sync_service


@pytest.fixture(autouse=True)
def _sync_tests_run_as_admin(app, user):
    """sync-create is admin-only: run this module's sync tests as an admin.

    (Follows the tests/test_modules.py `_make_admin` convention; scoped to
    this module so no other test file is affected.)
    """
    with app.app_context():
        db.session.get(User, user).is_admin = True
        db.session.commit()


@pytest.fixture()
def local_folder(tmp_path):
    """A real folder on disk with a small file tree."""
    (tmp_path / "hello.txt").write_text("hello world uniqueword", encoding="utf-8")
    (tmp_path / "notes.md").write_text("# Notes\nsome markdown", encoding="utf-8")
    sub = tmp_path / "docs"
    sub.mkdir()
    (sub / "inner.txt").write_text("inner file content", encoding="utf-8")
    (tmp_path / "ignored.exe").write_bytes(b"MZ")  # not an allowed extension
    return str(tmp_path)


def _sync_create(client, path):
    return client.post("/drives/sync-create", data={"path": path},
                       follow_redirects=True)


def _synced_drive(app):
    with app.app_context():
        drive = Drive.query.filter(Drive.source_path.isnot(None)).one()
        return drive.id


def test_create_synced_drive_mirrors_folder(auth_client, app, local_folder):
    resp = _sync_create(auth_client, local_folder)
    assert resp.status_code == 200

    with app.app_context():
        drive = Drive.query.filter(Drive.source_path.isnot(None)).one()
        assert drive.is_synced
        assert drive.last_synced_at is not None

        files = StoredFile.query.filter_by(drive_id=drive.id).all()
        names = {f.name for f in files}
        assert names == {"hello.txt", "notes.md", "inner.txt"}  # exe skipped
        assert all(f.is_synced for f in files)
        assert all(os.path.exists(f.source_path) for f in files)

        folder = Folder.query.filter_by(drive_id=drive.id, name="docs").one()
        inner = StoredFile.query.filter_by(name="inner.txt").one()
        assert inner.folder_id == folder.id

        # indexing ran synchronously (TestConfig INDEX_ASYNC=False)
        hello = StoredFile.query.filter_by(name="hello.txt").one()
        assert hello.index.status == "ok"
        assert "uniqueword" in hello.index.extracted_text


def test_synced_drive_is_read_only(auth_client, app, local_folder):
    _sync_create(auth_client, local_folder)
    with app.app_context():
        hello = StoredFile.query.filter_by(name="hello.txt").one()
        fid = hello.id
        real_path = hello.source_path

    # write routes are blocked
    assert auth_client.post(f"/file/{fid}/delete").status_code == 400
    assert auth_client.post(f"/file/{fid}/rename",
                            data={"name": "x.txt"}).status_code == 400
    assert auth_client.post(f"/file/{fid}/move").status_code == 400
    assert auth_client.get(f"/file/{fid}/edit").status_code == 400
    assert auth_client.post(f"/file/{fid}/purge").status_code == 400
    resp = auth_client.post("/selection/delete", data={"file_ids": str(fid)})
    assert resp.get_json()["deleted"] == 0

    # upload into the synced drive is refused (it is the current drive now)
    resp = auth_client.post("/upload", data={
        "files": (io.BytesIO(b"nope"), "nope.txt"),
    }, content_type="multipart/form-data", follow_redirects=True)
    assert b"read-only" in resp.data

    # read routes work and serve the real file
    assert auth_client.get(f"/file/{fid}/view").status_code == 200
    resp = auth_client.get(f"/file/{fid}/download")
    assert resp.status_code == 200
    assert resp.data == b"hello world uniqueword"

    # the real file was never touched
    assert os.path.exists(real_path)
    with app.app_context():
        assert db.session.get(StoredFile, fid) is not None


def test_service_guards_raise_on_synced_files(auth_client, app, local_folder):
    _sync_create(auth_client, local_folder)
    with app.app_context():
        stored = StoredFile.query.filter_by(name="hello.txt").one()
        with pytest.raises(ValueError):
            file_service.delete_file(stored)
        with pytest.raises(ValueError):
            file_service.purge_file(stored)
        with pytest.raises(ValueError):
            file_service.update_file_content(stored, "x")


def _shared_create(client, path):
    return client.post("/drives/sync-create",
                       data={"path": path, "sync_mode": "shared"},
                       follow_redirects=True)


def _shared_drive(app):
    with app.app_context():
        drive = Drive.query.filter(Drive.source_path.isnot(None)).one()
        assert drive.is_shared and not drive.is_readonly
        return drive.id


def test_shared_drive_create_and_upload_writes_through(auth_client, app,
                                                       local_folder):
    resp = _shared_create(auth_client, local_folder)
    assert resp.status_code == 200
    drive_id = _shared_drive(app)
    _upload_shared(auth_client, "fresh.txt", b"written through")
    with app.app_context():
        stored = StoredFile.query.filter_by(name="fresh.txt").one()
        assert stored.drive_id == drive_id
        assert stored.source_path and os.path.exists(stored.source_path)
        assert stored.source_path.startswith(local_folder)
        assert open(stored.source_path, "rb").read() == b"written through"
        # last-seen shadow recorded
        assert os.path.exists(file_service.shadow_path(stored))


def _upload_shared(client, name, content, folder_id=""):
    return client.post("/upload", data={
        "folder_id": folder_id,
        "files": (io.BytesIO(content), name),
    }, content_type="multipart/form-data", follow_redirects=True)


def test_shared_remote_change_keeps_initial_version(auth_client, app,
                                                    local_folder):
    _shared_create(auth_client, local_folder)
    drive_id = _shared_drive(app)
    with app.app_context():
        hello = StoredFile.query.filter_by(name="hello.txt").one()
        assert hello.versions == []

    # two external edits, one sync: collapsed into a single version
    # (initial state the user saw + current).
    with open(os.path.join(local_folder, "hello.txt"), "w",
              encoding="utf-8") as fh:
        fh.write("intermediate nobody saw")
    with open(os.path.join(local_folder, "hello.txt"), "w",
              encoding="utf-8") as fh:
        fh.write("final remote content")
    with app.app_context():
        drive = db.session.get(Drive, drive_id)
        stats = sync_service.sync_drive(drive)
    assert stats["updated"] == 1 and stats["versions"] == 1
    with app.app_context():
        from app.services.file_service import version_path
        hello = StoredFile.query.filter_by(name="hello.txt").one()
        assert len(hello.versions) == 1
        assert hello.versions[0].source == "sync"
        with open(version_path(hello.versions[0]), "rb") as fh:
            assert fh.read() == b"hello world uniqueword"
        assert file_service.read_text_content(hello) == "final remote content"

    # another remote change: one more version (each sync keeps one step)
    with open(os.path.join(local_folder, "hello.txt"), "w",
              encoding="utf-8") as fh:
        fh.write("second wave")
    with app.app_context():
        drive = db.session.get(Drive, drive_id)
        sync_service.sync_drive(drive)
    with app.app_context():
        hello = StoredFile.query.filter_by(name="hello.txt").one()
        assert len(hello.versions) == 2


def test_shared_trash_and_purge_never_resurrect(auth_client, app,
                                                local_folder):
    _shared_create(auth_client, local_folder)
    _shared_drive(app)
    with app.app_context():
        fid = StoredFile.query.filter_by(name="hello.txt").one().id
        real = StoredFile.query.filter_by(name="hello.txt").one().source_path

    auth_client.post(f"/file/{fid}/delete", follow_redirects=True)
    with app.app_context():
        drive = Drive.query.filter(Drive.source_path.isnot(None)).one()
        sync_service.sync_drive(drive)
    with app.app_context():
        # still trashed (not re-added), real file untouched
        assert db.session.get(StoredFile, fid).deleted_at is not None
        assert os.path.exists(real)

    auth_client.post(f"/file/{fid}/purge", follow_redirects=True)
    with app.app_context():
        drive = Drive.query.filter(Drive.source_path.isnot(None)).one()
        stats = sync_service.sync_drive(drive)
        assert db.session.get(StoredFile, fid) is None
        assert stats["added"] == 0  # ignore list blocks resurrection
        assert os.path.exists(real)  # real blob never deleted


def test_shared_move_in_and_out_relocates_bytes(auth_client, app,
                                                local_folder):
    auth_client.get("/")  # bootstrap the Personal drive
    _shared_create(auth_client, local_folder)
    drive_id = _shared_drive(app)
    with app.app_context():
        personal = Drive.query.filter_by(name="Personal").one().id
    _upload_shared(auth_client, "traveler.txt", b"travel data")
    with app.app_context():
        fid = StoredFile.query.filter_by(name="traveler.txt").one().id

    # out of the shared drive: blob back in uploads, no source path
    resp = auth_client.post("/selection/move", data={
        "file_ids": str(fid), "folder_ids": "",
        "dest": "", "dest_drive_id": str(personal)})
    assert resp.get_json()["moved"] == 1
    with app.app_context():
        stored = db.session.get(StoredFile, fid)
        assert stored.drive_id == personal
        assert stored.source_path is None
        assert os.path.exists(file_service.file_path(stored))

    # back in: bytes land in the real tree
    resp = auth_client.post("/selection/move", data={
        "file_ids": str(fid), "folder_ids": "",
        "dest": "", "dest_drive_id": str(drive_id)})
    assert resp.get_json()["moved"] == 1
    with app.app_context():
        stored = db.session.get(StoredFile, fid)
        assert stored.source_path.startswith(local_folder)
        assert open(stored.source_path, "rb").read() == b"travel data"


def test_mirror_sync_still_keeps_no_versions(auth_client, app, local_folder):
    _sync_create(auth_client, local_folder)
    with open(os.path.join(local_folder, "hello.txt"), "w",
              encoding="utf-8") as fh:
        fh.write("mirror change")
    with app.app_context():
        drive = Drive.query.filter(Drive.source_path.isnot(None)).one()
        stats = sync_service.sync_drive(drive)
    assert stats["updated"] == 1
    with app.app_context():
        hello = StoredFile.query.filter_by(name="hello.txt").one()
        assert hello.versions == []
        assert stats.get("versions", 0) == 0


def test_full_history_sticky_and_embedded(auth_client, app, local_folder):
    from modules.notebooks import doc as nb_doc
    _shared_create(auth_client, local_folder)
    drive_id = _shared_drive(app)
    with app.app_context():
        user = User.query.first()
        drive = db.session.get(Drive, drive_id)
        stored = nb_doc.create_notebook(user, drive, "Hist")
        fid = stored.id
        doc = nb_doc.load(stored)
        doc["full_history"] = True
        nb_doc.save_document(stored, doc, force_checkpoint=True)
    with app.app_context():
        stored = db.session.get(StoredFile, fid)
        assert nb_doc.load(stored)["full_history"] is True
        assert len(stored.versions) == 1
        # second checkpoint embeds the pre-save state (no nesting)
        doc = nb_doc.load(stored)
        doc["cells"].append(nb_doc.new_cell("markdown", "second"))
        nb_doc.save_document(stored, doc, force_checkpoint=True)
        doc = nb_doc.load(stored)
        assert len(doc["synced_history"]) == 2
        for entry in doc["synced_history"]:
            assert "synced_history" not in entry["doc"]
        # sticky: saving without the flag keeps it on
        doc = nb_doc.load(stored)
        del doc["full_history"]
        nb_doc.save_document(stored, doc)
        assert nb_doc.load(stored).get("full_history") is True


def test_shared_corrupt_notebook_quarantined(auth_client, app, local_folder):
    from modules.notebooks import doc as nb_doc
    _shared_create(auth_client, local_folder)
    drive_id = _shared_drive(app)
    with app.app_context():
        user = User.query.first()
        drive = db.session.get(Drive, drive_id)
        stored = nb_doc.create_notebook(user, drive, "Fragile")
        fid, real = stored.id, stored.source_path
    with open(real, "w", encoding="utf-8") as fh:
        fh.write("{not valid json")
    with app.app_context():
        drive = db.session.get(Drive, drive_id)
        stats = sync_service.sync_drive(drive)
    assert stats["skipped"] >= 1
    with app.app_context():
        stored = db.session.get(StoredFile, fid)
        assert stored is not None  # row kept, nothing adopted
        assert stored.versions == []  # nothing snapshotted
        import hashlib as _hl
        with open(real, "rb") as fh:
            assert stored.checksum != _hl.sha256(fh.read()).hexdigest()


def test_shared_full_history_import(auth_client, app, local_folder):
    import json as _json

    from modules.notebooks import doc as nb_doc
    _shared_create(auth_client, local_folder)
    drive_id = _shared_drive(app)
    with app.app_context():
        user = User.query.first()
        drive = db.session.get(Drive, drive_id)
        stored = nb_doc.create_notebook(user, drive, "HistImport")
        fid, real = stored.id, stored.source_path
        doc = nb_doc.load(stored)
        doc["full_history"] = True
        nb_doc.save_document(stored, doc, force_checkpoint=True)
    # external change carrying an embedded older revision with a marker
    with open(real, encoding="utf-8") as fh:
        remote = _json.load(fh)
    marker = nb_doc.new_cell("markdown", "embedded-marker-xyz")
    remote["cells"].append(marker)
    remote["synced_history"] = [{
        "version": 1, "created_at": "2026-10-21T00:00:00",
        "source": "edit", "note": "", "checksum": "x",
        "doc": {"version": 1, "title": "Old",
                "cells": [nb_doc.new_cell("markdown",
                                           "embedded-marker-xyz")]},
    }]
    with open(real, "w", encoding="utf-8") as fh:
        fh.write(_json.dumps(remote))
    with app.app_context():
        drive = db.session.get(Drive, drive_id)
        stats = sync_service.sync_drive(drive)
    assert stats["versions"] >= 2  # shadow state + embedded entry
    with app.app_context():
        from app.services.file_service import version_path
        stored = db.session.get(StoredFile, fid)
        texts = []
        for v in stored.versions:
            with open(version_path(v), "rb") as fh:
                texts.append(fh.read().decode("utf-8"))
        assert any("embedded-marker-xyz" in t for t in texts)


def test_sync_skips_locked_file(auth_client, app, local_folder):
    from app.services import file_service as _fs
    _shared_create(auth_client, local_folder)
    drive_id = _shared_drive(app)
    with open(os.path.join(local_folder, "hello.txt"), "w",
              encoding="utf-8") as fh:
        fh.write("locked change")
    with app.app_context():
        drive = db.session.get(Drive, drive_id)
        stored = StoredFile.query.filter_by(name="hello.txt").one()
        with _fs.file_lock(stored.id, timeout=5):
            stats = sync_service.sync_drive(drive)
        assert stats["skipped"] >= 1
        # released: the next sync adopts it
        stats = sync_service.sync_drive(drive)
        assert stats["updated"] == 1


def test_resync_picks_up_changes(auth_client, app, local_folder):
    _sync_create(auth_client, local_folder)
    drive_id = _synced_drive(app)

    # add + modify + remove on disk
    with open(os.path.join(local_folder, "new.txt"), "w", encoding="utf-8") as fh:
        fh.write("brand new file")
    with open(os.path.join(local_folder, "hello.txt"), "w", encoding="utf-8") as fh:
        fh.write("changed content completely")
    os.remove(os.path.join(local_folder, "docs", "inner.txt"))

    with app.app_context():
        drive = db.session.get(Drive, drive_id)
        stats = sync_service.sync_drive(drive)

    assert stats["added"] == 1
    assert stats["updated"] == 1
    assert stats["removed"] == 1

    with app.app_context():
        names = {f.name for f in StoredFile.query.filter_by(drive_id=drive_id)}
        assert names == {"hello.txt", "notes.md", "new.txt"}
        hello = StoredFile.query.filter_by(name="hello.txt").one()
        assert "changed content" in hello.index.extracted_text
        # no version history is kept for synced files
        assert hello.versions == []


def test_resync_route_and_missing_folder(auth_client, app, local_folder):
    _sync_create(auth_client, local_folder)
    drive_id = _synced_drive(app)
    resp = auth_client.post(f"/drives/{drive_id}/sync", follow_redirects=True)
    assert b"Sync complete" in resp.data

    # folder deleted on disk -> friendly error, drive keeps its state
    import shutil
    shutil.rmtree(local_folder)
    resp = auth_client.post(f"/drives/{drive_id}/sync", follow_redirects=True)
    assert b"no longer exists" in resp.data
    with app.app_context():
        assert StoredFile.query.filter_by(drive_id=drive_id).count() == 3


def test_synced_files_visible_to_search_and_agent(auth_client, app, local_folder):
    _sync_create(auth_client, local_folder)
    with app.app_context():
        user = User.query.filter_by(username="alice").one()
        results = search_service.search_files("uniqueword", user)
        assert [r["file"].name for r in results] == ["hello.txt"]

        listed = agent_service._tool_list_files(user)
        hello = next(f for f in listed["files"] if f["name"] == "hello.txt")
        assert hello["read_only"] is True

        fid = StoredFile.query.filter_by(name="hello.txt").one().id
        read = agent_service._tool_read_file(user, fid)
        assert "uniqueword" in read["content"]


def test_invalid_and_duplicate_paths(auth_client, app, local_folder):
    resp = _sync_create(auth_client, os.path.join(local_folder, "does-not-exist"))
    assert b"does not exist" in resp.data

    _sync_create(auth_client, local_folder)
    resp = _sync_create(auth_client, local_folder)
    assert b"already synced" in resp.data
    with app.app_context():
        assert Drive.query.filter(Drive.source_path.isnot(None)).count() == 1


# --- Background job tracking (SYNC_ASYNC=False in tests => runs inline) ---

def test_sync_records_stats_and_status(auth_client, app, local_folder):
    _sync_create(auth_client, local_folder)
    drive_id = _synced_drive(app)

    with app.app_context():
        drive = db.session.get(Drive, drive_id)
        import json
        stats = json.loads(drive.last_sync_stats)
        assert stats["added"] == 3
        assert stats["skipped"] == 1  # the .exe

    status = sync_service.get_status(drive_id)
    assert status["state"] == "done"
    assert status["percent"] == 100

    resp = auth_client.get(f"/drives/{drive_id}/sync/status")
    body = resp.get_json()
    assert body["state"] == "done"
    assert body["stats"]["added"] == 3


def test_pause_and_resume_job(auth_client, app, local_folder):
    _sync_create(auth_client, local_folder)
    drive_id = _synced_drive(app)

    # finished jobs cannot be paused
    assert sync_service.pause_sync(drive_id) is False

    # simulate a running job and drive the state machine
    job = sync_service._SyncJob(drive_id, "test")
    with sync_service._jobs_lock:
        sync_service._jobs[drive_id] = job
    try:
        assert sync_service.pause_sync(drive_id) is True
        assert job.state == "paused"
        with app.app_context():
            assert sync_service.get_active_job(1)["state"] == "paused"

        assert sync_service.resume_sync(drive_id) is True
        assert job.state == "running"
    finally:
        with sync_service._jobs_lock:
            sync_service._jobs.pop(drive_id, None)


def test_active_sync_endpoint(auth_client, app, local_folder):
    resp = auth_client.get("/sync/active")
    assert resp.get_json() == {"active": False, "job": None}

    _sync_create(auth_client, local_folder)
    drive_id = _synced_drive(app)
    job = sync_service._SyncJob(drive_id, "test")
    with sync_service._jobs_lock:
        sync_service._jobs[drive_id] = job
    try:
        resp = auth_client.get("/sync/active")
        body = resp.get_json()
        assert body["active"] is True
        assert body["job"]["drive_id"] == drive_id
    finally:
        with sync_service._jobs_lock:
            sync_service._jobs.pop(drive_id, None)


def test_second_sync_while_running_returns_same_job(auth_client, app, local_folder):
    _sync_create(auth_client, local_folder)
    drive_id = _synced_drive(app)
    with app.app_context():
        drive = db.session.get(Drive, drive_id)
        job = sync_service._SyncJob(drive_id, "test")
        with sync_service._jobs_lock:
            sync_service._jobs[drive_id] = job
        try:
            again = sync_service.start_sync(drive)
            assert again is job  # no duplicate run
        finally:
            with sync_service._jobs_lock:
                sync_service._jobs.pop(drive_id, None)


# --- Stop sync and remove synced drive ---

def test_cancel_sync_job(auth_client, app, local_folder):
    _sync_create(auth_client, local_folder)
    drive_id = _synced_drive(app)

    job = sync_service._SyncJob(drive_id, "test")
    with sync_service._jobs_lock:
        sync_service._jobs[drive_id] = job
    try:
        assert sync_service.cancel_sync(drive_id) is True
        with pytest.raises(sync_service._SyncCancelled):
            job.checkpoint()

        resp = auth_client.post(f"/drives/{drive_id}/sync/stop")
        assert resp.get_json() == {"ok": True}
    finally:
        with sync_service._jobs_lock:
            sync_service._jobs.pop(drive_id, None)


def test_remove_synced_drive_clears_db_but_not_disk(auth_client, app, local_folder):
    _sync_create(auth_client, local_folder)
    drive_id = _synced_drive(app)
    real_file = os.path.join(local_folder, "hello.txt")

    with app.app_context():
        assert StoredFile.query.filter_by(drive_id=drive_id).count() == 3
        assert Folder.query.filter_by(drive_id=drive_id).count() == 1

    resp = auth_client.post(f"/drives/{drive_id}/remove", follow_redirects=True)
    assert b"removed" in resp.data

    with app.app_context():
        from app.models import FileIndex
        # the redirect recreates the default drive (and may reuse the id);
        # what matters is the synced drive and all its rows are gone
        assert Drive.query.filter(Drive.source_path.isnot(None)).count() == 0
        assert StoredFile.query.filter_by(drive_id=drive_id).count() == 0
        assert Folder.query.filter_by(drive_id=drive_id).count() == 0
        assert FileIndex.query.count() == 0
    # the real folder is untouched
    assert os.path.exists(real_file)
    assert os.path.isdir(os.path.join(local_folder, "docs"))


def test_remove_synced_drive_with_many_files(auth_client, app, local_folder):
    """Regression: SQLite caps bound variables per statement, so removing a
    drive with more files than that limit must delete in batches."""
    _sync_create(auth_client, local_folder)
    drive_id = _synced_drive(app)

    from app.models import IndexJob
    with app.app_context():
        drive = db.session.get(Drive, drive_id)
        user_id = drive.user_id
        db.session.bulk_insert_mappings(StoredFile, [
            {"name": f"bulk{i}.txt", "stored_name": f"bulk-{drive_id}-{i}.txt",
             "extension": "txt", "size": 1, "user_id": user_id,
             "drive_id": drive_id,
             "source_path": os.path.join(local_folder, f"bulk{i}.txt")}
            for i in range(1200)  # above SQLite's variable limit
        ])
        db.session.commit()
        ids = [f.id for f in StoredFile.query.filter_by(drive_id=drive_id).all()]
        db.session.add_all([IndexJob(file_id=fid, status="pending")
                            for fid in ids[:600]])
        db.session.commit()

    resp = auth_client.post(f"/drives/{drive_id}/remove", follow_redirects=True)
    assert resp.status_code == 200

    with app.app_context():
        assert StoredFile.query.filter_by(drive_id=drive_id).count() == 0
        assert IndexJob.query.filter(IndexJob.file_id.in_(ids)).count() == 0
        if search_service.fts_available():
            remaining = db.session.execute(db.text(
                "SELECT count(*) FROM file_fts WHERE rowid IN "
                "(" + ", ".join(str(i) for i in ids) + ")")).scalar()
            assert remaining == 0


def test_remove_stops_running_sync(auth_client, app, local_folder):
    _sync_create(auth_client, local_folder)
    drive_id = _synced_drive(app)

    job = sync_service._SyncJob(drive_id, "test")
    with sync_service._jobs_lock:
        sync_service._jobs[drive_id] = job
    with app.app_context():
        drive = db.session.get(Drive, drive_id)
        sync_service.remove_synced_drive(drive)
    assert job._cancelled is True
    assert sync_service.get_status(drive_id) is None
    with app.app_context():
        assert db.session.get(Drive, drive_id) is None


def test_remove_rejects_normal_drives(auth_client, app):
    # visiting the drive creates the default "Personal" drive
    auth_client.get("/")
    with app.app_context():
        personal = Drive.query.filter_by(source_path=None).one()
    assert auth_client.post(f"/drives/{personal.id}/remove").status_code == 404


# --- Sync options: AI captions toggle and indexing workers ---

def test_sync_create_accepts_options(auth_client, app, local_folder):
    auth_client.post("/drives/sync-create", data={
        "path": local_folder, "index_workers": "4",
    }, follow_redirects=True)  # captions checkbox left off
    with app.app_context():
        drive = Drive.query.filter(Drive.source_path.isnot(None)).one()
        assert drive.captions_enabled is False
        assert drive.index_workers == 4


def test_sync_settings_route_updates_options(auth_client, app, local_folder):
    _sync_create(auth_client, local_folder)
    drive_id = _synced_drive(app)

    resp = auth_client.post(f"/drives/{drive_id}/sync-settings",
                            data={"index_workers": "8"})
    assert resp.status_code in (200, 302)
    with app.app_context():
        drive = db.session.get(Drive, drive_id)
        assert drive.captions_enabled is False   # checkbox unchecked = off
        assert drive.index_workers == 8

    auth_client.post(f"/drives/{drive_id}/sync-settings",
                     data={"captions_enabled": "on", "index_workers": "99"})
    with app.app_context():
        drive = db.session.get(Drive, drive_id)
        assert drive.captions_enabled is True
        assert drive.index_workers == 8  # clamped


def test_captions_toggle_disables_ai_captioning(auth_client, app, local_folder):
    from unittest.mock import patch

    from PIL import Image

    img_path = os.path.join(local_folder, "pic.png")
    Image.new("RGB", (10, 10), "red").save(img_path)

    auth_client.post("/drives/sync-create", data={
        "path": local_folder, "index_workers": "1",
    }, follow_redirects=True)  # captions off

    with app.app_context():
        with patch("app.services.ai_service.caption_image") as caption_mock, \
             patch("app.services.ai_service.config_for") as cfg_mock:
            cfg_mock.return_value = {"enabled": True, "base_url": "http://x",
                                     "api_key": "", "model": "m", "vision_model": "m"}
            from app.services import indexing_service
            pic = StoredFile.query.filter_by(name="pic.png").one()
            indexing_service.index_file(pic.id)
        caption_mock.assert_not_called()
        db.session.refresh(pic)
        assert pic.index.status == "ok"


# --- S2 (argon P0): admin-only sync-create + blocked-path hardening ---

def _non_admin_client(client, app):
    """Log in a second, non-admin user on a fresh client."""
    with app.app_context():
        u = User(username="bob", email="bob@example.com")
        u.set_password("password123")
        db.session.add(u)
        db.session.commit()
    client.post("/login", data={"username": "bob", "password": "password123"})
    return client


def test_sync_create_rejects_non_admin(client, app, local_folder):
    bob = _non_admin_client(client, app)
    resp = bob.post("/drives/sync-create", data={"path": local_folder})
    assert resp.status_code == 403
    with app.app_context():
        assert Drive.query.filter(
            Drive.source_path.isnot(None)).count() == 0


def test_basedir_and_parents_blocked_even_with_roots(monkeypatch):
    basedir = os.path.realpath(os.path.abspath(
        os.path.join(os.path.dirname(sync_service.__file__), "..", "..")))
    # Even if the admin allowlist names the basedir, it stays blocked.
    monkeypatch.setenv("SYNC_ALLOWED_ROOTS", basedir)
    abs_path, error = sync_service.validate_path(basedir)
    assert abs_path is None
    assert error is not None
    parent = os.path.dirname(basedir)
    abs_path, error = sync_service.validate_path(parent)
    assert abs_path is None
    assert error is not None


def test_sync_walk_skips_blocked_dirs(auth_client, app, local_folder,
                                      monkeypatch):
    _sync_create(auth_client, local_folder)
    with app.app_context():
        drive_id = Drive.query.filter(
            Drive.source_path.isnot(None)).one().id
    nested = os.path.join(local_folder, "evil")
    os.makedirs(nested, exist_ok=True)
    with open(os.path.join(nested, "evil.txt"), "w",
              encoding="utf-8") as fh:
        fh.write("evil content")
    real_blocked = sync_service._blocked_dirs
    monkeypatch.setattr(sync_service, "_blocked_dirs",
                        lambda: set(real_blocked())
                        | {os.path.realpath(nested)})
    with app.app_context():
        drive = db.session.get(Drive, drive_id)
        sync_service.sync_drive(drive)
    with app.app_context():
        assert StoredFile.query.filter_by(name="evil.txt").count() == 0


def test_sync_now_refuses_non_admin_on_legacy_root_drive(auth_client, app,
                                                         user, monkeypatch):
    """A legacy drive rooted at `/` (creatable before S2) must not sync for
    a non-admin: sync_now is admin-only, so no walk is ever started.
    start_sync is stubbed so this test never touches the real filesystem
    (it also proves the refusal happens before any sync attempt)."""
    from types import SimpleNamespace

    calls = []

    def fake_start_sync(drive, app=None):
        calls.append(drive.id)
        return SimpleNamespace(state="done", stats={"added": 0, "updated": 0,
                                                    "removed": 0,
                                                    "skipped": 0})

    monkeypatch.setattr(sync_service, "start_sync", fake_start_sync)
    with app.app_context():
        db.session.get(User, user).is_admin = False
        db.session.commit()
        drive = Drive(name="legacy-root", user_id=user, source_path="/")
        db.session.add(drive)
        db.session.commit()
        did = drive.id
    resp = auth_client.post(f"/drives/{did}/sync")
    assert resp.status_code == 403
    assert calls == []  # the route's only sync path is start_sync


# --- D4 (argon P0): sync cleanup must purge FTS/embedding orphans ---

def _fts_count(app, file_id):
    with app.app_context():
        return db.session.execute(db.text(
            "SELECT count(*) FROM idx.file_fts WHERE rowid = :id"),
            {"id": file_id}).scalar()


def test_sync_vanish_cleans_index_rows(auth_client, app, local_folder):
    """A file deleted on disk must leave no orphan FTS, embedding or
    index-job rows after sync_drive removes its DB row."""
    from app.models import FileEmbedding, IndexJob
    _sync_create(auth_client, local_folder)
    with app.app_context():
        hello = StoredFile.query.filter_by(name="hello.txt").one()
        fid = hello.id
        db.session.add(FileEmbedding(
            file_id=fid, chunk_index=0, text="t", text_hash="h",
            embedding=b"\x00\x01", model="t", dims=1))
        db.session.add(IndexJob(file_id=fid, status="pending"))
        db.session.commit()
        drive = Drive.query.filter(Drive.source_path.isnot(None)).one()
        drive_id = drive.id
        fts_on = search_service.fts_available()
    if fts_on:
        assert _fts_count(app, fid) == 1  # indexed on first sync
    else:
        pytest.skip("FTS5 unavailable")

    os.remove(os.path.join(local_folder, "hello.txt"))
    with app.app_context():
        drive = db.session.get(Drive, drive_id)
        stats = sync_service.sync_drive(drive)
    assert stats["removed"] == 1
    with app.app_context():
        assert db.session.get(StoredFile, fid) is None
        assert FileEmbedding.query.filter_by(file_id=fid).count() == 0
        assert IndexJob.query.filter_by(file_id=fid).count() == 0
        assert _fts_count(app, fid) == 0


def test_remove_synced_drive_drops_embeddings(auth_client, app, local_folder):
    """Removing a synced drive clears FileEmbedding rows with everything
    else (IndexJob/FTS were already handled) — real files untouched."""
    from app.models import FileEmbedding
    _sync_create(auth_client, local_folder)
    with app.app_context():
        drive = Drive.query.filter(Drive.source_path.isnot(None)).one()
        drive_id = drive.id
        for stored in StoredFile.query.filter_by(drive_id=drive_id).all():
            db.session.add(FileEmbedding(
                file_id=stored.id, chunk_index=0, text="t", text_hash="h",
                embedding=b"\x00\x01", model="t", dims=1))
        db.session.commit()
        assert FileEmbedding.query.count() == 3

    resp = auth_client.post(f"/drives/{drive_id}/remove",
                            follow_redirects=True)
    assert resp.status_code == 200
    with app.app_context():
        assert FileEmbedding.query.count() == 0
    assert os.path.exists(os.path.join(local_folder, "hello.txt"))


# --- B5 (argon P1): single-pass os.walk in sync_drive ---

def test_sync_walks_once(auth_client, app, local_folder, monkeypatch):
    """sync_drive must enumerate the tree with a single os.walk (no
    separate _count_files pre-pass) and produce the identical result."""
    import os as _os

    real_walk = _os.walk
    roots = []

    def counting_walk(top, *args, **kwargs):
        roots.append(_os.path.realpath(top))
        yield from real_walk(top, *args, **kwargs)

    monkeypatch.setattr(sync_service.os, "walk", counting_walk)
    _sync_create(auth_client, local_folder)

    expected_root = _os.path.realpath(local_folder)
    sync_walks = [r for r in roots if r == expected_root]
    assert len(sync_walks) == 1

    with app.app_context():
        drive = Drive.query.filter(Drive.source_path.isnot(None)).one()
        names = {f.name for f in
                 StoredFile.query.filter_by(drive_id=drive.id).all()}
        assert names == {"hello.txt", "notes.md", "inner.txt"}
        # progress reporting still works: total known, fully processed
        status = sync_service.get_status(drive.id)
        assert status["state"] == "done"
        assert status["percent"] == 100
        assert status["total"] == status["processed"] == 3


def test_sync_resets_provider_progress_before_enumeration(auth_client, app,
                                                          local_folder):
    """Provider pre_sync percent updates leave job.total/processed on the
    0-100 scale; enumeration must reset them, not accumulate (100+N)."""
    _sync_create(auth_client, local_folder)
    with app.app_context():
        drive = Drive.query.filter(Drive.source_path.isnot(None)).one()
        job = sync_service._SyncJob(drive.id, drive.name)
        # simulate provider pre_sync percent updates (see _sync_worker)
        job.total = 100
        job.processed = 100
        job.current = "Cloning..."
        sync_service.sync_drive(drive, job=job)
    assert job.total == job.processed == 3
    assert job.percent == 100


# --- Neon V2 Block 1, Task 1.1 (P0-SEC-1 symlink escape, P1-REL-1 EXDEV) ---

def test_symlink_escape_blocked_on_shared_drive(app, tmp_path, monkeypatch):
    """P0-SEC-1: file_path must fail closed when source_path escapes the drive root."""
    from types import SimpleNamespace
    root = tmp_path / "drive"
    root.mkdir()
    outside = tmp_path / "evil.txt"
    outside.write_text("evil", encoding="utf-8")
    good = root / "good.txt"
    good.write_text("ok", encoding="utf-8")
    drive = SimpleNamespace(source_path=str(root))

    with app.app_context():
        # direct outside path: refused
        with pytest.raises(ValueError):
            file_service.file_path(SimpleNamespace(
                source_path=str(outside), stored_name="evil.txt",
                drive=drive))
        # legit file inside the root: untouched
        assert file_service.file_path(SimpleNamespace(
            source_path=str(good), stored_name="good.txt",
            drive=drive)) == str(good)
        # symlink inside the root pointing outside: refused (this box has no
        # symlink privilege, so the islink branch is exercised via monkeypatch)
        real_islink = os.path.islink
        monkeypatch.setattr(
            os.path, "islink",
            lambda p: True if p == str(root / "link.txt") else real_islink(p))
        with pytest.raises(ValueError):
            file_service.file_path(SimpleNamespace(
                source_path=str(root / "link.txt"), stored_name="link.txt",
                drive=drive))


def test_sync_walk_prunes_symlinked_dirs(auth_client, app, local_folder,
                                         monkeypatch):
    """P0-SEC-1: os.walk must not descend into symlinked directories."""
    _sync_create(auth_client, local_folder)
    with app.app_context():
        drive_id = Drive.query.filter(
            Drive.source_path.isnot(None)).one().id
    nested = os.path.join(local_folder, "linked")
    os.makedirs(nested, exist_ok=True)
    with open(os.path.join(nested, "linked.txt"), "w",
              encoding="utf-8") as fh:
        fh.write("linked content")
    real_islink = os.path.islink
    monkeypatch.setattr(
        os.path, "islink",
        lambda p: True if p == nested else real_islink(p))
    with app.app_context():
        drive = db.session.get(Drive, drive_id)
        sync_service.sync_drive(drive)
    with app.app_context():
        assert StoredFile.query.filter_by(name="linked.txt").count() == 0


def test_replace_with_upload_same_dir_temp(auth_client, app, local_folder,
                                           monkeypatch):
    """P1-REL-1: the temp upload must sit beside the target so os.replace
    never hits EXDEV on cross-volume shared drives."""
    from flask import current_app
    from werkzeug.datastructures import FileStorage
    _shared_create(auth_client, local_folder)
    _upload_shared(auth_client, "travel.txt", b"original data")
    with app.app_context():
        stored = StoredFile.query.filter_by(name="travel.txt").one()
        fid = stored.id
        assert (os.path.dirname(os.path.realpath(stored.source_path))
                != os.path.realpath(current_app.config["UPLOAD_FOLDER"]))
    seen = {}
    real_replace = os.replace

    def spy_replace(src, dst):
        seen["src"] = src
        seen["dst"] = dst
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy_replace)
    with app.app_context():
        stored = db.session.get(StoredFile, fid)
        result = file_service.replace_with_upload(
            stored, FileStorage(stream=io.BytesIO(b"new data"),
                                filename="travel.txt",
                                content_type="text/plain"))
        assert result == "replaced"
    assert (os.path.dirname(os.path.realpath(seen["src"]))
            == os.path.dirname(os.path.realpath(seen["dst"])))
    with app.app_context():
        stored = db.session.get(StoredFile, fid)
        assert open(stored.source_path, "rb").read() == b"new data"

# --- Neon V2 Block 1, Task 1.4 (P0-MOD-9 cross-DB orphan on folder cascade) ---

def test_sync_vanished_folder_preserves_trashed_files(auth_client, app,
                                                     local_folder):
    """Deleting a vanished folder must not cascade-delete trashed files
    behind purge bookkeeping: they are detached to the drive root first."""
    _sync_create(auth_client, local_folder)
    with app.app_context():
        drive = Drive.query.filter(Drive.source_path.isnot(None)).one()
        folder = Folder.query.filter_by(drive_id=drive.id,
                                        name="docs").one()
        inner = StoredFile.query.filter_by(name="inner.txt").one()
        inner.deleted_at = utcnow()
        db.session.commit()
        drive_id, folder_id, file_id = drive.id, folder.id, inner.id
    shutil.rmtree(os.path.join(local_folder, "docs"))
    with app.app_context():
        drive = db.session.get(Drive, drive_id)
        sync_service.sync_drive(drive)
    with app.app_context():
        assert db.session.get(Folder, folder_id) is None
        stored = db.session.get(StoredFile, file_id)
        assert stored is not None  # trashed file survives the folder
        assert stored.folder_id is None  # ...detached to the drive root

# --- Neon V2 Block 1, Task 1.6 (P1-PERF-3: cancel checkpoints in sync loops) ---

def test_sync_cancel_aborts_inside_thumbnail_loop(auth_client, app,
                                                 local_folder, monkeypatch):
    """A cancelled job must abort inside the thumbnail loop (not run to
    the end appearing frozen)."""
    from PIL import Image
    _sync_create(auth_client, local_folder)
    Image.new("RGB", (4, 4), "red").save(
        os.path.join(local_folder, "pic.png"))
    with app.app_context():
        drive = Drive.query.filter(
            Drive.source_path.isnot(None)).one()
        job = sync_service._SyncJob(drive.id, drive.name)
        real_thumb = file_service._make_thumbnail

        def _cancel_once(path, stored_name):
            job.cancel()
            return real_thumb(path, stored_name)

        monkeypatch.setattr(file_service, "_make_thumbnail", _cancel_once)
        with pytest.raises(sync_service._SyncCancelled):
            sync_service.sync_drive(drive, job=job)
