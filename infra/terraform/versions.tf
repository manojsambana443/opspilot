terraform {
  required_version = ">= 1.6"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.70"
    }
  }
  # Remote state for real use:
  # backend "s3" {
  #   bucket         = "<your-tf-state-bucket>"
  #   key            = "opspilot/terraform.tfstate"
  #   region         = "ap-south-1"
  #   dynamodb_table = "terraform-locks"
  # }
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { project = "opspilot", managed_by = "terraform" }
  }
}
