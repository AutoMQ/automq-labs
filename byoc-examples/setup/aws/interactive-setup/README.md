---
last_updated: 2026-12-09
---

# Deploy AutoMQ on AWS with the setup wizard

Use the wizard to plan an AutoMQ Kafka deployment in your AWS account. AutoMQ Console is the web interface for creating and managing Kafka clusters. Tell it where Kafka will run and what workload you expect. The wizard recommends a starting configuration, checks the resources it can access, and saves the commands and permissions for this deployment. You can have it deploy after you approve the changes, or hand the files to an administrator.

## 1. Choose how to deploy

| Wizard option | Where Kafka runs | When to choose it |
| --- | --- | --- |
| **Install a new Console** | Kafka and AutoMQ Console run on EC2 or in the same existing EKS cluster. | Start here if you want a web interface for creating and managing Kafka clusters. |
| **Use an existing Console** | Kafka runs on EC2 or EKS and is managed through a compatible AutoMQ Console you already operate. | Use this when your team already has a Console for the target environment. |
| **Deploy to EKS without Console** | Kafka runs in an existing EKS cluster. The wizard deploys it with Helm and supports S3 for the write-ahead log (WAL), EBS for a single availability zone, and EFS or FSx for NetApp ONTAP for three availability zones. | Use this if your team needs extensive control over how Kafka is deployed and managed, and already operates Kubernetes workloads. Your team owns upgrades, scaling, monitoring, and access governance. |

The wizard starts with an existing AWS virtual private cloud (VPC) and subnets. Amazon EC2 provides virtual machines; Amazon EKS is AWS’s managed Kubernetes service. Helm packages and installs Kubernetes applications. For EKS, bring an existing cluster and identify where the Kafka Pods can run. The wizard helps you estimate capacity, check compatibility, and prepare deployment-specific resources. Treat the capacity recommendation as a starting point for your workload.

### What you can plan and deploy

| Deployment mode | Planning without cloud permissions | Actual deployment | Files to review |
| --- | --- | --- | --- |
| New Console | Plan Console and Kafka in the target network; provide the Console environment installation information. | Install Console, then create Kafka through Console. | Generated deployment README and Console installation files. |
| Existing Console | Plan Kafka for the environment and provide the existing Console information. | Create Kafka through the existing Console; no new Console installation. | Generated deployment README and Kafka creation files. |
| Direct EKS | Plan Kafka for an existing EKS cluster, including capacity, storage and client access. | Install Kafka with Helm and verify message traffic from EKS. | Generated deployment README and Helm settings. |

Planning does not require access to AWS or Kubernetes. You still need accurate information about the target environment. Actual deployment requires an authorized operator and connectivity to the target services. When manual verification is required, review the recorded checks before deployment.

**Choose how the wizard uses your permissions**

| What you can do from this machine | How to proceed |
| --- | --- |
| You have no AWS or Kubernetes permissions. | Choose **Plan manually and export (no cloud permissions required)**. Enter the target resources and use the wizard’s verification commands with an administrator. You can save the plan and deployment files here, then deploy from an authorized machine. |
| You can read some AWS or Kubernetes resources. | Let the wizard use your current access. If a check is denied, use the supplied command with an administrator, request the missing permission, or enter and verify the resource manually where the wizard offers that option. |
| You have the permissions to deploy. | Use automatic discovery and review the changes before allowing local execution. Read-only discovery, deployment actions, and the runtime permissions of Kafka and Console serve different purposes. Review the generated policies for the identity that will perform each action. |

Saving the files does not create or verify a Kafka cluster.

## 2. Prepare and start the wizard

- **For any deployment**, have the target AWS account ID, Region, VPC, and subnet information handy. For workload-based sizing, prepare the cluster-wide peak write and read rates in MiB/s.
- **For either Console option**, open **Environment Details → Installation Script** in AutoMQ Cloud for the target AWS environment. Copy the full Docker command and paste it when the wizard asks for it. The command contains environment credentials. [AutoMQ Cloud](https://console.automq.cloud)
- **For EKS**, identify the managed node group or Karpenter NodePool that will supply Kafka nodes. The wizard checks the selected capacity against the placement and storage choices.
- **For the source checkout**, use Python 3.9 or later. Install and sign in to AWS CLI on the machine doing live AWS checks or deployment. Live EKS checks use `kubectl` and require a route to the Kubernetes API. The EKS deployment machine also needs Helm.

From the root of your AutoMQ Labs checkout, run these commands in Bash or Zsh. Use a new output path for a new deployment.

```bash
wizard_dir="$PWD/byoc-examples/setup/aws/interactive-setup"
wizard_python="$wizard_dir/.venv/bin/python"
deployment_dir="$HOME/automq-deployments/first-aws"

python3 -m venv "$wizard_dir/.venv"
"$wizard_python" -m pip install -r "$wizard_dir/requirements.txt"
"$wizard_python" "$wizard_dir/setup.py" --output "$deployment_dir"
```

The wizard uses English by default, regardless of your system language. To use Simplified Chinese, add `--lang zh-CN` to the launch command. Choose the language before starting; there is no language switch while the wizard is running. When resuming an unfinished setup, use the original language option to keep recorded check descriptions consistent. To use a different language throughout, start a new setup in a new output folder.

In interactive forms, use the arrow keys and Enter to select, Esc to go back, and F2 to review your choices. Use F3 when the menu offers option details. In numbered prompts, follow the keys shown in the prompt. If you pause, keep the output folder and copy the resume command printed by the wizard. [Terminal controls](OPERATIONS.md#terminal-controls)

## 3. Walk through your first deployment

This example installs a Console and deploys a test Kafka cluster on EC2 in an existing VPC. Follow the same stages if you use an existing Console or choose EKS.

```mermaid
flowchart TD
    plan["Configure Kafka and review the plan"] --> operator{"Who will deploy?"}
    operator -->|"Run from this machine"| local["Confirm changes and deploy"]
    operator -->|"Deploy later or delegate"| handoff["Deploy using the generated README"]
    local --> verify["Check Kafka from the application network"]
    handoff --> verify
```

1. **Choose how to check resources and where to deploy.** Start with **Discover and check AWS resources using this machine** if you have AWS read access, or select manual planning. For this example, select **Install a new Console**, paste the installation command, and choose EC2. Verify the target account the wizard displays before using the resource list. For the other routes, choose **Use an existing Console** or **Deploy to EKS without Console** at the deployment method prompt.
2. **Configure network, capacity, and storage.** Select the VPC and subnets for this deployment. For an evaluation cluster, choose **Quick start with three nodes** when offered. If you have workload estimates, use the sizing option that asks for your traffic and review the recommended instance type and node count. Choose existing resources when your team already manages them. Use a wizard recommendation when it fits the environment and any approval requirements.
3. **Review the plan and choose who executes it.** Check the account, Region, target resources, capacity, and proposed permissions. Choose **Configure IAM, install Console and create Kafka** to deploy from this machine, then review and confirm the changes at the prompts. Choose **Keep the files and deploy later or hand off** to save the plan. Open the deployment folder’s README for the exact commands, required permissions, and results to return.
4. **Check the result.** For the EC2 example, wait for the Kafka creation and connection result, then follow the displayed instructions to open Console. Copy the Kafka client settings and test from the application network. If the wizard pauses after creating resources, keep the original directory and resume from it.

## 4. Use the deployment files

The README in the **output folder** describes this specific deployment. When you save a new plan for later deployment, the wizard shows its **Manual deployment handoff**, including the actual deployment file guide path and the resume command. Start with the guide to review, run, or hand off the generated commands.

| File or directory | What it is for |
| --- | --- |
| `README.md` | Deployment, handoff, resume, and cleanup commands for the reviewed configuration. |
| `iam/` and, for EKS, `EKS-RBAC.md` | AWS Identity and Access Management (IAM) policies, and the EKS role-based access control (RBAC) review showing what is needed within a namespace and across the cluster. |
| `aws-cli/` and `terraform/` for Console deployments, or `helm/values.json` for direct EKS | Deployment entry points or the Helm settings prepared for the Kafka release. The generated README lists the files available for your mode. |
| `manual-verification/`, when generated | Read-only commands and expected results for checking resources you entered manually. |
| `state/` and `automq-diagnostics.jsonl` | Records used to resume, verify, or uninstall this deployment, and the shareable diagnostic log at the root of the output folder. |

For either Console mode, when delegating only permission preparation, send `state/records/deployment-preparation/` to the administrator. They follow that directory’s README with the deployment identity and return `preparation-result.json` for you to import. For direct EKS deployment or other delegated steps, follow the handoff in the generated README. It identifies the available files and the order of operations for the operator. Review the recorded manual checks where present before actual deployment.

Keep the original output folder for resume and cleanup. Share only the files required for the handoff. The folder can contain credentials, keys, and resource details. [Deployment files and handoff](OPERATIONS.md#deployment-files-and-handoff)

## 5. Verify the result and connect Kafka clients

- **Through Console**, the wizard shows the Kafka address and protocol for each listener it discovers. Its connection check reads broker metadata. Look at the result to see where each listener was checked and which checks are still pending.
- **Direct to EKS**, a successful test means a client running in the selected EKS cluster sent and read back a Kafka message. The output gives you `bootstrap.servers` (the address Kafka clients connect to first), `security.protocol`, and a command to check connectivity from your application network.

Use the address and protocol shown for your clients. Run the connection check from the application network. Use the command shown in the direct EKS result or in the Console deployment details when a check is pending. Expect a list of Kafka brokers and their API versions without connection errors. Protected listeners need a client configuration with the appropriate TLS or authentication settings. For a Console-managed trial using private DNS with server TLS, the wizard can generate the test certificates locally. Configure only your test Kafka clients to trust the generated `kafka-test-ca.pem` in the output folder. For a disposable direct EKS test using Chart 5.5.16, choose EKS-only access and SASL with TLS, then let the wizard generate the certificates and credentials. Use certificates valid for your application network for production and NLB access. When direct EKS uses an internal load balancer, the application needs to reach both the load balancer and the Kafka Pod addresses returned by the cluster.

For a Console deployment with browser access, use the address or command shown by the wizard. To reopen it later, use the same terminal variables as in step 2. When the wizard opens a temporary EKS connection, keep that terminal open while you use the browser. [Console browser access](OPERATIONS.md#open-console-from-your-computer)

```bash
"$wizard_python" "$wizard_dir/setup.py" --open-console-from "$deployment_dir"
```

## 6. Resume, troubleshoot, or get help

Keep using the original deployment folder. Prefer the complete resume command printed by the wizard, especially in a new terminal. With the variables from step 2, run the following command.

```bash
"$wizard_python" "$wizard_dir/setup.py" --deploy-from "$deployment_dir"
```

| What happened | What to check before continuing |
| --- | --- |
| **You saved the deployment files without deploying.** | Keep the original folder. Continue from it when the required checks and deployment prerequisites are ready, or use the generated README to hand off the deployment. |
| **You paused during configuration.** | Resume from the same folder. The wizard restores confirmed inputs and returns to the unfinished step. |
| **AWS denied a resource check.** | Use the read-only command shown by the wizard with the same AWS CLI identity. Check the target account and ask for the specific permission, or use the manual option when available. |
| **The wizard could not check EKS.** | Use the displayed read-only checks from the deployment machine. A connection timeout points to network access. An authentication or permission error calls for checking the AWS identity and its Kubernetes access. Retry when the check returns the expected result, or run it from a machine that can reach the cluster. |
| **Direct EKS Helm installation stopped.** | Resume to check the recorded target and live Helm status. Use **View read-only EKS and Helm check commands** if the state is unclear. When Helm reports a failed release, address the cause and use the installation retry offered by the wizard. |
| **Helm installed Kafka, but its access Service is missing.** | Resume from the original folder. The wizard checks the installed release and offers the next applicable action for access and verification. |
| **Helm installed Kafka, but the message test failed.** | Use the Kubernetes command shown with the error to inspect the verification Job. Resume and select **Retry verification for installed Kafka**. The wizard checks the existing release and runs a new temporary test. |
| **Console accepted the request, but Kafka is still starting.** | Resume from the same folder to follow the saved cluster. If the creation result is unknown, check the task in Console before submitting again. |

The wizard prints a **Session result** at the end. Check this result as well as the process exit status before connecting clients.

| Session result | Meaning |
| --- | --- |
| Prepared | Deployment files are saved; deployment completion has not been verified. |
| Paused | Continue from the original output folder when ready. |
| Completed | The deployment passed its required checks. Check connectivity from your application network separately. |
| Finished | The session ended without reporting deployment completion (for example, an inspection or another non-deployment action). |
| Failed | Review the error, recovery instructions and diagnostic log. |
| Interrupted | Check the saved state before continuing. An operation already submitted may still be running. |

Failed sessions return a nonzero process status; interrupted sessions return 130. Prepared, Paused, Completed and Finished can all return zero. A zero status alone is not proof that Kafka was deployed or that clients can connect.

When an error stops the wizard, it shows the full path to `automq-diagnostics.jsonl` in the output folder. The log records the steps, checks, error categories, and durations. Resuming adds a session to the same file. If you need help, review and attach that file with the failure message and the action you were trying. Keep the rest of the deployment folder private. [AutoMQ Slack community](https://go.automq.com/slack) · [support@automq.com](mailto:support@automq.com)

## 7. Clean up using the deployment owner’s workflow

**If the wizard ran the deployment**, keep the original folder and run the uninstall preview from a machine with access to the deployment target.

```bash
"$wizard_python" "$wizard_dir/setup.py" --cleanup-from "$deployment_dir" --preview
```

Review which resources and data the preview lists for deletion. Check that shared resources you depend on are retained. When the targets match, use the same command without `--preview` and confirm as prompted. If cleanup stops, run the preview again to see what remains. Follow the generated instructions when you want to keep Console. [Uninstall and recovery](OPERATIONS.md#uninstall-a-deployment)

**If your team executed the deployment commands**, use the cleanup workflow your team owns. For resources tracked by your own Terraform configuration, review its destroy plan. For resources managed by CI/CD or scripts, use the corresponding cleanup job or script. Verify the teardown against your deployment records, including data retention and shared resources.

The Terraform entry point generated by this wizard calls the deployment wizard. Its state tracks that execution. `terraform destroy` removes that Terraform record and leaves the deployed cloud resources in place. If your team uses this entry point, add a separate cleanup step to your workflow using the reviewed uninstall command from the original deployment folder.

## Read or adapt the wizard

The wizard is open source under the Apache License 2.0. You can read the code or use an AI coding assistant to trace a deployment. Start with the entry point and the flow for your deployment mode. For example, ask it to trace how the direct EKS flow turns your choices into Helm settings and IAM policies. [Entry point](setup.py) · [AWS configuration flow](flows.py) · [Direct EKS deployment](software_deployment.py) · [License](LICENSE)

If your team needs different defaults or checks, you can adapt the source in your checkout. Run the offline tests and review the generated deployment files before using the changes against your AWS environment. [Operations guide](OPERATIONS.md)
