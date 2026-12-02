"""야근하는 Jira — 하네스 대시보드 (port 3000)"""
import asyncio
import json
import os
import shutil
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import AsyncGenerator, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import FastAPI, BackgroundTasks, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from sse_starlette.sse import EventSourceResponse

from harness import owl_jira
from harness import sqs_transport
from harness import run_logs
from harness.pr_generator import create_pr_for_key
from harness.ticket_store import load_cached_tickets, load_ticket

ROOT = Path(__file__).parent.parent
STATE_DIR = ROOT / "state"
STATE_DIR.mkdir(exist_ok=True)
QUEUE_FILE = STATE_DIR / "overnight-queue.json"
LOG_FILE = STATE_DIR / "harness.log"
CODEX_JSONL_STREAM_LIMIT = 16 * 1024 * 1024
CODEX_SANDBOX_LOCAL_BIND_ERROR = "sandbox_local_bind"
CODEX_RATE_LIMIT_ERROR = "rate_limit"

try:
    APP_TIMEZONE = ZoneInfo(os.environ.get("APP_TIMEZONE", "Asia/Seoul"))
except ZoneInfoNotFoundError:
    APP_TIMEZONE = timezone(timedelta(hours=9), name="KST")

app = FastAPI(title="야근하는 Jira 하네스")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

# ── 인메모리 실행 상태 ─────────────────────────────────────────────────────────
run_state: dict = {}   # key → {status, started_at, ended_at, verdict, pr_url}
run_queue: list = []   # 순서 보존
log_buffer: list = []  # SSE 브로드캐스트용
system_log_buffer: list[str] = []
_log_listeners: list[Callable[[str], None]] = []

# AWS 대시보드는 Jira를 읽되 브라우저의 5초 폴링마다 AgentCore를 호출하지 않는다.
_jira_ticket_cache: list[dict] = []
_jira_ticket_cache_initialized = False
_jira_ticket_cache_refreshed_at = 0.0
_jira_ticket_refresh_task: asyncio.Task | None = None
_jira_ticket_detail_tasks: dict[str, asyncio.Task] = {}


def _append_log_line(line: str, *, key: str | None = None, run_id: str | None = None) -> None:
    """Store a fully formatted log line and broadcast it to dashboard clients."""
    print(line, flush=True)
    log_buffer.append(line)
    identity = (key, run_id) if key and run_id else run_logs.current_run.get()
    if identity:
        try:
            run_logs.append(STATE_DIR, *identity, line)
        except (ValueError, TypeError):
            pass
    else:
        system_log_buffer.append(line)
    with open(LOG_FILE, "a") as f:
        f.write(line + "\n")


def add_log_listener(listener: Callable[[str], None]) -> None:
    if listener not in _log_listeners:
        _log_listeners.append(listener)


def remove_log_listener(listener: Callable[[str], None]) -> None:
    if listener in _log_listeners:
        _log_listeners.remove(listener)


def _now() -> datetime:
    """Return an aware timestamp in the dashboard's configured timezone."""
    return datetime.now(APP_TIMEZONE)


def _log(msg: str):
    ts = _now().strftime("%H:%M:%S")
    line = f"[{ts}] {msg}"
    _append_log_line(line)
    for listener in list(_log_listeners):
        listener(line)


def _uses_local_sqs_worker() -> bool:
    return os.environ.get("EXECUTION_BACKEND", "direct").strip().lower() == "sqs-local"


async def _apply_remote_event(payload: dict) -> None:
    event_type = payload.get("type")
    key = str(payload.get("ticket_key", "")).strip()
    run_id = str(payload.get("run_id", "")).strip()
    if not key or not run_id:
        return

    current = run_state.get(key)
    if current and current.get("run_id") not in (None, run_id):
        return
    if event_type == "log" and isinstance(payload.get("line"), str):
        _append_log_line(payload["line"], key=key, run_id=run_id)
    elif event_type == "state" and isinstance(payload.get("state"), dict):
        state = dict(payload["state"])
        state["run_id"] = run_id
        run_state[key] = state
        _persist_run_state()


async def _consume_remote_events() -> None:
    _, event_url = sqs_transport.require_queue_urls()
    while True:
        try:
            messages = await sqs_transport.receive_json(
                event_url,
                max_messages=10,
                wait_seconds=20,
                visibility_timeout=60,
            )
            for message in messages:
                if isinstance(message.get("payload"), dict):
                    await _apply_remote_event(message["payload"])
                await sqs_transport.delete_message(event_url, message["receipt_handle"])
        except asyncio.CancelledError:
            raise
        except Exception as error:
            _log(f"원격 worker 이벤트 수신 실패: {error}")
            await asyncio.sleep(5)


# ── 티켓 로딩 ─────────────────────────────────────────────────────────────────
def _attach_loop_status(t: dict) -> dict:
    key = t["key"]
    state_path = STATE_DIR / f"loop-state-{key}.json"
    fallback_path = STATE_DIR / "loop-state.json"
    if state_path.exists():
        with open(state_path) as f:
            s = json.load(f)
        t["loop_status"] = s.get("final_verify", "")
        t["total_tests"] = s.get("total_tests", 0)
    elif fallback_path.exists():
        with open(fallback_path) as f:
            s = json.load(f)
        if s.get("ticket") == key:
            t["loop_status"] = s.get("final_verify", "")
            t["total_tests"] = s.get("total_tests", 0)
        else:
            t["loop_status"] = None
    else:
        t["loop_status"] = None
    if "estimate_hours" not in t:
        t["estimate_hours"] = None
    return t


def load_tickets(*, include_mock: bool = True) -> list[dict]:
    """Load cached ticket snapshots, with mock data enabled for local development."""
    return [
        _attach_loop_status(dict(ticket))
        for ticket in load_cached_tickets(ROOT, include_mock=include_mock)
    ]


def _uses_live_jira_tickets() -> bool:
    return os.environ.get("TICKET_SOURCE", "mock").strip().lower() == "jira"


def _jira_ticket_cache_seconds() -> int:
    try:
        return max(5, int(os.environ.get("JIRA_TICKET_CACHE_SECONDS", "300")))
    except ValueError:
        return 300


async def _refresh_jira_ticket_cache() -> None:
    """Refresh the dashboard's read-only Jira list without starting any work."""
    global _jira_ticket_cache
    global _jira_ticket_cache_initialized
    global _jira_ticket_cache_refreshed_at

    was_initialized = _jira_ticket_cache_initialized
    previous_snapshot = json.dumps(
        _jira_ticket_cache,
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    try:
        tickets = await fetch_jira_tickets(include_details=False)
    except Exception as error:
        _log(f"대시보드 Jira 티켓 새로고침 실패: {error}")
        return

    current_snapshot = json.dumps(
        tickets,
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    _jira_ticket_cache = tickets
    _jira_ticket_cache_initialized = True
    _jira_ticket_cache_refreshed_at = time.monotonic()
    if not was_initialized:
        _log(f"대시보드 Jira 티켓 최초 조회 완료: {len(tickets)}개")
    elif current_snapshot != previous_snapshot:
        _log(f"대시보드 Jira 티켓 변경 감지: {len(tickets)}개")


def _ensure_jira_ticket_refresh() -> asyncio.Task:
    global _jira_ticket_refresh_task
    if _jira_ticket_refresh_task is None or _jira_ticket_refresh_task.done():
        _jira_ticket_refresh_task = asyncio.create_task(_refresh_jira_ticket_cache())
    return _jira_ticket_refresh_task


# ── overnight 루프 실행기 ──────────────────────────────────────────────────────
async def execute_ticket(key: str):
    """Bind every stage's output to one durable ticket/run identity."""
    state = run_state.setdefault(key, {})
    state.setdefault("run_id", uuid.uuid4().hex)
    state.setdefault("executor", "local" if _uses_local_sqs_worker() else "service")
    state["status"] = "running"
    state["log_complete"] = False
    state["started_at"] = _now().isoformat()
    _persist_run_state()
    token = run_logs.current_run.set((key, state["run_id"]))
    try:
        await _execute_ticket(key)
    finally:
        try:
            state["log_complete"] = True
            _persist_run_state()
        finally:
            run_logs.current_run.reset(token)


async def _execute_ticket(key: str):
    run_state.setdefault(key, {})
    run_state[key]["status"] = "running"
    run_state[key]["started_at"] = _now().isoformat()
    _log(f"▶ {key} 시작")

    try:
        workspace = ROOT / "workspace" / key
        workspace.mkdir(parents=True, exist_ok=True)
        ticket_file = workspace / "ticket.json"
        if not ticket_file.exists():
            tickets = await fetch_jira_tickets(f'key = "{key}"')
            ticket = tickets[0] if tickets else load_ticket(key, ROOT)
            if ticket:
                snapshot_tickets([ticket])
        progress_file = workspace / "PROGRESS.md"
        discovery_file = workspace / "discovery.json"
        features_file = workspace / "features.json"
        init_file = workspace / "init.sh"
        loop_state_file = STATE_DIR / f"loop-state-{key}.json"

        codex_bin = _find_codex()
        if not codex_bin:
            _log(f"  {key}: Codex CLI 없음 — codex login 상태와 PATH를 확인하세요.")
            _set_verdict(key, "pending_codex", "PENDING")
            return

        if not _valid_json_file(discovery_file) or not _valid_json_file(features_file):
            _log(f"  {key}: [1/2] planner Skill 실행/재개 중...")
            planner_ok = await _run_codex_stage_with_retries(
                key=key,
                stage="planner",
                codex_bin=codex_bin,
                prompt=(
                    f"Use the $overnight-planner skill to plan Jira ticket {key}. "
                    "Create the required discovery.json and features.json artifacts."
                ),
                is_complete=lambda: (
                    _valid_json_file(discovery_file)
                    and _valid_json_file(features_file)
                ),
            )
            if not planner_ok:
                _set_verdict(key, "fail", "PLAN_ERROR")
                return
            if not _valid_json_file(discovery_file) or not _valid_json_file(features_file):
                _log(f"  {key}: planner 실패 — 계획 산출물 없음")
                _set_verdict(key, "fail", "PLAN_FAIL")
                return
        else:
            _log(f"  {key}: planner 산출물 확인 — 완료 단계 건너뜀")

        with open(discovery_file) as f:
            discovery = json.load(f)
        if discovery.get("blocked"):
            reason = discovery.get("reason", "알 수 없음")
            _log(f"  {key}: BLOCKED — {reason}")
            _set_verdict(key, "fail", f"BLOCKED: {reason}")
            return

        if not (
            progress_file.exists()
            and init_file.exists()
            and _valid_json_file(loop_state_file)
        ):
            _log(f"  {key}: [2/2] initializer Skill 실행/재개 중...")
            initializer_ok = await _run_codex_stage_with_retries(
                key=key,
                stage="initializer",
                codex_bin=codex_bin,
                prompt=(
                    f"Use the $overnight-initializer skill to initialize ticket {key} "
                    "from its discovery.json and features.json files."
                ),
                is_complete=lambda: (
                    progress_file.exists()
                    and init_file.exists()
                    and _valid_json_file(loop_state_file)
                ),
            )
            if not initializer_ok or not progress_file.exists():
                _log(f"  {key}: initializer 실패 — PROGRESS.md 생성 안 됨")
                _set_verdict(key, "fail", "INIT_FAIL")
                return
            _log(f"  {key}: 초기화 완료 — Codex 구현 세션 시작...")
        else:
            _log(f"  {key}: initializer 산출물 확인 — 완료 단계 건너뜀")

        evaluation_passed = False
        for evaluation_cycle in range(1, _stage_attempts("EVALUATION_CYCLES", 3) + 1):
            if _read_state_verdict(key) != "pass":
                _log(f"  {key}: Codex 구현 세션 실행/재개 중...")
                runner_ok = await _run_codex_stage_with_retries(
                    key=key,
                    stage="runner",
                    codex_bin=codex_bin,
                    prompt=(
                        f"Use the $overnight-runner skill to implement or resume Jira ticket {key}. "
                        "Use the workspace state as the source of truth, inspect prior failure logs "
                        f"and state/evaluator-result-{key}.json when present, repair the failure, "
                        "and record verification evidence."
                    ),
                    timeout=14400,
                    is_complete=lambda: _read_state_verdict(key) == "pass",
                    progress_marker=lambda: _runner_progress_marker(key),
                    default_attempts=5,
                )
                if not runner_ok:
                    _set_verdict(key, "fail", "EXEC_ERROR")
                    return
            else:
                _log(f"  {key}: 최종 검증 PASS 확인 — 구현 단계 건너뜀")

            # Codex exit code alone is not completion evidence.
            final_verify = _read_state_verdict(key)
            if final_verify != "pass":
                reason = f"state.final_verify={final_verify!r}" if final_verify else "state 파일 없음"
                _log(f"  {key}: {reason}")
                _set_verdict(key, "fail", "FAIL")
                return

            _set_verdict(key, "pass", "PASS")
            _log(
                f"  {key}: 독립 evaluator Skill 실행 중 "
                f"({evaluation_cycle}/{_stage_attempts('EVALUATION_CYCLES', 3)})..."
            )
            eval_result = await _run_evaluator_with_retries(key, codex_bin)
            if eval_result == "PASS":
                evaluation_passed = True
                break
            if eval_result == "NEEDS_WORK":
                _log(f"⚠️ {key} 평가자 → NEEDS_WORK; runner 자동 수정 재개")
                _mark_evaluation_needs_work(key)
                continue
            _log(f"⚠️ {key} 평가자 → EVAL_ERROR (PR 생성 보류)")
            _set_verdict(key, "fail", "EVAL_ERROR")
            return

        if not evaluation_passed:
            _set_verdict(key, "fail", "NEEDS_WORK")
            return

        _log(f"  {key}: PR 생성 중...")
        try:
            pr_url = await create_pr_for_key(ROOT, key, log_fn=_log)
            run_state[key]["pr_url"] = pr_url
            if pr_url:
                _log(f"🔗 {key} PR: {pr_url}")
                await _report_pr_to_jira(key, pr_url)
            else:
                _log(f"  {key}: PR 생성 건너뜀 (repo 미설정 또는 git 오류)")
                _set_verdict(key, "fail", "PR_ERROR")
        except Exception as e:
            _log(f"  {key}: PR 생성 오류: {e}")
            run_state[key]["pr_url"] = None
            _set_verdict(key, "fail", "PR_ERROR")
    except Exception as e:
        _set_verdict(key, "fail", f"ERROR: {e}")
        _log(f"❌ {key} 오류: {e}")
    finally:
        run_state[key]["ended_at"] = _now().isoformat()
        _log(f"  {key} 종료 ({run_state[key].get('verdict', 'UNKNOWN')})")
        _persist_run_state()


def _set_verdict(key: str, status: str, verdict: str):
    run_state[key]["status"] = status
    run_state[key]["verdict"] = verdict
    icon = "✅" if verdict == "PASS" else ("⚠️" if verdict == "NEEDS_WORK" else "❌")
    _log(f"{icon} {key} {verdict}")


def _valid_json_file(path: Path) -> bool:
    """Return true only for an existing, readable JSON checkpoint artifact."""
    if not path.exists():
        return False
    try:
        json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return False
    return True


def _stage_attempts(stage: str, default: int) -> int:
    """Read a bounded retry count without allowing accidental infinite loops."""
    raw = os.environ.get(f"OVERNIGHT_{stage}_MAX_ATTEMPTS", str(default))
    try:
        return max(1, min(int(raw), 10))
    except ValueError:
        return default


def _codex_sandbox_for_stage(stage: str) -> str:
    """Use the broader sandbox only for trusted local implementation stages."""
    if stage.lower() not in {"initializer", "runner"}:
        return "workspace-write"
    configured = os.environ.get(
        "OVERNIGHT_LOCAL_CODEX_SANDBOX",
        "workspace-write",
    ).strip()
    if configured not in {"workspace-write", "danger-full-access"}:
        _log(
            "  잘못된 OVERNIGHT_LOCAL_CODEX_SANDBOX 값; "
            "workspace-write를 사용합니다."
        )
        return "workspace-write"
    return configured


def _rate_limit_delay(retry_number: int) -> int:
    """Return bounded exponential backoff for Codex service rate limits."""
    try:
        base = int(os.environ.get("OVERNIGHT_RATE_LIMIT_BACKOFF_SECONDS", "30"))
    except ValueError:
        base = 30
    base = max(1, min(base, 300))
    return min(base * (2 ** max(0, retry_number - 1)), 900)


async def _run_codex_stage_with_retries(
    *,
    key: str,
    stage: str,
    codex_bin: str,
    prompt: str,
    is_complete: Callable[[], bool],
    progress_marker: Callable[[], object] | None = None,
    timeout: int = 3600,
    default_attempts: int = 3,
) -> bool:
    """Retry a resumable Codex stage until its durable checkpoint is complete.

    A runner session commonly completes one feature rather than the whole ticket.
    Durable progress therefore resets the consecutive-failure budget and takes
    precedence over transient command failures observed earlier in that session.
    """
    max_attempts = _stage_attempts(stage.upper(), default_attempts)
    max_rate_limit_retries = _stage_attempts("RATE_LIMIT", 6)
    attempt = 1
    rate_limit_retries = 0
    while attempt <= max_attempts:
        if is_complete():
            return True
        if attempt > 1:
            _log(
                f"  {key}: {stage} 자동 복구 재시도 "
                f"({attempt}/{max_attempts}) — 이전 로그와 체크포인트 점검"
            )
        retry_prompt = prompt
        if attempt > 1:
            retry_prompt += (
                " The previous attempt failed or did not produce its completion checkpoint. "
                "Inspect the existing workspace, Git state, PROGRESS.md, loop state, and recent "
                "failure evidence. Preserve completed work, fix the failure, and resume this stage."
            )
        progress_before = progress_marker() if progress_marker else None
        try:
            ok, _ = await _run_codex_session(
                key,
                codex_bin,
                prompt=retry_prompt,
                timeout=timeout,
                sandbox=_codex_sandbox_for_stage(stage),
            )
        except Exception as error:
            ok = False
            _log(f"  {key}: {stage} 실행 오류 — {error}")
        if ok and is_complete():
            return True
        progress_after = progress_marker() if progress_marker else None
        made_progress = (
            progress_marker is not None
            and progress_after != progress_before
        )
        if made_progress:
            run_state.get(key, {}).pop("codex_error_kind", None)
            attempt = 1
            rate_limit_retries = 0
            _log(
                f"  {key}: {stage} 체크포인트 진행 확인 — "
                "연속 실패 횟수를 초기화하고 다음 작업 재개"
            )
            continue
        if ok:
            _log(f"  {key}: {stage} 완료 체크포인트가 생성되지 않음")
        failure_kind = run_state.get(key, {}).get("codex_error_kind")
        if failure_kind == CODEX_SANDBOX_LOCAL_BIND_ERROR:
            _log(
                f"  {key}: {stage} 중단 — 현재 Codex sandbox가 localhost "
                "소켓을 차단합니다. 로컬 worker에서 trusted 실행 모드를 사용하세요."
            )
            return False
        if failure_kind == CODEX_RATE_LIMIT_ERROR:
            if rate_limit_retries >= max_rate_limit_retries:
                _log(
                    f"  {key}: Codex 429 백오프 한도 초과 "
                    f"({max_rate_limit_retries}회)"
                )
                return False
            rate_limit_retries += 1
            delay = _rate_limit_delay(rate_limit_retries)
            _log(
                f"  {key}: Codex 429 — {delay}초 후 재시도 "
                f"({rate_limit_retries}/{max_rate_limit_retries}); "
                "runner 재시도 횟수는 차감하지 않음"
            )
            await asyncio.sleep(delay)
            continue
        attempt += 1
    _log(f"  {key}: {stage} 자동 복구 한도 초과 ({max_attempts}회)")
    return False


def _runner_progress_marker(key: str) -> tuple:
    """Return the durable runner checkpoint used to detect feature progress."""
    passed_features: tuple[str, ...] = ()
    features_path = ROOT / "workspace" / key / "features.json"
    try:
        document = json.loads(features_path.read_text())
        features = document.get("features", []) if isinstance(document, dict) else document
        if isinstance(features, list):
            passed_features = tuple(
                str(feature.get("id", ""))
                for feature in features
                if isinstance(feature, dict) and feature.get("passes") is True
            )
    except (OSError, json.JSONDecodeError):
        pass

    state_values: tuple[object, ...] = ()
    state_path = STATE_DIR / f"loop-state-{key}.json"
    try:
        state = json.loads(state_path.read_text())
        if isinstance(state, dict):
            state_values = tuple(
                state.get(field)
                for field in (
                    "phase",
                    "final_verify",
                    "last_completed_feature",
                    "next_feature",
                )
            )
    except (OSError, json.JSONDecodeError):
        pass
    return passed_features, state_values


def _mark_evaluation_needs_work(key: str) -> None:
    """Return a verified workspace to implementation using evaluator feedback."""
    state_path = STATE_DIR / f"loop-state-{key}.json"
    if not state_path.exists():
        return
    try:
        state = json.loads(state_path.read_text())
    except (OSError, json.JSONDecodeError):
        return
    state["phase"] = "implementation"
    state["final_verify"] = None
    state["evaluation_feedback"] = f"state/evaluator-result-{key}.json"
    temporary = state_path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2))
    temporary.replace(state_path)


def _decode_codex_event(line: str) -> tuple[str | None, str | None, str | None]:
    """Return (display message, final assistant message, thread id) for a JSONL event."""
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return line, None, None

    if not isinstance(event, dict):
        return line, None, None

    event_type = event.get("type", "")
    thread_id = event.get("thread_id") if event_type == "thread.started" else None
    if event_type == "item.completed":
        item = event.get("item", {})
        if not isinstance(item, dict):
            return None, None, thread_id
        item_type = item.get("type")
        if item_type == "agent_message":
            text = item.get("text", "")
            return text or None, text or None, thread_id
        if item_type == "command_execution":
            command = item.get("command", "command")
            status = item.get("status", "completed")
            return f"$ {command} [{status}]", None, thread_id
    if event_type in {"error", "turn.failed"}:
        error = event.get("error") or event.get("message") or event
        return f"Codex error: {error}", None, thread_id
    return None, None, thread_id


def _classify_codex_failure_event(line: str) -> str | None:
    """Classify only an actual failed Codex event, not text from successful output.

    Command-completion JSONL records may contain the complete output of commands
    such as ``cat PROGRESS.md``.  Searching the raw JSONL line therefore mistakes
    historical failure evidence for a failure in the current session.
    """
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        diagnostic = line
    else:
        if not isinstance(event, dict):
            return None
        event_type = event.get("type", "")
        if event_type in {"error", "turn.failed"}:
            diagnostic = json.dumps(
                event.get("error") or event.get("message") or event,
                ensure_ascii=False,
            )
        elif event_type in {"item.completed", "item.failed"}:
            item = event.get("item", {})
            if not isinstance(item, dict):
                return None
            if item.get("type") != "command_execution":
                return None
            status = str(item.get("status", "")).lower()
            exit_code = item.get("exit_code")
            command_failed = (
                event_type == "item.failed"
                or status in {"failed", "error"}
                or isinstance(exit_code, int) and exit_code != 0
            )
            if not command_failed:
                return None
            diagnostic = "\n".join(
                str(item.get(field, ""))
                for field in ("aggregated_output", "output", "error")
            )
        else:
            return None

    if "429 Too Many Requests" in diagnostic:
        return CODEX_RATE_LIMIT_ERROR
    if (
        "SocketException: Operation not permitted" in diagnostic
        or (
            "DaemonTcpServerConnector" in diagnostic
            and "Operation not permitted" in diagnostic
        )
    ):
        return CODEX_SANDBOX_LOCAL_BIND_ERROR
    return None


async def _run_codex_session(
    key: str,
    codex_bin: str,
    prompt: str,
    timeout: int = 3600,
    output_schema: Path | None = None,
    sandbox: str = "workspace-write",
    track_thread: bool = True,
) -> tuple[bool, str]:
    """Run Codex non-interactively, stream JSONL events, and return its final message."""
    cmd = _build_codex_command(codex_bin, sandbox, output_schema)
    cmd.append(prompt)
    child_env = os.environ.copy()
    if sandbox in {"workspace-write", "danger-full-access"}:
        gradle_home = ROOT / ".runtime" / "gradle"
        gradle_home.mkdir(parents=True, exist_ok=True)
        child_env.setdefault("GRADLE_USER_HOME", str(gradle_home))
    run_state.setdefault(key, {}).pop("codex_error_kind", None)

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(ROOT),
        env=child_env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        # A command-completion JSONL event can contain a large captured output.
        # asyncio's 64 KiB default raises LimitOverrunError before we can decode
        # and condense that event for the dashboard.
        limit=CODEX_JSONL_STREAM_LIMIT,
    )

    last_message = ""
    failure_kind: str | None = None

    async def _drain():
        nonlocal last_message, failure_kind
        async for raw in proc.stdout:
            line = raw.decode(errors="replace").rstrip()
            if not line:
                continue
            detected_failure = _classify_codex_failure_event(line)
            if detected_failure:
                failure_kind = detected_failure
            display, final_message, thread_id = _decode_codex_event(line)
            if thread_id and track_thread:
                run_state.setdefault(key, {})
                run_state[key]["codex_thread_id"] = thread_id
            if final_message:
                last_message = final_message
            if display:
                _log(f"  {key}: {display}")
        await proc.wait()

    try:
        await asyncio.wait_for(_drain(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        _log(f"  {key}: 타임아웃 ({timeout}s)")
        return False, last_message
    except Exception as error:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        _log(f"  {key}: Codex 출력 처리 실패 — {error}")
        return False, last_message

    if proc.returncode != 0:
        _log(f"  {key}: Codex 종료 코드 {proc.returncode}")
    run_state.setdefault(key, {})
    if failure_kind:
        run_state[key]["codex_error_kind"] = failure_kind
    else:
        run_state[key].pop("codex_error_kind", None)
    return proc.returncode == 0, last_message


def _build_codex_command(
    codex_bin: str,
    sandbox: str,
    output_schema: Path | None = None,
) -> list[str]:
    """Build a Codex command, including the deployment-selected Bedrock model."""
    cmd = [
        codex_bin,
        "--sandbox",
        sandbox,
        "--ask-for-approval",
        "never",
    ]
    if sandbox == "workspace-write":
        cmd += ["--config", "sandbox_workspace_write.network_access=true"]
    cmd += ["exec", "--json"]
    cmd += ["-C", str(ROOT)]
    model = os.environ.get("CODEX_MODEL", "").strip()
    if model:
        cmd += ["--model", model]
    if output_schema:
        cmd += ["--output-schema", str(output_schema)]
    return cmd


def snapshot_tickets(tickets: list[dict]) -> None:
    """Persist normalized Jira results for deterministic later phases."""
    for ticket in tickets:
        key = ticket["key"]
        workspace = ROOT / "workspace" / key
        workspace.mkdir(parents=True, exist_ok=True)
        ticket_file = workspace / "ticket.json"
        temporary = ticket_file.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(ticket, ensure_ascii=False, indent=2))
        temporary.replace(ticket_file)


async def fetch_jira_tickets(
    jql: str | None = None, *, include_details: bool = True,
) -> list[dict]:
    """Search Jira through the deployed OWL Jira AgentCore runtime."""
    query = jql or os.environ.get(
        "OVERNIGHT_JQL",
        'labels = "overnight" AND status != Done ORDER BY priority DESC',
    )
    try:
        tickets = await owl_jira.search_issues(
            query, limit=20, include_details=include_details,
        )
    except Exception as error:
        _log(f"OWL Jira 조회 실패: {error}")
        raise
    # List polling must not overwrite the detailed snapshot used by an active run.
    if include_details:
        snapshot_tickets(tickets)
    return tickets


async def _report_pr_to_jira(key: str, pr_url: str) -> None:
    """Publish the verified PR and move the issue to the configured review status."""
    try:
        response = await owl_jira.add_comment(
            key,
            f"OvertimeJira 구현과 독립 검증이 완료되었습니다.\nPR: {pr_url}",
        )
        _log(f"  {key}: Jira 댓글 등록 — {response}")
    except Exception as error:
        _log(f"⚠️ {key}: Jira 댓글 등록 실패 — {error}")
        return

    review_status = os.environ.get("JIRA_REVIEW_STATUS", "검토 중").strip()
    if not review_status:
        return
    try:
        result = await owl_jira.transition_issue(key, review_status)
        if result.get("changed"):
            _log(
                f"  {key}: Jira 상태 전이 완료 — "
                f"{result.get('from_status') or '?'} → {result.get('to_status')}"
            )
        else:
            available = ", ".join(result.get("available_destinations", [])) or "없음"
            reason = result.get("reason") or "이유 없음"
            _log(
                f"⚠️ {key}: Jira 상태 전이 건너뜀 — {reason}; "
                f"가능한 목적지: {available}"
            )
    except Exception as error:
        _log(f"⚠️ {key}: Jira 상태 전이 실패 — {error}")


def _find_codex() -> str | None:
    return shutil.which("codex")


def _read_state_verdict(key: str) -> str | None:
    """loop-state 파일에서 final_verify 값을 읽어 반환. 파일 없으면 None."""
    candidates = [
        STATE_DIR / f"loop-state-{key}.json",
        STATE_DIR / "loop-state.json",
    ]
    for path in candidates:
        if path.exists():
            with open(path) as f:
                s = json.load(f)
            if s.get("ticket", key) == key or path.name == f"loop-state-{key}.json":
                return s.get("final_verify")
    return None


async def _run_evaluator(key: str, codex_bin: str) -> str:
    """Run an independent Codex evaluation and fail closed on malformed output."""
    prompt = (
        f"Use the $overnight-evaluator skill to review ticket {key}. "
        "Evaluate the implementation and verification evidence independently."
    )
    try:
        ok, final_message = await _run_codex_session(
            key,
            codex_bin,
            prompt,
            timeout=600,
            output_schema=ROOT / ".codex/schemas/evaluator-result.schema.json",
            sandbox="read-only",
        )
        if not ok:
            return "ERROR"
        result = json.loads(final_message)
        result_path = STATE_DIR / f"evaluator-result-{key}.json"
        temporary = result_path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(result, ensure_ascii=False, indent=2))
        temporary.replace(result_path)
        verdict = result.get("verdict")
        _log(f"  {key} [평가자]: {verdict} — {result.get('summary', '')}")
        for issue in result.get("issues", []):
            _log(f"  {key} [평가자 이슈]: {issue}")
        return verdict if verdict in {"PASS", "NEEDS_WORK"} else "ERROR"
    except Exception as e:
        _log(f"  {key} [평가자] 오류: {e}")
        return "ERROR"


async def _run_evaluator_with_retries(key: str, codex_bin: str) -> str:
    """Retry transient evaluator failures; NEEDS_WORK is actionable feedback."""
    max_attempts = _stage_attempts("EVALUATOR", 3)
    for attempt in range(1, max_attempts + 1):
        verdict = await _run_evaluator(key, codex_bin)
        if verdict in {"PASS", "NEEDS_WORK"}:
            return verdict
        if attempt < max_attempts:
            _log(
                f"  {key}: evaluator 자동 복구 재시도 "
                f"({attempt + 1}/{max_attempts}) — 출력과 로그 재검사"
            )
    return "ERROR"


SCHEDULER_FILE = STATE_DIR / "scheduler-last-run.txt"


def _scheduler_fired_today() -> bool:
    today = _now().strftime("%Y-%m-%d")
    if SCHEDULER_FILE.exists():
        return SCHEDULER_FILE.read_text().strip() == today
    return False


def _scheduler_mark_fired():
    SCHEDULER_FILE.write_text(_now().strftime("%Y-%m-%d"))


async def _scheduler_loop():
    """매일 오후 7시에 Jira에서 overnight 대상 티켓을 자동 조회해 실행한다."""
    TRIGGER_HOUR = int(os.environ.get("OVERNIGHT_HOUR", "19"))

    while True:
        now = _now()

        if now.hour == TRIGGER_HOUR and not _scheduler_fired_today():
            _log(f"⏰ 스케줄러 발동 ({TRIGGER_HOUR}:00) — Jira 조회 시작")

            running = [k for k, s in run_state.items() if s["status"] in ("queued", "running")]
            if running:
                _scheduler_mark_fired()
                _log(f"  스케줄러 건너뜀 — 이미 실행 중: {running}")
            else:
                try:
                    candidates = await fetch_jira_tickets()
                except Exception:
                    _log("  스케줄러: OWL Jira 조회 오류 — 다음 실행에서 재시도")
                    await asyncio.sleep(60)
                    continue
                _scheduler_mark_fired()
                if not candidates:
                    _log("  스케줄러: 대상 티켓 없음 (label=overnight AND status!=Done)")
                else:
                    keys = [t["key"] for t in candidates]
                    _log(f"  스케줄러: {len(keys)}개 티켓 자동 큐잉 — {', '.join(keys)}")
                    stop_file = ROOT / "AGENT_STOP"
                    if stop_file.exists():
                        stop_file.unlink()
                    for key in keys:
                        run_state[key] = {
                            "status": "queued",
                            "started_at": None,
                            "ended_at": None,
                            "verdict": None,
                            "pr_url": None,
                        }
                    asyncio.create_task(run_queue_sequentially(keys))

        await asyncio.sleep(60)  # 1분마다 체크


@app.on_event("startup")
async def start_scheduler():
    if _uses_live_jira_tickets():
        _ensure_jira_ticket_refresh()
        _log("실제 Jira 티켓 조회 시작 — mock 티켓은 표시하지 않습니다.")

    if _uses_local_sqs_worker():
        sqs_transport.require_queue_urls()
        asyncio.create_task(_consume_remote_events())
        _log("로컬 실행 모드 — SQS worker 이벤트 수신을 시작합니다.")

    if os.environ.get("ENABLE_INTERNAL_SCHEDULER", "true").lower() not in {
        "1",
        "true",
        "yes",
        "on",
    }:
        _log("내부 스케줄러 비활성화 — 외부 스케줄러가 워커를 실행합니다.")
        return
    asyncio.create_task(_scheduler_loop())
    _log(f"스케줄러 시작 — 매일 {os.environ.get('OVERNIGHT_HOUR', '19')}:00 자동 실행")


async def run_queue_sequentially(keys: list[str]):
    _log(f"═══ 야근 루프 시작: {len(keys)}개 티켓 ═══")
    for key in keys:
        if (ROOT / "AGENT_STOP").exists():
            _log(f"🛑 AGENT_STOP 감지 — {key} 이후 실행 중단")
            run_state[key]["status"] = "fail"
            run_state[key]["verdict"] = "STOPPED"
            continue
        await execute_ticket(key)
        await asyncio.sleep(0.5)
    _log(f"═══ 전체 완료 ═══")
    _persist_run_state()


def _persist_run_state():
    _persist_run_history()
    with open(QUEUE_FILE, "w") as f:
        json.dump(run_state, f, indent=2, default=str)


def _persist_run_history():
    for key, state in run_state.items():
        try:
            run_logs.save(STATE_DIR, key, state)
        except (ValueError, TypeError, KeyError, AttributeError):
            continue


# ── API 엔드포인트 ────────────────────────────────────────────────────────────
@app.get("/api/tickets")
async def list_tickets():
    if not _uses_live_jira_tickets():
        return load_tickets()

    cache_age = time.monotonic() - _jira_ticket_cache_refreshed_at
    if not _jira_ticket_cache_initialized or cache_age >= _jira_ticket_cache_seconds():
        refresh_task = _ensure_jira_ticket_refresh()
        if not _jira_ticket_cache_initialized:
            try:
                await asyncio.wait_for(asyncio.shield(refresh_task), timeout=45)
            except asyncio.TimeoutError:
                _log("대시보드 Jira 최초 조회가 계속 진행 중입니다.")

    return [_attach_loop_status(dict(ticket)) for ticket in _jira_ticket_cache]


@app.get("/api/tickets/{key}")
async def ticket_details(key: str):
    if not key.replace("-", "").replace("_", "").isalnum():
        return JSONResponse({"error": "invalid ticket key"}, status_code=400)
    if not _uses_live_jira_tickets():
        ticket = load_ticket(key, ROOT)
        if ticket is not None:
            return ticket
    elif any(ticket["key"] == key for ticket in _jira_ticket_cache):
        # Only preview issues belonging to the displayed list.
        task = _jira_ticket_detail_tasks.get(key)
        if task is not None and task.done():
            try:
                refreshed_at, tickets = task.result()
            except Exception as error:
                _jira_ticket_detail_tasks.pop(key, None)
                _log(f"Jira 티켓 상세 조회 실패 ({key}): {error}")
                return JSONResponse({"error": "Jira ticket detail unavailable"}, status_code=502)
            if time.monotonic() - refreshed_at < _jira_ticket_cache_seconds():
                for ticket in tickets:
                    if ticket["key"] == key:
                        return ticket
                return JSONResponse({"error": "ticket not found"}, status_code=404)
            _jira_ticket_detail_tasks.pop(key, None)
            task = None
        if task is None:
            # Prune old completed previews, keeping in-flight requests intact.
            visible_keys = {ticket["key"] for ticket in _jira_ticket_cache}
            for old_key, old_task in list(_jira_ticket_detail_tasks.items()):
                if old_task.done() and old_key not in visible_keys:
                    _jira_ticket_detail_tasks.pop(old_key, None)
            task = asyncio.create_task(_fetch_ticket_detail(key))
            # A closed modal may stop polling before an error is delivered.
            task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
            _jira_ticket_detail_tasks[key] = task
        # Full descriptions can take longer than the proxy's HTTP timeout.
        return JSONResponse({"status": "loading"}, status_code=202)
    return JSONResponse({"error": "ticket not found"}, status_code=404)


async def _fetch_ticket_detail(key: str) -> tuple[float, list[dict]]:
    ticket = await owl_jira.get_issue(key)
    return time.monotonic(), [ticket]


@app.post("/api/start")
async def start_queue(payload: dict, background_tasks: BackgroundTasks):
    keys = payload.get("keys", [])
    if not keys:
        return JSONResponse({"error": "no tickets selected"}, status_code=400)

    # 이미 실행 중인 큐가 있으면 중복 방지
    running = [k for k, s in run_state.items() if s["status"] in ("queued", "running")]
    if running:
        return JSONResponse({"error": f"이미 실행 중: {running}"}, status_code=409)

    # AGENT_STOP 파일 정리 (이전 실행 잔여물)
    stop_file = ROOT / "AGENT_STOP"
    if stop_file.exists():
        stop_file.unlink()

    batch_id = uuid.uuid4().hex
    run_ids = {key: uuid.uuid4().hex for key in keys}
    for key in keys:
        run_state[key] = {
            "run_id": run_ids[key],
            "batch_id": batch_id,
            "status": "queued",
            "started_at": None,
            "ended_at": None,
            "verdict": None,
            "pr_url": None,
            "executor": "local" if _uses_local_sqs_worker() else "service",
        }

    if _uses_local_sqs_worker():
        try:
            work_url, _ = sqs_transport.require_queue_urls()
            for key in keys:
                await sqs_transport.send_json(work_url, {
                    "version": 1,
                    "type": "execute",
                    "run_id": run_ids[key],
                    "batch_id": batch_id,
                    "ticket_key": key,
                    "requested_at": _now().isoformat(),
                })
        except Exception as error:
            for key in keys:
                run_state[key]["status"] = "fail"
                run_state[key]["verdict"] = "QUEUE_ERROR"
                run_state[key]["ended_at"] = _now().isoformat()
            _persist_run_state()
            _log(f"SQS 작업 등록 실패: {error}")
            return JSONResponse({"error": "SQS queue unavailable"}, status_code=503)
        _persist_run_state()
        _log(f"로컬 worker 큐 등록: {', '.join(keys)}")
        return {
            "queued": keys,
            "batch_id": batch_id,
            "run_ids": run_ids,
            "executor": "local",
        }

    background_tasks.add_task(run_queue_sequentially, keys)
    _log(f"큐 등록: {', '.join(keys)}")
    return {
        "queued": keys,
        "batch_id": batch_id,
        "run_ids": run_ids,
        "executor": "service",
    }


@app.post("/api/stop")
def stop_queue():
    if _uses_local_sqs_worker():
        _log("원격 실행 중지는 아직 지원되지 않습니다. 로컬 worker에서 Ctrl-C를 사용하세요.")
        return JSONResponse(
            {"error": "stop the local worker on its host"},
            status_code=409,
        )
    (ROOT / "AGENT_STOP").touch()
    _log("🛑 AGENT_STOP 생성 — 현재 티켓 완료 후 중단")
    return {"stopped": True}


@app.get("/api/run-state")
def get_run_state():
    return run_state


@app.get("/api/runs")
def list_runs(key: str | None = None):
    try:
        return run_logs.runs(STATE_DIR, run_state, key)
    except ValueError:
        return JSONResponse({"error": "invalid ticket key"}, status_code=400)


@app.get("/api/runs/{key}/{run_id}/logs")
async def get_run_logs(key: str, run_id: str, cursor: int = 0):
    try:
        path = run_logs.directory(STATE_DIR, key, run_id)
        if cursor < 0:
            raise ValueError("invalid cursor")
    except (ValueError, TypeError, AttributeError):
        return JSONResponse({"error": "invalid run identity or cursor"}, status_code=400)
    records = run_logs.runs(STATE_DIR, run_state, key)
    record = next((r for r in records if r["run_id"] == run_id), None)
    if record is None:
        return JSONResponse({"error": "run not found"}, status_code=404)
    return {**record, **run_logs.page(path / "dashboard.log.jsonl", cursor)}


@app.get("/api/ticket-logs/{key}")
def get_legacy_ticket_logs(key: str, cursor: int = 0):
    try:
        return {"key": key, "legacy": True, "status": "legacy",
                **run_logs.page(LOG_FILE, cursor, ticket=key)}
    except (ValueError, TypeError):
        return JSONResponse({"error": "invalid ticket key or cursor"}, status_code=400)


@app.get("/api/logs")
async def stream_logs(request: Request) -> EventSourceResponse:
    buffer = system_log_buffer if request.query_params.get("scope") == "system" else log_buffer
    sent = _log_stream_start_index(
        request.headers.get("last-event-id"),
        request.query_params.get("since"),
        len(buffer),
    )

    async def generator() -> AsyncGenerator:
        nonlocal sent
        while True:
            if await request.is_disconnected():
                break
            while sent < len(buffer):
                yield {"id": str(sent), "data": buffer[sent]}
                sent += 1
            await asyncio.sleep(0.3)
    return EventSourceResponse(generator())


def _log_stream_start_index(
    last_event_id: str | None,
    since: str | None,
    buffer_size: int,
) -> int:
    """Resolve the first unsent log index for initial and reconnected SSE clients."""
    candidates = [0]
    for raw_value, offset in ((since, 0), (last_event_id, 1)):
        try:
            value = int(raw_value) + offset if raw_value is not None else 0
        except (TypeError, ValueError):
            continue
        if value >= 0:
            candidates.append(value)
    return min(max(candidates), buffer_size)


@app.get("/", response_class=HTMLResponse)
def dashboard():
    return HTML


# ── HTML ──────────────────────────────────────────────────────────────────────
HTML = """<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>야근하는 Jira</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:#0a0b0f;color:#d4d4d8;min-height:100vh;display:flex;flex-direction:column}
header{padding:20px 28px 16px;border-bottom:1px solid #1e2028;display:flex;align-items:center;gap:14px}
header h1{font-size:18px;font-weight:700;color:#fff}
header .sub{font-size:12px;color:#555;margin-top:2px}
.moon{font-size:22px}
.layout{display:grid;grid-template-columns:420px 1fr;height:calc(100vh - 61px)}

/* Left panel */
.left{border-right:1px solid #1e2028;display:flex;flex-direction:column;overflow:hidden}
.panel-header{padding:14px 20px 10px;display:flex;justify-content:space-between;align-items:center;border-bottom:1px solid #1e2028}
.panel-header h2{font-size:13px;font-weight:600;color:#aaa;text-transform:uppercase;letter-spacing:.06em}
.sel-count{font-size:12px;color:#555}
.tickets{overflow-y:auto;flex:1;padding:12px}

.ticket{background:#111318;border:1px solid #1e2028;border-radius:10px;padding:14px 16px;margin-bottom:8px;cursor:pointer;transition:border-color .15s,background .15s;display:flex;gap:12px;align-items:flex-start}
.ticket:hover{border-color:#2e3146;background:#13151c}
.ticket:focus-visible{outline:2px solid #6366f1;outline-offset:2px}
.ticket.selected{border-color:#6366f1;background:#13152a}
.ticket.selected .check{background:#6366f1;border-color:#6366f1}
.check{width:18px;height:18px;border:1.5px solid #333;border-radius:5px;flex-shrink:0;margin-top:2px;transition:all .15s;display:flex;align-items:center;justify-content:center;font-size:11px;color:#fff}
.check:hover{border-color:#6366f1}
.ticket-body{flex:1;min-width:0}
.ticket-key{font-size:11px;color:#6366f1;font-weight:600;margin-bottom:4px}
.ticket-summary{font-size:13px;color:#e0e0e0;font-weight:500;line-height:1.4;margin-bottom:8px}
.ticket-meta{display:flex;gap:6px;flex-wrap:wrap}
.badge{font-size:10px;font-weight:600;padding:2px 8px;border-radius:20px;letter-spacing:.03em}
.badge-pri-high{background:#2a1a0a;color:#fb923c;border:1px solid #3a2a1a}
.badge-pri-highest{background:#2a0a0a;color:#f87171;border:1px solid #3a1a1a}
.badge-pri-medium{background:#0a1a2a;color:#60a5fa;border:1px solid #1a2a3a}
.badge-hours{background:#1a1a2a;color:#a78bfa;border:1px solid #2a2a3a}
.badge-ok{background:#052e16;color:#4ade80;border:1px solid #0a4a26}
.badge-nodur{background:#1a1a1a;color:#555;border:1px solid #2a2a2a}
.badge-pass{background:#052e16;color:#4ade80;border:1px solid #0a4a26}
.badge-fail{background:#2a0a0a;color:#f87171;border:1px solid #3a1a1a}
.badge-running{background:#0a1a2a;color:#60a5fa;border:1px solid #1a2a3a;animation:pulse 1.2s infinite}
.badge-queued{background:#1a1a2a;color:#a78bfa;border:1px solid #2a2a3a}

/* Bottom bar */
.bottom-bar{border-top:1px solid #1e2028;padding:14px 20px;display:flex;align-items:center;gap:12px}
button.start{background:#6366f1;color:#fff;border:none;border-radius:8px;padding:10px 24px;font-size:14px;font-weight:700;cursor:pointer;transition:background .15s;flex-shrink:0}
button.start:hover{background:#4f52c9}
button.start:disabled{background:#2a2a3a;color:#555;cursor:default}
.stop-btn{background:#3a1a1a;color:#f87171;border:1px solid #5a2a2a;border-radius:8px;padding:10px 18px;font-size:13px;font-weight:700;cursor:pointer;transition:background .15s}
.stop-btn:hover{background:#5a2a2a}
.eta{font-size:12px;color:#555}

/* Right panel */
.right{display:flex;flex-direction:column;overflow:hidden}
.right-top{display:grid;grid-template-columns:1fr 1fr;border-bottom:1px solid #1e2028;flex-shrink:0}
.queue-section,.metrics-section{padding:14px 20px}
.queue-section{border-right:1px solid #1e2028}
.section-title{font-size:12px;font-weight:600;color:#666;text-transform:uppercase;letter-spacing:.06em;margin-bottom:10px}
.queue-item{display:flex;align-items:center;gap:8px;margin-bottom:6px}
.q-key{font-size:12px;font-weight:600;color:#a78bfa;width:68px;flex-shrink:0}
.q-bar{flex:1;height:6px;background:#1e2028;border-radius:3px;overflow:hidden}
.q-bar-fill{height:100%;border-radius:3px;transition:width .4s}
.q-bar-fill.running{background:#6366f1;animation:bar-pulse 1s infinite}
.q-bar-fill.pass{background:#22c55e}
.q-bar-fill.fail{background:#ef4444}
.q-bar-fill.queued{background:#333;width:0%}
.q-status{font-size:11px;font-weight:600;width:70px;text-align:right;flex-shrink:0}
.q-status.pass{color:#4ade80}
.q-status.fail{color:#f87171}
.q-status.running{color:#818cf8;animation:pulse 1.2s infinite}
.q-status.queued{color:#555}

.metric{display:flex;justify-content:space-between;align-items:baseline;margin-bottom:8px}
.metric-label{font-size:12px;color:#666}
.metric-val{font-size:20px;font-weight:700;color:#fff}
.metric-val.green{color:#4ade80}
.metric-val.red{color:#f87171}

/* Log */
.log-section{flex:1;display:flex;flex-direction:column;overflow:hidden}
.log-header{padding:10px 20px;border-bottom:1px solid #1e2028;display:flex;justify-content:space-between;align-items:center}
.log-header .section-title{margin:0}
.log-header{flex-wrap:wrap;gap:10px}
.log-filters{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.log-filters label{font-size:11px;color:#999}
.log-filters select,.log-filters button,.ticket-log{background:#151722;color:#d4d4d8;border:1px solid #303344;border-radius:6px;padding:6px 8px;font-size:11px;cursor:pointer}
.log-filters select{max-width:300px}
.log-filters select:disabled{color:#666}
.log-context{padding:9px 20px;color:#9b9eae;border-bottom:1px solid #1e2028;font-size:12px}
.ticket-log{margin-left:auto;color:#a5b4fc}
.log-clear{font-size:11px;color:#444;cursor:pointer;transition:color .15s}
.log-clear:hover{color:#888}
.log-body{flex:1;overflow-y:auto;padding:12px 20px;font-family:"SF Mono",Monaco,"Cascadia Code",monospace;font-size:12px;line-height:1.7}
.log-line{color:#555;white-space:pre-wrap;overflow-wrap:anywhere}
.log-line.pass{color:#4ade80}
.log-line.fail{color:#f87171}
.log-line.start{color:#a78bfa}
.log-line.section{color:#6366f1;font-weight:600}
.log-line.info{color:#888}

@keyframes pulse{0%,100%{opacity:1}50%{opacity:.4}}
@keyframes bar-pulse{0%,100%{opacity:.7}50%{opacity:1}}

/* Scrollbar */
::-webkit-scrollbar{width:4px}
::-webkit-scrollbar-track{background:transparent}
::-webkit-scrollbar-thumb{background:#2a2a3a;border-radius:2px}

.empty-queue{font-size:12px;color:#444;font-style:italic;padding:4px 0}
.pr-link{font-size:11px;font-weight:600;color:#4ade80;text-decoration:none;border:1px solid #0a4a26;background:#052e16;border-radius:20px;padding:2px 8px;transition:background .15s}
.pr-link:hover{background:#0a4a26}

/* Ticket detail modal */
.detail-backdrop{display:none;position:fixed;inset:0;z-index:100;background:rgba(0,0,0,.72);padding:32px;align-items:center;justify-content:center}
.detail-backdrop.open{display:flex}
.detail-dialog{width:min(820px,100%);max-height:calc(100vh - 64px);overflow:hidden;background:#111318;border:1px solid #2e3146;border-radius:14px;box-shadow:0 24px 80px rgba(0,0,0,.55);display:flex;flex-direction:column}
.detail-header{padding:18px 22px;border-bottom:1px solid #1e2028;display:flex;gap:16px;align-items:flex-start;justify-content:space-between}
.detail-key{font-size:12px;color:#818cf8;font-weight:700;margin-bottom:5px}
.detail-title{font-size:18px;line-height:1.4;color:#fff}
.detail-close{border:0;background:transparent;color:#777;font-size:24px;line-height:1;cursor:pointer;padding:0 4px}
.detail-close:hover{color:#fff}
.detail-content{overflow-y:auto;padding:20px 22px 24px}
.detail-meta{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:20px}
.detail-section{margin-top:20px}
.detail-section:first-child{margin-top:0}
.detail-section h3{font-size:12px;color:#888;text-transform:uppercase;letter-spacing:.06em;margin-bottom:8px}
.detail-copy{font-size:13px;line-height:1.7;color:#c4c4ca;white-space:pre-wrap;overflow-wrap:anywhere}
.detail-empty{font-size:13px;color:#555;font-style:italic}
.detail-list{padding-left:20px;color:#c4c4ca;font-size:13px;line-height:1.7}
.detail-list li+li{margin-top:5px}
.detail-comments{list-style:none;padding:0}
.detail-comments li{background:#0d0f14;border:1px solid #1e2028;border-radius:8px;padding:10px 12px;white-space:pre-wrap;overflow-wrap:anywhere}
.detail-repo{color:#818cf8;text-decoration:none;overflow-wrap:anywhere}
.detail-repo:hover{text-decoration:underline}
@media(max-width:700px){.detail-backdrop{padding:12px}.detail-dialog{max-height:calc(100vh - 24px)}}
</style>
</head>
<body>
<header>
  <span class="moon">🌙</span>
  <div>
    <h1>야근하는 Jira</h1>
    <div class="sub">퇴근하고 나면 루프가 밤새 작업합니다</div>
  </div>
</header>

<div class="layout">
  <!-- Left: ticket list -->
  <div class="left">
    <div class="panel-header">
      <h2>티켓</h2>
      <span class="sel-count" id="sel-count">선택 없음</span>
    </div>
    <div class="tickets" id="ticket-list">로딩 중...</div>
    <div class="bottom-bar">
      <button class="start" id="start-btn" disabled onclick="startQueue()">야근 시작 🌙</button>
      <button class="stop-btn" id="stop-btn" onclick="stopQueue()" style="display:none">🛑 중단</button>
      <span class="eta" id="eta-label"></span>
    </div>
  </div>

  <!-- Right: queue + logs -->
  <div class="right">
    <div class="right-top">
      <div class="queue-section">
        <div class="section-title">실행 큐</div>
        <div id="queue-display"><div class="empty-queue">티켓을 선택하고 시작하세요</div></div>
      </div>
      <div class="metrics-section">
        <div class="section-title">현황</div>
        <div class="metric">
          <span class="metric-label">총 티켓</span>
          <span class="metric-val" id="m-total">—</span>
        </div>
        <div class="metric">
          <span class="metric-label">완료 (PASS)</span>
          <span class="metric-val green" id="m-pass">0</span>
        </div>
        <div class="metric">
          <span class="metric-label">실패 (FAIL)</span>
          <span class="metric-val red" id="m-fail">0</span>
        </div>
        <div class="metric">
          <span class="metric-label">실행 중</span>
          <span class="metric-val" id="m-running">—</span>
        </div>
      </div>
    </div>

    <div class="log-section">
      <div class="log-header">
        <div class="section-title">실행 로그</div>
        <div class="log-filters">
          <label>티켓 <select id="log-ticket" aria-label="로그 티켓" onchange="changeLogTicket()"><option value="">티켓 선택</option></select></label>
          <label>실행 <select id="log-run" aria-label="로그 실행 회차" onchange="openRunLog()" disabled><option value="">실행 이력 선택</option></select></label>
          <button type="button" onclick="refreshLogRuns().then(openRunLog)">다시 조회</button>
          <span class="log-clear" onclick="clearLog()">화면 지우기</span>
        </div>
      </div>
      <div id="log-context" class="log-context">티켓을 선택하면 해당 티켓의 실행 로그를 볼 수 있습니다.</div>
      <div class="log-body" id="log-body">
        <div class="log-line info">티켓을 선택해 실행 로그를 확인하세요.</div>
      </div>
    </div>
  </div>
</div>

<div class="detail-backdrop" id="ticket-detail-modal" onclick="if(event.target===this) closeTicketDetail()">
  <div class="detail-dialog" role="dialog" aria-modal="true" aria-labelledby="ticket-detail-title">
    <div class="detail-header">
      <div>
        <div class="detail-key" id="ticket-detail-key"></div>
        <h2 class="detail-title" id="ticket-detail-title"></h2>
      </div>
      <button class="detail-close" type="button" aria-label="상세 닫기" onclick="closeTicketDetail()">×</button>
    </div>
    <div class="detail-content" id="ticket-detail-content"></div>
  </div>
</div>

<script>
let tickets = [];
let selected = new Set();
let runState = {};
let queueOrder = [];
let sse = null;
let lastLogEventId = -1;

function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>"']/g, ch => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  })[ch]);
}

function detailList(items, className = 'detail-list') {
  if (!Array.isArray(items) || items.length === 0) {
    return '<div class="detail-empty">등록된 내용이 없습니다.</div>';
  }
  return `<ul class="${className}">${items.map(item => `<li>${escapeHtml(item)}</li>`).join('')}</ul>`;
}

function repositoryLink(value) {
  const repo = String(value || '').trim();
  if (!repo) return '<div class="detail-empty">저장소가 지정되지 않았습니다.</div>';
  try {
    const url = new URL(repo);
    if (!['https:', 'http:'].includes(url.protocol)) throw new Error('unsupported protocol');
    return `<a class="detail-repo" href="${escapeHtml(url.href)}" target="_blank" rel="noopener noreferrer">${escapeHtml(repo)}</a>`;
  } catch (_) {
    return `<div class="detail-copy">${escapeHtml(repo)}</div>`;
  }
}

async function showTicketDetail(key) {
  const ticket = tickets.find(item => item.key === key);
  if (!ticket) return;
  document.getElementById('ticket-detail-key').textContent = ticket.key || '';
  document.getElementById('ticket-detail-title').textContent = ticket.summary || ticket.key || '제목 없음';
  document.getElementById('ticket-detail-content').textContent = '티켓 상세 내용을 불러오는 중입니다…';
  document.getElementById('ticket-detail-modal').classList.add('open');
  document.body.style.overflow = 'hidden';
  try {
    while (document.getElementById('ticket-detail-modal').classList.contains('open') &&
           document.getElementById('ticket-detail-key').textContent === key) {
      const res = await fetch('/api/tickets/' + encodeURIComponent(key));
      if (res.status === 202) {
        await new Promise(resolve => setTimeout(resolve, 2000));
        continue;
      }
      if (!res.ok) throw new Error('detail request failed');
      const detail = await res.json();
      if (document.getElementById('ticket-detail-key').textContent !== key) return;
      renderTicketDetail(detail);
      return;
    }
  } catch (_) {
    if (document.getElementById('ticket-detail-key').textContent !== key) return;
    document.getElementById('ticket-detail-content').textContent = '상세 조회에 실패했습니다. 닫고 다시 시도해 주세요.';
  }
}

function renderTicketDetail(ticket) {
  const hours = ticket.estimate_hours ? `${escapeHtml(ticket.estimate_hours)}시간` : '추정치 없음';
  document.getElementById('ticket-detail-content').innerHTML = `
    <div class="detail-meta">
      <span class="badge badge-pri-medium">${escapeHtml(ticket.type || 'Task')}</span>
      <span class="badge badge-pri-high">${escapeHtml(ticket.priority || 'Normal')}</span>
      <span class="badge badge-hours">${hours}</span>
      <span class="badge badge-queued">${escapeHtml(ticket.status || '상태 없음')}</span>
      <span class="badge badge-hours">담당자: ${escapeHtml(ticket.assignee || '미지정')}</span>
    </div>
    <section class="detail-section">
      <h3>설명</h3>
      ${ticket.description ? `<div class="detail-copy">${escapeHtml(ticket.description)}</div>` : '<div class="detail-empty">설명이 없습니다.</div>'}
    </section>
    <section class="detail-section">
      <h3>완료 조건</h3>
      ${detailList(ticket.acceptance_criteria)}
    </section>
    <section class="detail-section">
      <h3>대상 저장소</h3>
      ${repositoryLink(ticket.repo)}
    </section>
    <section class="detail-section">
      <h3>댓글</h3>
      ${detailList(ticket.comments, 'detail-list detail-comments')}
    </section>
  `;
}

function closeTicketDetail() {
  document.getElementById('ticket-detail-modal').classList.remove('open');
  document.body.style.overflow = '';
}

document.addEventListener('keydown', event => {
  if (event.key === 'Escape') closeTicketDetail();
});

// ── Ticket loading ────────────────────────────────────────────────────────────
async function loadTickets() {
  const res = await fetch('/api/tickets');
  tickets = await res.json();
  renderTickets();
  document.getElementById('m-total').textContent = tickets.length;
  renderLogTickets();
}

function renderTickets() {
  const el = document.getElementById('ticket-list');
  el.innerHTML = tickets.map(t => {
    const isSel = selected.has(t.key);
    const hasEstimate = Number(t.estimate_hours) > 0;
    const priClass = t.priority === 'Highest' ? 'badge-pri-highest' :
                     t.priority === 'High' ? 'badge-pri-high' : 'badge-pri-medium';
    const hoursLabel = t.estimate_hours ? `${t.estimate_hours}h` : '?h';
    const hoursBadgeClass = hasEstimate ? 'badge-hours badge-ok' : 'badge-hours badge-nodur';

    let statusBadge = '';
    let prLink = '';
    const rs = runState[t.key];
    if (rs) {
      if (rs.status === 'pass') {
        statusBadge = '<span class="badge badge-pass">✓ PASS</span>';
        if (rs.pr_url) prLink = `<a class="pr-link" href="${escapeHtml(rs.pr_url)}" target="_blank" rel="noopener noreferrer" onclick="event.stopPropagation()">🔗 PR</a>`;
      } else if (rs.status === 'fail') statusBadge = '<span class="badge badge-fail">✗ FAIL</span>';
      else if (rs.status === 'running') statusBadge = '<span class="badge badge-running">▶ 실행 중</span>';
      else if (rs.status === 'queued') statusBadge = '<span class="badge badge-queued">대기</span>';
    } else if (t.loop_status === 'pass') {
      statusBadge = '<span class="badge badge-pass">✓ 완료</span>';
    }

    return `<div class="ticket${isSel ? ' selected' : ''}" data-key="${escapeHtml(t.key)}" role="button" tabindex="0" onclick="showTicketDetail(this.dataset.key)" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();showTicketDetail(this.dataset.key)}">
      <div class="check" role="checkbox" aria-checked="${isSel}" title="실행 대상 선택" onclick="event.stopPropagation();toggleSelect(this.closest('.ticket').dataset.key)">${isSel ? '✓' : ''}</div>
      <div class="ticket-body">
        <div class="ticket-key">${escapeHtml(t.key)}</div>
        <div class="ticket-summary">${escapeHtml(t.summary)}</div>
        <div class="ticket-meta">
          <span class="badge ${priClass}">${escapeHtml(t.priority || 'Normal')}</span>
          <span class="badge ${hoursBadgeClass}">${escapeHtml(hoursLabel)}</span>
          ${statusBadge}
          ${prLink}
          <button class="ticket-log" type="button" onclick="event.stopPropagation();viewTicketLogs(this.closest('.ticket').dataset.key)" onkeydown="event.stopPropagation()">로그 보기</button>
        </div>
      </div>
    </div>`;
  }).join('');
}

function toggleSelect(key) {
  if (selected.has(key)) selected.delete(key);
  else selected.add(key);
  updateSelUI();
  renderTickets();
}

function updateSelUI() {
  const n = selected.size;
  document.getElementById('sel-count').textContent = n ? `${n}개 선택` : '선택 없음';
  document.getElementById('start-btn').disabled = n === 0;
  if (n > 0) {
    const hours = [...selected].reduce((sum, k) => {
      const t = tickets.find(x => x.key === k);
      return sum + (t?.estimate_hours || 4);
    }, 0);
    document.getElementById('eta-label').textContent = `예상 ${hours}h → 루프 약 ${Math.ceil(hours * 0.15)}~${Math.ceil(hours * 0.25)}h`;
  } else {
    document.getElementById('eta-label').textContent = '';
  }
  renderQueueDisplay();
}

function renderQueueDisplay() {
  const el = document.getElementById('queue-display');
  const keys = [...selected];
  if (keys.length === 0 && queueOrder.length === 0) {
    el.innerHTML = '<div class="empty-queue">티켓을 선택하고 시작하세요</div>';
    return;
  }
  const displayKeys = queueOrder.length > 0 ? queueOrder : keys;
  el.innerHTML = displayKeys.map(k => {
    const rs = runState[k] || {};
    const status = rs.status || 'pending';
    const fillPct = status === 'pass' || status === 'fail' ? 100 : status === 'running' ? 50 : 0;
    const statusLabel = {pass:'PASS', fail:'FAIL', running:'실행 중', queued:'대기', pending:'대기', pending_codex:'Codex 필요'}[status] || status;
    return `<div class="queue-item">
      <span class="q-key">${k}</span>
      <div class="q-bar"><div class="q-bar-fill ${status}" style="width:${fillPct}%"></div></div>
      <span class="q-status ${status}">${statusLabel}</span>
    </div>`;
  }).join('');
}

// ── Start / Stop queue ────────────────────────────────────────────────────────
async function startQueue() {
  const keys = [...selected];
  queueOrder = keys;
  document.getElementById('start-btn').disabled = true;
  document.getElementById('start-btn').textContent = '실행 중...';
  document.getElementById('stop-btn').style.display = 'inline-block';
  const res = await fetch('/api/start', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({keys}),
  });
  if (!res.ok) {
    const err = await res.json();
    appendLog(`오류: ${err.error}`, 'fail');
    document.getElementById('start-btn').disabled = false;
    document.getElementById('start-btn').textContent = '야근 시작 🌙';
    document.getElementById('stop-btn').style.display = 'none';
    return;
  }
  await viewTicketLogs(keys[0]);
  pollRunState();
}

async function stopQueue() {
  const res = await fetch('/api/stop', { method: 'POST' });
  if (!res.ok) {
    const err = await res.json();
    appendLog(`중단 오류: ${err.error}`, 'fail');
    return;
  }
  appendLog('🛑 중단 요청 전송 — 현재 티켓 완료 후 멈춥니다', 'fail');
  document.getElementById('stop-btn').style.display = 'none';
}

// ── Ticket run logs ───────────────────────────────────────────────────────────
let logGeneration = 0;
let logRuns = [];
let logSelectionGeneration = 0;

function renderLogTickets() {
  const select = document.getElementById('log-ticket');
  const previous = select.value;
  const keys = [...new Set([...tickets.map(t => t.key), ...logRuns.map(r => r.key)])].sort();
  select.replaceChildren(new Option('티켓 선택', ''));
  for (const key of keys) select.add(new Option(key, key));
  select.add(new Option('시스템 로그', '__system__'));
  if ([...select.options].some(o => o.value === previous)) select.value = previous;
}

function renderLogRuns() {
  const key = document.getElementById('log-ticket').value;
  const select = document.getElementById('log-run');
  const previous = select.value;
  select.replaceChildren();
  select.disabled = !key || key === '__system__';
  if (select.disabled) {
    select.add(new Option('실행 이력 선택', ''));
    return;
  }
  const runs = logRuns.filter(r => r.key === key);
  for (const [index, run] of runs.entries()) {
    const time = run.started_at || run.created_at || '';
    const date = time && /[Z+]/.test(time) ? new Date(time).toLocaleString('ko-KR', {timeZone:'Asia/Seoul', hour12:false}) : time.replace('T', ' ').slice(0,19);
    select.add(new Option(`${index === 0 ? '최근 · ' : ''}${date || '시각 미상'} · ${run.verdict || run.status || '대기'} · ${run.run_id.slice(0,8)}`, run.run_id));
  }
  select.add(new Option('이전 통합 로그에서 조회', 'legacy'));
  if ([...select.options].some(o => o.value === previous)) select.value = previous;
}

async function refreshLogRuns() {
  const response = await fetch('/api/runs');
  if (!response.ok) throw new Error('실행 이력을 불러오지 못했습니다.');
  logRuns = await response.json();
  renderLogTickets();
  renderLogRuns();
}

async function viewTicketLogs(key) {
  const selection = ++logSelectionGeneration;
  try {
    await refreshLogRuns();
    if (selection !== logSelectionGeneration) return;
    document.getElementById('log-ticket').value = key;
    document.getElementById('log-run').replaceChildren();
    renderLogRuns();
    openRunLog();
  } catch (error) {
    if (selection === logSelectionGeneration) appendLog(error.message, 'fail');
  }
}

function changeLogTicket() {
  ++logSelectionGeneration;
  document.getElementById('log-run').replaceChildren();
  renderLogRuns();
  openRunLog();
}

async function openRunLog() {
  const generation = ++logGeneration;
  const key = document.getElementById('log-ticket').value;
  const runId = document.getElementById('log-run').value;
  if (sse) sse.close();
  clearLog();
  const context = document.getElementById('log-context');
  if (!key) {
    context.textContent = '티켓 카드의 로그 보기 또는 위 티켓 목록에서 선택하세요.';
    return;
  }
  if (key === '__system__') {
    context.textContent = '시스템 로그 · Jira 조회 및 대시보드 상태';
    lastLogEventId = -1;
    startSSE();
    return;
  }
  const legacy = runId === 'legacy';
  const run = logRuns.find(r => r.key === key && r.run_id === runId);
  context.textContent = legacy ? `${key} · 이전 통합 로그 중 티켓 키가 명시된 줄을 표시합니다. 실행 회차는 구분할 수 없습니다.` : `${key} · ${runId} · ${run?.verdict || run?.status || '조회 중'}`;
  let cursor = 0, total = 0;
  try {
    while (generation === logGeneration) {
      const path = legacy ? '/api/ticket-logs/' + encodeURIComponent(key) : '/api/runs/' + encodeURIComponent(key) + '/' + encodeURIComponent(runId) + '/logs';
      const response = await fetch(path + '?cursor=' + cursor);
      const page = await response.json();
      if (generation !== logGeneration) return;
      if (!response.ok) throw new Error(page.error || '로그 조회 실패');
      for (const line of page.logs) appendLog(line);
      total += page.logs.length;
      const active = typeof page.log_complete === 'boolean' ? !page.log_complete : ['queued','running','stopping'].includes(page.status);
      if (!legacy) context.textContent = `${key} · ${runId} · ${page.verdict || page.status || '조회 중'}`;
      if (page.log_eof || page.cursor <= cursor) {
        if (!active) {
          if (!total) appendLog(legacy ? '이 티켓의 이전 로그가 없습니다. 실행을 시작하면 회차별 로그가 여기에 저장됩니다.' : '이 실행에 저장된 로그가 없습니다.');
          if (page.error) appendLog(`실행 오류: ${page.error}`, 'fail');
          if (page.evaluation) appendLog(`최종 평가: ${JSON.stringify(page.evaluation)}`);
          break;
        }
        cursor = page.cursor;
        await new Promise(resolve => setTimeout(resolve, 1500));
      } else {
        cursor = page.cursor;
      }
    }
  } catch (error) {
    if (generation === logGeneration) appendLog(error.message, 'fail');
  }
}

// ── SSE log streaming ─────────────────────────────────────────────────────────
function startSSE() {
  if (document.getElementById('log-ticket').value !== '__system__') return;
  if (sse) sse.close();
  sse = new EventSource('/api/logs?scope=system&since=' + (lastLogEventId + 1));
  sse.onmessage = e => {
    if (document.getElementById('log-ticket').value !== '__system__') return;
    const eventId = Number.parseInt(e.lastEventId, 10);
    if (Number.isFinite(eventId)) lastLogEventId = Math.max(lastLogEventId, eventId);
    const line = e.data;
    let cls = 'info';
    if (line.includes('PASS') || line.includes('✅')) cls = 'pass';
    else if (line.includes('FAIL') || line.includes('❌')) cls = 'fail';
    else if (line.includes('▶') || line.includes('시작')) cls = 'start';
    else if (line.includes('═══')) cls = 'section';
    appendLog(line, cls);
  };
}

function appendLog(msg, cls = 'info') {
  const el = document.getElementById('log-body');
  const div = document.createElement('div');
  div.className = `log-line ${cls}`;
  div.textContent = msg;
  el.appendChild(div);
  el.scrollTop = el.scrollHeight;
}

function clearLog() {
  document.getElementById('log-body').innerHTML = '';
}

// ── Polling ───────────────────────────────────────────────────────────────────
async function pollRunState() {
  const res = await fetch('/api/run-state');
  runState = await res.json();
  renderTickets();
  renderQueueDisplay();

  let pass = 0, fail = 0, running = 0;
  for (const s of Object.values(runState)) {
    if (s.status === 'pass') pass++;
    else if (s.status === 'fail') fail++;
    else if (s.status === 'running') running++;
  }
  document.getElementById('m-pass').textContent = pass;
  document.getElementById('m-fail').textContent = fail;
  document.getElementById('m-running').textContent = running || '—';

  const terminalStates = ['pass','fail','pending_codex','STOPPED'];
  const allDone = queueOrder.every(k => terminalStates.includes(runState[k]?.status));
  if (!allDone) {
    setTimeout(pollRunState, 800);
  } else {
    document.getElementById('start-btn').disabled = false;
    document.getElementById('start-btn').textContent = '야근 시작 🌙';
    document.getElementById('stop-btn').style.display = 'none';
    if (sse && document.getElementById('log-ticket').value !== '__system__') sse.close();
  }
}

// ── Init ──────────────────────────────────────────────────────────────────────
loadTickets();
setInterval(loadTickets, 5000);
refreshLogRuns().catch(error => appendLog(error.message, 'fail'));
setInterval(() => refreshLogRuns().catch(() => {}), 10000);
</script>
</body>
</html>"""


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "3000")))
