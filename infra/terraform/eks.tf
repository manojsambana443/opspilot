# Demo-friendly network: public subnets only, no NAT gateway (a NAT gateway bills every hour).
# For production put nodes in private subnets behind NAT or VPC endpoints.
module "vpc" {
  count   = var.create_eks ? 1 : 0
  source  = "terraform-aws-modules/vpc/aws"
  version = "~> 5.13"

  name                    = "${var.name}-vpc"
  cidr                    = "10.40.0.0/16"
  azs                     = ["${var.region}a", "${var.region}b"]
  public_subnets          = ["10.40.1.0/24", "10.40.2.0/24"]
  map_public_ip_on_launch = true
  enable_nat_gateway      = false

  public_subnet_tags = { "kubernetes.io/role/elb" = 1 }
}

module "eks" {
  count   = var.create_eks ? 1 : 0
  source  = "terraform-aws-modules/eks/aws"
  version = "~> 20.24"

  cluster_name                             = "${var.name}-eks"
  cluster_version                          = "1.31"
  cluster_endpoint_public_access           = true
  enable_cluster_creator_admin_permissions = true
  enable_irsa                              = true

  vpc_id     = module.vpc[0].vpc_id
  subnet_ids = module.vpc[0].public_subnets

  eks_managed_node_groups = {
    default = {
      instance_types = [var.node_instance_type]
      capacity_type  = "SPOT"
      min_size       = 1
      max_size       = 3
      desired_size   = 2
    }
  }
}

# IRSA: the agents' ServiceAccount assumes this role to talk to SQS. No static AWS keys in pods.
module "opspilot_irsa" {
  count   = var.create_eks ? 1 : 0
  source  = "terraform-aws-modules/iam/aws//modules/iam-role-for-service-accounts-eks"
  version = "~> 5.47"

  role_name = "${var.name}-agents"
  role_policy_arns = {
    sqs = aws_iam_policy.sqs_access.arn
  }
  oidc_providers = {
    main = {
      provider_arn               = module.eks[0].oidc_provider_arn
      namespace_service_accounts = ["opspilot:opspilot-agents"]
    }
  }
}
