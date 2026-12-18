"""Generate deployment guides and the relocatable EC2 administrator handoff."""
from hashlib import sha256
import json
from pathlib import Path

from certificates import using_test_tls
from i18n import current_language, tr
from native_terraform_bundle import _write
from native_stages import removal_order, sequence
from native_terraform_lifecycle import _digest
from terraform_operator import TLS_FILES


def say(en, zh):
    return zh if current_language() == 'zh-CN' else en


def commands(*lines):
    return '\n'.join(['~~~sh', *lines, '~~~'])


def prepare_files(root, state, info, variables):
    """Copy only reviewed runtime fields. No state trees, shell environment or signing keys."""
    from verification_local import generated
    base = root.parent
    private = base / 'secrets'
    private.mkdir(mode=0o700)
    for name in ('console', 'kafka', 'verification'):
        (private / name).mkdir(mode=0o700)
    runtime = base / 'state/console/runtime.env'
    binding = json.loads((root / 'bundle.json').read_bytes())['bootstrap']['sha256']
    if _digest(runtime, private=True) != binding['console/runtime.env']:
        raise ValueError('Console settings changed')
    _write(private / 'console/runtime.env', runtime.read_text())
    features = variables['prepared_features']
    for field, name in TLS_FILES.items():
        if field in features['security']:
            _write(private / 'kafka' / name, features['security'][field])
    extra = {k: features[k] for k in ('metrics_exporter', 'instance_configs') if k in features}
    if extra:
        _write(private / 'kafka/features.json', json.dumps(extra))
    if info.get('test_mtls'):
        identity = generated(root, info['test_mtls'])
        if identity['ca'] != features['security']['certificate_authority']:
            raise ValueError('Client CA mismatch')
        _write(private / 'verification/SSL.json', json.dumps(identity))

    supplied_key = 'private_key' in features['security'] and not using_test_tls(state)
    from native_operator_init import emit
    emit(root, info, binding['console/runtime.env'], say)
    _write(root / 'OPTIONAL.md', wizard_operations(info))
    _write(base / 'OPTIONAL.md', optional(info, supplied_key))
    _write(base / 'prepare.py', Path(__file__).with_name('terraform_operator.py').read_text())
    _write(base / '.gitignore', '*\n')
    _write(base / 'README.md', introduction(info, supplied_key))
    _write(root / 'README.md', guide(info, state, features))
    # Explicit inventory. Exclude even unrecognized files in an otherwise legitimate directory.
    paths = [base / name for name in ('README.md', '.gitignore', 'prepare.py', 'OPTIONAL.md')]
    paths += [root / name for name in ('delivery.json', 'permissions.json', 'README.md', 'OPTIONAL.md')]
    for name in sequence(info):
        if name == 'console-init':
            paths += [root / name / f for f in ('main.tf.json', 'README.md')]
            continue
        stage = root / name
        paths += [stage / f for f in ('main.tf.json', 'ordinary.auto.tfvars.json', 'manifest.json', 'README.md')]
        if (stage / 'inputs.example.json').exists():
            paths.append(stage / 'inputs.example.json')
        if name == 'console' and info.get('operator_key'):
            paths.append(stage / 'prepare-console-key.py')
    paths += [root / 'verification' / f for f in ('README.md', 'requirements.txt', 'verification_client.py')]
    paths += [base / name for name in json.loads((root / 'permissions.json').read_bytes())['deployment']['references']]
    paths += [private / 'console/runtime.env']
    paths += [private / 'kafka' / name for k, name in TLS_FILES.items() if k in features['security']]
    if extra:
        paths.append(private / 'kafka/features.json')
    if info.get('test_mtls'):
        paths.append(private / 'verification/SSL.json')
    inventory = {}
    for path in paths:
        if path.resolve() != path.absolute() or path.stat().st_nlink != 1:
            raise ValueError('Unexpected handoff path')
        inventory[str(path.relative_to(base))] = sha256(path.read_bytes()).hexdigest()
    _write(private / 'inventory.json', json.dumps(dict(version=1, files=inventory, supplied_key=supplied_key),
                                                  indent=2, sort_keys=True) + '\n')


def navigation(info):
    links = [('Deploy with Terraform', 'Terraform 部署', 'README.md')]
    if info['mode'] != 'direct_eks':
        links.append(('Open Console', '访问 Console', 'README.md#console-access'))
    links += [('Kafka access', '接入 Kafka', 'README.md#kafka-access'),
              ('Test messaging', '收发验收', 'README.md#checks'),
              ('Recover', '排查与恢复', 'README.md#recovery'),
              ('Uninstall with the wizard (one confirmation)', '向导卸载（一次确认）', 'OPTIONAL.md#uninstall'),
              ('Terraform removal and retention', 'Terraform 卸载与保留', 'README.md#removal'),
              ('Optional wizard commands', '可选向导命令', 'OPTIONAL.md')]
    return ' · '.join(f'[{say(en, zh)}](terraform/{path})' for en, zh, path in links)


def start_here(info):
    return '\n\n'.join([
        '# AutoMQ · ' + info['name'] + ' · ' + info['region'],
        navigation(info),
        say('Run commands here, one level above `terraform/`. For a new installation, read the Terraform guide first. For an existing deployment, check its original records. Never deploy a second copy.',
            '在本目录（`terraform/` 的上一级）执行命令。新安装先读 Terraform 部署说明。已有部署先查原记录，勿另建副本重复安装。'),
        say('Keep the whole folder private, including `state/`, plans, Terraform state and charts. Transfer only to an authorized operator over a secure channel. Keep one owner for deployment and removal.',
            '请保护完整目录，包括 `state/`、计划、Terraform 状态和 Chart。只通过安全渠道交给获授权的执行人。部署与卸载沿用同一套记录。'),
        say('For wizard installations see [status and recovery](terraform/OPTIONAL.md). Check any pending verification cleanup in the uninstall review.',
            '向导代执行请看[查进度与恢复](terraform/OPTIONAL.md)。请在卸载审核时核对未完成的验收清理。'),
    ]) + '\n'


def console_access(info):
    from shlex import join
    from console_access import initial_login_hint
    lines = ['<a id="console-access"></a>', '## ' + say('Open Console', '如何访问 Console')]
    if info['mode'] == 'existing_console':
        return lines + [say('Use the existing login URL and your own account. Confirm the environment with its owner. The API endpoint can differ from the browser URL. This deployment never removes Console.',
                            '使用原 Console 登录地址和个人账号，向管理员核对环境。API 地址可能与网页入口不同。本次卸载不会移除已有 Console。')]
    if info.get('eks_forward'):
        from native_eks_forward import RELEASE
        cmd = ['kubectl', '--context', info['context'], '--namespace', info['eks_forward']['namespace']]
        pod = 'pod/' + RELEASE + '-0'
        lines += [
            say('After Console deployment, open a separate terminal with the same authorized kubeconfig. Verify the cluster, namespace and Ready Pod before forwarding.',
                'Console 部署后，另开终端，使用同一份已授权的 kubeconfig。先核对集群、命名空间和 Pod，确认 Pod 已就绪。'),
            commands(join(cmd + ['get', pod]), join(cmd + ['port-forward', '--address', '127.0.0.1', pod, '18079:8080'])),
            say('After this command binds successfully, open [Console login](http://127.0.0.1:18079/auth/login). Keep the terminal open. Ctrl+C closes the connection only. If the port is busy, stop. Never use an unknown listener.',
                '仅在本次转发启动成功后打开 [Console 登录页](http://127.0.0.1:18079/auth/login)。保持终端开启，Ctrl+C 只关闭连接。端口被占用时请停止，勿使用未知监听。'),
            say('The browser port is separate from the fixed Terraform API port in the Kafka step. Never change the saved endpoint to the browser address.',
                '网页端口与 Kafka 步骤中 Terraform 管理 API 的固定端口分开使用。请勿把已保存的管理地址改为网页地址。')]
    else:
        lines.append(say('Check the HTTPS hostname (`console_origin` in `terraform/delivery.json`), DNS and TLS certificate from the approved network. Open `https://<hostname>/auth/login`.',
                         '在获准访问的网络中核对 `terraform/delivery.json` 中的 HTTPS 域名 `console_origin`、DNS 和 TLS 证书，打开 `https://<域名>/auth/login`。'))
    return lines + [initial_login_hint(Path('state/console'), True),
                    say('After signing in, confirm that the instance list opens. If you return to the authorization page, check the Console logs for missing IAM actions.',
                        '登录后确认能进入实例列表。若返回授权页，请查看 Console 日志中缺少的 IAM 操作。')]


def kafka_access(info):
    from shlex import join
    lines = ['<a id="kafka-access"></a>', '## ' + say('Connect to Kafka', '如何接入 Kafka'),
             ' · '.join('mTLS (SSL)' if p == 'SSL' else p for p in info['listeners'])]
    if info['mode'] == 'direct_eks':
        svc = info['workload'] + '-controller-headless'
        cmd = ['kubectl', '--context', info['context'], '--namespace', info['namespace'], 'get']
        lines += [commands('terraform -chdir=terraform/kafka output -raw release_status',
                           join(cmd + ['service', svc]), join(cmd + ['endpoints', svc])),
                  say('Check for a deployed release and ready backends on TCP 9092. Use the selected protocol from inside the cluster at ',
                      '确认发布状态为 deployed 且 TCP 9092 有就绪后端。集群内客户端使用上面的协议连接 ') +
                  f"`{svc}.{info['namespace']}.svc:9092`"]
    else:
        lines += [say('Use a private terminal. Match the instance ID and name in Console. Wait for Running and check every listener. Saved outputs may be stale. Resolve discrepancies in Console first.',
                      '仅在私密终端查看。核对 Console 中的实例 ID 和名称，等待 Running 并逐项检查监听地址。保存的输出可能过期，若有差异请先在 Console 核实。'),
                  commands('terraform -chdir=terraform/kafka output -raw instance_id',
                           'terraform -chdir=terraform/kafka output -json endpoints'),
                  say('Use the bootstrap servers for the matching protocol. Your network must resolve and reach all advertised brokers. Do not use the Console URL for Kafka.',
                      '按协议选取对应的 bootstrap 地址。客户端所在网络必须能解析并访问全部 Broker 公布的地址。不要把 Console 网址填作 Kafka 地址。')]
    return lines + ['<a id="checks"></a>',
                    say('Readiness does not prove message delivery. See [optional client checks](verification/README.md).',
                        '服务就绪不能证明消息收发成功。参阅[可选的收发验收](verification/README.md)。'),
                    '<a id="recovery"></a>', '## ' + say('Check progress and recover', '检查进度与恢复'),
                    say('For independent Terraform, inspect only initialized stages. For example, after Kafka initialization run `terraform -chdir=terraform/kafka state list`. Match IDs against the live service. Empty state cannot rule out an in-flight request.',
                        '独立执行 Terraform 时，检查已初始化的阶段。例如 Kafka 初始化后运行 `terraform -chdir=terraform/kafka state list`。将记录的 ID 与实际服务核对，空状态不能排除在途请求。'),
                    say('If planning failed before apply, correct the inputs and review a new plan for that stage. After an interrupted apply or timeout, check tasks and ownership first. Stop on uncertainty, drift or unexpected deletion or replacement. Preserve all state and locks.',
                        '若计划失败且尚未执行 apply，请修正输入，重新生成并审核该阶段计划。执行中断或超时后先核对任务和归属。结果不明、发生漂移或出现意外删除、替换时停止，保留状态和锁。'),
                    say('For wizard deployments see [the original operator workflow](OPTIONAL.md).',
                        '向导代执行的部署请按[原目录恢复说明](OPTIONAL.md)操作。')]


def wizard_operations(info):
    from verification_runners import supports_local, supports_pods
    cli = 'python3 "$WIZARD/setup.py" --lang ' + current_language()
    lines = ['# ' + say('Optional wizard commands', '可选的向导命令'),
             say('Use only the original wizard installation and output. After independent Terraform, follow [the Terraform guide](README.md). A transferred copy has no wizard lifecycle records.',
                 '仅限原向导和原输出目录。自行执行 Terraform 后，请沿用 [Terraform 说明](README.md)。交接副本没有向导执行记录。'),
             '<a id="uninstall"></a>',
             '## ' + say('Uninstall with one confirmation', '卸载本次部署（一次确认）'),
             say('Start in the original output folder containing `terraform/`. Use the original AWS profile and Region. Back up data. Review any verified test resources listed for cleanup first. Unverified runs block removal.',
                 '在包含 `terraform/` 的原输出根目录执行，使用原 AWS 身份和区域。请先备份数据。审核时核对将优先清理的验收资源。无法核实归属时停止卸载。'),
             say('The example assumes the parent directory is the trusted wizard installation. The export does not include `setup.py`. For other layouts replace `../.venv/bin/python ../setup.py` with the original Python and script paths or the original wizard executable. Keep the final `.`.',
                 '以下命令适用于上一级是原向导安装目录的情况。导出包不含 `setup.py`。其他布局只需将 `../.venv/bin/python ../setup.py` 换成原 Python 和脚本路径或原向导可执行文件路径，保留末尾的 `.`。'),
             commands('../.venv/bin/python ../setup.py --lang ' + current_language() + ' --cleanup-from .'),
             say('The wizard lists remaining removals and retained resources before asking once. Check the account, cluster and scope. Only confirmation starts deletion. S3 data and shared resources stay and may still incur charges. To view only, append `--preview` (optional).',
                 '向导自动列出待删除和保留的资源。核对账号、集群和范围后，确认一次才开始删除。S3 数据和共享资源保留，可能继续计费。如只想查看，可在命令末尾加 `--preview`。'),
             '## ' + say('Prepare for the other commands below', '仅以下其他命令需要准备'),
             say('In the same output folder, activate the original Python environment. At the prompt enter the absolute path of the original `automq-labs/byoc-examples/setup/aws/interactive-setup` source folder. Stop if the file check fails.',
                 '在同一原输出目录激活原 Python 环境。提示时输入原源码中 `automq-labs/byoc-examples/setup/aws/interactive-setup` 目录的绝对路径。文件检查失败时请停止。'),
             commands('OUTPUT="$(pwd -P)"', 'printf "Wizard directory: "', 'IFS= read -r WIZARD',
                      'test -f "$OUTPUT/terraform/delivery.json" && test -f "$WIZARD/setup.py" && echo OK'),
             '## ' + say('Check local progress', '查看本地进度'),
             say('Use the same shell below. Local stage records do not prove service readiness or cover every dependency.',
                 '以下命令沿用同一终端。本地阶段记录不涵盖全部依赖，也不能证明服务已就绪。'),
             commands(cli + ' --terraform-native-status "$OUTPUT/terraform"'),
             '## ' + say('Deploy or resume', '部署或恢复'),
             say('For a new deployment or a failed plan, correct the cause and preview before execution. If apply was interrupted, first check the target, tasks and recorded IDs. Review recovery only for the same deployment. If ownership or outcome cannot be verified, stop. Never edit state, delete receipts or submit another creation.',
                 '首次部署或计划失败并排除原因后，先预览再执行。若 apply 中断，请先核实目标、在途任务和资源 ID，只审核同一部署的恢复操作。归属或结果无法核实时停止，勿修改状态、删除回执或重复创建。'),
             commands(cli + ' --deploy-from "$OUTPUT" --preview'),
             commands(cli + ' --deploy-from "$OUTPUT"'),
             say('Already created but still waiting? Check readiness for up to 10 minutes without applying or sending messages.',
                 '已创建但就绪检查超时或中断？仅复查原集群，最长等待 10 分钟，不执行部署或收发消息。'),
             commands(cli + ' --check-ready-from "$OUTPUT"')]
    if info['mode'] == 'new_console' and (info.get('eks_forward') or info.get('initialization')):
        lines += ['## ' + say('Open Console', '打开 Console'),
                  say('Use the login URL printed after the page check. See [login details](README.md#console-access).',
                      '请使用页面检查通过后显示的登录地址。参阅[登录说明](README.md#console-access)。')]
        if info.get('eks_forward') or (info.get('runtime_delivery') == 'ssh-stdin-v1' and not info.get('console_web')):
            lines.append(say('The browser uses a local tunnel. Leave this terminal open. Enter or Ctrl+C closes the tunnel without stopping the cluster.',
                             '浏览器使用本机临时转发，请保持终端开启。按 Enter 或 Ctrl+C 仅关闭连接，集群继续运行。'))
        lines.append(commands(cli + ' --open-console-from "$OUTPUT"'))
    lines += ['<a id="verification"></a>', '## ' + say('Optional message test', '可选收发验收'),
              say('Read [client requirements, reports and cleanup](verification/README.md) first. The check creates temporary topics only after approval. It does not redeploy Kafka.',
                  '先看[客户端要求、报告与清理](verification/README.md)。审核同意后才创建临时主题，不会重新部署 Kafka。'),
              say('If a report already exists, check it below first. For a new run, the wizard reuses a verified runner.json if present. Append `--verification-client custom` for a different approved client.',
                  '已有报告请先按下文查状态。新验收会优先复用通过校验的 runner.json。如需另一台已批准的客户端，可在命令后加 `--verification-client custom`。'),
              *([say('Append `--verification-client auto` to use the built-in client for this run instead.',
                     '若本次改用内置客户端，可在命令后加 `--verification-client auto`。')] if supports_local(info) or supports_pods(info) else []),
              commands(cli + ' --verify-from "$OUTPUT"'),
              say('For an existing run, find the matching report. Enter its 32-character parent directory name, without slashes. Run status first. The next two commands are alternatives.',
                  '已有验收记录时，找到对应报告，输入上一级目录的 32 位运行 ID（不含斜杠）。先查状态，后面的清理与重试按需选用。'),
              commands('find "$OUTPUT/terraform/verification-runs" -name report.json -type f',
                       'printf "Run ID: "', 'IFS= read -r RUN_ID',
                       cli + ' --verify-from "$OUTPUT" --verification-action status --run-id "$RUN_ID"'),
              say('Uninstall can include one verified built-in run’s temporary topics, ACLs and users in the same review. Otherwise clean the run separately and recheck its status.',
                  '卸载时，若能核实单次内置验收的临时主题、ACL 和用户归属，可一并审核清理。否则请单独清理该任务并复查状态。'),
              commands(cli + ' --verify-from "$OUTPUT" --verification-action cleanup --run-id "$RUN_ID"'),
              say('Retry only after cleanup is clean and the cause is resolved. This sends new messages and creates a new run ID.',
                  '清理完成且原因已排除后才重试。重试会重新收发消息并生成新的运行 ID。'),
              commands(cli + ' --verify-from "$OUTPUT" --verification-action retry --run-id "$RUN_ID"'),
              '## ' + say('Diagnostics', '故障诊断'),
              say('For support, check `automq-diagnostics.jsonl` in the original output folder if present. Share only sanitized events, stage, time and error code. Never share the folder, raw reports, plans, state, credentials or keys.',
                  '如原输出根目录有 `automq-diagnostics.jsonl`，排障时可在本机查看。仅分享脱敏后的事件、阶段、时间和错误码。请勿发送整个目录、原始报告、计划、状态、凭据或密钥。')]
    return '\n\n'.join(lines) + '\n'


def wizard_reports(info):
    lines = ['## ' + say('Wizard runs only', '仅适用于向导验收'),
             say('Use the [original wizard commands](../OPTIONAL.md#verification) from the original output folder. After starting a message test, look for `terraform/verification-runs/<RUN_ID>/report.json`. The parent folder name is the run ID. If there is no report, a completed check is unproven.',
                 '在原输出目录按[向导命令](../OPTIONAL.md#verification)操作。启动验收后，在 `terraform/verification-runs/<RUN_ID>/report.json` 查找对应报告。运行 ID 是报告上一级目录名。没有报告时无法确认验收完成。'),
             say('Check each expected listener for `status=passed`, `count=100` and `cleanup=clean`. Neither `ready=true` nor `phase=finished` proves success. Verify overall `cleanup=clean` with no pending operations or failure.',
                 '每个预期协议都应为 `status=passed`、`count=100`、`cleanup=clean`。`ready=true` 或 `phase=finished` 单独出现不能证明通过。还需核对总清理状态 `cleanup=clean`，无待处理项或失败。'),
             say('After interruption or `cleanup=incomplete`, inspect `environment` and `access` even if topics are clean. Use status → cleanup → status for the same run before retry, or if uninstall cannot include it. Cleanup checks ownership of temporary topics, users, ACLs and test clients. If uncertain, keep the records and ask the owner. Never delete by name alone.',
                 '中断或 `cleanup=incomplete` 时，即使主题已清理，也请检查 `environment` 和 `access`。用同一运行 ID 执行 status → cleanup → status，确认清理完成后再重试。卸载未能合并清理时也请这样操作。清理会核实临时主题、用户、ACL 和测试客户端的归属。存疑时保留记录，联系管理员，不要仅凭名称删除。')]
    from verification_runners import supports_local, supports_pods
    if supports_pods(info):
        lines.append(say('The built-in client uses the EKS API and approved port forwarding to the broker Pods. No test image is required. This does not test access from your application network.',
                         '内置客户端通过 EKS API 向 Broker Pod 转发端口，无需测试镜像。该结果不代表应用网络可达。'))
    elif supports_local(info):
        lines.append(say('For the built-in client, use the original verified SSH route and approved test access. This checks the path from Console only.',
                         '内置客户端沿用原 SSH 通道和已批准的测试身份，只验证从 Console 出发的路径。'))
    else:
        lines.append(say('Wizard checks require a separately approved client. If unavailable, follow the independent tester instructions above.',
                         '向导验收需要单独批准的客户端。没有现成客户端时，请按上方独立验收人员说明操作。'))
    return lines


def introduction(info, supplied_key):
    return '\n\n'.join(filter(None, [
        '# AutoMQ · ' + info['name'],
        navigation(info),
        say('Deploy one EC2 Console and one Kafka cluster. Run the [Terraform instructions](terraform/README.md) from this directory.',
            '部署 1 台 EC2 Console 和 1 个 Kafka 集群。在本目录按 [Terraform 部署说明](terraform/README.md) 逐步执行。'),
        ' → '.join(sequence(info)),
        say('Already deployed by the wizard? Keep the original folder. Use state/records/TERRAFORM-REMOVAL.md for its saved inputs. The following transfer steps apply only to fresh exports.',
            '已由向导代执行？保留原目录，按 state/records/TERRAFORM-REMOVAL.md 使用原输入卸载。仅全新导出可按下文交接。'),
        say('For removal, follow [the reverse order](terraform/README.md#removal) with the original states. Keep the Kafka data bucket.',
            '卸载时，请使用原状态，按[逆序卸载说明](terraform/README.md#removal)逐项操作。保留 Kafka 数据桶。'),
        say('Before initialization, transfer only the following files to one authorized operator over an encrypted channel. Keep relative paths and the root .gitignore. Never deploy both copies.',
            '初始化前，通过加密渠道将以下文件交给一位获授权的管理员。保留相对路径及根目录 .gitignore，原目录不再部署。'),
        '- README.md · terraform/README.md · terraform/delivery.json · terraform/permissions.json · iam/',
        '- ' + say('For each stage above, include its README and JSON files. Exclude existing plans, state, caches and symlinks.',
                    '保留上列每个阶段的 README 和 JSON 文件。不要交接已有计划、状态、缓存或软链接。'),
        '- secrets/console/runtime.env · secrets/kafka/ · secrets/inventory.json',
        say('Obtain the key owner’s explicit approval before transferring the supplied server key.',
            '交付自备服务端私钥前，必须取得密钥所有者的明确授权。') if supplied_key else '',
        say('Use encrypted storage, directories 0700 and files 0600. Verify provenance, file hashes against the trusted inventory and ownership. Never include client keys, AWS credentials or SSH private keys.',
            '使用加密存储，目录权限 0700，文件权限 0600。核实来源、归属并按可信清单核对文件摘要。不要附带客户端私钥、AWS 凭据或 SSH 私钥。'),
        say('If handing off only the files listed above, optional links are unavailable. Keep the original export for optional tools and client checks.',
            '若只移交上述文件，可选链接在副本中不可用。请保留原导出目录，以便查阅辅助工具和验收说明。'),
        say('[Optional tools](OPTIONAL.md) are separate from the deployment.',
            '[辅助工具](OPTIONAL.md)可单独保留，部署时无需使用。'),
    ])) + '\n'


def optional(info, supplied_key):
    return '\n\n'.join([
        '# ' + say('Optional local tools', '可选的本地辅助工具'),
        say('Keep this terminal in the export root. See [wizard commands](terraform/OPTIONAL.md) for access, checks, recovery and removal. For independent verification, see [client instructions](terraform/verification/README.md).',
            '请在导出根目录执行。访问、复查、恢复与卸载见[向导命令](terraform/OPTIONAL.md)。独立验收见[客户端说明](terraform/verification/README.md)。'),
        say('Only in the complete export, before init. Python 3.9+ checks the inventory. The deployment guide needs no Python on your computer.',
            '仅适用于初始化前的完整导出。可使用 Python 3.9+ 检查清单，直接按部署说明操作时本机无需 Python。'),
        commands('umask 077', 'python3 -IB prepare.py check'),

        *([say('Optional alternative to ssh-keygen in the deployment guide. On the deployment host use only one method before planning Console. Back up the key, check fingerprints and use the same dedicated SSH agent.',
               '部署人也可用以下工具替代部署说明中的 ssh-keygen。规划 Console 前只选一种方式。备份密钥，核对指纹，仍需使用专用 SSH agent。'),
           commands('python3 -IB terraform/console/prepare-console-key.py')] if info.get('operator_key') else []),
        say('Handing off a fresh export? Before init, create a private copy with the command below. Transfer only that copy over an approved encrypted channel. Never deploy both copies. The copy needs no wizard or source tree.',
            '如需交给管理员，请在初始化前运行以下命令。仅通过受控加密渠道交付新目录，原目录不再部署。管理员无需向导、源码或原目录。'),
        *([say('A customer-supplied server key is required. Only use --with-server-key after the key owner has authorized transfer to this operator.',
               '本次使用自备服务端私钥。只有密钥所有者同意交付给该管理员后，才能使用 --with-server-key。')] if supplied_key else []),
        commands('python3 -IB prepare.py pack ../automq-handoff' + (' --with-server-key' if supplied_key else '')),
        *([say('The deployment copy excludes the mTLS client key. Add --with-client only if the same operator is also authorized to test. For a separate tester, follow the [client instructions](terraform/verification/README.md).',
               '默认交付给部署人的副本不含 mTLS 客户端私钥。只有同一人也获准验收时才加 --with-client。独立验收人员请按[客户端说明](terraform/verification/README.md)准备各协议的测试身份。')] if info.get('test_mtls') else []),
        say('Keep the whole package private, including secrets/, local plans, state and backups. The inventory detects accidental changes, not a forged package.',
            '请保护整个目录，尤其是 secrets/、计划、状态及备份。清单可发现意外改动，交付来源仍需独立核实。')
    ]) + '\n'


def removal_intro(order, *, direct=False, eks=False):
    return [
        '<a id="removal"></a>',
        '## ' + say('Removal order', '卸载顺序'),
        ' → '.join(order),
        say('Run from the export root with the original AWS account, Region, permissions, locked providers, state and inputs. Stop any concurrent work. Back up data first. Keep plans and state private.',
            '在导出根目录操作，确认 AWS 账号、区域和删除权限。使用原状态、锁定的 Provider 和原输入。停止并发操作，先备份数据。计划和状态请保密。'),
        say('Use the original Kubernetes context, namespace and chart files. Check for retained volumes and load balancers after Helm removal.',
            '沿用原 Kubernetes 上下文、命名空间和 Chart 文件。卸载 Helm 后核查是否有保留卷或负载均衡器。') if eks else '',
        '' if direct else say('Keep the approved Console connection and original AutoMQ provider credentials until Kafka and its nodes are gone. Do not remove a Console used by anyone else.',
                              '在 Kafka 和节点确认删除之前，保留已核验的 Console 连接及原 AutoMQ Provider 凭据。还有其他使用者时不要删除 Console。'),
        say('After a partial deployment, run only stages with confirmed ownership. Skip a stage only if it never ran or you verified no resources or tasks remain. Empty state alone is insufficient. Stop on uncertain results, drift or missing records. Never retry creation to enable removal.',
            '部署中断后，只清理已确认归属的阶段。只有确定从未执行，或已查明没有资源和在途任务时才跳过。不能只看空状态。结果不明、发生漂移或记录缺失时停止，不要为卸载重提创建请求。'),
        say('For each stage, review state and the saved plan in private. Allow only expected deletions. Stop on errors. Verify removal in the service and empty state before the next stage. Never delete shared resources.',
            '逐阶段在私密终端核对状态和已保存计划。只允许预期的删除，出错即停。确认服务端已删除、该阶段状态已空，再继续下一阶段。不要删除共享资源。'),
        commands('umask 077'),
    ]


def destroy_commands(name, args):
    base = 'terraform -chdir=terraform/' + name
    return [commands(base + ' init -lockfile=readonly', base + ' state list'),
            commands(base + ' plan -destroy' + args + ' -out=destroy.tfplan', base + ' show destroy.tfplan'),
            say('Only after approving this plan', '确认计划范围后再执行'),
            commands(base + ' apply destroy.tfplan', base + ' state list')]


def original_removal(info):
    """Only in the executing operator's original folder. Never part of an administrator handoff."""
    order = removal_order(sequence(info))
    lines = [
        '# ' + say('Terraform removal after local wizard execution', '向导代执行后如何用 Terraform 卸载'),
        say('Use this only for this original folder. An independently applied copy uses terraform/README.md instead. '
            'Never combine the two sets of inputs. Once you take over removal with Terraform, do not resume the wizard. Its journals will no longer match.',
            '仅适用于本机代执行的原目录。独立交付包请按 terraform/README.md 卸载。两套输入不能混用。'
            '一旦改由 Terraform 手动卸载，向导记录将不再匹配，请勿切回向导。'),
        *removal_intro(order),
        say('Confirm each stage has an installed journal in terraform/STAGE/.automq-native-lifecycle/journal.json and matching state. '
            'Resolve unfinished client cleanup first. Keep the entire original folder, including secrets/, state/ and the Console public key. '
            'Do not print inputs, plans or state to logs. Stop on any mismatch or lock.',
            '逐阶段核对 terraform/阶段名/.automq-native-lifecycle/journal.json 的 installed 记录和原状态。'
            '先处理未完成的客户端清理。保留原目录、secrets/、state/ 和 Console 公钥。不要将输入、计划或状态记录到日志。遇到不一致或锁冲突请停止。'),
        say('Only if Kafka was installed, use the original Console service account to set AUTOMQ_BYOC_ACCESS_KEY and AUTOMQ_BYOC_SECRET_KEY '
            'through your credential manager. Never source runtime.env. Use the original console_endpoint from state/records/native-kafka-inputs.json.',
            '仅当 Kafka 已安装时，通过凭据管理器将原 Console 服务账号注入 AUTOMQ_BYOC_ACCESS_KEY 和 AUTOMQ_BYOC_SECRET_KEY。'
            '不要执行 runtime.env。沿用 state/records/native-kafka-inputs.json 中的 console_endpoint。')
    ]
    if info['runtime_delivery'] == 'ssh-stdin-v1':
        if info.get('console_web'):
            lines.append(say('The browser URL is not the Kafka provider endpoint. Only the management API needs forwarding during manual removal. Do not send secrets to the public IP.',
                             '浏览器地址不能用于 Kafka Provider。手工卸载时仅管理 API 需要转发，切勿向公网地址发送部署密钥。'))
        lines.extend([
            say('For Kafka removal only, read port from terraform/console/native-console-port.json. '
                'Check that it matches the saved loopback endpoint. Verify the original instance ID and pinned key in state/console/.console-known-hosts '
                'against the EC2 system log. In a separate terminal enter the same port and keep the tunnel open until Kafka is gone.',
                '仅删除 Kafka 时需要隧道。读取 terraform/console/native-console-port.json 中的 port，核对它与原本地地址一致。'
                '按 EC2 系统日志核对原实例 ID 和 state/console/.console-known-hosts 中的主机密钥。另开终端输入该端口，保持隧道直到 Kafka 删除完成。'),
            commands('host=$(terraform -chdir=terraform/console output -raw public_ip)',
                     'read -r port',
                     'ssh -F /dev/null -N -o ExitOnForwardFailure=yes -o StrictHostKeyChecking=yes -o IdentitiesOnly=yes '
                     '-o GlobalKnownHostsFile=/dev/null -o UserKnownHostsFile=state/console/.console-known-hosts '
                     '-i "$HOME/.automq-console-keys/' + info['operator_key'] + '/id_ed25519" '
                     '-L "127.0.0.1:${port}:127.0.0.1:8080" "ec2-user@$host"')])
    else:
        lines.append(say('Keep private connectivity to the original Console API on TCP 8080 until Kafka is gone.',
                         '在 Kafka 确认删除前，请保持原 Console API 的私网 TCP 8080 可达。'))
    files = {'kafka': 'native-kafka-inputs.json', 'console-init': 'console.public.json',
             'runtime-iam': 'runtime-iam.inputs.json'}
    for name in order:
        lines.append('### ' + name)
        if name == 'console-init':
            lines.append(say('This removes only the local delivery receipt. No SSH transfer runs on deletion.',
                             '本阶段只移除本地投递回执，删除时不会重新投递。'))
        if name == 'console' and info.get('route53_ingress'):
            lines.append(endpoint_notice(info))
        if name == 'dns':
            lines.append(tr('Remove DNS last. Verify the original ID, ownership tag and sole VPC association. Stop if anything except the original NS and SOA remains, or ownership is uncertain. Never force deletion.'))
        args = ' -var-file=../../state/records/' + files[name] if name in files else ''
        lines.extend(destroy_commands(name, args))
    lines.append(say('Retain S3 and its state. Storage charges may continue. Never remove shared resources.',
                     '保留 S3 数据和原状态，存储仍可能计费。不要删除任何共享资源。'))
    return '\n\n'.join(filter(None, lines)) + '\n'


def stage_commands(name, info, destroy=False):
    base = 'terraform -chdir=terraform/' + name
    iam_input = ('console' in info.get('runtime_iam', {}).get('names', {}) and
                 'cluster-sg' in info.get('terraform_groups', {}))
    setup = [base + ' init', base + ' validate']
    args = ''
    if name == 'runtime-iam' and iam_input and not info['runtime_iam'].get('group_output'):
        args = ' -var="cluster_group_id=$(terraform -chdir=terraform/cluster-sg output -raw group_id)"'
    if name == 'runtime-iam' and info.get('private_zone'):
        args += ' -var="zone_id=$(terraform -chdir=terraform/dns output -raw zone_id)"'
    if name == 'console-init':
        args = ' -var-file=../../secrets/console.public.json'
    if name == 'kafka':
        if not destroy:
            setup.append('terraform -chdir=terraform/console-init output -json kafka_inputs > secrets/kafka.public.json')
        args = ' -var-file=../../secrets/kafka.public.json'
    if destroy:
        return destroy_commands(name, args)
    plan = base + ' plan' + args + ' -out=review.tfplan'
    lines = [commands(*setup, plan, base + ' show review.tfplan'),
             say('Apply only this approved plan', '核对并批准这份计划后，再单独执行'),
             commands(base + ' apply review.tfplan')]
    if not destroy:
        outputs = {'dns': ['zone_name', 'zone_id'], 'data': ['bucket_name'], 'cluster-sg': ['group_id'], 'fs-sg': ['group_id'],
                   'runtime-iam': [k + '_profile' for k in info.get('runtime_iam', {}).get('names', {})],
                   'storage': ['data_volume_id'] if info.get('storage', {}).get('kind') == 'ebs' else ['file_system_id', 'access_point_id'],
                   'console': ['instance_id', 'file_system_id' if 'storage' in info and info['storage'].get('kind') != 'ebs' else 'data_volume_id',
                               'public_ip' if info.get('runtime_delivery') == 'ssh-stdin-v1' else 'private_ip'],
                   'kafka': ['instance_id', 'instance_status']}
        if name == 'dns':
            lines.append(commands(base + ' output -json console_dns_policy', base + ' output -json cluster_dns_policy'))
        if name in outputs:
            lines.append(commands(*(base + ' output -raw ' + key for key in outputs[name])))
    return lines


def endpoint_notice(info):
    from native_endpoint_rule import consent
    return consent(info['route53_ingress']) + '\n\n' + say(
        'Before Console apply, recheck group ownership and all attached interfaces. Review exactly one aws_vpc_security_group_ingress_rule.console_https referencing aws_security_group.console.id. Stop on changes and discard the stale plan. After Kafka removal, verify the same rule ID, tags and source before Console destroy. Never import or delete the endpoint or its group.',
        '应用 Console 计划前，复核端点组的归属和所有网卡关联。只允许新增一条来源为 aws_security_group.console.id 的 aws_vpc_security_group_ingress_rule.console_https。若有变化，停止使用旧计划。删除 Kafka 后，销毁 Console 前复核同一规则的 ID、标签和来源。不要导入或删除端点或端点组。')


def guide(info, state, features):
    from resource_strategy import markdown
    public = info['runtime_delivery'] == 'ssh-stdin-v1'
    roles = info.get('runtime_iam', {}).get('names', {})
    names = sequence(info)
    source = state.get('console_security_group', {}).get('SourceCidr')
    from core import request_body
    nodes = request_body(state)['spec']['reservedNodeCount']
    lines = [
        '# ' + say('Deploy AutoMQ with Terraform', '使用 Terraform 部署 AutoMQ'),
        say('For independent Terraform execution, start in the export root. If the wizard already executed these roots, use the original state/records/TERRAFORM-REMOVAL.md instead of the commands below. Do not copy a live deployment.',
            '独立执行 Terraform 时，在导出根目录运行以下命令。若已由向导代执行，请改用原目录的 state/records/TERRAFORM-REMOVAL.md，不要复制已部署的目录。'),
        f"{info['name']} · AWS {info['account']} · {info['region']} · {info['vpc']}",
        say('Create one EC2 Console and a Kafka cluster. AWS bills for compute, disks, S3 and traffic. Check AutoMQ subscription charges separately.',
            '新建 1 台 EC2 Console 和一个 Kafka 集群。EC2、磁盘、S3 和流量会产生 AWS 费用，请另行核对 AutoMQ 订阅费用。'),
        ' → '.join(names),
        *([endpoint_notice(info)] if info.get('route53_ingress') else []),
        say('Kafka nodes', 'Kafka 节点') + f" · {nodes} × {state['instance_type']}" +
        ' · ' + state['wal'].replace('WAL', ' WAL') + ' · ' + ' / '.join('mTLS (SSL)' if p == 'SSL' else p for p in info['listeners']),
        say('Reuse the VPC and subnets. Create a billable Route 53 private zone for Kafka only. Keep existing resources under their original owners.',
            '复用 VPC 和子网，新建 Kafka 专用私有托管区。Route 53 会产生费用。已有资源仍由原持有人管理。')
        if info.get('private_zone') else say('Reuse the selected VPC, subnets and DNS zone. Keep other existing resources, including any referenced roles, groups, key pairs and buckets, under their original owners.',
            '复用选定的 VPC、子网和 DNS 托管区。已引用的角色、安全组、密钥对和桶仍由原持有人管理。'),
        *markdown(state),
        '## ' + say('Before you start', '开始前'),
        say('Run each command from the package root, stopping if any command fails. Use OpenSSH and an SSH agent, Terraform 1.9–1.x, hashicorp/aws 6.13.0 and automq/automq 0.4.10. Use approved provider sources and retain the lock files.',
            '在交付包根目录执行命令。准备 OpenSSH、SSH agent、Terraform 1.9 至 1.x、hashicorp/aws 6.13.0 和 automq/automq 0.4.10。使用可信来源并保留依赖锁文件。'),
        say('The account, Region and listener selection are recorded in terraform/delivery.json. Each main.tf.json declares resources. The infrastructure stages also include ordinary.auto.tfvars.json and manifest.json. The console-init stage only records delivery.',
            'terraform/delivery.json 记录账号、区域和接入协议。各阶段的 main.tf.json 定义资源。基础设施阶段另有 ordinary.auto.tfvars.json 和 manifest.json，分别记录配置和资源清单。console-init 只记录投递。'),
        say('Check your AWS identity and Region against delivery.json. Review terraform/permissions.json and iam/ with your administrator. Runtime policies do not grant the operator deployment rights. Do not import matching names.',
            '核对 AWS 身份和区域是否与 delivery.json 一致。请与管理员审阅 terraform/permissions.json 和 iam/。运行时策略不能代替部署权限。遇到同名资源请停止，切勿导入。'),
        say('After a failure, stop. If init failed, check the provider source and lock. For an SSH failure, check the approved route, host identity and key before sending any settings. Never widen access to recover.',
            '初始化失败时检查 Provider 来源和锁文件。SSH 失败时先核查已批准的网络路径、主机身份和密钥，确认后再传输配置。请勿扩大访问范围。'),
        say('Allow the instance to reach its package repositories and the Console image. Check the subscription before submitting Kafka.',
            '确认实例可以访问软件仓库和 Console 镜像，提交 Kafka 前检查订阅状态。'),
        say('Confirm Console and Kafka can reach the required AWS APIs including Route 53 for TLS hostname checks. A private DNS zone alone does not provide API access. Check DNS, outbound access and endpoint rules separately.',
            '核实 Console 和 Kafka 到所需 AWS API 的网络路径。TLS 域名校验需要访问 Route 53 API，私有托管区只能提供解析。请分别核对 DNS、出站路由和端点规则。'),
        say('If Route 53 uses a private DNS endpoint, confirm its groups allow TCP 443 from the Console source as well as TLS brokers. Check endpoint policies and egress separately.',
            '若 Route 53 使用启用私有 DNS 的接口端点，确认端点安全组允许 Console 和启用 TLS 的 Broker 分别访问 TCP 443。另行检查端点策略和出站规则。'),
        say('Testing only. Your approved IPv4 /32 can reach TCP 22 and 8080. The browser uses HTTP without a tunnel. Passwords and session cookies travel in cleartext. Use test credentials only. Keep the management API on the protected local connection.',
            '仅供测试。TCP 22 和 8080 只允许已确认的 IPv4 /32 访问。浏览器通过 HTTP 直连，登录密码和会话信息会明文传输，请勿复用正式密码。管理 API 仍走加密通道。') if info.get('console_web') else
        say('Use an approved SSH tunnel. Keep the Web UI on loopback only.', '通过已批准的 SSH 隧道访问，网页端口仅绑定本机回环地址。') if public else
        say('Private access requires an approved route to the instance on TCP 22 for initialization and 8080 for Console. Use a trusted private network. Stop if unreachable.',
            '私网访问要求管理员从已批准的网络连接实例。TCP 22 用于初始化，8080 用于 Console 网页和 API。无法连通时先停止。'),
        say('Management source', '管理来源') + ' · ' + source if source else '',
        say('Use a private terminal. Disable debug logging and tracing. Provider 0.4.10 can store plaintext TLS keys in saved plans and state. Require encrypted storage including backups. Never use show -json or publish output. Stop on drift, unexpected changes or ambiguous ownership.',
            '仅在私密终端操作，关闭调试日志和命令跟踪。Provider 0.4.10 可能在计划和状态中保存明文 TLS 私钥。计划、状态和备份必须加密保管，不要使用 show -json 或分享输出。遇到漂移、意外变更或归属不明时请停止。'),
        commands('umask 077'),
        '## ' + say('Deploy in order', '按顺序部署'),
        say('Stop on any error. Inspect each saved plan before the separate apply command. Applying a saved plan makes the changes without prompting again.',
            '任一步失败请停止。先检查保存的计划，确认无误后单独执行对应的 apply 命令。应用保存的计划时，Terraform 不会再次询问。')
    ]
    for number, name in enumerate(names, 1):
        lines.append(f'### {number}. {name}')
        if name == 'data':
            lines.append(say('Create the private encrypted Kafka bucket. Check bucket_name against ',
                             '新建禁止公开访问且启用加密的 Kafka 数据桶。核对 bucket_name 应为 ') + info['retained_data_bucket']['name'])
        elif name == 'storage':
            from native_storage import notice
            lines.append(notice(info))
        elif name == 'dns':
            from native_private_zone import instructions
            lines.extend([info['private_zone']['name'], instructions(info)])
        elif name in ('cluster-sg', 'fs-sg'):
            lines.append(say('Check the VPC, sources and ports. The next steps read group_id from this root.',
                             '核对 VPC、来源网段和端口。后续步骤会从这里读取 group_id。'))
            if name == 'cluster-sg' and 'console' not in roles:
                lines.append(say('Have the administrator check ec2:RunInstances on this exact group ARN for the existing Console role.',
                                 '请管理员核对已有 Console 角色对该安全组准确 ARN 的 ec2:RunInstances 权限。'))
        elif name == 'runtime-iam':
            if info['runtime_iam'].get('group_output'):
                lines.append(tr('Terraform reads group_id from the local cluster-sg state. Check the exact security group ARN in the Console policy.'))
            lines.append(say('Create only the listed roles and instance profiles. Check the policies and wait for each profile to contain its role.',
                             '仅创建以下角色及对应实例配置文件。核对策略，等待每个实例配置文件包含对应角色。') + '\n\n' + '\n'.join('- ' + n for n in roles.values()))
        elif name == 'console':
            if 'storage' in info:
                from native_storage import notice
                lines.append(notice(info))
            else:
                lines.append(say('Check the EC2 instance, data disk, key and security group. Keep instance_id and data_volume_id for recovery.',
                                 '核对 EC2 实例、数据盘、密钥对和安全组。保留 instance_id 和 data_volume_id 供恢复使用。'))
            if info.get('operator_key'):
                key_name = info['operator_key']
                keydir = '"$HOME/.automq-console-keys/' + key_name + '"'
                lines += [say('Once only, in a new private directory outside the package. Stop if the directory or destination key exists. Protect the private key with a passphrase and back it up. On resume, reuse the same key and check both fingerprints.',
                              '仅首次在包外创建专用密钥。目录或目标公钥已存在时停止。设置私钥口令并安全备份。续跑时使用原密钥，核对两处指纹。'),
                          commands('mkdir -p -m 700 "$HOME/.automq-console-keys"',
                                   'mkdir -m 700 ' + keydir,
                                   'ssh-keygen -t ed25519 -C "" -f ' + keydir + '/id_ed25519',
                                   'cp -n ' + keydir + '/id_ed25519.pub terraform/console/' + key_name + '.pub',
                                   'ssh-keygen -lf ' + keydir + '/id_ed25519.pub',
                                   'ssh-keygen -lf terraform/console/' + key_name + '.pub')]
        elif name == 'console-init':
            key = ('"$HOME/.automq-console-keys/' + info['operator_key'] + '/id_ed25519"'
                   if info.get('operator_key') else '"$APPROVED_SSH_KEY"')
            lines += [
                say('This local Terraform root reads the preceding local states. It verifies the instance ID and transfers secrets/console/runtime.env with the file provisioner. No new AWS resource is created.',
                    '本阶段只读前序本地状态。Terraform 核对实例 ID，通过 file 投递 secrets/console/runtime.env，不新建 AWS 资源。'),
                say('Check the EC2 system log of this exact instance via a trusted channel. Wait for AUTOMQ_CONSOLE_HOST_V1 and pin its unique Ed25519 key. Stop on missing or conflicting keys. Save the following public fields in secrets/console.public.json. Replace all placeholders.',
                    '通过可信渠道查看这台 EC2 的系统日志。等到 AUTOMQ_CONSOLE_HOST_V1 出现，核对唯一的 Ed25519 主机公钥。缺失或冲突时停止。将以下公开字段填入 secrets/console.public.json，替换全部占位值。'),
                '~~~json\n{"instance_id":"<EC2 instance_id>","host_key":"ssh-ed25519 <AUTOMQ_CONSOLE_HOST_V1 base64>","transfer_host_key":"<verified transfer public key>"}\n~~~',
                say('Use a dedicated SSH agent with just the approved operator key. For a reused key set APPROVED_SSH_KEY to its private path. Do not forward the agent. Check the fingerprint before planning.',
                    '使用仅加载本次密钥的专用 SSH agent，不要转发。复用密钥时将 APPROVED_SSH_KEY 设为本机私钥路径。规划前核对指纹。'),
                commands('ssh-add ' + key, 'ssh-add -l'),
                say('Terraform 1.11 can negotiate ECDSA before Ed25519. Set HOST to the verified instance IP. In a new owner-only secrets/console.known_hosts file put one line: IP ssh-ed25519 BASE64 (use the published key above). Read the transfer key only over this pinned connection.',
                    'Terraform 1.11 可能优先协商 ECDSA。将 HOST 设为已核对的实例 IP。新建仅本人可读写的 secrets/console.known_hosts，写入一行 IP ssh-ed25519 BASE64，使用上面核对过的公钥。仅通过此连接读取投递公钥。'),
                commands('ssh -F /dev/null -T -o BatchMode=yes -o ForwardAgent=no -o StrictHostKeyChecking=yes -o HostKeyAlgorithms=ssh-ed25519 -o GlobalKnownHostsFile=/dev/null -o UserKnownHostsFile=secrets/console.known_hosts "ec2-user@$HOST" cat /etc/ssh/ssh_host_ecdsa_key.pub'),
                say('Set transfer_host_key to the first two fields (ecdsa-sha2-nistp256 and Base64). Only on a verified Ed25519-only server, repeat host_key instead. Stop on authentication failure, mismatch or uncertainty. Do not change the fingerprint or disable SSH verification.',
                    '把前两列（ecdsa-sha2-nistp256 和 Base64）填入 transfer_host_key。仅当已确认服务器只提供 Ed25519 时才填入与 host_key 相同的值。认证失败、指纹不符或无法核实时停止，勿更换指纹或关闭校验。')]
        elif name == 'kafka':
            lines += [say('Check the Console environment ID and subscription. In a protected session, map CONSOLE_INITIAL_ACCESS_KEY and CONSOLE_INITIAL_SECRET_KEY in secrets/console/runtime.env to AUTOMQ_BYOC_ACCESS_KEY and AUTOMQ_BYOC_SECRET_KEY respectively using your credential manager. Use the same identity for removal. Never source the file or put credentials in commands.',
                          '核对 Console 环境 ID 和订阅。在受保护的会话中用凭据管理器将 secrets/console/runtime.env 中的 CONSOLE_INITIAL_ACCESS_KEY 和 CONSOLE_INITIAL_SECRET_KEY 分别注入 AUTOMQ_BYOC_ACCESS_KEY 和 AUTOMQ_BYOC_SECRET_KEY。卸载时使用同一身份。不要执行该文件或将凭据写入命令。'),
                      say('The public output binds the endpoint and security groups. Leave redacted fields null. Terraform reads the matching protected files at plan time. Verify every reference before apply.',
                          '公开输出绑定接入地址和安全组。保留脱敏字段的 null 值，Terraform 规划时会读取对应的受保护文件。执行前逐项核对引用。')]
            if 'private_key' in features['security']:
                lines.append(say('Server material in secrets/kafka/ · ', 'secrets/kafka/ 中的服务端材料来自') +
                             (say('generated for testing only', '向导生成的测试证书，仅供测试') if using_test_tls(state) else
                              say('the supplied certificate and key', '本次提供的证书及配套私钥')) +
                             ' · ' + ', '.join(v for k, v in TLS_FILES.items() if k in features['security']))
        lines.extend(stage_commands(name, info))
        if name == 'console-init':
            lines.append(say('A successful transfer does not prove readiness. The instance receiver /usr/local/sbin/automq-receive-runtime checks the digest before starting Console on the mounted disk. If interrupted, check the instance, receipt and service first. Stop on changed targets. Retry only the original delivery after confirming the failure and reviewing a new plan.',
                             '投递成功后还需确认服务就绪。实例上的 /usr/local/sbin/automq-receive-runtime 核验摘要，挂载数据盘后才启动 Console。中断时先核对目标、投递记录和服务。目标变化时停止，确认投递失败后仅对原目标重新审阅计划。'))
            lines += ['<a id="console-access"></a>', '## ' + say('Open Console', '如何访问 Console')]
            if info.get('console_web'):
                lines += [say('Browser only · Check the current EC2 instance ID, public IP, VPC and dedicated group against Terraform before opening the address. Stop if they differ. No browser forwarding is needed.',
                              '仅供浏览器访问 · 登录前核对 EC2 当前实例 ID、公网 IP、VPC 和专用安全组与 Terraform 一致。若有变化请停止。浏览网页不需要保持终端开启。'),
                          commands('terraform -chdir=terraform/console output -raw instance_id',
                                   'terraform -chdir=terraform/console output -raw public_ip'),
                          'http://<public_ip>:8080/auth/login',
                          say('Management API only · For standalone Terraform, use the SSH command below for Kafka plan, apply and removal. Never set console_endpoint to the public HTTP URL. The wizard manages this connection automatically.',
                              '仅供管理 API 使用 · 独立执行 Terraform 时，Kafka 规划、部署和卸载需要下方 SSH 连接。不要将 console_endpoint 改成公网 HTTP 地址。向导代执行时会自动建立并关闭该连接。')]
            if not public:
                lines += [say('Verify the instance and private address from the approved private network before opening the page.',
                              '请从已获授权的私网核对实例与私有地址后再打开网页。'),
                          commands('terraform -chdir=terraform/console output -raw private_ip')]
            if public:
                lines += [say('Pin the same public host key for public_ip in known_hosts. Keep the tunnel open in another terminal until Kafka operations finish. Reopen it for removal.',
                              '在 known_hosts 中为 public_ip 固定同一主机公钥。另开终端保持隧道，直至 Kafka 操作完成。卸载时重新连接。'),
                          commands('host=$(terraform -chdir=terraform/console output -raw public_ip)',
                                   'ssh -N -o ExitOnForwardFailure=yes -o StrictHostKeyChecking=yes -o IdentitiesOnly=yes -i ' + key +
                                   ' -L 127.0.0.1:18080:127.0.0.1:8080 "ec2-user@$host"')]
            lines += [*([('http://127.0.0.1:18080' if public else 'http://<private_ip>:8080') + '/auth/login']
                         if not info.get('console_web') else []),
                      say('Confirm Console is ready. Sign in as admin. Use a secure viewer for CONSOLE_INITIAL_PASSWORD in secrets/console/runtime.env.',
                          '确认 Console 已就绪，使用 admin 登录。请在安全查看器中查看 secrets/console/runtime.env 的 CONSOLE_INITIAL_PASSWORD。')]
    lines.extend(kafka_access(info))
    lines += ['### ' + say('Before removal', '卸载前准备'),
              say('Back up data. Review each removal separately. Wait for Kafka and its nodes to disappear before removing Console. Keep the connection and SSH key until then.',
                  '先备份数据。逐阶段审阅删除计划，确认 Kafka 及节点已删除后再卸载 Console。在此之前保留连接及 SSH 密钥。')]
    lines.append('### ' + say('Only after a failed transfer', '仅在投递失败时重试'))
    lines.append(say('If delivery failed, inspect automq-transfer.service and automq-console.service through your approved management channel. Only if no valid file was installed and the same host is confirmed, review a replacement of the local receipt using the following plan. Do not resend settings to troubleshoot a service failure.',
                     '投递异常时，通过已批准的管理通道检查 automq-transfer.service 和 automq-console.service。仅在确认未安装有效文件且目标未变时，用下面的计划重新审阅本地投递记录的替换。服务启动失败时不要重复投递。'))
    lines.append(commands('terraform -chdir=terraform/console-init plan -var-file=../../secrets/console.public.json -replace=terraform_data.delivery -out=retry.tfplan',
                          'terraform -chdir=terraform/console-init show retry.tfplan'))
    lines.append(say('Only after reviewing this retry plan, use terraform -chdir=terraform/console-init apply retry.tfplan.',
                     '仅在核对并批准本次重试计划后，执行 terraform -chdir=terraform/console-init apply retry.tfplan。'))
    order = removal_order(names)
    lines.extend(removal_intro(order))
    lines.append(say('These commands use the independent operator inputs under secrets/. Wizard installations require the original state/records/TERRAFORM-REMOVAL.md and saved inputs, including the actual tunnel port for public SSH.',
                     '以下命令使用独立交付时的 secrets/ 输入。向导代执行的安装请改用原目录 state/records/TERRAFORM-REMOVAL.md 及保存的输入，公网 SSH 需沿用实际隧道端口。'))
    lines.append(say('Keep the original SSH public key file and secrets/ inputs. The console-init stage tracks a local delivery receipt only. Removing Console deletes its EC2 instance and dedicated disk.',
                     '保留原 SSH 公钥文件和 secrets/ 输入。console-init 仅记录本地投递回执。卸载 Console 会删除 EC2 实例和专用磁盘。'))
    for name in order:
        lines.append('### ' + name)
        if name == 'dns':
            lines.append(tr('Remove DNS last. Verify the original ID, ownership tag and sole VPC association. Stop if anything except the original NS and SOA remains, or ownership is uncertain. Never force deletion.'))
        lines.extend(stage_commands(name, info, destroy=True))
    lines.append(say('Retain S3 data and its state. Storage can still cost money. Permanent retirement requires separate approval, ownership checks and a dedicated procedure. Never remove protection or delete shared resources.',
                     '保留 S3 数据及其状态，存储仍可能计费。永久退役须另行确认、核实归属并走专门流程。请勿关闭保护或删除共享资源。'))
    return '\n\n'.join(filter(None, lines)) + '\n'


def independent_client(info):
    listeners = info['listeners']
    lines = ['## ' + say('Independent tester', '独立验收人员'),
             say('Use an approved host with access to the private broker names and ports. Install the pinned library from terraform/verification/requirements.txt in an isolated Python environment. No SSM or new EC2 instance is required for this test.',
                 '在能访问所有 Broker 私网域名和端口的授权主机上，按 terraform/verification/requirements.txt 在隔离 Python 环境安装指定版本的客户端。此方式无需 SSM 或新建 EC2。'),
             say('Obtain approval to create, describe, write, read and delete temporary automq-verify- topics. Use test identities only. Never share Console credentials, server keys or CA signing keys.',
                 '请先取得创建、查看、写入、读取和删除 automq-verify- 临时主题的授权。仅使用测试身份，不要分发 Console 凭据、服务端私钥或 CA 签名私钥。'),
             say('Copy only verification_client.py and requirements.txt from this directory into an empty working directory. No Terraform state, deployment package or AWS credentials are needed.',
                 '从本目录只取 verification_client.py 和 requirements.txt，放到空工作目录。无需 Terraform 状态、部署包或 AWS 凭据。')]
    if any(p != 'PLAINTEXT' for p in listeners):
        lines.append(say('Have the operator securely mount the following test identities read-only under /run/automq-client/ (directory 0700, files 0600). Use JSON strings for PEM contents.',
                         '请管理员通过安全渠道将以下测试身份只读挂载到 /run/automq-client/（目录 0700，文件 0600）。证书和密钥字段填写 PEM 内容的 JSON 字符串。'))
    for protocol in listeners:
        if protocol == 'SSL':
            lines.append('- SSL.json · ' + say('mTLS client certificate, matching key and trust chain in certificate, key and ca.',
                                              'mTLS 客户端证书 certificate、匹配的私钥 key 和信任链 ca。'))
            if info.get('test_mtls') and info.get('runtime_delivery'):
                lines.append(say('The operator can provide secrets/verification/SSL.json separately. Check the ACL for CN ',
                                 '部署人可单独交接原导出目录的 secrets/verification/SSL.json。请核对该客户端的 ACL，证书 CN 为 ') + 'automq-test-' + info['test_mtls']['id'])
        elif protocol != 'PLAINTEXT':
            fields = 'username, password, mechanism (SCRAM-SHA-256 / SCRAM-SHA-512 / PLAIN)'
            if protocol == 'SASL_SSL':
                fields += say(' and ca (PEM trust chain)', '，另需 ca（PEM 信任链）')
            lines.append('- ' + protocol + '.json · ' + fields)
    example = dict(cluster_id='KAFKA_PROTOCOL_ID', endpoints={p: 'HOST:PORT' for p in listeners})
    lines.extend([
        say('Save this example as target.json. Fill in the owner-confirmed Kafka protocol cluster ID (distinct from the AutoMQ instance ID) and approved addresses for each listener (host:port, comma-separated without spaces). Never include credentials. Process arguments contain the encoded request.',
            '在工作目录保存下例为 target.json。请向集群所有者核实 Kafka 协议 ID，勿填 AutoMQ 实例 ID。按协议填入接入地址，多个 host:port 用英文逗号分隔，不加空格。编码后的请求会出现在进程参数中，切勿填入凭据。'),
        '~~~json\n' + json.dumps(example, indent=2) + '\n~~~',
        say('Run from that directory. Each invocation creates a new run ID.', '在该目录执行以下命令。每次运行都会生成新的验收 ID。'),
        commands("""python3 -IB verification_client.py "$(python3 -IB - <<'ENCODE'
import base64, json, uuid
with open("target.json", encoding="utf-8") as f:
    spec = json.load(f)
target = dict(run_id=uuid.uuid4().hex, cluster_id=spec["cluster_id"], endpoints=spec["endpoints"])
print(base64.b64encode(json.dumps(dict(target=target, cleanup=None)).encode()).decode())
ENCODE""", ')"'),
        say('In the final JSON line, require done=true and check every expected protocol under listeners for status=passed, count=100 and cleanup=clean. Exit code zero alone does not establish success. Save this output privately. This method does not write a wizard report. If interrupted, preserve the run and topic IDs and have the owner reconcile pending topics before retry.',
            '检查最后一行 JSON。确认 done=true，且 listeners 下所有预期协议均为 status=passed、count=100、cleanup=clean。仅凭退出码 0 无法判断通过。请私下保存输出，此方式不生成向导报告。若中断，请保留运行 ID 和主题 ID，让管理员核对残留后再重试。'),
    ])
    return lines


def client_guide(info):
    lines = ['# ' + say('Check Kafka from the client network', '从客户端网络验收 Kafka'),
             *independent_client(info)]
    lines.extend([
        '## ' + say('Deployment operator authorized to test', '兼任验收的部署人'),
        say('Use the deployed package with its original Terraform state. Put the test identity files listed above in secrets/verification/ (0600). Run from the package root.',
            '使用带原 Terraform 状态的部署包。将上述测试身份文件放在 secrets/verification/（0600）。从包根目录执行。'),
        say('Set AUTOMQ_INSTANCE_ID to the confirmed AutoMQ instance_id and KAFKA_CLUSTER_ID to the independent Kafka protocol ID from the cluster owner. Confirm that the Terraform endpoints match Console. Run only after approval to create and remove temporary topics.',
            '将 AUTOMQ_INSTANCE_ID 设为核实过的 AutoMQ 实例 ID，KAFKA_CLUSTER_ID 设为集群所有者确认的 Kafka 协议 ID。核对 Terraform 端点与 Console 一致，获准创建和清理临时主题后再执行。'),
        commands('python3 -IB prepare.py verify --confirmed-cluster-id "$AUTOMQ_INSTANCE_ID" --kafka-id "$KAFKA_CLUSTER_ID"'),
        say('Check status, count and cleanup per protocol in the printed report under secrets/verification/.',
            '按输出路径打开 secrets/verification/ 下的报告，逐项核对协议状态、消息条数和清理结果。'),
        '## ' + say('Cleanup for either route', '两种方式的清理范围'),
        say('Each listener sends and reads back 100 records on a separate temporary topic, then attempts to delete it. After interruption, verify ownership and topic IDs before manual cleanup. Revoke temporary access separately.',
            '每个协议使用独立临时主题，发送、读回并比对 100 条消息，然后尝试删除主题。中断后请先核实主题 ID 及归属，再清理残留。临时授权需另行回收。'),
        *wizard_reports(info),
    ])
    return '\n\n'.join(lines) + '\n'
