#!/usr/bin/env python3
"""端到端实测：自动启动 Flask 服务，走真实 HTTP 完成全部交付场景。

覆盖：
  - 镜像列表/首页/样例文件；
  - 「逐页改一块」正常样例：制包 -> 指标（实读=16 MiB <=17、RSS 峰值<64 MiB）
    -> 下载 -> 与“原始补丁叠加期望”逐字节核对（补齐后读回）；
  - 「末块断尾」坏包 -> 422 且报物理块/块号/截断原因；
  - 坏包之后再制正常包（新工单成功）；
  - 保护区间命中变更页 -> 422 报页址；
  - 其余坏包类别：标记错/板型不符/块号重复/缺失/越界/对齐/同址冲突；
  - 无变更 -> no_change 提示无需擦写；
  - 原始 octet-stream 提交通道与任务报告接口。

用法：python3 tools/e2e_check.py [--port 8011] [--keep-server]
退出码 0 表示全部断言通过。
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import io
import json
import os
import signal
import struct
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app.uf2 import (  # noqa: E402
    BLOCK_SIZE, ERASE_PAGE_SIZE, PROGRAM_PAGE_SIZE, RP2040_BASE,
    RP2040_IMAGE_SIZE, UF2_MAGIC_START0, encode_block, encode_data_block,
    parse_patch,
)

DATA_IMAGE = REPO_ROOT / "data" / "images" / "rp2040_readback.bin"
GOOD_SAMPLE = REPO_ROOT / "samples" / "patch_page_one_block.uf2"
BAD_SAMPLE = REPO_ROOT / "samples" / "patch_last_block_truncated.uf2"
ARTIFACT_DIR = Path("/tmp/uf2-e2e")

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, cond: bool, detail: str = "") -> bool:
    CHECKS.append((name, bool(cond), detail))
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f" -- {detail}" if detail else ""))
    return bool(cond)


# ---- HTTP 辅助 -----------------------------------------------------------

def http_request(host: str, port: int, method: str, path: str, *,
                 body: bytes | None = None, headers: dict | None = None,
                 timeout: int = 180):
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    conn.request(method, path, body=body, headers=headers or {})
    resp = conn.getresponse()
    data = resp.read()
    status = resp.status
    ctype = resp.getheader("Content-Type", "")
    conn.close()
    if "application/json" in ctype:
        try:
            return status, json.loads(data.decode("utf-8")), data
        except json.JSONDecodeError:
            return status, None, data
    return status, None, data


def multipart(host: str, port: int, path: str, fields: dict[str, str],
              files: dict[str, tuple[str, bytes, str]]) -> tuple[int, dict, bytes]:
    boundary = "----uf2e2e" + uuid.uuid4().hex
    buf = bytearray()
    for key, val in fields.items():
        buf += (f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
                f"{val}\r\n").encode("utf-8")
    for key, (filename, content, ctype) in files.items():
        buf += (f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{key}"; filename="{filename}"\r\n'
                f"Content-Type: {ctype}\r\n\r\n").encode("utf-8")
        buf += content
        buf += b"\r\n"
    buf += f"--{boundary}--\r\n".encode("utf-8")
    status, data, raw = http_request(
        host, port, "POST", path, body=bytes(buf),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                 "Content-Length": str(len(buf))})
    return status, data, raw


def wait_health(host: str, port: int, proc: subprocess.Popen, log_path: Path) -> None:
    deadline = time.time() + 40
    while time.time() < deadline:
        if proc.poll() is not None:
            tail = log_path.read_bytes()[-4000:].decode("utf-8", "replace")
            raise RuntimeError(f"服务进程提前退出 code={proc.returncode}\n{tail}")
        try:
            with urllib.request.urlopen(f"http://{host}:{port}/healthz", timeout=3) as r:
                if r.status == 200:
                    return
        except OSError:
            time.sleep(0.3)
    raise RuntimeError("等待 /healthz 超时")


def start_server(port: int):
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    log_path = ARTIFACT_DIR / "server.log"
    logf = open(log_path, "wb")
    env = os.environ.copy()
    env["UF2_HOST"] = "127.0.0.1"
    env["UF2_PORT"] = str(port)
    env["UF2_JOB_DIR"] = str(REPO_ROOT / "var" / "jobs")
    proc = subprocess.Popen(
        [sys.executable, "-m", "app.server"], cwd=str(REPO_ROOT),
        env=env, stdout=logf, stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    wait_health("127.0.0.1", port, proc, log_path)
    return proc, log_path


def stop_server(proc: subprocess.Popen) -> None:
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)


# ---- 期望核对 ------------------------------------------------------------

def apply_uf2_to_image(image: bytearray, uf2_bytes: bytes) -> int:
    parsed = parse_patch(io.BytesIO(uf2_bytes))
    assert not parsed.errors, [e.to_dict() for e in parsed.errors]
    for b in parsed.blocks:
        off = b.addr - RP2040_BASE
        image[off:off + len(b.payload)] = b.payload
    return len(parsed.blocks)


def sha256(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def fixture_block(addr=RP2040_BASE, payload=None, no=0, n=1, family=0xE48BFF56,
                  flags=0x2000, magic0=UF2_MAGIC_START0) -> bytes:
    payload = payload or bytes((i * 3 + no) & 0xFF for i in range(PROGRAM_PAGE_SIZE))
    rec = bytearray(encode_data_block(addr, payload, no, n, family=family, flags=flags))
    struct.pack_into("<I", rec, 0, magic0)
    return bytes(rec)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8011)
    ap.add_argument("--keep-server", action="store_true")
    args = ap.parse_args()
    host, port = "127.0.0.1", args.port

    if not DATA_IMAGE.is_file() or DATA_IMAGE.stat().st_size != RP2040_IMAGE_SIZE:
        print(f"[!] 缺少 16 MiB 镜像 {DATA_IMAGE}，请先运行 python3 tools/prepare_image.py")
        return 2
    if not GOOD_SAMPLE.is_file() or not BAD_SAMPLE.is_file():
        print("[!] 缺少样例，请先运行 python3 tools/make_samples.py")
        return 2

    proc, log_path = start_server(port)
    sampler_stop = threading.Event()
    rss_samples: list[int] = []

    def rss_sampler():
        while not sampler_stop.is_set():
            try:
                _, m, _ = http_request(host, port, "GET", "/api/metrics", timeout=5)
                if m:
                    rss_samples.append(m["metrics"]["rss_current_bytes"])
            except Exception:
                pass
            sampler_stop.wait(0.05)

    try:
        # 1) 首页 / 镜像 / 样例 ------------------------------------------------
        st, _idx_json, idx_raw = http_request(host, port, "GET", "/")
        idx_text = idx_raw.decode("utf-8", "replace")
        check("GET / 首页 200 且含标题与样例按钮",
              st == 200 and "RP2040 UF2 制包页" in idx_text
              and "patch_page_one_block.uf2" in idx_text,
              f"status={st}")

        st, images, _ = http_request(host, port, "GET", "/api/images")
        imgs = (images or {}).get("images", [])
        img_entry = next((i for i in imgs if i["name"] == DATA_IMAGE.name), None)
        check("镜像 API 列出 16 MiB 读回镜像且起址 0x10000000",
              st == 200 and img_entry is not None and img_entry["size"] == RP2040_IMAGE_SIZE
              and img_entry["base_hex"] == "0x10000000",
              json.dumps(img_entry, ensure_ascii=False) if img_entry else "未找到")

        st, _, good_raw = http_request(host, port, "GET", "/samples/patch_page_one_block.uf2")
        check("正常样例可下载且为 4096*512=2 MiB",
              st == 200 and len(good_raw) == GOOD_SAMPLE.stat().st_size == 4096 * BLOCK_SIZE,
              f"http={st} bytes={len(good_raw)}")
        st, _, bad_raw = http_request(host, port, "GET", "/samples/patch_last_block_truncated.uf2")
        check("坏包样例可下载且为截断长度 1856",
              st == 200 and len(bad_raw) == BAD_SAMPLE.stat().st_size == 3 * BLOCK_SIZE + 320,
              f"http={st} bytes={len(bad_raw)}")

        # 2) 逐页改一块：制包（带 RSS 采样）----------------------------------
        sampler = threading.Thread(target=rss_sampler, daemon=True)
        sampler.start()
        t0 = time.time()
        st, ok_resp, _ = multipart(
            host, port, "/api/package",
            {"image": DATA_IMAGE.name, "protection_start": "", "protection_end": ""},
            {"patch": (GOOD_SAMPLE.name, GOOD_SAMPLE.read_bytes(), "application/octet-stream")})
        elapsed = time.time() - t0
        sampler_stop.set()
        sampler.join(timeout=2)

        check("正常样例制包 HTTP 200", st == 200 and ok_resp and ok_resp.get("status") == "ok",
              f"http={st} elapsed={elapsed:.2f}s")
        if not ok_resp or ok_resp.get("status") != "ok":
            print(json.dumps(ok_resp, ensure_ascii=False, indent=2)[:3000])
            return _summary(CHECKS)

        m = ok_resp["metrics"]
        check("本单读回实读恰为 16 MiB（4096 页各读一次）且 <= 17 MiB 预算",
              m["readback_bytes_read"] == RP2040_IMAGE_SIZE
              and m["readback_bytes_read"] <= 17 * 1024 * 1024,
              f"read={m['readback_bytes_read']} ({m['readback_bytes_read_mib']} MiB, "
              f"calls={m['readback_calls']})")
        check("逐页改一块：4096 个变更页、输出 65536 块 / 32 MiB",
              ok_resp["changed_page_count"] == 4096
              and ok_resp["output"]["block_count"] == 4096 * 16
              and ok_resp["output"]["bytes"] == 4096 * 16 * BLOCK_SIZE == 32 * 1024 * 1024,
              f"pages={ok_resp['changed_page_count']} out={ok_resp['output']['block_count']} blocks")
        check("页面报告新增临时盘峰值 = 输出 UF2 大小 32 MiB",
              m["temp_disk_peak_bytes"] == ok_resp["output"]["bytes"],
              f"peak={m['temp_disk_peak_bytes']} ({m['temp_disk_peak_mib']} MiB)")
        peak_rss = max(m["rss_peak_bytes"], max(rss_samples, default=0))
        check("服务峰值 RSS < 64 MiB（含采样）",
              m["rss_peak_bytes"] < 64 * 1024 * 1024 and peak_rss < 64 * 1024 * 1024,
              f"ru_maxrss={m['rss_peak_mib']} MiB, sampled_max="
              f"{max(rss_samples, default=0) / 1048576:.1f} MiB, samples={len(rss_samples)}")
        check("全部变更页地址为 4KiB 对齐且覆盖 0x10000000..0x10FFF0000",
              [p["address"] for p in ok_resp["changed_pages"]] ==
              [RP2040_BASE + i * ERASE_PAGE_SIZE for i in range(4096)]
              and all(p["changed_slots"] == [0] for p in ok_resp["changed_pages"]),
              "首页/末页与槽位正确")

        # 3) 下载并做补齐后读回核对 -------------------------------------------
        dl_path = ok_resp["output"]["download_url"]
        st, _, dl_bytes = http_request(host, port, "GET", dl_path, timeout=120)
        ARTIFACT_DIR.joinpath("downloaded-good.uf2").write_bytes(dl_bytes)
        check("下载 UF2 200 且字节数/ SHA-256 与报告一致",
              st == 200 and len(dl_bytes) == ok_resp["output"]["bytes"]
              and sha256(dl_bytes) == ok_resp["output"]["sha256"],
              f"http={st} bytes={len(dl_bytes)} sha={sha256(dl_bytes)[:16]}…")

        orig = bytearray(DATA_IMAGE.read_bytes())
        expected = bytearray(orig)
        n_exp = apply_uf2_to_image(expected, GOOD_SAMPLE.read_bytes())
        actual = bytearray(orig)
        n_act = apply_uf2_to_image(actual, dl_bytes)
        check("补齐后读回：下载 UF2 烧写结果与原始补丁期望逐字节一致",
              bytes(actual) == bytes(expected) and n_exp == 4096 and n_act == 65536,
              f"patch_blocks={n_exp} output_blocks={n_act}")
        ARTIFACT_DIR.joinpath("post-flash-readback.bin").write_bytes(bytes(actual))

        st, job_json, _ = http_request(host, port, "GET", f"/api/jobs/{ok_resp['job_id']}")
        check("任务报告接口可回查", st == 200 and job_json and job_json["job_id"] == ok_resp["job_id"],
              f"http={st}")

        # 4) 末块断尾坏包 ------------------------------------------------------
        st, bad_resp, _ = multipart(
            host, port, "/api/package",
            {"image": DATA_IMAGE.name, "protection_start": "", "protection_end": ""},
            {"patch": (BAD_SAMPLE.name, BAD_SAMPLE.read_bytes(), "application/octet-stream")})
        codes = [e["code"] for e in (bad_resp or {}).get("errors", [])]
        trunc = next((e for e in (bad_resp or {}).get("errors", []) if e["code"] == "truncated"), None)
        check("末块断尾坏包 -> HTTP 422 且报 truncated",
              st == 422 and (bad_resp or {}).get("ok") is False and "truncated" in codes,
              f"http={st} codes={codes}")
        check("截断错误定位到 blockNo=3 / 物理第 4 块并说明实得 320 字节",
              trunc is not None and trunc.get("block") == 3
              and trunc.get("physical_block") == 4 and "320" in trunc["message"],
              json.dumps(trunc, ensure_ascii=False) if trunc else "无")

        # 5) 坏包之后再制正常包 -------------------------------------------------
        st, again, _ = multipart(
            host, port, "/api/package",
            {"image": DATA_IMAGE.name},
            {"patch": (GOOD_SAMPLE.name, GOOD_SAMPLE.read_bytes(), "application/octet-stream")})
        check("坏包后再次提交正常样例 -> 200 成功（状态无残留）",
              st == 200 and again and again.get("status") == "ok"
              and again["job_id"] != ok_resp["job_id"],
              f"http={st} job={again and again.get('job_id')}")
        if again and again.get("status") == "ok":
            st, _, dl2 = http_request(host, port, "GET", again["output"]["download_url"], timeout=120)
            check("第二个正常工单下载成功且与首单产物同 SHA（确定性）",
                  st == 200 and sha256(dl2) == ok_resp["output"]["sha256"],
                  f"http={st} sha={sha256(dl2)[:16]}…")

        # 6) 保护区间命中第 0 页 ------------------------------------------------
        st, prot_resp, _ = multipart(
            host, port, "/api/package",
            {"image": DATA_IMAGE.name,
             "protection_start": "0x10000000", "protection_end": "0x10001000"},
            {"patch": (GOOD_SAMPLE.name, GOOD_SAMPLE.read_bytes(), "application/octet-stream")})
        pcodes = [e["code"] for e in (prot_resp or {}).get("errors", [])]
        pp = (prot_resp or {}).get("protected_pages", [])
        check("保护第 0 页 -> 422 protected_page 且报错页址 0x10000000",
              st == 422 and "protected_page" in pcodes and bool(pp)
              and pp[0]["address_hex"] == "0x10000000",
              f"http={st} codes={pcodes}")
        # [0x10000000,0x10001000) 半开区间只覆盖第 0 个 4 KiB 页
        check("保护区间仅命中第 0 页（共 1 个页址）", len(pp) == 1,
              f"protected={[p['address_hex'] for p in pp[:5]]} count={len(pp)}")

        # 7) 其余坏包类别（内存构造后 multipart 上传）---------------------------
        neg_cases = [
            ("bad_magic", "标记错误",
             fixture_block(magic0=0xDEADBEEF)),
            ("board_mismatch", "板型不符",
             fixture_block(family=0x12345678)),
            ("duplicate_block", "块号重复",
             b"".join([fixture_block(addr=RP2040_BASE, no=0, n=2),
                       fixture_block(addr=RP2040_BASE + ERASE_PAGE_SIZE, no=0, n=2)])),
            ("missing_block", "块号缺失",
             b"".join([fixture_block(addr=RP2040_BASE, no=0, n=3),
                       fixture_block(addr=RP2040_BASE + 2 * ERASE_PAGE_SIZE, no=2, n=3)])),
            ("out_of_range", "越界",
             fixture_block(addr=0x12000000)),
            ("alignment", "地址未对齐",
             fixture_block(addr=RP2040_BASE + 0x10)),
            ("address_conflict", "同址内容冲突",
             b"".join([fixture_block(addr=RP2040_BASE + 0x100,
                                      payload=bytes([1] * 256), no=0, n=2),
                       fixture_block(addr=RP2040_BASE + 0x100,
                                      payload=bytes([2] * 256), no=1, n=2)])),
        ]
        for code, label, content in neg_cases:
            st, resp, _ = multipart(
                host, port, "/api/package", {"image": DATA_IMAGE.name},
                {"patch": (f"neg-{code}.uf2", content, "application/octet-stream")})
            got = [e["code"] for e in (resp or {}).get("errors", [])]
            check(f"坏包类别【{label}】-> 422 含 {code}",
                  st == 422 and code in got, f"http={st} codes={got}")

        # 重复块用例还应同时报缺失块号 1
        st, dup_resp, _ = multipart(
            host, port, "/api/package", {"image": DATA_IMAGE.name},
            {"patch": ("dup.uf2", neg_cases[2][2], "application/octet-stream")})
        check("重复块用例同时报块号缺失 #1",
              "missing_block" in [e["code"] for e in dup_resp["errors"]],
              json.dumps([(e["code"], e.get("block")) for e in dup_resp["errors"]]))

        # 8) 无变更 -------------------------------------------------------------
        first_slot = DATA_IMAGE.read_bytes()[:PROGRAM_PAGE_SIZE]
        nochange = fixture_block(addr=RP2040_BASE, payload=first_slot, no=0, n=1)
        st, nc, _ = multipart(
            host, port, "/api/package", {"image": DATA_IMAGE.name},
            {"patch": ("nochange.uf2", nochange, "application/octet-stream")})
        check("补丁与读回一致 -> 200 no_change 且提示无需擦写、无下载链接",
              st == 200 and nc and nc.get("status") == "no_change"
              and "无需擦写" in nc.get("message", "") and "output" not in nc,
              f"http={st} msg={ (nc or {}).get('message') }")
        check("无变更单只实读了 1 页 4096 字节",
              nc and nc["metrics"]["readback_bytes_read"] == ERASE_PAGE_SIZE,
              f"read={nc and nc['metrics']['readback_bytes_read']}")

        # 9) 原始 octet-stream 通道（无 multipart）----------------------------
        raw_headers = {"Content-Type": "application/octet-stream"}
        st, nc2, _ = http_request(
            host, port, "POST",
            f"/api/package?image={DATA_IMAGE.name}",
            body=nochange, headers=raw_headers)
        check("原始 UF2 流 + query 选镜像通道可用",
              st == 200 and nc2 and nc2.get("status") == "no_change", f"http={st}")

        # 10) 指标端点最终快照 --------------------------------------------------
        st, met, _ = http_request(host, port, "GET", "/api/metrics")
        print("\n==== 服务 /api/metrics 最终快照 ====")
        print(json.dumps(met["metrics"], ensure_ascii=False, indent=2))

        return _summary(CHECKS)
    finally:
        sampler_stop.set()
        if not args.keep_server:
            stop_server(proc)


def _summary(checks) -> int:
    passed = sum(1 for _, ok, _ in checks if ok)
    failed = len(checks) - passed
    print(f"\n==== E2E 结果：{passed}/{len(checks)} 通过，{failed} 失败 ====")
    if failed:
        print("失败项：")
        for name, ok, detail in checks:
            if not ok:
                print(f"  - {name} {detail}")
        print(f"服务日志：{ARTIFACT_DIR / 'server.log'}")
        return 1
    print(f"产物目录：{ARTIFACT_DIR}（downloaded-good.uf2 / post-flash-readback.bin / server.log）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
