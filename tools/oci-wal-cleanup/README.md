# OCI WAL 清理工具

批量删除已完成 Trim 的历史 WAL 对象。仅支持单 Epoch、未分片、文件名为 `start-end` 的 V1 WAL。

**删除前请确认集群正常。升级、故障切换或恢复期间请暂停操作。** 工具直接删除原对象，无法撤销。

## 准备

使用 Linux 或 macOS 和 Python 3.11 以上版本。预览需要 `OBJECT_INSPECT` 和 `OBJECT_READ` 权限，删除还需要 `OBJECT_DELETE` 权限。

下载脚本并安装依赖（建议使用虚拟环境，避免触发系统 Python 的安装限制）：

~~~bash
curl -fsSLO https://raw.githubusercontent.com/AutoMQ/automq-labs/tools/oci-wal-cleanup/tools/oci-wal-cleanup/cleanup_wal.py
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install oci==2.194.0
~~~

## 配置 OCI 凭证

已有 OCI API 签名配置时，使用 `~/.oci/config` 中方括号内的配置名。默认读取 `[DEFAULT]`；若使用其他配置段，后续每条命令均需追加 `--profile <配置名>`。工具使用 OCI 原生 API，无法直接使用 S3 访问密钥。

首次配置时，按以下步骤操作。

1. 在 OCI 控制台打开个人资料中的 **API Keys**，选择 **Add API Key**。
2. 选择 **Generate API Key Pair**，将私钥下载到执行脚本的主机并妥善保管。
3. 点击 **Add**，将配置预览中的内容保存到 `~/.oci/config`。保留已有配置，避免重复添加同名配置段。
4. 将 `key_file` 改为私钥的绝对路径，并收紧权限（例如 `chmod 600 ~/.oci/config <私钥路径>`）。请勿发送私钥或提交到仓库。

详见 [OCI API 签名密钥指南](https://docs.oracle.com/en-us/iaas/Content/API/Concepts/apisigningkey.htm)。

## 设置清理范围

本次清理涉及两个集群的六个节点，截止时间为新加坡时间 2026 年 12 月 12 日零点。核对集群 ID 后，填写 `namespace` 和 `bucket`，将配置保存为当前目录的 `scope.json`。

`limits` 每行依次为集群 ID、节点 ID、Epoch 和 Trim Offset。其他集群请使用各自核实过的配置。

~~~json
{
  "namespace": "<命名空间>",
  "bucket": "<桶名>",
  "region": "ap-singapore-1",
  "cutoff": "2026-12-11T16:00:00Z",
  "limits": [
    ["NoRudIYbNXFi6uqt2B2RhD", 0, 1793890908166, 7207814855380201],
    ["NoRudIYbNXFi6uqt2B2RhD", 1, 1794253820031, 7207546822016938],
    ["NoRudIYbNXFi6uqt2B2RhD", 2, 1794255332879, 7210517128453070],
    ["sOgh1Zmg5ZgRRI6nYfAqA7", 0, 1793890673963, 2045125450638717],
    ["sOgh1Zmg5ZgRRI6nYfAqA7", 1, 1794255206196, 2043015816409142],
    ["sOgh1Zmg5ZgRRI6nYfAqA7", 2, 1793789954087, 2042720805825747]
  ]
}
~~~

## 预览、删除和验收

1. 生成只读清单 `plan.jsonl`。核对桶名、节点、Trim 上限和候选数量。若总数为零，结束操作。

~~~bash
python3 cleanup_wal.py plan
~~~

2. 确认范围无误后执行删除。工具先复核清单、持久化 Trim、活跃 WAL 起点和连续性，再为每个对象附带 ETag 条件，防止删除已变化的对象。

~~~bash
python3 cleanup_wal.py delete
~~~

3. 确认输出 `delete verified count=` 后重新扫描。检查每个节点都显示 `candidates=0`。

~~~bash
python3 cleanup_wal.py plan --plan after.jsonl
~~~

## 速度和异常处理

默认使用 4 个线程，每批最多 1000 个对象，每秒最多 2 次批量请求（含重试）。每 30 秒输出进度。可用 `--workers`、`--batch-size` 和 `--qps` 调整速度。

- 扫描阶段的只读请求（列举与读取头部）会自动重试瞬时网络错误、5xx 和 HTTP 429；批量删除遇到 HTTP 429 最多重试 5 次。
- 如需重新生成清单，请先删除旧的 `plan.jsonl`（或通过 `--plan` 指定新文件名）。
- 若网络中断，恢复后用原配置和清单重跑第 2 步。工具会跳过已删除的对象。
- 若对象变化或 WAL 校验失败，停止操作并联系 AutoMQ。
