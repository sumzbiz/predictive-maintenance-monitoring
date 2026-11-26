# -----------------------------------------------------------------------------
# Compute: one EC2 host with its own IAM role (used for the targets AND the monitoring server).
#
# * Amazon Linux 2023 (SSM agent pre-installed) - looked up from AWS's public SSM parameter so
#   the newest patched image is used without hard-coding an AMI id.
# * IAM: AmazonSSMManagedInstanceCore (SSM Run Command / Session Manager - no SSH needed) +
#   ECR read-only (pull images with no stored password) + whatever extra policy JSON the
#   caller passes (e.g. the monitoring server's S3/SSM rights).
# * IMDSv2 only, encrypted gp3 root volume, no key pair (nobody can SSH in).
# * user_data installs Docker and prepares the host (see user_data.sh.tpl).
# -----------------------------------------------------------------------------
data "aws_ssm_parameter" "al2023" {
  name = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64"
}

data "aws_iam_policy_document" "assume_ec2" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "this" {
  name               = "${var.name}-role"
  assume_role_policy = data.aws_iam_policy_document.assume_ec2.json
}

resource "aws_iam_role_policy_attachment" "managed" {
  for_each = toset([
    "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore",
    "arn:aws:iam::aws:policy/AmazonEC2ContainerRegistryReadOnly",
  ])
  role       = aws_iam_role.this.name
  policy_arn = each.value
}

resource "aws_iam_role_policy" "extra" {
  count  = var.attach_extra_policy ? 1 : 0 # a plain bool: known at plan time
  name   = "${var.name}-extra"
  role   = aws_iam_role.this.id
  policy = var.extra_policy_json
}

resource "aws_iam_instance_profile" "this" {
  name = "${var.name}-profile"
  role = aws_iam_role.this.name
}

resource "aws_instance" "this" {
  # checkov:skip=CKV_AWS_126: detailed CloudWatch monitoring costs extra; Prometheus monitors the hosts
  ami                    = nonsensitive(data.aws_ssm_parameter.al2023.value)
  instance_type          = var.instance_type
  subnet_id              = var.subnet_id
  vpc_security_group_ids = [var.security_group_id]
  iam_instance_profile   = aws_iam_instance_profile.this.name
  monitoring             = false # detailed CloudWatch monitoring costs extra; Prometheus does this
  ebs_optimized          = true

  user_data = templatefile("${path.module}/user_data.sh.tpl", {
    host_name    = var.host_name
    role         = var.role
    swap_mb      = var.swap_mb
    data_disk_mb = var.data_disk_mb
    region       = var.region
  })
  user_data_replace_on_change = true

  metadata_options {
    http_tokens                 = "required" # IMDSv2 only
    http_endpoint               = "enabled"
    http_put_response_hop_limit = var.imds_hop_limit # 2 lets containers reach IMDS (role creds)
  }

  root_block_device {
    volume_type           = "gp3"
    volume_size           = var.root_volume_gb
    encrypted             = true
    delete_on_termination = true
  }

  tags = {
    Name      = var.name
    Role      = var.role
    PmimsHost = var.host_name # becomes the `host` label in Prometheus (EC2 service discovery)
  }

  lifecycle {
    ignore_changes = [ami] # a newer AMI must not replace running hosts on every plan
  }
}
