"""Bidirectional file backlinks + knowledge graph (Neon V2 Block 8).

Backlinks answer "who references this file": notebooks whose cells cite
``file://ID``, dashboards attaching it (or naming it in a card prompt),
automation workflows reading it, and chat conversations citing it.
The knowledge graph combines the file-to-file subset of those explicit
links with shared-#hashtag edges and top semantic-neighbor edges.
"""

import importlib
import json
import re

from . import hashtag_service

_FILE_REF_RE = re.compile(r"file://(\d+)")
_MAX_SOURCES = 200
_MAX_FILES = 300
_MAX_TAG_FILES = 12
_MAX_TAG_EDGES = 200
_MAX_SEMANTIC_SEEDS = 10


def _module_doc(name):
    """Import a module's doc helper (None when the module is off)."""
    try:
        return importlib.import_module(f"docindex_module_{name}.doc")
    except ImportError:
        return None


def _notebook_text(doc):
    """Flatten a notebook doc to searchable text (extract() mirror)."""
    parts = [doc.get("title", "")]
    for cell in doc.get("cells", []) or []:
        ctype = cell.get("type")
        if ctype in ("markdown", "code", "heading"):
            parts.append(cell.get("content", ""))
        elif ctype == "richtext":
            parts.append(re.sub(r"<[^>]+>", " ", cell.get("content", "")))
        elif ctype == "todo":
            try:
                parts.extend(i.get("text", "")
                             for i in (cell.get("meta") or {}).get("items", []))
            except (AttributeError, TypeError):
                continue
    return "\n".join(str(p) for p in parts if p)


def _snippet(text, fid, radius=60):
    match = re.search(rf"file://{fid}\b", text or "")
    if not match:
        return ""
    start = max(0, match.start() - radius)
    end = min(len(text), match.end() + radius)
    return " ".join(text[start:end].split())


def _scan_sources(user):
    """All (source_file_id, kind, source_id, name, target_id, detail) refs.

    Notebooks and dashboards are files themselves, so their StoredFile id
    doubles as the graph node. Workflows and chats are not files — their
    refs feed the backlinks panel only (the graph stays file-centric).
    """
    refs = []
    user_id = user.id

    nb_doc = _module_doc("notebooks")
    if nb_doc is not None:
        try:
            notebooks = nb_doc.list_notebooks(user_id)[:_MAX_SOURCES]
        except Exception:  # noqa: BLE001 - one broken list, not the panel
            notebooks = []
        for stored in notebooks:
            try:
                text = _notebook_text(nb_doc.load(stored))
            except (ValueError, OSError):
                continue
            for target in {int(m.group(1)) for m in _FILE_REF_RE.finditer(text)}:
                if target == stored.id:
                    continue
                refs.append({"source_file_id": stored.id, "kind": "notebook",
                             "source_id": stored.id, "name": stored.name,
                             "target_id": target,
                             "detail": _snippet(text, target)})

    dash_doc = _module_doc("dashboards")
    if dash_doc is not None:
        try:
            dashboards = dash_doc.list_dashboards(user_id)[:_MAX_SOURCES]
        except Exception:  # noqa: BLE001 - same as above
            dashboards = []
        for stored in dashboards:
            try:
                doc = dash_doc.load(stored)
            except (ValueError, OSError):
                continue
            for att in doc.get("attachments", []) or []:
                try:
                    target = int(att.get("fileId"))
                except (TypeError, ValueError):
                    continue
                refs.append({"source_file_id": stored.id, "kind": "dashboard",
                             "source_id": stored.id, "name": stored.name,
                             "target_id": target, "detail": "attached file"})
            for fid in doc.get("createdFileIds", []) or []:
                try:
                    target = int(fid)
                except (TypeError, ValueError):
                    continue
                refs.append({"source_file_id": stored.id, "kind": "dashboard",
                             "source_id": stored.id, "name": stored.name,
                             "target_id": target,
                             "detail": "run-created artifact"})
            for card in doc.get("cards", []) or []:
                blob = json.dumps({"p": card.get("prompt", ""),
                                   "s": card.get("script", "")})
                for target in {int(m.group(1))
                               for m in _FILE_REF_RE.finditer(blob)}:
                    refs.append({"source_file_id": stored.id,
                                 "kind": "dashboard", "source_id": stored.id,
                                 "name": stored.name, "target_id": target,
                                 "detail": "card '%s'" % (
                                     card.get("title") or card.get("type"))})

    try:
        auto_models = importlib.import_module(
            "docindex_module_automation.models")
    except ImportError:
        auto_models = None
    if auto_models is not None:
        try:
            workflows = (auto_models.AutomationWorkflow.query
                         .filter_by(user_id=user_id).limit(_MAX_SOURCES).all())
        except Exception:  # noqa: BLE001 - same as above
            workflows = []
        for wf in workflows:
            if wf.schedule_file_id:
                refs.append({"source_file_id": None, "kind": "workflow",
                             "source_id": wf.id, "name": wf.name,
                             "target_id": wf.schedule_file_id,
                             "detail": "schedule file"})
            try:
                graph = json.loads(wf.graph) if wf.graph else {}
            except (ValueError, TypeError):
                continue
            for node in graph.get("nodes", []) or []:
                config = node.get("config") or {}
                for key in ("file_id", "trigger_file_id"):
                    try:
                        target = int(config.get(key))
                    except (TypeError, ValueError):
                        continue
                    refs.append({"source_file_id": None, "kind": "workflow",
                                 "source_id": wf.id, "name": wf.name,
                                 "target_id": target,
                                 "detail": f"node '{node.get('id')}'"})

    from app.models import ChatConversation, ChatMessage
    try:
        convs = (ChatConversation.query.filter_by(user_id=user_id)
                 .filter(ChatConversation.context.like("%file://%"))
                 .limit(_MAX_SOURCES).all())
        with_refs = (ChatMessage.query
                     .join(ChatConversation,
                           ChatMessage.conversation_id == ChatConversation.id)
                     .filter(ChatConversation.user_id == user_id,
                             ChatMessage.content.like("%file://%"))
                     .limit(_MAX_SOURCES).all())
    except Exception:  # noqa: BLE001 - same as above
        convs, with_refs = [], []
    seen_convs = set()
    for conv in convs:
        for target in {int(m.group(1))
                       for m in _FILE_REF_RE.finditer(conv.context or "")}:
            seen_convs.add((conv.id, target))
            refs.append({"source_file_id": None, "kind": "chat",
                         "source_id": conv.id, "name": conv.title,
                         "target_id": target, "detail": "chat context"})
    for msg in with_refs:
        for target in {int(m.group(1))
                       for m in _FILE_REF_RE.finditer(msg.content or "")}:
            if (msg.conversation_id, target) in seen_convs:
                continue
            refs.append({"source_file_id": None, "kind": "chat",
                         "source_id": msg.conversation_id,
                         "name": msg.conversation.title,
                         "target_id": target, "detail": "chat message"})
    return refs


def get_backlinks(user, file_id):
    """Every notebook/dashboard/workflow/chat referencing ``file_id``."""
    return [{"kind": r["kind"], "id": r["source_id"], "name": r["name"],
             "detail": r["detail"]}
            for r in _scan_sources(user) if r["target_id"] == file_id]


def build_knowledge_graph(user, drive_id=None):
    """File-centric graph: explicit links + shared tags + top neighbors."""
    from app.models import FileIndex, StoredFile

    from . import embedding_service

    q = (StoredFile.query.filter_by(user_id=user.id)
         .filter(StoredFile.deleted_at.is_(None)))
    if drive_id is not None:
        q = q.filter_by(drive_id=drive_id)
    files = q.order_by(StoredFile.updated_at.desc()).limit(_MAX_FILES).all()
    scope = {f.id for f in files}
    nodes = [{"id": f.id, "name": f.name, "extension": f.extension,
              "drive_id": f.drive_id} for f in files]
    edges = []
    seen = set()

    def add_edge(source, target, kind, **extra):
        if source == target or source not in scope or target not in scope:
            return
        key = (source, target, kind)
        if key in seen:
            return
        seen.add(key)
        edges.append({"from": source, "to": target, "kind": kind, **extra})

    for ref in _scan_sources(user):
        if ref["source_file_id"] is not None:
            add_edge(ref["source_file_id"], ref["target_id"], "link")

    index_rows = (FileIndex.query.filter(FileIndex.file_id.in_(scope))
                  .all() if scope else [])
    by_tag = {}
    for row in index_rows:
        for tag in hashtag_service.get_tags(row):
            by_tag.setdefault(tag, []).append(row.file_id)
    for tag in sorted(by_tag):
        members = sorted(set(by_tag[tag]))[:_MAX_TAG_FILES]
        if len(members) < 2 or len(edges) >= _MAX_TAG_EDGES:
            continue
        first = members[0]
        for other in members[1:]:
            if len(edges) >= _MAX_TAG_EDGES:
                break
            add_edge(first, other, f"tag:{tag}")

    if embedding_service.embeddings_available(user):
        for stored in files[:_MAX_SEMANTIC_SEEDS]:
            try:
                pairs = embedding_service.similar_files(
                    stored, user, limit=3)
            except Exception:  # noqa: BLE001 - neighbors are best-effort
                continue
            for other, score in pairs:
                if other.id in scope:
                    add_edge(stored.id, other.id, "similar",
                             score=round(float(score), 3))
    return {"nodes": nodes, "edges": edges}
