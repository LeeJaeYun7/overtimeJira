import asyncio
import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace


def runtime(monkeypatch):
    calls = []

    class App:
        def entrypoint(self, fn):
            return fn

    class Agent:
        def __init__(self, **kwargs):
            pass

        async def stream_async(self, prompt):
            calls.append(("model", prompt))
            yield {"message": "legacy reply"}

    async def get_issue(key):
        calls.append(("read", key))
        return {"key": key, "fields": {"description": "unchanged original"}}

    for name, attributes in {
        "bedrock_agentcore": {},
        "bedrock_agentcore.runtime": {"BedrockAgentCoreApp": App},
        "strands": {"Agent": Agent, "tool": lambda fn: fn},
        "strands.models": {"BedrockModel": lambda **kwargs: None},
        "jira_agent": {"jira_get_issue": get_issue},
    }.items():
        module = ModuleType(name)
        module.__dict__.update(attributes)
        monkeypatch.setitem(sys.modules, name, module)
    path = Path(__file__).parents[1] / "deploy/aws/owl_jira_agent/agent_runtime.py"
    spec = importlib.util.spec_from_file_location("raw_runtime_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return SimpleNamespace(module=module, calls=calls)


def collect(module, payload):
    async def run():
        return [event async for event in module.invoke(payload)]
    return asyncio.run(run())


def test_raw_issue_operation_does_not_call_the_model(monkeypatch):
    r = runtime(monkeypatch)
    events = collect(r.module, {"operation": "read_issue", "issue_key": "OWL-12"})
    assert events == [{"jira_issue": {"key": "OWL-12", "fields": {"description": "unchanged original"}}}]
    assert r.calls == [("read", "OWL-12")]


def test_invalid_and_unsupported_operations_do_not_execute_tools(monkeypatch):
    r = runtime(monkeypatch)
    for payload in ({"operation": "read_issue", "issue_key": "../OWL-12"},
                    {"operation": "create_issue", "issue_key": "OWL-12"}):
        assert "error" in collect(r.module, payload)[0]
    assert r.calls == []


def test_legacy_prompt_invocations_remain_supported(monkeypatch):
    r = runtime(monkeypatch)
    assert collect(r.module, {"prompt": "existing request"}) == [{"message": "legacy reply"}]
    assert r.calls == [("model", "existing request")]
