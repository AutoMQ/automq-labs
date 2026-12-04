---
last_updated: 2026-12-04
---

# AutoMQ on AWS

This section provides resources for deploying AutoMQ on Amazon Web Services.

## Setup Options

### [Interactive setup guide](interactive-setup/)

Deploy AutoMQ BYOC on EC2 or on an existing EKS cluster. The wizard discovers or
accepts your AWS resources, generates IAM policies for review, and prepares AWS
CLI and Terraform deployment files. It can also preview and uninstall a
deployment from its saved output folder.

### [Kubernetes (EKS)](eks/README.md)

A comprehensive guide and Terraform scripts to set up a production-ready
AutoMQ cluster on Amazon Elastic Kubernetes Service (EKS).

* **Status:** Available

### [Amazon EC2](ec2/README.md)

Provision a self-contained AWS quick-start environment, run the AutoMQ BYOC
Console container on Amazon EC2, and create an AutoMQ data plane across three
Availability Zones.

* **Status:** Available
