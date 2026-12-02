"""Render Jira's original fields without asking a model to rewrite them."""

import re
from typing import Any


def adf_text(value: Any) -> str:
    """Keep text, lists, code, and link targets from Atlassian Document Format."""
    if isinstance(value, str):
        return value
    if not isinstance(value, dict):
        return ""
    kind = value.get("type")
    attrs = value.get("attrs") or {}
    if kind == "text":
        text = value.get("text", "")
        for mark in value.get("marks", []):
            href = (mark.get("attrs") or {}).get("href", "")
            if mark.get("type") == "link" and href and href != text:
                text += f" ({href})"
        return text
    if kind == "hardBreak":
        return "\n"
    if kind in {"inlineCard", "blockCard"}:
        return str(attrs.get("url", "")) + ("\n" if kind == "blockCard" else "")
    if kind in {"mention", "emoji", "media"}:
        return str(attrs.get("text") or attrs.get("shortName") or attrs.get("alt") or "")
    children = value.get("content") or []
    if kind in {"bulletList", "orderedList", "taskList"}:
        start = attrs.get("order", 1)
        lines = []
        for index, child in enumerate(children):
            text = adf_text(child).strip()
            prefix = f"{start + index}. " if kind == "orderedList" else "- "
            lines.append(prefix + text.replace("\n", "\n  "))
        return "\n".join(lines) + "\n"
    if kind == "tableRow":
        return " | ".join(adf_text(child).strip() for child in children) + "\n"
    text = "".join(adf_text(child) for child in children)
    if kind == "heading":
        return "#" * int(attrs.get("level", 1)) + " " + text + "\n"
    if kind == "codeBlock":
        return f"```{attrs.get('language', '')}\n{text}\n```\n"
    if kind in {"paragraph", "blockquote", "panel", "table"}:
        return text + "\n"
    return text


def ticket_from_issue(issue: dict) -> dict:
    """Convert a raw Jira issue to the existing dashboard/snapshot schema."""
    fields = issue["fields"]
    description = adf_text(fields.get("description")).strip()
    acceptance = []
    section = re.search(
        r"(?:^|\n)#{0,6}\s*(?:완료 조건|인수 조건|Acceptance Criteria)\s*[:：]?\s*\n"
        r"(.*?)(?=\n#{1,6}\s|\Z)", description, re.IGNORECASE | re.DOTALL,
    )
    if section:
        for line in section[1].splitlines():
            item = re.match(r"\s*(?:[-*+]\s+(?:\[[ xX]\]\s*)?|\d+[.)]\s+)(.+)", line)
            if item:
                acceptance.append(item[1])
    repo = re.search(r"https://github\.com/[\w.-]+/[\w.-]+", description)
    seconds = (fields.get("timetracking") or {}).get("originalEstimateSeconds")
    if seconds is None:
        seconds = fields.get("timeoriginalestimate")
    comments = []
    for comment in (fields.get("comment") or {}).get("comments", []):
        author = (comment.get("author") or {}).get("displayName", "")
        created = comment.get("created", "")
        body = adf_text(comment.get("body")).strip()
        header = " · ".join(part for part in (author, created) if part)
        comments.append(f"{header}\n{body}".strip())
    return {
        "key": issue["key"],
        "summary": fields.get("summary") or "",
        "status": (fields.get("status") or {}).get("name", ""),
        "priority": (fields.get("priority") or {}).get("name", ""),
        "type": (fields.get("issuetype") or {}).get("name", ""),
        "assignee": (fields.get("assignee") or {}).get("displayName", ""),
        "estimate_hours": seconds / 3600 if isinstance(seconds, (int, float)) else None,
        "description": description,
        "acceptance_criteria": acceptance,
        "comments": comments,
        "repo": repo[0] if repo else None,
    }
