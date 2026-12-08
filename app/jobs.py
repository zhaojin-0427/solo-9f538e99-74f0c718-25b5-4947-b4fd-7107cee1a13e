"""制包任务产物存储与临时盘峰值计量。

每次成功制包在 ``JOB_ROOT/<job_id>/`` 下留下：
- ``output.uf2``：仅含内容有变的完整 4 KiB 页展开后的 UF2；
- ``report.json``：页面报告的同一份机器可读结果。

坏单/保护退回的任务目录会立即删除，不产生可下载产物。
"""

from __future__ import annotations

import json
import os
import re
import resource
import shutil
import threading
import time
import uuid
from pathlib import Path

from .readback import ReadCounter

JOB_ID_RE = re.compile(r"^[0-9a-f]{12}$")


class TempMeter:
    """请求级临时盘字节峰值计量。

    以“当前仍占用的受管临时字节数”为 gauge，记录高水位。制包输出是
    顺序增长的单个文件，因此峰值即输出文件最终大小；上传暂存由
    Werkzeug 管理，解析完即关闭，不与输出阶段叠加。
    """

    def __init__(self) -> None:
        self._active = 0
        self.peak = 0
        self.written = 0
        self._lock = threading.Lock()

    def add(self, n: int) -> None:
        with self._lock:
            self._active += n
            self.written += n
            if self._active > self.peak:
                self.peak = self._active

    def remove(self, n: int) -> None:
        with self._lock:
            self._active = max(0, self._active - n)

    def snapshot(self) -> dict:
        with self._lock:
            return {"peak_bytes": self.peak, "written_bytes": self.written}


def read_rss_bytes() -> int:
    """从 /proc/self/status 读取当前常驻内存（字节）；非 Linux 回退 ru_maxrss。"""
    try:
        with open("/proc/self/status", "r", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) * 1024  # kB -> B
    except OSError:
        pass
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024


def read_peak_rss_bytes() -> int:
    """进程生命周期内峰值 RSS（Linux ru_maxrss 单位为 KiB）。"""
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024


class ServiceMetrics:
    """进程级指标：读回累计实读、任务计数与 RSS。"""

    def __init__(self) -> None:
        self.readback = ReadCounter()
        self.jobs_ok = 0
        self.jobs_rejected = 0
        self.jobs_no_change = 0
        self._lock = threading.Lock()
        self.started_at = time.time()

    def merge_readback(self, job_counter: ReadCounter) -> None:
        """把单个工单的读回实读量并入进程累计。"""
        with self.readback._lock:  # noqa: SLF001 - 同包协作
            self.readback._bytes += job_counter.bytes_read
            self.readback._calls += job_counter.calls

    def record_outcome(self, outcome: str) -> None:
        with self._lock:
            if outcome == "ok":
                self.jobs_ok += 1
            elif outcome == "rejected":
                self.jobs_rejected += 1
            elif outcome == "no_change":
                self.jobs_no_change += 1

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "uptime_seconds": int(time.time() - self.started_at),
                "rss_current_bytes": read_rss_bytes(),
                "rss_peak_bytes": read_peak_rss_bytes(),
                "rss_current_mib": round(read_rss_bytes() / 1048576, 2),
                "rss_peak_mib": round(read_peak_rss_bytes() / 1048576, 2),
                "readback_total_bytes": self.readback.bytes_read,
                "readback_total_mib": round(self.readback.bytes_read / 1048576, 3),
                "readback_read_calls": self.readback.calls,
                "jobs_ok": self.jobs_ok,
                "jobs_rejected": self.jobs_rejected,
                "jobs_no_change": self.jobs_no_change,
            }


class JobStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def new_id(self) -> str:
        return uuid.uuid4().hex[:12]

    def job_dir(self, job_id: str) -> Path:
        if not JOB_ID_RE.match(job_id or ""):
            raise KeyError(job_id)
        return self.root / job_id

    def output_path(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "output.uf2"

    def report_path(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "report.json"

    def create(self) -> tuple[str, Path]:
        job_id = self.new_id()
        d = self.job_dir(job_id)
        d.mkdir(parents=True, exist_ok=False)
        return job_id, d / "output.uf2"

    def save_report(self, job_id: str, report: dict) -> None:
        self.report_path(job_id).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    def load_report(self, job_id: str) -> dict | None:
        p = self.report_path(job_id)
        if not p.is_file():
            return None
        return json.loads(p.read_text(encoding="utf-8"))

    def discard(self, job_id: str) -> None:
        shutil.rmtree(self.job_dir(job_id), ignore_errors=True)

    def cleanup(self, *, keep: int = 50, max_age_seconds: int = 24 * 3600) -> int:
        """删除过期/超量任务目录，返回清理数量。"""
        removed = 0
        try:
            entries = [p for p in self.root.iterdir() if p.is_dir() and JOB_ID_RE.match(p.name)]
        except FileNotFoundError:
            return 0
        now = time.time()
        aged = [p for p in entries if now - p.stat().st_mtime > max_age_seconds]
        for p in aged:
            shutil.rmtree(p, ignore_errors=True)
            removed += 1
        remaining = sorted(
            (p for p in self.root.iterdir() if p.is_dir() and JOB_ID_RE.match(p.name)),
            key=lambda p: p.stat().st_mtime,
        )
        for p in remaining[: max(0, len(remaining) - keep)]:
            shutil.rmtree(p, ignore_errors=True)
            removed += 1
        return removed


def ensure_dirs(*paths: str | Path) -> None:
    for p in paths:
        Path(p).mkdir(parents=True, exist_ok=True)


def fs_free_bytes(path: str | Path) -> int:
    return shutil.disk_usage(str(path)).free
