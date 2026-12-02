# OvertimeJira 구조와 재현 가이드

Jira 티켓을 읽고 Codex로 계획·구현·테스트·독립 평가를 수행한 다음 GitHub PR을 만드는 자동화 하네스다. Python 하네스가 단계와 재시도를 제어하고, 실제 개발은 별도의 Codex CLI 프로세스가 수행한다.

이 문서는 현재 저장소 구현을 기준으로 한다. 실제 운영 배포 상태를 확인한 문서는 아니다. 기존 [README](README.md)와 [AWS 배포 가이드](deploy/aws/README.md)를 함께 참고한다.

## 0. 재현 기준과 전달 파일

기준일은 **2026년 12월 2일**이며, 기준 Git 커밋은 `7ed2da351ce4330451dec49a36b21c364a28862d`다. 이 커밋 위의 로컬 미커밋 변경까지 포함한 구현을 설명한다. 특히 `harness/jira_content.py`, `harness/run_logs.py`, OWL Runtime 진입점과 실행별 로그 테스트는 현재 로컬 파일도 함께 전달해야 한다. **해당 커밋만 clone하면 이 문서의 현재 화면·로그 동작이 전부 재현되지는 않는다.**

함께 제공하는 `overtime-jira-reproduction-20261202.zip`은 현재 실행 소스, 단계별 Skill, 테스트, 배포 템플릿과 이 문서를 포함한다. `.git`, 인증정보·환경 파일, `.venv`, 실제 Jira 작업의 `workspace/`, `state/`, `logs/`, 기존 발표 자료는 포함하지 않는다. 기존 티켓 결과를 재생하는 데이터 백업이 아니라, 같은 하네스를 새로 시작하기 위한 소스 패키지다. 압축 내부의 `REPRODUCTION-MANIFEST.json`에 파일별 SHA-256과 기준 커밋을 기록한다.

로컬 검증 환경은 아래와 같다. 컨테이너의 Node 22, CI의 Python 3.12와는 별도이며 각각의 경로를 혼동하지 않는다.

| 항목 | 이번 검증 환경 |
|---|---|
| Python | 3.14.6 |
| Node.js | 26.0.0 |
| Codex CLI | 0.160.1 |
| FastAPI / Uvicorn | 0.146.0 / 0.54.0 |
| boto3 / sse-starlette | 1.43.114 / 3.5.0 |
| pytest / pytest-asyncio / httpx | 9.2.0 / 1.4.1 / 0.28.1 |

패키지를 풀고 다음 순서로 시작한다. Python 3.14.6을 준비한 뒤 `python3 --version`으로 확인한다. 의존성 스냅샷은 위 로컬 검증 환경 기준이다.

```bash
unzip overtime-jira-reproduction-20261202.zip
cd OvertimeJira
python3 --version
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-repro-20261202.txt
python -m pytest -q
for script in run.sh schedule.sh scripts/run-loop.sh; do
    bash -n "$script" || exit 1
done
sh -n scripts/container-entrypoint.sh
sh -n .codex/hooks/kill-switch.sh
TICKET_SOURCE=mock ENABLE_INTERNAL_SCHEDULER=false python -m harness.app
```

처음에는 mock 조회만 확인한다. 실제 티켓 실행은 5절의 인증·대상 저장소 설정까지 완료한 뒤 수행한다. 다른 티켓을 새로 실행하면 모델 출력과 생성 커밋까지 같아지는 것은 아니며, 동일한 상태 전이·검증·PR 생성 절차를 재현하는 것이 목표다.

## 1. 재현 범위와 외부 의존성

| 재현 범위 | 필요한 것 |
|---|---|
| 로컬 대시보드와 mock 티켓 확인 | Python과 Python 패키지 |
| 하네스 테스트 | pytest 등 테스트 패키지, UI 테스트용 Node.js |
| 실제 Jira 티켓 구현·평가·PR | Codex 인증, GitHub 권한, OWL Runtime 호출 권한, 대상 저장소의 빌드 도구 |
| AWS 운영 구성 | AWS 계정, 기존 ECS 클러스터, VPC·서브넷, Bedrock 모델 접근, OWL Runtime, GitHub 토큰 |

**이 저장소만으로 사내 Jira 연동 전체를 새 환경에 그대로 복제할 수는 없다.** Jira 접근은 기존 OWL Jira AgentCore Runtime에 의존한다. [OWL Dockerfile](deploy/aws/owl_jira_agent/Dockerfile)은 사내 ECR의 비공개 이미지를 기반으로 하며, 실제 OAuth·Jira 어댑터인 `jira_agent` 구현은 이 저장소에 포함되어 있지 않다. 기존 Runtime 사용 권한을 얻거나 해당 어댑터와 OAuth 환경을 별도로 준비해야 한다. 하네스에서 Jira REST를 직접 호출하는 방식으로 대체하지 않는다.

또한 Python 의존성은 최소 버전으로 지정되어 있어 설치 시점마다 달라질 수 있다. 정확히 같은 환경을 다시 만들려면 Git 커밋, Python·Node·Codex 버전, 설치 패키지 목록, 모델 ID, 대상 저장소 커밋을 함께 기록한다. 모델 출력과 PR 결과까지 동일하게 재생하는 결정적 실행은 보장하지 않는다.

## 2. 전체 실행 흐름

```mermaid
flowchart TD
    A[대시보드 또는 예약 실행] --> B[티켓 스냅샷 준비]
    B --> C[Planner: 저장소 조사와 피처 계획]
    C --> D[Initializer: 테스트와 상태 초기화]
    D --> E[Runner: 구현·테스트·최종 검증]
    E --> F[독립 Evaluator]
    F -->|NEEDS_WORK| E
    F -->|PASS| G[Git push와 PR 생성]
    G --> H[Jira 댓글과 검토 상태 전이]
```

기존 계획·초기화 파일이 있으면 완료한 준비 단계는 건너뛴다. `final_verify="pass"`이면 Runner도 건너뛰고 독립 평가로 진행한다. 실패·미완료 상태는 기록하고, 재시도 한도 안에서 재개한다.

중심 코드는 [`_execute_ticket()`](harness/app.py)이다. Python이 직접 제품 기능을 구현하는 것이 아니라, 각 단계의 Skill을 지정한 프롬프트로 Codex를 실행한다.

| 역할 | 입력과 작업 | 출력 | 지침 |
|---|---|---|---|
| Planner | 티켓·저장소 조사, clone 또는 갱신, 작업 브랜치 준비 | `discovery.json`, `features.json` | [Skill](.agents/skills/overnight-planner/SKILL.md) |
| Initializer | 계획을 읽고 테스트 진입점 생성, baseline 실행 | `init.sh`, `PROGRESS.md`, 상태 파일 | [Skill](.agents/skills/overnight-initializer/SKILL.md) |
| Runner | 미완료 피처 구현·테스트·커밋, 전체 완료 기준 검증 | 피처 완료 표시, 진행 기록, `final_verify` | [Skill](.agents/skills/overnight-runner/SKILL.md) |
| Evaluator | 별도 read-only 세션에서 Git diff·코드·검증 근거 확인 | `PASS` 또는 `NEEDS_WORK`와 이슈 목록 | [Skill](.agents/skills/overnight-evaluator/SKILL.md) |

독립 평가는 별도 세션의 코드·근거 검토이며, 고정된 CI 테스트의 별도 재실행을 뜻하지는 않는다. PR은 하네스가 생성하며 자동 병합 단계는 없다.

## 3. 파일과 상태 모델

```text
workspace/<KEY>/
├── ticket.json        실행 입력인 Jira 스냅샷
├── discovery.json     저장소·기술 스택·테스트·완료 기준 조사
├── features.json      의존성 순서의 피처 계획과 passes
├── init.sh            repo/에서 발견한 테스트 명령 실행
├── PROGRESS.md        세션 이력, 테스트 근거, 다음 작업
└── repo/              실제 제품 코드를 수정하는 대상 저장소

state/
├── loop-state-<KEY>.json          구현 단계와 최종 검증
├── evaluator-result-<KEY>.json    독립 평가와 수정 피드백
├── overnight-queue.json          대시보드 실행 상태 저장
├── local-worker-completed-runs.json  로컬 Worker 완료 ID
└── run-history/<KEY>/<RUN_ID>/
    ├── run.json                  실행별 상태
    └── dashboard.log.jsonl        실행별 로그
```

`discovery.json`은 조사 사실, `features.json`은 실행 계획이다. 계획은 각 피처의 `passes` 외에는 변경하지 않는 것이 원칙이다. `PROGRESS.md`의 완료 문구만으로 성공을 인정하지 않는다.

| 상태 | 저장 위치 | 의미 |
|---|---|---|
| `blocked`, `reason` | discovery | 진행할 수 없는 사유 |
| 피처별 `passes` | features | 해당 피처 테스트 통과 여부 |
| `phase` | loop-state | `implementation`, `verification`, `done` 등 작업 단계 |
| `final_verify` | loop-state | `null`, `pass`, `fail`, `blocked` 등 최종 검증 상태 |
| `verdict` | evaluator-result | `PASS` 또는 `NEEDS_WORK` |
| `status`, `verdict`, `pr_url` | 메모리 `run_state` 및 실행 이력 | 대시보드 실행 현황 |

Evaluator가 수정을 요청하면 하네스가 `phase="implementation"`, `final_verify=null`로 되돌린다. 다음 Runner는 평가 결과 파일을 읽고 수정한다.

현재 계획 파일 검사는 JSON 파싱 가능 여부를 확인하는 수준이며 전체 스키마 검증은 아니다. 대시보드의 `PASS`는 독립 평가 이전에도 기록되므로 최종 완료는 평가 결과, 종료 여부, PR URL을 함께 확인한다. 실행 기록을 저장하는 것과 프로세스 재시작 시 자동으로 작업을 다시 시작하는 것은 별개다.

## 4. 로컬 설치와 테스트

macOS 또는 Linux, Python 3.11 이상을 사용한다. 현재 CI는 Python 3.12, 컨테이너는 Node 22와 Codex CLI `0.160.1`을 사용한다. 설치 전 [Dockerfile](Dockerfile)과 [CI](.github/workflows/deploy-worker.yml)의 버전을 확인한다.

```bash
git clone https://github.com/sk-electlink/overnight-jira.git
cd overnight-jira

python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m pip install pytest pytest-asyncio httpx

python -m pytest -q
for script in run.sh schedule.sh scripts/run-loop.sh; do
    bash -n "$script" || exit 1
done
sh -n scripts/container-entrypoint.sh
sh -n .codex/hooks/kill-switch.sh
```

Node.js가 없으면 일부 JavaScript UI 테스트는 skip된다. 테스트 실행 중 로컬 포트 바인딩을 요구하는 경우 제한된 sandbox 밖의 개발 환경이 필요할 수 있다. 위 명령은 하네스 테스트이며, 티켓 대상 저장소의 테스트는 별도로 준비해야 한다.

UI만 확인하려면 Jira·Codex 없이 아래 명령을 실행한다.

```bash
TICKET_SOURCE=mock ENABLE_INTERNAL_SCHEDULER=false python -m harness.app
```

브라우저에서 <http://localhost:3000>을 연다. mock 목록과 기존 로컬 스냅샷을 볼 수 있다. **mock은 화면·데이터 확인용이며, 실제 실행 버튼을 누르면 Codex와 대상 저장소 접근이 필요하다.** 스냅샷이 없는 실행 경로에서는 실제 Jira 조회도 발생할 수 있다.


다른 터미널에서 조회만 확인한다. 기대 결과는 `/` HTTP 200, 티켓 목록 JSON, 상태·실행 이력 JSON이다.

```bash
curl --fail http://localhost:3000/ -o /dev/null
curl --fail http://localhost:3000/api/tickets
curl --fail http://localhost:3000/api/run-state
curl --fail http://localhost:3000/api/runs
```

기본 포트가 사용 중이면 `PORT=3001`을 위 실행 명령 앞에 추가하고 모든 조회 URL을 같은 포트로 바꾼다. `ENABLE_INTERNAL_SCHEDULER=false`는 조회용 기동에서 반드시 지정한다. 기본값은 `true`이므로 생략하면 19시 예약 실행이 활성화된다.

## 5. 실제 Jira 티켓 실행

### 5.0 실행 환경 변수

| 변수 | 로컬 직접 실행 | AWS 또는 SQS 실행 |
|---|---|---|
| `TICKET_SOURCE` | 화면 확인 `mock`, 실제 연동 `jira` | 대시보드 `jira` |
| `EXECUTION_BACKEND` | `direct` | 대시보드에서 로컬로 보내려면 `sqs-local` |
| `ENABLE_INTERNAL_SCHEDULER` | 수동 검증은 `false` | 외부 예약 실행과 함께 쓸 때 `false` |
| `AWS_PROFILE` | Runtime을 호출할 로컬 AWS 프로필 | ECS는 task role 사용 |
| `AWS_REGION`, `AWS_DEFAULT_REGION`, `OWL_JIRA_REGION` | 호출 리전 지정 | 큐와 Runtime의 리전에 맞춤 |
| `OWL_JIRA_AGENT_ARN` | 사용 허가를 받은 기존 Runtime ARN | 스택의 `OwlJiraAgentArn` |
| `CODEX_MODEL` | 지정하면 해당 모델, 비우면 CLI 설정 사용 | 스택의 `BedrockModelId`가 주입됨 |
| `JIRA_REVIEW_STATUS` | 목적지 상태의 정확한 표시명, 기본 `검토 중` | 빈 값이면 전이 생략. 댓글 등록은 별도 수행 |
| `LOCAL_WORK_QUEUE_URL`, `LOCAL_EVENT_QUEUE_URL` | 직접 실행에는 불필요 | `sqs-local` 대시보드와 local worker 모두 필요 |
| `PORT` | 기본 `3000` | 컨테이너 포트와 일치 |

### 5.1 CLI와 인증 준비

Node.js·npm, Git, GitHub CLI(`gh`), AWS CLI, `jq`를 준비한다. 대상 저장소가 Java·Gradle 등을 사용하면 JDK 등 해당 빌드 도구도 설치한다. 하네스 Python 패키지만으로 대상 제품의 개발 환경이 완성되지는 않는다.

```bash
npm install -g @openai/codex@0.160.1
codex login
codex login status
gh auth login
gh auth status
git --version
jq --version
```

위 Codex 버전은 현재 컨테이너의 핀을 따른다. 로컬은 Codex 로그인 환경을 사용하고, AWS 이미지는 Bedrock provider를 사용한다. 저장소 [AGENTS.md](AGENTS.md), 단계별 Skill, [중지 훅](.codex/hooks/README.md)을 읽고 사용하는 CLI 버전의 훅 지원·신뢰 설정을 확인한다.

### 5.2 OWL Runtime 연결

아래 값을 본인 환경의 AWS 프로필·Runtime ARN으로 바꾼다. 프로필 인증은 조직의 AWS 로그인 절차를 먼저 완료한다.

```bash
export AWS_PROFILE="your-profile"
export AWS_REGION="ap-northeast-2"
export AWS_DEFAULT_REGION="$AWS_REGION"
export OWL_JIRA_REGION="$AWS_REGION"
export OWL_JIRA_AGENT_ARN="arn:aws:bedrock-agentcore:ap-northeast-2:ACCOUNT_ID:runtime/RUNTIME_ID"
export JIRA_REVIEW_STATUS="검토 중"

aws sts get-caller-identity
python -m harness.owl_jira search --jql 'key = "YOUR-123"' --limit 1
```

호출 주체는 해당 Runtime의 `bedrock-agentcore:InvokeAgentRuntime` 권한이 필요하다. Jira OAuth 토큰은 OWL 내부에서 관리한다. 상세 화면은 `operation=read_issue`를 지원하는 Runtime 버전이 필요하다. 관련 코드는 [Jira 어댑터](harness/owl_jira.py), [Runtime 진입점](deploy/aws/owl_jira_agent/agent_runtime.py)에 있다.

### 5.3 티켓 작성

```text
제목: 잘못된 비밀번호로 로그인할 때 401 반환
라벨: overnight

대상 저장소: https://github.com/YOUR_ORG/YOUR_REPO.git
구현 범위: 기존 로그인 API의 비밀번호 오류 처리
완료 기준:
- 잘못된 비밀번호는 401을 반환한다.
- 정상 로그인 동작은 유지된다.
- 관련 회귀 테스트와 전체 테스트가 통과한다.
검증 명령: 해당 저장소에서 실제 실행 가능한 명령
제약: 공개 API 형식과 데이터베이스 스키마는 변경하지 않는다.
```

티켓은 작은 범위와 객관적인 완료 기준을 포함해야 한다. 저장소 clone·push·PR 권한도 필요하다. 샘플 티켓의 저장소 URL은 본인 저장소로 바꾸고, 기존 실제 실행의 `ticket.json`을 임의로 덮어쓰지 않는다.

### 5.4 대시보드에서 실행

```bash
export TICKET_SOURCE=jira
export EXECUTION_BACKEND=direct
export ENABLE_INTERNAL_SCHEDULER=false
export OVERNIGHT_JQL='labels = "overnight" AND status != Done ORDER BY priority DESC'
python -m harness.app
```

1. 대시보드에서 티켓 상세·저장소·완료 기준을 확인한다.
2. 테스트용 티켓 한 건을 선택해 실행한다.
3. 실행별 로그에서 Planner → Initializer → Runner → Evaluator를 확인한다.
4. `final_verify="pass"`, 평가 `PASS`, 실행 종료와 PR URL을 확인한다.
5. GitHub에서 diff와 테스트를 검토하고 사람이 병합한다.

검증과 평가를 통과하면 실제 push·PR 생성·Jira 댓글·상태 전이가 수행된다. 상태 전이를 끄려면 `JIRA_REVIEW_STATUS=""`로 설정한다. 댓글 보고는 별도로 수행된다.

### 5.5 완료 판정

작업 한 건이 끝나면 다음 네 가지를 함께 확인한다.

```bash
TICKET_KEY="YOUR-123"
jq '{phase, final_verify}' "state/loop-state-${TICKET_KEY}.json"
jq '{verdict, issues}' "state/evaluator-result-${TICKET_KEY}.json"
curl --fail http://localhost:3000/api/run-state
```

- loop state의 `final_verify`가 `pass`이고 필요한 테스트의 실행 근거가 있다.
- 독립 평가 결과의 `verdict`가 `PASS`다.
- `/api/run-state`에서 해당 티켓의 `ended_at`과 `pr_url`이 채워져 있다.
- 생성된 PR의 base, 변경 파일, 테스트 결과가 티켓 범위와 맞는다.

화면에 먼저 표시되는 `PASS`만으로 PR 생성까지 끝났다고 판단하지 않는다. Jira 댓글·상태 전이는 실패해도 PR 성공 상태를 되돌리지 않으므로 `Jira 댓글 등록`, `Jira 상태 전이 완료` 로그와 실제 Jira 상태를 별도로 확인한다. `/api/tickets/<KEY>`의 HTTP 202는 상세 조회 진행 중이라는 뜻이며, 잠시 후 같은 주소를 다시 조회한다.

## 6. 실행 경로별 차이

| 명령·경로 | 동작 |
|---|---|
| `python -m harness.app` + 실행 버튼 | 직접 실행 또는 SQS 전달, 평가·PR·Jira 보고 |
| `python -m harness.worker` | Jira 후보를 조회·스냅샷 저장 후 순차 처리하고 종료 |
| `python -m harness.local_worker` | SQS 작업을 받아 로컬에서 같은 하네스 실행 |
| `./run.sh YOUR-123` | Codex 세션 반복과 최종 검증 상태 확인. 독립 평가·PR 자동 호출 없음 |
| `./schedule.sh` | Jira 검색 후 티켓마다 `run.sh` 호출. 자체 시간 예약 기능 없음 |

전체 흐름을 재현하려면 대시보드 또는 `harness.worker`를 사용한다. `run.sh`의 성공은 PR까지 생성됐다는 의미가 아니다.

내부 스케줄러를 사용할 경우 `ENABLE_INTERNAL_SCHEDULER=true`, `OVERNIGHT_HOUR`와 `APP_TIMEZONE`을 설정한다. 기본은 19시·Asia/Seoul이다. 내부 스케줄러는 직접 순차 실행을 호출하므로 SQS 전용 운영에서는 끈다. AWS 외부 스케줄러와 중복 활성화하지 않는다.

## 7. SQS로 로컬 머신에서 실행

필요한 구성은 Work Queue와 Event Queue 두 개다.

```text
대시보드 → Work Queue → 로컬 Worker → Codex·GitHub
대시보드 ← Event Queue ← 실행 로그와 상태
```

대시보드 환경에 `EXECUTION_BACKEND=sqs-local`, 두 큐 URL을 설정하고 내부 스케줄러는 끈다. 로컬 Worker는 별도 checkout·인증 환경에서 실행할 수 있다. 메시지에는 티켓 키와 실행 ID가 전달되며 저장소 파일 전체를 전송하지 않는다.

```bash
# 앞 절의 로컬 AWS·OWL·Codex·GitHub 인증을 완료한 터미널에서 실행
export LOCAL_WORK_QUEUE_URL="https://sqs.ap-northeast-2.amazonaws.com/ACCOUNT_ID/overnight-jira-work"
export LOCAL_EVENT_QUEUE_URL="https://sqs.ap-northeast-2.amazonaws.com/ACCOUNT_ID/overnight-jira-events"
python -m harness.local_worker
```

실제 큐 URL과 Runtime ARN은 스택 출력에서 확인한다. 아래 명령은 배포 설정을 바꾸지 않는 조회다.

```bash
aws cloudformation describe-stacks \
  --stack-name overnight-jira-infra \
  --region "$AWS_REGION" \
  --query 'Stacks[0].Outputs' --output table
```

출력의 `LocalWorkQueueUrl`, `LocalEventQueueUrl`, `OwlJiraAgentArn`을 각 환경 변수에 복사한다. 대시보드와 local worker가 같은 큐 쌍을 사용해야 한다.

로컬 AWS 주체에는 Work Queue 수신·삭제·visibility 변경 권한, Event Queue 전송 권한이 필요하다. 대시보드에는 반대 방향의 권한이 필요하다. 정책 예시는 [AWS 가이드](deploy/aws/README.md)에 있다.

Worker는 처리 중 5분마다 메시지 visibility를 연장하고 완료 ID를 기록한다. 장애 시 재전달될 수 있으므로 완전한 exactly-once 실행을 보장하지는 않는다.

로컬 Worker는 Gradle localhost 소켓 문제 때문에 **Initializer·Runner를 기본 `danger-full-access`로 실행**한다. Planner는 `workspace-write`, Evaluator는 `read-only`다. 신뢰할 수 있는 저장소에서 사용한다. 제한 모드는 다음과 같이 지정한다.

```bash
export OVERNIGHT_LOCAL_CODEX_SANDBOX=workspace-write
```

제한 모드에서는 대상 테스트의 소켓·권한 요구로 실행이 막힐 수 있다. 대시보드에서 SQS Worker를 원격 중지하는 기능은 없으며 Worker 호스트에서 중지해야 한다.

## 8. 재시도·복구·로그

| 항목 | 기본값·동작 |
|---|---|
| Planner·Initializer | 단계별 3회 |
| Runner | 연속 실패 한도 5회, 체크포인트 진행 시 초기화 |
| Runner 세션 timeout | 세션당 14,400초 |
| 독립 평가 실행 오류 | 3회 재시도 |
| 수정·재평가 반복 | 3회 |
| Codex 429 | 별도 한도와 지수 백오프, 기본 30초부터 최대 900초 |

설정은 `OVERNIGHT_PLANNER_MAX_ATTEMPTS`, `OVERNIGHT_INITIALIZER_MAX_ATTEMPTS`, `OVERNIGHT_RUNNER_MAX_ATTEMPTS`, `OVERNIGHT_EVALUATOR_MAX_ATTEMPTS`, `OVERNIGHT_EVALUATION_CYCLES_MAX_ATTEMPTS`, `OVERNIGHT_RATE_LIMIT_MAX_ATTEMPTS`, `OVERNIGHT_RATE_LIMIT_BACKOFF_SECONDS`를 사용한다. 정확한 동작은 [`_run_codex_stage_with_retries()`](harness/app.py)를 따른다. 진행 시 예산이 초기화되므로 고정된 전체 실행 시간·비용 상한은 아니다.

재개 시 같은 티켓을 다시 실행하고 기존 workspace·Git 이력을 보존한다. 실행 중인 티켓 스냅샷은 입력 기준으로 유지한다. 새 요구사항을 반영하려면 기존 실행을 정리한 뒤 명시적으로 새 스냅샷과 계획을 준비한다.

직접 실행 중지는 프로젝트 루트의 `AGENT_STOP`과 Codex PreToolUse 훅을 사용한다. 다음 티켓 시작 전에도 확인한다. 훅이 활성화되어 있어야 현재 Codex의 다음 도구 호출을 차단하며, 프로세스 강제 종료 기능은 아니다. 새 실행 요청은 기존 중지 파일을 정리한다.

주요 조회 API:

- `GET /api/tickets`: 티켓 목록
- `GET /api/tickets/<KEY>`: 상세, 로딩 중에는 HTTP 202 가능
- `POST /api/start`: `{"keys":["YOUR-123"]}`로 실행 요청
- `GET /api/run-state`: 현재 실행 상태
- `GET /api/runs?key=YOUR-123`: 실행 이력
- `GET /api/runs/<KEY>/<RUN_ID>/logs?cursor=0`: 실행별 로그
- `GET /api/logs?scope=system`: SSE 시스템 로그

## 9. AWS 배포 재현

상세 절차와 IAM 정책은 [deploy/aws/README.md](deploy/aws/README.md)를 따른다.

1. 기존 ECS 클러스터, 인터넷 접근 가능한 서브넷과 ALB용 다른 AZ 서브넷을 준비한다.
2. [CloudFormation JSON](deploy/aws/cloudformation.json) 또는 [YAML](deploy/aws/cloudformation.yml)의 파라미터를 본인 환경에 맞춘다.
3. 특히 `OwlJiraAgentArn`, `BedrockModelId`, `ClusterName`, VPC·서브넷, `DashboardIngressCidr`, GitHub OIDC subject를 수정한다.
4. 스택을 생성해 ECR·EFS·IAM·SQS·ALB·대시보드 서비스·Worker task definition을 준비한다. 기존 클러스터를 전제로 하며 클러스터를 새로 만들지는 않는다.
5. 생성된 Secrets Manager의 GitHub 토큰에 대상 저장소의 push·PR 권한이 있는 값을 설정한다.
6. 이미지를 빌드·push하고 대시보드 ECS 서비스를 새로 배포한다. 첫 이미지 업로드 전에는 서비스가 이미지를 가져오지 못할 수 있다.
7. 수동 Worker task로 테스트 티켓을 검증한다.
8. 원하는 경우에만 초기 `DISABLED` 상태의 EventBridge 일정을 활성화한다.

```bash
AWS_REGION=ap-northeast-2 STACK_NAME=overnight-jira-infra \
  bash deploy/aws/build-and-push.sh
```

스크립트는 이미지를 push하며 서비스 재시작은 별도로 수행해야 한다. [GitHub Actions](.github/workflows/deploy-worker.yml)는 테스트·이미지 push·대시보드 재배포를 수행하지만, 현재 AWS 계정 ARN과 조직 전용 OIDC subject가 지정되어 있으므로 포크에서는 반드시 수정한다.

AWS 이미지의 [Codex 설정](deploy/aws/codex-config.toml)은 `amazon-bedrock-runtime` provider다. 모델 ID는 스택 파라미터로 주입하며 해당 계정·리전·조직 정책에서 사용 가능한 모델을 선택한다. ECS task role에 모델 및 AgentCore 호출 권한이 필요하다. Jira OAuth·OpenAI API 키를 컨테이너에 복사하지 않는다.

EFS는 `/runtime`에 마운트하고 `workspace/`, `state/`, `logs/`를 연결한다. 로컬 Worker의 파일은 로컬 디스크에 있으므로 AWS와 자동 공유되지 않는다. ALB 기본 구성은 HTTP이며 애플리케이션 자체 인증이 없으므로 접근 CIDR을 제한하고 조직의 인증·TLS 계층을 적용한다.

## 10. 문제 해결과 코드 읽기 순서

| 증상 | 확인할 것 |
|---|---|
| `PENDING` | Codex 실행 파일이 PATH에 있는지. 로그인은 별도 확인 |
| `PLAN_ERROR` / `PLAN_FAIL` | 저장소 권한, 계획 파일, Planner 로그 |
| `BLOCKED` | discovery의 `blocked`, `reason` |
| `INIT_FAIL` | init.sh·진행 파일·상태 파일, baseline·빌드 도구 |
| `EXEC_ERROR` | 테스트 실패, 권한·소켓, Runner 체크포인트 |
| `NEEDS_WORK` | evaluator-result의 이슈와 Runner 수정 기록 |
| `EVAL_ERROR` | 평가 세션 오류·응답 JSON·스키마 |
| `PR_ERROR` | GitHub 권한, origin·브랜치, push·gh 로그 |
| Jira 조회 오류 | AWS 로그인·권한·ARN·Runtime 버전, 요청 ID |

코드는 다음 순서로 읽으면 전체 흐름이 연결된다.

1. [AGENTS.md](AGENTS.md): 실행 원칙과 완료 기준
2. [harness/app.py](harness/app.py): `_execute_ticket`, 재시도, Codex 프로세스, API
3. [.agents/skills](.agents/skills): 각 Codex 단계의 실제 지침
4. [harness/owl_jira.py](harness/owl_jira.py): Jira AgentCore 연결
5. [harness/pr_generator.py](harness/pr_generator.py): Git push와 PR 생성
6. [harness/local_worker.py](harness/local_worker.py), [SQS transport](harness/sqs_transport.py): 원격 실행
7. [harness/run_logs.py](harness/run_logs.py): 실행별 이력과 로그
8. [tests](tests): 상태 전이·복구·연동의 검증 사례

현재 구조는 단일 팀 파일럿을 위한 파일·메모리 기반 하네스다. 여러 실행 주체가 같은 workspace를 동시에 수정하지 않게 운영한다. 스키마 검증, 검증 결과와 커밋 연결, 중복 PR 방지, 다중 프로세스 잠금, 인증은 확장 전 보강할 지점이다.

## 11. 이번 문서에서 확인한 실행 결과

2026년 12월 2일의 로컬 소스와 `.venv`에서 다음을 확인했다. 테스트 대상은 하네스이며 실제 Jira 작업 구현·AWS 배포 성공을 뜻하지 않는다.

| 확인 | 결과 |
|---|---|
| `python -m pytest -q` | 84 passed, 2 warnings. FastAPI `on_event` 폐기 예정 경고 |
| Bash 실행 스크립트별 `bash -n`, 진입점·중지 훅별 `sh -n` | 모두 구문 검사 통과 |
| ZIP을 별도 폴더에 풀어 동일한 로컬 `.venv`로 테스트 | 84 passed, 2 warnings. 새 환경에서 패키지를 재설치한 검증은 아님 |
| mock 모드의 `/`, `/api/tickets`, `/api/run-state`, `/api/runs` | 인프로세스 HTTP 검사에서 모두 200 |
| mock 티켓 | `CHRG-` 티켓이 목록에 포함됨 |

Jira OAuth, AgentCore Runtime의 실제 접근 권한, 대상 제품 저장소의 테스트 환경, Bedrock 접근과 GitHub push 권한은 실행 환경마다 별도로 준비해야 한다. 이 문서 작성 중 실제 Jira 댓글·전이, PR 생성, AWS 배포·예약 실행은 수행하지 않았다.
