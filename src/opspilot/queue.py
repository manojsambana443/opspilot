"""Thin wrapper around SQS. Works with real SQS and with ElasticMQ for local runs."""

import json
import logging
from dataclasses import dataclass
from typing import Any

import boto3

from opspilot.config import Settings

log = logging.getLogger(__name__)


@dataclass
class QueueMessage:
    body: dict[str, Any]
    receipt_handle: str
    message_id: str
    receive_count: int


class IncidentQueue:
    def __init__(self, settings: Settings, client: Any | None = None):
        self.settings = settings
        self.client = client or boto3.client(
            "sqs",
            region_name=settings.aws_region,
            endpoint_url=settings.sqs_endpoint_url,
        )
        self._url: str | None = None
        self._dlq_url: str | None = None

    @property
    def url(self) -> str:
        if self._url is None:
            self._url = self.client.get_queue_url(QueueName=self.settings.sqs_queue_name)["QueueUrl"]
        return self._url

    @property
    def dlq_url(self) -> str:
        if self._dlq_url is None:
            self._dlq_url = self.client.get_queue_url(QueueName=self.settings.sqs_dlq_name)["QueueUrl"]
        return self._dlq_url

    def ensure_queues(self, max_receive_count: int = 3) -> None:
        """Create the main queue and DLQ with a redrive policy. Terraform does this in AWS,
        this is for local runs and tests."""
        dlq = self.client.create_queue(QueueName=self.settings.sqs_dlq_name)["QueueUrl"]
        dlq_arn = self.client.get_queue_attributes(QueueUrl=dlq, AttributeNames=["QueueArn"])[
            "Attributes"
        ]["QueueArn"]
        self.client.create_queue(
            QueueName=self.settings.sqs_queue_name,
            Attributes={
                "VisibilityTimeout": str(self.settings.sqs_visibility_timeout),
                "RedrivePolicy": json.dumps(
                    {"deadLetterTargetArn": dlq_arn, "maxReceiveCount": str(max_receive_count)}
                ),
            },
        )

    def publish(self, kind: str, payload: dict[str, Any]) -> str:
        resp = self.client.send_message(
            QueueUrl=self.url,
            MessageBody=json.dumps({"kind": kind, **payload}),
            MessageAttributes={"kind": {"DataType": "String", "StringValue": kind}},
        )
        return resp["MessageId"]

    def receive(self) -> list[QueueMessage]:
        resp = self.client.receive_message(
            QueueUrl=self.url,
            MaxNumberOfMessages=self.settings.sqs_batch_size,
            WaitTimeSeconds=self.settings.sqs_wait_seconds,
            AttributeNames=["ApproximateReceiveCount"],
            MessageAttributeNames=["All"],
        )
        out = []
        for m in resp.get("Messages", []):
            try:
                body = json.loads(m["Body"])
            except json.JSONDecodeError:
                log.error("dropping malformed message", extra={"ctx": {"message_id": m["MessageId"]}})
                self.delete(m["ReceiptHandle"])
                continue
            out.append(
                QueueMessage(
                    body=body,
                    receipt_handle=m["ReceiptHandle"],
                    message_id=m["MessageId"],
                    receive_count=int(m.get("Attributes", {}).get("ApproximateReceiveCount", 1)),
                )
            )
        return out

    def delete(self, receipt_handle: str) -> None:
        self.client.delete_message(QueueUrl=self.url, ReceiptHandle=receipt_handle)

    def redrive_dlq(self, limit: int = 100) -> int:
        """Move messages from the DLQ back to the main queue, after a fix has been deployed."""
        moved = 0
        while moved < limit:
            resp = self.client.receive_message(
                QueueUrl=self.dlq_url, MaxNumberOfMessages=min(10, limit - moved), WaitTimeSeconds=0
            )
            msgs = resp.get("Messages", [])
            if not msgs:
                break
            for m in msgs:
                self.client.send_message(QueueUrl=self.url, MessageBody=m["Body"])
                self.client.delete_message(QueueUrl=self.dlq_url, ReceiptHandle=m["ReceiptHandle"])
                moved += 1
        return moved

    def depth(self) -> dict[str, int]:
        def count(url: str) -> int:
            attrs = self.client.get_queue_attributes(
                QueueUrl=url, AttributeNames=["ApproximateNumberOfMessages"]
            )["Attributes"]
            return int(attrs.get("ApproximateNumberOfMessages", 0))

        return {"main": count(self.url), "dlq": count(self.dlq_url)}
