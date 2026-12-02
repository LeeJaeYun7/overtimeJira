import asyncio
import json
from types import SimpleNamespace

import pytest
from botocore.exceptions import ResponseStreamingError

from harness import owl_jira


def _sse(value):
    return f"data: {json.dumps(value, ensure_ascii=False)}"


def test_assistant_text_ignores_string_events_and_uses_final_message():
    lines = [
        _sse({"event": {"contentBlockDelta": {"delta": {"text": "streamed"}}}}),
        _sse("debug string"),
        _sse({"message": {"role": "assistant", "content": [{"text": "final"}]}}),
    ]

    assert owl_jira._assistant_text(lines) == "final"


def test_search_issues_parses_fenced_json_and_normalizes(monkeypatch):
    response = """```json
{"tickets":[{"key":"OWL-7","summary":"Example","status":"To Do"}]}
```"""

    async def fake_invoke(prompt):
        assert "labels = overnight" in prompt
        return response

    monkeypatch.setattr(owl_jira, "invoke_async", fake_invoke)

    tickets = asyncio.run(owl_jira.search_issues("labels = overnight"))

    assert tickets == [{
        "key": "OWL-7",
        "summary": "Example",
        "status": "To Do",
        "priority": "",
        "type": "",
        "assignee": "",
        "estimate_hours": None,
        "description": "",
        "acceptance_criteria": [],
        "comments": [],
        "repo": None,
    }]


def test_search_issues_accepts_empty_result(monkeypatch):
    async def fake_invoke(prompt):
        return '{"tickets":[]}'

    monkeypatch.setattr(owl_jira, "invoke_async", fake_invoke)

    assert asyncio.run(owl_jira.search_issues("project = OWL")) == []


def test_dashboard_search_requests_only_the_list_without_issue_details(monkeypatch):
    async def fake_invoke(prompt):
        assert "get_issue를 호출하지 마세요" in prompt
        assert "검색된 각 이슈는 get_issue로 상세 조회" not in prompt
        return '{"tickets":[{"key":"OWL-16","summary":"new ticket"}]}'

    monkeypatch.setattr(owl_jira, "invoke_async", fake_invoke)
    result = asyncio.run(owl_jira.search_issues("project = OWL", include_details=False))
    assert result[0]["key"] == "OWL-16"


def _runtime_client(monkeypatch, body):
    calls = []

    def invoke(**kwargs):
        calls.append(kwargs)
        return {
            "statusCode": 200, "response": body,
            "ResponseMetadata": {"RequestId": "test-request"},
        }

    monkeypatch.setattr("boto3.client", lambda *args, **kwargs: SimpleNamespace(
        invoke_agent_runtime=invoke,
    ))
    return calls


def test_broken_stream_rejects_even_complete_looking_partial_result(monkeypatch):
    class BrokenBody:
        closed = False

        def iter_lines(self, **kwargs):
            yield _sse({"message": {"role": "assistant", "content": [
                {"text": '{"tickets":[{"key":"OWL-1"}]}'}
            ]}})
            raise ResponseStreamingError(error="Connection broken: IncompleteRead")

        def close(self):
            self.closed = True

    body = BrokenBody()
    _runtime_client(monkeypatch, body)
    with pytest.raises(owl_jira.OwlJiraStreamError, match="request_id=test-request") as exc:
        owl_jira.invoke("read only")
    assert isinstance(exc.value.__cause__, ResponseStreamingError)
    assert body.closed


def test_successful_stream_closes_response_and_sets_json_content_type(monkeypatch):
    class Body:
        closed = False

        def iter_lines(self, **kwargs):
            yield _sse({"message": {"role": "assistant", "content": [
                {"text": '{"tickets":[]}'}
            ]}})

        def close(self):
            self.closed = True

    body = Body()
    calls = _runtime_client(monkeypatch, body)
    assert owl_jira.invoke("read only") == '{"tickets":[]}'
    assert calls[0]["contentType"] == "application/json"
    assert body.closed


def test_get_issue_reads_original_fields_without_a_prompt(monkeypatch):
    class Body:
        closed = False

        def iter_lines(self, **kwargs):
            yield _sse({"jira_issue": {"key": "OWL-12", "fields": {
                "summary": "original", "description": "## 완료 조건\n- 그대로 보존",
            }}}).encode()

        def close(self):
            self.closed = True

    body = Body()
    calls = _runtime_client(monkeypatch, body)
    result = asyncio.run(owl_jira.get_issue("OWL-12"))
    assert json.loads(calls[0]["payload"]) == {"operation": "read_issue", "issue_key": "OWL-12"}
    assert result["description"] == "## 완료 조건\n- 그대로 보존"
    assert result["acceptance_criteria"] == ["그대로 보존"]
    assert body.closed


def test_raw_issue_rejects_a_different_ticket(monkeypatch):
    monkeypatch.setattr(owl_jira, "_invoke_payload", lambda *args: {"key": "OWL-99", "fields": {}})
    with pytest.raises(owl_jira.OwlJiraError, match="unexpected issue key"):
        asyncio.run(owl_jira.get_issue("OWL-12"))


def test_raw_issue_errors_are_not_interpreted_as_content():
    with pytest.raises(owl_jira.OwlJiraError, match="raw read failed"):
        owl_jira._raw_issue([_sse({"error": "authentication failed"})])


def test_read_only_search_retries_broken_stream_from_scratch(monkeypatch):
    calls = []
    delays = []

    async def fake_invoke(prompt):
        calls.append(prompt)
        if len(calls) < 3:
            raise owl_jira.OwlJiraStreamError("interrupted")
        return '{"tickets":[{"key":"OWL-16"}]}'

    async def fake_sleep(delay):
        delays.append(delay)

    monkeypatch.setattr(owl_jira, "invoke_async", fake_invoke)
    monkeypatch.setattr(owl_jira.asyncio, "sleep", fake_sleep)
    tickets = asyncio.run(owl_jira.search_issues("project = OWL"))
    assert [t["key"] for t in tickets] == ["OWL-16"]
    assert len(calls) == 3
    assert len(set(calls)) == 1
    assert delays == [1, 2]


def test_read_only_search_stops_after_retry_limit(monkeypatch):
    calls = 0

    async def fake_invoke(prompt):
        nonlocal calls
        calls += 1
        raise owl_jira.OwlJiraStreamError("interrupted")

    async def fake_sleep(delay):
        pass

    monkeypatch.setattr(owl_jira, "invoke_async", fake_invoke)
    monkeypatch.setattr(owl_jira.asyncio, "sleep", fake_sleep)
    with pytest.raises(owl_jira.OwlJiraStreamError):
        asyncio.run(owl_jira.search_issues("project = OWL"))
    assert calls == 3


@pytest.mark.parametrize("operation", ["comment", "transition"])
def test_writes_do_not_retry_an_interrupted_response(monkeypatch, operation):
    calls = 0

    async def fake_invoke(prompt):
        nonlocal calls
        calls += 1
        raise owl_jira.OwlJiraStreamError("write may already have succeeded")

    monkeypatch.setattr(owl_jira, "invoke_async", fake_invoke)
    with pytest.raises(owl_jira.OwlJiraStreamError):
        if operation == "comment":
            asyncio.run(owl_jira.add_comment("OWL-1", "example"))
        else:
            asyncio.run(owl_jira.transition_issue("OWL-1", "검토 중"))
    assert calls == 1


def test_search_issues_accepts_agent_empty_result_message(monkeypatch):
    async def fake_invoke(prompt):
        return "검색 결과가 없습니다. 조건에 맞는 이슈가 현재 없습니다."

    monkeypatch.setattr(owl_jira, "invoke_async", fake_invoke)

    assert asyncio.run(owl_jira.search_issues("project = OWL")) == []


def test_transition_issue_matches_workflow_destination_not_issue_text(monkeypatch):
    async def fake_invoke(prompt):
        assert "이슈 설명" in prompt
        assert "destination status" in prompt
        assert "'검토 중'" in prompt
        return json.dumps({
            "changed": True,
            "from_status": "할 일",
            "to_status": "검토 중",
            "available_destinations": ["검토 중", "진행 중", "완료"],
            "reason": "",
        }, ensure_ascii=False)

    monkeypatch.setattr(owl_jira, "invoke_async", fake_invoke)

    result = asyncio.run(owl_jira.transition_issue("OWL-12", "검토 중"))

    assert result == {
        "changed": True,
        "from_status": "할 일",
        "to_status": "검토 중",
        "available_destinations": ["검토 중", "진행 중", "완료"],
        "reason": "",
    }


def test_transition_issue_rejects_unexpected_destination(monkeypatch):
    async def fake_invoke(_prompt):
        return json.dumps({
            "changed": True,
            "from_status": "할 일",
            "to_status": "완료",
            "available_destinations": ["검토 중", "완료"],
            "reason": "",
        }, ensure_ascii=False)

    monkeypatch.setattr(owl_jira, "invoke_async", fake_invoke)

    try:
        asyncio.run(owl_jira.transition_issue("OWL-12", "검토 중"))
    except owl_jira.OwlJiraError as error:
        assert "unexpected destination" in str(error)
    else:
        raise AssertionError("unexpected Jira destination must fail closed")
