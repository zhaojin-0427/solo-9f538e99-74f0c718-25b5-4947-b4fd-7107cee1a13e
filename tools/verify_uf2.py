#!/usr/bin/env python3
"""补齐后读回核对（模拟烧写器把下载 UF2 写入 RP2040，再读回比对）。

做法：
  1. 以只读卷原始读回镜像为基线；
  2. 用“上传的补丁样例”直接叠加出期望的烧后镜像 expected；
  3. 用服务下载的“制包 UF2”叠加到另一份基线副本得到 actual；
  4. 逐字节比较 actual == expected，并可选写出模拟读回文件。

用法示例：
  python3 tools/verify_uf2.py \
    --image data/images/rp2040_readback.bin \
    --patch samples/patch_page_one_block.uf2 \
    --uf2 var/jobs/<job_id>/output.uf2 \
    --write-post /tmp/post-flash-readback.bin
"""

from __future__ import annotations

import argparse
import hashlib
import io
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app.uf2 import (  # noqa: E402
    BLOCK_SIZE, RP2040_BASE, RP2040_IMAGE_SIZE, parse_patch,
)


def apply_uf2(image: bytearray, uf2_bytes: bytes, *, base: int = RP2040_BASE,
              size: int = RP2040_IMAGE_SIZE, label: str = "uf2") -> int:
    """把 UF2 字节流中的每个载荷写到镜像副本对应地址，返回应用块数。"""
    parsed = parse_patch(io.BytesIO(uf2_bytes), base=base, image_size=size)
    if parsed.errors:
        for e in parsed.errors:
            print(f"  [{label}] 块问题 {e.code}: {e.message}")
        raise SystemExit(f"[!] {label} UF2 存在 {len(parsed.errors)} 个解析错误，无法模拟烧写")
    applied = 0
    for b in parsed.blocks:
        off = b.addr - base
        if off < 0 or off + len(b.payload) > len(image):
            raise SystemExit(f"[!] {label} 块 0x{b.addr:08X} 超出镜像副本")
        image[off:off + len(b.payload)] = b.payload
        applied += 1
    return applied


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--image", type=Path, required=True, help="只读卷原始读回镜像")
    ap.add_argument("--patch", type=Path, required=True, help="上传的原始补丁 UF2")
    ap.add_argument("--uf2", type=Path, required=True, help="服务下载的制包 UF2")
    ap.add_argument("--write-post", type=Path, default=None, help="写出模拟烧后读回镜像")
    args = ap.parse_args()

    orig = args.image.read_bytes()
    if len(orig) != RP2040_IMAGE_SIZE:
        print(f"[!] 原始镜像长度 {len(orig)} != {RP2040_IMAGE_SIZE}")
        return 2
    patch_bytes = args.patch.read_bytes()
    out_bytes = args.uf2.read_bytes()
    print(f"原始读回镜像 : {args.image} ({len(orig)} B) sha256={sha(orig)[:16]}…")
    print(f"上传补丁     : {args.patch} ({len(patch_bytes)} B, "
          f"{len(patch_bytes) // BLOCK_SIZE} 个物理块)")
    print(f"下载制包 UF2 : {args.uf2} ({len(out_bytes)} B, "
          f"{len(out_bytes) // BLOCK_SIZE} 个 UF2 块)")

    expected = bytearray(orig)
    n_patch = apply_uf2(expected, patch_bytes, label="patch")
    print(f"[1] 原始补丁叠加到读回基线：应用 {n_patch} 个 256 B 块 -> expected")

    actual = bytearray(orig)
    n_out = apply_uf2(actual, out_bytes, label="output")
    print(f"[2] 下载制包 UF2 叠加到读回基线：应用 {n_out} 个 256 B 块 -> actual（模拟烧写后读回）")

    if args.write_post:
        args.write_post.parent.mkdir(parents=True, exist_ok=True)
        args.write_post.write_bytes(bytes(actual))
        print(f"[3] 模拟烧后读回已写出：{args.write_post} sha256={sha(bytes(actual))}")

    if bytes(actual) == bytes(expected):
        print("[PASS] 补齐后读回一致：下载 UF2 烧写结果 == 原始补丁期望结果，"
              "未覆盖字节全部沿用读回值。")
        print(f"       expected sha256={sha(bytes(expected))}")
        print(f"       actual   sha256={sha(bytes(actual))}")
        return 0

    for i, (a, e) in enumerate(zip(actual, expected)):
        if a != e:
            print(f"[FAIL] 首个差异在镜像偏移 0x{i:X}（地址 0x{RP2040_BASE + i:08X}）："
                  f"actual=0x{a:02X} expected=0x{e:02X}")
            break
    print("[FAIL] 烧后读回与期望不一致")
    return 1


if __name__ == "__main__":
    sys.exit(main())
