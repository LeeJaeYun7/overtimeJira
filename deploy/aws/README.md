# AWS ECS Fargate deployment

This deployment keeps `python -m harness.app` running as an ECS Fargate service behind an Application Load Balancer and runs `python -m harness.worker` as a separate scheduled task. The EventBridge schedule is created disabled so credentials and the image can be verified before unattended execution.

## 1. Create the CloudFormation stack in the AWS console

1. Open **CloudFormation → Stacks → Create stack → With new resources**.
2. Choose **Upload a template file** and upload `deploy/aws/cloudformation.json`. The JSON file is the console-safe equivalent of `cloudformation.yml` and avoids browser-side YAML tag parsing differences.
3. Use stack name `overnight-jira-infra`.
4. Keep `ClusterName` as `overnight-jira`.
5. Select the VPC and one public subnet that can reach the internet. This subnet also hosts the EFS mount target and both ECS workloads.
6. For `LoadBalancerSubnetId`, select another public subnet in a different Availability Zone.
7. Set `DashboardIngressCidr` to your public IPv4 address with `/32`. Do not expose the unauthenticated dashboard to `0.0.0.0/0`.
8. Keep the schedule at `19:00 Asia/Seoul`, or change it as needed.
9. Acknowledge that the template creates IAM resources and create the stack.

The stack creates an ECR repository, encrypted EFS runtime volume, CloudWatch log group, a GitHub token secret, an always-on dashboard service and load balancer, a worker task definition, and a disabled EventBridge schedule. It does not create another ECS cluster. Codex uses Amazon Bedrock Runtime, while Jira access goes through the deployed OWL Jira AgentCore Runtime. The legacy Atlassian API-key secret remains in the template during migration but is no longer injected into either container.

## 2. Fill the secrets in the AWS console

Open **Secrets Manager** and set each secret as plain text containing only its value:

- `overnight-jira/github-token`

Use a fine-grained GitHub token. Never put it in this repository, a Docker build argument, or a CloudFormation parameter. Jira OAuth credentials remain isolated in `owl_jira_agent`; the worker receives only its Runtime ARN.

## Bedrock access

The worker configures Codex with `model_provider = "amazon-bedrock-runtime"` and defaults to the `global.openai.gpt-6-sol` inference profile. Before running a task:

1. Confirm that the selected OpenAI model is available to this AWS account in Amazon Bedrock.
2. Confirm that the organization permits global cross-Region inference, or override the `BedrockModelId` stack parameter with an approved profile.
3. Keep the generated task-role policy that grants `bedrock:InvokeModel` and `bedrock:InvokeModelWithResponseStream`.
4. Keep the scoped `bedrock-agentcore:InvokeAgentRuntime` permission for `OwlJiraAgentArn`.

The ECS task obtains temporary AWS credentials from its task role. Do not create or store `OPENAI_API_KEY` or long-lived AWS access keys for the worker.

### Update the stack created with the earlier OpenAI-key template

1. Upload the current `deploy/aws/cloudformation.json` to S3, replacing the earlier template object.
2. Open **CloudFormation → Stacks → overnight-jira-infra → Update**.
3. Choose **Replace current template**, enter the updated S3 URL, and keep the existing VPC and subnet parameters.
4. Review and submit the change set. It should add the AgentCore invocation policy and environment variables, register a new task-definition revision, and stop injecting `ATLASSIAN_API_KEY`.

Do not enable the EventBridge schedule until this update and a manual ECS task both succeed.

## 3. Configure GitHub image deployment

The stack creates `overnight-jira-github-deploy`, an OIDC role trusted only by the
organization-hardened `GitHubOidcSubject` for this repository's `main` branch. It can authenticate to
ECR and push images only to the stack's `overnight-jira` repository. No long-lived
AWS access key is stored in GitHub.

After this template version has been deployed, push to `main` or run
**Actions → Deploy worker image → Run workflow**. The workflow runs the test suite,
builds the `linux/amd64` container, pushes both `latest` and the Git commit SHA
to ECR, and forces a new dashboard-service deployment when the service exists.

If this AWS account already has the GitHub Actions identity provider, pass its ARN
as the `GitHubOidcProviderArn` stack parameter. Otherwise leave it blank and the
stack creates the provider.

### Manual fallback

From the repository root:

```bash
chmod +x deploy/aws/build-and-push.sh
AWS_REGION=ap-northeast-2 ./deploy/aws/build-and-push.sh
```

The image installs the pinned Codex CLI version from the official `@openai/codex` npm package, installs the Bedrock Runtime provider configuration, and runs as the unprivileged `overnight` user. Override `CODEX_VERSION` as a Docker build argument only after testing the new version.

## 4. Test one task manually

1. Open **ECS → Clusters → overnight-jira**.
2. Select **Tasks → Run new task**.
3. Choose launch type **Fargate** and task family `overnight-jira-worker`.
4. Select the same VPC and a public subnet, enable a public IP, and select the generated `OvertimeJira` security group.
5. Run the task and follow `/ecs/overnight-jira` in CloudWatch Logs.

Do not enable the daily schedule until this task exits successfully and creates the expected test PR.

## 5. Enable the schedule

Open **EventBridge Scheduler → Schedules → overnight-jira-daily**, choose **Edit**, change the state to **Enabled**, and save.

## Dashboard

After the stack update completes, open the stack's **Outputs** tab and follow `DashboardUrl`. ECS keeps one `overnight-jira-server` task running and replaces it automatically if it exits. The dashboard listener uses HTTP on port 80 and has no application authentication, so keep `DashboardIngressCidr` restricted to trusted addresses. The dashboard's in-process scheduler is disabled in AWS; EventBridge is the sole scheduler, and its worker exits after each run.

The AWS dashboard uses `TICKET_SOURCE=jira`: it performs a read-only search through the OWL Jira AgentCore Runtime and caches the result for five minutes. Packaged `mock/` tickets remain available for local development but are not displayed in AWS. A dashboard refresh never starts implementation automatically. The default `EXECUTION_BACKEND=direct` runs explicitly selected work inside the AWS dashboard task. The optional `EXECUTION_BACKEND=sqs-local` instead writes requests to SQS for a separately running local worker. The disabled EventBridge schedule still starts the ECS worker directly when it is enabled. The default query selects non-Done issues with the `overnight` label.

Dashboard list refreshes request only search-result fields. Opening a ticket loads its full description, acceptance criteria, and comments through `/api/tickets/{key}`. List polling and detail previews do not overwrite execution snapshots. This keeps list refreshes independent of generating every issue's full details in one long AgentCore response. Interrupted read-only searches retry up to three times with backoff; comments and transitions are not replayed. Stream failures include the AWS request ID, runtime session ID, and elapsed time for CloudWatch correlation. If all attempts fail, the dashboard retains its last successful list.

Ticket details use the OWL runtime's structured `{"operation":"read_issue","issue_key":"OWL-12"}` request. The runtime reads Jira through its existing OAuth adapter and yields `{"jira_issue": ...}` with the original issue fields, without asking the language model to transcribe them. The dashboard converts Atlassian Document Format to text while retaining lists, code, link targets, and comment bodies. Acceptance criteria are extracted from the original description. Legacy `prompt` invocations continue to use the existing agent and tools.

Deploy `deploy/aws/owl_jira_agent/Dockerfile` to the existing OWL runtime before deploying a dashboard that calls `read_issue`. Keep the runtime's IAM role, network, OAuth configuration, and environment unchanged, and verify the DEFAULT endpoint's `liveVersion`. The overlay image pins the previously deployed OWL image so its OAuth adapter and dependencies are preserved.

If CloudFront exposes the dashboard at `/overnight/` through the EC2 Nginx proxy, its `proxy_pass` must point to the stack's `DashboardUrl` with a trailing `/`, rather than an old process on `127.0.0.1:3000`. Preserve the existing Basic authentication and the `sub_filter "'/api/" "'/overnight/api/"` rule. Dashboard API calls use single-quoted `/api/` prefixes so this rule also rewrites the ticket-detail polling URL. Detail requests return HTTP 202 while loading, keeping each request short even when AgentCore takes more than a minute.

The load balancer must also allow TCP 80 from the EC2 proxy's public IP as a `/32` source. Restrict this to the proxy address; its VPC may differ from the ECS VPC. Back up and validate Nginx configuration before reloading it.

### Ticket and execution logs

Each ticket card has a **로그 보기** action. The log panel selects a ticket and then an execution, independently of the checkboxes used to start work. Execution timestamps, status, and a shortened run ID distinguish retries. **시스템 로그** is an explicit separate choice for Jira refresh and dashboard messages.

All execution backends expose history through `GET /api/runs?key=OWL-12`. Direct execution and SQS events retain `state/run-history/<KEY>/<RUN_ID>/run.json` plus `dashboard.log.jsonl` on persistent storage. `GET /api/runs/<KEY>/<RUN_ID>/logs?cursor=0` replays that run with byte cursors; it never starts or resumes work. Execution context tags lines even when a subprocess message omits its ticket key. A `log_complete` flag keeps the viewer polling through evaluation and cleanup even if an intermediate stage has already reported PASS. Existing AgentCore run replay remains available.

For older executions without separate archives, **이전 통합 로그에서 조회** reads only lines with the exact ticket key from the retained combined log. These lines cannot reliably be divided into execution attempts, and missing original lines cannot be reconstructed. Viewing logs never changes queue selection or executes a ticket.

## Run dashboard-selected work on a local machine

The stack creates two queues:

- `overnight-jira-work`: dashboard requests consumed by the local worker
- `overnight-jira-events`: local logs, status changes, verdicts, and PR URLs consumed by the dashboard

Keep the EventBridge schedule disabled when dashboard-selected work must run only on the local machine.

### 1. Deploy the queues and dashboard configuration

The default deployment runs in AWS. To opt into local execution, change the dashboard task's `EXECUTION_BACKEND` to `sqs-local`. Update `overnight-jira-infra` with the adjusted `deploy/aws/cloudformation.json`. Confirm that `LocalWorkQueue`, `LocalEventQueue`, and `TaskRole` are configured and the dashboard uses the new task-definition revision. Copy these values from the stack's **Outputs** tab:

- `LocalWorkQueueUrl`
- `LocalWorkQueueArn`
- `LocalEventQueueUrl`
- `LocalEventQueueArn`

Push the current image to ECR through the GitHub deployment workflow after the stack update. The image must include `harness.local_worker` and the SQS-backed dashboard code before using **야근 시작**.

### 2. Grant the local AWS identity queue access

Attach the following policy to the role or IAM Identity Center permission set used by the local `AWS_PROFILE`. Replace the two resource values with the queue ARNs from the stack outputs.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": [
        "sqs:ReceiveMessage",
        "sqs:DeleteMessage",
        "sqs:ChangeMessageVisibility",
        "sqs:GetQueueAttributes"
      ],
      "Resource": "LOCAL_WORK_QUEUE_ARN"
    },
    {
      "Effect": "Allow",
      "Action": "sqs:SendMessage",
      "Resource": "LOCAL_EVENT_QUEUE_ARN"
    }
  ]
}
```

The local identity also needs `bedrock-agentcore:InvokeAgentRuntime` access to `OwlJiraAgentArn` so it can read the selected Jira ticket. Do not create long-lived AWS keys for this worker; use the existing AWS profile or IAM Identity Center session.

### 3. Start the local worker

From the repository root, verify all three local identities first:

```bash
aws sts get-caller-identity --profile devcraft
codex login status
gh auth status
```

Then export the stack output values and start the worker:

```bash
source .venv/bin/activate

export AWS_PROFILE="devcraft"
export AWS_REGION="ap-northeast-2"
export AWS_DEFAULT_REGION="ap-northeast-2"
export OWL_JIRA_REGION="ap-northeast-2"
export OWL_JIRA_AGENT_ARN="arn:aws:bedrock-agentcore:ap-northeast-2:ACCOUNT_ID:runtime/RUNTIME_ID"
export LOCAL_WORK_QUEUE_URL="https://sqs.ap-northeast-2.amazonaws.com/ACCOUNT_ID/overnight-jira-work"
export LOCAL_EVENT_QUEUE_URL="https://sqs.ap-northeast-2.amazonaws.com/ACCOUNT_ID/overnight-jira-events"

caffeinate -dimsu python -m harness.local_worker
```

The worker uses outbound SQS polling, so no inbound port needs to be opened on the local machine. Keep this process running, open the AWS dashboard, select a ticket, and press **야근 시작**. The local worker clones or refreshes the ticket's target repository under `workspace/<KEY>/repo`, runs Codex and the required tests, pushes the verified branch with the local GitHub identity, and creates the PR. Logs and the final PR URL are sent back through the event queue and appear on the AWS dashboard.

The local worker extends SQS message visibility every five minutes while a ticket is running. If the process crashes, the message becomes visible again after the current visibility timeout so a restarted worker can retry it.

The worker also performs bounded self-recovery. Planner and initializer stages retry up to three times, implementation retries up to five Codex sessions, and evaluator infrastructure errors retry up to three times. `NEEDS_WORK` feedback is saved to `state/evaluator-result-<KEY>.json`, returned to the implementation phase, and independently evaluated again. Completed artifacts, feature results, tests, and Git commits are preserved. Unexpected worker-level failures restart the SQS polling loop up to five times with a five-second delay. Override these limits with `OVERNIGHT_<STAGE>_MAX_ATTEMPTS`, `OVERNIGHT_EVALUATION_CYCLES_MAX_ATTEMPTS`, `LOCAL_WORKER_MAX_RESTARTS`, and `LOCAL_WORKER_RESTART_DELAY`; values remain bounded to prevent infinite retry and cost loops.

Codex HTTP 429 responses use bounded exponential backoff (30, 60, 120 seconds, and so on) and do not consume the runner's implementation retry count. Configure the initial delay with `OVERNIGHT_RATE_LIMIT_BACKOFF_SECONDS` and the separate retry limit with `OVERNIGHT_RATE_LIMIT_MAX_ATTEMPTS`.

The local SQS worker sets `OVERNIGHT_LOCAL_CODEX_SANDBOX=danger-full-access` for the initializer and runner stages because Gradle 8 requires localhost UDP/TCP sockets even with `--no-daemon`, which the Codex macOS `workspace-write` sandbox blocks. Planner stays in `workspace-write`, evaluator stays in `read-only`, and this broader mode is never enabled by the AWS dashboard or scheduled ECS worker. Only run the local worker for trusted Jira projects and repositories. To restore the restrictive behavior explicitly, export `OVERNIGHT_LOCAL_CODEX_SANDBOX=workspace-write`; Gradle-based tickets will then remain blocked unless their tests do not require local socket binding. All mutable stages use the ignored `.runtime/gradle` cache instead of the user's global Gradle cache.

## Jira 티켓 생성 가이드

### 1. Jira에서 티켓 만들기

Jira에서 **만들기(Create)** 를 누르고 다음 기준으로 Task, Story 또는 Bug를 생성합니다.

| 항목 | 입력 기준 |
| --- | --- |
| 프로젝트 | 실제 코드를 관리하는 Jira 프로젝트 |
| 요약 | 구현 결과가 분명하게 드러나는 한 문장 |
| 설명 | 배경, 구현 범위, 저장소 URL, 완료 조건, 검증 방법 포함 |
| 라벨 | `overnight`를 정확히 추가 |
| 상태 | `Done`이 아닌 작업 가능한 상태 |
| 우선순위 | 자동 실행 순서를 결정할 실제 우선순위 |
| 원래 추정치 | 선택 사항. 입력하면 대시보드 예상 시간 계산에 사용 |

기본 조회 JQL은 다음과 같습니다.

```jql
labels = "overnight" AND status != Done ORDER BY priority DESC
```

프로젝트의 완료 상태 이름이 `Done`이 아니라면 CloudFormation의 `OvernightJql`을 프로젝트 워크플로에 맞게 변경합니다. 상태 이름과 무관하게 완료 범주를 제외하려면 다음처럼 설정할 수 있습니다.

```jql
labels = "overnight" AND statusCategory != Done ORDER BY priority DESC
```

### 2. 설명 템플릿

아래 내용을 Jira 설명에 복사한 뒤 대괄호 부분을 실제 값으로 바꿉니다.

```markdown
## 배경
[왜 이 작업이 필요한지와 현재 문제를 설명합니다.]

## 구현 범위
- [수정할 기능 또는 동작]
- [영향을 받는 API, 화면 또는 배치]

## 대상 저장소
https://github.com/[organization]/[repository]

## 완료 조건
- [사용자가 확인할 수 있는 결과 1]
- [사용자가 확인할 수 있는 결과 2]
- 기존 테스트가 모두 통과한다.
- 변경 사항을 검증하는 테스트를 추가한다.

## 검증 방법
- [실행할 테스트 명령 또는 재현 절차]
- [예상되는 결과]

## 제약 및 제외 범위
- [변경하면 안 되는 영역]
- [이번 티켓에서 다루지 않는 사항]
```

완료 조건은 “정상 동작한다”처럼 모호하게 쓰지 말고 입력, 동작, 예상 결과를 확인할 수 있도록 작성합니다. 한 티켓에는 가능하면 하나의 저장소와 독립적으로 검증 가능한 변경만 넣습니다. 비밀번호, API 토큰, 개인키 같은 비밀 값은 티켓에 적지 않습니다.

원래 추정치를 입력하지 않은 티켓도 실행 대상으로 선택할 수 있습니다. 이 경우 대시보드에는 `?h`로 표시되고 전체 예상 시간 계산에는 기본 4시간이 사용됩니다.

### 3. 작성 예시

```text
요약: 실패한 충전 세션 재시도 횟수를 관리자 화면에 표시
라벨: overnight
우선순위: High
원래 추정치: 4h
```

```markdown
## 배경
운영자가 충전 세션의 재시도 여부를 로그에서만 확인하고 있다.

## 구현 범위
- 세션 조회 API에 retryCount를 추가한다.
- 관리자 세션 상세 화면에 재시도 횟수를 표시한다.

## 대상 저장소
https://github.com/sk-electlink/example-service

## 완료 조건
- 재시도 이력이 없는 세션은 0으로 표시된다.
- 재시도한 세션은 실제 retryCount가 표시된다.
- API 및 화면 테스트가 추가되고 기존 테스트가 모두 통과한다.

## 검증 방법
- `python -m pytest -q`를 실행한다.
- 재시도 횟수가 0과 2인 테스트 데이터로 화면을 확인한다.

## 제약 및 제외 범위
- 재시도 정책 자체는 변경하지 않는다.
```

### 4. 대시보드에서 확인하고 실행하기

1. 티켓을 저장하고 `overnight` 라벨이 붙었는지 확인합니다.
2. 최대 5분 후 대시보드를 새로고침합니다.
3. 티켓이 표시되면 선택하고 **야근 시작**을 눌러 수동 검증합니다. 티켓 생성이나 대시보드 조회만으로 구현이 자동 시작되지는 않습니다.
4. 수동 실행에서 구현, 테스트, 독립 평가와 PR 생성이 모두 성공한 뒤에만 `overnight-jira-daily` EventBridge 일정을 활성화합니다.

성공한 실행은 생성된 PR URL을 Jira 댓글로 남기고, `JiraReviewStatus`가 비어 있지 않으면 해당 상태로의 전이를 요청합니다. 티켓이 표시되지 않으면 먼저 Jira에서 위 JQL을 직접 실행하고, `/ecs/overnight-jira` 로그에서 `대시보드 Jira 티켓 새로고침 완료: N개`를 확인합니다.

## Persistence

The container mounts an encrypted EFS access point at `/runtime`. `/app/workspace`, `/app/state`, and `/app/logs` are symbolic links into that volume, so a later task can resume after an interruption. The initial template uses one mount target and one subnet; add mount targets in other Availability Zones before running tasks across multiple subnets.
