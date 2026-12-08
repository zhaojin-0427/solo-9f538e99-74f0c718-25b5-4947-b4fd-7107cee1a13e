#!/usr/bin/env python3
"""生成交付样例 UF2：

1. samples/patch_page_one_block.uf2
   「逐页改一块」正常样例：16 MiB 镜像的 4096 个 4 KiB 页，每页只改
   第 0 个 256 B 槽位；共 4096 个补丁块（2 MiB）。物理写入顺序用固定
   种子洗牌，演示“补丁块可乱序”；UF2 blockNo 仍为 0..4095 连续完整。

2. samples/patch_last_block_truncated.uf2
   「末块断尾」坏包样例：4 块的合法集合在第 4 个物理块中途截断
   （文件长度 = 3*512 + 320，最后一块缺尾部 192 字节与 magicEnd），
   服务应报“第 4 个物理块 / blockNo=3 截断”并整单退回。

用法：python3 tools/make_samples.py
"""

from __future__ import annotations

import hashlib
import random
import struct
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app.uf2 import (  # noqa: E402
    BLOCK_SIZE, ERASE_PAGE_SIZE, PROGRAM_PAGE_SIZE, RP2040_BASE,
    encode_data_block,
)

SAMPLES_DIR = REPO_ROOT / "samples"
PAGE_COUNT = 16 * 1024 * 1024 // ERASE_PAGE_SIZE  # 4096
SHUFFLE_SEED = 20261208


def page_one_block_payload(page_index: int) -> bytes:
    """每页第 0 槽的补丁载荷（与读回图案明显不同）。"""
    p = bytearray(PROGRAM_PAGE_SIZE)
    p[0:8] = b"PCHBLOCK"
    p[8:12] = struct.pack("<I", page_index & 0xFFFFFFFF)
    p[12:16] = struct.pack("<I", 0)  # 页内槽号 0
    tag = b"PAGE-ONE-BLOCK"
    p[16:16 + len(tag)] = tag
    for k in range(32, PROGRAM_PAGE_SIZE):
        p[k] = (k * 13 + page_index * 5 + 0x5A) & 0xFF
    return bytes(p)


def write_good_sample() -> Path:
    out = SAMPLES_DIR / "patch_page_one_block.uf2"
    order = list(range(PAGE_COUNT))
    random.Random(SHUFFLE_SEED).shuffle(order)  # 固定乱序，可复现

    sha = hashlib.sha256()
    with open(out, "wb") as fh:
        for physical_pos, page_index in enumerate(order):
            rec = encode_data_block(
                addr=RP2040_BASE + page_index * ERASE_PAGE_SIZE,
                payload=page_one_block_payload(page_index),
                block_no=page_index,          # 编号连续完整
                num_blocks=PAGE_COUNT,
            )
            fh.write(rec)
            sha.update(rec)
    print(f"[ok] {out}")
    print(f"     逐页改一块：{PAGE_COUNT} 块 × {BLOCK_SIZE} B = "
          f"{out.stat().st_size} 字节 ({out.stat().st_size / 1048576:.2f} MiB)")
    print(f"     物理顺序已用种子 {SHUFFLE_SEED} 洗牌（首 8 个块号: {order[:8]}）")
    print(f"     块流 SHA-256 = {sha.hexdigest()}")
    return out


def write_bad_truncated_sample() -> Path:
    out = SAMPLES_DIR / "patch_last_block_truncated.uf2"
    full = b"".join(
        encode_data_block(
            addr=RP2040_BASE + i * ERASE_PAGE_SIZE,
            payload=bytes((j * 7 + i) & 0xFF for j in range(PROGRAM_PAGE_SIZE)),
            block_no=i,
            num_blocks=4,
        )
        for i in range(4)
    )
    assert len(full) == 4 * BLOCK_SIZE

    partial_last = 320  # 完整 32 B 头 + 288 B 数据区中的 288? 实际仅 320-32=288
    # 320 字节 = 32 头 + 256 载荷 + 32 填充；距 512 还差 192（含 magicEnd）
    truncated = full[:3 * BLOCK_SIZE + partial_last]
    out.write_bytes(truncated)
    print(f"[ok] {out}")
    print(f"     末块断尾：保留 {len(truncated)} 字节 "
          f"（3 个完整块 + 第 4 块 {partial_last} 字节残段，期望 512）")
    print(f"     SHA-256 = {hashlib.sha256(truncated).hexdigest()}")
    return out


def main() -> int:
    SAMPLES_DIR.mkdir(parents=True, exist_ok=True)
    write_good_sample()
    write_bad_truncated_sample()
    return 0


if __name__ == "__main__":
    sys.exit(main())
