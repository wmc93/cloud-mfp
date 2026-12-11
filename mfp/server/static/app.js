"use strict";
// Mobile control panel for the cloud MFP. Talks only to /api/* with the user's bearer token.

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => [...document.querySelectorAll(sel)];
const TOKEN_KEY = "mfp_token";
let token = localStorage.getItem(TOKEN_KEY);
let me = null;
let device = null;
let currentTab = "home";
let historyView = "jobs";
let heldJobs = [];
let scanBatch = null;
let lastScan = null;
let idSession = null;
const sig = {};
const objectUrls = [];

// ------------------------------------------------------------ text tables
const JOB_TEXT = { held: "等待放行", queued: "排隊中", sent: "傳送中", spooled: "已送達印表機", printing: "列印中",
  printed: "已完成", failed: "失敗", canceled: "已取消" };
const JOB_CLASS = { printed: "ok", failed: "bad", canceled: "plain", held: "warn" };
const INK_ZH = { black: "黑", cyan: "青", magenta: "洋紅", yellow: "黃", "photo black": "相片黑", "matte black": "消光黑" };
// [reason prefix, severity, title, what to do]
const REASONS = [
  ["media-jam", "bad", "卡紙", "打開前蓋，順著出紙方向輕輕拉出卡住的紙。"],
  ["media-needed", "bad", "缺紙", "在後方進紙槽補紙，補好後會自動繼續。"],
  ["media-empty", "bad", "缺紙", "在後方進紙槽補紙，補好後會自動繼續。"],
  ["marker-supply-empty", "bad", "墨水用盡", "補充墨水後才能繼續列印。"],
  ["door-open", "bad", "蓋子沒關好", "把前蓋或掃描器蓋闔上。"],
  ["cover-open", "bad", "蓋子沒關好", "把前蓋或掃描器蓋闔上。"],
  ["offline", "bad", "印表機離線", "確認印表機電源已打開。"],
  ["paused", "warn", "印表機暫停", "在電腦的印表機佇列按「繼續」。"],
  ["agent-error", "bad", "讀不到印表機", "確認接印表機的電腦開著，USB 或網路連線正常。"],
  ["marker-supply-low", "warn", "墨水偏低", "仍然可以列印，記得準備補充墨水。"],
];
const EVENT_TEXT = { "job.updated": "列印", "scan.completed": "掃描", "scan.named": "AI 命名", "scan.failed": "掃描失敗",
  "device.status": "狀態", "ink.low": "墨水偏低", "device.online": "上線", "device.offline": "離線",
  maintenance: "保養", "email.rejected": "Email 拒收", "email.sent": "已寄信", "email.failed": "寄信失敗",
  "email.command": "Email 指令", "push.sent": "已推播", "push.failed": "推播失敗", "push.command": "手機指令",
  identify: "辨識", "identify.unsupported": "辨識" };
const EVENT_CLASS = { "scan.failed": "bad", "email.failed": "bad", "push.failed": "bad", "device.offline": "bad",
  "ink.low": "warn", "email.rejected": "warn", "device.online": "ok", "scan.completed": "ok" };
const SCAN_PRESETS = {
  doc: { dpi: 200, mode: "color", format: "pdf", autocrop: false },
  photo: { dpi: 600, mode: "color", format: "jpg", autocrop: false },
  receipt: { dpi: 300, mode: "color", format: "pdf", autocrop: true },
};

// ------------------------------------------------------------ helpers
function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
function when(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  const today = new Date();
  const time = d.toLocaleTimeString("zh-TW", { hour: "2-digit", minute: "2-digit", hour12: false });
  if (d.toDateString() === today.toDateString()) return `今天 ${time}`;
  const y = new Date(today);
  y.setDate(today.getDate() - 1);
  if (d.toDateString() === y.toDateString()) return `昨天 ${time}`;
  return `${d.getMonth() + 1}/${d.getDate()} ${time}`;
}
const icon = (name) => `<svg><use href="#i-${name}"/></svg>`;

function toast(text, kind = "ok", action) {
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.innerHTML = `${icon(kind === "bad" ? "alert" : "check")}<span>${esc(text)}</span>`;
  const dismiss = () => { el.classList.add("out"); setTimeout(() => el.remove(), 260); };
  if (action) {
    const b = document.createElement("button");
    b.className = "btn small";
    b.textContent = action.label;
    b.addEventListener("click", () => { action.run(); dismiss(); });
    el.appendChild(b);
  }
  $("#toasts").appendChild(el);
  setTimeout(dismiss, kind === "bad" ? 6000 : 4000);
}

async function api(path, opts = {}) {
  const headers = Object.assign({ Authorization: `Bearer ${token}` }, opts.headers || {});
  if (opts.json !== undefined) {
    headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(opts.json);
  }
  const res = await fetch(path, Object.assign({}, opts, { headers }));
  if (res.status === 401) { logout("登入已失效，請重新登入"); throw new Error("請重新登入"); }
  if (!res.ok) {
    let detail = res.statusText;
    try { detail = (await res.json()).detail || detail; } catch (_) { /* not JSON */ }
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  if (res.status === 204) return null;
  const type = res.headers.get("content-type") || "";
  return type.includes("json") ? res.json() : res.blob();
}

async function blobUrl(path) {
  const url = URL.createObjectURL(await api(path));
  objectUrls.push(url);
  if (objectUrls.length > 80) URL.revokeObjectURL(objectUrls.shift());
  return url;
}

async function download(path, fallbackName) {
  // Desktop app: WebView2 inside pywebview cannot save blob downloads, so the app saves into 「下載」 itself.
  const dapi = window.pywebview && window.pywebview.api;
  if (dapi && dapi.save_download) {
    try {
      const r = await dapi.save_download(path, fallbackName);
      toast(`已存檔：${r.name}（${r.folder}）`, "ok", { label: "開啟", run: () => dapi.open_saved(r.path) });
    } catch (err) { toast("下載失敗：" + (err.message || err), "bad"); }
    return;
  }
  const res = await fetch(path, { headers: { Authorization: `Bearer ${token}` } });
  if (!res.ok) { toast("下載失敗", "bad"); return; }
  const cd = res.headers.get("content-disposition") || "";
  const m = cd.match(/filename\*=UTF-8''([^;]+)/);
  const a = document.createElement("a");
  a.href = URL.createObjectURL(await res.blob());
  a.download = m ? decodeURIComponent(m[1]) : fallbackName;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 5000);
}

async function showPreview(path) {
  try { $("#preview-img").src = await blobUrl(path); $("#preview").showModal(); }
  catch (err) { toast("無法預覽：" + err.message, "bad"); }
}

// Segmented controls: <div data-seg="name"><button data-val="…">
function segValue(name) {
  const on = document.querySelector(`[data-seg="${name}"] .on`);
  return on ? on.dataset.val : null;
}
function setSeg(name, val) {
  $$(`[data-seg="${name}"] [data-val]`).forEach((b) => b.classList.toggle("on", b.dataset.val === val));
  document.dispatchEvent(new CustomEvent("seg", { detail: { name, val } }));
}
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-seg] [data-val]");
  if (b) setSeg(b.closest("[data-seg]").dataset.seg, b.dataset.val);
});

// Steppers: − / ＋ around a number input
document.addEventListener("click", (e) => {
  const b = e.target.closest(".stepper [data-step]");
  if (!b) return;
  const input = b.parentElement.querySelector("input");
  input.value = Math.min(+input.max || 99, Math.max(+input.min || 1, (+input.value || 1) + +b.dataset.step));
  input.dispatchEvent(new Event("input", { bubbles: true }));
});

// ------------------------------------------------------------ login
function logout(message) {
  localStorage.removeItem(TOKEN_KEY);
  token = null;
  $("#app").classList.add("hidden");
  $("#login").classList.remove("hidden");
  $("#login-error").textContent = typeof message === "string" ? message : "";
}

function tokenProblem(t) {
  if (!t) return "請貼上 token";
  if (/^mfp-(notify|cmd)-/.test(t)) return "這是 ntfy 推播主題，不是登入 token。請改用 mfpu_ 開頭的那一串。";
  if (t.startsWith("mfpd_")) return "這是印表機代理程式用的 token，請改用 mfpu_ 開頭的那一串。";
  if (/\s/.test(t)) return "token 中間不能有空白，請重新複製一次。";
  return null;
}

$("#login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const t = $("#token-input").value.trim();
  const err = $("#login-error");
  // 6-character code from 設定 → 區域網路分享 (same as opening /j/<code>)
  if (/^[A-HJ-NP-Z2-9]{6}$/i.test(t)) { location.href = "/j/" + t.toUpperCase(); return; }
  const problem = tokenProblem(t);
  if (problem) { err.textContent = problem; return; }
  err.textContent = "";
  let res;
  try { res = await fetch("/api/me", { headers: { Authorization: `Bearer ${t}` } }); }
  catch (_) { err.textContent = "連不到伺服器，請確認伺服器電腦有開著。"; return; }
  if (res.status === 401) {
    err.textContent = t.startsWith("mfpu_") ? "token 不正確，可能少複製了幾個字，請整串重新複製。"
      : "token 不正確。請使用 first-run-tokens.txt 裡 mfpu_ 開頭的那一串。";
    return;
  }
  if (!res.ok) { err.textContent = `登入失敗（${res.status}）`; return; }
  token = t;
  me = await res.json();
  localStorage.setItem(TOKEN_KEY, token);
  $("#token-input").value = "";
  start();
});
$("#token-show").addEventListener("click", () => {
  const i = $("#token-input");
  i.type = i.type === "password" ? "text" : "password";
});
$("#logout").addEventListener("click", () => { if (confirm("登出這台裝置？")) logout(); });

// ------------------------------------------------------------ tabs
function go(tab, mode) {
  currentTab = tab;
  $$(".tabs button").forEach((x) => x.classList.toggle("active", x.dataset.tab === tab));
  $$(".tab").forEach((t) => t.classList.toggle("hidden", t.id !== `tab-${tab}`));
  if (mode) setSeg(tab === "scan" ? "scan-pane" : "history", mode);
  window.scrollTo(0, 0);
  refresh();
}
$$(".tabs button").forEach((b) => b.addEventListener("click", () => go(b.dataset.tab)));
$$("[data-go]").forEach((b) => b.addEventListener("click", () => go(b.dataset.go, b.dataset.mode)));

document.addEventListener("seg", ({ detail: { name, val } }) => {
  if (name === "scan-pane") ["scan", "copy", "id"].forEach((p) => $(`#pane-${p}`).classList.toggle("hidden", p !== val));
  if (name === "history") {
    historyView = val;
    $("#jobs").classList.toggle("hidden", val !== "jobs");
    $("#scans").classList.toggle("hidden", val !== "scans");
    if (token && currentTab === "history") (val === "jobs" ? loadJobs : loadScans)().catch(() => {});
  }
  if (name === "print-src") {
    $("#src-file").classList.toggle("hidden", val !== "file");
    $("#src-text").classList.toggle("hidden", val !== "text");
  }
  if (name === "scan-preset") $("#scan-custom").classList.toggle("hidden", val !== "custom");
  if (name === "print-src" || name.startsWith("opt-")) updatePrintCta();
});

// ------------------------------------------------------------ home
function diagnose() {
  if (!device) return { cls: "warn", icon: "off", title: "還沒有連接印表機", sub: "請先在接印表機的電腦啟動代理程式。" };
  if (!device.online) return { cls: "bad", icon: "off", title: "印表機那台電腦沒連線",
    sub: "接印表機的電腦可能關機或睡眠中。" + (device.last_seen ? `最後連線：${when(device.last_seen)}` : "") };
  const st = device.status || { state: "unknown", reasons: [] };
  const hits = [];
  for (const r of st.reasons || []) {
    const hit = REASONS.find(([k]) => r.startsWith(k));
    if (hit && !hits.some((h) => h[2] === hit[2])) hits.push(hit);
  }
  const bads = hits.filter((h) => h[1] === "bad");
  if (bads.length) return { cls: "bad", icon: "alert", title: bads.map((h) => h[2]).join("、"), sub: bads[0][3] };
  if (st.state === "processing") return { cls: "busy", icon: "busy", title: "正在列印…", sub: hits.length ? hits[0][3] : "印好會通知你。" };
  if (hits.length) return { cls: "warn", icon: "alert", title: hits[0][2], sub: hits[0][3] };
  if (st.state === "stopped") return { cls: "bad", icon: "alert", title: "印表機停止了", sub: "看一下印表機面板的指示燈。" };
  if (st.state === "unknown") return { cls: "warn", icon: "alert", title: "狀態未知", sub: "正在等待印表機回報。" };
  return { cls: "ok", icon: "check", title: "可以列印", sub: "印表機待機中，隨時可以使用。" };
}

function renderStatus() {
  $("#device-name").textContent = device ? device.name : "雲端事務機";
  $("#online-dot").classList.toggle("on", !!(device && device.online));
  const d = diagnose();
  $("#hero").className = `glass hero ${d.cls}`;
  $("#hero-use").setAttribute("href", `#i-${d.icon}`);
  $("#hero-title").textContent = d.title;
  $("#hero-sub").textContent = d.sub;

  const st = (device && device.status) || { ink: [] };
  $("#ink").innerHTML = (st.ink || []).map((i) => {
    const level = Math.max(0, Math.min(100, i.level ?? 0));
    const low = i.low ?? 15;
    const raw = (i.name || "").replace(/ ink$/i, "");
    return `<div class="ink-col ${level <= low ? "low" : ""}"><div class="ink-tank">
      <div class="ink-fill" style="height:${level}%;background:${esc(i.color || "#888")}"></div>
      <div class="ink-low" style="bottom:${low}%"></div></div>
      <div class="muted">${esc(INK_ZH[raw.toLowerCase()] || raw)}</div><strong>${i.level ?? "?"}%</strong></div>`;
  }).join("") || `<p class="muted small">還沒有墨量資料</p>`;
  $("#status-meta").textContent = device && device.last_seen ? `更新於 ${when(device.last_seen)}` : "";
}

function renderHeld() {
  const n = heldJobs.length;
  $("#held-banner").classList.toggle("hidden", n === 0);
  $("#held-count").textContent = `${n} 件工作等待放行`;
  const badge = $("#history-badge");
  badge.textContent = n;
  badge.classList.toggle("hidden", n === 0);
}

$("#release-all").addEventListener("click", async (e) => {
  const b = e.currentTarget;
  b.disabled = true;
  try {
    for (const j of heldJobs) await api(`/api/jobs/${j.id}/release`, { method: "POST" });
    toast(`已放行 ${heldJobs.length} 件，開始列印`);
    heldJobs = [];
    sig.jobs = null;
    renderHeld();
  } catch (err) { toast("放行失敗：" + err.message, "bad"); }
  b.disabled = false;
});

async function loadEvents() {
  const events = await api("/api/events?limit=10");
  const s = JSON.stringify(events.map((e) => e.seq));
  if (sig.events === s) return;
  sig.events = s;
  $("#events").innerHTML = events.map((e) => `<li><time>${when(e.at)}</time>
    <span class="chip ${EVENT_CLASS[e.kind] || "plain"}">${esc(EVENT_TEXT[e.kind] || e.kind)}</span>
    <span class="grow">${esc(e.detail)}</span></li>`).join("") || "<li class='muted'>還沒有動態</li>";
}

$$("[data-maint]").forEach((b) => b.addEventListener("click", async () => {
  try {
    await api(`/api/devices/${device.id}/maintenance?kind=${b.dataset.maint}`, { method: "POST" });
    toast(b.dataset.maint === "keep" ? "已送出保養色塊" : "已送出噴嘴檢查頁");
  } catch (err) { toast(err.message, "bad"); }
}));
$("#identify").addEventListener("click", async () => {
  try { await api(`/api/devices/${device.id}/identify`, { method: "POST" }); toast("已請印表機閃爍"); setTimeout(loadEvents, 1500); }
  catch (err) { toast(err.message, "bad"); }
});

// ------------------------------------------------------------ print
let pickedFile = null;

function setFile(f) {
  pickedFile = f || null;
  $("#drop").classList.toggle("hidden", !!pickedFile);
  $("#file-chip").classList.toggle("hidden", !pickedFile);
  if (pickedFile) {
    $("#file-name").textContent = pickedFile.name;
    const kb = pickedFile.size / 1024;
    $("#file-size").textContent = kb > 1024 ? `${(kb / 1024).toFixed(1)} MB` : `${Math.max(1, Math.round(kb))} KB`;
  } else {
    $("#print-file").value = "";
  }
  updatePrintCta();
}
$("#print-file").addEventListener("change", (e) => setFile(e.target.files[0]));
$("#file-clear").addEventListener("click", () => setFile(null));
$("#print-text").addEventListener("input", updatePrintCta);
$("#opt-copies").addEventListener("input", updatePrintCta);
$("#opt-flip").addEventListener("change", updatePrintCta);

const drop = $("#drop");
["dragenter", "dragover"].forEach((t) => drop.addEventListener(t, (e) => { e.preventDefault(); drop.classList.add("over"); }));
["dragleave", "drop"].forEach((t) => drop.addEventListener(t, () => drop.classList.remove("over")));
drop.addEventListener("drop", (e) => { e.preventDefault(); if (e.dataTransfer.files[0]) setFile(e.dataTransfer.files[0]); });
// Paste a file or screenshot while on the print tab
document.addEventListener("paste", (e) => {
  if (currentTab !== "print" || segValue("print-src") !== "file") return;
  const f = [...((e.clipboardData && e.clipboardData.files) || [])][0];
  if (f) { e.preventDefault(); setFile(f); }
});

function printOptions() {
  const duplex = segValue("opt-duplex") === "one-sided" ? "one-sided" : $("#opt-flip").value;
  const opt = { copies: +$("#opt-copies").value || 1, paper: $("#opt-paper").value, color: segValue("opt-color") === "1",
    duplex, quality: $("#opt-quality").value, fit: $("#opt-fit").value };
  if ($("#opt-from").value) opt.page_from = +$("#opt-from").value;
  if ($("#opt-to").value) opt.page_to = +$("#opt-to").value;
  return opt;
}

function updatePrintCta() {
  const isFile = segValue("print-src") === "file";
  const ready = isFile ? !!pickedFile : !!$("#print-text").value.trim();
  $("#print-submit").disabled = !ready;
  const o = printOptions();
  $("#print-cta").textContent = ready
    ? `列印 ${o.copies} 份・${o.color ? "彩色" : "黑白"}・${o.duplex === "one-sided" ? "單面" : "雙面"}`
    : (isFile ? "選擇檔案後即可列印" : "輸入文字後即可列印");
}

$("#print-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const isFile = segValue("print-src") === "file";
  const text = $("#print-text").value.trim();
  const at = $("#opt-when").value ? new Date($("#opt-when").value).toISOString() : null;
  const hold = $("#opt-hold").checked;
  $("#print-submit").disabled = true;
  $("#print-cta").textContent = "上傳中…";
  try {
    let job;
    if (isFile) {
      const fd = new FormData();
      fd.append("file", pickedFile);
      fd.append("options", JSON.stringify(printOptions()));
      fd.append("hold", hold);
      fd.append("repeat", $("#opt-repeat").value);
      if (at) fd.append("not_before", at);
      job = await api("/api/jobs", { method: "POST", body: fd });
    } else {
      job = await api("/api/jobs/text", { method: "POST", json: { text, options: printOptions(), hold,
        not_before: at, repeat: $("#opt-repeat").value } });
    }
    const what = job.state === "held" ? "已保留，等你放行" : at ? "已排程" : "已送出列印";
    toast(`「${job.title}」${what}（${job.pages ?? "?"} 頁）`, "ok", { label: "查看", run: () => go("history", "jobs") });
    setFile(null);
    $("#print-text").value = "";
    $("#opt-copies").value = 1;
    $("#opt-hold").checked = false;
    $("#opt-when").value = "";
    $("#opt-repeat").value = "none";
  } catch (err) {
    toast("列印失敗：" + err.message, "bad");
  }
  updatePrintCta();
});

// ------------------------------------------------------------ history
async function loadJobs() {
  const jobs = await api("/api/jobs?limit=40");
  heldJobs = jobs.filter((j) => j.state === "held");
  renderHeld();
  if (currentTab !== "history" || historyView !== "jobs") return;
  const s = JSON.stringify(jobs.map((j) => [j.id, j.state, j.detail]));
  if (sig.jobs === s) return;
  sig.jobs = s;
  jobs.sort((a, b) => (b.state === "held") - (a.state === "held"));   // held first: easy to find
  $("#jobs").innerHTML = jobs.map((j) => `<li class="glass item ${j.state === "held" ? "attn" : ""}">
    <span class="item-icon">${icon(j.source === "copy" ? "copy" : "print")}</span>
    <div class="grow">
      <div class="item-top"><span class="item-title">${esc(j.title)}</span>
        <span class="chip ${JOB_CLASS[j.state] || ""}">${JOB_TEXT[j.state] || j.state}</span></div>
      <div class="muted small">${when(j.created_at)} · ${j.pages ?? "?"} 頁 × ${j.options.copies} 份 ·
        ${j.options.color ? "彩色" : "黑白"} · ${j.options.duplex === "one-sided" ? "單面" : "雙面"}
        ${j.not_before ? " · 排程 " + when(j.not_before) : ""}${j.repeat !== "none" ? " · " + (j.repeat === "daily" ? "每天" : "每週") : ""}
        ${j.detail ? " · " + esc(j.detail) : ""}</div>
      <div class="btn-row">
        ${j.state === "held" ? `<button data-release="${j.id}" class="btn primary small">${icon("unlock")}放行列印</button>` : ""}
        <button data-jpreview="${j.id}" class="btn small">預覽</button>
        ${["held", "queued"].includes(j.state) ? `<button data-cancel="${j.id}" class="btn small danger">取消</button>` : ""}
        ${["printed", "failed", "canceled"].includes(j.state) ? `<button data-reprint="${j.id}" class="btn small">再印一次</button>` : ""}
      </div>
    </div></li>`).join("") || `<li class="glass empty">${icon("print")}還沒有列印工作</li>`;
}

$("#jobs").addEventListener("click", async (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  try {
    if (b.dataset.release) { await api(`/api/jobs/${b.dataset.release}/release`, { method: "POST" }); toast("已放行，開始列印"); }
    else if (b.dataset.cancel) {
      if (!confirm("取消這個列印工作？")) return;
      await api(`/api/jobs/${b.dataset.cancel}/cancel`, { method: "POST" });
      toast("已取消");
    }
    else if (b.dataset.jpreview) return showPreview(`/api/jobs/${b.dataset.jpreview}/preview`);
    else if (b.dataset.reprint) { await api(`/api/jobs/${b.dataset.reprint}/reprint`, { method: "POST" }); toast("已再送出一次"); }
    sig.jobs = null;
    loadJobs();
  } catch (err) { toast(err.message, "bad"); }
});

async function loadScans() {
  const scans = await api("/api/scans?limit=30");
  const s = JSON.stringify(scans.map((x) => [x.id, x.state, x.title]));
  if (sig.scans === s) return;
  sig.scans = s;
  const batchCount = {};
  scans.forEach((x) => { batchCount[x.batch_id] = (batchCount[x.batch_id] || 0) + 1; });
  $("#scans").innerHTML = scans.map((x) => {
    const ai = x.meta && x.meta.ai;
    const ok = x.state === "completed";
    const chip = ai ? `<span class="chip">${esc(ai.category)}</span>`
      : !ok ? `<span class="chip ${x.state === "failed" ? "bad" : ""}">${esc(x.state === "failed" ? "失敗" : "掃描中")}</span>` : "";
    return `<li class="glass item">
      ${ok ? `<img class="thumb" data-thumb="${x.id}" alt="">` : `<span class="item-icon">${icon("scan")}</span>`}
      <div class="grow">
        <div class="item-top"><span class="item-title">${esc(x.title || "掃描中")}</span>${chip}</div>
        <div class="muted small">${when(x.created_at)} · ${x.dpi || x.options.dpi} dpi${ai && ai.summary ? " · " + esc(ai.summary) : ""}
          ${!ok && x.detail ? " · " + esc(x.detail) : ""}</div>
        ${ok ? `<div class="btn-row">
          <button data-dl="${x.id}" data-fmt="${x.options.format}" class="btn small primary">${icon("down")}${x.options.format.toUpperCase()}</button>
          ${batchCount[x.batch_id] > 1 ? `<button data-batch="${x.batch_id}" class="btn small">整份 PDF（${batchCount[x.batch_id]} 頁）</button>` : ""}
          <button data-del="${x.id}" class="btn small danger">刪除</button></div>` : ""}
      </div></li>`;
  }).join("") || `<li class="glass empty">${icon("scan")}還沒有掃描檔案</li>`;
  $$("[data-thumb]").forEach(async (img) => {
    img.addEventListener("click", () => showPreview(`/api/scans/${img.dataset.thumb}/preview`));
    try { img.src = await blobUrl(`/api/scans/${img.dataset.thumb}/preview`); } catch (_) { /* ignore */ }
  });
}

$("#scans").addEventListener("click", async (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  try {
    if (b.dataset.dl) await download(`/api/scans/${b.dataset.dl}/file?format=${b.dataset.fmt}`, `scan.${b.dataset.fmt}`);
    else if (b.dataset.batch) await download(`/api/batches/${b.dataset.batch}/pdf`, "scan.pdf");
    else if (b.dataset.del && confirm("刪除這份掃描？刪除後無法復原。")) {
      await api(`/api/scans/${b.dataset.del}`, { method: "DELETE" });
      toast("已刪除");
      sig.scans = null;
      loadScans();
    }
  } catch (err) { toast(err.message, "bad"); }
});

// ------------------------------------------------------------ scan
function scanOptions() {
  const p = segValue("scan-preset");
  if (SCAN_PRESETS[p]) return Object.assign({}, SCAN_PRESETS[p]);
  return { dpi: +$("#scan-dpi").value, mode: $("#scan-mode").value, format: $("#scan-format").value,
    autocrop: $("#scan-crop").checked };
}

function progress(box, msgEl, text, state) {
  box.classList.remove("hidden", "done", "fail");
  if (state) box.classList.add(state);
  msgEl.textContent = text;
}

async function waitScan(id, onStep) {
  for (let i = 0; i < 160; i++) {
    const s = await api(`/api/scans/${id}`);
    onStep(s);
    if (s.state === "completed" || s.state === "failed") return s;
    await new Promise((r) => setTimeout(r, 1500));
  }
  throw new Error("等太久了，請到「紀錄」查看結果");
}

// ---- the document being scanned: its pages can be checked, rotated, reordered and removed before finishing
let scanPages = [];   // [{ id, title, format, dpi, v }] in the order they will appear in the file
let scanFinished = false;   // the current document was downloaded at least once

async function startScan(batchId) {
  if (!batchId && scanPages.length && !scanFinished && !confirm("目前這份文件還沒完成。要開始新的一份嗎？（已掃的頁面仍會留在「紀錄 → 掃描檔案」）")) return;
  const box = $("#scan-progress");
  const msg = $("#scan-msg");
  $("#scan-start").disabled = true;
  $("#scan-next").disabled = true;
  $("#scan-dl").disabled = true;
  if (!batchId) { scanPages = []; scanBatch = null; renderPages(); }
  scanFinished = false;
  progress(box, msg, batchId ? `準備掃第 ${scanPages.length + 1} 頁…` : "已送出，印表機準備掃描…");
  try {
    const scan = await api("/api/scans", { method: "POST", json: { options: scanOptions(), batch_id: batchId || null } });
    scanBatch = scan.batch_id;
    const done = await waitScan(scan.id, (s) => progress(box, msg, s.detail || "掃描中…"));
    if (done.state === "completed") {
      lastScan = done;
      scanPages.push({ id: done.id, title: done.title, format: done.options.format, dpi: done.dpi, v: 0,
        edited: !!done.edited });
      progress(box, msg, `第 ${scanPages.length} 頁掃描完成`, "done");
      renderPages();
      setTimeout(() => box.classList.add("hidden"), 1500);
      refreshTitle(done.id);
    } else {
      progress(box, msg, done.detail || "掃描失敗", "fail");
    }
  } catch (err) { progress(box, msg, "失敗：" + err.message, "fail"); }
  $("#scan-start").disabled = false;
  $("#scan-next").disabled = false;
  $("#scan-dl").disabled = !scanPages.length;
}

function refreshTitle(id) {   // AI naming finishes a moment later: pick up the better title
  setTimeout(async () => {
    try {
      const fresh = await api(`/api/scans/${id}`);
      const p = scanPages.find((x) => x.id === id);
      if (p && fresh.title) { p.title = fresh.title; updateReviewHead(); }
    } catch (_) { /* ignore */ }
  }, 4000);
}

function updateReviewHead() {
  const n = scanPages.length;
  $("#scan-result-title").textContent = scanPages[0]?.title || "這份文件";
  const fmt = n > 1 ? "PDF" : (scanPages[0]?.format || "pdf").toUpperCase();
  $("#scan-result-sub").textContent = n ? `共 ${n} 頁・${scanPages[0].dpi || ""} dpi・完成後存成 ${fmt}` : "";
  $("#scan-dl").innerHTML = `${icon("down")}完成並下載 ${fmt}${n > 1 ? `（${n} 頁）` : ""}`;
}

async function renderPages() {
  const card = $("#scan-result");
  card.classList.toggle("hidden", !scanPages.length);
  updateReviewHead();
  const list = $("#scan-pages");
  const last = scanPages.length - 1;
  list.innerHTML = scanPages.map((p, i) => `
    <li class="page" draggable="true" data-i="${i}">
      <img class="page-thumb" alt="第 ${i + 1} 頁" data-act="zoom">
      <span class="page-n">${i + 1}</span>
      <div class="page-tools">
        <button type="button" data-act="left" title="往前移" aria-label="第 ${i + 1} 頁往前移" ${i === 0 ? "disabled" : ""}>${icon("left")}</button>
        <button type="button" data-act="rotl" title="向左轉" aria-label="第 ${i + 1} 頁向左轉">${icon("rotl")}</button>
        <button type="button" data-act="rotr" title="向右轉" aria-label="第 ${i + 1} 頁向右轉">${icon("rotr")}</button>
        <button type="button" data-act="crop" title="剪裁" aria-label="剪裁第 ${i + 1} 頁">${icon("crop")}</button>
        <button type="button" data-act="del" class="del" title="刪除這頁" aria-label="刪除第 ${i + 1} 頁">${icon("trash")}</button>
        <button type="button" data-act="right" title="往後移" aria-label="第 ${i + 1} 頁往後移" ${i === last ? "disabled" : ""}>${icon("right")}</button>
      </div>
    </li>`).join("");
  await Promise.all(scanPages.map(async (p, i) => {
    try { list.children[i].querySelector("img").src = await blobUrl(`/api/scans/${p.id}/preview?v=${p.v}`); }
    catch (_) { /* ignore */ }
  }));
}

function movePage(from, to) {
  if (to < 0 || to >= scanPages.length || from === to) return;
  const [p] = scanPages.splice(from, 1);
  scanPages.splice(to, 0, p);
  renderPages();
}

$("#scan-pages").addEventListener("click", async (e) => {
  const btn = e.target.closest("[data-act]");
  const li = e.target.closest(".page");
  if (!btn || !li) return;
  const i = +li.dataset.i;
  const p = scanPages[i];
  const act = btn.dataset.act;
  if (act === "zoom") return showPreview(`/api/scans/${p.id}/preview?v=${p.v}`);
  if (act === "crop") return openCrop(i);
  if (act === "left") return movePage(i, i - 1);
  if (act === "right") return movePage(i, i + 1);
  if (act === "rotl" || act === "rotr") {
    li.classList.add("busy");
    try {
      await api(`/api/scans/${p.id}/rotate`, { method: "POST", json: { degrees: act === "rotr" ? 90 : 270 } });
      p.v += 1;
      p.edited = true;
      li.querySelector("img").src = await blobUrl(`/api/scans/${p.id}/preview?v=${p.v}`);
    } catch (err) { toast("旋轉失敗：" + err.message, "bad"); }
    li.classList.remove("busy");
    return;
  }
  if (act === "del") {
    if (!confirm(`刪除第 ${i + 1} 頁？`)) return;
    try {
      await api(`/api/scans/${p.id}`, { method: "DELETE" });
      scanPages.splice(i, 1);
      if (!scanPages.length) scanBatch = null;
      renderPages();
      $("#scan-dl").disabled = !scanPages.length;
    } catch (err) { toast("刪除失敗：" + err.message, "bad"); }
  }
});

// drag to reorder (mouse); touch screens use the arrow buttons
let dragFrom = null;
$("#scan-pages").addEventListener("dragstart", (e) => {
  const li = e.target.closest(".page");
  if (!li) return;
  dragFrom = +li.dataset.i;
  li.classList.add("dragging");
  e.dataTransfer.effectAllowed = "move";
  e.dataTransfer.setData("text/plain", String(dragFrom));
});
$("#scan-pages").addEventListener("dragover", (e) => {
  if (dragFrom === null) return;
  e.preventDefault();
  $$("#scan-pages .page").forEach((x) => x.classList.toggle("drop-before", x === e.target.closest(".page")));
});
$("#scan-pages").addEventListener("drop", (e) => {
  if (dragFrom === null) return;
  e.preventDefault();
  const li = e.target.closest(".page");
  const to = li ? +li.dataset.i : scanPages.length - 1;
  const from = dragFrom;
  dragFrom = null;
  movePage(from, to);
});
$("#scan-pages").addEventListener("dragend", () => {
  dragFrom = null;
  $$("#scan-pages .page").forEach((x) => x.classList.remove("dragging", "drop-before"));
});

// ---- crop dialog: the box is kept as fractions of the page (0–1), so it works on a preview of any size
const crop = { i: -1, box: { l: 0, t: 0, r: 1, b: 1 }, drag: null };
const CROP_MIN = 0.05;

function drawCropBox() {
  const { l, t, r, b } = crop.box;
  Object.assign($("#crop-box").style, { left: `${l * 100}%`, top: `${t * 100}%`,
    width: `${(r - l) * 100}%`, height: `${(b - t) * 100}%` });
}

async function autoCropBox(p) {
  try {
    const s = await api(`/api/scans/${p.id}/content-box`);
    crop.box = { l: s.left, t: s.top, r: s.right, b: s.bottom };
    return s.found;
  } catch (_) { crop.box = { l: 0, t: 0, r: 1, b: 1 }; return false; }
}

async function openCrop(i) {
  const p = scanPages[i];
  crop.i = i;
  $("#crop-n").textContent = i + 1;
  $("#crop-restore").classList.toggle("hidden", !p.edited);
  const img = $("#crop-img");
  img.src = await blobUrl(`/api/scans/${p.id}/preview?v=${p.v}`);
  await autoCropBox(p);
  drawCropBox();
  $("#crop-dlg").showModal();
}

function cropPointer(e) {
  const rect = $("#crop-img").getBoundingClientRect();
  return { x: (e.clientX - rect.left) / rect.width, y: (e.clientY - rect.top) / rect.height };
}

$("#crop-stage").addEventListener("pointerdown", (e) => {
  const h = e.target.closest("[data-h]");
  if (!h) return;
  e.preventDefault();
  $("#crop-stage").setPointerCapture(e.pointerId);
  crop.drag = { h: h.dataset.h, start: cropPointer(e), box: { ...crop.box } };
});
$("#crop-stage").addEventListener("pointermove", (e) => {
  if (!crop.drag) return;
  const p = cropPointer(e);
  const dx = p.x - crop.drag.start.x;
  const dy = p.y - crop.drag.start.y;
  const o = crop.drag.box;
  const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
  const box = { ...o };
  if (crop.drag.h === "move") {
    const w = o.r - o.l;
    const hgt = o.b - o.t;
    box.l = clamp(o.l + dx, 0, 1 - w); box.r = box.l + w;
    box.t = clamp(o.t + dy, 0, 1 - hgt); box.b = box.t + hgt;
  } else {
    if (crop.drag.h.includes("w")) box.l = clamp(o.l + dx, 0, o.r - CROP_MIN);
    if (crop.drag.h.includes("e")) box.r = clamp(o.r + dx, o.l + CROP_MIN, 1);
    if (crop.drag.h.includes("n")) box.t = clamp(o.t + dy, 0, o.b - CROP_MIN);
    if (crop.drag.h.includes("s")) box.b = clamp(o.b + dy, o.t + CROP_MIN, 1);
  }
  crop.box = box;
  drawCropBox();
});
["pointerup", "pointercancel"].forEach((ev) => $("#crop-stage").addEventListener(ev, () => { crop.drag = null; }));

$("#crop-auto").addEventListener("click", async () => {
  const found = await autoCropBox(scanPages[crop.i]);
  drawCropBox();
  if (!found) toast("這一頁看起來是空白的，找不到內容邊緣", "bad");
});
$("#crop-full").addEventListener("click", () => { crop.box = { l: 0, t: 0, r: 1, b: 1 }; drawCropBox(); });
$("#crop-cancel").addEventListener("click", () => $("#crop-dlg").close());

async function refreshPage(i) {
  const li = $("#scan-pages").children[i];
  if (li) li.querySelector("img").src = await blobUrl(`/api/scans/${scanPages[i].id}/preview?v=${scanPages[i].v}`);
}

$("#crop-apply").addEventListener("click", async () => {
  const p = scanPages[crop.i];
  const { l, t, r, b } = crop.box;
  if (l < 0.002 && t < 0.002 && r > 0.998 && b > 0.998) { $("#crop-dlg").close(); return; }   // whole page: nothing to do
  const btn = $("#crop-apply");
  btn.disabled = true;
  try {
    await api(`/api/scans/${p.id}/crop`, { method: "POST", json: { left: l, top: t, right: r, bottom: b } });
    p.v += 1;
    p.edited = true;
    $("#crop-dlg").close();
    await refreshPage(crop.i);
    toast(`第 ${crop.i + 1} 頁已剪裁`);
  } catch (err) { toast("剪裁失敗：" + err.message, "bad"); }
  btn.disabled = false;
});

$("#crop-restore").addEventListener("click", async () => {
  const p = scanPages[crop.i];
  if (!confirm("還原成原本掃描的樣子？這一頁的旋轉與剪裁都會取消。")) return;
  try {
    await api(`/api/scans/${p.id}/restore`, { method: "POST" });
    p.v += 1;
    p.edited = false;
    $("#crop-dlg").close();
    await refreshPage(crop.i);
    toast(`第 ${crop.i + 1} 頁已還原`);
  } catch (err) { toast("還原失敗：" + err.message, "bad"); }
});

async function finishScan() {
  if (!scanPages.length) return;
  const one = scanPages.length === 1 ? scanPages[0] : null;
  if (one) await download(`/api/scans/${one.id}/file?format=${one.format}`, `scan.${one.format}`);
  else await download(`/api/batches/${scanBatch}/pdf?order=${scanPages.map((p) => p.id).join(",")}`, "scan.pdf");
  scanFinished = true;
}

$("#scan-start").addEventListener("click", () => startScan(null));
$("#scan-next").addEventListener("click", () => startScan(scanBatch));
$("#scan-dl").addEventListener("click", finishScan);
$("#scan-discard").addEventListener("click", async () => {
  if (!confirm(`放棄這份文件並刪除 ${scanPages.length} 頁？`)) return;
  for (const p of scanPages) { try { await api(`/api/scans/${p.id}`, { method: "DELETE" }); } catch (_) { /* ignore */ } }
  scanPages = [];
  scanBatch = null;
  renderPages();
  toast("已放棄這份文件");
});

// ------------------------------------------------------------ copy
$("#copy-start").addEventListener("click", async () => {
  const box = $("#copy-progress");
  const msg = $("#copy-msg");
  const btn = $("#copy-start");
  btn.disabled = true;
  progress(box, msg, "已送出，印表機開始掃描…");
  try {
    const s = await api("/api/copy", { method: "POST", json: { copies: +$("#copy-copies").value || 1,
      color: segValue("copy-color") === "1", enhance: $("#copy-enhance").checked } });
    const done = await waitScan(s.id, (x) => progress(box, msg, x.detail || "掃描中…"));
    if (done.state === "completed") { progress(box, msg, "掃描完成，已送出列印", "done"); toast("影印中，請到印表機取件"); }
    else progress(box, msg, done.detail || "影印失敗", "fail");
  } catch (err) { progress(box, msg, "失敗：" + err.message, "fail"); }
  btn.disabled = false;
});

// ------------------------------------------------------------ ID copy (step by step)
function idStep(n) {
  [1, 2, 3].forEach((i) => {
    const el = $(`#id-step${i}`);
    el.classList.toggle("active", i === n);
    el.classList.toggle("done", i < n);
  });
}
function idReset() {
  idStep(1);
  idSession = null;
  $("#id-front").textContent = "掃描正面";
  $("#id-back").disabled = true;
  $("#id-msg").textContent = "完成後會自動印出";
}
$("#id-front").addEventListener("click", async () => {
  const b = $("#id-front");
  b.disabled = true;
  b.textContent = "掃描中…";
  let ok = false;
  try {
    const s = await api("/api/idcopy", { method: "POST", json: { side: "front", watermark: $("#id-watermark").value } });
    idSession = s.session_id;
    const done = await waitScan(s.id, () => {});
    ok = done.state === "completed";
    if (ok) { idStep(2); $("#id-back").disabled = false; toast("正面完成，請翻面"); }
    else toast(done.detail || "掃描失敗", "bad");
  } catch (err) { toast("失敗：" + err.message, "bad"); }
  b.disabled = false;
  b.textContent = ok ? "重掃正面" : "掃描正面";
});
$("#id-back").addEventListener("click", async () => {
  const b = $("#id-back");
  b.disabled = true;
  b.textContent = "掃描中…";
  try {
    const s = await api("/api/idcopy", { method: "POST", json: { side: "back", session_id: idSession,
      watermark: $("#id-watermark").value } });
    const done = await waitScan(s.id, () => {});
    if (done.state === "completed") {
      idStep(3);
      $("#id-step3").classList.add("done");
      $("#id-msg").textContent = "正反面已合成，送出列印";
      toast("證件影本列印中");
      setTimeout(idReset, 10000);
    } else { toast(done.detail || "掃描失敗", "bad"); b.disabled = false; }
  } catch (err) { toast("失敗：" + err.message, "bad"); b.disabled = false; }
  b.textContent = "掃描背面";
});

// ------------------------------------------------------------ copy colour calibration
function calStep(n) {
  [1, 2, 3].forEach((i) => {
    const el = $(`#cal-step${i}`);
    el.classList.toggle("active", i === n);
    el.classList.toggle("done", i < n);
  });
}
function calText(p) {
  return `平均色差 ${p.delta_e_before} → 預估 ${p.delta_e_after}（${new Date(p.created_at).toLocaleDateString("zh-TW")}）`;
}
async function loadCalibration() {
  try {
    const c = await api("/api/calibration");
    const pill = $("#cal-state");
    pill.textContent = !c.profile ? "尚未校正" : c.enabled ? "已套用" : "已關閉";
    pill.classList.toggle("on", !!c.profile && c.enabled);
    $("#cal-on").checked = c.enabled;
    $("#cal-on").disabled = !c.profile;
    $("#cal-reset").classList.toggle("hidden", !c.profile || me.role !== "admin");
    if (c.profile) $("#cal-msg").textContent = "目前校正：" + calText(c.profile);
  } catch (_) { /* older server */ }
}
async function waitJob(id, onStep) {
  for (let i = 0; i < 200; i++) {
    const j = await api(`/api/jobs/${id}`);
    onStep(j);
    if (["printed", "failed", "canceled"].includes(j.state)) return j;
    await new Promise((r) => setTimeout(r, 1500));
  }
  throw new Error("等太久了，請到「紀錄」查看");
}
$("#cal-print").addEventListener("click", async () => {
  const b = $("#cal-print");
  b.disabled = true;
  try {
    const job = await api("/api/calibration/chart", { method: "POST" });
    const done = await waitJob(job.id, (j) => { b.textContent = j.state === "printed" ? "已印出" : "列印中…"; });
    if (done.state === "printed") { calStep(2); toast("校正頁印好了，等墨水乾後放上玻璃掃描"); }
    else toast(done.detail || "校正頁列印失敗", "bad");
  } catch (err) { toast("失敗：" + err.message, "bad"); }
  b.disabled = false;
  b.textContent = "重印校正頁";
});
$("#cal-scan").addEventListener("click", async () => {
  const b = $("#cal-scan");
  b.disabled = true;
  b.textContent = "掃描中…";
  calStep(2);
  try {
    const s = await api("/api/calibration/scan", { method: "POST" });
    const done = await waitScan(s.id, (x) => { $("#cal-msg").textContent = x.detail || "掃描中…"; });
    if (done.state === "completed") {
      calStep(3);
      $("#cal-step3").classList.add("done");
      toast("色彩校正完成，之後的彩色影印會自動修正");
      await loadCalibration();
    } else {
      $("#cal-msg").textContent = done.detail || "校正失敗";
      toast(done.detail || "校正失敗", "bad");
    }
  } catch (err) { toast("失敗：" + err.message, "bad"); }
  b.disabled = false;
  b.textContent = "掃描校正頁";
});
$("#cal-on").addEventListener("change", async (e) => {
  try {
    await api("/api/settings", { method: "PUT", json: { copy_color_calibration: e.target.checked } });
    toast(e.target.checked ? "影印會套用色彩校正" : "影印改用印表機原本的顏色");
  } catch (err) { toast("失敗：" + err.message, "bad"); e.target.checked = !e.target.checked; }
  loadCalibration();
});
$("#cal-reset").addEventListener("click", async () => {
  if (!confirm("清除色彩校正資料？之後影印會回到印表機原本的顏色。")) return;
  await api("/api/calibration", { method: "DELETE" });
  calStep(1);
  $("#cal-msg").textContent = "算好後自動套用到彩色影印與證件影印";
  toast("已清除色彩校正");
  loadCalibration();
});
$("#cal").addEventListener("toggle", (e) => { if (e.target.open) loadCalibration(); });

// ------------------------------------------------------------ settings
async function loadSettings() {
  const s = await api("/api/settings");
  $("#set-maint").checked = s.maintenance_enabled;
  $("#set-maint-days").value = s.maintenance_days;
  $("#set-hold").checked = s.hold_by_default;
  $("#set-ai").checked = s.ai_naming;
  $("#set-retention").value = s.retention_days;
  $("#set-senders").value = (s.email_allowed_senders || []).join(", ");
  $("#set-cmd").checked = s.email_commands_enabled;
  $("#set-notify-to").value = (s.email_notify_to || []).join(", ");
  $$("#set-events input").forEach((el) => { el.checked = (s.email_notify_events || []).includes(el.value); });
  $("#set-report").checked = s.email_report_enabled;
  $("#set-report-hour").value = s.email_report_hour;
  $$(".admin-only").forEach((el) => el.classList.toggle("hidden", me.role !== "admin"));
  if (me.role === "admin") {
    loadNtfy();
    loadLan();
    const hooks = await api("/api/webhooks");
    $("#hooks").innerHTML = hooks.map((h) => `<li><span class="grow">${esc(h.url)} <span class="muted small">${esc(h.events)}</span></span>
      <button type="button" class="btn small danger" data-hook="${h.id}">刪除</button></li>`).join("") || "<li class='muted small'>尚未設定</li>";
  }
}

async function showNtfy(info) {
  $("#ntfy-info").classList.remove("hidden");
  $("#ntfy-setup").classList.add("hidden");
  $("#ntfy-state").textContent = "已啟用";
  $("#ntfy-state").classList.add("on");
  $("#ntfy-topic").textContent = info.topic;
  $("#ntfy-cmd").textContent = info.command_topic;
  $("#ntfy-qr").src = await blobUrl("/api/ntfy/qr?which=notify&t=" + Date.now());
  $("#ntfy-qr-cmd").src = await blobUrl("/api/ntfy/qr?which=command&t=" + Date.now());
}
async function loadNtfy() {
  try { await showNtfy(await api("/api/ntfy")); }
  catch (_) {
    $("#ntfy-info").classList.add("hidden");
    $("#ntfy-setup").classList.remove("hidden");
    $("#ntfy-state").textContent = "未啟用";
    $("#ntfy-state").classList.remove("on");
  }
}
$("#ntfy-setup").addEventListener("click", async () => {
  try { await showNtfy(await api("/api/ntfy/setup", { method: "POST", json: {} })); toast("手機推播已啟用，請用手機掃 QR Code"); }
  catch (err) { toast("失敗：" + err.message, "bad"); }
});
$("#ntfy-rotate").addEventListener("click", async () => {
  if (!confirm("更換後，舊的訂閱會失效，手機要重新掃 QR Code。確定？")) return;
  try { await showNtfy(await api("/api/ntfy/setup", { method: "POST", json: { rotate: true } })); toast("已更換，請重新訂閱"); }
  catch (err) { toast("失敗：" + err.message, "bad"); }
});

function splitList(v) { return v.split(/[,，;\s]+/).map((x) => x.trim()).filter(Boolean); }

for (const [id, path, label] of [["#mail-test", "/api/email/test", "測試通知"], ["#mail-report", "/api/email/report", "日報"]]) {
  $(id).addEventListener("click", async () => {
    try {
      const r = await api(path, { method: "POST" });
      toast(r.sent_to.length ? `${label}已傳送到 ${r.sent_to.join("、")}` : `${label}沒有地方可以送（還沒設定推播或 Email）`,
        r.sent_to.length ? "ok" : "bad");
    } catch (err) { toast("失敗：" + err.message, "bad"); }
  });
}

$("#settings-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    await api("/api/settings", { method: "PUT", json: { maintenance_enabled: $("#set-maint").checked,
      maintenance_days: +$("#set-maint-days").value, hold_by_default: $("#set-hold").checked,
      ai_naming: $("#set-ai").checked, retention_days: +$("#set-retention").value,
      email_allowed_senders: splitList($("#set-senders").value),
      email_commands_enabled: $("#set-cmd").checked,
      email_notify_to: splitList($("#set-notify-to").value),
      email_notify_events: $$("#set-events input:checked").map((el) => el.value),
      email_report_enabled: $("#set-report").checked,
      email_report_hour: +$("#set-report-hour").value } });
    toast("設定已儲存");
  } catch (err) { toast("儲存失敗：" + err.message, "bad"); }
});

$("#hook-add").addEventListener("click", async () => {
  const url = $("#hook-url").value.trim();
  if (!url) { toast("請輸入 webhook 網址", "bad"); return; }
  try {
    const h = await api("/api/webhooks", { method: "POST", json: { url, events: $("#hook-events").value } });
    $("#hook-msg").textContent = `已新增。簽章密鑰（只顯示這一次）：${h.secret}`;
    $("#hook-url").value = "";
    loadSettings();
  } catch (err) { toast("失敗：" + err.message, "bad"); }
});
$("#hooks").addEventListener("click", async (e) => {
  const el = e.target.closest("[data-hook]");
  if (el && confirm("刪除這個 webhook？")) { await api(`/api/webhooks/${el.dataset.hook}`, { method: "DELETE" }); loadSettings(); }
});

// ------------------------------------------------------------ local network sharing
async function loadLan() {
  let info;
  try { info = await api("/api/lan"); } catch (_) { return; }
  const pill = $("#lan-state");
  pill.textContent = info.enabled ? "已開放" : "未開放";
  pill.classList.toggle("on", info.enabled);
  $("#lan-on").checked = info.enabled;
  $("#lan-warn").classList.toggle("hidden", info.listening !== false);
  $("#lan-body").classList.toggle("hidden", !info.enabled);
  $("#lan-urls").innerHTML = info.urls.length ? info.urls.map((u) => `<code>${esc(u)}</code>`).join("、")
    : "<span class='muted'>找不到區網 IP，請確認這台電腦有連上 Wi-Fi 或網路線</span>";
  showShare(info.share);
  const users = await api("/api/users");
  $("#lan-users").innerHTML = users.filter((u) => u.id !== me.id).map((u) => `<li><span class="grow">${esc(u.name)}
      <span class="muted small">${u.id === info.share_user_id ? "所有人共用的連結" : u.role === "admin" ? "管理員" : "成員"}</span></span>
      <button type="button" class="btn small danger" data-user="${u.id}">移除</button></li>`).join("")
    || "<li class='muted small'>還沒有其他人</li>";
}
function showShare(share) {
  $("#lan-share").classList.toggle("hidden", !share);
  $("#lan-share-rotate").classList.toggle("hidden", !share);
  $("#lan-urls-row").classList.toggle("hidden", !!share);  // the share box already shows the address
  if (!share) return;
  $("#lan-share-qr").src = share.qr;
  $("#lan-share-url").textContent = share.url;
  $("#lan-share-base").textContent = share.base;
  $("#lan-share-code").textContent = share.code;
}
$("#lan-share-copy").addEventListener("click", async () => {
  try { await navigator.clipboard.writeText($("#lan-share-url").textContent); toast("已複製，可以貼到 LINE 或訊息傳給大家"); }
  catch (_) { toast("無法複製，請手動選取", "bad"); }
});
$("#lan-share-rotate").addEventListener("click", async () => {
  if (!confirm("更換連結與代碼？大家要用新的連結重新登入，舊的立刻失效。")) return;
  try { showShare(await api("/api/lan/share/rotate", { method: "POST" })); toast("已更換，舊連結失效"); }
  catch (err) { toast("失敗：" + err.message, "bad"); }
});
$("#lan-on").addEventListener("change", async (e) => {
  try {
    await api("/api/settings", { method: "PUT", json: { lan_enabled: e.target.checked } });
    toast(e.target.checked ? "已開放：同一個網路的人可以連進來" : "已關閉區域網路連線");
  } catch (err) { toast("失敗：" + err.message, "bad"); }
  loadLan();
});
$("#lan-invite").addEventListener("click", async () => {
  const name = $("#lan-name").value.trim();
  if (!name) { toast("請先輸入名字", "bad"); $("#lan-name").focus(); return; }
  try {
    const r = await api("/api/lan/invite", { method: "POST", json: { name } });
    $("#lan-qr").src = r.qr;
    $("#lan-qr-name").textContent = `給 ${r.name} 掃`;
    $("#lan-link").textContent = r.url;
    $("#lan-invite-out").classList.remove("hidden");
    $("#lan-name").value = "";
    loadLan();
  } catch (err) { toast("失敗：" + err.message, "bad"); }
});
$("#lan-copy").addEventListener("click", async () => {
  try { await navigator.clipboard.writeText($("#lan-link").textContent); toast("已複製連結"); }
  catch (_) { toast("無法複製，請手動選取", "bad"); }
});
$("#lan-users").addEventListener("click", async (e) => {
  const el = e.target.closest("[data-user]");
  if (!el || !confirm("移除這個人？他的登入碼會立刻失效。")) return;
  await api(`/api/users/${el.dataset.user}`, { method: "DELETE" });
  toast("已移除");
  loadLan();
});

// ------------------------------------------------------------ desktop app (pywebview window)
async function loadDesktopSettings() {
  const dapi = window.pywebview.api;
  try {
    const a = await dapi.autostart();
    $("#desk-autostart").checked = a.enabled;
    $("#desk-autostart").disabled = !a.supported;
  } catch (_) { /* older desktop build */ }
  try {
    const s = await api("/api/settings");
    $("#desk-float-size").value = s.float_size || 84;
    $("#desk-float-size-val").textContent = s.float_size || 84;
  } catch (_) { /* ignore */ }
  loadSaveFolder();
}
async function loadSaveFolder() {
  try {
    const f = await window.pywebview.api.save_folder();
    $("#desk-save-dir").textContent = f.is_default ? `下載（${f.path}）` : f.path;
    $("#desk-save-missing").classList.toggle("hidden", !f.missing);
    $("#desk-save-default").disabled = f.is_default && !f.missing;
  } catch (_) { /* older desktop build */ }
}
async function setSaveFolder(path) {
  try {
    await api("/api/settings", { method: "PUT", json: { scan_save_dir: path } });
    toast(path ? `掃描檔會存到：${path}` : "掃描檔會存到「下載」資料夾");
  } catch (err) { toast("失敗：" + err.message, "bad"); }
  loadSaveFolder();
}
function desktopReady() {
  const dapi = window.pywebview.api;
  const btn = $("#to-float");
  btn.classList.remove("hidden");
  btn.onclick = () => dapi.to_float();
  document.body.classList.add("desktop");
  $$(".desktop-only").forEach((el) => el.classList.remove("hidden"));
  loadDesktopSettings();
  $("#desk-autostart").onchange = async (e) => {
    try {
      const a = await dapi.set_autostart(e.target.checked);
      e.target.checked = a.enabled;
      toast(a.enabled ? "開機後會自動以漂浮方塊啟動" : "已取消開機自動啟動");
    } catch (err) { toast("失敗：" + err, "bad"); e.target.checked = !e.target.checked; }
  };
  const slider = $("#desk-float-size");
  slider.oninput = () => { $("#desk-float-size-val").textContent = slider.value; };
  slider.onchange = async () => {
    try {
      await api("/api/settings", { method: "PUT", json: { float_size: +slider.value } });
      await dapi.float_resized();
      toast(`漂浮方塊改成 ${slider.value}`);
    } catch (err) { toast("失敗：" + err.message, "bad"); }
  };
  $("#desk-float-try").onclick = () => dapi.to_float();
  $("#desk-save-choose").onclick = async () => {
    const picked = await dapi.choose_folder();
    if (picked) setSaveFolder(picked);
  };
  $("#desk-save-default").onclick = () => setSaveFolder("");
  $("#desk-save-open").onclick = () => dapi.open_save_folder();
}
if (window.pywebview && window.pywebview.api) desktopReady();
else window.addEventListener("pywebviewready", desktopReady);

// ------------------------------------------------------------ refresh loop
async function refreshDevice() {
  const devices = await api("/api/devices");
  device = devices.find((d) => d.online) || devices[0] || null;
  renderStatus();
}

async function refresh() {
  if (!token) return;
  try {
    await refreshDevice();
    if (currentTab === "home") await Promise.all([loadEvents(), loadJobs()]);
    if (currentTab === "history") await (historyView === "jobs" ? loadJobs() : Promise.all([loadJobs(), loadScans()]));
    if (currentTab === "settings") await loadSettings();
  } catch (err) {
    console.warn(err);
  }
}

async function start() {
  $("#login").classList.add("hidden");
  $("#app").classList.remove("hidden");
  $$(".admin-only").forEach((el) => el.classList.toggle("hidden", me.role !== "admin"));
  $$(".member-only").forEach((el) => el.classList.toggle("hidden", me.role === "admin"));
  updatePrintCta();
  loadCalibration();
  await refresh();
}

// Lists refresh every 4 s; forms (print, scan, settings) are never re-rendered while you fill them in.
setInterval(() => {
  if (document.visibilityState !== "visible" || !token) return;
  if (["home", "history"].includes(currentTab)) refresh();
  else refreshDevice().catch(() => {});
}, 4000);
if ("serviceWorker" in navigator) navigator.serviceWorker.register("sw.js").catch(() => {});

(async () => {
  // Login link: open /#token=<token> once (e.g. from a QR code); the token is moved to storage and
  // removed from the address bar and history right away.
  if (location.hash.startsWith("#token=")) {
    token = decodeURIComponent(location.hash.slice(7));
    localStorage.setItem(TOKEN_KEY, token);
    history.replaceState(null, "", location.pathname);
  }
  if (!token) { logout(); return; }
  try { me = await api("/api/me"); start(); } catch (_) { /* api() already showed the login screen */ }
})();
