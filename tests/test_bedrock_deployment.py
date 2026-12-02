import json
from pathlib import Path


ROOT = Path(__file__).parent.parent


def test_cloudformation_uses_task_role_for_bedrock():
    template = (ROOT / "deploy/aws/cloudformation.yml").read_text()

    assert "bedrock:InvokeModel" in template
    assert "bedrock:InvokeModelWithResponseStream" in template
    assert "bedrock-agentcore:InvokeAgentRuntime" in template
    assert "Name: CODEX_MODEL" in template
    assert "Name: AWS_REGION" in template
    assert "Name: OWL_JIRA_AGENT_ARN" in template
    assert "Name: JIRA_REVIEW_STATUS" in template
    assert "Name: ATLASSIAN_API_KEY" not in template
    assert "AtlassianApiKeySecret" in template
    assert "JIRA_EMAIL" not in template
    assert "JIRA_API_TOKEN" not in template
    assert "JiraEmailSecret" not in template
    assert "JiraTokenSecret" not in template
    assert "OPENAI_API_KEY" not in template
    assert "OpenAISecret" not in template


def test_container_installs_user_level_bedrock_provider_config():
    dockerfile = (ROOT / "Dockerfile").read_text()
    config = (ROOT / "deploy/aws/codex-config.toml").read_text()

    assert "/home/overnight/.codex/config.toml" in dockerfile
    assert 'model_provider = "amazon-bedrock-runtime"' in config
    assert 'web_search = "disabled"' in config
    assert "mcp_servers.atlassian" not in config


def test_console_json_template_has_agentcore_configuration():
    template = json.loads((ROOT / "deploy/aws/cloudformation.json").read_text())

    assert template["AWSTemplateFormatVersion"] == "2010-09-09"
    assert template["Parameters"]["OwlJiraAgentArn"]["Default"].endswith(
        "runtime/owl_jira_agent-uc4w8y2Bjz"
    )
    policies = template["Resources"]["TaskRole"]["Properties"]["Policies"]
    assert any(policy["PolicyName"] == "InvokeOwlJiraAgent" for policy in policies)
    invoke_policy = next(
        policy for policy in policies
        if policy["PolicyName"] == "InvokeOwlJiraAgent"
    )
    invoke_resources = invoke_policy["PolicyDocument"]["Statement"][0]["Resource"]
    assert {"Ref": "OwlJiraAgentArn"} in invoke_resources
    assert {
        "Fn::Sub": "${OwlJiraAgentArn}/runtime-endpoint/*"
    } in invoke_resources


def test_github_actions_deploys_worker_through_scoped_oidc_role():
    template = (ROOT / "deploy/aws/cloudformation.yml").read_text()
    console_template = json.loads(
        (ROOT / "deploy/aws/cloudformation.json").read_text()
    )
    workflow = (ROOT / ".github/workflows/deploy-worker.yml").read_text()

    assert "AWS::IAM::OIDCProvider" in template
    assert "GitHubOidcSubject" in template
    assert "sk-electlink@267486871/overnight-jira@1399078189" in template
    assert "ecr:GetAuthorizationToken" in template
    assert "Resource: !GetAtt Repository.Arn" in template
    assert console_template["Resources"]["GitHubOidcProvider"]["Type"] == (
        "AWS::IAM::OIDCProvider"
    )
    assert "GitHubDeployRoleArn" in console_template["Outputs"]
    assert "id-token: write" in workflow
    assert "[skip deploy]" in workflow
    assert "actions/checkout@v6" in workflow
    assert "actions/setup-python@v6" in workflow
    assert "pytest pytest-asyncio httpx" in workflow
    assert "Verify GitHub OIDC claims" in workflow
    assert "EXPECTED_OIDC_SUB" in workflow
    assert "aws-actions/configure-aws-credentials@v5" in workflow
    assert "docker/build-push-action@v6" in workflow
    assert "platforms: linux/amd64" in workflow
    assert "ecs update-service" in workflow
    assert "--force-new-deployment" in workflow


def test_cloudformation_runs_dashboard_service_and_scheduled_worker():
    template = json.loads((ROOT / "deploy/aws/cloudformation.json").read_text())
    resources = template["Resources"]

    assert resources["DashboardService"]["Type"] == "AWS::ECS::Service"
    assert resources["DashboardLoadBalancer"]["Type"] == (
        "AWS::ElasticLoadBalancingV2::LoadBalancer"
    )
    dashboard_container = resources["DashboardTaskDefinition"]["Properties"][
        "ContainerDefinitions"
    ][0]
    worker_container = resources["WorkerTaskDefinition"]["Properties"][
        "ContainerDefinitions"
    ][0]
    assert dashboard_container["Command"] == ["python", "-m", "harness.app"]
    assert dashboard_container["PortMappings"][0]["ContainerPort"] == 3000
    assert {item["Name"]: item["Value"] for item in dashboard_container["Environment"]}[
        "ENABLE_INTERNAL_SCHEDULER"
    ] == "false"
    dashboard_environment = {
        item["Name"]: item["Value"]
        for item in dashboard_container["Environment"]
    }
    assert dashboard_environment["TICKET_SOURCE"] == "jira"
    assert dashboard_environment["JIRA_TICKET_CACHE_SECONDS"] == "300"
    assert dashboard_environment["EXECUTION_BACKEND"] == "direct"
    assert dashboard_environment["LOCAL_WORK_QUEUE_URL"] == {"Ref": "LocalWorkQueue"}
    assert dashboard_environment["LOCAL_EVENT_QUEUE_URL"] == {"Ref": "LocalEventQueue"}
    assert worker_container["Command"] == ["python", "-m", "harness.worker"]
    assert resources["Schedule"]["Properties"]["State"] == "DISABLED"
    assert resources["LocalWorkQueue"]["Type"] == "AWS::SQS::Queue"
    assert resources["LocalEventQueue"]["Type"] == "AWS::SQS::Queue"
    queue_policy = next(
        policy
        for policy in resources["TaskRole"]["Properties"]["Policies"]
        if policy["PolicyName"] == "UseLocalWorkerQueues"
    )
    assert queue_policy["PolicyDocument"]["Statement"][0]["Action"] == "sqs:SendMessage"
    assert "LocalWorkQueueUrl" in template["Outputs"]
    assert "LocalEventQueueUrl" in template["Outputs"]
    assert "DashboardUrl" in template["Outputs"]
