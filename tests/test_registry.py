import time

from code02.tools_registry import (
    Permission, ResultStatus, Tool, ToolRegistry, validate_arguments,
)


def _tool(**kw):
    defaults = dict(
        name="demo", description="demo tool",
        parameters={"type": "object",
                    "properties": {"x": {"type": "integer"}}, "required": ["x"]},
        permission=Permission.SAFE, func=lambda x: f"x={x}",
    )
    defaults.update(kw)
    return Tool(**defaults)


def test_validate_missing_and_unknown():
    tool = _tool()
    assert validate_arguments(tool, {}) == "missing required argument: x"
    assert validate_arguments(tool, {"x": 1, "y": 2}) == "unknown argument: y"
    assert validate_arguments(tool, {"x": "no"}) == "argument 'x' must be integer"
    assert validate_arguments(tool, {"x": 3}) is None


def test_safe_tool_runs_and_logs():
    logged = []
    reg = ToolRegistry(tools=[_tool()], log_action=lambda **kw: logged.append(kw))
    result = reg.execute_result("demo", {"x": 7})
    assert result.status == ResultStatus.DONE
    assert "x=7" in result.message
    assert logged and logged[0]["tool"] == "demo"


def test_blocked_tool_never_runs():
    reg = ToolRegistry(tools=[_tool(permission=Permission.BLOCKED,
                                    func=lambda x: (_ for _ in ()).throw(AssertionError()))])
    result = reg.execute_result("demo", {"x": 1})
    assert result.status == ResultStatus.FAILED
    assert "Blocked" in result.message


def test_confirm_denied_allows_nothing():
    reg = ToolRegistry(tools=[_tool(permission=Permission.CONFIRM)], confirmer=lambda p: False)
    result = reg.execute_result("demo", {"x": 1})
    assert result.status == ResultStatus.FAILED
    assert "Cancelled" in result.message


def test_confirm_approved_runs():
    reg = ToolRegistry(tools=[_tool(permission=Permission.CONFIRM)], confirmer=lambda p: True)
    assert reg.execute_result("demo", {"x": 2}).status == ResultStatus.DONE


def test_unknown_tool_fails_honestly():
    reg = ToolRegistry(tools=[_tool()])
    result = reg.execute_result("nope", {})
    assert result.status == ResultStatus.FAILED
    assert "Unknown tool" in result.message


def test_timeout_is_reported():
    def slow(x):
        time.sleep(0.4)
        return "late"

    reg = ToolRegistry(tools=[_tool(func=slow, timeout=0.05)])
    result = reg.execute_result("demo", {"x": 1})
    assert result.status == ResultStatus.FAILED
    assert "timed out" in result.message


def test_redaction_hides_values_in_log():
    logged = []
    tool = _tool(redact_arguments=("x",))
    reg = ToolRegistry(tools=[tool], log_action=lambda **kw: logged.append(kw))
    reg.execute_result("demo", {"x": 42})
    assert logged[0]["arguments"]["x"] == "[redacted]"
