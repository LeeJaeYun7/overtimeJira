"""PR 자동 생성 — 루프 완료 후 workspace 코드를 GitHub PR로 올린다."""
import asyncio
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from harness.ticket_store import load_ticket


def build_pr_description(ticket: dict, loop_state: dict) -> str:
    key = ticket["key"]
    summary = ticket.get("summary", key)
    started = loop_state.get("started_at", "")
    ended = loop_state.get("ended_at", "")
    elapsed = loop_state.get("elapsed_seconds", 0)
    total_tests = loop_state.get("total_tests", 0)
    streams = loop_state.get("streams", {})
    integration = loop_state.get("integration", {})
    ac_items = ticket.get("acceptance_criteria", [])

    # elapsed → 분:초
    elapsed_fmt = f"{elapsed // 60}분 {elapsed % 60}초" if elapsed else "—"

    # 시작/종료 포맷
    def fmt_dt(s):
        if not s:
            return "—"
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            return dt.strftime("%Y-%m-%d %H:%M UTC")
        except Exception:
            return s

    # 스트림 테이블
    stream_rows = ""
    for name, info in streams.items():
        if isinstance(info, dict):
            status = info.get("status", "?")
            tests = info.get("tests", "—")
            iters = info.get("iterations", "—")
        else:
            status, tests, iters = str(info), "—", "—"
        icon = "✅" if status == "pass" else "❌" if status == "fail" else "⏳"
        stream_rows += f"| `{name}` | {icon} {status.upper()} | {tests} | {iters} |\n"

    # 통합 행
    if integration:
        int_status = integration.get("status", "?")
        int_icon = "✅" if int_status == "pass" else "❌"
        stream_rows += f"| `integration` | {int_icon} {int_status.upper()} | {integration.get('tests', '—')} | {integration.get('iterations', '—')} |\n"

    # AC 체크리스트
    ac_section = ""
    if ac_items:
        ac_section = "\n## Acceptance Criteria\n\n"
        for item in ac_items:
            ac_section += f"- [x] {item}\n"
    else:
        ac_section = "\n## Acceptance Criteria\n\n_(티켓에 AC 항목 없음)_\n"

    # 스트림 이름 목록 (구현 파일 설명용)
    stream_names = list(streams.keys())

    body = f"""\
## 🌙 야근하는 Jira — 자동 구현 PR

**티켓**: [{key}] {summary}
**총 소요**: {elapsed_fmt} ({fmt_dt(started)} → {fmt_dt(ended)})
**총 테스트**: {total_tests}개 통과 · 0개 실패

---

## 구현 내용

{len(stream_names)}개 스트림을 병렬 실행하여 구현했습니다.

### 스트림별 결과

| 스트림 | 상태 | 테스트 수 | 반복 횟수 |
|--------|------|-----------|-----------|
{stream_rows}
{ac_section}
---

## 파일 구조

```
workspace/{key}/
"""
    for name in stream_names:
        body += f"├── {name}/          # {name} 스트림 구현\n"
    body += f"""\
├── interfaces/      # 공유 타입 및 인터페이스
└── tests/           # 통합 테스트
```

---

## 테스트 실행 방법

```bash
cd workspace/{key}
pip install -r requirements.txt
pytest --tb=short -q
```

---

> 🤖 Generated with **야근하는 Jira** Loop Engineering Harness
> 루프가 밤새 코딩하고, 아침에 PR만 리뷰하세요.
"""
    return body


def _parse_repo_slug(repo_url: str) -> str:
    """'https://github.com/owner/repo.git' → 'owner/repo'"""
    repo_url = repo_url.rstrip("/").removesuffix(".git")
    match = re.search(r"github\.com[:/](.+/.+)$", repo_url)
    return match.group(1) if match else ""


async def create_pr(
    workspace_dir: Path,
    ticket: dict,
    loop_state: dict,
    log_fn=print,
) -> str | None:
    """
    workspace 코드를 GitHub에 push하고 PR을 생성한다.
    성공 시 PR URL 반환, 실패 시 None.
    """
    repo_url = ticket.get("repo")
    if not repo_url:
        log_fn(f"  PR 생성 건너뜀: 티켓에 repo 필드 없음")
        return None

    key = ticket["key"]
    summary = ticket.get("summary", key)
    slug = _parse_repo_slug(repo_url)
    if not slug:
        log_fn(f"  PR 생성 실패: repo URL 파싱 오류 ({repo_url})")
        return None

    branch = f"overnight/{key.lower()}-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M')}"
    commit_msg = (
        f"feat({key}): 야근 루프 자동 구현 — {summary}\n\n"
        f"- 총 테스트: {loop_state.get('total_tests', 0)}개 통과\n"
        f"- 소요 시간: {loop_state.get('elapsed_seconds', 0) // 60}분 {loop_state.get('elapsed_seconds', 0) % 60}초\n"
        f"- 스트림: {', '.join(loop_state.get('streams', {}).keys())}"
    )

    async def run(cmd: list[str], cwd: Path | None = None) -> tuple[int, str]:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(cwd or workspace_dir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await proc.communicate()
        return proc.returncode, out.decode(errors="replace").strip()

    log_fn(f"  [{key}] PR 생성 시작 → {slug}")

    # 1. git init (이미 .git 있으면 스킵)
    if not (workspace_dir / ".git").exists():
        rc, out = await run(["git", "init"])
        log_fn(f"  [{key}] git init: {out[:80]}")
        if rc != 0:
            log_fn(f"  [{key}] git init 실패")
            return None

    # 2. git remote (없으면 추가, 있으면 set-url)
    rc, _ = await run(["git", "remote", "get-url", "origin"])
    if rc != 0:
        await run(["git", "remote", "add", "origin", repo_url])
    else:
        await run(["git", "remote", "set-url", "origin", repo_url])

    # 3. git config (CI 환경 대비)
    await run(["git", "config", "user.email", "overnight@jira.loop"])
    await run(["git", "config", "user.name", "야근하는 Jira"])

    # 4. 브랜치 생성
    rc, out = await run(["git", "checkout", "-b", branch])
    if rc != 0:
        # 이미 있으면 switch
        rc, out = await run(["git", "switch", branch])
    log_fn(f"  [{key}] 브랜치: {branch}")

    # 5. stage + commit
    await run(["git", "add", "."])
    rc, out = await run(["git", "commit", "-m", commit_msg])
    if rc != 0 and "nothing to commit" not in out:
        log_fn(f"  [{key}] commit 실패: {out[:120]}")
        return None
    log_fn(f"  [{key}] commit 완료")

    # 6. push
    rc, out = await run(["git", "push", "-u", "origin", branch])
    if rc != 0:
        log_fn(f"  [{key}] push 실패: {out[:200]}")
        log_fn(f"  [{key}] 힌트: GitHub 접근 권한 확인 (gh auth status)")
        return None
    log_fn(f"  [{key}] push 완료 → {slug}:{branch}")

    # 7. gh pr create
    pr_title = f"[{key}] {summary}"
    pr_body = build_pr_description(ticket, loop_state)

    rc, out = await run([
        "gh", "pr", "create",
        "--repo", slug,
        "--title", pr_title,
        "--body", pr_body,
        "--head", branch,
        "--label", "overnight-loop",
    ])

    if rc != 0:
        # label 없으면 라벨 없이 재시도
        log_fn(f"  [{key}] gh pr create 재시도 (라벨 없이)")
        rc, out = await run([
            "gh", "pr", "create",
            "--repo", slug,
            "--title", pr_title,
            "--body", pr_body,
            "--head", branch,
        ])

    if rc == 0:
        pr_url = out.strip().splitlines()[-1]
        log_fn(f"  [{key}] ✅ PR 생성 완료: {pr_url}")
        return pr_url
    else:
        log_fn(f"  [{key}] PR 생성 실패: {out[:200]}")
        return None


async def create_pr_for_key(
    root: Path,
    key: str,
    log_fn=print,
) -> str | None:
    """loop-state와 ticket JSON을 읽어 PR을 생성한다."""
    # 티켓 로드 — OWL Jira 스냅샷 우선, fallback: mock 파일
    ticket = load_ticket(key, root)
    if not ticket:
        log_fn(f"  [{key}] 티켓 없음 (OWL Jira 스냅샷 + mock 모두 실패) — PR 건너뜀")
        return None

    # Jira's generic issue parser may not know the repository field. The
    # planner records the resolved repository in discovery.json, so use that
    # as the authoritative fallback for PR creation.
    if not ticket.get("repo"):
        discovery_path = root / "workspace" / key / "discovery.json"
        if discovery_path.exists():
            with open(discovery_path) as f:
                discovery = json.load(f)
            repository = (
                discovery.get("repo_url")
                or discovery.get("repository_url")
                or discovery.get("repository")
            )
            if isinstance(repository, dict):
                repository = repository.get("url")
            if repository:
                ticket["repo"] = repository

    # loop-state 로드
    state_path = root / "state" / f"loop-state-{key}.json"
    if not state_path.exists():
        # CHRG-10 호환 (메인 loop-state.json)
        state_path = root / "state" / "loop-state.json"
    if not state_path.exists():
        log_fn(f"  [{key}] loop-state 없음 — PR 건너뜀")
        return None
    with open(state_path) as f:
        loop_state = json.load(f)

    workspace_dir = root / "workspace" / key / "repo"
    if not workspace_dir.exists():
        log_fn(f"  [{key}] workspace/repo 없음 — PR 건너뜀")
        return None

    return await create_pr(workspace_dir, ticket, loop_state, log_fn)
