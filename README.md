# OvertimeJira — 야근하는 Jira

사람이 퇴근한 뒤 Jira 티켓을 읽고, 구현·테스트·평가·PR 생성을 반복 수행하는 **OpenAI Codex 기반** 자동화 하네스입니다. AWS 배포에서는 Codex가 Amazon Bedrock Runtime을 통해 OpenAI 모델을 호출합니다.

3~8시간 규모의 작업을 자동 검증 가능한 작은 피처로 나누고, 각 피처를 독립적으로 구현한 뒤 전체 완료 기준을 확인합니다. 실패한 작업만 다시 시도하며 실행 상태를 파일에 저장하므로 다음 세션에서 이어서 진행할 수 있습니다.

> 이 저장소는 현재 사내 Jira/Cloud 설정을 전제로 한 프로토타입입니다. Jira 조회와 갱신은 OAuth를 소유한 `owl_jira_agent` AgentCore Runtime을 통해 수행합니다.

## 동작 방식

```text
Jira 티켓 조회
    ↓
DISCOVER — 티켓, 저장소, 테스트 환경 파악
    ↓
PLAN — 완료 기준을 검증 가능한 피처로 분해
    ↓
IMPLEMENT ↔ VERIFY — 피처 단위 구현, 테스트, 재시도
    ↓
EVALUATE — 별도 평가 에이전트가 커밋 검토
    ↓
FINAL VERIFY — 모든 완료 기준 최종 검증
    ↓
REPORT — Jira 갱신 및 GitHub PR 생성
```

적합한 티켓은 다음 조건을 만족해야 합니다.

- 한 번의 자동화 실행으로 다룰 수 있도록 작업 범위가 명확할 것
- 테스트, 빌드, lint 등으로 완료 여부를 자동 판정할 수 있을 것
- 실행에 필요한 저장소와 외부 의존성이 준비되어 있을 것
- 완료 기준이 구체적이고 객관적일 것

## 주요 기능

- Jira 티켓 및 Acceptance Criteria 조회
- 작업 저장소 분석과 피처 단위 실행 계획 생성
- 여러 Codex 세션에 걸친 작업 자동 재개
- 구현 후 테스트 및 독립 평가 에이전트 실행
- 진행 상태와 로그 저장
- 완료된 작업의 브랜치 푸시 및 GitHub PR 생성
- 대기 티켓을 순차 처리하는 야간 스케줄러
- 티켓과 실행 현황을 확인하는 웹 대시보드
- Jira 연결 없이 확인할 수 있는 mock 데이터

## 요구 사항

- macOS 또는 Linux
- Python 3.11 이상
- [OpenAI Codex CLI](https://developers.openai.com/codex/cli/)
- `jq`
- Git 및 GitHub CLI(`gh`)
- `owl_jira_agent`를 호출할 수 있는 AWS 자격 증명

## 설치

```bash
git clone https://github.com/sk-electlink/overnight-jira.git
cd overnight-jira

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

CLI 상태도 확인합니다.

```bash
codex --version
codex login status
jq --version
gh auth status
```

Codex CLI 설치와 인증 방법은 [공식 Codex CLI 문서](https://developers.openai.com/codex/cli/)를 참고하세요.

## 빠른 시작

### 웹 대시보드 실행

```bash
source .venv/bin/activate
python -m harness.app
```

브라우저에서 <http://localhost:3000>을 열면 AgentCore로 조회해 저장한 티켓 스냅샷, 실행 큐, 로그와 결과를 확인할 수 있습니다. Jira 연결 전에는 `mock/projects/`의 샘플 데이터를 사용합니다.

로컬 실행 시 `owl_jira_agent`를 호출할 수 있는 AWS 프로필과 Runtime ARN을 지정합니다.

```bash
export AWS_PROFILE="devcraft"
export AWS_REGION="ap-northeast-2"
export OWL_JIRA_AGENT_ARN="arn:aws:bedrock-agentcore:ap-northeast-2:008638004710:runtime/owl_jira_agent-uc4w8y2Bjz"
export JIRA_REVIEW_STATUS="검토 중"
```

Jira OAuth 토큰은 OWL Jira Runtime이 소유하므로 이 저장소나 ECS 태스크에 저장하지 않습니다. 검증된 PR을 만든 뒤에는 PR 링크를 Jira 댓글로 남기고 `JIRA_REVIEW_STATUS`(기본값 `검토 중`)로 전이를 요청합니다. 값은 Jira 이슈의 상태 드롭다운에 표시되는 목적지 상태 이름과 정확히 일치해야 합니다. 자동 전이를 끄려면 빈 값으로 설정합니다.

AWS 대시보드의 작업을 로컬 컴퓨터에서 실행할 때는 CloudFormation 출력의 SQS URL도 필요합니다.

```bash
export AWS_DEFAULT_REGION="$AWS_REGION"
export OWL_JIRA_REGION="$AWS_REGION"
export LOCAL_WORK_QUEUE_URL="https://sqs.ap-northeast-2.amazonaws.com/ACCOUNT_ID/overnight-jira-work"
export LOCAL_EVENT_QUEUE_URL="https://sqs.ap-northeast-2.amazonaws.com/ACCOUNT_ID/overnight-jira-events"

caffeinate -dimsu python -m harness.local_worker
```

로컬 worker는 로컬 AWS 자격 증명, `codex login`, `gh auth login`의 GitHub 자격 증명을 그대로 사용합니다. `initializer`와 `runner`는 Gradle의 localhost 소켓 사용을 위해 신뢰 모드로 실행되므로, 신뢰할 수 있는 Jira 프로젝트와 저장소에만 연결해야 합니다.

### Codex에서 티켓 작업 시작

```bash
codex -C /path/to/overnight-jira
```

Codex 대화에서 티켓 키와 완료 조건을 지정해 작업을 요청합니다.

```text
Jira 티켓 CHRG-12를 조회하고 완료 기준을 분석해 구현해줘.
각 단계에서 테스트를 실행하고, 완료되면 결과와 남은 위험을 보고해줘.
```

비대화형 자동화에는 `codex exec`를 사용할 수 있습니다.

```bash
codex exec -C /path/to/overnight-jira \
  "Jira 티켓 CHRG-12를 조회하고 완료 기준에 따라 구현·테스트·검증해줘."
```

프로젝트 지침은 루트 `AGENTS.md`에 있으며, 단계별 워크플로는 `.agents/skills/`의 Codex Skills로 구성되어 있습니다. 긴 작업은 상태 파일과 Git 커밋을 기준으로 다음 세션에서 이어서 진행합니다.

### 자동 실행기

단일 티켓을 상태 파일 기반으로 반복 실행합니다.

```bash
./run.sh CHRG-12
```

Jira에서 처리할 티켓의 JQL과 최대 세션 수를 지정할 수 있습니다.

```bash
export OVERNIGHT_JQL='labels = "overnight" AND status != Done ORDER BY priority DESC'
export MAX_SESSIONS=10
./schedule.sh
```

두 스크립트 모두 `codex --sandbox workspace-write --ask-for-approval never exec`를 사용합니다. 샌드박스와 승인 정책은 `exec` 앞의 Codex 전역 옵션으로 전달해야 합니다. 프로젝트 훅은 최초 실행 전에 Codex Hooks 설정에서 검토하고 신뢰해야 합니다.

AWS 대시보드에서 SQS로 전달된 작업은 `harness.local_worker`가 실행합니다. Gradle 8은 `--no-daemon`에서도 localhost 소켓을 사용하므로, 로컬 worker의 initializer와 runner 단계만 기본적으로 `danger-full-access`를 사용합니다. Planner는 `workspace-write`, 독립 evaluator는 `read-only`를 유지합니다. 따라서 로컬 worker는 신뢰할 수 있는 Jira 프로젝트와 대상 저장소에만 연결해야 합니다. 제한 모드로 되돌리려면 `OVERNIGHT_LOCAL_CODEX_SANDBOX=workspace-write`를 설정합니다.

Codex API가 HTTP 429를 반환하면 일반 구현 재시도 횟수를 소모하지 않고 지수 백오프로 기다립니다. 초기 대기 시간은 `OVERNIGHT_RATE_LIMIT_BACKOFF_SECONDS`, 별도 한도는 `OVERNIGHT_RATE_LIMIT_MAX_ATTEMPTS`로 조정할 수 있습니다.

## 티켓 작성 가이드

완료 기준은 에이전트가 명령으로 검증할 수 있게 작성하는 것이 중요합니다.

좋은 예:

```text
- [ ] ./gradlew test에서 20개 이상의 테스트가 통과한다.
- [ ] POST /chargers/{id}/remote-start가 200 Accepted를 반환한다.
- [ ] 오프라인 충전기 요청은 400 Rejected를 반환한다.
```

피해야 할 예:

```text
- [ ] 코드가 깔끔해야 한다.
- [ ] 성능이 좋아야 한다.
- [ ] 사용자가 이해하기 쉬워야 한다.
```

설명에는 관련 모듈, 따라야 할 기존 패턴, 공유 인터페이스, 변경하면 안 되는 영역을 함께 적어두면 계획과 구현 정확도가 높아집니다.

## 테스트

현재 포함된 CHRG-10 샘플 작업을 검증하려면 추가 개발 의존성을 설치한 뒤 실행합니다.

```bash
source .venv/bin/activate
pip install pytest pytest-asyncio websockets
cd workspace/CHRG-10
pytest -q
```

mock 결과 테스트는 다음과 같이 실행할 수 있습니다.

```bash
cd mock/output/CHRG-1
pytest -q
```

## 프로젝트 구조

```text
.
├── .codex/
│   ├── hooks.json           # Codex lifecycle hook configuration
│   ├── hooks/               # AGENT_STOP emergency stop
│   └── schemas/             # structured Codex outputs
├── .agents/skills/          # planner, initializer, runner, evaluator
├── AGENTS.md                # repository-level Codex instructions
├── harness/
│   ├── app.py              # 웹 대시보드 및 실행 큐
│   ├── owl_jira.py         # OWL Jira AgentCore 호출 어댑터
│   ├── ticket_store.py     # Jira 스냅샷과 mock fallback
│   └── pr_generator.py     # 브랜치 push 및 PR 생성
├── mock/                   # 로컬 테스트용 프로젝트와 티켓
├── scripts/                # 보조 CLI 스크립트
├── state/                  # 루프 상태와 실행 기록
├── templates/              # 계획 및 결과 보고서 템플릿
├── workspace/<KEY>/        # 티켓별 작업 디렉터리
├── run.sh                  # Codex 단일 티켓 세션 체이너
└── schedule.sh             # Codex queued 티켓 실행기
```

상세한 실행 원칙은 [`AGENTS.md`](AGENTS.md)와 각 Skill의 `SKILL.md`를 참고하세요.

## 주의 사항

- 자동화 실행 전 대상 저장소에 대한 push/PR 권한을 확인하세요.
- 실제 서비스 자격 증명과 API 토큰을 저장소에 커밋하지 마세요.
- 디자인 판단, 외부 승인, 운영 데이터 변경처럼 사람의 결정을 요구하는 티켓에는 사용하지 않는 것이 좋습니다.
- 생성된 PR은 병합 전에 반드시 사람이 코드와 테스트 결과를 검토해야 합니다.

## AWS ECS 배포

ECS Fargate에서 매일 실행하는 구성은 [`deploy/aws/README.md`](deploy/aws/README.md)를 참고하세요. CloudFormation 템플릿은 기존 `overnight-jira` 클러스터에 ECR, Bedrock 및 OWL Jira AgentCore 호출 권한이 있는 실행 역할, GitHub 토큰 자리, 태스크 정의와 비활성 상태의 EventBridge 일정을 추가합니다. ECS에서는 OpenAI 키나 Jira OAuth 토큰을 직접 사용하지 않습니다.
