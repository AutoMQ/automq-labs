# OCI WAL 清理工具

清理 AutoMQ 已完成 Trim 的历史 WAL 对象。仅支持单 Epoch、未分片、文件名为 `start-end` 的 V1 WAL。工具会校验持久化 Trim 上限，并在删除时通过 `If-Match` 核对 ETag。

**升级、故障切换或恢复期间请暂停清理。** 执行 `delete` 会删除清单中所有通过校验的对象，无法撤销。

## 准备

需要 Python 3.11 或更高版本。预览需要列举和读取对象的权限，执行还需要删除权限。

~~~bash
python3 -m pip install oci==2.194.0
~~~

## 配置 OCI 凭证

已有 OCI API 签名配置时，使用 `~/.oci/config` 中方括号内的配置名。例如 `[DEFAULT]` 对应 `--profile DEFAULT`。工具使用 OCI 原生 API，无法直接使用 S3 访问密钥。

首次配置时，按以下步骤操作。

1. 在 OCI 控制台打开个人资料中的 **API Keys**，选择 **Add API Key**。
2. 选择 **Generate API Key Pair**，将私钥下载到执行脚本的主机并妥善保管。
3. 点击 **Add**，将配置预览中的内容保存到 `~/.oci/config`。保留已有配置，避免重复添加同名配置段。
4. 将 `key_file` 改为私钥的绝对路径。仅允许当前用户读取私钥。请勿发送私钥或提交到仓库。

详见 [OCI API 签名密钥指南](https://docs.oracle.com/en-us/iaas/Content/API/Concepts/apisigningkey.htm)。

## 设置清理范围

将已核实的 `scope.json` 放在仓库外。`cutoff` 是 UTC 截止时间，`limits` 每行依次填写集群 ID、节点 ID、Epoch 和历史 Trim Offset 上限。以下为虚构示例。

~~~json
{"region":"us-phoenix-1","cutoff":"2025-01-01T00:00:00Z","limits":[["AAAAAAAAAAAAAAAAAAAAAA",0,123,67108864]]}
~~~

以下示例使用 Bash。将目标参数替换为实际值。清单包含对象路径，请保存在本地。

~~~bash
TARGET=(--profile DEFAULT --namespace '<命名空间>' --bucket '<桶名>' --scope "$HOME/scope.json")
~~~

## 执行

工具会自动校验清单。若已有旧版清单，请换用新文件名重新生成。

1. 生成清单（只读扫描）。核对桶名、各节点候选数量和清理范围。若 `candidates=0`，结束操作。

~~~bash
python3 cleanup_wal.py plan "${TARGET[@]}" --plan "$HOME/before.jsonl"
~~~

2. 确认集群正常后，手动填写桶名，删除清单中的对象。

~~~bash
python3 cleanup_wal.py delete "${TARGET[@]}" --plan "$HOME/before.jsonl" --confirm-bucket '<桶名>'
~~~

3. 用新文件名重新扫描。确认各节点均显示 `candidates=0`。

~~~bash
python3 cleanup_wal.py plan "${TARGET[@]}" --plan "$HOME/after.jsonl"
~~~

网络中断或限流解除后，使用原清单重跑中断的步骤。若出现 HTTP 412、Epoch 变化或校验失败，请停止操作并核对清理范围。
