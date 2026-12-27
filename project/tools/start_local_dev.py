"""Launch the writable local sample site with a new token for this run."""

import argparse
import os
from pathlib import Path
import secrets
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import run


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="启动组员本地开发网页，使用独立样例库。", allow_abbrev=False)
    parser.add_argument("--port", type=int, default=8001, help="本机端口（默认 8001）")
    parser.add_argument("--remediation-lab", action="store_true", help="启用本机隔离处置演练")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("端口必须在 1～65535 之间")
    if not (sys.stdin and sys.stdin.isatty() and sys.stdout and sys.stdout.isatty()):
        parser.error("请在交互终端直接启动，避免将开发令牌写入日志。")

    # Set before run.main loads .env so an existing DEV token is never reused.
    token = secrets.token_urlsafe(32)
    os.environ["NMS_API_TOKEN"] = token
    print("打开本机网页，在“运行与采集 → 管理令牌”粘贴下一行。")
    print(token, flush=True)
    print("仅用于本机样例库。每次启动会生成新令牌，原令牌随服务停止而失效。", flush=True)
    extra = ["--remediation-lab"] if args.remediation_lab else []
    return run.main(["--mode", "local", "--port", str(args.port)] + extra)


if __name__ == "__main__":
    raise SystemExit(main())
