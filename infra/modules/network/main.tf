# -----------------------------------------------------------------------------
# Network: one VPC, one public subnet, internet gateway, and the two security groups.
#
# Why a PUBLIC subnet and no NAT gateway: instances need outbound internet (ECR image pulls,
# SSM, OS updates). A NAT gateway costs ~$33/month on its own - more than all three
# instances together. Instead each instance gets a public IP and the security groups allow
# NO unsolicited inbound traffic except the few ports listed here. There is no SSH (port 22)
# anywhere: administration goes through AWS SSM.
# -----------------------------------------------------------------------------
resource "aws_vpc" "this" {
  # checkov:skip=CKV2_AWS_11: VPC flow logs cost CloudWatch ingestion; security groups deny all unsolicited inbound

  cidr_block           = var.vpc_cidr
  enable_dns_support   = true
  enable_dns_hostnames = true # needed for SSM and for readable private DNS names
  tags                 = { Name = "${var.name}-vpc" }
}

resource "aws_internet_gateway" "this" {
  vpc_id = aws_vpc.this.id
  tags   = { Name = "${var.name}-igw" }
}

resource "aws_subnet" "public" {
  vpc_id     = aws_vpc.this.id
  cidr_block = cidrsubnet(var.vpc_cidr, 8, 1) # 10.20.1.0/24
  # checkov:skip=CKV_AWS_130: by design - public IPs instead of a $33/month NAT gateway; SGs block inbound
  availability_zone       = var.availability_zone
  map_public_ip_on_launch = true
  tags                    = { Name = "${var.name}-public" }
}

resource "aws_route_table" "public" {
  vpc_id = aws_vpc.this.id
  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.this.id
  }
  tags = { Name = "${var.name}-public" }
}

resource "aws_route_table_association" "public" {
  subnet_id      = aws_subnet.public.id
  route_table_id = aws_route_table.public.id
}

# The default security group of a new VPC allows all traffic between its members; lock it
# down so nothing can accidentally use it.
resource "aws_default_security_group" "default" {
  vpc_id = aws_vpc.this.id
  tags   = { Name = "${var.name}-default-unused" }
}

# ---- Monitoring server ------------------------------------------------------
resource "aws_security_group" "monitoring" {
  # checkov:skip=CKV2_AWS_5: attached to the monitoring instance in modules/compute (cross-module)
  name        = "${var.name}-monitoring"
  description = "PMIMS monitoring server: Grafana from the operator IP, Loki from targets"
  vpc_id      = aws_vpc.this.id
  tags        = { Name = "${var.name}-monitoring" }
}

resource "aws_vpc_security_group_ingress_rule" "grafana_from_operator" {
  security_group_id = aws_security_group.monitoring.id
  description       = "Grafana UI, only from the operator IP"
  cidr_ipv4         = var.operator_cidr
  ip_protocol       = "tcp"
  from_port         = 3000
  to_port           = 3000
}

resource "aws_vpc_security_group_ingress_rule" "loki_from_targets" {
  security_group_id            = aws_security_group.monitoring.id
  description                  = "Promtail on the targets pushes logs to Loki"
  referenced_security_group_id = aws_security_group.targets.id
  ip_protocol                  = "tcp"
  from_port                    = 3100
  to_port                      = 3100
}

resource "aws_vpc_security_group_egress_rule" "monitoring_all" {
  security_group_id = aws_security_group.monitoring.id
  description       = "Outbound: scrape targets, ECR, SSM, Slack, S3"
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"
}

# ---- Targets ----------------------------------------------------------------
resource "aws_security_group" "targets" {
  # checkov:skip=CKV2_AWS_5: attached to the target instances in modules/compute (cross-module)
  name        = "${var.name}-targets"
  description = "PMIMS targets: metrics ports reachable only from the monitoring server"
  vpc_id      = aws_vpc.this.id
  tags        = { Name = "${var.name}-targets" }
}

resource "aws_vpc_security_group_ingress_rule" "targets_from_monitoring" {
  for_each = {
    app           = 8000 # sample-app (/metrics, traffic from loadgen)
    node_exporter = 9100
    cadvisor      = 8080
  }
  security_group_id            = aws_security_group.targets.id
  description                  = "${each.key} from the monitoring server only"
  referenced_security_group_id = aws_security_group.monitoring.id
  ip_protocol                  = "tcp"
  from_port                    = each.value
  to_port                      = each.value
}

resource "aws_vpc_security_group_egress_rule" "targets_all" {
  security_group_id = aws_security_group.targets.id
  description       = "Outbound: ECR, SSM, Loki, OS packages"
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"
}
