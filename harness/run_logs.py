"""Durable ticket/run logs shared by dashboard execution backends."""

from contextvars import ContextVar
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import uuid

current_run: ContextVar[tuple[str, str] | None] = ContextVar("current_log_run", default=None)
KEY = re.compile(r"[A-Z][A-Z0-9_]*-[1-9][0-9]*\Z")
PAGE_BYTES = 256 * 1024


def validate(key: str, run_id: str | None = None) -> None:
    if not isinstance(key, str) or not KEY.fullmatch(key):
        raise ValueError("invalid ticket key")
    if run_id is not None:
        parsed = uuid.UUID(run_id)
        if run_id not in (str(parsed), parsed.hex):
            raise ValueError("invalid run id")


def directory(root: Path, key: str, run_id: str) -> Path:
    validate(key, run_id)
    return root / "run-history" / key / run_id


def save(root: Path, key: str, state: dict) -> None:
    path = directory(root, key, state["run_id"]) / "run.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {**state, "key": key}
    if path.exists():
        try:
            record.setdefault("created_at", json.loads(path.read_text())["created_at"])
        except (OSError, ValueError, KeyError, TypeError):
            pass
    record.setdefault("created_at", datetime.now(timezone.utc).isoformat())
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(record, ensure_ascii=False, default=str), encoding="utf-8")
    temporary.replace(path)


def append(root: Path, key: str, run_id: str, line: str) -> None:
    path = directory(root, key, run_id) / "dashboard.log.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"message": line}, ensure_ascii=False) + "\n")


def runs(root: Path, active: dict, key: str | None = None) -> list[dict]:
    if key:
        validate(key)
    records = {}
    for path in (root / "run-history").glob("*/*/run.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            validate(record["key"], record["run_id"])
            if path.parent.name != record["run_id"] or path.parent.parent.name != record["key"]:
                continue
            records[(record["key"], record["run_id"])] = record
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            continue
    for ticket, state in active.items():
        try:
            validate(ticket, state["run_id"])
            identity = (ticket, state["run_id"])
            records[identity] = {**records.get(identity, {}), **state, "key": ticket}
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
    return sorted(
        (r for r in records.values() if not key or r["key"] == key),
        key=lambda r: str(r.get("started_at") or r.get("created_at") or ""), reverse=True,
    )


def page(path: Path, cursor: int, ticket: str | None = None) -> dict:
    """Byte cursors retain incomplete writes and never replay consumed lines."""
    if not isinstance(cursor, int) or isinstance(cursor, bool) or cursor < 0:
        raise ValueError("invalid cursor")
    if ticket:
        validate(ticket)
    if not path.exists():
        return {"logs": [], "cursor": 0, "log_eof": True}
    pattern = re.compile(r"(?<![A-Z0-9_-])" + re.escape(ticket) + r"(?![A-Z0-9_-])") if ticket else None
    logs = []
    size = path.stat().st_size
    with path.open("rb") as stream:
        stream.seek(min(cursor, size))
        start = next_cursor = stream.tell()
        for _ in range(200):
            raw = stream.readline()
            if not raw or not raw.endswith(b"\n"):
                break
            next_cursor = stream.tell()
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            if pattern:
                if pattern.search(line):
                    logs.append(line)
            else:
                try:
                    logs.append(json.loads(line)["message"])
                except (ValueError, TypeError, KeyError):
                    logs.append(line)
            if next_cursor - start >= PAGE_BYTES:
                break
    return {"logs": logs, "cursor": next_cursor, "log_eof": next_cursor >= size}
