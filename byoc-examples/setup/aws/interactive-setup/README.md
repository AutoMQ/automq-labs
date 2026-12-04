---
last_updated: 2026-12-04
---

# AWS setup quick start

Deploy AutoMQ Console and a Kafka cluster on EC2 or an existing EKS cluster.

**Before you start**

- Copy the full Docker command from **AutoMQ Cloud → Environment Details → Installation Script**. If you need a new environment, create one for AWS in your target Region.
- Have an existing VPC and subnets. For EKS, also prepare an existing cluster with eligible Kafka capacity, and install `kubectl` and Helm.
- Install Python 3.9 or later. For local discovery and deployment, configure the AWS CLI for the target account.

**Run the wizard** from the root of your AutoMQ Labs checkout. Use a fresh output path for a new deployment.

```bash
cd byoc-examples/setup/aws/interactive-setup
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -r requirements.txt
deployment_dir="$HOME/automq-deployments/first-aws"
python3 setup.py --output "$deployment_dir"
```

Paste the Docker command when prompted. Review the plan and deploy in the wizard, or open the generated README in your output folder for AWS CLI and Terraform instructions. When deployment finishes, use the Console login URL and Kafka bootstrap addresses shown in the terminal.

| Task | Command |
| --- | --- |
| Resume a saved deployment | `python3 setup.py --deploy-from "$deployment_dir"` |
| Reopen Console | `python3 setup.py --open-console-from "$deployment_dir"` |
| Preview uninstall | `python3 setup.py --cleanup-from "$deployment_dir" --preview` |

Keep the output folder private. It can contain credentials and keys.

[Operations guide](OPERATIONS.md) · [Apache License 2.0](LICENSE)
