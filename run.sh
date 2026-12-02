#!/bin/bash
# run.sh <TICKET_KEY> [최대세션수]
#
# 사용법:
#   ./run.sh CHRG-12          # 최대 10세션
#   ./run.sh CHRG-12 20       # 최대 20세션
#
# Codex runner Skill을 반복 실행하여 세션이 끊겨도 상태 파일에서 재개한다.
# loop-state-<KEY>.json의 phase가 "done"이 되면 종료한다.

set -euo pipefail

KEY="${1:?사용법: ./run.sh <TICKET_KEY> [최대세션수]}"
MAX="${2:-10}"
STATE_FILE="state/loop-state-${KEY}.json"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

for cmd in codex jq; do
  command -v "$cmd" >/dev/null 2>&1 || { echo "오류: '$cmd' 가 PATH에 없습니다."; exit 1; }
done

cd "$SCRIPT_DIR"

echo "🌙 야근 시작: $KEY  (최대 ${MAX}세션)"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"

for SESSION in $(seq 1 "$MAX"); do
  echo ""
  echo "▶ 세션 $SESSION / $MAX  $(date -u '+%Y-%m-%d %H:%M UTC')"
  echo "──────────────────────────────────────"

  PROMPT="Process Jira ticket $KEY end to end. If planning artifacts are missing, use \$overnight-planner and then \$overnight-initializer first. Then use \$overnight-runner to implement or resume the ticket, run required tests, and record verification evidence."
  codex --sandbox workspace-write --ask-for-approval never exec -C "$SCRIPT_DIR" "$PROMPT" || {
    EXIT=$?
    echo ""
    echo "⚠️  Codex 비정상 종료 (exit $EXIT) — 중단"
    exit "$EXIT"
  }

  # 완료 여부 확인
  if [ -f "$STATE_FILE" ]; then
    PHASE=$(jq -r '.phase // ""' "$STATE_FILE")
    FINAL=$(jq -r '.final_verify // ""' "$STATE_FILE")

    if [ "$PHASE" = "done" ] && [ "$FINAL" = "pass" ]; then
      echo ""
      echo "✅ $KEY 완료  (세션 $SESSION)"
      exit 0
    fi

    if [ "$FINAL" = "fail" ]; then
      echo ""
      echo "❌ FINAL VERIFY 실패 — 사람이 개입 필요"
      exit 1
    fi
  fi

  echo "→ 세션 $SESSION 정상 종료, 재개..."
done

echo ""
echo "⚠️  최대 세션 수(${MAX}) 도달 — 미완료. 확인 후 ./run.sh $KEY 로 재시작하세요."
exit 2
