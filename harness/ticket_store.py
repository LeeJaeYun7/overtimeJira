"""Local Jira ticket snapshots and mock-data fallback."""

import json
from pathlib import Path


def load_ticket(key: str, root: Path) -> dict | None:
    """Load an AgentCore-created workspace snapshot, then fall back to mock data."""
    snapshot = root / "workspace" / key / "ticket.json"
    if snapshot.exists():
        with open(snapshot) as file:
            return json.load(file)

    paths = list(root.glob(f"mock/projects/*/tickets/{key}.json"))
    if paths:
        with open(paths[0]) as file:
            return json.load(file)
    return None


def load_cached_tickets(root: Path, *, include_mock: bool = True) -> list[dict]:
    """Return cached snapshots, optionally seeded with local mock tickets."""
    tickets: dict[str, dict] = {}
    if include_mock:
        for path in sorted(root.glob("mock/projects/*/tickets/*.json")):
            with open(path) as file:
                ticket = json.load(file)
            tickets[ticket["key"]] = ticket

    for path in sorted(root.glob("workspace/*/ticket.json")):
        with open(path) as file:
            ticket = json.load(file)
        if ticket.get("key"):
            tickets[ticket["key"]] = ticket
    return list(tickets.values())
