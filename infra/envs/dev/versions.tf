terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }

  # Remote state in the bootstrap bucket, locked with DynamoDB. The bucket name contains the
  # account id, so it is passed at `terraform init` time (see Makefile: tf-init):
  #   terraform init -backend-config="bucket=pmims-tfstate-<account>-ap-south-1"
  backend "s3" {
    key            = "envs/dev/terraform.tfstate"
    region         = "ap-south-1"
    dynamodb_table = "pmims-tflock"
    encrypt        = true
  }
}

provider "aws" {
  region = var.region
  default_tags {
    tags = var.tags # Project=pmims, Owner=suman, Env=dev on EVERY resource
  }
}
