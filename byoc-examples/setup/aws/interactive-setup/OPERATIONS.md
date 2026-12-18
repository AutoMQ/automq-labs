---
last_updated: 2026-12-18
---

# AWS setup operations guide

Use the [setup wizard README](README.md) to choose a deployment mode and launch the wizard. This guide covers manual configuration, handoff, access, and cleanup.

## When changes can start

Configuration, Back, retry, resume of an unfinished configuration and export never change cloud resources or run Terraform. Automatic discovery uses read-only calls. For local VM deployment with a current EC2 Console bundle or an existing Console, review the remaining changes once per run. Choosing local execution alone grants no access. Check charges, IAM, network rules, local key storage, private state and the selected client check. Stop to keep the export without deploying.

Each stage uses verified outputs from its dependencies. The wizard prints the path and SHA-256 of each saved plan as it becomes available. It checks the exact create actions and inputs before applying the same file. A mismatch stops execution. Keep the original directory. Restart with `--deploy-from` to approve the remaining work again. Completed stages stay in place.

Helm workloads, external client infrastructure, grants for a newly created group on an external Console role and older secret-based bundles require separate reviews. Preview, independent verification and removal never inherit deployment consent.

For a new EC2 Console with Kafka on EC2, optional `cluster-sg` and `fs-sg` roots run after any new data bucket and before Console. Each root owns one dedicated security group. The wizard verifies its output and rules and supplies the actual ID to Kafka. For an external Console role, have its administrator review `iam/console-cluster-sg.json` after the group is created. For a dedicated Console role, the IAM plan includes the exact group ARN. Remove Kafka, then Console, then dedicated runtime identities, then the new groups in reverse order. Keep the data bucket.

**EC2 roles.** The optional `runtime-iam` stage uses one role and matching instance profile per selected workload. Check `iam/create-runtime-roles.json` for deployer permissions. Review the runtime grants separately, including the Console compute policy, and the Kafka role Console can pass to EC2. For independent deployment, copy the references listed in `terraform/runtime-iam/inputs.example.json` into `state/records/runtime-iam.inputs.json` and follow the generated README. Wait for each profile to contain its reviewed role. The wizard checks this for up to 90 seconds per profile. If propagation is delayed, continue from the original directory. Stop on a name collision or an identity mismatch. Never import an existing role.

Earlier sessions may already own groups under `state/records/native-foundation`. Keep these records. Resume in the original directory to verify an installed group. A completed removal lets you choose again without reusing the old state. Resolve uncertain operations before continuing.

## Terminal controls

The wizard starts with numbered prompts when the Huh executable is unavailable. Build it with Go 1.25.8 or later from the wizard directory to use interactive forms.

```bash
(cd huh-ui && go build -o automq-setup-huh .)
```

Use `--ui plain` to keep numbered prompts or `--ui huh` to require interactive forms.

Use F2 to check the current summary and F3 to compare options. Press Esc to go back where offered. Ctrl+C stops the local wait. If an operation was submitted, check its recorded outcome before doing anything else.

## Deployment files and handoff

Choose **one owner** for a new deployment before the first plan. Use either the wizard or your own Terraform workflow through removal. Never import other infrastructure to make a deployment appear complete.

**Portable EC2 handoff.** Follow the package README. For fresh exports with `console-init`, Terraform uses a pinned host key and the SSH agent to transfer the runtime file. Never mix the administrator and wizard paths. As an optional alternative to manual file selection, run `python3 -IB prepare.py pack ../automq-handoff` before initialization. Use `--with-server-key` only with permission to transfer a supplied key. Add `--with-client` only when the same operator is authorized to use the generated mTLS identity. Keep the original wizard folder offline. The copy contains no wizard state, original directory links, AWS login files or CA signing key. Its `secrets/` holds initialization settings and the reviewed server files. Never share these with a verification-only user. A separate tester needs only the client, connection details and test credentials.

**Other routes and older exports.** Transfer the reviewed export with its original layout. You can relocate a fresh export before planning. Keep started deployments in the same protected location. The Terraform folder alone excludes private inputs and some chart files.

| Location under the output directory | What to do |
| --- | --- |
| `terraform/README.md`, `delivery.json` and `permissions.json` | Check the account, Region, resource owners, outputs, dependency versions and permissions for the selected stages. |
| `terraform/console` and `terraform/kafka` | Use only stages present in the export. Each root owns its local state and provider lock. Review the saved plan before each apply. |
| `state/records`, `state/console` and `state/credentials` | Private review data and inputs. Transfer required material separately through an approved secret channel. Keep directories owner-only and files at mode 0600. |
| `helm/values.json` and the Console chart under `state/console` | Preserve relative paths and contents when supplied. Terraform owns the Helm release. Running Helm separately would create a second owner. |
| `iam/` | Review the workload policies with your administrator. Having these files grants no access. |

Use Terraform 1.9 or later in the 1.x series. Install the providers listed for your stages. The current roots reference AWS 6.13.0, Helm 2.17.0 or AutoMQ 0.4.10 directly. They do not require a separate AutoMQ environment module. The wizard checks local metadata and offers to initialize missing dependencies. A matching lock does not confirm account access or network connectivity.

### Prepare each stage

**Dedicated Kafka bucket (optional for Console deployments).** Review `iam/create-data-bucket.json` with the operator and check the workload policies against the generated name. No permissions are granted by exporting files. Apply the retained `terraform/data` stage first using the generated guide. It needs no external inputs. Verify that `bucket_name` matches `retained_data_bucket.name` in `terraform/delivery.json`. Stop on a conflict or uncertain result and reconcile the original state. Never import another bucket or retry in a new directory. An existing bucket has no data stage and remains under its current ownership.

For a portable copy, use the generated guide to prepare inputs under `secrets/` from the preceding stage outputs. For other stages with a nonempty input template, supply missing values from the review and the matching `inputs.example.json`. Keep completed inputs under `state/records/STAGE.inputs.json`. A new EC2 Console needs no Console input file. Keep any prepared input the wizard has already filled in. Protect plans, backups, logs and state. The AutoMQ provider may retain TLS keys, metrics credentials or custom configuration in state. Use approved protected storage or stop before planning.

### EC2 initialization

Terraform configures first boot on the reviewed Amazon Linux 2023 image. The instance needs the package repositories and the Console image. Cloud-init mounts the dedicated volume after verifying its serial number. A systemd path unit waits for the original settings. The service checks the digest and mount before startup. Verify the Console API before starting Kafka.

**Public IP trial.** Only the approved public IPv4 /32 may reach the dedicated group's TCP 22 and 8080. Use the verified `http://<public_ip>:8080/auth/login` link for the browser only. Passwords and session cookies travel in cleartext. Use test credentials only. The browser needs no terminal. The wizard opens a temporary encrypted connection for management API calls during deployment, readiness checks and removal. For independent Terraform operations, follow the API forwarding instructions in the exported guide.

**SSH initialization.** The wizard checks the host key published by the recorded instance using `ec2:GetConsoleOutput` and requires an exact SSH match. Terraform delivers the reviewed settings through the console-init file provisioner. No remote installer runs. The receiver accepts only the reviewed digest and atomically installs a root-only file. Repeating the same delivery is safe. A different file or host key stops the operation. Keep the original folder and local SSH key. Check first boot and SSH access before resuming with `--deploy-from`.

**Independent execution.** For new packages with `console-init`, use the administrator runbook. The file provisioner pins the instance host key and sends the original file. Keep the SSH agent private. The local receipt records delivery only. Confirm the Console service before Kafka. For a private wizard deployment the administrator can perform this transfer stage only using the existing approved route. Keep its receipt with the deployment and remove it separately before the Console root. For older packages follow their original receiver instructions. Keep the original file private and preserve every byte. No additional ports or cloud services are provisioned for delivery.

**Earlier exports.** For an unused export, review the local update offered by `--deploy-from`. It backs up the old definitions and archives an unapplied settings stage. Never apply an archived plan. Existing administrator-managed versions and installed deployments keep their original reader and ownership. Restore their original references if missing. An existing wizard-managed secret retains its original removal and recovery policy. Stop if the prior apply is uncertain.

After the wizard confirms the new EC2 Console, use `python3 setup.py --open-console-from ./my-deployment` to reopen it. For direct public trials, the wizard checks the instance and access rules, opens the login page and exits. For SSH management, the wizard reads the public host key from the recorded instance via `ec2:GetConsoleOutput` and pins it in `state/console/.console-known-hosts`. SSH checks the server against that key. If an older installed bundle lacks the publisher, the operator must still verify the entry independently. This is the server host key, separate from your SSH client key. Keep strict checking enabled. If first boot stopped at the tunnel check, resume with `--deploy-from` after verifying the entry. Only older SSH-only browser sessions need a terminal to remain open.

**EKS.** Prepare the existing cluster, namespace and capacity. Set `kubeconfig_path` to the absolute path of the approved configuration on the execution machine. Match the reviewed context and API endpoint. For a new Console, prepare the service account, storage and `automq-console-config` Secret using the reviewed private configuration. Supply its HTTPS origin before the Kafka stage. Direct EKS needs both buckets, workload identity, storage class and any referenced volumes and Secrets. Use internal access. An external load balancer and automatic test certificate generation are outside this release path.

**Kafka through Console.** Check the environment ID, subscription, selected network and DNS access. For an existing Console, use its approved HTTPS origin and provide `AUTOMQ_BYOC_ACCESS_KEY` and `AUTOMQ_BYOC_SECRET_KEY` through your protected runtime. For a new Console the wizard uses the service account in the original private review. When running Terraform yourself, prepare the service account separately, supply the verified Console origin and restore redacted feature settings from the protected review. Never substitute example defaults.

### Choose the operator

For independent execution follow the exact commands in the generated guide from the output directory. For a new EC2 Console, complete the prerequisite stages and key preparation first. Review the instance plan as follows.

```bash
terraform -chdir=terraform/console init
terraform -chdir=terraform/console validate
terraform -chdir=terraform/console plan -out=review.tfplan
terraform -chdir=terraform/console show review.tfplan
```

After approval, apply that exact saved plan and deliver the private settings as described above. Verify the Console address, environment and subscription before planning Kafka. Use the Kafka root and its own inputs for Kafka. For removal, plan with `-destroy` for Kafka and then any new Console. Review each plan again. Never include `terraform/data` in removal. Keep its state and review ongoing S3 charges. Keep local state backed up and serialize changes in your CI system.

For wizard execution, use these commands from the wizard directory with the original output folder. The preview can contact the target services to prepare the plan. It does not apply resources.

```bash
python3 setup.py --terraform-native-check ./my-deployment/terraform
python3 setup.py --deploy-from ./my-deployment --preview
python3 setup.py --deploy-from ./my-deployment
python3 setup.py --terraform-native-status ./my-deployment/terraform
```

Resolve any mismatch in the account, Region, service, saved inputs, lock, configuration, plan or state before continuing. A changed file invalidates approval. An interrupted apply can leave resources behind. If the outcome is unknown, have the operator reconcile the recorded IDs and the actual service before retrying. Keep the original folder. Do not copy a receipt from another deployment.

## Client verification

After a successful interactive deployment, choose **Verify now** to review test access or **Verify later** to get the independent `--verify-from` command. With `--deploy-from OUTPUT --with-verification`, the wizard asks before deployment and skips the later offer. Each run records its own results and cleanup status in `terraform/verification-runs/RUN_ID/report.json`. A failed test does not roll back the deployment. The wizard can verify a deployment with matching wizard-owned installation records. An independently applied root has no wizard receipt. Use your own authenticated client tests for those deployments. Skipping the wizard check needs no client permissions. A successful deployment or a skipped test provides no evidence of Kafka reads and writes.

### Local client through the EKS API

For Console-managed EKS with a dedicated private zone and a recorded Kafka service account, choose **Verify now** or run `python3 setup.py --verify-from ./my-deployment`. With no saved runner, review the local client once. Keep the original delivery and approved kubeconfig. Use an authenticated operator with access to the EKS API, namespace, broker Service and Pods, Pod port forwarding, and Route 53 zone ownership and record checks. The Console management connection remains separate.

The local client maps the bootstrap Service and every advertised broker to Ready Pods. It connects through loopback-only kubectl forwards, checks the Kafka cluster ID and verifies TLS using each original hostname. This bypasses the load balancer and application network. It cannot establish external reachability. Unknown Pod mappings, changed Pod identities or mismatched ports stop that check.

With approval, Console prepares a temporary SCRAM user per SASL listener. The mTLS check needs the original wizard test identity. Grants cover only the literal temporary topic for that listener from Pod loopback. Plaintext Kafka listeners do not provide application-layer encryption. The wizard never grants anonymous access. If policy denies the observed source or anonymous client, the report shows an unsuccessful check. Afterward, the wizard removes only verified test topics, grants and users. Keep the original directory until cleanup is confirmed.

A saved runner remains the default. Append `--verification-client auto` or `--verification-client custom` to a new independent run to switch clients without replacing the saved one. A new custom configuration is saved only after approval. The advanced Job mounts only listener-specific files from the authorized test Secret. Direct Helm still needs an approved Job and an independently verified Kafka cluster ID.

### Local client through Console SSH

For a new EC2 Console with a pinned public SSH connection and VM Kafka using only TLS, leave `terraform/verification/runner.json` absent. Keep the original wizard directory, local SSH key and approved host record. OpenSSH must support stdio forwarding. Each broker must be reachable from Console by its advertised private name and listener port. The wizard uses TLS with the original hostname, verifies the Kafka cluster ID, and checks all advertised brokers. It never listens on a public port or changes DNS. This tests the Console network path only.

Choose the access for each run, including retries. Missing credentials leave that listener unverified.

- **Use existing test access** (default). Provide a dedicated Kafka user for SASL and select its mechanism. Use the original mTLS test identity or supply an authorized client certificate and private key. Grant metadata access and create, write, read and delete access to the disposable topics. This choice does not manage users or ACLs.
- **Let Console prepare temporary access**. Review the additional permissions before confirming. The existing Console service account must be able to inspect the cluster, manage test topics and topic ACLs, and manage a test user if SASL is enabled. The wizard does not grant itself these permissions. For SASL it creates a unique user with a password held in memory. For mTLS this option requires the original wizard-generated test identity. Its certificate stays local. Neither the administrator nor the Console service account sends Kafka records.

Each listener uses one literal `automq-verify-<run-id>-<protocol>` topic. Temporary PRODUCE and CONSUME grants are restricted to the Console private address. If the Kafka client cannot remove a topic, the wizard checks its recorded ID, name and cluster in Console before requesting deletion by ID. It then checks and removes only the grants and user it created. If the request outcome is unknown, a receipt is missing or access has changed, keep the directory and review the report before using the cleanup command. Cleanup does not send more records or reset a password.

The local client requires Kafka Metadata v10, CreateTopics v7, Produce v7, Fetch v11 and DeleteTopics v6. It uses uncompressed records and checks the topic UUID before removal. If the creation result is unknown, inspect the run in Console. The wizard never guesses ownership from a name. For an incomplete cleanup use the reported cleanup command before retrying. A fresh run does not redeploy Kafka.

### Managed clients and EKS

Build an approved client image with the exact `terraform/verification/verification_client.py` at `/opt/automq/verification_client.py` and its pinned dependency installed for `/opt/automq/bin/python`. Verify the digest in the generated guide. Keep the image free of credentials. Use `--verify-from` to supply approved references once, or prepare an owner-only `runner.json` from the example. The included SSM document is a template. It does not establish that the same version and digest are registered or authorized. If setup cannot be completed, client verification remains pending. Use the independent command below after preparing the required access.

- **EC2**. Supply a reviewed private subnet from the deployment, an approved AMI, an existing client security group and an instance profile. The temporary t3.small has separate Terraform state and incurs charges until removed. It needs SSM connectivity and an agent supporting environment variable interpolation. Use the supplied `AutoMQ-VerifyKafka-v1` document. If the matching registered default version and SHA-256 cannot be verified, ask your operator for the approved values. For reuse, use `reuse.example.json` with a dedicated managed test instance tagged `AutoMQVerificationClient=dedicated`. Reused instances stay with their owners. Never use the Console or a broker as a client.
- **EKS**. Use a digest-pinned image in the specified existing namespace. The wizard runs a non-root Job without a service account token and requests deletion by UID. A ten-minute TTL backs up active cleanup. Supply the name of an authorized Secret or leave it empty. For direct EKS, supply the independently verified Kafka cluster ID. If you do not have it before installation, skip the check and run it later.

Make these files available at runtime under `/run/automq-client`. The EC2 operator provisions runtime access. For EKS use keys in the selected Secret. Only grant the test identities the required metadata, create, produce, consume and delete operations on disposable test topics.

| Listener | Runtime file | Fields |
| --- | --- | --- |
| PLAINTEXT | None | None |
| SASL_PLAINTEXT | `SASL_PLAINTEXT.json` | username, password, mechanism |
| SASL_SSL | `SASL_SSL.json` | username, password, mechanism, ca |
| SSL with mutual TLS | `SSL.json` | certificate, key, ca |

Use PEM text for the trust chain, client certificate and client private key. A CA certificate alone cannot identify a client. Never provide a CA private key. Missing identities leave the affected listener unverified. TLS hostname checks stay enabled. Each listener has a different topic and 100 records with unique run data. The check compares acknowledgments, partition, offsets and contents. Results apply only to the tested network.

Run these commands from the wizard directory. Use the recorded run ID for status, retry or cleanup. Retry uses the recorded configuration and requires the previous cleanup to be complete. Start a new check after changing client references.

```bash
python3 setup.py --verify-from ./my-deployment
python3 setup.py --verify-from ./my-deployment --verification-action status --run-id RUN_ID
python3 setup.py --verify-from ./my-deployment --verification-action retry --run-id RUN_ID
python3 setup.py --verify-from ./my-deployment --verification-action cleanup --run-id RUN_ID
```

Check `terraform/verification-runs/RUN_ID/report.json` for readiness, each listener and cleanup. Client cleanup never removes the formal cluster. If a topic ID, Job UID or instance ID cannot be verified, stop and reconcile the receipt with the operator. Do not delete by name or prefix. Incomplete cleanup can leave billable resources.

## Remove a wizard deployment

### Removal safeguards

Resolve pending verification cleanup first. For wizard-managed Terraform deployments, run `.venv/bin/python setup.py --cleanup-from ./my-deployment` from the wizard installation directory. Review the remaining items and confirm once. Append `--preview` only to view the scope without deleting. Check owners, the saved plans and backups. The review covers only this run. The wizard rechecks plan hashes, state and dependencies before applying each approved plan. Keep the original directory on failure. Retry only after resolving the reported issue. Never repeat an uncertain apply. Legacy operator hooks, independent Terraform handoffs and external infrastructure remain with their original lifecycle owners.

The wizard retains S3, shared resources and local keys. Removal of a dedicated private zone is deferred until consumers are gone. A cluster can leave private broker A records behind. Only exact records in the review are eligible. The wizard requires the original cluster and dedicated role records, matching CloudTrail writes by the same role ID, a single VPC, an unchanged zone owner and unused addresses. It rechecks the records before deletion. Terraform imports only those records with a no-change plan under the private DNS control directory. A second saved plan may only delete them. The zone itself stays in its original state. No force deletion is allowed.

For this exceptional cleanup the operator needs existing CloudTrail event lookup, EC2 network interface read access and Route 53 record deletion rights. Installation does not grant them. Missing evidence, incomplete history, ownership conflicts, in-use addresses or additional records block removal. Ask the DNS owner to check these dependencies. Preserve the directory including the private state, journals and plans. Check retained volumes, buckets and charges separately.
