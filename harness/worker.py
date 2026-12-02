"""One-shot ECS worker for unattended overnight Jira processing."""
import asyncio
import sys

from harness import app as harness_app


async def run() -> int:
    candidates = await harness_app.fetch_jira_tickets()
    if not candidates:
        harness_app._log("📭 처리할 Jira 티켓이 없습니다.")
        return 0

    harness_app.snapshot_tickets(candidates)
    keys: list[str] = []
    for ticket in candidates:
        key = ticket["key"]
        harness_app.run_state[key] = {
            "status": "queued",
            "started_at": None,
            "ended_at": None,
            "verdict": None,
            "pr_url": None,
        }
        keys.append(key)

    await harness_app.run_queue_sequentially(keys)
    failed = [
        key for key in keys
        if harness_app.run_state.get(key, {}).get("verdict") != "PASS"
    ]
    if failed:
        harness_app._log(f"❌ 실패 티켓: {', '.join(failed)}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
