# OCI WAL 清理工具

先隔离已完成 Trim 的 WAL 对象，观察 7 天后再手动删除。仅支持单 Epoch、未分片、文件名为 `start-end` 的 V1 WAL。

**升级、故障切换或恢复期间请暂停操作。** 对象移出原目录后，Broker 恢复时将无法读取它们。工具会检查活动 WAL 的起点和连续性。

## 准备

使用 Linux 或 macOS 和 Python 3.11 以上版本。确认桶支持 OCI 原生重命名。预览需要列举和读取权限，隔离和恢复需要重命名权限，最终清理需要删除权限。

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

## 隔离和删除

所有命令从 `scope.json` 读取桶名。将 `scope.json`、`plan.jsonl` 和移动时生成的 `plan.jsonl.sqlite` 保存在同一台主机的持久目录中。后续操作依赖这些文件。请勿同时启动多个清理进程或修改这些文件。

1. 生成只读清单。核对桶名、节点和候选数量。若总数为零，结束操作。

~~~bash
python3 cleanup_wal.py plan
~~~

2. 确认集群正常，且桶的生命周期规则不会提前清除 `wal-quarantine/` 下的对象。将候选对象移入同一桶的独立隔离目录。

~~~bash
python3 cleanup_wal.py move
~~~

3. 记录隔离目录、对象数量和最早可删除时间。工具核对隔离对象后，按 OCI 服务端时间开始计时。观察 7 天，检查生产、消费以及 Broker 的 WAL 和恢复日志。
4. 观察期满且集群正常时，手动删除本批隔离对象。工具不会自动删除。开始删除后无法完整恢复。

~~~bash
python3 cleanup_wal.py delete
~~~

5. 确认命令成功并输出 `delete count=`。工具已核对隔离目录为空。用新文件名重新扫描，确认各节点均显示 `candidates=0`。

~~~bash
python3 cleanup_wal.py plan --plan after.jsonl
~~~

## 调整速度与查看进度

`move`、`restore` 和 `delete` 默认使用 4 个线程，每秒最多发起 10 次写请求。`--workers` 设置并发数，`--qps` 限制整个进程的写请求速率，含重试。读取请求不计入此限制。

如需提速，可在移动时使用以下参数代替默认命令。

~~~bash
python3 cleanup_wal.py move --workers 8 --qps 50
~~~

写入期间，终端每 30 秒显示本次已完成数、总数、平均速度和预计剩余时间。遇到 HTTP 429 时，所有线程暂停发起新请求。工具会打印等待时间，每个请求最多重试 5 次。

## 中断与恢复

网络中断或限流解除后，使用原文件重跑中断的命令。遇到 Epoch 变化、活动 WAL 缺口、HTTP 412 或校验失败时，停止操作并联系 AutoMQ。

删除前，如需撤回隔离，请先与 AutoMQ 确认恢复窗口。以下命令将本批隔离对象移回原路径，遇到同名对象会停止。确认命令成功并输出 `restore count=`。

~~~bash
python3 cleanup_wal.py restore
~~~
