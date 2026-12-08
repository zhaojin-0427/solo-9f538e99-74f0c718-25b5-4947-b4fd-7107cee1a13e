"""只读卷上 RP2040 原始读回镜像的计数读取器。

设计要点（对应台架资源约束）：
- 镜像固定 16 MiB、起址 0x10000000；
- 不把整镜像读入内存，而是按 4 KiB 擦除页用 ``os.pread`` 单次定位读取；
- 每个被补丁触及的 4 KiB 页恰好读一次，因此逐页改一块的满样例
  累计实读 = 4096 * 4096 = 16 MiB（<= 17 MiB 预算）；
- 所有读取字节都计入 :class:`ReadCounter`，页面据此报告“实读量”。
"""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass

from .uf2 import ERASE_PAGE_SIZE, RP2040_BASE, RP2040_IMAGE_SIZE


class ReadCounter:
    """进程内累计实读字节计数器（线程安全）。"""

    def __init__(self) -> None:
        self._bytes = 0
        self._calls = 0
        self._lock = threading.Lock()

    def add(self, n: int) -> None:
        with self._lock:
            self._bytes += n
            self._calls += 1

    @property
    def bytes_read(self) -> int:
        with self._lock:
            return self._bytes

    @property
    def calls(self) -> int:
        with self._lock:
            return self._calls

    def snapshot(self) -> dict:
        with self._lock:
            return {"bytes": self._bytes, "calls": self._calls}


@dataclass
class ImageInfo:
    name: str
    path: str
    size: int
    base: int


class CountingReadback:
    """对单个读回镜像文件的只读、按页计数访问。"""

    def __init__(self, path: str, *, base: int = RP2040_BASE,
                 image_size: int = RP2040_IMAGE_SIZE,
                 counter: ReadCounter | None = None) -> None:
        self.path = path
        self.base = base
        self.image_size = image_size
        self.counter = counter or ReadCounter()
        self._fd = os.open(path, os.O_RDONLY)
        try:
            st = os.fstat(self._fd)
        except Exception:
            os.close(self._fd)
            raise
        self.actual_size = st.st_size
        if self.actual_size < self.image_size:
            os.close(self._fd)
            raise ValueError(
                f"读回镜像 {path} 长度 {self.actual_size} 字节，"
                f"短于要求的 {self.image_size} 字节（16 MiB）")

    def read_page(self, page_index: int) -> bytes:
        """读取第 page_index 个 4 KiB 擦除页（相对镜像起址）。"""
        offset = page_index * ERASE_PAGE_SIZE
        if offset + ERASE_PAGE_SIZE > self.image_size:
            raise IndexError(f"页号 {page_index} 超出镜像范围")
        data = os.pread(self._fd, ERASE_PAGE_SIZE, offset)
        # 常规文件上 pread 应返回满页；按实际返回值记账，保证“实读量”真实。
        self.counter.add(len(data))
        return data

    def close(self) -> None:
        fd = getattr(self, "_fd", -1)
        if fd >= 0:
            os.close(fd)
            self._fd = -1

    def __enter__(self) -> "CountingReadback":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
