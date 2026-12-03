import io
from unittest.mock import patch

from sqlalchemy import event

from app.extensions import db
from app.models import FileIndex, IndexJob, StoredFile, User
from app.services import indexing_service, search_service


def _upload(client, name, content):
    return client.post("/upload", data={
        "files": (io.BytesIO(content), name),
    }, content_type="multipart/form-data", follow_redirects=True)


def test_enqueue_creates_pending_job_and_dedupes(auth_client, app):
    _upload(auth_client, "q.txt", b"queue me")
    with app.app_context():
        fid = StoredFile.query.one().id
        assert indexing_service.enqueue_index([fid]) == 1
        assert indexing_service.enqueue_index([fid]) == 0  # already pending
        job = IndexJob.query.one()
        assert job.status == "pending"
        assert job.attempts == 0


def test_enqueue_skips_trashed_and_missing_files(auth_client, app):
    _upload(auth_client, "t.txt", b"trash before index")
    with app.app_context():
        fid = StoredFile.query.one().id
        assert indexing_service.enqueue_index([fid, 99999]) == 1
        stored = db.session.get(StoredFile, fid)
        stored.deleted_at = db.func.now()
        db.session.commit()
        assert indexing_service.enqueue_index([99999]) == 0


def test_inline_run_processes_jobs(auth_client, app):
    _upload(auth_client, "inline.txt", b"process me inline")
    with app.app_context():
        fid = StoredFile.query.one().id
        indexing_service.enqueue_index([fid])
        indexing_service.run_pending_inline()
        job = IndexJob.query.one()
        assert job.status == "done"
        assert db.session.get(StoredFile, fid).index.status == "ok"


def test_inline_run_marks_missing_file_done(auth_client, app):
    _upload(auth_client, "gone.txt", b"x")
    with app.app_context():
        fid = StoredFile.query.one().id
        indexing_service.enqueue_index([fid])
        # Simulate the file vanishing between enqueue and processing.
        job = IndexJob.query.one()
        job.file_id = 99999
        db.session.commit()
        indexing_service.run_pending_inline()
        assert IndexJob.query.one().status == "done"


def test_failed_indexing_retries_then_errors(auth_client, app):
    _upload(auth_client, "bad.txt", b"will fail")
    with app.app_context():
        fid = StoredFile.query.one().id
        indexing_service.enqueue_index([fid])
        with patch("app.services.indexing_service.extract_text",
                   side_effect=RuntimeError("boom")):
            indexing_service.run_pending_inline()
        job = IndexJob.query.one()
        assert job.status == "error"
        assert job.attempts == indexing_service.MAX_JOB_ATTEMPTS
        assert "boom" in (job.error or "")
        # The failure is also visible on the file's index badge.
        assert db.session.get(StoredFile, fid).index.status == "error"


def test_drainer_survives_transient_db_lock(auth_client, app):
    """Regression: a 'database is locked' OperationalError during a job used
    to crash the drainer thread and stall the whole queue. Now the job goes
    back to pending and the drainer keeps working."""
    import sqlite3

    from sqlalchemy.exc import OperationalError

    _upload(auth_client, "lock.txt", b"locked once")
    with app.app_context():
        fid = StoredFile.query.one().id
        indexing_service.enqueue_index([fid])
        calls = {"n": 0}
        real_index_file = indexing_service.index_file

        def flaky(file_id, app=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OperationalError(
                    "UPDATE file_index ...", {},
                    sqlite3.OperationalError("database is locked"))
            return real_index_file(file_id, app)

        with patch("app.services.indexing_service.index_file",
                   side_effect=flaky):
            with patch("app.services.indexing_service.time.sleep"):
                indexing_service._drain(app)
        job = IndexJob.query.one()
        assert job.status == "done"       # retried successfully
        assert calls["n"] == 2            # failed once, then re-processed
        assert db.session.get(StoredFile, fid).index.status == "ok"


def test_recover_interrupted_requeues_running(auth_client, app):
    _upload(auth_client, "crash.txt", b"crashed mid index")
    with app.app_context():
        fid = StoredFile.query.one().id
        indexing_service.enqueue_index([fid])
        job = IndexJob.query.one()
        job.status = "running"  # simulate a crash mid-processing
        db.session.commit()
        indexing_service.recover_interrupted(app)
        assert IndexJob.query.one().status == "pending"


def test_recover_purges_old_finished_jobs(auth_client, app):
    from datetime import timedelta

    from app.models import utcnow
    _upload(auth_client, "old.txt", b"old job")
    with app.app_context():
        fid = StoredFile.query.one().id
        indexing_service.enqueue_index([fid])
        job = IndexJob.query.one()
        job.status = "done"
        job.updated_at = utcnow() - timedelta(hours=25)
        db.session.commit()
        indexing_service.recover_interrupted(app)
        assert IndexJob.query.count() == 0


def test_queue_status_counts_and_percent(auth_client, app, user):
    _upload(auth_client, "s1.txt", b"one")
    _upload(auth_client, "s2.txt", b"two")
    with app.app_context():
        ids = [f.id for f in StoredFile.query.all()]
        indexing_service.enqueue_index(ids)
        job = IndexJob.query.filter_by(file_id=ids[0]).one()
        job.status = "done"
        db.session.commit()
        user_obj = db.session.get(User, user)
        status = indexing_service.get_queue_status(user_obj)
        assert status["counts"]["done"] == 1
        assert status["counts"]["pending"] == 1
        assert status["active"] == 1
        assert status["total"] == 2
        assert status["percent"] == 50
        assert status["paused"] is False


def test_pause_blocks_drainers_and_resume_restarts(auth_client, app):
    _upload(auth_client, "p.txt", b"pause me")
    with app.app_context():
        fid = StoredFile.query.one().id
        indexing_service.enqueue_index([fid])
        indexing_service.pause_queue()
        assert indexing_service.queue_paused() is True
        # While paused, ensure_workers spawns nothing and the job stays put.
        indexing_service.ensure_workers(2, app)
        assert IndexJob.query.one().status == "pending"
        indexing_service.resume_queue(app)
        assert indexing_service.queue_paused() is False
        # Clean up: don't leave the global flag/threads affecting others.
        indexing_service.run_pending_inline()


def test_index_queue_routes(auth_client, app, user):
    with app.app_context():
        db.session.get(User, user).is_admin = True
        db.session.commit()
    _upload(auth_client, "r.txt", b"route job")
    with app.app_context():
        fid = StoredFile.query.one().id
        indexing_service.enqueue_index([fid])

    resp = auth_client.get("/settings/index-queue/status")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["counts"]["pending"] == 1
    assert data["paused"] is False

    resp = auth_client.post("/settings/index-queue/pause")
    assert resp.get_json()["paused"] is True
    assert indexing_service.queue_paused() is True

    resp = auth_client.post("/settings/index-queue/resume")
    assert resp.get_json()["paused"] is False
    assert indexing_service.queue_paused() is False

    with app.app_context():
        indexing_service.run_pending_inline()  # leave nothing behind


def test_index_queue_routes_require_login(client):
    assert client.get("/settings/index-queue/status").status_code == 302
    assert client.post("/settings/index-queue/pause").status_code == 302


def test_index_queue_pause_resume_require_admin(auth_client):
    assert auth_client.post("/settings/index-queue/pause").status_code == 403
    assert auth_client.post("/settings/index-queue/resume").status_code == 403


def test_index_queue_pause_resume_admin_ok(auth_client, app, user):
    with app.app_context():
        db.session.get(User, user).is_admin = True
        db.session.commit()
    try:
        assert auth_client.post("/settings/index-queue/pause").get_json()["paused"] is True
        assert indexing_service.queue_paused() is True
        assert auth_client.post("/settings/index-queue/resume").get_json()["paused"] is False
        assert indexing_service.queue_paused() is False
    finally:
        with app.app_context():
            db.session.get(User, user).is_admin = False
            db.session.commit()
            indexing_service.resume_queue(app)

# --- Neon V2 Block 1, Task 1.6 (P1-PERF-4: batched enqueue lookups) ---

def test_enqueue_index_batches_lookups(auth_client, app):
    """N+1 guard: enqueueing N files must issue a constant number of
    lookup SELECTs (files IN (...), jobs IN (...)), not 2 per file."""
    for i in range(5):
        _upload(auth_client, f"batch{i}.txt", b"batch content")
    with app.app_context():
        fids = [f.id for f in StoredFile.query.order_by(
            StoredFile.id).all()]
        assert len(fids) == 5
        stmts = []
        engine = db.engine

        def _rec(conn, cursor, statement, params, context, executemany):
            if statement.strip().upper().startswith("SELECT"):
                stmts.append(statement)

        event.listen(engine, "before_cursor_execute", _rec)
        try:
            assert indexing_service.enqueue_index(fids) == 5
        finally:
            event.remove(engine, "before_cursor_execute", _rec)
        assert len(stmts) <= 3, stmts

# --- Neon V2 Block 1, Task 1.6 (P1-PERF-2: defer extracted_text in bulk loads) ---

def test_keyword_search_skips_extracted_text_column(auth_client, app, user):
    """Bulk search hydration must not SELECT the bulky extracted_text
    column (snippets come from FTS; text lazy-loads only on demand)."""
    _upload(auth_client, "novel.txt",
            b"the lighthouse keeper watched the storm " * 200)
    with app.app_context():
        user_obj = db.session.get(User, user)
        stmts = []
        engine = db.engine

        def _rec(conn, cursor, statement, params, context, executemany):
            stmts.append(statement)

        event.listen(engine, "before_cursor_execute", _rec)
        try:
            res = search_service.search_advanced(
                user_obj, "lighthouse", mode="keyword")
        finally:
            event.remove(engine, "before_cursor_execute", _rec)
        assert res["results"], "expected an FTS hit"
        hits = [s for s in stmts if "extracted_text" in s]
        assert not hits, hits

# --- Neon V2 Block 1, Task 1.4 (P0-MOD-9: no orphan idx rows on removal race) ---

def test_index_file_cleans_up_when_file_removed_mid_run(auth_client, app,
                                                       monkeypatch):
    """A file deleted by a concurrent remover between extraction and the
    write tail must not leave orphan file_index/FTS rows behind."""
    from sqlalchemy import text as _sql
    _upload(auth_client, "race.txt", b"race me")
    with app.app_context():
        fid = StoredFile.query.one().id
        real_commit = db.session.commit
        calls = []

        def _commit_once():
            calls.append(1)
            if len(calls) == 1:
                # concurrent remover lands between extraction and our tail
                victim = db.session.get(StoredFile, fid)
                if victim is not None:
                    db.session.delete(victim)
            return real_commit()

        monkeypatch.setattr(db.session, "commit", _commit_once)
        indexing_service.index_file(fid, app)
        assert db.session.get(StoredFile, fid) is None
        assert FileIndex.query.filter_by(file_id=fid).count() == 0
        n = db.session.execute(
            _sql("SELECT COUNT(*) FROM idx.file_fts WHERE rowid = :id"),
            {"id": fid}).scalar()
        assert n == 0
