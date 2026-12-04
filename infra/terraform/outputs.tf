output "queue_url" {
  value = aws_sqs_queue.incidents.url
}

output "dlq_url" {
  value = aws_sqs_queue.dlq.url
}

output "ecr_repository_url" {
  value = aws_ecr_repository.app.repository_url
}

output "cluster_name" {
  value = var.create_eks ? module.eks[0].cluster_name : null
}

output "opspilot_irsa_role_arn" {
  value = var.create_eks ? module.opspilot_irsa[0].iam_role_arn : null
}
