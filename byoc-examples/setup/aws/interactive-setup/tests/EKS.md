---
last_updated: 2026-11-27
---

# Existing EKS and managed node group

Run this case on a test EKS with Kubernetes API access, a system node for
Console, and a managed data-plane node group spanning three AZs. The selected
private subnets need an S3 Gateway Endpoint and outbound access. Check EBS and
EFS CSI, the AWS Load Balancer Controller, and the cluster's IRSA provider.
Use a Home environment in the same region with an active UsageBased subscription.

1. Start `setup.py` with a new output directory. Select a new Console, EKS
   data plane, three AZs and three nodes. Choose FILE_SYSTEM with EFS, private DNS
   and SASL_PLAINTEXT. Use CMP-managed S3 and EFS security groups.
2. Select the existing EKS and managed node group. Verify the guide reads the
   group's configured instance type and uses it for the Kafka request. A mixed
   group offers only supported types from that group. Use default node-group scheduling. Reuse the
   compute subnets for EFS mount targets and Kafka NLB. Use a run-specific private
   hosted zone and data-plane namespace.
3. Select EKS for the new Console and reuse the same cluster. Select the
   system-node subnet. Run both generated evidence collection commands.
4. Select IRSA for both workloads. Use the generated preparation, IAM binding,
   EKS Access Entry and authorization scripts. Save the generated bundle.
5. Execute `install-console-eks.sh` and verify the StatefulSet, Pod readiness
   and Bound gp3 PVC. Run `bash access-console.sh 18081` if port 8080 is in use.
6. Verify Console system initialization, the environment's fresh Ops Bucket
   metadata, and the UsageBased subscription. Run `generate-curl.sh` with the
   reachable Console URL and execute the generated `create-cluster.sh` once.
7. Verify the CMP creation receipt and wait for Running. Confirm scheduling
   on the selected node group, three distinct AZs, EFS mount targets and
   healthy private Kafka endpoints. Record the cluster ID and any blocked stage.
8. Preview and run the generated cleanup using the same receipt. Preserve
   the preexisting EKS, node group, network and storage drivers. Clear only the
   namespaces, IAM roles, test zone and retained volumes owned by the run before
   installing another Console.

Offline coverage is `test_complete.py`, including the three-AZ EFS story,
Helm rendering, readiness and alternate Console port generation. The
2026-11-23 cloud run reached Running with Console 8.4.13 and AutoMQ 5.5.9.
It verified three EFS mounts and a Kafka write/read round trip.

Offline capacity cases also check types from launch templates, unsupported
managed groups, and the Karpenter path. For Karpenter, collect the EKS results,
select the NodePool, and verify that its requirements narrow the supported
types. Supply the scheduling file and verify `scheduleSpec` pins the selected
NodePool alongside the instance type in `nodeConfig.instanceTypes`.

## Verify browser access from the operator’s computer

Run this check for both a private HTTPS entry and temporary local forwarding.
For HTTPS, use a test DNS name covered by an issued ACM certificate and allow
only the test office or VPN network. Wait for the Ingress to report an ALB
hostname, configure the DNS record and use the operator’s normal browser.

1. Run `setup.py --open-console-from /path/to/output` on the browser’s
   computer. Check that the login page renders, including its scripts and styles.
2. Sign in as the test administrator, change the initial password in the
   browser, and open the cluster whose ID matches the creation receipt. Confirm
   the check in the wizard and verify that it records the matching cluster ID.
3. Close the setup terminal. Reopen the fixed HTTPS address directly. For
   temporary forwarding, run the saved command again and check the cluster list.
4. Repeat without the VPN or block a frontend asset. Check that the guide
   reports which request failed, offers recovery steps and keeps browser
   verification separate from the Kafka creation result.

## Release case with all compatible features enabled

Use the same existing EKS and three-AZ managed node group. Install a new Helm
Console and select EKS Pod Identity for both Console and the data plane. Use
three-AZ EFS and Private DNS with a server certificate, key and CA trust bundle.
Enable plaintext and TLS with SASL, anonymous and mTLS. Enable Schema Registry
and select an existing AMP workspace for Prometheus Remote Write.

1. Run the installation and create flow above. Verify the AWS STS identity
   from both the Console and a Kafka Pod. Match each assumed role to the one
   selected in the bundle and verify CMP reaches Running.
2. Verify three ready Kafka Pods on the selected node group, one per AZ, and
   check both the AWS EFS mount target state and the NFSv4 mount in each Pod.
3. From a client with access to the private NLB and hosted zone, produce and
   consume a distinct message on each listener using the same endpoint for
   each pair. Create a test topic and a SCRAM-SHA-512 user. Grant topic
   produce and consume permissions to the SCRAM user and client certificate
   principal. Verify the server hostname against the supplied CA on TLS ports.

   | Kafka port | Client configuration |
   | --- | --- |
   | 9092 | `PLAINTEXT`, anonymous |
   | 9102 | `SASL_PLAINTEXT`, SCRAM-SHA-512 |
   | 9112 | `SASL_SSL`, SCRAM-SHA-512 and server certificate verification |
   | 9122 | `SSL`, server certificate verification and a client certificate |

4. Attempt a TLS connection to port 9122 with the CA and without a client
   certificate. Require rejection by the broker for the missing certificate.
5. Fetch the Schema Registry endpoint from CMP and register and read back a
   test Avro schema. Query the AMP workspace for a metric bearing a run-specific
   label configured in Remote Write.
6. Preview and apply `cleanup.sh` from the original bundle. Reclaim resources
   created specifically for the case and confirm the existing EKS and its node
   groups are still active and ready.

The 2026-11-23 AWS run used Console 8.4.13 and AutoMQ 5.5.9. CMP reached
Running for `kf-p6oasjyc528yzxr8`. All four Kafka round trips, mTLS
rejection without a client certificate, schema readback, AMP ingestion,
three AZs of EFS mounts, and both Pod Identity roles were verified.
The bundle deleted the AutoMQ instance and Helm release. Cleanup checks
found one remaining broker A record, which was removed from the run-owned
hosted zone. Both supplied node groups remained active with four ready nodes.
Repeat the affected cloud path when changes touch scheduling, identity,
storage, DNS, or metrics.
