/* IRE-AGI V8 移动控制台 · 交互逻辑 */
"use strict";

const $ = (s) => document.querySelector(s);
const $$ = (s) => Array.from(document.querySelectorAll(s));

const els = {
  messages: $("#messages"),
  userInput: $("#userInput"),
  btnSend: $("#btnSend"),
  btnMic: $("#btnMic"),
  btnTts: $("#btnTts"),
  autoVoice: $("#autoVoice"),
  voiceState: $("#voiceState"),
  senseChip: $("#senseChip"),
  btnAttach: $("#btnAttach"),
  btnCam: $("#btnCam"),
  camCard: $("#camCard"),
  camVideo: $("#camVideo"),
  btnCamShoot: $("#btnCamShoot"),
  btnCamClose: $("#btnCamClose"),
  autoScan: $("#autoScan"),
  camFile: $("#camFile"),
  fileInput: $("#fileInput"),
  attachRow: $("#attachRow"),
  imgViewer: $("#imgViewer"),
  imgViewerImg: $("#imgViewerImg"),
  imgViewerClose: $("#imgViewerClose"),
  btnReset: $("#btnReset"),
  scVal: $("#scVal"),
  scState: $("#scState"),
  connInfo: $("#connInfo"),
  screenImg: $("#screenImg"),
  screenPlaceholder: $("#screenPlaceholder"),
  btnShot: $("#btnShot"),
  autoShot: $("#autoShot"),
  previewState: $("#previewState"),
  scCanvas: $("#scCanvas"),
  taskLogs: $("#taskLogs"),
  healList: $("#healList"),
  taskScMeta: $("#taskScMeta"),
  stTotal: $("#stTotal"), stTool: $("#stTool"), stFail: $("#stFail"), stSpeed: $("#stSpeed"),
  skillList: $("#skillList"),
  btnAddSkill: $("#btnAddSkill"), btnSkillSave: $("#btnSkillSave"), btnSkillCancel: $("#btnSkillCancel"),
  skillFormCard: $("#skillFormCard"),
  skName: $("#skName"), skDesc: $("#skDesc"), skPrompt: $("#skPrompt"),
  setTemp: $("#setTemp"), setMax: $("#setMax"), setTopP: $("#setTopP"),
  vTemp: $("#vTemp"), vMax: $("#vMax"), vTopP: $("#vTopP"),
  btnApplySettings: $("#btnApplySettings"),
  meModel: $("#meModel"), meLoad: $("#meLoad"), meHistory: $("#meHistory"),
  meHost: $("#meHost"), meImmune: $("#meImmune"),
  mtokenInput: $("#mtokenInput"), mtokenSave: $("#mtokenSave"),
  mtokenClear: $("#mtokenClear"), mtokenState: $("#mtokenState"),
  toast: $("#toast"),
};

let busy = false;
let pollTimer = null;
let lastShotTs = 0;
let liveActive = false;   // 直播流当前是否已连接
let liveIntent = false;   // 期望直播（失败回退单帧后仍想保持直播意图）
/* 附件（图片/文件）待发送队列 */
let pendingFiles = [];
const ATTACH_MAX = 4;
const ATTACH_MAX_BYTES = 20 * 1024 * 1024;
const LS_MSGS = "v8mobile_msgs";
const LS_SETTINGS = "v8mobile_settings";
const LS_TOKEN = "v8mobile_access_token";

/* ---------- P0-3（2026-09-19）会话标识 ----------
   移动端本地生成并持久化 session_id，随 /api/chat 上报；后端据此把远程会话
   写入远程独立记忆域并回读"本会话"历史，避免刚聊的话题被遗忘。 */
const LS_SESSION = "v8mobile_session_id";
function sessionId() {
  try {
    let sid = localStorage.getItem(LS_SESSION);
    if (!sid) {
      sid = "m" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 10);
      localStorage.setItem(LS_SESSION, sid);
    }
    return sid;
  } catch (e) {
    return "m" + Date.now().toString(36);
  }
}

/* ---------- 远程访问令牌（V8 分级放开） ---------- */
function tokenStore() {
  try { return JSON.parse(localStorage.getItem(LS_TOKEN) || "null"); }
  catch (e) { return null; }
}
function saveTokenStore(rec) {
  try { localStorage.setItem(LS_TOKEN, JSON.stringify(rec)); }
  catch (e) { /* noop */ }
}
function clearTokenStore() {
  try { localStorage.removeItem(LS_TOKEN); } catch (e) { /* noop */ }
}
function tokenStatusText() {
  const rec = tokenStore();
  if (!rec || !rec.token) return { ok: false, text: "未配置访问令牌（远程只读/对话将受限）" };
  const remain = Number(rec.expires_at || 0) * 1000 - Date.now();
  if (remain <= 0) {
    clearTokenStore();
    return { ok: false, text: "令牌已过期，请在桌面端防御面板重新生成并粘贴" };
  }
  return { ok: true, text: "已配置 · 剩余 " + Math.ceil(remain / 60000) + " 分钟" };
}
function renderTokenRow() {
  const st = tokenStatusText();
  els.mtokenState.textContent = st.text;
  els.mtokenState.className = st.ok ? "k token-ok" : "k token-warn";
  els.mtokenInput.value = "";
}

/* ---------- 工具 ---------- */
function api(path, opts) {
  const init = Object.assign({}, opts || {});
  const isForm = init.body instanceof FormData;
  if (!isForm) init.headers = Object.assign({ "Content-Type": "application/json" }, init.headers || {});
  const rec = tokenStore();
  if (rec && rec.token) {
    init.headers = Object.assign({ "X-Access-Token": rec.token }, init.headers || {});
  }
  return fetch(path, init).then(async (r) => {
    let data = {};
    try { data = await r.json(); } catch (e) { /* noop */ }
    if (!r.ok) throw new Error(data.error || ("HTTP " + r.status));
    return data;
  });
}
function esc(s) {
  return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}
/* ---------- Markdown 符号净化（界面显示层，与 tts_engine.clean_speech_text 语义一致） ----------
   去除 **加粗**、*斜体*、# 标题、`代码`、[文本](链接)、- 列表、~~删除~~、
   下划线、竖线、代码围栏等符号，仅保留有效文字，消除 AI 味。 */
function cleanMd(text) {
  if (text == null) return "";
  let s = String(text);
  s = s.replace(/```[\s\S]*?```/g, " ");                       // 代码围栏整段移除
  const lines = [];
  s.split("\n").forEach((raw) => {
    let line = raw.trim();
    if (!line) return;
    if (/^[ \t]*(?:[-*_][ \t]*){3,}$/.test(line)) return;       // 分隔线 --- / *** / ___
    line = line.replace(/<[^<>]+>/g, " ");                      // HTML 标签
    line = line.replace(/^[ \t]*#{1,6}[ \t]*/, "");             // 标题 #
    line = line.replace(/^[ \t]*(?:[-*+•]|\d{1,3}[.)])[ \t]+/, ""); // 列表标记 - / 1.
    line = line.trim();
    if (line) lines.push(line);
  });
  s = lines.length ? lines.join(" ") : s.trim();
  s = s.replace(/\[([^\[\]]+)\]\([^)]*\)/g, "$1");   // [文本](链接) → 文本
  s = s.replace(/\*\*([^*]+)\*\*/g, "$1");           // **加粗** → 加粗
  s = s.replace(/__([^_]+)__/g, "$1");               // __加粗__ → 加粗
  s = s.replace(/~~([^~]+)~~/g, "$1");               // ~~删除~~ → 删除
  s = s.replace(/\*([^*]+)\*/g, "$1");               // *斜体* → 斜体
  s = s.replace(/_([^_]+)_/g, "$1");                 // _斜体_ → 斜体
  s = s.replace(/`([^`]*)`/g, "$1");                 // `code` → code（保留内容）
  s = s.replace(/\|/g, " ");                         // 表格竖线
  s = s.replace(/[`*#~]/g, "").replace(/_/g, " ");   // 残留符号兜底
  s = s.replace(/\s+/g, " ").trim();                 // 压缩空白
  return s;
}
function toast(msg) {
  els.toast.textContent = msg;
  els.toast.classList.add("show");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => els.toast.classList.remove("show"), 2200);
}
function fmtTime(ts) {
  if (ts == null) return "";
  if (typeof ts === "string") return ts;
  const d = new Date(ts * 1000);
  return d.toTimeString().slice(0, 8);
}

/* ---------- Tab 切换 ---------- */
$$("#tabbar .tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    $$("#tabbar .tab").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    const tab = btn.dataset.tab;
    $$(".tab-page").forEach((p) => p.classList.remove("active"));
    $("#tab-" + tab).classList.add("active");
    els.composerHidden = tab !== "chat";
    document.querySelector("#composer").style.display = tab === "chat" ? "flex" : "none";
    if (tab === "tasks" || tab === "skills" || tab === "me") refreshAll();
  });
});

/* ---------- 会话：渲染与发送 ---------- */
function loadMsgs() {
  let list = [];
  try { list = JSON.parse(localStorage.getItem(LS_MSGS) || "[]"); } catch (e) { /* noop */ }
  return list;
}
function saveMsgs(list) { localStorage.setItem(LS_MSGS, JSON.stringify(list.slice(-80))); }

function renderMsg(m) {
  const wrap = document.createElement("div");
  wrap.className = "msg " + m.role;
  if (m.pending) wrap.dataset.pending = "1";
  if (m._id) wrap.dataset.uid = m._id;
  const bubble = document.createElement("div");
  bubble.className = "bubble";
  if (m.text) bubble.textContent = cleanMd(m.text);
  wrap.appendChild(bubble);
  /* 消息附件：图片缩略图可点大图 / 文件 chip 可点开（历史/上传后均可用 url 回显） */
  if (m.attachments && m.attachments.length) {
    const attBox = document.createElement("div");
    attBox.className = "msg-att-box";
    m.attachments.forEach((a, i) => {
      if (!a) return;
      const isImg = !!a.isImage;
      const src = a.url || a.localUrl || "";
      const nm = a.original || a.name || ("附件" + (i + 1));
      if (isImg && src) {
        const im = document.createElement("img");
        im.className = "msg-att-img";
        im.src = src;
        im.alt = nm;
        im.loading = "lazy";
        im.addEventListener("click", () => openImgViewer(src));
        attBox.appendChild(im);
      } else {
        const chip = document.createElement("a");
        chip.className = "msg-att-file";
        chip.href = a.url || "#";
        if (a.url) chip.target = "_blank";
        chip.rel = "noopener";
        chip.textContent = "📎 " + nm + (a.localUrl && !a.url ? "（待上传）" : "");
        attBox.appendChild(chip);
      }
    });
    wrap.appendChild(attBox);
  }
  if (m.meta) {
    const meta = document.createElement("div");
    meta.className = "meta";
    meta.textContent = m.meta;
    wrap.appendChild(meta);
  }
  if (m.tools && m.tools.length) {
    m.tools.forEach((t) => {
      const box = document.createElement("div");
      const res = typeof t.result === "string" ? t.result : JSON.stringify(t.result);
      box.className = "tool-box " + (t.status === "ok" ? "ok" : "err");
      box.textContent = "⚙ " + (t.tool || "?") + " → " + (t.status || "") +
        " (" + (t.duration_ms != null ? t.duration_ms + "ms" : "") + ")";
      const detail = document.createElement("div");
      detail.textContent = String(res || "").slice(0, 220);
      box.appendChild(detail);
      wrap.appendChild(box);
    });
  }
  if (m.note) {
    const note = document.createElement("div");
    note.className = "sys-note";
    note.textContent = cleanMd(m.note);
    wrap.appendChild(note);
  }
  els.messages.appendChild(wrap);
}
/* 会话滚动：真正的滚动容器是 #view（body 高度固定、#view overflow-y:auto），
   对 #messages 直接设 scrollTop 无效——旧实现因此出现“发消息后跳到最上面”。 */
function chatScrollEl() {
  const v = document.querySelector("#view");
  if (v && v.scrollHeight > v.clientHeight + 1) return v;
  return document.scrollingElement || document.documentElement;
}
function scrollChatToBottom(smooth) {
  try {
    const el = chatScrollEl();
    if (smooth) el.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
    else el.scrollTop = el.scrollHeight;
  } catch (e) { /* noop */ }
  // 双保险：iOS/部分 WebView 在内容高度变化的下一帧才收口，再滚一次
  requestAnimationFrame(() => {
    try {
      const el2 = chatScrollEl();
      el2.scrollTop = el2.scrollHeight;
    } catch (e) { /* noop */ }
  });
}
/* 增量追加单条消息（保留既有 DOM，避免整表清空导致滚动位置被 clamp 回顶部） */
function appendMsg(m) {
  renderMsg(m);
  scrollChatToBottom(false);
}
function removePendingMsg() {
  try {
    const node = els.messages.querySelector('[data-pending="1"]');
    if (node) node.remove();
  } catch (e) { /* noop */ }
}
function renderAllMsgs() {
  els.messages.innerHTML = "";
  loadMsgs().forEach(renderMsg);
  scrollChatToBottom(false);
}

/* ---------- 外部分享接收（Web Share Target） ---------- */
function consumeShared() {
  try {
    const raw = localStorage.getItem("v8share_pending");
    if (!raw) return;
    localStorage.removeItem("v8share_pending");
    const o = JSON.parse(raw);
    const parts = [o.title, o.text, o.url].filter(Boolean);
    if (!parts.length) return;
    els.userInput.value = parts.join("\n");
    autosize();
    els.userInput.focus();
    toast("已接收分享内容，确认后发送");
  } catch (e) { /* noop */ }
}

/* ---------- 附件（图片/文件）选择与预览 ---------- */
function isImageFile(f) {
  return f && (f.type || "").startsWith("image/");
}
function addPendingFiles(files) {
  Array.from(files || []).forEach((f) => {
    if (pendingFiles.length >= ATTACH_MAX) {
      toast("最多同时发送 " + ATTACH_MAX + " 个附件");
      return;
    }
    if (f.size > ATTACH_MAX_BYTES) {
      toast("附件「" + f.name + "」超过 20MB，已跳过");
      return;
    }
    const item = { file: f, isImage: isImageFile(f), localUrl: "" };
    if (item.isImage) {
      try { item.localUrl = URL.createObjectURL(f); } catch (e) { /* noop */ }
    }
    pendingFiles.push(item);
  });
  renderAttachRow();
}
function removePendingAt(idx) {
  const it = pendingFiles[idx];
  if (it && it.localUrl) { try { URL.revokeObjectURL(it.localUrl); } catch (e) { /* noop */ } }
  pendingFiles.splice(idx, 1);
  renderAttachRow();
}
function renderAttachRow() {
  els.attachRow.innerHTML = "";
  if (!pendingFiles.length) {
    els.attachRow.hidden = true;
    return;
  }
  els.attachRow.hidden = false;
  pendingFiles.forEach((p, idx) => {
    const chip = document.createElement("div");
    chip.className = "attach-chip";
    if (p.isImage && p.localUrl) {
      const im = document.createElement("img");
      im.className = "attach-thumb";
      im.src = p.localUrl;
      im.alt = "";
      chip.appendChild(im);
    }
    const nm = document.createElement("span");
    nm.className = "nm";
    nm.textContent = p.file.name;
    nm.title = p.file.name;
    chip.appendChild(nm);
    const rm = document.createElement("span");
    rm.className = "rm";
    rm.textContent = "×";
    rm.addEventListener("click", () => removePendingAt(idx));
    chip.appendChild(rm);
    els.attachRow.appendChild(chip);
  });
}
els.btnAttach.addEventListener("click", () => els.fileInput.click());
els.fileInput.addEventListener("change", () => {
  addPendingFiles(els.fileInput.files);
  els.fileInput.value = "";
});

/* ---------- 语音输入：录音 → ASR → 自动发送（2026-10-25 新增） ---------- */
let mediaRec = null;
let recChunks = [];
let recActive = false;
let recStream = null;
let recStreamOwned = false;   // true=手动模式自申请音轨（可停）；false=共享 VAD 音轨（录音时借用、不停）
function setMicUI(rec) {
  els.btnMic.classList.toggle("rec", rec);
  els.btnMic.setAttribute("aria-pressed", rec ? "true" : "false");
  els.btnMic.title = rec ? "录音中，点击停止" : (autoVoiceOn ? "连续聆听中（点击切手动模式）" : "语音输入（点击录音）");
}
function stopRecStream() {
  try { if (recStream && recStreamOwned) { recStream.getTracks().forEach((t) => t.stop()); } } catch (e) { /* noop */ }
  recStream = null;
  recStreamOwned = false;
}
async function startRec(sharedStream, isAuto) {
  let owned = false;
  if (sharedStream) {
    // VAD 连续聆听：复用共用音轨（MediaRecorder 与 AnalyserNode 同源），不重复申请麦克风
    recStream = sharedStream;
  } else {
    try {
      recStream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
      owned = true;
    } catch (e) {
      toast("无法访问麦克风：" + (e && e.message || e));
      return;
    }
  }
  recStreamOwned = owned;
  recChunks = [];
  const mime = (window.MediaRecorder && MediaRecorder.isTypeSupported("audio/webm;codecs=opus"))
    ? "audio/webm;codecs=opus"
    : (window.MediaRecorder && MediaRecorder.isTypeSupported("audio/mp4") ? "audio/mp4" : "");
  try {
    mediaRec = new MediaRecorder(recStream, mime ? { mimeType: mime } : undefined);
  } catch (e) {
    stopRecStream();
    if (isAuto) { toast("自动录音不可用，已切换手动模式"); setAutoVoice(false); stopVad(); return; }
    toast("当前浏览器不支持录音");
    return;
  }
  mediaRec.ondataavailable = (e) => { if (e.data && e.data.size) recChunks.push(e.data); };
  mediaRec.onstop = () => submitRecBlob(new Blob(recChunks, { type: mediaRec.mimeType || "audio/webm" }));
  mediaRec.onerror = () => { toast("录音异常，请重试"); stopRec(); };
  mediaRec.start(250);
  recActive = true;
  setMicUI(true);
  if (isAuto) {
    setVoiceState("录音中…（静音 1.0s 自动发送）", "rec");
  } else {
    toast("录音中…点击停止后自动转文字");
  }
}
function stopRec() {
  if (mediaRec && mediaRec.state !== "inactive") { try { mediaRec.stop(); } catch (e) { /* noop */ } }
  stopRecStream();
  recActive = false;
  setMicUI(false);
}
function submitRecBlob(blob) {
  if (!blob || !blob.size) { toast("未录到声音"); return; }
  toast("识别中…");
  const fd = new FormData();
  fd.append("audio", blob, "rec_" + Date.now() + ".webm");
  api("../api/asr", { method: "POST", body: fd })
    .then((d) => {
      if (!d.ok || !d.text) throw new Error(d.error || "未识别到有效语音");
      // 打断修复（2026-10-26）：识别文本与最近播报文本重合度 >70% 视为回声，
      // 仅回填输入框不自动发送，阻断 TTS 回声自我对话
      if (lastTtsText && textOverlapRatio(d.text, lastTtsText) > 0.7) {
        els.userInput.value = d.text;
        autosize();
        toast("检测到播报回声，已仅回填输入框");
        return;
      }
      els.userInput.value = d.text;
      autosize();
      if (busy) { toast("上一条消息处理中，已放入输入框"); return; }
      toast("识别成功，自动发送");
      sendMessage();
    })
    .catch((err) => toast("语音识别失败：" + err.message));
}
// 打断修复（2026-10-26）：文本重合度计算（字符级去空白），用于识别播报回声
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
els.btnMic.addEventListener("click", () => {
  if (autoVoiceOn) {
    // 连续聆听模式：点击切换为手动录音（回退）
    setAutoVoice(false);
    toast("已切换手动录音模式");
    return;
  }
  if (recActive) { stopRec(); } else { startRec(); }
});

/* ---------- 语音输出：TTS 播报（后端 /api/tts 合成 → 浏览器播放，2026-10-25 新增） ---------- */
let ttsEnabled = (function () { try { return localStorage.getItem("v8mobile_tts") !== "0"; } catch (e) { return true; } })();
let curAudio = null;
let ttsQueue = [];
let ttsPlaying = false;
let ttsInterruptSeq = 0;   // 打断修复（2026-10-26）：TTS 中断代次，fetch 完成后据此放弃过期音频
let lastTtsText = "";      // 打断修复（2026-10-26）：最近一次播报文本（回声重合度判定用）
/* 音频解锁：移动端浏览器自动播放策略需一次用户手势后才允许 AudioContext/play()（2026-10-26 修复无声） */
let audioUnlocked = false;
function unlockAudio() {
  if (audioUnlocked) return;
  try {
    const AC = window.AudioContext || window.webkitAudioContext;
    if (AC) {
      const ctx = new AC();
      ctx.resume().then(() => { audioUnlocked = true; }).catch(() => { audioUnlocked = true; });
    } else {
      audioUnlocked = true;
    }
  } catch (e) { audioUnlocked = true; }
}
document.addEventListener("pointerdown", unlockAudio, { once: true, passive: true });
document.addEventListener("touchstart", unlockAudio, { once: true, passive: true });
function setTtsUI() {
  els.btnTts.classList.toggle("on", ttsEnabled);
  els.btnTts.title = ttsEnabled ? "语音播报：开（点击关闭）" : "语音播报：关（点击开启）";
  try { localStorage.setItem("v8mobile_tts", ttsEnabled ? "1" : "0"); } catch (e) { /* noop */ }
}
function ttsStop() {
  ttsQueue = [];
  ttsInterruptSeq++;
  if (curAudio) { try { curAudio.pause(); } catch (e) { /* noop */ } curAudio = null; }
  ttsPlaying = false;
}
function ttsPlayNext() {
  if (!ttsEnabled || ttsPlaying || ttsQueue.length === 0) return;
  ttsPlaying = true;
  const seq = ttsInterruptSeq;
  const seg = ttsQueue.shift();
  const tk = tokenStore();
  const headers = { "Content-Type": "application/json" };
  if (tk && tk.token) headers["X-Access-Token"] = tk.token;
  fetch("../api/tts", {
    method: "POST",
    headers: headers,
    body: JSON.stringify({ text: seg }),
  }).then(async (r) => {
    if (!r.ok) { throw new Error("HTTP " + r.status); }
    const blob = await r.blob();
    if (!blob.size) throw new Error("空音频");
    // 打断修复（2026-10-26）：fetch 期间被 ttsStop() 打断则放弃播放，保证 ttsPlaying 状态一致
    if (seq !== ttsInterruptSeq) { ttsPlaying = false; return; }
    const url = URL.createObjectURL(blob);
    const a = new Audio(url);
    curAudio = a;
    const done = () => {
      URL.revokeObjectURL(url);
      if (curAudio === a) curAudio = null;
      ttsPlaying = false;
      if (seq === ttsInterruptSeq) setTimeout(ttsPlayNext, 120);
    };
    a.onended = done;
    a.onerror = () => { done(); };
    a.play().catch((err) => { if (ttsEnabled) toast("语音播报失败：" + err.message); done(); });
  }).catch((err) => {
    if (seq !== ttsInterruptSeq) { ttsPlaying = false; return; }
    ttsPlaying = false;
    setTimeout(ttsPlayNext, 120);
  });
}
function splitTtsSentences(text) {
  // 按句末标点切分（含英文），合并过短片段，最多 8 段（2026-10-26 延时优化：分句增量播报）
  const raw = String(text || "");
  const parts = [];
  let buf = "";
  for (const ch of raw) {
    buf += ch;
    if (/[。！？!?；;\n]/.test(ch)) { parts.push(buf); buf = ""; }
  }
  if (buf.trim()) parts.push(buf);
  const out = [];
  let tmp = "";
  for (const seg of parts) {
    const s = seg.trim();
    if (!s) continue;
    tmp += s;
    if (tmp.length >= 14 || tmp.length >= 42) { out.push(tmp); tmp = ""; }
  }
  if (tmp.trim()) out.push(tmp);
  return out.slice(0, 8);
}
function ttsSpeak(text) {
  if (!ttsEnabled) return;
  if (!audioUnlocked) { toast("点按屏幕任意位置开启语音播报"); return; }
  ttsStop();
  const clean = cleanMd(text);
  if (!clean) return;
  lastTtsText = clean;   // 打断修复（2026-10-26）：记录最近播报文本，供回声重合度判定
  ttsQueue = splitTtsSentences(clean);
  if (ttsQueue.length === 0) return;
  ttsPlayNext();
}
els.btnTts.addEventListener("click", () => { ttsEnabled = !ttsEnabled; setTtsUI(); if (!ttsEnabled) ttsStop(); });
setTtsUI();

/* ---------- 连续聆听（VAD 自动语音，2026-10-26 新增） ---------- */
let autoVoiceOn = (function () { try { return localStorage.getItem("v8mobile_autovoice") !== "0"; } catch (e) { return true; } })();
let vadCtx = null, vadAnalyser = null, vadStream = null, vadRaf = null, vadBuf = null;
let vadSpeechStart = 0, vadSilenceStart = 0;
const VAD_START_LEVEL = 0.05;    // 起音阈值：明确语音开口（0-1，防止环境噪声/呼吸声误触发）
const VAD_LEVEL = 0.025;         // 保持阈值：已起音后允许的轻微波动下限
const VAD_SPEECH_MS = 200;       // 人声持续 0.2s 判定为开始说话（原 0.3s，减少句首音节丢失）
const VAD_SILENCE_MS = 1000;     // 静音持续 1.0s 自动停止并发送（原 1.2s，减少停顿截断）
function setVoiceState(text, cls) {
  if (!els.voiceState) return;
  els.voiceState.textContent = text || "";
  els.voiceState.className = "voice-state" + (cls ? " " + cls : "");
}
function setAutoVoice(on) {
  autoVoiceOn = !!on;
  try { localStorage.setItem("v8mobile_autovoice", autoVoiceOn ? "1" : "0"); } catch (e) { /* noop */ }
  if (els.autoVoice) els.autoVoice.checked = autoVoiceOn;
  if (autoVoiceOn) { startVad(); setVoiceState("待命 · 连续聆听", "on"); }
  else { stopVad(); setVoiceState("手动", ""); }
  setMicUI(false);
}
function startVad() {
  if (vadRaf || !autoVoiceOn) return;
  if (!window.isSecureContext || !navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    toast("连续聆听需 HTTPS 与麦克风权限，已切换手动模式");
    setAutoVoice(false);
    return;
  }
  navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } })
    .then((stream) => {
      if (!autoVoiceOn) { stream.getTracks().forEach((t) => t.stop()); return; }
      vadStream = stream;
      try {
        const AC = window.AudioContext || window.webkitAudioContext;
        vadCtx = new AC();
        vadAnalyser = vadCtx.createAnalyser();
        vadAnalyser.fftSize = 1024;
        const src = vadCtx.createMediaStreamSource(stream);
        src.connect(vadAnalyser);
        if (vadCtx.state === "suspended") { vadCtx.resume().catch(() => { /* noop */ }); }
        vadBuf = new Uint8Array(vadAnalyser.fftSize);
      } catch (e) {
        if (vadStream) { vadStream.getTracks().forEach((t) => t.stop()); vadStream = null; }
        toast("连续聆听初始化失败：" + ((e && e.message) || e));
        setAutoVoice(false);
        return;
      }
      setVoiceState("待命 · 连续聆听", "on");
      vadRaf = requestAnimationFrame(vadLoop);
    })
    .catch((err) => {
      toast("连续聆听不可用（" + ((err && err.name) || err) + "），已切换手动模式");
      setAutoVoice(false);
    });
}
function stopVad() {
  if (vadRaf) { cancelAnimationFrame(vadRaf); vadRaf = null; }
  if (recActive) stopRec();
  if (vadStream) { try { vadStream.getTracks().forEach((t) => t.stop()); } catch (e) { /* noop */ } vadStream = null; }
  if (vadCtx) { try { vadCtx.close(); } catch (e) { /* noop */ } vadCtx = null; }
  vadAnalyser = null; vadBuf = null;
  vadSpeechStart = 0; vadSilenceStart = 0;
}
function vadLoop() {
  if (!vadAnalyser) return;
  vadAnalyser.getByteTimeDomainData(vadBuf);
  let sum = 0;
  for (let i = 0; i < vadBuf.length; i++) { const v = (vadBuf[i] - 128) / 128; sum += v * v; }
  const rms = Math.sqrt(sum / vadBuf.length);
  const now = performance.now();
  if (recActive) {
    // 录音保持阶段：低于保持阈值才开始静音计时，超时停录；轻微波动不中断
    if (rms < VAD_LEVEL) {
      if (!vadSilenceStart) vadSilenceStart = now;
      if ((now - vadSilenceStart) >= VAD_SILENCE_MS) {
        stopRec();
        vadSpeechStart = 0; vadSilenceStart = 0;
        setVoiceState("识别并发送…", "");
      }
    } else {
      vadSilenceStart = 0;
    }
  } else {
    // 待命阶段：仅高于起音高阈值才认定开口（噪声/呼吸声不再误触发录音）
    if (rms > VAD_START_LEVEL) {
      if (!vadSpeechStart) vadSpeechStart = now;
      vadSilenceStart = 0;
      if ((now - vadSpeechStart) >= VAD_SPEECH_MS) {
        // 打断修复（2026-10-26）：TTS 播报中检测到用户语音 → 先停播报清队列，再正常起录
        if (ttsPlaying) {
          ttsStop();
          setVoiceState("打断播报，聆听中…", "listening");
        } else {
          setVoiceState("聆听中…", "listening");
        }
        startRec(vadStream, true);
        setVoiceState("录音中…（静音 1.0s 自动发送）", "rec");
      }
    } else {
      vadSpeechStart = 0; vadSilenceStart = 0;
    }
  }
  vadRaf = requestAnimationFrame(vadLoop);
}
if (els.autoVoice) {
  els.autoVoice.addEventListener("change", (ev) => setAutoVoice(ev.target.checked));
  els.autoVoice.checked = autoVoiceOn;
}
/* 初始化：默认开启连续聆听（麦克风申请失败自动回退手动模式） */
setMicUI(false);
if (autoVoiceOn) startVad();

/* 图片大图查看 */
function openImgViewer(src) {
  els.imgViewerImg.src = src;
  els.imgViewer.hidden = false;
}
function closeImgViewer() {
  els.imgViewer.hidden = true;
  els.imgViewerImg.src = "";
}
els.imgViewerClose.addEventListener("click", closeImgViewer);
els.imgViewer.addEventListener("click", (e) => { if (e.target === els.imgViewer || e.target.classList.contains("img-viewer-mask")) closeImgViewer(); });

function sendMessage() {
  const text = els.userInput.value.trim();
  const hasAtt = pendingFiles.length > 0 || !!lastFrameAttach;
  if ((!text && !hasAtt) || busy) return;
  busy = true;
  els.btnSend.disabled = true;
  els.userInput.value = "";
  autosize();

  // ① 追加用户消息（增量渲染，不清空重建，避免滚动位置丢回顶部）
  const uid = Date.now() + "_" + Math.random().toString(36).slice(2, 8);
  const attSnap = pendingFiles.map((p) => ({
    name: p.file.name, original: p.file.name, isImage: p.isImage, localUrl: p.localUrl || "",
  }));
  if (lastFrameAttach) attSnap.push({ name: lastFrameAttach.name, original: lastFrameAttach.name, isImage: true, localUrl: lastFrameAttach.url || "" });
  const msgs = loadMsgs();
  msgs.push({ role: "user", _id: uid, text: text, meta: "", ts: Date.now(), attachments: attSnap });
  saveMsgs(msgs);
  appendMsg(msgs[msgs.length - 1]);

  // ② 追加“正在思考…”占位
  const pending = { role: "assistant", text: "正在思考…", pending: true, ts: Date.now() };
  const plist = loadMsgs(); plist.push(pending); saveMsgs(plist);
  appendMsg(pending);
  scrollChatToBottom(true);

  // ③ 保持输入框焦点：避免发送（blur）导致键盘收起、视口跳动把页面顶走
  try { els.userInput.focus({ preventScroll: true }); }
  catch (e) { try { els.userInput.focus(); } catch (e2) { /* noop */ } }

  // ④ 若带附件：先真实上传到服务端 UPLOAD_DIR，再带附件名发聊天
  const doChat = (uploaded) => {
    const attPayload = (uploaded || []).map((u) => ({ name: u.name, url: u.url, original: u.original || u.name }));
    if (lastFrameAttach) attPayload.push({ name: lastFrameAttach.name, url: lastFrameAttach.url, original: lastFrameAttach.name });
    api("../api/chat", { method: "POST", body: JSON.stringify({ message: text, attachments: attPayload, session_id: sessionId(), brief: 1 }) })
      .then((data) => {
        const list = loadMsgs().filter((m) => !m.pending);
        const meta = "S_c " + (data.sc != null ? Number(data.sc).toFixed(4) : "--") +
          (data.duration_s != null ? " · " + data.duration_s + "s" : "") +
          (data.tokens_per_second != null ? " · " + data.tokens_per_second.toFixed(1) + " t/s" : "");
        let note = "";
        if (data.immune_blocked) note = "免疫层拦截：输入被判定为注入尝试，本轮未执行";
        if (data.selfcheck_active) note = "高熵自检已激活：本轮为强制自检响应";
        list.push({
          role: "assistant", text: data.reply || "(无返回内容)",
          meta: meta, note: note,
          tools: data.tool_logs || [],
        });
        saveMsgs(list);
        removePendingMsg();
        appendMsg(list[list.length - 1]);
        scrollChatToBottom(true);
        refreshStatus(true);
        ttsSpeak(data.reply);
        lastFrameAttach = null;   // 帧已随消息发送，清空待发帧
        showSenseChip(false);
      })
      .catch((err) => {
        const list = loadMsgs().filter((m) => !m.pending);
        list.push({ role: "assistant", text: "请求失败：" + err.message, meta: "" });
        saveMsgs(list);
        removePendingMsg();
        appendMsg(list[list.length - 1]);
        scrollChatToBottom(true);
      })
      .finally(() => { busy = false; els.btnSend.disabled = false; });
  };
  /* 仅待发帧（后端已落盘 UPLOAD_DIR）→ 不再走 /api/upload，直接带附件名发聊天 */
  if (pendingFiles.length === 0) { doChat([]); return; }
  const fd = new FormData();
  pendingFiles.forEach((p) => fd.append("files", p.file, p.file.name));
  api("../api/upload", { method: "POST", body: fd })
    .then((d) => {
      if (!d.ok || !d.files || !d.files.length) throw new Error((d.error || "上传失败"));
      const up = d.files;
      /* 将用户消息中的附件替换为服务端真实 url，供历史刷新后回显 */
      try {
        const mlist = loadMsgs();
        const m = mlist.find((x) => x._id === uid);
        if (m) {
          const byName = {};
          up.forEach((u) => { byName[u.original || u.name] = u; });
          m.attachments = (m.attachments || []).map((a) => {
            const u = byName[a.original] || byName[a.name];
            return u ? { name: u.name, original: u.original || u.name, isImage: a.isImage, url: u.url } : a;
          });
          saveMsgs(mlist);
          /* 更新已渲染 DOM 中图片缩略图 src 为服务端地址 */
          try {
            const wrap = els.messages.querySelector('.msg.user [data-uid="' + uid + '"]');
            if (wrap) {
              wrap.querySelectorAll("img.msg-att-img").forEach((im) => {
                const nm = im.alt;
                const u = byName[nm];
                if (u && u.url) im.src = u.url;
              });
            }
          } catch (e2) { /* noop */ }
        }
      } catch (e3) { /* noop */ }
      doChat(up);
    })
    .catch((err) => {
      const list = loadMsgs().filter((m) => !m.pending);
      list.push({ role: "assistant", text: "附件上传失败：" + err.message + "（已取消发送）", meta: "" });
      saveMsgs(list);
      removePendingMsg();
      appendMsg(list[list.length - 1]);
      scrollChatToBottom(true);
      busy = false; els.btnSend.disabled = false;
    })
    .finally(() => {
      pendingFiles.forEach((p) => { if (p.localUrl) { try { URL.revokeObjectURL(p.localUrl); } catch (e) { /* noop */ } } });
      pendingFiles = [];
      renderAttachRow();
    });
}
els.btnSend.addEventListener("click", sendMessage);
els.userInput.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); sendMessage(); }
});
els.userInput.addEventListener("input", autosize);
function autosize() {
  els.userInput.style.height = "auto";
  els.userInput.style.height = Math.min(els.userInput.scrollHeight, 110) + "px";
}

/* ---------- 拍照推帧（P0 手机摄像头视觉：video 取流 → /api/phone_frame → 描述回显；自动连拍动态感知） ---------- */
let lastFrameAttach = null;   // 待随下一条消息发送的摄像头帧附件（后端已落盘 UPLOAD_DIR）
let camActive = false;
let camStream = null;
const AUTO_SCAN_MIN_MS = 500;    // P1 帧率上限 2fps
const AUTO_SCAN_MAX_MS = 1000;   // P1 帧率下限 1fps（默认），省带宽/显存
const AUTO_SCAN_STEP_MS = 100;   // 空闲时逐拍提速步进
let autoScanMs = AUTO_SCAN_MAX_MS;  // 当前节流间隔（1-2fps 动态调整）
let autoScanTimer = null;
let autoScanActive = false;
let shooting = false;         // 截帧/识别进行中标记（防重入）

// P1 轻量筛帧：32x24 降采样灰度，帧差/亮度低于阈值判定为静止无效帧，不发大模型
let _lastGrayFrame = null;
let _lastBright = null;
function smallGrayFromCanvas(canvas) {
  const c2 = document.createElement("canvas");
  c2.width = 32; c2.height = 24;
  const ctx = c2.getContext("2d");
  ctx.drawImage(canvas, 0, 0, 32, 24);
  const img = ctx.getImageData(0, 0, 32, 24).data;
  const g = new Array(32 * 24);
  for (let i = 0; i < g.length; i++) {
    g[i] = img[i * 4] * 0.299 + img[i * 4 + 1] * 0.587 + img[i * 4 + 2] * 0.114;
  }
  return g;
}
function isStaticFrame(gray) {
  if (!_lastGrayFrame) {
    _lastGrayFrame = gray;
    _lastBright = gray.reduce((a, b) => a + b, 0) / gray.length;
    return false;               // 首帧不拦截
  }
  let diff = 0, b = 0;
  for (let i = 0; i < gray.length; i++) { diff += Math.abs(gray[i] - _lastGrayFrame[i]); b += gray[i]; }
  diff /= gray.length; b /= gray.length;
  const bdiff = Math.abs(b - _lastBright);
  _lastGrayFrame = gray;
  _lastBright = b;
  return diff < 12.0 && bdiff < 3.0;   // 与服务端阈值一致（双保险）
}

function appendVisionMsg(text, attachments) {
  const msgs = loadMsgs();
  msgs.push({ role: "assistant", text: text, meta: "vision", ts: Date.now(), attachments: attachments || [] });
  saveMsgs(msgs);
  appendMsg(msgs[msgs.length - 1]);
  scrollChatToBottom(true);
}
/* 视觉感知状态条：画面感知中（轻量提示，非独立消息） */
function showSenseChip(v) {
  if (els.senseChip) els.senseChip.hidden = !v;
}

function startCam() {
  if (camActive) return;
  // 非安全上下文（HTTP + 非 localhost）或缺少 getUserMedia 时：降级为系统相机拍照
  if (!window.isSecureContext || !navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    toast("非 HTTPS 环境，已切换系统相机拍照模式");
    if (els.camFile) { els.camFile.click(); }
    return;
  }
  navigator.mediaDevices.getUserMedia({ video: { facingMode: "environment" }, audio: false })
    .then((stream) => {
      camStream = stream;
      camActive = true;
      els.camVideo.srcObject = stream;
      els.camCard.hidden = false;
      try { els.camVideo.play(); } catch (e) { /* noop */ }
      // 开关已勾选（如曾开启自动连拍后重新进入取景）则恢复连拍
      if (els.autoScan && els.autoScan.checked) {
        autoScanActive = true;
        startAutoScan();
      }
    })
    .catch((err) => {
      camActive = false;
      toast("摄像头开启失败：" + ((err && err.name) || err));
    });
}

function stopCam() {
  stopAutoScan();
  camActive = false;
  if (camStream) {
    camStream.getTracks().forEach((t) => t.stop());
    camStream = null;
  }
  els.camVideo.srcObject = null;
  els.camCard.hidden = true;
}

// 自动连拍（P1 帧率节流）：1-2fps 动态调度；拍帧中/上传中自动降频，空闲逐拍提速
function startAutoScan() {
  if (autoScanTimer) { clearTimeout(autoScanTimer); autoScanTimer = null; }
  autoScanTimer = setTimeout(() => {
    if (camActive && autoScanActive) {
      if (shooting) {
        // 上一拍仍在识别/上传 → 降频到 1fps，避免积压
        autoScanMs = AUTO_SCAN_MAX_MS;
      } else if (busy || ttsPlaying) {
        // 打断修复（2026-10-26）：对话处理中/TTS 播报中暂停推帧并降频，
        // 避免感知阻塞与播报回声干扰录音
        autoScanMs = AUTO_SCAN_MAX_MS;
      } else {
        shootFrame(true);   // true=连拍模式：截帧后先轻量筛帧，静止帧不发大模型
        if (autoScanMs > AUTO_SCAN_MIN_MS) {
          autoScanMs = Math.max(AUTO_SCAN_MIN_MS, autoScanMs - AUTO_SCAN_STEP_MS);
        }
      }
    }
    if (autoScanActive) { startAutoScan(); }   // 链式调度，间隔可动态调整
  }, autoScanMs);
}

function stopAutoScan() {
  if (autoScanTimer) { clearTimeout(autoScanTimer); autoScanTimer = null; }
  autoScanActive = false;
}

// 公共发送：dataURL 帧 → /api/phone_frame → 描述回显；截帧拍照与系统相机降级共用
function sendFrameBase64(dataUrl) {
  els.btnCamShoot.disabled = true;
  // P2（2026-10-26）：多设备接入——每台手机以本地 session_id 作为
  // device_id + session_id 上报，服务端帧 ID（attach_name）、感知事件与
  // 熵流均按设备/会话归属，2 台手机并发推帧互不干扰。
  api("../api/phone_frame", {
    method: "POST",
    body: JSON.stringify({
      image_base64: dataUrl,
      device_id: sessionId(),
      session_id: sessionId()
    })
  })
    .then((d) => {
      if (!d.ok) throw new Error(d.error || "视觉识别失败");
      lastFrameAttach = { name: d.attach_name, url: d.url };
      // 视觉感知融入对话：不再追加独立"[视觉感知]"消息，静默作为附加上下文，
      // 随下一条用户消息经 lastFrameAttach 发送；顶部状态条提示"画面感知中"
      showSenseChip(true);
      toast("识别完成 " + d.elapsed_ms + "ms");
    })
    .catch((err) => {
      lastFrameAttach = null;
      // P2（2026-10-26）：离线兜底链路——推帧/视觉链路不可用（断网/弱网/
      // 视觉模型未加载）时，引导用户用手机本地 MiniCPM-V（Ollama Android /
      // llama.cpp 端侧引擎）识别画面，再把识别文本作为普通消息发送，
      // 复用 /api/chat 文本链路完成视觉问答（不依赖电脑端视觉模型）。
      if (isOfflineError(err)) {
        appendVisionMsg("[离线兜底] 推帧链路不可用：请用手机本地 MiniCPM-V 识别画面，" +
          "把识别结果作为文本消息发出，电脑主模型仍可基于文本继续问答（离线文本链路不受视觉模型影响）",
          []);
        toast("离线：请端侧识别后发文本");
      } else {
        appendVisionMsg("[视觉感知失败] " + err.message, []);
        toast("视觉感知失败");
      }
    })
    .finally(() => {
      els.btnCamShoot.disabled = false;
      shooting = false;
      // 自动连拍开启时保留实时预览流，仅手动/降级拍照后关闭
      if (!autoScanActive) { stopCam(); }
    });
}

/* P2（2026-10-26）：断网/弱网错误识别——用于触发端侧离线兜底提示 */
function isOfflineError(err) {
  const m = String((err && err.message) || "");
  return /Failed to fetch|NetworkError|network|ECONN|fetch|网络|断网|离线/i.test(m);
}

function shootFrame(filterStatic) {
  if (shooting) { return; }                 // 防重入
  if (!camActive || !els.camVideo.videoWidth) { toast("摄像头尚未就绪"); return; }
  shooting = true;
  const w = els.camVideo.videoWidth, h = els.camVideo.videoHeight;
  // 连拍流畅化：最大长边 640px 等比缩放后再编码，避免原始 1080p+ 分辨率产生数 MB 级 base64 payload
  const maxEdge = 640;
  const scale = Math.min(1, maxEdge / Math.max(w, h));
  const cw = Math.max(1, Math.round(w * scale)), ch = Math.max(1, Math.round(h * scale));
  const canvas = document.createElement("canvas");
  canvas.width = cw; canvas.height = ch;
  canvas.getContext("2d").drawImage(els.camVideo, 0, 0, cw, ch);
  // P1 轻量筛帧：连拍模式先做帧差/亮度检测，静止帧直接跳过（不发大模型）
  if (filterStatic && isStaticFrame(smallGrayFromCanvas(canvas))) {
    shooting = false;
    return;                                  // 静默过滤，不打断连拍节奏
  }
  let dataUrl;
  try { dataUrl = canvas.toDataURL("image/jpeg", 0.62); }
  catch (e) { shooting = false; toast("截帧失败：" + e.message); return; }
  sendFrameBase64(dataUrl);
}

els.btnCam.addEventListener("click", startCam);
els.btnCamShoot.addEventListener("click", () => shootFrame(false));
els.btnCamClose.addEventListener("click", stopCam);

// 自动连拍开关：勾选且在取景中 → 开启连拍；取消 → 停止
els.autoScan.addEventListener("change", (ev) => {
  if (ev.target.checked) {
    autoScanActive = true;
    if (camActive) { startAutoScan(); }
  } else {
    stopAutoScan();
  }
});

// 系统相机降级：选择图片后经 FileReader 转 dataURL 走同一发送链路
els.camFile.addEventListener("change", (ev) => {
  const file = ev.target.files && ev.target.files[0];
  if (!file) { els.camFile.value = ""; return; }
  const reader = new FileReader();
  reader.onload = () => { sendFrameBase64(String(reader.result)); };
  reader.onerror = () => { toast("读取照片失败"); };
  reader.readAsDataURL(file);
  els.camFile.value = "";
});

/* ---------- 桌面实时画面（MJPEG 直播直连） ---------- */
function liveStreamUrl() {
  const rec = tokenStore();
  if (!rec || !rec.token) return null;
  return "../api/screenshot/mjpeg?w=1000&fps=4&q=58&token=" + encodeURIComponent(rec.token);
}
function liveUI(text) {
  els.previewState.textContent = text || (liveActive ? "直播中" : "已停止");
}
function startLive() {
  const url = liveStreamUrl();
  if (!url) { stopLive(); fetchShot(); return false; }   // 无令牌：回退单帧以给出明确错误提示
  els.autoShot.checked = true;                            // “实时直连”开关与直播状态对齐
  if (liveActive) return true;
  liveActive = true;
  liveIntent = true;
  els.btnShot.disabled = false;
  els.screenPlaceholder.hidden = false;
  els.screenPlaceholder.textContent = "正在连接直播画面…";
  els.screenImg.hidden = true;
  els.screenImg.onload = () => {                          // 首帧到达即视为直播连通
    if (!liveActive) return;
    els.screenImg.hidden = false;
    els.screenPlaceholder.hidden = true;
    liveUI("直播中");
  };
  els.screenImg.onerror = () => {
    if (!liveActive) return;
    liveActive = false;
    liveUI("直播失败");
    fetchShot();                                          // 不支持 MJPEG 的 WebView 自动回退单帧
  };
  els.screenImg.src = url;
  return true;
}
function stopLive() {
  liveIntent = false;
  if (!liveActive) return;
  liveActive = false;
  els.screenImg.onerror = null;
  els.screenImg.src = "";
  liveUI("已停止");
}
function fetchShot() {   // 单帧截图：手动刷新 / 无令牌 / 直播失败兜底
  const ts = Date.now();
  els.btnShot.disabled = true;
  els.screenPlaceholder.hidden = false;
  els.screenPlaceholder.textContent = "截图中…";
  api("../api/screenshot?w=1100&_=" + ts)
    .then((d) => {
      if (!d.ok) throw new Error(d.error || "截图失败");
      lastShotTs = d.ts || 0;
      els.screenImg.onload = null;
      els.screenImg.src = d.image;
      els.screenImg.hidden = false;
      els.screenPlaceholder.hidden = true;
      liveUI("单帧 · " + fmtTime(lastShotTs));
    })
    .catch((err) => {
      els.screenPlaceholder.hidden = false;
      els.screenPlaceholder.textContent = "画面不可用：" + err.message;
      els.screenImg.hidden = true;
    })
    .finally(() => { els.btnShot.disabled = false; });
}
els.btnShot.addEventListener("click", () => {
  if (els.autoShot.checked || liveIntent) startLive(); else fetchShot();
});
els.autoShot.addEventListener("change", () => {
  if (els.autoShot.checked) startLive(); else stopLive();
});
$("#previewToggle").addEventListener("click", () => {
  const body = $("#previewBody");
  body.hidden = !body.hidden;
  els.previewToggle._h = !body.hidden;
  if (!body.hidden) {
    if (els.autoShot.checked || liveIntent || !els.screenImg.src) startLive();
    else fetchShot();
  } else {
    stopLive();   // 折叠预览即断流，避免后台空转采屏
  }
});
/* 切后台自动停流，回前台且开关开启时自动恢复 */
document.addEventListener("visibilitychange", () => {
  const body = $("#previewBody");
  if (document.hidden) stopLive();
  else if (!body.hidden && els.autoShot.checked) startLive();
});

/* ---------- 状态 / 任务页 ---------- */
function setScPill(sc, state) {
  sc = Number(sc || 0);
  els.scVal.textContent = sc.toFixed(4);
  els.scState.textContent = state || "UNKNOWN";
  els.scState.className = "sc-state " + (state || "UNKNOWN");
}
function drawScTrend(hist) {
  const c = els.scCanvas, ctx = c.getContext("2d");
  const W = c.width = c.clientWidth * 2, H = c.height = 90 * 2;
  ctx.clearRect(0, 0, W, H);
  if (!hist || !hist.length) {
    ctx.fillStyle = "#8b96b8"; ctx.font = "22px sans-serif";
    ctx.fillText("暂无数据", W / 2 - 60, H / 2 + 8);
    return;
  }
  const vals = hist.map((h) => Math.min(1, Math.max(0, Number(h.sc) || 0)));
  const min = Math.min(...vals), max = Math.max(...vals);
  const pad = 10, top = 8, bot = 24;
  const px = (i) => pad + (i / (vals.length - 1 || 1)) * (W - pad * 2);
  const py = (v) => top + (1 - (v - min) / (max - min || 1)) * (H - top - bot);
  const lastState = hist[hist.length - 1].state || "";
  const col = { ZEN: "#5ad1ff", STABLE: "#2ecc9a", AGITATED: "#ffb84d", CRITICAL: "#ff6b81" }[lastState] || "#00e5ff";
  ctx.strokeStyle = col; ctx.lineWidth = 5; ctx.lineJoin = "round"; ctx.lineCap = "round";
  ctx.beginPath();
  vals.forEach((v, i) => (i ? ctx.lineTo(px(i), py(v)) : ctx.moveTo(px(i), py(v))));
  ctx.stroke();
  ctx.fillStyle = col;
  ctx.beginPath(); ctx.arc(px(vals.length - 1), py(vals[vals.length - 1]), 6, 0, 7);
  ctx.fill();
  ctx.fillStyle = "#8b96b8"; ctx.font = "22px sans-serif";
  ctx.fillText(min.toFixed(3), 4, H - 4);
  ctx.fillText(max.toFixed(3), W - 92, 30);
  ctx.fillText("← 近 " + hist.length + " 轮", W - 230, H - 4);
  els.taskScMeta.textContent = "最新 " + (hist[hist.length - 1].ts || "");
}
function renderTasks(data) {
  const logs = data.tool_logs || [];
  els.taskLogs.innerHTML = "";
  if (!logs.length) {
    els.taskLogs.innerHTML = '<li class="empty">暂无工具调用</li>';
  } else {
    logs.slice(0, 20).forEach((t) => {
      const li = document.createElement("li");
      li.className = "log-" + (t.status === "ok" ? "ok" : "err");
      const args = t.arguments != null ? JSON.stringify(t.arguments).slice(0, 40) : "";
      li.innerHTML = '<span><span class="log-tool">' + esc(t.tool || "?") + "</span>" +
        (args ? " <span style='color:#8b96b8'>" + esc(args) + "</span>" : "") + "</span>" +
        '<span class="v">' + (t.status || "") + " · " + (t.duration_ms != null ? t.duration_ms + "ms" : "") +
        '<span class="log-time">' + fmtTime(t.ts) + "</span></span>";
      els.taskLogs.appendChild(li);
    });
  }
  const h = data.healer || {};
  els.stTotal.textContent = h.total_calls != null ? h.total_calls : "--";
  els.stTool.textContent = h.tool_calls != null ? h.tool_calls : "--";
  const fail = [h.failures, h.tool_failures, h.retries].filter((v) => v != null).join("/");
  els.stFail.textContent = fail || "--";
  els.stSpeed.textContent = h.avg_speed_tps != null ? h.avg_speed_tps : "--";
  els.healList.innerHTML = "";
  const rows = [
    ["最后动作", h.last_action || "--"],
    ["平均延迟", (h.avg_latency_s != null ? h.avg_latency_s + " s" : "--")],
    ["降级次数", h.degradations != null ? h.degradations : "--"],
  ];
  const imm = data.immune || {};
  if (imm.enabled !== undefined) rows.push(["免疫层", imm.enabled ? "开启 (strict_by_state)" : "关闭"]);
  rows.forEach(([k, v]) => {
    const li = document.createElement("li");
    li.innerHTML = '<span class="k">' + esc(k) + '</span><span class="v">' + esc(v) + "</span>";
    els.healList.appendChild(li);
  });
  drawScTrend(data.entropy_history || []);
}

/* ---------- 技能页 ---------- */
function renderSkills(skills) {
  els.skillList.innerHTML = "";
  if (!skills || !skills.length) {
    els.skillList.innerHTML = '<li class="empty">暂无技能</li>';
    return;
  }
  skills.forEach((s) => {
    const li = document.createElement("li");
    li.style.flexDirection = "column"; li.style.alignItems = "stretch"; li.style.gap = "4px";
    const top = document.createElement("div");
    top.style.display = "flex"; top.style.justifyContent = "space-between"; top.style.alignItems = "center";
    const name = document.createElement("span");
    name.innerHTML = '<span class="log-tool">' + esc(s.name) + "</span> · " +
      (s.score != null ? Number(s.score).toFixed(2) : "");
    const del = document.createElement("button");
    del.className = "btn small"; del.textContent = "删除";
    markCapDisabled(del, !writeOpsAllowed);
  del.addEventListener("click", () => deleteSkill(s.name));
    top.appendChild(name); top.appendChild(del);
    const desc = document.createElement("div");
    desc.className = "k"; desc.style.fontSize = "12px";
    desc.textContent = s.description || "";
    li.appendChild(top); li.appendChild(desc);
    els.skillList.appendChild(li);
  });
}
/* ---------- P2（2026-09-19）端能力探测：不可用写操作置灰并提示 ---------- */
let writeOpsAllowed = true;
const CAP_TIP = "仅桌面端可操作";
(function injectCapStyle() {
  const st = document.createElement("style");
  st.textContent = ".cap-disabled{opacity:.45 !important;filter:grayscale(1);cursor:not-allowed !important;}";
  document.head.appendChild(st);
})();
function markCapDisabled(el, disabled) {
  if (!el) return;
  if (disabled) el.classList.add("cap-disabled");
  else el.classList.remove("cap-disabled");
  el.setAttribute("aria-disabled", disabled ? "true" : "false");
  el.title = disabled ? CAP_TIP : "";
}
function applyCapabilities(cap) {
  // 保留既有 write_ops_allowed 置灰逻辑，并兼容阶段一后 /api/capabilities
  // 的 is_local 布尔位（is_local=false 同样置灰写操作，行为向后兼容）
  const allowed = !(cap && (cap.write_ops_allowed === false || cap.is_local === false));
  writeOpsAllowed = allowed;
  markCapDisabled(els.btnApplySettings, !allowed);
  markCapDisabled(els.btnReset, !allowed);
  markCapDisabled(els.btnAddSkill, !allowed);
  markCapDisabled(els.btnSkillSave, !allowed);
  $$("#skillList .btn").forEach((b) => markCapDisabled(b, !allowed));
}
function capGuard() {
  if (writeOpsAllowed) return true;
  toast(CAP_TIP);
  return false;
}
let lastCapSig = null;
function loadCapabilities() {
  api("../api/capabilities")
    .then((cap) => { applyCapabilities(cap); mobCapCache = cap; })
    .catch(() => { /* 探测失败：保持原可点行为，由服务端 403 兜底 */ });
}
function loadCapabilitiesLight() {
  // [P0-DYNSYNC 2026-10-25] 定时增量：轮询轻量指纹（version/updated_at），
  // 变化才全量重拉 /api/capabilities，避免每次 10s 轮询整页抖动
  api("../api/capabilities/poll")
    .then((p) => {
      const sig = (p.version || 0) + "@" + (p.updated_at || "");
      if (sig === lastCapSig && mobCapCache) return;
      lastCapSig = sig;
      api("../api/capabilities")
        .then((cap) => {
          applyCapabilities(cap);
          mobCapCache = cap;
          const pt = document.getElementById("tab-capabilities");
          if (pt && pt.classList.contains("active")) renderMobCapabilities();
        })
        .catch(() => {});
    })
    .catch(() => { /* poll 不可用：保持现状，由 SSE/进入 Tab 兜底 */ });
}

function deleteSkill(name) {
  if (!capGuard()) return;
  if (!confirm("确认删除技能「" + name + "」？")) return;
  api("../api/skills/" + encodeURIComponent(name), { method: "DELETE" })
    .then(() => { toast("已删除"); refreshAll(); })
    .catch((err) => toast(err.message));
}
els.btnAddSkill.addEventListener("click", () => {
  if (!capGuard()) return;
  els.skillFormCard.hidden = !els.skillFormCard.hidden;
  if (!els.skillFormCard.hidden) els.skName.focus();
});
els.btnSkillCancel.addEventListener("click", () => { els.skillFormCard.hidden = true; });
els.btnSkillSave.addEventListener("click", () => {
  if (!capGuard()) return;
  const name = els.skName.value.trim();
  const desc = els.skDesc.value.trim();
  const prompt = els.skPrompt.value.trim();
  if (!name || !prompt) { toast("名称与提示词必填"); return; }
  api("../api/skills", { method: "POST", body: JSON.stringify({ name, description: desc, prompt }) })
    .then(() => { toast("技能已保存"); els.skillFormCard.hidden = true; els.skName.value = ""; els.skDesc.value = ""; els.skPrompt.value = ""; refreshAll(); })
    .catch((err) => toast(err.message));
});

/* ---------- 我的页 / 设置 ---------- */
function fillSettings(s) {
  if (!s) return;
  if (s.temperature !== undefined) { els.setTemp.value = s.temperature; els.vTemp.textContent = s.temperature; }
  if (s.max_tokens !== undefined) { els.setMax.value = s.max_tokens; els.vMax.textContent = s.max_tokens; }
  if (s.top_p !== undefined) { els.setTopP.value = s.top_p; els.vTopP.textContent = s.top_p; }
  try { localStorage.setItem(LS_SETTINGS, JSON.stringify(s)); } catch (e) { /* noop */ }
}
els.setTemp.addEventListener("input", () => { els.vTemp.textContent = els.setTemp.value; });
els.setMax.addEventListener("input", () => { els.vMax.textContent = els.setMax.value; });
els.setTopP.addEventListener("input", () => { els.vTopP.textContent = els.setTopP.value; });
els.btnApplySettings.addEventListener("click", () => {
  if (!capGuard()) return;
  const body = { temperature: parseFloat(els.setTemp.value), max_tokens: parseInt(els.setMax.value, 10), top_p: parseFloat(els.setTopP.value) };
  api("../api/settings", { method: "POST", body: JSON.stringify(body) })
    .then((d) => { toast("参数已应用"); if (d.settings) fillSettings(d.settings); })
    .catch((err) => toast(err.message));
});
els.btnReset.addEventListener("click", () => {
  if (!capGuard()) return;
  if (!confirm("确认清空桌面端会话上下文？")) return;
  api("../api/reset", { method: "POST", body: "{}" })
    .then(() => { toast("已清空"); })
    .catch((err) => toast(err.message));
});

/* ---------- 远程访问令牌（我的页） ---------- */
els.mtokenSave.addEventListener("click", () => {
  const tk = (els.mtokenInput.value || "").trim();
  if (!tk) { toast("请先粘贴桌面端生成的访问令牌"); return; }
  if (!/^(ire8_|\d{4,6})$/.test(tk)) { toast("令牌格式不正确（应为 4 位数字或 ire8_ 开头）"); return; }
  // 先用本地过期时间粗略登记；若被服务端拒绝则 403 提示重试
  const expires_at = Math.floor(Date.now() / 1000) + 30 * 60;
  saveTokenStore({ token: tk, expires_at, saved_at: Date.now() });
  api("../api/status", { method: "GET" })
    .then(() => { toast("令牌已保存"); renderTokenRow(); refreshStatus(false); startLive(); })
    .catch((err) => {
      clearTokenStore();
      toast("令牌无效或已过期：" + err.message);
      renderTokenRow();
    });
});
els.mtokenClear.addEventListener("click", () => {
  if (!confirm("移除本地保存的访问令牌？")) return;
  clearTokenStore();
  stopLive();
  renderTokenRow();
  toast("已清除");
});

/* 从 URL 导入令牌（/mobile/?token=ire8_...），便于手机浏览器打开即配 */
(function importTokenFromUrl() {
  try {
    const p = new URLSearchParams(location.search);
    const tk = (p.get("token") || "").trim();
    if (!tk) return;
    saveTokenStore({ token: tk, expires_at: Math.floor(Date.now() / 1000) + 30 * 60, saved_at: Date.now() });
    history.replaceState(null, "", location.pathname);
    toast("已导入远程访问令牌");
    fetchShot();
  } catch (e) { /* noop */ }
})();

/* ---------- P3（2026-10-26）隐私开关：服务端视觉接收控制 ----------
   进入「我的」页同步服务端状态；切换即 POST /api/privacy/vision。
   关闭后服务端拒绝推帧（403 vision_disabled），帧数据 24h 自动清理。 */
function syncVisionRecv() {
  if (!els.visionRecv) return;
  api("../api/privacy/vision", { method: "GET" })
    .then((d) => {
      if (d && typeof d.enabled === "boolean") {
        els.visionRecv.checked = d.enabled;
      }
    })
    .catch(() => { /* 弱网下保持本地值，不打扰用户 */ });
}
if (els.visionRecv) {
  els.visionRecv.addEventListener("change", () => {
    const enabled = els.visionRecv.checked;
    api("../api/privacy/vision", { method: "POST", body: JSON.stringify({ enabled }) })
      .then((d) => {
        toast(d.message || (enabled ? "已开启服务端视觉接收" : "已关闭服务端视觉接收"));
        els.visionRecv.checked = !!(d && d.enabled);
      })
      .catch((err) => {
        els.visionRecv.checked = !enabled;
        toast("切换失败：" + err.message);
      });
  });
}

/* ================= 动态能力面板（动态通用接口层 · 阶段二） =================
 * 移动端能力面板自动渲染：注入「能力」Tab，启动进入即调用 ../api/capabilities，
 * 按分组/风险级/启用态渲染清单；详情走 ../api/capabilities/<name>；调用走
 * ../api/capabilities/invoke 展示统一 envelope；SSE 订阅 ../api/capabilities/events
 * 变更自动刷新。写操作（非只读能力）仍受 capGuard/is_local 置灰保护。
 */
let mobCapCache = null;
function mobTrunc(s, n) { s = String(s == null ? "" : s); return s.length > n ? s.slice(0, n) + "…" : s; }

(function ensureMobCapTab() {
  const tb = document.getElementById("tabbar");
  const main = document.querySelector("main");
  if (!tb || !main || document.querySelector('#tabbar .tab[data-tab="capabilities"]')) return;
  const btn = document.createElement("button");
  btn.className = "tab";
  btn.dataset.tab = "capabilities";
  btn.textContent = "能力";
  btn.addEventListener("click", () => {
    $$("#tabbar .tab").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    $$(".tab-page").forEach((p) => p.classList.remove("active"));
    $("#tab-capabilities").classList.add("active");
    document.querySelector("#composer").style.display = "none";
    renderMobCapabilities();
  });
  tb.appendChild(btn);
  const sec = document.createElement("section");
  sec.className = "tab-page";
  sec.id = "tab-capabilities";
  sec.innerHTML =
    '<div class="card">' +
    '<div class="card-head"><span class="card-title">动态能力清单</span>' +
    '<span id="mobCapMeta" style="font-size:11px;color:#8b96b8;"></span></div>' +
    '<ul class="kv-list" id="mobCapList"></ul>' +
    '<div id="mobCapDetail" style="margin-top:8px;"></div>' +
    "</div>";
  main.appendChild(sec);
})();

async function renderMobCapabilities() {
  const listEl = document.getElementById("mobCapList");
  const metaEl = document.getElementById("mobCapMeta");
  if (!listEl) return;
  listEl.innerHTML = '<li class="k">加载中…</li>';
  let data;
  try { data = await api("../api/capabilities"); } catch (e) {
    listEl.innerHTML = '<li class="k">加载失败：' + esc(e.message || e) + "</li>";
    return;
  }
  mobCapCache = data;
  const items = data.items || [];
  metaEl.textContent = "共 " + (data.count != null ? data.count : items.length) + " 项 · v" + (data.version || 1) +
    " · sync " + ((data.dynsync && data.dynsync.last_run_at) ? String(data.dynsync.last_run_at).slice(11, 19) : "--");
  if (!items.length) { listEl.innerHTML = '<li class="k">暂无能力</li>'; return; }
  const groups = {};
  items.forEach((it) => { const g = it.group || "其他"; (groups[g] = groups[g] || []).push(it); });
  listEl.innerHTML = Object.keys(groups).map((g) =>
    '<li class="k" style="font-weight:600;color:#c9d1e8;">' + esc(g) + " · " + groups[g].length + "</li>" +
    groups[g].map((it) => {
      const _rblk = (data.is_local === false && it.remote_invokable === false);
      return '<li class="k cap-mob-item" style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;' +
      (it.enabled === false ? "opacity:.5;" : "") + '">' +
      "<b>" + esc(it.name) + "</b>" +
      '<span style="font-size:11px;color:#8b96b8;">v' + esc(String(it.version || 1)) + "</span>" +
      '<span class="cap-risk ' + esc(it.risk_level || "unknown") + '" style="font-size:11px;padding:0 6px;border-radius:8px;background:#2a3350;color:#cbd5e8;">' +
      esc(it.risk_level || "unknown") + "</span>" +
      '<span style="font-size:11px;color:#8b96b8;">' + (it.enabled === false ? "停用" : "启用") +
      (it.readonly ? " · 只读" : "") +
      (data.is_local === false ? (it.remote_invokable ? " · 远程可调" : " · 远程受限") : "") + "</span>" +
      '<div style="flex:1 1 100%;font-size:12px;color:#aab4d0;">' + esc(mobTrunc(it.description, 60)) + "</div>" +
      '<button class="btn small cap-mob-detail" data-name="' + esc(it.name) + '">详情</button>' +
      '<button class="btn small primary cap-mob-invoke" data-name="' + esc(it.name) + '"' +
      (it.enabled === false || _rblk ? " disabled" : "") + ">" + (_rblk ? "远程受限" : "调用") + "</button>" +
      "</li>";
    }).join("") + "</li>").join("");
  listEl.querySelectorAll(".cap-mob-detail").forEach((b) =>
    b.addEventListener("click", () => mobCapDetail(b.dataset.name)));
  listEl.querySelectorAll(".cap-mob-invoke").forEach((b) =>
    b.addEventListener("click", () => mobCapInvoke(b.dataset.name)));
}

async function mobCapDetail(name) {
  const d = document.getElementById("mobCapDetail");
  if (!d) return;
  d.innerHTML = '<div style="color:#8b96b8;">加载详情…</div>';
  let cap;
  try { cap = await api("../api/capabilities/" + encodeURIComponent(name)); } catch (e) {
    d.innerHTML = '<div style="color:#f87171;">详情加载失败</div>';
    return;
  }
  d.innerHTML =
    '<div style="border-top:1px solid #2a3350;padding-top:8px;">' +
    "<b>" + esc(cap.name) + "</b> v" + esc(String(cap.version || 1)) + " · " + esc(cap.risk_level || "unknown") +
    " · " + (cap.enabled === false ? "停用" : "启用") + (cap.readonly ? " · 只读" : "") + "<br>" +
    '<span style="color:#aab4d0;font-size:12px;">' + esc(cap.description || "") + "</span><br>" +
    "<pre style=\"background:#0b0f1a;color:#dbe4f7;padding:8px;border-radius:6px;font-size:11px;overflow:auto;\">" +
    esc(JSON.stringify(cap.parameters || {}, null, 2)) + "</pre>" +
    '<div style="display:flex;gap:8px;align-items:center;margin-top:6px;">' +
    '<input id="mobCapInvokeArgs" placeholder="参数 JSON（可选）" style="flex:1;background:#0b0f1a;color:#dbe4f7;border:1px solid #2a3350;border-radius:6px;padding:6px;">' +
    '<button class="btn small primary" id="mobCapInvokeGo">调用</button></div>' +
    '<div id="mobCapInvokeResult" style="margin-top:6px;"></div>' +
    "</div>";
  document.getElementById("mobCapInvokeGo").addEventListener("click", () => mobCapInvoke(name));
}

function mobCapInvoke(name) {
  const item = (mobCapCache && mobCapCache.items || []).find((it) => it.name === name);
  // [P0-DYNSYNC 2026-10-25] 远程白名单守卫：远程来源且能力不在白名单（写/系统能力）直接拦截
  if (item && mobCapCache && mobCapCache.is_local === false && item.remote_invokable === false) {
    toast("该能力远程受限（不在远程白名单，写/系统能力不可调用）");
    return;
  }
  // 写操作保护：非只读能力且当前不允许写操作时，置灰逻辑拦截（is_local/write_ops_allowed 兼容）
  if (item && !item.readonly && !capGuard()) return;
  const argsEl = document.getElementById("mobCapInvokeArgs");
  const resEl = document.getElementById("mobCapInvokeResult");
  let argumentsObj = {};
  if (argsEl && argsEl.value.trim()) {
    try { argumentsObj = JSON.parse(argsEl.value); }
    catch (e) {
      resEl.innerHTML = '<span style="color:#f87171;font-size:12px;">参数不是合法 JSON</span>';
      return;
    }
  }
  const body = {
    version: 1,
    request_id: "mob-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 8),
    capability: name,
    arguments: argumentsObj,
    context: { session_id: "", origin: "mobile" },
    options: { timeout: 120, mode: "auto" },
  };
  resEl.innerHTML = '<span style="color:#8b96b8;font-size:12px;">调用中…</span>';
  api("../api/capabilities/invoke", { method: "POST", body: JSON.stringify(body) })
    .then((env) => {
      resEl.innerHTML = "<pre style=\"background:#0b0f1a;color:#dbe4f7;padding:8px;border-radius:6px;font-size:11px;overflow:auto;\">" +
        esc(JSON.stringify(env, null, 2)) + "</pre>";
    })
    .catch((err) => {
      resEl.innerHTML = '<span style="color:#f87171;font-size:12px;">' + esc(String(err && err.message || err)) + "</span>";
    });
}

function startMobCapEvents() {
  try {
    if (!window.EventSource) return;
    // [P0-DYNSYNC 2026-10-25] SSE 放开：持令牌远程也可订阅（token 显式携带，
    // 避免 Remote-* 头/ Cookie 在 PWA 跨源场景丢失）；仍失败时退回轮询兜底。
    const es = new EventSource("../api/capabilities/events?token=" + encodeURIComponent(localStorage.getItem("mob_token") || ""));
    es.onmessage = () => {
      const p = document.getElementById("tab-capabilities");
      if (p && p.classList.contains("active")) renderMobCapabilities();
    };
    es.onerror = () => { /* EventSource 断线自动重连 */ };
  } catch (e) { /* noop */ }
}
startMobCapEvents();
/* P3（2026-10-26）：启动时同步服务端视觉接收开关状态 */
syncVisionRecv();
/* ================= 动态能力面板 END ================= */

/* ---------- 汇总刷新 ---------- */
let lastData = null;
function refreshStatus(light) {
  if (!light) loadCapabilities(); else loadCapabilitiesLight();
  api("../api/mobile_status")
    .then((data) => {
      lastData = data;
      els.connInfo.textContent = (data.model && data.model.name) ? (data.model.loaded ? "模型已加载 · " + data.model.name : "模型加载中…") : "连接正常";
      setScPill(data.sc, data.entropy_state);
      renderTasks(data);
      renderSkills(data.skills);
      fillSettings(data.settings);
      const m = data.model || {};
      els.meModel.textContent = m.loaded ? (m.name || "unknown") : (m.load_error || "加载中…");
      els.meLoad.textContent = m.load_duration_s != null ? m.load_duration_s + " s" : "--";
      els.meHistory.textContent = data.history_len != null ? data.history_len + " 条" : "--";
      els.meHost.textContent = location.host;
      const imm = data.immune || {};
      els.meImmune.textContent = imm.enabled === undefined ? "--" : (imm.enabled ? "开启" : "关闭");
      // 若服务端返回真实过期时间，同步本地令牌记录（避免本地硬编码 30 分钟与服务端不一致）
      if (data.token_expires_at) {
        const rec = tokenStore();
        if (rec && rec.token) {
          rec.expires_at = Number(data.token_expires_at) || rec.expires_at;
          saveTokenStore(rec);
        }
      }
      renderTokenRow();
      if (!light) refreshAll();
    })
    .catch((err) => {
      const msg = err.message || "";
      if (/令牌|access/i.test(msg)) {
        els.connInfo.textContent = "需有效访问令牌（请到「我的」页粘贴）";
        els.mtokenState.textContent = "访问被拒绝：" + msg;
        els.mtokenState.className = "k token-warn";
      } else {
        els.connInfo.textContent = "连接异常：" + msg;
      }
      els.scState.className = "sc-state UNKNOWN";
      els.scState.textContent = "OFF";
    });
}
function refreshAll() {
  if (!lastData) { refreshStatus(false); return; }
  renderTasks(lastData);
  renderSkills(lastData.skills);
}
refreshStatus(false);

/* 轮询状态：进入聊天自动轻刷新，保持 S_c 角标新鲜（10s） */
pollTimer = setInterval(() => refreshStatus(true), 10000);

/* 初始渲染历史消息 */
renderAllMsgs();
autosize();
consumeShared();

/* 远程控制必须联网：彻底退役 Service Worker，避免旧缓存壳导致界面/脚本版本错位。
   每次打开主动注销所有已注册 SW 并清空全部缓存；本文件不再注册新 SW。 */
if ("serviceWorker" in navigator) {
  navigator.serviceWorker.getRegistrations().then(function (rs) {
    rs.forEach(function (r) { r.unregister(); });
  }).catch(function () {});
}
if (window.caches && caches.keys) {
  caches.keys().then(function (ks) {
    return Promise.all(ks.map(function (k) { return caches.delete(k); }));
  }).catch(function () {});
}

/* 页面就绪且已有令牌时自动开启直播直连（延迟等待 URL 令牌导入/状态刷新完成）；
   无令牌时不请求——由 URL ?token= 导入或「我的」页手动保存后触发。 */
(function autoShotOnLoad() {
  try {
    const rec = tokenStore();
    if (!rec || !rec.token) return;
    setTimeout(function () {
      els.screenPlaceholder.textContent = "正在连接直播画面…";
      startLive();
    }, 300);
  } catch (e) { /* noop */ }
})();
