variable "region" {
  type    = string
  default = "ap-south-1"
}

variable "name" {
  type    = string
  default = "opspilot"
}

variable "create_eks" {
  description = "EKS costs money every hour. Set false to create only SQS, ECR and IAM."
  type        = bool
  default     = true
}

variable "node_instance_type" {
  type    = string
  default = "t3.medium"
}

variable "max_receive_count" {
  description = "Deliveries before a message is moved to the DLQ"
  type        = number
  default     = 3
}
