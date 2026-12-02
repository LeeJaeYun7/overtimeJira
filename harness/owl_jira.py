"""Client helpers for the deployed OWL Jira AgentCore runtime."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import time
import uuid
from typing import Any, Callable, Iterable

DEFAULT_AGENT_ARN = (
    "arn:aws:bedrock-agentcore:ap-northeast-2:008638004710:"
    "runtime/owl_jira_agent-uc4w8y2Bjz"
)
DEFAULT_REGION = "ap-northeast-2"
logger = logging.getLogger(__name__)
SEARCH_STREAM_ATTEMPTS = 3


class OwlJiraError(RuntimeError):
    """Raised when the OWL Jira runtime cannot return a usable response."""


class OwlJiraStreamError(OwlJiraError):
    """An invocation started, but its response could not be read completely."""


def _agent_arn() -> str:
    return os.environ.get("OWL_JIRA_AGENT_ARN", DEFAULT_AGENT_ARN).strip()


def _region() -> str:
    return os.environ.get(
        "OWL_JIRA_REGION",
        os.environ.get("AWS_REGION", os.environ.get("AWS_DEFAULT_REGION", DEFAULT_REGION)),
    ).strip()


def _assistant_text(lines: Iterable[bytes | str]) -> str:
    """Extract the final assistant message from the runtime's SSE response."""
    final = ""
    streamed: list[str] = []

    for raw in lines:
        if not raw:
            continue
        line = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
        if not line.startswith("data: "):
            continue
        try:
            event = json.loads(line[6:])
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue

        message = event.get("message")
        if isinstance(message, dict) and message.get("role") == "assistant":
            final = "".join(
                block.get("text", "")
                for block in message.get("content", [])
                if isinstance(block, dict)
            ).strip()

        nested_event = event.get("event")
        if not isinstance(nested_event, dict):
            continue
        delta = nested_event.get("contentBlockDelta", {}).get("delta", {})
        if isinstance(delta, dict) and isinstance(delta.get("text"), str):
            streamed.append(delta["text"])

    result = final or "".join(streamed).strip()
    if not result:
        raise OwlJiraError("OWL Jira runtime returned no assistant message")
    return result


def invoke(prompt: str) -> str:
    """Invoke the deployed Jira agent using the caller's AWS credentials."""
    return _invoke_payload({"prompt": prompt}, _assistant_text)


def _invoke_payload(payload: dict, decode: Callable) -> Any:
    """Read a complete runtime response before handing it to its consumer."""
    import boto3
    from botocore.config import Config
    from botocore.exceptions import (
        ConnectionClosedError, IncompleteReadError, ReadTimeoutError,
        ResponseStreamingError,
    )

    client = boto3.client(
        "bedrock-agentcore",
        region_name=_region(),
        config=Config(
            read_timeout=30 if payload.get("operation") == "read_issue" else 300,
            connect_timeout=20, retries={"max_attempts": 2},
        ),
    )
    session_id = uuid.uuid4().hex + uuid.uuid4().hex
    started = time.monotonic()
    response = client.invoke_agent_runtime(
        agentRuntimeArn=_agent_arn(),
        runtimeSessionId=session_id,
        qualifier="DEFAULT",
        contentType="application/json",
        payload=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
    )
    body = response["response"]
    request_id = response.get("ResponseMetadata", {}).get("RequestId", "unknown")
    try:
        status = response.get("statusCode", 200)
        if status < 200 or status >= 300:
            raise OwlJiraError(f"OWL Jira runtime returned HTTP {status}")
        return decode(body.iter_lines(chunk_size=1024))
    except (ConnectionClosedError, IncompleteReadError, ReadTimeoutError,
            ResponseStreamingError) as error:
        # Never return accumulated text from a broken stream: even valid-looking
        # JSON may contain only part of the requested ticket list.
        raise OwlJiraStreamError(
            f"OWL Jira response interrupted ({type(error).__name__}); "
            f"request_id={request_id}; session_id={session_id}; "
            f"elapsed={time.monotonic() - started:.1f}s"
        ) from error
    finally:
        body.close()


async def invoke_async(prompt: str) -> str:
    """Run the blocking AWS streaming call without blocking the application loop."""
    return await asyncio.to_thread(invoke, prompt)


def _raw_issue(lines: Iterable[bytes | str]) -> dict:
    result = None
    for raw in lines:
        line = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        if not line.startswith("data:"):
            continue
        try:
            event = json.loads(line[5:].strip())
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if "error" in event:
            raise OwlJiraError(f"OWL Jira raw read failed: {event['error']}")
        if isinstance(event.get("jira_issue"), dict):
            result = event["jira_issue"]
    if result is None or not isinstance(result.get("fields"), dict):
        raise OwlJiraError("OWL Jira returned no original issue fields")
    return result


async def get_issue(key: str) -> dict:
    """Read an original issue through OWL without LLM transcription."""
    from harness.jira_content import ticket_from_issue

    if not re.fullmatch(r"[A-Z][A-Z0-9_]*-[1-9][0-9]*", key):
        raise OwlJiraError("invalid issue key")
    for attempt in range(1, SEARCH_STREAM_ATTEMPTS + 1):
        try:
            issue = await asyncio.to_thread(
                _invoke_payload, {"operation": "read_issue", "issue_key": key}, _raw_issue,
            )
            if issue.get("key") != key:
                raise OwlJiraError("OWL Jira returned an unexpected issue key")
            return ticket_from_issue(issue)
        except OwlJiraStreamError:
            if attempt == SEARCH_STREAM_ATTEMPTS:
                raise
            await asyncio.sleep(2 ** (attempt - 1))


def _json_object(text: str) -> dict[str, Any]:
    """Parse a JSON object, tolerating a Markdown fence or short preamble."""
    candidates = [text.strip()]
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if fenced:
        candidates.insert(0, fenced.group(1))
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        candidates.append(text[start : end + 1])

    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    raise OwlJiraError("OWL Jira response did not contain a JSON object")


def _normalize_ticket(ticket: dict[str, Any]) -> dict[str, Any]:
    """Keep AgentCore results compatible with the immutable ticket snapshot schema."""
    key = str(ticket.get("key", "")).strip()
    if not key:
        raise OwlJiraError("OWL Jira returned a ticket without a key")

    acceptance = ticket.get("acceptance_criteria") or []
    comments = ticket.get("comments") or []
    return {
        "key": key,
        "summary": str(ticket.get("summary") or ""),
        "status": str(ticket.get("status") or ""),
        "priority": str(ticket.get("priority") or ""),
        "type": str(ticket.get("type") or ""),
        "assignee": str(ticket.get("assignee") or ""),
        "estimate_hours": ticket.get("estimate_hours"),
        "description": str(ticket.get("description") or ""),
        "acceptance_criteria": [str(item) for item in acceptance],
        "comments": [str(item) for item in comments],
        "repo": ticket.get("repo"),
    }


async def search_issues(
    jql: str, limit: int = 20, *, include_details: bool = True,
) -> list[dict[str, Any]]:
    """Search Jira through OWL Jira and return normalized issue snapshots."""
    detail_instruction = (
        "검색된 각 이슈는 get_issue로 상세 조회하여 설명, 인수 조건, 저장소 URL과 댓글까지 포함하세요."
        if include_details else
        "대시보드 목록용 요청입니다. search_issues 검색 결과만 사용하세요. "
        "get_issue를 호출하지 마세요. 설명과 댓글을 생성하거나 복사하지 마세요. "
        "검색 결과에 없는 필드는 빈 문자열, null 또는 빈 배열로 두세요."
    )
    prompt = f"""\
읽기 전용 요청입니다. Jira를 절대 수정하지 마세요.
다음 JQL로 최대 {limit}개 이슈를 검색하세요:
{jql}

{detail_instruction}
답변은 설명이나 Markdown 없이 반드시 아래 형태의 유효한 JSON 객체 하나만 반환하세요.
{{"tickets":[{{"key":"OWL-1","summary":"","status":"","priority":"","type":"","assignee":"","estimate_hours":null,"description":"","acceptance_criteria":[],"comments":[],"repo":null}}]}}
검색 결과가 없으면 {{"tickets":[]}}를 반환하세요.
"""
    # SDK retries cover the HTTP call, not later consumption of StreamingBody.
    # Only repeat this read-only operation; writes may already have succeeded.
    for attempt in range(1, SEARCH_STREAM_ATTEMPTS + 1):
        try:
            response = await invoke_async(prompt)
            break
        except OwlJiraStreamError as error:
            if attempt == SEARCH_STREAM_ATTEMPTS:
                raise
            logger.warning(
                "OWL Jira read-only search stream interrupted; retry %s/%s: %s",
                attempt + 1, SEARCH_STREAM_ATTEMPTS, error,
            )
            await asyncio.sleep(2 ** (attempt - 1))
    try:
        payload = _json_object(response)
    except OwlJiraError:
        if "검색 결과가 없" in response or "이슈가 현재 없" in response:
            return []
        raise
    tickets = payload.get("tickets")
    if not isinstance(tickets, list):
        raise OwlJiraError("OWL Jira response is missing the tickets array")
    return [_normalize_ticket(ticket) for ticket in tickets if isinstance(ticket, dict)]


async def add_comment(issue_key: str, text: str) -> str:
    """Add an explicit automation result comment to one Jira issue."""
    return await invoke_async(
        f"{issue_key} 이슈에 다음 내용을 그대로 댓글로 추가해 주세요:\n{text}"
    )


async def transition_issue(issue_key: str, to_status: str) -> dict[str, Any]:
    """Transition one issue by matching the destination in its Jira workflow."""
    response = await invoke_async(
        f"""\
{issue_key} Jira 이슈의 상태를 '{to_status}'(으)로 변경하세요.

이 요청은 Jira 워크플로 상태 전이 명령입니다. 이슈 설명, 인수 조건, 댓글에 등장하는
업무 도메인의 상태명은 무시하세요.

1. Jira에서 현재 이슈의 실제 가능한 상태 전이를 조회하세요.
2. 전이 액션의 표시 이름이 아니라 목적지 상태(destination status)의 이름을
   '{to_status}'과 정확히 비교하세요. 전후 공백만 무시합니다.
3. 일치하는 목적지가 있으면 반드시 그 전이를 실행하고, 이슈를 다시 조회해
   현재 상태가 '{to_status}'인지 검증하세요.
4. 일치하는 목적지가 없을 때만 변경하지 마세요.

설명이나 Markdown 없이 반드시 다음 형태의 JSON 객체 하나만 반환하세요.
{{"changed":true,"from_status":"할 일","to_status":"{to_status}","available_destinations":["{to_status}"],"reason":""}}
변경하지 못했다면 changed는 false, to_status는 현재 상태,
available_destinations는 실제로 조회한 목적지 상태 이름 목록, reason은 실패 이유로 작성하세요.
"""
    )
    payload = _json_object(response)
    if not isinstance(payload.get("changed"), bool):
        raise OwlJiraError("OWL Jira transition response is missing changed boolean")

    destinations = payload.get("available_destinations", [])
    if not isinstance(destinations, list):
        raise OwlJiraError("OWL Jira transition response has invalid destinations")

    result = {
        "changed": payload["changed"],
        "from_status": str(payload.get("from_status") or "").strip(),
        "to_status": str(payload.get("to_status") or "").strip(),
        "available_destinations": [str(item).strip() for item in destinations],
        "reason": str(payload.get("reason") or "").strip(),
    }
    if result["changed"] and result["to_status"] != to_status.strip():
        raise OwlJiraError(
            "OWL Jira reported a transition to an unexpected destination: "
            f"{result['to_status']!r}"
        )
    return result


def main() -> int:
    """Small CLI used by the shell scheduler and deployment diagnostics."""
    parser = argparse.ArgumentParser(description="Call the OWL Jira AgentCore runtime")
    subparsers = parser.add_subparsers(dest="command", required=True)

    search_parser = subparsers.add_parser("search")
    search_parser.add_argument("--jql", required=True)
    search_parser.add_argument("--limit", type=int, default=20)

    comment_parser = subparsers.add_parser("comment")
    comment_parser.add_argument("issue_key")
    comment_parser.add_argument("text")

    transition_parser = subparsers.add_parser("transition")
    transition_parser.add_argument("issue_key")
    transition_parser.add_argument("to_status")

    args = parser.parse_args()
    if args.command == "search":
        tickets = asyncio.run(search_issues(args.jql, args.limit))
        print(json.dumps({"tickets": tickets}, ensure_ascii=False))
    elif args.command == "comment":
        print(asyncio.run(add_comment(args.issue_key, args.text)))
    else:
        print(json.dumps(
            asyncio.run(transition_issue(args.issue_key, args.to_status)),
            ensure_ascii=False,
        ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
