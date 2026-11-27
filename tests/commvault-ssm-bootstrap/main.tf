terraform {
  required_version = ">= 1.14.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.57"
    }
  }
}

provider "aws" {
  region = "us-east-1"

  assume_role {
    role_arn = "arn:aws:iam::781436988948:role/fhs-main-test-ire-redhataap-role"
  }
}

locals {
  prefix = "ire-commvault-ssm-test"

  tags = {
    Project       = "IRE"
    Purpose       = "CommvaultSSMBootstrapTest"
    Environment   = "homelab"
    RecoveryBatch = "ssm-bootstrap-test-001"
  }
}

data "aws_caller_identity" "current" {}

data "aws_ami" "linux" {
  most_recent = true
  owners      = ["amazon"]

  filter {
    name   = "name"
    values = ["al2023-ami-202*-kernel-*-x86_64"]
  }

  filter {
    name   = "architecture"
    values = ["x86_64"]
  }

  filter {
    name   = "virtualization-type"
    values = ["hvm"]
  }
}

resource "aws_iam_role" "ssm" {
  name = "${local.prefix}-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Principal = {
        Service = "ec2.amazonaws.com"
      }
      Action = "sts:AssumeRole"
    }]
  })

  tags = local.tags
}

resource "aws_iam_role_policy_attachment" "ssm" {
  role = aws_iam_role.ssm.name

  policy_arn = (
    "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
  )
}

resource "aws_iam_instance_profile" "ssm" {
  name = "${local.prefix}-profile"
  role = aws_iam_role.ssm.name

  tags = local.tags
}

resource "aws_security_group" "test" {
  name_prefix = "${local.prefix}-"
  description = "Disposable SSM bootstrap test - no inbound access"
  vpc_id      = "vpc-04752ba8e7e5085ca"

  ingress = []

  egress = [{
    description      = "HTTPS for AWS Systems Manager"
    from_port        = 443
    to_port          = 443
    protocol         = "tcp"
    cidr_blocks      = ["0.0.0.0/0"]
    ipv6_cidr_blocks = []
    prefix_list_ids  = []
    security_groups  = []
    self             = false
  }]

  tags = local.tags
}

resource "aws_instance" "linux" {
  ami           = data.aws_ami.linux.id
  instance_type = "t3.small"
  subnet_id     = "subnet-018145877dac2f71e"

  vpc_security_group_ids = [
    aws_security_group.test.id
  ]

  associate_public_ip_address = true

  # Intentionally no IAM instance profile.
  # Our Ansible bootstrap will associate it later.

  metadata_options {
    http_tokens = "required"
  }

  root_block_device {
    volume_type           = "gp3"
    volume_size           = 12
    encrypted             = true
    delete_on_termination = true
  }

  lifecycle {
    prevent_destroy = true
    ignore_changes  = [iam_instance_profile, associate_public_ip_address]
  }

  tags = merge(local.tags, {
    Name = "${local.prefix}-linux"
  })
}

output "account_id" {
  value = data.aws_caller_identity.current.account_id
}

output "linux_instance_id" {
  value = aws_instance.linux.id
}

output "ssm_instance_profile_name" {
  value = aws_iam_instance_profile.ssm.name
}
