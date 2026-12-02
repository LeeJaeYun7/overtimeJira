"""
AgentCore Runtime 진입점 — Strands LLM agent가 Jira tool을 호출.
jira_agent.py의 함수(토큰은 Secrets Manager에서 자동 refresh)를 @tool로 노출.

로컬 테스트:
    AWS_PROFILE=devcraft .venv/bin/python agent_runtime.py
배포:
    agentcore configure -e agent_runtime.py
    agentcore launch
    agentcore invoke '{"prompt": "OWL-1 티켓 읽고 요약해줘"}'
"""
from bedrock_agentcore.runtime import BedrockAgentCoreApp
from strands import Agent, tool
from strands.models import BedrockModel

import re

import jira_agent  # 토큰 자동 관리 + Jira 호출부 (그대로 재사용)

MODEL_ID = "global.anthropic.claude-sonnet-4-5-20250929-v1:0"  # 서울 ap-northeast-2 ACTIVE

app = BedrockAgentCoreApp()


# ---- Jira 함수를 LLM tool로 노출 (async 그대로 — Runtime 이벤트 루프를 공유) ----
@tool
async def get_issue(issue_key: str) -> dict:
    """Jira 이슈를 읽는다. issue_key 예: 'OWL-1'. 요약·상태·설명 등 필드 전체 반환."""
    return await jira_agent.jira_get_issue(issue_key)


@tool
async def search_issues(jql: str, max_results: int = 20) -> dict:
    """JQL로 여러 이슈를 검색한다. 예: 'project = OWL AND status = "할 일"'.
    매일 기준에 맞는 티켓을 긁을 때 사용. 각 이슈의 key·summary·status·issuetype·assignee·labels 반환."""
    return await jira_agent.jira_search_jql(jql, max_results)


@tool
async def add_comment(issue_key: str, text: str) -> dict:
    """Jira 이슈에 댓글을 단다. text는 일반 텍스트(줄바꿈=문단)."""
    return await jira_agent.jira_add_comment(issue_key, text)


@tool
async def transition_issue(issue_key: str, transition_id: str) -> dict:
    """Jira 이슈 상태를 전이한다. transition_id는 워크플로 전이 ID 문자열."""
    return await jira_agent.jira_transition(issue_key, transition_id)


@tool
async def create_issue(project_key: str, summary: str, body: str, issue_type: str = "작업") -> dict:
    """프로젝트에 이슈를 생성한다. 예: project_key='OWL'. body는 일반 텍스트."""
    return await jira_agent.jira_create_issue(project_key, summary, body, issue_type)


SYSTEM_PROMPT = (
    "너는 Jira를 다루는 어시스턴트다. 사용자의 요청을 읽고 알맞은 tool을 호출해라. "
    "이슈를 읽을 땐 get_issue, 여러 이슈를 JQL로 검색할 땐 search_issues, "
    "댓글은 add_comment, 상태변경은 transition_issue, "
    "생성은 create_issue를 쓴다. 결과는 한국어로 간결히 요약해 답한다. "
    "쓰기 작업(댓글·상태변경·생성)은 요청이 명확할 때만 실행한다."
)

agent = Agent(
    model=BedrockModel(model_id=MODEL_ID, region_name="ap-northeast-2"),
    system_prompt=SYSTEM_PROMPT,
    tools=[get_issue, search_issues, add_comment, transition_issue, create_issue],
)


@app.entrypoint
async def invoke(payload: dict):
    """payload 예: {"prompt": "OWL-1 티켓 읽고 요약해줘"}
    스트리밍(async generator)으로 응답 — 공식 샘플대로 stream_async 이벤트를 그대로 yield.
    (event["data"]만 거르면 Runtime이 기대하는 스트림 프레임이 깨져 RuntimeClientError가 난다.)
    """
    if payload.get("operation") == "read_issue":
        issue_key = payload.get("issue_key", "")
        if not isinstance(issue_key, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]*-[1-9][0-9]*", issue_key):
            yield {"error": "invalid issue key"}
            return
        # Keep OAuth and Jira access inside OWL; the UI needs the original data,
        # not a model-generated transcription of the description and comments.
        yield {"jira_issue": await jira_agent.jira_get_issue(issue_key)}
        return
    if payload.get("operation"):
        yield {"error": "unsupported read operation"}
        return
    prompt = payload.get("prompt", "")
    async for event in agent.stream_async(prompt):
        yield event


if __name__ == "__main__":
    import sys

    # 컨테이너(배포)에서는 HTTP 서버를 띄워 /invocations 를 서빙해야 한다.
    # app.run() 없이 _smoke만 돌면 서버가 안 떠 60초 초기화 실패 → RuntimeClientError.
    # 로컬 눈 확인은 'local' 인자로만 분기.
    if len(sys.argv) > 1 and sys.argv[1] == "local":
        import asyncio

        async def _smoke():
            # Strands가 토큰을 stdout에 echo하므로 data 조각을 직접 print하면
            # echo와 겹쳐 2번 나온다. 최종 result 메시지만 1회 출력.
            final = ""
            async for event in invoke({"prompt": "OWL-1 티켓 읽고 한 줄로 요약해줘"}):
                if isinstance(event, dict) and "result" in event:
                    msg = event["result"].message
                    final = "".join(
                        block.get("text", "") for block in msg.get("content", [])
                    )
            print(f"\n--- 최종 ---\n{final}")

        asyncio.run(_smoke())
    else:
        app.run()
