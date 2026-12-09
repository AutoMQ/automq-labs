---
last_updated: 2026-12-09
---

# AWS setup operations guide

Use the [setup wizard README](README.md) to choose a deployment mode and launch the wizard. This guide covers manual configuration, handoff, access, and cleanup.

## Terminal controls

The wizard starts with numbered prompts when the Huh executable is unavailable. Build it with Go 1.25.8 or later from the wizard directory to use interactive forms.

```bash
(cd huh-ui && go build -o automq-setup-huh .)
```

Use `--ui plain` to keep numbered prompts or `--ui huh` to require interactive forms.

## Deployment files and handoff

Open the generated deployment folder’s `README.md` for commands and handoff instructions. The generated files reflect the choices you made for this deployment; they are not evidence that the resources have been created.

| Mode | Handoff and continuation |
| --- | --- |
| New Console | Review the generated permission preparation and installation files, then the Kafka creation instructions. Keep installation and creation results in the original deployment folder for continuation. |
| Existing Console | Review permission preparation and Kafka creation instructions. Skip Console installation. Keep the returned creation result for continuation. |
| Direct EKS | Review Helm settings and the generated README. Complete any recorded manual checks with the appropriate operator before installation. Resume from the original folder to check the existing Helm release and choose the next verification or installation action. |

For each handoff, distinguish the person preparing the deployment from the person executing it. Give the operator only the relevant generated files, and retain the original folder. For Console deployments, review `iam/README.md` for the configure and create, run and maintain, and delete and uninstall policy groups. The default preparation attaches all reviewed policies so operators can continue to create and delete Kafka clusters through Console.

Keep the output folder outside the Git checkout. It can contain Console and AutoMQ Cloud credentials, TLS private keys, SSH keys, kubeconfig files and deployment records. Keep the original output for resume and uninstall. Share only the specific files needed for a handoff.

Newly generated `cleanup.sh` scripts use the wizard's uninstall preview and ownership checks. On another machine, set `AUTOMQ_SETUP_EXECUTABLE` to the wizard executable or `AUTOMQ_SETUP_SOURCE` to `setup.py` in a working source installation.

Use one terminal at a time for changes to the same deployment folder. The wizard, current uninstall entry point, and generated IAM preparation runner share a local lock. A new signed creation package uses the same lock when run from its original deployment folder. A copied preparation folder has its own lock, and a copied signed creation package keeps its own submission record. Return that record before continuing in the wizard.

For Console deployments, the output can include AWS CLI scripts and a Terraform configuration. Choose one entry point for the same reviewed deployment. Run `terraform -chdir=terraform init`, `terraform -chdir=terraform plan` and `terraform -chdir=terraform apply` from the output directory to use Terraform. Terraform calls the setup wizard for permission preparation, Console installation and Kafka creation through the Console OpenAPI. Keep the wizard available on the execution machine. `terraform/README.md` describes how to transfer the output and select the wizard executable. Terraform state records execution only. Use the setup wizard to uninstall the cloud resources.

### Provide AWS resources

- **Automatic discovery.** Choose how the wizard uses AWS permissions. The wizard identifies the target account from the local AWS CLI identity once you continue with automatic checks. The preflight shows the account and caller ARN and reports which reads need attention. You can review the account-scoped policy in `discovery-read-policy.json` by entering the target account before any AWS checks. Request only the reads you need, continue with your existing permissions, or switch to manual planning. Deployment roles and Kubernetes access are prepared separately.
- **Manual entry.** Plan the deployment without AWS or Kubernetes credentials, AWS CLI or kubectl. Enter the resource values the wizard asks for and use the displayed commands to verify them. An administrator can run the commands from a machine with read access and confirm the expected results with you. For deployments through Console, provide the Console installation command and the hosted zone required for your selected DNS option. The wizard shows where it will save the verification checklist and commands when it generates the deployment files. Run `--deploy-from` on a machine with the necessary permissions when you are ready to deploy.

During configuration, go back to change an earlier choice. When you return to a step, press Enter to accept the previous input if it still applies to the current resources. The wizard asks you to confirm the checks again.

Press Ctrl+C at a configuration prompt to pause. The wizard prints the unfinished step and a command with the full output path. Rerun that command, or repeat the original `--output` command on this machine. The wizard restores confirmed values. Reuse the printed resume command, including its language option, to keep recorded check descriptions consistent. To use a changed certificate or other input file, return to its step and select the file again.

The output directory is private to your user. During configuration, `.configuration-resume.private.json` contains the confirmed settings, including credentials already supplied. Keep this recovery file on this machine. The wizard removes it once the deployment files are ready to hand off. Older versions can resume from completed deployment files. An unfinished directory made by an older version has no configuration checkpoint and needs a fresh `--output` folder.

In manual mode, the guide uses its bundled AutoMQ instance catalog to recommend a Kafka instance type and node count. The list includes CPU, memory and architecture for each candidate. Check that the selected EC2 Availability Zones, EKS node group or Karpenter NodePool can provide the chosen type and capacity.

For Kafka on EKS, the wizard generates placement rules from the selected NodePool or managed node group and its taints. Use **View Kafka scheduling YAML** to review the configuration. The wizard shows the full path where it will save `kafka-scheduling.yaml` when it generates the deployment files. In manual mode, use the displayed read-only command to collect the required node settings or confirm that the selected capacity has no taints. Startup taints remain subject to node initialization.

For a new Console EFS file system on EKS, automatic discovery lists security groups shared by all currently eligible Console nodes in the selected zones. It verifies each node's EC2 instance, VPC, zone, state and attached groups, then rechecks the selected group. The deployment creates a separate EFS mount-target group that permits TCP 2049 from that source group. The cluster security group is suggested only when the node checks establish that it applies. If no group covers the nodes, prepare a shared group or revise the selected Console zones. Use manual entry to provide a group ID and confirm the same VPC and node-attachment checks with the displayed commands. New or replacement nodes must retain the reviewed EFS access. The new-EKS-Console discovery policy includes the regional `ec2:DescribeInstances` read for this check.

### Verify the network and deploy

When you select EKS in automatic discovery, the wizard immediately tests Kubernetes API connectivity and permission to read nodes, kube-system DaemonSets and Deployments, and CSI drivers. Installing a new Console also requires permission to list Pods across namespaces for capacity checks. If a proxy is configured, the wizard also tries a direct route for the exact EKS endpoint after a network failure. It keeps the verified route for local evidence collection. A failed check stays at EKS selection: retry, select another cluster, or explicitly choose to collect results and deploy from another machine. This handoff leaves local access unverified. Manual entry provides the same connectivity and read-permission commands and requires you to confirm their results before accepting EKS.

The guide checks VPC state and DNS when you select a VPC. After subnet selection, the AWS network preflight checks active S3 Gateway Endpoint routes, EC2 Interface Endpoint coverage and HTTPS ingress, and the NAT path for EKS. Resolve blocked checks and select **Recheck network**. Share `network-preflight.md` with the network team for the full list and read-only commands. The report also shows which checks to run from the Console, Kafka, and client networks to verify runtime access. On the EKS route, the operator’s AWS CLI identity needs `ec2:DescribeNatGateways` for preflight. [Prepare your AWS VPC](https://docs.automq.com/automq-cloud/getting-started/install-byoc-environment/aws/prepare-vpc)

At **Review and prepare the deployment**, run preparation in the wizard or send `state/records/deployment-preparation/` to the team that manages AWS and Kubernetes access. The generated `iam/README.md` links to each role’s policy files. To attach policies manually, create one IAM policy per permissions file and attach it to the named role. Apply the trust policy under the role’s trust relationships. Preparation verifies the policy files against `preparation-plan.json` before contacting AWS.

For a new Console, choose **Configure IAM, install Console and create Kafka**; for an existing Console, choose **Configure IAM and create Kafka through the existing Console**. When runtime roles are already prepared, choose **IAM roles ready · Install Console and create Kafka** or **IAM roles ready · Create Kafka through the existing Console**, as applicable. The wizard shows the executing identity’s permissions, checks the existing roles or reads a matching preparation receipt, then continues with installation and Kafka creation. An administrator can run `bash verify-deployment.sh` from the preparation directory to check existing permissions and return `preparation-result.json`. Choose **Keep the files and deploy later or hand off** for the AWS CLI and Terraform handoff instructions. The wizard saves a receipt for each completed stage and uses the original output directory to resume.

For EKS, local execution checks Kubernetes API connectivity and the service account bindings for Console and Kafka. If the wizard can address every detected blocker, it shows one repair plan. Review the changes that apply to this deployment: dedicated identities in a separate deployment directory for occupied service accounts, or a persistent public endpoint rule for this machine’s direct IPv4 address (/32), or both. One confirmation lets the wizard apply them, wait for EKS, and retry preparation. The wizard checks the resulting receipt against the plan it actually ran. If a required check fails or a blocker needs help from an administrator (for example, a private endpoint with no route from this machine), the wizard explains what access is missing and provides the handoff command.

Run `bash prepare-deployment.sh` from that directory. The command can create selected roles, prepare Pod Identity or IRSA, bind service accounts, attach the reviewed AWS policies, and grant the Console role cluster-wide access to Kafka’s EKS when required. It skips matching resources and can be rerun after a partial failure. After a delegated run, import the returned `preparation-result.json` in the wizard.

In the staged path, run the installer from the wizard after permission preparation, or hand the archive and command to a colleague. Helm installs a new EKS Console. The EC2 installer launches the reviewed instance and uses SSH to install Console. Reusing Console skips installation.

After handing off installation, open the installation checks in the wizard. Ask your colleague to verify the Console installed from this package. On EKS, check the Helm release, Ready Pod and Bound PVC in the namespace shown. On EC2, check the Console service and sign-in page on the instance launched for this deployment. Confirm to continue to Kafka setup. Keep the returned installation receipt in the deployment directory for cleanup. To create Kafka with a Console that was already running before this deployment, choose the existing Console when configuring the deployment.

Before handing off submission, confirm in AutoMQ Cloud that the environment is ACTIVE and has an available subscription or trial. Complete browser initialization if Console asks for it. For a new EKS Console, the signed submission script can open its own port forward to the internal service. The recipient needs AWS CLI, kubectl, access to EKS and port-forward permission. For EC2, use a Console URL reachable from the submitting machine. The sender signs with an authorized Console service account. The recipient runs the displayed command with Bash and curl. After an uncertain submission, check the task in Console before attempting another request.

After Console accepts the request, the wizard checks that instance every 10 seconds for up to 20 minutes. When it reaches Running and advertises listeners, a Kafka client on the machine running the wizard requests broker metadata. The wizard prints each listener’s protocol and `bootstrap.servers` and saves the addresses and verification results in `kafka-connection.json`. The check reads metadata without creating topics or sending messages. To check a protected listener, set `AUTOMQ_KAFKA_CLIENT_CONFIG` to a private librdkafka JSON configuration file containing the matching `security.protocol` and Kafka credentials. Private listeners require connectivity from the client network. If this machine cannot verify an anonymous EKS listener, you can start a separate, time-limited Kafka client Job in the selected namespace. It checks the private address, cluster ID and broker response from EKS. Kubernetes cleans it up automatically.

After a timeout or interruption, use the resume command below to follow the same instance. For delegated creation, first put the returned `create-response.json` in the original signed request folder. To reach the same Console through a different address when resuming, set `AUTOMQ_CONSOLE_URL`.

To resume an existing output folder, including one generated by an earlier wizard with a preparation plan:

```bash
python3 setup.py --deploy-from /path/to/existing-output
```

### Read the handoff and session result

For a newly saved deployment plan, the **Manual deployment handoff** shows the actual deployment file guide path, operator guidance and the resume command for the original output folder. The guide contains the deployment-specific commands and any recorded checks. The handoff does not confirm deployment or verification. A resumed direct EKS session that you choose to pause shows the same guide location and original resume command. If the guide is missing, empty, not a regular file, or cannot be checked, the wizard reports that condition rather than presenting it as a usable file. The displayed path does not confirm the guide contents are valid.

The session result distinguishes **Prepared**, **Paused**, **Completed**, **Finished**, **Failed** and **Interrupted**. See [Resume, troubleshoot, or get help](README.md#6-resume-troubleshoot-or-get-help) for the meaning and exit status of each. On failure, review the error and recovery instructions. If a shareable diagnostic log was saved, the wizard gives its full path and the AutoMQ support contacts. Normal exit and successful deployment do not print support requests.

### Test SASL with TLS in EKS

For a disposable direct EKS deployment using Chart 5.5.16, choose EKS-only client access, **SASL with TLS**, and **Generate certificates and credentials for a quick EKS-only test (recommended)**. After you confirm deployment, Helm generates the server certificate and password; the wizard creates a dedicated test client Secret and checks message delivery using TLS hostname verification. The saved security guide explains the named resources and permissions. No secret values are saved to the deployment files. This option is not for production or NLB access, which requires certificates valid for the actual client addresses.

### Continue a direct EKS deployment

Use the resume command printed by the wizard with the original output folder. The wizard checks the recorded Helm release (the installed instance of a Helm package) before offering a next action. If that status is unknown, it offers read-only checks. If Kafka is installed but its access Service is missing, follow the action offered for that state. If installation is complete but traffic verification has not passed, use **Retry verification for installed Kafka**. A previous successful EKS message test is shown as a previous result; it does not establish connectivity from your application network.

### Open Console from your computer

Choose **Console Web UI access** after choosing where Console runs. For regular use, choose an existing HTTPS address or provision a private HTTPS entry on EKS. The EKS option uses AWS Load Balancer Controller, an issued ACM certificate in the deployment Region, two subnets in different availability zones, and the office or VPN networks you allow on port 443. After Helm installs Console, point its DNS name at the internal ALB. Find the ALB name with the command in `CONSOLE-INSTALL.md`. Your computer must be able to resolve the name and reach the VPC. AWS bills for the ALB. [AWS documentation for ALB Ingress](https://docs.aws.amazon.com/eks/latest/userguide/alb-ingress.html)

For temporary EKS access, run the command below from the computer where you use the browser. The wizard gives the browser its own loopback address and verifies the login page, scripts and stylesheets before opening it. It can download large versioned resources across several EKS connections and reopen an interrupted connection while keeping your browser address. Keep the terminal open while you use Console. To open it again after closing the terminal, rerun the same command. [Kubernetes documentation for port forwarding](https://kubernetes.io/docs/reference/kubectl/generated/kubectl_port-forward/)

```bash
python3 setup.py --open-console-from /path/to/existing-output
```

The same command checks and opens a saved HTTPS address or, for a new EC2 Console, its private address. For deployments configured for browser access, the wizard checks the page automatically before marking the deployment complete, even if you choose to sign in later. If the check stops, keep the Kafka connection details and use this command to retry the browser check. After signing in, complete any first-login password change in the browser. You can then confirm you see the Kafka cluster name and ID shown by the wizard.

### Uninstall a deployment

After verifying Kafka connectivity, the wizard prints an uninstall command at the end of the deployment. Keep the original deployment folder and run that command from a machine that can reach Console when you want to uninstall.

```bash
python3 setup.py --cleanup-from /path/to/existing-output
```

The wizard finds the Kafka creation receipt and connects to the saved Console. It opens a temporary port forward for an EKS Console that the wizard installed and accessed through a local tunnel. Review the targets, then type the Kafka cluster ID to confirm. The wizard waits for Kafka deletion, uninstalls the dedicated Console, and removes the deployment-owned resources listed in the preview. While waiting, the wizard retries temporary failures of the read-only Console status check within the deletion timeout (15 minutes by default). It does not resend the deletion request. If Console cannot confirm deletion, the wizard stops and shows how to check progress with the uninstall preview; it does not continue deleting Console or its resources.

Add `--preview` to see the targets without deleting resources. Use `--cluster-only` to delete Kafka while keeping Console, including a Console that manages other clusters. If the saved Console address has changed, pass `--console-url` with a reachable address for that same Console. After an interruption, rerun the same command to check progress and resume.

The wizard rechecks ownership and dependencies before removing dedicated resources. A new Console EFS file system is deleted with its data, access point, mount targets, and security group. The wizard empties and deletes the dedicated Kafka data bucket when it verifies that Console or the wizard created the bucket for this deployment. For EKS, the preview also includes eligible Console persistent volumes, Kubernetes resources, and node groups created for the deployment. A private hosted zone is removed when it belongs to this deployment and contains only default records. Reused resources, including EFS and S3, and the existing EKS cluster stay in your account. The original deployment directory retains the records needed to resume an interrupted uninstall.

Full EKS uninstall also checks Kafka PVCs, PVs and EBS disks against the dedicated namespace's creation UID, the cluster identity, claim bindings and cloud tags. For verified volumes with a CSI `Delete` policy, it removes the PVCs and waits for the CSI driver to delete their PVs and EBS disks. It retains unverified, in-use or `Retain` volumes for storage review. Cleanup records preserve disk identities across interruptions, and the namespace remains until its storage is gone. Independent identity plans inherit matching DNS and bucket creation records so these resources remain visible in uninstall. If an older AWS CLI cannot check Route 53 Global Resolver associations, update it and rerun the preview before removing the dedicated zone. See the [AWS CLI operation reference](https://docs.aws.amazon.com/cli/latest/reference/route53globalresolver/list-hosted-zone-associations.html).

For a saved EKS Console kubeconfig, the wizard checks the Kubernetes API before inspecting the Helm release. If the network blocks access, the error shows the target and read-only diagnostic commands. When the current public IPv4 address is outside the EKS allowlist, regular uninstall can offer temporary access for that address. This requires approval and permission to update the EKS endpoint. The wizard revokes its temporary rule after the attempt. If AWS cannot confirm the revocation, the wizard reports the pending access record and how to reconcile it. Use `--preview` to diagnose access without changing the allowlist.

### Deployment options

Share the preparation directory on its own. Keep the parent output folder, with Console installation files, API credentials and the cluster request, with the deployment operator. Prepare any resources whose actual IDs the wizard needs, such as a new private hosted zone, before final review. Review and apply the preparation plan before installing Console or submitting the cluster request.

After you choose where Kafka and Console run, the first identity step shows how each component obtains its IAM role and what the role allows. If Kafka runs on EKS, the diagram also shows the Console role’s access to the selected Kafka EKS cluster. The final review lists the selected roles, service accounts and clusters. If the deployment uses IRSA and the EKS cluster lacks an IAM OIDC provider, install `eksctl` on the machine running preparation.

In the private DNS step, use a hosted zone you manage or press `c` to create one for Kafka. Verify the domain, AWS account, Region and VPC. Choose to create it with your current AWS credentials or copy the command for an administrator. Confirming creation adds one private hosted zone and associates it with the selected VPC. The guide saves its ID under `private-zone-receipts/` and refreshes the selection list.

At **Choose a deployment method**, select **Install a new Console**, **Use an existing Console**, or **Deploy to EKS without Console**. For either Console option, sign in to AutoMQ Cloud and copy the full Docker command for the target AWS environment from **Environment Details → Installation Script**. For direct EKS deployment, follow the Helm instructions in the generated deployment README. [AutoMQ Cloud](https://console.automq.cloud) · [Install AutoMQ on AWS](https://docs.automq.com/automq-cloud/getting-started/install-byoc-environment/aws/install-automq-on-aws)

The wizard defaults to English even if the operating system uses another language. Select Simplified Chinese explicitly with `--lang zh-CN` before starting. The running wizard has no language switch. Resume an unfinished setup with the original language option; the printed resume command includes it. If you launch with a different language, the current implementation uses that language for new interface text but retains the original recorded check descriptions. Existing deployment files are not translated just by resuming. To use a different language throughout, start a new setup in a new output folder. Menu action keys and AWS CLI parameters are the same in every language.

At **Kafka cluster sizing**, choose **Quick start with three nodes** to evaluate Kafka. It defaults to S3 WAL and uses the smallest suitable instance profile available for the selected deployment. Selecting a file system WAL asks for peak write rate to size that file system. For direct EKS in a single availability zone, EBS WAL creates a separate 20 GiB block disk per Kafka node using the selected EBS storage class; Kafka still stores long-term data in S3. A zone outage can cause loss of acknowledged writes not yet stored in S3. The wizard does not automatically remove EBS WAL volume claims at uninstall; follow the generated README to review them with your EKS administrator.

For Karpenter, the EKS check compares the NodePool CPU limit, allocated CPU across *all* availability zones and the minimum additional matching nodes needed in the selected zones. A pool with enough total CPU for Kafka alone can still lack capacity for new nodes. If the saved evidence lacks current usage or is changing, the wizard reports the check as unverified. CPU headroom is only a lower-bound estimate, not a guarantee of unused capacity, memory, storage, scheduling or AWS instance availability. Direct EKS deployment also repeats the read-only CPU check before Helm installation when access permits.

Choose **Plan capacity from workload** to estimate Kafka nodes and the instance type. Enter cluster-wide peak write and read rates in MiB/s and any additional replay traffic that overlaps the peak. The guide uses the selected WAL, instance profiles and available AWS or EKS capacity to recommend a starting configuration. Check the selected capacity and assumptions before generating the cluster request.

Queries and checks print their current operation immediately, report elapsed time on completion, and emit a waiting message every 10 seconds when using plain-text output. Resource-list Refresh re-queries AWS; fixed/derived choices such as supported instance types have no Refresh action.

In Huh lists, use the arrow keys to move, Enter to select, `/` to search, and Space to toggle a choice in a multi-select list. Use Esc to return. Paste the Console installation command into the hidden input and press Enter when the guide confirms receipt. For plain terminal input, submit on an empty line.

Press `F2` at any prompt to read the choices confirmed so far. When the menu shows **F3 Option details**, press `F3` to expand the highlighted option. Use the up and down arrows to compare the options, and Page Up or Page Down to read longer explanations. Press Esc to return to your original selection. If your Mac uses the function keys for system controls, use `Fn+F2` or `Fn+F3`. Press `Ctrl+L` when the prompt offers official documentation for the current step. In the interactive menu, use the arrow keys to scroll and `Esc` to return with your input, highlighted option and checked items intact. Numbered prompts accept `:summary`, `:options` and `:docs` when offered.

Show preparation command opens a dedicated view with the complete command and its file path. Run it in another terminal, then use `r` to refresh resources or go back with Esc (Huh) or `b` (numbered prompts).

Each numbered Step covers one decision. Subnet and instance type, and Console access source, security group, SSH key and password have separate Steps. Back returns to the previous applicable Step and clears later decisions. Resource preparation, refresh and required policy confirmation stay within their resource Step.

With private DNS and TLS, use a Route 53 private hosted zone such as `kafka.example.internal`. For a short-lived trial with server TLS (not mutual TLS), select **Generate a local test TLS certificate**. The wizard generates a 90-day certificate, matching private key and separate test CA, validates them, and uses them without prompting for file paths. The deployment folder includes `kafka-test-ca.pem`: configure only your test Kafka clients to trust this CA. It is not publicly trusted or intended for production; do not add it to system-wide trust stores. For production, provide existing certificates from your CA or generate a certificate signing request (CSR). The CSR preparation script saves the request and private key in a domain-specific directory beside the output folder. Run it as the same user as the guide. Send the CSR to your CA and enter the path to the issued PEM certificate chain. If the generated private key is still readable on this machine, press Enter to use its prefilled path; otherwise enter the path to the matching private key. The wizard checks that the key matches the certificate. Back preserves certificate material you prepared.

The guide queries AWS to select resources. Public DNS selection calls Home after confirmation. All Kafka workload subnets need outbound internet access for Public DNS. This does not require public inbound Kafka access. The network preflight reports the selected subnets’ default routes; a route or S3 endpoint alone does not prove internet reachability. Verify access from each actual workload subnet using the generated network report. A new Console bundle includes persistent storage installation and CMP API credentials. When reusing Console, fill in the private `cmp-credentials.json` before signing.

The service-access step checks that an available S3 gateway endpoint covers the selected subnet route tables. If an association is missing, run `prepare-s3-endpoint.sh` and refresh. Use **View network details** to see the expected outbound path, which APIs use private DNS, and which deployment operations depend on HTTPS access to other AWS endpoints. Verify API access from the networks where Console and Kafka will run. Kafka client access depends on its listeners, load balancer and inbound rules. [AWS service endpoints](https://docs.aws.amazon.com/vpc/latest/privatelink/privatelink-access-aws-services.html)

Generate a signed request **offline** from the output directory:

```bash
bash generate-curl.sh http://cmp.internal:8080 signed-create
```

The URL is the address reachable from the eventual execution machine. This command only reads the local key file and generates files. Copy the `signed-create` directory to that machine, then execute:

```bash
bash create-cluster.sh
```

The transferred directory contains a JSON request snapshot, signed curl configuration, and the curl command. It does not contain the secret key or need Python. Keep the original `cmp-credentials.json` local; handle the signed bundle as sensitive. Changing request contents or the destination requires regenerating the bundle. Do not retry an unknown creation result before checking the Console task.

Build the Huh executable before running the offline suite to include both terminal modes.

```bash
(cd huh-ui && go build -o automq-setup-huh .)
python3 -m unittest discover -s tests -v
```

The tests exercise EC2/EKS selections, quick start and workload-based sizing, command generation, Helm rendering, and language parity. The terminal tests send paste sequences and keystrokes through a pseudo-terminal and check the submitted value, selection, and hidden output. Run them after changes to prompts or terminal dependencies. Helm is required for the full suite. The [EC2 regression cases](tests/EC2.md) record the available cloud verification paths.

The [EKS regression case](tests/EKS.md) uses an existing EKS and managed node
group to install a Helm Console and create a three-AZ EFS instance.

### Check Console and subscription readiness before creating Kafka

Initialize the new Console and wait for its environment to show `ACTIVE` in AutoMQ Cloud. Confirm that the environment has an available usage-based subscription or trial before submitting the Kafka creation request. Console writes environment metadata to the operations bucket, and AutoMQ Cloud reads it asynchronously. Console refreshes subscription information on a separate schedule.

If the environment stays `INSTALLED`, check Console initialization, cross-account access to the operations bucket, and environment metadata synchronization. If Console returns `Instance.NoAvailableSubscription`, check the actual subscription or trial in AutoMQ Cloud and wait for Console to refresh it. The signed request package includes these checks in `BEFORE-CREATE.md` and saves the response for troubleshooting.

### Prepare and use an existing EKS cluster

1. Select EKS as the AutoMQ deployment platform. Choose an ACTIVE EKS cluster
   in the selected VPC with API-based access enabled. Select a managed Node
   Group or Karpenter capacity and the Kafka NLB subnets.
2. Run the read-only EKS check in the guide. It uses AWS CLI and kubectl with
   a kubeconfig in the output directory. You can also run the command from a
   host that reaches the Kubernetes API, then import its JSON results. The
   checklist uses component and node readiness. The guide generates preparation
   commands for supported missing add-ons. Add-on identity preparation uses eksctl.
3. Select the Kafka and Console roles. The guide checks whether each service
   account is already bound to its selected role. For missing bindings, run the
   command in the guide or send it to an administrator and verify the result.
   Apply the Console Access Entry commands when prompted. Review and attach the
   generated AWS policies before creating Kafka.
4. To install a new Console on EKS, run `install-console-eks.sh` and
   `access-console.sh` with AWS CLI, kubectl and Helm. Follow the generated
   `CONSOLE-INSTALL.md` and use the printed local address for the signed curl.
   Keep the bundle's `eks-<cluster>.kubeconfig` and `console-eks.uid` for cleanup.

Generated kubectl and Helm commands target the selected EKS cluster using the
kubeconfig in the bundle. Your default kubectl context can be used for other
work while the guide runs.

### Explicit live preparation test

This standalone verification tool creates a private test VPC, subnets, Gateway Endpoint, empty S3 Bucket, security group, Route 53 Zone and IAM Roles/Profiles, then cleans them up in a finally block. Use a new private output directory and review the resource ledger after completion:

```bash
python3 tests/live_aws_precreate.py --run \
  --region us-east-1 --output /path/to/new-test-run
```

Check `results.json`, `resources.json` and `commands.log`. Cleanup failures remain explicit in the ledger and must be resolved; an interrupted process may require manual cleanup using that ledger.
