resource "aws_sqs_queue" "dlq" {
  name                      = "${var.name}-incidents-dlq"
  message_retention_seconds = 1209600 # 14 days, time to investigate and redrive
  sqs_managed_sse_enabled   = true
}

resource "aws_sqs_queue" "incidents" {
  name                       = "${var.name}-incidents"
  visibility_timeout_seconds = 120 # longer than the slowest agent run
  receive_wait_time_seconds  = 10  # long polling
  message_retention_seconds  = 345600
  sqs_managed_sse_enabled    = true

  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.dlq.arn
    maxReceiveCount     = var.max_receive_count
  })
}

resource "aws_sqs_queue_redrive_allow_policy" "dlq" {
  queue_url = aws_sqs_queue.dlq.id
  redrive_allow_policy = jsonencode({
    redrivePermission = "byQueue"
    sourceQueueArns   = [aws_sqs_queue.incidents.arn]
  })
}

resource "aws_cloudwatch_metric_alarm" "dlq_not_empty" {
  alarm_name          = "${var.name}-dlq-not-empty"
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  dimensions          = { QueueName = aws_sqs_queue.dlq.name }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  alarm_description   = "Incidents failed analysis 3 times and are waiting in the DLQ"
}

data "aws_iam_policy_document" "sqs_access" {
  statement {
    actions = [
      "sqs:SendMessage", "sqs:ReceiveMessage", "sqs:DeleteMessage",
      "sqs:GetQueueUrl", "sqs:GetQueueAttributes", "sqs:ChangeMessageVisibility",
    ]
    resources = [aws_sqs_queue.incidents.arn, aws_sqs_queue.dlq.arn]
  }
}

resource "aws_iam_policy" "sqs_access" {
  name   = "${var.name}-sqs-access"
  policy = data.aws_iam_policy_document.sqs_access.json
}
