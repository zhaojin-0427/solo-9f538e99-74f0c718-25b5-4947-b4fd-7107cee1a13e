"""UF2 (USB Flashing Format) 块解析、校验与打包编码。

本模块只依赖 Python 标准库，便于在工具脚本与 Flask 服务中复用同一套
校验/编码逻辑。

UF2 块固定 512 字节：
  偏移 0   : magicStart0 = 0x0A324655 ("UF2\\n" 的小端表示)
  偏移 4   : magicStart1 = 0x9E5D5157
  偏移 8   : flags (bit13 = familyID 存在)
  偏移 12  : targetAddr (闪存目标地址)
  偏移 16  : payloadSize (本台架补丁契约固定 256)
  偏移 20  : blockNo (本单块序号，从 0 开始)
  偏移 24  : numBlocks (本单总块数)
  偏移 28  : familyID (RP2040 = 0xE48BFF56)
  偏移 32  : payload (最多 476 字节；本台架固定 256)
  偏移 508 : magicEnd = 0x0AB16F30
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import BinaryIO, Iterator

# ---- UF2 常量 -----------------------------------------------------------

UF2_MAGIC_START0 = 0x0A324655
UF2_MAGIC_START1 = 0x9E5D5157
UF2_MAGIC_END = 0x0AB16F30

UF2_FLAG_NOT_MAIN_FLASH = 0x00000001
UF2_FLAG_FILE_CONTAINER = 0x00001000
UF2_FLAG_FAMILY_ID_PRESENT = 0x00002000
UF2_FLAG_MD5_PRESENT = 0x00000400
UF2_FLAG_EXTENSION_TAGS_PRESENT = 0x00008000

#: Raspberry Pi RP2040 的 UF2 family ID
RP2040_FAMILY_ID = 0xE48BFF56

#: RP2040 片上 XIP 主闪存窗口起址与本台架读回镜像长度
RP2040_BASE = 0x10000000
RP2040_IMAGE_SIZE = 16 * 1024 * 1024  # 16 MiB

BLOCK_SIZE = 512
HEADER_SIZE = 32
HEADER_STRUCT = struct.Struct("<8I")
MAGIC_END_OFFSET = 508

#: 维修台烧写器按 4 KiB 页擦除；RP2040 编程页为 256 字节
ERASE_PAGE_SIZE = 4096
PROGRAM_PAGE_SIZE = 256
SLOTS_PER_ERASE_PAGE = ERASE_PAGE_SIZE // PROGRAM_PAGE_SIZE  # 16

#: 制包时输出块使用的标志位（带 familyID，表明 RP2040 板型）
OUTPUT_FLAGS = UF2_FLAG_FAMILY_ID_PRESENT

# 错误码 -> 中文类别名（页面/报告统一使用）
ERROR_CODES = {
    "empty": "空补丁",
    "bad_magic": "标记错误",
    "board_mismatch": "板型不符",
    "bad_payload_size": "载荷长度不符",
    "alignment": "地址未对齐",
    "out_of_range": "越界",
    "sequence": "块号声明异常",
    "bad_block_no": "块号越界",
    "duplicate_block": "块号重复",
    "missing_block": "块号缺失",
    "address_conflict": "同址内容冲突",
    "truncated": "截断",
    "protected_page": "变更页触及保护区",
    "form": "表单参数错误",
    "no_patch": "未选择补丁",
    "image_not_found": "镜像不存在",
}


@dataclass
class PackageError:
    """一条整单退回原因。block 为 UF2 块号（已知时），
    physical_block 为该块在文件中的物理序号（1 起）。"""

    code: str
    message: str
    block: int | None = None
    physical_block: int | None = None
    address: int | None = None

    def to_dict(self) -> dict:
        d: dict = {"code": self.code, "category": ERROR_CODES.get(self.code, self.code),
                   "message": self.message}
        if self.block is not None:
            d["block"] = self.block
        if self.physical_block is not None:
            d["physical_block"] = self.physical_block
        if self.address is not None:
            d["address"] = self.address
            d["address_hex"] = f"0x{self.address:08X}"
        return d


@dataclass
class BlockHeader:
    ordinal: int          # 物理记录序号（0 起）
    magic0: int
    magic1: int
    flags: int
    addr: int
    payload_size: int
    block_no: int
    num_blocks: int
    family: int
    magic_end: int = 0


@dataclass
class PatchBlock:
    """通过单块契约校验的补丁块。"""

    ordinal: int
    block_no: int
    num_blocks: int
    addr: int
    payload: bytes
    flags: int
    family: int


@dataclass
class ParseResult:
    errors: list[PackageError] = field(default_factory=list)
    headers: list[BlockHeader] = field(default_factory=list)   # 标记完整正确的块头
    blocks: list[PatchBlock] = field(default_factory=list)     # 通过单块校验的块
    total_bytes: int = 0
    physical_records: int = 0

    @property
    def ok(self) -> bool:
        return not self.errors


def read_exact(stream: BinaryIO, size: int) -> bytes:
    """从流中尽量读满 size 字节；流提前结束时返回实际读到的短字节。

    对常规文件一次 read 通常即满；对 WSGI/socket 流可避免短读误判。
    """
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def encode_block(*, flags: int, addr: int, payload: bytes, block_no: int,
                 num_blocks: int, family: int = RP2040_FAMILY_ID,
                 payload_size: int | None = None) -> bytes:
    """把一个 256 字节载荷编码成完整 512 字节 UF2 块。"""
    if payload_size is None:
        payload_size = len(payload)
    if payload_size > 476 or len(payload) > payload_size:
        raise ValueError("UF2 payload 超出 476 字节上限")
    record = bytearray(BLOCK_SIZE)
    header = HEADER_STRUCT.pack(
        UF2_MAGIC_START0, UF2_MAGIC_START1, flags, addr,
        payload_size, block_no, num_blocks, family,
    )
    record[0:HEADER_SIZE] = header
    record[HEADER_SIZE:HEADER_SIZE + len(payload)] = payload
    struct.pack_into("<I", record, MAGIC_END_OFFSET, UF2_MAGIC_END)
    return bytes(record)


def encode_data_block(addr: int, payload: bytes, block_no: int, num_blocks: int,
                      *, family: int = RP2040_FAMILY_ID,
                      flags: int = OUTPUT_FLAGS) -> bytes:
    """编码台架契约块：载荷必须恰为 256 字节。"""
    if len(payload) != PROGRAM_PAGE_SIZE:
        raise ValueError(f"台架补丁/输出载荷必须为 {PROGRAM_PAGE_SIZE} 字节，实际 {len(payload)}")
    return encode_block(flags=flags, addr=addr, payload=payload,
                        block_no=block_no, num_blocks=num_blocks, family=family,
                        payload_size=PROGRAM_PAGE_SIZE)


def _unpack_header(rec32: bytes, ordinal: int) -> BlockHeader:
    magic0, magic1, flags, addr, payload_size, block_no, num_blocks, family = \
        HEADER_STRUCT.unpack(rec32)
    return BlockHeader(
        ordinal=ordinal, magic0=magic0, magic1=magic1, flags=flags, addr=addr,
        payload_size=payload_size, block_no=block_no, num_blocks=num_blocks,
        family=family,
    )


def parse_patch(stream: BinaryIO, *, base: int = RP2040_BASE,
                image_size: int = RP2040_IMAGE_SIZE,
                expected_family: int = RP2040_FAMILY_ID) -> ParseResult:
    """按 512 字节物理记录解析补丁流并做单块级校验。

    块号完整性/重复、同址冲突由 :func:`validate_sequence` 与
    :func:`check_address_conflicts` 补充。本函数绝不抛异常用于格式问题，
    所有问题收集为 PackageError，便于一次性报告全部坏块。
    """
    result = ParseResult()
    ordinal = 0

    while True:
        rec = read_exact(stream, BLOCK_SIZE)
        if not rec:
            break
        result.total_bytes += len(rec)
        result.physical_records += 1

        # 末块断尾：物理记录不足 512 字节（文件在块中途结束）
        if len(rec) < BLOCK_SIZE:
            block_ref = None
            if len(rec) >= HEADER_SIZE:
                try:
                    block_ref = _unpack_header(rec[:HEADER_SIZE], ordinal).block_no
                except struct.error:
                    block_ref = None
            result.errors.append(PackageError(
                code="truncated",
                message=(f"末块断尾/截断：第 {ordinal + 1} 个物理块应为 512 字节，"
                         f"实际只读到 {len(rec)} 字节，UF2 文件在块中途结束"),
                block=block_ref, physical_block=ordinal + 1,
            ))
            ordinal += 1
            break

        magic_end = struct.unpack_from("<I", rec, MAGIC_END_OFFSET)[0]
        h = _unpack_header(rec[:HEADER_SIZE], ordinal)
        h.magic_end = magic_end

        # 1) 标记校验（两处起始 magic + 末尾 magic）
        bad_marks = []
        if h.magic0 != UF2_MAGIC_START0:
            bad_marks.append(f"magicStart0=0x{h.magic0:08X}")
        if h.magic1 != UF2_MAGIC_START1:
            bad_marks.append(f"magicStart1=0x{h.magic1:08X}")
        if magic_end != UF2_MAGIC_END:
            bad_marks.append(f"magicEnd=0x{magic_end:08X}")
        if bad_marks:
            result.errors.append(PackageError(
                code="bad_magic",
                message=f"UF2 标记错误（{'; '.join(bad_marks)}；期望 "
                        f"0x{UF2_MAGIC_START0:08X}/0x{UF2_MAGIC_START1:08X}/"
                        f"0x{UF2_MAGIC_END:08X}）",
                block=h.block_no, physical_block=ordinal + 1,
            ))
            ordinal += 1
            continue

        result.headers.append(h)

        # 2) 板型校验：必须带 familyID 标志且为 RP2040
        family_ok = bool(h.flags & UF2_FLAG_FAMILY_ID_PRESENT) and h.family == expected_family
        if not family_ok:
            if h.flags & UF2_FLAG_FAMILY_ID_PRESENT:
                fam_desc = f"familyID=0x{h.family:08X}"
            else:
                fam_desc = "未置 familyID 存在标志(0x2000)，family 字段不可用"
            result.errors.append(PackageError(
                code="board_mismatch",
                message=f"板型不符：本单镜像为 RP2040（期望 familyID=0x{expected_family:08X}），"
                        f"该块{fam_desc}，flags=0x{h.flags:08X}",
                block=h.block_no, physical_block=ordinal + 1,
            ))

        # 3) 载荷契约：固定 256 字节
        payload_ok = h.payload_size == PROGRAM_PAGE_SIZE
        if not payload_ok:
            result.errors.append(PackageError(
                code="bad_payload_size",
                message=f"载荷长度违反台架契约：每块载荷必须为 {PROGRAM_PAGE_SIZE} 字节且地址对齐，"
                        f"实际 payloadSize={h.payload_size}",
                block=h.block_no, physical_block=ordinal + 1,
            ))

        # 4) 256 字节地址对齐
        align_ok = h.addr % PROGRAM_PAGE_SIZE == 0
        if not align_ok:
            result.errors.append(PackageError(
                code="alignment",
                message=f"目标地址 0x{h.addr:08X} 未按 {PROGRAM_PAGE_SIZE} 字节对齐",
                block=h.block_no, physical_block=ordinal + 1, address=h.addr,
            ))

        # 5) 越界：[addr, addr+payloadSize) 必须落在读回镜像窗口内
        end_addr = h.addr + h.payload_size
        range_ok = h.addr >= base and end_addr <= base + image_size
        if not range_ok:
            result.errors.append(PackageError(
                code="out_of_range",
                message=f"地址越界：块写入区间 [0x{h.addr:08X}, 0x{end_addr:08X}) 超出 "
                        f"RP2040 读回镜像窗口 [0x{base:08X}, 0x{base + image_size:08X})",
                block=h.block_no, physical_block=ordinal + 1, address=h.addr,
            ))

        if family_ok and payload_ok and align_ok and range_ok:
            payload = bytes(rec[HEADER_SIZE:HEADER_SIZE + PROGRAM_PAGE_SIZE])
            result.blocks.append(PatchBlock(
                ordinal=ordinal, block_no=h.block_no, num_blocks=h.num_blocks,
                addr=h.addr, payload=payload, flags=h.flags, family=h.family,
            ))

        ordinal += 1

    if result.physical_records == 0:
        result.errors.append(PackageError(
            code="empty", message="补丁文件为空或没有任何 512 字节 UF2 块"))

    return result


def validate_sequence(headers: list[BlockHeader],
                      errors: list[PackageError], *,
                      max_missing_list: int = 20) -> None:
    """校验块号序列：numBlocks 一致、blockNo 在范围内、不重复、不缺失。

    物理顺序允许乱序；只检查编号集合是否恰为 0..numBlocks-1。
    """
    if not headers:
        return

    num_values = {h.num_blocks for h in headers}
    if len(num_values) > 1:
        errors.append(PackageError(
            code="sequence",
            message=f"各块声明的 numBlocks 不一致：取值 {sorted(num_values)}；"
                    f"同一补丁单的总块数必须相同",
        ))

    total = headers[0].num_blocks
    if total <= 0:
        errors.append(PackageError(
            code="sequence", message=f"numBlocks={total} 非法，总块数必须为正整数"))
        return

    for h in headers:
        if h.block_no < 0 or h.block_no >= total:
            errors.append(PackageError(
                code="bad_block_no",
                message=f"块号 #{h.block_no} 超出 numBlocks={total} 的合法范围 "
                        f"0..{total - 1}（物理第 {h.ordinal + 1} 块，地址 0x{h.addr:08X}）",
                block=h.block_no, physical_block=h.ordinal + 1, address=h.addr,
            ))

    by_no: dict[int, list[BlockHeader]] = {}
    for h in headers:
        by_no.setdefault(h.block_no, []).append(h)

    for bno in sorted(by_no):
        group = by_no[bno]
        if len(group) > 1:
            positions = "、".join(f"物理第 {h.ordinal + 1} 块" for h in group)
            errors.append(PackageError(
                code="duplicate_block",
                message=f"块号 #{bno} 重复：出现 {len(group)} 次（{positions}）；"
                        f"每块块号在单内必须唯一",
                block=bno,
                physical_block=group[0].ordinal + 1,
            ))

    present = set(by_no)
    missing = [b for b in range(total) if b not in present]
    if missing:
        shown = missing[:max_missing_list]
        tail = " …" if len(missing) > max_missing_list else ""
        errors.append(PackageError(
            code="missing_block",
            message=f"块号缺失：本单声明 {total} 块（编号 0..{total - 1}），"
                    f"实际缺少 {len(missing)} 个编号：{', '.join(map(str, shown))}{tail}",
            block=missing[0],
        ))


def check_address_conflicts(blocks: list[PatchBlock],
                            errors: list[PackageError]) -> None:
    """同一目标地址被多个块写入且载荷不同 -> 同址内容冲突。

    同址同内容视为冗余写，允许合并；同址异内容整单退回。
    """
    by_addr: dict[int, list[PatchBlock]] = {}
    for b in blocks:
        by_addr.setdefault(b.addr, []).append(b)

    for addr, group in sorted(by_addr.items()):
        if len(group) < 2:
            continue
        distinct = {b.payload for b in group}
        if len(distinct) > 1:
            nos = ", ".join(f"#{b.block_no}(物理第{b.ordinal + 1}块)" for b in group)
            errors.append(PackageError(
                code="address_conflict",
                message=f"同址内容冲突：地址 0x{addr:08X} 被块 {nos} 写入了不同的 "
                        f"{PROGRAM_PAGE_SIZE} 字节载荷，无法确定以哪块为准",
                address=addr,
            ))


def iter_uf2_blocks(data: bytes) -> Iterator[tuple[BlockHeader, bytes]]:
    """仅供工具/校验脚本使用：从完整字节串迭代 (头, 载荷)。"""
    for ordinal in range(0, len(data) // BLOCK_SIZE):
        rec = data[ordinal * BLOCK_SIZE:(ordinal + 1) * BLOCK_SIZE]
        h = _unpack_header(rec[:HEADER_SIZE], ordinal)
        h.magic_end = struct.unpack_from("<I", rec, MAGIC_END_OFFSET)[0]
        payload = bytes(rec[HEADER_SIZE:HEADER_SIZE + h.payload_size])
        yield h, payload


def format_hex_addr(addr: int) -> str:
    return f"0x{addr:08X}"


def parse_address_text(text: str) -> int:
    """解析用户填写的地址。

    - 带 ``0x/0X`` 前缀（或 ``0b/0o``）时按对应进制解析；
    - 无前缀时按维修台习惯一律视为十六进制（如 ``10001000`` = 0x10001000）。
    """
    if text is None:
        raise ValueError("地址为空")
    s = str(text).strip()
    if not s:
        raise ValueError("地址为空")
    try:
        if s[:2].lower() in ("0x", "0b", "0o"):
            return int(s, 0)
        return int(s, 16)
    except ValueError as exc:
        raise ValueError(f"无法解析地址 {text!r}（十六进制，示例：0x10001000）") from exc
