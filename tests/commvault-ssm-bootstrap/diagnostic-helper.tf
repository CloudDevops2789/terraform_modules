resource "aws_instance" "diagnostic_helper" {
  ami           = data.aws_ami.linux.id
  instance_type = "t3.small"
  subnet_id     = "subnet-018145877dac2f71e"

  vpc_security_group_ids = [
    aws_security_group.test.id
  ]

  associate_public_ip_address = true
  iam_instance_profile        = aws_iam_instance_profile.ssm.name

  metadata_options {
    http_tokens = "required"
  }

  root_block_device {
    volume_type           = "gp3"
    volume_size           = 12
    encrypted             = true
    delete_on_termination = true
  }

  user_data = <<-USERDATA
    #!/bin/bash
    set -u

    exec > >(tee /var/log/ire-ssm-bootstrap.log /dev/console) 2>&1

    echo "===== IRE DIAGNOSTIC BOOTSTRAP START ====="
    date -u

    echo "===== SSM AGENT PACKAGE ====="
    rpm -q amazon-ssm-agent || true

    echo "===== SSM AGENT SERVICE ====="
    systemctl is-enabled amazon-ssm-agent || true
    systemctl is-active amazon-ssm-agent || true

    echo "===== START SSM AGENT ====="
    systemctl enable --now amazon-ssm-agent || true

    echo "===== SSM SERVICE STATUS ====="
    systemctl status amazon-ssm-agent --no-pager || true

    echo "===== SSM JOURNAL ====="
    journalctl -u amazon-ssm-agent -n 30 --no-pager || true

    echo "===== IRE DIAGNOSTIC BOOTSTRAP END ====="
  USERDATA

  tags = merge(local.tags, {
    Name = "${local.prefix}-diagnostic-helper"
    Role = "OfflineRecoveryDiagnosticHelper"
  })
}

output "diagnostic_helper_instance_id" {
  value = aws_instance.diagnostic_helper.id
}
