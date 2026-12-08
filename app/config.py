"""运行配置：全部可经环境变量覆盖，容器内由 docker-compose 注入。"""

from __future__ import annotations

import os
from pathlib import Path

from .uf2 import RP2040_BASE, RP2040_IMAGE_SIZE

ROOT = Path(__file__).resolve().parent.parent
MIB = 1024 * 1024


def _path_env(key: str, default: Path) -> Path:
    return Path(os.environ.get(key, str(default)))


class Config:
    root: Path = ROOT
    image_dir: Path = _path_env("UF2_IMAGE_DIR", ROOT / "data" / "images")
    samples_dir: Path = _path_env("UF2_SAMPLES_DIR", ROOT / "samples")
    job_dir: Path = _path_env("UF2_JOB_DIR", ROOT / "var" / "jobs")
    tmp_dir: Path = _path_env("UF2_TMP_DIR", ROOT / "var" / "tmp")

    host: str = os.environ.get("UF2_HOST", "0.0.0.0")
    port: int = int(os.environ.get("UF2_PORT", "8000"))

    base: int = int(os.environ.get("RP2040_BASE", hex(RP2040_BASE)), 0)
    image_size: int = int(os.environ.get("RP2040_IMAGE_SIZE", str(RP2040_IMAGE_SIZE)), 0)

    # 单个上传请求上限（满镜像补丁 UF2 约 32 MiB，留足 multipart 余量）
    max_upload_bytes: int = int(os.environ.get("UF2_MAX_UPLOAD_BYTES", str(64 * MIB)))

    job_keep: int = int(os.environ.get("UF2_JOB_KEEP", "50"))
    job_max_age_seconds: int = int(os.environ.get("UF2_JOB_MAX_AGE", str(24 * 3600)))


config = Config()
