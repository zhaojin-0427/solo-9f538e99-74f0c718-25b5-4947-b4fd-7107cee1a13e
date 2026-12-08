"""只读镜像卷目录扫描与安全解析。"""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass
from pathlib import Path

from .readback import ImageInfo
from .uf2 import RP2040_BASE, RP2040_IMAGE_SIZE

IMAGE_SUFFIXES = {".bin", ".img", ".rom", ".readback", ".raw"}


class ImageCatalogError(KeyError):
    """镜像选择/解析错误。"""


@dataclass
class ImageEntry:
    name: str
    size: int
    size_mib: float
    base: int
    base_hex: str
    exact_expected_size: bool

    def to_dict(self) -> dict:
        return asdict(self)


class ImageCatalog:
    """扫描只读卷上的镜像目录；只允许按 basename 选择，杜绝路径穿越。"""

    def __init__(self, directory: str | Path, *, base: int = RP2040_BASE,
                 expected_size: int = RP2040_IMAGE_SIZE) -> None:
        self.directory = Path(directory)
        self.base = base
        self.expected_size = expected_size

    def list(self) -> list[ImageEntry]:
        if not self.directory.is_dir():
            return []
        entries: list[ImageEntry] = []
        for p in sorted(self.directory.iterdir(), key=lambda x: x.name):
            if not p.is_file():
                continue
            if p.suffix.lower() not in IMAGE_SUFFIXES and not p.name.startswith("rp2040"):
                continue
            try:
                size = p.stat().st_size
            except OSError:
                continue
            entries.append(ImageEntry(
                name=p.name,
                size=size,
                size_mib=round(size / (1024 * 1024), 3),
                base=self.base,
                base_hex=f"0x{self.base:08X}",
                exact_expected_size=size == self.expected_size,
            ))
        return entries

    def resolve(self, name: str) -> ImageInfo:
        if not name or not str(name).strip():
            available = [e.name for e in self.list()]
            raise ImageCatalogError(
                f"未选择镜像；镜像卷 {self.directory} 中可用：{available or '（目录为空）'}")
        name = Path(str(name).strip()).name  # 去掉任何目录分量
        target = (self.directory / name).resolve()
        root = self.directory.resolve()
        if root not in target.parents and target != root:
            raise ImageCatalogError(f"镜像名 {name!r} 越出镜像卷目录")
        if not target.is_file():
            raise ImageCatalogError(f"镜像 {name!r} 不存在于只读卷 {self.directory}")
        return ImageInfo(name=name, path=str(target), size=target.stat().st_size,
                         base=self.base)

    def first(self) -> ImageInfo | None:
        entries = self.list()
        if not entries:
            return None
        return self.resolve(entries[0].name)
