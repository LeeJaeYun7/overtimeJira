#!/bin/bash
# schedule.sh — queued Jira tickets runner powered by OpenAI Codex

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

JQL="${OVERNIGHT_JQL:-labels = \"overnight\" AND status != Done ORDER BY priority DESC}"
MAX_SESSIONS="${MAX_SESSIONS:-10}"
LOG_DIR="$SCRIPT_DIR/logs"
LOG_FILE="$LOG_DIR/schedule-$(date -u '+%Y%m%d').log"

mkdir -p "$LOG_DIR"

log() { echo "[$(date -u '+%Y-%m-%d %H:%M UTC')] $*" | tee -a "$LOG_FILE"; }

for cmd in codex jq python3; do
  command -v "$cmd" >/dev/null 2>&1 || { log "오류: '$cmd' 가 없습니다."; exit 1; }
done

log "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
log "🌙 Codex 야근 스케줄러 시작"

TICKETS_RESULT=$(python3 -m harness.owl_jira search --jql "$JQL" 2>> "$LOG_FILE") || {
  log "⚠️  Jira 조회 실패. 로그: $LOG_FILE"
  exit 1
}

TICKETS_JSON=$(echo "$TICKETS_RESULT" | jq '.tickets')
TICKET_COUNT=$(echo "$TICKETS_JSON" | jq 'length')

if [ "$TICKET_COUNT" -eq 0 ]; then
  log "📭 JQL 조건에 맞는 티켓 없음. 오늘은 야근 없음."
  exit 0
fi

log "📋 발견된 티켓: $TICKET_COUNT 개"
echo "$TICKETS_JSON" | jq -r '.[] | "  - \(.key): \(.summary)"' | tee -a "$LOG_FILE"

PASS_COUNT=0
FAIL_COUNT=0
FAILED_KEYS=()

while IFS= read -r key; do
  [ -z "$key" ] && continue
  log ""
  log "▶▶ 시작: $key"

  if "$SCRIPT_DIR/run.sh" "$key" "$MAX_SESSIONS" >> "$LOG_FILE" 2>&1; then
    run_exit=0
  else
    run_exit=$?
  fi

  if [ "$run_exit" -eq 0 ]; then
    log "✅ $key 완료"
    PASS_COUNT=$((PASS_COUNT + 1))
  else
    log "❌ $key 실패 (exit $run_exit)"
    FAIL_COUNT=$((FAIL_COUNT + 1))
    FAILED_KEYS+=("$key")
  fi
done < <(echo "$TICKETS_JSON" | jq -r '.[].key')

log ""
log "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
log "🌅 Codex 야근 완료"
log "   처리: $TICKET_COUNT 개 / 성공: $PASS_COUNT 개 / 실패: $FAIL_COUNT 개"

if [ ${#FAILED_KEYS[@]} -gt 0 ]; then
  log "   실패 티켓: ${FAILED_KEYS[*]}"
fi

log "   로그: $LOG_FILE"
[ "$FAIL_COUNT" -gt 0 ] && exit 1 || exit 0
