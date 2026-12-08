/* 维修台 UF2 制包页前端逻辑（原生 JS，无外部依赖） */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const form = $("packForm");
  const fileInput = $("patchFile");
  const fileInfo = $("fileInfo");
  const fileDrop = $("fileDrop");
  const imageSelect = $("imageSelect");
  const imageHint = $("imageHint");
  const resultBody = $("resultBody");
  const resultEmpty = $("resultEmpty");
  const submitBtn = $("submitBtn");
  const formStatus = $("formStatus");

  const MIB = 1024 * 1024;

  function fmtMiB(bytes, digits) {
    if (bytes === null || bytes === undefined) return "—";
    return (bytes / MIB).toFixed(digits == null ? 2 : digits) + " MiB";
  }
  function fmtBytes(n) {
    return Number(n).toLocaleString("en-US") + " B";
  }
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));
  }
  function toast(msg, kind) {
    const t = document.createElement("div");
    t.className = "toast " + (kind || "");
    t.textContent = msg;
    document.body.appendChild(t);
    setTimeout(() => t.remove(), 4200);
  }

  // ---- 镜像提示 ---------------------------------------------------------
  function refreshImageHint() {
    const opt = imageSelect.selectedOptions[0];
    if (!opt) { imageHint.textContent = ""; return; }
    imageHint.textContent =
      "当前镜像：" + opt.value + "；起址 " + opt.dataset.base +
      "；标称长度 " + opt.dataset.size + " MiB" +
      (opt.dataset.exact === "1" ? "（与 16 MiB 契约一致）" : "（长度与 16 MiB 契约不符，提交将被拒绝）");
  }
  imageSelect.addEventListener("change", refreshImageHint);
  refreshImageHint();

  $("refreshImages").addEventListener("click", async () => {
    try {
      const r = await fetch("/api/images");
      const data = await r.json();
      const cur = imageSelect.value;
      imageSelect.innerHTML = (data.images || []).map((im) =>
        `<option value="${esc(im.name)}" data-base="${im.base_hex}" data-size="${im.size_mib}"${im.exact_expected_size ? ' data-exact="1"' : ""}>
          ${esc(im.name)}（${im.size_mib} MiB · 起址 ${im.base_hex}）</option>`).join("")
        || '<option value="">（镜像目录为空）</option>';
      if (cur && [...imageSelect.options].some((o) => o.value === cur)) imageSelect.value = cur;
      refreshImageHint();
      toast("镜像卷已刷新：" + (data.images || []).length + " 个镜像", "ok");
    } catch (e) { toast("刷新镜像失败：" + e, "bad"); }
  });

  // ---- 文件选择/拖拽/样例载入 ------------------------------------------
  function setPickedFile(file) {
    if (!file) return;
    const dt = new DataTransfer();
    dt.items.add(file);
    fileInput.files = dt.files;
    fileInfo.textContent = "已选择：" + file.name + "（" + fmtMiB(file.size, 3) + " / " + file.size + " 字节）";
    fileInfo.classList.add("picked");
  }
  $("chooseFile").addEventListener("click", () => fileInput.click());
  fileInput.addEventListener("change", () => {
    const f = fileInput.files[0];
    if (f) setPickedFile(f);
  });
  ["dragenter", "dragover"].forEach((ev) => fileDrop.addEventListener(ev, (e) => {
    e.preventDefault(); fileDrop.classList.add("dragover");
  }));
  ["dragleave", "drop"].forEach((ev) => fileDrop.addEventListener(ev, (e) => {
    e.preventDefault(); fileDrop.classList.remove("dragover");
  }));
  fileDrop.addEventListener("drop", (e) => {
    const f = e.dataTransfer.files && e.dataTransfer.files[0];
    if (f) setPickedFile(f);
  });

  async function loadSample(name) {
    try {
      formStatus.textContent = "正在载入样例 " + name + " …";
      formStatus.classList.add("busy");
      const r = await fetch("/samples/" + encodeURIComponent(name));
      if (!r.ok) throw new Error("HTTP " + r.status);
      const blob = await r.blob();
      setPickedFile(new File([blob], name, { type: "application/octet-stream" }));
      formStatus.textContent = "样例已载入，可直接点“生成 UF2 制包”";
      toast("已载入样例：" + name, "ok");
    } catch (e) {
      formStatus.textContent = "";
      toast("样例载入失败：" + e, "bad");
    } finally {
      formStatus.classList.remove("busy");
    }
  }
  document.querySelectorAll(".sample-btn").forEach((btn) => {
    btn.addEventListener("click", () => loadSample(btn.dataset.sample));
  });

  // ---- 保护区间快捷填充 --------------------------------------------------
  document.querySelectorAll(".linkbtn[data-prot]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const [s, e] = btn.dataset.prot.split("|");
      $("protStart").value = s; $("protEnd").value = e;
    });
  });
  $("clearProt").addEventListener("click", () => {
    $("protStart").value = ""; $("protEnd").value = "";
  });

  // ---- 结果渲染 ---------------------------------------------------------
  function showResult(html) {
    resultEmpty.hidden = true;
    resultBody.hidden = false;
    resultBody.innerHTML = html;
  }
  function metricTile(k, v, sub, cls) {
    return `<div class="metric ${cls || ""}"><span class="k">${k}</span>
      <span class="v">${v}</span>${sub ? `<span class="sub2">${sub}</span>` : ""}</div>`;
  }

  let pageState = { pages: [], page: 0, size: 50 };

  function renderPagesTable(pages) {
    pageState.pages = pages || [];
    pageState.page = 0;
    renderPageTable();
  }
  function renderPageTable() {
    const wrap = $("pagesTableWrap");
    const pager = $("pagesPager");
    if (!wrap) return;
    const { pages, size } = pageState;
    const pageCount = Math.max(1, Math.ceil(pages.length / size));
    pageState.page = Math.min(pageState.page, pageCount - 1);
    const start = pageState.page * size;
    const slice = pages.slice(start, start + size);
    wrap.innerHTML = `<table class="pages">
      <thead><tr><th>#</th><th class="mono">擦除页地址</th><th>改动的 256 B 槽位</th><th>改动块数</th></tr></thead>
      <tbody>${slice.map((p) => `<tr>
        <td class="mono">${p.index}</td>
        <td class="mono">${esc(p.address_hex)}</td>
        <td class="mono">${(p.changed_slots || []).map((s) => "槽" + s + "@+" + (s * 256)).join("，")}</td>
        <td>${p.changed_slot_count}</td></tr>`).join("")}
      </tbody></table>`;
    if (pages.length > size) {
      pager.hidden = false;
      pager.innerHTML = `<button class="btn tiny" id="pgPrev" ${pageState.page === 0 ? "disabled" : ""}>上一页</button>
        <span>第 ${pageState.page + 1} / ${pageCount} 页（共 ${pages.length} 个变更页）</span>
        <button class="btn tiny" id="pgNext" ${pageState.page >= pageCount - 1 ? "disabled" : ""}>下一页</button>`;
      $("pgPrev").onclick = () => { pageState.page--; renderPageTable(); };
      $("pgNext").onclick = () => { pageState.page++; renderPageTable(); };
    } else { pager.hidden = true; }
  }

  function renderSuccess(d) {
    const m = d.metrics || {};
    const o = d.output || {};
    const prot = d.protection;
    const html = `
      <div class="result-head">
        <span class="badge ok">● 制包成功</span>
        <span class="job-id">工单 ${esc(d.job_id)}</span>
        ${prot ? `<span class="badge warn">保护区 ${esc(prot.start_hex)}–${esc(prot.end_hex)}</span>`
               : `<span class="badge" style="background:rgba(154,167,194,.12);color:var(--muted);border:1px solid var(--line)">未设保护区</span>`}
      </div>
      <div class="alert" style="background:rgba(47,191,113,.07);border-color:rgba(47,191,113,.35)">
        <h3>${esc(d.message || "制包完成")}</h3>
        <p>镜像 ${esc((d.image || {}).name)} · 补丁 ${esc((d.patch || {}).filename)}（${(d.patch || {}).block_count} 块，物理 ${(d.patch || {}).physical_blocks} 条记录，乱序已支持）</p>
      </div>
      <div class="metric-grid">
        ${metricTile("读回镜像累计实读（本单）", fmtMiB(m.readback_bytes_read, 3),
          fmtBytes(m.readback_bytes_read) + ` · ${m.readback_calls} 次 pread · 预算 17 MiB`, "good")}
        ${metricTile("新增临时盘峰值", fmtMiB(m.temp_disk_peak_bytes, 2),
          fmtBytes(m.temp_disk_peak_bytes) + "（输出 UF2 写盘高水位）", "note")}
        ${metricTile("变更完整页", String(d.changed_page_count), "每页 4 KiB · 4096 页=16 MiB 读一遍", "")}
        ${metricTile("输出 UF2", fmtMiB(o.bytes, 2), `${o.block_count} 块 × 512 B`, "good")}
        ${metricTile("服务进程 RSS", fmtMiB(m.rss_current_bytes, 1),
          "峰值 " + fmtMiB(m.rss_peak_bytes, 1) + "（限 64 MiB）", "note")}
      </div>
      <div class="download-bar">
        <a class="btn dl" href="${esc(o.download_url)}" download="${esc("rp2040-uf2-" + d.job_id + ".uf2")}">⬇ 下载制包 UF2（只含变化完整页）</a>
        <span class="sha">SHA-256：${esc(o.sha256 || "")}</span>
      </div>
      <div class="section-title">逐页改动清单（${d.changed_page_count} 页；每页仅列出实际变化的 256 B 槽位，其余字节沿用读回值）</div>
      <div class="table-wrap" id="pagesTableWrap"></div>
      <div class="pager" id="pagesPager" hidden></div>`;
    showResult(html);
    renderPagesTable(d.changed_pages || []);
  }

  function renderNoChange(d) {
    const m = d.metrics || {};
    showResult(`
      <div class="result-head"><span class="badge warn">○ 无需擦写</span></div>
      <div class="alert warn">
        <h3>${esc(d.message || "无内容变更")}</h3>
        <p>补丁块地址上的载荷与只读卷读回值完全一致，没有任何 4 KiB 页发生变化，因此不生成 UF2 下载包。</p>
      </div>
      <div class="metric-grid">
        ${metricTile("读回镜像实读（比对用）", fmtMiB(m.readback_bytes_read, 3), fmtBytes(m.readback_bytes_read), "")}
        ${metricTile("新增临时盘峰值", fmtMiB(m.temp_disk_peak_bytes, 2), "未生成产物", "")}
        ${metricTile("服务进程 RSS 峰值", fmtMiB(m.rss_peak_bytes, 1), "限 64 MiB", "note")}
      </div>`);
  }

  function errBlockLabel(e) {
    const parts = [];
    if (e.block != null) parts.push("UF2 块号 #" + e.block);
    if (e.physical_block != null) parts.push("物理第 " + e.physical_block + " 块");
    if (e.address_hex) parts.push("地址 " + e.address_hex);
    return parts.join(" · ");
  }

  function renderRejected(d) {
    const errs = d.errors || [];
    const protPages = d.protected_pages || [];
    const items = errs.map((e) => `
      <div class="err-item">
        <div class="err-top">
          <span class="err-code">${esc(e.code)}</span>
          <span class="err-code" style="background:rgba(245,166,35,.18);color:#f7c873;border-color:rgba(245,166,35,.4)">${esc(e.category || e.code)}</span>
          ${errBlockLabel(e) ? `<span class="err-block">${esc(errBlockLabel(e))}</span>` : ""}
        </div>
        <div class="err-msg">${esc(e.message)}</div>
      </div>`).join("");
    const protHtml = protPages.length ? `
      <div class="section-title">命中保护区的变更页地址（页址 = 4 KiB 对齐擦除地址）</div>
      <div class="prot-pages">${protPages.map((p) =>
        `<span class="prot-page">${esc(p.address_hex)}${p.changed_slot_count ? "（改动槽 " + p.changed_slots.map((s) => s).join(",") + "）" : ""}</span>`).join("")}</div>` : "";
    const m = d.metrics || {};
    const metricsHtml = (m && m.readback_bytes_read != null) ? `
      <div class="metric-grid">
        ${metricTile("本单读回实读", fmtMiB(m.readback_bytes_read, 3), fmtBytes(m.readback_bytes_read), "")}
        ${metricTile("临时盘峰值（含已废弃暂存）", fmtMiB(m.temp_disk_peak_bytes, 2), fmtBytes(m.temp_disk_peak_bytes), "")}
      </div>` : "";
    showResult(`
      <div class="result-head"><span class="badge bad">✕ 整单退回</span></div>
      <div class="alert bad">
        <h3>补丁未通过校验 / 保护检查，未生成可下载 UF2</h3>
        <p>请按下列块与原因修正补丁后重新提交；服务不会保留本单产物。</p>
      </div>
      <div class="err-list">${items}</div>
      ${protHtml}
      ${metricsHtml}`);
  }

  // ---- 提交 -------------------------------------------------------------
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const file = fileInput.files[0];
    if (!file) { toast("请先选择 UF2 补丁文件（或点击样例载入）", "bad"); return; }
    if (!imageSelect.value) { toast("请选择读回镜像", "bad"); return; }

    const fd = new FormData();
    fd.append("image", imageSelect.value);
    fd.append("patch", file, file.name);
    fd.append("protection_start", $("protStart").value.trim());
    fd.append("protection_end", $("protEnd").value.trim());

    submitBtn.disabled = true;
    submitBtn.innerHTML = '<span class="spinner"></span> 制包校验中…';
    formStatus.textContent = "正在解析补丁、按页比对读回值并生成 UF2…";
    formStatus.classList.add("busy");
    resultEmpty.hidden = true;
    resultBody.hidden = false;
    resultBody.innerHTML = '<div class="empty-state"><div class="empty-icon">⏳</div><p>制包进行中，大样例（4096 页）约需数秒…</p></div>';

    const t0 = performance.now();
    try {
      const r = await fetch("/api/package", { method: "POST", body: fd });
      const d = await r.json().catch(() => null);
      const ms = Math.round(performance.now() - t0);
      if (!d) throw new Error("服务返回了无法解析的响应（HTTP " + r.status + "）");
      if (d.status === "ok") { renderSuccess(d); toast("制包成功，耗时 " + ms + " ms", "ok"); }
      else if (d.status === "no_change") { renderNoChange(d); toast("无变更，无需擦写", "ok"); }
      else { renderRejected(d); toast("整单退回：" + (d.errors && d.errors[0] ? d.errors[0].category : "校验失败"), "bad"); }
    } catch (e) {
      resultBody.innerHTML = `<div class="alert bad"><h3>请求失败</h3><p>${esc(e.message)}</p></div>`;
      toast("请求失败：" + e, "bad");
    } finally {
      submitBtn.disabled = false;
      submitBtn.textContent = "生成 UF2 制包";
      formStatus.textContent = "";
      formStatus.classList.remove("busy");
    }
  });

  // ---- 服务指标轮询 -----------------------------------------------------
  async function pollMetrics() {
    try {
      const r = await fetch("/api/metrics");
      const d = await r.json();
      const m = d.metrics || {};
      $("mRss").textContent = (m.rss_current_mib != null ? m.rss_current_mib : "?") + " / 峰 " +
        (m.rss_peak_mib != null ? m.rss_peak_mib : "?") + " MiB";
      $("mRead").textContent = (m.readback_total_mib != null ? m.readback_total_mib : "?") + " MiB";
    } catch (_) { /* 静默 */ }
  }
  pollMetrics();
  setInterval(pollMetrics, 5000);
})();
