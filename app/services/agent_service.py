import json
import re
import traceback

from flask import current_app
from sqlalchemy import func

from ..extensions import db
from ..models import Drive, FileVersion, StoredFile
from . import ai_service, file_service, hashtag_service, log_service, search_service

_SEARCH_FILTERS_SCHEMA = {
    "extensions": {
        "type": "array",
        "items": {"type": "string"},
        "description": "Only these extensions, e.g. [\"pdf\", \"md\"].",
    },
    "folder_id": {
        "type": "integer",
        "description": "Restrict to this folder.",
    },
    "recursive": {
        "type": "boolean",
        "description": "With folder_id, also include subfolders (default false).",
    },
    "min_words": {
        "type": "integer",
        "description": "Only files with at least this many words.",
    },
    "max_words": {
        "type": "integer",
        "description": "Only files with at most this many words.",
    },
    "min_size": {
        "type": "integer",
        "description": "Only files at least this many bytes.",
    },
    "max_size": {
        "type": "integer",
        "description": "Only files at most this many bytes.",
    },
    "has_tags": {
        "type": "boolean",
        "description": "Only files that have hashtags.",
    },
    "has_caption": {
        "type": "boolean",
        "description": "Only files with an AI image caption.",
    },
}

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "search_files",
            "description": (
                "Full-text search over the user's files (filenames, hashtags, "
                "extracted document text and AI image captions), hybridized "
                "with semantic similarity when embeddings are on. "
                "Supports \"quoted phrases\", boolean operators "
                "(AND, OR, NOT) and column scopes (name:, tags:, caption:, "
                "text:). Plain words are matched by prefix — append '*' to a "
                "word stem to also match longer forms (e.g. budg* matches "
                "budget and budgets). Returns matching files with snippets, "
                "plus 'total' (how many files matched overall). Narrow big "
                "result sets with the metadata filters, and use count_files "
                "first to measure how many files a query hits."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": (
                            "FTS5 query: plain terms (prefix-matched, ANDed), "
                            "\"quoted phrases\", AND/OR/NOT, or column scopes "
                            "like tags:finance."),
                    },
                    **_SEARCH_FILTERS_SCHEMA,
                    "sort": {
                        "type": "string",
                        "enum": ["relevance", "name", "size", "word_count",
                                 "updated_at"],
                        "description": "Result order (default relevance).",
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["keyword", "semantic", "hybrid"],
                        "description": (
                            "Retrieval mode: 'keyword' (exact FTS5 words), "
                            "'semantic' (meaning, typos and cross-language "
                            "match), or 'hybrid' (both fused — default, "
                            "falls back to keyword when embeddings are "
                            "off). Use semantic/hybrid when the question is "
                            "about meaning rather than exact words."),
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max results to return (default 10, max 25).",
                    },
                    "offset": {
                        "type": "integer",
                        "description": "Skip this many results, for pagination (default 0).",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "count_files",
            "description": (
                "Count how many files match a query and/or metadata filters, "
                "with breakdowns by extension and drive — WITHOUT reading any "
                "content. Use this to measure a search before diving in: if "
                "the total is huge, narrow the query or filters; if zero, "
                "broaden them. Accepts the same query and filters as "
                "search_files (except sort/limit/offset)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Same query syntax as search_files; omit to count with filters only.",
                    },
                    **_SEARCH_FILTERS_SCHEMA,
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": (
                "Read the extracted text or caption of a file by its id. Large "
                "files are returned in chunks: use 'start' (character offset) "
                "and 'length' to page through them, and check 'has_more' and "
                "'total_chars' in the result to know if you should continue "
                "reading. For large files, prefer locating the relevant part "
                "with grep_file first and then reading only that region."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "file_id": {"type": "integer", "description": "The file id."},
                    "start": {
                        "type": "integer",
                        "description": "Character offset to start reading from (default 0).",
                    },
                    "length": {
                        "type": "integer",
                        "description": "Max characters to return (default 20000, max 50000).",
                    },
                },
                "required": ["file_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "view_image",
            "description": (
                "Look at an image file by its id and get a detailed visual "
                "description: objects, people, scenes, colors and any visible "
                "text. Use this when the user asks what an image shows or "
                "what is written in it — read_file only returns the stored "
                "caption, which may be missing or too short. Pass 'question' "
                "to focus the look (e.g. 'what does the sign say?')."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "file_id": {"type": "integer", "description": "The image file id."},
                    "question": {
                        "type": "string",
                        "description": "What to focus on (optional).",
                    },
                },
                "required": ["file_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "grep_file",
            "description": (
                "Search for a word or phrase INSIDE one file's extracted text "
                "and return only the matching lines (numbered) with "
                "surrounding context — much cheaper than read_file for large "
                "files. Use it to locate the exact section that matters, then "
                "read_file around that spot only if more context is needed."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "file_id": {"type": "integer", "description": "The file id."},
                    "pattern": {
                        "type": "string",
                        "description": "Text to find (case-insensitive literal match).",
                    },
                    "context": {
                        "type": "integer",
                        "description": "Lines of context around each match (default 2, max 10).",
                    },
                },
                "required": ["file_id", "pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": (
                "List the files and folders in the user's drive, optionally "
                "inside one folder. With recursive=true, lists every folder "
                "(with parent ids and file counts) and every file (up to 200 "
                "files / 500 folders, truncated flags set beyond that) — a "
                "cheap map of the drive's structure. On large drives prefer "
                "search_files with specific queries instead of a full "
                "recursive map."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "folder_id": {
                        "type": "integer",
                        "description": "Folder id to list; omit for the root.",
                    },
                    "recursive": {
                        "type": "boolean",
                        "description": "List the whole drive tree instead of one level (default false).",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_file_info",
            "description": (
                "Get metadata for a file by its id: name, size, type, dates, "
                "word/line counts, folder path, hashtag list, caption "
                "presence and number of stored versions."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "file_id": {"type": "integer", "description": "The file id."},
                },
                "required": ["file_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_hashtags",
            "description": (
                "Save search hashtags for a file, replacing the current ones. "
                "Only use this when the user explicitly asks you to create or "
                "change a file's hashtags. Each hashtag must be short and "
                "lowercase, with no '#' prefix."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "file_id": {"type": "integer", "description": "The file id."},
                    "hashtags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "The hashtags to save (max 10).",
                    },
                },
                "required": ["file_id", "hashtags"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_hashtags",
            "description": (
                "List every hashtag used across the user's files, with usage "
                "counts. Use this to discover the existing tag vocabulary, then "
                "search_files with the exact tag terms (or tags:<term>) for "
                "faster, precise results."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_drives",
            "description": (
                "List the user's drives with file counts, total size and "
                "whether each is read-only (synced from disk). Use this to "
                "discover what drives exist; when the chat is scoped to one "
                "drive, suggest switching drives if the answer may live in "
                "another one."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_behaviors",
            "description": (
                "List the user's enabled behaviors — reusable AI instructions "
                "(system prompts) managed on the Behaviors page and picked in "
                "Automation AI nodes. Disabled behaviors are not listed."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_behavior",
            "description": (
                "Create or update one of the user's behaviors (a named, "
                "reusable AI instruction / system prompt). Pass id to update "
                "an existing one; without id, a behavior with the same name "
                "is updated, otherwise a new one is created (enabled)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Short behavior name, e.g. 'Translator'",
                    },
                    "content": {
                        "type": "string",
                        "description": "The instruction text the AI follows",
                    },
                    "id": {
                        "type": "integer",
                        "description": "Existing behavior id (optional)",
                    },
                },
                "required": ["name", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "move_files",
            "description": (
                "Move files and/or folders to another drive (and optionally "
                "into a folder there). Use list_drives first to discover "
                "drive ids. Refuses read-only drives. When moving between "
                "drives, files keep their content; provide folder_id to "
                "place items inside a specific folder (omit for the drive "
                "root). Moving a folder moves everything inside it."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "file_ids": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": "File ids to move.",
                    },
                    "folder_ids": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": "Folder ids to move (with contents).",
                    },
                    "drive_id": {
                        "type": "integer",
                        "description": "Destination drive id (must be writable).",
                    },
                    "folder_id": {
                        "type": "integer",
                        "description": "Destination folder id inside that drive (optional).",
                    },
                },
                "required": ["drive_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "copy_files",
            "description": (
                "Copy files and/or folders to another writable drive "
                "(optionally into one of its folders), keeping the "
                "originals in place. Use list_drives first to discover "
                "drive ids. Duplicates are renamed automatically."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "file_ids": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": "File ids to copy.",
                    },
                    "folder_ids": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": "Folder ids to copy (with contents).",
                    },
                    "drive_id": {
                        "type": "integer",
                        "description": "Destination drive id (must be writable).",
                    },
                    "folder_id": {
                        "type": "integer",
                        "description": "Destination folder id inside that drive (optional).",
                    },
                },
                "required": ["drive_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_folder",
            "description": (
                "Create a folder in a drive (optionally inside another "
                "folder). Use list_drives first to discover drive ids; omit "
                "drive_id to use the drive in scope. Refuses read-only "
                "drives. Names that already exist are renamed automatically."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Folder name (required).",
                    },
                    "drive_id": {
                        "type": "integer",
                        "description": "Drive id (defaults to the drive in scope).",
                    },
                    "parent_id": {
                        "type": "integer",
                        "description": "Parent folder id inside that drive (optional).",
                    },
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_folder",
            "description": (
                "Delete a folder by id: its files are moved to the trash "
                "(restorable from the Trash page) and the folder itself is "
                "removed. Refuses read-only drives. This cannot be undone "
                "for the folder itself, so confirm with the user first when "
                "unsure."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "folder_id": {
                        "type": "integer",
                        "description": "Folder id to delete.",
                    },
                },
                "required": ["folder_id"],
            },
        },
    },
]

SYSTEM_PROMPT = """You are the assistant of DocIndex, a personal file drive.
Answer the user's questions using the knowledge stored in their files.

Rules:
- Work step by step. Do NOT try to answer in one go.
- IMPORTANT: before every tool call, ALWAYS write one or two short sentences
  of reasoning as plain message content — explain what you are looking for and
  why. Never call a tool without stating your reasoning first.
- Search like a funnel: broad first, then narrow. When a topic may span many
  files, call count_files first to measure the result set; if it is large,
  refine with a better query or filters (extensions, min_words, folder)
  before calling search_files.
- search_files defaults to hybrid retrieval (keywords + meaning fused); pass
  mode "keyword" for exact-word matching or "semantic" for pure meaning
  (typos, paraphrases, cross-language). If the question is about meaning
  rather than exact words, try mode "semantic" when keyword finds nothing.
- search_files uses FTS5 syntax: "quoted phrases", AND/OR/NOT and column
  scopes (name:, tags:, caption:). Plain words match by prefix, so use word
  stems with '*' (e.g. budg* matches budget/budgets).
- To answer what an image shows, call view_image — read_file only returns
  its stored caption, which may be missing or too short for the question.
- To answer a question about a specific file, call grep_file first to find
  the exact lines that matter, then read_file only around that section if
  you need more context. Never read a whole large file when grep_file can
  pinpoint the relevant part.
- Prefer a single tool call per step; wait for the result before continuing.
- Large files are read in chunks: when read_file returns has_more=true, call
  it again with start set to start + returned_chars to continue reading.
  Continue until you have the information you need.
- Always cite the files you used by name, like [filename](file://ID).
- When the user asks you to create hashtags for a file, read the file first,
  then call set_hashtags with up to 10 short, lowercase tags (no '#' prefix).
- Files can have hashtags, and search_files matches them with a high score.
  When the user mentions a tag or topic, call list_hashtags first to find the
  exact tag terms in use, then search_files with those terms.
- Some files are marked read_only=true — they mirror a real folder on disk
  and cannot be edited, moved or deleted. Never offer to modify them.
- If the files don't contain the answer, say so honestly — never invent content.
- Answer in the same language the user writes in.
- When you write the FINAL answer (no more tool calls needed), end it with
  the marker [[END]] on its own line. Never use this marker anywhere else or
  in the middle of a message."""


# Smaller/local models sometimes narrate the next step ("Vou ler o ficheiro…",
# "Let me read the file…") without emitting the tool call in the same
# response. When that happens the text looks like a final answer but is really
# intermediate reasoning, so we detect the stated intent and nudge the model
# to continue instead of ending the task mid-way.
_INTENT_RE = re.compile(
    r"(\bvou\b|\bvamos\b|\birei\b|\bde seguida\b|\bpreciso\b"
    r"|\blet me\b|\bi will\b|\bi'll\b|\bi'm going to\b|\bi need to\b"
    r"|\bi should\b|\bnext\b"
    r"|\bvoy a\b|\bvamos a\b|\bnecesito\b)",
    re.IGNORECASE,
)

_NUDGE = ("You described what you plan to do next but did not call any tool. "
          "Continue the task now: call the next tool if you still need "
          "information, or write the final answer now, ending it with "
          "[[END]], if you are done.")

# The previous reply was cut off by the token limit (finish_reason=length) —
# that is never a deliberate final answer.
_TRUNCATED_NUDGE = ("Your previous message was cut off by the output length "
                    "limit. Continue from where you stopped: call the next "
                    "tool if you still need information, or write the "
                    "complete final answer ending it with [[END]].")

_MAX_NUDGES = 4

# Explicit "I am done" signal requested in the system prompt: the final answer
# ends with [[END]] on its own line. Small/local models sometimes emit the
# marker mid-message and keep writing (a rephrased second copy of the same
# answer) — so the FIRST occurrence ends the answer: everything from it on
# is dropped. Tolerant to spacing/case. A positive signal, not a hard gate —
# models that never emit it fall back to the heuristic checks below.
_FIRST_MARKER_RE = re.compile(r"\[\[\s*END\s*\]\]", re.IGNORECASE)


def _strip_final_marker(text):
    """Cut text at the first [[END]] marker: the model declared itself done,
    anything after it is a same-response repeat. Returns (text, had_marker).
    """
    m = _FIRST_MARKER_RE.search(text or "")
    if not m:
        return text, False
    return text[:m.start()].rstrip(), True

# A message citing a source file ([name](file://ID)) is a composed answer,
# not a statement of intent.
_ANSWER_SIGNAL_RE = re.compile(r"\]\(file://\d+\)")

# Pushback after a nudge ("I already have the answer…") or a reference to
# something already said means the model considers itself done — accept it
# as the final answer instead of nudging again (which produced loops where
# the model repeated 'I already have the answer').
_DONE_RE = re.compile(
    r"(\bi already\b|\bas (i|we) (said|mentioned|discussed)\b"
    r"|\bjá (tenho|respondi|disse|indiquei|mostrei)\b"
    r"|\bcomo (já )?(disse|indiquei|mencionei)\b"
    r"|\bya (tengo|respondí|dije|mostré)\b|\bcomo (ya )?(dije|mencioné)\b)",
    re.IGNORECASE,
)


def _looks_like_intent(text):
    """True when the message reads like stated intent to keep working rather
    than a final answer. Only the TAIL is checked — intent is announced at
    the end ("Let me now read X"), while a real answer may legitimately
    contain "next"/"I will" earlier in the text."""
    if _ANSWER_SIGNAL_RE.search(text):
        return False
    tail = text[-300:]
    if _DONE_RE.search(tail):
        return False
    return bool(_INTENT_RE.search(tail))

# grep_file output budgets: the goal is to point the model at the right
# section, not to stream the whole file through the chat.
GREP_MAX_MATCHES = 40
GREP_MAX_CHARS = 8000

# Context-window budget: accumulated tool results are what blows up the
# prompt (a handful of 50k read_file chunks already exceeds most local
# models). Only the most recent tool results are kept intact; older ones
# are trimmed to a head + a note telling the model to re-call the tool.
_TOOL_HISTORY_KEEP = 4
_TOOL_RESULT_TRIM = 1000

# Hard cap for a single tool result: no tool response may ever exceed this,
# regardless of history trimming — one unbounded payload (e.g. a recursive
# list_files over a 14k-folder drive) alone can overflow the context window.
_TOOL_MSG_HARD_CAP = 30_000


def _trim_tool_messages(messages):
    """Trim older tool results in-place so the prompt stays within the
    model's context window. The last `_TOOL_HISTORY_KEEP` tool messages are
    kept intact; older ones longer than `_TOOL_RESULT_TRIM` chars are cut
    to their head (which keeps file ids/names) plus a re-call hint."""
    tool_idx = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
    for i in tool_idx[:-_TOOL_HISTORY_KEEP] if len(tool_idx) > _TOOL_HISTORY_KEEP else []:
        content = messages[i].get("content") or ""
        if len(content) > _TOOL_RESULT_TRIM:
            messages[i] = {**messages[i], "content": (
                content[:_TOOL_RESULT_TRIM]
                + f"… [trimmed {len(content) - _TOOL_RESULT_TRIM} chars to fit the "
                  "context window — call the tool again if you need this data]")}


def _cap_tool_result(result):
    """Serialize a tool result, hard-capping it at `_TOOL_MSG_HARD_CAP` chars
    so no single tool response can blow the context window on its own."""
    content = json.dumps(result, ensure_ascii=False, default=str)
    if len(content) > _TOOL_MSG_HARD_CAP:
        content = (content[:_TOOL_MSG_HARD_CAP]
                   + f"… [tool result truncated at {_TOOL_MSG_HARD_CAP} chars"
                     " — too large for the context window; retry with more"
                     " specific queries/filters]")
    return content


def _estimate_tokens(messages):
    """Rough prompt size in tokens (~4 chars/token), tool-call args included."""
    total = 0
    for m in messages:
        content = m.get("content")
        if isinstance(content, str):
            total += len(content)
        for call in m.get("tool_calls") or []:
            total += len(json.dumps(call, default=str))
    return total // 4


def _drop_oldest_unit(messages):
    """Drop the oldest droppable message. An assistant message carrying tool
    calls is dropped together with its tool responses — providers reject
    orphaned tool messages. Never dropped: system messages, the final
    message, and the LAST remaining user message (the prompt must always
    contain a user turn — some chat templates hard-fail without one)."""
    last_user = max((i for i, m in enumerate(messages)
                     if m.get("role") == "user"), default=None)
    for i, msg in enumerate(messages):
        role = msg.get("role")
        if role == "system" or i == last_user or i == len(messages) - 1:
            continue
        if role == "assistant" and msg.get("tool_calls"):
            ids = {c.get("id") for c in msg["tool_calls"]}
            j = i + 1
            while (j < len(messages) and messages[j].get("role") == "tool"
                   and messages[j].get("tool_call_id") in ids):
                j += 1
            del messages[i:j]
        else:
            del messages[i]
        return True
    return False


def _fit_prompt(messages, budget):
    """Drop oldest conversation units until the estimated prompt fits the
    budget (max_prompt_tokens). Returns how many units were dropped."""
    dropped = 0
    while _estimate_tokens(messages) > budget and _drop_oldest_unit(messages):
        dropped += 1
    return dropped


def _tool_search_files(user, query, drive=None, **kw):
    out = search_service.search_advanced(
        user, query,
        sort=kw.get("sort") or "relevance",
        offset=kw.get("offset") or 0,
        limit=kw.get("limit") or 10,
        mode=kw.get("mode") or "auto",
        drive=drive,
        extensions=kw.get("extensions"),
        folder_id=kw.get("folder_id"),
        recursive=bool(kw.get("recursive")),
        min_words=kw.get("min_words"),
        max_words=kw.get("max_words"),
        min_size=kw.get("min_size"),
        max_size=kw.get("max_size"),
        has_tags=bool(kw.get("has_tags")),
        has_caption=bool(kw.get("has_caption")),
    )
    # Keep the JSON payload compact: drop empty/None fields.
    results = [
        {k: v for k, v in r.items() if v not in (None, "", [])}
        for r in out["results"]
    ]
    hidden = _drop_guarded(user, results)
    return {"results": results, "total": out["total"] - hidden}


def _drop_guarded(user, results):
    """Remove module-guarded files (e.g. AI-hidden notebooks) from a search
    result list, in place. Returns how many were dropped."""
    if not _FILE_GUARDS or not results:
        return 0
    files = {f.id: f for f in StoredFile.query.filter(
        StoredFile.id.in_([r["file_id"] for r in results])).all()}
    kept, dropped = [], 0
    for r in results:
        stored = files.get(r["file_id"])
        if stored is not None and _file_guard_error(user, stored):
            dropped += 1
            continue
        kept.append(r)
    results[:] = kept
    return dropped


def _tool_count_files(user, query=None, drive=None, **kw):
    return search_service.count_files(
        user, query,
        drive=drive,
        extensions=kw.get("extensions"),
        folder_id=kw.get("folder_id"),
        recursive=bool(kw.get("recursive")),
        min_words=kw.get("min_words"),
        max_words=kw.get("max_words"),
        min_size=kw.get("min_size"),
        max_size=kw.get("max_size"),
        has_tags=bool(kw.get("has_tags")),
        has_caption=bool(kw.get("has_caption")),
    )


# File guards (registered by modules): fn(user, stored) -> error str|None.
# A guarded file is invisible to the AI: read/grep/info tools refuse it and
# search/list results drop it.
_FILE_GUARDS = []


def register_file_guard(fn, module=None):
    """Register an AI file guard. Module guards apply only while the owning
    module is enabled."""
    _FILE_GUARDS.append((module, fn))


def _file_guard_error(user, stored):
    from . import module_service

    for module, fn in _FILE_GUARDS:
        if module and not module_service.is_enabled(module):
            continue
        err = fn(user, stored)
        if err:
            return err
    return None


def _tool_read_file(user, file_id, start=0, length=20_000):
    stored = (StoredFile.query
              .filter_by(id=file_id, user_id=user.id)
              .filter(StoredFile.deleted_at.is_(None))
              .first())
    if not stored:
        return {"error": "File not found."}
    if stored.drive is not None and stored.drive.deleted_at is not None:
        return {"error": "File not found."}  # the whole drive is trashed
    guarded = _file_guard_error(user, stored)
    if guarded:
        return {"error": guarded}

    content = ""
    index = stored.index
    if index:
        content = index.extracted_text or index.caption or ""
    if not content and stored.is_editable:
        try:
            content = file_service.read_text_content(stored, max_chars=500_000)
        except OSError:
            pass
    if not content:
        return {"file_id": stored.id, "name": stored.name,
                "content": "", "note": "No text content available for this file."}

    start = max(0, int(start or 0))
    length = min(max(1, int(length or 20_000)), 50_000)
    total = len(content)
    chunk = content[start:start + length]

    return {
        "file_id": stored.id,
        "name": stored.name,
        "start": start,
        "returned_chars": len(chunk),
        "total_chars": total,
        "has_more": start + len(chunk) < total,
        "content": chunk,
    }


def _tool_view_image(user, file_id, question=None):
    """Look at an image through the vision model and return a detailed
    description. The fresh caption is stored on the file index so search
    and later reads benefit from it."""
    stored = (StoredFile.query
              .filter_by(id=file_id, user_id=user.id)
              .filter(StoredFile.deleted_at.is_(None))
              .first())
    if not stored:
        return {"error": "File not found."}
    guarded = _file_guard_error(user, stored)
    if guarded:
        return {"error": guarded}
    if not stored.is_image:
        return {"error": f"'{stored.name}' is not an image — view_image only works on images."}
    cfg = ai_service.config_for(user)
    if not cfg.get("enabled") or not cfg.get("base_url"):
        return {"error": "AI vision is not configured."}
    focus = (question or "").strip()
    instruction = (
        "Look carefully at this image and answer this question about it: "
        + focus
        + " Describe what you see so the answer is complete."
        if focus else
        "Describe this image in detail: objects, people, scenes, colors, "
        "any visible text, and the overall context.")
    try:
        caption = ai_service.caption_image(
            file_service.file_path(stored), config=cfg,
            instruction=instruction, user=user)
    except ai_service.AIError as exc:
        return {"error": str(exc)[:300]}
    except Exception:  # noqa: BLE001 - vision backend down etc.
        return {"error": "The vision model is unreachable right now."}
    if not (caption or "").strip():
        return {"error": "The vision model returned nothing."}
    # Refresh the stored caption so search and later reads benefit.
    try:
        index = stored.index
        if index is not None:
            index.caption = caption
            db.session.commit()
    except Exception:  # noqa: BLE001 - the caption matters, not its persistence
        db.session.rollback()
    return {"file_id": stored.id, "name": stored.name,
            "caption": caption, "focus": focus or None}


def _tool_grep_file(user, file_id, pattern, context=2):
    stored = (StoredFile.query
              .filter_by(id=file_id, user_id=user.id)
              .filter(StoredFile.deleted_at.is_(None))
              .first())
    if not stored:
        return {"error": "File not found."}
    guarded = _file_guard_error(user, stored)
    if guarded:
        return {"error": guarded}
    pattern = (pattern or "").strip()
    if not pattern:
        return {"error": "Empty pattern."}

    content = ""
    index = stored.index
    if index:
        content = index.extracted_text or index.caption or ""
    if not content and stored.is_editable:
        try:
            content = file_service.read_text_content(stored, max_chars=500_000)
        except OSError:
            pass
    if not content:
        return {"file_id": stored.id, "name": stored.name, "matches": 0,
                "note": "No text content available for this file."}

    lines = content.splitlines()
    needle = pattern.lower()
    hits = [i for i, ln in enumerate(lines) if needle in ln.lower()]
    if not hits:
        return {"file_id": stored.id, "name": stored.name, "matches": 0,
                "shown": 0, "truncated": False, "content": ""}

    ctx = max(0, min(int(context or 0) if context else 2, 10))
    # Merge overlapping context windows so no line is emitted twice.
    windows = []
    for i in hits[:GREP_MAX_MATCHES]:
        lo, hi = max(0, i - ctx), min(len(lines), i + ctx + 1)
        if windows and lo <= windows[-1][1]:
            windows[-1] = (windows[-1][0], max(windows[-1][1], hi))
        else:
            windows.append((lo, hi))

    out, used = [], 0
    char_truncated = False
    for lo, hi in windows:
        if out:
            out.append("…")
        for n in range(lo, hi):
            line = f"{n + 1}: {lines[n]}"
            if used + len(line) > GREP_MAX_CHARS:
                char_truncated = True
                break
            out.append(line)
            used += len(line) + 1
        if char_truncated:
            break

    return {
        "file_id": stored.id,
        "name": stored.name,
        "matches": len(hits),
        "shown": min(len(hits), GREP_MAX_MATCHES),
        "truncated": len(hits) > GREP_MAX_MATCHES or char_truncated,
        "content": "\n".join(out),
    }


def _guard_visible(user, files):
    """Drop module-guarded files (e.g. AI-hidden notebooks) from a list of
    StoredFile objects."""
    if not _FILE_GUARDS:
        return files
    return [f for f in files if not _file_guard_error(user, f)]


def _tool_list_files(user, folder_id=None, drive=None, recursive=False):
    from ..models import Folder

    files_q = (StoredFile.query
               .filter_by(user_id=user.id)
               .filter(StoredFile.deleted_at.is_(None)))
    folders_q = Folder.query.filter_by(user_id=user.id)
    drive_ids = search_service.drive_id_list(drive)
    if drive_ids is not None:
        scope = drive_ids or [-1]  # explicit empty scope matches nothing
        files_q = files_q.filter(StoredFile.drive_id.in_(scope))
        folders_q = folders_q.filter(Folder.drive_id.in_(scope))

    if recursive:
        counts = dict(
            files_q.with_entities(StoredFile.folder_id, func.count())
            .group_by(StoredFile.folder_id).all())
        files = _guard_visible(
            user, files_q.order_by(StoredFile.name).limit(201).all())
        folders = folders_q.order_by(Folder.name).limit(501).all()
        return {
            "folders": [
                {"folder_id": f.id, "name": f.name, "parent_id": f.parent_id,
                 "file_count": counts.get(f.id, 0)}
                for f in folders[:500]
            ],
            "files": [
                {"file_id": f.id, "name": f.name, "folder_id": f.folder_id,
                 "size": f.size,
                 "read_only": file_service.is_readonly_file(f)}
                for f in files[:200]
            ],
            "truncated": len(files) > 200,
            "folders_truncated": len(folders) > 500,
        }

    if folder_id:
        files_q = files_q.filter_by(folder_id=folder_id)
        folders_q = folders_q.filter_by(parent_id=folder_id)
    else:
        files_q = files_q.filter(StoredFile.folder_id.is_(None))
        folders_q = folders_q.filter(Folder.parent_id.is_(None))
    return {
        "folders": [{"folder_id": f.id, "name": f.name} for f in folders_q.all()],
        "files": [
            {"file_id": f.id, "name": f.name, "size": f.size,
             "read_only": file_service.is_readonly_file(f)}
            for f in _guard_visible(user, files_q.limit(100).all())
        ],
    }


def _tool_get_file_info(user, file_id):
    from ..models import Folder

    stored = (StoredFile.query
              .filter_by(id=file_id, user_id=user.id)
              .filter(StoredFile.deleted_at.is_(None))
              .first())
    if not stored:
        return {"error": "File not found."}
    guarded = _file_guard_error(user, stored)
    if guarded:
        return {"error": guarded}

    # Walk up the folder tree to build the full path (bounded, cycle-safe).
    parts, folder, seen = [], stored.folder, set()
    while folder is not None and folder.id not in seen and len(parts) < 20:
        seen.add(folder.id)
        parts.append(folder.name)
        folder = (Folder.query.get(folder.parent_id)
                  if folder.parent_id else None)
    folder_path = "/".join(reversed(parts)) or "/"

    index = stored.index
    version_count = (db.session.query(func.count(FileVersion.id))
                     .filter_by(file_id=stored.id).scalar())
    return {
        "file_id": stored.id,
        "name": stored.name,
        "extension": stored.extension,
        "size": stored.size,
        "folder_path": folder_path,
        "created_at": stored.created_at.isoformat() if stored.created_at else None,
        "updated_at": stored.updated_at.isoformat() if stored.updated_at else None,
        "index_status": index.status if index else "none",
        "word_count": index.word_count if index else None,
        "line_count": index.line_count if index else None,
        "has_caption": bool(index and index.caption),
        "versions": version_count,
        "hashtags": hashtag_service.get_tags(index),
    }


def _tool_move_files(user, args, drive=None):
    from . import file_service
    dest_id = args.get("drive_id")
    folder_id = args.get("folder_id")
    dest = Drive.query.filter_by(id=dest_id, user_id=user.id).first()
    if dest is None:
        return {"error": "Destination drive not found."}
    if getattr(dest, "is_readonly", False):
        return {"error": f"Drive '{dest.name}' is read-only."}
    moved, skipped, details = [], [], []
    for fid in args.get("file_ids", []) or []:
        stored, error = file_service.move_file_to_drive(
            user, fid, dest.id, folder_id)
        (moved if stored else skipped).append(fid)
        if stored:
            details.append(f"moved '{stored.name}'")
        else:
            details.append(f"skipped file {fid}: {error}")
    for fid in args.get("folder_ids", []) or []:
        folder, error = file_service.move_folder(
            user, fid, dest.id, folder_id)
        if folder:
            moved.append(f"folder:{folder.id}")
            details.append(f"moved folder '{folder.name}'")
        else:
            skipped.append(f"folder:{fid}")
            details.append(f"skipped folder ({error})")
    return {"moved": len(moved), "skipped": len(skipped), "details": details}


def _tool_copy_files(user, args, drive=None):
    from . import file_service
    dest_id = args.get("drive_id")
    folder_id = args.get("folder_id")
    dest = Drive.query.filter_by(id=dest_id, user_id=user.id).first()
    if dest is None:
        return {"error": "Destination drive not found."}
    if getattr(dest, "is_readonly", False):
        return {"error": f"Drive '{dest.name}' is read-only."}
    copied, skipped, details = [], [], []
    for fid in args.get("file_ids", []) or []:
        copy, error = file_service.copy_file_to_drive(
            user, fid, dest.id, folder_id)
        if copy:
            copied.append(copy.id)
            details.append(f"copied '{copy.name}'")
        else:
            skipped.append(fid)
            details.append(f"skipped file {fid}: {error}")
    for fid in args.get("folder_ids", []) or []:
        folder, error = file_service.copy_folder(
            user, fid, dest.id, folder_id)
        if folder:
            copied.append(f"folder:{folder.id}")
            details.append(f"copied folder '{folder.name}'")
        else:
            skipped.append(f"folder:{fid}")
            details.append(f"skipped folder ({error})")
    return {"copied": len(copied), "skipped": len(skipped), "details": details}


def _resolve_tool_drive(user, args, drive=None):
    """Drive for a folder tool: explicit drive_id wins, otherwise the
    single drive in scope. Returns (drive, error)."""
    from ..models import Drive as _Drive
    dest_id = args.get("drive_id")
    if dest_id:
        dest = _Drive.query.filter_by(id=dest_id, user_id=user.id).first()
        if dest is None:
            return None, "Drive not found."
        return dest, None
    ids = search_service.drive_id_list(drive) or []
    if len(ids) != 1:
        return None, ("Pass drive_id (use list_drives to discover drives)."
                      if not ids else
                      "Several drives are in scope — pass one drive_id.")
    dest = _Drive.query.filter_by(id=ids[0], user_id=user.id).first()
    if dest is None:
        return None, "Drive not found."
    return dest, None


def _tool_create_folder(user, args, drive=None):
    from ..models import Folder as _Folder
    from . import file_service
    name = (args.get("name") or "").strip()
    if not name:
        return {"error": "A folder name is required."}
    dest, error = _resolve_tool_drive(user, args, drive)
    if error:
        return {"error": error}
    if getattr(dest, "is_readonly", False):
        return {"error": f"Drive '{dest.name}' is read-only."}
    parent = None
    parent_id = args.get("parent_id")
    if parent_id:
        parent = _Folder.query.filter_by(id=parent_id,
                                        user_id=user.id).first()
        if parent is None or parent.drive_id != dest.id:
            return {"error": "Parent folder not found in that drive."}
    folder = _Folder(name=file_service.unique_folder_name(
        user.id, dest.id, parent.id if parent else None, name[:255]),
        user_id=user.id, drive_id=dest.id,
        parent_id=parent.id if parent else None)
    db.session.add(folder)
    db.session.commit()
    return {"folder_id": folder.id, "name": folder.name,
            "drive_id": dest.id, "parent_id": folder.parent_id}


def _tool_delete_folder(user, args, drive=None):
    from . import file_service
    folder_id = args.get("folder_id")
    if not folder_id:
        return {"error": "A folder_id is required."}
    trashed, error = file_service.delete_folder_tree(user, folder_id)
    if error:
        return {"error": error}
    return {"deleted": True, "folder_id": folder_id,
            "files_trashed": trashed}


def _tool_set_hashtags(user, file_id, hashtags):
    stored = (StoredFile.query
              .filter_by(id=file_id, user_id=user.id)
              .filter(StoredFile.deleted_at.is_(None))
              .first())
    if not stored:
        return {"error": "File not found."}
    tags = hashtag_service.set_tags(stored, hashtags, source="ai")
    return {"file_id": stored.id, "name": stored.name, "hashtags": tags}


def _tool_list_hashtags(user, drive=None):
    tags = hashtag_service.get_all_tags(user, drive)
    return [{"tag": tag, "count": count} for tag, count in tags[:50]]


def _tool_list_drives(user, drive=None):
    """Every drive the user owns, with file counts and sizes."""
    drives = (Drive.query.filter_by(user_id=user.id)
              .order_by(Drive.name).all())
    scoped = None
    if drive is not None:
        dl = drive if isinstance(drive, (list, tuple)) else [drive]
        scoped = ", ".join(d.name for d in dl)
    stats = dict(
        (row.drive_id, (row.n, row.bytes))
        for row in db.session.query(
            StoredFile.drive_id,
            func.count(StoredFile.id).label("n"),
            func.coalesce(func.sum(StoredFile.size), 0).label("bytes"))
        .filter(StoredFile.user_id == user.id,
                StoredFile.deleted_at.is_(None))
        .group_by(StoredFile.drive_id).all())
    return {
        "total": len(drives),
        "scoped_to": scoped,
        "drives": [{
            "id": d.id, "name": d.name,
            "read_only": bool(d.is_readonly),
            "files": stats.get(d.id, (0, 0))[0],
            "bytes": stats.get(d.id, (0, 0))[1],
        } for d in drives],
    }


def _tool_list_behaviors(user):
    """The user's enabled behaviors (reusable AI instructions)."""
    from . import behavior_service
    items = behavior_service.list_behaviors(user.id, enabled_only=True)
    return {"total": len(items),
            "behaviors": [{"id": b.id, "name": b.name, "content": b.content}
                          for b in items[:100]]}


def _tool_save_behavior(user, name, content, behavior_id=None):
    from . import behavior_service
    name = (name or "").strip()[:120]
    content = (content or "").strip()
    if not name or not content:
        return {"error": "name and content are required."}
    behavior, action = behavior_service.save_by_name_or_id(
        user.id, name, content, behavior_id)
    if behavior is None:
        return {"error": f"Behavior {behavior_id} not found."}
    return {"ok": True, "id": behavior.id, "name": behavior.name,
            "note": f"Behavior {action}. It is now available (enabled) in "
                    "the behavior field of every Automation AI node."}


TOOL_HANDLERS = {
    "search_files": lambda user, args, drive: _tool_search_files(
        user, args.get("query", ""), drive,
        **{k: v for k, v in args.items() if k != "query"}),
    "count_files": lambda user, args, drive: _tool_count_files(
        user, args.get("query"), drive,
        **{k: v for k, v in args.items() if k != "query"}),
    "read_file": lambda user, args, drive: _tool_read_file(
        user, args.get("file_id"), args.get("start", 0), args.get("length", 20_000)),
    "view_image": lambda user, args, drive: _tool_view_image(
        user, args.get("file_id"), args.get("question")),
    "grep_file": lambda user, args, drive: _tool_grep_file(
        user, args.get("file_id"), args.get("pattern"), args.get("context", 2)),
    "list_files": lambda user, args, drive: _tool_list_files(
        user, args.get("folder_id"), drive, bool(args.get("recursive"))),
    "get_file_info": lambda user, args, drive: _tool_get_file_info(
        user, args.get("file_id")),
    "set_hashtags": lambda user, args, drive: _tool_set_hashtags(
        user, args.get("file_id"), args.get("hashtags") or []),
    "list_hashtags": lambda user, args, drive: _tool_list_hashtags(user, drive),
    "list_drives": lambda user, args, drive: _tool_list_drives(user, drive),
    "list_behaviors": lambda user, args, drive: _tool_list_behaviors(user),
    "save_behavior": lambda user, args, drive: _tool_save_behavior(
        user, args.get("name"), args.get("content"), args.get("id")),
    "move_files": lambda user, args, drive: _tool_move_files(user, args, drive),
    "copy_files": lambda user, args, drive: _tool_copy_files(user, args, drive),
    "create_folder": lambda user, args, drive: _tool_create_folder(user, args, drive),
    "delete_folder": lambda user, args, drive: _tool_delete_folder(user, args, drive),
}

_STEP_LABELS = {
    "search_files": "Searched files",
    "count_files": "Counted files",
    "read_file": "Read file",
    "view_image": "Viewed image",
    "grep_file": "Searched inside file",
    "list_files": "Listed drive",
    "get_file_info": "Checked file info",
    "set_hashtags": "Saved hashtags",
    "list_hashtags": "Listed hashtags",
    "list_drives": "Listed drives",
    "list_behaviors": "Listed behaviors",
    "save_behavior": "Saved behavior",
    "move_files": "Moved files",
    "copy_files": "Copied files",
    "create_folder": "Created folder",
    "delete_folder": "Deleted folder",
}

# Present-tense wording for the live "tool is working" chip (tool_start):
# the step label above reads naturally only once the call has finished.
_RUNNING_LABELS = {
    "search_files": "Searching files",
    "count_files": "Counting files",
    "read_file": "Reading file",
    "view_image": "Viewing image",
    "grep_file": "Searching inside file",
    "list_files": "Listing drive",
    "get_file_info": "Checking file info",
    "set_hashtags": "Saving hashtags",
    "list_hashtags": "Listing hashtags",
    "list_drives": "Listing drives",
    "list_behaviors": "Listing behaviors",
    "save_behavior": "Saving behavior",
    "move_files": "Moving files",
    "copy_files": "Copying files",
    "create_folder": "Creating folder",
    "delete_folder": "Deleting folder",
}

# ---------------------------------------------------------------------------
# Tool registry: the core tools above are registered below; modules add
# extra tools via register_tool() (namespaced as "<module>.<tool>").
# TOOLS / TOOL_HANDLERS / _STEP_LABELS remain the public core aliases.
_TOOL_REGISTRY = {}


def register_tool(name, definition, handler, label=None, module=None):
    """Register an AI tool. Module tools must pass ``module`` and are only
    offered to the model while that module is enabled.

    The definition sent to the model is normalized to the FULL namespaced
    name ("<module>.<tool>") — the model calls back exactly the name it was
    offered, so a plain name here would make every call "Unknown tool".

    Idempotent: re-registering the same name from the same module (second
    create_app in tests, dev reloader) is a no-op instead of crashing the
    module load."""
    full = f"{module}.{name}" if module else name
    if full in _TOOL_REGISTRY:
        # Module tools reload on every create_app (tests, dev reloader):
        # same module re-registering is a no-op. Core duplicates and
        # cross-module collisions still raise.
        if module is not None and _TOOL_REGISTRY[full].get("module") == module:
            return
        raise ValueError(f"AI tool '{full}' is already registered")
    definition = {**definition,
                  "function": {**definition["function"], "name": full}}
    _TOOL_REGISTRY[full] = {
        "definition": definition,
        "handler": handler,
        "label": label or full,
        "module": module,
    }


for _core_name in TOOL_HANDLERS:
    register_tool(
        _core_name,
        next(t for t in TOOLS if t["function"]["name"] == _core_name),
        TOOL_HANDLERS[_core_name],
        label=_STEP_LABELS.get(_core_name),
    )


_active_tools_cache = {"at": 0.0, "enabled": frozenset(), "all_mods": None}


def _active_tools():
    """(definitions, handlers, labels) for core tools plus enabled modules.

    Module flags change rarely; cache the enabled-module set for a few
    seconds to avoid a DB hit per agent step (long tasks take dozens).
    """
    import time as _time

    from . import module_service

    now = _time.monotonic()
    mods = {e["module"] for e in _TOOL_REGISTRY.values() if e["module"]}
    try:
        testing = bool(current_app.testing)
    except Exception:  # noqa: BLE001 - no app context in some unit tests
        testing = False
    if testing or (now - _active_tools_cache["at"] > 5
            or _active_tools_cache["all_mods"] != mods):
        enabled = {m for m in mods if module_service.is_enabled(m)}
        # Per-tool opt-outs (e.g. AI Utils sections/tools disabled by an
        # admin) — expanded to full "<module>.<tool>" names, cached with
        # the same TTL so toggles apply within seconds.
        disabled = set()
        for m in enabled:
            try:
                disabled |= module_service.disabled_tool_names(m)
            except Exception:  # noqa: BLE001 - a bad toggle never breaks tools
                continue
        _active_tools_cache.update(at=now, enabled=frozenset(enabled),
                                   disabled=frozenset(disabled),
                                   all_mods=set(mods))
    else:
        enabled = _active_tools_cache["enabled"]
        disabled = _active_tools_cache.get("disabled", frozenset())
    definitions, handlers, labels = [], {}, {}
    for full, entry in _TOOL_REGISTRY.items():
        if entry["module"] and entry["module"] not in enabled:
            continue
        if full in disabled:
            continue
        definitions.append(entry["definition"])
        handlers[full] = entry["handler"]
        labels[full] = entry["label"]
    return definitions, handlers, labels


# Max file-reference chips attached to a tool_result event (the chat UI
# renders them as clickable chips under the settled tool line).
_RESULT_FILES_CAP = 8


def _result_files(result):
    """Extract [{"id", "name"}] file references from a tool result, for the
    chat UI's clickable file chips. Covers the shapes the file-referencing
    tools return: a single file ("file_id" + "name", e.g. read_file /
    get_file_info / grep_file / set_hashtags) or result lists ("results" /
    "files" rows, e.g. search_files / list_files). Deduped, capped at
    `_RESULT_FILES_CAP`; None when the result references no files."""
    if not isinstance(result, dict) or "error" in result:
        return None
    out, seen = [], set()

    def _add(fid, name):
        try:
            fid = int(fid)
        except (TypeError, ValueError):
            return
        if not name or fid in seen or len(out) >= _RESULT_FILES_CAP:
            return
        seen.add(fid)
        out.append({"id": fid, "name": str(name)})

    if result.get("file_id") is not None:
        _add(result.get("file_id"), result.get("name"))
    for key in ("results", "files"):
        rows = result.get(key)
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict):
                    _add(row.get("file_id"), row.get("name"))
    return out or None


def _summarize_result(name, result):
    """One-line human summary of a tool result, shown live in the chat UI."""
    if isinstance(result, dict) and "error" in result:
        return f"Error: {result['error']}"
    if name == "search_files":
        found = result.get("results", [])
        total = result.get("total", len(found))
        if not found:
            return "No files found."
        names = ", ".join(r["name"] for r in found[:5])
        more = f" (+{total - 5} more)" if total > 5 else ""
        return f"Found {total} file(s): {names}{more}"
    if name == "count_files":
        total = result.get("total", 0)
        exts = result.get("by_extension") or {}
        top = ", ".join(f".{e or '?'}×{n}" for e, n in
                        sorted(exts.items(), key=lambda kv: -kv[1])[:4])
        return f"{total} file(s)" + (f" — {top}" if top else "")
    if name == "read_file":
        base = (f"Read {result.get('returned_chars', 0):,} of "
                f"{result.get('total_chars', 0):,} chars")
        return base + (" — more content available" if result.get("has_more") else " — end of file")
    if name == "grep_file":
        matches = result.get("matches", 0)
        if not matches:
            return "No matches inside the file."
        extra = " (truncated)" if result.get("truncated") else ""
        return f"{matches} matching line(s) in {result.get('name', '?')}{extra}"
    if name == "view_image":
        caption = (result.get("caption") or "").strip().replace("\n", " ")
        if len(caption) > 120:
            caption = caption[:120] + "…"
        return f"Seen {result.get('name', '?')}: {caption}" if caption else "Image seen."
    if name == "list_files":
        return (f"{len(result.get('folders', []))} folder(s), "
                f"{len(result.get('files', []))} file(s)")
    if name == "get_file_info":
        return (f"{result.get('name', '?')} — {result.get('size', 0):,} bytes, "
                f"index: {result.get('index_status', '?')}")
    if name == "list_hashtags":
        if not result:
            return "No hashtags in use yet."
        tags = ", ".join(f"#{r['tag']} ({r['count']})" for r in result[:10])
        more = f" (+{len(result) - 10} more)" if len(result) > 10 else ""
        return f"{len(result)} hashtag(s): {tags}{more}"
    return str(result)[:200]


def _complete(messages, tools, config, block=False):
    """One model call, streaming when enabled.

    Yields ("thinking_token", text) for reasoning deltas and
    ("answer_token", text) for content deltas; returns the assembled message
    dict (same shape as chat_completion's). Falls back once to the
    non-streaming chat_completion if the provider fails before sending any
    delta (e.g. it rejects streamed tool calls). With block=True, rate-limit
    waits sleep for a slot instead of raising (background tasks).

    `block` is only forwarded when True: several tests mock chat_completion
    with plain functions that don't accept the keyword.
    """
    block_kw = {"block": True} if block else {}
    if not config.get("streaming", True):
        return ai_service.chat_completion(messages, tools=tools, config=config,
                                          **block_kw)

    got_delta = False
    try:
        stream = ai_service.chat_completion_stream(
            messages, tools=tools, config=config, **block_kw)
        while True:
            try:
                kind, payload = next(stream)
            except StopIteration:
                break
            if kind == "done":
                return payload
            got_delta = True
            # Expose deltas to the caller as chat events.
            yield ("thinking_token" if kind == "reasoning" else "answer_token",
                   payload)
    except ai_service.AIError as exc:
        if got_delta:
            raise  # mid-stream failure: the route reports it as an error event
        # A 404 means the model/endpoint does not exist on the provider —
        # retrying non-streaming would fail identically, so surface it now.
        if getattr(exc, "status_code", None) == 404:
            raise
        current_app.logger.warning(
            "AI streaming failed before any delta; retrying non-streaming.")
        return ai_service.chat_completion(messages, tools=tools, config=config,
                                          **block_kw)
    raise ai_service.AIError("AI stream ended without a completed message.")


def run_agent_events(user, history, drive=None, *, max_steps=None, should_stop=None,
                     block=False):
    """Run the multi-step tool-calling loop, yielding events as they happen.

    `history` is a list of {"role": ..., "content": ...} chat messages.
    `drive` optionally scopes search/list tools to a single drive.
    `max_steps` overrides the per-connection/global step limit (used by
    long-horizon background tasks, which get a much larger budget).
    `should_stop` is an optional zero-arg callable checked before every step;
    when it returns True the loop stops early with a ("stopped", ...) event.
    `block=True` makes rate-limit waits sleep for a slot instead of raising —
    background tasks throttle themselves instead of failing.
    Yields, in order:
      ("thinking_token", text)               — live reasoning delta (streaming)
      ("answer_token", text)                 — live content delta (streaming)
      ("usage", {...})                       — token spend of one model call
                                      (prompt_tokens, completion_tokens,
                                      estimated, model); emitted after every
                                      call, including the out-of-steps final
      ("thinking", text)                       — the model's intermediate reasoning
      ("tool_start", {"label", "name", "index", "max_steps"}) — a tool is
                                     about to run; yielded BEFORE the handler
                                     executes so the client can animate a
                                     live chip. index is the 1-based step
                                     number, max_steps the step budget.
      ("step", {"label", "detail", "index", "max_steps"}) — a tool call being made
      ("tool_result", {"label", "summary", "files"}) — what the tool returned;
                                     "files" lists referenced files
                                     ([{"id", "name"}]) when present
      ("notice", text)                         — automatic context compaction
      ("stopped", text)                        — cancelled via `should_stop`
      ("answer", text)                         — the final answer (always last)

    With streaming, a ("thinking", text) event that follows answer_token
    events carries the same text the client already rendered in a tentative
    answer bubble — the client should move that bubble into the reasoning box
    (the message turned out to be narration before a tool call, not the final
    answer).
    """
    config = ai_service.config_for(user)
    if max_steps is None:
        max_steps = config.get("max_steps") or current_app.config.get("AI_MAX_STEPS", 16)
    # Clamp: negative/zero would run zero steps, huge values run away cost.
    try:
        max_steps = int(max_steps)
    except (TypeError, ValueError):
        max_steps = 16
    max_steps = max(1, min(max_steps, 128))
    system = SYSTEM_PROMPT
    if drive is not None:
        drives = list(drive) if isinstance(drive, (list, tuple)) else [drive]
        names = ", ".join(f'"{d.name}"' for d in drives)
        system += (f"\n- You are currently working inside the user's "
                   f"{names} drive{'s' if len(drives) > 1 else ''} — only "
                   f"files from {'those drives' if len(drives) > 1 else 'that drive'} "
                   f"are visible to you.")
    # Merge any leading system messages from the caller (e.g. the attachments
    # notice added by the chat route) into the main system prompt — some chat
    # templates (e.g. Qwen in LM Studio) reject a system message that is not
    # the first and only one.
    history = list(history)
    while history and history[0].get("role") == "system":
        system += "\n" + history.pop(0)["content"]
    messages = [{"role": "system", "content": system}] + history
    nudges = 0
    prompt_budget = (config.get("max_prompt_tokens")
                     or current_app.config.get("AI_MAX_PROMPT_TOKENS", 60_000))
    fit_notified = False
    active_tools, active_handlers, active_labels = _active_tools()

    for step_index in range(max_steps):
        if should_stop is not None and should_stop():
            yield ("stopped", "Task stopped by the user.")
            return
        _trim_tool_messages(messages)
        # Hard prompt budget: drop the oldest conversation units (whole
        # tool-call exchanges at a time) until the estimated size fits.
        dropped = _fit_prompt(messages, prompt_budget)
        if dropped and not fit_notified:
            fit_notified = True
            # Visible in the chat (notice card), not just the reasoning box —
            # the user must know the AI is now working with less history.
            yield ("notice",
                   f"Context compacted automatically: {dropped} older "
                   "conversation block(s) were dropped to fit this model's "
                   "context window. Use Summarize & reset to compact the "
                   "history into a summary instead of losing it.")
        message = yield from _complete(messages, active_tools, config, block=block)
        # finish_reason and usage are metadata for the loop, not part of the
        # message — strip them so they are never sent back to the provider
        # (strict APIs reject unknown message fields).
        finish_reason = message.pop("finish_reason", None)
        usage = message.pop("usage", None)
        if isinstance(usage, dict):
            # One event per model call: the task runner persists these as
            # AIUsageEvent rows (per-message badge + global stats).
            yield ("usage", {"prompt_tokens": usage.get("prompt_tokens", 0),
                             "completion_tokens": usage.get("completion_tokens", 0),
                             "estimated": bool(usage.get("estimated")),
                             "model": config.get("model")})
        messages.append(message)

        # Intermediate reasoning: either plain content alongside tool calls,
        # or a dedicated reasoning field (Kimi/DeepSeek-style thinking models)
        reasoning = (message.get("content") or "").strip()
        if not reasoning:
            reasoning = (message.get("reasoning_content")
                         or message.get("reasoning") or "").strip()
        tool_calls = message.get("tool_calls") or []

        if not tool_calls:
            # Layered "is it done?" check:
            # 1. finish_reason=length -> truncated output, never final.
            # 2. [[END]] marker (first occurrence — anything after it is a
            #    same-response repeat) -> explicit final answer, never nudge.
            # 3. otherwise fall back to the intent heuristics (tail-only
            #    regex + citation/pushback guards). Models that never emit
            #    the marker degrade to this path, not to a worse one.
            truncated = finish_reason == "length"
            reasoning, has_marker = _strip_final_marker(reasoning)
            if has_marker:
                # The UI and the persisted transcript never see the marker
                # (during token streaming a partial marker may briefly appear
                # in the tentative bubble; the finalized answer replaces it).
                message["content"] = reasoning
            if truncated and nudges < _MAX_NUDGES:
                nudges += 1
                if reasoning:
                    yield ("thinking", reasoning)
                messages.append({"role": "user", "content": _TRUNCATED_NUDGE})
                continue
            if (not has_marker and reasoning and nudges < _MAX_NUDGES
                    and _looks_like_intent(reasoning)):
                # The model narrated its next step without calling the tool —
                # surface it as reasoning and push the model to continue.
                nudges += 1
                yield ("thinking", reasoning)
                messages.append({"role": "user", "content": _NUDGE})
                continue
            yield ("answer", reasoning)
            return

        if reasoning:
            yield ("thinking", reasoning)

        for call in tool_calls:
            name = call.get("function", {}).get("name", "")
            raw_args = call.get("function", {}).get("arguments") or "{}"
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            except json.JSONDecodeError:
                args = {}

            # Announce BEFORE the handler runs: the client shows an animated
            # "working" chip while the call itself executes (the slow part).
            running_label = _RUNNING_LABELS.get(
                name, active_labels.get(name, name))
            yield ("tool_start", {"label": running_label, "name": name,
                                  "index": step_index + 1,
                                  "max_steps": max_steps})

            handler = active_handlers.get(name)
            try:
                result = handler(user, args, drive) if handler else {"error": f"Unknown tool '{name}'."}
            except Exception as exc:  # noqa: BLE001 - a tool bug must not kill the run
                log_service.log_event("error", "ai_task",
                                      f"Tool '{name}' raised {exc!r}",
                                      detail=traceback.format_exc(),
                                      user_id=user.id)
                result = {"error": f"Tool '{name}' failed: {exc}. Try a different approach."}
            if not isinstance(result, dict):
                result = {"error": f"Tool '{name}' returned an unusable result."}

            detail = args.get("query") or args.get("pattern") \
                or (result.get("name") if isinstance(result, dict) else "") \
                or args.get("file_id") or ""
            if name == "read_file" and args.get("start"):
                detail = f"{detail} (from char {args['start']})"
            label = active_labels.get(name, name)
            yield ("step", {"label": label, "detail": str(detail),
                            "index": step_index + 1, "max_steps": max_steps})
            result_payload = {"label": label,
                              "summary": _summarize_result(name, result)}
            files = _result_files(result)
            if files:
                result_payload["files"] = files
            yield ("tool_result", result_payload)
            # A tool may ask the browser to react (e.g. the automation
            # editor reloads the canvas after edit_workflow).
            if isinstance(result, dict) and isinstance(result.get("ui"), dict):
                yield ("ui_action", result["ui"])

            messages.append({
                "role": "tool",
                "tool_call_id": call.get("id", ""),
                "content": _cap_tool_result(result),
            })

    # Out of steps: force a final answer (no tools offered) with whatever was
    # gathered, so the user gets a usable — possibly partial — answer and can
    # continue the conversation instead of hitting a dead end.
    messages.append({"role": "user", "content": (
        "You have used all available tool steps. Write the final answer now "
        "with the information you already have. If something is still "
        "missing, say so honestly and summarize what you found.")})
    answer = ""
    usage_tail = None
    try:
        final = yield from _complete(messages, None, config, block=block)
        usage_tail = final.pop("usage", None)
        answer, _ = _strip_final_marker((final.get("content") or "").strip())
    except ai_service.AIError:
        answer = ""
    if isinstance(usage_tail, dict):
        yield ("usage", {"prompt_tokens": usage_tail.get("prompt_tokens", 0),
                         "completion_tokens": usage_tail.get("completion_tokens", 0),
                         "estimated": bool(usage_tail.get("estimated")),
                         "model": config.get("model")})
    yield ("answer",
           answer or "I reached the maximum number of search steps without a "
                      "final answer. Please try rephrasing your question.")


def run_agent(user, history, drive=None):
    """Non-streaming wrapper: returns (answer, steps)."""
    answer, steps = "", []
    for kind, payload in run_agent_events(user, history, drive=drive):
        if kind == "step":
            steps.append(payload)
        elif kind in ("thinking", "answer"):
            answer = payload
        # thinking_token / answer_token deltas are ignored here — the final
        # "answer" event always carries the complete text.
    return answer, steps
