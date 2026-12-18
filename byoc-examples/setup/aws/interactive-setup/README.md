---
last_updated: 2026-12-18
---

# Deploy AutoMQ on AWS

Use this wizard to configure an Apache Kafka-compatible AutoMQ cluster in your AWS account. **You can generate a Terraform deployment without AWS credentials.** Choose manual entry, supply the resource details and ask an authorized operator to check the references before deployment.

Choose how to supply resource details independently of who will deploy. Discovery lists existing resources. Manual entry works without AWS access.

When comparing resources, check the counts and reasons above the list. A resource with incomplete information may need a separate check. If a previous selection disappears on refresh, choose again. For Kafka and WAL, several security groups can cover the required ports and sources together. For an EC2 Console, one group must cover both management ports. Review any additional access before reusing a group.

Choose **Create dedicated resources automatically** or **Use existing resources** once. The choice covers the Kafka private zone and data bucket. VM deployments can also create the Kafka role and instance profile. With a new EC2 Console, it also covers both workloads’ security groups, any WAL group, the Console role and profile, and the SSH key. Reusing the Console key or group requires private access. With an existing Console and VM Kafka, Terraform can also create dedicated Kafka and WAL security groups. EKS deployments use an existing cluster. Automatic setup creates separate workload roles and service accounts. For direct Helm it also creates two retained buckets and an encrypted gp3 StorageClass.

Before saving, choose **Customize resources** to change one reference or the Kafka domain. A new domain requires a matching certificate for TLS. Existing resources stay under their original ownership. Creating a cluster or installing a new Console still incurs charges even if you reuse its supporting resources.

**Optional Kafka settings.** In **Customize resources**, you can enable Schema Registry or add custom Kafka tags before saving a Console deployment. For a new EC2 Console with VM Kafka, you can also configure Prometheus Remote Write or select an existing AMP workspace. By default, Schema Registry and metrics export are disabled, and the wizard adds no custom tags. Review TCP 8081 for Schema Registry on EC2 and the Kafka role for AMP. Protect metrics credentials in the private handoff, plans and state. To clear tags, enter `[]`. Your choices apply to this export. Changes to a running cluster require a separate review.

**Configuration never creates, changes or deletes cloud resources.** Discovery uses read-only queries. Selecting, revisiting or resuming a step and exporting files require no Terraform commands. Choose local deployment to review the scope. Only the final confirmation authorizes cloud changes.

**Choose the placement resource first.** Derive dependent settings when the choice determines them. Explain known blockers and how to resolve them before asking for dependent settings.

With EC2 discovery, the VPC list counts available subnets with a free IPv4 address and the zones they cover. Refresh to update the counts. Incomplete coverage stays unverified. The wizard checks capacity and routes after you select subnets. For an existing Console, confirm the VPC it manages.

With EKS discovery, select an existing cluster in the target Region. The wizard checks its VPC and DNS settings. An existing Console must manage that VPC. Direct Helm and supported same-cluster Console releases accept `CONFIG_MAP`. Earlier releases and deployments without a verified local Console identity need EKS access entries. With manual entry, supply the VPC and check it against the cluster’s networking settings. Use **d** in the cluster list to inspect exclusions. Subnet suggestions use schedulable Ready nodes of the same instance type in a managed node group, zone coverage, NAT routes and available IPs. For Karpenter, check the NodeClass subnets and NodePool zones. Control plane subnets alone do not establish workload placement.

**Cloud dependency policy.** Reuse approved resources and services first. Before introducing any new dependency, including free services, temporary resources and required service activation, explain why it is needed, its costs and permissions, and the alternatives. Obtain explicit user approval at design time. Approving a deployment plan does not grant that approval. Never add dependencies by default, expand access, open ports or weaken security checks to simplify setup.

For a new EC2 Console and VM cluster using private DNS and a dedicated data bucket, you can plan separate Kafka and WAL file system security groups. Each new group has its own Terraform state. After approval, the wizard checks its ID, VPC and rules before passing the ID to Kafka. Terraform scopes the dedicated Console role to the verified Kafka group ID. For an external role, ask its owner to approve this access. Uninstall removes owned groups after Kafka and Console. Existing groups stay with their owners.

A recommendation sets the initial selection only. Press Enter to choose it, or select a different option. The wizard keeps valid previous choices. Select existing resources yourself. For multi-zone WAL storage, compare the options and choose the one that fits your workload.

**Route 53 access for a new EC2 Console.** Prefer an already allowed subnet that meets the selected access and S3 routing requirements. With **Create dedicated resources automatically**, the wizard includes a single pending rule when discovery verifies a dedicated endpoint group, the Console will have a new security group, and TCP 443 to the Route 53 API is the only blocker. **Use existing resources** never plans this change automatically. Saving or exporting grants no permission. Review the existing group ID, new source group and permissions before authorizing deployment. Checking exclusive use also requires `ec2:DescribeNetworkInterfaces`. Use it only after the owner confirms the endpoint group is dedicated and accepts a separate rule. With inline ingress or another exclusive manager, ask that owner to update their configuration instead. Manual export performs no discovery.

The Console root references the existing endpoint group and manages just `aws_vpc_security_group_ingress_rule.console_https` from the new Console group. Review the target, source, permissions and interface attachments before apply. This does not prove connectivity. After Kafka removal, review the Console destroy plan against the saved rule ID and source. Keep the endpoint, its group and all pre-existing rules.

For a new EC2 Console, the wizard recommends a dedicated SSH key pair. During deployment, the operator generates the key locally with OpenSSH. For independent deployment, follow the OpenSSH commands in the exported Terraform guide before planning Console. Back up `~/.automq-console-keys/<key-name>/` securely. Terraform imports only the public key. Uninstall keeps the local private key and any existing EC2 key pair. Public trials require a dedicated key and security group.

After review, you can keep the files for your infrastructure team or let the wizard run Terraform locally. Both use the same stage directories. Choose one owner before the first apply. Client verification is optional and has its own cleanup and report.

[How AutoMQ works](https://docs.automq.com/automq/overview) · [Operations guide](OPERATIONS.md)

## 1. Choose the deployment

AutoMQ Console is the web application for managing Kafka. EC2 runs virtual machines. EKS runs Kubernetes workloads. Bring an existing AWS network and, for EKS, an existing cluster with capacity.

| Your starting point | What the Terraform stages own | What you prepare first |
| --- | --- | --- |
| New Console on EC2 | Console instance, EBS data volume and attachment, then VM Kafka. Terraform owns a dedicated key pair if selected and a dedicated security group if selected. | Approved network, image access and a verified channel for the private settings |
| Existing EC2 Console | VM Kafka | Compatible Console, service account, private DNS and reviewed client access |
| New Console on EKS | Console Helm release, then Kafka through Console | Trusted namespace, CSI driver, approved Console access and EKS port forwarding for trials or a reachable HTTPS route |
| Existing EKS Console | Kafka through Console | Compatible Console with existing cluster access and prepared Kafka placement on EKS |
| Direct EKS | Kafka Helm release without Console | Cluster-internal access, CSI drivers and any externally supplied Secrets or volume claims |

### EKS identities and Console access

Automatic setup uses Pod Identity when the available worker and agent evidence supports it, then checks IRSA against the IAM OIDC provider and STS audience. Missing evidence requires an administrator check. Creating a missing shared provider requires separate consent. It remains on uninstall. Keep existing bindings under their original owner. Use separate namespaces and restrict who can launch Pods in the Console namespace.

**New Console and Kafka on one EKS cluster.** Home images `8.4.17-aws`, `8.4.18-aws` and `8.4.19-aws` support the Console ServiceAccount. The Console compares the EKS OIDC issuer with its local cluster. A valid existing IAM admin entry takes precedence. Terraform does not create or remove such entries here. Pod Identity or IRSA still supplies separate AWS roles.

With dedicated resources, inspect `terraform/accounts/chart/templates/console-rbac.yaml` before applying. Use dedicated namespaces. The Console service account can manage Secrets and workloads in both namespaces. It also needs cluster permissions for namespace creation and listing, broker RBAC, nodes and storage. File system WAL adds namespace and CSI driver reads and PV listing. Helm prepares the Kafka account first. Remove Kafka and Console before removing these bindings. With reused accounts, the owner must provide equivalent permissions and enable service account token mounting.

**Upgrading an unsubmitted draft.** At the legacy cluster access prompt, return to **Console installation command** and select **Replace installation command**. Copy the complete command from AutoMQ Cloud → Environment Details → Installation Script. The Home image, not the bundled chart version, selects the release. Recheck dependent settings. If Home still offers an old image, request a supported release before continuing. Never edit the tag or reuse this procedure on an installed deployment.

**Older releases including Console 8.4.13 require AmazonEKSClusterAdminPolicy.** This grants access to every namespace and Secret in the selected cluster. By default the EKS administrator must grant access to the new Console role after `workload-iam` and before Console installation. Explicitly selecting Terraform management adds `console-access` for that new role only. The wizard checks the binding before Kafka. Existing Console permissions never change. Direct Helm does not need the grant.

**中文说明** · Console 8.4.13 要求集群管理权限，可读写所有命名空间和 Secret。默认由 EKS 管理员处理。只有明确选择 Terraform 授权，新包才包含 `console-access`。请限制可在 Console 命名空间启动 Pod 的人员。卸载时保留命名空间、共享 OIDC 提供商和数据。

If the operator approved this dedicated entry, run the following from the export directory after `accounts` and before `console`. Verify the principal, cluster and scope in the saved plan. Never import an existing entry.

```sh
terraform -chdir=terraform/console-access init
terraform -chdir=terraform/console-access validate
terraform -chdir=terraform/console-access plan -out=review.tfplan
terraform -chdir=terraform/console-access show review.tfplan
terraform -chdir=terraform/console-access apply review.tfplan
```

After Kafka and Console removal, verify the entry still has only the original grant and no added groups. Stop on drift. Remove the dedicated association and entry before `accounts` and `workload-iam`. For externally managed access, ask its owner to revoke it before removing the role.

```sh
terraform -chdir=terraform/console-access plan -destroy -out=remove.tfplan
terraform -chdir=terraform/console-access show remove.tfplan
terraform -chdir=terraform/console-access apply remove.tfplan
```

Helm creates missing namespaces and keeps them on uninstall. Protect the Console settings, Helm release history, plan and state like passwords. Direct Helm can generate test server credentials for supported internal SASL_SSL configurations. Supply existing Secrets for production or client certificate authentication.

**First Console sign-in.** For a new Console, the wizard generates a unique initial password for `admin` and keeps it when you resume. On EC2, look up `CONSOLE_INITIAL_PASSWORD` in `state/console/runtime.env`. On EKS, use `stringData.password` in `state/console/console-secret.json`. Change it at first sign-in. These private files also contain other credentials. Keep them out of shared archives and source control. The initial password does not replace a password you have already changed.

**Console management access.** A private group accepts TCP 22 and 8080 only from your reviewed management CIDR. For **Direct public IP access (testing only)**, a dedicated group allows TCP 22 and 8080 from one approved public IPv4 /32. HTTP exposes login credentials and session cookies in transit. Use disposable credentials. The result shows `http://<public_ip>:8080/auth/login`. Run `python3 setup.py --open-console-from OUTPUT` to verify the current instance and open the page without a persistent terminal. If AWS cannot confirm ownership, IP or rules, stop and check the original deployment. Never use a stale address.

SSH still protects initialization and management. The wizard opens and closes the pinned API connection for deployment, readiness checks and removal. Standalone Terraform operators follow the API forwarding instructions in the exported guide. Never send Kafka TLS keys to the public HTTP endpoint. Previously saved SSH-only installations keep TCP 22 and browser forwarding. Terraform creates only the final group. Reused groups are never edited.

**EFS WAL with Console.** When each Kafka zone has one selected subnet with enough spare IPv4 addresses for the shared workloads and mount target, the wizard uses those subnets. Change them in **Customize resources**. On EKS the dedicated mount-target group accepts TCP 2049 from one reviewed node security group, including all other interfaces sharing it. Verify the resolved EC2NodeClass or eligible managed nodes. If discovery is incomplete, refresh or supply an administrator-reviewed source ID. Do not use the whole VPC as a fallback. Apply `fs-sg` first and pass its actual `group_id` to Kafka. Remove it after releasing the mount targets. The source group is never managed by this root.

**EC2 runtime identities.** For Kafka and a new EC2 Console, the resource strategy covers both roles and instance profiles. In **Customize resources**, you can switch either identity to a dedicated pair, a pair prepared separately by an administrator, or an existing pair. Review `iam/create-runtime-roles.json` for the operator and the runtime policies separately. The wizard checks the `runtime-iam` plan against the verified group ID and checks profile membership before launching instances. For an existing Console, its owner must verify permission to pass the Kafka role to EC2. Uninstall removes only dedicated identities after their consumers, before removing the Kafka groups. Keep the original state. Never import a matching name.

**Kafka data on S3.** With a new or existing Console, you can ask Terraform to create a dedicated bucket or select an existing one. A new bucket has its own state, blocks public access and uses S3 encryption. Uninstall keeps the bucket and its data. Storage charges may continue. Direct EKS requires two prepared buckets.

For Console paths, get the installation command for the target AWS environment under **Environment Details → Installation Script** in [AutoMQ Cloud](https://console.automq.cloud). Paste it only into the wizard prompt. Treat it as confidential. Check the subscription before creating Kafka. Existing networks, buckets, roles and clusters stay with their owners.

## 2. Start from this directory

Use Python 3.9 or later with the pinned dependencies. A new deployment needs a new private output directory.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python setup.py --output ./my-deployment
```

The default language is English. Add `--lang zh-CN` at launch for Simplified Chinese. Keep the same language when resuming. To change languages, start in a new folder. Use F2 for the summary and F3 for option details when offered. [Terminal controls](OPERATIONS.md#terminal-controls)

## 3. Walk through your first deployment

1. **Find or enter resources.** Choosing discovery authorizes read-only checks of the AWS CLI identity and resource lists for your platform and Region. Successful checks go straight to VPC selection. Press **i** at the first choice to review and save the read-only IAM policy before AWS queries. Manual entry makes no AWS calls. Neither option grants deployment permissions.
   If a read is denied, press **i** for the policy, fix access and retry, or supply the affected values manually where offered. For an expired login, a different account or an unreachable endpoint, correct the reported problem before retrying. You can also switch to manual entry.
   On EKS, review generated Kafka scheduling YAML in the next step’s summary (**F2** or `:summary`). For direct EKS, the IAM role step’s summary also shows the workload trust and permissions policies.
2. **Choose placement and capacity.** Enter your Region, network, subnets and workload. If you have no measurements, review the quick estimate. In one availability zone the wizard recommends EBS WAL where supported. For multiple zones choose a write-ahead log based on your latency and storage needs.
3. **Review listeners and prerequisites.** Confirm which clients need access and which identities and storage the operator will supply. For Console deployments choose private DNS and compatible existing access rules. A hosted zone does not prove access to the Route 53 API.
4. **Save the configuration.** Open `my-deployment/terraform/README.md`. Check the resource references, permissions, input files and outputs. A saved configuration creates no cluster.
5. **Decide who applies the plan.** Review the account, Region, remaining resources, access and costs. For supported EC2 deployments, one confirmation covers provider setup and these changes for this run. You can also stop and keep the export.

### Console and Kafka storage

For a new Console, EBS is the default. EKS requires the EBS CSI controller and permissions for a dedicated encrypted gp3 StorageClass and a claim. The disk binds after scheduling. On EC2 the data disk is separate from the system disk. Uninstall keeps the data disk or retained PV. Storage charges continue.

Select EFS for a single Console that needs shared storage. The resource strategy determines whether Terraform creates a Regional encrypted file system and access point or references an existing pair. EKS reuses the Console zone. Add restart zones under **Customize resources → Console data storage**. Verify EFS CSI, VPC DNS, one mount target in each zone and TCP 2049 from the approved node group. Keep only one Console writer. On EC2 the service requires a verified TLS mount at `/data`.

Direct Helm can bind an EFS WAL claim or reuse a verified ONTAP claim. Console-managed Kafka retains its own WAL lifecycle. Never use the Console access point for Kafka. Apply the exported Terraform roots in the documented order with their original local states. Uninstall removes dedicated mount targets and groups after consumers. Keep `terraform/storage` and its state. Existing storage stays with its owner.

**存储与卸载**　新建 Console 默认使用 EBS。选 EFS 时沿用资源策略和已选可用区。需要跨区恢复时，在保存前进入「自定义资源配置 → Console 数据存储」调整。Console 始终单副本。请核对 CSI 驱动、VPC DNS、挂载目标和 TCP 2049 来源。直连 Helm 的 WAL 使用独立卷，不能共用 Console 访问点。卸载移除专用挂载目标和安全组，保留数据盘或 EFS 及访问点，仍会计费。请保留 `terraform/storage` 及状态文件。

## 4. Use the deployment files

**New EC2 Console with VM Kafka.** Start at the exported `README.md`. Transfer the listed files before initialization over an encrypted channel. The operator runs Terraform from the package root. The separate `console-init` root uses the verified EC2 host key and the operator’s SSH agent to deliver the initialization file. Keep one copy of each state. No Python helper or verification client is required for deployment. See `OPTIONAL.md` for local handoff tools.

Keep the directory structure intact. `terraform/delivery.json` describes the stages and expected outputs. `terraform/permissions.json` lists permission categories. `iam/` holds workload policies for review. `terraform/verification/` contains an independent client and instructions. Protect the entire output, especially `state/`, credentials, Terraform plans and state. Transfer private material separately through your approved secret channel.

When the wizard owns execution, run the following from this directory. The wizard initializes missing pinned providers after approval. For a public EC2 trial, the wizard checks the host key against the recorded EC2 instance. Terraform delivers the original settings over SSH during console-init. You need no settings upload, ARN or input file for Console. With private access, arrange an approved channel with your administrator before deploying. See [EC2 initialization](OPERATIONS.md#ec2-initialization). Preview saves the next available stage plan once local inputs are ready. Review it before continuing.

```bash
.venv/bin/python setup.py --deploy-from ./my-deployment --preview
.venv/bin/python setup.py --deploy-from ./my-deployment
```

**Resume a failed deployment from its original directory.** Use the same profile, Region and reviewed files. The wizard skips recorded stages after verification. A failed plan can be prepared again. If Kafka is installed, the wizard checks readiness without submitting another create. After an interrupted apply, it checks the saved plan, provider lock, target and local state against a fresh Terraform plan. No state or ambiguous ownership means stop and investigate.

For a failed EKS Console release, first restore scheduling capacity and wait for the Pod, StatefulSet and PVC. The wizard previews an in-place repair against a private copy. Only after approval can Terraform clear the failed marker and update the same release from `failed` to `deployed`. The wizard preserves the original record and state backup, repeats the plan checks, and verifies the release before continuing. Never run a manual untaint, edit state or replay an old plan to resume a wizard deployment.

**从原目录恢复部署。** 使用上面的 `--deploy-from` 命令和原 AWS 身份。已核实的阶段不会重建。Kafka 已创建时只复查就绪。若 EKS Console 曾因容量不足超时，请先让原 Pod 和 StatefulSet 就绪，确认 PVC 已绑定。向导先用私有副本预审，再请你确认原地修复和剩余部署范围。确认后才备份状态、解除失败标记并复核计划。遇到归属不明、漂移、替换或删除会停止。保留原目录，不要手工修改状态或回执。

For a wizard-created EC2 Console with a dedicated public SSH rule, run `.venv/bin/python setup.py --check-console-ssh ./my-deployment` to check the original instance, host key and login. This check does not change the rule or retry Kafka creation. Your browser and SSH may use different outbound addresses.

If the Kafka create result is uncertain, keep the entire folder. An empty state alone does not establish that the request failed. An operator must match the original request to a rejection before creation and check for existing work. A new plan still requires deployment approval.

If your team runs Terraform independently, follow the stage commands in the generated guide. Do not run the wizard against independently applied state. [Inputs and ownership](OPERATIONS.md#deployment-files-and-handoff)

## 5. Check Kafka from your client network

Service readiness and client access are separate results. With your approval, the wizard can send and read back 100 records on **each** enabled listener. The report names each listener and records cleanup separately. The check covers only the selected client network.

After Terraform records Kafka, the wizard waits in the foreground for up to 10 minutes. It checks the recorded Console instance and every selected listener. For direct EKS, it checks the deployed release and ready service endpoints. On timeout or interruption, recheck the same installation without applying a plan or sending messages.

```bash
.venv/bin/python setup.py --check-ready-from ./my-deployment
```

After Kafka is ready, the interactive wizard offers **Verify now (recommended)** or **Verify later**. Review test access and temporary resources before authorizing any messages. Choosing later prints a command to run the check without redeploying. With `--deploy-from OUTPUT --with-verification`, you can request a check in advance. If Kafka is already installed, it opens independent verification. Standalone Terraform and readiness checks never run message tests.

For Console-managed Kafka on EKS with a dedicated Terraform private zone and a recorded workload identity, [run locally through the EKS API](OPERATIONS.md#local-client-through-the-eks-api). This tests the broker Pods, not the external listener path. No verification image or Secret is needed. Direct Helm and other unsupported routes need an approved client.

For a new EC2 Console using verified public SSH and VM Kafka with TLS-only listeners, the wizard can run the client on your computer. It forwards each Kafka connection through Console. Use OpenSSH and an existing Kafka test identity, or explicitly authorize [temporary test access](OPERATIONS.md#local-client-through-console-ssh) for this run. For mTLS, temporary access requires the original wizard-generated test certificate. This path needs no SSM document, test EC2 instance or `runner.json`.

Run an independent check from the original directory after deployment, including deployments that previously skipped verification. This does not apply the deployment again.

```bash
.venv/bin/python setup.py --verify-from ./my-deployment
```

See [client setup, status, retry and cleanup](OPERATIONS.md#client-verification). A passing SASL check does not establish that mutual TLS works.

## 6. Resume or troubleshoot

Resume unfinished configuration or deployment with `--deploy-from` and the original folder. If a plan or state changed or an operation has an unknown outcome, inspect the owner and actual resources first. Do not start a second deployment to recover the first.

Keep the run ID and review the redacted report in `terraform/verification-runs/RUN_ID/report.json`. For support, share the failed phase and sanitized diagnostic details through [Slack](https://go.automq.com/slack) or [email](mailto:support@automq.com). Never attach the deployment folder, keys, saved plans or state.

## 7. Clean up using the deployment owner’s workflow

For wizard-managed Terraform installations, finish pending client cleanup first. Run the command below from the wizard installation directory. It lists the remaining scope and asks **once** before deletion. Check the account, cluster, backups, retained data and saved plans before confirming. To view only, append `--preview`.

```bash
.venv/bin/python setup.py --cleanup-from ./my-deployment
```

Kafka goes first. The wizard checks each result before removing the next dependency. It plans private zone removal after Kafka releases its records. Only explicitly listed, verified broker A records left by the cluster can be imported into a separate Terraform state and removed. The original zone retains its deletion protections. A changed plan, unverified record or additional VPC association stops removal. Keep the original folder and retry the same command after resolving the issue. Each run requires a new review of remaining resources. **S3 stays in your account and can keep accruing charges.** See [removal safeguards](OPERATIONS.md#removal-safeguards).

If your team applied Terraform, remove the resources through the same Terraform or CI workflow. Remove Kafka before a new Console. Exclude `terraform/data` from removal. Check retained volumes, externally managed buckets and charges separately. Use the original installer for historical deployments. This version does not adopt earlier state.

New EC2 Console deployments use the same `console-init` Terraform root for both execution methods. The local receipt records file delivery. Console readiness is checked separately. For a wizard installation, use the original `state/records/TERRAFORM-REMOVAL.md` if you choose to remove it manually with Terraform. This uses the original state, inputs and SSH tunnel port. After switching to manual removal, do not resume the wizard. Earlier installations without a delivery receipt must never create one for cleanup.

For independent Terraform deployments follow **Removal order** in the exported `terraform/README.md` from the export root. Each stage has its own state. Review each saved destroy plan before applying it. For a failed creation, check Console tasks and live resources even if Terraform state is empty. Never retry creation to enable removal. Retain shared resources and the protected Kafka data bucket.

A Route 53 private zone does not provide API connectivity. When an interface endpoint has private DNS enabled, its inbound rules must allow TCP 443 from Console and, for TLS hostname validation, Kafka brokers. Discovery checks the two sources separately. Partial CIDR coverage, indirect rules and unknown runtime identities may require a network administrator to verify access. Manual configuration makes no AWS requests.

## Read or adapt the wizard

The wizard is open source under the Apache License 2.0. You can read the code or use an AI coding assistant to trace a deployment. Start with the entry point and the flow for your deployment mode. For example, ask it to trace how the direct EKS flow turns your choices into Helm settings and IAM policies. [Entry point](setup.py) · [AWS configuration flow](flows.py) · [Direct EKS deployment](software_deployment.py) · [License](LICENSE)

If your team needs different defaults or checks, you can adapt the source in your checkout. Run the offline tests and review the generated deployment files before using the changes against your AWS environment. [Operations guide](OPERATIONS.md)

### Local checks for contributors

During development, run `python tests/quick.py` from this directory in the wizard's Python environment. It always checks the automatic Route 53 decision, the exported Console rule and refusal before deployment. It adds tests for staged, unstaged and new non-ignored files under this wizard. A clean checkout runs only the smoke checks. The runner prints its selection, uses local fixtures and needs OpenSSL 3 for synthetic certificates. It does not install providers or run Terraform.

```sh
python tests/quick.py --list
python tests/quick.py --group smoke
python tests/quick.py locales/zh-CN.json
python tests/quick.py --group network
python tests/quick.py --group tf --group lifecycle
```

Explicit wizard-relative paths or groups replace Git selection. Use `ui` for copy and welcome screens, `network` for discovery and resource strategy, `tf` for Terraform contracts and `lifecycle` for approval, recovery and removal. A changed test file selects its whole module. Unknown files, deletions and broad dispatchers such as `flows.py` or `setup.py` require an explicit choice. Skipped checks count as incomplete.

Use full discovery before a PR and for changes across flows, shared test fixtures or authorization boundaries. Run `python -m unittest discover -s tests` with the terminal helper built. For terminal changes also run `go test ./...` and `go build -o automq-setup-huh .` inside `huh-ui` before Python discovery. [CI](../../../../.github/workflows/aws-setup-check.yml) keeps the full suite on both platforms. Check generated Terraform separately with offline providers when resource expressions change.
