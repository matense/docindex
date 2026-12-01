"""Built-in node types for the Automation module.

Each executor receives (ctx, config, inputs) and returns a payload (single
output) or {port: payload|None}. See registry.register_node_type.
"""

import io
import json
import re

from werkzeug.datastructures import FileStorage

from app.extensions import db
from app.models import Drive, Folder, StoredFile
from app.services import (
    ai_service,
    ai_usage_service,
    file_service,
    indexing_service,
    search_service,
)

from .engine import (
    WorkflowError,
    as_files,
    as_folders,
    as_json,
    as_table,
    as_text,
    p_drive,
    p_files,
    p_folders,
    p_json,
    p_table,
    p_text,
    render_template,
    table_to_csv,
)
from .registry import register_node_type

_OPS = ("equals", "not_equals", "contains", "not_contains", "gt", "lt",
        "gte", "lte", "empty", "not_empty", "in", "not_in")

# Friendly select labels for the comparison operators (the stored value is
# still the internal op name — only the dropdown text changes).
_OPS_OPTIONS = [
    {"value": "equals", "label": "equals"},
    {"value": "not_equals", "label": "does not equal"},
    {"value": "contains", "label": "contains"},
    {"value": "not_contains", "label": "does not contain"},
    {"value": "gt", "label": "is greater than"},
    {"value": "lt", "label": "is less than"},
    {"value": "gte", "label": "is at least (>=)"},
    {"value": "lte", "label": "is at most (<=)"},
    {"value": "empty", "label": "is empty"},
    {"value": "not_empty", "label": "is not empty"},
    {"value": "in", "label": "is one of (a, b, …)"},
    {"value": "not_in", "label": "is not one of (a, b, …)"},
]

# One-click example behaviors for the AI nodes' system field — the editor
# offers them as an "Examples…" dropdown.
_BEHAVIOR_PRESETS = [
    {"label": "Translator",
     "value": "You are a professional translator. Translate the input "
              "faithfully and answer only with the translation — no "
              "commentary."},
    {"label": "Summarizer",
     "value": "You are a precise summarizer. Produce a clear, "
              "well-structured summary with the key points."},
    {"label": "Data extractor",
     "value": "You extract structured data from documents. Be precise, "
              "never invent values, and say when something is missing."},
    {"label": "Classifier",
     "value": "You classify inputs into the requested categories. Answer "
              "with just the category, nothing else."},
    {"label": "Friendly writer",
     "value": "You write clear, friendly prose for a general audience. "
              "Short sentences, no jargon."},
    {"label": "Proofreader",
     "value": "You are a meticulous proofreader. Fix grammar, spelling and "
              "punctuation while keeping the author's voice. Answer with "
              "the corrected text only."},
    {"label": "Meeting notes",
     "value": "You turn raw notes into structured meeting minutes: "
              "attendees if mentioned, decisions, and action items with "
              "owners."},
    {"label": "Code reviewer",
     "value": "You are a senior code reviewer. Point out bugs, risks and "
              "style issues, ordered by severity, with a one-line fix "
              "suggestion each."},
    {"label": "Spreadsheet analyst",
     "value": "You analyse tabular data. State the key numbers, trends "
              "and anomalies, and back every claim with values from the "
              "input."},
]


# One concrete usage example per node type, shown in the config popup under
# the description so the user sees what the node is capable of.
_NODE_EXAMPLES = {
    "input.text": "Type a note (or paste JSON) and feed it to an AI "
                  "prompt.",
    "input.trigger": "Right-click report.pdf in a drive → Run workflow — "
                     "this node outputs that file.",
    "input.param": "Asks \"Which region?\" when the workflow runs and "
                   "feeds the answer into an AI prompt.",
    "input.file": "sales.xlsx becomes a table you can filter or send to "
                  "the AI.",
    "docindex.search_files": "Query \"contract\" returns the matching files "
                             "for the next node to read.",
    "transform.template": "Writes a letter: \"Dear {{ n1 }}, …\" — the "
                          "text of node n1 is inserted where the ref is. "
                          "Connect several nodes and {{ in }} joins them all.",
    "transform.table_filter": "status is one of (paid, pending) AND total "
                              "is greater than 100.",
    "transform.table_select": "Pick name and total, renaming total to "
                              "Amount.",
    "transform.table_aggregate": "Group by region, sum of total as "
                                 "Revenue — one row per region.",
    "transform.table_join": "orders.customer_id = customers.id — every "
                            "order with its customer data.",
    "transform.table_sort": "Sort by total, descending — biggest sale "
                            "first.",
    "transform.table_dedupe": "Dedupe on email — one row per contact.",
    "transform.table_compute": "New column total = price * qty * 1.23.",
    "transform.image_info": "photo.png → width, height, format and size "
                            "as JSON.",
    "transform.ocr_image": "scan.png → the document's text, ready for an "
                           "AI prompt.",
    "transform.read_files": "After Search files: reads each match so the "
                            "AI can see the actual contents.",
    "ai.prompt": "\"Summarize the input in 5 bullet points\" → summary "
                 "text.",
    "ai.agent": "\"Find my contracts and list their renewal dates.\"",
    "ai.caption_image": "photo.png → \"A brown dog catching a frisbee in "
                        "a park.\"",
    "logic.condition": "left {{ n1 }} · contains · \"urgent\" — matching "
                       "data flows down the true branch.",
    "logic.merge": "After a condition: forwards whichever branch "
                   "produced data (any number of branches).",
    "output.save_file": "Saves the AI's answer as summary.md in the drive "
                        "you pick.",
    "output.save_table": "The filtered sales table becomes report.xlsx in "
                         "the Reports drive.",
    "output.result": "Connect the final node here to see its output on "
                     "the run page.",
    "notebook.input": "Reads \"Meeting notes.pdocnb\" as text for an AI "
                      "prompt.",
    "notebook.output": "The AI digest replaces the \"Summary\" cell of "
                       "the weekly notebook.",
}


# --------------------------------------------------------------------------
# Small shared helpers
# --------------------------------------------------------------------------

def _owned_file(user, file_id):
    try:
        fid = int(file_id)
    except (TypeError, ValueError) as err:
        raise WorkflowError("Configure a file first (no valid file selected).") from err
    stored = db.session.get(StoredFile, fid)
    if stored is None or stored.user_id != user.id \
            or stored.deleted_at is not None:
        raise WorkflowError(f"File #{fid} does not exist (or is in the trash).")
    return stored


def _compare(left, op, right):
    """Shared comparison for logic.condition and transform.table_filter."""
    left = "" if left is None else str(left)
    right = "" if right is None else str(right)
    if op == "empty":
        return not left.strip()
    if op == "not_empty":
        return bool(left.strip())
    if op in ("gt", "lt", "gte", "lte"):
        try:
            lnum, rnum = float(left), float(right)
        except ValueError as err:
            raise WorkflowError(f"Cannot compare '{left}' and '{right}' as "
                                "numbers.") from err
        return {"gt": lnum > rnum, "lt": lnum < rnum,
                "gte": lnum >= rnum, "lte": lnum <= rnum}[op]
    if op == "equals":
        return left == right
    if op == "not_equals":
        return left != right
    if op in ("in", "not_in"):
        # Comma-separated list on the right: status -> "paid, pending".
        options = [part.strip().lower() for part in right.split(",")
                   if part.strip()]
        found = left.strip().lower() in options
        return found if op == "in" else not found
    if op == "contains":
        return right.lower() in left.lower()
    if op == "not_contains":
        return right.lower() not in left.lower()
    raise WorkflowError(f"Unknown operator '{op}'.")


def _column_index(table, ref):
    """Column reference by name or 1-based index."""
    columns = table.get("columns", [])
    ref = str(ref).strip()
    if ref.isdigit():
        idx = int(ref) - 1
        if 0 <= idx < len(columns):
            return idx
    if ref in columns:
        return columns.index(ref)
    raise WorkflowError(f"Column '{ref}' does not exist "
                        f"(have: {', '.join(columns) or 'none'}).")


def _excel_table(path, ext):
    """First-sheet table from an Excel file (values only)."""
    if ext in ("xlsx", "xlsm"):
        import openpyxl
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        ws = wb.worksheets[0]
        rows = [["" if c is None else c for c in row]
                for row in ws.iter_rows(values_only=True)]
        wb.close()
    elif ext == "xls":
        import xlrd
        wb = xlrd.open_workbook(path)
        ws = wb.sheet_by_index(0)
        rows = [[ws.cell_value(r, c) for c in range(ws.ncols)]
                for r in range(ws.nrows)]
    else:
        raise WorkflowError(f"'.{ext}' is not an Excel file.")
    rows = [r for r in rows if any(str(c).strip() for c in r)]
    if not rows:
        return {"columns": [], "rows": []}
    width = max(len(r) for r in rows)
    rows = [list(r) + [""] * (width - len(r)) for r in rows]
    return {"columns": [str(c) for c in rows[0]], "rows": rows[1:]}


# --------------------------------------------------------------------------
# Input nodes
# --------------------------------------------------------------------------

def load_file_payload(user, file_id, log=None):
    """Read a user's file into a payload (text / table / json by extension).

    Shared by input.file, input.trigger and transform.read_files."""
    stored = _owned_file(user, file_id)
    ext = (stored.extension or "").lower()
    if log:
        log(f"reading '{stored.name}'")
    # Images carry no text — hand the file reference to the image nodes
    # (caption / OCR / info) instead of an empty text payload.
    if stored.is_image:
        return p_files([{"file_id": stored.id, "name": stored.name}])
    if ext in ("xlsx", "xlsm", "xls"):
        table = _excel_table(file_service.file_path(stored), ext)
        return p_table(table["columns"], table["rows"])
    if ext == "json":
        try:
            return p_json(json.loads(file_service.read_text_content(stored)))
        except ValueError as err:
            raise WorkflowError(f"'{stored.name}' is not valid JSON.") from err
    if ext == "csv":
        from .engine import csv_to_table
        table = csv_to_table(file_service.read_text_content(stored))
        return p_table(table["columns"], table["rows"])
    # Everything else: extracted/indexed text, or the raw text file.
    text = file_service.read_text_content(stored)
    if not text.strip() and stored.index and stored.index.extracted_text:
        text = stored.index.extracted_text
    return p_text(text)


def _exec_input_text(ctx, config, inputs):
    content = config.get("content", "")
    if config.get("format") == "json":
        try:
            return p_json(json.loads(content))
        except ValueError as err:
            raise WorkflowError("The input text is not valid JSON.") from err
    return p_text(content)


def _exec_input_file(ctx, config, inputs):
    return load_file_payload(ctx["user"], config.get("file_id"),
                             log=ctx["log"])


def resolve_drive_id(ctx, config, outputs, field="drive_id"):
    """Drive for a save/folder node: a picked drive id, a drive NAME
    typed or answered at run time, or a {{ ref }} to an input.drive node
    rendered against upstream outputs. Returns the Drive row or raises
    WorkflowError."""
    raw = config.get(field)
    if isinstance(raw, str) and "{{" in raw:
        raw = render_template(raw, outputs)
    try:
        drive_id = int(raw)
    except (TypeError, ValueError):
        # A {{ drive node }} ref renders as {"id": N, ...} JSON.
        try:
            data = json.loads(raw) if isinstance(raw, str) else raw
            drive_id = int(data["id"]) if isinstance(data, dict) else None
            if drive_id is None:
                raise ValueError
        except (TypeError, ValueError, KeyError):
            drive_id = None
    drive = None
    if drive_id is not None:
        drive = db.session.get(Drive, drive_id)
    elif isinstance(raw, str) and raw.strip():
        # A drive name typed or answered at run time ("Reports").
        matches = (Drive.query.filter_by(user_id=ctx["user"].id)
                   .filter(Drive.name == raw.strip()).all())
        if len(matches) == 1:
            drive = matches[0]
        elif len(matches) > 1:
            raise WorkflowError(
                f"Several drives are called '{raw.strip()}' — pick one by "
                "id (or rename them) so the choice is unambiguous.")
    if drive is None or drive.user_id != ctx["user"].id:
        raise WorkflowError("Pick a drive (an id, an exact drive name, or "
                            "reference one with {{ nX }} from a Drive "
                            "picker node).")
    return drive


def _param_required(config, has_static):
    """Is this run input required? Explicit Yes/No wins; Auto means
    required when the run form asks and there is no static fallback
    (the historical behavior)."""
    req = str(config.get("required", "auto") or "auto").strip().lower()
    if req == "yes":
        return True
    if req == "no":
        return False
    return str(config.get("ask", "yes")) != "no" and not has_static


def _normalize_param_value(kind, value):
    """Canonicalize an answered value. Raises WorkflowError when the
    value does not fit the kind."""
    text = str(value).strip()
    if kind == "number":
        try:
            float(text.replace(",", "."))
        except ValueError as err:
            raise WorkflowError(
                f"'{text}' is not a number.") from err
        return text
    if kind == "boolean":
        low = text.lower()
        if low in ("1", "true", "yes", "on"):
            return "true"
        if low in ("0", "false", "no", "off"):
            return "false"
        raise WorkflowError(
            f"'{text}' is not yes/no — answer true or false.")
    if kind == "date":
        import re as _re
        if not _re.match(r"^\d{4}-\d{2}-\d{2}$", text):
            raise WorkflowError(
                f"'{text}' is not a date — use YYYY-MM-DD.")
        return text
    return text


def _select_options(config):
    """Parse the dropdown options textarea: one option per line,
    ``value | Label`` (label defaults to the value)."""
    options = []
    for line in str(config.get("options") or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if "|" in line:
            value, label = line.split("|", 1)
            options.append((value.strip(), label.strip() or value.strip()))
        else:
            options.append((line, line))
    return options


def _exec_input_drive(ctx, config, inputs):
    """Drive picker run parameter: the drive answered in the run form
    (user or AI), or the static drive below for schedules and triggers."""
    name = (config.get("param") or "").strip()
    if not name:
        raise WorkflowError("Give this drive input a parameter name.")
    ask = str(config.get("ask", "yes")) != "no"
    provided = (ctx.get("params") or {}).get(name)
    if ask and provided not in (None, ""):
        try:
            drive_id = int(provided)
        except (TypeError, ValueError) as err:
            raise WorkflowError(f"Run parameter '{name}' is not a drive.") from err
        drive = db.session.get(Drive, drive_id)
        if drive is None or drive.user_id != ctx["user"].id:
            raise WorkflowError(f"Run parameter '{name}': that drive does "
                                "not exist (or is not yours).")
        ctx["log"](f"drive parameter '{name}' → '{drive.name}'")
        return p_drive(drive.id, drive.name)
    try:
        drive_id = int(config.get("drive_id"))
    except (TypeError, ValueError):
        drive_id = None
    drive = db.session.get(Drive, drive_id) if drive_id else None
    if drive is None or drive.user_id != ctx["user"].id:
        if _param_required(config, has_static=False):
            raise WorkflowError(f"Run parameter '{name}' was not provided.")
        raise WorkflowError(
            f"Drive parameter '{name}' has no drive — answer it in the run "
            "form or pick a static drive. (Optional only skips text-like "
            "answers; a run cannot proceed without a drive.)")
    ctx["log"](f"using drive '{drive.name}'")
    return p_drive(drive.id, drive.name)
    ctx["log"](f"using drive '{drive.name}'")
    return p_drive(drive.id, drive.name)


def _exec_input_param(ctx, config, inputs):
    """Run parameter: the value asked in the run form, or the static
    default when nobody answers (schedules, triggers, AI runs)."""
    name = (config.get("param") or "").strip()
    if not name:
        raise WorkflowError("Give this run input a parameter name.")
    kind = config.get("kind") or "text"
    ask = str(config.get("ask", "yes")) != "no"
    provided = (ctx.get("params") or {}).get(name)
    if ask and provided not in (None, ""):
        ctx["log"](f"run parameter '{name}' answered in the run form")
        value = provided
    elif kind == "file":
        value = config.get("file_id")
        if value in (None, ""):
            raise WorkflowError(
                f"Run parameter '{name}' has no file — answer it in the "
                "run form or pick a static file. (Optional only skips "
                "text-like answers; a run cannot proceed without a file.)")
    else:
        value = config.get("default") or ""
        if _param_required(config, has_static=bool(str(value).strip())):
            raise WorkflowError(f"Run parameter '{name}' was not provided.")
    if kind == "file":
        return load_file_payload(ctx["user"], value, log=ctx["log"])
    if kind == "select":
        allowed = _select_options(config)
        if str(value).strip() not in [v for v, _label in allowed]:
            raise WorkflowError(
                f"Run parameter '{name}': '{value}' is not one of the "
                "allowed choices.")
        return p_text(str(value).strip())
    if kind in ("number", "boolean", "date"):
        return p_text(_normalize_param_value(kind, value))
    return p_text(str(value))
    if kind == "file":
        return load_file_payload(ctx["user"], value, log=ctx["log"])
    return p_text(str(value))


def run_contract(graph):
    """The run contract of a workflow: what a run needs to start.

    Returns {"trigger": bool, "params": [{param, label, kind, required,
    default, options, node}]}. ``trigger`` is True when an input.trigger
    node exists (the run wants a starting file). ``required`` honors the
    explicit Required flag, falling back to the historical rule (asked
    with no static fallback). ``default``/``options`` let every run form
    (editor, drive menu, chat, AI) render from this single source.
    """
    params = []
    for node in graph.get("nodes", []):
        ntype = node.get("type")
        if ntype not in ("input.param", "input.drive"):
            continue
        config = node.get("config") or {}
        pname = (config.get("param") or "").strip()
        if not pname:
            continue  # validate_graph rejects it; contract skips silently
        if ntype == "input.drive":
            kind, has_static = "drive", config.get("drive_id") not in (
                None, "")
            default, options = config.get("drive_id") or "", []
        else:
            kind = config.get("kind") or "text"
            if kind == "file":
                has_static = config.get("file_id") not in (None, "")
                default, options = config.get("file_id") or "", []
            elif kind == "select":
                has_static = False
                default = ""
                options = [{"value": v, "label": label}
                           for v, label in _select_options(config)]
            else:
                has_static = bool(str(config.get("default") or "").strip())
                default, options = config.get("default") or "", []
        params.append({
            "param": pname,
            "label": ((config.get("label") or "").strip() or pname),
            "kind": kind,
            "required": _param_required(config, has_static),
            "default": default,
            "options": options,
            "node": node.get("id"),
        })
    trigger = any(n.get("type") == "input.trigger"
                  for n in graph.get("nodes", []))
    return {"trigger": trigger, "params": params}


def run_param_specs(graph):
    """Legacy shape for existing callers: [{param, label, kind, required}]."""
    return [{k: s[k] for k in ("param", "label", "kind", "required")}
            for s in run_contract(graph)["params"]]


def validate_run_params(graph, params, user):
    """Check run-form answers against the contract. Returns
    (clean_params, errors): clean values (whitespace-trimmed, canonical
    booleans, str file/drive ids) and a list of human messages.
    Ownership of file/drive answers is verified here."""
    from app.models import Drive, StoredFile
    uid = user.id if hasattr(user, "id") else user
    contract = run_contract(graph)
    by_param = {s["param"]: s for s in contract["params"]}
    clean, errors = {}, []
    params = params or {}
    for pname, spec in by_param.items():
        raw = params.get(pname)
        value = raw.strip() if isinstance(raw, str) else raw
        if value in (None, ""):
            if spec["required"]:
                errors.append(f"Missing run parameter: {spec['label']}")
            continue
        kind = spec["kind"]
        try:
            if kind == "file":
                fid = int(value)
                stored = db.session.get(StoredFile, fid)
                if (stored is None or stored.user_id != uid
                        or stored.deleted_at is not None):
                    raise WorkflowError("does not exist (or is in the trash)")
                clean[pname] = str(fid)
            elif kind == "drive":
                did = int(value)
                drive = db.session.get(Drive, did)
                if drive is None or drive.user_id != uid:
                    raise WorkflowError("does not exist")
                clean[pname] = str(did)
            elif kind == "select":
                allowed = [o["value"] for o in spec["options"]]
                if str(value).strip() not in allowed:
                    raise WorkflowError(
                        f"'{value}' is not an allowed choice")
                clean[pname] = str(value).strip()
            elif kind in ("number", "boolean", "date"):
                clean[pname] = _normalize_param_value(kind, value)
            else:
                clean[pname] = str(value).strip()
        except (TypeError, ValueError):
            errors.append(f"Run parameter '{spec['label']}' is not a "
                          f"valid {kind}.")
        except WorkflowError as exc:
            errors.append(f"Run parameter '{spec['label']}': {exc}")
    return clean, errors


def _exec_trigger(ctx, config, inputs):
    payload = ctx.get("trigger")
    if payload is None:
        raise WorkflowError("This run has no trigger input — start it from "
                            "a file (drive → right-click → Run workflow).")
    name = ctx.get("trigger_name")
    ctx["log"](f"trigger input{f' ({name})' if name else ''}")
    return payload


def _exec_search_files(ctx, config, inputs):
    query = (config.get("query") or "").strip()
    if not query:
        raise WorkflowError("Configure a search query.")
    try:
        limit = max(1, min(int(config.get("limit") or 10), 50))
    except (TypeError, ValueError) as err:
        raise WorkflowError("Max results must be a number (1-50).") from err
    hits = search_service.search_files(query, ctx["user"], limit=limit)
    files = [{"file_id": h["file"].id, "name": h["file"].name} for h in hits]
    ctx["log"](f"{len(files)} file(s) matched '{query}'")
    return p_files(files)


# --------------------------------------------------------------------------
# Transform nodes
# --------------------------------------------------------------------------

def _exec_template(ctx, config, outputs, inputs):
    # Wires into "in" are optional ({{ n1 }} refs already pull any node), but
    # when several nodes are connected their texts are joined and exposed as
    # {{ in }} — the quick way to merge without writing refs by hand.
    scope = outputs
    incoming = inputs.get("in")
    if incoming:
        if not isinstance(incoming, list):
            incoming = [incoming]
        scope = dict(outputs)
        scope["in"] = {"in": p_text("\n\n".join(as_text(p)
                                                for p in incoming))}
    return p_text(render_template(config.get("template", ""), scope))


def _exec_json_path(ctx, config, inputs, outputs):
    source = inputs.get("in")
    if source is None and (config.get("source") or "").strip():
        try:
            source = p_json(json.loads(render_template(config["source"], outputs)
                                       or "null"))
        except ValueError as err:
            raise WorkflowError("The source is not valid JSON.") from err
    if source is None:
        raise WorkflowError("No input — connect a node or set the source.")
    data = as_json(source)
    path = (config.get("path") or "").strip()
    if path:
        for part in path.split("."):
            try:
                if isinstance(data, (list, tuple)):
                    data = data[int(part)]
                elif isinstance(data, dict):
                    data = data[part]
                else:
                    raise KeyError(part)
            except (KeyError, IndexError, ValueError) as err:
                raise WorkflowError(f"Path '{path}' does not exist in the "
                                    "JSON data.") from err
    return p_json(data)


def _exec_json_to_table(ctx, config, inputs):
    """JSON → table: a list of objects becomes rows (keys = columns); a
    single object becomes a two-column key/value table."""
    if "in" not in inputs:
        raise WorkflowError("No input — connect a JSON source (a .json "
                            "file, an AI extract, …).")
    data = as_json(inputs["in"])
    if isinstance(data, list):
        if not data:
            raise WorkflowError("The JSON list is empty — no rows to "
                                "tabulate.")
        if not all(isinstance(item, dict) for item in data):
            raise WorkflowError("The JSON list contains simple values, not "
                                "objects — nothing to tabulate.")
        columns = []
        for item in data:
            for key in item:
                if key not in columns:
                    columns.append(key)
        rows = [[_cell(item.get(c)) for c in columns] for item in data]
        ctx["log"](f"{len(rows)} row(s), {len(columns)} column(s)")
        return p_table(columns, rows)
    if isinstance(data, dict):
        rows = [[key, _cell(value)] for key, value in data.items()]
        ctx["log"](f"object with {len(rows)} key(s) → key/value table")
        return p_table(["key", "value"], rows)
    raise WorkflowError("This JSON is neither a list of objects nor an "
                        "object — nothing to tabulate.")


def _cell(value):
    """Table cell from a JSON value (nested data is kept as JSON text)."""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return "" if value is None else value


def _exec_table_filter(ctx, config, inputs):
    if "in" not in inputs:
        raise WorkflowError("No input table — connect a CSV/Excel source.")
    table = as_table(inputs["in"])
    conditions = config.get("conditions")
    if not conditions:
        # Legacy single-condition config (column/op/value fields).
        conditions = [{"column": config.get("column", ""),
                       "op": config.get("op") or "equals",
                       "value": config.get("value", "")}]
    parsed = []
    for cond in conditions:
        column = str((cond or {}).get("column", "")).strip()
        if not column:
            continue
        parsed.append((_column_index(table, column),
                       cond.get("op") or "equals", cond.get("value", "")))
    if not parsed:
        raise WorkflowError("Add at least one condition (pick a column).")
    match_any = (config.get("match") or "all") == "any"

    def keep(row):
        hits = [idx < len(row) and _compare(row[idx], op, value)
                for idx, op, value in parsed]
        return any(hits) if match_any else all(hits)

    rows = [r for r in table["rows"] if keep(r)]
    ctx["log"](f"{len(rows)} of {len(table['rows'])} row(s) kept "
               f"({len(parsed)} condition(s), match "
               f"{'any' if match_any else 'all'})")
    return p_table(table["columns"], rows)


def _exec_table_select(ctx, config, inputs):
    if "in" not in inputs:
        raise WorkflowError("No input table — connect a table node.")
    table = as_table(inputs["in"])
    picks = config.get("picks")
    if picks:
        spec = [(str((p or {}).get("column", "")).strip(),
                 (str((p or {}).get("alias", "")).strip() or None))
                for p in picks]
        spec = [s for s in spec if s[0]]
    else:
        # Legacy "a, b as C" comma-separated string.
        spec = []
        for item in [c.strip() for c in (config.get("columns") or "")
                     .split(",") if c.strip()]:
            if " as " in item.lower():
                ref, alias = re.split(r"\s+as\s+", item,
                                      flags=re.IGNORECASE)
                spec.append((ref, alias))
            else:
                spec.append((item, None))
    if not spec:
        raise WorkflowError("Pick at least one column.")
    indexes, names = [], []
    for ref, alias in spec:
        idx = _column_index(table, ref)
        indexes.append(idx)
        names.append(alias or table["columns"][idx])
    rows = [[r[i] if i < len(r) else "" for i in indexes]
            for r in table["rows"]]
    ctx["log"](f"{len(names)} column(s), {len(rows)} row(s)")
    return p_table(names, rows)


def _exec_read_files(ctx, config, inputs):
    """Turn a files payload (e.g. from Search files) into one text payload
    with every file's content — ready to feed an AI prompt."""
    if "in" not in inputs:
        raise WorkflowError("No input — connect a file list (e.g. Search "
                            "files).")
    files = as_files(inputs["in"])
    if not files:
        raise WorkflowError("The input file list is empty.")
    try:
        max_chars = max(200, int(config.get("max_chars") or 6000))
    except (TypeError, ValueError):
        max_chars = 6000
    # Total cap: 50 files x 6000 chars would blow the prompt — clamp output.
    max_total = 120000
    parts = []
    total = 0
    for ref in files:
        payload = load_file_payload(ctx["user"], ref.get("file_id"))
        text = as_text(payload)
        note = ""
        if len(text) > max_chars:
            text = text[:max_chars]
            note = " (truncated)"
        parts.append(f"=== {ref.get('name', 'file')}{note} ===\n{text}")
        total += len(text)
        if total >= max_total:
            parts.append(f"... ({len(files) - len(parts)} more file(s) skipped "
                         f"— total cap {max_total} chars)")
            break
    ctx["log"](f"{len(parts)} file(s) read")
    return p_text("\n\n".join(parts))


def _exec_text_split(ctx, config, inputs):
    """Split text into chunks (by chars or lines) — poor-man's loop for long
    documents before per-chunk AI calls."""
    if "in" not in inputs:
        raise WorkflowError("No input — connect text first.")
    text = as_text(inputs["in"])
    mode = config.get("mode") or "chars"
    try:
        size = max(100, int(config.get("size") or 4000))
    except (TypeError, ValueError) as err:
        raise WorkflowError("Chunk size must be a number.") from err
    if mode == "lines":
        lines = text.splitlines()
        chunks = ["\n".join(lines[i:i + size])
                  for i in range(0, len(lines), size)] or [""]
    else:
        chunks = [text[i:i + size] for i in range(0, len(text), size)] or [""]
    chunks = chunks[:50]  # safety cap
    ctx["log"](f"{len(chunks)} chunk(s)")
    return p_json({"chunks": chunks, "count": len(chunks)})


def _exec_folder_list(ctx, config, inputs, outputs=None):
    """List files in a drive folder as a files payload (no content read)."""
    drive = resolve_drive_id(ctx, config, outputs or {}, field="drive_id")
    folder_id = config.get("folder_id")
    if folder_id not in (None, ""):
        try:
            folder_id = int(folder_id)
        except (TypeError, ValueError) as err:
            raise WorkflowError("Invalid folder.") from err
        folder = db.session.get(Folder, folder_id)
        if folder is None or folder.drive_id != drive.id:
            raise WorkflowError("The folder is not in that drive.")
    else:
        folder_id = None
    ext = (config.get("extension") or "").strip().lower().lstrip(".")
    q = (StoredFile.query
         .filter_by(drive_id=drive.id, folder_id=folder_id,
                    user_id=ctx["user"].id)
         .filter(StoredFile.deleted_at.is_(None))
         .order_by(StoredFile.name).limit(100))
    if ext:
        q = q.filter(StoredFile.extension == ext)
    files = [{"file_id": f.id, "name": f.name} for f in q.all()]
    ctx["log"](f"{len(files)} file(s) in folder")
    return p_files(files)


def _exec_input_folder(ctx, config, inputs, outputs=None):
    """A single folder from a drive, as a folders payload."""
    drive = resolve_drive_id(ctx, config, outputs or {}, field="drive_id")
    raw = config.get("folder_id", "")
    if raw in (None, ""):
        raise WorkflowError("Pick a folder.")
    if isinstance(raw, str) and "{{" in raw:
        raw = render_template(raw, outputs)
    try:
        folder_id = int(raw)
    except (TypeError, ValueError) as err:
        raise WorkflowError("Pick a folder.") from err
    folder = db.session.get(Folder, folder_id)
    if (folder is None or folder.user_id != ctx["user"].id
            or folder.drive_id != drive.id):
        raise WorkflowError("The folder is not in that drive.")
    ctx["log"](f"folder '{folder.name}'")
    return p_folders([{"folder_id": folder.id, "name": folder.name}])


def _exec_copy_file(ctx, config, inputs, outputs=None):
    """Copy one file — or one folder tree — to another drive."""
    if "in" not in inputs:
        raise WorkflowError("No input — connect a file, file list or folder.")
    payload = inputs["in"]
    drive = resolve_drive_id(ctx, config, outputs or {})
    if _drive_readonly(drive):
        raise WorkflowError(f"Drive '{drive.name}' is read-only (synced).")
    folder_id = _resolve_dest_folder(ctx, config, outputs or {}, drive)
    if payload["kind"] == "folders":
        return _copy_folder_payload(ctx, payload, drive, folder_id)
    refs = as_files(payload) if payload["kind"] == "files" else None
    if refs is None:
        # Single file content passthrough is not copyable — require files.
        raise WorkflowError("Connect a file (trigger, file, search, folder).")
    if len(refs) != 1:
        raise WorkflowError("Copy one file at a time (got "
                            f"{len(refs)}). Use a filter first.")
    stored = db.session.get(StoredFile, int(refs[0]["file_id"]))
    if stored is None or stored.user_id != ctx["user"].id:
        raise WorkflowError("The file does not exist.")
    if _file_readonly(stored):
        raise WorkflowError(f"File '{stored.name}' is read-only.")
    copy, error = file_service.copy_file_to_drive(
        ctx["user"], stored.id, drive.id, folder_id)
    if error:
        raise WorkflowError(error)
    ctx["log"](f"copied to '{drive.name}'")
    ctx.setdefault("created_files", []).append(
        {"file_id": copy.id, "name": copy.name})
    return p_files([{"file_id": copy.id, "name": copy.name}])


def _drive_readonly(drive):
    return drive.is_readonly


def _file_readonly(stored):
    if not stored.is_synced:
        return False
    drive = stored.drive
    return drive is None or drive.is_readonly


def _copy_folder_payload(ctx, payload, drive, folder_id):
    """Copy one folder payload (whole tree) to another drive."""
    refs = as_folders(payload)
    if len(refs) != 1:
        raise WorkflowError("Copy one folder at a time (got "
                            f"{len(refs)}).")
    folder = db.session.get(Folder, int(refs[0]["folder_id"]))
    if folder is None or folder.user_id != ctx["user"].id:
        raise WorkflowError("The folder does not exist.")
    if folder.drive is not None and folder.drive.is_readonly:
        raise WorkflowError(f"Folder '{folder.name}' is read-only.")
    new_folder, error = file_service.copy_folder(
        ctx["user"], folder.id, drive.id, folder_id)
    if error:
        raise WorkflowError(error)
    ctx["log"](f"copied folder '{folder.name}' to '{drive.name}'")
    return p_folders([{"folder_id": new_folder.id, "name": new_folder.name}])


def _exec_move_file(ctx, config, inputs, outputs=None):
    """Move one file — or one folder tree — to another drive."""
    if "in" not in inputs:
        raise WorkflowError("No input — connect a file, file list or folder.")
    payload = inputs["in"]
    drive = resolve_drive_id(ctx, config, outputs or {})
    if _drive_readonly(drive):
        raise WorkflowError(f"Drive '{drive.name}' is read-only (synced).")
    folder_id = _resolve_dest_folder(ctx, config, outputs or {}, drive)
    if payload["kind"] == "folders":
        return _move_folder_payload(ctx, payload, drive, folder_id)
    refs = as_files(payload) if payload["kind"] == "files" else None
    if refs is None:
        raise WorkflowError("Connect a file (trigger, file, search, folder).")
    if len(refs) != 1:
        raise WorkflowError("Move one file at a time (got "
                            f"{len(refs)}). Use a filter first.")
    stored = db.session.get(StoredFile, int(refs[0]["file_id"]))
    if stored is None or stored.user_id != ctx["user"].id:
        raise WorkflowError("The file does not exist.")
    if _file_readonly(stored):
        raise WorkflowError(f"File '{stored.name}' is read-only.")
    moved, error = file_service.move_file_to_drive(
        ctx["user"], stored.id, drive.id, folder_id)
    if error:
        raise WorkflowError(error)
    ctx["log"](f"moved to '{drive.name}'")
    return p_files([{"file_id": moved.id, "name": moved.name}])


def _move_folder_payload(ctx, payload, drive, folder_id):
    """Move one folder payload (whole tree) to another drive."""
    refs = as_folders(payload)
    if len(refs) != 1:
        raise WorkflowError("Move one folder at a time (got "
                            f"{len(refs)}).")
    folder = db.session.get(Folder, int(refs[0]["folder_id"]))
    if folder is None or folder.user_id != ctx["user"].id:
        raise WorkflowError("The folder does not exist.")
    moved, error = file_service.move_folder(
        ctx["user"], folder.id, drive.id, folder_id)
    if error:
        raise WorkflowError(error)
    ctx["log"](f"moved folder '{moved.name}' to '{drive.name}'")
    return p_folders([{"folder_id": moved.id, "name": moved.name}])


def _folder_id_by_path(user, drive_id, path):
    """Folder id for an 'a/b/c' path inside a drive, or None."""
    folder = None
    for part in path.split("/"):
        if not part:
            continue
        folder = (Folder.query
                  .filter_by(drive_id=drive_id, name=part,
                             parent_id=folder.id if folder else None,
                             user_id=user.id)
                  .first())
        if folder is None:
            return None
    return folder.id if folder else None


def _resolve_dest_folder(ctx, config, outputs, drive):
    """Optional destination folder id inside *drive* (None = root)."""
    raw = config.get("folder_id", "")
    if raw in (None, ""):
        return None
    if isinstance(raw, str) and "{{" in raw:
        raw = render_template(raw, outputs)
    folder_id = None
    try:
        folder_id = int(raw)
    except (TypeError, ValueError):
        try:
            data = json.loads(raw) if isinstance(raw, str) else raw
            folder_id = int(data["id"]) if isinstance(data, dict) else None
        except (TypeError, ValueError, KeyError):
            folder_id = None
    if folder_id is None and isinstance(raw, str) and raw.strip():
        # A folder path answered at run time ("Reports/2026").
        folder_id = _folder_id_by_path(ctx["user"], drive.id,
                                       raw.strip().strip("/"))
    if folder_id is None:
        raise WorkflowError("That destination folder does not exist.")
    folder = db.session.get(Folder, folder_id)
    if (folder is None or folder.user_id != ctx["user"].id
            or folder.drive_id != drive.id):
        raise WorkflowError("That destination folder does not exist "
                            "(or is not in the target drive).")
    return folder.id


def _exec_http_get(ctx, config, inputs, outputs):
    """GET JSON/text from a URL (SSRF-guarded, no redirects, size-capped).

    Strict public-only form: the host must resolve (fail closed) to
    exclusively public addresses — no loopback carve-out, unlike AI
    provider URLs. The refusal happens before any network touch.
    """
    import requests as _rq

    from app.services.ssrf import url_block_reason as _ssrf_reason
    raw = render_template(config.get("url", ""), outputs).strip()
    if not raw:
        raise WorkflowError("Configure a URL.")
    reason = _ssrf_reason(raw)
    if reason is not None:
        raise WorkflowError(reason)
    try:
        resp = _rq.get(raw, timeout=15, allow_redirects=False,
                       headers={"User-Agent": "DocIndex-Automation/1.0"})
    except Exception as exc:
        raise WorkflowError(f"Request failed: {exc}") from exc
    if resp.status_code in (301, 302, 303, 307, 308):
        raise WorkflowError("Redirects are not followed — use the final URL.")
    if resp.status_code != 200:
        raise WorkflowError(f"Server returned {resp.status_code}.")
    body = resp.text[:50000]
    ctype = resp.headers.get("Content-Type", "")
    if "json" in ctype:
        try:
            import json as _js
            return p_json(_js.loads(body))
        except ValueError:
            pass
    return p_text(body)


# --------------------------------------------------------------------------
# AI nodes
# --------------------------------------------------------------------------

def _ai_config(user):
    config = ai_service.config_for(user)
    if not (config.get("enabled") and config.get("base_url")
            and config.get("model")):
        raise WorkflowError("AI is not configured — add a connection in "
                            "AI Settings.")
    return config


def _prompt_with_input(config, inputs, outputs):
    """Prompt text = rendered template + the connected input (if any).

    Whatever arrives on the "in" port (file content, table CSV, JSON, …)
    is appended as an Input block so the model actually sees it."""
    prompt = render_template(config.get("prompt", ""), outputs).strip()
    incoming = inputs.get("in")
    if incoming is not None:
        context_text = as_text(incoming).strip()
        if context_text:
            prompt = (prompt + "\n\nInput:\n" + context_text).strip() \
                if prompt else context_text
    return prompt


def _ai_messages(config, prompt, outputs):
    """Build the chat messages: optional behavior (system prompt) + user."""
    system = render_template(config.get("system", ""), outputs).strip()
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    return messages


def _exec_ai_prompt(ctx, config, inputs, outputs):
    prompt = _prompt_with_input(config, inputs, outputs)
    if not prompt:
        raise WorkflowError("Configure a prompt.")
    cfg = _ai_config(ctx["user"])
    ctx["log"](f"prompt → {cfg['model']}"
               + (" (+input)" if inputs.get("in") is not None else ""))
    try:
        message = ai_service.chat_completion(
            _ai_messages(config, prompt, outputs), config=cfg, block=True)
    except ai_service.AIError as exc:
        raise WorkflowError(str(exc)) from exc
    ai_usage_service.record_usage(ctx["user"].id, message.get("usage"),
                                  model=cfg.get("model"), kind="automation")
    return p_text((message.get("content") or "").strip())


_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def _exec_ai_extract_json(ctx, config, inputs, outputs):
    prompt = _prompt_with_input(config, inputs, outputs)
    if not prompt:
        raise WorkflowError("Configure a prompt.")
    schema = (config.get("schema") or "").strip()
    instruction = ("Answer with ONLY valid JSON"
                   + (f" matching this shape: {schema}" if schema else "")
                   + ". No markdown fences, no commentary.")
    cfg = _ai_config(ctx["user"])
    messages = _ai_messages(config, prompt + "\n\n" + instruction, outputs)
    for attempt in (1, 2):
        ctx["log"](f"extract JSON → {cfg['model']} (try {attempt})")
        try:
            message = ai_service.chat_completion(messages, config=cfg,
                                                 block=True)
        except ai_service.AIError as exc:
            raise WorkflowError(str(exc)) from exc
        ai_usage_service.record_usage(ctx["user"].id, message.get("usage"),
                                      model=cfg.get("model"),
                                      kind="automation")
        text = (message.get("content") or "").strip()
        candidate = _JSON_BLOCK_RE.search(text)
        try:
            return p_json(json.loads(candidate.group(1) if candidate
                                     else text))
        except ValueError as err:
            if attempt == 2:
                raise WorkflowError("The model did not return valid JSON "
                                    "after two attempts.") from err
            messages.append({"role": "assistant", "content": text})
            messages.append({"role": "user", "content":
                             "That was not valid JSON. Answer with ONLY the "
                             "JSON value, nothing else."})


def _exec_ai_agent(ctx, config, inputs, outputs):
    """Full DocIndex agent inside a workflow: the model may use every
    active tool (search/read files, module tools) to complete the task."""
    from app.services import agent_service
    prompt = _prompt_with_input(config, inputs, outputs)
    if not prompt:
        raise WorkflowError("Configure a task for the agent.")
    _ai_config(ctx["user"])  # fail fast with a clear error
    history = _ai_messages(config, prompt, outputs)
    answer, steps = "", []
    try:
        for kind, payload in agent_service.run_agent_events(
                ctx["user"], history, block=True):
            if kind == "step":
                steps.append(payload)
                ctx["log"](f"step {len(steps)}: {payload.get('label', '…')}")
            elif kind in ("thinking", "answer"):
                answer = payload
            elif kind == "usage":
                ai_usage_service.record_usage(
                    ctx["user"].id, payload, model=payload.get("model"),
                    kind="automation")
    except ai_service.AIError as exc:
        raise WorkflowError(str(exc)) from exc
    ctx["log"](f"agent finished after {len(steps)} step(s)")
    return p_text((answer or "").strip())


# --------------------------------------------------------------------------
# Logic nodes
# --------------------------------------------------------------------------

def _exec_condition(ctx, config, inputs, outputs):
    conds = [c for c in (config.get("conditions") or [])
             if isinstance(c, dict)]
    if "conditions" in config:
        # New multi-condition mode: every row counts.
        if not conds:
            raise WorkflowError("Add at least one condition.")
        # Multiple conditions in one go (AND/OR via the match selector).
        match_any = (config.get("match") or "all") == "any"
        hits = [_compare(render_template(c.get("column", ""), outputs),
                         c.get("op") or "equals",
                         render_template(c.get("value", ""), outputs))
                for c in conds]
        taken = any(hits) if match_any else all(hits)
        ctx["log"](f"{len(hits)} condition(s) "
                    f"({'any' if match_any else 'all'}) → {taken}")
        passthrough = inputs.get("in") or p_text(
            render_template(conds[0].get("column", ""), outputs))
    else:
        # Legacy single left/op/right (kept working for old graphs).
        left = render_template(config.get("left", ""), outputs)
        right = render_template(config.get("right", ""), outputs)
        op = config.get("op") or "equals"
        taken = _compare(left, op, right)
        ctx["log"](f"'{left}' {op} '{right}' → {taken}")
        passthrough = inputs.get("in") or p_text(left)
    return {"true": passthrough if taken else None,
            "false": None if taken else passthrough}


def _exec_merge(ctx, config, inputs):
    branch = inputs.get("in")
    if isinstance(branch, list):
        for payload in branch:
            if payload is not None:
                return payload
    elif branch is not None:
        return branch
    raise WorkflowError("No input arrived — all upstream branches were "
                        "skipped.")


# --------------------------------------------------------------------------
# Notebook nodes (gated on the notebooks module being enabled)
# --------------------------------------------------------------------------

def _notebook_doc():
    """Lazy import: module_service loads notebooks AFTER automation
    (alphabetical), so the module object only exists at execution time."""
    import importlib
    try:
        return importlib.import_module("docindex_module_notebooks.doc")
    except ImportError as err:
        raise WorkflowError("The Notebooks module is not available.") from err


def _exec_notebook_input(ctx, config, inputs):
    doc = _notebook_doc()
    try:
        notebook_id = int(config.get("notebook_id"))
    except (TypeError, ValueError) as err:
        raise WorkflowError("Configure a notebook first.") from err
    stored = doc.get_notebook(notebook_id, ctx["user"].id)
    if stored is None:
        raise WorkflowError(f"Notebook #{notebook_id} does not exist.")
    err = doc.ai_error(stored, write=False)
    if err:
        raise WorkflowError(err)
    cell_id = str(config.get("cell_id") or "").strip()
    if cell_id:
        # Read one picked cell instead of the whole notebook.
        try:
            document = doc.load(stored)
        except ValueError as exc:
            raise WorkflowError(str(exc)) from exc
        _i, cell = doc.find_cell(document, cell_id)
        if cell is None:
            raise WorkflowError(
                f"Cell '{cell_id}' no longer exists in notebook "
                f"'{stored.name}' — pick another cell.")
        text = _cell_text(cell)
        ctx["log"](f"reading one cell from notebook '{stored.name}'")
        return p_text(text)
    text = doc.extract(stored)
    ctx["log"](f"reading notebook '{stored.name}'")
    return p_text(text)


def _cell_text(cell):
    """One notebook cell flattened to plain text (mirrors doc.extract)."""
    import re as _re
    ctype = cell.get("type")
    if ctype == "separator":
        return ""
    if ctype in ("markdown", "code", "heading"):
        return cell.get("content", "")
    if ctype == "richtext":
        stripped = _re.sub(r"<[^>]+>", " ", cell.get("content", ""))
        return " ".join(stripped.split())
    if ctype == "todo":
        return "\n".join(i.get("text", "")
                         for i in cell.get("meta", {}).get("items", []))
    if ctype == "table":
        meta = cell.get("meta", {})
        lines = [" | ".join(meta.get("headers", []))]
        lines.extend(" | ".join(r) for r in meta.get("rows", []))
        return "\n".join(line for line in lines if line.strip(" |"))
    return cell.get("content", "")


def _exec_notebook_output(ctx, config, inputs, outputs):
    payload = inputs.get("in")
    if payload is None:
        raise WorkflowError("No input — connect the content to write.")
    doc = _notebook_doc()
    text = as_text(payload).strip()
    if not text:
        raise WorkflowError("The input content is empty — nothing to write.")
    cell = doc.new_cell("markdown", text)

    notebook_id = config.get("notebook_id")
    if notebook_id not in (None, ""):
        # Update an existing notebook: a specific cell, replace all, or
        # append a new cell at the end.
        try:
            stored = doc.get_notebook(int(notebook_id), ctx["user"].id)
        except (TypeError, ValueError):
            stored = None
        if stored is None:
            raise WorkflowError(f"Notebook #{notebook_id} does not exist.")
        err = doc.ai_error(stored, write=True)
        if err:
            raise WorkflowError(err)
        document = doc.load(stored)
        cell_id = str(config.get("cell_id") or "").strip()
        if cell_id:
            # Replace the content of one picked cell (its type is kept).
            try:
                doc.update_cell(document, cell_id, content=text)
            except ValueError as err:
                raise WorkflowError(
                    f"Cell '{cell_id}' no longer exists in notebook "
                    f"'{stored.name}' — pick another cell.") from err
            ctx["log"](f"updated a cell in notebook "
                       f"'{document.get('title', stored.name)}'")
        elif (config.get("mode") or "append") == "replace":
            document["cells"] = [cell]
            ctx["log"](f"replaced all cells in notebook "
                       f"'{document.get('title', stored.name)}'")
        else:
            document["cells"].append(cell)
            ctx["log"](f"appended a cell to notebook "
                       f"'{document.get('title', stored.name)}'")
        doc.save_document_ai(stored, document, note="Automation run")
        ctx.setdefault("created_files", []).append(
            {"file_id": stored.id, "name": stored.name})
        return p_files([{"file_id": stored.id, "name": stored.name}])

    # Create a new notebook in the configured drive.
    name = render_template(config.get("name", ""), outputs).strip()
    if not name:
        raise WorkflowError("Configure a name for the new notebook.")
    notebook_drive_id = config.get("drive_id")
    if isinstance(notebook_drive_id, str) and "{{" in notebook_drive_id:
        notebook_drive_id = render_template(notebook_drive_id, outputs)
    try:
        drive_id = int(notebook_drive_id)
    except (TypeError, ValueError) as err:
        raise WorkflowError("Pick a drive for the new notebook.") from err
    drive = db.session.get(Drive, drive_id)
    if drive is None or drive.user_id != ctx["user"].id:
        raise WorkflowError("The selected drive does not exist.")
    if _drive_readonly(drive):
        raise WorkflowError(f"Drive '{drive.name}' is read-only (synced).")
    try:
        stored = doc.create_notebook(ctx["user"], drive, name, cells=[cell])
    except ValueError as exc:
        raise WorkflowError(str(exc)) from exc
    ctx["log"](f"created notebook '{name}'")
    ctx.setdefault("created_files", []).append(
        {"file_id": stored.id, "name": stored.name})
    return p_files([{"file_id": stored.id, "name": stored.name}])


# --------------------------------------------------------------------------
# Output nodes
# --------------------------------------------------------------------------

def _save_blob_to_drive(ctx, config, blob, name, outputs=None):
    """Shared tail of the save nodes: validate name/drive/folder, persist,
    index, and record the created file."""
    if not name:
        raise WorkflowError("Configure a file name.")
    if "/" in name or "\\" in name:
        raise WorkflowError("The file name cannot contain path separators.")

    drive = resolve_drive_id(ctx, config, outputs or {})
    if _drive_readonly(drive):
        raise WorkflowError(f"Drive '{drive.name}' is read-only (synced) — "
                            "pick a writable drive.")

    folder = None
    folder_path = (config.get("folder") or "").strip()
    if isinstance(folder_path, str) and "{{" in folder_path:
        folder_path = render_template(folder_path, outputs or {}).strip()
    folder_path = folder_path.strip().strip("/")
    create_missing = str(config.get("create_folders", "no")) == "yes"
    if folder_path:
        parent = None
        for part in folder_path.split("/"):
            folder = (Folder.query
                      .filter_by(drive_id=drive.id, name=part,
                                 parent_id=parent.id if parent else None,
                                 user_id=ctx["user"].id)
                      .first())
            if folder is None:
                if not create_missing:
                    raise WorkflowError(
                        f"Folder '{folder_path}' does not exist in drive "
                        f"'{drive.name}'. Use a {{{{ ref }}}} to decide it "
                        "at run time, or turn on 'Create missing folders'.")
                folder = Folder(drive_id=drive.id, name=part,
                                parent_id=parent.id if parent else None,
                                user_id=ctx["user"].id)
                db.session.add(folder)
                db.session.flush()
                ctx["log"](f"created folder '{part}'")
            parent = folder

    stored = file_service.save_upload(
        FileStorage(io.BytesIO(blob), filename=name), ctx["user"], folder,
        drive=drive)
    stored.drive_id = drive.id
    db.session.commit()
    indexing_service.enqueue_index([stored.id])
    ctx["log"](f"saved '{name}' to drive '{drive.name}'")
    ctx.setdefault("created_files", []).append(
        {"file_id": stored.id, "name": stored.name})
    return p_files([{"file_id": stored.id, "name": stored.name}])


def _exec_save_file(ctx, config, inputs, outputs):
    payload = inputs.get("in")
    if payload is None:
        raise WorkflowError("No input — connect the content to save.")
    name = render_template(config.get("name", ""), outputs).strip()

    kind = payload["kind"]
    if kind == "text":
        blob = as_text(payload).encode("utf-8")
    elif kind == "json":
        blob = json.dumps(payload["data"], ensure_ascii=False,
                          indent=2).encode("utf-8")
    elif kind == "table":
        blob = table_to_csv(payload["data"]).encode("utf-8")
    elif kind == "files":
        blob = _zip_payload_files(ctx, payload, outputs)
        if not name.lower().endswith(".zip"):
            name += ".zip"
    else:
        raise WorkflowError(f"Cannot save a {kind} payload as a file.")

    return _save_blob_to_drive(ctx, config, blob, name, outputs)


def _zip_payload_files(ctx, payload, outputs):
    """Zip the files carried by a files payload (downloaded from their
    drives) so save_file can persist N files as one archive."""
    import io as _io
    import zipfile as _zf
    buf = _io.BytesIO()
    with _zf.ZipFile(buf, "w", _zf.ZIP_DEFLATED) as zf:
        seen = set()
        for ref in payload.get("data") or []:
            stored = db.session.get(StoredFile, ref.get("file_id"))
            if (stored is None or stored.user_id != ctx["user"].id
                    or stored.deleted_at is not None):
                continue
            arcname = stored.name or f"file-{stored.id}"
            if arcname in seen:
                base, dot, ext = arcname.rpartition(".")
                i = 2
                while f"{base}-{i}{dot}{ext}" in seen:
                    i += 1
                arcname = f"{base}-{i}{dot}{ext}"
            seen.add(arcname)
            try:
                path = file_service.file_path(stored)
                zf.write(path, arcname)
            except OSError as err:
                raise WorkflowError(
                    f"Cannot read '{stored.name}' for the archive.") from err
    if not seen:
        raise WorkflowError("No readable files to zip.")
    ctx["log"](f"zipped {len(seen)} file(s)")
    return buf.getvalue()


def _exec_result(ctx, config, inputs):
    payload = inputs.get("in")
    if payload is None:
        raise WorkflowError("No input — connect the result to report.")
    return payload


# --------------------------------------------------------------------------
# Registration
# --------------------------------------------------------------------------

def register_defaults():
    """Register the built-in node types (idempotent)."""
    from .registry import _NODE_TYPES
    if _NODE_TYPES:
        return

    register_node_type("input.text", {
        "label": "Text input", "icon": "fa-keyboard", "category": "Input",
        "description": "A fixed piece of text (or JSON) you type yourself — "
                       "the starting point of the flow.",
        "inputs": [], "outputs": [{"name": "out", "kind": "text"}],
        "fields": [
            {"name": "content", "label": "Content", "kind": "textarea",
             "default": "", "placeholder": "Type the text here…",
             "presets": [
                 {"label": "Plain note",
                  "value": "Remember to water the plants every Monday."},
                 {"label": "JSON sample",
                  "value": '{\n  "items": [\n    {"name": "apple", "qty": 3},\n'
                           '    {"name": "pear", "qty": 1}\n  ]\n}'},
             ],
             "help": "Literal text — switch the format below to JSON to feed "
                     "structured data."},
            {"name": "format", "label": "Format", "kind": "select",
             "advanced": True,
             "options": [{"value": "text", "label": "Plain text"},
                         {"value": "json", "label": "JSON data"}],
             "default": "text"},
        ]}, _exec_input_text)

    register_node_type("input.trigger", {
        "label": "Trigger input", "icon": "fa-bolt", "category": "Input",
        "description": "The file this run was started from — e.g. via "
                       "right-click → Run workflow on a file in your drive. "
                       "Needs no configuration.",
        "inputs": [], "outputs": [{"name": "out", "kind": "any"}],
        "fields": []}, _exec_trigger)

    register_node_type("input.file", {
        "label": "File from drive", "icon": "fa-file-arrow-up",
        "category": "Input",
        "description": "Reads a file from one of your drives: CSV and Excel "
                       "become tables, JSON becomes structured data, and "
                       "everything else is read as text.",
        "inputs": [], "outputs": [{"name": "out", "kind": "any"}],
        "fields": [
            {"name": "file_id", "label": "File", "kind": "file",
             "required": True, "default": "",
             "help": "Read-only (synced) drives work fine "
                    "as inputs."},
        ]}, _exec_input_file)

    register_node_type("input.param", {
        "label": "Run input", "icon": "fa-circle-question",
        "category": "Input",
        "description": "A value the workflow asks for when it runs — a "
                       "question, a text, a number or a file. With \"ask at "
                       "run time\" off, the static default below is used "
                       "instead, so scheduled and triggered runs work "
                       "without anyone answering.",
        "inputs": [], "outputs": [{"name": "out", "kind": "any"}],
        "fields": [
            {"name": "param", "label": "Parameter name", "kind": "text",
             "required": True, "default": "", "placeholder": "e.g. question",
             "help": "Unique within the workflow — reference it as "
                     "{{ n1 }} from other nodes."},
            {"name": "label", "label": "Question shown in the run form",
             "kind": "text", "default": "",
             "placeholder": "e.g. Which region should I analyse?"},
            {"name": "kind", "label": "Answer type", "kind": "select",
             "options": [{"value": "text", "label": "Short text"},
                         {"value": "longtext", "label": "Long text"},
                         {"value": "number", "label": "Number"},
                         {"value": "select", "label": "Dropdown choice"},
                         {"value": "boolean", "label": "Yes / No"},
                         {"value": "date", "label": "Date"},
                         {"value": "file", "label": "File from a drive"}],
             "default": "text"},
            {"name": "options", "label": "Dropdown options", "kind": "textarea",
             "default": "",
             "show_when": {"field": "kind", "equals": "select"},
             "placeholder": "one per line: value | Label",
             "help": "One option per line. 'red | Red (urgent)' shows "
                     "'Red (urgent)' but passes 'red'."},
            {"name": "ask", "label": "Ask at run time", "kind": "select",
             "options": [{"value": "yes", "label": "Yes — ask every run"},
                         {"value": "no", "label": "No — always use the "
                                                  "static value"}],
             "default": "yes",
             "help": "Off means scheduled, triggered and AI runs silently "
                     "use the static value below."},
            {"name": "required", "label": "Required", "kind": "select",
             "options": [{"value": "auto",
                          "label": "Auto (required when asked with no "
                                   "static fallback)"},
                         {"value": "yes", "label": "Always required"},
                         {"value": "no", "label": "Optional"}],
             "default": "auto",
             "help": "Explicit Yes/No wins over Auto."},
            {"name": "default", "label": "Static default", "kind": "text",
             "advanced": True, "default": "",
             "show_when": {"field": "kind", "not_in": ["file"]},
             "help": "Used when nobody answers (schedules, triggers, AI) "
                     "or when asking is off."},
            {"name": "file_id", "label": "Static file", "kind": "file",
             "advanced": True, "default": "",
             "show_when": {"field": "kind", "equals": "file"},
             "help": "Used when nobody answers or asking is off."},
        ]}, _exec_input_param)

    register_node_type("input.drive", {
        "label": "Drive input", "icon": "fa-hard-drive",
        "category": "Input",
        "description": "A drive the workflow asks for when it runs — pick "
                       "it in the run form (or let the AI pass it). Use "
                       "{{ nX }} with this node's id inside any Drive "
                       "field of a save/folder node to write there.",
        "example": "Ask which drive, then save the report into it.",
        "inputs": [], "outputs": [{"name": "out", "kind": "drive"}],
        "fields": [
            {"name": "param", "label": "Parameter name", "kind": "text",
             "required": True, "default": "", "placeholder": "e.g. target",
             "help": "Unique within the workflow — reference its drive as "
                     "{{ nX }} in Drive fields (replace nX with this "
                     "node's id)."},
            {"name": "label", "label": "Question shown in the run form",
             "kind": "text", "default": "",
             "placeholder": "e.g. Which drive should I save to?"},
            {"name": "drive_id", "label": "Static drive", "kind": "drive",
             "default": "",
             "help": "Used when nobody answers (schedules, triggers, AI) "
                     "or when asking is off."},
            {"name": "ask", "label": "Ask at run time", "kind": "select",
             "options": [{"value": "yes", "label": "Yes — ask every run"},
                         {"value": "no", "label": "No — always use the "
                                                  "static drive"}],
             "default": "yes",
             "help": "Off means scheduled, triggered and AI runs silently "
                     "use the static drive below."},
            {"name": "required", "label": "Required", "kind": "select",
             "options": [{"value": "auto",
                          "label": "Auto (required when asked with no "
                                   "static drive)"},
                         {"value": "yes", "label": "Always required"},
                         {"value": "no", "label": "Optional"}],
             "default": "auto",
             "help": "Explicit Yes/No wins over Auto."},
        ]}, _exec_input_drive)

    register_node_type("docindex.search_files", {
        "label": "Search files", "icon": "fa-magnifying-glass",
        "category": "Input",
        "description": "Finds files across your drives with the full-text "
                       "search and passes the list on.",
        "inputs": [], "outputs": [{"name": "out", "kind": "files"}],
        "fields": [
            {"name": "query", "label": "Query", "kind": "text",
             "required": True, "default": "", "placeholder": "e.g. invoice 2025",
             "help": "Full-text search across your drives."},
            {"name": "limit", "label": "Max results", "kind": "number",
             "advanced": True, "default": 10},
        ]}, _exec_search_files)

    register_node_type("transform.template", {
        "label": "Template", "icon": "fa-pen-ruler", "category": "Transform",
        "description": "Writes a new text by hand, inserting the output of "
                       "other nodes wherever you need it. Write the text "
                       "normally and place {{ n1 }} where the output of node "
                       "n1 should appear — every node shows its id (n1, n2, "
                       "…) in the corner of its card. You can also connect "
                       "several nodes to the input and use {{ in }} to "
                       "insert them all, joined by a blank line.",
        "inputs": [{"name": "in", "kind": "any", "multiple": True}],
        "outputs": [{"name": "out", "kind": "text"}],
        "fields": [
            {"name": "template", "label": "Template", "kind": "textarea",
             "required": True, "default": "", "placeholder": "# Report\n\n{{ n1 }}",
             "presets": [
                 {"label": "Pass a node through unchanged",
                  "value": "{{ n1 }}"},
                 {"label": "Report wrapper",
                  "value": "# Report\n\n{{ n1 }}\n\n— generated by DocIndex "
                           "Automation"},
                 {"label": "Letter / greeting",
                  "value": "Dear {{ n1 }},\n\nThank you for your message."
                           "\n\nBest regards"},
                 {"label": "Digest with a title",
                  "value": "Results:\n\n{{ n1 }}"},
                 {"label": "Combine two nodes",
                  "value": "First part:\n{{ n1 }}\n\nSecond part:\n{{ n2 }}"},
                 {"label": "Join everything connected",
                  "value": "# Combined\n\n{{ in }}"},
                 {"label": "One field of JSON data",
                  "value": "The customer name is {{ n1.name }}."},
             ],
             "help": "{{ n1 }} inserts the whole output of node n1. "
                     "{{ n1.name }} digs one field out of JSON data "
                     "(use dots for each level). {{ in }} joins every node "
                     "connected to the input, separated by a blank line."},
        ]}, lambda ctx, config, inputs: _exec_template(
            ctx, config, ctx["_outputs"], inputs))

    register_node_type("transform.json_path", {
        "label": "Pick a value from JSON", "icon": "fa-code-branch",
        "category": "Transform",
        "description": "Picks one value out of JSON data — write the names "
                       "of the levels separated by dots.",
        "example": "In {\"user\": {\"name\": \"Ana\"}}, the path user.name "
                   "returns \"Ana\".",
        "inputs": [{"name": "in", "kind": "any"}],
        "outputs": [{"name": "out", "kind": "json"}],
        "fields": [
            {"name": "path", "label": "Path", "kind": "text", "default": "",
             "placeholder": "data.items.0.name",
             "presets": [
                 {"label": "First item of a list", "value": "items.0"},
                 {"label": "Field of the first item",
                  "value": "items.0.name"},
                 {"label": "Whole document", "value": ""},
             ],
             "help": "Dots go one level deeper; a number picks an item from "
                     "a list (0 = first). Leave empty for the whole "
                     "document."},
        ]}, lambda ctx, config, inputs: _exec_json_path(
            ctx, config, inputs, ctx["_outputs"]))

    register_node_type("transform.json_to_table", {
        "label": "JSON to table", "icon": "fa-table",
        "category": "Data",
        "description": "Turns JSON data into a table you can filter, "
                       "select columns from, or save as CSV — the easiest "
                       "way to work with JSON files.",
        "example": "[{\"name\": \"Ana\", \"age\": 30}] becomes a table "
                   "with columns name and age.",
        "inputs": [{"name": "in", "kind": "any"}],
        "outputs": [{"name": "out", "kind": "table"}],
        "fields": []}, _exec_json_to_table)

    register_node_type("transform.table_filter", {
        "label": "Filter rows", "icon": "fa-filter", "category": "Data",
        "description": "Keeps only the table rows that match your "
                       "conditions. Connect a CSV/Excel file and pick the "
                       "columns from a dropdown — no typing needed.",
        "example": "status is one of (paid, pending) AND total is greater "
                   "than 100.",
        "inputs": [{"name": "in", "kind": "table"}],
        "outputs": [{"name": "out", "kind": "table"}],
        "fields": [
            {"name": "conditions", "label": "Conditions",
             "kind": "conditions", "required": True,
             "options": list(_OPS_OPTIONS),
             "default": [],
             "help": "Add one row per condition. For 'is one of', write "
                     "the values separated by commas (e.g. paid, pending)."},
        ]}, _exec_table_filter)

    register_node_type("transform.table_select", {
        "label": "Select columns", "icon": "fa-table-columns",
        "category": "Data",
        "description": "Keeps only the columns you pick — and can rename "
                       "them. Connect a CSV/Excel file and choose the "
                       "columns from a dropdown.",
        "example": "Pick name and total, renaming total to Amount.",
        "inputs": [{"name": "in", "kind": "table"}],
        "outputs": [{"name": "out", "kind": "table"}],
        "fields": [
            {"name": "picks", "label": "Columns", "kind": "columns",
             "required": True, "default": [],
             "help": "Add one row per column, in the order you want them; "
                     "the rename field is optional."},
        ]}, _exec_table_select)

    register_node_type("transform.read_files", {
        "label": "Read file contents", "icon": "fa-book-open",
        "category": "Transform",
        "description": "Reads the content of every file in the list and "
                       "joins them into one text — perfect right before an "
                       "AI prompt.",
        "inputs": [{"name": "in", "kind": "files"}],
        "outputs": [{"name": "out", "kind": "text"}],
        "fields": [
            {"name": "max_chars", "label": "Max chars per file",
             "kind": "number", "advanced": True, "default": 6000,
             "help": "Longer files are truncated to this size."},
        ]}, _exec_read_files)

    register_node_type("transform.text_split", {
        "label": "Split text into chunks", "icon": "fa-scissors",
        "category": "Transform",
        "description": "Splits long text into smaller chunks (JSON "
                       "{chunks, count}) so each piece fits the AI.",
        "example": "12000 chars / 4000 → 3 chunks.",
        "inputs": [{"name": "in", "kind": "any"}],
        "outputs": [{"name": "out", "kind": "json"}],
        "fields": [
            {"name": "mode", "label": "Split by", "kind": "select",
             "options": [{"value": "chars", "label": "Characters"},
                         {"value": "lines", "label": "Lines"}],
             "default": "chars"},
            {"name": "size", "label": "Chunk size", "kind": "number",
             "default": 4000, "help": "Chars or lines per chunk (max 50)."},
        ]}, _exec_text_split)

    register_node_type("input.folder_list", {
        "label": "List folder files", "icon": "fa-folder-open",
        "category": "Input",
        "description": "Lists up to 100 files in a drive folder as a file "
                       "list — chain with Read contents or Copy.",
        "example": "Reports/ → [report.pdf, notes.txt] as a file list.",
        "inputs": [], "outputs": [{"name": "out", "kind": "files"}],
        "fields": [
            {"name": "drive_id", "label": "Drive", "kind": "drive",
             "required": True, "default": ""},
            {"name": "folder_id", "label": "Folder", "kind": "folder",
             "return": "id", "advanced": True, "default": "",
             "help": "Empty = the drive root."},
            {"name": "extension", "label": "Only extension (optional)",
             "kind": "text", "advanced": True, "default": "",
             "placeholder": "pdf"},
        ]}, lambda ctx, config, inputs: _exec_folder_list(
            ctx, config, inputs, ctx["_outputs"]))

    register_node_type("output.copy_file", {
        "label": "Copy file to drive", "icon": "fa-copy",
        "category": "Output",
        "description": "Copies one file (trigger/search result) — or one "
                       "whole folder — to another writable drive.",
        "example": "report.pdf → copy to Work drive.",
        "inputs": [{"name": "in", "kind": "any"}],
        "outputs": [{"name": "out", "kind": "any"}],
        "fields": [
            {"name": "drive_id", "label": "Target drive", "kind": "drive",
             "required": True, "default": "",
             "help": "Must be writable (not synced). Decide it at run "
                     "time: {{ nX }}, or type an exact drive name."},
            {"name": "folder_id", "label": "Folder (optional)", "kind": "folder",
             "return": "id", "advanced": True, "default": "",
             "help": "Empty = the drive root. Supports {{ nX }} (id or "
                     "'a/b/c' path) to decide it at run time."},
        ]}, lambda ctx, config, inputs: _exec_copy_file(
            ctx, config, inputs, ctx["_outputs"]))

    register_node_type("output.move_file", {
        "label": "Move file to drive", "icon": "fa-arrow-right",
        "category": "Output",
        "description": "Moves one file (trigger/search result) — or one "
                       "whole folder — to another writable drive (the "
                       "original leaves its drive).",
        "example": "report.pdf → move to Archive drive.",
        "inputs": [{"name": "in", "kind": "any"}],
        "outputs": [{"name": "out", "kind": "any"}],
        "fields": [
            {"name": "drive_id", "label": "Target drive", "kind": "drive",
             "required": True, "default": "",
             "help": "Must be writable (not synced). Decide it at run "
                     "time: {{ nX }}, or type an exact drive name."},
            {"name": "folder_id", "label": "Folder (optional)", "kind": "folder",
             "return": "id", "advanced": True, "default": "",
             "help": "Empty = the drive root. Supports {{ nX }} (id or "
                     "'a/b/c' path) to decide it at run time."},
        ]}, lambda ctx, config, inputs: _exec_move_file(
            ctx, config, inputs, ctx["_outputs"]))

    register_node_type("input.folder", {
        "label": "Folder from drive", "icon": "fa-folder",
        "category": "Input",
        "description": "A folder from one of your drives, as a folder "
                       "payload — chain with Move or Copy to relocate the "
                       "whole tree.",
        "example": "Reports/ → move the whole folder to Archive.",
        "inputs": [], "outputs": [{"name": "out", "kind": "folders"}],
        "fields": [
            {"name": "drive_id", "label": "Drive", "kind": "drive",
             "required": True, "default": ""},
            {"name": "folder_id", "label": "Folder", "kind": "folder",
             "return": "id", "required": True, "default": ""},
        ]}, lambda ctx, config, inputs: _exec_input_folder(
            ctx, config, inputs, ctx["_outputs"]))

    register_node_type("input.http", {
        "label": "Fetch URL (GET)", "icon": "fa-globe",
        "category": "Input",
        "description": "Fetches JSON or text from a public URL (no "
                       "redirects, 50k cap). Supports {{ }} refs.",
        "example": "https://api.example.com/data.json → JSON data.",
        "inputs": [], "outputs": [{"name": "out", "kind": "any"}],
        "fields": [
            {"name": "url", "label": "URL", "kind": "text",
             "required": True, "default": "",
             "placeholder": "https://…",
             "help": "Public http(s) only — no localhost/metadata."},
        ]}, lambda ctx, config, inputs: _exec_http_get(
            ctx, config, inputs, ctx["_outputs"]))

    register_node_type("ai.prompt", {
        "label": "AI prompt", "icon": "fa-wand-magic-sparkles",
        "category": "AI",
        "description": "Sends a prompt to your AI model and returns the "
                       "answer as text. Whatever arrives on the input port "
                       "is appended automatically.",
        "inputs": [{"name": "in", "kind": "any"}],
        "outputs": [{"name": "out", "kind": "text"}],
        "fields": [
            {"name": "prompt", "label": "Prompt", "kind": "textarea",
             "required": True, "default": "",
             "placeholder": "e.g. Summarize the input in 5 bullet points",
             "presets": [
                 {"label": "Summarize",
                  "value": "Summarize the input in 5 bullet points."},
                 {"label": "Translate to English",
                  "value": "Translate the input to English."},
                 {"label": "Action items",
                  "value": "List every action item mentioned in the input, "
                           "with an owner if one is named."},
                 {"label": "Key facts as a table",
                  "value": "Extract the key facts from the input as a "
                           "markdown table."},
             ],
             "help": "Supports {{ node_id }} references. The connected "
                     "input (file, table, …) is appended automatically."},
            {"name": "system", "label": "Behavior (system prompt)",
             "kind": "textarea", "advanced": True, "default": "",
             "placeholder": "Optional — pick an example on the right or "
                            "write your own",
             "presets": list(_BEHAVIOR_PRESETS),
             "presets_source": "behaviors",
             "help": "Who the AI should be and how it should answer."},
        ]}, lambda ctx, config, inputs: _exec_ai_prompt(
            ctx, config, inputs, ctx["_outputs"]))

    register_node_type("ai.agent", {
        "label": "AI agent (tools)", "icon": "fa-robot",
        "category": "AI",
        "description": "A full DocIndex agent: it can search and read your "
                       "files (and use other modules' tools) to complete "
                       "the task.",
        "inputs": [{"name": "in", "kind": "any"}],
        "outputs": [{"name": "out", "kind": "text"}],
        "fields": [
            {"name": "prompt", "label": "Task", "kind": "textarea",
             "required": True, "default": "",
             "placeholder": "e.g. Search my files for contracts and "
                            "summarize them",
             "presets": [
                 {"label": "Research digest",
                  "value": "Search my files for the topic in the input and "
                           "write a short digest of what you find."},
                 {"label": "Check against my files",
                  "value": "Compare the input with related files in my "
                           "drives and list anything that contradicts it."},
             ],
             "help": "The connected input is appended automatically. The "
                     "agent decides which tools to use, step by step."},
            {"name": "system", "label": "Behavior (system prompt)",
             "kind": "textarea", "advanced": True, "default": "",
             "placeholder": "Optional — extra instructions for the agent",
             "presets": list(_BEHAVIOR_PRESETS),
             "presets_source": "behaviors",
             "help": "Optional extra instructions on top of the agent's "
                     "own behavior."},
        ]}, lambda ctx, config, inputs: _exec_ai_agent(
            ctx, config, inputs, ctx["_outputs"]))

    register_node_type("ai.extract_json", {
        "label": "AI extract data (JSON)", "icon": "fa-braille",
        "category": "AI",
        "description": "Asks the AI to pull structured data out of the "
                       "input and guarantees the result is valid JSON — "
                       "ready for 'JSON to table' or 'Pick a value from "
                       "JSON'.",
        "example": "From an invoice PDF: {\"number\": \"INV-42\", "
                   "\"total\": 199.90}",
        "inputs": [{"name": "in", "kind": "any"}],
        "outputs": [{"name": "out", "kind": "json"}],
        "fields": [
            {"name": "prompt", "label": "What to extract", "kind": "textarea",
             "required": True, "default": "",
             "placeholder": "e.g. Extract the invoice number, date and "
                            "total",
             "presets": [
                 {"label": "Invoice fields",
                  "value": "Extract the invoice number, date, total and "
                           "currency from the input."},
                 {"label": "People mentioned",
                  "value": "List the people mentioned in the input, with "
                           "their role if stated."},
             ],
             "help": "Write it in plain language — the connected input "
                     "(file, table, …) is appended automatically."},
            {"name": "schema", "label": "Shape of the answer (optional)",
             "kind": "textarea", "advanced": True, "default": "",
             "placeholder": '{"number": "...", "total": 0}',
             "presets": [
                 {"label": "Invoice",
                  "value": '{"number": "...", "date": "...", "total": 0, '
                           '"currency": "..."}'},
                 {"label": "List of people",
                  "value": '{"people": [{"name": "...", "role": "..."}]}'},
             ],
             "help": "An example of the JSON you want back. Leave empty "
                     "and the AI decides the shape."},
            {"name": "system", "label": "Behavior (system prompt)",
             "kind": "textarea", "advanced": True, "default": "",
             "placeholder": "Optional — pick an example on the right or "
                            "write your own",
             "presets": list(_BEHAVIOR_PRESETS),
             "presets_source": "behaviors",
             "help": "Optional persona/instructions for the model."},
        ]}, lambda ctx, config, inputs: _exec_ai_extract_json(
            ctx, config, inputs, ctx["_outputs"]))

    register_node_type("logic.condition", {
        "label": "Condition", "icon": "fa-code-fork", "category": "Logic",
        "description": "Sends the data down the true or the false branch: "
                       "add one or several comparisons (match all of them, "
                       "or any). Values accept {{ n1 }} references — the "
                       "dropdowns suggest the other nodes of this workflow.",
        "example": "status is one of (paid, pending) AND total is greater "
                   "than 100 → true branch.",
        "inputs": [{"name": "in", "kind": "any"}],
        "outputs": [{"name": "true", "kind": "any"},
                    {"name": "false", "kind": "any"}],
        "fields": [
            {"name": "conditions", "label": "Conditions",
             "kind": "conditions", "required": True,
             "options": list(_OPS_OPTIONS),
             "column_placeholder": "value or {{ n1 }}",
             "help": "Add one row per comparison — they combine with the "
                     "match selector (ALL = every row must match, ANY = at "
                     "least one). Values accept {{ nX }} refs."},
            {"name": "left", "label": "Compare this (legacy)", "kind": "ref_or_text",
             "advanced": True, "default": "", "placeholder": "value or {{ n1 }}",
             "help": "Old single-condition field — kept for existing "
                     "workflows. New setups use Conditions above."},
            {"name": "op", "label": "Operator (legacy)", "kind": "select",
             "advanced": True,
             "options": list(_OPS_OPTIONS), "default": "equals"},
            {"name": "right", "label": "To this (legacy)", "kind": "ref_or_text",
             "advanced": True, "default": "",
             "placeholder": "value to compare against",
             "show_when": {"field": "op",
                           "not_in": ["empty", "not_empty"]}},
        ]}, lambda ctx, config, inputs: _exec_condition(
            ctx, config, inputs, ctx["_outputs"]))

    register_node_type("logic.merge", {
        "label": "Merge", "icon": "fa-code-merge", "category": "Logic",
        "description": "Forwards whichever branch produced data — use it "
                       "after a condition to join the flow again (or to "
                       "join any number of branches). Needs no "
                       "configuration.",
        "inputs": [{"name": "in", "kind": "any", "multiple": True}],
        "outputs": [{"name": "out", "kind": "any"}],
        "fields": []}, _exec_merge)

    register_node_type("output.save_file", {
        "label": "Save file to drive", "icon": "fa-floppy-disk",
        "category": "Output",
        "description": "Writes the incoming content to a new file on one "
                       "of your drives (tables are saved as CSV, several "
                       "files arrive as one ZIP).",
        "inputs": [{"name": "in", "kind": "any"}],
        "outputs": [{"name": "out", "kind": "files"}],
        "fields": [
            {"name": "name", "label": "File name", "kind": "text",
             "default": "output.txt", "placeholder": "report.txt",
             "help": "Supports {{ nX }} — wire a Run input node to decide "
                     "the name at run time."},
            {"name": "drive_id", "label": "Drive", "kind": "drive",
             "required": True, "default": "",
             "help": "Must be writable (not a synced drive). Decide it at "
                     "run time: {{ nX }} from a Drive picker node, or type "
                     "an exact drive name."},
            {"name": "folder", "label": "Folder", "kind": "folder",
             "return": "path", "advanced": True, "default": "",
             "placeholder": "Reports/2026",
             "help": "Pick an existing folder — or leave empty for the "
                     "drive root. Supports {{ nX }} (e.g. a Run input "
                     "answer) to decide it at run time."},
            {"name": "create_folders", "label": "Create missing folders",
             "kind": "select", "advanced": True, "default": "no",
             "options": [{"value": "no", "label": "No — folders must exist"},
                         {"value": "yes",
                          "label": "Yes — create the path if needed"}],
             "help": "Needed when the folder is decided at run time "
                     "(e.g. a date like 2026/10/31)."},
        ]}, lambda ctx, config, inputs: _exec_save_file(
            ctx, config, inputs, ctx["_outputs"]))

    register_node_type("output.result", {
        "label": "Workflow result", "icon": "fa-flag-checkered",
        "category": "Output",
        "description": "Marks the final output of the workflow — it is "
                       "what the run page shows. Needs no configuration.",
        "inputs": [{"name": "in", "kind": "any"}],
        "outputs": [{"name": "out", "kind": "any"}],
        "fields": []}, _exec_result)

    register_node_type("notebook.input", {
        "label": "Notebook input", "icon": "fa-book", "category": "Input",
        "description": "Reads a notebook as text — the whole thing, or one "
                       "specific cell you pick.",
        "example": "The Summary cell of the weekly notebook, straight into "
                   "an AI prompt.",
        "inputs": [], "outputs": [{"name": "out", "kind": "text"}],
        "fields": [
            {"name": "notebook_id", "label": "Notebook", "kind": "notebook",
             "required": True, "default": "",
             "help": "Empty cell below = all cells flattened into one text."},
            {"name": "cell_id", "label": "Only one specific cell (optional)",
             "kind": "notebook_cell", "advanced": True, "default": "",
             "help": "Pick a cell to read just that one instead of the "
                     "whole notebook."},
        ]}, _exec_notebook_input, module="notebooks")

    register_node_type("notebook.output", {
        "label": "Save to notebook", "icon": "fa-book-medical",
        "category": "Output",
        "description": "Writes the incoming content into a notebook. Pick "
                       "a notebook to update it — append, replace, or edit "
                       "one specific cell — or leave it empty to create a "
                       "new notebook.",
        "example": "The AI digest replaces the \"Summary\" cell of the "
                   "weekly notebook.",
        "inputs": [{"name": "in", "kind": "any"}],
        "outputs": [{"name": "out", "kind": "files"}],
        "fields": [
            {"name": "notebook_id", "label": "Notebook",
             "kind": "notebook", "default": "",
             "help": "Pick one to update it, or leave empty to create a "
                     "new notebook."},
            {"name": "mode", "label": "When updating", "kind": "select",
             "advanced": True,
             "options": [{"value": "append", "label": "Append a new cell"},
                         {"value": "replace", "label": "Replace all cells"}],
             "default": "append",
             "show_when": {"field": "notebook_id"}},
            {"name": "cell_id", "label": "…or update one specific cell",
             "kind": "notebook_cell", "advanced": True, "default": "",
             "show_when": {"field": "notebook_id"},
             "help": "Optional — replaces that cell's content and "
                     "overrides the mode above."},
            {"name": "name", "label": "New notebook name", "kind": "text",
             "default": "", "placeholder": "e.g. Weekly digest",
             "show_when": {"field": "notebook_id", "empty": True},
             "help": "Supports {{ nX }} — wire a Run input node to decide "
                     "the name at run time."},
            {"name": "drive_id", "label": "Drive (for the new notebook)",
             "kind": "drive", "default": "",
             "show_when": {"field": "notebook_id", "empty": True},
             "help": "Must be writable (not a synced drive). Or pick "
                     "Custom and type {{ nX }} for a Drive picker node."},
        ]}, lambda ctx, config, inputs: _exec_notebook_output(
            ctx, config, inputs, ctx["_outputs"]), module="notebooks")

    # Pandas-backed table transforms and the table output node.
    from .nodes_tables import register_table_nodes
    register_table_nodes()

    # Image nodes (AI caption, metadata, OCR).
    from .nodes_images import register_image_nodes
    register_image_nodes()

    # Pyrun-backed nodes (SQL over tables/files) — hidden while pyrun is
    # disabled, fail closed at run time via module="pyrun".
    from .nodes_pyrun import register_pyrun_nodes
    register_pyrun_nodes()

    # Attach the per-node usage examples declared at the top of the file.
    for _type, _example in _NODE_EXAMPLES.items():
        if _type in _NODE_TYPES:
            _NODE_TYPES[_type]["spec"].setdefault("example", _example)
