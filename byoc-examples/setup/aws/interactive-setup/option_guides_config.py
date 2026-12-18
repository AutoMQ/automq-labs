"""Option guidance for the wizard’s configuration menus."""

GUIDES = {
    'Customize resources': (
        'Review your changes in the summary before saving.',
        {
            'schema': (
                'Enable this if your applications use Schema Registry.',
                'For EC2, check TCP 8081 access from your Kafka client networks.',
            ),
            'metrics_mode': (
                'Select an existing AMP workspace or a Prometheus Remote Write destination.',
                'Choose the authentication method your monitoring service requires.',
            ),
            'custom_tags': (
                'Add tags required by your team before exporting the Kafka configuration.',
                'Removing custom tags keeps the tags used to identify resources owned by this deployment.',
            ),
            'cancel': ('Return without making a change.', ''),
        },
    ),
    'How should the deployment resources be prepared?': (
        'This choice does not authorize deployment.',
        {
            'create': (
                'Choose this for a new environment without dedicated resources.',
                'Review the names and costs before saving. Terraform creates resources only after deployment approval.',
            ),
            'reuse': (
                'Choose this when your team has prepared the resources.',
                'Choose each resource from a list or enter its identifier. Terraform leaves these resources in place on uninstall.',
            ),
        },
    ),
    'How should Kafka get its AWS role?': (
        'Kafka uses an IAM role to access the two S3 buckets selected for this deployment.',
        {
            'create': (
                'Choose this if your team has no dedicated Kafka role. The wizard creates a role limited to the reviewed service account and buckets.',
                'The wizard saves the commands and policies so you can ask an AWS administrator to prepare the role separately.',
            ),
            'list': (
                'Choose this to find a role with matching trust for the Kafka service account. Ask the role owner to confirm that it can access both S3 buckets.',
                '',
            ),
            'manual': (
                'Choose this if you already know the role ARN or your AWS identity cannot list roles. The wizard provides a check you can hand to an IAM administrator.',
                '',
            ),
        },
    ),
    'How should the wizard find the existing EFS?': (
        '',
        {
            'list': (
                'The wizard looks for encrypted Regional file systems with enough provisioned throughput, mount targets in the selected VPC and zones, and a compatible access point.',
                '',
            ),
            'manual': (
                'Use the file system and access point IDs from your storage administrator. The wizard verifies them if it has read permissions.',
                '',
            ),
        },
    ),
    'How should Kafka’s client security files be prepared?': (
        '',
        {
            'auto': (
                'Choose this for a disposable SASL with TLS test inside EKS using Chart 5.5.16.',
                'Helm creates test credentials and the wizard prepares a client Secret. Do not use this option for production or NLB access.',
            ),
            'prepare': (
                'Choose this when your Kubernetes Secrets are still pending. The wizard gives you copyable commands using the selected namespace and file names.',
                '',
            ),
            'existing': (
                'Choose this when the Secrets already exist. Enter the names so the wizard can check the required keys. You can hand the checks to your EKS administrator.',
                '',
            ),
        },
    ),
    'How should Kafka’s metadata disk be configured?': (
        'Choose a storage class that EKS can use to create the Kafka metadata disks.',
        {
            'create': (
                'Choose this when you need a dedicated encrypted gp3 configuration and the EBS CSI driver is available.',
                'After you confirm deployment, the wizard creates a storage class for Kafka. You can give the configuration and command to an EKS administrator.',
            ),
            'manual': (
                'Choose this if you already know the storage class name or need an EKS administrator to verify it.',
                'With read access the wizard verifies the name. Otherwise it provides the command and the expected result.',
            ),
        },
    ),
    'How should Kafka’s S3 buckets be prepared?': (
        '',
        {
            'create': (
                'Choose this if you need two buckets reserved for this Kafka deployment.',
                'The wizard creates them after deployment confirmation. You can also give the generated commands to an AWS administrator.',
            ),
            'existing': (
                'Choose this when the current AWS identity can list buckets and your team already has dedicated buckets.',
                'The wizard lists available names and verifies the selected buckets against the deployment account and Region.',
            ),
            'manual': (
                'Choose this when you know the dedicated bucket names or need an administrator to verify them.',
                'The wizard gives you commands to verify the buckets and saves those commands with the deployment files.',
            ),
        },
    ),
    'How should Console get its security group?': (
        '',
        {
            'create': ('Choose this if you need a dedicated security group for this installation.', 'Terraform creates only the group for your final access method. For a public trial, only the approved IPv4 address can reach SSH and the web page.',),
            'existing': ('Choose this if your AWS team already has a Console management security group.', 'Use the group that allows the management source to access SSH and the Console web interface.',),
        },
    ),
    'How will you prepare the Console security group?': (
        '',
        {
            'existing': (
                'Choose this if your AWS team already has a Console management security group.',
                'Use the group that allows the management source to access SSH and the Console web interface.',
            ),
            'create': (
                'Choose this if you need a dedicated security group for this installation.',
                'At installation, the wizard creates the group and adds the planned inbound rules.',
            ),
        },
    ),
    'How will you open Console?': (
        '',
        {
            'public-ssh': (
                'Choose this for a short test from outside the VPC.',
                'The wizard assigns a public IPv4 address and allows SSH from one IPv4 address. The browser uses a local SSH tunnel.',
            ),
        },
    ),
    'Where should the EC2 Console run?': (
        '',
        {
            'reuse': (
                'Choose this for a straightforward deployment in the same VPC.',
                'Console uses the suggested Kafka subnet. One subnet is enough for both workloads when there are enough free IP addresses.',
            ),
            'separate': (
                'Choose this if your network team uses a dedicated subnet for management workloads.',
                'Select a subnet in the same VPC. The wizard checks endpoint access for it and the Kafka subnets.',
            ),
        },
    ),
    'How should the wizard get your AWS resources?': (
        '',
        {
            'automatic': (
                'Use discovery when your AWS CLI can read resources in the target account.',
                'The wizard checks the account and reads resource lists. Press i to review the policy first. Read access '
                'does not authorize deployment.',
            ),
            'manual': (
                'Use manual entry if you cannot give this machine access to AWS or Kubernetes.',
                'You can export Terraform inputs and IAM policies without the AWS CLI or kubectl. Ask an '
                'administrator to verify the values with the supplied commands.',
            ),
        },
    ),
    'How do you want to resolve the AWS check?': (
        '',
        {
            'retry': (
                'Choose this after correcting the reported problem.',
                'The wizard repeats the identity check before any other AWS reads.',
            ),
            'vpc': (
                'Use this if you know the VPC ID and IPv4 CIDR.',
                'Enter and verify the VPC details yourself. Discovery stays on for other resources.',
            ),
            'current': (
                'Choose this to continue with the access you already have.',
                'Where available, enter details manually. Other required checks still need read access.',
            ),
            'manual': (
                'Choose this if your organization cannot grant read access to the wizard.',
                'Enter and verify AWS resource values yourself for the rest of the configuration. You can still '
                'export the deployment files.',
            ),
        },
    ),
    'Discover existing Route 53 hosted zones': (
        'Use Route 53 discovery to look up existing hosted zones for Kafka DNS.',
        {
            'yes': (
                'Choose this if you want the wizard to look up or verify this resource using your AWS CLI identity.',
                'The wizard adds the relevant read actions to the policy for your administrator to review.',
            ),
            'no': (
                'Choose this if you do not need this lookup or prefer to provide the resource details yourself.',
                'The policy omits these reads. You can still configure the feature and provide or verify the resource '
                'details yourself when needed.',
            ),
        },
    ),
    'Discover existing S3 data buckets': (
        'Use S3 discovery to find an existing bucket for Kafka data and check its settings.',
        {
            'yes': (
                'Choose this if you want the wizard to look up or verify this resource using your AWS CLI identity.',
                'The wizard adds the relevant read actions to the policy for your administrator to review.',
            ),
            'no': (
                'Choose this if you do not need this lookup or prefer to provide the resource details yourself.',
                'The policy omits these reads. You can still configure the feature and provide or verify the resource '
                'details yourself when needed.',
            ),
        },
    ),
    'Discover Amazon Managed Service for Prometheus workspaces': (
        'Use workspace discovery if Kafka will export its metrics to Amazon Managed Service for Prometheus.',
        {
            'yes': (
                'Choose this if you want the wizard to look up or verify this resource using your AWS CLI identity.',
                'The wizard adds the relevant read actions to the policy for your administrator to review.',
            ),
            'no': (
                'Choose this if you do not need this lookup or prefer to provide the resource details yourself.',
                'The policy omits these reads. You can still configure the feature and provide or verify the resource '
                'details yourself when needed.',
            ),
        },
    ),
    'Check the ACM certificate for an internal Console load balancer': (
        'The certificate check is relevant when a new Console on EKS will use an internal HTTPS load balancer.',
        {
            'yes': (
                'Choose this if you want the wizard to look up or verify this resource using your AWS CLI identity.',
                'The wizard adds the relevant read actions to the policy for your administrator to review.',
            ),
            'no': (
                'Choose this if you do not need this lookup or prefer to provide the resource details yourself.',
                'The policy omits these reads. You can still configure the feature and provide or verify the resource '
                'details yourself when needed.',
            ),
        },
    ),
    'How do you want to deploy AutoMQ?': (
        '',
        {
            'new': (
                'Choose this for a new environment if you want to manage Kafka in a browser.',
                'Have the environment’s installation command ready. Console and Kafka will use the same '
                'platform.',
            ),
            'existing': (
                'Choose this if your team already manages clusters in the target environment through Console.',
                'Use that environment’s installation command to load its settings. You can add Kafka without '
                'installing another Console.',
            ),
            'software': (
                'Choose this if your team operates Kubernetes and Helm and wants to manage Kafka directly.',
                'You get Helm configuration for EKS. Your team manages upgrades, scaling, monitoring and '
                'access.',
            ),
        },
    ),
    'Console installation command': (
        '',
        {
            'keep': (
                'Choose this when the saved command still belongs to the AutoMQ Cloud environment you intend to use.',
                'The wizard reuses the saved settings and checks the subscription again.',
            ),
            'replace': (
                'Choose this if you switched environments or copied the wrong installation command earlier.',
                'The wizard lets you paste a new command in the hidden input field and reads its deployment settings '
                'after validation.',
            ),
        },
    ),
    'Choose the deployment platform for Kafka and Console': (
        '',
        {
            'IAAS': (
                'Choose EC2 if your team runs AutoMQ on virtual machines and wants to manage Kafka without an EKS '
                'cluster.',
                'The wizard prepares EC2 instance, subnet and security group choices. A new Console runs on an EC2 '
                'instance as well.',
            ),
            'K8S': (
                'Choose EKS when your team has an EKS cluster and can provide compatible nodes and workload '
                'permissions.',
                'Kafka runs as Kubernetes workloads. When you install a new Console, the wizard puts both workloads '
                'in the selected EKS cluster.',
            ),
        },
    ),
    'Choose the deployment platform for Kafka': (
        '',
        {
            'IAAS': (
                'Choose EC2 to run the new Kafka cluster on virtual machines.',
                'The wizard prepares the Kafka instance, subnet and security group settings for the existing Console.',
            ),
            'K8S': (
                'Choose EKS to run the new Kafka cluster as Kubernetes workloads.',
                'Select an EKS cluster with eligible nodes. The existing Console needs access to manage Kafka there.',
            ),
        },
    ),
    'Select VPC': (
        'Choose the VPC for Kafka. For EC2, counts include available subnets with a free IPv4 address. '
        'They do not guarantee enough IPs or network access. If you reuse Console, confirm it manages this VPC.',
        {},
    ),
    'How many availability zones should the Kafka cluster run in?': (
        '',
        {
            '1': (
                'Choose this for a trial or when the application can tolerate an interruption if the zone fails.',
                'All Kafka nodes use one availability zone. A problem in that zone can interrupt the whole cluster.',
            ),
            '3': (
                'Choose this when you want Kafka nodes spread across zones and have usable subnets in three zones.',
                'The wizard places nodes across three zones. With EBS WAL, a zone outage can still lose writes '
                'acknowledged before they reach S3.',
            ),
        },
    ),
    'How do you want to size Kafka?': (
        '',
        {
            'quick': (
                'Choose this for evaluation or when you want a three-node starting point and do not have workload '
                'figures yet.',
                'The wizard starts with three Kafka nodes. It may still ask for peak writes if your WAL file system '
                'needs throughput sizing.',
            ),
            'plan': (
                'Use workload sizing if you know your peak write and read rates. Count concurrent replay '
                'separately from normal reads.',
                'The wizard uses those rates, WAL and availability zones to calculate candidate instance types and '
                'node counts.',
            ),
        },
    ),
    'WAL storage': (
        '',
        {
            'EBSWAL': (
                'Choose this if you want a disk attached to each Kafka node for its write-ahead log and accept the '
                'zone-outage implications.',
                'Kafka writes its WAL to EBS. A zone outage can lose acknowledged writes that have yet to reach S3.',
            ),
            'S3WAL': (
                'Choose this if you want Kafka to store its write-ahead log directly in S3.',
                'The wizard uses S3 WAL for sizing and deployment. Kafka does not need a shared file system for the '
                'WAL.',
            ),
            'FSWAL': (
                'Choose this for a three-zone deployment if you want a shared file system for WAL and your peak write '
                'rate fits a supported file system.',
                'The wizard calculates file system throughput from peak writes. EKS uses EFS, while EC2 can also use '
                'FSx for NetApp ONTAP where offered.',
            ),
        },
    ),
    'Kafka WAL storage': (
        'The write-ahead log (WAL) stores writes before Kafka moves them to long-term storage.',
        {
            's3': (
                'Choose this if you want Kafka to store its write-ahead log directly in S3.',
                'Kafka does not need a shared file system for the WAL.',
            ),
            'ebs': (
                'Choose EBS for a single-zone deployment if you want a dedicated block storage disk on each Kafka node.',
                'Kafka writes the WAL to EBS and moves data to S3. An availability zone outage can cause loss of writes not yet stored in S3.',
            ),
            'efs': (
                'Choose EFS for a three-zone deployment if your peak write rate fits the supported EFS limit.',
                'The wizard calculates EFS throughput from your expected peak write rate.',
            ),
            'fsx': (
                'Choose FSx for NetApp ONTAP for a three-zone deployment if your workload fits one supported volume.',
                'The wizard calculates the required file system throughput from your expected peak write rate.',
            ),
        },
    ),
    'File system': (
        '',
        {
            'EFS_PROVISIONED': (
                'Choose EFS if your workload fits its write throughput limit and you want to use Amazon EFS for the '
                'Kafka log.',
                'The wizard sizes the provisioned throughput and asks for mount-target subnets. Console creates the '
                'file systems when it deploys Kafka.',
            ),
            'ONTAP_V2': (
                'Choose this on EC2 if your team uses FSx for NetApp ONTAP or your workload exceeds the EFS sizing '
                'limit.',
                'The wizard sizes the number of file systems and throughput. Console uses that plan when deploying '
                'Kafka.',
            ),
        },
    ),
    'EC2 purchase option': (
        '',
        {
            'ON_DEMAND': (
                'Choose this for trials or when your team has not approved a fixed term for Kafka compute.',
                'The deployment request uses on-demand EC2 and does not ask you to enter a term.',
            ),
            'RESERVED': (
                'Choose this when your team wants to specify a fixed term and has approved it.',
                'The next step asks for the term and records it in the Kafka deployment request.',
            ),
        },
    ),
    'Reserved term': (
        'Pick a term your team has approved for Kafka compute. The wizard saves it in the deployment request.',
        {},
    ),
    'Where do your Kafka clients connect from?': (
        '',
        {
            'vpc': (
                'Choose this when the client addresses all belong to the primary IPv4 range of the Kafka VPC.',
                'The wizard uses the full primary VPC CIDR as the Kafka client source in the security group rules.',
            ),
            'other': (
                'Choose this for clients from another VPC, a data center, or another range that brokers see as the '
                'connection source.',
                'Enter the IPv4 CIDRs the brokers will see. Verify that the client network can route to Kafka and '
                'resolve its domain names.',
            ),
        },
    ),
    'Kafka transport': (
        '',
        {
            'plaintext': (
                'Choose this for clients that need an unencrypted Kafka listener and whose network can carry that '
                'traffic under your policy.',
                'Kafka client traffic on this listener is unencrypted. Authentication can still be configured '
                'separately.',
            ),
            'tls': (
                'Choose this when Kafka traffic must be encrypted or clients will use certificates for '
                'authentication.',
                'Kafka provides a TLS listener. The DNS choice determines who supplies the server certificate.',
            ),
        },
    ),
    'Kafka authentication': (
        '',
        {
            'sasl': (
                'Choose this when Kafka clients can use a username and password.',
                'The wizard configures SASL listeners for the selected transports. Clients need the credentials to '
                'connect through those listeners.',
            ),
            'anonymous': (
                'Choose this only if clients on the allowed network should be able to connect without credentials.',
                'Clients that can reach the anonymous plaintext port can connect without authenticating.',
            ),
            'mtls': (
                'Choose this when your team can issue and rotate client certificates and their CA trust chain.',
                'The wizard asks for the client CA bundle. Kafka clients present a certificate over a TLS connection.',
            ),
        },
    ),
    'DNS mode': (
        '',
        {
            'private': (
                'Use a Route 53 private hosted zone if clients can resolve Kafka names through an associated '
                'VPC or private DNS forwarding.',
                'For Terraform, choose private DNS. For TLS, prepare a certificate and key for the Kafka '
                'domain.',
            ),
            'public': (
                'Public DNS requires outbound internet access from each Kafka subnet. AutoMQ Provider 0.4.10 '
                'does not support this option.',
                'AutoMQ manages the domain and Console requests the server certificate when TLS is enabled. Kafka '
                'connectivity still depends on routes and security rules.',
            ),
        },
    ),
    'How should Kafka get a private hosted zone?': (
        '',
        {
            'terraform': (
                'Choose this to keep Kafka records separate from other services.',
                'Terraform creates a billable private zone in the selected VPC after approval.',
            ),
            'reuse': (
                'Choose a zone your team manages in this VPC.',
                'Kafka needs permission to update records. Uninstall keeps the existing zone.',
            ),
        },
    ),
    'Select private hosted zone': (
        'Choose a private zone in the deployment account and associated with the selected VPC. For TLS, choose a name '
        'with at least two labels, such as kafka.example.internal. The wizard checks ownership, VPC association and '
        'whether AutoMQ already manages the zone.',
        {},
    ),
    'Create a Kafka private hosted zone': (
        '',
        {
            'create': (
                'Choose this if your current AWS identity can create and tag a private hosted zone in the target '
                'account.',
                'After confirmation, the wizard creates the zone in Route 53 and associates it with the selected VPC. '
                'If it already created the zone, it retries tagging the zone.',
            ),
            'copy': (
                'Choose this if a DNS administrator needs to make the change or your current AWS identity lacks write '
                'access.',
                'Share the generated command with the administrator. Refresh the list after they run it to choose the '
                'new zone.',
            ),
        },
    ),
    'TLS server certificate': (
        '',
        {
            'file': (
                'Choose this when your CA has already issued a PEM server certificate whose wildcard DNS name covers '
                'the Kafka broker names.',
                'The wizard asks for the certificate chain and its matching unencrypted PEM private key.',
            ),
            'test': (
                'Choose this for a short-lived trial without a certificate authority (CA) of your own.',
                'The wizard creates and checks the server certificate locally. For mTLS it also creates a separate client identity. Trust this CA only for testing.',
            ),
            'command': (
                'Choose this when you still need a certificate signing request to send to your CA.',
                'Run the generated script on this computer. Send only the CSR for signing, then return with the '
                'issued PEM chain and the matching private key.',
            ),
        },
    ),
    'Server CA': (
        '',
        {
            'skip': (
                'Choose this when clients already trust the server’s CA and you do not need the wizard to verify the '
                'chain with a separate bundle.',
                'The wizard continues without a CA upload. Kafka clients still need to trust the server certificate.',
            ),
            'file': (
                'Choose this when the server certificate uses a private CA or you want to verify the chain against '
                'your organization’s CA.',
                'Provide the PEM CA bundle so the wizard can verify the server chain. Clients also need that trust '
                'chain to connect.',
            ),
        },
    ),
    'Schema Registry': (
        '',
        {
            'off': (
                'Choose this when your applications already use a schema registry or do not need one.',
                'The deployment request leaves the AutoMQ Schema Registry disabled.',
            ),
            'on': (
                'Choose this when your Kafka applications need a registry for storing and looking up message schemas.',
                'The deployment request enables AutoMQ Schema Registry for this Kafka cluster.',
            ),
        },
    ),
    'Prometheus Remote Write': (
        '',
        {
            'off': (
                'Choose this if you do not need to send Kafka metrics to a Prometheus remote write endpoint.',
                'The wizard skips the endpoint and credential fields for metrics export.',
            ),
            'sigv4': (
                'Choose this if you send Kafka metrics to an Amazon Managed Service for Prometheus workspace.',
                'The wizard asks for the workspace and uses its remote write endpoint with AWS authentication.',
            ),
            'basic': (
                'Choose this if your metrics administrator supplies a username and password for the remote write '
                'endpoint.',
                'The wizard asks for the full write URL and a username and password that can write metrics.',
            ),
            'bearer': (
                'Choose this if your metrics administrator supplies a bearer token for the remote write endpoint.',
                'The wizard asks for the full write URL and a token that can write metrics.',
            ),
            'noauth': (
                'Choose this only when your metrics administrator confirms that the endpoint accepts unauthenticated '
                'writes from Kafka.',
                'Kafka sends metrics to the supplied URL without an authentication header.',
            ),
        },
    ),
    'AMP Workspace': (
        'Choose the workspace intended to receive Kafka metrics. Match the workspace ID and ARN. The wizard checks '
        'that the workspace is active and uses its endpoint for remote write.',
        {},
    ),
    'Data Bucket': (
        'This bucket stores Kafka data. If you bring your own bucket, choose one dedicated to Kafka in the deployment '
        'Region and confirm its lifecycle settings.',
        {
            'terraform': (
                'Choose this if you do not have a dedicated Kafka data bucket.',
                'Terraform blocks public access and enables S3 encryption. Uninstall keeps the bucket and its data.',
            ),
            'managed': (
                'Use this only if Console will manage the bucket. For Terraform on EC2, supply a dedicated Kafka bucket instead.',
                'Console creates the data bucket when it deploys Kafka. The preparation plan records the permissions '
                'for Console and Kafka.',
            ),
            'existing': (
                'Choose this when your team manages its own Kafka data bucket or has specific storage settings to '
                'control.',
                'Select or enter the name of a dedicated bucket in the deployment Region. Terraform leaves this bucket under its current ownership.',
            ),
        },
    ),
    'Security group preparation': (
        '',
        {
            'terraform': (
                'Use this to create a dedicated security group with the displayed rules in Terraform.',
                'Terraform creates the group only after you approve its plan. Use the same bundle for cleanup.',
            ),
            'managed': (
                'Use this only when Console can manage these rules. For Terraform on EC2, choose a verified group or use Terraform creation when available.',
                'Console creates the group with those rules when deploying Kafka. The preparation plan includes the '
                'required permissions.',
            ),
            'existing': (
                'Choose this to manage the groups and their rules in your AWS account.',
                'Select or enter existing groups in the deployment VPC. Together the groups must allow the displayed ports and source ranges.',
            ),
        },
    ),
    'Security groups': (
        'Check the group IDs and use groups in the selected VPC. You can combine groups to cover the listed ports and '
        'source networks.',
        {},
    ),
    'Select Console security group': (
        'Choose a group in the selected VPC that allows the management source range to reach TCP 22 and 8080. Console '
        'uses the selected group on its EC2 instance.',
        {},
    ),
    'How should Console get its SSH key pair?': (
        '',
        {
            'create': (
                'Use a separate key for this Console instead of sharing an administrator’s key.',
                'Back up the private key on the deployment machine. Uninstall removes only the managed EC2 public key.',
            ),
            'existing': (
                'Choose a key in this Region only if your team holds its private key.',
                'Terraform references the key by name and leaves it in AWS after uninstall.',
            ),
        },
    ),
    'How will you provide the Console SSH key?': (
        '',
        {
            'existing': (
                'Choose this if the installation operator already has the private key for an EC2 key pair in the target Region.',
                'The installer uses that key through the local SSH agent or a private key file you specify.',
            ),
            'create': (
                'Choose this if you need a dedicated key pair for this Console installation.',
                'The installer generates the private key locally and imports the public key into AWS. Keep the installation folder for retries.',
            ),
        },
    ),
    'Select SSH key pair (private key stays with you)': (
        'Choose a key pair whose private key is available to the person who will administer Console. EC2 uses the '
        'public key to allow SSH login.',
        {},
    ),
    'Kafka node subnets': (
        'Choose one subnet per Kafka availability zone. Match the subnet IDs and CIDRs and leave enough free IPv4 '
        'addresses for the Kafka nodes.',
        {},
    ),
    'EFS mount-target subnets': (
        'Choose a subnet in each Kafka availability zone. These subnets host the EFS mount targets that Kafka uses to '
        'reach the WAL file system.',
        {},
    ),
    'Console subnet': (
        'Choose a subnet for the Console EC2 instance. Verify that the people who operate Console can reach it from '
        'the management network and that the instance can reach its required services.',
        {},
    ),
    'Existing Console subnet': (
        'Choose the subnet where the existing Console runs. The wizard uses it when checking S3 gateway endpoint '
        'coverage.',
        {},
    ),
    'Select single-AZ compute subnet': (
        'Choose the subnet where all Kafka nodes in this single-zone deployment will run. Match its VPC, zone and '
        'remaining IPv4 addresses.',
        {},
    ),
    'Private ALB subnets in two different availability zones': (
        'Choose two subnets in different availability zones for the internal Console load balancer. The wizard '
        'requires at least eight free IPv4 addresses per subnet. The networks that will open Console need a route to '
        'the load balancer.',
        {},
    ),
    'Kafka node instance type': (
        'Compare the node count, vCPU, memory and architecture. Pick a type your managed node group uses or your '
        'Karpenter NodePool allows. Verify that it can supply the displayed number of nodes across the selected Kafka '
        'subnets.',
        {},
    ),
    'Instance type available in every selected AZ': (
        'Compare the instance type, node count, vCPU and memory. The wizard lists supported types offered in all '
        'selected availability zones with an accessible AutoMQ image.',
        {},
    ),
    'Kafka EC2 instance type': (
        'Compare the recommended node count, instance type, vCPU, memory and architecture. Before confirming, use the '
        'supplied commands to check the instance offerings and AutoMQ image in your account.',
        {},
    ),
}

GUIDES['How will you enter AWS resources?'] = GUIDES['How should the wizard get your AWS resources?']
