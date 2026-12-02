# 루프 완료 보고서 템플릿 (Jira 코멘트용)

Jira 코멘트에 붙여넣을 Markdown 형식.
Codex 하네스가 이 템플릿을 기반으로 자동 생성함.

---

```markdown
## 🔄 Loop Engineering Report — {{TICKET_KEY}}

**완료 시각**: {{TIMESTAMP_UTC}}
**총 이터레이션**: {{N}}회 / 최대 8회
**최종 판정**: {{PASS_EMOJI}} {{VERDICT}}

---

### AC 최종 점수

| Acceptance Criteria | 최종 점수 | 상태 |
|---------------------|-----------|------|
{{#each AC_ITEMS}}
| {{this.text}}        | {{this.score}}/10  | {{this.status_emoji}} |
{{/each}}

**평균 점수**: {{AVERAGE_SCORE}}/10

---

### 산출물

{{#each DELIVERABLES}}
- {{this}}
{{/each}}

---

### 이터레이션 히스토리

| Iter | 주요 작업 | 최약 AC 점수 |
|------|-----------|-------------|
{{#each ITERATIONS}}
| {{this.n}} | {{this.work}} | {{this.score}}/10 |
{{/each}}

---

{{#if HAS_FAILURES}}
### ⚠️ 미달 항목

다음 항목이 기준(8/10) 미달입니다:

{{#each FAILED_ACS}}
- ❌ **{{this.text}}**: {{this.score}}/10
  → {{this.reason}}
{{/each}}

**권장 다음 액션**: {{NEXT_ACTION}}
{{/if}}

---
*OpenAI Codex Loop Harness v1 — 자동 생성*
```
