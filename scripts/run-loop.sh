#!/usr/bin/env bash
# run-loop.sh — Jira 루프 하네스 CLI 러너
#
# 사용법:
#   ./scripts/run-loop.sh PROJ-123
#   ./scripts/run-loop.sh --jql "project = PROJ AND status = 'To Do' AND assignee = currentUser()"
#   ./scripts/run-loop.sh --status

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$SCRIPT_DIR/.."
STATE_FILE="$ROOT/state/loop-state.json"
HISTORY_DIR="$ROOT/state/history"
MAX_ITER=8

# ─── 헬퍼 ───────────────────────────────────────────────────

log() { echo "[$(date -u '+%H:%M:%S')] $*"; }
die() { echo "ERROR: $*" >&2; exit 1; }

check_deps() {
  for cmd in jq codex; do
    command -v "$cmd" &>/dev/null || die "'$cmd' 가 PATH에 없습니다."
  done
}

ensure_state() {
  mkdir -p "$HISTORY_DIR"
  if [[ ! -f "$STATE_FILE" ]]; then
    cat > "$STATE_FILE" <<'EOF'
{"_schema":"jira-loop-harness/v1","active_loops":{},"completed_today":[],"daily_stats":{"date":"","total_iterations":0,"total_passes":0,"total_fails":0,"accept_rate_pct":0}}
EOF
  fi
}

# ─── 상태 조회 ───────────────────────────────────────────────

cmd_status() {
  log "루프 상태 조회"
  if [[ ! -f "$STATE_FILE" ]]; then
    echo "상태 파일 없음. 아직 실행된 루프가 없습니다."
    exit 0
  fi

  local active
  active=$(jq -r '.active_loops | keys | length' "$STATE_FILE")
  local completed
  completed=$(jq -r '.completed_today | length' "$STATE_FILE")

  echo ""
  echo "════════════════════════════════"
  echo "  Jira 루프 하네스 상태 리포트"
  echo "════════════════════════════════"
  echo "활성 루프: $active개"
  echo "오늘 완료: $completed개"
  echo ""

  if [[ "$active" -gt 0 ]]; then
    echo "[ 활성 루프 ]"
    jq -r '.active_loops | to_entries[] |
      "  \(.key): 이터레이션 \(.value.iteration)/'"$MAX_ITER"' [\(.value.phase)] — 마지막 업데이트: \(.value.last_updated)"
    ' "$STATE_FILE"
  fi

  if [[ "$completed" -gt 0 ]]; then
    echo ""
    echo "[ 오늘 완료 ]"
    jq -r '.completed_today[] |
      "  \(.ticket): \(.verdict) (\(.iterations)회) — \(.final_score)"
    ' "$STATE_FILE"
  fi

  local accept_rate
  accept_rate=$(jq -r '.daily_stats.accept_rate_pct' "$STATE_FILE")
  echo ""
  echo "수락률: ${accept_rate}%"
  if [[ "$(echo "$accept_rate < 50" | bc -l 2>/dev/null || echo 0)" == "1" ]]; then
    echo "⚠️  수락률 50% 미만 — 방향 재검토 권장"
  fi
}

# ─── 루프 실행 ───────────────────────────────────────────────

run_loop() {
  local target="$1"
  local is_jql="${2:-false}"

  log "루프 시작: $target"

  # 상태 초기화
  local timestamp
  timestamp=$(date -u '+%Y-%m-%dT%H:%M:%SZ')
  local key="$target"
  [[ "$is_jql" == "true" ]] && key="jql_$(date +%s)"

  jq --arg k "$key" --arg ts "$timestamp" '
    .active_loops[$k] = {
      "ticket": $k,
      "phase": "DISCOVER",
      "iteration": 0,
      "max_iterations": '"$MAX_ITER"',
      "status": "starting",
      "last_updated": $ts,
      "failed_acs": []
    }
  ' "$STATE_FILE" > "${STATE_FILE}.tmp" && mv "${STATE_FILE}.tmp" "$STATE_FILE"

  local prompt
  if [[ "$is_jql" == "true" ]]; then
    prompt="Find Jira tickets matching this JQL and process each eligible ticket end to end with \$overnight-planner, \$overnight-initializer, and \$overnight-runner as needed: $target"
  else
    prompt="Process Jira ticket $target end to end. Use \$overnight-planner and \$overnight-initializer when artifacts are missing, then use \$overnight-runner. Record progress and verification evidence in the workspace state files."
  fi

  local log_file="$ROOT/state/history/${key}_$(date +%Y%m%d).log"
  log "Codex에 루프 위임 중..."
  codex --sandbox workspace-write --ask-for-approval never exec -C "$ROOT" "$prompt" 2>&1 | tee -a "$log_file"
  log "로그: $log_file"

  log "루프 완료: $target"
}

# ─── 엔트리포인트 ────────────────────────────────────────────

check_deps
ensure_state

case "${1:-}" in
  --status|-s)
    cmd_status
    ;;
  --jql)
    [[ -n "${2:-}" ]] || die "JQL 쿼리를 입력하세요."
    run_loop "$2" true
    ;;
  --help|-h)
    echo "사용법:"
    echo "  $0 PROJ-123                       # 티켓 키로 루프 실행"
    echo "  $0 --jql '<JQL>'                  # JQL 쿼리로 루프 실행"
    echo "  $0 --status                        # 현재 루프 상태 조회"
    ;;
  "")
    die "인수가 필요합니다. --help 참고"
    ;;
  *)
    run_loop "$1" false
    ;;
esac
