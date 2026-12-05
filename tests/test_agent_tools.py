import json

import pytest

from cashpilot.agent import TOOL_SCHEMAS, ToolDispatcher
from cashpilot.contracts import READ_ONLY_TOOL_NAMES
from test_agent_support import make_env


def test_schemas_cover_exactly_the_read_only_tools():
    assert tuple(s["function"]["name"] for s in TOOL_SCHEMAS) == READ_ONLY_TOOL_NAMES
    for schema in TOOL_SCHEMAS:
        params = schema["function"]["parameters"]
        assert schema["type"] == "function" and params["additionalProperties"] is False
        assert set(params["required"]) == set(params["properties"])
    json.dumps(TOOL_SCHEMAS)


def test_dispatcher_calls_tools(tmp_path):
    _, tools = make_env(tmp_path)
    d = ToolDispatcher(tools)
    assert d.call("get_cash_position")["cash_cents"] == 2_500_000
    assert d.call("read_document", '{"document_id": "cloud_contract.md"}')["document_id"] == "cloud_contract.md"
    assert d.call("search_documents", {"query": "LATE PAYMENT"})
    assert json.loads(d.call_json("get_ledger")) == []


@pytest.mark.parametrize("name,args", [
    ("execute", {}), ("plan", {}), ("__class__", {}), ("engine", {}), ("reset", {}),
    ("read_document", {}), ("read_document", {"document_id": 1}), ("read_document", {"document_id": "a", "x": "b"}),
    ("get_cash_position", {"x": "y"}), ("read_document", "not json"), ("read_document", "[1]"),
])
def test_dispatcher_rejects_forbidden_or_bad_calls(tmp_path, name, args):
    _, tools = make_env(tmp_path)
    d = ToolDispatcher(tools)
    with pytest.raises(ValueError):
        d.call(name, args)
    assert "error" in json.loads(d.call_json(name, args))


def test_tool_errors_are_returned_as_data(tmp_path):
    _, tools = make_env(tmp_path)
    out = json.loads(ToolDispatcher(tools).call_json("read_document", {"document_id": "../seed.json"}))
    assert "ValidationError" in out["error"]
