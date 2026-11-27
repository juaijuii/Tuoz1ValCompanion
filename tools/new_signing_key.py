#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成发版签名用的密钥对（只在第一次、或者私钥丢了要换的时候跑）。

私钥存到 %USERPROFILE%\\.tuoz1bot\\val_release_private_key.pem（已经有就不动它），不打印、不进仓库；
公钥（一个大数）写进 tuoz1_val_companion.py 的 RELEASE_PUBKEY_N。
之后要把私钥放进 GitHub 仓库的 Actions 密钥 RELEASE_SIGNING_KEY，发版流程用它给 exe 签名：
    gh secret set RELEASE_SIGNING_KEY -R juaijuii/Tuoz1ValCompanion < %USERPROFILE%\\.tuoz1bot\\val_release_private_key.pem

换密钥的后果：已经装着旧公钥的插件不认新签名，它们没法自动更新，只能手动下载新版本。所以别随便换。

要先装：pip install cryptography
"""
import re
import sys
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
KEY_FILE = Path.home() / ".tuoz1bot" / "val_release_private_key.pem"
SOURCE = ROOT / "tuoz1_val_companion.py"


def main() -> int:
    if KEY_FILE.exists():
        key = serialization.load_pem_private_key(KEY_FILE.read_bytes(), password=None)
        print(f"私钥已经有了，沿用：{KEY_FILE}")
    else:
        key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
        KEY_FILE.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption()))
        print(f"新的私钥存好了：{KEY_FILE}（备份一份到别处；丢了就得换密钥）")
    numbers = key.public_key().public_numbers()
    text = SOURCE.read_text(encoding="utf-8")
    line = f'RELEASE_PUBKEY_N = int("{numbers.n:x}", 16)'
    new_text, count = re.subn(r'^RELEASE_PUBKEY_N = int\("[0-9a-f]+", 16\)$', line, text, flags=re.M)
    if count != 1:
        print("没在插件源码里找到 RELEASE_PUBKEY_N 那一行，没改")
        return 1
    if new_text != text:
        with open(SOURCE, "w", encoding="utf-8", newline="\n") as f:      # 换行符保持不变
            f.write(new_text)
        print("公钥已写进 tuoz1_val_companion.py")
    else:
        print("插件源码里的公钥已经是这一把")
    return 0


if __name__ == "__main__":
    sys.exit(main())
