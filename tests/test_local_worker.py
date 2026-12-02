import asyncio
import os

from harness import local_worker


def test_local_worker_executes_ticket_publishes_events_and_deletes_message(
    monkeypatch,
    tmp_path,
):
    app = local_worker.harness_app
    monkeypatch.setattr(app, "ROOT", tmp_path)
    monkeypatch.setattr(app, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(app, "LOG_FILE", tmp_path / "state" / "harness.log")
    monkeypatch.setattr(app, "QUEUE_FILE", tmp_path / "state" / "queue.json")
    (tmp_path / "state").mkdir()
    app.run_state.clear()
    app._log_listeners.clear()
    events = []
    deleted = []

    async def fake_send(queue_url, payload):
        events.append((queue_url, payload))

    async def fake_delete(queue_url, receipt_handle):
        deleted.append((queue_url, receipt_handle))

    async def fake_execute(key):
        app._log(f"{key} local execution")
        app.run_state[key].update({
            "status": "pass",
            "verdict": "PASS",
            "ended_at": "2026-10-19T20:00:00",
            "pr_url": "https://github.test/pull/1",
        })

    monkeypatch.setattr(local_worker.sqs_transport, "send_json", fake_send)
    monkeypatch.setattr(local_worker.sqs_transport, "delete_message", fake_delete)
    monkeypatch.setattr(app, "execute_ticket", fake_execute)

    result = asyncio.run(local_worker.process_message(
        "https://sqs.test/work",
        "https://sqs.test/events",
        {
            "receipt_handle": "receipt-1",
            "payload": {"run_id": "run-1", "ticket_key": "TEST-1"},
        },
    ))

    assert result is True
    assert deleted == [("https://sqs.test/work", "receipt-1")]
    payloads = [payload for _, payload in events]
    assert any(item["type"] == "log" for item in payloads)
    final_state = [item for item in payloads if item["type"] == "state"][-1]
    assert final_state["state"]["verdict"] == "PASS"
    assert final_state["state"]["pr_url"] == "https://github.test/pull/1"

    duplicate_result = asyncio.run(local_worker.process_message(
        "https://sqs.test/work",
        "https://sqs.test/events",
        {
            "receipt_handle": "receipt-2",
            "payload": {"run_id": "run-1", "ticket_key": "TEST-1"},
        },
    ))

    assert duplicate_result is True
    assert deleted[-1] == ("https://sqs.test/work", "receipt-2")
    assert sum(item["type"] == "log" for _, item in events) == 1


def test_local_worker_supervisor_restarts_after_unexpected_failure(monkeypatch):
    attempts = 0

    async def fake_run(*, once=False):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("temporary failure")
        return 0

    async def no_wait(_seconds):
        return None

    monkeypatch.setenv("LOCAL_WORKER_MAX_RESTARTS", "2")
    monkeypatch.setattr(local_worker, "run", fake_run)
    monkeypatch.setattr(local_worker.asyncio, "sleep", no_wait)

    assert asyncio.run(local_worker.run_supervised()) == 0
    assert attempts == 2


def test_local_worker_enables_trusted_codex_stages_by_default(monkeypatch):
    monkeypatch.delenv("OVERNIGHT_LOCAL_CODEX_SANDBOX", raising=False)
    monkeypatch.setattr(
        local_worker.sqs_transport,
        "require_queue_urls",
        lambda: ("work", "events"),
    )

    async def no_messages(*args, **kwargs):
        return []

    monkeypatch.setattr(local_worker.sqs_transport, "receive_json", no_messages)

    assert asyncio.run(local_worker.run(once=True)) == 0
    assert os.environ["OVERNIGHT_LOCAL_CODEX_SANDBOX"] == "danger-full-access"
