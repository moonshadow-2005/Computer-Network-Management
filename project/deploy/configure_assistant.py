"""Set a private model profile for the Windows dashboard. Never accept a key on argv."""
from __future__ import annotations

import getpass
import sys

from local_gateway import store_model_profile, ProviderError


def main():
    if not sys.stdin.isatty():
        raise SystemExit("请在本机交互终端中设置模型。")
    endpoint = input("兼容接口的 HTTPS Base URL（1017 和 1214）: ").strip()
    key = getpass.getpass("个人模型 API Key（输入隐藏）: ").strip()
    try:
        store_model_profile(endpoint, key)
    except (ValueError, OSError, RuntimeError, ProviderError):
        raise SystemExit("保存失败。请核对个人接口和 Windows 网关配置。") from None
    print("模型连接已保存到当前 Windows 账户，重新打开网页助手即可使用。")


if __name__ == "__main__":
    main()
