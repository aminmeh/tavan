/* fund_monitor — single-page app. Vanilla JS, no build step, no external assets.
 * Every value from the server is escaped (esc) or set via textContent. */
(function () {
  "use strict";

  // ---------------------------------------------------------------- helpers
  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));
  const esc = (v) => String(v === null || v === undefined ? "" : v)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  const isNum = (n) => n !== null && n !== undefined && n !== "" && !Number.isNaN(Number(n));
  const fa = (n, d) => (isNum(n) ? Number(n).toLocaleString("fa-IR", {
    minimumFractionDigits: d || 0, maximumFractionDigits: d || 0 }) : "—");
  const pct = (n, d) => (isNum(n) ? (Number(n) > 0 ? "+" : "") + fa(n, d === undefined ? 2 : d) + "٪" : "—");
  const cls = (n) => (!isNum(n) ? "" : Number(n) > 0 ? "pos" : Number(n) < 0 ? "neg" : "");
  const toman = (rial) => (isNum(rial) ? fa(Number(rial) / 10) : "—");
  const BAND = 6.1; // ±6 % daily limit (+ rounding)
  const REGIME = { trending: "روندی", ranging: "نوسانی", neutral: "بینابین" };

  function verdictBadge(v) {
    const t = v || "نامشخص";
    const k = /فروش|خروج/.test(t) ? "neg" : /خرید|ورود/.test(t) ? "pos" : "neu";
    return `<span class="badge ${k}">${esc(t)}</span>`;
  }
  // instrumentState.cEtaval other than "A " = not tradable (halted / restricted).
  function haltedBadge(ts) {
    if (!ts || ts.tradable !== false) return "";
    return ` <span class="badge neg" title="${esc(ts.state_code || "")}">متوقف: ${esc(ts.state_title || "غیرمجاز")}</span>`;
  }
  function hEven(h) {
    if (!isNum(h) || !Number(h)) return "";
    const s = String(Math.trunc(Number(h))).padStart(6, "0");
    return `${s.slice(0, 2)}:${s.slice(2, 4)}`;
  }
  function changeCell(n) {
    if (!isNum(n)) return "—";
    if (Math.abs(Number(n)) > BAND) return `<span class="badge warn" title="بیرون از دامنهٔ مجاز؛ دادهٔ قدیمی یا نادرست">نامعتبر</span>`;
    return `<span class="${cls(n)}">${pct(n)}</span>`;
  }
  const store = {
    get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch (e) { /* private mode */ } },
  };
  function cookie(name) {
    const m = document.cookie.match(new RegExp("(?:^|; )" + name + "=([^;]*)"));
    return m ? decodeURIComponent(m[1]) : null;
  }

  async function api(path, opts) {
    const o = Object.assign({}, opts || {});
    o.headers = Object.assign({}, o.headers || {});
    const csrf = cookie("csrf_token");
    if (csrf) o.headers["X-CSRF-Token"] = csrf;
    const token = store.get("web_token");
    if (token) o.headers["X-Web-Token"] = token;
    if (o.json !== undefined) {
      o.headers["Content-Type"] = "application/json";
      o.body = JSON.stringify(o.json);
      delete o.json;
    }
    let res = await fetch(path, o);
    if (res.status === 401) {
      const t = window.prompt("این رابط با توکن محافظت می‌شود. WEB_TOKEN را وارد کنید:");
      if (t) { store.set("web_token", t); return api(path, opts); }
    }
    if (res.status === 403 && !(opts && opts._retried)) {
      // CSRF cookie may be new: retry once with the fresh cookie.
      return api(path, Object.assign({}, opts, { _retried: true }));
    }
    const text = await res.text();
    let data = null;
    try { data = text ? JSON.parse(text) : null; } catch (e) { data = text; }
    if (!res.ok) {
      const detail = data && data.detail ? (typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail)) : res.statusText;
      const err = new Error(detail || ("HTTP " + res.status));
      err.status = res.status;
      throw err;
    }
    return data;
  }
  const post = (p, body) => api(p, { method: "POST", json: body === undefined ? {} : body });

  function toast(msg, kind) {
    const el = document.createElement("div");
    el.className = "toast " + (kind || "");
    el.textContent = msg;
    $("#toasts").appendChild(el);
    setTimeout(() => el.remove(), kind === "err" ? 7000 : 4000);
  }
  async function busy(btn, fn) {
    const label = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = `<span class="spinner"></span> ${label}`;
    try { return await fn(); } catch (e) { toast("خطا: " + e.message, "err"); return null; }
    finally { btn.disabled = false; btn.innerHTML = label; }
  }
  function setMsg(el, text, kind) { el.textContent = text || ""; el.className = "msg " + (kind || ""); }
  function kpi(k, v, s, vcls) {
    return `<div class="kpi"><div class="k">${esc(k)}</div><div class="v ${vcls || ""}">${v}</div>${s ? `<div class="s">${s}</div>` : ""}</div>`;
  }
  function empty(cols, text) { return `<tr><td colspan="${cols}" class="empty">${esc(text)}</td></tr>`; }
  function parseJSON(s, fallback) { try { return s ? JSON.parse(s) : fallback; } catch (e) { return fallback; } }
  // Server timestamps are UTC (or carry their own offset): show Tehran time, Jalali date.
  const TEHRAN_FMT = (() => {
    try {
      return new Intl.DateTimeFormat("fa-IR-u-ca-persian", {
        timeZone: "Asia/Tehran", year: "numeric", month: "2-digit", day: "2-digit",
        hour: "2-digit", minute: "2-digit", hour12: false,
      });
    } catch (e) { return null; }
  })();
  function shortTs(ts) {
    if (!ts) return "—";
    const d = new Date(ts);
    if (TEHRAN_FMT && !Number.isNaN(d.getTime())) return TEHRAN_FMT.format(d);
    return String(ts).replace("T", " ").slice(0, 16);
  }
  function formData(form) {
    const out = {};
    new FormData(form).forEach((v, k) => { out[k] = typeof v === "string" ? v.trim() : v; });
    return out;
  }
  function numOrNull(v) {
    if (v === undefined || v === null || v === "") return null;
    const n = Number(String(v).replace(/[٬,]/g, "").replace(/[۰-۹]/g, (d) => "۰۱۲۳۴۵۶۷۸۹".indexOf(d)));
    return Number.isNaN(n) ? null : n;
  }

  // ---------------------------------------------------------------- router
  const TITLES = {
    dashboard: "داشبورد روزانه", live: "تابلوی زنده", fund: "جزئیات و تحلیل هوش مصنوعی",
    flow: "جریان پول و هشدارها", trading: "معامله آزمایشی", skills: "مهارت‌ها",
    funds: "مدیریت صندوق‌ها", ai: "تنظیمات هوش مصنوعی", system: "وضعیت سیستم",
  };
  const loaders = {};
  const state = { funds: [], fund: null, chart: null, sort: { key: null, dir: 1 }, live: { paused: false, es: null, timer: null, last: {} } };

  function route() {
    const raw = decodeURIComponent((location.hash || "#dashboard").slice(1));
    const [tab, arg] = raw.split("/");
    const name = TITLES[tab] ? tab : "dashboard";
    $$(".tab").forEach((s) => { s.hidden = s.id !== "tab-" + name; });
    $$("#nav a").forEach((a) => a.classList.toggle("active", a.dataset.tab === name));
    $("#pageTitle").textContent = TITLES[name];
    $("#sidebar").classList.remove("open");
    if (name !== "live") stopLive();
    if (loaders[name]) loaders[name](arg);
  }
  window.addEventListener("hashchange", route);

  // ---------------------------------------------------------------- shared
  async function loadFunds(force) {
    if (!state.funds.length || force) state.funds = await api("/api/funds");
    return state.funds;
  }
  function fillFundSelect(sel, current) {
    sel.innerHTML = state.funds.map((f) => `<option value="${esc(f.symbol)}">${esc(f.label)}</option>`).join("");
    if (current) sel.value = current;
  }
  async function loadHeader() {
    try {
      const meta = await api("/api/meta");
      $("#todayChip").textContent = meta.today_jalali || "—";
    } catch (e) { /* header is optional */ }
    try {
      const live = await api("/api/live");
      setMarketChip(live.market_state);
    } catch (e) { setMarketChip(null); }
  }
  function setMarketChip(s) {
    const map = { open: ["باز", "ok"], pre_open: ["پیش‌گشایش", ""], after_close: ["بسته", "bad"], closed: ["بسته", "bad"] };
    const [t, k] = map[s] || ["نامشخص", ""];
    const chip = $("#marketChip");
    chip.textContent = "بازار: " + t;
    chip.className = "chip " + k;
  }

  // ---------------------------------------------------------------- dashboard
  loaders.dashboard = async function () {
    try {
      const funds = await loadFunds(true);
      renderDashKpis(funds);
      renderDashTable();
    } catch (e) {
      $("#dashTable tbody").innerHTML = empty(11, "خطا: " + e.message);
    }
  };
  function renderDashKpis(funds) {
    const buys = funds.filter((f) => /خرید/.test(f.verdict || "")).length;
    const sells = funds.filter((f) => /فروش/.test(f.verdict || "")).length;
    const changes = funds.map((f) => f.daily_change_pct).filter(isNum);
    const avg = changes.length ? changes.reduce((a, b) => a + Number(b), 0) / changes.length : null;
    const last = funds.map((f) => f.last_date_jalali).filter(Boolean).sort().pop();
    const stale = funds.filter((f) => f.stale).length;
    $("#dashKpis").innerHTML =
      kpi("صندوق‌ها", fa(funds.length)) +
      kpi("میانگین تغییر روز", pct(avg), null, cls(avg)) +
      kpi("سیگنال خرید / فروش", `<span class="pos">${fa(buys)}</span> / <span class="neg">${fa(sells)}</span>`) +
      kpi("آخرین روز داده", esc(last || "—"), stale ? `${fa(stale)} صندوق داده قدیمی` : "داده‌ها تازه است");
  }
  function renderDashTable() {
    const q = ($("#dashFilter").value || "").trim();
    let rows = state.funds.filter((f) => !q || (f.label || "").includes(q) || (f.symbol || "").includes(q));
    const { key, dir } = state.sort;
    if (key) rows = rows.slice().sort((a, b) => {
      const x = a[key], y = b[key];
      if (isNum(x) && isNum(y)) return (Number(x) - Number(y)) * dir;
      return String(x || "").localeCompare(String(y || ""), "fa") * dir;
    });
    const tbody = $("#dashTable tbody");
    if (!rows.length) { tbody.innerHTML = empty(11, "داده‌ای نیست. «به‌روزرسانی داده‌ها» را بزنید."); return; }
    tbody.innerHTML = rows.map((f, i) => {
      const flow = f.flow || {};
      const reg = f.regime || {};
      const alerts = (f.active_alerts || []).length;
      return `<tr class="click" data-symbol="${esc(f.symbol)}">
        <td><b>${esc(f.label)}</b>${haltedBadge(f.trading_state)}${f.stale ? ' <span class="badge warn">قدیمی</span>' : ""}</td>
        <td>${fa(f.last_price)}</td>
        <td>${changeCell(f.daily_change_pct)}</td>
        <td class="${cls(f.pct_change)}">${pct(f.pct_change)}</td>
        <td><canvas class="spark" data-i="${i}"></canvas></td>
        <td>${pct(f.bubble_pct)} <span class="muted small">${esc(f.bubble_label || "")}</span></td>
        <td>${flow.available ? verdictBadge(flow.label || flow.verdict) : '<span class="muted">—</span>'}</td>
        <td>${reg.regime ? `<span class="badge ${reg.regime === "trending" ? "acc" : "neu"}">${esc(REGIME[reg.regime] || reg.regime)}</span>` : "—"}</td>
        <td>${fa(f.score, 1)}</td>
        <td>${verdictBadge(f.verdict)}</td>
        <td>${alerts ? `<span class="badge warn">${fa(alerts)}</span>` : '<span class="muted">—</span>'}</td>
      </tr>`;
    }).join("");
    $$("canvas.spark", tbody).forEach((c) => {
      const f = rows[Number(c.dataset.i)];
      if (window.drawSparkline) drawSparkline(c, f.sparkline || [], Number(f.pct_change) >= 0 ? "#22c55e" : "#ef4444");
    });
    $$("tr.click", tbody).forEach((tr) => tr.addEventListener("click", () => { location.hash = "#fund/" + encodeURIComponent(tr.dataset.symbol); }));
  }
  $$("#dashTable th[data-sort]").forEach((th) => th.addEventListener("click", () => {
    const k = th.dataset.sort;
    state.sort = { key: k, dir: state.sort.key === k ? -state.sort.dir : -1 };
    renderDashTable();
  }));
  $("#dashFilter").addEventListener("input", renderDashTable);
  $("#refreshDataBtn").addEventListener("click", (ev) => busy(ev.currentTarget, async () => {
    await post("/api/refresh");
    const status = $("#refreshStatus");
    status.innerHTML = '<span class="spinner"></span> در حال دریافت داده از TSETMC…';
    for (let i = 0; i < 300; i++) {
      await new Promise((r) => setTimeout(r, 2000));
      const s = await api("/api/refresh/status");
      if (!s.running) {
        status.textContent = s.ok ? "به‌روزرسانی انجام شد." : "به‌روزرسانی ناموفق: " + (s.error || "نامشخص");
        toast(status.textContent, s.ok ? "ok" : "err");
        break;
      }
    }
    await loaders.dashboard();
  }));

  // ---------------------------------------------------------------- live
  loaders.live = async function () {
    try {
      const s = await api("/api/live/settings");
      $("#liveInterval").value = s.interval_minutes;
    } catch (e) { /* settings optional */ }
    try { renderLive(await api("/api/live")); } catch (e) { $("#liveTable tbody").innerHTML = empty(14, "خطا: " + e.message); }
    startLive();
  };
  function startLive() {
    stopLive();
    if (state.live.paused) return;
    const conn = $("#liveConn");
    if (window.EventSource && !store.get("web_token")) {
      const es = new EventSource("/api/live/stream");
      es.onopen = () => { state.live.connected = true; };
      es.onmessage = (ev) => { try { renderLive(JSON.parse(ev.data)); } catch (e) { /* ignore */ } };
      es.onerror = () => { conn.textContent = "قطع — به‌روزرسانی دوره‌ای"; conn.className = "chip bad"; es.close(); state.live.es = null; poll(); };
      state.live.es = es;
    } else { poll(); }
  }
  function poll() {
    clearInterval(state.live.timer);
    state.live.timer = setInterval(async () => {
      try { renderLive(await api("/api/live")); } catch (e) { /* keep polling */ }
    }, 15000);
  }
  function stopLive() {
    if (state.live.es) { state.live.es.close(); state.live.es = null; }
    clearInterval(state.live.timer);
  }
  function renderLive(d) {
    if (!d) return;
    setMarketChip(d.market_state);
    // "زنده" only while the market is open; otherwise the board shows closing data.
    const conn = $("#liveConn");
    if (!state.live.paused) {
      if (d.board_kind === "live") { conn.textContent = "زنده"; conn.className = "chip ok"; }
      else { conn.textContent = "پایانی"; conn.className = "chip"; }
    }
    $("#liveMeta").innerHTML = `بارگذاری: <bdi dir="ltr">${esc(d.ts_jalali || "—")}</bdi> · بازه: ${fa(d.interval)} دقیقه` +
      (d.board_kind === "live" ? "" : " · بازار بسته است؛ قیمت‌ها پایانی رسمی (pClosing) هستند");
    const rows = d.rows || [];
    const tbody = $("#liveTable tbody");
    const so = d.selloff || {};
    const banner = $("#selloffBanner");
    banner.hidden = !so.show;
    banner.innerHTML = so.show ? `ریزش گسترده: ${fa(so.count)} صندوق در صف فروش (${esc((so.funds || []).join("، "))})${so.time ? ` · <bdi dir="ltr">${esc(so.time)}</bdi>` : ""}` : "";
    const sigDate = (rows.find((r) => r.signal_as_of) || {}).signal_as_of;
    $("#liveSignalHead").textContent = sigDate ? `سیگنال روزانه (پایانی ${sigDate})` : "سیگنال روزانه";
    if (!rows.length) { tbody.innerHTML = empty(14, "هنوز دادهٔ زنده‌ای ذخیره نشده است."); return; }
    tbody.innerHTML = rows.map((r) => {
      const prev = state.live.last[r.fund];
      const changed = prev && prev !== r.price ? " flash" : "";
      return `<tr class="click${changed}" data-symbol="${esc(r.fund)}">
        <td><b>${esc(r.label)}</b>${r.tradable === false ? ` <span class="badge neg">متوقف</span>` : ""}</td>
        <td>${livePrice(r)} ${queueBadge(r.queue_state)}</td><td>${changeCell(r.change_pct)}</td>
        <td class="${cls(r.pct_since_start)}">${pct(r.pct_since_start)}</td>
        <td title="${esc(r.bubble_tooltip || "")}">${isNum(r.bubble) ? pct(r.bubble * 100) : "—"} <span class="muted small">${esc(r.bubble_tag || "")}</span>${r.nav_date ? `<div class="muted small">NAV ${esc(r.nav_date)}</div>` : ""}</td>
        <td>${verdictBadge(r.flow_label)}</td><td>${fa(r.rsi, 1)}</td><td>${esc(r.adx_strength || "—")}</td>
        <td>${esc(r.trend_status || "—")}</td><td>${fa(r.score, 1)}</td><td title="از قیمت پایانی ${esc(r.signal_as_of || "")}؛ قیمت زنده در آن نیست">${verdictBadge(r.verdict)}</td>
        <td>${v1Cell(r.v1)}</td>
        <td class="${cls(r.imbalance_1)}">${fa(r.imbalance_1, 2)}</td>
        <td>${freshBadge(r)} <span class="muted small">${esc(r.last_update || "")}</span></td>
      </tr>`;
    }).join("");
    rows.forEach((r) => { state.live.last[r.fund] = r.price; });
    $$("tr.click", tbody).forEach((tr) => tr.addEventListener("click", () => { location.hash = "#fund/" + encodeURIComponent(tr.dataset.symbol); }));
  }
  // Jalali dates / times inside Persian text: isolated LTR so 1405-08-20 does not flip.
  function ltrDates(text) {
    return esc(String(text)).replace(/(\d{4}-\d{2}-\d{2}(?: \d{2}:\d{2}(?::\d{2})?)?|\d{2}:\d{2})/g, '<bdi dir="ltr">$1</bdi>');
  }
  function queueBadge(q) {
    if (q === "صف فروش") return '<span class="badge neg">صف فروش</span>';
    if (q === "صف خرید") return '<span class="badge pos">صف خرید</span>';
    if (q === "عادی") return '<span class="badge neu">عادی</span>';
    return '<span class="muted small">صف: نامشخص</span>';
  }
  function v1Cell(v) {
    if (!v || !v.state) return '<span class="muted">نامشخص</span>';
    const c = v.state === "بفروش در بازگشایی" ? "neg" : v.state === "نزدیک خروج" ? "warn" : "pos";
    // Built from the numbers (not the server text) so the sign stays right in RTL.
    const label = v.state === "بفروش در بازگشایی" ? "زیر سطح خروج (فروش در صورت پایانی)"
      : `${esc(v.state)} · تا خروج ${pct(-Math.abs(Number(v.distance_pct)))}`;
    return `<span class="${c}" title="سطح خروج (EMA50${v.provisional ? " امروز با قیمت زنده" : ""}): ${fa(v.level)}">${label}</span>`;
  }
  // In session: last trade first, official close second. After the close: the reverse.
  function livePrice(r) {
    const closing = r.data_kind === "closing";
    const main = closing ? (r.closing_price ?? r.price) : (r.last_trade ?? r.price);
    const sub = closing ? r.last_trade : r.closing_price;
    const subLabel = closing ? "آخرین معامله" : "پایانی";
    return `<b>${fa(main)}</b>` + (isNum(sub) && Number(sub) !== Number(main)
      ? `<div class="muted small">${subLabel}: ${fa(sub)}</div>` : "");
  }
  function freshBadge(r) {
    const k = r.freshness || (r.stale ? "stale" : "fresh");
    const cls = k === "fresh" ? "pos" : k === "closing" ? "acc" : "warn";
    const label = r.freshness_label || (k === "fresh" ? "تازه" : "قدیمی");
    return `<span class="badge ${cls}">${esc(label)}</span>`;
  }
  $("#livePause").addEventListener("click", (ev) => {
    state.live.paused = !state.live.paused;
    ev.currentTarget.textContent = state.live.paused ? "ادامه" : "توقف";
    if (state.live.paused) { stopLive(); $("#liveConn").textContent = "متوقف"; $("#liveConn").className = "chip"; } else startLive();
  });
  $("#liveRefresh").addEventListener("click", (ev) => busy(ev.currentTarget, async () => {
    await post("/api/live/refresh");
    toast("به‌روزرسانی زنده شروع شد؛ نتیجه چند ثانیه بعد نمایش داده می‌شود.", "ok");
  }));
  $("#liveIntervalSave").addEventListener("click", (ev) => busy(ev.currentTarget, async () => {
    const v = Number($("#liveInterval").value);
    const s = await post("/api/live/settings", { interval_minutes: v });
    toast(`بازه روی ${fa(s.interval_minutes)} دقیقه تنظیم شد.`, "ok");
  }));

  // ---------------------------------------------------------------- fund detail
  loaders.fund = async function (arg) {
    await loadFunds();
    const symbol = arg || state.fund || (state.funds[0] && state.funds[0].symbol);
    fillFundSelect($("#fundSelect"), symbol);
    if (symbol) await showFund(symbol);
  };
  $("#fundSelect").addEventListener("change", (ev) => { location.hash = "#fund/" + encodeURIComponent(ev.target.value); });

  async function showFund(symbol) {
    state.fund = symbol;
    let d;
    try { d = await api("/api/funds/" + encodeURIComponent(symbol)); } catch (e) { toast("خطا: " + e.message, "err"); return; }
    $("#fundTitle").innerHTML = `${esc(d.label)} — آخرین داده ${ltrDates(d.last_date_jalali || "—")}`;
    const flow = d.flow || {};
    const reg = d.regime || {};
    const dd = reg.drawdown || {};
    $("#fundKpis").innerHTML =
      kpi("قیمت پایانی", fa(d.last_price), changeCell(d.daily_change_pct)) +
      kpi("از تاریخ شروع", pct(d.pct_change), esc(d.start_date || ""), cls(d.pct_change)) +
      kpi("حباب", pct(d.bubble_pct), esc(d.bubble_label || "") + (d.nav ? ` · NAV ${fa(d.nav)}` : "")) +
      kpi("سیگنال", verdictBadge(d.verdict), "امتیاز " + fa(d.score, 1)) +
      kpi("جریان پول حقیقی", flow.available ? verdictBadge(flow.verdict) : "—", flow.available ? "امتیاز " + fa(flow.score, 1) : "دادهٔ جریان موجود نیست") +
      kpi("افت از سقف", pct(dd.current_drawdown_pct), "بیشترین افت " + pct(dd.max_drawdown_pct)) +
      stateKpi(d.trading_state);
    if (!state.chart && window.SimpleChart) state.chart = new SimpleChart($("#priceChart"));
    if (state.chart) state.chart.setData(d.history || [], { stop: d.stops && d.stops.active ? d.stops.active : null });
    $("#fundReasons").innerHTML = (d.reasons || []).map((r) => `<li>${esc(r)}</li>`).join("") || "<li class='muted'>—</li>";
    renderStops(d.stops || {});
    fillFundForms(d);
    await showLiveAnalysis(symbol, d.last_date_jalali);
  }
  function stateKpi(ts) {
    if (!ts) return kpi("وضعیت نماد", '<span class="muted">—</span>', "پس از اولین «به‌روزرسانی داده‌ها»");
    const state = ts.tradable === false ? `<span class="neg">متوقف</span>`
      : ts.tradable ? '<span class="pos">مجاز</span>' : '<span class="muted">نامشخص</span>';
    const bandTxt = isNum(ts.band_lo) && isNum(ts.band_hi)
      ? `دامنه ${fa(ts.band_lo)} تا ${fa(ts.band_hi)} (${ts.band_source === "exchange" ? "بورس" : "±" + fa(ts.band_pct) + "٪ قیمت پایانی دیروز"})` : "";
    // Market not in session: the next session's band from the latest close.
    const nextTxt = ts.session !== "open" && isNum(ts.next_band_lo) && isNum(ts.next_band_hi)
      ? `دامنه جلسه بعد ${fa(ts.next_band_lo)} تا ${fa(ts.next_band_hi)} (±${fa(ts.band_pct)}٪ پایانی ${fa(ts.next_band_base)})` : "";
    const when = hEven(ts.h_even) ? ` · ساعت ${hEven(ts.h_even)}` : "";
    return kpi("وضعیت نماد", state, esc((ts.state_title || "") + when) + (bandTxt ? "<br>" + esc(bandTxt) : "")
      + (nextTxt ? "<br><b>" + esc(nextTxt) + "</b>" : ""));
  }

  function renderStops(s) {
    const rows = (s.suggested || []).map((x) =>
      // Distance from the close down to the stop, shown as a negative change.
      `<tr><td>${esc(x.method)}</td><td>${fa(x.price)}</td><td class="neg">${pct(-Math.abs(Number(x.distance_pct)))}</td><td>${x.informational ? '<span class="badge neu">پیشنهادی</span>' : '<span class="badge acc">فعال</span>'}</td></tr>`).join("");
    $("#fundStops").innerHTML = `<dl class="dl"><dt>حد ضرر فعال</dt><dd>${s.active ? fa(s.active) : "— (ورود ثبت نشده)"}</dd>
      <dt>دستی</dt><dd>${s.manual ? fa(s.manual) : "—"}</dd><dt>متحرک</dt><dd>${s.trailing ? fa(s.trailing) : "—"}</dd>
      <dt>قیمت ورود</dt><dd>${s.entry_price ? fa(s.entry_price) : "—"}</dd></dl>
      <div class="table-wrap"><table class="table"><thead><tr><th>روش</th><th>قیمت</th><th>فاصله</th><th></th></tr></thead><tbody>${rows || empty(4, "—")}</tbody></table></div>`;
  }
  function fillFundForms(d) {
    const sf = $("#fundSettingsForm");
    sf.start_date.value = d.start_date || "";
    sf.thresholds.value = (d.thresholds || []).join(",");
    const pf = $("#positionForm");
    const s = d.stops || {};
    pf.entry_price.value = s.entry_price || "";
    pf.entry_date.value = s.entry_date || "";
    pf.manual_stop.value = s.manual || "";
    pf.manual_stop_pct.value = "";
  }

  const SECTION_LABELS = {
    trend: ["روند", { ema20: "EMA20", ema50: "EMA50", cross: "تقاطع", adx: "ADX", plus_di: "+DI", minus_di: "−DI", adx_strength: "قدرت روند", status: "وضعیت" }],
    momentum: ["مومنتوم", { rsi: "RSI", rsi_status: "وضعیت RSI", macd: "MACD", signal: "سیگنال MACD", hist: "هیستوگرام", hist_dir: "جهت هیستوگرام", status: "وضعیت" }],
    volatility: ["نوسان و حد ضرر", { atr: "ATR", atr_pct: "ATR٪", bb_upper: "باند بالا", bb_mid: "باند میانی", bb_lower: "باند پایین", pct_b: "%B", bandwidth: "پهنای باند", squeeze: "فشردگی", status: "وضعیت" }],
    volume_flow: ["حجم و پول", { anchored_vwap: "VWAP لنگرشده", price_vs_vwap_pct: "فاصله از VWAP٪", cmf: "CMF", flow_verdict: "جریان", buyer_power: "قدرت خریدار", persistence_days: "روز متوالی", flow_zscore: "z جریان", net_real_value: "خالص حقیقی امروز (ریال)", net_real_5d: "۵ روز", net_real_20d: "۲۰ روز" }],
    market_specific: ["مخصوص این بازار", { bubble: "حباب", bubble_percentile: "صدک حباب", bubble_label: "برچسب حباب", nav_source: "منبع NAV", imbalance_1: "عدم‌تعادل سطح ۱", imbalance_5: "عدم‌تعادل ۵ سطح", spread_pct: "اسپرد٪", buy_queue_at_limit_up: "صف خرید", sell_queue_at_limit_down: "صف فروش" }],
    combined: ["جمع‌بندی کمّی", { score: "امتیاز", verdict: "سیگنال", confidence: "پوشش داده" }],
  };
  // z-scores beyond ±5 carry no extra information: shown as ≥5 / ≤−5.
  function zfmt(v) {
    if (!isNum(v)) return "—";
    const z = Number(v);
    return z >= 5 ? "≥" + fa(5) : z <= -5 ? "≤−" + fa(5) : fa(z, 2);
  }
  function fmtVal(k, v) {
    if (v === null || v === undefined || v === "") return '<span class="muted">نامشخص</span>';
    if (typeof v === "boolean") return v ? "بله" : "خیر";
    if (k === "bubble") return pct(Number(v) * 100);
    if (k === "bubble_percentile" || k === "confidence") return fa(Number(v) * 100, 0) + "٪";
    if (k === "verdict" || k === "flow_verdict") return verdictBadge(v);
    if (k === "persistence_days") return fa(Math.trunc(Number(v)));  // a count of days
    if (k === "flow_zscore") return zfmt(v);
    if (isNum(v)) return fa(v, Math.abs(Number(v)) < 100 ? 2 : 0);
    return esc(v);
  }
  // Detail page: every section from ONE computation on the latest stored daily close
  // (same as_of as the header). The live payload is only used on /#live.
  async function showLiveAnalysis(symbol, headerAsOf) {
    const box = $("#liveSections");
    let d = null;
    try { d = await api("/api/funds/" + encodeURIComponent(symbol) + "/analysis"); } catch (e) { d = null; }
    if (!d || !d.analysis || d.analysis.available === false) {
      box.innerHTML = `<div class="card"><p class="muted">داده روزانهٔ این صندوق موجود نیست؛ «به‌روزرسانی داده‌ها» را بزنید.</p></div>`;
      renderAi(d ? d.ai : null);
      return;
    }
    const a = d.analysis;
    if (headerAsOf && a.data_ts && a.data_ts !== headerAsOf) {
      toast(`هشدار: تاریخ بخش‌ها (${a.data_ts}) با سربرگ (${headerAsOf}) یکی نیست.`, "err");
    }
    // Header: the live snapshot next to the daily close, each with its own source and time.
    const strip = $("#fundLiveStrip");
    const lv = a.live;
    const cur = a.current || {};
    strip.hidden = !lv;
    strip.innerHTML = lv
      ? `<span class="chip ok">${esc(lv.source)}</span> آخرین معامله <b>${fa(lv.last_trade)}</b> ${changeCell(lv.change_pct)}`
        + ` ${queueBadge(lv.queue_state)} · V1: ${v1Cell(lv.v1)}`
        + ` <span class="muted">· پایانی ${ltrDates(cur.date || a.data_ts || "")}: ${fa(cur.close)}</span>`
        + (lv.order_book ? ` <span class="muted small">· ${esc(lv.order_book.source)}</span>` : "")
      : "";
    box.innerHTML = Object.entries(SECTION_LABELS).map(([key, [title, labels]]) => {
      const sec = a[key] || {};
      const rows = Object.entries(labels).map(([k, lab]) => `<dt>${esc(lab)}</dt><dd>${fmtVal(k, sec[k])}</dd>`).join("");
      const extra = key === "combined" && (sec.skipped || []).length
        ? `<p class="note">محاسبه‌نشده: ${(sec.skipped || []).map(esc).join("، ")}</p>` : "";
      const meaning = sec.meaning ? `<p class="note">${esc(sec.meaning)}</p>` : "";
      const book = key === "market_specific" ? orderBook(sec) : "";
      const src = ltrDates(sec.source || (sec.ts ? "پایانی " + sec.ts : ""));
      const note = key === "market_specific" && sec.book_note ? `<p class="note warn">${esc(sec.book_note)}</p>` : "";
      return `<div class="card"><h3>${esc(title)} <span class="muted small">${src}</span></h3><dl class="dl">${rows}</dl>${book}${note}${extra}${meaning}</div>`;
    }).join("");
    renderAi(d.ai);
  }
  function orderBook(sec) {
    const bids = sec.bids || [], asks = sec.asks || [];
    if (!bids.length && !asks.length) return '<p class="note">دفتر سفارش ذخیره نشده است.</p>';
    const when = sec.book_date ? `دفتر سفارش: ${esc(sec.book_date)}${hEven(sec.book_time) ? " ساعت " + hEven(sec.book_time) : ""}`
      : (sec.book_ts ? `دفتر سفارش: ${esc(shortTs(sec.book_ts))}` : "");
    const n = Math.max(bids.length, asks.length, 0);
    let rows = "";
    for (let i = 0; i < Math.min(n, 5); i++) {
      const b = bids[i] || {}, a = asks[i] || {};
      rows += `<tr><td class="pos">${fa(b.volume)}</td><td class="pos">${fa(b.price)}</td><td class="neg">${fa(a.price)}</td><td class="neg">${fa(a.volume)}</td></tr>`;
    }
    return `${when ? `<p class="note">${when} (جدا از تاریخ بقیهٔ اعداد)</p>` : ""}<div class="table-wrap"><table class="table"><thead><tr><th>حجم خرید</th><th>خرید</th><th>فروش</th><th>حجم فروش</th></tr></thead><tbody>${rows}</tbody></table></div>`;
  }
  function renderAi(ai) {
    if (!ai) {
      $("#aiMeta").textContent = "هنوز تحلیلی ذخیره نشده است.";
      $("#aiText").textContent = "برای تحلیل، «تحلیل مجدد» را بزنید (کلید API در تب تنظیمات هوش مصنوعی لازم است).";
      return;
    }
    const status = { ok: "کامل", partial: "ناقص", numeric_only: "فقط کمّی", error: "خطا" }[ai.status] || ai.status || "";
    const m = ai.meta || {};
    const model = ai.model || m.model || (ai.status === "numeric_only" ? "بدون مدل (کلید API تنظیم نشده)" : "—");
    const diag = m.provider ? ` · ${m.provider} · پایان: ${m.finish_reason || "—"}`
      + (m.input_tokens != null ? ` · توکن ورودی/خروجی: ${fa(m.input_tokens)}/${fa(m.output_tokens)} (سقف ${fa(m.max_tokens)})` : "") : "";
    $("#aiMeta").textContent = `مدل: ${model}${diag} · وضعیت: ${status} · زمان: ${shortTs(ai.ts)}`;
    $("#aiText").textContent = ai.text || "—";
  }
  $("#aiAnalyzeBtn").addEventListener("click", (ev) => busy(ev.currentTarget, async () => {
    if (!state.fund) return;
    $("#aiText").innerHTML = '<span class="spinner"></span> در حال تحلیل… (ممکن است تا یک دقیقه طول بکشد)';
    const r = await post("/api/live/" + encodeURIComponent(state.fund) + "/analyze");
    renderAi({ status: r.status, text: r.text, model: r.model, meta: r.meta, ts: new Date().toISOString() });
    if ((r.violations || []).length) toast("قواعد رعایت نشده: " + r.violations.join("؛ "), "err");
    if ((r.mismatches || []).length) toast("هشدار: اعداد زیر در متن با محاسبه نمی‌خواند: " + r.mismatches.join("، "), "err");
    if ((r.missing_sections || []).length && r.status !== "numeric_only") toast("بخش‌های جاافتاده: " + r.missing_sections.join("، "), "err");
  }).catch(() => {}));

  $("#fundSettingsForm").addEventListener("submit", (ev) => {
    ev.preventDefault();
    const f = formData(ev.target);
    const thresholds = (f.thresholds || "").split(/[,،]/).map(numOrNull).filter((x) => x !== null);
    busy(ev.submitter || ev.target.querySelector("button"), async () => {
      await post("/api/funds/" + encodeURIComponent(state.fund) + "/settings", { start_date: f.start_date || null, thresholds });
      toast("تنظیمات ذخیره شد.", "ok");
      await showFund(state.fund);
    });
  });
  $("#positionForm").addEventListener("submit", (ev) => {
    ev.preventDefault();
    const f = formData(ev.target);
    busy(ev.submitter || ev.target.querySelector("button"), async () => {
      await post("/api/funds/" + encodeURIComponent(state.fund) + "/position", {
        entry_price: numOrNull(f.entry_price), entry_date: f.entry_date || null,
        manual_stop: numOrNull(f.manual_stop), manual_stop_pct: numOrNull(f.manual_stop_pct),
      });
      toast("موقعیت ذخیره شد.", "ok");
      await showFund(state.fund);
    });
  });
  $("#positionClear").addEventListener("click", (ev) => {
    if (!confirm("موقعیت این صندوق حذف شود؟")) return;
    busy(ev.currentTarget, async () => {
      await api("/api/funds/" + encodeURIComponent(state.fund) + "/position", { method: "DELETE" });
      toast("موقعیت حذف شد.", "ok");
      await showFund(state.fund);
    });
  });

  // ---------------------------------------------------------------- flow & alerts
  loaders.flow = async function () {
    try {
      const flow = await api("/api/flow");
      $("#flowTable tbody").innerHTML = flow.map((r) => `<tr><td><b>${esc(r.label)}</b></td><td>${r.available ? verdictBadge(r.verdict) : '<span class="muted">داده نیست</span>'}</td>
        <td class="${cls(r.score)}">${fa(r.score, 1)}</td><td class="${cls(r.relative_flow)}">${fa(r.relative_flow, 3)}</td>
        <td>${zfmt(r.flow_zscore)}</td><td class="${cls(r.persistence_days)}">${fa(r.persistence_days)}</td></tr>`).join("") || empty(6, "—");
    } catch (e) { $("#flowTable tbody").innerHTML = empty(6, "خطا: " + e.message); }
    try {
      const alerts = await api("/api/alerts");
      $("#alertsTable tbody").innerHTML = alerts.map((a) => `<tr><td>${esc(a.label)}</td><td class="${cls(a.threshold)}">${pct(a.threshold, 0)}</td>
        <td>${a.armed ? '<span class="badge neu">آماده</span>' : '<span class="badge warn">فعال شده</span>'}</td>
        <td>${esc(a.last_fired_jalali || "—")}</td><td>${pct(a.last_value)}</td></tr>`).join("") || empty(5, "هشداری ثبت نشده است.");
    } catch (e) { $("#alertsTable tbody").innerHTML = empty(5, "خطا: " + e.message); }
    await loadFunds();
    const sel = $("#flowFund");
    if (!sel.options.length) fillFundSelect(sel, state.funds[0] && state.funds[0].symbol);
    await drawFlow(sel.value);
  };
  async function drawFlow(symbol) {
    if (!symbol) return;
    try {
      const d = await api("/api/funds/" + encodeURIComponent(symbol));
      if (window.drawFlowChart) drawFlowChart($("#flowChart"), d.flow_series || []);
    } catch (e) { toast("خطا: " + e.message, "err"); }
  }
  $("#flowFund").addEventListener("change", (ev) => drawFlow(ev.target.value));

  // ---------------------------------------------------------------- trading
  loaders.trading = async function () {
    await Promise.all([loadAgentStatus(), loadWallet(), loadTradingDays()]);
  };
  async function loadAgentStatus() {
    let s;
    try { s = await api("/api/agent/status"); } catch (e) { setMsg($("#agentMsg"), "خطا: " + e.message, "err"); return; }
    const mkt = { open: "باز", pre_open: "پیش‌گشایش", after_close: "بسته", closed: "بسته" }[s.market_state] || s.market_state;
    $("#tradeKpis").innerHTML =
      kpi("وضعیت معامله‌گر", s.enabled ? '<span class="pos">فعال</span>' : '<span class="neg">غیرفعال</span>', `هر ${fa(s.interval_minutes)} دقیقه · ${s.mode === "llm" ? "مدل زبانی" : "قاعده‌محور"}`) +
      kpi("بازار", esc(mkt)) +
      kpi("نقد (تومان)", toman(s.cash)) +
      kpi("ارزش کل (تومان)", toman(s.equity), `${fa((s.positions || []).length)} موقعیت باز`);
    const sn = s.strategy_note;
    $("#strategyNote").innerHTML = sn
      ? `استراتژی فعال: <b>${esc(s.strategy_mode)}</b> — ${esc(sn.description || "")}<br>`
        + `انتخاب‌شده با قاعده‌ی «بهترین بازده/افت روی کل تاریخچه و نه بدتر از V1 در هر دو نیمه» روی پنجره‌ی ${esc(sn.window || "")}`
        + `${sn.index_included ? "" : " (بدون شاخص کل)"}${sn.v6_included ? "" : " (بدون V6)"} · ${esc(shortTs(sn.decided_at))}`
        + (sn.variant !== s.strategy_mode ? `<br><span class="warn">حالت فعلی با انتخاب بک‌تست (${esc(sn.variant)}) فرق دارد (دستی تغییر کرده).</span>` : "")
      : `استراتژی فعال: <b>${esc(s.strategy_mode || "V6")}</b> — هنوز بک‌تست گونه‌ها اجرا نشده است (<code>python -m fund_monitor backtest-variants</code>).`;
    $("#posTable tbody").innerHTML = (s.positions || []).map((p) => `<tr><td>${esc(p.symbol)}</td><td>${fa(p.quantity)}</td><td>${fa(p.avg_cost)}</td>
      <td>${p.stop_price ? fa(p.stop_price) : "—"}</td><td class="${cls(p.realized_pnl)}">${toman(p.realized_pnl)}</td></tr>`).join("") || empty(5, "موقعیتی باز نیست.");
    $("#ordersTable tbody").innerHTML = (s.open_orders || []).map((o) => `<tr><td>${esc(o.symbol)}</td><td>${o.side === "BUY" ? '<span class="pos">خرید</span>' : '<span class="neg">فروش</span>'}</td>
      <td>${fa(o.quantity)}</td><td>${fa(o.limit_price)}</td><td>${esc(o.status)}</td></tr>`).join("") || empty(5, "سفارش بازی نیست.");
    const names = {};
    try { (await api("/api/funds/manage")).forEach((f) => { names[f.ins_code] = f.label; }); } catch (e) { /* show codes */ }
    $("#decisionsTable tbody").innerHTML = (s.decisions || []).map((d) => {
      const reasons = parseJSON(d.reasons_json, []);
      const noBt = parseJSON(d.risks_json, []).filter((r) => String(r).includes("بدون بک‌تست"));
      const act = { BUY: '<span class="badge pos">خرید</span>', SELL: '<span class="badge neg">فروش</span>', REDUCE: '<span class="badge warn">کاهش</span>', HOLD: '<span class="badge neu">نگه‌داری</span>' }[d.action] || esc(d.action);
      return `<tr><td>${esc(shortTs(d.ts))}</td><td>${esc(names[d.ins_code] || d.ins_code)}</td><td>${act}</td><td>${fa(d.quantity)}</td>
        <td>${fa(d.limit_price)}${isNum(d.ref_price) ? `<br><span class="muted small" title="قیمتی که تصمیم بر اساس آن گرفته شد">${d.price_basis === "closing" ? "بر پایهٔ قیمت پایانی" : "بر پایهٔ آخرین معامله"} ${fa(d.ref_price)}</span>` : ""}</td>
        <td>${fa(d.confidence, 1)}${isNum(d.current_score) ? `<br><span class="muted small" title="${isNum(d.score) ? "امتیاز هنگام تصمیم: " + fa(d.score, 1) + (d.score_as_of ? " (پایانی " + d.score_as_of + ")" : "") : ""}">امتیاز ${fa(d.current_score, 1)} · ${esc(d.current_as_of || "")}</span>` : ""}</td>
        <td class="wrap">${d.veto_reason ? `<span class="neg">وتو: ${esc(d.veto_reason)}</span>` : esc(reasons[0] || "")}${noBt.map((r) => `<br><span class="badge warn">${esc(r)}</span>`).join("")}</td>
        <td>${d.dry_run ? '<span class="badge acc" title="از دکمهٔ پیش‌نمایش؛ قرار نبود اجرا شود">پیش‌نمایش</span>'
          : d.executed ? '<span class="badge pos">اجرا شد</span>'
          : d.veto_reason ? '<span class="badge neg">وتو شد</span>'
          : d.action === "HOLD" ? '<span class="badge neu">—</span>'
          : '<span class="badge warn" title="سفارش ثبت شد ولی پر نشد یا بازار بسته بود">پر نشد</span>'}</td></tr>`;
    }).join("") || empty(8, "هنوز تصمیمی ثبت نشده است.");
  }
  async function loadWallet() {
    try {
      const w = await api("/api/agent/wallet");
      const types = { initial: "سرمایه اولیه", deposit: "واریز", withdraw: "برداشت", reset: "بازنشانی" };
      $("#walletTable tbody").innerHTML = (w.transactions || []).slice().reverse().map((t) => `<tr><td>${esc(shortTs(t.created_at))}</td>
        <td>${esc(types[t.type] || t.type)}</td><td>${toman(t.amount_rial)}</td></tr>`).join("") || empty(3, "—");
    } catch (e) { $("#walletTable tbody").innerHTML = empty(3, "خطا: " + e.message); }
  }
  async function loadTradingDays() {
    const form = $("#simForm");
    if (form.date_from.options.length) return;
    try {
      const days = await api("/api/calendar/trading-days?limit=800");
      const opts = days.map((d) => `<option value="${esc(d.jalali)}">${esc(d.jalali)}</option>`).join("");
      form.date_from.innerHTML = opts;
      form.date_to.innerHTML = opts;
      if (days.length) {
        form.date_from.value = days[Math.max(0, days.length - 60)].jalali;
        form.date_to.value = days[days.length - 1].jalali;
      }
    } catch (e) { toast("خطا در دریافت روزهای معاملاتی: " + e.message, "err"); }
  }
  $("#agentToggle").addEventListener("click", (ev) => busy(ev.currentTarget, async () => {
    const r = await post("/api/agent/toggle");
    toast(r.enabled ? "معامله‌گر فعال شد." : "معامله‌گر غیرفعال شد.", "ok");
    await loadAgentStatus();
  }));
  $("#agentRunOnce").addEventListener("click", (ev) => busy(ev.currentTarget, async () => {
    const r = await post("/api/agent/run-once");
    const res = r.result || {};
    if (r.message) setMsg($("#agentMsg"), r.message, "err");
    else setMsg($("#agentMsg"), `چرخه اجرا شد: ${fa((res.decisions || []).length)} تصمیم، ${fa((res.trades || []).length)} معامله.`, "ok");
    await loadAgentStatus();
  }));
  $("#agentDryRun").addEventListener("click", (ev) => busy(ev.currentTarget, async () => {
    const r = await post("/api/agent/dry-run");
    const ds = (r.result && r.result.decisions) || [];
    setMsg($("#agentMsg"), ds.length
      ? "پیش‌نمایش: " + ds.map((d) => `${d.symbol}: ${d.action}${d.vetoed ? " (وتو: " + (d.veto_reasons || []).join("، ") + ")" : ""}`).join(" | ")
      : "پیش‌نمایش: تصمیمی تولید نشد (" + ((r.result && r.result.skipped) || "بدون داده") + ")", "");
  }));
  $("#agentReport").addEventListener("click", (ev) => busy(ev.currentTarget, async () => {
    const r = await api("/api/agent/report");
    const n = r.numbers || {};
    $("#reportCard").hidden = false;
    $("#reportBody").innerHTML = `<div class="kpis">
        ${kpi("بازده", pct(n.return_pct), null, cls(n.return_pct))}${kpi("سود/زیان (تومان)", toman(n.profit_rial), null, cls(n.profit_rial))}
        ${kpi("معاملات", fa(n.trades), "نرخ برد " + pct(n.win_rate_pct, 1))}${kpi("بیشترین افت", pct(n.max_drawdown_pct))}
        ${kpi("کارمزد (تومان)", toman(n.fees_rial))}</div>
      <div class="ai-text" id="reportText"></div>${(r.mismatches || []).length ? `<p class="neg">اعداد ناهمخوان در متن: ${esc(r.mismatches.join("، "))}</p>` : ""}`;
    $("#reportText").textContent = r.analysis || "";
    $("#reportCard").scrollIntoView({ behavior: "smooth" });
  }));
  $("#walletForm").addEventListener("submit", (ev) => {
    ev.preventDefault();
    const f = formData(ev.target);
    if (f.action === "reset" && !confirm("همهٔ موقعیت‌ها و سفارش‌ها پاک و سرمایه بازنشانی شود؟")) return;
    busy(ev.target.querySelector("button"), async () => {
      const res = await post("/api/agent/wallet", { action: f.action, amount: f.amount || null });
      toast(res && res.duplicate ? "بازنشانی تکراری نادیده گرفته شد (کمتر از ۵ ثانیه)." : "کیف پول به‌روز شد.", "ok");
      ev.target.amount.value = "";
      await Promise.all([loadAgentStatus(), loadWallet()]);
    });
  });
  $("#simForm").addEventListener("submit", (ev) => {
    ev.preventDefault();
    const f = formData(ev.target);
    if (f.date_from > f.date_to) { toast("تاریخ شروع باید قبل از تاریخ پایان باشد.", "err"); return; }
    $("#simResult").innerHTML = '<p class="muted"><span class="spinner"></span> در حال شبیه‌سازی… (چند ثانیه تا یک دقیقه)</p>';
    busy(ev.target.querySelector("button"), async () => {
      const r = await post("/api/agent/simulate", {
        date_from: f.date_from, date_to: f.date_to, capital: numOrNull(f.capital) || 100000000, step: Number(f.step) || 1,
      });
      renderSim(r);
    }).then((r) => { if (r === null) $("#simResult").innerHTML = ""; });
  });
  function renderSim(r) {
    if (r.error) { $("#simResult").innerHTML = `<p class="neg">${esc(r.error)}</p>`; return; }
    const bh = r.buy_and_hold || {};
    const FUNNEL = {
      bars: "روز-صندوق بررسی‌شده", warmup: "گرم‌شدن اندیکاتورها", "decision:BUY": "تصمیم: خرید",
      "decision:SELL": "تصمیم: فروش", "decision:REDUCE": "تصمیم: کاهش", orders_placed: "سفارش ثبت‌شده",
      "orders_placed:BUY": "سفارش خرید", "orders_placed:SELL": "سفارش فروش", fills: "اجرا شده",
      "fills:BUY": "خرید اجرا شده", "fills:SELL": "فروش اجرا شده", expired: "منقضی (پر نشد)",
      stops: "حد ضرر فعال شد", stop_locked: "حد ضرر در صف فروش قفل ماند", no_fill_locked_open: "پر نشد: بازگشایی در صف",
      no_fill_limit: "پر نشد: قیمت بازگشایی بیرون از حد سفارش", no_fill_cash: "پر نشد: نقدینگی کافی نبود",
      no_fill_out_of_band: "پر نشد: بیرون از دامنه", skipped_by_step: "رد شده (گام تصمیم)", fund_no_data: "صندوق بدون داده",
    };
    const funnelLabel = (k) => FUNNEL[k] || k.replace(/^decision:HOLD:/, "نگه‌داری: ").replace(/^veto:/, "وتو: ");
    const funnel = Object.entries(r.funnel || {}).map(([k, v]) => `<tr><td>${esc(funnelLabel(k))}</td><td>${fa(v)}</td></tr>`).join("");
    const perFund = Object.entries(bh.per_fund_pct || {}).map(([k, v]) => `<tr><td>${esc(k)}</td><td class="${cls(v)}">${pct(v)}</td></tr>`).join("");
    const trades = (r.trade_list || []).slice(0, 100).map((t) => `<tr><td>${esc(shortTs(t.ts))}</td><td>${t.side === "BUY" ? '<span class="pos">خرید</span>' : '<span class="neg">فروش</span>'}</td>
      <td>${esc(t.symbol)}</td><td>${fa(t.quantity)}</td><td>${fa(t.price)}</td><td>${toman(t.fee)}</td><td class="${cls(t.realized_pnl)}">${toman(t.realized_pnl)}</td><td class="muted">${esc(t.reason)}</td></tr>`).join("");
    $("#simResult").innerHTML = `
      <p class="muted small">${esc(r.session)} · ${esc(r.date_from_jalali)} تا ${esc(r.date_to_jalali)} · ${fa(r.trading_days)} روز معاملاتی</p>
      <div class="kpis">
        ${kpi("بازده استراتژی", pct(r.return_pct), null, cls(r.return_pct))}
        ${kpi("خرید و نگه‌داری (هم‌وزن)", pct(bh.equal_weight_pct), null, cls(bh.equal_weight_pct))}
        ${kpi("سود (تومان)", toman(r.profit_rial), null, cls(r.profit_rial))}
        ${kpi("معاملات", fa(r.trades), "نرخ برد " + pct(r.win_rate, 1))}
        ${kpi("بیشترین افت", pct(r.max_drawdown), "حضور در بازار " + pct(r.exposure_pct, 0))}
        ${kpi("کارمزد (تومان)", toman(r.fees))}
      </div>
      <div class="chart-box" dir="ltr"><canvas id="simCurve" class="chart short" dir="ltr"></canvas></div>
      <div class="grid-2">
        <div><h3>قیف تصمیم (کجا متوقف شد)</h3><div class="table-wrap"><table class="table"><tbody>${funnel || empty(2, "—")}</tbody></table></div></div>
        <div><h3>خرید و نگه‌داری هر صندوق</h3><div class="table-wrap"><table class="table"><tbody>${perFund || empty(2, "—")}</tbody></table></div></div>
      </div>
      <h3>معاملات (حداکثر ۱۰۰ مورد اول)</h3>
      <div class="table-wrap"><table class="table"><thead><tr><th>زمان</th><th>سمت</th><th>صندوق</th><th>تعداد</th><th>قیمت</th><th>کارمزد</th><th>سود محقق</th><th>دلیل</th></tr></thead>
      <tbody>${trades || empty(8, "معامله‌ای انجام نشد؛ قیف تصمیم را ببینید.")}</tbody></table></div>`;
    const curve = (r.equity_curve || []).map((p) => p.equity);
    if (window.drawSparkline && curve.length > 1) drawSparkline($("#simCurve"), curve, curve[curve.length - 1] >= curve[0] ? "#22c55e" : "#ef4444");
  }

  // ---------------------------------------------------------------- skills
  const SCOPE_LABEL = { all: "مشترک", agent: "معامله‌گر", analysis: "تحلیل" };
  let skillsCache = [];
  loaders.skills = async function () {
    try { skillsCache = await api("/api/skills"); } catch (e) { $("#skillsList").innerHTML = `<p class="neg">خطا: ${esc(e.message)}</p>`; return; }
    renderSkills();
  };
  function renderSkills() {
    const f = $("#skillScopeFilter").value;
    const rows = skillsCache.filter((s) => !f || s.scope === f);
    $("#skillsList").innerHTML = rows.map((s, i) => `
      <div class="skill ${s.enabled ? "" : "off"}">
        <div><span class="name">${esc(s.name)}</span>
          <span class="badge ${s.scope === "all" ? "acc" : s.scope === "agent" ? "warn" : "neu"}">${esc(SCOPE_LABEL[s.scope] || s.scope)}</span>
          ${s.locked ? '<span class="badge pos">همیشه فعال</span>' : ""}
          ${Object.keys(s.rules || {}).length ? `<span class="badge neu">${fa(Object.keys(s.rules).length)} قاعده</span>` : ""}</div>
        <div class="desc">${esc(s.description || "")}</div>
        <div class="ops">
          <label class="switch" title="${s.locked ? "همیشه فعال" : "فعال/غیرفعال"}"><input type="checkbox" data-toggle="${i}" ${s.enabled ? "checked" : ""} ${s.locked ? "disabled" : ""}><span></span></label>
          <button class="btn ghost sm" data-edit="${i}">ویرایش</button>
          ${s.locked ? "" : `<button class="btn ghost sm danger" data-del="${i}">حذف</button>`}
        </div>
      </div>`).join("") || '<p class="muted">مهارتی نیست.</p>';
    $$("[data-toggle]").forEach((el) => el.addEventListener("change", async () => {
      const s = rows[Number(el.dataset.toggle)];
      try { await post(`/api/skills/${encodeURIComponent(s.scope)}/${encodeURIComponent(s.name)}/toggle`); toast("ذخیره شد.", "ok"); }
      catch (e) { toast("خطا: " + e.message, "err"); }
      await loaders.skills();
    }));
    $$("[data-edit]").forEach((el) => el.addEventListener("click", () => openSkill(rows[Number(el.dataset.edit)])));
    $$("[data-del]").forEach((el) => el.addEventListener("click", async () => {
      const s = rows[Number(el.dataset.del)];
      if (!confirm(`مهارت «${s.name}» حذف شود؟`)) return;
      try { await api(`/api/skills/${encodeURIComponent(s.scope)}/${encodeURIComponent(s.name)}`, { method: "DELETE" }); toast("حذف شد.", "ok"); }
      catch (e) { toast("خطا: " + e.message, "err"); }
      await loaders.skills();
    }));
  }
  let editing = null;
  function openSkill(s) {
    editing = s || null;
    const f = $("#skillForm");
    $("#skillModalTitle").textContent = s ? "ویرایش مهارت" : "مهارت جدید";
    f.name.value = s ? s.name : "";
    f.scope.value = s ? s.scope : "all";
    f.description.value = s ? s.description : "";
    f.enabled.checked = s ? s.enabled : true;
    f.rules_yaml.value = s ? s.rules_yaml : "";
    f.body.value = s ? s.body : "";
    const locked = !!(s && s.locked);
    f.name.disabled = locked; f.scope.disabled = locked; f.enabled.disabled = locked;
    setMsg($("#skillFormMsg"), "");
    $("#skillModal").showModal();
  }
  $("#skillForm").addEventListener("submit", async (ev) => {
    if (ev.submitter && ev.submitter.value === "cancel") return;
    ev.preventDefault();
    const f = ev.target;
    const body = {
      name: editing && editing.locked ? editing.name : f.name.value.trim(),
      scope: editing && editing.locked ? "all" : f.scope.value,
      description: f.description.value, body: f.body.value, rules_yaml: f.rules_yaml.value,
      enabled: f.enabled.checked,
      original_name: editing ? editing.name : null, original_scope: editing ? editing.scope : null,
    };
    try {
      const r = await post("/api/skills", body);
      $("#skillModal").close();
      toast("مهارت ذخیره شد؛ از چرخهٔ بعد اعمال می‌شود.", "ok");
      (r.warnings || []).forEach((w) => toast("هشدار: " + w, "err"));
      await loaders.skills();
    } catch (e) { setMsg($("#skillFormMsg"), e.message, "err"); }
  });
  $("#skillNew").addEventListener("click", () => openSkill(null));
  $("#skillScopeFilter").addEventListener("change", renderSkills);
  async function dryRun(btn, path) {
    await busy(btn, async () => {
      const r = await post(path);
      const out = $("#skillDryOut");
      out.hidden = false;
      out.textContent = typeof r === "string" ? r : JSON.stringify(r, null, 2);
    });
  }
  $("#skillDryAgent").addEventListener("click", (ev) => dryRun(ev.currentTarget, "/api/agent/dry-run"));
  $("#skillDryAnalysis").addEventListener("click", (ev) => dryRun(ev.currentTarget, "/api/live/skills-dry-run"));

  // ---------------------------------------------------------------- funds management
  loaders.funds = async function () {
    try {
      const rows = await api("/api/funds/manage");
      $("#manageTable tbody").innerHTML = rows.map((f) => `<tr><td><b>${esc(f.label)}</b> <span class="muted small">${esc(f.symbol)}</span></td>
        <td class="ltr small muted">${esc(f.ins_code || "—")}</td><td>${esc(f.start_date || "—")}</td><td>${esc(f.last_date_jalali || "—")}</td>
        <td><label class="switch"><input type="checkbox" data-fund-toggle="${esc(f.symbol)}" ${f.active ? "checked" : ""}><span></span></label></td>
        <td><button class="btn ghost sm danger" data-fund-del="${esc(f.symbol)}">حذف</button></td></tr>`).join("") || empty(6, "صندوقی ثبت نشده است.");
      $$("[data-fund-toggle]").forEach((el) => el.addEventListener("change", async () => {
        try { await post("/api/funds/" + encodeURIComponent(el.dataset.fundToggle) + "/toggle"); toast("ذخیره شد.", "ok"); state.funds = []; }
        catch (e) { toast("خطا: " + e.message, "err"); }
      }));
      $$("[data-fund-del]").forEach((el) => el.addEventListener("click", async () => {
        if (!confirm(`پایش «${el.dataset.fundDel}» متوقف شود؟ (تاریخچه حفظ می‌شود)`)) return;
        try { await api("/api/funds/" + encodeURIComponent(el.dataset.fundDel), { method: "DELETE" }); toast("حذف شد.", "ok"); state.funds = []; }
        catch (e) { toast("خطا: " + e.message, "err"); }
        await loaders.funds();
      }));
    } catch (e) { $("#manageTable tbody").innerHTML = empty(6, "خطا: " + e.message); }
  };
  function renderCandidates(list) {
    $("#searchResults").innerHTML = list.map((r, i) => `<li>${esc(r.ticker)} — ${esc(r.name || "")}
      ${r.tracked ? '<span class="badge neu">در حال پایش</span>' : `<button class="btn sm" data-add="${i}">افزودن</button>`}</li>`).join("") || '<li class="muted">نتیجه‌ای نیست.</li>';
    $$("[data-add]").forEach((el) => el.addEventListener("click", () => busy(el, async () => {
      const r = list[Number(el.dataset.add)];
      await post("/api/funds", { symbol: r.ticker, ins_code: r.ins_code || null });
      toast(`«${r.ticker}» اضافه شد؛ دریافت تاریخچه در پس‌زمینه انجام می‌شود.`, "ok");
      state.funds = [];
      await loaders.funds();
    })));
  }
  let searchTimer = null;
  $("#symbolSearch").addEventListener("input", (ev) => {
    clearTimeout(searchTimer);
    const q = ev.target.value.trim();
    if (q.length < 2) return;
    searchTimer = setTimeout(async () => {
      try { renderCandidates(await api("/api/symbols/search?q=" + encodeURIComponent(q))); }
      catch (e) { $("#searchResults").innerHTML = `<li class="neg">${esc(e.message)}</li>`; }
    }, 350);
  });
  $("#discoverBtn").addEventListener("click", (ev) => busy(ev.currentTarget, async () => renderCandidates(await api("/api/funds/discover"))));

  // ---------------------------------------------------------------- AI settings
  loaders.ai = async function () {
    try {
      const s = await api("/api/agent/settings");
      const f = $("#aiForm");
      ["mode", "provider", "base_url", "model", "temperature", "max_tokens", "timeout_seconds", "max_concurrent_calls", "interval_minutes"]
        .forEach((k) => { if (f[k]) f[k].value = s[k] === null || s[k] === undefined ? "" : s[k]; });
      f.api_key.value = "";
      f.api_key.placeholder = s.api_key_masked ? `ذخیره شده: ${s.api_key_masked}` : "کلیدی تنظیم نشده است";
      const r = $("#riskForm");
      ["max_position_pct", "max_order_value_pct", "min_confidence", "min_data_coverage", "daily_loss_limit_pct", "max_trades_per_day",
        "trailing_atr_mult", "stop_basis", "entry_mode", "stop_cooldown_cycles", "strategy_mode"]
        .forEach((k) => { if (r[k]) r[k].value = s[k]; });
    } catch (e) { setMsg($("#aiMsg"), "خطا: " + e.message, "err"); }
    try {
      const l = await api("/api/live/settings");
      const f = $("#liveAiForm");
      f.ai_interval_minutes.value = l.ai_interval_minutes;
      f.ai_max_calls_per_cycle.value = l.ai_max_calls_per_cycle;
    } catch (e) { /* optional */ }
  };
  $("#aiForm").addEventListener("submit", (ev) => {
    ev.preventDefault();
    const f = formData(ev.target);
    const values = {
      mode: f.mode, provider: f.provider, base_url: f.base_url, model: f.model,
      temperature: numOrNull(f.temperature), max_tokens: numOrNull(f.max_tokens),
      timeout_seconds: numOrNull(f.timeout_seconds), max_concurrent_calls: numOrNull(f.max_concurrent_calls),
      interval_minutes: numOrNull(f.interval_minutes),
    };
    Object.keys(values).forEach((k) => { if (values[k] === null || values[k] === "") delete values[k]; });
    busy(ev.target.querySelector("button[type=submit]"), async () => {
      await post("/api/agent/settings", { values, api_key: f.api_key || null });
      setMsg($("#aiMsg"), "تنظیمات ذخیره شد.", "ok");
      await loaders.ai();
    });
  });
  $("#aiTest").addEventListener("click", (ev) => busy(ev.currentTarget, async () => {
    const t0 = performance.now();
    const r = await post("/api/agent/test-llm");
    const ms = Math.round(performance.now() - t0);
    setMsg($("#aiMsg"), `${r.ok ? "اتصال برقرار است" : "اتصال ناموفق"} · ${fa(ms)} میلی‌ثانیه · ${r.message || ""}`, r.ok ? "ok" : "err");
  }));
  $("#liveAiForm").addEventListener("submit", (ev) => {
    ev.preventDefault();
    const f = formData(ev.target);
    busy(ev.target.querySelector("button"), async () => {
      await post("/api/live/settings", { ai_interval_minutes: numOrNull(f.ai_interval_minutes), ai_max_calls_per_cycle: numOrNull(f.ai_max_calls_per_cycle) });
      toast("ذخیره شد.", "ok");
    });
  });
  $("#riskForm").addEventListener("submit", (ev) => {
    ev.preventDefault();
    const f = formData(ev.target);
    const values = {};
    Object.entries(f).forEach(([k, v]) => {
      if (k === "stop_basis" || k === "entry_mode" || k === "strategy_mode") { if (v) values[k] = v; return; }
      const n = numOrNull(v); if (n !== null) values[k] = n;
    });
    busy(ev.target.querySelector("button"), async () => {
      await post("/api/agent/settings", { values });
      toast("محدودیت‌ها ذخیره شد.", "ok");
    });
  });

  // ---------------------------------------------------------------- system
  loaders.system = async function () {
    const box = $("#healthBody");
    try {
      const res = await fetch("/api/health");
      const h = await res.json();
      const jobs = (h.schedulers || []).flatMap((s) => s.jobs || []);
      box.innerHTML = `<dl class="dl">
        <dt>وضعیت</dt><dd>${h.status === "ok" ? '<span class="badge pos">سالم</span>' : `<span class="badge neg">خطا</span> ${esc(h.error || "")}`}</dd>
        <dt>صندوق‌ها</dt><dd>${fa(h.funds)}</dd><dt>ردیف‌های قیمت</dt><dd>${fa(h.price_rows)}</dd>
        <dt>آخرین روز داده</dt><dd>${esc(h.last_price_date || "—")}</dd><dt>زمان سرور (UTC)</dt><dd class="ltr">${esc(h.time || "")}</dd></dl>
        <h3>زمان‌بندها</h3>
        <div class="table-wrap"><table class="table"><thead><tr><th>کار</th><th>اجرای بعدی</th></tr></thead>
        <tbody>${jobs.map((j) => `<tr><td class="ltr">${esc(j.id)}</td><td class="ltr">${esc(j.next_run || "متوقف")}</td></tr>`).join("") || empty(2, "زمان‌بندی در این پروسه اجرا نمی‌شود (ENABLE_SCHEDULERS=1 را در .env بگذارید).")}</tbody></table></div>`;
    } catch (e) { box.innerHTML = `<p class="neg">خطا: ${esc(e.message)}</p>`; }
  };
  $("#healthBtn").addEventListener("click", () => loaders.system());

  // ---------------------------------------------------------------- chrome
  function applyTheme(t) { document.documentElement.dataset.theme = t; store.set("theme", t); }
  $("#themeBtn").addEventListener("click", () => applyTheme(document.documentElement.dataset.theme === "light" ? "dark" : "light"));
  $("#menuBtn").addEventListener("click", () => $("#sidebar").classList.toggle("open"));
  applyTheme(store.get("theme") || "dark");

  // Make sure the CSRF cookie exists before the first POST, then start.
  loadHeader();
  route();
})();
