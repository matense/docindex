import threading
import time
from datetime import timedelta

from flask import current_app
from sqlalchemy.exc import OperationalError

from ..extensions import db
from ..models import FileIndex, IndexJob, StoredFile, utcnow
from . import ai_service, file_service, search_service

MAX_TEXT_CHARS = 500_000
MAX_JOB_ATTEMPTS = 3

# Module-registered text extractors: extension -> fn(stored_file) -> str.
# Consulted before the built-in dispatch, so modules can make their own
# file types (e.g. notebooks) searchable through the normal pipeline.
_EXTRACTORS = {}


def register_extractor(extension, fn):
    """Register a text extractor for a file extension (used by modules)."""
    _EXTRACTORS[extension.lower().lstrip(".")] = fn


def extract_text(stored_file):
    """Extract searchable text from a file based on its extension.

    Never raises for the built-in types: a mislabeled or corrupt file falls
    back to format sniffing, then plain text, then "" — one weird file must
    not fail the whole index (synced folders contain anything, e.g. test
    fixtures inside a venv)."""
    ext = stored_file.extension
    path = file_service.file_path(stored_file)

    if ext in _EXTRACTORS:
        return _EXTRACTORS[ext](stored_file)[:MAX_TEXT_CHARS]
    try:
        return _dispatch_builtin(ext, path, stored_file)
    except Exception as exc:
        # Not a warning: synced folders legitimately contain odd files (test
        # fixtures, renamed files) and the fallback handles them — a warning
        # here would flood the user's error log with non-errors.
        current_app.logger.info(
            ".%s extractor failed for %r (%s: %s) — trying fallbacks",
            ext, stored_file.name, type(exc).__name__, exc)
        return _fallback_extract(path, ext)


def _dispatch_builtin(ext, path, stored_file):
    if ext == "pdf":
        return _extract_pdf(path)
    if ext == "docx":
        return _extract_docx(path)
    if ext in ("xlsx", "xlsm"):
        return _extract_xlsx(path)
    if ext == "xls":
        return _extract_xls(path)
    if ext in current_app.config["EDITABLE_EXTENSIONS"]:
        return file_service.read_text_content(stored_file, max_chars=MAX_TEXT_CHARS)
    if stored_file.is_image:
        return _extract_image_ocr(path)
    return ""


_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"  # old MS Office compound doc


def _magic(path, n=8):
    try:
        with open(path, "rb") as fh:
            return fh.read(n)
    except OSError:
        return b""


def _fallback_extract(path, ext):
    """Best-effort text for a file whose extension lies (or that is mildly
    corrupt): sniff the real format, then read it as plain text when it is
    not binary, else give up with "" instead of failing the index."""
    head = _magic(path)
    try:
        if head.startswith(_OLE2_MAGIC) and ext in ("xlsx", "xlsm"):
            # An old-format workbook saved with a modern extension.
            return _extract_xls(path)
        if head.startswith(b"PK\x03\x04") and ext == "xls":
            # Actually a modern workbook.
            return _extract_xlsx(path)
        if head.startswith(b"%PDF") and ext != "pdf":
            return _extract_pdf(path)
        if b"\x00" not in _magic(path, 8192):
            # CSV/JSON/log/etc. renamed to .xlsx & friends — index the text.
            with open(path, encoding="utf-8", errors="replace") as fh:
                return fh.read(MAX_TEXT_CHARS)
    except Exception:
        current_app.logger.info("Fallback extraction failed for %s",
                                path, exc_info=True)
    return ""


def _extract_pdf(path):
    import pdfplumber

    parts = []
    with pdfplumber.open(path) as pdf:
        for page in pdf.pages:
            text = page.extract_text() or ""
            parts.append(text)
            for table in page.extract_tables() or []:
                for row in table:
                    parts.append(" | ".join(cell or "" for cell in row))
            if sum(len(p) for p in parts) > MAX_TEXT_CHARS:
                break
    return "\n".join(parts)[:MAX_TEXT_CHARS]


def _extract_docx(path):
    import docx

    document = docx.Document(path)
    parts = [p.text for p in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            parts.append(" | ".join(cell.text for cell in row.cells))
    return "\n".join(parts)[:MAX_TEXT_CHARS]


def _stringify_cell(value):
    if value is None:
        return ""
    return str(value)


def _flatten_sheet_rows(name, rows):
    """One text block per sheet: 'Sheet: <name>' header, rows joined with
    ' | ', empty rows skipped. `rows` is an iterable of cell-value rows."""
    parts = [f"Sheet: {name}"]
    for row in rows:
        line = " | ".join(_stringify_cell(c) for c in row).strip(" |")
        if line:
            parts.append(line)
        if sum(len(p) for p in parts) > MAX_TEXT_CHARS:
            break
    return "\n".join(parts)


def _extract_xlsx(path):
    import openpyxl

    # read_only: streams rows (low memory); data_only: cached values instead
    # of formulas.
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        parts = [_flatten_sheet_rows(ws.title, ws.iter_rows(values_only=True))
                 for ws in wb.worksheets]
    finally:
        wb.close()
    return "\n\n".join(parts)[:MAX_TEXT_CHARS]


def _extract_xls(path):
    import xlrd

    wb = xlrd.open_workbook(path)
    parts = [_flatten_sheet_rows(sheet.name, sheet.get_rows())
             for sheet in wb.sheets()]
    return "\n\n".join(parts)[:MAX_TEXT_CHARS]


_tesseract_missing_logged = False


def _tesseract_available():
    """Check once whether the tesseract binary is on PATH."""
    global _tesseract_missing_logged
    import shutil
    available = shutil.which("tesseract") is not None
    if not available and not _tesseract_missing_logged:
        _tesseract_missing_logged = True
        current_app.logger.info(
            "Tesseract not found on PATH — image OCR is disabled. "
            "Images will rely on AI captions (if an AI connection exists). "
            "Install tesseract to enable OCR.")
    return available


def _extract_image_ocr(path):
    from PIL import Image

    if not _tesseract_available():
        return ""
    import pytesseract

    langs = current_app.config.get("TESSERACT_LANGS", "eng")
    with Image.open(path) as img:
        text = pytesseract.image_to_string(img, lang=langs)
    return (text or "")[:MAX_TEXT_CHARS]


def ocr_image(path):
    """Public OCR helper (automation's Extract-text node): the image's
    text, or "" when tesseract is unavailable."""
    return _extract_image_ocr(path)


def ocr_available():
    """Whether the tesseract binary is on PATH (OCR possible at all)."""
    return _tesseract_available()


def index_file(file_id, app=None):
    """Index a single file: text extraction + AI caption for images."""
    app = app or current_app._get_current_object()
    with app.app_context():
        stored = db.session.get(StoredFile, file_id)
        if not stored:
            return
        index = stored.index or FileIndex(file_id=stored.id)
        if index.id is None:
            db.session.add(index)

        try:
            # OCR is best-effort for images: when tesseract is unavailable the
            # AI caption below still makes the image searchable.
            ocr_error = None
            try:
                text = extract_text(stored)
            except Exception as exc:  # noqa: BLE001
                if not stored.is_image:
                    raise
                ocr_error = exc
                text = ""
                app.logger.warning("OCR failed for image %s: %s", file_id, exc)

            caption = None
            ai_cfg = ai_service.config_for(stored.owner)
            # Synced drives can turn AI captions off (drive setting).
            captions_on = stored.drive.captions_enabled if stored.drive else True
            if stored.is_image and captions_on and ai_cfg["enabled"] and ai_cfg["base_url"]:
                try:
                    caption = ai_service.caption_image(
                        file_service.file_path(stored), config=ai_cfg,
                        user=stored.owner)
                except Exception as exc:  # noqa: BLE001 - AI backend down etc.
                    # A caption outage must not fail the file's index: the
                    # OCR text (if any) still goes in and the image stays
                    # findable by name; reindexing retries the caption.
                    app.logger.warning(
                        "AI caption failed for image %s: %s", file_id, exc)

            if stored.is_image and ocr_error and not caption:
                raise ocr_error  # neither OCR nor AI caption produced anything

            index.extracted_text = text or None
            index.caption = caption or None
            # Content statistics (words/lines/chars) for the user to inspect
            stats_source = text or caption or ""
            index.char_count = len(stats_source) if stats_source else None
            index.word_count = len(stats_source.split()) if stats_source else None
            index.line_count = (stats_source.count("\n") + 1) if stats_source else None
            index.status = "ok"
            index.error = None
        except Exception as exc:  # noqa: BLE001 - record any extraction failure
            app.logger.exception("Indexing failed for file %s", file_id)
            index.status = "error"
            index.error = str(exc)[:1000]

        from ..models import utcnow
        from .db_locks import index_write

        index.indexed_at = utcnow()
        # Index writes are serialized process-wide (single SQLite writer):
        # extraction above stays parallel, only this commit-sized tail
        # takes the lock.
        with index_write():
            db.session.commit()
            # Re-check on a fresh read: the file/drive may have been
            # removed by a concurrent delete while extraction ran. A
            # fresh query (not the identity map, which may hold a stale
            # copy) sees the committed truth on this very connection —
            # no second Session involved (under single-connection pools
            # a second Session shares this transaction and its close()
            # would roll back our own writes).
            alive = (db.session.query(StoredFile.id)
                     .filter(StoredFile.id == file_id).first())
            if alive is None:
                # Undo our own writes; leave no orphan idx rows behind.
                db.session.query(FileIndex).filter(
                    FileIndex.file_id == file_id).delete(
                    synchronize_session=False)
                search_service.fts_delete(file_id, commit=False)
                db.session.commit()
                return
            # Keep the FTS5 search index in sync (no-op when FTS5 is unavailable).
            search_service.fts_upsert(stored.id)
            # Embed for semantic search (no-op when embeddings are off; skips
            # unchanged chunks). Covers every path through here: queue drainers,
            # synchronous uploads/reindexes and direct calls.
            _embed_if_enabled(app, stored)


# --------------------------------------------------------------------------
# Persistent index queue (index_jobs table)
#
# Uploads, edits, reindexes and folder syncs all enqueue jobs here instead of
# spawning ad-hoc threads. Jobs survive restarts: on startup, jobs left in
# "running" by a crash go back to "pending" and drainers resume the work.
# Failures are retried up to MAX_JOB_ATTEMPTS times, then marked "error"
# (the file's index badge shows the error too — nothing is silently lost).
# --------------------------------------------------------------------------

_claim_lock = threading.Lock()     # makes job claiming atomic (single process)
_workers_lock = threading.Lock()
_drainers_running = 0
_queue_paused = False


def enqueue_index(file_ids):
    """Persist pending jobs for the given files (deduped, skips missing or
    trashed files). Returns how many jobs were created."""
    ids = list(dict.fromkeys(file_ids))
    if not ids:
        return 0
    present = {f.id for f in StoredFile.query.filter(
        StoredFile.id.in_(ids),
        StoredFile.deleted_at.is_(None)).all()}
    busy = {j.file_id for j in IndexJob.query.filter(
        IndexJob.file_id.in_(ids),
        IndexJob.status.in_(("pending", "running"))).all()}
    created = 0
    for fid in ids:
        if fid not in present or fid in busy:
            continue
        db.session.add(IndexJob(file_id=fid, status="pending"))
        created += 1
    db.session.commit()
    return created


def _claim_next_job():
    """Atomically claim the oldest pending job; returns the job id or None.

    Retries transient 'database is locked' with backoff — concurrent web
    requests + drainers contend on SQLite's single writer.
    """
    for attempt in range(5):
        try:
            with _claim_lock:
                job = (IndexJob.query.filter_by(status="pending")
                       .order_by(IndexJob.id).first())
                if not job:
                    return None
                job.status = "running"
                job.attempts += 1
                db.session.commit()
                return job.id
        except OperationalError as exc:
            db.session.rollback()
            if "locked" not in str(exc).lower() or attempt == 4:
                raise
            time.sleep(0.1 * (attempt + 1))
    return None


def _commit_quiet(app, what):
    """Commit, tolerating transient SQLite locks; returns True on success."""
    try:
        db.session.commit()
        return True
    except OperationalError as exc:  # e.g. 'database is locked'
        app.logger.warning("Index queue: commit of %s failed: %s", what, exc)
        db.session.rollback()
        return False


def _process_job(app, job_id):
    """Process one claimed job. A failure (extraction error or a transient
    DB lock) never propagates: the job goes back to pending while attempts
    remain, then to error — the drainer thread keeps working."""
    job = db.session.get(IndexJob, job_id)
    stored = db.session.get(StoredFile, job.file_id)
    if not stored or stored.deleted_at is not None:
        job.status = "done"  # file gone/trashed: nothing to do
        db.session.commit()
        return
    try:
        index_file(stored.id, app)
    except Exception as exc:  # noqa: BLE001 - e.g. sqlite 'database is locked'
        db.session.rollback()
        app.logger.warning("Index job %s failed attempt %s: %s",
                           job_id, job.attempts, exc)
        job = db.session.get(IndexJob, job_id)
        job.error = str(exc)[:1000]
        job.status = ("pending" if job.attempts < MAX_JOB_ATTEMPTS
                      else "error")
        _commit_quiet(app, f"job {job_id} retry state")
        time.sleep(1)  # small backoff before the retry is claimed
        return
    db.session.expire_all()  # index_file committed in its own context
    index = db.session.get(StoredFile, stored.id).index
    if index and index.status == "ok":
        job.status = "done"
        job.error = None
    else:
        job.error = (index.error if index else "indexing failed")
        # Retry while attempts remain; final failure stays visible.
        job.status = ("pending" if job.attempts < MAX_JOB_ATTEMPTS
                      else "error")
    db.session.commit()


def _embed_if_enabled(app, stored):
    """Embed a freshly indexed file for semantic search (best-effort).

    Runs inside the index worker: unchanged chunks are skipped by text
    hash, and any failure only skips embeddings — the text index stands.
    """
    try:
        from . import embedding_service
        if embedding_service.embeddings_available():
            embedding_service.embed_file(stored)
    except Exception:  # noqa: BLE001 - embeddings never break indexing
        app.logger.warning("Embedding failed for file %s", stored.id,
                           exc_info=True)
        db.session.rollback()


def _drain(app):
    with app.app_context():
        while not _queue_paused:
            try:
                job_id = _claim_next_job()
            except Exception:  # noqa: BLE001 - keep the drainer alive
                app.logger.exception("Index queue: failed to claim a job")
                db.session.rollback()
                time.sleep(5)
                continue
            if job_id is None:
                return
            try:
                _process_job(app, job_id)
            except Exception:  # noqa: BLE001 - last-resort guard
                app.logger.exception("Index job %s crashed", job_id)
                db.session.rollback()
                time.sleep(1)


def _drainer_entry(app):
    global _drainers_running
    try:
        _drain(app)
    except Exception:  # noqa: BLE001 - a drainer must never kill the app
        app.logger.exception("Index queue drainer crashed")
    finally:
        with _workers_lock:
            _drainers_running -= 1


def ensure_workers(n=1, app=None):
    """Spawn up to n drainer threads (clamped to 8) to work the queue."""
    global _drainers_running
    if _queue_paused:
        return
    app = app or current_app._get_current_object()
    want = min(max(1, int(n or 1)), 8)
    with _workers_lock:
        spawn = max(0, want - _drainers_running)
        _drainers_running += spawn
    for _ in range(spawn):
        threading.Thread(target=_drainer_entry, args=(app,), daemon=True).start()


def pause_queue():
    """Stop drainers from claiming new jobs. Pending jobs stay in the DB."""
    global _queue_paused
    _queue_paused = True


def resume_queue(app=None):
    """Clear the pause flag and spin drainers back up."""
    global _queue_paused
    _queue_paused = False
    app = app or current_app._get_current_object()
    ensure_workers(app.config.get("INDEX_WORKERS", 2), app)


def queue_paused():
    return _queue_paused


def get_queue_status(user):
    """Per-user queue view for the profile card: counts, progress, running
    file names and the global paused flag."""
    base = (IndexJob.query
            .join(StoredFile, StoredFile.id == IndexJob.file_id)
            .filter(StoredFile.user_id == user.id))
    counts = {"pending": 0, "running": 0, "done": 0, "error": 0}
    for status, n in (base.with_entities(IndexJob.status, db.func.count())
                      .group_by(IndexJob.status).all()):
        counts[status] = n
    running_files = [name for (name,) in
                     (base.filter(IndexJob.status == "running")
                      .with_entities(StoredFile.name).limit(5).all())]
    total = sum(counts.values())
    processed = counts["done"] + counts["error"]
    return {
        "paused": _queue_paused,
        "counts": counts,
        "running_files": running_files,
        "active": counts["pending"] + counts["running"],
        "processed": processed,
        "total": total,
        "percent": round(100 * processed / total) if total else 100,
    }


def recover_interrupted(app):
    """Startup recovery: requeue jobs a crash left "running", purge finished
    jobs older than 24h, and spin drainers if work remains."""
    with app.app_context():
        try:
            stale = IndexJob.query.filter_by(status="running")
            stale.update({"status": "pending"}, synchronize_session=False)
            cutoff = utcnow() - timedelta(hours=24)
            (IndexJob.query
             .filter(IndexJob.status.in_(("done", "error")),
                     IndexJob.updated_at < cutoff)
             .delete(synchronize_session=False))
            db.session.commit()
            pending = IndexJob.query.filter_by(status="pending").count()
        except OperationalError as exc:
            # Fresh database before migrations: index_jobs does not exist yet.
            # The startup auto-upgrade creates it; nothing to recover.
            if "no such table" in str(exc).lower():
                db.session.rollback()
                app.logger.info("Index queue recovery skipped (tables not "
                                "created yet).")
                return
            raise
    if pending and app.config.get("INDEX_ASYNC", True):
        # INDEX_ASYNC=False (tests): no real threads — pending jobs are
        # processed inline by the callers instead.
        ensure_workers(app.config.get("INDEX_WORKERS", 2), app)


def run_pending_inline():
    """Process every pending job in the current thread (tests /
    INDEX_ASYNC=False)."""
    while True:
        job_id = _claim_next_job()
        if job_id is None:
            return
        job = db.session.get(IndexJob, job_id)
        stored = db.session.get(StoredFile, job.file_id)
        if not stored or stored.deleted_at is not None:
            job.status = "done"
            db.session.commit()
            continue
        index_file(stored.id)
        db.session.expire_all()
        index = db.session.get(StoredFile, stored.id).index
        if index and index.status == "ok":
            job.status = "done"
            job.error = None
        else:
            job.error = (index.error if index else "indexing failed")
            job.status = ("pending" if job.attempts < MAX_JOB_ATTEMPTS
                          else "error")
            db.session.commit()
            if job.status == "pending":
                continue  # retry immediately in inline mode
        db.session.commit()
