"""Long-poll SQS and execute dashboard-selected Jira tickets on this machine."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import sys

from harness import app as harness_app
from harness import sqs_transport


VISIBILITY_TIMEOUT = 900
VISIBILITY_HEARTBEAT_SECONDS = 300


def _completed_runs_file():
    return harness_app.STATE_DIR / "local-worker-completed-runs.json"


def _load_completed_run(run_id: str) -> dict | None:
    path = _completed_runs_file()
    if not path.exists():
        return None
    try:
        completed = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    state = completed.get(run_id)
    return state if isinstance(state, dict) else None


def _record_completed_run(run_id: str, state: dict) -> None:
    path = _completed_runs_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        completed = json.loads(path.read_text()) if path.exists() else {}
    except (OSError, json.JSONDecodeError):
        completed = {}
    completed[run_id] = state
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(completed, ensure_ascii=False, indent=2, default=str))
    temporary.replace(path)


async def _publish_event(event_url: str, payload: dict) -> None:
    payload = {"version": 1, **payload}
    await sqs_transport.send_json(event_url, payload)


async def _visibility_heartbeat(
    work_url: str,
    receipt_handle: str,
    finished: asyncio.Event,
) -> None:
    while True:
        try:
            await asyncio.wait_for(finished.wait(), timeout=VISIBILITY_HEARTBEAT_SECONDS)
            return
        except asyncio.TimeoutError:
            await sqs_transport.change_visibility(
                work_url,
                receipt_handle,
                VISIBILITY_TIMEOUT,
            )


async def _publish_logs(event_url: str, run_id: str, key: str, queue: asyncio.Queue) -> None:
    while True:
        line = await queue.get()
        try:
            if line is None:
                return
            try:
                await _publish_event(event_url, {
                    "type": "log",
                    "run_id": run_id,
                    "ticket_key": key,
                    "line": line,
                })
            except Exception as error:
                print(f"로그 이벤트 전송 실패: {error}", file=sys.stderr, flush=True)
        finally:
            queue.task_done()


async def process_message(work_url: str, event_url: str, message: dict) -> bool:
    payload = message.get("payload")
    if not isinstance(payload, dict):
        return False
    run_id = str(payload.get("run_id", "")).strip()
    key = str(payload.get("ticket_key", "")).strip()
    if not run_id or not key:
        return False

    receipt_handle = message["receipt_handle"]
    completed_state = _load_completed_run(run_id)
    if completed_state is not None:
        await _publish_event(event_url, {
            "type": "state",
            "run_id": run_id,
            "ticket_key": key,
            "state": completed_state,
        })
        await sqs_transport.delete_message(work_url, receipt_handle)
        return True

    log_queue: asyncio.Queue = asyncio.Queue()
    finished = asyncio.Event()
    loop = asyncio.get_running_loop()

    def forward_log(line: str) -> None:
        loop.call_soon_threadsafe(log_queue.put_nowait, line)

    log_task = asyncio.create_task(_publish_logs(event_url, run_id, key, log_queue))
    heartbeat_task = asyncio.create_task(
        _visibility_heartbeat(work_url, receipt_handle, finished)
    )
    harness_app.add_log_listener(forward_log)
    harness_app.run_state[key] = {
        "run_id": run_id,
        "status": "running",
        "started_at": harness_app._now().isoformat(),
        "ended_at": None,
        "verdict": None,
        "pr_url": None,
        "executor": "local",
    }

    try:
        await _publish_event(event_url, {
            "type": "state",
            "run_id": run_id,
            "ticket_key": key,
            "state": dict(harness_app.run_state[key]),
        })
        await harness_app.execute_ticket(key)
        final_state = dict(harness_app.run_state[key])
        _record_completed_run(run_id, final_state)
        await _publish_event(event_url, {
            "type": "state",
            "run_id": run_id,
            "ticket_key": key,
            "state": final_state,
        })
        await log_queue.join()
        await sqs_transport.delete_message(work_url, receipt_handle)
        return True
    finally:
        harness_app.remove_log_listener(forward_log)
        finished.set()
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await log_queue.put(None)
        with contextlib.suppress(Exception):
            await log_task


async def run(*, once: bool = False) -> int:
    work_url, event_url = sqs_transport.require_queue_urls()
    # Gradle 8 uses localhost sockets even with --no-daemon. The local SQS
    # worker is the explicitly trusted execution boundary, so only its
    # initializer/runner Codex stages run without the Codex workspace sandbox.
    # Planner remains workspace-write and evaluator remains read-only.
    os.environ.setdefault("OVERNIGHT_LOCAL_CODEX_SANDBOX", "danger-full-access")
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signame in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(signame, stop.set)

    print("로컬 OvertimeJira worker 시작 — SQS 작업 대기 중", flush=True)
    if os.environ["OVERNIGHT_LOCAL_CODEX_SANDBOX"] == "danger-full-access":
        print(
            "로컬 trusted 실행 모드 — initializer/runner의 Gradle localhost "
            "소켓과 저장소 작업을 허용합니다.",
            flush=True,
        )
    while not stop.is_set():
        messages = await sqs_transport.receive_json(
            work_url,
            max_messages=1,
            wait_seconds=1 if once else 20,
            visibility_timeout=VISIBILITY_TIMEOUT,
        )
        if not messages:
            if once:
                return 0
            continue

        message = messages[0]
        try:
            processed = await process_message(work_url, event_url, message)
        except Exception as error:
            print(f"로컬 작업 실패: {error}", file=sys.stderr, flush=True)
            processed = False

        if not processed and message.get("receive_count", 1) >= 3:
            await _publish_event(event_url, {
                "type": "log",
                "run_id": (message.get("payload") or {}).get("run_id", "unknown"),
                "ticket_key": (message.get("payload") or {}).get("ticket_key", "unknown"),
                "line": "잘못된 작업 메시지를 3회 수신하여 폐기합니다.",
            })
            await sqs_transport.delete_message(work_url, message["receipt_handle"])
        if once:
            return 0 if processed else 1
    return 0


async def run_supervised(*, once: bool = False) -> int:
    """Restart the SQS worker after unexpected process-level failures."""
    try:
        max_restarts = max(0, min(int(os.environ.get("LOCAL_WORKER_MAX_RESTARTS", "5")), 20))
    except ValueError:
        max_restarts = 5
    try:
        restart_delay = max(1, min(int(os.environ.get("LOCAL_WORKER_RESTART_DELAY", "5")), 300))
    except ValueError:
        restart_delay = 5

    for restart in range(max_restarts + 1):
        try:
            return await run(once=once)
        except (KeyboardInterrupt, asyncio.CancelledError):
            raise
        except Exception as error:
            if restart >= max_restarts:
                print(
                    f"로컬 worker 자동 재시작 한도 초과 ({max_restarts}회): {error}",
                    file=sys.stderr,
                    flush=True,
                )
                return 1
            print(
                f"로컬 worker 예기치 않은 오류: {error} — "
                f"{restart_delay}초 후 자동 재시작 ({restart + 1}/{max_restarts})",
                file=sys.stderr,
                flush=True,
            )
            await asyncio.sleep(restart_delay)
    return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(run_supervised(once=os.environ.get("LOCAL_WORKER_ONCE") == "1")))
