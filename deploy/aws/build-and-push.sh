#!/usr/bin/env bash

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
REGION="${AWS_REGION:-ap-northeast-2}"
STACK_NAME="${STACK_NAME:-overnight-jira-infra}"
PLATFORM="${DOCKER_PLATFORM:-linux/amd64}"

for command_name in aws docker; do
  command -v "$command_name" >/dev/null 2>&1 || {
    echo "오류: '$command_name' 명령을 찾을 수 없습니다." >&2
    exit 1
  }
done

repository_uri="$(aws cloudformation describe-stacks \
  --region "$REGION" \
  --stack-name "$STACK_NAME" \
  --query 'Stacks[0].Outputs[?OutputKey==`RepositoryUri`].OutputValue' \
  --output text)"

if [ -z "$repository_uri" ] || [ "$repository_uri" = "None" ]; then
  echo "오류: CloudFormation 스택에서 RepositoryUri를 찾지 못했습니다." >&2
  exit 1
fi

registry="${repository_uri%/*}"
aws ecr get-login-password --region "$REGION" \
  | docker login --username AWS --password-stdin "$registry"

if docker buildx version >/dev/null 2>&1; then
  docker buildx build \
    --platform "$PLATFORM" \
    --tag "$repository_uri:latest" \
    --push \
    "$ROOT"
else
  docker build \
    --platform "$PLATFORM" \
    --tag "$repository_uri:latest" \
    "$ROOT"
  docker push "$repository_uri:latest"
fi

echo "푸시 완료: $repository_uri:latest"
