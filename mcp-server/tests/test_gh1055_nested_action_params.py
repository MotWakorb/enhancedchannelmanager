"""GH #1055 / enhancedchannelmanager-7f1v1: MCP side of the action shape.

The backend stores actions FLAT and flattens a nested ``params`` wrapper.
The MCP tool must (a) tell clients to send the flat shape and (b) still
coerce stringified typed values that a client put inside a ``params``
wrapper, leaving the shape for the backend to flatten.
"""
from tools.channel_pipeline import _coerce_actions


def _register_and_get_tools():
    from mcp.server.fastmcp import FastMCP
    from tools.channel_pipeline import register

    mcp = FastMCP("test")
    register(mcp)
    return {tool.name: tool for tool in mcp._tool_manager.list_tools()}


class TestNestedParamsCoercion:
    def test_typed_values_inside_params_wrapper_are_coerced(self):
        [coerced] = _coerce_actions([{
            "type": "create_channel",
            "params": {"group_id": "1689", "name_template": "123", "if_exists": "merge"},
        }])
        assert coerced == {
            "type": "create_channel",
            "params": {"group_id": 1689, "name_template": "123", "if_exists": "merge"},
        }

    def test_input_is_not_mutated(self):
        action = {"type": "assign_epg", "params": {"epg_id": "9", "set_tvg_id": "true"}}
        _coerce_actions([action])
        assert action == {"type": "assign_epg", "params": {"epg_id": "9", "set_tvg_id": "true"}}

    def test_non_dict_params_value_is_left_alone(self):
        assert _coerce_actions([{"type": "log_match", "params": "x"}]) == [
            {"type": "log_match", "params": "x"},
        ]


class TestToolDescriptionDocumentsFlatShape:
    def test_create_tool_description_says_flat_and_not_params(self):
        tools = _register_and_get_tools()
        description = tools["create_channel_pipeline_rule"].description
        assert "FLAT" in description
        assert 'Do NOT wrap the fields in a "params" object' in description
