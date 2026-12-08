"""Flask 路由：制包网页、JSON 制包 API、任务下载、样例与指标。"""

from __future__ import annotations

import re
import threading
from pathlib import Path

from flask import (
    Flask, jsonify, render_template, request, send_from_directory, send_file,
)

from .catalog import ImageCatalog, ImageCatalogError
from .config import config
from .jobs import JobStore, ServiceMetrics, ensure_dirs
from .packager import ProtectionRange, run_package
from .uf2 import parse_address_text

_JOB_ID_RE = re.compile(r"^[0-9a-f]{12}$")
_SAMPLE_RE = re.compile(r"^[A-Za-z0-9._-]+\.uf2$")


class WebError(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status

    def to_dict(self) -> dict:
        return {"code": self.code, "category": self.code, "message": self.message}


def _parse_protection(start_raw: str | None, end_raw: str | None,
                      range_raw: str | None, base: int, size: int) -> ProtectionRange | None:
    """解析保护地址区间。

    支持两个字段（起/止）或一个 ``起-止`` 组合字段；区间为半开 [start, end)。
    全部留空表示不设保护区。
    """
    start_text = start_raw
    end_text = end_raw
    if range_raw and range_raw.strip():
        parts = re.split(r"\s*(?:\.\.|~|–|—|-|至)\s*", range_raw.strip(), maxsplit=1)
        if len(parts) != 2 or not parts[0].strip() or not parts[1].strip():
            raise WebError("form", "保护区间格式应为“起址-止址”，例如 0x10001000-0x10001FFF")
        start_text, end_text = parts[0], parts[1]

    s_blank = start_text is None or not str(start_text).strip()
    e_blank = end_text is None or not str(end_text).strip()
    if s_blank and e_blank:
        return None
    if s_blank or e_blank:
        raise WebError("form", "保护起址与止址必须同时填写；若不需要保护区请两者都留空")

    try:
        start = parse_address_text(start_text)
        end = parse_address_text(end_text)
    except ValueError as exc:
        raise WebError("form", str(exc)) from exc

    if end <= start:
        raise WebError("form",
                       f"保护止址 0x{end:08X} 必须大于起址 0x{start:08X}（按半开区间 [起, 止) 处理）")
    if end <= base or start >= base + size:
        raise WebError("form",
                       f"保护区间 [0x{start:08X}, 0x{end:08X}) 与镜像窗口 "
                       f"[0x{base:08X}, 0x{base + size:08X}) 没有交集")
    return ProtectionRange(start=start, end=end)


def _extract_package_request():
    """统一两种提交方式：

    1. 网页 FormData（multipart/form-data）：字段 image / protection_start /
       protection_end / patch；
    2. 原始 UF2 流（application/octet-stream）：镜像与保护区间走 query/header。
    """
    ctype = (request.content_type or "").split(";", 1)[0].strip().lower()

    if ctype == "multipart/form-data":
        image_name = (request.form.get("image") or "").strip()
        start_raw = request.form.get("protection_start")
        end_raw = request.form.get("protection_end")
        range_raw = request.form.get("protection_range")
        upload = request.files.get("patch")
        if upload is None or not upload.filename:
            raise WebError("no_patch", "未收到 UF2 补丁文件（multipart 字段名必须为 patch）")
        filename = Path(upload.filename).name or "patch.uf2"
        return (image_name, start_raw, end_raw, range_raw,
                upload.stream, filename, upload.close)

    # 原始请求体即 UF2 字节流
    image_name = (request.args.get("image")
                  or request.headers.get("X-Image") or "").strip()
    start_raw = request.args.get("protection_start") or request.headers.get("X-Protection-Start")
    end_raw = request.args.get("protection_end") or request.headers.get("X-Protection-End")
    range_raw = request.args.get("protection_range") or request.headers.get("X-Protection-Range")
    filename = Path(request.headers.get("X-Patch-Filename", "patch.uf2")).name
    return (image_name, start_raw, end_raw, range_raw,
            request.stream, filename, lambda: None)


def create_app() -> Flask:
    ensure_dirs(config.job_dir, config.tmp_dir)
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = config.max_upload_bytes

    catalog = ImageCatalog(config.image_dir, base=config.base, expected_size=config.image_size)
    jobs = JobStore(config.job_dir)
    service_metrics = ServiceMetrics()
    pack_lock = threading.Lock()
    app.extensions["uf2"] = {
        "catalog": catalog, "jobs": jobs, "metrics": service_metrics,
        "lock": pack_lock,
    }

    @app.get("/healthz")
    def healthz():
        return jsonify({
            "ok": True,
            "service": "rp2040-uf2-pack",
            "image_dir": str(config.image_dir),
            "images": [e.to_dict() for e in catalog.list()],
            "metrics": service_metrics.snapshot(),
        })

    @app.get("/")
    def index():
        return render_template(
            "index.html",
            images=[e.to_dict() for e in catalog.list()],
            base_hex=f"0x{config.base:08X}",
            image_size_mib=config.image_size // (1024 * 1024),
            samples=[
                {"name": "patch_page_one_block.uf2",
                 "title": "逐页改一块（正常样例，4096 块/乱序）",
                 "kind": "good"},
                {"name": "patch_last_block_truncated.uf2",
                 "title": "末块断尾（坏包样例，应被退回）",
                 "kind": "bad"},
            ],
        )

    @app.get("/api/images")
    def api_images():
        return jsonify({"ok": True, "images": [e.to_dict() for e in catalog.list()],
                        "base": config.base, "base_hex": f"0x{config.base:08X}",
                        "image_size": config.image_size})

    @app.get("/api/metrics")
    def api_metrics():
        return jsonify({"ok": True, "metrics": service_metrics.snapshot()})

    @app.get("/samples/<name>")
    def sample_file(name: str):
        if not _SAMPLE_RE.match(name):
            raise WebError("form", "非法样例文件名", 404)
        if not (config.samples_dir / name).is_file():
            raise WebError("image_not_found", f"样例 {name} 不存在", 404)
        return send_from_directory(config.samples_dir, name,
                                   as_attachment=True, download_name=name)

    @app.post("/api/package")
    def api_package():
        try:
            (image_name, start_raw, end_raw, range_raw,
             patch_stream, filename, close_stream) = _extract_package_request()
            protection = _parse_protection(start_raw, end_raw, range_raw,
                                           config.base, config.image_size)
            try:
                image = catalog.resolve(image_name)
            except ImageCatalogError as exc:
                raise WebError("image_not_found", str(exc), 400) from exc
        except WebError as exc:
            return jsonify({"ok": False, "errors": [exc.to_dict()]}), exc.status

        try:
            # 台架单工单串行：保证 RSS/临时盘峰值与实读计数口径稳定
            with pack_lock:
                result = run_package(
                    image=image,
                    patch_stream=patch_stream,
                    patch_filename=filename,
                    protection=protection,
                    jobs=jobs,
                    metrics=service_metrics,
                    base=config.base,
                    image_size=config.image_size,
                )
        finally:
            try:
                close_stream()
            except Exception:
                pass

        if result.get("status") == "rejected":
            return jsonify({"ok": False, **result}), 422
        return jsonify({"ok": True, **result}), 200

    @app.get("/api/jobs/<job_id>")
    def api_job(job_id: str):
        if not _JOB_ID_RE.match(job_id):
            return jsonify({"ok": False, "errors": [
                {"code": "form", "message": "非法任务 ID"}]}), 404
        report = jobs.load_report(job_id)
        if report is None:
            return jsonify({"ok": False, "errors": [
                {"code": "image_not_found", "message": f"任务 {job_id} 不存在或已清理"}]}), 404
        return jsonify({"ok": True, **report})

    @app.get("/api/jobs/<job_id>/download")
    def job_download(job_id: str):
        if not _JOB_ID_RE.match(job_id):
            return jsonify({"ok": False, "errors": [
                {"code": "form", "message": "非法任务 ID"}]}), 404
        path = jobs.output_path(job_id)
        if not path.is_file():
            return jsonify({"ok": False, "errors": [
                {"code": "image_not_found",
                 "message": f"任务 {job_id} 的 UF2 产物不存在（可能是被退回的工单或已清理）"}]}), 404
        return send_file(str(path), as_attachment=True,
                         download_name=f"rp2040-uf2-{job_id}.uf2",
                         mimetype="application/octet-stream")

    @app.errorhandler(413)
    def too_large(_err):
        return jsonify({"ok": False, "errors": [
            {"code": "form",
             "message": f"上传体超过上限 {config.max_upload_bytes // (1024 * 1024)} MiB"}]}), 413

    @app.errorhandler(WebError)
    def handle_web_error(exc: WebError):
        return jsonify({"ok": False, "errors": [exc.to_dict()]}), exc.status

    @app.errorhandler(404)
    def not_found(_err):
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "errors": [
                {"code": "form", "message": f"接口不存在：{request.path}"}]}), 404
        return render_template("index.html", images=[e.to_dict() for e in catalog.list()],
                               base_hex=f"0x{config.base:08X}",
                               image_size_mib=config.image_size // (1024 * 1024),
                               samples=[]), 404

    return app
