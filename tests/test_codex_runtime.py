import asyncio
import json
from datetime import timedelta

from fastapi import BackgroundTasks

from harness import app as harness_app


def test_dashboard_time_defaults_to_korea_standard_time():
    assert harness_app._now().utcoffset() == timedelta(hours=9)


def test_log_stream_resumes_after_last_delivered_event():
    assert harness_app._log_stream_start_index("4", "0", 10) == 5
    assert harness_app._log_stream_start_index(None, "7", 10) == 7
    assert harness_app._log_stream_start_index("99", None, 10) == 10
    assert harness_app._log_stream_start_index("invalid", "invalid", 10) == 0


def test_dashboard_sse_tracks_event_ids_to_avoid_replaying_logs():
    assert "lastLogEventId" in harness_app.HTML
    assert "/api/logs?scope=system&since=" in harness_app.HTML
    assert "e.lastEventId" in harness_app.HTML


def test_unchanged_jira_refresh_does_not_repeat_success_log(monkeypatch):
    ticket = {"key": "OWL-1", "summary": "same"}
    harness_app._jira_ticket_cache = [ticket]
    harness_app._jira_ticket_cache_initialized = True
    harness_app._jira_ticket_cache_refreshed_at = 0.0
    messages = []

    async def fake_fetch(**kwargs):
        assert kwargs == {"include_details": False}
        return [dict(ticket)]

    monkeypatch.setattr(harness_app, "fetch_jira_tickets", fake_fetch)
    monkeypatch.setattr(harness_app, "_log", messages.append)

    asyncio.run(harness_app._refresh_jira_ticket_cache())

    assert messages == []


def test_decode_agent_message_event():
    line = json.dumps({
        "type": "item.completed",
        "item": {"type": "agent_message", "text": "done"},
    })

    display, final_message, thread_id = harness_app._decode_codex_event(line)

    assert display == "done"
    assert final_message == "done"
    assert thread_id is None


def test_decode_thread_started_event():
    line = json.dumps({"type": "thread.started", "thread_id": "thread-123"})

    display, final_message, thread_id = harness_app._decode_codex_event(line)

    assert display is None
    assert final_message is None
    assert thread_id == "thread-123"


def test_decode_non_json_output_is_still_visible():
    display, final_message, thread_id = harness_app._decode_codex_event("warning")

    assert display == "warning"
    assert final_message is None
    assert thread_id is None


def test_decode_event_ignores_non_object_item():
    line = json.dumps({"type": "item.completed", "item": "unexpected"})

    display, final_message, thread_id = harness_app._decode_codex_event(line)

    assert display is None
    assert final_message is None
    assert thread_id is None
    assert harness_app._classify_codex_failure_event(line) is None


def test_successful_command_output_does_not_replay_historical_sandbox_failure():
    line = json.dumps({
        "type": "item.completed",
        "item": {
            "type": "command_execution",
            "status": "completed",
            "exit_code": 0,
            "aggregated_output": (
                "Prior run failed in DaemonTcpServerConnector with "
                "SocketException: Operation not permitted"
            ),
        },
    })

    assert harness_app._classify_codex_failure_event(line) is None


def test_failed_command_output_detects_current_sandbox_failure():
    line = json.dumps({
        "type": "item.completed",
        "item": {
            "type": "command_execution",
            "status": "failed",
            "exit_code": 1,
            "aggregated_output": (
                "DaemonTcpServerConnector: "
                "java.net.SocketException: Operation not permitted"
            ),
        },
    })

    assert harness_app._classify_codex_failure_event(line) == (
        harness_app.CODEX_SANDBOX_LOCAL_BIND_ERROR
    )


def test_agent_summary_does_not_turn_historical_failure_into_current_failure():
    line = json.dumps({
        "type": "item.completed",
        "item": {
            "type": "agent_message",
            "text": "Recovered from SocketException: Operation not permitted",
        },
    })

    assert harness_app._classify_codex_failure_event(line) is None


def test_codex_error_event_detects_rate_limit():
    line = json.dumps({
        "type": "error",
        "message": "exceeded retry limit: 429 Too Many Requests",
    })

    assert harness_app._classify_codex_failure_event(line) == (
        harness_app.CODEX_RATE_LIMIT_ERROR
    )


def test_codex_command_uses_deployment_model(monkeypatch):
    monkeypatch.setenv("CODEX_MODEL", "global.openai.gpt-6-sol")

    command = harness_app._build_codex_command("codex", "workspace-write")

    assert command[-2:] == ["--model", "global.openai.gpt-6-sol"]


def test_codex_workspace_write_uses_explicit_sandbox_and_never_asks_for_approval():
    command = harness_app._build_codex_command("codex", "workspace-write")

    assert command[command.index("--sandbox") + 1] == "workspace-write"
    assert command[command.index("--ask-for-approval") + 1] == "never"
    assert command[command.index("--config") + 1] == (
        "sandbox_workspace_write.network_access=true"
    )
    assert command.index("--config") < command.index("exec")
    assert "--approve-for-me" not in command


def test_codex_read_only_evaluator_uses_read_only_sandbox_without_approval_prompts():
    command = harness_app._build_codex_command("codex", "read-only")

    assert "--approve-for-me" not in command
    assert command[command.index("--sandbox") + 1] == "read-only"
    assert command[command.index("--ask-for-approval") + 1] == "never"
    assert command.index("--sandbox") < command.index("exec")
    assert command.index("--ask-for-approval") < command.index("exec")
    assert "sandbox_workspace_write.network_access=true" not in command


def test_local_worker_sandbox_is_limited_to_initializer_and_runner(monkeypatch):
    monkeypatch.setenv("OVERNIGHT_LOCAL_CODEX_SANDBOX", "danger-full-access")

    assert harness_app._codex_sandbox_for_stage("planner") == "workspace-write"
    assert harness_app._codex_sandbox_for_stage("initializer") == "danger-full-access"
    assert harness_app._codex_sandbox_for_stage("runner") == "danger-full-access"


def test_invalid_local_worker_sandbox_falls_back_to_workspace_write(monkeypatch, tmp_path):
    monkeypatch.setattr(harness_app, "LOG_FILE", tmp_path / "harness.log")
    monkeypatch.setenv("OVERNIGHT_LOCAL_CODEX_SANDBOX", "invalid")

    assert harness_app._codex_sandbox_for_stage("runner") == "workspace-write"


def test_codex_session_accepts_large_jsonl_events(monkeypatch):
    captured = {}

    class EmptyStdout:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

    class FakeProcess:
        stdout = EmptyStdout()
        returncode = 0

        async def wait(self):
            return self.returncode

    async def fake_create_subprocess_exec(*args, **kwargs):
        captured.update(kwargs)
        return FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)

    ok, message = asyncio.run(
        harness_app._run_codex_session(
            "OWL-12",
            "codex",
            "plan",
            track_thread=False,
        )
    )

    assert ok is True
    assert message == ""
    assert captured["limit"] == harness_app.CODEX_JSONL_STREAM_LIMIT
    assert captured["limit"] > 64 * 1024
    assert captured["env"]["GRADLE_USER_HOME"] == str(
        harness_app.ROOT / ".runtime" / "gradle"
    )


def test_codex_stage_retries_from_checkpoint_after_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(harness_app, "LOG_FILE", tmp_path / "harness.log")
    checkpoint = tmp_path / "discovery.json"
    attempts = []

    async def fake_session(*args, **kwargs):
        attempts.append(kwargs["prompt"])
        if len(attempts) == 2:
            checkpoint.write_text("{}")
            return True, "done"
        return False, "failed"

    monkeypatch.setattr(harness_app, "_run_codex_session", fake_session)

    completed = asyncio.run(harness_app._run_codex_stage_with_retries(
        key="OWL-12",
        stage="planner",
        codex_bin="codex",
        prompt="plan",
        is_complete=checkpoint.exists,
    ))

    assert completed is True
    assert len(attempts) == 2
    assert "previous attempt failed" in attempts[1].lower()


def test_codex_stage_rate_limit_uses_backoff_without_consuming_attempt(monkeypatch, tmp_path):
    monkeypatch.setattr(harness_app, "LOG_FILE", tmp_path / "harness.log")
    monkeypatch.setenv("OVERNIGHT_RATE_LIMIT_BACKOFF_SECONDS", "1")
    harness_app.run_state.clear()
    checkpoint = tmp_path / "done.json"
    calls = []
    sleeps = []

    async def fake_session(key, *args, **kwargs):
        calls.append(kwargs["prompt"])
        if len(calls) == 1:
            harness_app.run_state.setdefault(key, {})["codex_error_kind"] = (
                harness_app.CODEX_RATE_LIMIT_ERROR
            )
            return False, ""
        harness_app.run_state[key].pop("codex_error_kind", None)
        checkpoint.write_text("{}")
        return True, "done"

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(harness_app, "_run_codex_session", fake_session)
    monkeypatch.setattr(harness_app.asyncio, "sleep", fake_sleep)

    completed = asyncio.run(harness_app._run_codex_stage_with_retries(
        key="OWL-12",
        stage="runner",
        codex_bin="codex",
        prompt="run",
        is_complete=checkpoint.exists,
        default_attempts=1,
    ))

    assert completed is True
    assert len(calls) == 2
    assert sleeps == [1]
    assert "previous attempt failed" not in calls[1].lower()


def test_codex_stage_stops_immediately_for_sandbox_local_bind(monkeypatch, tmp_path):
    monkeypatch.setattr(harness_app, "LOG_FILE", tmp_path / "harness.log")
    harness_app.run_state.clear()
    calls = 0

    async def fake_session(key, *args, **kwargs):
        nonlocal calls
        calls += 1
        harness_app.run_state.setdefault(key, {})["codex_error_kind"] = (
            harness_app.CODEX_SANDBOX_LOCAL_BIND_ERROR
        )
        return True, "blocked"

    monkeypatch.setattr(harness_app, "_run_codex_session", fake_session)

    completed = asyncio.run(harness_app._run_codex_stage_with_retries(
        key="OWL-12",
        stage="runner",
        codex_bin="codex",
        prompt="run",
        is_complete=lambda: False,
        default_attempts=5,
    ))

    assert completed is False
    assert calls == 1


def test_runner_progress_resets_failure_budget_and_ignores_stale_bind_error(
    monkeypatch,
    tmp_path,
):
    root = tmp_path
    state_dir = root / "state"
    workspace = root / "workspace" / "OWL-12"
    state_dir.mkdir()
    workspace.mkdir(parents=True)
    features_path = workspace / "features.json"
    state_path = state_dir / "loop-state-OWL-12.json"
    features_path.write_text(json.dumps({
        "features": [
            {"id": "OWL-12-F01", "passes": False},
            {"id": "OWL-12-F02", "passes": False},
        ],
    }))
    state_path.write_text(json.dumps({
        "ticket": "OWL-12",
        "phase": "implementation",
        "final_verify": None,
        "next_feature": "OWL-12-F01",
    }))

    monkeypatch.setattr(harness_app, "ROOT", root)
    monkeypatch.setattr(harness_app, "STATE_DIR", state_dir)
    monkeypatch.setattr(harness_app, "LOG_FILE", state_dir / "harness.log")
    harness_app.run_state.clear()
    prompts = []

    async def fake_session(key, *args, **kwargs):
        prompts.append(kwargs["prompt"])
        if len(prompts) == 1:
            features_path.write_text(json.dumps({
                "features": [
                    {"id": "OWL-12-F01", "passes": True},
                    {"id": "OWL-12-F02", "passes": False},
                ],
            }))
            state_path.write_text(json.dumps({
                "ticket": key,
                "phase": "implementation",
                "final_verify": None,
                "last_completed_feature": "OWL-12-F01",
                "next_feature": "OWL-12-F02",
            }))
            harness_app.run_state.setdefault(key, {})["codex_error_kind"] = (
                harness_app.CODEX_SANDBOX_LOCAL_BIND_ERROR
            )
            return True, "feature complete"

        state_path.write_text(json.dumps({
            "ticket": key,
            "phase": "done",
            "final_verify": "pass",
            "last_completed_feature": "OWL-12-F02",
            "next_feature": None,
        }))
        return True, "ticket complete"

    monkeypatch.setattr(harness_app, "_run_codex_session", fake_session)

    completed = asyncio.run(harness_app._run_codex_stage_with_retries(
        key="OWL-12",
        stage="runner",
        codex_bin="codex",
        prompt="run",
        is_complete=lambda: json.loads(state_path.read_text())["final_verify"] == "pass",
        progress_marker=lambda: harness_app._runner_progress_marker("OWL-12"),
        default_attempts=1,
    ))

    assert completed is True
    assert len(prompts) == 2
    assert all("previous attempt failed" not in prompt.lower() for prompt in prompts)
    assert "codex_error_kind" not in harness_app.run_state["OWL-12"]


def test_evaluator_needs_work_returns_state_to_implementation(monkeypatch, tmp_path):
    monkeypatch.setattr(harness_app, "STATE_DIR", tmp_path)
    state_file = tmp_path / "loop-state-OWL-12.json"
    state_file.write_text(json.dumps({
        "ticket": "OWL-12",
        "phase": "done",
        "final_verify": "pass",
    }))

    harness_app._mark_evaluation_needs_work("OWL-12")

    state = json.loads(state_file.read_text())
    assert state["phase"] == "implementation"
    assert state["final_verify"] is None
    assert state["evaluation_feedback"] == "state/evaluator-result-OWL-12.json"


def test_execute_ticket_resumes_after_completed_initialization(monkeypatch, tmp_path):
    state_dir = tmp_path / "state"
    workspace = tmp_path / "workspace" / "OWL-12"
    state_dir.mkdir()
    workspace.mkdir(parents=True)
    (workspace / "ticket.json").write_text("{}")
    (workspace / "discovery.json").write_text(json.dumps({"blocked": False}))
    (workspace / "features.json").write_text("[]")
    (workspace / "PROGRESS.md").write_text("initialized")
    (workspace / "init.sh").write_text("#!/bin/sh\n")
    loop_state = state_dir / "loop-state-OWL-12.json"
    loop_state.write_text(json.dumps({"ticket": "OWL-12", "final_verify": None}))

    monkeypatch.setattr(harness_app, "ROOT", tmp_path)
    monkeypatch.setattr(harness_app, "STATE_DIR", state_dir)
    monkeypatch.setattr(harness_app, "LOG_FILE", state_dir / "harness.log")
    monkeypatch.setattr(harness_app, "QUEUE_FILE", state_dir / "queue.json")
    monkeypatch.setattr(harness_app, "_find_codex", lambda: "codex")
    harness_app.run_state.clear()
    prompts = []

    async def fake_session(key, codex_bin, prompt, **kwargs):
        prompts.append(prompt)
        loop_state.write_text(json.dumps({"ticket": key, "final_verify": "pass"}))
        return True, "done"

    async def fake_evaluator(*args, **kwargs):
        return "PASS"

    async def fake_pr(*args, **kwargs):
        return "https://github.test/pull/12"

    async def fake_report(*args, **kwargs):
        return None

    monkeypatch.setattr(harness_app, "_run_codex_session", fake_session)
    monkeypatch.setattr(harness_app, "_run_evaluator", fake_evaluator)
    monkeypatch.setattr(harness_app, "create_pr_for_key", fake_pr)
    monkeypatch.setattr(harness_app, "_report_pr_to_jira", fake_report)

    asyncio.run(harness_app.execute_ticket("OWL-12"))

    assert len(prompts) == 1
    assert "$overnight-runner" in prompts[0]
    assert harness_app.run_state["OWL-12"]["verdict"] == "PASS"


def test_execute_ticket_skips_runner_after_final_verification_pass(monkeypatch, tmp_path):
    state_dir = tmp_path / "state"
    workspace = tmp_path / "workspace" / "OWL-12"
    state_dir.mkdir()
    workspace.mkdir(parents=True)
    (workspace / "ticket.json").write_text("{}")
    (workspace / "discovery.json").write_text(json.dumps({"blocked": False}))
    (workspace / "features.json").write_text("[]")
    (workspace / "PROGRESS.md").write_text("verified")
    (workspace / "init.sh").write_text("#!/bin/sh\n")
    (state_dir / "loop-state-OWL-12.json").write_text(
        json.dumps({"ticket": "OWL-12", "final_verify": "pass"})
    )

    monkeypatch.setattr(harness_app, "ROOT", tmp_path)
    monkeypatch.setattr(harness_app, "STATE_DIR", state_dir)
    monkeypatch.setattr(harness_app, "LOG_FILE", state_dir / "harness.log")
    monkeypatch.setattr(harness_app, "QUEUE_FILE", state_dir / "queue.json")
    monkeypatch.setattr(harness_app, "_find_codex", lambda: "codex")
    harness_app.run_state.clear()

    async def unexpected_session(*args, **kwargs):
        raise AssertionError("completed planner, initializer, and runner must be skipped")

    async def fake_evaluator(*args, **kwargs):
        return "PASS"

    async def fake_pr(*args, **kwargs):
        return "https://github.test/pull/12"

    async def fake_report(*args, **kwargs):
        return None

    monkeypatch.setattr(harness_app, "_run_codex_session", unexpected_session)
    monkeypatch.setattr(harness_app, "_run_evaluator", fake_evaluator)
    monkeypatch.setattr(harness_app, "create_pr_for_key", fake_pr)
    monkeypatch.setattr(harness_app, "_report_pr_to_jira", fake_report)

    asyncio.run(harness_app.execute_ticket("OWL-12"))

    assert harness_app.run_state["OWL-12"]["verdict"] == "PASS"
    assert harness_app.run_state["OWL-12"]["pr_url"] == "https://github.test/pull/12"


def test_owl_jira_discovery_snapshots_tickets(monkeypatch, tmp_path):
    monkeypatch.setattr(harness_app, "ROOT", tmp_path)
    ticket = {
        "key": "TEST-1",
        "summary": "example",
        "status": "To Do",
        "priority": "Medium",
        "type": "Task",
        "assignee": "",
        "estimate_hours": None,
        "description": "details",
        "acceptance_criteria": [],
        "comments": [],
        "repo": None,
    }

    async def fake_search(*args, **kwargs):
        return [ticket]

    monkeypatch.setattr(harness_app.owl_jira, "search_issues", fake_search)

    result = asyncio.run(harness_app.fetch_jira_tickets("key = TEST-1"))

    assert result == [ticket]
    snapshot = tmp_path / "workspace" / "TEST-1" / "ticket.json"
    assert json.loads(snapshot.read_text()) == ticket


def test_aws_dashboard_lists_live_jira_without_mock_tickets(monkeypatch, tmp_path):
    monkeypatch.setattr(harness_app, "ROOT", tmp_path)
    monkeypatch.setenv("TICKET_SOURCE", "jira")
    monkeypatch.setenv("JIRA_TICKET_CACHE_SECONDS", "300")
    harness_app._jira_ticket_cache = []
    harness_app._jira_ticket_cache_initialized = False
    harness_app._jira_ticket_cache_refreshed_at = 0.0
    harness_app._jira_ticket_refresh_task = None

    mock_dir = tmp_path / "mock" / "projects" / "CHRG" / "tickets"
    mock_dir.mkdir(parents=True)
    (mock_dir / "CHRG-1.json").write_text(json.dumps({
        "key": "CHRG-1",
        "summary": "mock",
    }))

    calls = 0
    live_ticket = {"key": "REAL-7", "summary": "live Jira"}

    async def fake_fetch(**kwargs):
        nonlocal calls
        assert kwargs == {"include_details": False}
        calls += 1
        return [live_ticket]

    monkeypatch.setattr(harness_app, "fetch_jira_tickets", fake_fetch)

    async def read_twice():
        return await harness_app.list_tickets(), await harness_app.list_tickets()

    first, second = asyncio.run(read_twice())

    assert [ticket["key"] for ticket in first] == ["REAL-7"]
    assert [ticket["key"] for ticket in second] == ["REAL-7"]
    assert calls == 1


def test_dashboard_separates_ticket_detail_from_execution_selection():
    html = harness_app.HTML

    assert 'id="ticket-detail-modal"' in html
    assert 'onclick="showTicketDetail(this.dataset.key)"' in html
    assert "toggleSelect(this.closest('.ticket').dataset.key)" in html
    assert "ticket.description" in html
    assert "ticket.acceptance_criteria" in html
    assert "ticket.comments" in html
    assert "repositoryLink(ticket.repo)" in html
    assert "estimate_hours >= 3" not in html
    assert "바이브코딩" not in html


def test_dashboard_queues_selected_ticket_for_local_worker(monkeypatch, tmp_path):
    monkeypatch.setattr(harness_app, "ROOT", tmp_path)
    monkeypatch.setattr(harness_app, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(harness_app, "LOG_FILE", tmp_path / "state" / "harness.log")
    monkeypatch.setattr(harness_app, "QUEUE_FILE", tmp_path / "state" / "queue.json")
    (tmp_path / "state").mkdir()
    monkeypatch.setenv("EXECUTION_BACKEND", "sqs-local")
    monkeypatch.setenv("LOCAL_WORK_QUEUE_URL", "https://sqs.test/work")
    monkeypatch.setenv("LOCAL_EVENT_QUEUE_URL", "https://sqs.test/events")
    harness_app.run_state.clear()
    sent = []

    async def fake_send(queue_url, payload):
        sent.append((queue_url, payload))

    monkeypatch.setattr(harness_app.sqs_transport, "send_json", fake_send)

    response = asyncio.run(
        harness_app.start_queue({"keys": ["TEST-1", "TEST-2"]}, BackgroundTasks())
    )

    assert response["queued"] == ["TEST-1", "TEST-2"]
    assert response["executor"] == "local"
    assert sent[0][0] == "https://sqs.test/work"
    assert sent[0][1]["ticket_key"] == "TEST-1"
    assert sent[0][1]["run_id"] == response["run_ids"]["TEST-1"]
    assert sent[0][1]["batch_id"] == response["batch_id"]
    assert sent[1][1]["ticket_key"] == "TEST-2"
    assert sent[1][1]["run_id"] != sent[0][1]["run_id"]
    assert harness_app.run_state["TEST-1"]["status"] == "queued"


def test_dashboard_applies_matching_local_worker_events(monkeypatch, tmp_path):
    monkeypatch.setattr(harness_app, "LOG_FILE", tmp_path / "harness.log")
    harness_app.run_state.clear()
    harness_app.log_buffer.clear()
    harness_app.run_state["TEST-1"] = {"run_id": "run-1", "status": "queued"}

    asyncio.run(harness_app._apply_remote_event({
        "type": "log",
        "run_id": "run-1",
        "ticket_key": "TEST-1",
        "line": "[12:00:00] local log",
    }))

    assert harness_app.log_buffer[-1] == "[12:00:00] local log"


def test_report_pr_comments_and_transitions(monkeypatch, tmp_path):
    monkeypatch.setattr(harness_app, "LOG_FILE", tmp_path / "harness.log")
    monkeypatch.setenv("JIRA_REVIEW_STATUS", "Review")
    calls = []

    async def fake_comment(key, text):
        calls.append(("comment", key, text))
        return "commented"

    async def fake_transition(key, status):
        calls.append(("transition", key, status))
        return {
            "changed": True,
            "from_status": "To Do",
            "to_status": status,
            "available_destinations": [status],
            "reason": "",
        }

    monkeypatch.setattr(harness_app.owl_jira, "add_comment", fake_comment)
    monkeypatch.setattr(harness_app.owl_jira, "transition_issue", fake_transition)

    asyncio.run(harness_app._report_pr_to_jira("TEST-1", "https://example.test/pr/1"))

    assert calls == [
        ("comment", "TEST-1", "OvertimeJira 구현과 독립 검증이 완료되었습니다.\nPR: https://example.test/pr/1"),
        ("transition", "TEST-1", "Review"),
    ]


def test_evaluator_accepts_structured_pass(monkeypatch, tmp_path):
    monkeypatch.setattr(harness_app, "STATE_DIR", tmp_path)

    async def fake_session(*args, **kwargs):
        return True, json.dumps({
            "verdict": "PASS",
            "summary": "all evidence verified",
            "issues": [],
        })

    monkeypatch.setattr(harness_app, "_run_codex_session", fake_session)
    result = asyncio.run(harness_app._run_evaluator("TEST-1", "/usr/bin/codex"))

    assert result == "PASS"
    saved = json.loads((tmp_path / "evaluator-result-TEST-1.json").read_text())
    assert saved["verdict"] == "PASS"


def test_evaluator_fails_closed_on_invalid_output(monkeypatch):
    async def fake_session(*args, **kwargs):
        return True, "not-json"

    monkeypatch.setattr(harness_app, "_run_codex_session", fake_session)
    result = asyncio.run(harness_app._run_evaluator("TEST-1", "/usr/bin/codex"))

    assert result == "ERROR"
