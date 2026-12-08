"""制包编排：把校验后的补丁与只读读回镜像合成“只含变化完整页”的 UF2。"""

from __future__ import annotations

import hashlib
import os
import struct
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO

from .jobs import JobStore, ServiceMetrics, TempMeter, read_peak_rss_bytes, read_rss_bytes
from .readback import CountingReadback, ImageInfo, ReadCounter
from .uf2 import (
    BLOCK_SIZE, ERASE_PAGE_SIZE, PROGRAM_PAGE_SIZE, SLOTS_PER_ERASE_PAGE,
    RP2040_BASE, RP2040_IMAGE_SIZE, PackageError, encode_data_block,
    check_address_conflicts, parse_patch, validate_sequence,
)

MIB = 1024 * 1024
#: 逐页改一块满样例的实读上界承诺（16 MiB 镜像读一遍 + 余量）
READBACK_BUDGET_MIB = 17


@dataclass(frozen=True)
class ProtectionRange:
    start: int
    end: int  # 半开区间 [start, end)


def metrics_dict(counter: ReadCounter, meter: TempMeter) -> dict:
    rb = counter.bytes_read
    return {
        "readback_bytes_read": rb,
        "readback_bytes_read_mib": round(rb / MIB, 4),
        "readback_calls": counter.calls,
        "readback_budget_mib": READBACK_BUDGET_MIB,
        "temp_disk_peak_bytes": meter.peak,
        "temp_disk_peak_mib": round(meter.peak / MIB, 4),
        "rss_current_bytes": read_rss_bytes(),
        "rss_current_mib": round(read_rss_bytes() / MIB, 2),
        "rss_peak_bytes": read_peak_rss_bytes(),
        "rss_peak_mib": round(read_peak_rss_bytes() / MIB, 2),
    }


class OutputUf2Writer:
    """逐页把 4096 字节合成页展开为 16 个 256 载荷 UF2 块并顺序写盘。

    写块时 numBlocks 尚不知道（要等全部变化页扫描完），先写 0 占位，
    close 时用 pwrite 回填每个块头偏移 24 的总块数；文件始终可seek，
    且不把整份输出读入内存。
    """

    def __init__(self, path: str | Path, meter: TempMeter) -> None:
        self.path = Path(path)
        self._f = open(self.path, "wb", buffering=1 << 20)
        self.meter = meter
        self.block_count = 0

    def write_page(self, page_addr: int, page_bytes: bytes) -> None:
        if len(page_bytes) != ERASE_PAGE_SIZE:
            raise ValueError("合成页必须为 4096 字节")
        for slot in range(SLOTS_PER_ERASE_PAGE):
            payload = page_bytes[slot * PROGRAM_PAGE_SIZE:(slot + 1) * PROGRAM_PAGE_SIZE]
            rec = encode_data_block(
                page_addr + slot * PROGRAM_PAGE_SIZE,
                payload,
                block_no=self.block_count,
                num_blocks=0,  # 占位，close 回填
            )
            self._f.write(rec)
            self.meter.add(len(rec))
            self.block_count += 1

    def close(self) -> tuple[int, int, str]:
        self._f.flush()
        self._f.close()
        total = self.block_count
        packed_total = struct.pack("<I", total)
        fd = os.open(self.path, os.O_RDWR)
        try:
            for bno in range(total):
                os.pwrite(fd, packed_total, bno * BLOCK_SIZE + 24)
        finally:
            os.close(fd)
        size = self.path.stat().st_size
        digest = hashlib.file_digest(open(self.path, "rb"), "sha256").hexdigest()
        return total, size, digest


def _image_brief(image: ImageInfo, base: int, image_size: int) -> dict:
    return {
        "name": image.name,
        "path": image.path,
        "size": image.size,
        "base": base,
        "base_hex": f"0x{base:08X}",
        "size_hex": f"0x{image_size:08X}",
    }


def run_package(
    *,
    image: ImageInfo,
    patch_stream: BinaryIO,
    patch_filename: str,
    patch_bytes_seen: int | None = None,
    protection: ProtectionRange | None,
    jobs: JobStore,
    metrics: ServiceMetrics,
    base: int = RP2040_BASE,
    image_size: int = RP2040_IMAGE_SIZE,
) -> dict:
    """执行一单制包，返回可直接 JSON 序列化的结果字典。

    status:
      - "ok"        : 生成 output.uf2，report 内含 job_id/download_url；
      - "no_change" : 补丁与读回值无差异，无需擦写；
      - "rejected"  : 校验/保护失败，errors 为块级原因列表，整单退回。
    """
    job_counter = ReadCounter()
    meter = TempMeter()

    # ---- 1) 解析 + 块级/序列/冲突校验（此阶段不读读回镜像） ----------
    parsed = parse_patch(patch_stream, base=base, image_size=image_size)
    validate_sequence(parsed.headers, parsed.errors)
    check_address_conflicts(parsed.blocks, parsed.errors)

    if parsed.errors:
        metrics.record_outcome("rejected")
        return {
            "status": "rejected",
            "errors": [e.to_dict() for e in parsed.errors],
            "metrics": metrics_dict(job_counter, meter),
            "image": _image_brief(image, base, image_size),
        }

    # ---- 2) 按被触及的 4 KiB 页读一次读回镜像，叠加补丁并判变化 ------
    reader = CountingReadback(image.path, base=base, image_size=image_size,
                              counter=job_counter)
    job_id: str | None = None
    writer: OutputUf2Writer | None = None
    changed_pages: list[dict] = []
    protected_pages: list[dict] = []
    out_blocks = 0
    out_size = 0
    out_sha = ""
    try:
        job_id, out_path = jobs.create()
        writer = OutputUf2Writer(out_path, meter)

        # 同址同内容的冗余块合并；冲突已在前面拦截
        patch_at: dict[int, bytes] = {b.addr: b.payload for b in parsed.blocks}
        touched_pages = sorted({(b.addr - base) // ERASE_PAGE_SIZE
                                for b in parsed.blocks})

        for page_index in touched_pages:
            page_addr = base + page_index * ERASE_PAGE_SIZE
            page = reader.read_page(page_index)  # 每页恰好一次实读
            buf = bytearray(page)
            changed_slots: list[int] = []

            for slot in range(SLOTS_PER_ERASE_PAGE):
                addr = page_addr + slot * PROGRAM_PAGE_SIZE
                payload = patch_at.get(addr)
                if payload is None:
                    continue
                start = slot * PROGRAM_PAGE_SIZE
                if bytes(buf[start:start + PROGRAM_PAGE_SIZE]) != payload:
                    buf[start:start + PROGRAM_PAGE_SIZE] = payload
                    changed_slots.append(slot)

            if not changed_slots:
                continue  # 该页补丁与读回完全一致 -> 不是变更页

            page_info = {
                "index": page_index,
                "address": page_addr,
                "address_hex": f"0x{page_addr:08X}",
                "changed_slots": changed_slots,
                "changed_slot_count": len(changed_slots),
            }
            changed_pages.append(page_info)

            if protection is not None:
                page_end = page_addr + ERASE_PAGE_SIZE
                if page_addr < protection.end and page_end > protection.start:
                    protected_pages.append(page_info)

            # 输出“完整页”：16 个 256 块，未覆盖字节沿用读回值
            writer.write_page(page_addr, bytes(buf))

        out_blocks, out_size, out_sha = writer.close()
        writer = None
    finally:
        if writer is not None:
            try:
                writer.close()
            except OSError:
                pass
        reader.close()

    # 进程级累计实读（页面报告的是本单 job_counter；这里供 /api/metrics）
    metrics.merge_readback(job_counter)

    prot_brief = None
    if protection is not None:
        prot_brief = {
            "start": protection.start,
            "start_hex": f"0x{protection.start:08X}",
            "end": protection.end,
            "end_hex": f"0x{protection.end:08X}",
        }

    # ---- 3a) 保护区命中：报页址，整单退回并删除产物 --------------------
    if protected_pages:
        jobs.discard(job_id)  # type: ignore[arg-type]
        metrics.record_outcome("rejected")
        page_addrs = [p["address_hex"] for p in protected_pages]
        shown = ", ".join(page_addrs[:10]) + (" …" if len(page_addrs) > 10 else "")
        summary = PackageError(
            code="protected_page",
            message=(f"共有 {len(protected_pages)} 个内容变更的 4 KiB 擦除页触及保护区间 "
                     f"[{prot_brief['start_hex']}, {prot_brief['end_hex']})，"
                     f"命中页址：{shown}；按台架规则整单退回，未生成下载包"),
            address=protected_pages[0]["address"],
        ).to_dict()
        return {
            "status": "rejected",
            "errors": [summary],
            "protected_pages": protected_pages,
            "protection": prot_brief,
            "metrics": metrics_dict(job_counter, meter),
            "image": _image_brief(image, base, image_size),
        }

    # ---- 3b) 无变更 ------------------------------------------------------
    if not changed_pages:
        jobs.discard(job_id)  # type: ignore[arg-type]
        metrics.record_outcome("no_change")
        return {
            "status": "no_change",
            "message": "补丁所有块在对应地址上与只读卷读回值完全一致，没有内容变更，无需擦写。",
            "image": _image_brief(image, base, image_size),
            "patch": {
                "filename": patch_filename,
                "bytes": parsed.total_bytes,
                "physical_blocks": parsed.physical_records,
                "valid_block_count": len(parsed.blocks),
            },
            "protection": prot_brief,
            "changed_pages": [],
            "metrics": metrics_dict(job_counter, meter),
        }

    # ---- 3c) 正常出包 ----------------------------------------------------
    report = {
        "status": "ok",
        "job_id": job_id,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "image": _image_brief(image, base, image_size),
        "patch": {
            "filename": patch_filename,
            "bytes": parsed.total_bytes,
            "bytes_mib": round(parsed.total_bytes / MIB, 3),
            "physical_blocks": parsed.physical_records,
            "block_count": len(parsed.headers),
            "out_of_order_supported": True,
        },
        "protection": prot_brief,
        "changed_page_count": len(changed_pages),
        "changed_pages": changed_pages,
        "output": {
            "block_count": out_blocks,
            "page_count": len(changed_pages),
            "bytes": out_size,
            "bytes_mib": round(out_size / MIB, 3),
            "sha256": out_sha,
            "download_url": f"/api/jobs/{job_id}/download",
        },
        "metrics": metrics_dict(job_counter, meter),
        "message": f"制包完成：{len(changed_pages)} 个内容有变的 4 KiB 页已展开为 "
                   f"{out_blocks} 个 UF2 块（{out_size / MIB:.2f} MiB）。",
    }
    jobs.save_report(job_id, report)
    metrics.record_outcome("ok")
    return report
