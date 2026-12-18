"""Option details for AWS workload configuration and deployment."""

GUIDES = {
    "How do you want to use this Terraform bundle?": (
        "", {
            "export": ("Choose this for an offline review or an administrator handoff.", "No deployment plan will run."),
            "local": ("Choose this when this machine can reach the target and you have deployment permissions.",
                      "Review the deployment scope next. Selecting this option does not authorize any changes."),
        }),
    "How should the wizard access Kafka for verification?": (
        "", {
            "verify": ("Use a dedicated identity that already has test access.",
                       "The wizard will not create users or change ACLs."),
            "temporary": ("Choose this if you can authorize temporary test access in Console.",
                          "Grant access only from Console to one test topic per listener. Remove these topics and grants afterward."),
        }),
    "Check Kafka reads and writes?": (
        "", {
            "verify": ("Choose this to check that clients can write and read messages on each selected listener.",
                       "Use an approved test identity for each listener. The wizard removes temporary resources after testing."),
            "skip": ("Choose this if test access or the client network is not ready. Run --verify-from later.",
                     "Skip client checks. No test client, test topic or verification permissions are needed."),
        }),
    "How do you want to run this deployment?": (
        "",
        {
            "export": (
                'Choose this to deploy later or hand the files to an administrator. You do not need deployment permissions to save them.',
                'Keep the deployment folder. Its README lists the commands and AWS and Kubernetes permissions the operator needs.',
            ),
            "install": (
                "Choose this from a machine that can reach EKS and has the AWS and Kubernetes permissions in the deployment folder.",
                "Review the target and the changes, then confirm before the wizard installs Kafka with Helm.",
            ),
        },
    ),
    "Continue the saved Kafka deployment": (
        "The wizard reads the Helm release and recommends the next step for this deployment.",
        {
            "done": (
                "Choose this to leave after viewing the address from the saved verification.",
                "The wizard exits without running another Kafka test.",
            ),
            "install": (
                "Choose this to install Kafka or retry a failed Helm installation.",
                "The wizard shows the changes for confirmation and checks the Helm release again before applying them.",
            ),
            "verify": (
                "Choose this when Helm already installed the reviewed Kafka release.",
                "The wizard uses the installed Kafka release and runs a temporary Job in EKS to test writing and reading messages.",
            ),
            "complete_access": (
                "Choose this when Kafka is installed and the Service for internal access is missing.",
                "After confirmation, the wizard creates the missing Service and verifies Kafka using the installed release.",
            ),
            "check": (
                "Choose this after resolving an access problem or while waiting for a Helm operation to finish.",
                "The wizard checks the state again without changing AWS or Kubernetes resources.",
            ),
            "commands": (
                "Choose this to check the deployment from a machine that can reach EKS.",
                "The wizard shows ready-to-copy commands for the AWS account, EKS cluster and Helm release in this deployment.",
            ),
            "export": (
                "Choose this to stop here or have a colleague continue the deployment.",
                "Keep the original folder. The wizard shows the command to continue from it.",
            ),
        },
    ),
    "How should you prepare the Kafka service account?": (
        "",
        {
            "create": (
                "Choose this when the administrator installing Kafka can let Helm create the dedicated service account.",
                "The generated README explains how to connect the AWS role. The wizard checks the reviewed binding at deployment.",
            ),
            "existing": (
                "Choose this if the account already exists or your EKS administrator creates service accounts.",
                "Preview the service account YAML and role binding steps. The deployment folder includes both, with the target cluster and namespace already filled in.",
            ),
        },
    ),
    "EFS source for the Kafka WAL": (
        "",
        {
            "create": (
                "Choose this when Kafka needs a new dedicated EFS file system and the deployer can create it.",
                "The wizard prepares the file system, access point and mount targets during deployment.",
            ),
            "existing": (
                "Choose this when your AWS team provides a Regional EFS file system and a dedicated access point.",
                "The wizard verifies the file system, access point and mount targets. If you lack read access, it shows commands for your AWS team to run.",
            ),
        },
    ),
    "Existing EKS cluster": (
        "Choose an ACTIVE cluster in this Region. Direct Helm and supported same-cluster Console images also accept CONFIG_MAP. Older Console releases need EKS access entries.",
        {},
    ),
    "Choose where Kafka gets its nodes": (
        "Choose how the EKS cluster supplies worker nodes for Kafka.",
        {
            "managed": (
                "Choose this when an AWS managed node group covers the Kafka subnets and can supply the required worker capacity.",
                "Kafka uses the selected group as its capacity target. In manual mode, verify the group’s instance types, subnet coverage and scaling limit.",
            ),
            "karpenter": (
                "Choose this when the EKS team uses Karpenter and has a NodePool whose node and subnet requirements can support Kafka.",
                "Kafka is pinned to the selected NodePool. Automatic mode uses its configuration to narrow the list of instance types.",
            ),
        },
    ),
    "Select the managed node group for Kafka": (
        "Select an ACTIVE node group that covers the Kafka subnets. Compare its instance types and scaling limit with the Kafka capacity plan. Use the creation command if no existing group fits.",
        {},
    ),
    "Karpenter NodePool": (
        "Choose the NodePool that should run Kafka. Check that its requirements allow a supported instance type and that its EC2NodeClass can launch workers in the Kafka subnets.",
        {},
    ),
    "Instance type for the new node group": (
        "Compare instance size and planned Kafka node count before generating the node group creation command. The choice only prepares a command.",
        {},
    ),
    "Supported instance types in this node group": (
        "Choose a type already configured in the managed node group. Compare the planned Kafka node count with the group’s scaling limit.",
        {},
    ),
    "Instance types matching the checked NodePool requirements": (
        "Choose a supported type allowed by the NodePool requirements. Check the sizing estimate and confirm your AWS capacity and subnet availability with the EKS team.",
        {},
    ),
    "Scheduling": (
        "Choose how Kafka Pods select EKS nodes and handle taints on those nodes.",
        {
            "default": (
                "Use this when the selected node group or NodePool can run Kafka without extra scheduling rules.",
                "The wizard pins Kafka to the selected capacity. For managed groups it also uses the taints returned by AWS discovery, if available.",
            ),
            "file": (
                "Use a file when the EKS team requires specific node affinity or tolerations for Kafka.",
                "The wizard reads YAML or JSON and checks the rules against the selected capacity and instance type. When EKS results are available, it also compares them with the node snapshot.",
            ),
        },
    ),
    "Check the file against EKS nodes": (
        "The scheduling file has passed local validation. Choose whether to compare it with a snapshot of the EKS nodes.",
        {
            "config": (
                "Choose this when you do not have an EKS results file and can verify the node labels and taints with your EKS team.",
                "The wizard continues using the configuration checks and your selected capacity.",
            ),
            "import": (
                "Choose this when you have a recent automq-eks-evidence.json collected from the Kafka EKS cluster.",
                "The wizard checks the file belongs to the selected cluster and compares the scheduling rules with the node snapshot.",
            ),
        },
    ),
    "Kafka NLB subnets": (
        "Pick where the Kafka network load balancer will place its interfaces. You need one subnet per Kafka Availability Zone, with at least eight free IPv4 addresses in each.",
        {
            "reuse": (
                "Choose this when your Kafka compute subnets have enough free IP addresses and are approved for the load balancer.",
                "The load balancer and Kafka compute resources use the same set of subnets.",
            ),
            "select": (
                "Choose this when the network team uses dedicated load-balancer subnets or compute subnets do not have enough free IP addresses.",
                "You select one existing load-balancer subnet for each Kafka Availability Zone. Kafka workers keep their selected compute subnets.",
            ),
        },
    ),
    "NLB subnets": (
        "Select one load balancer subnet in each Kafka Availability Zone. Use subnets with at least eight free IPv4 addresses.",
        {},
    ),
    "How do you want to collect EKS check results?": (
        "The collector reads nodes and add-ons from the selected EKS cluster. The results file lets the wizard use those checks across machines.",
        {
            "local": (
                "Choose this if this machine has AWS CLI, kubectl and Python, can reach the EKS API and can read the resources used by the checks.",
                "The wizard runs the read-only collector here and saves and checks the results file in this deployment directory.",
            ),
            "copy": (
                "Choose this if another machine or an EKS administrator can reach the cluster and run the collector.",
                "The wizard shows the command to send to that operator. Bring back the generated JSON file and select Import.",
            ),
            "import": (
                "Choose this when you have the results JSON from the selected EKS cluster.",
                "The wizard validates the file and uses its results for this step.",
            ),
            "details": (
                "Choose this after a failed check if you need the command or error details to diagnose it.",
                "The wizard displays read-only diagnostics and returns to the same choices.",
            ),
        },
    ),
    "Console EKS workload subnets": (
        "Choose subnets used by the selected EKS cluster where an eligible Console node has at least 2 vCPUs and 8 GiB free.",
        {
            "reuse": (
                "Choose this if the Kafka subnets also have a worker eligible to run Console with the required free capacity.",
                "The wizard uses the selected Kafka subnets when checking Console workload placement.",
            ),
            "select": (
                "Choose this if Console should use a different set of subnets in the same cluster or the Kafka subnets have insufficient capacity.",
                "You enter the other EKS workload subnets and verify Console worker capacity there.",
            ),
        },
    ),
    "AWS workload identity": (
        "Choose how this Kubernetes service account assumes its AWS IAM role. Ask your EKS team which mechanism is enabled for the selected cluster.",
        {
            "pod": (
                "Choose this when your EKS team uses Pod Identity and the nodes running this workload support the Pod Identity Agent.",
                "Deployment preparation checks the agent, can install the managed add-on if missing, and links the service account to the IAM role in EKS.",
            ),
            "irsa": (
                "Choose this when your EKS team uses IRSA and allows IAM to trust the cluster’s OIDC provider.",
                "Deployment preparation checks the IAM OIDC provider, uses eksctl to associate it if missing, and annotates the service account with the IAM role ARN.",
            ),
        },
    ),
    "IAM Role": (
        "Choose a role whose trust matches the service account and workload identity method. If your team has no compatible role, add a dedicated role to deployment preparation for an IAM administrator to create.",
        {},
    ),
    "Kafka cluster IAM role": (
        "Choose the IAM role that lets Kafka access its data bucket.",
        {
            "new": (
                "Choose a dedicated role if you have no existing role for this Kafka service account.",
                "The wizard adds the role and its workload trust to the deployment preparation plan.",
            ),
            "existing": (
                "Choose this if the IAM team already provided a role that trusts this Kafka service account.",
                "Enter its ARN, full trust policy and attached managed policies. Deployment preparation compares the trust before attaching any policies.",
            ),
        },
    ),
    "Console IAM role": (
        "Choose the IAM role Console will use to manage the resources needed for Kafka. Kafka and Console on EKS use separate roles.",
        {
            "new": (
                "Choose a dedicated role if you have no compatible role for the Console service account.",
                "The wizard adds the role and its workload trust to the deployment preparation plan.",
            ),
            "existing": (
                "Choose this if the IAM team already provided a role for the Console service account in this cluster.",
                "Enter its ARN, full trust policy and attached managed policies. Deployment preparation compares the trust before attaching any policies.",
            ),
        },
    ),
    "How should {0} get its IAM role?": (
        "",
        {
            "terraform": (
                "Choose this for a new deployment that needs a dedicated runtime role.",
                "Review the runtime policies and exact names before applying. Never import a matching name. Remove these identities only after removing the services that use them.",
            ),
            "new": (
                "Choose this for a new deployment that needs a dedicated runtime role.",
                "An administrator can prepare the proposed names and permissions separately.",
            ),
            "existing": (
                "Choose this if your IAM team has already provided an EC2 role and instance profile for this workload.",
                "Select the role from AWS or enter its details if needed. The wizard includes the required runtime policies in the deployment plan.",
            ),
        },
    ),
    "Review network requirements": (
        "Review whether Console and Kafka can reach S3 and the AWS APIs they use. The wizard checks AWS configuration and records findings in the deployment folder.",
        {
            "local": (
                "Choose this if the AWS identity on this machine can change the S3 gateway endpoint for these route tables.",
                "The wizard previews the changes, applies them after you confirm, and continues once the network checks pass.",
            ),
            "manual": (
                "Choose this if you want to make the changes yourself or need your network team to apply them.",
                "The wizard shows the script to repair S3 routing. Run it and then choose Recheck network.",
            ),
        },
    ),
    "Who will prepare the deployment?": (
        "The preparation script checks and configures the IAM roles, policies and workload bindings in the reviewed deployment plan. Choose who has the access to apply it.",
        {
            "repair": (
                "Choose this to review the changes this machine can make for the problems found during preparation.",
                "The wizard checks the current settings and shows the proposed changes together. You can review their effects before deciding whether to apply them.",
            ),
            "handoff": (
                "Choose this when an administrator has the AWS or EKS access needed for preparation.",
                "Send the preparation directory and command. Ask the administrator to return preparation-result.json after the script succeeds, then import that file here.",
            ),
            "local": (
                "Choose this when the AWS identity and any EKS access on this machine can configure all permissions shown in the preparation README.",
                "The wizard runs the preparation script from this machine against the target AWS account and, for EKS, the cluster. It checks existing resources and applies what is missing.",
            ),
            "import": (
                "Choose this when the administrator returned a preparation-result.json from the same reviewed plan.",
                "The wizard matches the result to this deployment plan before continuing.",
            ),
            "later": (
                "Choose this when you need time to get permission or coordinate with the administrator.",
                "The wizard saves the deployment folder and prints the resume command.",
            ),
            "details": (
                "Choose this after a failed preparation to find what access or checks need attention.",
                "For EKS connectivity failures, the wizard shows read-only commands for the selected cluster and explains how to interpret the results before retrying.",
            ),
        },
    ),
    "Apply the proposed repairs and retry deployment preparation?": (
        "Review the affected EKS cluster and each proposed change before you continue.",
        {
            "apply": (
                "Choose this when the AWS account and EKS cluster match your deployment and you can authorize every change in the preview.",
                "The wizard applies the approved changes and automatically retries preparation from this machine using the reviewed plan.",
            ),
            "cancel": (
                "Choose this if a change needs approval from your EKS administrator or you want to review the diagnostics first.",
                "The wizard returns to the preparation menu. You can inspect the diagnostics or hand the preparation files to an administrator.",
            ),
        },
    ),
    "How will you install AutoMQ Console?": (
        "Choose who will run the installer for this new Console on the deployment target.",
        {
            "local": (
                "Choose this when this machine can reach and modify the target EKS cluster, or can run the EC2 installer with AWS and SSH access.",
                "The wizard runs Helm or the EC2 installer from this machine. Console runs in the target EKS cluster or on the target EC2 instance.",
            ),
            "handoff": (
                "Choose this if a colleague has the tools, network access and permissions to install Console on the target.",
                "The wizard packages the installation files and shows the command to send with them. After your colleague runs the installer, you can review the checks for this installation.",
            ),
            "installed": (
                "Choose this after your colleague has run the installer from the package you sent for this deployment.",
                "The wizard shows the target and the checks to review with your colleague. You decide whether the installation is ready for Kafka setup.",
            ),
            "later": (
                "Choose this if you need to pause before installing Console or before its installation is confirmed.",
                "The wizard preserves the reviewed deployment files and prints the resume command.",
            ),
            "details": (
                "Choose this after an installation failure to see the checks for the selected target.",
                "The wizard shows the diagnostics to review before retrying or asking an operator to help.",
            ),
        },
    ),
    "Has your colleague verified this Console installation?": (
        "Confirm that the Console installed from this package is running on the target shown in the wizard.",
        {
            "back": (
                "Choose this while the installation is in progress or if your colleague found a different Console on the target.",
                "The wizard returns to the installation menu. You can save your progress there while you wait for verification.",
            ),
            "verified": (
                "Choose this when your colleague has checked the Console installed from this package and the checks for the displayed target have passed.",
                "The wizard accepts your confirmation and continues to Kafka setup. Keep the installation receipt with this deployment for cleanup.",
            ),
        },
    ),
    "When should the name {0} be checked?": (
        "The name check helps avoid reusing an IAM role that belongs to another workload.",
        {
            "later": (
                "Choose this when you have not checked the name with the target AWS account, or you do not have permission to check IAM.",
                "Deployment preparation checks the name and creates the role and trust policy if the name is available.",
            ),
            "verified": (
                "Choose this after confirming in the target account that no role uses this name.",
                "The wizard records your confirmation. Deployment preparation still checks the name before creating the role.",
            ),
            "existing": (
                "Choose this if there is already a dedicated role for this workload with the right trust policy.",
                "The wizard asks for the role ARN and the trust policy to use.",
            ),
        },
    ),
    "How will you create Kafka cluster {0}?": (
        "Console receives the signed request and creates Kafka in the selected AWS environment.",
        {
            "local": (
                "Choose this when this machine can reach the Console API, directly or through the supported EKS connection.",
                "The wizard signs and sends the request from this machine, then follows cluster creation and verifies Kafka connectivity.",
            ),
            "handoff": (
                "Choose this when a colleague can run the command from a machine that reaches Console.",
                "The wizard generates a signed folder and a submission command. Your colleague runs it and returns the response file for the wizard to follow the cluster.",
            ),
            "later": (
                "Choose this if Console, its subscription or the submitting machine is still being prepared.",
                "The wizard saves your progress and prints the resume command.",
            ),
        },
    ),
    "Connect to AutoMQ Console": (
        "Choose how the machine submitting the request will reach Console on the selected EKS cluster.",
        {
            "tunnel": (
                "Choose this when the submitting machine has AWS CLI, kubectl, EKS API connectivity and permission to forward ports.",
                "The wizard or handoff command opens a temporary connection to the Console service in EKS.",
            ),
            "url": (
                "Choose this when you already have a Console address reachable from the machine that will submit the request.",
                "The signed request uses the address you provide. A loopback address works on the machine where its tunnel is open.",
            ),
        },
    ),
    "After checking Console and the subscription, choose the next action": (
        "Confirm Console is initialized and its subscription can create the specified Kafka cluster before proceeding.",
        {
            "go": (
                "Choose this when the Console, AWS deployment target and subscription match the reviewed configuration.",
                "Local execution sends the request. Handoff generates the signed folder and shows the command to run on the submitting machine.",
            ),
            "copy": (
                "Choose this when you will send the signed folder and want to paste the command into a message.",
                "The wizard generates the folder, tries to copy the command to your clipboard, and displays the command for manual copying if needed.",
            ),
            "later": (
                "Choose this if you are still checking access, initialization or subscription status.",
                "The wizard saves your progress and prints the resume command.",
            ),
        },
    ),
    "After your colleague submits the request": (
        "Bring the response file back to the signed folder so the wizard can track the submitted cluster.",
        {
            "wait": (
                "Choose this if you can stay in the wizard while your colleague runs the command and returns the receipt.",
                "The wizard waits for the returned file and uses it to track creation and verify Kafka connectivity.",
            ),
            "later": (
                "Choose this if your colleague will run the command or return the receipt later.",
                "The wizard saves your progress and prints the resume command.",
            ),
        },
    ),
    "Has the previous submission been ruled out?": (
        "An earlier signed bundle may still be in use. Check Console and confirm with everyone who received that copy before asking the wizard to sign again.",
        {
            "wait": (
                "Choose this when the request might already have been sent or the response file is on its way.",
                "The wizard waits for and checks the receipt from the earlier signed folder.",
            ),
            "later": (
                "Choose this while the previous request status is still uncertain and you need to stop for now.",
                "The wizard preserves the signed folder and prints the resume command.",
            ),
            "unused": (
                "Choose this only after you checked Console for the cluster and confirmed that everyone stopped using the earlier signed copy.",
                "The wizard lets you prepare a fresh signed folder and proceed to submission confirmation.",
            ),
        },
    ),
    "Where will you verify Kafka connectivity?": (
        "Kafka is running. Choose where to check whether a Kafka client can use the private listener.",
        {
            "check": (
                "Choose this when this machine can use kubectl to create a Job and read its logs in the Kafka EKS namespace.",
                "A temporary EKS Job attempts to reach the plaintext listener and verify its Kafka cluster ID. The result applies to that EKS network.",
            ),
            "save": (
                "Choose this when your application connects from a different network or your team will run the client test later.",
                "The wizard saves the Kafka addresses for testing from your application network.",
            ),
        },
    ),
    "Check Console in your browser": (
        "Use the browser to confirm the expected Kafka cluster is listed in this Console.",
        {
            "seen": (
                "Choose this when you can see the Kafka cluster with the expected name and ID after signing in.",
                "The wizard saves your browser verification for this cluster.",
            ),
            "retry": (
                "Choose this when the Console connection stopped or you need to check the login page again.",
                "The wizard reconnects and verifies the login page and its assets again.",
            ),
            "leave": (
                "Choose this if you will complete the browser check later.",
                "The wizard exits the browser check. If it opened a temporary connection, you can close it and use the same command later.",
            ),
        },
    ),
    "How do you want to continue?": (
        "Select the action that matches how you can reach Console now.",
        {
            "open": (
                "Choose this when you want to sign in and optionally verify the new cluster in the browser.",
                "The wizard checks the Console login page and opens it in your browser when available.",
            ),
            "later": (
                "Choose this if now is not a good time to check Console in the browser.",
                "The wizard ends this run. Use the saved Console access command to do the browser check later.",
            ),
            "leave": (
                "Choose this if you need to resolve Console access before trying again.",
                "The wizard exits the browser check so you can try again later.",
            ),
            "retry": (
                "Choose this after you have corrected the connection problem or when you want to check whether it was temporary.",
                "The wizard retries the current connection and checks the login page.",
            ),
            "url": (
                "Choose this when a Console operator has given you a working HTTPS address for this machine.",
                "Enter that address and the wizard checks the login page there.",
            ),
        },
    ),
}
