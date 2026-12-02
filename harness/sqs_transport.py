"""Async helpers for the dashboard/local-worker SQS bridge."""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any


WORK_QUEUE_ENV = "LOCAL_WORK_QUEUE_URL"
EVENT_QUEUE_ENV = "LOCAL_EVENT_QUEUE_URL"


def work_queue_url() -> str:
    return os.environ.get(WORK_QUEUE_ENV, "").strip()


def event_queue_url() -> str:
    return os.environ.get(EVENT_QUEUE_ENV, "").strip()


def _client():
    import boto3

    region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
    return boto3.client("sqs", region_name=region)


def require_queue_urls() -> tuple[str, str]:
    work_url = work_queue_url()
    event_url = event_queue_url()
    missing = [
        name
        for name, value in ((WORK_QUEUE_ENV, work_url), (EVENT_QUEUE_ENV, event_url))
        if not value
    ]
    if missing:
        raise RuntimeError(f"필수 SQS 환경변수 누락: {', '.join(missing)}")
    return work_url, event_url


async def send_json(queue_url: str, payload: dict[str, Any]) -> None:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    client = _client()
    await asyncio.to_thread(client.send_message, QueueUrl=queue_url, MessageBody=body)


async def receive_json(
    queue_url: str,
    *,
    max_messages: int = 1,
    wait_seconds: int = 20,
    visibility_timeout: int = 900,
) -> list[dict[str, Any]]:
    client = _client()
    response = await asyncio.to_thread(
        client.receive_message,
        QueueUrl=queue_url,
        MaxNumberOfMessages=max_messages,
        WaitTimeSeconds=wait_seconds,
        VisibilityTimeout=visibility_timeout,
        AttributeNames=["ApproximateReceiveCount"],
    )
    messages = []
    for raw in response.get("Messages", []):
        try:
            payload = json.loads(raw["Body"])
        except (KeyError, json.JSONDecodeError):
            payload = None
        messages.append({
            "message_id": raw.get("MessageId"),
            "receipt_handle": raw["ReceiptHandle"],
            "receive_count": int(raw.get("Attributes", {}).get("ApproximateReceiveCount", "1")),
            "payload": payload,
        })
    return messages


async def delete_message(queue_url: str, receipt_handle: str) -> None:
    client = _client()
    await asyncio.to_thread(
        client.delete_message,
        QueueUrl=queue_url,
        ReceiptHandle=receipt_handle,
    )


async def change_visibility(
    queue_url: str,
    receipt_handle: str,
    visibility_timeout: int = 900,
) -> None:
    client = _client()
    await asyncio.to_thread(
        client.change_message_visibility,
        QueueUrl=queue_url,
        ReceiptHandle=receipt_handle,
        VisibilityTimeout=visibility_timeout,
    )
