"""Translate known installer failure markers into safe, stage-specific guidance."""
import re
from typing import NamedTuple

from i18n import tr


class Diagnosis(NamedTuple):
    code: str
    reason: str
    recovery: str


def diagnose_stage(report, *, helm, public):
    """Recognize existing installer/SSH messages, never return raw tool output.

    The shell wrappers identify the attempted step, not necessarily the root
    cause. In particular, a remote command failure is not evidence that the
    remote installer actually started.
    """
    if helm:
        if 'could not verify the storage csi driver' in report:
            return Diagnosis('console-eks-storage-driver',
                             tr('The installer could not verify the storage driver required by Console.'),
                             tr('Ask the EKS administrator to verify the selected storage driver is installed and readable before retrying.'))
        if 'kubernetes did not confirm creation of' in report or 'kubernetes did not return a uid for' in report:
            return Diagnosis('console-eks-resource-unconfirmed',
                             tr('Kubernetes did not confirm preparation of a Console resource. It may already exist.'),
                             tr('Check the resource and its saved installation records with the EKS administrator before retrying.'))
        if 'helm did not confirm that console is ready' in report or 'the console statefulset rollout did not finish' in report:
            return Diagnosis('console-eks-readiness',
                             tr('EKS did not confirm that Console is ready. The release may already exist.'),
                             tr('Inspect the reviewed Helm release, Pod events and PVC status. Keep the original installation records and retry only after checking the existing release.'))
        if 'helm could not install the reviewed console release' in report:
            return Diagnosis('console-eks-install',
                             tr('Helm did not confirm installation of the reviewed Console release.'),
                             tr('Inspect the reviewed Helm release and Pods before retrying.'))
        if 'helm could not render the installation chart' in report:
            return Diagnosis('console-eks-render',
                             tr('Helm could not render the reviewed Console chart.'),
                             tr('Restore the reviewed chart and values from this deployment folder before retrying.'))
        return None

    if 'console ssh readiness cancelled' in report:
        return Diagnosis('console-ssh-readiness-cancelled',
                         tr('SSH readiness checking was cancelled. Console installation did not start in this attempt.'),
                         tr('Keep the original deployment folder and continue when you are ready.'))
    if 'console ssh readiness deadline elapsed' in report:
        return Diagnosis('console-ssh-readiness-timeout',
                         tr('SSH on the recorded Console instance did not become reachable within 3 minutes. Console installation did not start in this attempt.'),
                         tr('Check the recorded instance and the network route from this machine. After SSH is reachable, continue from the original deployment folder.'))
    if 'console ssh readiness could not be confirmed' in report:
        return Diagnosis('console-ssh-readiness-unknown',
                         tr('The SSH readiness check stopped with an unknown error. Console installation did not start in this attempt.'),
                         tr('Verify SSH access to the recorded instance using the original connection configuration before continuing from the same folder.'))

    if 'ec2 has not confirmed that the' in report and 'instance is running' in report:
        return Diagnosis('console-ec2-startup',
                         tr('EC2 did not confirm that the recorded Console instance is running.'),
                         tr('Check the recorded instance state and EC2 status checks. Continue from the same deployment folder when the instance is ready.'))
    if any(marker in report for marker in ('no valid public ipv4 address', 'no valid private ipv4 address',
                                           'no valid ebs data volume id', 'could not read the console instance address and data volume',
                                           'its private ip and ebs volume could not be verified')):
        return Diagnosis('console-ec2-launch-record',
                         tr('The installer could not confirm the Console instance address or data volume.'),
                         tr('Check the instance and its data volume against the original launch record before retrying.'))

    initial = 'the ssh step could not prepare a private installation directory' in report
    copying = 'copying the installation files did not complete' in report
    remote = 'console installation on ' in report and ' did not finish.' in report
    # Only treat an explicit SSH connection error as evidence of a transport
    # failure. A remote application can also say "connection refused".
    ssh_transport = re.search(r'(?m)^ssh: connect to host [^\n]+ port 22: (connection refused|connection timed out|no route to host|network is unreachable)', report)
    if ssh_transport:
        if ssh_transport.group(1) == 'connection refused':
            return Diagnosis('console-ssh-refused',
                             tr('The SSH connection was refused. EC2 running does not guarantee that SSH is ready; the exact cause is not confirmed.'),
                             tr('Check the EC2 status checks and whether SSH on TCP 22 is accepting connections from the installation machine. Retry from the original deployment folder only after checking access.'))
        return Diagnosis('console-ssh-network',
                         tr('The installer could not establish an SSH connection to the Console instance.'),
                         (tr('Verify that the instance has a public IPv4 address and that the installation machine is on the approved source IPv4. Check the subnet route to the Internet Gateway and the inbound SSH rule, then retry from the same folder.')
                          if public else tr('Verify that the installation machine can reach the instance private address and that TCP 22 is allowed from its reviewed source. Continue from the same deployment folder.')))
    if initial:
        return Diagnosis('console-ssh-initialization',
                         tr('The initial SSH step could not prepare the installation directory. The wizard could not determine the cause.'),
                         tr('Check EC2 health, TCP 22 reachability, the expected SSH host identity and the configured login. Continue from the same deployment folder after the problem is resolved.'))
    if copying:
        return Diagnosis('console-ssh-copy',
                         tr('Copying the Console installation files over SSH did not complete.'),
                         tr('Check SSH access, disk space and write access to the installation directory on the recorded instance before retrying.'))
    if remote:
        return Diagnosis('console-remote-install',
                         tr('The remote Console installation step did not complete. The wizard cannot confirm whether the installer started or finished.'),
                         tr('On the recorded instance, check the Console service and the data volume mounted at /data before retrying.'))
    return None
