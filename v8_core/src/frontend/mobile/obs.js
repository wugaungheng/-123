/* [P1-1 2026-11-06] 移动端观测四本账面板（独立脚本，不改动既有 app.js）。
 *
 * 目的：手机端此前看不到 sc_live 曲线、bias、决策分支、RSI 事件、变体评估，
 * 只能靠电脑端 grep 日志。本脚本订阅 /api/obs/stream（SSE）并在「我的」页渲染。
 *
 * 约束：
 *  - 独立作用域，不依赖 app.js 内部函数；令牌从同一 localStorage 键读取。
 *  - 服务不可达时只显示"离线"，不抛错、不阻塞页面。
 */
(function () {
  "use strict";

  var LS_TOKEN = "v8mobile_access_token";

  function token() {
    try {
      var rec = JSON.parse(localStorage.getItem(LS_TOKEN) || "null");
      return (rec && rec.token) || "";
    } catch (e) { return ""; }
  }
  function $(id) { return document.getElementById(id); }
  function txt(id, v) { var el = $(id); if (el) el.textContent = (v === null || v === undefined || v === "") ? "--" : String(v); }

  function setLive(ok, msg) {
    var el = $("obsLive");
    if (!el) return;
    el.textContent = msg;
    el.style.color = ok ? "#34d399" : "#fbbf24";
  }

  function renderSpark(series) {
    var box = $("obsSpark");
    if (!box) return;
    var vals = (series || []).map(function (r) { return Number(r.sc) || 0; }).slice(-30);
    if (!vals.length) { box.innerHTML = ""; return; }
    var maxv = Math.max.apply(null, vals.concat([0.01]));
    box.innerHTML = vals.map(function (v) {
      var h = Math.max(2, Math.round((v / maxv) * 30));
      var col = v >= 0.6 ? "#f87171" : v >= 0.3 ? "#fbbf24" : "#38bdf8";
      return '<span style="flex:1;height:' + h + 'px;background:' + col +
             ';border-radius:1px;opacity:0.9"></span>';
    }).join("");
  }

  function render(data) {
    if (!data) return;
    var sc = data.sc || {};
    var latest = sc.latest || {};
    var bias = sc.bias || {};
    var dec = data.decision || {};
    var rsi = data.rsi || {};
    var variant = data.variant || {};

    txt("obsSc", (latest.sc === undefined ? "--" : Number(latest.sc).toFixed(4)) +
        (latest.state ? " · " + latest.state : ""));
    txt("obsBias", (bias.bias === undefined ? "--" : "×" + bias.bias) +
        (bias.branch ? " · " + bias.branch : ""));
    txt("obsSupply", (bias.supply_class || latest.supply_class || "--") +
        (bias.stale ? " · 陈旧降权" : ""));
    var bc = dec.branch_counts || {};
    var bcTxt = Object.keys(bc).sort(function (a, b) { return bc[b] - bc[a]; })
      .slice(0, 4).map(function (k) { return k + ":" + bc[k]; }).join(" / ");
    txt("obsBranch", bcTxt || "--");
    var lastDec = (dec.recent || []).slice(-1)[0] || {};
    txt("obsPool", (lastDec.pool_base || lastDec.pool_scaled)
        ? (lastDec.pool_base + "→" + lastDec.pool_scaled + " (bias " + (lastDec.bias || "-") + ")")
        : "--");
    var rsiAge = ((rsi.events_file || {}).age_s);
    var varAge = ((variant.file || {}).age_s);
    txt("obsRsi", (rsi.events || []).length + " 条" +
        (rsiAge !== undefined && rsiAge !== null ? " · " + Math.round(rsiAge) + "s前" : "") +
        " / " + ((variant.file || {}).exists ? Math.round(varAge || 0) + "s前" : "缺失"));

    renderSpark(sc.series);
    var ts = (sc.file || {}).age_s;
    setLive(true, "实时 · sc_live " + (ts === undefined || ts === null ? "?" : Math.round(ts) + "s前"));
  }

  function fetchSnapshot() {
    var tk = token();
    var headers = tk ? { "X-Access-Token": tk } : {};
    return fetch("../api/obs/snapshot", { headers: headers, cache: "no-store" })
      .then(function (r) { return r.ok ? r.json() : Promise.reject(new Error("HTTP " + r.status)); })
      .then(function (j) { if (j && j.ok) { render(j.data); return true; } return false; })
      .catch(function (e) { setLive(false, "离线：" + e.message); return false; });
  }

  function subscribe() {
    if (!window.EventSource) return;
    var tk = token();
    var url = "../api/obs/stream?interval=5" + (tk ? "&token=" + encodeURIComponent(tk) : "");
    try {
      var es = new EventSource(url);
      es.onmessage = function (ev) {
        try {
          var p = JSON.parse(ev.data);
          if (p && p.event === "obs" && p.data) render(p.data);
        } catch (e) { /* noop */ }
      };
      es.onerror = function () { /* EventSource 自动重连，保持静默 */ };
    } catch (e) { /* noop */ }
  }

  function init() {
    var btn = $("obsRefresh");
    if (btn) btn.addEventListener("click", fetchSnapshot);
    if (!token()) {
      setLive(false, "需先配置访问令牌");
    }
    fetchSnapshot();
    subscribe();
    // 兜底轮询：SSE 被代理截断时仍能更新（30s，不打扰）
    setInterval(fetchSnapshot, 30000);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
