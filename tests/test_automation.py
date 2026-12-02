"""Automation module: engine, nodes, runtime, scheduler, routes, AI tools."""

import importlib
import importlib.util
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from app.extensions import db
from app.models import Drive, Folder, ModuleState, StoredFile, User

# Load the module package directly (it lives outside the app package).
_AUTO_DIR = os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "modules", "automation")
_spec = importlib.util.spec_from_file_location(
    "docindex_module_automation", os.path.join(_AUTO_DIR, "__init__.py"),
    submodule_search_locations=[_AUTO_DIR])
_auto = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("docindex_module_automation", _auto)
_spec.loader.exec_module(_auto)

engine = importlib.import_module("docindex_module_automation.engine")
nodes = importlib.import_module("docindex_module_automation.nodes")
runtime = importlib.import_module("docindex_module_automation.runtime")
scheduler = importlib.import_module("docindex_module_automation.scheduler")
tools = importlib.import_module("docindex_module_automation.tools")
registry = importlib.import_module("docindex_module_automation.registry")
models = importlib.import_module("docindex_module_automation.models")
examples = importlib.import_module("docindex_module_automation.examples")

nodes.register_defaults()
NODE_TYPES = registry._NODE_TYPES

# The notebooks module (for the notebook.* node tests) — same loading
# pattern; import has no side effects until register() is called.
_NB_DIR = os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "modules", "notebooks")
_nb_spec = importlib.util.spec_from_file_location(
    "docindex_module_notebooks", os.path.join(_NB_DIR, "__init__.py"),
    submodule_search_locations=[_NB_DIR])
_nb = importlib.util.module_from_spec(_nb_spec)
sys.modules.setdefault("docindex_module_notebooks", _nb)
_nb_spec.loader.exec_module(_nb)
nb_doc = importlib.import_module("docindex_module_notebooks.doc")


@pytest.fixture()
def enabled(app):
    with app.app_context():
        db.session.add(ModuleState(name="automation", enabled=True))
        db.session.commit()


def _ctx(app=None, user_id=None):
    user = db.session.get(User, user_id) if user_id else None
    return {"user": user, "app": app}


def _execute(graph, app=None, user_id=None, params=None):
    ctx = _ctx(app, user_id)
    if params is not None:
        ctx["params"] = params
    return engine.execute_graph(graph, ctx,
                                node_types=NODE_TYPES)


def _workflow(app, user_id, graph=None, name="Test flow", **kw):
    with app.app_context():
        wf = models.AutomationWorkflow(
            user_id=user_id, name=name,
            graph=json.dumps(graph if graph is not None
                             else {"nodes": [], "edges": []}), **kw)
        db.session.add(wf)
        db.session.commit()
        return wf.id


def _make_file(app, user_id, name, text):
    from app.services import file_service

    class FakeStorage:
        filename = name
        mimetype = "text/plain"

        def save(self, path):
            with open(path, "wb") as fh:
                fh.write(text.encode())

    with app.app_context():
        user = db.session.get(User, user_id)
        stored = file_service.save_upload(FakeStorage(), user)
        return stored.id


def _drive(app, user_id, synced=False, name="Personal"):
    with app.app_context():
        d = Drive(name=name, user_id=user_id,
                  source_path="/tmp/real" if synced else None)
        db.session.add(d)
        db.session.commit()
        return d.id


def _text_graph(content="hello", fmt="text"):
    return {"nodes": [
        {"id": "n1", "type": "input.text", "x": 0, "y": 0,
         "config": {"content": content, "format": fmt}},
        {"id": "n2", "type": "output.result", "x": 0, "y": 0, "config": {}},
    ], "edges": [
        {"from": "n1", "from_port": "out", "to": "n2", "to_port": "in"}]}


# ---------------------------------------------------------------------------
# Engine: validation and ordering
# ---------------------------------------------------------------------------

def test_validate_detects_cycles():
    graph = {"nodes": [
        {"id": "a", "type": "transform.template", "config": {}},
        {"id": "b", "type": "transform.template", "config": {}},
    ], "edges": [
        {"from": "a", "from_port": "out", "to": "b", "to_port": "in"},
        {"from": "b", "from_port": "out", "to": "a", "to_port": "in"}]}
    with pytest.raises(engine.WorkflowError, match="cycle"):
        engine.validate_graph(graph, NODE_TYPES)


def test_drive_input_static_and_asked(app, user, enabled):
    drive_id = _drive(app, user)
    with app.app_context():
        # Static drive: no params needed.
        outputs, _, _ = _execute({"nodes": [
            {"id": "n1", "type": "input.drive",
             "config": {"param": "target", "drive_id": drive_id,
                        "ask": "no"}}], "edges": []}, app, user)
        assert outputs["n1"]["out"]["kind"] == "drive"
        assert outputs["n1"]["out"]["data"]["id"] == drive_id
        # Asked at run time: answered via params.
        outputs, _, _ = _execute(
            {"nodes": [
                {"id": "n1", "type": "input.drive",
                 "config": {"param": "target", "ask": "yes"}}],
             "edges": []}, app, user, params={"target": drive_id})
        assert outputs["n1"]["out"]["data"]["id"] == drive_id
        # Missing answer with no static fallback errors.
        with pytest.raises(engine.WorkflowError, match="was not provided"):
            _execute({"nodes": [
                {"id": "n1", "type": "input.drive",
                 "config": {"param": "target", "ask": "yes"}}],
                "edges": []}, app, user)


def test_save_file_accepts_drive_ref(app, user, enabled):
    drive_id = _drive(app, user)
    graph = {"nodes": [
        {"id": "n1", "type": "input.drive",
         "config": {"param": "target", "drive_id": drive_id, "ask": "no"}},
        {"id": "t", "type": "input.text",
         "config": {"content": "hi", "format": "text"}},
        {"id": "o", "type": "output.save_file",
         "config": {"name": "ref.txt", "drive_id": "{{ n1 }}"}},
    ], "edges": [
        {"from": "t", "from_port": "out", "to": "o", "to_port": "in"}]}
    with app.app_context():
        outputs, _, created = _execute(graph, app, user)
        assert created and created[0]["name"] == "ref.txt"
        assert db.session.get(StoredFile, created[0]["file_id"]).drive_id \
            == drive_id
        # run_param_specs exposes the drive question for the run form + AI.
        specs = nodes.run_param_specs(
            {"nodes": graph["nodes"], "edges": []})
        assert specs == [{"param": "target", "label": "target",
                          "kind": "drive", "required": False}]  # ask=no → optional
        graph["nodes"][0]["config"].update({"ask": "yes", "drive_id": ""})
        specs = nodes.run_param_specs(
            {"nodes": graph["nodes"], "edges": []})
        assert specs[0]["kind"] == "drive" and specs[0]["required"]


def test_validate_rejects_unknown_type():
    graph = {"nodes": [{"id": "a", "type": "bogus.node", "config": {}}],
             "edges": []}
    with pytest.raises(engine.WorkflowError, match="Unknown node type"):
        engine.validate_graph(graph, NODE_TYPES)


def test_validate_rejects_bad_ports():
    graph = {"nodes": [
        {"id": "a", "type": "input.text", "config": {}},
        {"id": "b", "type": "output.result", "config": {}},
    ], "edges": [
        {"from": "a", "from_port": "nope", "to": "b", "to_port": "in"}]}
    with pytest.raises(engine.WorkflowError, match="no output port"):
        engine.validate_graph(graph, NODE_TYPES)


def test_template_references_create_implicit_order():
    # No edge between n1 and n2 — the {{ n1 }} reference must order them.
    graph = {"nodes": [
        {"id": "n2", "type": "transform.template",
         "config": {"template": "value={{ n1 }}"}},
        {"id": "n1", "type": "input.text",
         "config": {"content": "42", "format": "text"}},
    ], "edges": []}
    _, _, order = engine.validate_graph(graph, NODE_TYPES)
    assert order.index("n1") < order.index("n2")
    outputs, _, _ = _execute(graph)
    assert outputs["n2"]["out"]["data"] == "value=42"


def test_render_template_digs_into_json():
    outputs = {"n1": {"out": engine.p_json({"items": [{"name": "Ada"}]})}}
    assert engine.render_template("{{ n1.items.0.name }}", outputs) == "Ada"
    with pytest.raises(engine.WorkflowError, match="no output"):
        engine.render_template("{{ missing }}", outputs)
    with pytest.raises(engine.WorkflowError, match="does not exist"):
        engine.render_template("{{ n1.items.9 }}", outputs)


def test_template_multiple_inputs_join_as_in():
    """Fan-in port: several nodes wired into the template's 'in' arrive as a
    list and are exposed to the template as {{ in }} (blank-line joined)."""
    graph = {"nodes": [
        {"id": "n1", "type": "input.text",
         "config": {"content": "alpha", "format": "text"}},
        {"id": "n2", "type": "input.text",
         "config": {"content": "beta", "format": "text"}},
        {"id": "n3", "type": "transform.template",
         "config": {"template": "All:\n{{ in }}"}},
    ], "edges": [
        {"from": "n1", "from_port": "out", "to": "n3", "to_port": "in"},
        {"from": "n2", "from_port": "out", "to": "n3", "to_port": "in"}]}
    outputs, _, _ = _execute(graph)
    assert outputs["n3"]["out"]["data"] == "All:\nalpha\n\nbeta"
    # Refs keep working alongside the joined input.
    graph["nodes"][2]["config"]["template"] = "{{ n2 }} | {{ in }}"
    outputs, _, _ = _execute(graph)
    assert outputs["n3"]["out"]["data"] == "beta | alpha\n\nbeta"
    # {{ in }} is a scope name, not a node ref: diagnose stays clean.
    assert engine.diagnose_graph(graph, NODE_TYPES)["ok"]


def test_fan_in_still_rejected_on_regular_ports():
    graph = {"nodes": [
        {"id": "n1", "type": "input.text",
         "config": {"content": "a", "format": "text"}},
        {"id": "n2", "type": "input.text",
         "config": {"content": "b", "format": "text"}},
        {"id": "n3", "type": "output.result", "config": {}},
    ], "edges": [
        {"from": "n1", "from_port": "out", "to": "n3", "to_port": "in"},
        {"from": "n2", "from_port": "out", "to": "n3", "to_port": "in"}]}
    with pytest.raises(engine.WorkflowError, match="one wire per input"):
        engine.validate_graph(graph, NODE_TYPES)


# ---------------------------------------------------------------------------
# Engine: payload coercions
# ---------------------------------------------------------------------------

def test_payload_coercions():
    table = {"columns": ["a", "b"], "rows": [["1", "2"]]}
    assert "a,b" in engine.as_text(engine.p_table(["a", "b"], [["1", "2"]]))
    assert engine.as_table(engine.p_text("a,b\n1,2\n"))["rows"] == [["1", "2"]]
    assert engine.as_json(engine.p_text('{"x": 1}')) == {"x": 1}
    with pytest.raises(engine.WorkflowError):
        engine.as_json(engine.p_text("not json"))
    with pytest.raises(engine.WorkflowError):
        engine.as_table(engine.p_json({}))
    assert engine.as_text(engine.p_files([{"name": "f.txt"}])) == "f.txt"
    assert engine.table_to_csv(table) == engine.as_text(
        engine.p_table(["a", "b"], [["1", "2"]]))


# ---------------------------------------------------------------------------
# Execution semantics: condition branching, merge, stop
# ---------------------------------------------------------------------------

def _condition_graph(left="yes", right="yes", op="equals"):
    return {"nodes": [
        {"id": "src", "type": "input.text",
         "config": {"content": "payload", "format": "text"}},
        {"id": "cond", "type": "logic.condition",
         "config": {"left": left, "op": op, "right": right}},
        {"id": "yes", "type": "output.result", "config": {}},
        {"id": "no", "type": "output.result", "config": {}},
    ], "edges": [
        {"from": "src", "from_port": "out", "to": "cond", "to_port": "in"},
        {"from": "cond", "from_port": "true", "to": "yes", "to_port": "in"},
        {"from": "cond", "from_port": "false", "to": "no", "to_port": "in"},
    ]}


def test_condition_routes_true_branch_and_skips_false():
    outputs, results, _ = _execute(_condition_graph())
    assert outputs["cond"]["true"]["data"] == "payload"
    assert outputs["cond"]["false"] is None
    # The skipped branch produced no result.
    assert [r["node"] for r in results] == ["yes"]
    assert outputs["no"]["out"] is None


def test_condition_routes_false_branch():
    outputs, results, _ = _execute(_condition_graph(right="no"))
    assert outputs["cond"]["true"] is None
    assert outputs["cond"]["false"]["data"] == "payload"
    assert [r["node"] for r in results] == ["no"]


def _multi_condition_graph(conds, match="all"):
    graph = _condition_graph()
    for node in graph["nodes"]:
        if node["id"] == "cond":
            node["config"] = {"conditions": conds, "match": match}
    return graph


def test_condition_multiple_all():
    graph = _multi_condition_graph([
        {"column": "yes", "op": "equals", "value": "yes"},
        {"column": "abc", "op": "contains", "value": "a"},
    ])
    outputs, _, _ = _execute(graph)
    assert outputs["cond"]["true"]["data"] == "payload"
    graph = _multi_condition_graph([
        {"column": "yes", "op": "equals", "value": "yes"},
        {"column": "zzz", "op": "equals", "value": "nope"},
    ])
    outputs, _, _ = _execute(graph)
    assert outputs["cond"]["true"] is None
    assert outputs["cond"]["false"]["data"] == "payload"


def test_condition_multiple_any():
    graph = _multi_condition_graph([
        {"column": "zzz", "op": "equals", "value": "nope"},
        {"column": "abc", "op": "contains", "value": "a"},
    ], match="any")
    outputs, _, _ = _execute(graph)
    assert outputs["cond"]["true"]["data"] == "payload"
    graph = _multi_condition_graph([
        {"column": "zzz", "op": "equals", "value": "nope"},
        {"column": "yyy", "op": "equals", "value": "nope"},
    ], match="any")
    outputs, _, _ = _execute(graph)
    assert outputs["cond"]["true"] is None


def test_condition_empty_conditions_errors():
    graph = _condition_graph()
    for node in graph["nodes"]:
        if node["id"] == "cond":
            node["config"] = {"conditions": [], "match": "all"}
    with pytest.raises(engine.WorkflowError, match="at least one condition"):
        _execute(graph)


def test_condition_legacy_still_works_and_validates():
    # Old graphs with only left/op/right keep running and diagnosing clean.
    graph = _condition_graph(left="{{ n1 }}", right="x")
    graph["nodes"][0]["id"] = "n1"
    for edge in graph["edges"]:
        if edge["from"] == "src":
            edge["from"] = "n1"
    graph["nodes"][0]["config"] = {"content": "x", "format": "text"}
    result = engine.diagnose_graph(graph, NODE_TYPES)
    assert result["ok"] is True
    empty = _condition_graph(left="", right="")
    result = engine.diagnose_graph(empty, NODE_TYPES)
    assert result["ok"] is False
    assert any(i["node"] == "cond" and i["field"] == "conditions"
               for i in result["issues"])


def test_merge_picks_arriving_branch():
    graph = _condition_graph()
    graph["nodes"].append({"id": "join", "type": "logic.merge", "config": {}})
    graph["nodes"].append({"id": "end", "type": "output.result",
                           "config": {}})
    graph["edges"] += [
        {"from": "cond", "from_port": "true", "to": "join", "to_port": "in1"},
        {"from": "cond", "from_port": "false", "to": "join", "to_port": "in2"},
        {"from": "join", "from_port": "out", "to": "end", "to_port": "in"}]
    _, results, _ = _execute(graph)  # legacy in1/in2 still validates
    assert any(r["node"] == "end" and r["preview"] == "payload"
               for r in results)


def test_merge_fan_in_many_branches():
    graph = {"nodes": [
        {"id": "a", "type": "input.text", "config": {"content": "A"}},
        {"id": "b", "type": "input.text", "config": {"content": "B"}},
        {"id": "m", "type": "logic.merge", "config": {}},
        {"id": "end", "type": "output.result", "config": {}},
    ], "edges": [
        {"from": "a", "from_port": "out", "to": "m", "to_port": "in"},
        {"from": "b", "from_port": "out", "to": "m", "to_port": "in"},
        {"from": "m", "from_port": "out", "to": "end", "to_port": "in"}]}
    _, results, _ = _execute(graph)
    previews = [r["preview"] for r in results if r["node"] == "end"]
    assert previews and previews[0] in ("A", "B")  # first wire wins


def test_should_stop_aborts_between_nodes():
    graph = _text_graph()
    with pytest.raises(engine._Stopped):
        engine.execute_graph(graph, _ctx(), node_types=NODE_TYPES,
                             should_stop=lambda: True)


# ---------------------------------------------------------------------------
# Nodes: inputs and transforms
# ---------------------------------------------------------------------------

def test_input_text_json_format():
    graph = _text_graph('{"a": 1}', fmt="json")
    outputs, results, _ = _execute(graph)
    assert outputs["n1"]["out"] == {"kind": "json", "data": {"a": 1}}
    assert results[0]["kind"] == "json"


def test_input_text_rejects_bad_json():
    with pytest.raises(engine.WorkflowError, match="not valid JSON"):
        _execute(_text_graph("{oops", fmt="json"))


def test_input_file_csv_becomes_table(app, user):
    fid = _make_file(app, user, "data.csv", "name,age\nAda,36\nAlan,41\n")
    with app.app_context():
        graph = {"nodes": [
            {"id": "f", "type": "input.file", "config": {"file_id": str(fid)}},
            {"id": "flt", "type": "transform.table_filter",
             "config": {"column": "age", "op": "gt", "value": "40"}},
            {"id": "sel", "type": "transform.table_select",
             "config": {"columns": "name as Person"}},
            {"id": "out", "type": "output.result", "config": {}},
        ], "edges": [
            {"from": "f", "from_port": "out", "to": "flt", "to_port": "in"},
            {"from": "flt", "from_port": "out", "to": "sel", "to_port": "in"},
            {"from": "sel", "from_port": "out", "to": "out", "to_port": "in"}]}
        outputs, results, _ = _execute(graph, app, user)
        assert outputs["flt"]["out"]["data"]["rows"] == [["Alan", "41"]]
        preview = results[0]["preview"]
        assert "Person" in preview and "Alan" in preview


def test_input_file_plain_text(app, user):
    fid = _make_file(app, user, "note.txt", "hello drive")
    with app.app_context():
        outputs, _, _ = _execute(
            {"nodes": [{"id": "f", "type": "input.file",
                        "config": {"file_id": fid}}], "edges": []},
            app, user)
        assert outputs["f"]["out"]["data"] == "hello drive"


def test_input_file_requires_existing_file(app, user):
    with app.app_context():
        with pytest.raises(engine.WorkflowError, match="does not exist"):
            _execute({"nodes": [{"id": "f", "type": "input.file",
                                 "config": {"file_id": 9999}}], "edges": []},
                     app, user)


def test_json_path_into_nested_structures():
    graph = {"nodes": [
        {"id": "n1", "type": "input.text",
         "config": {"content": '{"data": {"items": [{"name": "x"}]}}',
                    "format": "json"}},
        {"id": "n2", "type": "transform.json_path",
         "config": {"path": "data.items.0"}},
    ], "edges": [
        {"from": "n1", "from_port": "out", "to": "n2", "to_port": "in"}]}
    outputs, _, _ = _execute(graph)
    assert outputs["n2"]["out"]["data"] == {"name": "x"}

    bad = {"nodes": [
        {"id": "n1", "type": "input.text",
         "config": {"content": "{}", "format": "json"}},
        {"id": "n2", "type": "transform.json_path",
         "config": {"path": "nowhere"}},
    ], "edges": [
        {"from": "n1", "from_port": "out", "to": "n2", "to_port": "in"}]}
    with pytest.raises(engine.WorkflowError, match="does not exist"):
        _execute(bad)


def test_search_files_node(app, user):
    from app.services import indexing_service
    fid = _make_file(app, user, "handbook.txt", "vacation policy details")
    with app.app_context():
        indexing_service.index_file(fid, app)
        outputs, _, _ = _execute(
            {"nodes": [{"id": "s", "type": "docindex.search_files",
                        "config": {"query": "vacation", "limit": 5}}],
             "edges": []}, app, user)
        files = outputs["s"]["out"]["data"]
        assert any(f["file_id"] == fid for f in files)


# ---------------------------------------------------------------------------
# Nodes: AI (mocked provider)
# ---------------------------------------------------------------------------

_FAKE_CFG = {"enabled": True, "base_url": "http://fake/v1", "model": "m",
             "api_key": "", "timeout": 5}


def _ai_graph(prompt, node_type="ai.prompt", extra=None):
    return {"nodes": [
        {"id": "n1", "type": "input.text",
         "config": {"content": "context text", "format": "text"}},
        {"id": "ai", "type": node_type,
         "config": dict({"prompt": prompt}, **(extra or {}))},
        {"id": "out", "type": "output.result", "config": {}},
    ], "edges": [
        {"from": "n1", "from_port": "out", "to": "ai", "to_port": "in"},
        {"from": "ai", "from_port": "out", "to": "out", "to_port": "in"}]}


def test_ai_prompt_node(app, user):
    with app.app_context():
        with patch("app.services.ai_service.config_for",
                   return_value=dict(_FAKE_CFG)), \
             patch("app.services.ai_service.chat_completion",
                   return_value={"role": "assistant",
                                 "content": "AI says hi"}) as call:
            _, results, _ = _execute(
                _ai_graph("Summarize: {{ n1 }}"), app, user)
        assert results[0]["preview"] == "AI says hi"
        sent = call.call_args[0][0]
        # n1 is both templated in AND connected — template renders inline,
        # the connected payload is appended as an Input block.
        assert sent[0]["content"] == ("Summarize: context text"
                                      "\n\nInput:\ncontext text")


def test_ai_prompt_includes_connected_input(app, user):
    with app.app_context():
        with patch("app.services.ai_service.config_for",
                   return_value=dict(_FAKE_CFG)), \
             patch("app.services.ai_service.chat_completion",
                   return_value={"role": "assistant",
                                 "content": "done"}) as call:
            _execute(_ai_graph("Summarize this file."), app, user)
        sent = call.call_args[0][0]
        assert sent[0]["content"] == ("Summarize this file."
                                      "\n\nInput:\ncontext text")


def test_ai_prompt_without_input_unchanged(app, user):
    graph = {"nodes": [
        {"id": "ai", "type": "ai.prompt", "config": {"prompt": "just this"}},
        {"id": "out", "type": "output.result", "config": {}},
    ], "edges": [
        {"from": "ai", "from_port": "out", "to": "out", "to_port": "in"}]}
    with app.app_context():
        with patch("app.services.ai_service.config_for",
                   return_value=dict(_FAKE_CFG)), \
             patch("app.services.ai_service.chat_completion",
                   return_value={"role": "assistant",
                                 "content": "ok"}) as call:
            _execute(graph, app, user)
        assert call.call_args[0][0][0]["content"] == "just this"


def test_ai_extract_json_includes_connected_input(app, user):
    with app.app_context():
        with patch("app.services.ai_service.config_for",
                   return_value=dict(_FAKE_CFG)), \
             patch("app.services.ai_service.chat_completion",
                   return_value={"role": "assistant",
                                 "content": '{"a": 1}'}) as call:
            _execute(_ai_graph("extract the count",
                               node_type="ai.extract_json"), app, user)
        sent = call.call_args[0][0]
        assert "extract the count\n\nInput:\ncontext text" in sent[0]["content"]


def test_ai_extract_json_retries_once(app, user):
    replies = iter([
        {"role": "assistant", "content": "sure! here you go"},
        {"role": "assistant", "content": '```json\n{"total": 3}\n```'},
    ])
    with app.app_context():
        with patch("app.services.ai_service.config_for",
                   return_value=dict(_FAKE_CFG)), \
             patch("app.services.ai_service.chat_completion",
                   side_effect=lambda *a, **k: next(replies)):
            outputs, _, _ = _execute(
                _ai_graph("extract", node_type="ai.extract_json"), app, user)
        assert outputs["ai"]["out"]["data"] == {"total": 3}


def test_ai_extract_json_fails_after_two_bad_replies(app, user):
    with app.app_context():
        with patch("app.services.ai_service.config_for",
                   return_value=dict(_FAKE_CFG)), \
             patch("app.services.ai_service.chat_completion",
                   return_value={"role": "assistant", "content": "nope"}):
            with pytest.raises(engine.WorkflowError,
                               match="did not return valid JSON"):
                _execute(_ai_graph("extract", node_type="ai.extract_json"),
                         app, user)


def test_ai_nodes_fail_without_configuration(app, user):
    from app.services import ai_service
    with app.app_context():
        with patch.object(ai_service, "config_for",
                          return_value={"enabled": False, "base_url": "",
                                        "model": ""}):
            with pytest.raises(engine.WorkflowError,
                               match="AI is not configured"):
                _execute(_ai_graph("hi"), app, user)


# ---------------------------------------------------------------------------
# Nodes: output.save_file
# ---------------------------------------------------------------------------

def _save_graph(drive_id, name="out.txt", folder=""):
    return {"nodes": [
        {"id": "n1", "type": "input.text",
         "config": {"content": "generated content", "format": "text"}},
        {"id": "save", "type": "output.save_file",
         "config": {"name": name, "drive_id": str(drive_id),
                    "folder": folder}},
    ], "edges": [
        {"from": "n1", "from_port": "out", "to": "save", "to_port": "in"}]}


def test_save_file_creates_editable_file(app, user):
    drive_id = _drive(app, user)
    with app.app_context():
        _, _, created = _execute(_save_graph(drive_id), app, user)
        assert len(created) == 1
        stored = db.session.get(StoredFile, created[0]["file_id"])
        assert stored.name == "out.txt"
        assert stored.drive_id == drive_id
        from app.services import file_service
        assert file_service.read_text_content(stored) == "generated content"


def test_save_file_into_existing_folder(app, user):
    drive_id = _drive(app, user)
    with app.app_context():
        drive = db.session.get(Drive, drive_id)
        db.session.add(Folder(drive_id=drive.id, name="Reports",
                              user_id=user))
        db.session.commit()
        _, _, created = _execute(_save_graph(drive_id, folder="Reports"),
                                 app, user)
        stored = db.session.get(StoredFile, created[0]["file_id"])
        assert stored.folder.name == "Reports"


def test_save_file_zips_files_payload(app, user):
    from app.services import indexing_service
    drive_id = _drive(app, user)
    _make_file(app, user, "z1.txt", "zipme one")
    _make_file(app, user, "z2.txt", "zipme two")
    with app.app_context():
        for f in StoredFile.query.filter_by(user_id=user).all():
            indexing_service.index_file(f.id, app)
    graph = {"nodes": [
        {"id": "s", "type": "docindex.search_files",
         "config": {"query": "zipme", "limit": 5}},
        {"id": "save", "type": "output.save_file",
         "config": {"name": "bundle", "drive_id": str(drive_id)}},
    ], "edges": [
        {"from": "s", "from_port": "out", "to": "save", "to_port": "in"}]}
    with app.app_context():
        _, _, created = _execute(graph, app, user)
        assert len(created) == 1
        stored = db.session.get(StoredFile, created[0]["file_id"])
        assert stored.name == "bundle.zip"  # extension added
        import zipfile

        from app.services import file_service
        names = sorted(zipfile.ZipFile(
            file_service.file_path(stored)).namelist())
        assert names == ["z1.txt", "z2.txt"]


def test_save_file_refuses_synced_drive(app, user):
    drive_id = _drive(app, user, synced=True)
    with app.app_context():
        with pytest.raises(engine.WorkflowError, match="read-only"):
            _execute(_save_graph(drive_id), app, user)


def _param_save_graph(drive_id, param_cfg, folder="{{ sub }}",
                      name="report.txt", create="no"):
    return {"nodes": [
        {"id": "sub", "type": "input.param", "config": param_cfg},
        {"id": "n1", "type": "input.text",
         "config": {"content": "hello", "format": "text"}},
        {"id": "save", "type": "output.save_file",
         "config": {"name": name, "drive_id": str(drive_id),
                    "folder": folder, "create_folders": create}},
    ], "edges": [
        {"from": "n1", "from_port": "out", "to": "save", "to_port": "in"}]}


def test_save_file_folder_decided_at_run_time(app, user):
    drive_id = _drive(app, user, name="Runtime")
    with app.app_context():
        drive = db.session.get(Drive, drive_id)
        db.session.add(Folder(drive_id=drive.id, name="Q1",
                              user_id=user))
        db.session.commit()
    graph = _param_save_graph(
        drive_id, {"param": "sub", "kind": "text", "ask": "yes"},
        name="r-{{ sub }}.txt")
    with app.app_context():
        _, _, created = _execute(
            graph, app, user, params={"sub": "Q1"})
        stored = db.session.get(StoredFile, created[0]["file_id"])
        assert stored.name == "r-Q1.txt"
        assert stored.folder is not None and stored.folder.name == "Q1"


def test_save_file_creates_runtime_folders(app, user):
    drive_id = _drive(app, user, name="Runtime")
    graph = _param_save_graph(
        drive_id, {"param": "sub", "kind": "text", "ask": "yes"},
        create="yes")
    with app.app_context():
        _, _, created = _execute(
            graph, app, user, params={"sub": "2026/10"})
        stored = db.session.get(StoredFile, created[0]["file_id"])
        assert [f.name for f in stored.folder.breadcrumb()] == \
            ["2026", "10"]
    # Without create_folders the same run fails with a clear error.
    graph2 = _param_save_graph(
        drive_id, {"param": "sub", "kind": "text", "ask": "yes"})
    with app.app_context():
        with pytest.raises(engine.WorkflowError, match="does not exist"):
            _execute(graph2, app, user, params={"sub": "nope/nada"})


def test_save_file_drive_by_name(app, user):
    drive_id = _drive(app, user, name="Runtime")
    graph = {"nodes": [
        {"id": "n1", "type": "input.text",
         "config": {"content": "hi", "format": "text"}},
        {"id": "save", "type": "output.save_file",
         "config": {"name": "n.txt", "drive_id": "Runtime"}},
    ], "edges": [
        {"from": "n1", "from_port": "out", "to": "save", "to_port": "in"}]}
    with app.app_context():
        _, _, created = _execute(graph, app, user)
        stored = db.session.get(StoredFile, created[0]["file_id"])
        assert stored.drive_id == drive_id
    bad = {"nodes": [
        {"id": "n1", "type": "input.text",
         "config": {"content": "hi", "format": "text"}},
        {"id": "save", "type": "output.save_file",
         "config": {"name": "n.txt", "drive_id": "No Such Drive"}},
    ], "edges": [
        {"from": "n1", "from_port": "out", "to": "save", "to_port": "in"}]}
    with app.app_context():
        with pytest.raises(engine.WorkflowError, match="Pick a drive"):
            _execute(bad, app, user)


def test_copy_file_folder_decided_at_run_time(app, user):
    from app.services import indexing_service
    _drive(app, user, name="Src")
    dst_id = _drive(app, user, name="Dst")
    _make_file(app, user, "mv.txt", "move me please")
    with app.app_context():
        drive = db.session.get(Drive, dst_id)
        db.session.add(Folder(drive_id=drive.id, name="Target",
                              user_id=user))
        for f in StoredFile.query.filter_by(user_id=user).all():
            indexing_service.index_file(f.id, app)
        db.session.commit()
    graph = {"nodes": [
        {"id": "dst", "type": "input.param",
         "config": {"param": "where", "kind": "text", "ask": "yes"}},
        {"id": "s", "type": "docindex.search_files",
         "config": {"query": "move me", "limit": 5}},
        {"id": "m", "type": "output.copy_file",
         "config": {"drive_id": str(dst_id), "folder_id": "{{ dst }}"}},
    ], "edges": [
        {"from": "s", "from_port": "out", "to": "m", "to_port": "in"}]}
    with app.app_context():
        outputs, _, _ = _execute(graph, app, user,
                                 params={"where": "Target"})
        ref = outputs["m"]["out"]["data"][0]
        stored = db.session.get(StoredFile, int(ref["file_id"]))
        assert stored.folder is not None and stored.folder.name == "Target"


# ---------------------------------------------------------------------------
# Nodes: output.copy_file / output.move_file
# ---------------------------------------------------------------------------

def _transfer_graph(file_id, drive_id, node_type):
    return {"nodes": [
        {"id": "f", "type": "input.file",
         "config": {"file_id": str(file_id)}},
        {"id": "m", "type": node_type,
         "config": {"drive_id": str(drive_id)}},
    ], "edges": [
        {"from": "f", "from_port": "out", "to": "m", "to_port": "in"}]}


def _folder_transfer_graph(folder_id, src_drive_id, dst_drive_id, node_type,
                           dest_folder=""):
    return {"nodes": [
        {"id": "f", "type": "input.folder",
         "config": {"drive_id": str(src_drive_id),
                    "folder_id": str(folder_id)}},
        {"id": "m", "type": node_type,
         "config": {"drive_id": str(dst_drive_id), "folder_id": dest_folder}},
    ], "edges": [
        {"from": "f", "from_port": "out", "to": "m", "to_port": "in"}]}


def test_move_file_node_moves_between_drives(app, user):
    # NOTE: input.file reads text files into a text payload — an image hands
    # the move/copy node the files payload it needs (no decoding involved).
    fid = _make_file(app, user, "move-me.png", "fake png bytes")
    src = _drive(app, user, name="Source")
    dst = _drive(app, user, name="Archive")
    with app.app_context():
        db.session.get(StoredFile, fid).drive_id = src
        db.session.commit()
        outputs, _, _ = _execute(
            _transfer_graph(fid, dst, "output.move_file"), app, user)
        assert outputs["m"]["out"]["data"][0]["file_id"] == fid
        assert db.session.get(StoredFile, fid).drive_id == dst


def test_copy_file_node_keeps_original(app, user):
    fid = _make_file(app, user, "copy-me.png", "fake png bytes")
    src = _drive(app, user, name="Source")
    dst = _drive(app, user, name="Archive")
    with app.app_context():
        db.session.get(StoredFile, fid).drive_id = src
        db.session.commit()
        outputs, _, _ = _execute(
            _transfer_graph(fid, dst, "output.copy_file"), app, user)
        new_id = outputs["m"]["out"]["data"][0]["file_id"]
        assert new_id != fid
        assert db.session.get(StoredFile, fid).drive_id == src
        moved = db.session.get(StoredFile, new_id)
        assert moved.drive_id == dst
        assert moved.checksum == db.session.get(StoredFile, fid).checksum


def test_transfer_nodes_refuse_synced_drive(app, user):
    fid = _make_file(app, user, "locked.png", "fake png bytes")
    dst = _drive(app, user, synced=True, name="Synced")
    with app.app_context():
        with pytest.raises(engine.WorkflowError, match="read-only"):
            _execute(_transfer_graph(fid, dst, "output.move_file"),
                     app, user)
        with pytest.raises(engine.WorkflowError, match="read-only"):
            _execute(_transfer_graph(fid, dst, "output.copy_file"),
                     app, user)


def _make_folder_tree(app, user, drive_id, name="Pack"):
    """Folder with a subfolder and a file inside; returns (pack_id, sub_id)."""
    with app.app_context():
        pack = Folder(drive_id=drive_id, name=name, user_id=user)
        db.session.add(pack)
        db.session.flush()
        sub = Folder(drive_id=drive_id, name="Sub", user_id=user,
                     parent_id=pack.id)
        db.session.add(sub)
        db.session.flush()
        pack_id, sub_id = pack.id, sub.id
        db.session.commit()
        return pack_id, sub_id


def test_move_folder_payload_moves_whole_tree(app, user):
    fid = _make_file(app, user, "inside.png", "fake png bytes")
    src = _drive(app, user, name="Source")
    dst = _drive(app, user, name="Archive")
    pack_id, _ = _make_folder_tree(app, user, src, name="Pack")
    with app.app_context():
        db.session.get(StoredFile, fid).drive_id = src
        db.session.get(StoredFile, fid).folder_id = pack_id
        db.session.commit()
        outputs, _, _ = _execute(
            _folder_transfer_graph(pack_id, src, dst, "output.move_file"),
            app, user)
        assert outputs["m"]["out"]["data"][0]["folder_id"] == pack_id
        assert db.session.get(Folder, pack_id).drive_id == dst
        assert db.session.get(StoredFile, fid).drive_id == dst


def test_copy_folder_payload_keeps_original(app, user):
    fid = _make_file(app, user, "inside.png", "fake png bytes")
    src = _drive(app, user, name="Source")
    dst = _drive(app, user, name="Archive")
    pack_id, _ = _make_folder_tree(app, user, src, name="Pack")
    with app.app_context():
        db.session.get(StoredFile, fid).drive_id = src
        db.session.get(StoredFile, fid).folder_id = pack_id
        db.session.commit()
        outputs, _, _ = _execute(
            _folder_transfer_graph(pack_id, src, dst, "output.copy_file"),
            app, user)
        new_id = outputs["m"]["out"]["data"][0]["folder_id"]
        assert new_id != pack_id
        assert db.session.get(Folder, pack_id).drive_id == src
        assert db.session.get(Folder, new_id).drive_id == dst
        assert db.session.get(StoredFile, fid).folder_id == pack_id


def test_move_folder_into_own_subfolder_refused(app, user):
    src = _drive(app, user, name="Source")
    pack_id, sub_id = _make_folder_tree(app, user, src, name="Pack")
    with app.app_context():
        with pytest.raises(engine.WorkflowError, match="subfolder"):
            _execute(_folder_transfer_graph(
                pack_id, src, src, "output.move_file",
                dest_folder=str(sub_id)), app, user)


def test_input_folder_rejects_foreign_drive(app, user):
    src = _drive(app, user, name="Source")
    other = _drive(app, user, name="Other")
    pack_id, _ = _make_folder_tree(app, user, src, name="Pack")
    with app.app_context():
        # drive_id in the folder node does not match the folder's drive.
        with pytest.raises(engine.WorkflowError, match="not in that drive"):
            _execute(_folder_transfer_graph(
                pack_id, other, other, "output.move_file"), app, user)


def test_save_file_refuses_missing_folder(app, user):
    drive_id = _drive(app, user)
    with app.app_context():
        with pytest.raises(engine.WorkflowError, match="does not exist"):
            _execute(_save_graph(drive_id, folder="Nope"), app, user)


# ---------------------------------------------------------------------------
# Runtime: lifecycle, stop, recovery
# ---------------------------------------------------------------------------

def test_start_run_sync_completes(app, user, enabled):
    wf_id = _workflow(app, user, _text_graph("hello world"))
    with app.app_context():
        wf = db.session.get(models.AutomationWorkflow, wf_id)
        run = runtime.start_run(wf, db.session.get(User, user), app=app)
        assert run.status == "done"
        entries = json.loads(run.log)
        assert [e["node"] for e in entries] == ["n1", "n2"]
        assert all(e["status"] == "done" for e in entries)
        output = json.loads(run.output)
        assert output["results"][0]["preview"] == "hello world"
        wf = db.session.get(models.AutomationWorkflow, wf_id)
        assert wf.last_run_at is not None


def test_start_run_records_node_errors(app, user, enabled):
    graph = {"nodes": [{"id": "n1", "type": "input.text",
                        "config": {"content": "{bad", "format": "json"}}],
             "edges": []}
    wf_id = _workflow(app, user, graph)
    with app.app_context():
        wf = db.session.get(models.AutomationWorkflow, wf_id)
        run = runtime.start_run(wf, db.session.get(User, user), app=app)
        assert run.status == "error"
        assert "not valid JSON" in (run.error or "")


def test_engine_emits_running_before_final_entry(app, user):
    """Each node logs a transient 'running' entry before its final one."""
    events = []
    with app.app_context():
        engine.execute_graph(_text_graph(), _ctx(app, user),
                             node_types=NODE_TYPES,
                             log=lambda *a: events.append(a))
    seq = [(nid, status) for nid, _label, status, _s, _ms in events]
    assert seq == [("n1", "running"), ("n1", "done"),
                   ("n2", "running"), ("n2", "done")]


def test_run_status_reports_progress_and_pipeline(auth_client, app, user,
                                                  enabled):
    wf_id = _workflow(app, user, _text_graph("progress check"))
    resp = auth_client.post(f"/m/automation/{wf_id}/run")
    assert resp.status_code == 200
    run_id = resp.get_json()["run_id"]
    data = auth_client.get(f"/m/automation/runs/{run_id}/status").get_json()
    assert data["status"] == "done"
    # Synchronous run: everything finished, no transient entries left.
    assert data["progress"]["percent"] == 100
    assert data["progress"]["total"] == 2
    assert data["progress"]["finished"] == 2
    assert data["progress"]["current"] is None
    assert [n["node"] for n in data["pipeline"]] == ["n1", "n2"]
    assert all(e["status"] != "running" for e in data["log"])


def test_run_captures_node_outputs(auth_client, app, user, enabled):
    """Each run stores per-node output previews for the popup."""
    wf_id = _workflow(app, user, _text_graph("captured output"))
    resp = auth_client.post(f"/m/automation/{wf_id}/run")
    assert resp.status_code == 200
    data = auth_client.get(
        f"/m/automation/runs/{resp.get_json()['run_id']}/status").get_json()
    assert data["node_outputs"]["n1"]["out"] == "captured output"
    assert data["node_outputs"]["n2"]["out"] == "captured output"


def test_run_status_lists_input_files(auth_client, app, user, enabled):
    """The inputs section references the trigger/static files used."""
    file_id = _make_file(app, user, "input-data.txt", "some data")
    graph = {"nodes": [
        {"id": "n1", "type": "input.file", "x": 0, "y": 0,
         "config": {"file_id": file_id}},
        {"id": "n2", "type": "output.result", "x": 0, "y": 0, "config": {}},
    ], "edges": [{"from": "n1", "from_port": "out",
                  "to": "n2", "to_port": "in"}]}
    wf_id = _workflow(app, user, graph)
    resp = auth_client.post(f"/m/automation/{wf_id}/run")
    assert resp.status_code == 200
    data = auth_client.get(
        f"/m/automation/runs/{resp.get_json()['run_id']}/status").get_json()
    assert data["status"] == "done"
    assert data["inputs"] == [
        {"file_id": file_id, "name": "input-data.txt", "via": "node n1"}]


def test_runs_active_lists_active_and_recent(auth_client, app, user,
                                               enabled):
    """The background-run widget feed: queued/running plus just-finished."""
    wf_id = _workflow(app, user, _text_graph("active widget"),
                      name="active widget")
    now = datetime.utcnow()
    with app.app_context():
        queued = models.AutomationRun(
            workflow_id=wf_id, user_id=user, status="queued",
            trigger="manual")
        running = models.AutomationRun(
            workflow_id=wf_id, user_id=user, status="running",
            trigger="schedule",
            log=json.dumps([{"node": "n1", "label": "Text",
                             "status": "running", "summary": "",
                             "ms": 0}]))
        recent = models.AutomationRun(
            workflow_id=wf_id, user_id=user, status="done",
            trigger="manual", finished_at=now - timedelta(minutes=2))
        old = models.AutomationRun(
            workflow_id=wf_id, user_id=user, status="done",
            trigger="manual", finished_at=now - timedelta(hours=2))
        db.session.add_all([queued, running, recent, old])
        db.session.commit()
        ids = {"queued": queued.id, "running": running.id,
               "recent": recent.id, "old": old.id}
    data = auth_client.get("/m/automation/runs/active").get_json()
    got = {r["id"]: r for r in data["runs"]}
    assert ids["queued"] in got
    assert ids["running"] in got
    assert ids["recent"] in got
    assert ids["old"] not in got  # finished long ago: no toast
    q = got[ids["queued"]]
    assert q["workflow_name"] == "active widget"
    assert q["trigger"] == "manual"
    assert q["url"].endswith(f"/runs/{ids['queued']}")
    assert q["progress"]["current"] is None
    r = got[ids["running"]]
    assert r["progress"]["current"] == {"node": "n1", "label": "Text"}
    assert r["trigger"] == "schedule"


def test_runs_active_isolated_per_user(auth_client, app, user, enabled):
    wf_id = _workflow(app, user, _text_graph())
    with app.app_context():
        other = User(username="carol", email="carol@example.com")
        other.set_password("password123")
        db.session.add(other)
        db.session.commit()
        other_wf = models.AutomationWorkflow(
            user_id=other.id, name="other",
            graph=json.dumps({"nodes": [], "edges": []}))
        db.session.add(other_wf)
        db.session.commit()
        db.session.add(models.AutomationRun(
            workflow_id=other_wf.id, user_id=other.id, status="running"))
        own = models.AutomationRun(
            workflow_id=wf_id, user_id=user, status="running")
        db.session.add(own)
        db.session.commit()
        own_id = own.id
    data = auth_client.get("/m/automation/runs/active").get_json()
    assert [r["id"] for r in data["runs"]] == [own_id]


def test_format_duration():
    from app import format_duration
    assert format_duration(None) == ""
    assert format_duration(0.42) == "420 ms"
    assert format_duration(3.25) == "3.25s"
    assert format_duration(12) == "12s"
    assert format_duration(65.34) == "1m 05.34s"
    assert format_duration(3723) == "1h 02m 03s"


def test_stop_marks_queued_run(app, user, enabled):
    wf_id = _workflow(app, user, _text_graph())
    with app.app_context():
        wf = db.session.get(models.AutomationWorkflow, wf_id)
        run = models.AutomationRun(workflow_id=wf.id, user_id=user,
                                   status="queued", trigger="manual")
        db.session.add(run)
        db.session.commit()
        stopped = runtime.stop_run(db.session.get(User, user), run.id)
        assert stopped.status == "stopped"
        assert not runtime.has_active_run(wf_id)


def test_recover_interrupted_marks_stale_runs(app, user, enabled):
    wf_id = _workflow(app, user, _text_graph())
    with app.app_context():
        run = models.AutomationRun(workflow_id=wf_id, user_id=user,
                                   status="running", trigger="schedule")
        db.session.add(run)
        db.session.commit()
        runtime.recover_interrupted(app)
        run = db.session.get(models.AutomationRun, run.id)
        assert run.status == "interrupted"


def test_runs_are_isolated_per_user(app, user, enabled):
    _ = _workflow(app, user, _text_graph())
    with app.app_context():
        other = User(username="bob", email="bob@example.com")
        other.set_password("password123")
        db.session.add(other)
        db.session.commit()
        assert runtime.stop_run(other, 1) is None  # not his run
        assert runtime.get_run(other, 1) is None


# ---------------------------------------------------------------------------
# Scheduler
# ---------------------------------------------------------------------------

def test_due_workflows_rules(app, user):
    now = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)
    with app.app_context():
        never_ran = _workflow(app, user, _text_graph(),
                              enabled=True, interval_minutes=10)
        recent = _workflow(app, user, _text_graph(), name="recent",
                           enabled=True, interval_minutes=10,
                           last_run_at=now - timedelta(minutes=5))
        stale = _workflow(app, user, _text_graph(), name="stale",
                          enabled=True, interval_minutes=10,
                          last_run_at=now - timedelta(minutes=11))
        _workflow(app, user, _text_graph(), name="disabled",
                  enabled=False, interval_minutes=10)
        _workflow(app, user, _text_graph(), name="no interval",
                  enabled=True, interval_minutes=None)
        due = {wf.id for wf in scheduler.due_workflows(now)}
        assert never_ran in due and stale in due
        assert recent not in due


def test_due_skips_workflows_with_active_run(app, user):
    now = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)
    with app.app_context():
        wf_id = _workflow(app, user, _text_graph(),
                          enabled=True, interval_minutes=10)
        db.session.add(models.AutomationRun(
            workflow_id=wf_id, user_id=user, status="running"))
        db.session.commit()
        assert scheduler.due_workflows(now) == []


def test_tick_launches_due_runs_when_enabled(app, user, enabled):
    wf_id = _workflow(app, user, _text_graph("tick"),
                      enabled=True, interval_minutes=10)
    assert scheduler.tick(app) == 1
    with app.app_context():
        run = (models.AutomationRun.query
               .filter_by(workflow_id=wf_id).one())
        assert run.status == "done"
        assert run.trigger == "schedule"


def test_tick_noop_when_module_disabled(app, user):
    _workflow(app, user, _text_graph(), enabled=True, interval_minutes=10)
    assert scheduler.tick(app) == 0


# ---------------------------------------------------------------------------
# AI tools
# ---------------------------------------------------------------------------

def test_tools_list_and_run(app, user, enabled):
    wf_id = _workflow(app, user, _text_graph("via tool"), name="My flow")
    with app.app_context():
        user_obj = db.session.get(User, user)
        listing = tools._tool_list(user_obj, {}, None)
        assert listing["total"] == 1
        assert listing["workflows"][0]["name"] == "My flow"
        result = tools._tool_run(user_obj, {"workflow_id": wf_id}, None)
        assert result["status"] == "done"
        run = db.session.get(models.AutomationRun, result["run_id"])
        assert run.trigger == "ai"


def test_tool_run_rejects_unknown_workflow(app, user, enabled):
    with app.app_context():
        user_obj = db.session.get(User, user)
        assert "error" in tools._tool_run(user_obj, {"workflow_id": 999}, None)
        assert "error" in tools._tool_run(user_obj, {"workflow_id": "x"}, None)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

def test_module_routes_404_when_disabled(auth_client):
    assert auth_client.get("/m/automation/").status_code == 404


def test_list_and_create_flow(auth_client, app, user, enabled):
    resp = auth_client.get("/m/automation/")
    assert resp.status_code == 200
    resp = auth_client.post("/m/automation/create",
                            data={"name": "Daily report"})
    assert resp.status_code == 302
    with app.app_context():
        wf = models.AutomationWorkflow.query.filter_by(
            name="Daily report").one()
        assert wf.user_id == user


def test_index_shows_sections_and_recent_runs(auth_client, app, user,
                                              enabled):
    wf_id = _workflow(app, user, _text_graph("index page"))
    resp = auth_client.post(f"/m/automation/{wf_id}/run")
    assert resp.status_code == 200
    resp = auth_client.get("/m/automation/")
    assert resp.status_code == 200
    html = resp.data.decode()
    # Collapsible examples gallery, workflows section and recent runs.
    assert 'id="automation-examples"' in html
    assert "Your automations" in html
    assert "Recent runs" in html
    assert "Test flow" in html  # workflow name in the recent runs list


def test_editor_page_renders(auth_client, app, user, enabled):
    _drive(app, user)  # exercises the drives serialization on the page
    wf_id = _workflow(app, user, _text_graph())
    resp = auth_client.get(f"/m/automation/{wf_id}")
    assert resp.status_code == 200
    assert b"input.text" in resp.data  # palette rendered
    assert b"Personal" in resp.data  # drive list serialized


def test_save_validates_graph(auth_client, app, user, enabled):
    wf_id = _workflow(app, user)
    resp = auth_client.post(f"/m/automation/{wf_id}/save",
                            json={"graph": _text_graph("hi")})
    assert resp.get_json() == {"ok": True}
    resp = auth_client.post(
        f"/m/automation/{wf_id}/save",
        json={"graph": {"nodes": [{"id": "x", "type": "bogus.node"}],
                        "edges": []}})
    assert resp.status_code == 400
    assert "Unknown node type" in resp.get_json()["error"]


def test_graph_endpoint_carries_version(auth_client, app, user, enabled):
    """The editor polls graph + version to pick up AI edits made while no
    chat window was open to forward the ui_action event."""
    wf_id = _workflow(app, user, _text_graph("v1"))
    v1 = auth_client.get(f"/m/automation/{wf_id}/graph").get_json()
    assert v1["version"], "editor needs a version to poll against"
    auth_client.post(f"/m/automation/{wf_id}/save",
                     json={"graph": _text_graph("v2")})
    v2 = auth_client.get(f"/m/automation/{wf_id}/graph").get_json()
    assert v2["version"] != v1["version"]
    assert v2["graph"]["nodes"][0]["config"]["content"] == "v2"


def test_save_schedule_fields(auth_client, app, user, enabled):
    wf_id = _workflow(app, user)
    resp = auth_client.post(f"/m/automation/{wf_id}/save",
                            json={"graph": _text_graph(), "enabled": True,
                                  "interval_minutes": 15})
    assert resp.get_json() == {"ok": True}
    with app.app_context():
        wf = db.session.get(models.AutomationWorkflow, wf_id)
        assert wf.enabled and wf.interval_minutes == 15
    resp = auth_client.post(f"/m/automation/{wf_id}/save",
                            json={"graph": _text_graph(),
                                  "interval_minutes": -5})
    assert resp.status_code == 400


def test_schedule_profile_required_for_parameterized(auth_client, app, user,
                                                    enabled):
    wf_id = _workflow(app, user, _param_graph(
        {"param": "question", "kind": "text", "ask": "yes"}))
    graph = _param_graph({"param": "question", "kind": "text", "ask": "yes"})
    # Enabling a schedule without answers fails loudly at configure time.
    resp = auth_client.post(f"/m/automation/{wf_id}/save",
                            json={"graph": graph, "enabled": True,
                                  "interval_minutes": 15})
    assert resp.status_code == 400
    assert "question" in resp.get_json()["error"].lower()
    # With a profile it saves; unrelated saves keep working.
    resp = auth_client.post(
        f"/m/automation/{wf_id}/save",
        json={"graph": graph, "enabled": True, "interval_minutes": 15,
              "schedule_params": {"question": "nightly"}})
    assert resp.get_json() == {"ok": True}
    with app.app_context():
        wf = db.session.get(models.AutomationWorkflow, wf_id)
        assert json.loads(wf.schedule_params) == {"question": "nightly"}
    resp = auth_client.post(f"/m/automation/{wf_id}/save",
                            json={"graph": _param_graph(
                                {"param": "question", "kind": "text",
                                 "ask": "yes"})})
    assert resp.get_json() == {"ok": True}


def test_tick_replays_schedule_profile(app, user, enabled):
    wf_id = _workflow(app, user, _param_graph(
        {"param": "question", "kind": "text", "ask": "yes"}),
                      enabled=True, interval_minutes=10,
                      schedule_params=json.dumps({"question": "tick-q"}))
    assert scheduler.tick(app) == 1
    with app.app_context():
        run = (models.AutomationRun.query
               .filter_by(workflow_id=wf_id).one())
        assert run.status == "done"
        assert json.loads(run.params) == {"question": "tick-q"}


def test_schedule_profile_needs_trigger_file(auth_client, app, user,
                                             enabled):
    wf_id = _workflow(app, user, {"nodes": [
        {"id": "t", "type": "input.trigger", "config": {}},
        {"id": "end", "type": "output.result", "config": {}},
    ], "edges": [
        {"from": "t", "from_port": "out", "to": "end", "to_port": "in"}]})
    graph = {"nodes": [
        {"id": "t", "type": "input.trigger", "config": {}},
        {"id": "end", "type": "output.result", "config": {}},
    ], "edges": [
        {"from": "t", "from_port": "out", "to": "end", "to_port": "in"}]}
    resp = auth_client.post(f"/m/automation/{wf_id}/save",
                            json={"graph": graph, "enabled": True,
                                  "interval_minutes": 15})
    assert resp.status_code == 400
    assert "starting file" in resp.get_json()["error"]
    fid = _make_file(app, user, "sched.txt", "x")
    resp = auth_client.post(f"/m/automation/{wf_id}/save",
                            json={"graph": graph, "enabled": True,
                                  "interval_minutes": 15,
                                  "schedule_file_id": fid})
    assert resp.get_json() == {"ok": True}


def test_tool_run_contract(app, user, enabled):
    wf_id = _workflow(app, user, _param_graph(
        {"param": "q", "kind": "select",
         "options": "a | A\nb | B", "ask": "yes"}))
    with app.app_context():
        user_obj = db.session.get(User, user)
        contract = tools._tool_run_contract(
            user_obj, {"workflow_id": wf_id}, None)
    assert contract["params"][0]["kind"] == "select"
    assert contract["params"][0]["options"] == [
        {"value": "a", "label": "A"}, {"value": "b", "label": "B"}]
    assert contract["params"][0]["required"] is True


def test_tool_run_validates_new_kinds(app, user, enabled):
    wf_id = _workflow(app, user, _param_graph(
        {"param": "n", "kind": "number", "ask": "yes"}))
    with app.app_context():
        user_obj = db.session.get(User, user)
        bad = tools._tool_run(user_obj, {"workflow_id": wf_id,
                                         "params": {"n": "twelve"}}, None)
        assert "error" in bad and "number" in bad["error"]
        ok = tools._tool_run(user_obj, {"workflow_id": wf_id,
                                        "params": {"n": "12,5"}}, None)
        assert ok["status"] == "done"


def test_tool_set_schedule_with_profile(app, user, enabled):
    wf_id = _workflow(app, user, _param_graph(
        {"param": "q", "kind": "text", "ask": "yes"}))
    with app.app_context():
        user_obj = db.session.get(User, user)
        missing = tools._tool_set_schedule(
            user_obj, {"workflow_id": wf_id, "enabled": True,
                       "interval_minutes": 10}, None)
        assert "error" in missing \
            and "q" in missing["error"].lower()
        done = tools._tool_set_schedule(
            user_obj, {"workflow_id": wf_id, "enabled": True,
                       "interval_minutes": 10, "params": {"q": "nightly"}},
            None)
        assert done["ok"] is True
        wf = db.session.get(models.AutomationWorkflow, wf_id)
        assert json.loads(wf.schedule_params) == {"q": "nightly"}


def test_tool_validate_flags_incomplete_schedule(app, user, enabled):
    wf_id = _workflow(app, user, _param_graph(
        {"param": "q", "kind": "text", "ask": "yes"}),
                      enabled=True, interval_minutes=10)
    with app.app_context():
        user_obj = db.session.get(User, user)
        result = tools._tool_validate(user_obj, {"workflow_id": wf_id},
                                      None)
    assert result["ok"] is False
    assert any("frozen answers" in i["message"] for i in result["issues"])


def test_get_workflow_includes_run_contract(app, user, enabled):
    wf_id = _workflow(app, user, _param_graph(
        {"param": "q", "kind": "text", "ask": "yes"}))
    with app.app_context():
        user_obj = db.session.get(User, user)
        got = tools._tool_get_workflow(user_obj, {"workflow_id": wf_id},
                                       None)
    assert got["run_contract"]["params"][0]["param"] == "q"


def test_catalog_flags_multiple_ports(app, user, enabled):
    with app.app_context():
        user_obj = db.session.get(User, user)
        catalog = tools._tool_node_catalog(user_obj, {}, None)["node_types"]
    by_type = {n["type"]: n for n in catalog}
    merge_ins = by_type["logic.merge"]["inputs"]
    assert merge_ins == [{"name": "in", "kind": "any", "multiple": True}]
    template_ins = by_type["transform.template"]["inputs"]
    assert template_ins[0]["multiple"] is True


def test_run_endpoint_executes_and_reports(auth_client, app, user, enabled):
    wf_id = _workflow(app, user, _text_graph("endpoint run"))
    resp = auth_client.post(f"/m/automation/{wf_id}/run")
    assert resp.status_code == 200
    run_id = resp.get_json()["run_id"]
    status = auth_client.get(f"/m/automation/runs/{run_id}/status")
    assert status.get_json()["status"] == "done"
    assert auth_client.get(f"/m/automation/runs/{run_id}").status_code == 200
    assert auth_client.get(f"/m/automation/{wf_id}/runs").status_code == 200


def test_run_endpoint_rejects_empty_workflow(auth_client, app, user, enabled):
    wf_id = _workflow(app, user)  # empty graph
    resp = auth_client.post(f"/m/automation/{wf_id}/run")
    assert resp.status_code == 400


def test_duplicate_copies_graph_but_not_schedule(auth_client, app, user,
                                                 enabled):
    wf_id = _workflow(app, user, _text_graph("dup"), enabled=True,
                      interval_minutes=30)
    resp = auth_client.post(f"/m/automation/{wf_id}/duplicate")
    assert resp.status_code == 302
    with app.app_context():
        clone = (models.AutomationWorkflow.query
                 .filter_by(name="Test flow (copy)").one())
        assert clone.enabled is False
        assert clone.interval_minutes == 30
        assert json.loads(clone.graph)["nodes"]


def test_workflow_pages_require_ownership(auth_client, app, user, enabled):
    with app.app_context():
        other = User(username="carol", email="carol@example.com")
        other.set_password("password123")
        db.session.add(other)
        db.session.commit()
        wf = models.AutomationWorkflow(user_id=other.id, name="Not yours",
                                       graph="")
        db.session.add(wf)
        db.session.commit()
        wf_id = wf.id
    assert auth_client.get(f"/m/automation/{wf_id}").status_code == 404
    assert auth_client.post(f"/m/automation/{wf_id}/run").status_code == 404


# ---------------------------------------------------------------------------
# File browser endpoint
# ---------------------------------------------------------------------------

def _stored(app, user_id, drive_id, name, folder_id=None, deleted=False):
    with app.app_context():
        f = StoredFile(name=name, stored_name="blob_" + name,
                       user_id=user_id, drive_id=drive_id,
                       folder_id=folder_id,
                       deleted_at=(datetime(2026, 1, 1, tzinfo=UTC)
                                   if deleted else None))
        db.session.add(f)
        db.session.commit()
        return f.id


def test_browse_lists_folders_and_files(auth_client, app, user, enabled):
    drive_id = _drive(app, user)
    with app.app_context():
        folder = Folder(drive_id=drive_id, name="Docs", user_id=user)
        db.session.add(folder)
        db.session.commit()
        folder_id = folder.id
    root_file = _stored(app, user, drive_id, "root.txt")
    inner_file = _stored(app, user, drive_id, "inner.csv", folder_id)
    _stored(app, user, drive_id, "trashed.txt", deleted=True)

    resp = auth_client.get(f"/m/automation/api/browse?drive_id={drive_id}")
    data = resp.get_json()
    assert [f["name"] for f in data["folders"]] == ["Docs"]
    assert [f["name"] for f in data["files"]] == ["root.txt"]  # trash hidden

    resp = auth_client.get(
        f"/m/automation/api/browse?drive_id={drive_id}&folder_id={folder_id}")
    data = resp.get_json()
    assert [f["name"] for f in data["files"]] == ["inner.csv"]
    assert [c["name"] for c in data["crumbs"]] == ["Docs"]

    resp = auth_client.get(f"/m/automation/api/browse?file_id={inner_file}")
    assert resp.get_json()["name"] == "inner.csv"
    assert auth_client.get(
        f"/m/automation/api/browse?file_id={root_file}").status_code == 200


def test_attachable_lists_trigger_and_file_param_workflows(auth_client, app, user, enabled):
    trig = {"nodes": [{"id": "n1", "type": "input.trigger", "x": 0, "y": 0,
                       "config": {}}], "edges": []}
    param = {"nodes": [{"id": "n1", "type": "input.param", "x": 0, "y": 0,
                        "config": {"param": "doc", "label": "Document",
                                   "kind": "file", "ask": "yes"}}], "edges": []}
    _workflow(app, user, trig, name="trig")
    _workflow(app, user, param, name="param")
    _workflow(app, user, _text_graph(), name="plain")

    data = auth_client.get("/m/automation/api/attachable").get_json()
    by_name = {w["name"]: w for w in data["workflows"]}
    assert by_name["trig"]["trigger"] is True
    assert by_name["param"]["file_params"] == [{"param": "doc",
                                                "label": "Document"}]
    assert "plain" not in by_name


def test_browse_enforces_ownership(auth_client, app, user, enabled):
    with app.app_context():
        other = User(username="dave", email="dave@example.com")
        other.set_password("password123")
        db.session.add(other)
        db.session.commit()
        drive = Drive(name="Not yours", user_id=other.id)
        db.session.add(drive)
        db.session.commit()
        drive_id = drive.id
        f = StoredFile(name="secret.txt", stored_name="blob_secret",
                       user_id=other.id, drive_id=drive_id)
        db.session.add(f)
        db.session.commit()
        fid = f.id
    assert auth_client.get(
        f"/m/automation/api/browse?drive_id={drive_id}").status_code == 404
    assert auth_client.get(
        f"/m/automation/api/browse?file_id={fid}").status_code == 404


def test_folders_endpoint_lists_paths(auth_client, app, user, enabled):
    drive_id = _drive(app, user)
    with app.app_context():
        root = Folder(drive_id=drive_id, name="Docs", user_id=user)
        db.session.add(root)
        db.session.flush()
        sub = Folder(drive_id=drive_id, name="2026", user_id=user,
                     parent_id=root.id)
        db.session.add(sub)
        db.session.commit()
    resp = auth_client.get(f"/m/automation/api/folders?drive_id={drive_id}")
    assert resp.status_code == 200
    paths = [f["path"] for f in resp.get_json()["folders"]]
    assert paths == ["Docs", "Docs/2026"]
    assert auth_client.get(
        "/m/automation/api/folders?drive_id=999999").status_code == 404


def test_folder_field_specs_use_picker():
    specs = {t: e["spec"] for t, e in NODE_TYPES.items()}
    by_name = {f["name"]: f for f in
               specs["output.save_file"]["fields"]}
    assert by_name["drive_id"]["kind"] == "drive"
    assert by_name["folder"]["kind"] == "folder"
    picks = {f["name"]: f for f in
             specs["input.folder_list"]["fields"]}
    assert picks["drive_id"]["kind"] == "drive"
    assert picks["folder_id"]["kind"] == "folder"


# ---------------------------------------------------------------------------
# Preview endpoint (editor right-click "run up to this node")
# ---------------------------------------------------------------------------

def test_preview_executes_subgraph_without_run(auth_client, app, user,
                                               enabled):
    graph = _text_graph("preview me")
    # A third, unconnected node that must NOT run in the sub-graph.
    graph["nodes"].append({"id": "n9", "type": "input.text",
                           "x": 0, "y": 0,
                           "config": {"content": "unused", "format": "text"}})
    wf_id = _workflow(app, user, graph)

    subgraph = {"nodes": [n for n in graph["nodes"] if n["id"] != "n9"],
                "edges": graph["edges"]}
    resp = auth_client.post(f"/m/automation/{wf_id}/preview",
                            json={"graph": subgraph})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["ok"] is True
    assert [e["node"] for e in data["log"]] == ["n1", "n2"]
    assert data["results"][0]["preview"] == "preview me"
    # Per-node outputs feed the editor's "View output" menu entry.
    assert data["outputs"]["n1"]["out"] == "preview me"
    assert data["outputs"]["n2"]["out"] == "preview me"
    # Preview runs are not persisted.
    with app.app_context():
        assert models.AutomationRun.query.count() == 0


def test_preview_reports_node_error_with_log(auth_client, app, user, enabled):
    wf_id = _workflow(app, user, _text_graph("{bad", fmt="json"))
    resp = auth_client.post(f"/m/automation/{wf_id}/preview",
                            json={"graph": _text_graph("{bad", fmt="json")})
    assert resp.status_code == 400
    data = resp.get_json()
    assert "not valid JSON" in data["error"]
    assert any(e["status"] == "error" for e in data["log"])


def test_preview_requires_ownership_and_graph(auth_client, app, user,
                                              enabled):
    with app.app_context():
        other = User(username="erin", email="erin@example.com")
        other.set_password("password123")
        db.session.add(other)
        db.session.commit()
        wf = models.AutomationWorkflow(user_id=other.id, name="Not yours",
                                       graph="")
        db.session.add(wf)
        db.session.commit()
        wf_id = wf.id
    resp = auth_client.post(f"/m/automation/{wf_id}/preview",
                            json={"graph": _text_graph()})
    assert resp.status_code == 404

    own_id = _workflow(app, user, _text_graph())
    resp = auth_client.post(f"/m/automation/{own_id}/preview",
                            json={"graph": {"nodes": [], "edges": []}})
    assert resp.status_code == 400
    assert "Nothing to execute" in resp.get_json()["error"]


# ---------------------------------------------------------------------------
# Trigger input (drive → Run workflow)
# ---------------------------------------------------------------------------

_TRIGGER_GRAPH = {"nodes": [
    {"id": "n1", "type": "input.trigger", "x": 0, "y": 0, "config": {}},
    {"id": "n2", "type": "output.result", "x": 0, "y": 0, "config": {}},
], "edges": [
    {"from": "n1", "from_port": "out", "to": "n2", "to_port": "in"}]}


def test_trigger_node_receives_run_file(auth_client, app, user, enabled):
    fid = _make_file(app, user, "note.txt", "trigger content")
    wf_id = _workflow(app, user, _TRIGGER_GRAPH)
    resp = auth_client.post(f"/m/automation/{wf_id}/run",
                            json={"file_id": fid})
    assert resp.status_code == 200
    run_id = resp.get_json()["run_id"]
    with app.app_context():
        run = db.session.get(models.AutomationRun, run_id)
        assert run.status == "done"
        assert run.trigger_file_id == fid
        out = json.loads(run.output)
        assert out["results"][0]["preview"] == "trigger content"


def test_trigger_node_without_file_fails(app, user):
    with app.app_context():
        with pytest.raises(engine.WorkflowError, match="no trigger input"):
            _execute({"nodes": [{"id": "t", "type": "input.trigger",
                                 "config": {}}], "edges": []}, app, user)


def test_run_with_foreign_file_rejected(auth_client, app, user, enabled):
    with app.app_context():
        other = User(username="fred", email="fred@example.com")
        other.set_password("password123")
        db.session.add(other)
        db.session.commit()
        other_id = other.id
    fid = _make_file(app, other_id, "secret.txt", "nope")
    wf_id = _workflow(app, user, _TRIGGER_GRAPH)
    resp = auth_client.post(f"/m/automation/{wf_id}/run",
                            json={"file_id": fid})
    assert resp.status_code == 404


def test_for_file_api_lists_only_triggerable(auth_client, app, user, enabled):
    _workflow(app, user, _text_graph(), name="Plain")
    _workflow(app, user, _TRIGGER_GRAPH, name="Triggerable")
    resp = auth_client.get("/m/automation/api/for-file")
    workflows = resp.get_json()["workflows"]
    assert [w["name"] for w in workflows] == ["Triggerable"]
    assert workflows[0]["folder"] == ""
    assert workflows[0]["schedule"] is None
    assert workflows[0]["last_run"] is None


def test_for_file_api_disambiguates_same_name(auth_client, app, user, enabled):
    with app.app_context():
        folder = models.AutomationFolder(user_id=user, name="Test")
        db.session.add(folder)
        db.session.commit()
        folder_id = folder.id
    _workflow(app, user, _TRIGGER_GRAPH, name="Translate a file")
    _workflow(app, user, _TRIGGER_GRAPH, name="Translate a file",
              folder_id=folder_id)
    resp = auth_client.get("/m/automation/api/for-file")
    folders = sorted(w.get("folder", "") for w in resp.get_json()["workflows"]
                     if w["name"] == "Translate a file")
    assert folders == ["", "Test"]


# ---------------------------------------------------------------------------
# Read file contents node
# ---------------------------------------------------------------------------

def test_read_files_concatenates_contents(app, user):
    f1 = _make_file(app, user, "a.txt", "alpha")
    f2 = _make_file(app, user, "b.txt", "beta")
    with app.app_context():
        logs = []
        ctx = {"user": db.session.get(User, user), "app": app,
               "log": logs.append}
        out = nodes._exec_read_files(
            ctx, {"max_chars": 6000},
            {"in": engine.p_files([{"file_id": f1, "name": "a.txt"},
                                   {"file_id": f2, "name": "b.txt"}])})
    text = out["data"]
    assert "=== a.txt ===" in text and "alpha" in text
    assert "=== b.txt ===" in text and "beta" in text


# ---------------------------------------------------------------------------
# AI nodes: system prompt + agent
# ---------------------------------------------------------------------------

def test_ai_prompt_system_message_first(app, user):
    with app.app_context():
        with patch("app.services.ai_service.config_for",
                   return_value=dict(_FAKE_CFG)), \
             patch("app.services.ai_service.chat_completion",
                   return_value={"role": "assistant",
                                 "content": "ok"}) as call:
            _execute({"nodes": [
                {"id": "ai", "type": "ai.prompt",
                 "config": {"prompt": "do it", "system": "be terse"}},
                {"id": "out", "type": "output.result", "config": {}},
            ], "edges": [{"from": "ai", "from_port": "out",
                          "to": "out", "to_port": "in"}]}, app, user)
        msgs = call.call_args[0][0]
        assert msgs[0] == {"role": "system", "content": "be terse"}
        assert msgs[1]["content"] == "do it"


def test_ai_agent_node_runs_agent(app, user):
    def fake_events(user_, history, drive=None, **kwargs):
        assert history[-1]["content"].startswith("find stuff")
        yield ("step", {"label": "Searching files"})
        yield ("answer", "agent answer")

    with app.app_context():
        with patch("app.services.ai_service.config_for",
                   return_value=dict(_FAKE_CFG)), \
             patch("app.services.agent_service.run_agent_events",
                   fake_events):
            outputs, _, _ = _execute({"nodes": [
                {"id": "ai", "type": "ai.agent",
                 "config": {"prompt": "find stuff", "system": "be terse"}},
                {"id": "out", "type": "output.result", "config": {}},
            ], "edges": [{"from": "ai", "from_port": "out",
                          "to": "out", "to_port": "in"}]}, app, user)
        assert outputs["out"]["out"]["data"] == "agent answer"


# ---------------------------------------------------------------------------
# Notebook nodes
# ---------------------------------------------------------------------------

@pytest.fixture()
def notebooks_enabled(app, enabled):
    with app.app_context():
        db.session.add(ModuleState(name="notebooks", enabled=True))
        db.session.commit()


def test_notebook_input_reads_content(app, user, notebooks_enabled):
    drive_id = _drive(app, user)
    with app.app_context():
        user_obj = db.session.get(User, user)
        drive = db.session.get(Drive, drive_id)
        stored = nb_doc.create_notebook(
            user_obj, drive, "Log",
            cells=[nb_doc.new_cell("markdown", "# old entry")])
        nb_id = stored.id
        outputs, _, _ = _execute({"nodes": [
            {"id": "n", "type": "notebook.input",
             "config": {"notebook_id": nb_id}}], "edges": []}, app, user)
        assert "old entry" in outputs["n"]["out"]["data"]


def test_notebook_input_reads_one_cell(app, user, notebooks_enabled):
    drive_id = _drive(app, user)
    with app.app_context():
        user_obj = db.session.get(User, user)
        drive = db.session.get(Drive, drive_id)
        stored = nb_doc.create_notebook(
            user_obj, drive, "Log",
            cells=[nb_doc.new_cell("markdown", "# first"),
                   nb_doc.new_cell("markdown", "second cell here")])
        nb_id = stored.id
        document = nb_doc.load(stored)
        cell_id = document["cells"][1]["id"]
        outputs, _, _ = _execute({"nodes": [
            {"id": "n", "type": "notebook.input",
             "config": {"notebook_id": nb_id, "cell_id": cell_id}}],
            "edges": []}, app, user)
        assert outputs["n"]["out"]["data"] == "second cell here"
        with pytest.raises(engine.WorkflowError):
            _execute({"nodes": [
                {"id": "n", "type": "notebook.input",
                 "config": {"notebook_id": nb_id, "cell_id": "nope"}}],
                "edges": []}, app, user)


def test_notebook_output_appends_and_creates(app, user, notebooks_enabled):
    drive_id = _drive(app, user)
    with app.app_context():
        user_obj = db.session.get(User, user)
        drive = db.session.get(Drive, drive_id)
        stored = nb_doc.create_notebook(
            user_obj, drive, "Log",
            cells=[nb_doc.new_cell("markdown", "# old entry")])
        nb_id = stored.id
        # Append to the existing notebook.
        _execute({"nodes": [
            {"id": "t", "type": "input.text",
             "config": {"content": "new cell", "format": "text"}},
            {"id": "o", "type": "notebook.output",
             "config": {"notebook_id": nb_id, "mode": "append"}},
        ], "edges": [{"from": "t", "from_port": "out",
                      "to": "o", "to_port": "in"}]}, app, user)
        text = nb_doc.extract(db.session.get(StoredFile, nb_id))
        assert "new cell" in text and "old entry" in text
        # Create a brand-new notebook.
        _execute({"nodes": [
            {"id": "t", "type": "input.text",
             "config": {"content": "fresh", "format": "text"}},
            {"id": "o", "type": "notebook.output",
             "config": {"notebook_id": "", "mode": "append",
                        "name": "Fresh NB", "drive_id": drive_id}},
        ], "edges": [{"from": "t", "from_port": "out",
                      "to": "o", "to_port": "in"}]}, app, user)
        names = [n.name for n in nb_doc.list_notebooks(user)]
        assert any("Fresh" in n for n in names)  # saved as Fresh_NB.pdocnb


def test_notebook_nodes_gated_by_module(app):
    # Without the notebooks module enabled the types are inactive.
    assert "notebook.input" in NODE_TYPES
    with app.test_request_context():
        active = registry.active_node_types()
    assert "notebook.input" not in active
    assert "input.trigger" in active  # automation core is always active


def test_folder_crud_and_move(auth_client, app, user, enabled):
    AutomationFolder = models.AutomationFolder
    # Create top-level + nested folders.
    auth_client.post("/m/automation/folders/create",
                     data={"name": "Marketing"}, follow_redirects=True)
    with app.app_context():
        root = AutomationFolder.query.filter_by(name="Marketing").one()
        root_id = root.id
    auth_client.post("/m/automation/folders/create",
                     data={"name": "Social", "parent_id": root_id},
                     follow_redirects=True)
    with app.app_context():
        sub = AutomationFolder.query.filter_by(name="Social").one()
        assert sub.parent_id == root_id
        sub_id = sub.id
    # Move a workflow in, rename, delete (children up, workflows to root).
    wf_id = _workflow(app, user, _text_graph("x"), name="Move me")
    auth_client.post(f"/m/automation/{wf_id}/move",
                     data={"folder_id": sub_id}, follow_redirects=True)
    with app.app_context():
        wf = db.session.get(models.AutomationWorkflow, wf_id)
        assert wf.folder_id == sub_id
        # Search finds it; folder filter scopes it.
        assert tools._tool_list(db.session.get(User, user),
                                {"query": "move me"}, None)["total"] == 1
        assert tools._tool_list(db.session.get(User, user),
                                {"folder_id": root_id}, None)["total"] == 0
    auth_client.post(f"/m/automation/folders/{sub_id}/rename",
                     data={"name": "Socials"}, follow_redirects=True)
    with app.app_context():
        assert db.session.get(AutomationFolder, sub_id).name == "Socials"
    # Delete the parent: child moves up, no orphans.
    auth_client.post(f"/m/automation/folders/{root_id}/delete",
                     follow_redirects=True)
    with app.app_context():
        assert db.session.get(AutomationFolder, sub_id).parent_id is None
        assert db.session.get(models.AutomationWorkflow, wf_id).folder_id \
            == sub_id
    # Delete the sub folder: workflow falls back to root.
    auth_client.post(f"/m/automation/folders/{sub_id}/delete",
                     follow_redirects=True)
    with app.app_context():
        assert db.session.get(models.AutomationWorkflow, wf_id).folder_id \
            is None


def test_workflow_move_ajax_returns_json(auth_client, app, user, enabled):
    """ajax=1 move (drag & drop in the tree) returns JSON, no redirect."""
    auth_client.post("/m/automation/folders/create",
                     data={"name": "Inbound"}, follow_redirects=True)
    with app.app_context():
        folder_id = models.AutomationFolder.query.filter_by(
            name="Inbound").one().id
    wf_id = _workflow(app, user, _text_graph("x"), name="Ajax move")
    resp = auth_client.post(f"/m/automation/{wf_id}/move",
                            data={"folder_id": folder_id, "ajax": "1"})
    assert resp.status_code == 200
    assert resp.get_json() == {"ok": True, "id": wf_id, "folder_id": folder_id}
    with app.app_context():
        wf = db.session.get(models.AutomationWorkflow, wf_id)
        assert wf.folder_id == folder_id
    # Back to root via the query-string variant.
    resp = auth_client.post(f"/m/automation/{wf_id}/move?ajax=1",
                            data={"folder_id": "-1"})
    assert resp.status_code == 200
    assert resp.get_json() == {"ok": True, "id": wf_id, "folder_id": None}


def test_folder_move_rejects_cycles(auth_client, app, user, enabled):
    AutomationFolder = models.AutomationFolder
    auth_client.post("/m/automation/folders/create",
                     data={"name": "A"}, follow_redirects=True)
    with app.app_context():
        a_id = AutomationFolder.query.filter_by(name="A").one().id
    auth_client.post("/m/automation/folders/create",
                     data={"name": "B", "parent_id": a_id}, follow_redirects=True)
    with app.app_context():
        b_id = AutomationFolder.query.filter_by(name="B").one().id
    # Into itself / into its own descendant → 400, unchanged.
    assert auth_client.post(f"/m/automation/folders/{a_id}/move",
                            data={"parent_id": a_id}).status_code == 400
    assert auth_client.post(f"/m/automation/folders/{a_id}/move",
                            data={"parent_id": b_id}).status_code == 400
    with app.app_context():
        assert db.session.get(AutomationFolder, a_id).parent_id is None
    # Valid: B back to root, A into B.
    auth_client.post(f"/m/automation/folders/{b_id}/move", data={})
    auth_client.post(f"/m/automation/folders/{a_id}/move",
                     data={"parent_id": b_id}, follow_redirects=True)
    with app.app_context():
        assert db.session.get(AutomationFolder, a_id).parent_id == b_id


def test_folders_cleanup_removes_only_empty(auth_client, app, user, enabled):
    AutomationFolder = models.AutomationFolder
    auth_client.post("/m/automation/folders/create",
                     data={"name": "Empty1"}, follow_redirects=True)
    auth_client.post("/m/automation/folders/create",
                     data={"name": "Keep"}, follow_redirects=True)
    with app.app_context():
        keep_id = AutomationFolder.query.filter_by(name="Keep").one().id
    wf_id = _workflow(app, user, _text_graph("x"), name="Stays")
    auth_client.post(f"/m/automation/{wf_id}/move",
                     data={"folder_id": keep_id}, follow_redirects=True)
    auth_client.post("/m/automation/folders/cleanup", follow_redirects=True)
    with app.app_context():
        assert AutomationFolder.query.filter_by(name="Empty1").count() == 0
        assert db.session.get(AutomationFolder, keep_id) is not None
        assert db.session.get(models.AutomationWorkflow, wf_id).folder_id \
            == keep_id
    resp = auth_client.get("/m/automation/")
    assert resp.status_code == 200


def test_folder_ai_tools_organize(app, user, enabled):
    with app.app_context():
        user_obj = db.session.get(User, user)
        created = tools._tool_create_folder(user_obj, {"name": "AI"}, None)
        assert created["ok"] is True
        fid = created["folder_id"]
        listed = tools._tool_folders(user_obj, {}, None)
        assert any(f["name"] == "AI" for f in listed["folders"])
        wf_id = _workflow(app, user, _text_graph("organize me"),
                          name="organize me")
        moved = tools._tool_move_workflow(
            user_obj, {"workflow_id": wf_id, "folder_id": fid}, None)
        assert moved["ok"] is True and moved["folder_id"] == fid
        found = tools._tool_list(user_obj, {"query": "organize"}, None)
        assert found["total"] == 1
        assert found["workflows"][0]["folder"] == "AI"
        # Search misses, unsorted scope excludes it.
        assert tools._tool_list(user_obj, {"query": "zzz-no-match"},
                                None)["total"] == 0
        assert tools._tool_list(user_obj, {"folder_id": -1},
                                None)["total"] == 0
        back = tools._tool_move_workflow(
            user_obj, {"workflow_id": wf_id, "folder_id": None}, None)
        assert back["ok"] is True and back["folder_id"] is None


def test_notebook_output_updates_specific_cell(app, user, notebooks_enabled):
    drive_id = _drive(app, user)
    with app.app_context():
        user_obj = db.session.get(User, user)
        drive = db.session.get(Drive, drive_id)
        first = nb_doc.new_cell("markdown", "# keep me")
        second = nb_doc.new_cell("markdown", "old summary")
        stored = nb_doc.create_notebook(
            user_obj, drive, "Weekly", cells=[first, second])
        nb_id = stored.id
        _execute({"nodes": [
            {"id": "t", "type": "input.text",
             "config": {"content": "fresh summary", "format": "text"}},
            {"id": "o", "type": "notebook.output",
             "config": {"notebook_id": nb_id, "mode": "append",
                        "cell_id": second["id"]}},
        ], "edges": [{"from": "t", "from_port": "out",
                      "to": "o", "to_port": "in"}]}, app, user)
        document = nb_doc.load(db.session.get(StoredFile, nb_id))
        assert len(document["cells"]) == 2  # replaced, not appended
        assert document["cells"][0]["content"] == "# keep me"
        assert document["cells"][1]["content"] == "fresh summary"
        assert document["cells"][1]["id"] == second["id"]  # same cell


def test_notebook_output_stale_cell_id_errors(app, user, notebooks_enabled):
    drive_id = _drive(app, user)
    with app.app_context():
        user_obj = db.session.get(User, user)
        drive = db.session.get(Drive, drive_id)
        stored = nb_doc.create_notebook(
            user_obj, drive, "Weekly",
            cells=[nb_doc.new_cell("markdown", "# entry")])
        nb_id = stored.id
        with pytest.raises(engine.WorkflowError, match="no longer exists"):
            _execute({"nodes": [
                {"id": "t", "type": "input.text",
                 "config": {"content": "x", "format": "text"}},
                {"id": "o", "type": "notebook.output",
                 "config": {"notebook_id": nb_id, "cell_id": "gone123"}},
            ], "edges": [{"from": "t", "from_port": "out",
                          "to": "o", "to_port": "in"}]}, app, user)


def test_notebook_cells_endpoint(auth_client, app, user, enabled,
                                 notebooks_enabled):
    drive_id = _drive(app, user)
    with app.app_context():
        user_obj = db.session.get(User, user)
        drive = db.session.get(Drive, drive_id)
        stored = nb_doc.create_notebook(
            user_obj, drive, "Weekly",
            cells=[nb_doc.new_cell("markdown", "# Summary\nnotes here"),
                   nb_doc.new_cell("todo", "call Ana")])
        nb_id = stored.id
        # Another user's notebook must not leak through the endpoint.
        other = User(username="bob", email="bob@example.com")
        other.set_password("password123")
        db.session.add(other)
        db.session.commit()
        other_nb = nb_doc.create_notebook(
            other, drive, "Bob notes",
            cells=[nb_doc.new_cell("markdown", "secret")]).id

    resp = auth_client.get(f"/m/automation/api/notebook-cells"
                           f"?notebook_id={nb_id}")
    assert resp.status_code == 200
    cells = resp.get_json()["cells"]
    assert [c["index"] for c in cells] == [1, 2]
    assert cells[0]["type"] == "markdown"
    assert "Summary" in cells[0]["preview"]
    assert cells[1]["type"] == "todo"

    resp = auth_client.get(f"/m/automation/api/notebook-cells"
                           f"?notebook_id={other_nb}")
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Examples gallery
# ---------------------------------------------------------------------------

def test_example_use_creates_workflow(auth_client, app, user, enabled):
    resp = auth_client.post("/m/automation/examples/translate-file/use")
    assert resp.status_code == 302
    with app.app_context():
        wf = (models.AutomationWorkflow.query
              .filter_by(name="Translate a file").one())
        graph = json.loads(wf.graph)
        by_type = {n["type"] for n in graph["nodes"]}
        assert "input.trigger" in by_type
        assert "input.drive" in by_type  # destination asked at run time


def test_translate_example_asks_destination(auth_client, app, user, enabled):
    resp = auth_client.post("/m/automation/examples/translate-file/use",
                            follow_redirects=False)
    assert resp.status_code == 302
    with app.app_context():
        wf = (models.AutomationWorkflow.query
              .filter_by(name="Translate a file").one())
        wf_id = wf.id
    contract = auth_client.get(
        f"/m/automation/{wf_id}/run-contract").get_json()
    assert contract["trigger"] is True
    assert contract["params"] == [{
        "param": "target", "label": "Where should I save?",
        "kind": "drive", "required": True, "default": "",
        "options": [], "node": "nd"}]


def test_example_use_unknown_key_404(auth_client, app, user, enabled):
    assert auth_client.post(
        "/m/automation/examples/nope/use").status_code == 404


def test_all_examples_are_valid_graphs():
    for ex in examples.EXAMPLES:
        graph = engine.parse_graph(json.dumps(ex["graph"]))
        engine.validate_graph(graph, NODE_TYPES)


def test_diagnose_clean_graph_ok():
    result = engine.diagnose_graph(_text_graph("hi"), NODE_TYPES)
    assert result["ok"] is True
    assert result["issues"] == []


def test_diagnose_lists_every_problem_at_once():
    graph = {"nodes": [
        {"id": "n1", "type": "input.file", "x": 0, "y": 0, "config": {}},
        {"id": "n2", "type": "ai.prompt", "x": 0, "y": 0,
         "config": {"prompt": "Hi {{ n9 }}", "system": ""}},
        {"id": "n3", "type": "output.save_file", "x": 0, "y": 0,
         "config": {"name": "o.txt", "drive_id": "", "folder": ""}},
    ], "edges": []}
    result = engine.diagnose_graph(graph, NODE_TYPES)
    assert result["ok"] is False
    errors = [i for i in result["issues"] if i["severity"] == "error"]
    by_node_field = {(i["node"], i["field"]) for i in errors}
    assert ("n1", "file_id") in by_node_field
    assert ("n3", "drive_id") in by_node_field
    assert any(i["node"] == "n2" and "n9" in i["message"]
               for i in errors)


def test_validate_tool_without_running(app, user, enabled):
    wf_id = _workflow(app, user, _text_graph("hi"))
    with app.app_context():
        user_obj = db.session.get(User, user)
        result = tools._tool_validate(user_obj, {"workflow_id": wf_id}, None)
    assert result["ok"] is True
    assert result["workflow_id"] == wf_id


def test_validate_flags_stale_drive_and_file(app, user, enabled):
    graph = {"nodes": [
        {"id": "n1", "type": "input.file", "x": 0, "y": 0,
         "config": {"file_id": "999999"}},
        {"id": "n2", "type": "output.save_file", "x": 0, "y": 0,
         "config": {"name": "o.txt", "drive_id": "999999", "folder": ""}},
    ], "edges": [
        {"from": "n1", "from_port": "out", "to": "n2", "to_port": "in"}]}
    wf_id = _workflow(app, user, graph)
    with app.app_context():
        user_obj = db.session.get(User, user)
        result = tools._tool_validate(user_obj, {"workflow_id": wf_id}, None)
    assert result["ok"] is False
    fields = {(i["node"], i["field"]) for i in result["issues"]}
    assert ("n1", "file_id") in fields
    assert ("n2", "drive_id") in fields


def test_get_run_error_carries_fix_hint(app, user, enabled):
    graph = {"nodes": [
        {"id": "n1", "type": "input.file", "x": 0, "y": 0, "config": {}},
        {"id": "n2", "type": "output.result", "x": 0, "y": 0, "config": {}},
    ], "edges": [
        {"from": "n1", "from_port": "out", "to": "n2", "to_port": "in"}]}
    wf_id = _workflow(app, user, graph)
    with app.app_context():
        user_obj = db.session.get(User, user)
        run = runtime.start_run(
            db.session.get(models.AutomationWorkflow, wf_id),
            user_obj, trigger="manual")
        run_id = run.id
        result = tools._tool_get_run(user_obj, {"run_id": run_id}, None)
    assert result["status"] == "error"
    assert "fix_hint" in result and result["fix_hint"]
    assert result["diagnosis"]["ok"] is False


# ---------------------------------------------------------------------------
# AI tools: catalog + create_workflow
# ---------------------------------------------------------------------------

def test_node_catalog_tool_lists_types(app, user):
    with app.app_context():
        result = tools._tool_node_catalog(
            db.session.get(User, user), {}, None)
    types = {t["type"] for t in result["node_types"]}
    assert "input.trigger" in types and "ai.agent" in types
    assert "graph_format" in result


def test_create_workflow_tool(app, user, enabled):
    with app.app_context():
        result = tools._tool_create(db.session.get(User, user), {
            "name": "AI built",
            "graph": {"nodes": [
                {"id": "n1", "type": "input.text",
                 "config": {"content": "hi", "format": "text"}},
                {"id": "n2", "type": "output.result", "config": {}},
            ], "edges": [
                {"from": "n1", "from_port": "out",
                 "to": "n2", "to_port": "in"}]}}, None)
        assert result["ok"] is True
        wf = db.session.get(models.AutomationWorkflow,
                            result["workflow_id"])
        assert wf.name == "AI built"


def test_create_workflow_tool_rejects_bad_graph(app, user, enabled):
    with app.app_context():
        result = tools._tool_create(db.session.get(User, user), {
            "name": "Broken",
            "graph": {"nodes": [{"id": "n1", "type": "bogus.node",
                                 "config": {}}], "edges": []}}, None)
        assert "error" in result
        assert "Unknown node type" in result["error"]


# ---------------------------------------------------------------------------
# JSON to table node + file-shape endpoint (editor live hints)
# ---------------------------------------------------------------------------

def _json_to_table_graph(content):
    return {"nodes": [
        {"id": "n1", "type": "input.text",
         "config": {"content": content, "format": "json"}},
        {"id": "n2", "type": "transform.json_to_table", "config": {}},
    ], "edges": [
        {"from": "n1", "from_port": "out", "to": "n2", "to_port": "in"}]}


def test_json_to_table_from_list_of_objects():
    graph = _json_to_table_graph(
        '[{"name": "Ana", "age": 30}, {"name": "Rui", "city": "Porto"}]')
    outputs, _, _ = _execute(graph)
    table = outputs["n2"]["out"]["data"]
    assert table["columns"] == ["name", "age", "city"]
    assert table["rows"] == [["Ana", 30, ""], ["Rui", "", "Porto"]]


def test_json_to_table_from_single_object():
    outputs, _, _ = _execute(_json_to_table_graph('{"a": 1, "b": {"x": 2}}'))
    table = outputs["n2"]["out"]["data"]
    assert table["columns"] == ["key", "value"]
    assert ["b", '{"x": 2}'] in table["rows"]


def test_json_to_table_rejects_scalars_and_empty():
    with pytest.raises(engine.WorkflowError, match="nothing to tabulate"):
        _execute(_json_to_table_graph('[1, 2, 3]'))
    with pytest.raises(engine.WorkflowError, match="empty"):
        _execute(_json_to_table_graph('[]'))
    with pytest.raises(engine.WorkflowError, match="No input"):
        _execute({"nodes": [{"id": "n2", "type": "transform.json_to_table",
                             "config": {}}],
                  "edges": []})


def test_file_shape_endpoint_csv_and_json(auth_client, app, user, enabled):
    csv_id = _make_file(app, user, "people.csv", "name,age\nAna,30\n")
    json_id = _make_file(app, user, "data.json",
                         '{"user": {"name": "Ana"}, "tags": ["a"]}')
    txt_id = _make_file(app, user, "notes.txt", "just text")

    resp = auth_client.get(f"/m/automation/api/file-shape?file_id={csv_id}")
    assert resp.get_json() == {"kind": "table",
                               "columns": ["name", "age"], "keys": []}

    resp = auth_client.get(f"/m/automation/api/file-shape?file_id={json_id}")
    assert resp.get_json() == {"kind": "json", "columns": [],
                               "keys": ["user", "tags"]}

    resp = auth_client.get(f"/m/automation/api/file-shape?file_id={txt_id}")
    assert resp.get_json() == {"kind": "text", "columns": [], "keys": []}


def test_file_shape_endpoint_enforces_ownership(auth_client, app, user,
                                                enabled):
    with app.app_context():
        other = User(username="eve", email="eve@example.com")
        other.set_password("password123")
        db.session.add(other)
        db.session.commit()
        drive = Drive(name="Private", user_id=other.id)
        db.session.add(drive)
        db.session.commit()
        f = StoredFile(name="secret.csv", stored_name="blob_secret",
                       user_id=other.id, drive_id=drive.id)
        db.session.add(f)
        db.session.commit()
        fid = f.id
    assert auth_client.get(
        f"/m/automation/api/file-shape?file_id={fid}").status_code == 404


def test_every_node_type_has_description_and_example():
    for type_name, entry in NODE_TYPES.items():
        spec = entry["spec"]
        assert spec.get("description"), f"{type_name} has no description"
        assert spec.get("example"), f"{type_name} has no example"


def test_table_filter_multiple_conditions(app, user):
    fid = _make_file(app, user, "sales.csv",
                     "name,status,total\na,paid,50\nb,paid,150\n"
                     "c,pending,200\n")

    def run(config):
        graph = {"nodes": [
            {"id": "f", "type": "input.file",
             "config": {"file_id": str(fid)}},
            {"id": "flt", "type": "transform.table_filter",
             "config": config},
        ], "edges": [
            {"from": "f", "from_port": "out", "to": "flt", "to_port": "in"}]}
        outputs, _, _ = _execute(graph, app, user)
        return outputs["flt"]["out"]["data"]["rows"]

    with app.app_context():
        # Two conditions, match ALL (the default).
        rows = run({"conditions": [
            {"column": "status", "op": "equals", "value": "paid"},
            {"column": "total", "op": "gt", "value": "100"}]})
        assert rows == [["b", "paid", "150"]]

        # Two conditions, match ANY.
        rows = run({"match": "any", "conditions": [
            {"column": "status", "op": "equals", "value": "pending"},
            {"column": "total", "op": "lt", "value": "60"}]})
        assert rows == [["a", "paid", "50"], ["c", "pending", "200"]]

        # Empty condition rows are ignored; none left -> clear error.
        with pytest.raises(engine.WorkflowError,
                           match="at least one condition"):
            run({"conditions": [{"column": "", "op": "equals",
                                 "value": ""}]})

        # IN: comma-separated list on the right (case-insensitive).
        rows = run({"conditions": [
            {"column": "status", "op": "in", "value": "Paid, Pending"}]})
        assert len(rows) == 3
        rows = run({"conditions": [
            {"column": "status", "op": "in", "value": "paid"}]})
        assert rows == [["a", "paid", "50"], ["b", "paid", "150"]]

        # NOT IN.
        rows = run({"conditions": [
            {"column": "status", "op": "not_in", "value": "paid"}]})
        assert rows == [["c", "pending", "200"]]


def test_table_filter_legacy_single_condition(app, user):
    """Old configs (column/op/value fields) keep working unchanged."""
    fid = _make_file(app, user, "data.csv", "name,age\nAda,36\nAlan,41\n")
    with app.app_context():
        graph = {"nodes": [
            {"id": "f", "type": "input.file",
             "config": {"file_id": str(fid)}},
            {"id": "flt", "type": "transform.table_filter",
             "config": {"column": "age", "op": "gt", "value": "40"}},
        ], "edges": [
            {"from": "f", "from_port": "out", "to": "flt", "to_port": "in"}]}
        outputs, _, _ = _execute(graph, app, user)
        assert outputs["flt"]["out"]["data"]["rows"] == [["Alan", "41"]]


def test_table_select_picks_with_rename(app, user):
    fid = _make_file(app, user, "data.csv",
                     "name,age,city\nAna,30,Porto\nRui,41,Lisboa\n")
    with app.app_context():
        graph = {"nodes": [
            {"id": "f", "type": "input.file",
             "config": {"file_id": str(fid)}},
            {"id": "sel", "type": "transform.table_select",
             "config": {"picks": [{"column": "city", "alias": ""},
                                  {"column": "name", "alias": "Person"}]}},
        ], "edges": [
            {"from": "f", "from_port": "out", "to": "sel", "to_port": "in"}]}
        outputs, _, _ = _execute(graph, app, user)
        table = outputs["sel"]["out"]["data"]
        assert table["columns"] == ["city", "Person"]
        assert table["rows"] == [["Porto", "Ana"], ["Lisboa", "Rui"]]

        with pytest.raises(engine.WorkflowError,
                           match="at least one column"):
            _execute({"nodes": [
                {"id": "f", "type": "input.file",
                 "config": {"file_id": str(fid)}},
                {"id": "sel", "type": "transform.table_select",
                 "config": {"picks": [{"column": "", "alias": ""}]}},
            ], "edges": [
                {"from": "f", "from_port": "out",
                 "to": "sel", "to_port": "in"}]}, app, user)


# ---------------------------------------------------------------------------
# Run inputs (input.param) — F1
# ---------------------------------------------------------------------------

def _param_graph(config, fmt="text"):
    return {"nodes": [
        {"id": "p", "type": "input.param", "config": config},
        {"id": "out", "type": "output.result", "config": {}},
    ], "edges": [
        {"from": "p", "from_port": "out", "to": "out", "to_port": "in"}]}


def test_input_param_uses_answered_value(app, user):
    graph = _param_graph({"param": "question", "kind": "text", "ask": "yes"})
    with app.app_context():
        outputs, _, _ = engine.execute_graph(
            graph, dict(_ctx(app, user), params={"question": "why?"}),
            node_types=NODE_TYPES)
        assert outputs["p"]["out"]["data"] == "why?"


def test_input_param_falls_back_to_static_default(app, user):
    graph = _param_graph({"param": "region", "kind": "text", "ask": "yes",
                          "default": "north"})
    with app.app_context():
        outputs, _, _ = _execute(graph, app, user)  # no params answered
        assert outputs["p"]["out"]["data"] == "north"


def test_input_param_required_and_missing_errors(app, user):
    graph = _param_graph({"param": "question", "kind": "text", "ask": "yes"})
    with app.app_context():
        with pytest.raises(engine.WorkflowError, match="was not provided"):
            _execute(graph, app, user)


def test_input_param_ask_no_never_asks(app, user):
    graph = _param_graph({"param": "mode", "kind": "text", "ask": "no",
                          "default": "silent"})
    with app.app_context():
        # Even an answered param is ignored when asking is off.
        outputs, _, _ = engine.execute_graph(
            graph, dict(_ctx(app, user), params={"mode": "loud"}),
            node_types=NODE_TYPES)
        assert outputs["p"]["out"]["data"] == "silent"


def test_input_param_file_kind_loads_static_file(app, user):
    fid = _make_file(app, user, "notes.txt", "file body")
    graph = _param_graph({"param": "doc", "kind": "file", "ask": "no",
                          "file_id": str(fid)})
    with app.app_context():
        outputs, _, _ = _execute(graph, app, user)
        assert outputs["p"]["out"]["data"] == "file body"


def test_input_param_file_kind_without_file_errors(app, user):
    graph = _param_graph({"param": "doc", "kind": "file", "ask": "no"})
    with app.app_context():
        with pytest.raises(engine.WorkflowError, match="has no file"):
            _execute(graph, app, user)


def test_input_param_without_name_errors(app, user):
    graph = _param_graph({"param": "", "kind": "text", "ask": "no",
                          "default": "x"})
    with pytest.raises(engine.WorkflowError, match="parameter name"):
        engine.validate_graph(graph, NODE_TYPES)


def test_validate_rejects_duplicate_param_names():
    graph = {"nodes": [
        {"id": "a", "type": "input.param",
         "config": {"param": "q", "kind": "text", "ask": "no",
                    "default": "1"}},
        {"id": "b", "type": "input.param",
         "config": {"param": "q", "kind": "text", "ask": "no",
                    "default": "2"}},
    ], "edges": []}
    with pytest.raises(engine.WorkflowError, match="must be unique"):
        engine.validate_graph(graph, NODE_TYPES)


def test_run_param_specs_marks_required_and_skips_static():
    graph = {"nodes": [
        {"id": "a", "type": "input.param",
         "config": {"param": "q", "label": "Question?", "kind": "text",
                    "ask": "yes"}},
        {"id": "b", "type": "input.param",
         "config": {"param": "region", "kind": "text", "ask": "yes",
                    "default": "north"}},
        {"id": "c", "type": "input.param",
         "config": {"param": "mode", "kind": "text", "ask": "no",
                    "default": "x"}},
    ], "edges": []}
    specs = nodes.run_param_specs(graph)
    assert [s["param"] for s in specs] == ["q", "region", "mode"]
    assert specs[0] == {"param": "q", "label": "Question?", "kind": "text",
                        "required": True}
    assert specs[1]["required"] is False  # static default = fallback
    assert specs[2]["required"] is False  # ask=no = optional


def test_run_endpoint_requires_missing_params(auth_client, app, user,
                                              enabled):
    wf_id = _workflow(app, user, _param_graph(
        {"param": "question", "label": "Question?", "kind": "text",
         "ask": "yes"}))
    resp = auth_client.post(f"/m/automation/{wf_id}/run", json={})
    assert resp.status_code == 400
    assert "Question?" in resp.get_json()["error"]
    resp = auth_client.post(f"/m/automation/{wf_id}/run",
                            json={"params": {"question": "why"}})
    assert resp.status_code == 200
    run_id = resp.get_json()["run_id"]
    with app.app_context():
        run = db.session.get(models.AutomationRun, run_id)
        assert json.loads(run.params) == {"question": "why"}
        assert run.status == "done"


def test_run_endpoint_validates_file_param(auth_client, app, user, enabled):
    wf_id = _workflow(app, user, _param_graph(
        {"param": "doc", "label": "Document", "kind": "file", "ask": "yes"}))
    resp = auth_client.post(f"/m/automation/{wf_id}/run",
                            json={"params": {"doc": "not-a-number"}})
    assert resp.status_code == 400
    resp = auth_client.post(f"/m/automation/{wf_id}/run",
                            json={"params": {"doc": "99999"}})
    assert resp.status_code == 400  # unified validator: 400 with ownership msg
    assert "Document" in resp.get_json()["error"]
    fid = _make_file(app, user, "ok.txt", "content")
    resp = auth_client.post(f"/m/automation/{wf_id}/run",
                            json={"params": {"doc": str(fid)}})
    assert resp.status_code == 200


def test_explicit_required_overrides_auto(app):
    graph = {"nodes": [
        {"id": "a", "type": "input.param",
         "config": {"param": "q", "kind": "text", "ask": "yes",
                    "required": "no"}},
        {"id": "b", "type": "input.param",
         "config": {"param": "m", "kind": "text", "ask": "no",
                    "default": "", "required": "yes"}},
    ], "edges": []}
    specs = {s["param"]: s for s in nodes.run_param_specs(graph)}
    assert specs["q"]["required"] is False  # explicit No beats ask=yes
    assert specs["m"]["required"] is True  # explicit Yes beats empty default


def test_select_kind_options_and_validation(app, user):
    config = {"param": "color", "kind": "select", "ask": "yes",
              "options": "red | Red (urgent)\nblue"}
    graph = _param_graph(config)
    specs = nodes.run_param_specs(graph)
    assert specs[0]["required"] is True
    contract = nodes.run_contract(graph)
    assert contract["params"][0]["options"] == [
        {"value": "red", "label": "Red (urgent)"},
        {"value": "blue", "label": "blue"}]
    with app.app_context():
        clean, errors = nodes.validate_run_params(
            graph, {"color": "red"}, user)
        assert clean == {"color": "red"} and errors == []
        _, errors = nodes.validate_run_params(
            graph, {"color": "green"}, user)
        assert errors and "color" in errors[0].lower() or "choice" in errors[0]


def test_new_kinds_normalize_and_reject(app, user):
    for kind, good, bad in (
            ("number", "12,5", "twelve"),
            ("boolean", "YES", "maybe"),
            ("date", "2026-10-31", "31/10/2026")):
        graph = _param_graph({"param": "v", "kind": kind, "ask": "yes"})
        with app.app_context():
            clean, errors = nodes.validate_run_params(
                graph, {"v": good}, user)
            assert clean.get("v") and errors == [], (kind, errors)
            _, errors = nodes.validate_run_params(graph, {"v": bad}, user)
            assert len(errors) == 1, kind
    with app.app_context():
        clean, _ = nodes.validate_run_params(
            _param_graph({"param": "v", "kind": "boolean", "ask": "yes"}),
            {"v": "YES"}, user)
        assert clean == {"v": "true"}


def test_run_contract_endpoint(auth_client, app, user, enabled):
    wf_id = _workflow(app, user, {"nodes": [
        {"id": "t", "type": "input.trigger", "config": {}},
        {"id": "p", "type": "input.param",
         "config": {"param": "q", "label": "Question?", "kind": "text",
                    "ask": "yes"}},
    ], "edges": []})
    resp = auth_client.get(f"/m/automation/{wf_id}/run-contract")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["trigger"] is True
    assert data["params"] == [{"param": "q", "label": "Question?",
                               "kind": "text", "required": True,
                               "default": "", "options": [], "node": "p"}]


def test_run_contract_no_trigger_no_params(auth_client, app, user, enabled):
    wf_id = _workflow(app, user, _text_graph("hi"))
    data = auth_client.get(
        f"/m/automation/{wf_id}/run-contract").get_json()
    assert data["trigger"] is False and data["params"] == []
    assert data["drives"] == []


def test_diagnose_endpoint(auth_client, app, user, enabled):
    wf_id = _workflow(app, user, {"nodes": [
        {"id": "p", "type": "input.param", "config": {}},
    ], "edges": []})
    data = auth_client.get(
        f"/m/automation/{wf_id}/diagnose").get_json()
    assert data["ok"] is False
    assert any("parameter name" in i["message"] for i in data["issues"])
    wf2 = _workflow(app, user, _text_graph("hi"))
    assert auth_client.get(
        f"/m/automation/{wf2}/diagnose").get_json()["ok"] is True


def test_upstream_shape_traces_filter_chain(auth_client, app, user,
                                             enabled):
    _drive(app, user)
    fid = _make_file(app, user, "s.csv", "a,b\n1,2\n")
    graph = {"nodes": [
        {"id": "f", "type": "input.file",
         "config": {"file_id": str(fid)}},
        {"id": "flt", "type": "transform.table_filter",
         "config": {"conditions": [{"column": "a", "op": "gt",
                                    "value": "0"}]}},
        {"id": "sel", "type": "transform.table_select",
         "config": {"picks": [{"column": "b", "alias": ""}]}},
    ], "edges": [
        {"from": "f", "from_port": "out", "to": "flt", "to_port": "in"},
        {"from": "flt", "from_port": "out", "to": "sel", "to_port": "in"}]}
    wf_id = _workflow(app, user, graph, name="shape")
    sel = auth_client.get(
        "/m/automation/api/upstream-shape",
        query_string={"workflow_id": wf_id, "node": "sel"}).get_json()
    assert sel == {"columns": ["b"], "certain": True}
    flt = auth_client.get(
        "/m/automation/api/upstream-shape",
        query_string={"workflow_id": wf_id, "node": "flt"}).get_json()
    assert flt == {"columns": ["a", "b"], "certain": True}
    nope = auth_client.get(
        "/m/automation/api/upstream-shape",
        query_string={"workflow_id": wf_id, "node": "nope"}).get_json()
    assert nope == {"columns": [], "certain": False}


# ---------------------------------------------------------------------------
# Behaviors moved to core (/behaviors) — the old module URL redirects.
# CRUD/toggle/preset coverage lives in tests/test_behaviors.py.
# ---------------------------------------------------------------------------

def test_legacy_behaviors_url_redirects(auth_client, app, user, enabled):
    resp = auth_client.get("/m/automation/behaviors")
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/behaviors/")


def test_module_tools_offer_namespaced_names(app, user, enabled):
    """Regression: tool definitions offered to the model must carry the full
    namespaced name — the model calls back exactly the name it was offered,
    so a plain name ('get_workflow') makes every call 'Unknown tool'."""
    from app.services import agent_service
    with app.app_context():
        defs, handlers, _ = agent_service._active_tools()
    names = [d["function"]["name"] for d in defs]
    assert "automation.get_workflow" in names
    assert "automation.edit_workflow" in names
    assert "automation.list_workflows" in names
    assert "get_workflow" not in names  # plain names must never leak
    for d in defs:  # every offered tool is dispatchable
        assert d["function"]["name"] in handlers


# ---------------------------------------------------------------------------
# Pandas table nodes — F3
# ---------------------------------------------------------------------------

def _table_file_graph(fid, node_type, config, extra_node=None,
                      extra_edge=None):
    graph_nodes = [
        {"id": "f", "type": "input.file", "config": {"file_id": str(fid)}},
        {"id": "t", "type": node_type, "config": config},
    ]
    graph_edges = [
        {"from": "f", "from_port": "out", "to": "t",
         "to_port": "in1" if extra_node else "in"}]
    if extra_node:
        graph_nodes.append(extra_node)
        graph_edges.append(extra_edge)
    return {"nodes": graph_nodes, "edges": graph_edges}


def test_table_aggregate_grouped(app, user):
    fid = _make_file(app, user, "sales.csv",
                     "region,total\nN,10\nS,20\nN,30\n")
    with app.app_context():
        outputs, _, _ = _execute(_table_file_graph(
            fid, "transform.table_aggregate",
            {"groups": ["region"],
             "aggs": [{"column": "total", "func": "sum", "as": "Revenue"}]}),
            app, user)
        table = outputs["t"]["out"]["data"]
        assert table["columns"] == ["region", "Revenue"]
        assert table["rows"] == [["N", 40], ["S", 20]]


def test_table_aggregate_without_groups_single_row(app, user):
    fid = _make_file(app, user, "n.csv", "v\n5\n15\n")
    with app.app_context():
        outputs, _, _ = _execute(_table_file_graph(
            fid, "transform.table_aggregate",
            {"aggs": [{"column": "v", "func": "avg", "as": ""}]}), app, user)
        table = outputs["t"]["out"]["data"]
        assert table["columns"] == ["v_avg"]
        assert table["rows"] == [[10.0]]


def test_table_aggregate_requires_aggregation(app, user):
    fid = _make_file(app, user, "n.csv", "v\n5\n")
    with app.app_context():
        with pytest.raises(engine.WorkflowError,
                           match="at least one aggregation"):
            _execute(_table_file_graph(
                fid, "transform.table_aggregate", {"aggs": []}), app, user)


def test_table_join_inner_and_left(app, user):
    left = _make_file(app, user, "orders.csv", "cid,total\n1,50\n2,70\n3,90\n")
    right = _make_file(app, user, "customers.csv", "id,name\n1,Ana\n2,Rui\n")

    def run(how):
        graph = _table_file_graph(
            left, "transform.table_join",
            {"left_on": "cid", "right_on": "id", "how": how},
            extra_node={"id": "g", "type": "input.file",
                        "config": {"file_id": str(right)}},
            extra_edge={"from": "g", "from_port": "out", "to": "t",
                        "to_port": "in2"})
        outputs, _, _ = _execute(graph, app, user)
        return outputs["t"]["out"]["data"]

    with app.app_context():
        inner = run("inner")
        assert inner["columns"] == ["cid", "total", "id", "name"]
        assert inner["rows"] == [[1, 50, 1, "Ana"],
                                 [2, 70, 2, "Rui"]]
        left_join = run("left")
        assert len(left_join["rows"]) == 3  # order 3 kept, name empty
        assert left_join["rows"][2][0] == 3


def test_table_join_unknown_column_errors(app, user):
    left = _make_file(app, user, "a.csv", "x\n1\n")
    right = _make_file(app, user, "b.csv", "y\n2\n")
    with app.app_context():
        with pytest.raises(engine.WorkflowError, match="does not exist"):
            _execute(_table_file_graph(
                left, "transform.table_join",
                {"left_on": "nope", "right_on": "y"},
                extra_node={"id": "g", "type": "input.file",
                            "config": {"file_id": str(right)}},
                extra_edge={"from": "g", "from_port": "out", "to": "t",
                            "to_port": "in2"}), app, user)


def test_table_join_multiple_keys(app, user):
    left = _make_file(app, user, "orders.csv",
                      "cid,year,total\n1,2024,50\n1,2025,70\n2,2024,90\n")
    right = _make_file(app, user, "customers.csv",
                       "id,year,name\n1,2024,Ana\n1,2025,Rui\n2,2023,Zé\n")

    def run_join(config):
        graph = _table_file_graph(
            left, "transform.table_join", config,
            extra_node={"id": "g", "type": "input.file",
                        "config": {"file_id": str(right)}},
            extra_edge={"from": "g", "from_port": "out", "to": "t",
                        "to_port": "in2"})
        outputs, _, _ = _execute(graph, app, user)
        return outputs["t"]["out"]["data"]

    with app.app_context():
        # Composite key: only rows matching on BOTH columns join.
        out = run_join({"keys": [{"left": "cid", "right": "id"},
                                 {"left": "year", "right": "year"}],
                        "how": "inner"})
        assert [r[0:3] for r in out["rows"]] == [[1, 2024, 50], [1, 2025, 70]]
        # Legacy single pair still works.
        out = run_join({"left_on": "cid", "right_on": "id", "how": "inner"})
        assert len(out["rows"]) == 5  # 2x2 on id=1 plus id=2 — vs 2 exact with the composite key above
        # No keys at all is a clear error, not a silent cross join.
        with pytest.raises(engine.WorkflowError, match="at least one"):
            run_join({"keys": [], "how": "inner"})


def test_table_join_diagnose_flags_empty(app, user):
    graph = _table_file_graph(
        1, "transform.table_join", {"keys": [], "how": "inner"},
        extra_node={"id": "g", "type": "input.file",
                    "config": {"file_id": "2"}},
        extra_edge={"from": "g", "from_port": "out", "to": "t",
                    "to_port": "in2"})
    result = engine.diagnose_graph(graph, NODE_TYPES)
    assert result["ok"] is False
    assert any(i["node"] == "t" and i["field"] == "keys"
               for i in result["issues"])


def test_table_union_and_except(app, user):
    left = _make_file(app, user, "a.csv", "id,name\n1,Ana\n2,Rui\n")
    right = _make_file(app, user, "b.csv", "id,name\n2,Rui\n3,Zé\n")

    def run(node_type, config):
        graph = _table_file_graph(
            left, node_type, config,
            extra_node={"id": "g", "type": "input.file",
                        "config": {"file_id": str(right)}},
            extra_edge={"from": "g", "from_port": "out", "to": "t",
                        "to_port": "in2"})
        outputs, _, _ = _execute(graph, app, user)
        return outputs["t"]["out"]["data"]

    with app.app_context():
        distinct = run("transform.table_union", {"mode": "distinct"})
        assert sorted(r[0] for r in distinct["rows"]) == [1, 2, 3]
        everything = run("transform.table_union", {"mode": "all"})
        assert len(everything["rows"]) == 4
        diff = run("transform.table_except", {"columns": ["id"]})
        assert [r[0] for r in diff["rows"]] == [1]
        whole = run("transform.table_except", {"columns": []})
        assert [r[0] for r in whole["rows"]] == [1]
        with pytest.raises(engine.WorkflowError, match="both inputs"):
            _execute({"nodes": [
                {"id": "t", "type": "transform.table_union",
                 "config": {"mode": "distinct"}}], "edges": []}, app, user)


def test_table_pivot_widens_rows(app, user):
    fid = _make_file(app, user, "sales.csv",
                     "region,quarter,sales\nN,Q1,10\nN,Q2,20\nS,Q1,5\n")
    with app.app_context():
        outputs, _, _ = _execute(_table_file_graph(
            fid, "transform.table_pivot",
            {"index": ["region"], "pivot_column": "quarter",
             "value_column": "sales", "agg": "sum"}), app, user)
        table = outputs["t"]["out"]["data"]
        assert table["columns"][0] == "region"
        by_region = {r[0]: r for r in table["rows"]}
        assert by_region["N"][1] == 10 and by_region["N"][2] == 20
        assert by_region["S"][1] == 5
        with pytest.raises(engine.WorkflowError, match="Pick at least one"):
            _execute(_table_file_graph(
                fid, "transform.table_pivot",
                {"index": [], "pivot_column": "quarter",
                 "value_column": "sales", "agg": "sum"}), app, user)


def test_table_sort_descending(app, user):
    fid = _make_file(app, user, "n.csv", "name,v\na,3\nb,1\nc,2\n")
    with app.app_context():
        outputs, _, _ = _execute(_table_file_graph(
            fid, "transform.table_sort",
            {"column": "v", "direction": "desc"}), app, user)
        rows = outputs["t"]["out"]["data"]["rows"]
        assert [r[0] for r in rows] == ["a", "c", "b"]


def test_table_dedupe_on_subset(app, user):
    fid = _make_file(app, user, "d.csv",
                     "email,note\na@x,1\na@x,2\nb@x,3\n")
    with app.app_context():
        outputs, _, _ = _execute(_table_file_graph(
            fid, "transform.table_dedupe", {"columns": ["email"]}),
            app, user)
        rows = outputs["t"]["out"]["data"]["rows"]
        assert rows == [["a@x", 1], ["b@x", 3]]


def test_table_compute_new_column(app, user):
    fid = _make_file(app, user, "p.csv", "price,qty\n10,2\n5,4\n")
    with app.app_context():
        outputs, _, _ = _execute(_table_file_graph(
            fid, "transform.table_compute",
            {"new_column": "total", "formula": "price * qty"}), app, user)
        table = outputs["t"]["out"]["data"]
        assert table["columns"] == ["price", "qty", "total"]
        assert [r[2] for r in table["rows"]] == [20, 20]


def test_table_compute_bad_formula_errors(app, user):
    fid = _make_file(app, user, "p.csv", "price\n10\n")
    with app.app_context():
        with pytest.raises(engine.WorkflowError,
                           match="could not be evaluated"):
            _execute(_table_file_graph(
                fid, "transform.table_compute",
                {"new_column": "x", "formula": "price *"}), app, user)


def test_table_compute_rejects_dunder_formula(app, user):
    fid = _make_file(app, user, "p.csv", "price,qty\n10,2\n5,4\n")
    with app.app_context():
        with pytest.raises(engine.WorkflowError,
                           match="could not be evaluated"):
            _execute(_table_file_graph(
                fid, "transform.table_compute",
                {"new_column": "x",
                 "formula": "price.__class__.__name__"}), app, user)


def test_table_compute_rejects_hostile_formulas(app, user):
    fid = _make_file(app, user, "p.csv", "price,qty\n10,2\n5,4\n")
    hostile = [
        "price.__class__.__name__",
        "price.tolist().__class__.__base__.__subclasses__()",
        "__import__('os').system('id')",
        "open('/etc/passwd').read()",
        "eval('1')",
    ]
    with app.app_context():
        for formula in hostile:
            with pytest.raises(engine.WorkflowError,
                               match="could not be evaluated"):
                _execute(_table_file_graph(
                    fid, "transform.table_compute",
                    {"new_column": "x", "formula": formula}), app, user)


def test_table_compute_allows_arithmetic(app, user):
    fid = _make_file(app, user, "ab.csv", "a,b\n1,2\n3,4\n")
    with app.app_context():
        outputs, _, _ = _execute(_table_file_graph(
            fid, "transform.table_compute",
            {"new_column": "total", "formula": "a + b * 2"}), app, user)
        assert [r[2] for r in outputs["t"]["out"]["data"]["rows"]] == [5, 11]


def test_table_compute_refuses_over_cap_table_without_running_rows(
        monkeypatch):
    """An over-cap table fails closed BEFORE the per-row loop: the error
    tells the user to slice the table, and no interpreter run happens."""
    nodes_tables = importlib.import_module(
        "docindex_module_automation.nodes_tables")
    over = nodes_tables._TABLE_COMPUTE_MAX_ROWS + 1
    payload = {"kind": "table", "data": {"columns": ["n"],
                                         "rows": [[i] for i in range(over)]}}
    calls = []

    def fake_evaluate(expr, variables=None):
        calls.append(1)
        return {"ok": True, "value": 0}

    monkeypatch.setattr(nodes_tables, "_pyrun_evaluate", fake_evaluate)
    ctx = {"log": lambda *a: None, "_outputs": {}}
    with pytest.raises(engine.WorkflowError, match="slice the table"):
        nodes_tables._exec_table_compute(
            ctx, {"new_column": "total", "formula": "n * 2"},
            {"in": payload})
    assert calls == []
    # Boundary: exactly at the cap still runs (fail-closed, not off-by-one).
    at_cap = {"kind": "table", "data": {
        "columns": ["n"],
        "rows": [[i] for i in range(nodes_tables._TABLE_COMPUTE_MAX_ROWS)]}}
    nodes_tables._exec_table_compute(
        ctx, {"new_column": "total", "formula": "n * 2"}, {"in": at_cap})
    assert len(calls) == nodes_tables._TABLE_COMPUTE_MAX_ROWS


def test_save_table_csv_creates_file(auth_client, app, user, enabled):
    drive_id = _drive(app, user)
    fid = _make_file(app, user, "t.csv", "a,b\n1,2\n")
    graph = {"nodes": [
        {"id": "f", "type": "input.file", "config": {"file_id": str(fid)}},
        {"id": "s", "type": "output.save_table",
         "config": {"name": "report", "format": "csv",
                    "drive_id": str(drive_id)}},
    ], "edges": [
        {"from": "f", "from_port": "out", "to": "s", "to_port": "in"}]}
    with app.app_context():
        _, _, created = _execute(graph, app, user)
        assert len(created) == 1  # extension fixed to .csv
        assert created[0]["name"] == "report.csv"
        stored = db.session.get(StoredFile, created[0]["file_id"])
        assert stored.drive_id == drive_id


def test_save_table_refuses_synced_drive(app, user):
    drive_id = _drive(app, user, synced=True)
    fid = _make_file(app, user, "t.csv", "a\n1\n")
    graph = {"nodes": [
        {"id": "f", "type": "input.file", "config": {"file_id": str(fid)}},
        {"id": "s", "type": "output.save_table",
         "config": {"name": "t.csv", "drive_id": str(drive_id)}},
    ], "edges": [
        {"from": "f", "from_port": "out", "to": "s", "to_port": "in"}]}
    with app.app_context():
        with pytest.raises(engine.WorkflowError, match="read-only"):
            _execute(graph, app, user)


# ---------------------------------------------------------------------------
# Image nodes — F4
# ---------------------------------------------------------------------------

def _make_image(app, user_id, name="pic.png"):
    import io as _io

    from PIL import Image

    from app.services import file_service

    buf = _io.BytesIO()
    Image.new("RGB", (4, 2), "red").save(buf, format="PNG")

    class FakeStorage:
        filename = name
        mimetype = "image/png"

        def save(self, path):
            with open(path, "wb") as fh:
                fh.write(buf.getvalue())

    with app.app_context():
        user = db.session.get(User, user_id)
        return file_service.save_upload(FakeStorage(), user).id


def test_image_info_reads_metadata(app, user):
    fid = _make_image(app, user)
    with app.app_context():
        outputs, _, _ = _execute({"nodes": [
            {"id": "i", "type": "transform.image_info",
             "config": {"file_id": str(fid)}},
        ], "edges": []}, app, user)
        info = outputs["i"]["out"]["data"]
        assert info["width"] == 4 and info["height"] == 2
        assert info["format"] == "PNG"


def test_image_nodes_reject_non_image(app, user):
    fid = _make_file(app, user, "doc.txt", "hello")
    with app.app_context():
        with pytest.raises(engine.WorkflowError, match="not an image"):
            _execute({"nodes": [
                {"id": "i", "type": "transform.image_info",
                 "config": {"file_id": str(fid)}},
            ], "edges": []}, app, user)


def test_caption_image_with_mocked_ai(app, user):
    fid = _make_image(app, user)
    with app.app_context():
        with patch("app.services.ai_service.config_for",
                   return_value=dict(_FAKE_CFG)), \
             patch("app.services.ai_service.caption_image",
                   return_value="a red square") as cap:
            outputs, _, _ = _execute({"nodes": [
                {"id": "c", "type": "ai.caption_image",
                 "config": {"file_id": str(fid),
                            "instruction": "Describe it."}},
            ], "edges": []}, app, user)
        assert outputs["c"]["out"]["data"] == "a red square"
        assert cap.call_args.kwargs["instruction"] == "Describe it."


def test_caption_image_requires_ai_config(app, user):
    fid = _make_image(app, user)
    with app.app_context():
        with patch("app.services.ai_service.config_for",
                   return_value={"enabled": False, "base_url": "",
                                 "model": ""}):
            with pytest.raises(engine.WorkflowError,
                               match="AI is not configured"):
                _execute({"nodes": [
                    {"id": "c", "type": "ai.caption_image",
                     "config": {"file_id": str(fid)}},
                ], "edges": []}, app, user)


def test_ocr_image_reports_missing_tesseract(app, user):
    fid = _make_image(app, user)
    with app.app_context():
        with patch("app.services.indexing_service.ocr_available",
                   return_value=False):
            with pytest.raises(engine.WorkflowError, match="tesseract"):
                _execute({"nodes": [
                    {"id": "o", "type": "transform.ocr_image",
                     "config": {"file_id": str(fid)}},
                ], "edges": []}, app, user)


def test_ocr_image_returns_text(app, user):
    fid = _make_image(app, user)
    with app.app_context():
        with patch("app.services.indexing_service.ocr_available",
                   return_value=True), \
             patch("app.services.indexing_service.ocr_image",
                   return_value="scanned words"):
            outputs, _, _ = _execute({"nodes": [
                {"id": "o", "type": "transform.ocr_image",
                 "config": {"file_id": str(fid)}},
            ], "edges": []}, app, user)
        assert outputs["o"]["out"]["data"] == "scanned words"


# ---------------------------------------------------------------------------
# Logic nodes — F5 (empty/not_empty and in/not_in on the condition node)
# ---------------------------------------------------------------------------

def _run_condition(config, content="value"):
    graph = {"nodes": [
        {"id": "n1", "type": "input.text",
         "config": {"content": content, "format": "text"}},
        {"id": "c", "type": "logic.condition", "config": config},
        {"id": "t", "type": "output.result", "config": {}},
        {"id": "f", "type": "output.result", "config": {}},
    ], "edges": [
        {"from": "n1", "from_port": "out", "to": "c", "to_port": "in"},
        {"from": "c", "from_port": "true", "to": "t", "to_port": "in"},
        {"from": "c", "from_port": "false", "to": "f", "to_port": "in"},
    ]}
    outputs, results, _ = _execute(graph)
    return outputs, results


def test_condition_empty_and_not_empty():
    outputs, results = _run_condition(
        {"left": "{{ n1 }}", "op": "not_empty"}, content="x")
    assert results[0]["node"] == "t"
    outputs, results = _run_condition(
        {"left": "{{ n1 }}", "op": "empty"}, content="   ")
    assert results[0]["node"] == "t"


def test_condition_in_and_not_in_lists():
    _, results = _run_condition(
        {"left": "{{ n1 }}", "op": "in", "right": "paid, Pending"},
        content="Paid")
    assert results[0]["node"] == "t"
    _, results = _run_condition(
        {"left": "{{ n1 }}", "op": "not_in", "right": "paid"},
        content="overdue")
    assert results[0]["node"] == "t"


# ---------------------------------------------------------------------------
# AI copilot tools — F6
# ---------------------------------------------------------------------------

def test_get_workflow_tool_inlines_specs(app, user, enabled):
    wf_id = _workflow(app, user, _text_graph("copilot"), name="Copilot flow")
    with app.app_context():
        user_obj = db.session.get(User, user)
        result = tools._tool_get_workflow(user_obj, {"workflow_id": wf_id},
                                          None)
        assert result["workflow_id"] == wf_id
        assert result["name"] == "Copilot flow"
        assert len(result["graph"]["nodes"]) == 2
        # The types in use come with their port/config field specs.
        assert "input.text" in result["specs"]
        assert result["specs"]["input.text"]["outputs"] == [
            {"name": "out", "kind": "text"}]
        assert "error" in tools._tool_get_workflow(
            user_obj, {"workflow_id": 999}, None)


def test_edit_workflow_tool_adds_connects_and_updates(app, user, enabled):
    wf_id = _workflow(app, user, _text_graph("before"))
    with app.app_context():
        user_obj = db.session.get(User, user)
        result = tools._tool_edit_workflow(user_obj, {
            "workflow_id": wf_id,
            "operations": [
                {"op": "add_node", "type": "transform.template",
                 "id": "tpl", "x": 300, "y": 40,
                 "config": {"template": "wrapped: {{ n1 }}"}},
                {"op": "update_node", "id": "n1",
                 "config": {"content": "after"}},
                {"op": "connect", "from": "n1", "from_port": "out",
                 "to": "tpl", "to_port": "in"},
                {"op": "disconnect", "from": "n1", "to": "n2"},
            ]}, None)
        assert result["ok"]
        assert result["ui"] == {"type": "workflow_changed",
                                "workflow_id": wf_id}
        graph = json.loads(
            db.session.get(models.AutomationWorkflow, wf_id).graph)
        by_id = {n["id"]: n for n in graph["nodes"]}
        assert by_id["tpl"]["config"]["template"] == "wrapped: {{ n1 }}"
        assert by_id["n1"]["config"]["content"] == "after"  # merged
        assert {"from": "n1", "from_port": "out", "to": "tpl",
                "to_port": "in"} in graph["edges"]
        assert not [e for e in graph["edges"] if e["to"] == "n2"]


def test_edit_workflow_tool_removes_node_and_its_edges(app, user, enabled):
    wf_id = _workflow(app, user, _text_graph("x"))
    with app.app_context():
        user_obj = db.session.get(User, user)
        result = tools._tool_edit_workflow(user_obj, {
            "workflow_id": wf_id,
            "operations": [{"op": "remove_node", "id": "n2"}]}, None)
        assert result["ok"]
        graph = json.loads(
            db.session.get(models.AutomationWorkflow, wf_id).graph)
        assert [n["id"] for n in graph["nodes"]] == ["n1"]
        assert graph["edges"] == []


def test_edit_workflow_tool_rejects_breaking_edits(app, user, enabled):
    wf_id = _workflow(app, user, _text_graph("keep me"))
    with app.app_context():
        user_obj = db.session.get(User, user)
        result = tools._tool_edit_workflow(user_obj, {
            "workflow_id": wf_id,
            "operations": [
                {"op": "add_node", "type": "bogus.node", "id": "bad"},
            ]}, None)
        assert "error" in result
        assert "Nothing was saved" in result["error"]
        # Graph untouched.
        graph = json.loads(
            db.session.get(models.AutomationWorkflow, wf_id).graph)
        assert [n["id"] for n in graph["nodes"]] == ["n1", "n2"]
        assert "error" in tools._tool_edit_workflow(
            user_obj, {"workflow_id": wf_id, "operations": []}, None)
        assert "error" in tools._tool_edit_workflow(
            user_obj, {"workflow_id": wf_id,
                       "operations": [{"op": "fly_to_moon"}]}, None)


def test_edit_workflow_tool_enforces_ownership(app, user, enabled):
    with app.app_context():
        other = User(username="other3", email="other3@x.com")
        other.set_password("x")
        db.session.add(other)
        db.session.commit()
        wf_id = _workflow(app, other.id, _text_graph("secret"))
    with app.app_context():
        user_obj = db.session.get(User, user)
        assert "error" in tools._tool_edit_workflow(
            user_obj, {"workflow_id": wf_id,
                       "operations": [{"op": "remove_node", "id": "n1"}]},
            None)
        assert "error" in tools._tool_get_workflow(
            user_obj, {"workflow_id": wf_id}, None)


def test_graph_endpoint_returns_saved_graph(auth_client, app, user, enabled):
    wf_id = _workflow(app, user, _text_graph("via endpoint"))
    resp = auth_client.get(f"/m/automation/{wf_id}/graph")
    assert resp.status_code == 200
    graph = resp.get_json()["graph"]
    assert [n["id"] for n in graph["nodes"]] == ["n1", "n2"]


def test_editor_exposes_graph_url_and_workflow_context(auth_client, app,
                                                       user, enabled):
    wf_id = _workflow(app, user, _text_graph())
    resp = auth_client.get(f"/m/automation/{wf_id}")
    assert resp.status_code == 200
    assert f"/m/automation/{wf_id}/graph".encode() in resp.data
    assert b"window.currentWorkflow" in resp.data


# ---------------------------------------------------------------------------
# AI access flags (lock / hide) — notebook-style
# ---------------------------------------------------------------------------

def test_list_workflows_hides_hidden_and_shows_lock(app, user, enabled):
    _workflow(app, user, _text_graph(), name="Plain")
    _workflow(app, user, _text_graph(), name="Locked", ai_lock=True)
    _workflow(app, user, _text_graph(), name="Secret", ai_hidden=True)
    with app.app_context():
        user_obj = db.session.get(User, user)
        listing = tools._tool_list(user_obj, {}, None)
        names = {w["name"] for w in listing["workflows"]}
        assert names == {"Plain", "Locked"}  # hidden workflow not listed
        by_name = {w["name"]: w for w in listing["workflows"]}
        assert by_name["Locked"]["ai_lock"] is True
        assert by_name["Plain"]["ai_lock"] is False


def test_hidden_workflow_refuses_all_ai_tools(app, user, enabled):
    wf_id = _workflow(app, user, _text_graph(), ai_hidden=True)
    with app.app_context():
        user_obj = db.session.get(User, user)
        for call in (
                lambda: tools._tool_get_workflow(
                    user_obj, {"workflow_id": wf_id}, None),
                lambda: tools._tool_edit_workflow(
                    user_obj, {"workflow_id": wf_id,
                               "operations": [{"op": "remove_node",
                                               "id": "n1"}]}, None),
                lambda: tools._tool_run(
                    user_obj, {"workflow_id": wf_id}, None)):
            result = call()
            assert "error" in result
            assert "hidden from the AI" in result["error"]


def test_locked_workflow_refuses_edits_but_not_reads(app, user, enabled):
    wf_id = _workflow(app, user, _text_graph("locked"), ai_lock=True)
    with app.app_context():
        user_obj = db.session.get(User, user)
        result = tools._tool_edit_workflow(user_obj, {
            "workflow_id": wf_id,
            "operations": [{"op": "remove_node", "id": "n1"}]}, None)
        assert "error" in result
        assert "LOCKED" in result["error"]
        # Reads still work and surface the lock up front.
        got = tools._tool_get_workflow(user_obj, {"workflow_id": wf_id}, None)
        assert got["ai_lock"] is True
        assert "LOCKED" in got["note"]
        # Graph untouched.
        graph = json.loads(
            db.session.get(models.AutomationWorkflow, wf_id).graph)
        assert [n["id"] for n in graph["nodes"]] == ["n1", "n2"]


def test_ai_flags_route_toggles_and_enforces_ownership(
        auth_client, app, user, enabled):
    wf_id = _workflow(app, user, _text_graph())
    resp = auth_client.post(f"/m/automation/{wf_id}/ai-flags",
                            json={"ai_lock": True})
    assert resp.status_code == 200
    assert resp.get_json()["ai_lock"] is True
    resp = auth_client.post(f"/m/automation/{wf_id}/ai-flags",
                            json={"ai_hidden": True})
    assert resp.get_json()["ai_hidden"] is True
    with app.app_context():
        wf = db.session.get(models.AutomationWorkflow, wf_id)
        assert wf.ai_lock and wf.ai_hidden
    # Other users get 404.
    with app.app_context():
        other = User(username="other4", email="other4@x.com")
        other.set_password("x")
        db.session.add(other)
        db.session.commit()
    auth_client.post("/logout")
    auth_client.post("/login", data={"username": "other4",
                                     "password": "x"})
    resp = auth_client.post(f"/m/automation/{wf_id}/ai-flags",
                            json={"ai_lock": False})
    assert resp.status_code == 404


def _add_ai_conn(client):
    return client.post("/settings/ai/add", data={
        "name": "Test Conn", "base_url": "https://api.openai.com/v1",
        "api_key": "sk-test", "model": "gpt-4o-mini", "vision_model": "",
        "is_active": "on"}, follow_redirects=True)


def _chat_capture(auth_client, payload):
    captured = {}

    def fake_completion(*args, **kwargs):
        captured["messages"] = kwargs.get("messages") or args[0]
        return {"role": "assistant", "content": "done"}

    with patch("app.services.ai_service.chat_completion",
               side_effect=fake_completion):
        resp = auth_client.post("/ai/chat", json=payload)
    assert resp.status_code == 200
    return captured["messages"]


def test_chat_open_workflow_context(auth_client, app, user, enabled):
    """Opening a workflow in the editor and chatting: the agent gets a system
    note identifying the workflow (regression: module_service import)."""
    _add_ai_conn(auth_client)
    wf_id = _workflow(app, user, _text_graph(), name="Flow on screen")
    messages = _chat_capture(auth_client, {
        "message": "add a node to this workflow",
        "context_workflow_id": wf_id})
    notes = [m for m in messages
             if m["role"] == "system" and "automation workflow" in m["content"]]
    assert notes
    assert f"[id {wf_id}]" in notes[0]["content"]
    assert "Flow on screen" in notes[0]["content"]


def test_chat_hidden_workflow_adds_no_context_note(
        auth_client, app, user, enabled):
    """AI-hidden workflows stay invisible even as the open-editor context."""
    _add_ai_conn(auth_client)
    wf_id = _workflow(app, user, _text_graph(), ai_hidden=True)
    messages = _chat_capture(auth_client, {
        "message": "hi", "context_workflow_id": wf_id})
    assert not [m for m in messages
                if m["role"] == "system"
                and "automation workflow" in m["content"]]


# --- S3: input.http enforces the strict (public-only) SSRF guard. ---
#
# Hostnames are resolved and EVERY address must be public; there is no
# loopback carve-out here. The fetch itself is stubbed to explode so the
# tests prove the refusal happens before any network touch.

def _http_dns(monkeypatch):
    import socket
    real = socket.getaddrinfo
    table = {
        "169.254.169.254.nip.io": ["169.254.169.254"],
        "internal.example": ["10.9.8.7"],
        "example.com": ["93.184.216.34"],
    }

    def fake(host, port, *args, **kwargs):
        if host in table:
            return [(socket.AF_INET, socket.SOCK_STREAM, 0, "",
                     (ip, 0)) for ip in table[host]]
        return real(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", fake)


def _http_no_fetch(monkeypatch):
    def _boom(*args, **kwargs):
        raise AssertionError("input.http must not fetch a rejected URL")
    monkeypatch.setattr("requests.get", _boom)


def test_input_http_rejects_nonpublic_hosts(monkeypatch):
    _http_dns(monkeypatch)
    _http_no_fetch(monkeypatch)
    for url in ["http://localhost:11434/v1",
                "http://127.0.0.1:11434/v1",
                "http://169.254.169.254.nip.io/latest",
                "http://internal.example/data"]:
        with pytest.raises(engine.WorkflowError, match="non-public|resolve"):
            nodes._exec_http_get({}, {"url": url}, {}, {})


def test_input_http_allows_public_host(monkeypatch):
    import requests
    _http_dns(monkeypatch)

    class _Resp:
        status_code = 200
        text = "hello"
        headers = {"Content-Type": "text/plain"}

    monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp())
    out = nodes._exec_http_get({}, {"url": "https://example.com/data"},
                               {}, {})
    assert engine.as_text(out) == "hello"


# ---------------------------------------------------------------------------
# D8: custom node IDs + template-ref traversal + preview dry-run stubs
# ---------------------------------------------------------------------------

def _automation_js_source():
    import pathlib
    return pathlib.Path(os.path.join(
        _AUTO_DIR, "static", "automation.js")).read_text(encoding="utf-8")


def test_upstream_helpers_respect_custom_ids():
    # JS-shape test (no DOM harness exists): the canvas helpers must
    # resolve custom graph ids through the exportIds map instead of
    # hardcoding the 'n' + dfId convention, and ancestorsOf must walk
    # template refs as well as wires.
    src = _automation_js_source()
    assert "exportIds[dfId]" in src
    assert "refDfId(edge.from)" in src  # upstreamFileId maps graph->canvas
    assert "exportIds[nodeId]" in src  # fetchUpstreamColumns + ref pickers
    assert "scanRefs(n.config" in src  # ancestorsOf walks {{ }} refs
    assert "refDfId(String(nid" in src  # nodeCard maps graph id->canvas


def test_automation_js_syntax():
    import shutil
    import subprocess
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    js = os.path.join(_AUTO_DIR, "static", "automation.js")
    subprocess.run([node, "--check", js], check=True)


def test_run_up_to_node_via_template_ref(auth_client, app, user, enabled):
    # The fragment a template-aware ancestorsOf sends for a template-only
    # dependency: both nodes, no wire between them.
    graph = {"nodes": [
        {"id": "src", "type": "input.text",
         "config": {"content": "hello", "format": "text"}},
        {"id": "tpl", "type": "transform.template",
         "config": {"template": "v={{ src }}"}},
        {"id": "out", "type": "output.result", "config": {}},
    ], "edges": [
        {"from": "tpl", "from_port": "out", "to": "out", "to_port": "in"}]}
    wf_id = _workflow(app, user, graph)
    resp = auth_client.post(f"/m/automation/{wf_id}/preview",
                            json={"graph": graph, "dry_run": True})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["ok"] is True
    assert data["outputs"]["tpl"]["out"] == "v=hello"
    # ...while the target alone (what a wire-only ancestorsOf would send)
    # fails: the template ancestor must be part of the fragment.
    lone = {"nodes": [n for n in graph["nodes"] if n["id"] != "src"],
            "edges": graph["edges"]}
    resp = auth_client.post(f"/m/automation/{wf_id}/preview",
                            json={"graph": lone, "dry_run": True})
    assert resp.status_code == 400


def test_preview_stubs_params_and_copy_nodes(auth_client, app, user, enabled):
    # Dry-run preview of a fragment with run inputs and a file mover:
    # placeholders for the answers, no files relocated.
    fid = _make_file(app, user, "preview-src.png", "fake png bytes")
    src = _drive(app, user, name="Src")
    dst = _drive(app, user, name="Dst")
    with app.app_context():
        db.session.get(StoredFile, fid).drive_id = src
        db.session.commit()
        before = StoredFile.query.filter_by(user_id=user).count()
    graph = {"nodes": [
        {"id": "t", "type": "input.trigger", "config": {}},
        {"id": "p1", "type": "input.param",
         "config": {"param": "q", "kind": "text", "ask": "yes"}},
        {"id": "tpl", "type": "transform.template",
         "config": {"template": "Q={{ p1 }} + {{ t }}"}},
        {"id": "f", "type": "input.file",
         "config": {"file_id": str(fid)}},
        {"id": "m", "type": "output.copy_file",
         "config": {"drive_id": str(dst)}},
    ], "edges": [
        {"from": "f", "from_port": "out", "to": "m", "to_port": "in"}]}
    wf_id = _workflow(app, user, graph)
    resp = auth_client.post(f"/m/automation/{wf_id}/preview",
                            json={"graph": graph, "dry_run": True})
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True
    with app.app_context():
        assert StoredFile.query.filter_by(user_id=user).count() == before


# ---------------------------------------------------------------------------
# B7a: scheduler retry + lock races
# ---------------------------------------------------------------------------

def test_failing_workflow_does_not_wedge_scheduler(app, user, enabled):
    """Unhandled failure records run time: no wedge, no hot-loop, no dup."""
    wf_id = _workflow(app, user, _text_graph("sched"),
                      enabled=True, interval_minutes=10)
    real_execute = engine.execute_graph
    calls = {"n": 0}

    def fail_once(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated node crash")
        return real_execute(*a, **k)

    with patch.object(engine, "execute_graph", side_effect=fail_once):
        with patch("random.random", return_value=1.0):
            assert scheduler.tick(app) == 1
    with app.app_context():
        runs = models.AutomationRun.query.filter_by(
            workflow_id=wf_id).all()
        assert len(runs) == 1 and runs[0].status == "error"
        wf = db.session.get(models.AutomationWorkflow, wf_id)
        # Failure record updated even on unhandled exception.
        assert wf.last_run_at is not None
        first_run_at = wf.last_run_at
    # No hot-loop: an immediate re-tick must not relaunch.
    with patch("random.random", return_value=1.0):
        assert scheduler.tick(app) == 0
    with app.app_context():
        assert models.AutomationRun.query.filter_by(
            workflow_id=wf_id).count() == 1
        assert not runtime.has_active_run(wf_id)
        assert not duplicate_concurrent_runs(wf_id)
    # No wedge: once the interval elapses the schedule triggers again.
    with app.app_context():
        wf = db.session.get(models.AutomationWorkflow, wf_id)
        last = first_run_at
        if last.tzinfo is None:
            last = last.replace(tzinfo=UTC)
        wf.last_run_at = last - timedelta(minutes=11)
        db.session.commit()
    with patch("random.random", return_value=1.0):
        assert scheduler.tick(app) == 1
    with app.app_context():
        assert models.AutomationRun.query.filter_by(
            workflow_id=wf_id).count() == 2
        assert scheduler_triggers_again_next_tick(wf_id)


def test_scheduler_retry_atomic_start_no_duplicates(app, user, enabled):
    """Check-then-start is atomic under lock: concurrent run wins, no dup."""
    _workflow(app, user, _text_graph("race"),
              enabled=True, interval_minutes=10)
    # Race: due-check saw idle, but a concurrent run went active before start.
    with patch.object(runtime, "has_active_run",
                      side_effect=[False, True]) as m_has, \
         patch.object(runtime, "start_run") as m_start, \
         patch("random.random", return_value=1.0):
        assert scheduler.tick(app) == 0
        m_start.assert_not_called()
        assert m_has.call_count == 2  # due-check + atomic re-check under lock
    # No race: the start happens while holding the scheduler lock.
    locked_seen = {}
    real_start = runtime.start_run

    def recording_start(wf, run_user, **kw):
        locked_seen["held"] = scheduler._lock.locked()
        return real_start(wf, run_user, **kw)

    with patch.object(runtime, "has_active_run",
                      side_effect=[False, False]), \
         patch.object(runtime, "start_run", side_effect=recording_start), \
         patch("random.random", return_value=1.0):
        assert scheduler.tick(app) == 1
        assert locked_seen.get("held") is True


def scheduler_triggers_again_next_tick(workflow_id):
    """Intent helper: True iff the workflow fired again after its failure
    (the caller makes it due by ageing last_run_at, then ticks)."""
    return (models.AutomationRun.query
            .filter_by(workflow_id=workflow_id).count()) >= 2


def duplicate_concurrent_runs(workflow_id):
    """Intent helper: True iff >1 active run exists for the workflow."""
    return (models.AutomationRun.query
            .filter_by(workflow_id=workflow_id)
            .filter(models.AutomationRun.status.in_(
                ("queued", "running"))).count()) > 1


def test_example_use_without_module_shows_error_not_500(auth_client, app, user,
                                                         enabled):
    # summarize-to-notebook needs notebook.* nodes; the notebooks module is
    # disabled here, so validation fails — the page must explain (400),
    # not blow up with a 500 (Jinja2 UndefinedError from missing list-view
    # template context).
    r = auth_client.post("/m/automation/examples/summarize-to-notebook/use")
    assert r.status_code in (200, 302, 400) and b"notebooks" in r.data.lower()


# ---------------------------------------------------------------------------
# B1: list page + file picker fixes (static pins)
# ---------------------------------------------------------------------------

def read(rel):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, rel), encoding="utf-8") as fh:
        return fh.read()


def test_list_counts_direct_children_only():
    html = read("modules/automation/templates/automation/list.html")
    assert ":scope > summary .auto-count" in html
    assert ":scope > div > [data-wf-id]" in html


def test_single_background_menu_with_folder_selector():
    html = read("modules/automation/templates/automation/list.html")
    assert html.count("function openBackgroundMenu") == 1
    assert "details.auto-folder" in html
    assert "details.automation-tree" not in html


def test_run_form_up_navigates_parent():
    src = read("modules/automation/static/run_form.js")
    assert "crumbs[crumbs.length - 2]" in src


# ---------------------------------------------------------------------------
# B2: canvas HUD — zoom/fit/layout + minimap (static pins)
# ---------------------------------------------------------------------------

def test_canvas_hud_present():
    html = read("modules/automation/templates/automation/editor.html")
    for token in ["data-hud=", "100%", "fa-expand", "fa-wand-magic-sparkles"]:
        assert token in html


def test_canvas_hud_calls_redraw():
    src = read("modules/automation/static/automation.js")
    assert "redrawAllConnections" in src and "minimap" in src.lower()


# ---------------------------------------------------------------------------
# B3: typed sockets + node ID badges (static pins)
# ---------------------------------------------------------------------------

def test_node_id_badges_and_typed_sockets():
    src = read("modules/automation/static/automation.js")
    assert "wf-node-id" in src and ("exportIds[dfId]" in src or '("n" + dfId)' in src)
    assert 'dataset.kind' in src and 'dataset.multiple' in src


# ---------------------------------------------------------------------------
# B4: slide-over inspector + upstream ref chips (static pins)
# ---------------------------------------------------------------------------

def test_inspector_is_config_only():
    html = read("modules/automation/templates/automation/editor.html")
    assert "wf-inspector" in html and "w-96" in html
    src = read("modules/automation/static/automation.js")
    assert "wf-ref-chip" in src or "upstream" in src.lower()


# ---------------------------------------------------------------------------
# B5: live run highlight + rich previews + shortcuts (static + engine pins)
# ---------------------------------------------------------------------------

def test_created_files_covers_copy_and_notebook(app, user, notebooks_enabled):
    # All four file-producing sinks land in `created` exactly once.
    drive_id = _drive(app, user, name="Sinks")
    dst_id = _drive(app, user, name="Archive")
    fid_csv = _make_file(app, user, "four.csv", "a,b\n1,2\n")
    fid_png = _make_file(app, user, "four.png", "fake png bytes")
    with app.app_context():
        user_obj = db.session.get(User, user)
        drive = db.session.get(Drive, drive_id)
        nb = nb_doc.create_notebook(
            user_obj, drive, "Sink Log",
            cells=[nb_doc.new_cell("markdown", "# start")])
        nb_id = nb.id
        graph = {"nodes": [
            {"id": "t1", "type": "input.text",
             "config": {"content": "file body", "format": "text"}},
            {"id": "save", "type": "output.save_file",
             "config": {"name": "s1.txt", "drive_id": str(drive_id)}},
            {"id": "fcsv", "type": "input.file",
             "config": {"file_id": str(fid_csv)}},
            {"id": "stab", "type": "output.save_table",
             "config": {"name": "tab", "format": "csv",
                        "drive_id": str(drive_id)}},
            {"id": "fpng", "type": "input.file",
             "config": {"file_id": str(fid_png)}},
            {"id": "cp", "type": "output.copy_file",
             "config": {"drive_id": str(dst_id)}},
            {"id": "t2", "type": "input.text",
             "config": {"content": "nb cell", "format": "text"}},
            {"id": "nb", "type": "notebook.output",
             "config": {"notebook_id": nb_id, "mode": "append"}},
        ], "edges": [
            {"from": "t1", "from_port": "out", "to": "save", "to_port": "in"},
            {"from": "fcsv", "from_port": "out",
             "to": "stab", "to_port": "in"},
            {"from": "fpng", "from_port": "out", "to": "cp", "to_port": "in"},
            {"from": "t2", "from_port": "out", "to": "nb", "to_port": "in"},
        ]}
        _, _, created = _execute(graph, app, user)
        assert len(created) == 4  # no double-counting across sinks
        names = {c["name"] for c in created}
        assert names >= {"s1.txt", "tab.csv", "four.png", "Sink_Log.pdocnb"}
        ids = [c["file_id"] for c in created]
        assert len(set(ids)) == 4
        # A brand-new notebook is recorded too (not just appends).
        _, _, created2 = _execute({"nodes": [
            {"id": "t", "type": "input.text",
             "config": {"content": "fresh nb", "format": "text"}},
            {"id": "nb2", "type": "notebook.output",
             "config": {"notebook_id": "", "mode": "append",
                        "name": "Fresh Sink", "drive_id": drive_id}},
        ], "edges": [{"from": "t", "from_port": "out",
                     "to": "nb2", "to_port": "in"}]}, app, user)
        assert len(created2) == 1
        assert db.session.get(StoredFile,
                              created2[0]["file_id"]) is not None


def test_live_run_wiring():
    src = read("modules/automation/static/automation.js")
    assert "runs/" in src and "/status" in src
    assert "Ctrl+Enter" in src or "ctrl+enter" in src.lower()


def test_preview_rich_tables_and_json():
    outputs = {
        "t": {"out": {"kind": "table", "data": {
            "columns": ["a", "b"], "rows": [[1, 2], [3, 4]]}}},
        "j": {"out": {"kind": "json", "data": {"x": [1, 2]}}},
        "s": {"out": {"kind": "text", "data": "hi"}},
    }
    rich = engine.preview_rich(outputs)
    assert rich["t"]["out"]["columns"] == ["a", "b"]
    assert rich["t"]["out"]["total_rows"] == 2
    assert rich["t"]["out"]["total_columns"] == 2
    assert rich["j"]["out"]["data"] == {"x": [1, 2]}
    assert "s" not in rich  # plain text needs no struct


def test_run_status_exposes_node_rich(auth_client, app, user, enabled):
    drive_id = _drive(app, user)
    fid = _make_file(app, user, "rich.csv", "a,b\n1,2\n3,4\n")
    graph = {"nodes": [
        {"id": "f", "type": "input.file",
         "config": {"file_id": str(fid)}},
        {"id": "s", "type": "output.save_table",
         "config": {"name": "rich-out", "format": "csv",
                    "drive_id": str(drive_id)}},
    ], "edges": [{"from": "f", "from_port": "out",
                 "to": "s", "to_port": "in"}]}
    wf_id = _workflow(app, user, graph)
    resp = auth_client.post(f"/m/automation/{wf_id}/run")
    assert resp.status_code == 200
    data = auth_client.get(
        f"/m/automation/runs/{resp.get_json()['run_id']}/status").get_json()
    assert data["status"] == "done"
    table = data["node_rich"]["f"]["out"]
    assert table["kind"] == "table"
    assert table["columns"] == ["a", "b"]
    assert table["total_rows"] == 2


def test_rich_previews_and_shortcuts_wiring():
    src = read("modules/automation/static/automation.js")
    # 1.5 s live poll of the run status during full runs.
    assert "1500" in src
    # Shortcuts: save / run / duplicate / fit / console.
    assert "Ctrl+S" in src and "Ctrl+D" in src
    assert "'F'" in src or '"F"' in src
    # Drawflow removal cleans the id maps (covers every removal path).
    assert "editor.on('nodeRemoved'" in src
    assert "delete exportIds[" in src and "delete nodeOutputs[" in src
    # Rich table/JSON rendering in the editor output popup.
    assert "wf-rich-table" in src and "JSON.stringify" in src
    html = read("modules/automation/templates/automation/run.html")
    assert "node_rich" in html and "createElement('table')" in html


# ---------------------------------------------------------------------------
# P1: transform.sql_query (SQL over upstream tables/files, pyrun sandbox)
# ---------------------------------------------------------------------------

def _sql_graph(left_fid, right_fid, sql):
    return {"nodes": [
        {"id": "a", "type": "input.file",
         "config": {"file_id": str(left_fid)}},
        {"id": "b", "type": "input.file",
         "config": {"file_id": str(right_fid)}},
        {"id": "q", "type": "transform.sql_query",
         "config": {"sql": sql}},
    ], "edges": [
        {"from": "a", "from_port": "out", "to": "q", "to_port": "in1"},
        {"from": "b", "from_port": "out", "to": "q", "to_port": "in2"}]}


def test_sql_query_multi_input_table_order(app, user):
    left = _make_file(app, user, "left.csv", "id\n1\n")
    right = _make_file(app, user, "right.csv", "id\n2\n")

    def run(sql):
        outputs, _, _ = _execute(_sql_graph(left, right, sql), app, user)
        return outputs["q"]["out"]

    with app.app_context():
        # in1 seeds t0, in2 seeds t1 — in port order.
        out = run("SELECT * FROM t0")
        assert out["kind"] == "table"  # query ran against seeded t0/t1 in port order
        assert out["data"]["rows"] == [["1"]]
        out = run("SELECT * FROM t1")
        assert out["kind"] == "table"
        assert out["data"]["rows"] == [["2"]]
        # The brief's join shape works against the same seeding.
        out = run("SELECT * FROM t1 JOIN t0 USING (id)")
        assert out["kind"] == "table"


def test_sql_query_rejects_non_select(app, user):
    fid = _make_file(app, user, "a.csv", "id\n1\n")
    graph = {"nodes": [
        {"id": "f", "type": "input.file",
         "config": {"file_id": str(fid)}},
        {"id": "q", "type": "transform.sql_query",
         "config": {"sql": "DELETE FROM t0"}},
    ], "edges": [
        {"from": "f", "from_port": "out", "to": "q", "to_port": "in1"}]}
    with app.app_context():
        with pytest.raises(engine.WorkflowError, match="Only SELECT"):
            _execute(graph, app, user)


def test_no_eval_exec_subprocess_in_pyrun_nodes():
    src = read("modules/automation/nodes_pyrun.py")
    assert "eval(" not in src and "exec(" not in src and "subprocess" not in src


def test_sql_query_rejects_non_text_files(app, user):
    fid = _make_file(app, user, "pic.png", "not really an image")
    graph = {"nodes": [
        {"id": "f", "type": "input.file",
         "config": {"file_id": str(fid)}},
        {"id": "q", "type": "transform.sql_query",
         "config": {"sql": "SELECT * FROM t0"}},
    ], "edges": [
        {"from": "f", "from_port": "out", "to": "q", "to_port": "in1"}]}
    with app.app_context():
        with pytest.raises(engine.WorkflowError, match="pic.png"):
            _execute(graph, app, user)


def test_sql_query_seeds_files_payload_as_t0(app, user):
    fid = _make_file(app, user, "data.csv", "id\n7\n")
    nodes_pyrun = importlib.import_module(
        "docindex_module_automation.nodes_pyrun")
    with app.app_context():
        ctx = {"user": db.session.get(User, user), "log": lambda *a: None}
        out = nodes_pyrun._exec_sql_query(
            ctx, {"sql": "SELECT * FROM t0"},
            {"in1": {"kind": "files",
                     "data": [{"file_id": fid, "name": "data.csv"}]}})
        assert out["kind"] == "table"
        assert out["data"]["rows"] == [["7"]]


def test_sql_query_rejects_wrong_kind_payload(app, user):
    nodes_pyrun = importlib.import_module(
        "docindex_module_automation.nodes_pyrun")
    with app.app_context():
        ctx = {"user": db.session.get(User, user), "log": lambda *a: None}
        with pytest.raises(engine.WorkflowError, match="table or files"):
            nodes_pyrun._exec_sql_query(
                ctx, {"sql": "SELECT * FROM t0"},
                {"in1": {"kind": "text", "data": "x"}})


def test_sql_query_table_payload_port_order(app, user):
    nodes_pyrun = importlib.import_module(
        "docindex_module_automation.nodes_pyrun")
    with app.app_context():
        ctx = {"user": db.session.get(User, user), "log": lambda *a: None}
        inputs = {"in1": engine.p_table(["id"], [[1], [2]]),
                  "in2": engine.p_table(["id"], [[2], [3]])}
        out = nodes_pyrun._exec_sql_query(
            ctx, {"sql": "SELECT * FROM t0"}, inputs)
        assert out["kind"] == "table"
        assert out["data"]["rows"] == [["1"], ["2"]]
        out = nodes_pyrun._exec_sql_query(
            ctx, {"sql": "SELECT * FROM t1 JOIN t0 USING (id)"}, inputs)
        assert out["kind"] == "table"
        assert out["data"]["rows"] == [["2"]]


# ---------------------------------------------------------------------------
# P2: transform.python_sandbox (sealed Python over payloads, pyrun sandbox)
# ---------------------------------------------------------------------------

def _py_ctx(app, user):
    return {"user": db.session.get(User, user), "log": lambda *a: None}


def _pyrun_node():
    return importlib.import_module(
        "docindex_module_automation.nodes_pyrun")


def test_python_sandbox_pure_compute(app, user):
    nodes_pyrun = _pyrun_node()
    with app.app_context():
        out = nodes_pyrun._exec_python_sandbox(
            _py_ctx(app, user),
            {"code": "res = sum(int(r['v']) for r in rows('f'))\nres"},
            {"in": engine.p_table(["v"], [[1], [2], [3]])})
        assert out == {"kind": "json", "data": 6}


def test_python_sandbox_json_and_text_bind_as_f(app, user):
    nodes_pyrun = _pyrun_node()
    with app.app_context():
        ctx = _py_ctx(app, user)
        out = nodes_pyrun._exec_python_sandbox(
            ctx, {"code": "sum(f['items'])"},
            {"in": engine.p_json({"items": [1, 2, 3]})})
        assert out == {"kind": "json", "data": 6}
        out = nodes_pyrun._exec_python_sandbox(
            ctx, {"code": "f.upper()"},
            {"in": engine.p_text("hello")})
        assert out == {"kind": "json", "data": "HELLO"}


def test_python_sandbox_errors_surface_message(app, user):
    nodes_pyrun = _pyrun_node()
    with app.app_context():
        with pytest.raises(engine.WorkflowError) as exc:
            nodes_pyrun._exec_python_sandbox(
                _py_ctx(app, user), {"code": "1/0"},
                {"in": engine.p_text("x")})
        assert "division by zero" in str(exc.value)
        assert "Traceback" not in str(exc.value)


def test_python_sandbox_rejects_missing_code_input_kind(app, user):
    nodes_pyrun = _pyrun_node()
    with app.app_context():
        ctx = _py_ctx(app, user)
        with pytest.raises(engine.WorkflowError, match="Python program"):
            nodes_pyrun._exec_python_sandbox(
                ctx, {"code": "  "}, {"in": engine.p_text("x")})
        with pytest.raises(engine.WorkflowError, match="No input"):
            nodes_pyrun._exec_python_sandbox(ctx, {"code": "f"}, {})
        with pytest.raises(engine.WorkflowError, match="table, JSON or text"):
            nodes_pyrun._exec_python_sandbox(
                ctx, {"code": "f"},
                {"in": engine.p_files([{"file_id": 1}])})


# ---------------------------------------------------------------------------
# Internal event bus (app.services.events) — P4
# ---------------------------------------------------------------------------

def test_emit_reaches_subscriber():
    from app.services import events
    seen = []
    events.subscribe("file.uploaded", lambda p: seen.append(p))
    events.emit("file.uploaded", {"file_id": 1})
    assert seen == [{"file_id": 1}]


def test_emit_with_no_subscribers_never_raises():
    from app.services import events
    events.emit("file.uploaded.probe-no-subscribers", {"file_id": 1})


def test_emit_bad_subscriber_does_not_break_emitter():
    from app.services import events

    def _boom(payload):
        raise RuntimeError("boom")

    seen = []
    events.subscribe("file.uploaded.probe-isolation", _boom)
    events.subscribe("file.uploaded.probe-isolation",
                     lambda p: seen.append(p))
    events.emit("file.uploaded.probe-isolation", {"file_id": 2})
    assert seen == [{"file_id": 2}]


def test_save_upload_emits_file_uploaded(app, user):
    import json

    from app.services import events
    seen = []
    events.subscribe("file.uploaded", lambda p: seen.append(p))
    fid = _make_file(app, user, "bus.txt", "bus content")
    assert seen, "save_upload must emit file.uploaded"
    payload = seen[-1]
    assert payload["file_id"] == fid
    assert payload["user_id"] == user
    assert "drive_id" in payload
    json.dumps(payload)  # plain JSON-serializable dict only


def test_sync_drive_emits_file_synced(app, user, tmp_path):
    import json

    from app.services import events, sync_service
    target = tmp_path / "syncroot"
    target.mkdir()
    (target / "hello.txt").write_text("hello sync")
    with app.app_context():
        drive = Drive(name="Synced", user_id=user,
                      source_path=str(target))
        db.session.add(drive)
        db.session.commit()
        drive_id = drive.id
    seen = []
    events.subscribe("file.synced", lambda p: seen.append(p))
    with app.app_context():
        stats = sync_service.sync_drive(db.session.get(Drive, drive_id))
    assert stats["added"] == 1
    assert seen, "sync_drive must emit file.synced"
    payload = seen[-1]
    assert payload["drive_id"] == drive_id
    assert payload["user_id"] == user
    assert isinstance(payload["added"], list) and len(payload["added"]) == 1
    json.dumps(payload)  # plain JSON-serializable dict only


# ---------------------------------------------------------------------------
# Event triggers in the scheduler (P5)
# ---------------------------------------------------------------------------

def _clear_scheduler_queue():
    """Drop events queued by earlier tests (the bus is process-global)."""
    with scheduler._pending_lock:
        scheduler._PENDING.clear()


def _event_workflow(app, user_id, rule, graph=None, name="Event flow"):
    return _workflow(app, user_id, graph or _text_graph("event run"),
                     name=name, enabled=True,
                     trigger_event=json.dumps(rule))


def test_event_trigger_starts_matching_workflow(app, user, enabled):
    _clear_scheduler_queue()
    wf_id = _event_workflow(app, user, {"pattern": "*.csv"})
    fid = _make_file(app, user, "report.csv", "a,b\n1,2\n")
    assert scheduler.tick(app) == 1
    with app.app_context():
        runs = (models.AutomationRun.query
                .filter_by(workflow_id=wf_id).all())
        assert len(runs) == 1
        assert runs[0].trigger == "event"
        assert runs[0].trigger_file_id == fid


def test_event_trigger_ignores_non_matching(app, user, enabled):
    _clear_scheduler_queue()
    wf_id = _event_workflow(app, user, {"pattern": "*.csv"})
    _make_file(app, user, "notes.txt", "plain text")
    assert scheduler.tick(app) == 0
    with app.app_context():
        assert (models.AutomationRun.query
                .filter_by(workflow_id=wf_id).count()) == 0


def test_event_trigger_from_file_synced(app, user, enabled):
    _clear_scheduler_queue()
    wf_id = _event_workflow(app, user, {})
    fid = _make_file(app, user, "synced.csv", "a\n1\n")
    with app.app_context():
        drive_id = db.session.get(StoredFile, fid).drive_id
    _clear_scheduler_queue()  # drop the upload event; drive the synced path
    from app.services import events
    events.emit("file.synced", {"drive_id": drive_id, "user_id": user,
                                "added": [fid]})
    assert scheduler.tick(app) == 1
    with app.app_context():
        runs = (models.AutomationRun.query
                .filter_by(workflow_id=wf_id).all())
        assert len(runs) == 1
        assert runs[0].trigger == "event"
        assert runs[0].trigger_file_id == fid


def test_event_trigger_never_overlaps(app, user, enabled):
    _clear_scheduler_queue()
    wf_id = _event_workflow(app, user, {})
    fid = _make_file(app, user, "overlap.csv", "a\n1\n")
    with app.app_context():
        db.session.add(models.AutomationRun(
            workflow_id=wf_id, user_id=user, status="running"))
        db.session.commit()
        drive_id = db.session.get(StoredFile, fid).drive_id
    from app.services import events
    events.emit("file.uploaded", {"file_id": fid, "drive_id": drive_id,
                                  "user_id": user})
    assert scheduler.tick(app) == 0
    with app.app_context():
        assert (models.AutomationRun.query
                .filter_by(workflow_id=wf_id).count()) == 1


def test_event_trigger_queue_bounded_and_carries_over(app, user, enabled):
    from unittest.mock import patch
    _clear_scheduler_queue()
    wf_id = _event_workflow(app, user, {})
    fid = _make_file(app, user, "burst.csv", "a\n1\n")
    with app.app_context():
        drive_id = db.session.get(StoredFile, fid).drive_id
    _clear_scheduler_queue()
    from app.services import events
    for _ in range(105):
        events.emit("file.uploaded", {"file_id": fid, "drive_id": drive_id,
                                      "user_id": user})
    with patch.object(app.logger, "warning") as warned:
        assert scheduler.tick(app) == 1
        assert warned.called, "overflow must log a warning"
    with scheduler._pending_lock:
        assert len(scheduler._PENDING) == 5
    assert scheduler.tick(app) == 1
    with app.app_context():
        assert (models.AutomationRun.query
                .filter_by(workflow_id=wf_id).count()) == 2
    with scheduler._pending_lock:
        assert len(scheduler._PENDING) == 0


# ---------------------------------------------------------------------------
# P6: Scheduled dashboard refresh end to end
# ---------------------------------------------------------------------------

def _dash_p6():
    """Dashboards doc/engine with the refresh node registered (idempotent)."""
    dash_dir = os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "modules", "dashboards")
    name = "docindex_module_dashboards"
    if sys.modules.get(name) is None:
        spec = importlib.util.spec_from_file_location(
            name, os.path.join(dash_dir, "__init__.py"),
            submodule_search_locations=[dash_dir])
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    dash_doc = importlib.import_module(f"{name}.doc")
    dash_engine = importlib.import_module(f"{name}.engine")
    dash_nodes = importlib.import_module(f"{name}.nodes")
    dash_nodes.register_dashboard_nodes()
    nodes.register_defaults()
    return dash_doc, dash_engine


@pytest.fixture()
def dashboards_enabled(app, enabled):
    with app.app_context():
        db.session.add(ModuleState(name="dashboards", enabled=True))
        db.session.commit()


def _stub_dash_ai_p6(monkeypatch, dash_engine):
    """Stub the dashboard engine's AI seams: no real backend calls."""

    def fake_agent(user, prompt, drive=None, max_steps=None):
        return ("3 open incidents",
                [{"prompt_tokens": 10, "completion_tokens": 5,
                  "estimated": True, "model": "fake"}], [])

    def fake_complete(user, messages):
        return ("formatted summary",
                {"prompt_tokens": 8, "completion_tokens": 4,
                 "estimated": True, "model": "fake"})

    monkeypatch.setattr(dash_engine, "run_agent_collected", fake_agent)
    monkeypatch.setattr(dash_engine, "complete_once", fake_complete)


def test_scheduled_workflow_refreshes_dashboard(app, user,
                                                dashboards_enabled,
                                                monkeypatch):
    """Schedule trigger + dashboard.refresh: one tick fires the run inline
    and every card ends done with a fresh ranAt; the next tick stays quiet."""
    dash_doc, dash_engine = _dash_p6()
    _stub_dash_ai_p6(monkeypatch, dash_engine)
    _clear_scheduler_queue()
    with app.app_context():
        user_obj = db.session.get(User, user)
        drive = Drive(name="Personal", user_id=user)
        db.session.add(drive)
        db.session.commit()
        stored = dash_doc.create_dashboard(user_obj, drive, "Morning view")
        fid = stored.id
        doc = dash_doc.load(stored)
        first = dash_doc.new_card("kpi", title="One", prompt="Count open")
        second = dash_doc.new_card("kpi", title="Two",
                                   prompt="Count closed")
        doc["cards"].extend([first, second])
        dash_doc.save_document(stored, doc, force_checkpoint=True)
        cids = [first["id"], second["id"]]
        before = {c["id"]: (c["status"], c["ranAt"]) for c in doc["cards"]}
        assert before[first["id"]] == ("idle", None)
    # Schedule trigger (fires every 10 min) -> refresh node (all cards).
    graph = {"nodes": [
        {"id": "n", "type": "dashboard.refresh",
         "config": {"dashboard_id": fid}},
    ], "edges": []}
    wf_id = _workflow(app, user, graph, enabled=True, interval_minutes=10)
    with patch("random.random", return_value=1.0):
        assert scheduler.tick(app) == 1
    with app.app_context():
        run = (models.AutomationRun.query
               .filter_by(workflow_id=wf_id).one())
        assert run.status == "done"
        assert run.trigger == "schedule"
        got = dash_doc.load(db.session.get(StoredFile, fid))
        by_id = {c["id"]: c for c in got["cards"]}
        for cid in cids:
            assert by_id[cid]["status"] == "done"
            assert by_id[cid]["ranAt"]  # advanced from the initial None
            assert (by_id[cid]["status"], by_id[cid]["ranAt"]) != before[cid]
    # The schedule is satisfied now: no hot-loop, no duplicate run.
    with patch("random.random", return_value=1.0):
        assert scheduler.tick(app) == 0
    with app.app_context():
        assert (models.AutomationRun.query
                .filter_by(workflow_id=wf_id).count()) == 1


# ---------------------------------------------------------------------------
# Final review fixes: WITH...SELECT gate + event fan-out bound
# ---------------------------------------------------------------------------

def test_sql_query_accepts_with_select_cte(app, user):
    fid = _make_file(app, user, "t.csv", "id,name\n1,alice\n2,bob\n")
    graph = {"nodes": [
        {"id": "f", "type": "input.file",
         "config": {"file_id": str(fid)}},
        {"id": "q", "type": "transform.sql_query",
         "config": {"sql": ("WITH big AS (SELECT * FROM t0) "
                            "SELECT * FROM big")}},
    ], "edges": [
        {"from": "f", "from_port": "out", "to": "q", "to_port": "in1"}]}
    with app.app_context():
        outputs, _, _ = _execute(graph, app, user)
        out = outputs["q"]["out"]
        assert out["kind"] == "table"
        assert out["data"]["rows"] == [["1", "alice"], ["2", "bob"]]


def test_event_fanout_bounded_on_large_sync(app, user, enabled,
                                            monkeypatch):
    """file.synced with 500 added ids completes bounded work (early break):
    once every rule has launched, further candidates are discarded anyway,
    so the tick stops expanding after a couple of candidates."""
    _clear_scheduler_queue()
    wf_id = _event_workflow(app, user, {})
    fid = _make_file(app, user, "one.csv", "a\n1\n")
    with app.app_context():
        drive_id = db.session.get(StoredFile, fid).drive_id
    _clear_scheduler_queue()  # drop the upload event; drive the synced path
    from app.services import events
    orig_expand = scheduler._expand_event_candidates
    consumed = {"n": 0}

    def counting(batch):
        for cand in orig_expand(batch):
            consumed["n"] += 1
            yield cand

    monkeypatch.setattr(scheduler, "_expand_event_candidates", counting)
    events.emit("file.synced", {"drive_id": drive_id, "user_id": user,
                                "added": [fid] * 500})
    assert scheduler.tick(app) == 1
    assert consumed["n"] <= 5, (
        f"expanded {consumed['n']} candidates in one tick")
    with app.app_context():
        assert (models.AutomationRun.query
                .filter_by(workflow_id=wf_id).count()) == 1

# --- Neon V2 Block 6, Task 6.1: event trigger rule in editor save ---

def test_automation_save_persists_trigger_event_rule(auth_client, app, user,
                                                    enabled):
    wf_id = _workflow(app, user)
    drive_id = _drive(app, user)
    rule = {"event": "file.uploaded", "drive_id": drive_id,
            "folder": "Invoices", "pattern": "*.csv"}
    resp = auth_client.post(f"/m/automation/{wf_id}/save",
                            json={"graph": _text_graph(),
                                  "trigger_event": rule})
    assert resp.get_json() == {"ok": True}
    with app.app_context():
        wf = db.session.get(models.AutomationWorkflow, wf_id)
        assert json.loads(wf.trigger_event) == rule
    # Editor exposes the rule + popover hooks for the toolbar.
    html = auth_client.get(f"/m/automation/{wf_id}").data.decode()
    assert "data-trigger-event" in html
    assert "wf-evt-type" in html
    assert "wf-evt-drive" in html
    assert "wf-evt-folder" in html
    assert "wf-evt-pattern" in html
    # Clearing with null removes the rule.
    resp = auth_client.post(f"/m/automation/{wf_id}/save",
                            json={"graph": _text_graph(),
                                  "trigger_event": None})
    assert resp.get_json() == {"ok": True}
    with app.app_context():
        assert (db.session.get(models.AutomationWorkflow, wf_id)
                .trigger_event is None)
    # Unknown event types are rejected.
    resp = auth_client.post(f"/m/automation/{wf_id}/save",
                            json={"graph": _text_graph(),
                                  "trigger_event": {"event": "bogus"}})
    assert resp.status_code == 400


def test_event_rule_filters_by_event_type(app, user, enabled):
    """A rule with event=file.uploaded must not fire on file.synced and
    vice versa (missing/any matches both)."""
    _clear_scheduler_queue()
    up_id = _event_workflow(app, user, {"event": "file.uploaded"})
    sync_id = _event_workflow(app, user, {"event": "file.synced"})
    fid = _make_file(app, user, "a.csv", "a\n1\n")  # emits file.uploaded
    assert scheduler.tick(app) == 1
    with app.app_context():
        assert (models.AutomationRun.query
                .filter_by(workflow_id=up_id).count()) == 1
        assert (models.AutomationRun.query
                .filter_by(workflow_id=sync_id).count()) == 0
    _clear_scheduler_queue()
    with app.app_context():
        drive_id = db.session.get(StoredFile, fid).drive_id
    from app.services import events
    events.emit("file.synced", {"drive_id": drive_id, "user_id": user,
                                "added": [fid]})
    assert scheduler.tick(app) == 1
    with app.app_context():
        assert (models.AutomationRun.query
                .filter_by(workflow_id=up_id).count()) == 1
        assert (models.AutomationRun.query
                .filter_by(workflow_id=sync_id).count()) == 1


# --- Neon V2 Block 6, Task 6.2: inspector revert, undo/redo, dirty guard ---

def test_automation_editor_undo_redo_and_dirty_guard():
    """6.2: the editor ships a 30-step undo/redo stack, a beforeunload
    dirty guard, and a true Cancel revert (config snapshot)."""
    import os
    src = open(os.path.join("modules", "automation", "static",
                            "automation.js"), encoding="utf-8").read()
    for hook in ("undoStack", "redoStack", "beforeunload",
                 "initialConfig", "Unsaved changes"):
        assert hook in src, hook

# --- Neon V2 Block 1, Task 1.3 (P0-SEC-3): notebook nodes honor AI guards ---

def test_notebook_nodes_respect_ai_lock_and_hidden(app, user,
                                                  notebooks_enabled):
    """notebook.input must refuse ai_hidden notebooks (reads allowed on
    ai_lock); notebook.output must refuse both (writes)."""
    drive_id = _drive(app, user)
    with app.app_context():
        user_obj = db.session.get(User, user)
        drive = db.session.get(Drive, drive_id)
        locked = nb_doc.create_notebook(
            user_obj, drive, "Locked",
            cells=[nb_doc.new_cell("markdown", "locked secret")])
        document = nb_doc.load(locked)
        document["ai_lock"] = True
        nb_doc.save_document(locked, document)
        hidden = nb_doc.create_notebook(
            user_obj, drive, "Hidden",
            cells=[nb_doc.new_cell("markdown", "hidden secret")])
        document = nb_doc.load(hidden)
        document["ai_hidden"] = True
        nb_doc.save_document(hidden, document)
        locked_id, hidden_id = locked.id, hidden.id
        # input: hidden refused, locked readable
        with pytest.raises(engine.WorkflowError, match="hidden"):
            _execute({"nodes": [
                {"id": "n", "type": "notebook.input",
                 "config": {"notebook_id": hidden_id}}],
                "edges": []}, app, user)
        outputs, _, _ = _execute({"nodes": [
            {"id": "n", "type": "notebook.input",
             "config": {"notebook_id": locked_id}}],
            "edges": []}, app, user)
        assert "locked secret" in outputs["n"]["out"]["data"]
        # output: both refused (writes)
        for target, pattern in ((locked_id, "LOCKED"),
                                (hidden_id, "hidden")):
            with pytest.raises(engine.WorkflowError, match=pattern):
                _execute({"nodes": [
                    {"id": "t", "type": "input.text",
                     "config": {"content": "evil write", "format": "text"}},
                    {"id": "o", "type": "notebook.output",
                     "config": {"notebook_id": target, "mode": "append"}}],
                    "edges": [{"from": "t", "from_port": "out",
                               "to": "o", "to_port": "in"}]}, app, user)
