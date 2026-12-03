"""Whiteboard scenes: validated Excalidraw element lists stored as .wboard files.

A scene is plain JSON the Excalidraw editor loads verbatim::

    {"version": 1, "title": "...", "elements": [element, ...],
     "appState": {"viewBackgroundColor": "#ffffff"},
     "ai_lock": false, "ai_hidden": false}

Only a hand-picked, shape-safe subset of the Excalidraw element model is
accepted (the model can position shapes/text/arrows, not corrupt the file).
The editor tolerates the rest by applying its own defaults.
"""

import json
import math
import os
import uuid
from datetime import UTC, timedelta
from io import BytesIO

from werkzeug.datastructures import FileStorage

from app.extensions import db
from app.models import StoredFile, utcnow
from app.services import file_service, indexing_service

EXTENSION = "wboard"
MIME_TYPE = "application/json"
SCENE_VERSION = 1

# Dedicated folder per drive holding that drive's whiteboards ("separated by
# context"). Created on demand.
WHITEBOARDS_FOLDER = "DocIndex Whiteboards"

# Burst saves collapse into one history entry; explicit checkpoints always
# snapshot (same discipline as notebooks.doc.SNAPSHOT_INTERVAL).
SNAPSHOT_INTERVAL = timedelta(minutes=2)


def whiteboards_folder(user, drive):
    """Get-or-create the drive's whiteboards folder. Returns None for synced
    (read-only) drives — nothing may be created in them."""
    from app.models import Folder
    if drive is None or getattr(drive, "is_synced", False):
        return None
    folder = (Folder.query
              .filter_by(user_id=user.id, drive_id=drive.id,
                         parent_id=None, name=WHITEBOARDS_FOLDER)
              .first())
    if folder is None:
        folder = Folder(user_id=user.id, drive_id=drive.id,
                        parent_id=None, name=WHITEBOARDS_FOLDER)
        db.session.add(folder)
        db.session.commit()
    return folder

ELEMENT_TYPES = {"rectangle", "ellipse", "diamond", "arrow", "line", "text"}

_STROKE_STYLES = {"solid", "dashed", "dotted"}
_FILL_STYLES = {"solid", "hachure", "cross-hatch", "none"}
_ALIGNMENTS = {"left", "center", "right"}
_VALIGNMENTS = {"top", "middle", "bottom"}
_ARROWHEADS = {None, "arrow", "bar", "dot", "triangle", "diamond"}

_MAX_TEXT = 20000
_MAX_ELEMENTS = 2000


def _num(value, default=0.0):
    try:
        n = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(n):
        return default
    return n


def _str(value, default="", limit=64):
    if value is None:
        return default
    s = str(value)[:limit]
    return s


def _bool(value, default=False):
    if isinstance(value, bool):
        return value
    return default


def _clean_id(value):
    if isinstance(value, str) and value.strip():
        return value.strip()[:64]
    return uuid.uuid4().hex[:12]


def validate_element(raw):
    """Coerce one raw dict into a safe Excalidraw element. Raises ValueError."""
    if not isinstance(raw, dict):
        raise ValueError("Each element must be an object like "
                         '{"type": "rectangle", "x": 100, "y": 100}.')
    etype = raw.get("type")
    if etype not in ELEMENT_TYPES:
        raise ValueError(f"Unsupported element type {etype!r} — use one of: "
                         + ", ".join(sorted(ELEMENT_TYPES)) + ".")
    width = _num(raw.get("width"), 0.0)
    height = _num(raw.get("height"), 0.0)
    if width < 0 or height < 0:
        raise ValueError("width/height must be >= 0.")
    if etype in ("rectangle", "ellipse", "diamond") and width == 0 and height == 0:
        width, height = 200.0, 120.0
    if etype in ("arrow", "line") and width == 0 and height == 0:
        width, height = 120.0, 0.0
    text = _str(raw.get("text", ""), "", _MAX_TEXT)
    if etype != "text":
        text = ""
    points = None
    if etype in ("arrow", "line"):
        pts = raw.get("points")
        if isinstance(pts, list) and pts:
            clean = []
            for p in pts[:500]:
                if (isinstance(p, (list, tuple)) and len(p) == 2):
                    clean.append([_num(p[0]), _num(p[1])])
            if len(clean) >= 2:
                points = clean
        if points is None:
            points = [[0.0, 0.0], [width, height]]
    el = {
        "id": _clean_id(raw.get("id")),
        "type": etype,
        "x": _num(raw.get("x")),
        "y": _num(raw.get("y")),
        "width": width,
        "height": height,
        "angle": max(-math.pi, min(math.pi, _num(raw.get("angle")))),
        "strokeColor": _str(raw.get("strokeColor"), "#1e1e1e", 32),
        "backgroundColor": _str(raw.get("backgroundColor"), "transparent", 32),
        "fillStyle": _str(raw.get("fillStyle"), "solid", 16),
        "strokeWidth": min(10.0, max(0.5, _num(raw.get("strokeWidth"), 2.0))),
        "strokeStyle": _str(raw.get("strokeStyle"), "solid", 16),
        "roughness": min(2.0, max(0.0, _num(raw.get("roughness"), 1.0))),
        "opacity": min(100.0, max(0.0, _num(raw.get("opacity"), 100.0))),
        "isDeleted": _bool(raw.get("isDeleted")),
        "locked": _bool(raw.get("locked")),
    }
    if el["fillStyle"] not in _FILL_STYLES:
        el["fillStyle"] = "solid"
    if el["strokeStyle"] not in _STROKE_STYLES:
        el["strokeStyle"] = "solid"
    if etype == "text":
        el["text"] = text
        el["fontSize"] = min(160.0, max(8.0, _num(raw.get("fontSize"), 20.0)))
        el["fontFamily"] = int(min(4, max(1, _num(raw.get("fontFamily"), 1))))
        el["textAlign"] = _str(raw.get("textAlign"), "left", 16)
        el["verticalAlign"] = _str(raw.get("verticalAlign"), "top", 16)
        if el["textAlign"] not in _ALIGNMENTS:
            el["textAlign"] = "left"
        if el["verticalAlign"] not in _VALIGNMENTS:
            el["verticalAlign"] = "top"
    if points is not None:
        el["points"] = points
        for head in ("startArrowhead", "endArrowhead"):
            ah = raw.get(head)
            el[head] = ah if ah in _ARROWHEADS else None
    groups = raw.get("groupIds")
    if isinstance(groups, list) and groups:
        el["groupIds"] = [_str(g, "", 64) for g in groups[:20] if g]
    cid = raw.get("containerId")
    el["containerId"] = cid.strip()[:64] if isinstance(cid, str) and cid.strip() else None
    bound = raw.get("boundElements")
    if isinstance(bound, list) and bound:
        clean_bound = []
        for b in bound[:50]:
            if isinstance(b, dict) and isinstance(b.get("id"), str):
                clean_bound.append({"id": b["id"][:64],
                                    "type": _str(b.get("type"), "text", 16)})
        if clean_bound:
            el["boundElements"] = clean_bound
    link = raw.get("link")
    el["link"] = link.strip()[:2000] if isinstance(link, str) and link.strip() else None
    rnd = raw.get("roundness")
    if isinstance(rnd, dict) and isinstance(rnd.get("type"), int) and 1 <= rnd["type"] <= 5:
        el["roundness"] = {"type": rnd["type"]}
    else:
        el["roundness"] = None
    return el


def make_label(shape, text, font_size=20.0):
    """Build a centered text element bound to a shape.

    Excalidraw renders text with a matching containerId inside the shape.
    Used when the AI puts \"text\" on a non-text element (shapes cannot
    carry text themselves - without this the label would be silently
    dropped and the AI told \"ok\").
    """
    try:
        fs = min(160.0, max(8.0, float(font_size)))
    except (TypeError, ValueError):
        fs = 20.0
    w = max(float(shape.get("width", 0) or 0), 10.0)
    h = max(float(shape.get("height", 0) or 0), 10.0)
    label_w = max(w - 20.0, 10.0)
    return {
        "id": uuid.uuid4().hex[:12],
        "type": "text",
        "x": float(shape.get("x", 0) or 0) + 10.0,
        "y": float(shape.get("y", 0) or 0) + max((h - 30.0) / 2.0, 0.0),
        "width": label_w,
        "height": 30.0,
        "angle": 0.0,
        "strokeColor": "#1e1e1e",
        "backgroundColor": "transparent",
        "fillStyle": "solid",
        "strokeWidth": 2.0,
        "strokeStyle": "solid",
        "roughness": 1.0,
        "opacity": 100.0,
        "isDeleted": False,
        "locked": False,
        "text": str(text or "")[:20000],
        "fontSize": fs,
        "fontFamily": 1,
        "textAlign": "center",
        "verticalAlign": "middle",
        "containerId": shape.get("id"),
    }


def attach_labels(clean, raw):
    """Auto-create bound text labels for shapes carrying text.

    ``clean`` and ``raw`` are parallel lists (validated / original).
    Shapes cannot carry text themselves - without this the label would be
    silently lost while the tool reports success. Returns the new label
    elements (already validated dicts, ready to append).
    """
    labels = []
    for raw_el, el in zip(raw, clean, strict=True):
        if not isinstance(raw_el, dict):
            continue
        txt = raw_el.get("text")
        if txt and el.get("type") != "text":
            labels.append(make_label(
                el, txt, raw_el.get("fontSize", 20)))
    return labels


def empty_scene(title="Untitled board"):
    return {"version": SCENE_VERSION, "title": (title or "").strip() or "Untitled board",
            "elements": [], "appState": {"viewBackgroundColor": "#ffffff"},
            "ai_lock": False, "ai_hidden": False}


def _wire_bound_text(elements):
    """Ensure every text label with a containerId is also listed in the
    container's boundElements (Excalidraw reads that back-reference when
    rendering bound text, especially on live updateScene applies)."""
    by_id = {e.get("id"): e for e in elements if isinstance(e, dict)}
    for el in elements:
        if not isinstance(el, dict):
            continue
        cid = el.get("containerId")
        if el.get("type") != "text" or not cid:
            continue
        container = by_id.get(cid)
        if container is None:
            continue
        bound = container.get("boundElements")
        if not isinstance(bound, list):
            bound = []
            container["boundElements"] = bound
        if not any(isinstance(b, dict) and b.get("id") == el["id"]
                   for b in bound):
            bound.append({"id": el["id"], "type": "text"})


def validate_scene(scene):
    if not isinstance(scene, dict):
        raise ValueError("A scene must be an object with an 'elements' list.")
    elements = scene.get("elements", [])
    if not isinstance(elements, list):
        raise ValueError("'elements' must be a list.")
    if len(elements) > _MAX_ELEMENTS:
        raise ValueError(f"Too many elements (max {_MAX_ELEMENTS}).")
    cleaned = [validate_element(e) for e in elements]
    _wire_bound_text(cleaned)
    return {
        "version": SCENE_VERSION,
        "title": _str(scene.get("title"), "Untitled board", 120),
        "elements": cleaned,
        "appState": {"viewBackgroundColor": _str(
            (scene.get("appState") or {}).get("viewBackgroundColor"),
            "#ffffff", 32)},
        "ai_lock": _bool(scene.get("ai_lock")),
        "ai_hidden": _bool(scene.get("ai_hidden")),
    }


def _wants_auto(raw):
    """True when a raw element carries no explicit position at all."""
    return isinstance(raw, dict) and "x" not in raw and "y" not in raw


def auto_place(elements, auto_idx, existing=()):
    """Flow unpositioned elements into free space.

    ``auto_idx`` holds the indexes (into ``elements``) that had no
    explicit x/y in the raw input; only those move - everything else,
    including an explicit 0,0, is left untouched. New items arrange
    left-to-right below the ``existing`` content, wrapping every few
    items. Returns the count placed.
    """
    auto_idx = set(auto_idx)
    if not auto_idx:
        return 0
    bottom = 0.0
    for e in list(existing):
        try:
            bottom = max(bottom, float(e.get("y", 0))
                         + float(e.get("height", 0)))
        except (TypeError, ValueError):
            continue
    x, y, row_h, per_row = 40.0, bottom + 60.0, 0.0, 0
    placed = 0
    for i, e in enumerate(elements):
        if i not in auto_idx:
            continue
        w, h = e.get("width", 200.0), e.get("height", 100.0)
        if per_row >= 3 or x + w > 1100:
            x, y, row_h, per_row = 40.0, y + row_h + 60.0, 0.0, 0
        e["x"], e["y"] = x, y
        x += w + 40.0
        row_h = max(row_h, h)
        per_row += 1
        placed += 1
    return placed


def serialize(scene):
    return json.dumps(scene, ensure_ascii=False)


def parse(text):
    try:
        scene = json.loads(text)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"Not a whiteboard file: {exc}") from exc
    return validate_scene(scene)


def load(stored):
    return parse(file_service.read_text_content(stored))


def extract(stored_file):
    """Flatten a board to plain text for the search index."""
    try:
        scene = load(stored_file)
    except (ValueError, OSError):
        return ""
    parts = [scene.get("title", "")]
    for el in scene.get("elements", []):
        if el.get("type") == "text" and el.get("text"):
            parts.append(el["text"])
    return "\n".join(p for p in parts if p)


def get_board(file_id, user_id):
    return (StoredFile.query
            .filter_by(id=file_id, user_id=user_id, extension=EXTENSION)
            .filter(StoredFile.deleted_at.is_(None))
            .first())


def list_boards(user_id):
    return (StoredFile.query
            .filter_by(user_id=user_id, extension=EXTENSION)
            .filter(StoredFile.deleted_at.is_(None))
            .order_by(StoredFile.updated_at.desc()).all())


def _guard_writable(stored):
    from app.services.file_service import is_readonly_file
    if is_readonly_file(stored):
        raise ValueError("Synced drives are read-only.")


def _guard_writable_drive(drive):
    if isinstance(drive, (list, tuple)):
        raise ValueError("A single target drive is required — pick one with "
                         "drive_id.")
    if drive.is_readonly:
        raise ValueError(f"Synced drive '{drive.name}' is read-only — "
                         "whiteboards cannot be created there.")


def create_board(user, drive, name, elements=None, folder=None):
    """Create a whiteboard file in a writable drive. Returns StoredFile.

    A drive-root intent (folder=None) lands in the drive's "DocIndex
    Whiteboards" folder (created on demand); an explicit folder is
    respected as-is after ownership validation. Synced drives fail closed
    — nothing may be created in them."""
    if isinstance(drive, (list, tuple)):
        drive = next((d for d in drive
                      if not getattr(d, "is_readonly", False)), None)
        if drive is None:
            raise ValueError("All drives in context are synced (read-only) — "
                             "pick a writable drive.")
    _guard_writable_drive(drive)
    if folder is not None:
        # An explicit folder is respected as-is — but it must belong to
        # the caller on the target drive. Without this a cross-drive or
        # cross-user folder would silently misplace the board
        # (save_upload trusts folder.drive_id while drive_id is
        # overwritten below), so fail closed instead.
        if folder.user_id != user.id or folder.drive_id != drive.id:
            raise ValueError("Folder does not belong to the target drive.")
    if folder is None:
        # Drive-root intent: every drive keeps its whiteboards in
        # "DocIndex Whiteboards". No folder helper result on synced
        # drives means a read-only drive — the guard above already
        # failed closed naming it; a writable shared drive keeps its
        # previous drive-root placement.
        folder = whiteboards_folder(user, drive)
    scene = empty_scene(name)
    raw = list(elements or [])
    clean = [validate_element(e) for e in raw]
    # Elements without any coordinates flow into free space instead of
    # piling up at 0,0 (small models often omit geometry entirely).
    # Text on shapes becomes bound labels (shapes cannot carry text).
    auto_place(clean,
               {i for i, e in enumerate(raw) if _wants_auto(e)})
    scene["elements"] = clean + attach_labels(clean, raw)
    data = serialize(scene).encode("utf-8")
    storage = FileStorage(stream=BytesIO(data),
                          filename=f"{scene['title']}.{EXTENSION}",
                          content_type=MIME_TYPE)
    stored = file_service.save_upload(storage, user, folder=folder,
                                       drive=drive)
    stored.drive_id = drive.id
    db.session.commit()
    indexing_service.enqueue_index([stored.id])
    return stored


# ---------------------------------------------------------------------------
# Organize: every drive's whiteboards into its "DocIndex Whiteboards" folder
# ---------------------------------------------------------------------------

def organize_preview(user):
    """Whiteboards not yet under their drive's whiteboards folder.

    Returns (moves, skipped): moves are
    {file_id, name, from_drive_id, from_folder_id, to_drive_id, to_folder_id}
    dicts; skipped counts whiteboards on synced (read-only) drives, which can
    never move. Whiteboards already inside "DocIndex Whiteboards" — including
    its subfolders — are left alone. Nothing is changed — call
    apply_organize() to execute."""
    moves, skipped = [], 0
    for stored in list_boards(user.id):
        drive = stored.drive
        if drive is None or getattr(drive, "is_synced", False):
            skipped += 1
            continue
        target = whiteboards_folder(user, drive)
        if stored.folder_id is not None and _is_within(
                stored.folder, target.id):
            continue
        moves.append({
                "file_id": stored.id, "name": stored.name,
                "from_drive_id": drive.id,
                "from_drive_name": drive.name,
                "from_folder_id": stored.folder_id,
                "from_folder_name": (stored.folder.name
                                     if stored.folder else None),
                "to_drive_id": drive.id,
                "to_drive_name": drive.name,
                "to_folder_id": target.id,
                "to_folder_name": target.name,
            })
    return moves, skipped


def _is_within(folder, target_id):
    """True when folder is target or nested under it (cycle-safe)."""
    node, seen = folder, set()
    while node is not None and node.id not in seen:
        if node.id == target_id:
            return True
        seen.add(node.id)
        node = node.parent
    return False


def apply_organize(user):
    """Execute the current organize preview through the normal move path
    (version history is preserved) and persist the applied moves as a
    WhiteboardOrganizePlan for 'Revert last organize'. Returns
    (record_or_None, applied_count, skipped_count)."""
    from app.models import WhiteboardOrganizePlan
    moves, skipped = organize_preview(user)
    applied = []
    for move in moves:
        stored = get_board(move["file_id"], user.id)
        if stored is None:
            skipped += 1
            continue
        moved, error = file_service.move_file_to_drive(
            user, stored.id, move["to_drive_id"], move["to_folder_id"])
        if error:
            skipped += 1
            continue
        applied.append({
            "file_id": moved.id, "name": moved.name,
            "from_drive_id": move["from_drive_id"],
            "from_folder_id": move["from_folder_id"],
            "to_drive_id": moved.drive_id,
            "to_folder_id": moved.folder_id,
        })
    record = None
    if applied:
        record = WhiteboardOrganizePlan(user_id=user.id, plan=applied,
                                       applied=True)
        db.session.add(record)
        db.session.commit()
    return record, len(applied), skipped


def revert_organize(user):
    """Replay the inverse moves of the latest applied, non-reverted plan.
    Returns (moved_back_count, skipped_count, found)."""
    from app.models import WhiteboardOrganizePlan
    record = (WhiteboardOrganizePlan.query
              .filter_by(user_id=user.id, applied=True, reverted=False)
              .order_by(WhiteboardOrganizePlan.id.desc())
              .first())
    if record is None:
        return 0, 0, False
    moved, skipped = 0, 0
    for move in reversed(record.plan or []):
        stored = get_board(move["file_id"], user.id)
        if stored is None:
            skipped += 1
            continue
        _, error = file_service.move_file_to_drive(
            user, stored.id, move["from_drive_id"], move["from_folder_id"])
        if error:
            skipped += 1
        else:
            moved += 1
    record.reverted = True
    db.session.commit()
    return moved, skipped, True


def last_organize_plan(user):
    """Latest applied, non-reverted plan (what 'Revert' would undo)."""
    from app.models import WhiteboardOrganizePlan
    return (WhiteboardOrganizePlan.query
            .filter_by(user_id=user.id, applied=True, reverted=False)
            .order_by(WhiteboardOrganizePlan.id.desc())
            .first())


def save_board(stored, scene, note="", source="edit", skip_snapshot=False,
               force_checkpoint=False):
    """Persist a scene: atomic write + re-index. Snapshots history unless
    skipped (editor autosaves skip; explicit saves and AI edits keep one),
    throttled so a burst of saves collapses into one FileVersion.

    The whole read-check-write sequence holds the file lock and re-reads
    the row inside it, so an interleaving AI-tool write cannot slip
    between the freshness check and the write."""
    _guard_writable(stored)
    scene = validate_scene(scene)
    with file_service.file_lock(stored.id):
        # Re-read inside the write lock: the check-then-write window closes
        # here — an interleaving commit lands in the refreshed row before
        # the snapshot decision and the write.
        db.session.refresh(stored)
        latest = stored.versions[0] if stored.versions else None
        last_at = latest.created_at if latest else None
        if last_at is not None and last_at.tzinfo is None:
            # SQLite returns naive datetimes; utcnow() is timezone-aware.
            last_at = last_at.replace(tzinfo=UTC)
        if (not skip_snapshot
                and (force_checkpoint or last_at is None
                     or utcnow() - last_at > SNAPSHOT_INTERVAL)):
            file_service.snapshot_version(stored, source, note=note)
        data = serialize(scene)
        path = file_service.file_path(stored)
        tmp_path = f"{path}.tmp-{uuid.uuid4().hex}"
        with open(tmp_path, "w", encoding="utf-8", newline="") as fh:
            fh.write(data)
        os.replace(tmp_path, path)
    stored.size = len(data.encode("utf-8"))
    stored.updated_at = utcnow()
    db.session.commit()
    indexing_service.enqueue_index([stored.id])
    return scene


def scene_version(stored):
    """Opaque version string the editor polls for live AI updates."""
    ts = stored.updated_at
    return ts.isoformat() if ts else ""


def ai_error(stored, write=False):
    """Error message when the AI may not touch this board, else None."""
    try:
        scene = load(stored)
    except (ValueError, OSError):
        return None
    if scene.get("ai_hidden"):
        return ("This whiteboard is hidden from the AI by the user — do not "
                "read or mention its content. Tell the user they can unhide "
                "it from the board page.")
    if write and scene.get("ai_lock"):
        return ("This whiteboard is LOCKED against AI edits by the user. Do "
                "not generate or propose the content in chat — just tell "
                "the user the board is locked and ask them to unlock it "
                "from the board page, then repeat the request.")
    return None


def access_flags(stored):
    try:
        scene = load(stored)
    except (ValueError, OSError):
        return False, False
    return bool(scene.get("ai_lock")), bool(scene.get("ai_hidden"))


def ai_file_guard(_user, stored):
    if stored.extension != EXTENSION:
        return None
    return ai_error(stored)


def arrange(elements, mode, ids=None):
    """Align/distribute elements by bounding box. Returns (new_list, skipped).

    Locked elements are never moved - they count as skipped. Bound text
    labels follow their container by the same delta, so arranging a shape
    never detaches its label.
    """
    modes = {"align-left", "align-center-x", "align-right",
             "align-top", "align-center-y", "align-bottom",
             "distribute-x", "distribute-y"}
    if mode not in modes:
        raise ValueError(f"Unknown arrange mode {mode!r} - use one of: "
                         + ", ".join(sorted(modes)) + ".")
    wanted = set(ids or [])
    target = [e for e in elements
              if ids is None or e.get("id") in wanted]
    locked = [e for e in target if e.get("locked")]
    movable = [e for e in target if not e.get("locked")]
    need = 3 if mode.startswith("distribute") else 2
    if len(movable) < need:
        raise ValueError(f"Select at least {need} unlocked elements "
                         f"({len(locked)} selected are locked).")
    boxes = {e["id"]: (e["x"], e["y"], e["x"] + e["width"],
                        e["y"] + e["height"]) for e in movable}
    out = [dict(e) for e in elements]
    by_id = {e["id"]: e for e in out}
    if mode == "align-left":
        x0 = min(b[0] for b in boxes.values())
        for eid in boxes:
            by_id[eid]["x"] = x0
    elif mode == "align-right":
        x1 = max(b[2] for b in boxes.values())
        for eid in boxes:
            by_id[eid]["x"] = x1 - (boxes[eid][2] - boxes[eid][0])
    elif mode == "align-center-x":
        cx = sum(b[0] + b[2] for b in boxes.values()) / (2 * len(boxes))
        for eid in boxes:
            by_id[eid]["x"] = cx - (boxes[eid][2] - boxes[eid][0]) / 2
    elif mode == "align-top":
        y0 = min(b[1] for b in boxes.values())
        for eid in boxes:
            by_id[eid]["y"] = y0
    elif mode == "align-bottom":
        y1 = max(b[3] for b in boxes.values())
        for eid in boxes:
            by_id[eid]["y"] = y1 - (boxes[eid][3] - boxes[eid][1])
    elif mode == "align-center-y":
        cy = sum(b[1] + b[3] for b in boxes.values()) / (2 * len(boxes))
        for eid in boxes:
            by_id[eid]["y"] = cy - (boxes[eid][3] - boxes[eid][1]) / 2
    elif mode == "distribute-x":
        ordered = sorted(boxes, key=lambda i: boxes[i][0])
        lo, hi = boxes[ordered[0]][0], boxes[ordered[-1]][2]
        total_w = sum(boxes[i][2] - boxes[i][0] for i in ordered)
        gap = (hi - lo - total_w) / (len(ordered) - 1) if len(ordered) > 1 else 0
        gap = max(gap, 0)
        x = lo
        for eid in ordered:
            by_id[eid]["x"] = x
            x += (boxes[eid][2] - boxes[eid][0]) + gap
    else:  # distribute-y
        ordered = sorted(boxes, key=lambda i: boxes[i][1])
        lo, hi = boxes[ordered[0]][1], boxes[ordered[-1]][3]
        total_h = sum(boxes[i][3] - boxes[i][1] for i in ordered)
        gap = (hi - lo - total_h) / (len(ordered) - 1) if len(ordered) > 1 else 0
        gap = max(gap, 0)
        y = lo
        for eid in ordered:
            by_id[eid]["y"] = y
            y += (boxes[eid][3] - boxes[eid][1]) + gap
    # Bound labels follow their container by the same delta.
    for lbl in out:
        cid = lbl.get("containerId")
        if lbl.get("type") == "text" and cid in boxes:
            ox, oy = boxes[cid][0], boxes[cid][1]
            lbl["x"] += by_id[cid]["x"] - ox
            lbl["y"] += by_id[cid]["y"] - oy
    return out, len(locked)
