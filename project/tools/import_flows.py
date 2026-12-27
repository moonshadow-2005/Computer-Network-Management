"""Import authorized, unsampled flow datagrams offline. Never open a listener."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys

from app.modules.flow_archive import demo_packets, import_packets, require


def read_packets(files):
    for path in files:
        require(stat.S_ISREG(path.lstat().st_mode), "只接受普通报文文件")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            before = os.fstat(stream.fileno())
            require(stat.S_ISREG(before.st_mode) and 2 <= before.st_size <= 65535, "报文长度超限")
            packet = stream.read(65536)
            after = os.fstat(stream.fileno())
            require(len(packet) == before.st_size == after.st_size and before.st_mtime_ns == after.st_mtime_ns,
                    "读取期间文件发生变化")
            yield packet


def main(argv=None):
    parser = argparse.ArgumentParser(description="离线导入每文件一份已授权、未经采样的 NetFlow v5/v9 或 IPFIX 导出报文")
    parser.add_argument("--archive", required=True, type=Path, help="独立 SQLite 归档文件")
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--demo", action="store_true", help="生成内置合成报文，写入独立回放库")
    scope.add_argument("--replay", action="store_true", help="导入合成报文，只识别文档演示地址")
    scope.add_argument("--authorized-unsampled", action="store_true", help="确认报文来自获授权的单一实网观测边界且未经采样")
    parser.add_argument("--boundary", help="导出器和观察边界的稳定代号")
    parser.add_argument("--allow", action="append", default=[], help="已授权逻辑节点，每台指定一次")
    parser.add_argument("--packet", type=Path, action="append", default=[], help="按导出顺序重复指定报文，模板须先于数据")
    args = parser.parse_args(argv)
    if args.demo:
        if args.packet or args.allow or args.boundary:
            parser.error("内置演示不接受任何外部数据或实网参数")
    elif not args.packet or not args.boundary:
        parser.error("需要 --packet 和 --boundary")
    try:
        stats = import_packets(args.archive, demo_packets() if args.demo else read_packets(args.packet),
                               source="live" if args.authorized_unsampled else "sample",
                               boundary=args.boundary or "demo", allowed=args.allow)
    except ValueError as exc:
        print(f"未导入。{exc}", file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error):
        print("未导入。请检查本地文件、权限及归档状态。", file=sys.stderr)
        return 2
    print(json.dumps(stats, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
