import difflib
import os
import re

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from flask_login import current_user, login_required
from sqlalchemy.orm import selectinload
from werkzeug.utils import secure_filename

from ..extensions import db
from ..models import Drive, FileIndex, FileVersion, Folder, StoredFile
from ..services import (
    ai_service,
    drive_service,
    file_service,
    hashtag_service,
    indexing_service,
    log_service,
    search_service,
    sync_service,
)
from ..utils import safe_local_redirect

bp = Blueprint("drive", __name__)


def _get_owned(model, obj_id):
    obj = db.session.get(model, obj_id)
    if not obj or obj.user_id != current_user.id:
        abort(404)
    return obj


def _get_file(file_id, include_trashed=False):
    """Fetch one of the user's files; trashed files are hidden by default."""
    stored = _get_owned(StoredFile, file_id)
    if not include_trashed and stored.deleted_at is not None:
        abort(404)
    if (not include_trashed and stored.drive is not None
            and stored.drive.deleted_at is not None):
        abort(404)  # the whole drive is in the trash
    return stored


def _guard_writable(stored):
    """Mirror synced drives are read-only (shared ones allow writes)."""
    drive = stored.drive
    if stored.is_synced and (drive is None or drive.is_readonly):
        abort(400, "Synced drives are read-only — the file maps to a real file on disk.")


def _trigger_indexing(file_id):
    if current_app.config.get("INDEX_ASYNC", True):
        indexing_service.enqueue_index([file_id])
        indexing_service.ensure_workers(1)
    else:
        indexing_service.index_file(file_id)


def _id_list(field):
    """Parse a comma-separated form field into a list of ints."""
    raw = request.form.get(field, "")
    return [int(x) for x in raw.split(",") if x.strip().isdigit()]


def _delete_folder_recursive(folder):
    for child in list(folder.children):
        _delete_folder_recursive(child)
    for stored in list(folder.files):
        if stored.deleted_at is None:
            stored.folder_id = None  # folder row is removed; restore lands at root
            file_service.delete_file(stored)
        else:
            # Already trashed: deleting the folder row would cascade and
            # destroy the row without purging — route it through purge_file
            # so blobs, versions, jobs, embeddings and FTS rows are cleaned.
            file_service.purge_file(stored)
    db.session.delete(folder)


def _is_descendant(folder, possible_ancestor):
    node = folder.parent
    while node is not None:
        if node.id == possible_ancestor.id:
            return True
        node = node.parent
    return False


@bp.route("/")
@bp.route("/folder/<int:folder_id>")
@login_required
def index(folder_id=None):
    drive = drive_service.get_current_drive(current_user)
    folder = _get_owned(Folder, folder_id) if folder_id else None
    # Cross-drive guard: a folder from another drive must not render under
    # this drive's listing (wrong header + mixed scope).
    if folder is not None and folder.drive_id != drive.id:
        abort(404)

    view_mode = request.args.get("view")
    if view_mode in ("grid", "list", "tree"):
        session["drive_view"] = view_mode
    else:
        view_mode = session.get("drive_view", "grid")

    # Tree view always shows the whole drive hierarchy, from the roots.
    scope = None if view_mode == "tree" else folder_id
    folders = (Folder.query
               .filter_by(user_id=current_user.id, parent_id=scope,
                          drive_id=drive.id)
               .order_by(Folder.name).all())
    files = (StoredFile.query
             .options(selectinload(StoredFile.index).defer(FileIndex.extracted_text))
             .filter_by(user_id=current_user.id, folder_id=scope,
                        drive_id=drive.id)
             .filter(StoredFile.deleted_at.is_(None))
             .order_by(StoredFile.name).all())
    # Tree view: roots render collapsed; has-children flags come from two
    # grouped queries (no per-folder N+1). Deeper levels are fetched by
    # tree_children() on expand.
    tree_nonempty = _tree_nonempty(current_user.id, drive.id) \
        if view_mode == "tree" else set()
    return render_template(
        "drive/drive.html",
        folder=folder,
        folders=folders,
        files=files,
        drive=drive,
        view_mode=view_mode,
        dupe_checksums=file_service.duplicate_checksums(current_user.id, drive.id),
        editable_exts=current_app.config["EDITABLE_EXTENSIONS"],
        tree_nonempty=tree_nonempty,
    )


def _tree_nonempty(user_id, drive_id, parent_ids=None):
    """Folder ids (within a drive) that contain ≥1 subfolder or visible file.

    Two indexed DISTINCT queries over the whole drive — or restricted to
    `parent_ids` for one AJAX level. Replaces the template's old
    `f.children`/`f.files` recursion (2 lazy queries per folder).
    """
    folder_q = (db.session.query(Folder.parent_id)
                .filter(Folder.user_id == user_id,
                        Folder.drive_id == drive_id,
                        Folder.parent_id.isnot(None)))
    file_q = (db.session.query(StoredFile.folder_id)
              .filter(StoredFile.user_id == user_id,
                      StoredFile.drive_id == drive_id,
                      StoredFile.folder_id.isnot(None),
                      StoredFile.deleted_at.is_(None)))
    if parent_ids is not None:
        folder_q = folder_q.filter(Folder.parent_id.in_(parent_ids or [-1]))
        file_q = file_q.filter(StoredFile.folder_id.in_(parent_ids or [-1]))
    return ({r[0] for r in folder_q.distinct().all()} |
            {r[0] for r in file_q.distinct().all()})


@bp.route("/tree/children/<int:folder_id>")
@login_required
def tree_children(folder_id):
    """One tree level as HTML (same macros as the initial render).

    The tree view renders roots collapsed; drive.js fetches each level on
    first expand and injects it into [data-children-for]. 404 unless the
    folder (hence its drive and children) belongs to the current user.
    """
    folder = _get_owned(Folder, folder_id)
    drive = folder.drive
    if drive is None or drive.user_id != current_user.id:
        abort(404)
    kids = (Folder.query
            .filter_by(user_id=current_user.id, parent_id=folder.id,
                       drive_id=drive.id)
            .order_by(Folder.name).all())
    files = (StoredFile.query
             .filter_by(user_id=current_user.id, folder_id=folder.id,
                        drive_id=drive.id)
             .filter(StoredFile.deleted_at.is_(None))
             .order_by(StoredFile.name).all())
    nonempty = _tree_nonempty(current_user.id, drive.id,
                              [k.id for k in kids]) if kids else set()
    return render_template(
        "drive/_tree_children.html",
        drive=drive,
        folders=kids,
        files=files,
        nonempty=nonempty,
        dupe_checksums=file_service.duplicate_checksums(current_user.id, drive.id),
        editable_exts=current_app.config["EDITABLE_EXTENSIONS"],
    )


@bp.route("/drives/create", methods=["POST"])
@login_required
def create_drive():
    drive, error = drive_service.create_drive(current_user,
                                              request.form.get("name", ""))
    if error:
        flash(error, "error")
    else:
        flash(f'Drive "{drive.name}" created.', "success")
    return redirect(safe_local_redirect(request.form.get("next"),
                                        url_for("drive.index")))


@bp.route("/drives/sync-create", methods=["POST"])
@login_required
def sync_create():
    """Create a drive that mirrors a local folder (mirror) or two-way
    syncs it with writes + history (shared). Admin only: syncing exposes
    server-side files to the app."""
    if not current_user.is_admin:
        abort(403)
    mode = request.form.get("sync_mode", "mirror")
    drive, job, error = sync_service.create_synced_drive(
        current_user, request.form.get("path", ""),
        captions_enabled=bool(request.form.get("captions_enabled")),
        index_workers=request.form.get("index_workers", type=int) or 1,
        sync_mode=mode if mode in ("mirror", "shared") else "mirror")
    if error:
        flash(error, "error")
    elif job.state == "done":
        s = job.stats
        flash(f'Synced drive "{drive.name}" created — {s["added"]} file(s) '
              f'found, {s["skipped"]} skipped. Indexing started.', "success")
    else:
        flash(f'Synced drive "{drive.name}" created — the folder is being '
              "scanned in the background.", "success")
    return redirect(url_for("drive.index"))


@bp.route("/drives/<int:drive_id>/sync", methods=["POST"])
@login_required
def sync_now(drive_id):
    """On-demand re-sync of a synced drive (runs in the background).

    Admin only (same decision as S2's admin-only sync-create): a legacy
    drive rooted at `/` or `C:\\` still syncs everything outside blocked
    subtrees, so ownership alone must not authorize a walk."""
    if not current_user.is_admin:
        abort(403)
    drive = Drive.query.filter_by(id=drive_id, user_id=current_user.id).first()
    if not drive or not drive.is_synced:
        abort(404)
    job = sync_service.start_sync(drive)
    if job.state == "error":
        flash(job.error or "Sync failed.", "error")
    elif job.state == "done":
        s = job.stats
        flash(f'Sync complete: {s["added"]} added, {s["updated"]} updated, '
              f'{s["removed"]} removed, {s["skipped"]} skipped.', "success")
    else:
        flash("Sync started — progress is shown in the bottom-right corner.",
              "info")
    return redirect(safe_local_redirect(request.form.get("next"),
                                        url_for("drive.index")))


def _get_synced_drive(drive_id):
    drive = Drive.query.filter_by(id=drive_id, user_id=current_user.id).first()
    if not drive or not drive.is_synced:
        abort(404)
    return drive


@bp.route("/drives/<int:drive_id>/sync/status")
@login_required
def sync_status(drive_id):
    drive = _get_synced_drive(drive_id)
    status = sync_service.get_status(drive.id)
    if status is None:
        return jsonify({"state": "idle", "drive_id": drive.id})
    return jsonify(status)


@bp.route("/drives/<int:drive_id>/sync/pause", methods=["POST"])
@login_required
def sync_pause(drive_id):
    drive = _get_synced_drive(drive_id)
    sync_service.pause_sync(drive.id)
    return jsonify(sync_service.get_status(drive.id) or {"state": "idle"})


@bp.route("/drives/<int:drive_id>/sync/resume", methods=["POST"])
@login_required
def sync_resume(drive_id):
    drive = _get_synced_drive(drive_id)
    sync_service.resume_sync(drive.id)
    return jsonify(sync_service.get_status(drive.id) or {"state": "idle"})


@bp.route("/drives/<int:drive_id>/sync/stop", methods=["POST"])
@login_required
def sync_stop(drive_id):
    drive = _get_synced_drive(drive_id)
    sync_service.cancel_sync(drive.id)
    return jsonify({"ok": True})


@bp.route("/drives/<int:drive_id>/sync-settings", methods=["POST"])
@login_required
def sync_settings(drive_id):
    """Per-drive sync options: AI captions toggle and indexing workers."""
    drive = _get_synced_drive(drive_id)
    drive.captions_enabled = bool(request.form.get("captions_enabled"))
    workers = request.form.get("index_workers", type=int)
    if workers:
        drive.index_workers = max(1, min(workers, 8))
    db.session.commit()
    if request.accept_mimetypes.best == "application/json":
        return jsonify({"ok": True, "captions_enabled": drive.captions_enabled,
                        "index_workers": drive.index_workers})
    flash("Sync settings saved.", "success")
    return redirect(safe_local_redirect(request.form.get("next"),
                                        url_for("settings.profile")))


@bp.route("/drives/<int:drive_id>/delete", methods=["POST"])
@login_required
def delete_drive(drive_id):
    """Trash a drive (restorable). Mirror synced drives skip the trash:
    their rows are removed immediately, the real folder is never touched."""
    drive, error = drive_service.trash_drive(current_user, drive_id)
    if drive is None:
        flash(error or "Drive not found.", "error")
    else:
        if session.get("drive_id") == drive.id:
            session.pop("drive_id", None)  # get_current_drive() falls back
        if drive.is_synced and not drive.is_shared:
            flash(f'Synced drive "{drive.name}" removed. The folder on disk was '
                  "not touched.", "success")
        else:
            flash(f'Drive "{drive.name}" moved to the trash with its files.',
                  "success")
    return redirect(safe_local_redirect(request.form.get("next"),
                                        url_for("drive.index")))


@bp.route("/drives/<int:drive_id>/restore", methods=["POST"])
@login_required
def restore_drive(drive_id):
    drive = drive_service.restore_drive(current_user, drive_id)
    if drive is None:
        flash("Drive not found.", "error")
    else:
        flash(f'Drive "{drive.name}" restored.', "success")
    return redirect(safe_local_redirect(request.form.get("next"),
                                        url_for("settings.trash")))


@bp.route("/drives/<int:drive_id>/purge", methods=["POST"])
@login_required
def purge_drive(drive_id):
    if not drive_service.purge_drive(current_user, drive_id):
        flash("Drive not found.", "error")
    else:
        if session.get("drive_id") == int(drive_id):
            session.pop("drive_id", None)
        flash("Drive permanently deleted.", "success")
    return redirect(safe_local_redirect(request.form.get("next"),
                                        url_for("settings.trash")))


@bp.route("/drives/<int:drive_id>/remove", methods=["POST"])
@login_required
def remove_drive(drive_id):
    """Remove a synced drive: stops any running sync and clears every
    DocIndex row (files, folders, index) — the real folder is untouched."""
    drive = _get_synced_drive(drive_id)
    name = drive.name
    hashtag_service.cancel_job(drive.id)  # stop any tagging run on this drive
    sync_service.remove_synced_drive(drive)
    session.pop("drive_id", None)  # pointed at the removed drive
    flash(f'Synced drive "{name}" removed. The folder on disk was not '
          "touched.", "success")
    return redirect(url_for("drive.index"))


@bp.route("/sync/active")
@login_required
def sync_active():
    """The current user's running/paused sync (for the global widget)."""
    job = sync_service.get_active_job(current_user.id)
    return jsonify({"active": job is not None, "job": job})


# --------------------------------------------------------------------------
# Hashtags
# --------------------------------------------------------------------------

@bp.route("/file/<int:file_id>/hashtags")
@login_required
def file_hashtags(file_id):
    stored = _get_file(file_id)
    return jsonify({"tags": hashtag_service.get_tags(stored.index)})


@bp.route("/file/<int:file_id>/hashtags", methods=["POST"])
@login_required
def file_hashtags_save(file_id):
    """Save user-edited tags (no word limit). Accepts a JSON list or a
    comma-separated string."""
    stored = _get_file(file_id)
    data = request.get_json(silent=True) or {}
    tags = data.get("tags", request.form.get("tags", ""))
    if isinstance(tags, str):
        tags = re.split(r"[,\n;]+", tags)
    saved = hashtag_service.set_tags(stored, tags, source="user")
    return jsonify({"tags": saved})


@bp.route("/file/<int:file_id>/hashtags/suggest", methods=["POST"])
@login_required
def file_hashtags_suggest(file_id):
    """Ask the AI for hashtag suggestions WITHOUT saving them — the user
    reviews them in the popup and accepts or discards."""
    stored = _get_file(file_id)
    if not ai_service.is_enabled(current_user):
        return jsonify({"error": "AI is not configured. Add a connection in "
                                 "AI Settings first."}), 400
    try:
        tags = hashtag_service.suggest_tags(
            stored, ai_service.config_for(current_user))
    except ai_service.AIError as exc:
        log_service.log_event("error", "ai_hashtags", str(exc)[:300],
                              user_id=current_user.id)
        return jsonify({"error": str(exc)[:300]}), 502
    return jsonify({"tags": tags})


@bp.route("/drives/<int:drive_id>/hashtags/start", methods=["POST"])
@login_required
def hashtags_start(drive_id):
    """Bulk AI hashtag generation over a whole drive (background job)."""
    drive = _get_owned(Drive, drive_id)
    if not ai_service.is_enabled(current_user):
        return jsonify({"error": "AI is not configured. Add a connection in "
                                 "AI Settings first."}), 400
    workers = request.form.get("workers", type=int) or 1
    overwrite = bool(request.form.get("overwrite"))
    job = hashtag_service.start_job(drive, workers=workers, overwrite=overwrite)
    return jsonify(job.as_dict())


@bp.route("/drives/<int:drive_id>/hashtags/status")
@login_required
def hashtags_status(drive_id):
    drive = _get_owned(Drive, drive_id)
    return jsonify(hashtag_service.get_status(drive.id) or {"state": "idle"})


@bp.route("/drives/<int:drive_id>/hashtags/pause", methods=["POST"])
@login_required
def hashtags_pause(drive_id):
    drive = _get_owned(Drive, drive_id)
    hashtag_service.pause_job(drive.id)
    return jsonify(hashtag_service.get_status(drive.id) or {"state": "idle"})


@bp.route("/drives/<int:drive_id>/hashtags/resume", methods=["POST"])
@login_required
def hashtags_resume(drive_id):
    drive = _get_owned(Drive, drive_id)
    hashtag_service.resume_job(drive.id)
    return jsonify(hashtag_service.get_status(drive.id) or {"state": "idle"})


@bp.route("/drives/<int:drive_id>/hashtags/stop", methods=["POST"])
@login_required
def hashtags_stop(drive_id):
    drive = _get_owned(Drive, drive_id)
    hashtag_service.cancel_job(drive.id)
    return jsonify({"ok": True})


@bp.route("/hashtags/active")
@login_required
def hashtags_active():
    """The current user's running/paused tagging job (for the widget)."""
    job = hashtag_service.get_active_job(current_user.id)
    return jsonify({"active": job is not None, "job": job})


# --------------------------------------------------------------------------
# AI image captions (manual, user-reviewed)
# --------------------------------------------------------------------------

MAX_CAPTION_CHARS = 5000  # sanity cap for user-accepted captions


@bp.route("/file/<int:file_id>/caption")
@login_required
def file_caption(file_id):
    stored = _get_file(file_id)
    index = stored.index
    return jsonify({"caption": (index.caption or "") if index else ""})


@bp.route("/file/<int:file_id>/caption/suggest", methods=["POST"])
@login_required
def file_caption_suggest(file_id):
    """Ask the AI (vision model) for a caption WITHOUT saving it — the user
    reviews/edits it in the popup and accepts or discards. Images only."""
    stored = _get_file(file_id)
    if not stored.is_image:
        abort(400, "Captions are for image files.")
    if not ai_service.is_enabled(current_user):
        return jsonify({"error": "AI is not configured. Add a connection in "
                                 "AI Settings first."}), 400
    try:
        caption = ai_service.caption_image(
            file_service.file_path(stored),
            config=ai_service.config_for(current_user), block=True,
            user=current_user)
    except ai_service.AIError as exc:
        log_service.log_event("error", "ai_caption", str(exc)[:300],
                              user_id=current_user.id)
        return jsonify({"error": str(exc)[:300]}), 502
    if not caption:
        return jsonify({"error": "The AI returned an empty caption."}), 502
    return jsonify({"caption": caption[:MAX_CAPTION_CHARS]})


@bp.route("/file/<int:file_id>/caption", methods=["POST"])
@login_required
def file_caption_save(file_id):
    """Save the reviewed caption (user-accepted, possibly edited). Only the
    caption changes — OCR text, stats and status are left untouched."""
    stored = _get_file(file_id)
    if not stored.is_image:
        abort(400, "Captions are for image files.")
    data = request.get_json(silent=True) or {}
    caption = (data.get("caption") or request.form.get("caption") or "").strip()
    caption = caption[:MAX_CAPTION_CHARS]
    index = stored.index
    if index is None:
        index = FileIndex(file_id=stored.id, status="pending")
        db.session.add(index)
    index.caption = caption or None
    db.session.commit()
    # Captions are part of the FTS index — keep it in sync.
    search_service.fts_upsert(stored.id)
    return jsonify({"caption": caption})


@bp.route("/drives/<int:drive_id>/select", methods=["POST"])
@login_required
def select_drive(drive_id):
    drive = drive_service.select_drive(current_user, drive_id)
    if not drive:
        abort(404)
    flash(f'Switched to drive "{drive.name}".', "success")
    return redirect(safe_local_redirect(request.form.get("next"),
                                        url_for("drive.index")))


@bp.route("/drives/<int:drive_id>/edit", methods=["POST"])
@login_required
def edit_drive(drive_id):
    drive, error = drive_service.update_drive(
        current_user, drive_id,
        request.form.get("name", ""),
        request.form.get("description", ""),
    )
    flash(error, "error") if error else flash(f'Drive "{drive.name}" updated.', "success")
    return redirect(safe_local_redirect(request.form.get("next"),
                                        url_for("drive.index")))


@bp.route("/file/<int:file_id>/similar")
@login_required
def similar(file_id):
    """Files with content most similar to this one ("more like this")."""
    from ..services import embedding_service
    stored = db.session.get(StoredFile, file_id)
    if (stored is None or stored.user_id != current_user.id
            or stored.deleted_at is not None):
        return jsonify({"error": "Not found."}), 404
    if stored.drive is not None and stored.drive.deleted_at is not None:
        return jsonify({"error": "Not found."}), 404  # drive is trashed
    if not embedding_service.embeddings_available(current_user):
        return jsonify({"error": "Semantic search is off (AI_EMBEDDING_MODEL empty).",
                        "files": []}), 400
    try:
        pairs = embedding_service.similar_files(stored, current_user, limit=8)
    except ai_service.AIError as exc:
        return jsonify({"error": str(exc), "files": []}), 400
    return jsonify({"files": [
        {"id": f.id, "name": f.name, "extension": f.extension,
         "score": round(s, 3), "url": url_for("drive.view", file_id=f.id)}
        for f, s in pairs]})


@bp.route("/file/<int:file_id>/backlinks")
@login_required
def backlinks(file_id):
    """"Referenced by": notebooks, dashboards, workflows and chats using
    this file (lazy-loaded by the file view panel)."""
    from ..services import backlinks_service
    stored = db.session.get(StoredFile, file_id)
    if (stored is None or stored.user_id != current_user.id
            or stored.deleted_at is not None):
        return jsonify({"error": "Not found."}), 404
    if stored.drive is not None and stored.drive.deleted_at is not None:
        return jsonify({"error": "Not found."}), 404  # drive is trashed
    links = []
    for backlink in backlinks_service.get_backlinks(current_user, file_id):
        kind, target_id = backlink["kind"], backlink["id"]
        try:
            if kind == "notebook":
                url = url_for("notebooks.editor", file_id=target_id)
            elif kind == "dashboard":
                url = url_for("dashboards.editor", file_id=target_id)
            elif kind == "workflow":
                url = url_for("automation.editor", workflow_id=target_id)
            else:
                url = url_for("search.results", mode="ai", conv=target_id)
        except Exception:  # noqa: BLE001 - module off or route renamed
            url = None
        links.append({**backlink, "url": url})
    return jsonify({"backlinks": links})


@bp.route("/file/<int:file_id>/summary")
@login_required
def file_summary(file_id):
    """Machine-readable summary of a file for chat attachment cards and AI
    context: index status, caption (images), columns + head rows (tables),
    head + counts (text). The chat polls this until the index is ready."""
    stored = db.session.get(StoredFile, file_id)
    if (stored is None or stored.user_id != current_user.id
            or stored.deleted_at is not None):
        return jsonify({"error": "Not found."}), 404
    if stored.drive is not None and stored.drive.deleted_at is not None:
        return jsonify({"error": "Not found."}), 404  # drive is trashed
    index = FileIndex.query.filter_by(file_id=stored.id).first()
    desc = file_service.describe_for_chat(stored)
    data = {
        "id": stored.id, "name": stored.name,
        "extension": stored.extension, "size": stored.size,
        "drive": ({"id": stored.drive.id, "name": stored.drive.name}
                  if stored.drive else None),
        "index": {"status": index.status if index else "pending",
                  "error": index.error if index else None},
        "summary": desc,
    }
    if stored.is_image:
        data["thumbnail_url"] = url_for("drive.thumbnail", file_id=stored.id)
    return jsonify(data)


@bp.route("/upload", methods=["POST"])
@login_required
def upload():
    drive = drive_service.get_current_drive(current_user)
    if drive.is_readonly:
        if request.accept_mimetypes.best == "application/json":
            return jsonify({"error": "Synced drives are read-only — upload "
                                     "to a regular drive instead.",
                            "saved": 0, "errors": [], "files": []}), 400
        flash("Synced drives are read-only — upload to a regular drive instead.",
              "error")
        return redirect(url_for("drive.index"))
    folder = None
    folder_id = request.form.get("folder_id", type=int)
    if folder_id:
        folder = _get_owned(Folder, folder_id)
        if folder.drive_id != drive.id:
            abort(400, "Folder is in a different drive.")

    uploaded = request.files.getlist("files")
    if not uploaded or not any(f.filename for f in uploaded):
        flash("No files selected.", "error")
        return redirect(safe_local_redirect(request.referrer,
                                            url_for("drive.index")))

    saved, errors = 0, []
    saved_files = []
    for file_storage in uploaded:
        if not file_storage.filename:
            continue
        if not file_service.allowed_file(file_storage.filename):
            errors.append(f"{file_storage.filename}: file type not allowed")
            continue
        try:
            name = secure_filename(file_storage.filename) or "unnamed"
            existing = file_service.find_by_name(
                current_user.id, drive.id, folder.id if folder else None, name)
            if existing:
                # Same name in the same folder -> new version, not a duplicate.
                result = file_service.replace_with_upload(existing, file_storage)
                if result == "identical":
                    flash(f'"{name}" already exists with identical content — nothing to do.',
                          "info")
                else:
                    _trigger_indexing(existing.id)
                    flash(f'"{name}" updated — previous content kept as '
                          f'v{existing.versions[0].version} in the history.', "success")
                    saved += 1
                saved_files.append({"id": existing.id, "name": existing.name,
                                    "checksum": existing.checksum,
                                    "versioned": result == "replaced",
                                    "duplicates": []})
                continue
            stored = file_service.save_upload(file_storage, current_user, folder,
                                               drive=drive)
            stored.drive_id = drive.id
            db.session.commit()
            _trigger_indexing(stored.id)
            saved += 1
            dupes = file_service.find_duplicates(stored)
            saved_files.append({
                "id": stored.id,
                "name": stored.name,
                "checksum": stored.checksum,
                "versioned": False,
                "duplicates": [{"id": d.id, "name": d.name} for d in dupes],
            })
            for d in dupes:
                flash(f'⚠️ "{stored.name}" has identical content to '
                      f'"{d.name}" — open the file info to handle it.', "warning")
        except ValueError as exc:
            errors.append(str(exc))

    if saved:
        flash(f"{saved} file(s) uploaded. Indexing started.", "success")
    for err in errors:
        flash(err, "error")

    if request.accept_mimetypes.best == "application/json":
        return jsonify({"saved": saved, "errors": errors, "files": saved_files})
    return redirect(url_for("drive.index", folder_id=folder.id if folder else None))


@bp.route("/file/<int:file_id>/download")
@login_required
def download(file_id):
    stored = _get_file(file_id)
    return send_file(file_service.file_path(stored), as_attachment=True,
                     download_name=stored.name)


@bp.route("/file/<int:file_id>/raw")
@login_required
def raw(file_id):
    """Serve the file inline (used by previews)."""
    stored = _get_file(file_id)
    # Untrusted types (HTML/SVG) must never execute in the app origin:
    # force download so no stored XSS runs with the session.
    unsafe = (stored.extension or "").lower() in ("html", "htm", "svg")
    return send_file(file_service.file_path(stored),
                     as_attachment=unsafe,
                     download_name=stored.name)


@bp.route("/file/<int:file_id>/thumbnail")
@login_required
def thumbnail(file_id):
    stored = _get_file(file_id)
    path = file_service.thumbnail_path(stored)
    if not os.path.exists(path):
        abort(404)
    return send_file(path)


@bp.route("/file/<int:file_id>/rename", methods=["POST"])
@login_required
def rename(file_id):
    stored = _get_file(file_id)
    _guard_writable(stored)
    new_name = request.form.get("name", "").strip()
    # Sanitize: strip path separators/control chars, cap length, keep ext.
    new_name = new_name.replace("/", "").replace("\\", "").replace("\x00", "")
    new_name = new_name[:255]
    if not new_name:
        flash("Name cannot be empty.", "error")
    else:
        if "." not in new_name and stored.extension:
            new_name = f"{new_name}.{stored.extension}"
        stored.name = new_name
        db.session.commit()
        search_service.fts_upsert(stored.id)  # the name is part of the FTS index
        flash("File renamed.", "success")
    return redirect(url_for("drive.index", folder_id=stored.folder_id))


@bp.route("/file/<int:file_id>/move", methods=["POST"])
@login_required
def move(file_id):
    stored = _get_file(file_id)
    _guard_writable(stored)
    folder_id = request.form.get("folder_id", type=int)
    if folder_id:
        dest = _get_owned(Folder, folder_id)
        if dest.drive and dest.drive.is_readonly:
            abort(400, "Synced drives are read-only.")
        # Same-drive guard: keep drive/folder consistent.
        if dest.drive_id != stored.drive_id:
            abort(400, "Cannot move a file to a different drive.")
    stored.folder_id = folder_id
    db.session.commit()
    flash("File moved.", "success")
    return redirect(url_for("drive.index", folder_id=stored.folder_id))


@bp.route("/file/<int:file_id>/delete", methods=["POST"])
@login_required
def delete(file_id):
    stored = _get_file(file_id)
    _guard_writable(stored)
    folder_id = stored.folder_id
    file_service.delete_file(stored)
    flash(f'"{stored.name}" moved to the trash — restore it from the Trash page.',
          "success")
    return redirect(url_for("drive.index", folder_id=folder_id))


# ---------- Trash (soft-deleted files) ----------

@bp.route("/file/<int:file_id>/restore", methods=["POST"])
@login_required
def restore(file_id):
    stored = _get_file(file_id, include_trashed=True)
    _guard_writable(stored)
    if stored.deleted_at is None:
        flash("That file is not in the trash.", "info")
        return redirect(url_for("settings.trash"))
    drive = stored.drive
    if drive is not None and drive.deleted_at is not None:
        # The file was trashed with its drive: restoring it alone would
        # land it in limbo (healthy file, trashed drive). Ask whether to
        # bring the original drive back too, or move it elsewhere.
        mode = request.form.get("mode")
        if mode not in ("original", "other"):
            targets = (Drive.query
                       .filter_by(user_id=current_user.id)
                       .filter(Drive.deleted_at.is_(None),
                               Drive.source_path.is_(None))
                       .order_by(Drive.name).all())
            return render_template("drive/restore_choice.html",
                                   stored=stored, drive=drive,
                                   targets=targets)
        if mode == "other":
            target_id = request.form.get("drive_id", type=int)
            target = (Drive.query
                      .filter_by(id=target_id, user_id=current_user.id)
                      .filter(Drive.deleted_at.is_(None),
                              Drive.source_path.is_(None))
                      .first())
            if target is None:
                flash("Pick a valid destination drive.", "error")
                return redirect(url_for("settings.trash"))
            file_service.restore_file(stored)
            moved, error = file_service.move_file_to_drive(
                current_user, stored.id, target.id)
            if error:
                flash(f'Restored, but could not move: {error}', "error")
            else:
                flash(f'"{moved.name}" restored to drive '
                      f'"{target.name}".', "success")
            return redirect(url_for("settings.trash"))
        drive_service.restore_drive(current_user, drive.id)
        file_service.restore_file(stored)  # no-op if joint restore got it
        flash(f'"{stored.name}" restored with drive "{drive.name}".',
              "success")
        return redirect(url_for("settings.trash"))
    file_service.restore_file(stored)
    flash(f'"{stored.name}" restored.', "success")
    return redirect(url_for("settings.trash"))


@bp.route("/file/<int:file_id>/purge", methods=["POST"])
@login_required
def purge(file_id):
    stored = _get_file(file_id, include_trashed=True)
    _guard_writable(stored)
    name = stored.name
    file_service.purge_file(stored)
    flash(f'"{name}" permanently deleted.', "success")
    return redirect(url_for("settings.trash"))


@bp.route("/trash/empty", methods=["POST"])
@login_required
def empty_trash():
    trashed = file_service.trashed_files(current_user.id)
    for stored in trashed:
        file_service.purge_file(stored)
    trashed_drives = drive_service.trashed_drives(current_user)
    for drive in trashed_drives:
        drive_service.purge_drive(current_user, drive.id)
    flash(f"Trash emptied — {len(trashed)} file(s) and "
          f"{len(trashed_drives)} drive(s) permanently deleted.", "success")
    return redirect(url_for("settings.trash"))


@bp.route("/file/<int:file_id>/view")
@login_required
def view(file_id):
    """In-app document viewer for all file types."""
    stored = _get_file(file_id)
    # Modules can own the viewer for their file types (e.g. notebooks).
    from ..services import module_service
    viewer = module_service.file_viewer_for(stored.extension)
    if viewer:
        return redirect(viewer(stored))
    content = None
    rendered = None
    if stored.extension == "md":
        import markdown
        content = file_service.read_text_content(stored)
        html = markdown.markdown(
            content,
            extensions=["fenced_code", "tables", "footnotes", "admonition",
                        "attr_list", "def_list", "smarty", "md_in_html"])
        try:
            import bleach
            rendered = bleach.clean(
                html,
                tags=["p", "pre", "code", "h1", "h2", "h3", "h4", "h5", "h6",
                      "ul", "ol", "li", "strong", "em", "a", "blockquote",
                      "table", "thead", "tbody", "tr", "th", "td", "hr", "br",
                      "img", "figure", "figcaption", "sup", "sub", "section",
                      "div", "span", "abbr", "dl", "dt", "dd"],
                attributes={"a": ["href", "title", "id", "class"],
                            "img": ["src", "alt", "title"],
                            "section": ["id"],
                            "div": ["id", "class"],
                            "li": ["id"],
                            "span": ["class"]},
                protocols=["http", "https", "mailto"],
                strip=True)
        except Exception:
            # bleach missing/broken: fail closed — never render unsanitized
            # HTML with |safe. Template falls back to plain-text content.
            current_app.logger.warning("Markdown sanitizer unavailable for %s",
                                       stored.name)
            rendered = None
    elif stored.is_editable:
        content = file_service.read_text_content(stored)
    elif stored.index and stored.index.extracted_text:
        # e.g. DOCX: show the extracted text
        content = stored.index.extracted_text
    return render_template("drive/view.html", file=stored,
                           content=content, rendered=rendered,
                           tags=hashtag_service.get_tags(stored.index))


@bp.route("/file/<int:file_id>/edit", methods=["GET", "POST"])
@login_required
def edit(file_id):
    stored = _get_file(file_id)
    _guard_writable(stored)
    if not stored.is_editable:
        abort(400)
    if request.method == "POST":
        content = request.form.get("content", "")
        try:
            file_service.update_file_content(stored, content)
        except ValueError as exc:
            flash(str(exc), "error")
            return render_template("drive/edit.html", file=stored,
                                   content=content)
        _trigger_indexing(stored.id)
        flash("File saved. Re-indexing started.", "success")
        return redirect(url_for("drive.index", folder_id=stored.folder_id))
    content = file_service.read_text_content(stored)
    return render_template("drive/edit.html", file=stored, content=content)


@bp.route("/file/<int:file_id>/reindex", methods=["POST"])
@login_required
def reindex(file_id):
    stored = _get_file(file_id)
    _trigger_indexing(stored.id)
    flash("Re-indexing started.", "success")
    return redirect(url_for("drive.index", folder_id=stored.folder_id))


@bp.route("/file/<int:file_id>/info")
@login_required
def info(file_id):
    stored = _get_file(file_id)
    index = stored.index
    dupes = file_service.find_duplicates(stored)
    return jsonify({
        "id": stored.id,
        "name": stored.name,
        "extension": stored.extension,
        "size": stored.size,
        "mime_type": stored.mime_type,
        "checksum": stored.checksum,
        "created_at": stored.created_at.isoformat() if stored.created_at else None,
        "index_status": index.status if index else "none",
        "caption": index.caption if index else None,
        "word_count": index.word_count if index else None,
        "line_count": index.line_count if index else None,
        "char_count": index.char_count if index else None,
        "duplicates": [
            {"id": d.id, "name": d.name,
             "created_at": d.created_at.isoformat() if d.created_at else None}
            for d in dupes
        ],
        "is_image": stored.is_image,
        "is_editable": stored.is_editable,
        "is_readonly": file_service.is_readonly_file(stored),
        "has_thumbnail": file_service.has_thumbnail(stored),
    })


# ---------- Version history ----------

def _get_version(stored, version_id):
    version = db.session.get(FileVersion, version_id)
    if not version or version.file_id != stored.id:
        abort(404)
    return version


def _version_text(version, max_chars=200_000):
    with open(file_service.version_path(version),
              encoding="utf-8", errors="replace") as fh:
        return fh.read(max_chars)


def _diff_lines(old_text, new_text, old_label, new_label):
    return list(difflib.unified_diff(
        old_text.splitlines(), new_text.splitlines(),
        fromfile=old_label, tofile=new_label, lineterm=""))


@bp.route("/file/<int:file_id>/history/<int:version_id>/download")
@login_required
def version_download(file_id, version_id):
    stored = _get_file(file_id)
    version = _get_version(stored, version_id)
    stem = stored.name.rsplit(".", 1)[0] if "." in stored.name else stored.name
    download_name = (f"{stem}.v{version.version}.{stored.extension}"
                     if stored.extension else f"{stem}.v{version.version}")
    return send_file(file_service.version_path(version), as_attachment=True,
                     download_name=download_name)


@bp.route("/file/<int:file_id>/history/<int:version_id>/diff")
@login_required
def version_diff(file_id, version_id):
    """Unified diff of a past version against the current content (text only)."""
    stored = _get_file(file_id)
    if not stored.is_editable:
        abort(400)
    version = _get_version(stored, version_id)
    diff = _diff_lines(_version_text(version),
                       file_service.read_text_content(stored),
                       f"v{version.version}", "current")
    return render_template("drive/diff.html", file=stored, version=version,
                           diff=diff, title=f"v{version.version} → current")


@bp.route("/file/<int:file_id>/history/<int:version_id>/restore", methods=["POST"])
@login_required
def version_restore(file_id, version_id):
    """Roll a text file back to a past version (current state is snapshotted)."""
    stored = _get_file(file_id)
    _guard_writable(stored)
    if not stored.is_editable:
        abort(400)
    version = _get_version(stored, version_id)
    file_service.restore_version(stored, version)
    _trigger_indexing(stored.id)
    flash(f'"{stored.name}" restored to v{version.version} — the previous '
          "state was kept in the history.", "success")
    return redirect(url_for("drive.view", file_id=stored.id))


# ---------- AI-assisted merge (with user review) ----------

MERGE_TEXT_LIMIT = 20_000


def _get_merge_pair(file_id, other_id):
    stored = _get_file(file_id)
    other = _get_file(other_id)
    _guard_writable(stored)
    _guard_writable(other)
    if other.id == stored.id:
        abort(400)
    if not (stored.is_editable and other.is_editable):
        abort(400)
    return stored, other


@bp.route("/file/<int:file_id>/merge/<int:other_id>")
@login_required
def merge_review(file_id, other_id):
    stored, other = _get_merge_pair(file_id, other_id)
    return render_template("drive/merge.html", file=stored, other=other,
                           content=file_service.read_text_content(stored),
                           other_content=file_service.read_text_content(other))


@bp.route("/file/<int:file_id>/merge/<int:other_id>/ai", methods=["POST"])
@login_required
def merge_ai(file_id, other_id):
    """Ask the AI for a merged version of both texts (nothing is saved yet)."""
    stored, other = _get_merge_pair(file_id, other_id)
    if not ai_service.is_enabled(current_user):
        return jsonify({"ok": False,
                        "message": "AI is not configured. Add a connection in AI Settings."}), 400
    text_a = file_service.read_text_content(stored, MERGE_TEXT_LIMIT)
    text_b = file_service.read_text_content(other, MERGE_TEXT_LIMIT)
    messages = [
        {"role": "system", "content":
         "You merge two versions of a document into one coherent text. "
         "Keep all unique information from both, resolve overlaps, and output "
         "ONLY the merged document content — no commentary, no code fences."},
        {"role": "user", "content":
         f"Merge these two files into one.\n\n"
         f"=== FILE A: {stored.name} ===\n{text_a}\n\n"
         f"=== FILE B: {other.name} ===\n{text_b}"},
    ]
    try:
        reply = ai_service.chat_completion(
            messages, config=ai_service.config_for(current_user))
    except ai_service.AIError as exc:
        return jsonify({"ok": False, "message": str(exc)}), 502
    return jsonify({"ok": True, "merged": reply.get("content", "")})


@bp.route("/file/<int:file_id>/merge/<int:other_id>/preview", methods=["POST"])
@login_required
def merge_preview(file_id, other_id):
    """Unified diff of the current content vs a proposed merge (JSON)."""
    stored, other = _get_merge_pair(file_id, other_id)
    data = request.get_json(silent=True) or {}
    proposal = data.get("content", "")
    diff = _diff_lines(file_service.read_text_content(stored), proposal,
                       "current", "merged proposal")
    return jsonify({"ok": True, "diff": diff})


@bp.route("/file/<int:file_id>/merge/<int:other_id>/accept", methods=["POST"])
@login_required
def merge_accept(file_id, other_id):
    """Save the reviewed merge as the file's content (history is kept)."""
    stored, other = _get_merge_pair(file_id, other_id)
    content = request.form.get("content", "")
    file_service.update_file_content(stored, content, source="merge",
                                     note=f"Merged with '{other.name}'")
    _trigger_indexing(stored.id)
    if request.form.get("delete_other"):
        file_service.delete_file(other)
        flash(f'Merged — "{other.name}" was moved to the trash.', "success")
    else:
        flash("Merged — both files kept, history preserved.", "success")
    return redirect(url_for("drive.view", file_id=stored.id))


@bp.route("/folder/create", methods=["POST"])
@login_required
def create_folder():
    drive = drive_service.get_current_drive(current_user)
    if drive.is_synced:
        flash("Synced drives are read-only — folders mirror the real folder.",
              "error")
        return redirect(url_for("drive.index"))
    name = request.form.get("name", "").strip().replace("/", "").replace("\\", "")[:255]
    parent_id = request.form.get("parent_id", type=int)
    parent = _get_owned(Folder, parent_id) if parent_id else None
    if parent is not None and parent.drive_id != drive.id:
        abort(400, "Parent folder is in a different drive.")
    if not name:
        flash("Folder name cannot be empty.", "error")
    else:
        db.session.add(Folder(name=name, parent_id=parent.id if parent else None,
                              user_id=current_user.id, drive_id=drive.id))
        db.session.commit()
        flash("Folder created.", "success")
    return redirect(url_for("drive.index", folder_id=parent.id if parent else None))


@bp.route("/selection/delete", methods=["POST"])
@login_required
def delete_selection():
    deleted = 0
    for fid in _id_list("file_ids"):
        stored = (StoredFile.query
                  .filter_by(id=fid, user_id=current_user.id)
                  .filter(StoredFile.deleted_at.is_(None),
                          StoredFile.source_path.is_(None))  # synced = read-only
                  .first())
        if stored:
            file_service.delete_file(stored)
            deleted += 1
    for fid in _id_list("folder_ids"):
        folder = Folder.query.filter_by(id=fid, user_id=current_user.id).first()
        if folder and not (folder.drive and folder.drive.is_synced):
            _delete_folder_recursive(folder)
            deleted += 1
    db.session.commit()
    return jsonify({"ok": True, "deleted": deleted})


@bp.route("/selection/move", methods=["POST"])
@login_required
def move_selection():
    from app.services import file_service as _fs
    folder_ids = _id_list("folder_ids")
    file_ids = _id_list("file_ids")
    if "dest_drive_id" in request.form:
        # Cross-drive paste (or explicit same-drive paste): destination is
        # the given drive (empty = root) plus an optional folder there.
        drive_id = request.form.get("dest_drive_id", type=int)
        dest_id = request.form.get("dest", type=int)
        drive = None
        if drive_id:
            drive = Drive.query.filter_by(id=drive_id,
                                          user_id=current_user.id).first()
            if drive is None:
                return jsonify({"ok": False,
                                "error": "Drive not found."}), 404
            if drive.is_readonly:
                return jsonify({"ok": False,
                                "error": "Synced drives are read-only."}), 400
        dest = None
        if dest_id:
            dest = Folder.query.filter_by(
                id=dest_id, user_id=current_user.id).first()
            if dest is None:
                return jsonify({"ok": False,
                                "error": "Folder not found."}), 404
            if drive is not None and dest.drive_id != drive.id:
                return jsonify({"ok": False,
                                "error": "Folder not found."}), 404
        moved, skipped = _move_to_drive(
            file_ids, folder_ids, drive, dest, _fs, current_user)
        db.session.commit()
        return jsonify({"ok": True, "moved": moved, "skipped": skipped})
    dest_id = request.form.get("dest", type=int)
    dest = None
    if dest_id:
        dest = _get_owned(Folder, dest_id)
        if dest.drive and dest.drive.is_readonly:
            return jsonify({"ok": False,
                            "error": "Synced drives are read-only."}), 400
    moved = 0
    skipped = 0
    for fid in file_ids:
        stored = (StoredFile.query
                  .filter_by(id=fid, user_id=current_user.id)
                  .filter(StoredFile.deleted_at.is_(None))
                  .first())
        if not stored:
            continue
        _, error = _fs.move_file_to_drive(
            current_user, stored.id, stored.drive_id,
            dest.id if dest else None)
        if error:
            skipped += 1
        else:
            moved += 1
    for fid in folder_ids:
        folder = Folder.query.filter_by(id=fid, user_id=current_user.id).first()
        if not folder or (folder.drive and folder.drive.is_readonly):
            skipped += 1
            continue
        # Guard: cannot move a folder into itself or one of its descendants.
        if dest and (dest.id == folder.id or _is_descendant(dest, folder)):
            skipped += 1
            continue
        _, error = _fs.move_folder(
            current_user, folder.id, folder.drive_id,
            dest.id if dest else None)
        if error:
            skipped += 1
        else:
            moved += 1
    db.session.commit()
    return jsonify({"ok": True, "moved": moved, "skipped": skipped})


def _move_to_drive(file_ids, folder_ids, drive, dest, file_service, user):
    """Cross-drive move used by /selection/move with dest_drive_id."""
    from app.models import Folder as _Folder
    drive_id = drive.id if drive else None
    moved, skipped = 0, 0
    for fid in file_ids:
        stored = (StoredFile.query
                  .filter_by(id=fid, user_id=user.id)
                  .filter(StoredFile.deleted_at.is_(None))
                  .first())
        if not stored or file_service.is_readonly_file(stored):
            skipped += 1
            continue
        _, error = file_service.move_file_to_drive(
            user, stored.id, drive_id,
            dest.id if dest else None)
        if error:
            skipped += 1
        else:
            moved += 1
    for fid in folder_ids:
        folder = _Folder.query.filter_by(id=fid, user_id=user.id).first()
        if not folder or (folder.drive and folder.drive.is_readonly):
            skipped += 1
            continue
        if dest and (dest.id == folder.id
                     or file_service._is_descendant(dest, folder)):
            skipped += 1
            continue
        _, error = file_service.move_folder(
            user, folder.id, drive_id, dest.id if dest else None)
        if error:
            skipped += 1
        else:
            moved += 1
    return moved, skipped


@bp.route("/selection/copy", methods=["POST"])
@login_required
def copy_selection():
    """Copy files/folders to another drive (paste-as-copy). Empty = root."""
    from app.services import file_service as _fs
    drive_id = request.form.get("dest_drive_id", type=int)
    folder_id = request.form.get("dest_folder_id", type=int)
    drive = None
    if drive_id:
        drive = Drive.query.filter_by(id=drive_id,
                                      user_id=current_user.id).first()
        if drive is None:
            return jsonify({"ok": False, "error": "Drive not found."}), 404
        if drive.is_readonly:
            return jsonify({"ok": False,
                            "error": "Synced drives are read-only."}), 400
    folder = None
    if folder_id:
        folder = Folder.query.filter_by(
            id=folder_id, user_id=current_user.id).first()
        if folder is None:
            return jsonify({"ok": False,
                            "error": "Folder not found."}), 404
        if drive is not None and folder.drive_id != drive.id:
            return jsonify({"ok": False,
                            "error": "Folder not found."}), 404
    if folder is not None and folder.drive is not None \
            and folder.drive.is_readonly:
        return jsonify({"ok": False,
                        "error": "Synced drives are read-only."}), 400
    dest_drive_id = drive.id if drive else (
        folder.drive_id if folder else None)
    copied, skipped = 0, 0
    for fid in _id_list("file_ids"):
        stored = (StoredFile.query
                  .filter_by(id=fid, user_id=current_user.id)
                  .filter(StoredFile.deleted_at.is_(None))
                  .first())
        if not stored or _fs.is_readonly_file(stored):
            skipped += 1
            continue
        _, error = _fs.copy_file_to_drive(
            current_user, stored.id, dest_drive_id,
            folder.id if folder else None)
        if error:
            skipped += 1
        else:
            copied += 1
    for fid in _id_list("folder_ids"):
        folder_src = Folder.query.filter_by(
            id=fid, user_id=current_user.id).first()
        if not folder_src or (folder_src.drive and
                              folder_src.drive.is_readonly):
            skipped += 1
            continue
        _, error = _fs.copy_folder(
            current_user, folder_src.id, dest_drive_id,
            folder.id if folder else None)
        if error:
            skipped += 1
        else:
            copied += 1
    return jsonify({"ok": True, "copied": copied, "skipped": skipped})


@bp.route("/folder/<int:folder_id>/delete", methods=["POST"])
@login_required
def delete_folder(folder_id):
    folder = _get_owned(Folder, folder_id)
    if folder.drive and folder.drive.is_readonly:
        abort(400, "Synced drives are read-only.")
    parent_id = folder.parent_id
    _delete_folder_recursive(folder)
    db.session.commit()
    flash("Folder and its contents deleted.", "success")
    return redirect(url_for("drive.index", folder_id=parent_id))
