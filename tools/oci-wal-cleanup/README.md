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

以下为虚构示例。请使用核实过的清理范围。每行上限依次为集群 ID、节点 ID、Epoch 和 Trim Offset。将配置保存为当前目录的 `scope.json`。请勿将配置和清单提交到仓库。

~~~json
{
  "namespace": "<命名空间>",
  "bucket": "<桶名>",
  "region": "us-phoenix-1",
  "cutoff": "2025-01-01T00:00:00Z",
  "limits": [
    ["AAAAAAAAAAAAAAAAAAAAAA", 0, 123, 67108864]
  ]
}
~~~

## 执行

1. 生成只读扫描清单 `plan.jsonl`。核对目标桶和各节点候选数量。若总数为零，结束操作。

~~~bash
python3 cleanup_wal.py plan
~~~

2. 确认集群正常后，输入实际桶名。工具会重新扫描并删除清单中通过校验的对象。

~~~bash
python3 cleanup_wal.py delete --confirm-bucket '<桶名>'
~~~

3. 重新扫描，确认各节点均显示 `candidates=0`。

~~~bash
python3 cleanup_wal.py plan --plan after.jsonl
~~~

扫描不会覆盖已有清单。网络中断或限流解除后，使用原清单重跑删除命令。遇到 HTTP 412、Epoch 变化或校验失败时，停止操作并核对清理范围。
