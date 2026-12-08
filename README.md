# 维修台 RP2040 UF2 制包页

维修台烧写器按 **4 KiB 页**擦除。本项目用 **Flask** 提供一个内网制包网页：在只读卷上的
RP2040 原始读回镜像（**16 MiB，起址 `0x10000000`**）基础上，上传该板型（RP2040，
UF2 familyID `0xE48BFF56`）的 UF2 闪存补丁并填写保护地址区间；服务做块级校验、
按 4 KiB 页合成“只含内容有变完整页”的下载 UF2，未覆盖字节一律沿用读回值。

- 补丁块可乱序；每块载荷契约为 **256 字节且 256 B 对齐**。
- 标记错 / 板型不符 / 块号缺失或重复 / 截断 / 越界 / 同址内容冲突 / 保护页命中：
  **报出块（UF2 块号 + 物理块序号）与原因，整单退回，不出包**。
- 无内容变更时提示“无需擦写”，不生成下载包。
- 页面报告每单 **读回镜像实读量** 与 **新增临时盘峰值**；逐页改一块满样例实测
  本单实读恰为 **16 MiB（≤ 17 MiB）**，服务峰值 RSS 约 **40 MiB（≤ 64 MiB）**。

## 目录

```
app/
  uf2.py        # UF2 常量、512B 块解析、全部校验、输出块编码（纯标准库）
  readback.py   # 16MiB 只读镜像的 os.pread 按页计数读取器
  packager.py   # 制包编排：校验→按页比对→流式生成输出 UF2→保护判定
  jobs.py       # 任务产物存储、临时盘峰值计量、进程 RSS/累计实读指标
  catalog.py    # 只读镜像卷扫描与 basename 安全解析
  web.py        # Flask 路由与 JSON API
  server.py     # 入口 python -m app.server
  config.py      # 环境变量配置
  templates/index.html
  static/style.css, app.js
tools/
  prepare_image.py   # 生成确定性 16 MiB 读回镜像
  make_samples.py    # 生成两个交付样例
  e2e_check.py       # 30 项端到端实测（自动起服务）
  resource_check.py   # 资源约束实测（RSS/实读/临时盘）
  verify_uf2.py       # 补齐后读回逐字节核对
data/images/rp2040_readback.bin   # 16 MiB 读回镜像（已生成，挂载为只读卷）
samples/
  patch_page_one_block.uf2          # 样例①：逐页改一块（4096 块，乱序）
  patch_last_block_truncated.uf2    # 样例②：末块断尾（坏包，1856 B）
Dockerfile, docker-compose.yml, .dockerignore, requirements.txt, Makefile
DELIVERY.md     # 实现说明、实测记录与待补项（交付报告）
```

## 一、Docker Compose 启动（交付主路径）

```bash
# 仓库已附带生成好的 data/images/rp2040_readback.bin 与 samples/*.uf2
docker compose up --build -d
# 浏览器打开 http://localhost:8000
docker compose logs -f uf2-pack
docker compose down
```

Compose 把 `./data` 以 **只读** 绑定挂载到容器 `/data`（镜像卷），把 `./var`
挂载到 `/app/var`（工单产物 `var/jobs/<job_id>/output.uf2` 与 `report.json`）。
端口映射 `8000:8000`，并带 `/healthz` 健康检查。

若镜像/样例缺失，可在宿主机重新生成（只依赖 Python 标准库）：

```bash
python3 tools/prepare_image.py     # -> data/images/rp2040_readback.bin (16 MiB)
python3 tools/make_samples.py      # -> samples/ 两个样例
```

> 本仓库交付环境的沙箱内没有 Docker 守护进程（无 docker 二进制、禁止 user namespace），
> 因此 Compose 未在该沙箱内实际构建运行；应用本身已用同一入口 `python -m app.server`
> 完成全部实测，详见 `DELIVERY.md`。在装有 Docker 的交付机上 `docker compose up --build` 即可。

## 二、宿主机直接运行（无 Docker 时）

```bash
python3 -m pip install -r requirements.txt   # 或 python3 -m venv .venv && ...
python3 tools/prepare_image.py
python3 tools/make_samples.py
python3 -m app.server            # 默认 0.0.0.0:8000，可用 UF2_PORT 覆盖
```

Debian/Ubuntu 系统 Python 受 PEP 668 限制时，可加 `--break-system-packages`，
或使用 venv / `pipx`。

## 三、网页操作

1. **选择镜像**：下拉框列出只读卷 `/data/images` 中的镜像（名称、MiB、起址、是否符合 16 MiB 契约），
   可点“刷新”重新扫描。
2. **上传补丁**：选择 `.uf2`，或点样例按钮一键载入
   - 「逐页改一块（正常样例，4096 块/乱序）」；
   - 「末块断尾（坏包样例，应被退回）」。
   也支持拖拽。
3. **填保护区间**：两个十六进制地址输入框，语义为半开 `[起址, 止址)`，
   例如 `0x10000000` – `0x10001000` 保护第 0 个 4 KiB 页；两者都留空表示不设保护。
4. 点 **生成 UF2 制包**：
   - 成功：显示工单 ID、指标卡片（**读回实读量/字节数/次数、临时盘峰值、RSS**）、
     下载按钮（`output.uf2`，SHA-256）与逐页改动清单（可分页）；
   - 退回：红色错误清单，每条含错误码、类别、UF2 块号/物理块位置/地址与中文原因；
     保护命中时另列全部命中页址；
   - 无变更：黄色“无需擦写”提示。

## 四、HTTP API

### `GET /api/images`
返回镜像卷清单。

### `GET /api/metrics`
进程指标：当前/峰值 RSS（字节与 MiB）、读回镜像进程累计实读字节与 pread 次数、工单计数。

### `GET /samples/<name>`
下载随附样例（`patch_page_one_block.uf2` / `patch_last_block_truncated.uf2`）。

### `POST /api/package`
两种提交编码：

**A. multipart/form-data（网页与 `curl -F` 使用）**

| 字段 | 说明 |
|---|---|
| `image` | 镜像文件名（镜像卷内 basename），如 `rp2040_readback.bin` |
| `patch` | UF2 补丁文件（512 B/块，载荷 256 B） |
| `protection_start` / `protection_end` | 可选，十六进制，半开区间两端；需同时填写或同时留空 |
| `protection_range` | 可选，组合形式 `0x10000000-0x10001000`（与上面两字段二选一） |

```bash
curl -F image=rp2040_readback.bin \
     -F protection_start=0x10000000 -F protection_end=0x10001000 \
     -F patch=@samples/patch_page_one_block.uf2 \
     http://localhost:8000/api/package
```

**B. 原始 UF2 字节流**：`Content-Type: application/octet-stream`，镜像与保护区间走
query（`?image=...&protection_start=...&protection_end=...`）或
`X-Image` / `X-Protection-Start` / `X-Protection-End` 请求头。

响应：

- `200` 且 `"status":"ok"`：扁平报告，含 `job_id`、`changed_page_count`、
  `changed_pages[]`（每页 `address_hex`、`changed_slots`）、`output`
  （`block_count`、`bytes`、`sha256`、`download_url`）、`metrics`；
- `200` 且 `"status":"no_change"`：无需擦写；
- `422` 且 `"ok":false`、`errors[]`：整单退回。每个错误：
  `{code, category, message, block?, physical_block?, address?, address_hex?}`；
  保护退回另含 `protected_pages[]`。
- `400`：表单/参数问题（缺文件、保护区间非法、镜像名不存在等）；`413`：上传超 64 MiB。

错误码：

| code | 含义 | 定位信息 |
|---|---|---|
| `bad_magic` | UF2 标记错误（三处 magic） | block / 物理块 |
| `board_mismatch` | familyID 非 RP2040 或缺 family 标志 | block / 物理块 |
| `bad_payload_size` | 载荷不是 256 B | block / 物理块 |
| `alignment` | 目标地址未按 256 B 对齐 | block + 地址 |
| `out_of_range` | 写入区间超出 `[0x10000000,0x11000000)` | block + 地址 |
| `duplicate_block` / `missing_block` / `bad_block_no` / `sequence` | 块号重复/缺失/越界/numBlocks 不一致 | 块号/物理位置 |
| `truncated` | 文件或末块截断（不足 512 B 记录） | 物理块 + 可读块号 + 实得长度 |
| `address_conflict` | 同址不同载荷 | 地址 + 相关块号 |
| `protected_page` | 变更页触及保护区 | 全部命中页址 |
| `no_patch` / `form` / `image_not_found` / `empty` | 请求级问题 | — |

### `GET /api/jobs/<job_id>`
回查工单报告（`report.json` 同内容）。

### `GET /api/jobs/<job_id>/download`
下载 `output.uf2`（附件名 `rp2040-uf2-<job_id>.uf2`）。退回/无变更工单无产物，返回 404。

## 五、样例与实测工具

```bash
make e2e       # 自动起一次性服务，跑 30 项断言（功能+错误类别+资源+读回核对）
make resource  # 全新服务只跑逐页样例“制包→下载”，输出 RSS/实读/临时盘报告
make verify    # 对 /tmp/uf2-e2e/downloaded-good.uf2 做补齐后读回逐字节核对
```

也可直接：

```bash
python3 tools/e2e_check.py --port 8011
python3 tools/resource_check.py --port 8012
python3 tools/verify_uf2.py --image data/images/rp2040_readback.bin \
  --patch samples/patch_page_one_block.uf2 \
  --uf2 <下载的 output.uf2> --write-post /tmp/post-flash.bin
```

## 六、资源与正确性设计

- **内存**：不加载 16 MiB 镜像；按 4 KiB 页 `os.pread` 读取，单页 `bytearray` 合成；
  输出 UF2 以 1 MiB 缓冲顺序写临时任务文件，块头 `numBlocks` 用 `pwrite` 回填，
  不整份入内存。制包路由全局串行锁，保证峰值口径稳定。
- **实读量**：读取器按 `os.pread` 实际返回字节计数；逐页改一块样例触及全部 4096 页，
  每页恰读一次 4096 B → 本单实读 **16,777,216 B = 16 MiB**（≤ 17 MiB）。
- **临时盘峰值**：`TempMeter` 对输出写盘字节做 gauge 高水位计量并在报告中给出；
  上传暂存由 Werkzeug 管理、解析完即关闭，不与输出阶段叠加。
- **出包内容**：仅对“至少一个 256 B 槽位与读回不同”的 4 KiB 页出包；
  每页展开为 16 个 UF2 块，未改槽位直接拷贝读回字节；输出块号 0..N-1 连续、
  `numBlocks=N`、familyID `0xE48BFF56`。
- **整单退回**：所有格式/序列/冲突错误一次性收集报告；保护命中或校验失败时
  删除任务目录，不产生下载。
- **安全**：镜像选择只允许镜像卷内 basename 并做 resolve 越界检查；
  样例文件名白名单；任务 ID 正则校验；上传体积上限 64 MiB。
