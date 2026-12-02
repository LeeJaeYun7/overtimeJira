import asyncio

from harness import worker


def _isolate_runtime(monkeypatch, tmp_path):
    monkeypatch.setattr(worker.harness_app, "ROOT", tmp_path)
    monkeypatch.setattr(worker.harness_app, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(worker.harness_app, "LOG_FILE", tmp_path / "state" / "harness.log")
    monkeypatch.setattr(worker.harness_app, "QUEUE_FILE", tmp_path / "state" / "queue.json")
    (tmp_path / "state").mkdir()
    worker.harness_app.run_state.clear()


def test_worker_exits_successfully_when_queue_is_empty(monkeypatch, tmp_path):
    _isolate_runtime(monkeypatch, tmp_path)

    async def no_candidates():
        return []

    monkeypatch.setattr(worker.harness_app, "fetch_jira_tickets", no_candidates)

    assert asyncio.run(worker.run()) == 0


def test_worker_snapshots_ticket_and_requires_pass(monkeypatch, tmp_path):
    _isolate_runtime(monkeypatch, tmp_path)
    ticket = {"key": "TEST-1", "summary": "example"}

    async def candidates():
        return [ticket]

    monkeypatch.setattr(worker.harness_app, "fetch_jira_tickets", candidates)

    async def fake_queue(keys):
        worker.harness_app.run_state[keys[0]]["verdict"] = "PASS"

    monkeypatch.setattr(worker.harness_app, "run_queue_sequentially", fake_queue)

    assert asyncio.run(worker.run()) == 0
    assert (tmp_path / "workspace" / "TEST-1" / "ticket.json").exists()


def test_dashboard_internal_scheduler_can_be_disabled(monkeypatch):
    messages = []
    monkeypatch.setenv("ENABLE_INTERNAL_SCHEDULER", "false")
    monkeypatch.setattr(worker.harness_app, "_log", messages.append)

    def unexpected_task(_coroutine):
        raise AssertionError("internal scheduler should stay disabled")

    monkeypatch.setattr(worker.harness_app.asyncio, "create_task", unexpected_task)

    asyncio.run(worker.harness_app.start_scheduler())

    assert messages == ["내부 스케줄러 비활성화 — 외부 스케줄러가 워커를 실행합니다."]
