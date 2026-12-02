from harness.jira_content import adf_text, ticket_from_issue


def text(value):
    return {"type": "text", "text": value}


def test_original_adf_preserves_links_lists_code_and_comments():
    document = {"type": "doc", "content": [
        {"type": "heading", "attrs": {"level": 2}, "content": [text("완료 조건")]},
        {"type": "bulletList", "content": [
            {"type": "listItem", "content": [{"type": "paragraph", "content": [text("경계값 30% 검증")]}]},
            {"type": "listItem", "content": [{"type": "paragraph", "content": [text("권한 검사")]}]},
        ]},
        {"type": "heading", "attrs": {"level": 2}, "content": [text("대상 저장소")]},
        {"type": "paragraph", "content": [{"type": "text", "text": "저장소", "marks": [
            {"type": "link", "attrs": {"href": "https://github.com/example/project"}}
        ]}]},
        {"type": "codeBlock", "attrs": {"language": "bash"}, "content": [text("npm test\nnpm run build")]},
    ]}
    issue = {"key": "OWL-12", "fields": {
        "summary": "원문", "description": document,
        "status": {"name": "할 일"}, "priority": {"name": "Medium"},
        "issuetype": {"name": "버그"}, "assignee": None,
        "timetracking": {"originalEstimateSeconds": 5400},
        "comment": {"comments": [{"author": {"displayName": "Tom"},
            "created": "2026-10-30", "body": {"type": "doc", "content": [
                {"type": "paragraph", "content": [text("원문 댓글\n정책 확인 완료")]}
            ]}}]},
    }}
    ticket = ticket_from_issue(issue)
    assert ticket["acceptance_criteria"] == ["경계값 30% 검증", "권한 검사"]
    assert ticket["repo"] == "https://github.com/example/project"
    assert ticket["estimate_hours"] == 1.5
    assert "```bash\nnpm test\nnpm run build\n```" in ticket["description"]
    assert ticket["comments"] == ["Tom · 2026-10-30\n원문 댓글\n정책 확인 완료"]


def test_long_plain_description_is_not_truncated_or_rewritten():
    description = "원문 그대로\n" * 10000
    result = ticket_from_issue({"key": "OWL-12", "fields": {"description": description}})
    assert result["description"] == description.strip()
    assert result["acceptance_criteria"] == []
    assert result["comments"] == []


def test_adf_table_and_inline_elements_keep_their_text():
    assert adf_text({"type": "mention", "attrs": {"text": "@Tom"}}) == "@Tom"
    assert adf_text({"type": "inlineCard", "attrs": {"url": "https://example.com"}}) == "https://example.com"
    row = {"type": "tableRow", "content": [
        {"type": "tableCell", "content": [{"type": "paragraph", "content": [text("기준")]}]},
        {"type": "tableCell", "content": [{"type": "paragraph", "content": [text("30%")]}]},
    ]}
    assert adf_text(row) == "기준 | 30%\n"
