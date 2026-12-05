/* IRE-AGI V8.0 观测控制台交互逻辑（P3-1 前端重写） */
"use strict";

const $ = (q) => document.querySelector(q);
const esc = (s) => String(s == null ? "" : s)
  .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
  .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
const trunc = (s, n = 90) => {
  const t = String(s == null ? "" : s);
  return t.length > n ? t.slice(0, n) + "…" : t;
};
function fmtTime(ts) {
  if (ts == null || ts === "") return "-";
  let n = ts;
  if (typeof ts === "string") { const p = Date.parse(ts); if (!isNaN(p)) n = p / 1000; }
  const d = new Date(Number(n) * 1000);
  if (isNaN(d.getTime())) return "-";
  return d.toTimeString().slice(0, 8);
}
function fmtDate(ts) {
  if (ts == null || ts === "") return "-";
  let n = ts;
  if (typeof ts === "string") { const p = Date.parse(ts); if (!isNaN(p)) n = p / 1000; }
  const d = new Date(Number(n) * 1000);
  if (isNaN(d.getTime())) return "-";
  return d.getFullYear() + "-" + String(d.getMonth() + 1).padStart(2, "0") + "-" +
    String(d.getDate()).padStart(2, "0") + " " + d.toTimeString().slice(0, 8);
}

/* ---------------- 令牌（远程穿透场景；本机局域网/回环无需） ---------------- */
function getToken() {
  try {
    return new URLSearchParams(location.search).get("token") ||
      localStorage.getItem("ire_agi_token") || "";
  } catch (e) { return ""; }
}
async function api(path, options = {}) {
  const headers = { "Content-Type": "application/json" };
  const tok = getToken();
  if (tok) headers["X-Access-Token"] = tok; // 与 _extract_token 读取方式一致
  const resp = await fetch(path, { headers, ...options });
  const ct = resp.headers.get("content-type") || "";
  if (ct.includes("application/json")) return resp.json();
  return { error: "bad_response", status: resp.status };
}

/* ---------------- 视图切换 ---------------- */
function switchView(name) {
  document.querySelectorAll(".view").forEach((v) => v.classList.toggle("active", v.id === "view-" + name));
  document.querySelectorAll(".nav-btn").forEach((b) => b.classList.toggle("active", b.dataset.view === name));
  if (name === "tasks") refreshTasks();
  if (name === "trace") initTrace();
  if (name === "evolution") refreshEvolution();
  if (name === "resources") refreshResources();
  if (name === "capabilities") renderCapabilities();
  window.scrollTo(0, 0);
}
document.querySelectorAll(".nav-btn").forEach((b) => {
  b.addEventListener("click", () => switchView(b.dataset.view));
});

/* ---------------- 多会话聊天 ---------------- */
const SESSIONS_KEY = "ire_agi_sessions_v8";
function loadSessions() { try { return JSON.parse(localStorage.getItem(SESSIONS_KEY)) || []; } catch (e) { return []; } }
function saveSessions(ss) { try { localStorage.setItem(SESSIONS_KEY, JSON.stringify(ss)); } catch (e) {} }

let sessions = loadSessions();
let curId = sessions.length ? sessions[0].id : null;
if (!curId) {
  sessions = [{ id: "s" + Date.now(), title: "新会话", createdAt: Date.now(), messages: [] }];
  saveSessions(sessions);
  curId = sessions[0].id;
}
const curSession = () => sessions.find((s) => s.id === curId) || sessions[0];

function renderSessions() {
  const ul = $("#sessionList");
  ul.innerHTML = sessions.map((s) =>
    `<li class="session-item ${s.id === curId ? "active" : ""}" data-id="${s.id}">
       <div class="s-title">${esc(s.title)}</div>
       <div class="s-sub">${s.messages.length} 条 · ${fmtTime(s.createdAt / 1000)}</div>
     </li>`).join("") || '<li class="empty">暂无会话</li>';
  ul.querySelectorAll(".session-item").forEach((li) => {
    li.addEventListener("click", () => { curId = li.dataset.id; renderSessions(); renderChat(); });
  });
}

function renderChat() {
  const s = curSession();
  if (!s) return;
  $("#chatTitle").textContent = s.title;
  const box = $("#messages");
  box.innerHTML = "";
  if (!s.messages.length) {
    box.innerHTML = '<div class="msg assistant"><div class="bubble">' +
      "IRE-AGI V8.0 观测控制台已启动。左侧可新建/切换会话，顶部可查看任务树、工具轨迹、演化与资源。" +
      "</div></div>";
  } else {
    s.messages.forEach((m) => {
      const wrap = document.createElement("div");
      wrap.className = "msg " + m.role;
      const b = document.createElement("div");
      b.className = "bubble";
      b.textContent = m.content;
      wrap.appendChild(b);
      // P1 思维模式显示（2026-10-12）：assistant 消息含 thinking 时渲染可折叠
      // 思维链区（<details> 原生折叠，默认收起，不干扰正文阅读）。
      if (m.thinking) {
        const dt = document.createElement("details");
        dt.className = "think-box";
        dt.style.cssText = "margin:6px 2px;padding:4px 8px;border-left:2px solid #8a8a8a;background:#f4f4f6;border-radius:4px;font-size:12px;color:#707070;";
        dt.innerHTML = "<summary style=\"cursor:pointer;font-weight:600;\">思维链（思考过程）</summary>";
        const dd = document.createElement("div");
        dd.textContent = m.thinking;
        dd.style.cssText = "margin-top:4px;white-space:pre-wrap;word-break:break-word;";
        dt.appendChild(dd);
        wrap.appendChild(dt);
      }
      (m.tool_logs || []).forEach((t) => addToolBox(wrap, t));
      box.appendChild(wrap);
    });
  }
  box.scrollTop = box.scrollHeight;
}

function addToolBox(wrap, log) {
  const box = document.createElement("div");
  const ok = log.status === "ok";
  box.className = "tool-box " + (ok ? "ok" : (log.status === "error" || log.status === "failed" ? "err" : "run"));
  let res = "";
  try { res = typeof log.result === "string" ? log.result : JSON.stringify(log.result); } catch (e) { res = ""; }
  box.textContent = `⚙ ${log.tool || log.name}(${trunc(JSON.stringify(log.arguments || log.args || {}), 60)}) → ${trunc(res, 140)}`;
  wrap.appendChild(box);
}

let busy = false;
const sendBtn = $("#btnSend");
function setBtnState(running) {
  if (running) {
    sendBtn.textContent = "停止";
    sendBtn.className = "btn-stop";
    sendBtn.title = "停止当前任务";
  } else {
    sendBtn.textContent = "发送";
    sendBtn.className = "btn-send";
    sendBtn.title = "发送消息";
  }
}
async function sendMessage() {
  const input = $("#userInput");
  const text = input.value.trim();
  if (!text || busy) return;
  busy = true; setBtnState(true); // 空闲"发送"态 → 运行"停止"态
  const s = curSession();
  s.messages.push({ role: "user", content: text, ts: Date.now() });
  input.value = "";
  renderChat();
  const replyWrap = document.createElement("div");
  replyWrap.className = "msg assistant";
  replyWrap.innerHTML = '<div class="bubble">思考中…</div>';
  $("#messages").appendChild(replyWrap);
  $("#messages").scrollTop = $("#messages").scrollHeight;
  try {
    // P0-3（2026-09-19）：桌面端把当前会话 id 随请求上报，后端据此把本地记忆
    // 归属到本会话（与移动端 session_id 链路一致）。
    const data = await api("/api/chat", { method: "POST", body: JSON.stringify({ message: text, session_id: curId || (curSession() && curSession().id) || "" }) });
    if (data.error) {
      replyWrap.querySelector(".bubble").textContent = "错误：" + data.error;
      s.messages.push({ role: "assistant", content: "错误：" + data.error, ts: Date.now() });
    } else if (data.cancelled) {
      // 用户按了"停止"：后端返回 cancelled（非 500）
      const txt = "已停止：" + (data.reply || "任务已终止");
      replyWrap.querySelector(".bubble").textContent = txt;
      s.messages.push({ role: "assistant", content: txt, ts: Date.now() });
    } else {
      replyWrap.querySelector(".bubble").textContent = data.reply;
      // P1 思维模式显示（2026-10-12）：后端透传 thinking 时，在气泡下方渲染
      // 可折叠思维链区（<details> 默认收起，不干扰正文阅读）。
      if (data.thinking) {
        const dt = document.createElement("details");
        dt.className = "think-box";
        dt.style.cssText = "margin:6px 2px;padding:4px 8px;border-left:2px solid #8a8a8a;background:#f4f4f6;border-radius:4px;font-size:12px;color:#707070;";
        dt.innerHTML = "<summary style=\"cursor:pointer;font-weight:600;\">思维链（思考过程）</summary>";
        const dd = document.createElement("div");
        dd.textContent = data.thinking;
        dd.style.cssText = "margin-top:4px;white-space:pre-wrap;word-break:break-word;";
        dt.appendChild(dd);
        replyWrap.appendChild(dt);
      }
      (data.tool_logs || []).forEach((t) => addToolBox(replyWrap, t));
      s.messages.push({ role: "assistant", content: data.reply, thinking: data.thinking || "", tool_logs: data.tool_logs, ts: Date.now() });
      if (typeof data.sc === "number") { pushSc(data.sc); }
      // 连续语音模块挂点：助手回复自动 TTS 播报（桌面同步手机端语音闭环）
      try { if (window._ttsHook) window._ttsHook(data.reply); } catch (e) { /* noop */ }
      // V8 第 6 项：回复到达后同步刷新思维模式与思考链组件
      fetchThinkMode(); fetchThoughtChain();
    }
  } catch (e) {
    replyWrap.querySelector(".bubble").textContent = "请求失败：" + e.message;
    s.messages.push({ role: "assistant", content: "请求失败：" + e.message, ts: Date.now() });
  }
  if (s.title === "新会话" && s.messages.length === 2) { s.title = trunc(text, 16); renderSessions(); }
  saveSessions(sessions);
  if (s.messages.length > 2) s.messages.splice(1, s.messages.length - 2); // 仅保留最近两轮
  busy = false; setBtnState(false); // 运行"停止"态 → 空闲"发送"态
  renderChat();
  fetchOverview();
}
$("#btnSend").addEventListener("click", () => {
  if (busy) {
    // 运行中点击单键：此时按钮呈"停止"态，调后端停止开关，不再发送输入
    api("/api/chat/stop", { method: "POST" }).catch((e) => { /* 后端未运行也无妨，任务结束自然复位 */ });
  } else {
    sendMessage();
  }
});
$("#userInput").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); sendMessage(); }
});
$("#userInput").addEventListener("input", () => {
  $("#userInput").style.height = "auto";
  $("#userInput").style.height = Math.min($("#userInput").scrollHeight, 140) + "px";
});
$("#btnNewSession").addEventListener("click", newSession);
$("#btnClearSession").addEventListener("click", () => {
  curSession().messages = [];
  saveSessions(sessions);
  renderChat();
});
function newSession() {
  const id = "s" + Date.now();
  sessions.unshift({ id, title: "新会话", createdAt: Date.now(), messages: [] });
  curId = id;
  saveSessions(sessions);
  renderSessions(); renderChat();
}

/* ---------------- S_c 曲线 ---------------- */
const scHistory = [];
const evoHistory = [];
function pushSc(v) {
  scHistory.push(v); if (scHistory.length > 60) scHistory.shift();
  evoHistory.push(v); if (evoHistory.length > 120) evoHistory.shift();
  drawChart($("#scChart"), scHistory);
  drawChart($("#evoChart"), evoHistory);
}
function drawChart(canvas, data) {
  if (!canvas) return;
  const ctx = canvas.getContext("2d");
  const w = canvas.width, h = canvas.height;
  ctx.clearRect(0, 0, w, h);
  ctx.fillStyle = "#8b949e"; ctx.font = "11px sans-serif";
  if (data.length < 2) { ctx.fillText("等待 S_c 数据…", 90, h / 2); return; }
  ctx.strokeStyle = "#58a6ff"; ctx.lineWidth = 2;
  ctx.beginPath();
  const step = w / (data.length - 1);
  data.forEach((v, i) => {
    const x = i * step;
    const y = h - 10 - Math.max(0, Math.min(1, v)) * (h - 20);
    i === 0 ? ctx.moveTo(x, y) : ctx.lineTo(x, y);
  });
  ctx.stroke();
  ctx.strokeStyle = "#30363d";
  ctx.beginPath(); ctx.moveTo(0, h - 10 - 0.5 * (h - 20)); ctx.lineTo(w, h - 10 - 0.5 * (h - 20)); ctx.stroke();
}

/* ---------------- 仪表盘聚合（overview 轮询） ---------------- */
let lastOverview = null;
let mockFlag = false;
const MOCK_DATA = {
  ts: 0, model: { name: "演示数据 · gemma4-31b:iq4 (mock)" }, sc: 0.42,
  entropy_state: "STABLE", history_len: 0,
  task: {
    task_id: "t_demo_001", available: true, status: "running",
    status_summary: { done: 1, pending: 2, running: 1 },
    tree: { task_id: "t_demo_001", goal: "演示任务：整备并备份项目", parallel: false,
      nodes: [
        { id: "n1", description: "扫描代码库结构", status: "done", tool: "fs_search", deps: [], output: "ok: 137 个 .py" },
        { id: "n2", description: "统计代码量", status: "done", tool: "code_exec", deps: ["n1"], output: "55,218 行" },
        { id: "n3", description: "执行全量备份", status: "running", tool: "shell_exec", deps: ["n2"], output: "进行中…" },
        { id: "n4", description: "生成校验报告", status: "pending", tool: "write_file", deps: ["n3"], output: "" },
      ] },
  },
  checkpoints: [{ task_id: "t_demo_001", status: "running", updated_at: "2026-09-13 10:00:30" }],
  evolution: {
    available: true, enabled: true, iterations: 8, deploys: 5,
    signals: { stage: "solidification", regime: "operational", latest_sc: 0.42, sc_trend: 0.012,
      total_cycles: 17, tasks_generated: 9, tasks_completed: 7, low_sc_streak: 0,
      last_iteration_ts: "2026-09-12 22:10:00", success_rate: 0.78,
      failure: { open: 2, total: 5, by_mode: { timeout: 1, api_mismatch: 1 } } },
    iter_log: [], deploy_log: [], trace: [],
    lessons: { open: 2, total: 5, by_mode: { timeout: 1, api_mismatch: 1 } },
  },
  resources: {
    runtime: { cpu: 0.32, mem: 0.61, gpu: 0.54, latency: 0.08, speed: 0.2,
      failure: 0.0, timeout_rate: 0.02, tool_fail_rate: 0.05, heal_stress: 0.04, ctx_util: 0.4 },
    execution_entropy: { eb: 0.31, source: "mock" },
    memory: { entities: 12, relations: 21, memory: 3, memory_active: 1 },
    history_len: 12,
  },
  tool_logs: [],
};

async function fetchOverview() {
  let data = null;
  try { data = await api("/api/dashboard/overview"); } catch (e) {}
  if (!data || data.error) {
    if (!mockFlag) { data = MOCK_DATA; mockFlag = true; setConn("演示数据（未连接服务）", false, true); }
    else return;
  } else { mockFlag = false; setConn("在线", true, false); }
  lastOverview = data;
  updateTele(data);
  updateEvoView(data.evolution, data);
  updateTasksBrief(data.task);
  applyResources(data.resources);
}
function setConn(text, ok, mock) {
  const b = $("#connBadge");
  b.textContent = text;
  b.className = "status-pill" + (mock ? " mock" : (ok ? " ok" : ""));
}

function updateTele(data) {
  const s = data.evolution && data.evolution.signals;
  const sc = typeof s !== "undefined" && s && typeof s.latest_sc === "number" ? s.latest_sc :
    (typeof data.sc === "number" ? data.sc : 0);
  $("#scValue").textContent = sc.toFixed(4);
  $("#scBar").style.width = Math.round(Math.max(0, Math.min(1, sc)) * 100) + "%";
  $("#scMeta").textContent = "stage=" + ((s && s.stage) || data.entropy_state || "-") +
    " · regime=" + ((s && s.regime) || "-");
  pushSc(sc);
  const model = data.model || {};
  $("#headerModel").textContent = (model.name || "").toString().slice(0, 30) || "自主大脑";
  $("#sysModel").textContent = (model.name || "-").toString().slice(0, 40);
  $("#sysEntropy").textContent = data.entropy_state || "-";
  $("#sysCtx").textContent = (data.history_len != null ? data.history_len : "-") + " 轮";
  const mem = (data.resources && data.resources.memory) || {};
  $("#sysMemory").textContent = mem.entities != null ? `实体 ${mem.entities} / 关系 ${mem.relations}` : "-";
}

/* ---------------- 任务树视图 ---------------- */
function updateTasksBrief(task) {
  // 全部/概览用于未来扩展；实际任务树视图每次进入刷新
}
async function refreshTasks() {
  const data = await api("/api/dashboard/task-tree").catch(() => MOCK_DATA.task && { ...MOCK_DATA, task: MOCK_DATA.task });
  const task = data.task || data;
  const wrap = $("#taskTree");
  if (!task || !task.available) {
    wrap.innerHTML = '<div class="empty">暂无任务树（执行任务后在此查看节点状态 / 依赖 / 输出）</div>';
    $("#taskSummary").innerHTML = "";
    return;
  }
  $("#taskSummary").innerHTML =
    `<div class="chips">
       <span class="chip">任务 <b>${esc(task.task_id)}</b></span>
       <span class="chip">状态 <b>${esc(task.status || "-")}</b></span>
       <span class="chip">更新 <b>${esc(fmtDate(task.updated_at))}</b></span>
       ${Object.entries(task.status_summary || {}).map(([k, v]) =>
          `<span class="chip st-${k}">${esc(k)} <b>${v}</b></span>`).join("")}
     </div>`;
  const tree = task.tree || {};
  const nodes = tree.nodes || [];
  const byId = {}; nodes.forEach((n) => byId[n.id] = n);
  const color = { done: "#3fb950", running: "#d29922", pending: "#8b949e", failed: "#f85149", skipped: "#6e7681", blocked: "#f85149" };
  const kids = {};
  nodes.forEach((n) => {
    (n.deps || []).forEach((d) => { (kids[d] = kids[d] || []).push(n.id); });
  });
  const roots = nodes.filter((n) => !(n.deps && n.deps.length));
  const dfs = (id, depth) => {
    const n = byId[id]; if (!n) return "";
    const st = n.status || "pending";
    let html = `<div class="tnode" style="margin-left:${depth * 22}px">
      <div class="tnode-row">
        <span class="tstate" style="background:${color[st] || color.pending}"></span>
        <span class="tname">${esc(n.description || n.id)}</span>
        <span class="tstatus ${st}">${esc(st)}</span>
        <span class="ttool">${esc(n.tool || "")}</span>
      </div>
      ${n.deps && n.deps.length ? `<div class="tdeps">依赖: ${n.deps.map(esc).join(" → ")}</div>` : ""}
      ${n.output ? `<details class="toutput"><summary>输出</summary><pre>${esc(trunc(n.output, 400))}</pre></details>` : ""}
      ${n.parallel_group ? `<div class="tdeps">并行组: ${esc(n.parallel_group)}</div>` : ""}
    </div>`;
    return html + ((kids[id] || []).map((k) => dfs(k, depth + 1))).join("");
  };
  const meta = task.meta || {};
  wrap.innerHTML = (meta.goal ? `<div class="tgoal">目标：${esc(meta.goal)}</div>` : "") +
    (tree.goal ? `<div class="tgoal">任务：${esc(tree.goal)}</div>` : "") +
    (roots.map((r) => dfs(r.id, 0)).join("") ||
     nodes.map((n) => dfs(n.id, 0)).join(""));
  // checkpoint 下拉
  const cps = (await api("/api/dashboard/checkpoints").catch(() => ({ checkpoints: [] }))).checkpoints || [];
  const sel = $("#taskSel");
  sel.innerHTML = cps.map((c) => `<option value="${esc(c.task_id)}">${esc(c.task_id)} · ${esc(c.status)} · ${esc(fmtDate(c.updated_at))}</option>`).join("");
  if (cps.length) {
    sel.onchange = async () => {
      const t = await api("/api/dashboard/task-tree?task_id=" + encodeURIComponent(sel.value));
      renderTreePayload(t);
    };
  }
}
function renderTreePayload(task) {
  const wrap = $("#taskTree");
  if (!task.available) { wrap.innerHTML = '<div class="empty">该任务无快照</div>'; return; }
  refreshTasks();
}
$("#btnRefreshTasks").addEventListener("click", refreshTasks);

/* ---------------- 工具轨迹视图 ---------------- */
let traceState = { paused: false, lastTs: 0, inited: false };
async function initTrace() {
  if (traceState.inited) return;
  traceState.inited = true;
  const data = await api("/api/dashboard/events?since=0&limit=200").catch(() => ({ events: [] }));
  traceRender((data.events || []).slice().reverse());
  if (data.events && data.events.length) traceState.lastTs = data.events[data.events.length - 1].ts || Date.now() / 1000;
  else traceState.lastTs = Date.now() / 1000;
  // SSE 实时（本机回环免令牌；失败自动退化轮询）
  try {
    const es = new EventSource("/api/dashboard/events/stream?since=" + traceState.lastTs);
    es.onmessage = (ev) => { if (ev.data) { try { onTraceEvent(JSON.parse(ev.data)); } catch (e) {} } };
    es.onerror = () => { es.close(); traceState.lastTs = Date.now() / 1000; setInterval(pollTrace, 2000); };
  } catch (e) {
    setInterval(pollTrace, 2000);
  }
}
async function pollTrace() {
  if (traceState.paused || mockFlag) return;
  const data = await api("/api/dashboard/events?since=" + traceState.lastTs).catch(() => ({ events: [] }));
  const evs = (data.events || []).slice();
  if (evs.length) {
    traceRender(evs);
    const last = evs[evs.length - 1];
    if (last && last.ts) traceState.lastTs = Math.max(traceState.lastTs, Number(last.ts));
  }
}
function onTraceEvent(ev) {
  if (traceState.paused) return;
  if (traceState.filters && !passFilter(ev)) return;
  traceRender([ev]);
}
function passFilter(ev) {
  const node = (ev.node || "").toLowerCase();
  if (!$("#fTool").checked && node.includes("tool")) return false;
  if (!$("#fLLM").checked && node.includes("llm")) return false;
  if (!$("#fSession").checked && node.includes("session")) return false;
  if (!$("#fAnomaly").checked && (node.includes("anomaly") || node.includes("error") || node.includes("degrade"))) return false;
  return true;
}
function traceRender(events) {
  const list = $("#traceList");
  events.forEach((e) => {
    const node = e.node || "event";
    const kind = e.kind || "";
    const ts = e.ts;
    const cls = ["tool", "llm", "session", "anomaly", "error", "degrade", "retry"].find((k) => node.includes(k)) || "event";
    const summary = typeof e.summary === "string" ? e.summary :
      (e.summary && (e.summary.message || e.summary.description || "")) || "";
    const meta = e.metrics && Object.keys(e.metrics).length ? JSON.stringify(e.metrics).slice(0, 220) : "";
    const div = document.createElement("div");
    div.className = "trace-item " + cls;
    div.innerHTML = `<span class="t-time">${fmtTime(ts)}</span>
      <span class="t-node">${esc(node)}</span>
      <span class="t-kind">${esc(kind)}</span>
      <span class="t-sum">${esc(trunc(summary, 160))}${meta ? " <code>" + esc(trunc(meta, 140)) + "</code>" : ""}</span>`;
    list.prepend(div);
  });
  while (list.children.length > 300) list.lastChild.remove();
}
$("#btnPauseTrace").addEventListener("click", () => {
  traceState.paused = !traceState.paused;
  $("#btnPauseTrace").textContent = traceState.paused ? "继续" : "暂停";
});
$("#btnClearTrace").addEventListener("click", () => { $("#traceList").innerHTML = ""; });
["fTool", "fLLM", "fSession", "fAnomaly"].forEach((id) => {
  document.getElementById(id).addEventListener("change", () => {});
});

/* ---------------- 演化视图 ---------------- */
async function refreshEvolution() {
  const data = await api("/api/dashboard/evolution").catch(() => MOCK_DATA.evolution);
  updateEvoView(data, lastOverview || {});
}
function updateEvoView(evo, overview) {
  if (!evo) return;
  const sig = evo.signals || {};
  const sc = typeof sig.latest_sc === "number" ? sig.latest_sc : 0;
  $("#evoSc").textContent = sc.toFixed(4);
  $("#evoScMeta").textContent =
    `stage=${esc(sig.stage || "-")} · regime=${esc(sig.regime || "-")} · 趋势 ${(sig.sc_trend || 0) >= 0 ? "+" : ""}${Number(sig.sc_trend || 0).toFixed(4)}`;
  if (typeof sig.latest_sc === "number") pushSc(sig.latest_sc);
  const box = $("#evoSignals");
  box.innerHTML = [
    ["迭代周期", sig.total_cycles], ["生成任务", sig.tasks_generated], ["完成任务", sig.tasks_completed],
    ["成功率", sig.success_rate != null ? (sig.success_rate * 100).toFixed(0) + "%" : "-"],
    ["低熵连续", sig.low_sc_streak], ["自上次迭代周期", sig.cycles_since_last_iter],
    ["迭代次数", evo.iterations], ["已部署", evo.deploys], ["探索放行", evo.exploratory_pass],
  ].map(([k, v]) => `<li><span>${esc(k)}</span><span><b>${esc(v)}</b></span></li>`).join("") +
    `<li><span>引擎可用</span><span><b>${evo.available ? "是" : "否(降级直读文件)"}</b></span></li>`;
  // 教训库
  const lb = $("#lessonsBox");
  const lsn = evo.lessons || {};
  lb.innerHTML = `<div class="chips"><span class="chip">open <b>${lsn.open || 0}</b></span>
    <span class="chip">total <b>${lsn.total || 0}</b></span></div>
    <ul class="kv-list">${Object.entries(lsn.by_mode || {}).map(([k, v]) =>
      `<li><span>${esc(k)}</span><span>${v}</span></li>`).join("") || '<li class="empty">暂无分类</li>'}</ul>`;
  // 递归轨迹
  const tb = $("#traceBox");
  const tr = evo.trace || [];
  tb.innerHTML = tr.length ? tr.slice(-12).map((t) => `<div class="mini-line">
      <span>${esc(fmtTime(t.ts))}</span>
      <span>depth=${t.depth}</span>
      <span>S_c ${t.sc_before != null ? Number(t.sc_before).toFixed(3) : "-"}→${t.sc_after != null ? Number(t.sc_after).toFixed(3) : "-"}</span>
      <span>${esc(t.decision || "")}</span></div>`).join("") : `<div class="empty">无递归迭代轨迹</div>`;
  // 迭代记录表
  const rows = evo.iter_log || [];
  const tbody = $("#iterTable").querySelector("tbody");
  tbody.innerHTML = rows.length ? rows.slice().reverse().map((it) => {
    let scv = "-"; if (it.signals && typeof it.signals.latest_sc === "number") scv = it.signals.latest_sc.toFixed(3);
    const cand = (it.candidates || []).length || (it.candidate_count || 0);
    return `<tr><td>${esc(fmtDate(it.ts || it.last_ts))}</td>
      <td>${esc(it.decision || it.strategy || "-")}</td>
      <td>${scv}</td><td>${cand}</td>
      <td>${esc(trunc(it.outcome || it.result || it.status || "-", 60))}</td></tr>`;
  }).join("") : '<tr><td colspan="5" class="empty">无迭代记录</td></tr>';
  // 部署记录表
  const dl = evo.deploy_log || [];
  const dbody = $("#deployTable").querySelector("tbody");
  dbody.innerHTML = dl.length ? dl.slice().reverse().map((d) => {
    const target = d.target || d.module || d.file || d.scope || "-";
    const st = d.status || d.result || "-";
    const sum = d.summary || d.note || d.message || d.rollback_reason || "";
    return `<tr><td>${esc(fmtDate(d.ts || d.time || d.deployed_at))}</td>
      <td>${esc(target)}</td><td>${esc(st)}</td><td>${esc(trunc(sum, 80))}</td></tr>`;
  }).join("") : '<tr><td colspan="4" class="empty">无部署记录</td></tr>';
}
$("#btnRefreshEvo").addEventListener("click", refreshEvolution);

/* ---------------- 资源视图 ---------------- */
function refreshResources() {
  if (!lastOverview || !lastOverview.resources) {
    api("/api/dashboard/resources").then((d) => {
      if (d && d.runtime) applyResources(d);
    }).catch(() => {});
    return;
  }
  applyResources(lastOverview.resources);
}
function applyResources(res) {
  if (!res || !res.runtime) return;
  const rt = res.runtime;
  document.querySelectorAll(".gauge").forEach((g) => {
    const k = g.dataset.k;
    let v = rt[k];
    const label = g.querySelector(".gauge-label").textContent;
    if (v == null) { g.querySelector(".val").textContent = "-"; g.querySelector(".fill").style.width = "0%"; return; }
    g.querySelector(".val").textContent = (label === "工具失败率" || label === "自愈压力" ||
      label === "上下文占用" || label === "延迟压力" || label === "CPU" || label === "内存" || label === "GPU")
      ? Math.round(v * 100) + "%" : v;
    g.querySelector(".fill").style.width = Math.round(Math.max(0, Math.min(1, v)) * 100) + "%";
  });
  const eb = res.execution_entropy || {};
  const ebv = eb.eb != null ? eb.eb : (eb.value != null ? eb.value : null);
  $("#ebValue").textContent = ebv != null ? Number(ebv).toFixed(3) : "-";
  $("#ebMeta").textContent = Object.keys(eb).map((k) => `${esc(k)}=${esc(eb[k])}`).slice(0, 3).join(" · ") || "内存环执行侧熵";
  const mem = res.memory || {};
  $("#memStats").innerHTML = [
    ["实体", mem.entities], ["关系", mem.relations], ["记忆", mem.memory],
    ["活跃记忆", mem.memory_active],
  ].map(([k, v]) => `<li><span>${esc(k)}</span><span>${v == null ? "-" : v}</span></li>`).join("") + 
    `<li><span>上下文轮次</span><span>${res.history_len != null ? res.history_len : "-"}</span></li>`;
}
$("#btnRefreshRes").addEventListener("click", refreshResources);

/* ---------------- V8 第 6 项：思维模式与思考链（2026-10-12） ---------------- */
let currentThinkMode = "deep";
const THINK_MODE_LABELS = {
  deep: "深度思考", fast: "快速响应", intuition: "直觉模式", reflection: "反思模式",
};

function renderThinkMode(tm) {
  if (!tm) return;
  currentThinkMode = tm.think_mode || currentThinkMode;
  document.querySelectorAll("#thinkModeBox .tm-tab").forEach((b) => {
    b.classList.toggle("active", b.dataset.mode === currentThinkMode);
  });
  const ebTxt = tm.eb_available && tm.eb != null ? "E_b=" + Number(tm.eb).toFixed(4) : "E_b=数据不足";
  const label = THINK_MODE_LABELS[currentThinkMode] || currentThinkMode;
  $("#thinkModeMeta").textContent =
    "模式 " + label + " · S_c=" + Number(tm.sc || 0).toFixed(4) +
    " · " + (tm.entropy_state || "-") + " · " + ebTxt;
}

async function fetchThinkMode() {
  try { renderThinkMode(await api("/api/think_mode")); } catch (e) { /* 服务未启动时保持现状 */ }
}

async function switchThinkMode(mode) {
  try {
    const tm = await api("/api/think_mode", { method: "POST", body: JSON.stringify({ mode }) });
    if (tm && tm.think_mode) { renderThinkMode(tm); fetchThoughtChain(); }
  } catch (e) { /* noop */ }
}

function chainKindLabel(kind) {
  return { thinking: "思考", evidence: "依据", tool: "工具", conclusion: "结论" }[kind] || kind || "思考";
}

function drawEbCurve(history) {
  const svg = document.getElementById("ebCurve");
  if (!svg) return;
  const w = 300, h = 70;
  const vals = (history || []).map((it) => (typeof it.eb === "number" ? it.eb : null)).filter((v) => v != null);
  if (vals.length < 2) {
    svg.innerHTML = '<text x="90" y="38" fill="#8b949e" font-size="11">等待 E_b 数据…</text>';
    return;
  }
  const pts = vals.map((v, i) => {
    const x = (i / (vals.length - 1)) * (w - 10) + 5;
    const y = h - 8 - Math.max(0, Math.min(1, v)) * (h - 16);
    return x + "," + y;
  }).join(" ");
  svg.innerHTML =
    '<polyline points="' + pts + '" fill="none" stroke="#3fb950" stroke-width="2"/>' +
    '<text x="5" y="12" fill="#8b949e" font-size="9">' + Number(vals[vals.length - 1]).toFixed(3) + "</text>";
}

async function fetchThoughtChain() {
  try {
    const data = await api("/api/thought_chain?session_id=" + encodeURIComponent(curId || ""));
    if (!data || !data.ok) return;
    const latest = data.latest;
    const meta = $("#chainMeta");
    const box = $("#chainBox");
    if (!latest || !latest.thinking) {
      if (meta) meta.textContent = "暂无思考链（发送消息后在此实时展示最新 thinking）";
      if (box) box.style.display = "none";
      return;
    }
    if (meta) {
      meta.textContent = "最新思考链 " + fmtTime(latest.ts) + " · " + (latest.label || "-") +
        " · S_c=" + Number(latest.sc || 0).toFixed(4) +
        " · E_b=" + (latest.eb != null ? Number(latest.eb).toFixed(4) : "-");
    }
    if (box) box.style.display = "";
    const steps = (latest.chain || []).length ? latest.chain :
      [{ step: 1, kind: "thinking", content: latest.thinking }];
    const stepsEl = $("#chainSteps");
    if (stepsEl) {
      stepsEl.innerHTML = steps.map((s) =>
        '<div class="chain-step"><span class="chain-kind ' + esc(s.kind) + '">' + esc(chainKindLabel(s.kind)) + "</span>" +
        '<span class="chain-seq">#' + esc(s.step) + '</span><div class="chain-content">' + esc(s.content) + "</div></div>"
      ).join("");
    }
    drawEbCurve(data.history);
  } catch (e) { /* noop */ }
}

function bindThinkModeUI() {
  document.querySelectorAll("#thinkModeBox .tm-tab").forEach((b) => {
    b.addEventListener("click", () => switchThinkMode(b.dataset.mode));
  });
  const tg = $("#btnChainToggle");
  if (tg) {
    tg.addEventListener("click", () => {
      const box = $("#chainBox");
      if (!box) return;
      const show = box.style.display === "none";
      box.style.display = show ? "" : "none";
      tg.textContent = show ? "收起" : "展开";
    });
  }
}

/* ---------------- 系统状态 / 设置 / 技能 ---------------- */
function updateSys(data) {
  const model = data.model || {};
  $("#sysModel").textContent = (model.name || "unknown").toString().substring(0, 40);
  $("#sysCtx").textContent = (data.history_len != null ? data.history_len : "-") + " 轮";
}
async function refreshStatus() {
  const data = await api("/api/status").catch(() => null);
  if (data) updateSys(data);
}
$("#btnApplySettings").addEventListener("click", async () => {
  await api("/api/settings", { method: "POST", body: JSON.stringify({
    temperature: parseFloat($("#setTemp").value) || 0.7,
    max_tokens: parseInt($("#setMaxTokens").value, 10) || 1024,
    top_p: parseFloat($("#setTopP").value) || 0.95,
  }) });
});
$("#btnAddSkill").addEventListener("click", () => { $("#skillModal").style.display = "flex"; });
$("#btnSkillCancel").addEventListener("click", () => { $("#skillModal").style.display = "none"; });
$("#btnSkillSave").addEventListener("click", async () => {
  const body = { name: $("#skillName").value.trim(), description: $("#skillDesc").value.trim(), prompt: $("#skillPrompt").value.trim() };
  if (!body.name) { alert("请填写技能名称"); return; }
  await api("/api/skills", { method: "POST", body: JSON.stringify(body) });
  $("#skillModal").style.display = "none";
  refreshStatus();
});

/* ================= 动态能力面板（动态通用接口层 · 阶段二） =================
 * 启动即调用 /api/capabilities 自动渲染能力清单（分组/风险级/启用态）；
 * 详情走 /api/capabilities/<name>；调用走 /api/capabilities/invoke 展示统一
 * envelope；SSE 订阅 /api/capabilities/events 变更自动刷新。
 * 新增插件工具无需改前端代码即自动出现并可发起调用。
 */
let capCache = null;
function capEsc(s) { return String(s == null ? "" : s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;"); }
function capTrunc(s, n) { s = String(s == null ? "" : s); return s.length > n ? s.slice(0, n) + "…" : s; }

(function ensureCapabilityView() {
  const nav = document.getElementById("viewNav");
  if (nav && !document.querySelector('.nav-btn[data-view="capabilities"]')) {
    const b = document.createElement("button");
    b.className = "nav-btn";
    b.dataset.view = "capabilities";
    b.textContent = "能力";
    b.addEventListener("click", () => switchView("capabilities"));
    nav.appendChild(b);
  }
  const stage = document.querySelector("main.stage");
  let sec = document.getElementById("view-capabilities");
  if (!sec && stage) {
    sec = document.createElement("section");
    sec.className = "view";
    sec.id = "view-capabilities";
    sec.innerHTML =
      '<div class="cap-shell">' +
      '  <div class="cap-head"><h2>动态能力清单</h2><span class="cap-meta" id="capMeta"></span>' +
      '    <button class="btn-mini" id="btnCapRefresh">刷新</button></div>' +
      '  <div class="cap-list" id="capList"></div>' +
      '  <div class="cap-detail" id="capDetail"></div>' +
      '</div>';
    stage.appendChild(sec);
    document.getElementById("btnCapRefresh").addEventListener("click", renderCapabilities);
  }
  if (!document.getElementById("capStyle")) {
    const st = document.createElement("style");
    st.id = "capStyle";
    st.textContent =
      "#view-capabilities{padding:16px;}" +
      ".cap-head{display:flex;align-items:center;gap:10px;margin-bottom:12px;flex-wrap:wrap;}" +
      ".cap-head h2{font-size:16px;margin:0;}" +
      ".cap-meta{color:#8b96b8;font-size:12px;}" +
      ".cap-group{margin-bottom:16px;}" +
      ".cap-group-title{font-weight:600;margin-bottom:6px;color:#c9d1e8;}" +
      ".cap-item{display:flex;align-items:center;gap:8px;padding:8px 10px;border:1px solid #2a3350;border-radius:6px;margin-bottom:6px;background:#141a2b;}" +
      ".cap-item.disabled{opacity:.5;}" +
      ".cap-name{font-weight:600;min-width:120px;}" +
      ".cap-ver{color:#7d8bb3;font-size:11px;min-width:34px;}" +
      ".cap-risk{font-size:11px;padding:1px 6px;border-radius:10px;}" +
      ".cap-risk.low{background:#123c2b;color:#4ade80;}" +
      ".cap-risk.medium{background:#3a2e12;color:#fbbf24;}" +
      ".cap-risk.high{background:#3c1216;color:#f87171;}" +
      ".cap-risk.unknown{background:#2a3350;color:#cbd5e8;}" +
      ".cap-state{font-size:11px;color:#8b96b8;}" +
      ".cap-desc{flex:1;color:#aab4d0;font-size:12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}" +
      ".cap-detail{background:#101624;border:1px solid #2a3350;border-radius:8px;padding:14px;margin-top:12px;}" +
      ".cap-detail pre{background:#0b0f1a;padding:10px;border-radius:6px;overflow:auto;max-height:260px;font-size:12px;}" +
      ".cap-form{display:flex;flex-direction:column;gap:8px;margin-top:10px;}" +
      ".cap-form textarea{min-height:90px;font-family:monospace;background:#0b0f1a;color:#dbe4f7;border:1px solid #2a3350;border-radius:6px;padding:8px;}" +
      ".cap-form-row{display:flex;gap:8px;align-items:center;}" +
      ".cap-result{margin-top:10px;}" +
      ".cap-result pre{background:#0b0f1a;padding:10px;border-radius:6px;overflow:auto;max-height:320px;font-size:12px;}";
    document.head.appendChild(st);
  }
})();

async function renderCapabilities() {
  const listEl = document.getElementById("capList");
  const metaEl = document.getElementById("capMeta");
  if (!listEl) return;
  listEl.innerHTML = '<div class="cap-group-title">加载中…</div>';
  let data;
  try { data = await api("/api/capabilities"); } catch (e) {
    listEl.innerHTML = '<div class="cap-group-title">能力清单加载失败：' + capEsc(e.message || e) + "</div>";
    return;
  }
  capCache = data;
  const items = data.items || [];
  metaEl.textContent = "共 " + (data.count != null ? data.count : items.length) + " 项 · v" + (data.version || 1) +
    (data.updated_at ? " · 更新 " + data.updated_at : "");
  if (!items.length) { listEl.innerHTML = '<div class="cap-group-title">暂无能力</div>'; return; }
  const groups = {};
  items.forEach((it) => { const g = it.group || "其他"; (groups[g] = groups[g] || []).push(it); });
  listEl.innerHTML = Object.keys(groups).map((g) =>
    '<div class="cap-group"><div class="cap-group-title">' + capEsc(g) + " · " + groups[g].length + "</div>" +
    groups[g].map((it) =>
      '<div class="cap-item' + (it.enabled === false ? " disabled" : "") + '" data-name="' + capEsc(it.name) + '">' +
      '<span class="cap-name">' + capEsc(it.name) + "</span>" +
      '<span class="cap-ver">v' + capEsc(String(it.version || 1)) + "</span>" +
      '<span class="cap-risk ' + capEsc(it.risk_level || "unknown") + '">' + capEsc(it.risk_level || "unknown") + "</span>" +
      '<span class="cap-state">' + (it.enabled === false ? "停用" : "启用") + (it.readonly ? " · 只读" : "") + "</span>" +
      '<span class="cap-desc">' + capEsc(capTrunc(it.description, 70)) + "</span>" +
      '<button class="btn-mini cap-btn-detail">详情</button>' +
      '<button class="btn-mini cap-btn-invoke"' + (it.enabled === false ? " disabled" : "") + ">调用</button>" +
      "</div>").join("") + "</div>").join("");
  listEl.querySelectorAll(".cap-btn-detail").forEach((b) =>
    b.addEventListener("click", () => showCapDetail(b.closest(".cap-item").dataset.name)));
  listEl.querySelectorAll(".cap-btn-invoke").forEach((b) =>
    b.addEventListener("click", () => openCapInvoke(b.closest(".cap-item").dataset.name)));
}

async function showCapDetail(name) {
  const d = document.getElementById("capDetail");
  if (!d) return;
  d.innerHTML = '<div class="cap-group-title">加载详情…</div>';
  let cap;
  try { cap = await api("/api/capabilities/" + encodeURIComponent(name)); } catch (e) {
    d.innerHTML = '<div class="cap-group-title">详情加载失败：' + capEsc(e.message || e) + "</div>";
    return;
  }
  const params = cap.parameters || {};
  const pFields = Object.keys((params.properties || {}).properties || {}).length
    ? Object.keys(params.properties.properties)
    : Object.keys(params.properties || {});
  d.innerHTML =
    '<div class="cap-detail-inner">' +
    '<div class="cap-head"><strong>' + capEsc(cap.name) + "</strong>" +
    '<span class="cap-ver">v' + capEsc(String(cap.version || 1)) + "</span>" +
    '<span class="cap-risk ' + capEsc(cap.risk_level || "unknown") + '">' + capEsc(cap.risk_level || "unknown") + "</span>" +
    '<span class="cap-state">' + (cap.enabled === false ? "停用" : "启用") + (cap.readonly ? " · 只读" : "") + "</span>" +
    '<button class="btn-mini" id="capDetailClose">收起</button></div>' +
    '<p style="color:#aab4d0;font-size:13px;">' + capEsc(cap.description || "") + "</p>" +
    "<pre>" + capEsc(JSON.stringify(params, null, 2)) + "</pre>" +
    '<div class="cap-form"><label>调用参数 (JSON，可选)</label>' +
    '<textarea id="capInvokeArgs" placeholder=\'' + (pFields.length ? '{"' + pFields.slice(0, 4).join('":…,"') + '":…}' : "{}") + "'></textarea>" +
    '<div class="cap-form-row"><button class="btn-mini primary" id="btnCapInvokeGo">发起调用</button>' +
    '<span class="cap-meta">超时可在 options.timeout 指定</span></div>' +
    '<div class="cap-result" id="capInvokeResult"></div></div>' +
    "</div>";
  document.getElementById("capDetailClose").addEventListener("click", () => { d.innerHTML = ""; });
  document.getElementById("btnCapInvokeGo").addEventListener("click", () => invokeCapability(name));
}

function openCapInvoke(name) { showCapDetail(name); }

function invokeCapability(name) {
  const argsEl = document.getElementById("capInvokeArgs");
  const resEl = document.getElementById("capInvokeResult");
  let argumentsObj = {};
  if (argsEl && argsEl.value.trim()) {
    try { argumentsObj = JSON.parse(argsEl.value); }
    catch (e) {
      resEl.innerHTML = '<pre style="color:#f87171">参数不是合法 JSON：' + capEsc(e.message) + "</pre>";
      return;
    }
  }
  const body = {
    version: 1,
    request_id: "web-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 8),
    capability: name,
    arguments: argumentsObj,
    context: { session_id: "", origin: "web" },
    options: { timeout: 120, mode: "auto" },
  };
  resEl.innerHTML = '<span class="cap-meta">调用中…</span>';
  api("/api/capabilities/invoke", { method: "POST", body: JSON.stringify(body) })
    .then((env) => { resEl.innerHTML = "<pre>" + capEsc(JSON.stringify(env, null, 2)) + "</pre>"; })
    .catch((err) => { resEl.innerHTML = '<pre style="color:#f87171">' + capEsc(String(err && err.message || err)) + "</pre>"; });
}

function startCapabilityEvents() {
  try {
    if (!window.EventSource) return;
    const es = new EventSource("/api/capabilities/events");
    es.onmessage = () => {
      const v = document.getElementById("view-capabilities");
      if (v && v.classList.contains("active")) renderCapabilities();
    };
    es.onerror = () => { /* EventSource 断线自动重连，无需处理 */ };
  } catch (e) { /* noop */ }
}
/* ================= 动态能力面板 END ================= */

/* ---------------- 视觉感知（P1 2026-10-25：手机推帧时间线） ---------------- */
async function fetchPerception() {
  const list = $("#percepList"); if (!list) return;
  let data = null;
  try { data = await api("/api/perception/recent?limit=10"); } catch (e) {}
  if (!data || !data.ok) {
    list.innerHTML = '<li><span>最近视觉</span><span>暂无感知事件</span></li>';
    $("#percepMeta").textContent = "等待手机推帧…";
    return;
  }
  const evs = data.events || [];
  if (!evs.length) {
    list.innerHTML = '<li><span>最近视觉</span><span>暂无感知事件</span></li>';
    $("#percepMeta").textContent = "已产生 " + data.total + " 条感知事件（含静止帧过滤）";
    return;
  }
  list.innerHTML = evs.slice(0, 6).map((ev) => {
    const t = ev.ts ? new Date(ev.ts * 1000).toLocaleTimeString("zh-CN", { hour12: false }) : "--:--:--";
    const desc = (ev.description_trunc || "(无描述)").slice(0, 60);
    return `<li><span>${t}</span><span>帧 ${esc(ev.attach_name || "--")} ${esc(desc)}</span></li>`;
  }).join("");
  $("#percepMeta").textContent = "共 " + data.total + " 条事件 / 最近成功 " + data.count + " 条";
}
(function () {
  const _btnPercep = $("#btnRefreshPercep");
  if (_btnPercep) { _btnPercep.addEventListener("click", fetchPerception); }
})();

/* ---------------- 初始化 ---------------- */
renderSessions();
renderChat();
refreshStatus();
fetchOverview();
fetchPerception();
renderCapabilities();
startCapabilityEvents();
setInterval(() => { fetchOverview(); fetchPerception(); }, 3000);
// V8 第 6 项：启动即加载思维模式与思考链，并定时轮询保持实时展示
bindThinkModeUI();
fetchThinkMode();
fetchThoughtChain();
setInterval(fetchThoughtChain, 5000);
setInterval(() => { if (!mockFlag) refreshEvoAuto(); }, 10000);
function refreshEvoAuto() { document.getElementById("view-evolution").classList.contains("active") && refreshEvolution(); }

/* ================= 连续语音 + TTS 播报 + 连续拍摄（2026-10-26 桌面同步手机端能力） ================= */
/* 后端能力复用：/api/asr（faster-whisper 转写）/ /api/tts（edge-tts 合成）/
   /api/phone_frame（视觉连拍感知）——与手机端 frontend/mobile/app.js 同一套接口。 */
const voiceEls = {
  btnVoiceLoop: $("#btnVoiceLoop"),
  btnTtsToggle: $("#btnTtsToggle"),
  voiceLoopState: $("#voiceLoopState"),
  btnCamScan: $("#btnCamScan"),
  camVideo: $("#camVideo"),
};
let voiceLoopOn = false;
let ttsEnabled = true;
let ttsInterruptSeq = 0;
let curAudio = null;
let lastTtsText = "";
let vadCtx = null, vadAnalyser = null, vadStream = null, vadRaf = null, vadBuf = null;
let vadSpeechStart = 0, vadSilenceStart = 0;
let recActive = false;
let mediaRec = null, recChunks = [];
let camStream = null, camScanOn = false, camScanTimer = null, shooting = false;
const VAD_START_LEVEL = 0.05;   // 起音阈值（防噪声/呼吸误触发，与手机端同步）
const VAD_LEVEL = 0.025;        // 保持阈值
const VAD_SPEECH_MS = 200;      // 起音持续 0.2s 判定为开口（减少句首丢失）
const VAD_SILENCE_MS = 1000;    // 静音 1.0s 结束一段

function setVoiceLoopState(text) { if (voiceEls.voiceLoopState) voiceEls.voiceLoopState.textContent = text || ""; }

// ---------- TTS 播报（后端 /api/tts 合成 → 浏览器播放） ----------
function ttsStop() {
  ttsInterruptSeq++;
  if (curAudio) { try { curAudio.pause(); } catch (e) { /* noop */ } curAudio = null; }
}
function ttsPlay(text) {
  if (!ttsEnabled || !text) return;
  ttsStop();
  lastTtsText = String(text).replace(/\s+/g, "");
  const seq = ttsInterruptSeq;
  const headers = { "Content-Type": "application/json" };
  const tok = getToken();
  if (tok) headers["X-Access-Token"] = tok;
  fetch("/api/tts", { method: "POST", headers, body: JSON.stringify({ text: String(text).slice(0, 400) }) })
    .then(async (r) => {
      if (!r.ok) throw new Error("HTTP " + r.status);
      const blob = await r.blob();
      if (!blob.size) throw new Error("空音频");
      if (seq !== ttsInterruptSeq) return;
      const url = URL.createObjectURL(blob);
      const a = new Audio(url);
      curAudio = a;
      const done = () => { URL.revokeObjectURL(url); if (curAudio === a) curAudio = null; };
      a.onended = done; a.onerror = done;
      a.play().catch(done);
    }).catch((e) => { setVoiceLoopState("播报失败"); });
}
if (voiceEls.btnTtsToggle) {
  voiceEls.btnTtsToggle.addEventListener("click", () => {
    ttsEnabled = !ttsEnabled;
    voiceEls.btnTtsToggle.textContent = ttsEnabled ? "🔊 播报" : "🔇 播报关";
    if (!ttsEnabled) ttsStop();
  });
}
/* 助手回复自动播报（复用 sendMessage 末尾挂点：在回复渲染后调用） */
(function () {
  const _orig = window._ttsHook;
  window._ttsHook = (reply) => { try { ttsPlay(reply); } catch (e) { /* noop */ } };
})();

// ---------- 连续语音（VAD 自动聆听） ----------
async function startVad() {
  try {
    if (!vadStream) {
      vadStream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true }
      });
    }
    vadCtx = vadCtx || new (window.AudioContext || window.webkitAudioContext)();
    if (vadCtx.state === "suspended") { try { await vadCtx.resume(); } catch (e) { /* noop */ } }
    vadAnalyser = vadCtx.createAnalyser();
    vadAnalyser.fftSize = 1024;
    vadBuf = new Uint8Array(vadAnalyser.fftSize);
    vadCtx.createMediaStreamSource(vadStream).connect(vadAnalyser);
    vadRaf = requestAnimationFrame(vadLoop);
  } catch (e) { setVoiceLoopState("麦克风不可用：" + e.message); }
}
function stopVad() {
  if (vadRaf) { cancelAnimationFrame(vadRaf); vadRaf = null; }
  if (vadCtx && vadAnalyser) { try { vadAnalyser.disconnect(); } catch (e) { /* noop */ } vadAnalyser = null; }
  if (recActive) { stopRec(); }
}
function vadLoop() {
  if (!vadAnalyser) return;
  vadAnalyser.getByteTimeDomainData(vadBuf);
  let sum = 0;
  for (let i = 0; i < vadBuf.length; i++) { const v = (vadBuf[i] - 128) / 128; sum += v * v; }
  const rms = Math.sqrt(sum / vadBuf.length);
  const now = performance.now();
  if (recActive) {
    if (rms < VAD_LEVEL) {
      if (!vadSilenceStart) vadSilenceStart = now;
      if ((now - vadSilenceStart) >= VAD_SILENCE_MS) { stopRec(); vadSpeechStart = 0; vadSilenceStart = 0; }
    } else { vadSilenceStart = 0; }
  } else {
    if (rms > VAD_START_LEVEL) {
      if (!vadSpeechStart) vadSpeechStart = now;
      vadSilenceStart = 0;
      if ((now - vadSpeechStart) >= VAD_SPEECH_MS) {
        ttsStop();                 // TTS 播报中先打断，防回声自触发
        startRecFromVad();
        setVoiceLoopState("录音中…（静音 1s 自动识别发送）");
      }
    } else { vadSpeechStart = 0; vadSilenceStart = 0; }
  }
  vadRaf = requestAnimationFrame(vadLoop);
}
function startRecFromVad() {
  if (recActive) return;
  recChunks = [];
  try {
    mediaRec = new MediaRecorder(vadStream, { mimeType: "audio/webm" });
  } catch (e) {
    try { mediaRec = new MediaRecorder(vadStream); } catch (e2) { setVoiceLoopState("录音启动失败"); return; }
  }
  mediaRec.ondataavailable = (ev) => { if (ev.data && ev.data.size) recChunks.push(ev.data); };
  mediaRec.onstop = () => {
    const blob = new Blob(recChunks, { type: "audio/webm" });
    submitDesktopAsr(blob);
  };
  mediaRec.start();
  recActive = true;
}
function stopRec() {
  if (!recActive) return;
  recActive = false;
  try { if (mediaRec && mediaRec.state !== "inactive") mediaRec.stop(); } catch (e) { /* noop */ }
}
async function submitDesktopAsr(blob) {
  if (!blob || !blob.size) { setVoiceLoopState("未录到声音"); return; }
  setVoiceLoopState("识别中…");
  const fd = new FormData();
  fd.append("audio", blob, "rec_" + Date.now() + ".webm");
  try {
    const d = await api("/api/asr", { method: "POST", body: fd });
    if (!d.ok || !d.text) throw new Error(d.error || "未识别到有效语音");
    // 回声阻断：识别文本与最近播报文本重合 >70% 视为回声，仅回填不发送
    if (lastTtsText && textOverlapRatio(d.text, lastTtsText) > 0.7) {
      $("#userInput").value = d.text;
      setVoiceLoopState("检测到播报回声，已回填输入框");
      return;
    }
    $("#userInput").value = d.text;
    setVoiceLoopState("识别成功，自动发送");
    if (busy) { setVoiceLoopState("上一条处理中，已放入输入框"); return; }
    sendMessage();
  } catch (e) { setVoiceLoopState("语音识别失败：" + e.message); }
}
function textOverlapRatio(a, b) {
  if (!a || !b) return 0;
  const norm = (s) => String(s).replace(/\s+/g, "");
  const sa = new Set(norm(a).split(""));
  const sb = new Set(norm(b).split(""));
  if (!sb.size) return 0;
  let hit = 0;
  for (const ch of sb) if (sa.has(ch)) hit++;
  return hit / sb.size;
}
if (voiceEls.btnVoiceLoop) {
  voiceEls.btnVoiceLoop.addEventListener("click", () => {
    voiceLoopOn = !voiceLoopOn;
    if (voiceLoopOn) { startVad(); voiceEls.btnVoiceLoop.textContent = "⏹ 连续语音"; setVoiceLoopState("待命 · 连续聆听"); }
    else { stopVad(); voiceEls.btnVoiceLoop.textContent = "🎤 连续语音"; setVoiceLoopState("语音待命"); }
  });
}

// ---------- 连续拍摄（摄像头连拍 → /api/phone_frame 视觉感知） ----------
async function startCam() {
  try {
    if (!camStream) {
      camStream = await navigator.mediaDevices.getUserMedia({ video: { width: { ideal: 640 }, height: { ideal: 480 } } });
    }
    voiceEls.camVideo.srcObject = camStream;
    voiceEls.camVideo.style.display = "inline-block";
    await voiceEls.camVideo.play();
  } catch (e) { setVoiceLoopState("摄像头不可用：" + e.message); }
}
function stopCam() {
  if (camScanTimer) { clearTimeout(camScanTimer); camScanTimer = null; }
  if (camStream) { try { camStream.getTracks().forEach((t) => t.stop()); } catch (e) { /* noop */ } camStream = null; }
  voiceEls.camVideo.srcObject = null;
  voiceEls.camVideo.style.display = "none";
}
function shootFrameDesktop() {
  if (shooting || !camStream || !voiceEls.camVideo.videoWidth) return;
  shooting = true;
  const v = voiceEls.camVideo;
  const maxEdge = 640;
  const scale = Math.min(1, maxEdge / Math.max(v.videoWidth, v.videoHeight));
  const canvas = document.createElement("canvas");
  canvas.width = Math.max(1, Math.round(v.videoWidth * scale));
  canvas.height = Math.max(1, Math.round(v.videoHeight * scale));
  canvas.getContext("2d").drawImage(v, 0, 0, canvas.width, canvas.height);
  const dataUrl = canvas.toDataURL("image/jpeg", 0.62);
  const sess = curId || (curSession() && curSession().id) || "desktop";
  api("/api/phone_frame", { method: "POST", body: JSON.stringify({ image_base64: dataUrl, device_id: "desktop", session_id: sess }) })
    .then((d) => { if (!d.ok) throw new Error(d.error || "视觉识别失败"); fetchPerception(); })
    .catch((e) => { /* 连拍静默失败，不打断节奏 */ })
    .finally(() => { shooting = false; });
}
function startCamScan() {
  camScanOn = true;
  if (camScanTimer) { clearTimeout(camScanTimer); camScanTimer = null; }
  (function tick() {
    if (!camScanOn) return;
    shootFrameDesktop();
    camScanTimer = setTimeout(tick, shooting ? 1200 : 800);
  })();
}
function stopCamScan() {
  camScanOn = false;
  if (camScanTimer) { clearTimeout(camScanTimer); camScanTimer = null; }
}
if (voiceEls.btnCamScan) {
  voiceEls.btnCamScan.addEventListener("click", async () => {
    if (!camScanOn) {
      await startCam();
      startCamScan();
      voiceEls.btnCamScan.textContent = "⏹ 连续拍摄";
      setVoiceLoopState("连续拍摄中…（1-2fps 推帧）");
    } else {
      stopCamScan();
      stopCam();
      voiceEls.btnCamScan.textContent = "📷 连续拍摄";
      setVoiceLoopState("连续拍摄已停止");
    }
  });
}

/* 助手回复自动播报挂点：在 sendMessage 成功渲染 reply 后调用 _ttsHook */
(function () {
  const _origSend = sendMessage;
  window._sendMessageOrig = _origSend;
})();
