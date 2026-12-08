# 交付说明：维修台 RP2040 UF2 制包页

本文件按要求写明**实现、实测结果与待补项**。所有功能均在本工作区用真实 HTTP 流程实测通过；
Docker Compose 编排文件与 Dockerfile 已交付，因当前沙箱无 Docker 运行时（详见“待补项”），
容器内启动留待交付机执行 `docker compose up --build`。

## 1. 需求映射与实现概览

| 任务要求 | 实现位置与方式 |
|---|---|
| Flask UF2 制包页 | `app/web.py` + `app/templates/index.html` + `app/static/app.js`（原生 JS，无外网依赖） |
| 4 KiB 页擦除语义 | `app/uf2.py: ERASE_PAGE_SIZE=4096`；输出按“变更完整页”展开为 16 个 256 B UF2 块 |
| 只读卷 16 MiB、起址 `0x10000000` | `data/images/rp2040_readback.bin`（脚本生成，恰好 16,777,216 B）；Compose 以 `./data:/data:ro` 挂载到 `/data/images`；常量 `RP2040_BASE/IMAGE_SIZE`，可由环境变量覆盖 |
| 网页选择镜像 | `GET /` 服务端渲染下拉；`GET /api/images` 扫描镜像卷；只允许卷内 basename 并做 `resolve()` 越界检查（`app/catalog.py`） |
| 上传该板型 UF2 补丁 | 解析三处 magic、family 标志与 `familyID=0xE48BFF56`（RP2040）；不符报 `board_mismatch` |
| 填保护地址区间 | 网页两个十六进制输入（半开 `[起,止)`），也支持 `protection_range=起-止`；非法/单边/与镜像无交集返回 400 |
| 块可乱序、载荷 256 B、地址对齐 | 按 512 B 物理记录流式解析；不依赖物理顺序；校验 `payloadSize==256` 与 `addr%256==0`；样例用固定种子洗牌（首 8 块号 3524,2850,2222,…） |
| 标记错 | `bad_magic`：magicStart0/1 与 magicEnd 任一不符，报字段实测值、UF2 块号与物理块 |
| 板型不符 | `board_mismatch`：缺 `0x2000` family 标志或 familyID≠`0xE48BFF56` |
| 块号缺失/重复 | `validate_sequence()`：所有块 `numBlocks` 一致、`blockNo∈[0,N)`、编号计数去重后必须恰为 `0..N-1`；重复报全部物理位置，缺失报缺失编号（最多列 20 个） |
| 截断 | `read_exact()` 防短读；末条物理记录 <512 B 即 `truncated`，若残段含 32 B 头则带出 `blockNo`，并报实得字节（样例：第 4 物理块 / blockNo=3 / 实得 320 B） |
| 越界 | `out_of_range`：`[addr, addr+payloadSize)` 必须落在 `[0x10000000,0x11000000)` |
| 同址内容冲突 | `check_address_conflicts()`：同地址多块载荷不同 → `address_conflict`，报地址与相关块号/物理位置；同址同内容视为冗余合并 |
| 报块和原因、整单退回 | 错误一次性收集为 `PackageError`（含 code/类别/中文原因/block/physical_block/address），API 返回 422 与 `errors[]`；校验失败不创建任务产物 |
| 下载 UF2 只含内容有变的完整页 | `app/packager.py`：对每个被触及的 4 KiB 页 `os.pread` 读一次，逐 256 槽与补丁比对；仅当至少一槽不同才出页；合成页 = 读回字节 + 补丁槽，整页编码 16 块 |
| 未覆盖字节沿用读回值 | 合成页以读回 4096 B 为 `bytearray` 底，只覆写变化槽；已用“补齐后读回”逐字节证明 |
| 变更页触及保护区报页址、整单退回 | 单页区间相交判定；返回 `protected_page` 汇总错误 + `protected_pages[]`（全部命中页的 4 KiB 对齐页址），删除已写暂存 |
| 无变更提示无需擦写 | 返回 `status:"no_change"` 与中文提示，页面黄色卡片；不生成下载 |
| 两个样例 | `samples/patch_page_one_block.uf2`（4096 块/2 MiB，逐页改第 0 槽，乱序）与 `samples/patch_last_block_truncated.uf2`（1856 B，末块 320 B 断尾）；网页一键载入、可直接下载；生成器 `tools/make_samples.py` |
| 逐页样例 RSS≤64 MiB | 不加载整镜像、按页读、流式写输出；最终代码实测服务峰值 RSS 外部采样约 **40.1 MiB**（资源专项，`/proc` 20 ms 轮询）/ `ru_maxrss` 36.8 MiB；全套件多场景后进程 `ru_maxrss` 42.56 MiB，均 < 64 MiB，见下 |
| 读回累计实读≤17 MiB | `CountingReadback` 按 `os.pread` 实际返回字节记账；满样例 4096 页各读一次 = **16.0 MiB**，报告每单 `readback_bytes_read`；下载不读镜像 |
| 页面报告实读量与新增临时盘峰值 | 成功/无变更/退回响应均带 `metrics`：实读字节/MiB/次数、`temp_disk_peak_bytes/MiB`、RSS 当前/峰值；网页指标卡片与顶栏轮询 `/api/metrics` |
| Docker Compose 启动 | `Dockerfile`（python:3.11-slim + Flask）、`docker-compose.yml`（8000 端口、`./data:ro`、`./var` 可写、healthcheck） |
| 交付前核对 + 实测 | 见第 3、4 节；自动化 `tools/e2e_check.py` 30/30 通过 |

### 关键工程决策

1. **读一次、算一页、写一页**：满样例恰好触及全部 4096 页，每页一次 4096 B `pread`，
   本单实读严格等于 16 MiB，留出 1 MiB 预算余量；下载只发送已落盘的 `output.uf2`，
   不再触碰镜像，因此“制包到下载”窗口累计实读不变。
2. **RSS 受控**：进程内不持有 16 MiB 镜像或整份输出；补丁块载荷总量在样例中仅 1 MiB
   （最坏满镜像补丁约 16 MiB，仍远低于上限场景的实际样例）；输出经 1 MiB 缓冲顺序写盘，
   块头 `numBlocks` 在知道总块数后用 `os.pwrite` 回填，避免把 32 MiB 输出读回内存。
3. **临时盘计量诚实**：`TempMeter` 以写盘字节 gauge 记录高水位（满样例 = 输出 32 MiB）；
   Werkzeug 上传 SpooledTemporaryFile 在解析结束后随请求关闭，不计入与输出叠加的峰值。
   任务产物保留在 `var/jobs/<id>/` 供下载与排查，启动时按 24 h/50 个清理。
4. **双提交通道**：网页与 `curl -F` 走 multipart；另支持 `application/octet-stream`
   原始流 + query/头传参，便于脚本与评测。
5. **确定性产物**：样例洗牌固定种子；同一补丁多次制包输出 SHA-256 恒为
   `d917b80f11f57813a8e0149a958d2f5acc509e2058d0321f09648553fa167a8c`。

## 2. 启动方式

```bash
# 主交付路径（交付机有 Docker）
docker compose up --build -d
# 打开 http://localhost:8000

# 或宿主机直接运行（本沙箱实测方式，Python 3.11 + Flask 3.1.3）
python3 -m pip install -r requirements.txt
python3 tools/prepare_image.py     # 仓库已附产物，可跳过
python3 tools/make_samples.py      # 仓库已附产物，可跳过
python3 -m app.server              # 0.0.0.0:8000
```

常用命令见 `Makefile`（`make e2e / resource / verify / up / down / clean`）。

## 3. 实测记录（本工作区真实执行）

测试环境：Linux 7.0 / Python 3.11.2 / Flask 3.1.3 / Werkzeug 3.1.9 / 12 核 / 15 GiB RAM；
沙箱无 Docker 守护进程。测试均由脚本自动拉起 `python -m app.server` 真实 HTTP 服务完成。

### 3.1 端到端 30 项断言：30/30 通过

命令：`python3 tools/e2e_check.py`（Makefile 目标 `make e2e`，默认端口 8011；
末次复核 `--port 8013`）（日志：`docs/evidence/e2e-check.log`）

覆盖与结果（全部 PASS）：

- 首页 200 含标题与两个样例入口；`/api/images` 列出 `rp2040_readback.bin`
  （16,777,216 B，`base_hex=0x10000000`，`exact_expected_size=true`）；
- 样例下载：正常样例 2,097,152 B = 4096×512；坏样例 1,856 B = 3×512+320；
- **逐页改一块正常制包**：HTTP 200，耗时约 0.37–0.41 s（末次复核 0.38 s）；
  - `readback_bytes_read = 16,777,216`（16.0 MiB，4096 次 pread），≤ 17 MiB ✅
  - `changed_page_count = 4096`；输出 `block_count = 65536`、`bytes = 33,554,432`（32 MiB）
  - `temp_disk_peak_bytes = 33,554,432`（32.0 MiB）
  - 服务 RSS：制包响应内 `ru_maxrss` 峰值 37.41 MiB、采样线程最大 VmRSS 41.2 MiB，< 64 MiB ✅
  - 变更页地址序列恰为 `0x10000000 + i*4096`（i=0..4095），每页 `changed_slots=[0]`
- **下载与补齐后读回**：下载 32 MiB UF2，SHA 与报告一致；用
  `tools/verify_uf2.py` 把“原始补丁”和“下载制包 UF2”分别叠加到读回基线，
  两份烧后镜像 **逐字节一致**：
  `sha256=736a41e45a4face787a458c0cd4ee28a6a11eb8c20aa060b3203d33f25498660`；
  模拟烧后读回文件存于 `/tmp/uf2-e2e/post-flash-readback.bin`；
  下载产物经独立序列校验：65536 块、`numBlocks` 全部回填为 65536、块号 0..65535 连续、
  地址 `[0x10000000,0x10ffff00]` 全部 256 B 对齐且在窗内；
- **末块断尾坏包**：HTTP 422，`codes=['truncated','missing_block']`；
  截断错误精确定位 `block=3, physical_block=4`，消息含“实际只读到 320 字节”；
- **坏包后再制正常包**：紧接着再次提交同一正常样例 → 200 成功，新工单 ID
  （最终代码复核轮为 `94d70b8f00bb`，前几轮为 `d140dcb700ab`、`044ecdd327ab`），
  下载产物 SHA 与首单完全相同（无状态/残留影响）；
- **保护测试**：区间 `[0x10000000,0x10001000)` 提交逐页样例 → 422
  `protected_page`，`protected_pages` 恰 1 页、页址 `0x10000000`；
- 七类内存构造坏包全部 422 且命中对应 code：`bad_magic`（magic 改 0xDEADBEEF）、
  `board_mismatch`（family=0x12345678）、`duplicate_block`（两块均 #0/num=2，
  并附带 `missing_block #1`）、`missing_block`（编号 0,2/num=3）、
  `out_of_range`（`0x12000000`）、`alignment`（`0x10000010`）、
  `address_conflict`（同址 `0x10000100` 两块不同载荷 #0/#1）；
- **无变更**：构造载荷恰为镜像首 256 B 的单块补丁 → 200 `status=no_change`，
  消息含“无需擦写”，响应无 `output`；本单仅实读 4096 B（1 页）；
- 原始 octet-stream + query 通道同样得到 `no_change`；
- `GET /api/jobs/<id>` 报告回查正常。

全套件结束时进程指标（同一服务累计多轮场景，非单次预算口径；最终代码复核轮）：
`rss_current_mib=41.24`、`rss_peak_mib=43.0`、`readback_total_mib=48.008`
（多单累计：2 个成功满样例各 16 MiB、1 次保护扫描 16 MiB、2 次无变更各 4 KiB 等），
工单计数 ok=2 / rejected=10 / no_change=2。

### 3.2 资源专项实测（全新服务、仅“逐页改一块”制包→下载）

命令：`python3 tools/resource_check.py --port 8012`（末次复核用 8014）
（结构化结果：`docs/evidence/resource-report.json`，完整输出：`docs/evidence/resource-check.log`）

```json
{
  "package_elapsed_ms": 366.6,
  "download_elapsed_ms": 83.4,
  "readback_actual_bytes": 16777216,
  "readback_actual_mib": 16.0,
  "readback_calls": 4096,
  "readback_limit_mib": 17,
  "readback_within_limit": true,
  "temp_disk_peak_bytes": 33554432,
  "temp_disk_peak_mib": 32.0,
  "rss_peak_server_ru_maxrss_mib": 36.81,
  "rss_peak_external_mib": 40.14,
  "rss_limit_mib": 64,
  "rss_within_limit": true,
  "process_cumulative_readback_mib": 16.0,
  "output_sha256": "d917b80f11f57813a8e0149a958d2f5acc509e2058d0321f09648553fa167a8c"
}
```

即：**制包到下载窗口内服务进程累计实读 = 16.0 MiB ≤ 17 MiB；峰值 RSS（外部 20 ms 采样）
40.14 MiB、服务 `ru_maxrss` 36.81 MiB，均 ≤ 64 MiB；新增临时盘峰值 32.0 MiB
（输出 UF2 本体，顺序写高水位）**。多轮复测中 RSS 峰值在 36.8–43.0 MiB 区间波动，
余量充足。

### 3.3 curl 手工流程（模拟评测/运维调用）

对 8000 端口常驻服务实测：

- `curl -F` 上传断尾坏样例 → `HTTP 422`，返回 `truncated`（block=3/physical_block=4/实得 320）
  与连带的 `missing_block`；
- 带保护第 0 页提交正常样例 → `HTTP 422`，`protected_page` 消息与
  `protected_pages=[0x10000000]`，报告实读 16.0 MiB、临时盘峰值 32.0 MiB（暂存已丢弃）；
- 保护只填起址 → `HTTP 400` 中文参数错误；
- 正常制包 → `HTTP 200`（0.40 s），工单 `3a2ff5a1e927`，下载 33,554,432 B，
  `sha256=d917b80f…67a8c`；`tools/verify_uf2.py` 核对 **PASS**；
- 静态资源 `/static/style.css`（200, 10,475 B）、`/static/app.js`（200, 14,957 B，
  `node --check` 语法通过）、样例路由、任务报告接口均 200。

### 3.4 交付前核对

- `python3 -m py_compile app/*.py tools/*.py`：通过；
- `node --check app/static/app.js`：通过；
- PyYAML 解析 `docker-compose.yml`：服务/端口/只读卷/构建段结构正确；
  `Dockerfile` 关键指令（基础镜像、依赖安装、COPY app/samples、CMD、HEALTHCHECK）齐全；
- 镜像与样例字节数、SHA 如上；工作区文件清单见 `git status`（初始提交为空归档，
  本次全部为新增交付文件，未做 git commit——按约定仅在用户要求时提交）；
- 测试产生的 `var/jobs/*` 产物已清理（保留 `.gitkeep`）；`/tmp/uf2-*` 证据保留在临时目录，
  关键日志复制到 `docs/evidence/`。

## 4. 待补项 / 已知限制

1. **未在本沙箱实际执行 `docker compose up`**：环境中没有 docker/podman 二进制、
   无 `/var/run/docker.sock`，且 unprivileged user namespace 被禁止（`unshare -Urn`
   Operation not permitted），无法运行容器守护进程。已用与容器相同的入口
   `python -m app.server`、相同依赖版本（Flask 3.1.3，即 requirements 范围
   `>=3.0,<4` 的当前版本）完成全部功能与资源实测；Compose/Dockerfile 仅做了静态校验。
   **交付机上需执行一次 `docker compose up --build` 做容器内确认**（尤其确认构建期
   可访问 PyPI、`./data` 只读挂载与 `./var` 写权限）。
2. **未做真实浏览器点击自动化**（沙箱无 Chromium/Playwright）：前端逻辑经
   `node --check` 与 API 契约核对，页面所有数据均来自已实测的 JSON 接口；
   建议交付机用浏览器或 Playwright 走一遍“点样例按钮→提交→下载”。
3. **使用 Flask 内置多线程开发服务器**（`app.run(threaded=True)`），定位为维修台
   内网单工位工具；制包路由已有全局串行锁。若将来多工位并发，建议换
   `gunicorn -w 1 -k gthread --threads 8`（代码无需改动，WSGI 对象为 `app.server:app`），
   并据此复测 RSS 口径。
4. **读回镜像是脚本生成的确定性合成镜像**（每页含 `RP20` 魔数/基址/页号瓦片），
   不是真实设备 dump；格式与长度严格符合题设（16 MiB、`0x10000000`）。
   接入真实读回时，把文件放到 `data/images/rp2040_readback.bin`（或改
   `UF2_IMAGE_DIR`）即可，校验/计量逻辑不依赖图案内容；建议用真实镜像再跑一次
   `tools/verify_uf2.py`。
5. **RSS 口径**：页面/接口报告的是服务进程自身 `VmRSS` 与 `ru_maxrss`；
   `resource_check.py` 另用 `/proc/<pid>/status` 20 ms 轮询外部采样。
   若评测以容器 cgroup `memory.usage_in_bytes`（含页缓存）为准，数值会高于进程 RSS
   （读镜像/写产物产生的页缓存），但进程常驻内存与“64 MiB RSS”约束按上述口径达标。
6. **任务保留策略**：默认保留 50 个工单/24 h（启动清理），产物在绑定挂载 `./var`；
   长期使用可加日志/磁盘配额或定时清理。当前无鉴权与审计日志，仅限可信内网。
7. 保护区间目前按**地址相交**判定变更页命中（半开区间与 4 KiB 页求交）；
   若后续需要“按擦除粒度把保护区间吸附到页边界”或多段保护区，可在
   `app/packager.py` 的 ProtectionRange 基础上扩展为区间列表。
8. 未提交 git commit（用户未要求）；如需，可按仓库约定提交并附带
   `Co-Authored-By: Claude Code <noreply@anthropic.com>`。

## 5. 一键复现实测

```bash
make image samples compile     # 生成数据/样例并编译
make e2e                       # 30/30 端到端
make resource                  # RSS/实读/临时盘专项
make verify                    # 补齐后读回逐字节核对
docker compose up --build      # 交付启动
```

证据文件：`docs/evidence/e2e-check.log`（最终代码 30/30 完整 E2E 输出）、
`docs/evidence/resource-check.log`、`docs/evidence/resource-report.json`。
