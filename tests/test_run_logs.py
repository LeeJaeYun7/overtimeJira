import asyncio
import json
import uuid

import pytest

from harness import app, run_logs


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(app, "STATE_DIR", tmp_path)
    monkeypatch.setattr(app, "QUEUE_FILE", tmp_path / "queue.json")
    monkeypatch.setattr(app, "LOG_FILE", tmp_path / "harness.log")
    monkeypatch.setattr(app, "run_state", {})
    monkeypatch.setattr(app, "log_buffer", [])
    monkeypatch.setattr(app, "system_log_buffer", [])
    monkeypatch.setattr(app, "_log_listeners", [])
    monkeypatch.setenv("EXECUTION_BACKEND", "direct")
    return tmp_path


def test_concurrent_ticket_logs_and_background_refresh_do_not_mix(isolated, monkeypatch):
    async def execute(key):
        app._log(f"{key} first")
        await asyncio.sleep(0)
        app._log(f"{key} second\nmultiline detail")
        app.run_state[key]["status"] = "pass"

    async def background():
        await asyncio.sleep(0)
        app._log("대시보드 Jira 티켓 새로고침 완료: 5개")

    monkeypatch.setattr(app, "_execute_ticket", execute)

    async def scenario():
        await asyncio.gather(app.execute_ticket("OWL-12"), app.execute_ticket("OWL-16"), background())

    asyncio.run(scenario())
    runs = app.list_runs()
    assert len(runs) == 2
    for run in runs:
        page = asyncio.run(app.get_run_logs(run["key"], run["run_id"]))
        assert len(page["logs"]) == 2
        assert all(run["key"] in line for line in page["logs"])
        assert not any("새로고침" in line for line in page["logs"])
        assert "multiline detail" in page["logs"][1]
    assert len(app.system_log_buffer) == 1
    assert "새로고침" in app.system_log_buffer[0]
    assert run_logs.current_run.get() is None


def test_each_run_is_replayable_after_restart_including_legacy_hex_ids(isolated, monkeypatch):
    first, second = uuid.uuid4().hex, str(uuid.uuid4())
    for run_id, status in ((first, "fail"), (second, "pass")):
        app.run_state["OWL-12"] = {"run_id": run_id, "status": status, "executor": "service"}
        app._persist_run_state()
        run_logs.append(isolated, "OWL-12", run_id, f"{run_id} saved output")
    monkeypatch.setattr(app, "run_state", {})
    assert {r["run_id"] for r in app.list_runs("OWL-12")} == {first, second}
    assert app.list_runs("OWL-16") == []
    for run_id in (first, second):
        assert asyncio.run(app.get_run_logs("OWL-12", run_id))["logs"] == [f"{run_id} saved output"]


def test_log_tail_stays_live_until_evaluation_and_cleanup_finish(isolated, monkeypatch):
    async def scenario():
        early_pass, finish_review = asyncio.Event(), asyncio.Event()

        async def execute(key):
            app.run_state[key]["status"] = "pass"
            app._log("tests passed, review still running")
            early_pass.set()
            await finish_review.wait()
            app._log("review finished")

        monkeypatch.setattr(app, "_execute_ticket", execute)
        task = asyncio.create_task(app.execute_ticket("OWL-12"))
        await early_pass.wait()
        run_id = app.run_state["OWL-12"]["run_id"]
        during = await app.get_run_logs("OWL-12", run_id)
        assert during["status"] == "pass" and during["log_complete"] is False
        finish_review.set()
        await task
        after = await app.get_run_logs("OWL-12", run_id, during["cursor"])
        assert after["logs"] == [app.log_buffer[-1]]
        assert after["log_complete"] is True

    asyncio.run(scenario())


def test_cursor_pages_unicode_without_duplicates_and_keeps_incomplete_writes(tmp_path, monkeypatch):
    monkeypatch.setattr(run_logs, "PAGE_BYTES", 1)
    key, run_id = "OWL-12", uuid.uuid4().hex
    run_logs.append(tmp_path, key, run_id, "한글 첫 줄")
    run_logs.append(tmp_path, key, run_id, "두 번째 줄")
    path = run_logs.directory(tmp_path, key, run_id) / "dashboard.log.jsonl"
    first = run_logs.page(path, 0)
    second = run_logs.page(path, first["cursor"])
    assert first["logs"] + second["logs"] == ["한글 첫 줄", "두 번째 줄"]
    assert second["log_eof"]
    assert run_logs.page(path, second["cursor"])["logs"] == []
    with path.open("ab") as f:
        f.write(b'{"message":"partial')
    incomplete = run_logs.page(path, second["cursor"])
    assert incomplete["cursor"] == second["cursor"] and not incomplete["log_eof"]
    with path.open("ab") as f:
        f.write(b'"}\n')
    assert run_logs.page(path, incomplete["cursor"])["logs"] == ["partial"]


def test_legacy_filter_does_not_mix_similar_ticket_keys_or_system_logs(isolated):
    app.LOG_FILE.write_text("system refresh\nOWL-120 wrong\n[OWL-12] actual\nOWL-16 other\nOWL-12-F1 not an exact key\n")
    page = app.get_legacy_ticket_logs("OWL-12")
    assert page["logs"] == ["[OWL-12] actual"]
    assert page["legacy"] is True


def test_remote_event_is_archived_under_explicit_ticket(isolated):
    run_id = uuid.uuid4().hex
    asyncio.run(app._apply_remote_event({"type": "state", "ticket_key": "OWL-12", "run_id": run_id,
                                       "state": {"status": "running", "executor": "local"}}))
    asyncio.run(app._apply_remote_event({"type": "log", "ticket_key": "OWL-12", "run_id": run_id,
                                       "line": "worker output without ticket prefix"}))
    page = asyncio.run(app.get_run_logs("OWL-12", run_id))
    assert page["logs"] == ["worker output without ticket prefix"]
    assert not app.system_log_buffer


@pytest.mark.parametrize("key,run_id,cursor", [("../escape", uuid.uuid4().hex, 0),
    ("OWL-12", "../../secret", 0), ("OWL-12", uuid.uuid4().hex, -1)])
def test_log_read_rejects_path_traversal_and_invalid_cursor(isolated, key, run_id, cursor):
    assert asyncio.run(app.get_run_logs(key, run_id, cursor)).status_code == 400


def test_log_queries_do_not_start_or_change_work(isolated, monkeypatch):
    key, run_id = "OWL-12", uuid.uuid4().hex
    app.run_state[key] = {"run_id": run_id, "status": "fail", "executor": "service"}
    app._persist_run_state()
    before = app.QUEUE_FILE.read_bytes()
    app.list_runs(key)
    asyncio.run(app.get_run_logs(key, run_id))
    app.get_legacy_ticket_logs(key)
    assert app.QUEUE_FILE.read_bytes() == before
    assert json.loads(before)[key]["status"] == "fail"


def test_new_queued_run_keeps_its_creation_time_and_sorts_before_old_history(isolated):
    old, new = uuid.uuid4().hex, uuid.uuid4().hex
    run_logs.save(isolated, "OWL-12", {"run_id": old, "status": "fail", "started_at": "2020-01-01T00:00:00Z"})
    app.run_state["OWL-12"] = {"run_id": new, "status": "queued", "started_at": None}
    app._persist_run_state()
    rows = app.list_runs("OWL-12")
    assert rows[0]["run_id"] == new
    assert rows[0]["created_at"]
