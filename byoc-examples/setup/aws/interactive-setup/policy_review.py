"""Generate a short index of the IAM files used during deployment preparation."""

from pathlib import Path
import posixpath
import shlex

from i18n import tr
from permission_groups import PHASES, phase_title


def role_review(label, role, access=None):
    purpose = (tr('AutoMQ Console uses this role to create and manage the AWS resources for your Kafka deployment.')
               if label == 'AutoMQ Console' else
               tr('Kafka nodes use this role to read and write Kafka data in S3 and send metrics and logs.'))
    lines = [
        '# ' + tr('Review permissions for {0}', label),
        '',
        purpose,
        tr('Target IAM role: {0}', f"`{role['arn']}`"),
    ]
    if profile := role.get('instanceProfile'):
        lines.append(tr('EC2 instance profile to create and bind to this role: {0}', f"`{profile['arn']}`"))
    lines += [
        '',
        '## ' + tr('AWS permissions attached to this role'),
        '',
    ]
    policies = role['policies']
    phased = all('phase' in policy for policy in policies)
    lines.append(tr('The preparation script attaches every reviewed policy to this role. Review the phase before detaching any policy.')
                 if phased else
                 tr('Actions are grouped by AWS service. Within each service, separate statements identify different resources or conditions.'))
    lines.append('')
    if len(policies) > 1:
        lines.append(tr('AWS limits each customer managed policy to 6,144 characters. Create a separate policy for each of the {0} files below and attach all of them to this role.', len(policies)))
    else:
        lines.append(tr('Create the IAM policy using the full JSON file below and attach it to this role.'))
    lines.append('')
    for policy in policies:
        filename = Path(policy['document']['file']).name
        stage = f" · {phase_title(policy['phase'])}" if 'phase' in policy else ''
        lines.append(f"- [{filename}]({filename}) · `{policy['name']}`{stage}")

    lines += ['', tr('Under the role’s trust relationships, {0} defines who can assume the role.',
                     '[trust-policy.json](trust-policy.json)')]
    if not role['create']:
        lines += ['', tr('This deployment reuses an existing role. Include its existing policies and permissions boundary in your review.')]
    if binding := role.get('binding'):
        from eks import SERVICE_ACCOUNT_YAML

        lines += [
            '', '## ' + tr('Kubernetes service account'), '',
            tr('Target EKS cluster: {0}', f"`{binding['cluster']['arn']}`"), '',
            tr('The preparation script creates this service account if needed and configures its IAM role binding.'), '',
            tr('ServiceAccount manifest: {0}', f'[{SERVICE_ACCOUNT_YAML}]({SERVICE_ACCOUNT_YAML})'),
        ]
        if binding['method'] == 'pod':
            lines += ['', tr('EKS Pod Identity associates the IAM role with this service account in EKS.')]
    if access:
        lines += [
            '',
            '## ' + tr('Kubernetes access to the Kafka EKS cluster'),
            '',
            tr('The EKS access entry grants this Console role cluster-wide Kubernetes administration to deploy and manage Kafka.'),
            '',
            '- ' + tr('Target EKS cluster: {0}', f"`{access['arn']}`"),
            '- ' + tr('EKS access policy: {0}', f"`{access['policyArn']}`"),
            '- ' + tr('EKS access scope: {0}', f"`{access['accessScope']}`"),
        ]
    return '\n'.join(lines) + '\n'


def lifecycle_review(plan, review, exported):
    root_handoff = '../state/records/deployment-preparation/README.md'
    head = [
        '# ' + tr('Review IAM by deployment phase'), '',
        tr('AWS account: {0} · Region: {1}', plan['account'], plan['region']), '',
        tr('The default deployment attaches all reviewed workload policies so Console can create, run and delete Kafka clusters.'), '',
        tr('Installer and uninstaller permissions belong to the operator’s AWS CLI identity. The policy JSON files here are for the Console and Kafka roles.'), '',
    ]
    files = {}
    for phase in PHASES:
        directory = f'iam/{phase}'
        title = phase_title(phase)
        head.append(f'- [{title}]({phase}/README.md)')
        lines = [f'# {title}', '']
        if phase == 'provision':
            lines += [
                tr('The AWS CLI operator prepares the reviewed IAM roles and bindings, then installs Console if requested. Console uses its own role to create Kafka resources.'), '',
                f'[{tr("IAM administrator handoff")}](../{root_handoff})', '',
            ]
            if review.get('consoleMode') == 'new':
                ec2 = review.get('consoleDeploy') != 'K8S'
                if ec2:
                    lines.append(tr('EC2 installation requires permission to launch the reviewed instance, pass its Console role and describe the instance. If the installer generates a security group or SSH key, it also needs the corresponding EC2 create, tag and describe permissions.'))
                else:
                    lines.append(tr('EKS installation uses AWS EKS discovery and Kubernetes permissions to install the Console chart and its reviewed objects in the target cluster.'))
                if storage := review.get('consoleStorage'):
                    lines.append(tr('For Console EFS, the operator checks the file system, access point and mount targets.'))
                    if storage['source'] == 'create':
                        lines.append(tr('For a new Console EFS file system, the operator also needs elasticfilesystem:CreateFileSystem, elasticfilesystem:CreateMountTarget, elasticfilesystem:CreateAccessPoint and elasticfilesystem:TagResource, plus network interface and security group permissions for the selected VPC.'))
                lines += [f'[{tr("Install the reviewed AutoMQ Console.")}](../../aws-cli/install-console.sh)', '']
        elif phase == 'runtime':
            lines += [
                tr('Keep these policies attached to the Console and Kafka roles. They cover runtime and permissions shared with creation or deletion, including node replacement, scaling, retries and rollback.'), '',
                tr('A shared action stays in this group when its runtime dependency is still possible. The phase guides list the specific grants that can be detached separately.'), '',
            ]
        else:
            lines += [
                tr('Console uses its own role when deleting Kafka. The AWS CLI operator previews and removes the dedicated Console and the selected deployment-owned resources.'), '',
                tr('Start with the uninstall preview in the deployment README. The operator needs permissions for the confirmed resources and actions, including EC2 termination or Kubernetes removal. Removing deployment-owned dependencies can also require IAM, EKS, EC2 or Route 53 permissions.'), '',
                '[README.md](../../README.md)', '',
            ]
            if (review.get('consoleStorage') or {}).get('source') == 'create':
                lines += [tr('Removing the dedicated Console EFS also requires EFS describe permissions and elasticfilesystem:DeleteAccessPoint, elasticfilesystem:DeleteMountTarget and elasticfilesystem:DeleteFileSystem.'), '']
            if review.get('consoleMode') == 'new':
                lines += [tr('For a deployment-owned S3 data bucket, the operator needs permissions to verify the bucket owner, tags and Region, list and remove objects and their versions, abort multipart uploads and delete the bucket.'), '']

        entries = [(role, policy) for role in plan['roles'] for policy in role['policies'] if policy.get('phase') == phase]
        if not entries:
            lines += [tr('This deployment has no separate workload policy for this phase. Review the shared grants in Run and maintain.'), '',
                      f'[{phase_title("runtime")}](../runtime/README.md)', '']
        for role, entry in entries:
            policy = exported[entry['document']['file']]
            link = posixpath.relpath(policy, directory)
            lines.append(f'- [`{Path(policy).name}`]({link}) · `{role["arn"]}` · `{entry["name"]}`')
        if entries and phase != 'runtime':
            impact = (tr('Detaching this policy can prevent Console from creating a managed Kafka data bucket when you create a cluster. Restore it before creating a cluster that needs a new bucket.')
                      if phase == 'provision' else
                      tr('Detaching this policy can prevent Console from cleaning up the Kafka EC2 key pair when deleting a cluster or rolling back a failed creation. Restore it before either operation.'))
            lines += [
                '', '## ' + tr('Detach or restore after review'), '',
                impact, '',
                tr('Wait for deployments, deletions and rollbacks to finish. Use an IAM administrator identity in account {0}. The commands below affect only the named managed policies and role attachments.', plan['account']), '',
            ]
            for action, heading in (('detach', tr('Detach')), ('attach', tr('Restore'))):
                commands = [shlex.join(['aws', 'iam', f'{action}-role-policy', '--role-name', role['name'],
                                        '--policy-arn', entry['arn']]) for role, entry in entries]
                lines += [f'### {heading}', '', '\x60\x60\x60bash', *commands, '\x60\x60\x60', '']
        files[f'{phase}/README.md'] = '\n'.join(lines) + '\n'
    head += ['', '## ' + tr('Trust policies'), '']
    for component, role in zip(('Kafka', 'Console'), plan['roles']):
        path = exported[role['trust']['file']]
        relative = posixpath.relpath(path, 'iam')
        head.append(f'- {component} · [`{relative}`]({relative}) · `{role["arn"]}`')
    head += ['', tr('The phase guides use the managed policy names in the reviewed deployment plan. If you attached the same grants under other policy names, ask your IAM administrator to review those attachments.'), '']
    files['README.md'] = '\n'.join(head) + '\n'
    return files
