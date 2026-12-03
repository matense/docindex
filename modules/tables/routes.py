"""Tables module routes: viewer page + rows JSON API (T2).

The viewer opens any viewer-owned table file (csv/tsv/xlsx/ptable) by
StoredFile id. The server paints the first 50 rows plus per-column type
badges and header stats; ``static/tables.js`` then slides a 50-row window
through ``GET /<id>/rows?offset&limit`` so the whole file never lands in
the DOM. The rows API shape ``{columns, rows, total}`` is the contract
T3/T4 build on.

T3 adds the SQL filter bar (``POST /<id>/query`` — SELECT/WITH over the
table in the pyrun sandbox), versioned inline cell edits (``POST
/<id>/cell`` — .ptable only, snapshot first) and the one-way
spreadsheet-to-dataset conversion (``POST /<id>/save-as``).

T4 adds the pin-as-dashboard-card handoff (``POST /<id>/pin`` + the
``GET /<id>/pin-targets`` picker — a table card referencing the table
file as an attachment, reusing the dashboards' own attach/card path, no
new StoredFile) and the build-automation handoff (``POST
/<id>/build-automation`` — a workflow prefilled with an input.file node
on the table, returning the live editor URL).
"""

import csv
import hashlib
import importlib
import io
import json
import math
import os
import re
import uuid
from datetime import datetime

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_login import current_user

from app.extensions import db
from app.models import Drive, FileIndex, Folder, StoredFile
from app.services import drive_service, events, file_service

from . import TABLE_EXTENSIONS
from . import doc as tables_doc

bp = Blueprint("tables", __name__,
               template_folder="templates", static_folder="static")

# Server paint + client window: the first page and every fetch after it.
PAGE_SIZE = 50
# Upper bound for a single rows-API fetch (paging still never dumps all).
ROWS_LIMIT_MAX = 500
# Distinct-value ceiling for the low-cardinality ``category`` sniff.
CATEGORY_MAX_DISTINCT = 10
# CSV dialect sniffing reads at most this many bytes.
SNIFF_BYTES = 8 * 1024


# ---------------------------------------------------------------------------
# Access + loading
# ---------------------------------------------------------------------------

def _get_table_file(file_id):
    """Owned, non-trashed table StoredFile or 404/400."""
    stored = (StoredFile.query
              .filter_by(id=file_id, user_id=current_user.id)
              .filter(StoredFile.deleted_at.is_(None))
              .first())
    if stored is None:
        abort(404)
    if (stored.extension or "").lower() not in TABLE_EXTENSIONS:
        abort(400, description="Not a table file.")
    return stored


def _writable_ptable(file_id):
    """Owned .ptable StoredFile editable by the user, or (None, response)."""
    stored = _get_table_file(file_id)
    if (stored.extension or "").lower() != "ptable":
        return None, _query_error(
            "This file is read-only in the viewer — use 'Save as .ptable' "
            "first, then edit the .ptable copy.", 400)
    if file_service.is_readonly_file(stored):
        drive = stored.drive
        name = drive.name if drive is not None else "synced"
        return None, _query_error(
            f"File '{stored.name}' is on read-only drive '{name}' "
            f"and cannot be edited.", 403)
    return stored, None


class _QueryFailed(ValueError):
    """Read-only SQL failure with the HTTP status query_api reports."""
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _run_sql_query(stored, sql):
    """(header, display_rows) for a read-only SELECT/WITH over the table.

    Raises _QueryFailed carrying the exact status query_api has always
    reported, so the route stays a thin mapper.
    """
    if _first_keyword(sql) not in _SQL_READ_FIRST:
        raise _QueryFailed(_SQL_GATE_ERROR)
    try:
        from docindex_module_pyrun.evaluate import evaluate
    except ImportError as exc:
        raise _QueryFailed("pyrun evaluator is unavailable.", 500) from exc
    try:
        header, rows = _read_table(stored)
    except (ValueError, OSError) as exc:
        raise _QueryFailed(f"Could not read table file: {exc}") from exc
    files_map = {"f": [_table_csv_text(header, rows)]}
    code = "res = db.query(" + json.dumps(sql) + ")\nres"
    try:
        outcome = evaluate(code, files=files_map)
    except Exception as exc:  # noqa: BLE001 - the tool boundary never 500s raw
        raise _QueryFailed("Evaluation failed unexpectedly.", 500) from exc
    if not isinstance(outcome, dict) or not outcome.get("ok"):
        error = outcome.get("error") if isinstance(outcome, dict) else None
        raise _QueryFailed(error or "Query failed.")
    records = outcome.get("value")
    if not isinstance(records, list):
        raise _QueryFailed("Query failed: unexpected result shape.")
    if not all(isinstance(rec, dict) for rec in records):
        raise _QueryFailed("Query failed: unexpected result shape.")
    if not records:
        return [], []
    names = [str(key) for key in records[0].keys()]
    display = [[_cell_text(rec.get(name)) for name in names]
               for rec in records]
    return names, display


def _sort_rows(header, rows, sort_col, sort_dir):
    """Full-table sort (server-side, so paging stays consistent)."""
    if isinstance(sort_col, bool):
        raise ValueError("Unknown sort column.")
    if isinstance(sort_col, int):
        idx = sort_col
    else:
        try:
            idx = list(header).index(sort_col)
        except ValueError as exc:
            raise ValueError(f"Unknown column {sort_col!r}.") from exc
    if not 0 <= idx < len(header):
        raise ValueError(f"Column {sort_col!r} is out of range.")
    if sort_dir not in ("asc", "desc"):
        raise ValueError("sort_dir must be 'asc' or 'desc'.")
    def _key(row):
        value = row[idx] if idx < len(row) else ""
        try:
            return (0, float(value))
        except (TypeError, ValueError):
            return (1, str(value).lower())

    def _missing(row):
        value = row[idx] if idx < len(row) else None
        return value is None or (isinstance(value, str)
                                 and not value.strip())
    # Missing cells always sink to the bottom, either direction.
    present = [row for row in rows if not _missing(row)]
    missing = [row for row in rows if _missing(row)]
    present.sort(key=_key, reverse=(sort_dir == "desc"))
    return present + missing


def _read_table(stored):
    """(header, rows): header names + rectangular raw data rows.

    CSV/TSV decode lossy (errors="replace"); ragged rows are padded with
    "" and trimmed to the header width. XLSX reads the first sheet,
    values only. .ptable goes through the T1 doc service.
    """
    ext = (stored.extension or "").lower()
    if ext == "ptable":
        return _read_ptable(stored)
    if ext == "xlsx":
        return _read_xlsx(stored)
    return _read_delimited(stored, tabbed=(ext == "tsv"))


def _blob_text(stored):
    path = file_service.file_path(stored)
    if not os.path.isfile(path):
        abort(404, description="Table file data is missing.")
    with open(path, encoding="utf-8", errors="replace",
              newline="") as fh:
        return fh.read()


def _sniff_delimiter(sample):
    """Pick , vs ; vs tab by raw count over the sample (ties prefer ",")."""
    preference = {"\t": 0, ";": 1, ",": 2}
    return max((",", ";", "\t"),
               key=lambda d: (sample.count(d), preference[d]))


def _read_delimited(stored, tabbed=False):
    text = _blob_text(stored)
    if not text.strip():
        return [], []
    if tabbed:
        delimiter = "\t"
    else:
        with open(file_service.file_path(stored),
                   encoding="utf-8", errors="replace", newline="") as fh:
            sample = fh.read(SNIFF_BYTES)
        delimiter = _sniff_delimiter(sample)
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    rows = [row for row in reader
            if any(cell.strip() for cell in row)]
    if not rows:
        return [], []
    header = [cell.strip() or f"col{i + 1}"
              for i, cell in enumerate(rows[0])]
    width = len(header)
    data = []
    for row in rows[1:]:
        if len(row) < width:
            row = row + [""] * (width - len(row))
        data.append(row[:width])
    return header, data


def _read_xlsx(stored):
    import openpyxl

    path = file_service.file_path(stored)
    if not os.path.isfile(path):
        abort(404, description="Table file data is missing.")
    try:
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        try:
            ws = wb.worksheets[0]
            raw = list(ws.iter_rows(values_only=True))
        finally:
            wb.close()
    except Exception as exc:  # corrupt/foreign zip, bad sheet, ...
        abort(400, description=f"Could not read spreadsheet: {exc}")
    if not raw:
        return [], []
    header = [_cell_text(cell) or f"col{i + 1}"
              for i, cell in enumerate(raw[0])]
    width = len(header)
    data = []
    for row in raw[1:]:
        cells = [_xlsx_value(cell) for cell in row]
        if all(v is None or (isinstance(v, str) and not v.strip())
               for v in cells):
            continue
        if len(cells) < width:
            cells = cells + [None] * (width - len(cells))
        data.append(cells[:width])
    return header, data


def _xlsx_value(cell):
    if cell is None:
        return None
    if isinstance(cell, datetime):
        return cell.isoformat()
    if hasattr(cell, "isoformat"):  # date / time
        try:
            return cell.isoformat()
        except (ValueError, AttributeError):
            return str(cell)
    return cell


def _read_ptable(stored):
    try:
        document = tables_doc.load(_blob_text(stored))
    except (ValueError, OSError) as exc:
        abort(400, description=f"Could not read table file: {exc}")
    header = [col["name"] for col in document["columns"]]
    return header, [list(row) for row in document["rows"]]


# ---------------------------------------------------------------------------
# Column sniffing + stats
# ---------------------------------------------------------------------------

def _as_float(value):
    if isinstance(value, bool):
        raise ValueError("bool is not numeric")
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("empty is not numeric")
        number = float(text)
    else:
        raise ValueError(f"{value!r} is not numeric")
    if not math.isfinite(number):
        raise ValueError("non-finite is not numeric")
    return number


def _is_iso_date(value):
    if isinstance(value, bool):
        return False
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return False
        try:
            datetime.fromisoformat(text)
        except ValueError:
            return False
        return True
    return False


def _non_empty(values):
    return [v for v in values
            if v is not None and not (isinstance(v, str)
                                      and not v.strip())]


def sniff_column_type(values):
    """number | date | category | text.

    All-numeric wins first, then ISO dates; low-cardinality strings become
    ``category`` and everything else is ``text``. Empty cells never vote.
    """
    present = _non_empty(values)
    if not present:
        return "text"
    try:
        for value in present:
            _as_float(value)
    except ValueError:
        pass
    else:
        return "number"
    if all(_is_iso_date(value) for value in present):
        return "date"
    distinct = {_cell_text(value) for value in present}
    if len(distinct) <= CATEGORY_MAX_DISTINCT and len(present) > len(distinct):
        return "category"
    return "text"


def _fmt_num(number):
    return f"{number:g}"


def _sparkline_svg(numbers, width=100, height=20):
    points = numbers[:200]
    n = len(points)
    if n == 0:
        return ""
    lo, hi = min(points), max(points)
    span = (hi - lo) or 1.0
    coords = []
    for i, value in enumerate(points):
        x = (i / (n - 1) * width) if n > 1 else (width / 2)
        y = (height - 2) - ((value - lo) / span) * (height - 4)
        coords.append(f"{x:.1f},{y:.1f}")
    return (
        f'<svg class="sparkline" viewBox="0 0 {width} {height}" '
        f'width="{width}" height="{height}" aria-hidden="true">'
        f'<polyline points="{" ".join(coords)}" '
        f'fill="none" stroke="currentColor" stroke-width="1.5" />'
        f"</svg>"
    )


def column_stats(values):
    """Header stats for a numeric column, else None.

    Returns sum/avg/min/max/null count plus an inline SVG sparkline.
    """
    nulls = len(values) - len(_non_empty(values))
    numbers = []
    for value in _non_empty(values):
        try:
            numbers.append(_as_float(value))
        except ValueError:
            return None
    if not numbers:
        return None
    total = sum(numbers)
    return {
        "nulls": nulls,
        "sum": _fmt_num(total),
        "avg": _fmt_num(total / len(numbers)),
        "min": _fmt_num(min(numbers)),
        "max": _fmt_num(max(numbers)),
        "sparkline": _sparkline_svg(numbers),
    }


def _cell_text(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _columns_with_stats(header, rows):
    """Header columns with the stats row kept (numeric columns only).

    Shared by the viewer paint and both JSON windows so the header strip
    stays consistent between the base view, pager/scroll windows and
    filtered views: stats recompute from the rows actually backing the
    view (the full table for ``rows_api`` — the viewer already holds it
    in memory — the full filtered result for ``query_api``).
    """
    types = [sniff_column_type([row[i] for row in rows])
             for i in range(len(header))]
    columns = []
    for i, name in enumerate(header):
        stats = column_stats([row[i] for row in rows]) \
            if types[i] == "number" else None
        columns.append({"name": name, "type": types[i], "stats": stats})
    return columns


def _display_rows(rows):
    return [[_cell_text(cell) for cell in row] for row in rows]


# ---------------------------------------------------------------------------
# T3: SQL filter bar + versioned inline editing
# ---------------------------------------------------------------------------

# First-keyword gate for the SQL filter bar: SELECT and WITH only, mirroring
# the automation transform.sql_query gate. pyrun.evaluate (db.query) stays
# the final authority on writes and multi-statements.
_SQL_READ_FIRST = ("SELECT", "WITH")
_SQL_GATE_ERROR = ("Only SELECT or WITH ... SELECT queries are allowed — "
                   "this view cannot change data.")


def _first_keyword(sql):
    """First SQL keyword, skipping whitespace/comments, upper-cased."""
    text = sql.lstrip()
    while True:
        if text.startswith("--"):
            _, _, text = text.partition("\n")
            text = text.lstrip()
        elif text.startswith("/*"):
            end = text.find("*/", 2)
            if end == -1:
                return ""
            text = text[end + 2:].lstrip()
        else:
            break
    match = re.match(r"[A-Za-z]+", text)
    return match.group(0).upper() if match else ""


def _table_csv_text(header, rows):
    """The viewed table as comma-delimited CSV text for pyrun seeding.

    pyrun seeds scratch tables from ``{f: [csv chunk]}`` with a comma
    dialect, so every format (csv/tsv/xlsx/ptable) is normalized through
    the viewer readers first — display text in, display text out.
    """
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([_cell_text(name) for name in header])
    for row in rows:
        writer.writerow([_cell_text(cell) for cell in row])
    return buf.getvalue()


def _json_window(payload):
    """(offset, limit) from a JSON body, clamped like the rows API."""
    try:
        offset = int((payload or {}).get("offset", 0))
        limit = int((payload or {}).get("limit", PAGE_SIZE))
    except (TypeError, ValueError):
        raise ValueError("offset/limit must be integers.") from None
    return max(0, offset), max(1, min(limit, ROWS_LIMIT_MAX))


def _query_error(message, status=400):
    return jsonify({"ok": False, "error": message}), status


def _personal_drive():
    """The user's live Personal drive, if one exists."""
    return (Drive.query
            .filter_by(user_id=current_user.id,
                       name=drive_service.DEFAULT_DRIVE_NAME)
            .filter(Drive.deleted_at.is_(None))
            .first())


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@bp.get("/")
def index():
    """Tables hub: every .ptable/.csv/.tsv/.xlsx across drives, grouped
    by drive/folder, plus the + New Table wizard."""
    tables = (StoredFile.query
              .filter_by(user_id=current_user.id)
              .filter(StoredFile.deleted_at.is_(None),
                      StoredFile.extension.in_(TABLE_EXTENSIONS))
              .order_by(StoredFile.updated_at.desc()).all())
    return render_template(
        "tables/list.html",
        groups=_group_by_location(tables),
        locations=_locations(),
        revertable=tables_doc.last_organize_plan(
            current_user) is not None,
    )


def _group_by_location(tables):
    """Table rows grouped by drive, then folder within each drive."""
    drives, order = {}, []
    for stored in tables:
        drive_name = stored.drive.name if stored.drive else "No drive"
        folder_name = stored.folder.name if stored.folder else "/"
        dkey = stored.drive_id
        if dkey not in drives:
            drives[dkey] = {"drive": drive_name, "folders": {},
                            "folder_order": [], "total": 0}
            order.append(dkey)
        group = drives[dkey]
        fkey = stored.folder_id
        if fkey not in group["folders"]:
            group["folders"][fkey] = {"folder": folder_name, "items": []}
            group["folder_order"].append(fkey)
        group["folders"][fkey]["items"].append(stored)
        group["total"] += 1
    return [{"drive_id": k, "drive": drives[k]["drive"],
             "total": drives[k]["total"],
             "folders": [dict(drives[k]["folders"][f], folder_id=f)
                         for f in drives[k]["folder_order"]]}
            for k in order]


def _locations():
    """(value, label) choices for the create form: roots + folders of
    every non-synced drive owned by the user."""
    choices = []
    drives = (Drive.query
              .filter_by(user_id=current_user.id)
              .order_by(Drive.name).all())
    for drive in drives:
        if drive.is_synced:
            continue
        choices.append((f"drive:{drive.id}", f"{drive.name} /"))
        folders = (Folder.query
                   .filter_by(user_id=current_user.id, drive_id=drive.id)
                   .order_by(Folder.name).all())
        for folder in folders:
            label = " / ".join(f.name for f in folder.breadcrumb())
            choices.append((f"folder:{folder.id}",
                            f"{drive.name} / {label}"))
    return choices


def _parse_columns(raw):
    """Column specs from the wizard: JSON [{name, type}] or a comma list
    (``name`` or ``name:type``, defaulting to text)."""
    raw = (raw or "").strip()
    if not raw:
        raise ValueError("Add at least one column.")
    if raw.startswith("["):
        try:
            specs = json.loads(raw)
        except ValueError as exc:
            raise ValueError(f"Columns JSON is invalid: {exc}") from exc
        if not isinstance(specs, list) or not specs:
            raise ValueError("Add at least one column.")
        cols = []
        for spec in specs:
            if isinstance(spec, str):
                spec = {"name": spec}
            if (not isinstance(spec, dict)
                    or not str(spec.get("name", "")).strip()):
                raise ValueError("Each column needs a name.")
            cols.append({"name": str(spec["name"]).strip(),
                         "type": spec.get("type", "text")})
        return cols
    cols = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if ":" in part:
            name, _, ctype = part.partition(":")
        else:
            name, ctype = part, "text"
        name, ctype = name.strip(), ctype.strip() or "text"
        if not name:
            continue
        cols.append({"name": name, "type": ctype})
    if not cols:
        raise ValueError("Add at least one column.")
    return cols


def _read_import(content, ext):
    """(header, rows) for the + New Table wizard's file import: the same
    dialect sniffing and rectangular normalization as the viewer readers,
    straight from upload bytes (no StoredFile row needed)."""
    if ext == "xlsx":
        import openpyxl
        try:
            wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True,
                                        data_only=True)
            try:
                raw = list(wb.worksheets[0].iter_rows(values_only=True))
            finally:
                wb.close()
        except Exception as exc:
            raise ValueError(f"Could not read spreadsheet: {exc}") from exc
        if not raw:
            raise ValueError("The spreadsheet is empty.")
        header = [_cell_text(cell) or f"col{i + 1}"
                  for i, cell in enumerate(raw[0])]
        width = len(header)
        data = []
        for row in raw[1:]:
            cells = [_xlsx_value(cell) for cell in row]
            if all(v is None or (isinstance(v, str) and not v.strip())
                   for v in cells):
                continue
            if len(cells) < width:
                cells = cells + [None] * (width - len(cells))
            data.append([_cell_text(v) for v in cells[:width]])
        return header, data
    text = content.decode("utf-8", errors="replace")
    if not text.strip():
        raise ValueError("The file is empty.")
    delimiter = "\t" if ext == "tsv" else _sniff_delimiter(text[:SNIFF_BYTES])
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    rows = [row for row in reader
            if any(cell.strip() for cell in row)]
    if not rows:
        raise ValueError("The file is empty.")
    header = [cell.strip() or f"col{i + 1}"
              for i, cell in enumerate(rows[0])]
    width = len(header)
    data = []
    for row in rows[1:]:
        if len(row) < width:
            row = row + [""] * (width - len(row))
        data.append(row[:width])
    return header, data


@bp.post("/create")
def create():
    """+ New Table wizard: a blank .ptable (custom columns, starter rows)
    or an imported CSV/TSV/XLSX file, in the drive's DocIndex Tables
    folder (or the picked location). Redirects to the new viewer."""
    name = (request.form.get("name") or "").strip()
    location = request.form.get("location", "")
    drive, folder = None, None
    if location.startswith("drive:"):
        try:
            drive = db.session.get(Drive, int(location[6:]))
        except (TypeError, ValueError):
            drive = None
        if drive is not None:
            folder = tables_doc.tables_folder(current_user, drive)
    elif location.startswith("folder:"):
        try:
            folder = db.session.get(Folder, int(location[7:]))
        except (TypeError, ValueError):
            folder = None
        drive = folder.drive if folder else None
    if drive is None or drive.user_id != current_user.id:
        abort(404)
    if drive.is_synced:
        abort(400, description="Synced drives are read-only.")
    if folder is not None and folder.user_id != current_user.id:
        abort(404)
    upload = request.files.get("file")
    if upload and (upload.filename or "").strip():
        filename = upload.filename.strip()
        ext = os.path.splitext(filename)[1].lower().lstrip(".")
        if ext not in TABLE_EXTENSIONS or ext == "ptable":
            abort(400, description="Import a .csv, .tsv or .xlsx file.")
        try:
            content = upload.read()
            if len(content) > current_app.config["MAX_FILE_SIZE"]:
                abort(400, description="File exceeds the size limit.")
            header, rows = _read_import(content, ext)
        except ValueError as exc:
            abort(400, description=str(exc) or "Could not read the file.")
        document = tables_doc.new_table(
            [{"name": h, "type": "text"} for h in header], rows)
        stem = os.path.splitext(filename)[0].strip() or "table"
    else:
        try:
            columns = _parse_columns(request.form.get("columns", ""))
        except ValueError as exc:
            abort(400, description=str(exc))
        document = tables_doc.new_table(
            columns, [[""] * len(columns) for _ in range(5)])
        stem = name or "table"
    clean = (stem or "table").strip() or "table"
    target_folder = folder or tables_doc.tables_folder(current_user, drive)
    if target_folder is None:
        abort(400, description="No writable folder is available.")
    folder_id, drive_id = target_folder.id, target_folder.drive_id
    fname = f"{clean}.ptable"
    suffix = 2
    while file_service.find_by_name(current_user.id, drive_id, folder_id,
                                    fname) is not None:
        fname = f"{clean} ({suffix}).ptable"
        suffix += 1
    stored = StoredFile(
        name=fname, stored_name=f"{uuid.uuid4().hex}.ptable",
        extension="ptable", mime_type="application/json",
        user_id=current_user.id, drive_id=drive_id, folder_id=folder_id)
    text = tables_doc.serialize(document)
    path = os.path.join(current_app.config["UPLOAD_FOLDER"],
                        stored.stored_name)
    try:
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
    except OSError:
        abort(500, description="Could not save the table.")
    stored.size = len(text.encode("utf-8"))
    stored.checksum = hashlib.sha256(text.encode("utf-8")).hexdigest()
    db.session.add(stored)
    db.session.commit()
    from app.services import indexing_service
    indexing_service.enqueue_index([stored.id])
    return redirect(url_for("tables.view", file_id=stored.id))


@bp.get("/<int:file_id>")
def view(file_id):
    stored = _get_table_file(file_id)
    try:
        header, rows = _read_table(stored)
    except (ValueError, OSError) as exc:
        abort(400, description=f"Could not read table file: {exc}")
    columns = _columns_with_stats(header, rows)
    return render_template(
        "tables/view.html",
        file=stored,
        columns=columns,
        rows=_display_rows(rows[:PAGE_SIZE]),
        total=len(rows),
        page_size=PAGE_SIZE,
        editable=(stored.extension or "").lower() == "ptable",
        revertable=tables_doc.last_organize_plan(current_user) is not None,
    )


@bp.get("/<int:file_id>/rows")
def rows_api(file_id):
    stored = _get_table_file(file_id)
    try:
        offset = int(request.args.get("offset", 0))
        limit = int(request.args.get("limit", PAGE_SIZE))
    except (TypeError, ValueError):
        abort(400, description="offset/limit must be integers.")
    offset = max(0, offset)
    limit = max(1, min(limit, ROWS_LIMIT_MAX))
    try:
        header, rows = _read_table(stored)
    except (ValueError, OSError) as exc:
        abort(400, description=f"Could not read table file: {exc}")
    sort_col = request.args.get("sort_col")
    if sort_col is not None and sort_col != "":
        try:
            try:
                sort_col_parsed = int(sort_col)
            except (TypeError, ValueError):
                sort_col_parsed = sort_col
            rows = _sort_rows(header, rows, sort_col_parsed,
                              request.args.get("sort_dir", "asc"))
        except ValueError as exc:
            abort(400, description=str(exc))
    columns = _columns_with_stats(header, rows)
    window = _display_rows(rows[offset:offset + limit])
    return jsonify({"columns": columns, "rows": window, "total": len(rows)})


@bp.post("/<int:file_id>/row")
def row_api(file_id):
    """Append a blank row (or delete one) on a .ptable file, under the
    file lock with throttled versions (same path as cell edits)."""
    stored, error = _writable_ptable(file_id)
    if error:
        return error
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return _query_error("Request body must be a JSON object.")
    action = payload.get("action", "append")
    if action not in ("append", "delete"):
        return _query_error("action must be 'append' or 'delete'.")
    row = payload.get("row")
    if action == "delete" and (
            isinstance(row, bool) or not isinstance(row, int)):
        return _query_error("Row must be an integer.")
    with file_service.file_lock(stored.id):
        try:
            document = tables_doc.load(_blob_text(stored))
        except (ValueError, OSError) as exc:
            return _query_error(f"Could not read table file: {exc}")
        if action == "delete":
            if not 0 <= row < len(document["rows"]):
                return _query_error(f"Row {row} is out of range.")
            del document["rows"][row]
        else:
            width = len(document["columns"])
            values = payload.get("values")
            if values is None:
                values = [""] * width
            if not isinstance(values, list):
                return _query_error("values must be a list.")
            values = (list(values) + [""] * width)[:width]
            document["rows"].append(values)
        try:
            tables_doc.save_table_document(stored, document)
        except ValueError as exc:
            return _query_error(str(exc) or "Could not update rows.")
        except Exception:  # noqa: BLE001 - IO/SQLAlchemy must not 500 raw
            return _query_error("Could not update rows.", 500)
    return jsonify({"ok": True, "total": len(document["rows"])})


@bp.post("/<int:file_id>/column")
def column_api(file_id):
    """Add a column (or retype one) on a .ptable file, under the file
    lock with throttled versions (same path as cell edits)."""
    stored, error = _writable_ptable(file_id)
    if error:
        return error
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return _query_error("Request body must be a JSON object.")
    action = payload.get("action", "add")
    if action not in ("add", "retype"):
        return _query_error("action must be 'add' or 'retype'.")
    with file_service.file_lock(stored.id):
        try:
            document = tables_doc.load(_blob_text(stored))
        except (ValueError, OSError) as exc:
            return _query_error(f"Could not read table file: {exc}")
        names = [col_spec["name"] for col_spec in document["columns"]]
        if action == "add":
            name = payload.get("name", "")
            if not isinstance(name, str) or not name.strip():
                return _query_error("Pass a column name.")
            name = name.strip()
            ctype = payload.get("type", "text")
            if ctype not in tables_doc.COLUMN_TYPES:
                return _query_error(
                    f"Unknown column type {ctype!r} — use one of "
                    f"{', '.join(tables_doc.COLUMN_TYPES)}.")
            if name in names:
                return _query_error(f"Column {name!r} already exists.")
            default = payload.get("default", "")
            document["columns"].append({"name": name, "type": ctype})
            for doc_row in document["rows"]:
                doc_row.append(default)
        else:
            col = payload.get("col")
            if isinstance(col, bool) or not isinstance(col, (int, str)):
                return _query_error(
                    "col must be a column name or index.")
            if isinstance(col, int):
                col_idx = col
            elif col not in names:
                return _query_error(f"Unknown column {col!r}.")
            else:
                col_idx = names.index(col)
            if not 0 <= col_idx < len(names):
                return _query_error(f"Column {col!r} is out of range.")
            ctype = payload.get("type", "text")
            if ctype not in tables_doc.COLUMN_TYPES:
                return _query_error(
                    f"Unknown column type {ctype!r} — use one of "
                    f"{', '.join(tables_doc.COLUMN_TYPES)}.")
            document["columns"][col_idx]["type"] = ctype
        try:
            tables_doc.save_table_document(stored, document)
        except ValueError as exc:
            return _query_error(str(exc) or "Could not update columns.")
        except Exception:  # noqa: BLE001 - IO/SQLAlchemy must not 500 raw
            return _query_error("Could not update columns.", 500)
    return jsonify({"ok": True,
                    "total_columns": len(document["columns"])})


@bp.get("/<int:file_id>/export.csv")
def export_csv(file_id):
    """Download the table (or a SQL-filtered view) as CSV."""
    stored = _get_table_file(file_id)
    sql = request.args.get("sql", "") or ""
    try:
        if sql.strip():
            header, rows = _run_sql_query(stored, sql)
        else:
            header, rows = _read_table(stored)
    except _QueryFailed as exc:
        return _query_error(str(exc), exc.status)
    except (ValueError, OSError) as exc:
        return _query_error(f"Could not read table file: {exc}")
    if not header:
        header, rows = _read_table(stored)
    text = _table_csv_text(header, rows)
    name = (os.path.splitext(stored.name)[0] or "table") + ".csv"
    return Response(text, mimetype="text/csv",
                    headers={"Content-Disposition":
                             f'attachment; filename="{name}"'})


# ---------------------------------------------------------------------------
# Organize: every drive's tables into its "DocIndex Tables" folder
# ---------------------------------------------------------------------------

@bp.get("/organize/plan")
def organize_plan():
    """Preview: tables that would move, and where. No changes made —
    the user must confirm (POST /organize/apply) for anything to move."""
    moves, skipped = tables_doc.organize_preview(current_user)
    return jsonify({"moves": moves, "skipped_synced": skipped})


@bp.post("/organize/apply")
def organize_apply():
    """Execute the organize plan (explicit confirmation only — this is the
    only path that moves tables)."""
    record, applied, skipped = tables_doc.apply_organize(current_user)
    if applied:
        flash(f"Organized {applied} table(s) into 'DocIndex Tables' "
              f"folders." + (f" {skipped} skipped." if skipped else ""),
              "success")
    else:
        flash("Nothing to organize — every table is already in place.",
              "info")
    return _organize_redirect()


@bp.post("/organize/revert")
def organize_revert():
    """Undo the last organize: replay the inverse moves of its logged plan."""
    moved, skipped, found = tables_doc.revert_organize(current_user)
    if not found:
        flash("No organize run to revert.", "info")
    elif moved:
        flash(f"Reverted: {moved} table(s) moved back."
              + (f" {skipped} skipped." if skipped else ""), "success")
    else:
        flash("Revert found nothing to move back.", "info")
    return _organize_redirect()


def _organize_redirect():
    """Back to the page that confirmed the organize (the viewer carries it
    in a ``next`` field), falling back to the files home page — both render
    the flashed result. Only relative paths are honoured."""
    target = request.form.get("next") or request.referrer or ""
    if target.startswith("/") and not target.startswith("//"):
        return redirect(target)
    return redirect(url_for("drive.index"))


@bp.post("/<int:file_id>/query")
def query_api(file_id):
    """Run a read-only SQL filter over the viewed table.

    The table is seeded into the pyrun sandbox as ``t0`` (the ``{f:
    [csv chunk]}`` files map, mirroring the dashboards script-card
    construction) and the statement runs as ``db.query``. The
    first-keyword gate rejects anything but SELECT/WITH up front;
    pyrun.evaluate stays the final authority on writes and
    multi-statements. Errors are always ``{"ok": False, "error":
    <safe>}`` — never tracebacks, never raw sqlite text. The result
    mirrors the rows API shape so the filtered view replaces the grid.
    """
    stored = _get_table_file(file_id)
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return _query_error("Request body must be a JSON object.")
    sql = payload.get("sql", "")
    if not isinstance(sql, str) or not sql.strip():
        return _query_error("Enter a SELECT query to run "
                            "(e.g. SELECT * FROM t0 LIMIT 100).")
    if _first_keyword(sql) not in _SQL_READ_FIRST:
        return _query_error(_SQL_GATE_ERROR)
    try:
        offset, limit = _json_window(payload)
    except ValueError as exc:
        return _query_error(str(exc))
    try:
        names, display = _run_sql_query(stored, sql)
    except _QueryFailed as exc:
        return _query_error(str(exc), exc.status)
    if not names:
        return jsonify({"ok": True, "columns": [], "rows": [],
                        "total": 0})
    columns = _columns_with_stats(names, display)
    return jsonify({"ok": True, "columns": columns,
                    "rows": display[offset:offset + limit],
                    "total": len(display)})


@bp.post("/<int:file_id>/cell")
def cell_api(file_id):
    """Edit one .ptable cell: snapshot a version FIRST, then write.

    CSV/TSV/XLSX files are read-only in the viewer — they need "Save as
    .ptable" first, so the original workbook is never mutated in place.
    Files on read-only (mirror synced) drives are rejected with the drive
    named. The whole read-modify-write runs under file_lock (which is not
    reentrant), and versions throttle to one per minute, so rapid tabbing
    across cells collapses into a single history entry instead of
    snapshotting every blur. Identical writes short-circuit entirely.
    """
    stored, error = _writable_ptable(file_id)
    if error:
        return error
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return _query_error("Request body must be a JSON object.")
    if "value" not in payload:
        return _query_error("Missing cell value.")
    row = payload.get("row")
    col = payload.get("col")
    if isinstance(row, bool) or not isinstance(row, int):
        return _query_error("Cell row must be an integer.")
    if isinstance(col, bool) or not isinstance(col, (int, str)):
        return _query_error("Cell col must be a column name or index.")
    with file_service.file_lock(stored.id):
        try:
            document = tables_doc.load(_blob_text(stored))
        except (ValueError, OSError) as exc:
            return _query_error(f"Could not read table file: {exc}")
        names = [col_spec["name"] for col_spec in document["columns"]]
        if isinstance(col, int):
            col_idx = col
        elif col not in names:
            return _query_error(f"Unknown column {col!r}.")
        else:
            col_idx = names.index(col)
        if not 0 <= row < len(document["rows"]):
            return _query_error(f"Row {row} is out of range.")
        if not 0 <= col_idx < len(names):
            return _query_error(f"Column {col!r} is out of range.")
        if _cell_text(document["rows"][row][col_idx]) == _cell_text(
                payload["value"]):
            return jsonify({"ok": True,
                            "value": _cell_text(payload["value"]),
                            "unchanged": True})
        document["rows"][row][col_idx] = payload["value"]
        try:
            tables_doc.save_table_document(stored, document)
        except ValueError as exc:
            return _query_error(str(exc) or "Could not save the cell.")
        except Exception:  # noqa: BLE001 - IO/SQLAlchemy must not 500 raw
            return _query_error("Could not save the cell.", 500)
        return jsonify({"ok": True,
                        "value": _cell_text(payload["value"])})


@bp.post("/<int:file_id>/save-as")
def save_as_api(file_id):
    """Convert a csv/tsv/xlsx view into a queryable .ptable dataset.

    One-way copy: a new .ptable file is created in the source drive's
    "DocIndex Tables" folder (uniquified name) and the original workbook
    is never touched. Copies out of synced trees land in the Personal
    drive's Tables folder instead — files-root when no Personal drive
    exists — so unmanaged blobs are never injected into a sync tree.
    """
    stored = _get_table_file(file_id)
    if (stored.extension or "").lower() == "ptable":
        return _query_error("This file is already a .ptable table.")
    try:
        header, rows = _read_table(stored)
    except (ValueError, OSError) as exc:
        return _query_error(f"Could not read table file: {exc}")
    try:
        document = tables_doc.new_table(
            [{"name": name,
              "type": sniff_column_type([row[i] for row in rows])}
             for i, name in enumerate(header)],
            [[_cell_text(cell) for cell in row] for row in rows])
    except ValueError as exc:
        return _query_error(str(exc) or "Could not convert this file.")
    text = tables_doc.serialize(document)
    if len(text.encode("utf-8")) > current_app.config["MAX_FILE_SIZE"]:
        return _query_error("Table exceeds the file size limit.")
    stem = os.path.splitext(stored.name)[0].strip() or "table"
    target = tables_doc.tables_folder(current_user, stored.drive)
    if target is None:
        # A synced (read-only) source — or a drive-less file — can never
        # host the copy: route into the user's Personal drive instead.
        personal = _personal_drive()
        if personal is not None:
            target = tables_doc.tables_folder(current_user, personal)
    if target is None:
        # No drive could host the copy (no Personal drive exists):
        # files-root (drive_id=None) is a legitimate location in this
        # codebase (nullable FK, "No drive" group, orphan migration), so
        # it stays the last-resort destination instead of failing the
        # conversion.
        folder_id, drive_id = None, None
    else:
        folder_id, drive_id = target.id, target.drive_id
    name = f"{stem}.ptable"
    suffix = 2
    while file_service.find_by_name(current_user.id, drive_id, folder_id,
                                    name) is not None:
        name = f"{stem} ({suffix}).ptable"
        suffix += 1
    stored_name = f"{uuid.uuid4().hex}.ptable"
    path = os.path.join(current_app.config["UPLOAD_FOLDER"], stored_name)
    try:
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
    except OSError:
        return _query_error("Could not save the .ptable copy.", 500)
    created = StoredFile(
        name=name, stored_name=stored_name, extension="ptable",
        mime_type="application/json", size=os.path.getsize(path),
        checksum=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        folder_id=folder_id, drive_id=drive_id, user_id=current_user.id)
    db.session.add(created)
    db.session.flush()
    db.session.add(FileIndex(file_id=created.id, status="pending"))
    db.session.commit()
    file_service.invalidate_dupe_cache(current_user.id, drive_id)
    events.emit("file.uploaded", {
        "file_id": created.id,
        "drive_id": drive_id,
        "user_id": current_user.id,
    })
    return jsonify({"ok": True, "file_id": created.id, "name": name})


# ---------------------------------------------------------------------------
# T4: Pin as dashboard card + build-automation handoff
# ---------------------------------------------------------------------------

def _module_disabled_error(name, action):
    """Fail-closed JSON error when a collaborator module is off.

    Returns the ``{"ok": False, ...}`` response, or None when enabled —
    callers return it directly so the failure is never silent.
    """
    from app.services import module_service
    if not module_service.is_enabled(name):
        return _query_error(
            f"The {name} module is disabled — enable it to {action}.")
    return None


def _dashboards_doc():
    """Dashboards document service (card constructor + attach/save path).

    Imported lazily: every module package is in ``sys.modules`` after
    ``module_service.load_all``, whether or not the module is enabled.
    """
    return importlib.import_module("docindex_module_dashboards.doc")


def _table_stem(stored):
    return os.path.splitext(stored.name)[0].strip() or "table"


@bp.get("/<int:file_id>/pin-targets")
def pin_targets(file_id):
    """Dashboard picker data: the user's dashboards (most recently used
    first) plus the default pick and the filename-prefilled card title."""
    stored = _get_table_file(file_id)
    disabled = _module_disabled_error("dashboards", "pin this table")
    if disabled is not None:
        return disabled
    dash_doc = _dashboards_doc()
    dashboards = dash_doc.list_dashboards(current_user.id)
    items = [{"id": item.id, "name": item.name} for item in dashboards]
    default_id = dashboards[0].id if dashboards else None
    return jsonify({"ok": True, "dashboards": items,
                    "default_id": default_id,
                    "suggested_title": _table_stem(stored)})


@bp.post("/<int:file_id>/pin")
def pin_api(file_id):
    """Pin the table as a card on one of the user's dashboards.

    Reuses the dashboards' own attach + card path: ``attach_link`` (the
    same ownership checks and dedupe as ``POST
    /m/dashboards/<id>/attachments``) then a ``new_card("table", ...)``
    referencing the attachment, persisted through ``save_document``. No
    new StoredFile is created — only a card.
    """
    stored = _get_table_file(file_id)
    disabled = _module_disabled_error("dashboards", "pin this table")
    if disabled is not None:
        return disabled
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return _query_error("Request body must be a JSON object.")
    try:
        dashboard_id = int(payload.get("dashboard_id"))
    except (TypeError, ValueError):
        return _query_error("Pick a dashboard to pin this table to.")
    dash_doc = _dashboards_doc()
    dashboard = dash_doc.get_dashboard(dashboard_id, current_user.id)
    if dashboard is None:
        return _query_error("Dashboard not found.", 404)
    title = str(payload.get("title") or "").strip() or _table_stem(stored)
    prior_ids = {a.get("id")
                 for a in dash_doc.load(dashboard).get("attachments", [])}
    try:
        attachment = dash_doc.attach_link(dashboard, stored.id)
    except ValueError as exc:
        return _query_error(str(exc) or "Could not attach this table.")
    card = dash_doc.new_card(
        "table", title=title,
        prompt=f"Show the key rows of {stored.name}.")
    card["inputs"]["attachments"] = [attachment["id"]]
    try:
        document = dash_doc.load(dashboard)
        document["cards"].append(card)
        dash_doc.validate(document)
        dash_doc.save_document(dashboard, document)
    except ValueError as exc:
        if attachment["id"] not in prior_ids:
            # The link was freshly attached by this pin and the card never
            # persisted — detach it so the dashboard keeps no orphan
            # attachment. Pre-existing (deduped) links are left alone.
            # detach_attachment refuses while a card references the id, so
            # a failure here can only leave the in-memory card behind.
            try:
                dash_doc.detach_attachment(dashboard, attachment["id"])
            except Exception:  # noqa: BLE001 - report the pin error, not this
                current_app.logger.exception(
                    "Could not detach orphan attachment after failed pin")
        return _query_error(str(exc) or "Could not pin this table.")
    return jsonify({"ok": True, "dashboard_id": dashboard.id,
                    "card_id": card["id"],
                    "attachment_id": attachment["id"],
                    "title": card["title"],
                    "url": url_for("dashboards.editor",
                                   file_id=dashboard.id)})


@bp.post("/<int:file_id>/build-automation")
def build_automation_api(file_id):
    """Create (or reuse) a workflow prefilled with an input.file node.

    The automation editor accepts no URL params for prefill (verified:
    automation.js reads no query string for prefill), so the prefill
    happens here at creation time and the response carries the live
    editor URL — never a dead button.

    Idempotent per (user, table): the handoff draft carries a
    ``[tables-handoff table:<id>]`` marker in its description. A repeat
    POST (double-click, retry) reuses the same row instead of littering
    the workflow list. Reuse repairs the prefill node when it is missing
    (re-point an existing input.file node, else append one) but otherwise
    preserves the user's edits; a graph that no longer validates resets
    to the pristine prefill rather than 500ing on the user's draft.
    """
    stored = _get_table_file(file_id)
    disabled = _module_disabled_error(
        "automation", "build an automation from this table")
    if disabled is not None:
        return disabled
    auto_models = importlib.import_module(
        "docindex_module_automation.models")
    auto_engine = importlib.import_module(
        "docindex_module_automation.engine")
    auto_registry = importlib.import_module(
        "docindex_module_automation.registry")

    def _prefill_node(node_id):
        return {"id": node_id, "type": "input.file",
                "x": 60, "y": 120,
                "config": {"file_id": stored.id}}

    def _validated_graph(graph):
        auto_engine.validate_graph(
            auto_engine.parse_graph(json.dumps(graph)),
            auto_registry.active_node_types())
        return json.dumps(graph)

    marker = f"[tables-handoff table:{stored.id}]"
    existing = (auto_models.AutomationWorkflow.query
                .filter_by(user_id=current_user.id)
                .filter(auto_models.AutomationWorkflow.description
                        .like(f"%{marker}%"))
                .order_by(auto_models.AutomationWorkflow.id)
                .first())
    if existing is not None:
        try:
            current = auto_engine.parse_graph(existing.graph)
        except Exception:  # noqa: BLE001 - corrupt draft resets to prefill
            current = {"nodes": [], "edges": []}
        nodes = current.get("nodes")
        if not isinstance(nodes, list):
            nodes = current["nodes"] = []
        prefilled = any(
            n.get("type") == "input.file"
            and isinstance(n.get("config"), dict)
            and (n.get("config") or {}).get("file_id") == stored.id
            for n in nodes if isinstance(n, dict))
        if not prefilled:
            file_nodes = [n for n in nodes
                          if isinstance(n, dict)
                          and n.get("type") == "input.file"]
            if file_nodes:
                config = file_nodes[0].get("config")
                if not isinstance(config, dict):
                    config = file_nodes[0]["config"] = {}
                config["file_id"] = stored.id
            else:
                taken = {n.get("id") for n in nodes
                         if isinstance(n, dict)}
                node_id, suffix = "n1", 1
                while node_id in taken:
                    suffix += 1
                    node_id = f"n{suffix}"
                nodes.append(_prefill_node(node_id))
            try:
                existing.graph = _validated_graph(current)
            except Exception:  # noqa: BLE001 - unrepairable: pristine prefill
                existing.graph = _validated_graph(
                    {"nodes": [_prefill_node("n1")], "edges": []})
        db.session.commit()
        return jsonify({"ok": True, "workflow_id": existing.id,
                        "file_id": stored.id, "reused": True,
                        "url": url_for("automation.editor",
                                       workflow_id=existing.id)})
    try:
        graph_text = _validated_graph(
            {"nodes": [_prefill_node("n1")], "edges": []})
    except Exception as exc:  # noqa: BLE001 - our construction must validate
        return _query_error(f"Could not prefill the workflow: {exc}", 500)
    workflow = auto_models.AutomationWorkflow(
        user_id=current_user.id, name=f"Table: {_table_stem(stored)}"[:160],
        description=f"Built from table {stored.name} {marker}.",
        graph=graph_text)
    db.session.add(workflow)
    db.session.commit()
    return jsonify({"ok": True, "workflow_id": workflow.id,
                    "file_id": stored.id, "reused": False,
                    "url": url_for("automation.editor",
                                   workflow_id=workflow.id)})
