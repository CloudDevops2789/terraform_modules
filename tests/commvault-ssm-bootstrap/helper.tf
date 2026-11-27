resource "aws_instance" "recovery_helper" {
  ami           = data.aws_ami.linux.id
  instance_type = "t3.small"
  subnet_id     = "subnet-018145877dac2f71e"

  vpc_security_group_ids = [
    aws_security_group.test.id
  ]

  associate_public_ip_address = true

  iam_instance_profile = aws_iam_instance_profile.ssm.name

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
    ignore_changes  = [associate_public_ip_address, ebs_block_device]
  }

  tags = merge(local.tags, {
    Name = "${local.prefix}-recovery-helper"
    Role = "OfflineRecoveryHelper"
  })
}

output "recovery_helper_instance_id" {
  value = aws_instance.recovery_helper.id
}
