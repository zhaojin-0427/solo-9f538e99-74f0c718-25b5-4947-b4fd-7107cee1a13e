#!/usr/bin/env python3
"""资源约束实测：针对「逐页改一块」样例，从制包到下载测量：

  - 服务进程峰值 RSS（/proc/<pid>/status 轮询 + 服务自身 ru_maxrss），上限 64 MiB；
  - 读回镜像本单累计实读字节（服务计数，os.pread 精确记账），上限 17 MiB；
  - 页面报告的新增临时盘峰值；
  - 下载产物大小/哈希。

使用全新临时任务目录启动一次性服务，避免其它工单污染累计口径。
用法：python3 tools/resource_check.py [--port 8012]
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

MIB = 1024 * 1024
RSS_LIMIT = 64 * MIB
READ_LIMIT = 17 * MIB
GOOD_SAMPLE = REPO_ROOT / "samples" / "patch_page_one_block.uf2"
IMAGE_NAME = "rp2040_readback.bin"
WORK = Path("/tmp/uf2-resource")


def post_multipart(port: int, fields: dict[str, str], file_field: str,
                   filename: str, content: bytes) -> tuple[int, dict]:
    boundary = "----res" + os.urandom(8).hex()
    body = bytearray()
    for k, v in fields.items():
        body += (f"--{boundary}\r\nContent-Disposition: form-data; "
                 f'name="{k}"\r\n\r\n{v}\r\n').encode()
    body += (f"--{boundary}\r\nContent-Disposition: form-data; "
             f'name="{file_field}"; filename="{filename}"\r\n'
             f"Content-Type: application/octet-stream\r\n\r\n").encode()
    body += content + b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=180)
    conn.request("POST", "/api/package", body=bytes(body), headers={
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "Content-Length": str(len(body))})
    resp = conn.getresponse()
    data = json.loads(resp.read().decode())
    conn.close()
    return resp.status, data


def get_bytes(port: int, path: str) -> bytes:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=180) as r:
        return r.read()


def read_proc_rss(pid: int) -> int:
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    except OSError:
        pass
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8012)
    args = ap.parse_args()
    WORK.mkdir(parents=True, exist_ok=True)
    (WORK / "jobs").mkdir(exist_ok=True)
    log = open(WORK / "server.log", "wb")

    env = os.environ.copy()
    env.update({
        "UF2_HOST": "127.0.0.1", "UF2_PORT": str(args.port),
        "UF2_JOB_DIR": str(WORK / "jobs"),
        "UF2_TMP_DIR": str(WORK / "tmp"),
    })
    proc = subprocess.Popen([sys.executable, "-m", "app.server"], cwd=str(REPO_ROOT),
                            env=env, stdout=log, stderr=subprocess.STDOUT,
                            start_new_session=True)
    rss_max_external = 0
    stop = threading.Event()

    def sample():
        nonlocal rss_max_external
        while not stop.is_set():
            rss_max_external = max(rss_max_external, read_proc_rss(proc.pid))
            stop.wait(0.02)

    sampler = threading.Thread(target=sample, daemon=True)
    try:
        deadline = time.time() + 40
        while time.time() < deadline:
            if proc.poll() is not None:
                print(Path(WORK / "server.log").read_bytes()[-4000:].decode("utf-8", "replace"))
                return 2
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{args.port}/healthz", timeout=3).read()
                break
            except OSError:
                time.sleep(0.3)
        else:
            print("服务启动超时")
            return 2

        sampler.start()
        patch = GOOD_SAMPLE.read_bytes()
        t0 = time.time()
        status, report = post_multipart(
            args.port, {"image": IMAGE_NAME, "protection_start": "", "protection_end": ""},
            "patch", GOOD_SAMPLE.name, patch)
        package_ms = (time.time() - t0) * 1000
        if status != 200 or report.get("status") != "ok":
            stop.set()
            print("制包失败：", json.dumps(report, ensure_ascii=False, indent=2)[:3000])
            return 1

        t0 = time.time()
        uf2 = get_bytes(args.port, report["output"]["download_url"])
        download_ms = (time.time() - t0) * 1000
        (WORK / "output.uf2").write_bytes(uf2)
        time.sleep(0.3)
        stop.set()
        sampler.join(timeout=2)

        _, metrics_resp = None, None
        with urllib.request.urlopen(f"http://127.0.0.1:{args.port}/api/metrics", timeout=5) as r:
            metrics = json.loads(r.read().decode())["metrics"]

        m = report["metrics"]
        result = {
            "sample": "patch_page_one_block.uf2（逐页改一块，4096 块输入 / 4096 变更页）",
            "package_http_status": status,
            "package_elapsed_ms": round(package_ms, 1),
            "download_elapsed_ms": round(download_ms, 1),
            "input_patch_bytes": len(patch),
            "changed_pages": report["changed_page_count"],
            "output_uf2_blocks": report["output"]["block_count"],
            "output_uf2_bytes": len(uf2),
            "output_sha256": report["output"]["sha256"],
            "readback_actual_bytes": m["readback_bytes_read"],
            "readback_actual_mib": m["readback_bytes_read_mib"],
            "readback_calls": m["readback_calls"],
            "readback_limit_mib": 17,
            "readback_within_limit": m["readback_bytes_read"] <= READ_LIMIT,
            "temp_disk_peak_bytes": m["temp_disk_peak_bytes"],
            "temp_disk_peak_mib": m["temp_disk_peak_mib"],
            "rss_peak_server_ru_maxrss_bytes": m["rss_peak_bytes"],
            "rss_peak_server_ru_maxrss_mib": round(m["rss_peak_bytes"] / MIB, 2),
            "rss_peak_external_proc_sampled_bytes": rss_max_external,
            "rss_peak_external_mib": round(rss_max_external / MIB, 2),
            "rss_limit_mib": 64,
            "rss_within_limit": max(m["rss_peak_bytes"], rss_max_external) < RSS_LIMIT,
            "process_cumulative_readback_bytes": metrics["readback_total_bytes"],
            "process_cumulative_readback_mib": metrics["readback_total_mib"],
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        (WORK / "resource-report.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

        ok = result["readback_within_limit"] and result["rss_within_limit"]
        print("\n[RESULT]", "资源约束全部满足 ✅" if ok else "存在超限 ❌")
        return 0 if ok else 1
    finally:
        stop.set()
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except ProcessLookupError:
            proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        log.close()


if __name__ == "__main__":
    sys.exit(main())
