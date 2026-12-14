# OCI WAL 清理工具

清理 AutoMQ 已完成 Trim 的历史 WAL 对象。仅支持单 Epoch、未分片、文件名为 `start-end` 的 V1 WAL。工具会校验持久化 Trim 上限，并在删除时通过 `If-Match` 核对 ETag。

**升级、故障切换或恢复期间请暂停清理。** 试删和正式清理都会删除对象，工具无法撤销。

## 准备

在 Bash 中使用 Python 3.12。配置 `~/.oci/config` 的 API 签名密钥。预览需要列举和读取对象的权限，执行还需要删除权限。

~~~bash
python3.12 -m pip install oci==2.194.0
~~~

将已核实的 `scope.json` 放在仓库外。`cutoff` 是 UTC 截止时间，`limits` 每行依次填写集群 ID、节点 ID、Epoch 和历史 Trim Offset 上限。以下为虚构示例。

~~~json
{"region":"us-phoenix-1","cutoff":"2025-01-01T00:00:00Z","limits":[["AAAAAAAAAAAAAAAAAAAAAA",0,123,67108864]]}
~~~

将目标参数替换为实际值。清单包含对象路径，请保存在本地。

~~~bash
TARGET=(--profile '<配置名>' --namespace '<命名空间>' --bucket '<桶名>' --scope "$HOME/scope.json")
~~~

## 执行

1. 生成清单（只读扫描）。核对桶名、各节点候选数量和前 10 个对象。若 `candidates=0`，结束操作。

~~~bash
python3.12 cleanup_wal.py plan "${TARGET[@]}" --plan "$HOME/before.jsonl"
~~~

2. 保存上一步输出的完整摘要。

~~~bash
SHA='<64 位 SHA-256>'
~~~

3. 试删原清单前 10 个对象。重复执行不会扩大范围。

~~~bash
python3.12 cleanup_wal.py trial "${TARGET[@]}" --plan "$HOME/before.jsonl" --sha256 "$SHA"
~~~

4. 确认试删对象已消失且集群正常后，手动填写桶名，清理剩余对象。

~~~bash
python3.12 cleanup_wal.py apply "${TARGET[@]}" --plan "$HOME/before.jsonl" --sha256 "$SHA" --confirm-bucket '<桶名>'
~~~

5. 用新文件名重新扫描。确认各节点均显示 `candidates=0`。

~~~bash
python3.12 cleanup_wal.py plan "${TARGET[@]}" --plan "$HOME/after.jsonl"
~~~

网络中断或限流解除后，使用原清单重跑中断的步骤。若出现 HTTP 412、Epoch 变化或校验失败，请停止操作并核对清理范围。
