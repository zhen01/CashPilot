import json

from cashpilot import load_requirements
from cashpilot.contracts import READ_ONLY_TOOL_NAMES, AgentResult, ReadOnlyTools, TraceEvent


def test_agent_result_is_json_serializable():
    event = TraceEvent(step=1, kind="tool_call", content="checking cash", tool="get_cash_position")
    result = AgentResult(tuple(load_requirements()), (event,), mode="replay")
    payload = json.loads(json.dumps(result.to_dict()))
    assert len(payload["requirements"]) == 5
    assert payload["trace"][0]["tool"] == "get_cash_position"


def test_read_only_tool_names_match_protocol():
    assert set(READ_ONLY_TOOL_NAMES) == {n for n in vars(ReadOnlyTools) if n.startswith(("get_", "list_", "read_", "search_"))}
