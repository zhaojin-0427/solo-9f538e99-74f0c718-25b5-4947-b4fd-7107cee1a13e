#!/usr/bin/env python3
"""在只读镜像卷目录生成确定性的 16 MiB RP2040 原始读回镜像。

镜像内容按 4 KiB 页构造，每页开头 64 字节瓦片中编码了魔数、页基址与页号，
其余为确定性填充，便于“补丁后读回”逐字节核对。

用法：
    python3 tools/prepare_image.py [--out data/images/rp2040_readback.bin]
"""

from __future__ import annotations

import argparse
import hashlib
import os
import struct
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = REPO_ROOT / "data" / "images" / "rp2040_readback.bin"

BASE = 0x10000000
SIZE = 16 * 1024 * 1024
PAGE = 4096


def build_page(page_index: int) -> bytes:
    base_addr = BASE + page_index * PAGE
    tile = bytearray(64)
    tile[0:4] = b"RP20"                      # 读回镜像特征魔数
    tile[4:8] = struct.pack("<I", base_addr & 0xFFFFFFFF)
    tile[8:12] = struct.pack("<I", page_index & 0xFFFFFFFF)
    tile[12:16] = struct.pack("<I", 0x52454144)  # "READ"
    for k in range(16, 64):
        tile[k] = (k * 37 + page_index * 11 + (base_addr >> 8)) & 0xFF
    return bytes(tile * (PAGE // 64))  # 64 * 64 = 4096


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--size", type=int, default=SIZE, help="镜像字节数（默认 16 MiB）")
    args = ap.parse_args()

    args.out.parent.mkdir(parents=True, exist_ok=True)
    pages = args.size // PAGE
    if args.size % PAGE != 0:
        print(f"[!] 长度 {args.size} 不是 4 KiB 整数倍，仅生成 {pages} 整页")
    if pages * PAGE != args.size:
        args.size = pages * PAGE

    fd, tmp_name = tempfile.mkstemp(prefix=".readback-", suffix=".bin",
                                     dir=str(args.out.parent))
    sha = hashlib.sha256()
    total = 0
    try:
        with os.fdopen(fd, "wb") as fh:
            for p in range(pages):
                page = build_page(p)
                fh.write(page)
                sha.update(page)
                total += len(page)
                if p % 512 == 0:
                    print(f"\r生成读回镜像 {p + 1}/{pages} 页 …", end="", flush=True)
        print()
        os.replace(tmp_name, args.out)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

    print(f"[ok] 读回镜像已写入 {args.out}")
    print(f"     长度 = {total} 字节 = {total / 1024 / 1024:.3f} MiB，"
          f"{pages} 个 4 KiB 页，起址 0x{BASE:08X}")
    print(f"     SHA-256 = {sha.hexdigest()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
