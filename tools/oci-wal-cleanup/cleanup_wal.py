"""清理 OCI 上已完成 Trim 的 AutoMQ WAL 对象。"""

import argparse
import fcntl
import hashlib
import json
import os
import queue
import random
import re
import sqlite3
import struct
import sys
import tempfile
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing
from datetime import UTC, datetime, timedelta

import oci

ALIGN = 64 * 1024 * 1024
HEADER = struct.Struct(">Iqqqiqq")
NAME = re.compile(r"(0|[1-9][0-9]{0,18})-([1-9][0-9]{0,18})")
MAX_BATCH_SIZE = 1000  # OCI BatchDeleteObjectsDetails.objects.maxItems
ETAG = re.compile(r'(?:[A-Za-z0-9_.+/=-]+|"[A-Za-z0-9_.+/=-]+")')
NO_RETRY = oci.retry.NoneRetryStrategy()
READ_RETRY = oci.retry.DEFAULT_RETRY_STRATEGY


def check(ok, message):
    if not ok:
        raise RuntimeError(message)


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, desc in [
        ("plan", "只读扫描并新建清单"),
        ("delete", "直接批量删除清单中通过复核的 WAL 对象，无法撤销"),
    ]:
        sub = commands.add_parser(name, help=desc, description=desc, allow_abbrev=False)
        sub.add_argument(
            "--scope", default="scope.json", help="配置文件，默认 scope.json"
        )
        sub.add_argument("--namespace", help="OCI 对象存储命名空间")
        sub.add_argument("--bucket", help="WAL 桶名")
        sub.add_argument(
            "--profile", default="DEFAULT", help="OCI 配置名，默认 DEFAULT"
        )
        sub.add_argument(
            "--plan", default="plan.jsonl", help="清单文件，默认 plan.jsonl"
        )
        if name == "delete":
            sub.add_argument(
                "--batch-size",
                type=int,
                default=MAX_BATCH_SIZE,
                help="每批对象数，默认 %(default)s",
            )
            sub.add_argument("--workers", type=int, default=4, help="并发数，默认 4")
            sub.add_argument(
                "--qps",
                type=int,
                default=2,
                help="所有线程每秒批量请求上限，含重试，默认 2",
            )
    args = parser.parse_args(argv)
    if args.command != "plan" and not (
        1 <= args.batch_size <= MAX_BATCH_SIZE
        and 1 <= args.workers <= 64
        and 1 <= args.qps <= 1000
    ):
        parser.error(
            f"每批对象数范围为 1–{MAX_BATCH_SIZE}，并发数范围为 1–64，QPS 范围为 1–1000"
        )
    with open(args.scope, encoding="utf-8") as f:
        scope = json.load(f)
    required = {"region", "cutoff", "limits"}
    check(
        isinstance(scope, dict)
        and required <= set(scope) <= required | {"namespace", "bucket"},
        "清理范围字段错误",
    )
    for field in ("namespace", "bucket"):
        value = getattr(args, field)
        if field in scope and value is not None and scope[field] != value:
            parser.error(f"{field} 与配置文件不一致")
        value = scope.get(field, value)
        if not isinstance(value, str):
            parser.error(f"请在配置文件中填写 {field}")
        setattr(args, field, value)
    if (
        not re.fullmatch("[a-zA-Z0-9-]{1,63}", args.namespace)
        or not re.fullmatch("[a-zA-Z0-9_.-]{1,256}", args.bucket)
        or args.bucket in (".", "..")
        or not args.profile.strip()
    ):
        parser.error("请核对命名空间、桶名和配置名")
    args.region = scope["region"]
    check(
        isinstance(args.region, str)
        and re.fullmatch(r"[a-z]{2}-[a-z0-9-]+-[0-9]+", args.region),
        "区域格式错误",
    )
    args.cutoff = datetime.strptime(scope["cutoff"], "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=UTC
    )
    check(args.cutoff < datetime.now(UTC), "截止时间必须早于当前时间")
    args.limits = scope["limits"]
    check(isinstance(args.limits, list) and args.limits, "缺少节点清理上限")
    seen = set()
    for row in args.limits:
        check(isinstance(row, list) and len(row) == 4, "节点参数格式错误")
        cluster, node, epoch, cap = row
        check(
            isinstance(cluster, str) and re.fullmatch(r"[A-Za-z0-9_-]{22}", cluster),
            "集群 ID 格式错误",
        )
        check(
            all(type(v) is int and 0 <= v < 2**63 for v in (node, epoch, cap))
            and node < 2**31
            and cap > 0,
            "节点参数越界",
        )
        check((cluster, node) not in seen, "重复节点")
        seen.add((cluster, node))
    return args


def build_client(profile, region):
    config = oci.config.from_file(
        file_location=os.path.expanduser("~/.oci/config"), profile_name=profile
    )
    config["region"] = region
    return oci.object_storage.ObjectStorageClient(
        config,
        service_endpoint=f"https://objectstorage.{region}.oraclecloud.com",
        retry_strategy=NO_RETRY,
    )


def list_entries(client, args, root):
    options = {
        "prefix": root,
        "fields": "name,size,etag,timeModified,md5",
        "retry_strategy": READ_RETRY,
    }
    scanned = 0
    report_at = time.monotonic() + REPORT_SECONDS
    while True:
        resp = client.list_objects(args.namespace, args.bucket, **options)
        check(
            resp.status == 200 and not getattr(resp.data, "prefixes", None),
            f"列举不完整 {root}",
        )
        yield from resp.data.objects
        scanned += len(resp.data.objects)
        if time.monotonic() >= report_at:
            log(f"{args.command} scanning prefix={root} scanned={scanned}")
            report_at = time.monotonic() + REPORT_SECONDS
        token = resp.data.next_start_with
        if token is None:
            return
        check(
            token.startswith(root) and token > options.get("start", ""),
            f"分页标记异常 {root}",
        )
        options["start"] = token


def validate_entry(obj, prefix):
    key = obj.name
    match = NAME.fullmatch(key[len(prefix) :]) if key.startswith(prefix) else None
    check(match, f"发现其他 Epoch 或未知对象 {key}")
    start, end = map(int, match.groups())
    size, etag, stamp = obj.size, obj.etag, obj.time_modified
    check(
        isinstance(size, int)
        and size > HEADER.size
        and isinstance(etag, str)
        and ETAG.fullmatch(etag)
        and isinstance(stamp, datetime)
        and stamp.utcoffset() is not None,
        f"元数据异常 {key}",
    )
    # 文件名表示对齐后的逻辑地址，物理长度包含未对齐的正文和头部。
    span = ((size - HEADER.size + ALIGN - 1) // ALIGN) * ALIGN
    check(
        start % ALIGN == 0 and start + span == end and end < 2**63,
        f"偏移量与实际长度不匹配 {key}",
    )
    return start, end, key, size, etag, stamp.astimezone(UTC).isoformat()


def read_trim(client, args, tail, node, epoch, cap):
    start, end, key, size, etag = tail
    resp = client.get_object(
        args.namespace,
        args.bucket,
        key,
        range="bytes=0-47",
        if_match=etag,
        retry_strategy=READ_RETRY,
    )
    with closing(resp.data.raw) as raw:
        headers = {k.lower(): v for k, v in resp.headers.items()}
        check(
            resp.status == 206
            and headers.get("etag") == etag
            and headers.get("content-range") == f"bytes 0-47/{size}",
            f"尾对象 Range 或 ETag 异常 {key}",
        )
        data = raw.read(HEADER.size)
    check(len(data) == HEADER.size, f"头部读取不完整 {key}")
    magic, off, length, sticky, broker, generation, trim = HEADER.unpack(data)
    check(
        (magic, off, length, sticky, broker, generation)
        == (0xEDCBA987, start, size - HEADER.size, 0, node, epoch),
        f"尾对象 V1 头部异常 {key}",
    )
    check(cap <= trim < end, f"持久化 trim={trim} 未通过上限校验 cap={cap} {key}")
    return trim


def check_sequence(db, index, trim):
    # 恢复只读取 end > trim 的后缀。历史对象已部分删除，允许有空洞。
    prev = None
    for start, end, key in db.execute(
        "SELECT start,end,key FROM objects WHERE scope=? ORDER BY start", (index,)
    ):
        # DefaultWriter 可按末条记录的起点删除整个对象，下一对象从对齐边界开始。
        if end > trim and (prev is None or prev <= trim):
            check(
                start <= (trim // ALIGN + 1) * ALIGN,
                f"活动 WAL 起点缺失 trim={trim} {key}",
            )
        if prev is not None:
            check(start >= prev, f"对象偏移量重叠 {key}")
            check(prev <= trim or start == prev, f"活动 WAL 不连续 {key}")
        prev = end


def scan(db, client, args, index, scope):
    cluster, node, epoch, cap = scope
    digest = hashlib.md5(str(node).encode(), usedforsecurity=False).hexdigest().upper()
    root = f"{digest}/_kafka_{cluster}/{node}/"
    prefix = f"{root}{epoch}/wal/"
    for obj in list_entries(client, args, root):
        row = validate_entry(obj, prefix)
        eligible = int(row[1] <= cap and obj.time_modified < args.cutoff)
        try:
            db.execute(
                "INSERT INTO objects VALUES(?,?,?,?,?,?,?,?,?)",
                (index, *row, eligible, obj.md5),
            )
        except sqlite3.IntegrityError as exc:
            raise RuntimeError(f"起点重复 {obj.name}") from exc
    tail = db.execute(
        "SELECT start,end,key,size,etag FROM objects WHERE scope=? ORDER BY start DESC LIMIT 1",
        (index,),
    ).fetchone()
    check(tail, f"缺少 WAL {root}")
    trim = read_trim(client, args, tail, node, epoch, cap)
    check_sequence(db, index, trim)
    db.execute("UPDATE objects SET eligible=0 WHERE key=?", (tail[2],))
    count, size = db.execute(
        "SELECT count(*),coalesce(sum(size),0) FROM objects WHERE scope=? AND eligible=1",
        (index,),
    ).fetchone()
    print(f"{prefix} trim={trim} cap={cap} candidates={count} bytes={size}", flush=True)


def line(obj):
    return (json.dumps(obj, separators=(",", ":"), sort_keys=True) + "\n").encode()


def plan_header(args):
    return line(
        {
            "version": 5,
            "action": "direct-delete",
            "namespace": args.namespace,
            "bucket": args.bucket,
            "region": args.region,
            "cutoff": args.cutoff.isoformat(),
            "limits": args.limits,
        }
    )


def preview(db, args):
    header = plan_header(args)
    sha = hashlib.sha256(header)
    count = 0
    with open(args.plan, "xb", opener=lambda f, flags: os.open(f, flags, 0o600)) as out:
        out.write(header)
        for key, size, tag, date, md5 in db.execute(
            "SELECT key,size,etag,stamp,md5 FROM objects WHERE eligible=1 ORDER BY scope,start"
        ):
            data = line(
                {
                    "MD5": md5,
                    "Key": key,
                    "Size": size,
                    "ETag": tag,
                    "LastModified": date,
                }
            )
            out.write(data)
            sha.update(data)
            count += 1
        out.write(line({"checksum": sha.hexdigest()}))
    print(f"PLAN candidates={count}")


def reconcile(db, args):
    header = plan_header(args)
    sha = hashlib.sha256(header)
    db.execute(
        "CREATE TABLE planned(pos INTEGER PRIMARY KEY, key TEXT UNIQUE NOT NULL, etag TEXT)"
    )
    with open(args.plan, "rb") as src:
        check(src.readline() == header, "清单版本、目标或上限不匹配")
        for pos, data in enumerate(src, 1):
            if data == line({"checksum": sha.hexdigest()}):
                check(not src.read(1), "清单末尾存在额外内容")
                return
            sha.update(data)
            obj = json.loads(data)
            key = obj["Key"]
            row = db.execute(
                "SELECT size,etag,stamp,eligible,md5 FROM objects WHERE key=?", (key,)
            ).fetchone()
            expected = (obj["Size"], obj["ETag"], obj["LastModified"], 1, obj["MD5"])
            # 已缺失的键仅参与最终复扫，绝不向 OCI 发送无条件删除。
            tag = None
            if row is not None:
                check(row == expected, f"原对象已变化 {key}")
                tag = obj["ETag"]
                check(ETAG.fullmatch(tag), "清单缺少对象标识")
            db.execute("INSERT INTO planned VALUES(?,?,?)", (pos, key, tag))
    raise RuntimeError("清单校验失败")


REPORT_SECONDS = 30


def log(message, level="INFO"):
    print(f"{datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ} {level} {message}", flush=True)


class WriteGate:
    """同一进程的写请求和重试共享配额，空闲后不累积突发额度。"""

    def __init__(self, qps):
        self.interval = 1 / qps
        self.next_at = 0.0
        self.lock = threading.Lock()
        self.stop = threading.Event()

    def acquire(self):
        while not self.stop.is_set():
            with self.lock:
                now = time.monotonic()
                delay = self.next_at - now
                if delay <= 0 and not self.stop.is_set():
                    self.next_at = now + self.interval
                    return True
            self.stop.wait(max(0, delay))
        return False

    def pause(self, delay):
        with self.lock:
            self.next_at = max(self.next_at, time.monotonic() + delay)


def delete_batch(client, args, batch):
    pending = dict(batch)
    for attempt in range(6):
        details = oci.object_storage.models.BatchDeleteObjectsDetails(
            objects=[
                oci.object_storage.models.BatchDeleteObjectIdentifier(
                    object_name=k, if_match=tag
                )
                for k, tag in pending.items()
            ],
            is_skip_deleted_result=False,
        )
        # 构造请求期间其他线程可能已报错，发送前再申请配额。
        if not args.gate.acquire() or args.gate.stop.is_set():
            return 0
        try:
            response = client.batch_delete_objects(
                args.namespace, args.bucket, details, retry_strategy=NO_RETRY
            )
        except oci.exceptions.ServiceError as exc:
            if exc.status != 429:
                raise
        else:
            check(
                response.status in (200, 207) and response.data is not None,
                f"批量删除响应异常 HTTP {response.status}",
            )
            failed = response.data.failed or []
            reported = [r.object_name for r in (response.data.deleted or []) + failed]
            # HTTP 成功也可能只有部分对象已删除。缺失或重复的结果不能当作成功。
            check(
                len(reported) == len(pending) and set(reported) == pending.keys(),
                "批量删除结果与请求不一致",
            )
            for item in failed:
                check(
                    item.status_code == 429,
                    f"删除失败 HTTP {item.status_code} {item.object_name}",
                )
            if not failed:
                return len(batch)
            pending = {r.object_name: pending[r.object_name] for r in failed}
        check(attempt < 5, f"持续限流，未完成 {len(pending)} 个对象")
        delay = 2**attempt + random.random()
        args.gate.pause(delay)
        log(
            f"delete HTTP 429 retry={attempt + 1}/5 keys={len(pending)} pause={delay:.2f}s",
            "WARN",
        )


def execute(db, client, args):
    reconcile(db, args)
    planned, total = db.execute("SELECT count(*),count(etag) FROM planned").fetchone()
    rows = db.execute(
        "SELECT key,etag FROM planned WHERE etag IS NOT NULL ORDER BY pos"
    )
    args.gate = WriteGate(args.qps)
    local = threading.local()
    errors = queue.SimpleQueue()

    def work(batch):
        try:
            if not hasattr(local, "client"):
                local.client = args.client_factory()
            return delete_batch(local.client, args, batch)
        except Exception as exc:  # noqa: BLE001 - 主线程等待在途请求结束后重新抛出
            args.gate.stop.set()
            errors.put(exc)
            return False

    started = time.monotonic()
    report_at = started + REPORT_SECONDS
    count = 0
    pending = set()
    log(
        f"{args.command} started total={total} workers={args.workers} qps={args.qps} batch_size={args.batch_size}"
    )
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        try:
            while count < total and not args.gate.stop.is_set():
                while len(pending) < args.workers and not args.gate.stop.is_set():
                    batch = rows.fetchmany(args.batch_size)
                    if not batch:
                        break
                    pending.add(pool.submit(work, batch))
                if not pending:
                    break
                done, pending = wait(
                    pending,
                    timeout=max(0, report_at - time.monotonic()),
                    return_when=FIRST_COMPLETED,
                )
                count += sum(f.result() for f in done)
                now = time.monotonic()
                if now >= report_at:
                    rate = count / (now - started)
                    eta = (
                        str(timedelta(seconds=round((total - count) / rate)))
                        if rate
                        else "未知"
                    )
                    log(
                        f"{args.command} progress={count}/{total} ({count / total:.1%}) rate={rate:.2f}/s eta={eta}"
                    )
                    report_at = now + REPORT_SECONDS
        finally:
            args.gate.stop.set()
    if not errors.empty():
        exc = errors.get()
        log(f"{args.command} failed error={type(exc).__name__}", "ERROR")
        raise exc
    check(count == total, "写请求未全部完成")
    log(
        f"{args.command} acknowledged={count}/{total} elapsed={time.monotonic() - started:.1f}s，开始核验"
    )
    if planned:
        db.execute("DELETE FROM objects")
        for index, scope in enumerate(args.limits):
            scan(db, client, args, index, scope)
        check(
            not db.execute(
                "SELECT 1 FROM planned JOIN objects USING(key) LIMIT 1"
            ).fetchone(),
            "清单中仍有对象，请核实",
        )
    log(f"delete verified count={count} planned={planned} skipped={planned - count}")


def main(argv=None, client=None):
    args = parse_args(argv)
    check(
        not os.path.exists(args.plan + ".sqlite"),
        "发现旧版隔离记录，请在新目录生成清单",
    )
    log(f"目标 {args.region} / {args.namespace} / {args.bucket}，清单 {args.plan}")

    def worker_client():
        return build_client(args.profile, args.region) if injected is None else injected

    injected = client
    args.client_factory = worker_client
    if client is None:
        client = build_client(args.profile, args.region)
    with (
        open(args.scope, "rb") as lock,
        tempfile.TemporaryDirectory() as tmp,
        closing(sqlite3.connect(os.path.join(tmp, "inventory.db"))) as db,
    ):
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        db.execute(
            "CREATE TABLE objects(scope,start,end,key TEXT UNIQUE,size,etag,stamp,eligible,md5,PRIMARY KEY(scope,start)) WITHOUT ROWID"
        )
        for index, scope in enumerate(args.limits):
            scan(db, client, args, index, scope)
        if args.command == "plan":
            preview(db, args)
        else:
            execute(db, client, args)


if __name__ == "__main__":
    try:
        main()
    except (
        RuntimeError,
        ValueError,
        KeyError,
        OSError,
        sqlite3.Error,
        oci.exceptions.ServiceError,
        oci.exceptions.ClientError,
    ) as error:
        sys.exit(f"停止执行 {error}")
