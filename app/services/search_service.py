import re

from flask import current_app
from markupsafe import Markup, escape
from sqlalchemy import or_
from sqlalchemy import text as sql_text
from sqlalchemy.orm import selectinload

from ..extensions import db
from ..models import FileIndex, StoredFile
from . import hashtag_service
from .db_locks import serialized

SNIPPET_RADIUS = 120
MAX_RESULTS = 50


# --------------------------------------------------------------------------
# FTS5 index (file_fts virtual table; rowid = files.id)
# --------------------------------------------------------------------------

_fts_ready = None  # WeakKeyDictionary engine -> bool, initialized lazily


def fts_available():
    """True when SQLite FTS5 is usable and SEARCH_FTS is on.

    Probed once per engine (each app/test gets its own): the probe also
    creates the file_fts table in the attached index db (`idx` schema)
    when missing (IF NOT EXISTS), so databases built with db.create_all()
    (no migrations) get it too.
    """
    global _fts_ready
    if not current_app.config.get("SEARCH_FTS", True):
        return False
    if _fts_ready is None:
        import weakref
        _fts_ready = weakref.WeakKeyDictionary()
    engine = db.engine
    ready = _fts_ready.get(engine)
    if ready is None:
        try:
            with engine.begin() as conn:
                conn.execute(sql_text(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS idx.file_fts "
                    "USING fts5(name, text, caption, tags)"))
            ready = True
        except Exception:  # noqa: BLE001 - any failure means: no FTS5
            ready = False
        _fts_ready[engine] = ready
    return ready


@serialized
def fts_upsert(file_id, commit=True):
    """Refresh a file's FTS row from files/file_index. No-op without FTS5."""
    if not fts_available():
        return
    stored = db.session.get(StoredFile, file_id)
    if not stored or stored.deleted_at is not None:
        fts_delete(file_id, commit=commit)
        return
    index = stored.index
    db.session.execute(sql_text(
        "INSERT OR REPLACE INTO idx.file_fts(rowid, name, text, caption, tags) "
        "VALUES (:id, :name, :text, :caption, :tags)"),
        {"id": stored.id, "name": stored.name,
         "text": (index.extracted_text if index else "") or "",
         "caption": (index.caption if index else "") or "",
         "tags": (index.hashtags if index else "") or ""})
    if commit:
        db.session.commit()
    else:
        db.session.flush()


@serialized
def fts_delete(file_id, commit=True):
    if not fts_available():
        return
    db.session.execute(sql_text("DELETE FROM idx.file_fts WHERE rowid = :id"),
                       {"id": file_id})
    if commit:
        db.session.commit()
    else:
        db.session.flush()


_FTS_BATCH = 500  # keep well under SQLite's bound-variable limit


@serialized
def fts_delete_many(file_ids, commit=True):
    """Delete many FTS rows in one go (batched — SQLite caps the number of
    bound variables per statement). No-op without FTS5."""
    if not fts_available():
        return
    ids = list(file_ids)
    for i in range(0, len(ids), _FTS_BATCH):
        chunk = ids[i:i + _FTS_BATCH]
        db.session.execute(sql_text(
            "DELETE FROM idx.file_fts WHERE rowid IN "
            "(" + ", ".join(str(int(fid)) for fid in chunk) + ")"))
    if commit:
        db.session.commit()
    else:
        db.session.flush()


@serialized
def fts_rebuild():
    """Drop and repopulate the whole FTS index from file_index (the source
    of truth). Returns the number of indexed rows."""
    if not fts_available():
        return 0
    db.session.execute(sql_text("DELETE FROM idx.file_fts"))
    db.session.execute(sql_text(
        "INSERT INTO idx.file_fts(rowid, name, text, caption, tags) "
        "SELECT f.id, f.name, "
        "       COALESCE(fi.extracted_text, ''), "
        "       COALESCE(fi.caption, ''), "
        "       COALESCE(fi.hashtags, '') "
        "FROM files f LEFT JOIN idx.file_index fi ON fi.file_id = f.id "
        "WHERE f.deleted_at IS NULL"))
    db.session.commit()
    return db.session.execute(sql_text("SELECT count(*) FROM idx.file_fts")).scalar()


def _fts_query(terms):
    """Build a safe MATCH expression: each term becomes a quoted prefix."""
    return " AND ".join('"{}"*'.format(t.replace('"', '""')) for t in terms)


def drive_id_list(drive):
    """Normalize a drive scope: None (all drives), one Drive, or a list of
    Drives (multi-drive $ mentions / background task context). Returns a
    list of drive ids, or None for unscoped."""
    if drive is None:
        return None
    if isinstance(drive, (list, tuple)):
        return [d.id for d in drive if d is not None and hasattr(d, "id")]
    return [drive.id] if hasattr(drive, "id") else None


def _drive_sql(column, drive, params, prefix="did"):
    """WHERE fragment restricting `column` to the scoped drive(s). Returns ''
    when unscoped; matches nothing when the scope list is empty."""
    ids = drive_id_list(drive)
    if ids is None:
        return ""
    if not ids:
        return " AND 1 = 0"  # explicit empty scope: no drives at all
    names = ", ".join(f":{prefix}{i}" for i in range(len(ids)))
    params.update({f"{prefix}{i}": d for i, d in enumerate(ids)})
    return f" AND {column} IN ({names})"


def _fts_candidates(terms, user, drive, limit):
    """file ids matching all terms via FTS5, best BM25 rank first.

    Returns None when the MATCH query fails (odd operator characters) so the
    caller falls back to ILIKE.
    """
    sql = ("SELECT file_fts.rowid AS file_id, "
           "       bm25(file_fts, 0.2, 1.0, 0.6, 0.4) AS rank "
           "FROM idx.file_fts JOIN files ON files.id = file_fts.rowid "
           "WHERE file_fts MATCH :match "
           "  AND files.user_id = :uid AND files.deleted_at IS NULL")
    params = {"match": _fts_query(terms), "uid": user.id}
    sql += _drive_sql("files.drive_id", drive, params)
    sql += " ORDER BY rank LIMIT :lim"
    params["lim"] = max(limit * 4, 50)
    try:
        return db.session.execute(sql_text(sql), params).all()
    except Exception:  # noqa: BLE001 - bad MATCH syntax etc.
        db.session.rollback()
        return None


def _terms(query):
    # Drop pure-operator tokens ("*", '"', "AND", ...) — they have no plain
    # words, would build an invalid MATCH ('"*"*') and match literal '*' in
    # the ILIKE fallback. Lone "*" therefore returns [] (no results) instead
    # of crashing or matching nothing useful.
    return [t for t in re.split(r"\s+", query.strip())
            if t and re.search(r"\w", t)][:8]


def _score(stored_file, index, terms):
    score = 0
    name_l = stored_file.name.lower()
    text_l = ((index.extracted_text if index else None) or "").lower()
    caption_l = ((index.caption if index else None) or "").lower()
    tags_l = ((index.hashtags if index else None) or "").lower()
    for term in terms:
        t = term.lower()
        if t in name_l:
            score += 10
        if t in tags_l:
            score += 7
        if t in caption_l:
            score += 5
        if t in text_l:
            score += 2 + min(text_l.count(t), 10)
    return score


def _highlight(text, terms):
    """Escape `text` and wrap every term occurrence in <mark>. Returns Markup."""
    highlighted = escape(text)
    for term in terms:
        highlighted = Markup(re.sub(
            re.escape(escape(term)),
            lambda m: f"<mark>{m.group(0)}</mark>",
            highlighted,
            flags=re.IGNORECASE,
        ))
    return highlighted


def _make_snippet(text, terms):
    if not text:
        return Markup("")
    text_l = text.lower()
    pos = -1
    for term in terms:
        pos = text_l.find(term.lower())
        if pos != -1:
            break
    if pos == -1:
        return escape(text[: 2 * SNIPPET_RADIUS])
    start = max(0, pos - SNIPPET_RADIUS)
    end = min(len(text), pos + SNIPPET_RADIUS)
    prefix = "&hellip; " if start > 0 else ""
    suffix = " &hellip;" if end < len(text) else ""
    return Markup(prefix + str(_highlight(text[start:end], terms)) + suffix)


def _build_result(stored, terms, extra_score=0.0):
    """Assemble one search result dict (snippet, badges, tags) for a file
    already known to match. `extra_score` is a small tie-breaker (FTS rank)."""
    index = stored.index
    score = _score(stored, index, terms) + extra_score
    text_l = ((index.extracted_text if index else None) or "").lower()
    caption_l = ((index.caption if index else None) or "").lower()
    tags_l = ((index.hashtags if index else None) or "").lower()
    name_l = stored.name.lower()
    terms_l = [t.lower() for t in terms]
    matches = []
    if any(t in name_l for t in terms_l):
        matches.append("name")
    if tags_l and any(t in tags_l for t in terms_l):
        matches.append("tags")
    if caption_l and any(t in caption_l for t in terms_l):
        matches.append("caption")
    if text_l and any(t in text_l for t in terms_l):
        matches.append("content")
    text_source = None
    if index:
        text_source = index.caption or index.extracted_text
    return {
        "file": stored,
        "score": score,
        "snippet": _make_snippet(text_source or stored.name, terms),
        "name_html": _highlight(stored.name, terms),
        "matches": matches,
        "caption": index.caption if index else None,
        "tags": hashtag_service.get_tags(index),
    }


def search_files(query, user, limit=MAX_RESULTS, drive=None):
    """Full-text search over a user's files. Returns list of result dicts.

    Uses the FTS5 index (BM25 ranking, prefix matching) when available and
    falls back to ILIKE scanning otherwise. When `drive` is given, only
    files in that drive are searched.
    """
    terms = _terms(query)
    if not terms:
        return []

    if fts_available():
        rows = _fts_candidates(terms, user, drive, limit)
        if rows is not None:
            rank_by_id = {r.file_id: r.rank for r in rows}
            ids = list(rank_by_id)
            files = (StoredFile.query.options(selectinload(StoredFile.index))
                     .filter(StoredFile.id.in_(ids)).all()
                     if ids else [])
            results = [
                _build_result(f, terms,
                              extra_score=min(-rank_by_id[f.id], 10.0) / 10.0)
                for f in files
            ]
            # Python boosts keep the name>tags>caption>content dominance;
            # the BM25 fraction only breaks ties.
            results.sort(key=lambda r: r["score"], reverse=True)
            return results[:limit]

    # --- ILIKE fallback (also used when FTS5 is unavailable) ---
    conditions = []
    for term in terms:
        like = f"%{term}%"
        conditions.append(StoredFile.name.ilike(like))
        conditions.append(FileIndex.extracted_text.ilike(like))
        conditions.append(FileIndex.caption.ilike(like))
        conditions.append(FileIndex.hashtags.ilike(like))

    q = (StoredFile.query
         .options(selectinload(StoredFile.index))
         .outerjoin(FileIndex, FileIndex.file_id == StoredFile.id)
         .filter(StoredFile.user_id == user.id,
                 StoredFile.deleted_at.is_(None)))
    drive_ids = drive_id_list(drive)
    if drive_ids is not None:
        q = q.filter(StoredFile.drive_id.in_(drive_ids or [-1]))
    rows = q.filter(or_(*conditions)).all()

    results = []
    for stored in rows:
        if _score(stored, stored.index, terms) == 0:
            continue
        results.append(_build_result(stored, terms))

    results.sort(key=lambda r: r["score"], reverse=True)
    return results[:limit]


# --------------------------------------------------------------------------
# Advanced search (agent-oriented): FTS5 syntax, metadata filters, sort and
# pagination. Additive — the UI search above is unchanged.
# --------------------------------------------------------------------------

MAX_ADVANCED_LIMIT = 25

# Quotes, prefixes, column scopes and boolean operators mark a query as raw
# FTS5 syntax; anything else takes the safe term-prefix path used by the UI.
_FTS5_SYNTAX_RE = re.compile(r'"|\*|:|\bAND\b|\bOR\b|\bNOT\b', re.IGNORECASE)

_ADVANCED_SORTS = {
    "relevance": "rank",
    "name": "files.name COLLATE NOCASE",
    "size": "files.size DESC",
    "word_count": "fi.word_count DESC",
    "updated_at": "files.updated_at DESC",
}

_BOOL_WORDS = {"and", "or", "not"}


def _folder_subtree_ids(folder_id, user_id):
    """A folder id plus all its descendant folder ids (iterative, batched)."""
    from ..models import Folder
    ids, frontier = [], [folder_id]
    while frontier:
        ids.extend(frontier)
        frontier = [f.id for f in Folder.query.filter(
            Folder.user_id == user_id,
            Folder.parent_id.in_(frontier)).all()]
    return ids


def _advanced_clauses(user, drive=None, extensions=None, folder_id=None,
                      recursive=False, min_words=None, max_words=None,
                      min_size=None, max_size=None, has_tags=False,
                      has_caption=False, indexed=False):
    """SQL WHERE fragments + params shared by search_advanced/count_files."""
    clauses = ["files.user_id = :uid", "files.deleted_at IS NULL"]
    params = {"uid": user.id}
    drive_ids = drive_id_list(drive)
    if drive_ids is not None:
        if drive_ids:
            clauses.append("files.drive_id IN ("
                           + ", ".join(f":did{i}" for i in range(len(drive_ids)))
                           + ")")
            params.update({f"did{i}": d for i, d in enumerate(drive_ids)})
        else:
            clauses.append("1 = 0")  # explicit empty scope: no drives at all
    if extensions:
        exts = [str(e).lower().lstrip(".") for e in extensions][:20]
        if exts:
            clauses.append("files.extension IN ("
                           + ", ".join(f":ext{i}" for i in range(len(exts)))
                           + ")")
            params.update({f"ext{i}": e for i, e in enumerate(exts)})
    if folder_id is not None:
        ids = (_folder_subtree_ids(folder_id, user.id) if recursive
               else [folder_id])
        clauses.append("files.folder_id IN ("
                       + ", ".join(f":fol{i}" for i in range(len(ids))) + ")")
        params.update({f"fol{i}": fid for i, fid in enumerate(ids)})
    if min_words is not None:
        clauses.append("fi.word_count >= :min_words")
        params["min_words"] = int(min_words)
    if max_words is not None:
        clauses.append("fi.word_count <= :max_words")
        params["max_words"] = int(max_words)
    if min_size is not None:
        clauses.append("files.size >= :min_size")
        params["min_size"] = int(min_size)
    if max_size is not None:
        clauses.append("files.size <= :max_size")
        params["max_size"] = int(max_size)
    if has_tags:
        clauses.append("fi.hashtags IS NOT NULL AND fi.hashtags != ''")
    if has_caption:
        clauses.append("fi.caption IS NOT NULL AND fi.caption != ''")
    if indexed:
        clauses.append("fi.status = 'ok'")
    return " AND ".join(f"({c})" for c in clauses), params


def _plain_terms(query):
    """Plain-word terms extracted from any query (drops FTS5 operators) —
    used for snippets and for the ILIKE fallback."""
    return [t for t in re.findall(r"[\w]+", (query or "").lower())
            if t not in _BOOL_WORDS][:8]


def _advanced_base(user, query, filters):
    """(FROM..WHERE sql, params, terms, used_fts) for the advanced search.

    FTS5 syntax queries go straight to MATCH; plain queries become the safe
    term-prefix AND. Falls back to ILIKE when FTS5 is off or the MATCH is
    rejected by SQLite (bad syntax — the caller keeps working with plain
    terms instead of failing).
    """
    where, params = _advanced_clauses(user, **filters)
    terms = _plain_terms(query)
    # Queries with no plain words (e.g. "*", "", only AND/OR/NOT or column
    # scopes) must never reach FTS MATCH: '*' alone raises
    # "unknown special query" and matching everything via FTS is meaningless.
    # Fall through to the ILIKE path with no LIKE clauses = match-all filters
    # (e.g. count all .csv files).
    if query and fts_available() and terms:
        base = ("FROM idx.file_fts JOIN files ON files.id = file_fts.rowid "
                "LEFT JOIN idx.file_index fi ON fi.file_id = files.id "
                f"WHERE file_fts MATCH :match AND {where}")
        # Raw FTS5 syntax first; if SQLite rejects it, retry with the safe
        # term-prefix query built from the plain words in the query — the
        # caller still gets useful results instead of an error.
        candidates = []
        if _FTS5_SYNTAX_RE.search(query):
            candidates.append(query)
        if terms:
            candidates.append(_fts_query(terms))
        for match in candidates:
            probe = dict(params, match=match)
            try:
                db.session.execute(
                    sql_text(f"SELECT 1 {base} LIMIT 1"), probe).first()
                return base, probe, terms, True
            except Exception:  # noqa: BLE001 - invalid MATCH syntax
                db.session.rollback()
    base = ("FROM files LEFT JOIN idx.file_index fi ON fi.file_id = files.id "
            f"WHERE {where}")
    if query and terms:
        likes = []
        for i, t in enumerate(terms):
            key = f"term{i}"
            params[key] = f"%{t}%"
            likes.append(f"(LOWER(files.name) LIKE LOWER(:{key}) "
                         f"OR LOWER(fi.extracted_text) LIKE LOWER(:{key}) "
                         f"OR LOWER(fi.caption) LIKE LOWER(:{key}) "
                         f"OR LOWER(fi.hashtags) LIKE LOWER(:{key}))")
        base += " AND " + " AND ".join(likes)
    return base, params, terms, False


def _fts_first(base):
    """Pin an FTS-anchored base to the FTS-first join order (COUNT/GROUP BY).

    For unbounded COUNT(*) SQLite picks files-first (``SEARCH files USING
    ix_files_user_id`` then one FTS probe per file: ~5 s on 46k files).
    Rewriting the inner join as CROSS JOIN pins ``file_fts`` as the outer
    loop (rowid lookups per match: a few ms) with identical results.
    No-op for bases without the FTS join (ILIKE fallback) or with an
    unexpected shape (both replacements must match, else unchanged).
    """
    needle = "FROM idx.file_fts JOIN files ON files.id = file_fts.rowid"
    anchor = "WHERE file_fts MATCH :match AND "
    if needle in base and anchor in base:
        base = base.replace(needle, "FROM idx.file_fts CROSS JOIN files", 1)
        base = base.replace(
            anchor, anchor + "files.id = file_fts.rowid AND ", 1)
    return base


def _plain_snippet(text, terms, radius=160):
    """One-line agent snippet around the first term hit: [bracket] markers,
    no HTML, whitespace collapsed."""
    if not text:
        return ""
    flat = " ".join(text.split())
    flat_l = flat.lower()
    pos = -1
    for t in terms or []:
        pos = flat_l.find(t.lower())
        if pos != -1:
            break
    if pos == -1:
        return flat[: 2 * radius]
    start = max(0, pos - radius // 2)
    end = min(len(flat), pos + radius)
    snip = flat[start:end]
    for t in terms or []:
        snip = re.sub(re.escape(t), lambda m: f"[{m.group(0)}]", snip,
                      flags=re.IGNORECASE)
    return ("… " if start else "") + snip + (" …" if end < len(flat) else "")


def search_advanced(user, query=None, *, sort="relevance", offset=0, limit=10,
                    mode="auto", **filters):
    """Agent-oriented search: FTS5 syntax (phrases, AND/OR/NOT, column scopes
    like name:/tags:/caption:), metadata filters (drive, extensions, folder,
    word/size ranges, has_tags, has_caption, indexed), sort and pagination.

    ``mode``: "keyword" (FTS5/BM25 only), "semantic" (embeddings cosine
    only), "hybrid" (both fused with RRF) or "auto" (hybrid when embeddings
    are available, else keyword). Semantic/hybrid honor drive, extensions,
    folder, size and word filters; relevance-only ordering.

    Returns {"results": [compact dicts], "total": <rows matching the query
    and filters, ignoring pagination>}.
    """
    mode = _resolve_mode(user, query, mode)
    if mode == "semantic":
        return _semantic_results(user, query, offset=offset, limit=limit,
                                 filters=filters)
    if mode == "hybrid":
        return _hybrid_results(user, query, offset=offset, limit=limit,
                               filters=filters)
    limit = max(1, min(int(limit or 10), MAX_ADVANCED_LIMIT))
    offset = max(0, int(offset or 0))
    query = (query or "").strip()
    base, params, terms, used_fts = _advanced_base(user, query, filters)
    order = _ADVANCED_SORTS.get(sort, "rank")
    if order == "rank" and not used_fts:
        order = "files.name COLLATE NOCASE"  # no BM25 without FTS

    # COUNT(*) over the joined set must not use the files-first plan
    # (~5 s on 46k files): _fts_first pins the FTS-first order (ms).
    total = db.session.execute(
        sql_text(f"SELECT COUNT(*) {_fts_first(base)}"), params).scalar()
    select = ("SELECT files.id AS fid, "
              + ("bm25(file_fts, 0.2, 1.0, 0.6, 0.4) AS rank, "
                 "snippet(file_fts, 1, '[', ']', '…', 16) AS snip "
                 if used_fts else "NULL AS rank, NULL AS snip ")
              + base)
    rows = db.session.execute(
        sql_text(f"{select} ORDER BY {order} LIMIT :lim OFFSET :off"),
        dict(params, lim=limit, off=offset)).all()

    files = {f.id: f for f in StoredFile.query.options(
        selectinload(StoredFile.index).defer(
            FileIndex.extracted_text)).filter(
        StoredFile.id.in_([r.fid for r in rows])).all()} if rows else {}
    results = []
    for r in rows:
        stored = files.get(r.fid)
        if stored is None:
            continue
        index = stored.index
        snip = r.snip
        if snip is None:
            snip = _plain_snippet(
                ((index.extracted_text if index else "")
                 or (index.caption if index else "") or ""), terms)
        results.append({
            "file_id": stored.id,
            "name": stored.name,
            "extension": stored.extension,
            "size": stored.size,
            "word_count": index.word_count if index else None,
            "score": round(min(-(r.rank or 0.0), 10.0), 3),
            "snippet": snip,
            "tags": hashtag_service.get_tags(index),
        })
    return {"results": results, "total": total}


def count_files(user, query=None, **filters):
    """Aggregate view of a search WITHOUT reading any content:
    {"total": n, "by_extension": {...}, "by_drive": {...}}."""
    query = (query or "").strip()
    base, params, _terms_, _used_fts = _advanced_base(user, query, filters)
    # Same FTS-first fix as search_advanced: the three aggregations below
    # all scan the match set, so they all need the fast join order.
    base = _fts_first(base)
    total = db.session.execute(
        sql_text(f"SELECT COUNT(*) {base}"), params).scalar()
    # Breakdowns aggregate over the same match set (subquery in FROM — JOINs
    # cannot be appended after the WHERE that `base` already carries).
    sub = f"(SELECT files.drive_id AS did, files.extension AS ext {base})"
    by_extension = {ext or "": n for ext, n in db.session.execute(
        sql_text(f"SELECT ext, COUNT(*) FROM {sub} GROUP BY ext"),
        params).all()}
    by_drive = {name: n for name, n in db.session.execute(
        sql_text(f"SELECT d.name, COUNT(*) FROM {sub} s "
                 "JOIN drives d ON d.id = s.did GROUP BY d.name"),
        params).all()}
    return {"total": total, "by_extension": by_extension,
            "by_drive": by_drive}


# --------------------------------------------------------------------------
# Semantic + hybrid retrieval (native embeddings, RRF fusion)
# --------------------------------------------------------------------------

_RRF_K = 60
_SEMANTIC_CANDIDATES = 100


def _resolve_mode(user, query, mode):
    if mode in ("keyword", "semantic", "hybrid"):
        return mode
    from . import embedding_service
    if query and (query or "").strip() \
            and embedding_service.embeddings_available(user):
        return "hybrid"
    return "keyword"


def semantic_search_files(user, query, limit=50, drive=None, extensions=None):
    """Vector-only retrieval -> [(stored, score, snippet_text)] best-first.

    Empty when embeddings are unavailable (callers fall back to keyword).
    Honors drive scope and extension filter; other keyword filters do not
    apply to the vector path.
    """
    from . import ai_service, embedding_service
    if not embedding_service.embeddings_available(user):
        return []
    try:
        ranked = embedding_service.semantic_search(
            user, query, limit=limit, drive=drive, with_text=True)
    except ai_service.AIError:
        return []
    if not ranked:
        return []
    ids = [fid for fid, _, _ in ranked]
    files = {f.id: f for f in
             StoredFile.query.filter(StoredFile.id.in_(ids)).all()} \
        if ids else {}
    exts = None
    if extensions:
        exts = {str(e).lower().lstrip(".") for e in extensions if e}
    out = []
    for fid, score, text in ranked:
        stored = files.get(fid)
        if stored is None:
            continue
        if exts is not None and stored.extension not in exts:
            continue
        out.append((stored, score, text))
    return out


def _vec_result_dict(stored, score, text):
    index = stored.index
    snippet = (text or "")[:400]
    return {
        "file_id": stored.id,
        "name": stored.name,
        "extension": stored.extension,
        "size": stored.size,
        "word_count": index.word_count if index else None,
        "score": round(min(max(score, 0.0), 1.0) * 10, 3),
        "snippet": snippet + ("…" if text and len(text) > 400 else ""),
        "tags": hashtag_service.get_tags(index),
    }


def _semantic_filtered(user, query, filters, limit=_SEMANTIC_CANDIDATES):
    """Vector ranking with the cheap metadata filters applied in Python."""
    ranked = semantic_search_files(
        user, query, limit=limit, drive=filters.get("drive"),
        extensions=filters.get("extensions"))
    folder_id = filters.get("folder_id")
    try:
        folder_id = int(folder_id) if folder_id not in (None, "") else None
    except (TypeError, ValueError):
        folder_id = None
    min_words = filters.get("min_words")
    max_words = filters.get("max_words")
    min_size = filters.get("min_size")
    max_size = filters.get("max_size")
    out = []
    for stored, score, text in ranked:
        if folder_id is not None and stored.folder_id != folder_id:
            continue
        if min_size is not None and stored.size < min_size:
            continue
        if max_size is not None and stored.size > max_size:
            continue
        wc = stored.index.word_count if stored.index else None
        if min_words is not None and (wc is None or wc < min_words):
            continue
        if max_words is not None and (wc is None or wc > max_words):
            continue
        out.append((stored, score, text))
    return out


def _semantic_results(user, query, *, offset, limit, filters):
    ranked = _semantic_filtered(user, query, filters)
    page = ranked[offset:offset + limit]
    return {
        "results": [_vec_result_dict(stored, score, text)
                    for stored, score, text in page],
        "total": len(ranked),
    }


def _rrf_fuse(ranked_lists, k=_RRF_K):
    """Reciprocal rank fusion over best-first file-id lists."""
    scores = {}
    for lst in ranked_lists:
        for rank, fid in enumerate(lst):
            scores[fid] = scores.get(fid, 0.0) + 1.0 / (k + rank + 1)
    return sorted(scores, key=scores.get, reverse=True)


def _hybrid_results(user, query, *, offset, limit, filters):
    kw = search_advanced(user, query, sort="relevance", offset=0,
                         limit=100, mode="keyword", **filters)
    vec = _semantic_filtered(user, query, filters)
    kw_ids = [r["file_id"] for r in kw["results"]]
    vec_ids = [stored.id for stored, _, _ in vec]
    fused = _rrf_fuse([kw_ids, vec_ids])
    by_id = {r["file_id"]: r for r in kw["results"]}
    for stored, score, text in vec:
        by_id.setdefault(stored.id, _vec_result_dict(stored, score, text))
    results = [by_id[fid] for fid in fused if fid in by_id]
    return {"results": results[offset:offset + limit], "total": len(results)}
