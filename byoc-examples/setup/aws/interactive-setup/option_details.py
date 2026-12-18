"""Decision guidance for the options actually offered by a menu."""

from dataclasses import dataclass
from functools import lru_cache

from i18n import current_language, tr


def recommendation_label(label, condition=None):
    """Display a recommendation without changing its value or its selection."""
    label = tr(label)
    if condition:
        return tr('{0} (recommended when {1})', label, condition)
    return tr('{0} (recommended)', label)


def wal_options(ui, options, *, recommend_ebs=False, filesystems=()):
    """Keep the menu, its selected value and F3 in sync without changing resource IDs."""
    if any(key in ('EBSWAL', 'ebs') for key, _ in options):
        ui.explain(tr('With EBS WAL, each Kafka node uses one 20 GiB EBS volume for its write-ahead log. '
                      'Messages are stored long term in S3, so retaining more messages does not increase the WAL volume size.'))
    ui.explain(tr('Write latency varies by workload. These figures are for reference only.'))
    ebs = tr('P99 < 10 ms · one fixed 20 GiB volume per node')
    s3 = tr('500 ms+ · no separate disk')
    efs = tr('P50 20–50 ms · shared storage')
    fsx = tr('P99 ≈ 10 ms · shared storage')
    hints = {'EBSWAL': ebs, 'ebs': ebs, 'S3WAL': s3, 's3': s3,
             'efs': efs, 'EFS_PROVISIONED': efs, 'fsx': fsx, 'ONTAP_V2': fsx}
    if filesystems:
        hints['FSWAL'] = (hints[filesystems[0][0]] if len(filesystems) == 1 else
                          tr('EFS P50 20–50 ms · FSxN P99 ≈ 10 ms'))
    rows = []
    for key, label in options:
        name = recommendation_label(label) if recommend_ebs and key in ('EBSWAL', 'ebs') else tr(label)
        rows.append((key, f'{name} · {hints[key]}'))
    return rows


CONSOLE_ACCESS = {
    'How will you open Console?': (
        'This choice controls access to the Console web page or API. Kafka clients connect separately.',
        {
            'url': (
                'Use this if your team already has a stable HTTPS address for this Console and can reach it from the network where it will be used.',
                'The wizard asks for that address and records it for future Console access. The team that provides the address manages its routing, DNS and certificate.',
            ),
            'ingress': (
                'Choose this for regular team access from a private network. Have an AWS Load Balancer Controller, an issued ACM certificate for the domain and two subnets in different Availability Zones ready.',
                'Helm configures an internal Application Load Balancer. You choose which networks can reach it. After installation, point the domain to the load balancer before opening Console.',
            ),
            'local': (
                'Choose this for a short trial from one computer that can reach the EKS API and has Kubernetes port-forward permission.',
                'For a new EKS trial, the wizard forwards the Console API while managing Kafka. Browser access uses a separate temporary connection. Kafka clients still need their own network access.',
            ),
            'private': (
                'Choose this for direct access from a machine that can reach the private EC2 network on TCP 8080.',
                'The wizard reports the instance’s private HTTP address. Use an existing HTTPS address when your team needs a stable HTTPS entry for regular access.',
            ),
            'public-https': (
                'Choose this for direct HTTPS access from one public IPv4 address. Have a public DNS hostname and its PEM certificate chain and private key ready.',
                'The installer configures HTTPS on EC2. After installation, point the DNS A record at the public IPv4 address in the launch receipt.',
            ),
            'public-http': (
                'Choose this for a short trial from one public IPv4 address using the instance’s HTTP address on port 8080.',
                'The browser connects directly. HTTP sends login credentials and session data without TLS encryption.',
            ),
            'api': (
                'Choose this when automation manages Kafka and your team does not need a browser entry from the wizard.',
                'The wizard skips browser access setup. Submitting a request still requires an address the submitting machine can reach and a Console service account that can sign it.',
            ),
        },
    ),
    'Select Role': (
        'Check the role name and ARN against the identity intended for this workload. For a new EC2 workload, choose a role with an EC2 instance profile.',
        {},
    ),
    'Select instance type (catalog-supported EBSWAL types)': (
        'Choose an AutoMQ-supported type offered in the selected Availability Zone. The selected type determines the Kafka node resources.',
        {},
    ),
}


POLICY_GUIDE = (
    'Choose this to review access with your AWS administrator.',
    'The wizard shows the permissions by purpose and saves the full JSON file you can share.',
)

ACTION_GUIDES = {
    'i. Review the read-only IAM policy before discovery': POLICY_GUIDE,
    'i. View and save the read-only IAM policy': POLICY_GUIDE,
    'r. Refresh': (
        'Use this after the resource or its permissions have changed.',
        'The wizard queries the resource list again.',
    ),
    'r. Refresh resources': (
        'Use this after the resource or its permissions have changed.',
        'The wizard queries the resource list again.',
    ),
    'r. Retry': (
        'Use this after you have resolved the error shown on this step.',
        'The wizard reruns the check that failed.',
    ),
    'b. Back': (
        'Use this if you need to change a previous selection.',
        'The wizard returns without accepting a new choice from this menu.',
    ),
    'm. Enter resource details manually': (
        'Use this if the required resource is known and you will verify it yourself.',
        'The wizard asks for resource values and shows the checks to confirm before continuing.',
    ),
    'd. View diagnostics and verification commands': (
        'Use this to find out why the check failed or what to share with an administrator.',
        'The wizard displays diagnostics and read-only commands for you to run.',
    ),
    'd. View why resources were excluded': (
        'Use this to see why other resources did not appear in the list.',
        'The wizard shows the checks that filtered resources out of the list.',
    ),
    'd. View script contents': (
        'Use this if you need to review the script before using it or sharing it.',
        'The wizard prints the script for inspection.',
    ),
    'd. View technical details': (
        'Use this if you want to inspect the details before confirming.',
        'The wizard displays the details and waits for your decision.',
    ),
    'c. How to prepare this resource': (
        'Use this if the resource list does not contain a suitable resource.',
        'This prerequisite is managed outside the bundle. Ask the owner to prepare it, then refresh the list.',
    ),
    'c. Create a new resource': (
        'Use this if the resource list does not contain a suitable resource.',
        'Choose local execution or share the script with an operator who has access.',
    ),
    'r. Refresh after running the script': (
        'Use this after the script has run for the target resources.',
        'The wizard checks whether the expected resources are ready.',
    ),
    'c. Create a Kafka private hosted zone': (
        'Choose this when you need a dedicated Route 53 private hosted zone for Kafka in the selected VPC.',
        'The wizard can create and associate the zone, or show the Route 53 command for your administrator to run.',
    ),
    'r. Continue with the issued certificate': (
        'Use this after your certificate has been issued and is available on this machine.',
        'The wizard asks for the certificate files to use for Kafka TLS.',
    ),
    'r. Import the results file': (
        'Use this after the EKS operator has sent you the results file for this cluster.',
        'The wizard asks for the file path and checks that the results match the selected EKS cluster.',
    ),
    'r. Collect fresh EKS check results': (
        'Use this after the EKS operator has prepared the missing components.',
        'The wizard collects new read-only results from the same cluster.',
    ),
    'c. Create a Kafka data bucket': (
        'Use this if you need a new S3 bucket for Kafka data.',
        'Choose local execution or share the script with an operator who has access.',
    ),
    'c. Create an EKS managed node group': (
        'Use this if the selected EKS cluster has no suitable managed node group for Kafka.',
        'Choose local execution or share the script with an operator who has access.',
    ),
    'c. Create an IAM role and EC2 instance profile': (
        'Use this if the new EC2 workload needs a dedicated IAM role and instance profile.',
        'Choose local execution or share the script with an operator who has access.',
    ),
    'c. Have the wizard create a Console security group': (
        'Use this if the new Console needs a dedicated security group for the chosen access path.',
        'The wizard generates the creation script for you to run here or share. After it runs, select the new group from the list.',
    ),
    'c. Create a security group with the displayed rules': (
        'Use this if the current security groups do not meet the requirements shown for this workload.',
        'The script shows the allowed access sources. Review them before running it locally or handing it off.',
    ),
}


@lru_cache(maxsize=2)
def _localized_guides(language):
    from option_guides_config import GUIDES as configuration
    from option_guides_deploy import GUIDES as deployment

    guides = {tr(title): guide for title, guide in {**configuration, **deployment, **CONSOLE_ACCESS}.items()}
    actions = {tr(action): guide for action, guide in ACTION_GUIDES.items()}
    templates = [(title.split('{0}'), guide) for title, guide in guides.items() if '{0}' in title]
    return guides, templates, actions


@dataclass
class OptionGuide:
    title: str
    intro: str
    entries: list

    def text_lines(self):
        """Numbered terminals and older Huh helpers use the same decision copy."""
        lines = [self.title, '']
        if self.intro:
            lines.extend((self.intro, ''))
        for entry in self.entries:
            if entry['when'] or entry['effect']:
                lines.extend((entry['label'],
                              tr('When to choose it · {0}', entry['when']),
                              tr('What happens next · {0}', entry['effect']), ''))
        return lines


def option_guide(title, options, actions=(), *, numbered=True):
    guides, templates, action_guides = _localized_guides(current_language())
    options = tuple(options)
    guide = guides.get(title)
    if guide is None:
        guide = next((detail for (prefix, suffix), detail in templates
                      if title.startswith(prefix) and title.endswith(suffix)), None)
    intro, guidance = guide or ('', {})
    action_details = {}
    for action in actions:
        key, _, label = action.partition('. ')
        detail = action_guides.get(action)
        if key == 'b' and label and detail is None:
            detail = ACTION_GUIDES['b. Back']
        if detail:
            action_details[key] = (label, detail)

    def entry(value, label, detail):
        when, effect = detail or ('', '')
        return dict(value=value, label=label, when=tr(when), effect=tr(effect))

    entries = []
    for index, (identity, label) in enumerate(options, 1):
        identity = str(identity)
        detail = guidance.get(identity)
        if identity in action_details:
            _, action_detail = action_details.pop(identity)
            detail = detail or action_detail
        # Huh returns the numbered row value, even when its label is filtered or repeated.
        entries.append(entry(str(index) if numbered else identity, label, detail))
    entries.extend(entry(key, label, detail) for key, (label, detail) in action_details.items())
    if not entries or not (intro or any(row['when'] or row['effect'] for row in entries)):
        return None
    if not intro and any(not row['when'] and not row['effect'] for row in entries):
        intro = 'Compare the names and identifiers in the menu with your deployment plan. Return to the menu to confirm the value you want to use.'
    return OptionGuide(tr('Options for {0}', title), tr(intro), entries)


def option_details(title, options, actions=()):
    guide = option_guide(title, options, actions)
    return guide.text_lines() if guide else []
