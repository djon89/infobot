"use strict";
// Приложение внутри Telegram: библиотека, каналы, плейлисты, профиль. Данные — /api (app/web/api.py).
const tg = window.Telegram ? window.Telegram.WebApp : null;
const $ = (sel, el = document) => el.querySelector(sel);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const ICON = { summary: "📝", transcript: "📄", download: "⬇️" };
const MODES = { summary: "📝 Конспекты", download: "⬇️ Скачивать", both: "📝 + ⬇️" };
const state = { tab: "library", filter: "a", page: 0, q: "", me: null, items: [], pages: 1 };

// ---------- связь с сервером ----------
async function api(path, opts = {}) {
  const res = await fetch(path, {
    method: opts.method || "GET",
    headers: { "X-Init-Data": tg ? tg.initData : "", "Content-Type": "application/json" },
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  if (res.status === 401) throw new Error("Откройте приложение из чата с ботом.");
  if (res.status === 403) throw new Error("Бот сейчас работает в закрытом режиме.");
  if (!res.ok) throw new Error("Не получилось — попробуйте ещё раз.");
  return res.json();
}

function haptic(kind) { try { tg && tg.HapticFeedback.notificationOccurred(kind); } catch (e) { /* нет — не важно */ } }

let toastTimer = null;
function toast(text, withChat) {
  const el = $("#toast");
  el.innerHTML = `<span style="flex:1">${esc(text)}</span>` + (withChat ? `<button id="toChat">В чат</button>` : "");
  el.hidden = false;
  if (withChat) $("#toChat").onclick = () => tg ? tg.close() : null;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 4500);
}

function sheet(html, bind) {
  const el = $("#sheet");
  delete el.dataset.vid;
  $(".sheet-body", el).innerHTML = html;
  el.hidden = false;
  el.onclick = (e) => { if (e.target === el) closeSheet(); };
  if (bind) bind($(".sheet-body", el));
}
function closeSheet() { $("#sheet").hidden = true; delete $("#sheet").dataset.vid; }

function when(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  return d.toLocaleDateString("ru-RU", { day: "numeric", month: "short" });
}
function ts(t) {
  t = Math.max(0, Math.round(t || 0));
  const h = Math.floor(t / 3600), m = Math.floor((t % 3600) / 60), s = t % 60;
  return (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + String(s).padStart(2, "0");
}
function openLink(url) { if (tg) tg.openLink(url); else window.open(url, "_blank"); }

// ---------- карточки видео ----------
function badges(marks) {
  return Object.keys(ICON).filter((k) => k in (marks || {})).map((k) => `<span class="badge">${ICON[k]}</span>`).join("");
}
function card(v, quick) {
  const bg = v.thumb ? `style="background-image:url('${esc(v.thumb)}')"` : "";
  return `<div class="card" data-vid="${esc(v.video_id)}">
    <div class="thumb" ${bg}><div class="badges">${badges(v.marks)}</div></div>
    <div class="meta"><div class="title">${esc(v.title)}</div>
      <div class="sub">${esc(v.author || v.channel || "")}${v.published_at ? " · " + when(v.published_at) : ""}</div></div>
    ${quick ? `<div class="quick"><button data-act="summary">📝 Конспект</button><button data-act="download">⬇️ Скачать</button></div>` : ""}
  </div>`;
}
function bindCards(root) {
  root.querySelectorAll(".card").forEach((c) => {
    c.onclick = (e) => {
      const act = e.target.closest("[data-act]");
      if (act) { e.stopPropagation(); doAction(c.dataset.vid, act.dataset.act, "d"); return; }
      openVideo(c.dataset.vid);
    };
  });
}

// ---------- вкладки ----------
async function render() {
  document.querySelectorAll(".tabs button").forEach((b) => b.classList.toggle("on", b.dataset.tab === state.tab));
  const view = $("#view");
  try {
    if (state.tab === "library") await renderLibrary(view);
    else if (state.tab === "channels") await renderChannels(view);
    else if (state.tab === "playlists") await renderPlaylists(view);
    else await renderProfile(view);
  } catch (err) {
    view.innerHTML = `<div class="empty">${esc(err.message)}</div>`;
  }
}

async function renderLibrary(view, append) {
  if (!append) { state.page = 0; view.innerHTML = `<div class="empty">Загрузка…</div>`; }
  const q = encodeURIComponent(state.q);
  const data = await api(`/api/library?filter=${state.filter}&page=${state.page}&q=${q}`);
  state.items = append ? state.items.concat(data.items) : data.items;
  state.pages = data.pages;
  const c = data.counts;
  const chips = [["a", "Все", c.a], ["s", "📝 Конспекты", c.s], ["d", "⬇️ Скачанные", c.d], ["t", "📄 Тексты", c.t]]
    .map(([k, label, n]) => `<button class="chip ${state.filter === k ? "on" : ""}" data-f="${k}">${label} ${n || 0}</button>`).join("");
  if (!c.a) {
    view.innerHTML = `<div class="empty">📚 Библиотека пока пуста.<br>Вставьте сверху ссылку на видео — сделаю конспект,
      текст или скачаю. Всё, что вы получаете, собирается здесь.</div>`;
    return;
  }
  view.innerHTML = `<div class="chips">${chips}</div>`
    + (state.q ? `<div class="hint" style="margin-bottom:8px">Поиск: «${esc(state.q)}» · <a href="#" id="clearQ">сбросить</a></div>` : "")
    + (state.items.length ? `<div class="grid">${state.items.map((v) => card(v)).join("")}</div>` : `<div class="empty">Ничего не нашлось.</div>`)
    + (state.page + 1 < state.pages ? `<button class="more" id="more">Показать ещё</button>` : "");
  view.querySelectorAll("[data-f]").forEach((b) => { b.onclick = () => { state.filter = b.dataset.f; renderLibrary(view); }; });
  const clear = $("#clearQ", view);
  if (clear) clear.onclick = (e) => { e.preventDefault(); state.q = ""; $("#linkInput").value = ""; renderLibrary(view); };
  const more = $("#more", view);
  if (more) more.onclick = () => { state.page += 1; renderLibrary(view, true); };
  bindCards(view);
}

async function renderChannels(view) {
  view.innerHTML = `<div class="empty">Загрузка…</div>`;
  const data = await api("/api/channels");
  if (!data.channels.length) {
    view.innerHTML = `<div class="empty">📺 Вы пока не следите за каналами.<br>Вставьте сверху ссылку на YouTube-канал —
      буду каждый день присылать сводку его новых видео, а здесь будет лента.</div>`;
    return;
  }
  const chans = data.channels.map((c) => `<div class="row"><div class="grow"><div class="name">${esc(c.title)}</div></div>
    <button class="x" data-unfollow="${esc(c.id)}" aria-label="Отписаться">✕</button></div>`).join("");
  view.innerHTML = `<div class="section"><h3>Каналы · ${data.channels.length}${data.limit ? " из " + data.limit : ""}</h3>${chans}</div>
    <h3 style="margin:16px 2px 10px">Новые видео</h3>
    ${data.feed.length ? `<div class="grid">${data.feed.map((v) => card(v, true)).join("")}</div>` : `<div class="empty">Новых видео пока нет.</div>`}`;
  view.querySelectorAll("[data-unfollow]").forEach((b) => {
    b.onclick = () => confirmThen("Больше не следить за этим каналом?", async () => {
      await api(`/api/channels/${encodeURIComponent(b.dataset.unfollow)}`, { method: "DELETE" });
      renderChannels(view);
    });
  });
  bindCards(view);
}

async function renderPlaylists(view) {
  view.innerHTML = `<div class="empty">Загрузка…</div>`;
  const data = await api("/api/playlists");
  const howto = `<div class="section"><h3>Как это работает</h3>
    <p class="hint">Создайте на YouTube плейлист, откройте доступ («Открытый» или «По ссылке») и вставьте ссылку на него
    сверху. Всё, что вы туда добавите, я пришлю в чат сам — конспектом, файлом или и тем и другим. Проверяю раз в ${data.minutes} мин.</p>
    <p class="hint">Удобно завести два: в один кидать то, что хотите прочитать, в другой — что посмотреть без интернета.
    Например, перед перелётом.</p></div>`;
  if (!data.playlists.length) { view.innerHTML = howto; return; }
  view.innerHTML = `<div class="section"><h3>Плейлисты · ${data.playlists.length}${data.slots ? " из " + data.slots : ""}</h3>
    ${data.playlists.map((p) => `<div class="row" style="display:block">
      <div style="display:flex;align-items:center;gap:8px"><div class="grow"><div class="name">${esc(p.title || "Проверяю…")}</div>
        <div class="hint">${p.videos} видео · прислал ${p.done}${p.pending ? " · ждут лимита " + p.pending : ""}</div></div>
        <button class="x" data-stop="${p.id}">✕</button></div>
      <div class="seg">${Object.entries(MODES).map(([m, t]) => `<button data-pl="${p.id}" data-mode="${m}" class="${p.mode === m ? "on" : ""}">${t}</button>`).join("")}</div>
    </div>`).join("")}</div>` + howto;
  view.querySelectorAll("[data-mode]").forEach((b) => {
    b.onclick = async () => { await api(`/api/playlists/${b.dataset.pl}`, { method: "POST", body: { mode: b.dataset.mode } }); haptic("success"); renderPlaylists(view); };
  });
  view.querySelectorAll("[data-stop]").forEach((b) => {
    b.onclick = () => confirmThen("Перестать следить за плейлистом?", async () => {
      await api(`/api/playlists/${b.dataset.stop}`, { method: "DELETE" }); renderPlaylists(view);
    });
  });
}

async function renderProfile(view) {
  view.innerHTML = `<div class="empty">Загрузка…</div>`;
  const me = state.me = await api("/api/me");
  const lim = (b, name) => {
    const x = me.limits[b];
    if (x.limit === null) return `<p>${name}: без ограничений</p>`;
    const pct = Math.min(100, Math.round((x.used / Math.max(1, x.limit)) * 100));
    return `<p style="margin:10px 0 0">${name}: ${x.used} из ${x.limit}${x.bonus ? ` · бонусы ${x.bonus}` : ""}</p><div class="bar"><i style="width:${pct}%"></i></div>`;
  };
  const plan = me.plan;
  const until = plan.until ? ` до ${when(plan.until)}${plan.auto_renew ? " · продлевается сам" : ""}` : "";
  const prices = (me.prices || []).map((p) => `<button class="btn" data-buy="${p.key}">⭐ ${esc(p.title)} — ${p.rub} ₽
      <small>${p.stars} ⭐${p.old_rub ? ` · вместо ${p.old_rub} ₽` : ""}${p.saving ? ` · выгоднее на ${p.saving}%` : ""}${p.until ? ` · до ${when(p.until)}` : ""}</small></button>`).join("");
  view.innerHTML = `<div class="section"><h3>${plan.key === "premium" ? "⭐" : plan.key === "owner" ? "👑" : "🆓"} ${esc(plan.title)}${until}</h3>
      <div class="hint">За ${me.limits.days} дн.${me.limits.reset_at ? ` · обновятся ${when(me.limits.reset_at)}` : ""}</div>
      ${lim("summary", "📝 Конспекты")}${lim("download", "⬇️ Скачивания")}</div>
    ${prices ? `<div class="section"><h3>Премиум</h3><div class="hint">Больше конспектов и скачиваний, видео в полном качестве,
      короткие видео без лимита, без очереди. Оплата — звёздами Telegram.</div>${prices}</div>` : ""}
    ${me.invite ? `<div class="section"><h3>🎁 Пригласить друга</h3><div class="hint">Друг получит подарок, а вы — бонусы,
      когда он начнёт пользоваться ботом.</div><button class="btn ghost" id="share">Отправить приглашение</button></div>` : ""}
    <div class="section"><h3>Что я умею</h3><div class="hint">Конспекты и тексты YouTube-видео, скачивание с YouTube и других
      площадок: ${esc(me.platforms)}. Сводки каналов и плейлисты для автозагрузки.</div></div>`;
  view.querySelectorAll("[data-buy]").forEach((b) => {
    b.onclick = async () => {
      const r = await api(`/api/invoice/${b.dataset.buy}`, { method: "POST" });
      if (!r.ok) { toast(r.error); return; }
      if (tg && tg.openInvoice) tg.openInvoice(r.url, (status) => { if (status === "paid") { haptic("success"); toast("Премиум подключён!"); renderProfile(view); } });
      else openLink(r.url);
    };
  });
  const share = $("#share", view);
  if (share) share.onclick = () => {
    const url = `https://t.me/share/url?url=${encodeURIComponent(me.invite)}&text=${encodeURIComponent("Бот делает конспекты YouTube-видео и скачивает видео — попробуй:")}`;
    tg ? tg.openTelegramLink(url) : openLink(url);
  };
}

function confirmThen(text, fn) {
  if (tg && tg.showConfirm) tg.showConfirm(text, (ok) => { if (ok) fn(); });
  else if (window.confirm(text)) fn();
}

// ---------- страница видео ----------
function hsize(n, exact) {
  if (!n) return "";
  const v = n >= 1024 ** 3 ? (n / 1024 ** 3).toFixed(1) + " ГБ" : Math.max(1, Math.round(n / 1024 ** 2)) + " МБ";
  return (exact ? "" : "~") + v;
}
function tile(id, icon, label, sub, primary) {
  return `<button class="tile${primary ? " primary" : ""}" id="${id}"><span class="ic">${icon}</span>
    <span class="tx"><b>${esc(label)}</b>${sub ? `<small>${esc(sub)}</small>` : ""}</span></button>`;
}
function dlSub(v) {
  const q = (v.qualities || []).find((x) => x.default) || null;
  if (v.sizes_pending && !(q && q.size)) return (q ? q.label + " · " : "") + "считаю размер…";
  if (!q) return "Выбрать качество";
  return q.label + (q.size ? " · " + hsize(q.size, q.exact) : "") + (q.cached ? " · сразу" : "");
}

let current = null;   // открытое видео (для обновления размеров)

async function openVideo(vid) {
  const page = $("#page");
  page.hidden = false;
  page.scrollTop = 0;
  page.innerHTML = `<div class="empty">Загрузка…</div>`;
  if (tg) { tg.BackButton.show(); }
  try {
    const v = await api(`/api/video/${encodeURIComponent(vid)}`);
    current = v;
    renderVideo(page, v);
    if (v.sizes_pending) pollSizes(v);
  } catch (err) {
    page.innerHTML = `<div class="empty">${esc(err.message)}</div>`;
  }
}

function renderVideo(page, v) {
  const vid = v.video_id, d = v.downloaded;
  const status = [];
  if (d) status.push(`<span class="chip ok">✅ ${d.audio ? "Звук скачан" : "Скачано · " + esc(d.label)}${d.size ? " · " + hsize(d.size, true) : ""}</span>`);
  if (v.summary_html) status.push(`<span class="chip">📝 Конспект есть</span>`);
  if (v.marks && "transcript" in v.marks) status.push(`<span class="chip">📄 Текст есть</span>`);
  const tiles = [];
  if (d && d.ready) tiles.push(tile("tResend", "📨", d.audio ? "Звук в чат" : "Видео в чат", "Уже скачано · придёт сразу", true));
  if (v.can_summary) {
    if (v.summary_html) tiles.push(tile("tRead", "📝", "Конспект", "Читать ниже ↓"));
    else tiles.push(tile("tSummary", "📝", v.summary_ready ? "Получить конспект" : "Сделать конспект",
      v.summary_ready ? "Готов · придёт сразу" : "Придёт в чат", !(d && d.ready)));
  }
  tiles.push(tile("tDownload", "⬇️", d ? "Скачать ещё" : "Скачать", dlSub(v), !v.can_summary && !(d && d.ready)));
  if (v.can_summary) tiles.push(tile("tText", "📄", "Текст видео", "Файлом в чат"));
  tiles.push(tile("tOrig", "▶️", v.site, "Смотреть видео"));
  if (v.tag) tiles.push(tile("tTag", "🔖", v.tag, "Всё по видео в чате"));
  let summary = "";
  if (v.summary_html) {
    summary = `<div class="sumwrap" id="sum">`
      + (v.short_html ? `<div class="seg"><button class="on" data-sv="full">Полный конспект</button><button data-sv="short">⚡ Коротко</button></div>` : "")
      + `<article class="sum" id="sumBody">${v.summary_html}</article></div>`;
  } else if (!v.can_summary) {
    summary = `<div class="section hint">Для видео с ${esc(v.site)} делаю только скачивание — конспекты пока для YouTube.</div>`;
  }
  page.innerHTML = (v.thumb ? `<div class="hero" style="background-image:url('${esc(v.thumb.replace("mqdefault", "hqdefault"))}')"></div>` : "")
    + `<div class="head"><h1>${esc(v.title)}</h1><div class="hint">${esc(v.author || "")}${v.author ? " · " : ""}${esc(v.site)}</div>
       ${status.length ? `<div class="status">${status.join("")}</div>` : ""}</div>
       <div class="tiles">${tiles.join("")}</div>${summary}`;
  const on = (id, fn) => { const el = $("#" + id, page); if (el) el.onclick = fn; };
  on("tResend", () => resend(v));
  on("tRead", () => { const s = $("#sum", page); if (s) page.scrollTo({ top: s.offsetTop - 8, behavior: "smooth" }); });
  on("tSummary", () => doAction(vid, "summary", "d"));
  on("tDownload", () => chooseQuality(v));
  on("tText", () => doAction(vid, "transcript", "d"));
  on("tOrig", () => openLink(v.url));
  on("tTag", () => sendTag(v));
  page.querySelectorAll("[data-sv]").forEach((b) => {
    b.onclick = () => {
      page.querySelectorAll("[data-sv]").forEach((x) => x.classList.toggle("on", x === b));
      $("#sumBody", page).innerHTML = b.dataset.sv === "short" ? v.short_html : v.summary_html;
    };
  });
  const body = $("#sumBody", page);
  if (body) body.onclick = (e) => {
    const a = e.target.closest("a[href]");
    if (a) { e.preventDefault(); openLink(a.href); }
  };
}

async function pollSizes(v) {
  for (let i = 0; i < 15 && current === v; i++) {
    await new Promise((r) => setTimeout(r, 2000));
    if (current !== v || $("#page").hidden) return;
    try {
      const r = await api(`/api/video/${encodeURIComponent(v.video_id)}/sizes`);
      if (r.pending) continue;
      v.qualities = r.qualities;
      v.sizes_pending = false;
      const t = $("#tDownload small");
      if (t) t.textContent = dlSub(v);
      if (!$("#sheet").hidden && $("#sheet").dataset.vid === v.video_id) chooseQuality(v);
      return;
    } catch (e) { return; }
  }
  v.sizes_pending = false;
  const t = $("#tDownload small");
  if (t) t.textContent = dlSub(v);
}

async function resend(v) {
  toast("Отправляю в чат…");
  try {
    const r = await api(`/api/video/${encodeURIComponent(v.video_id)}/resend`, { method: "POST" });
    if (r.ok) { haptic("success"); toChat(r.message); return; }
    haptic("warning");
    toast(r.message);
    if (r.reason === "no_file") chooseQuality(v);
  } catch (err) { toast(err.message); }
}

async function sendTag(v) {
  toast("Отправляю в чат…");
  try {
    const r = await api(`/api/video/${encodeURIComponent(v.video_id)}/tag`, { method: "POST" });
    haptic("success");
    toChat(r.message);
  } catch (err) { toast(err.message); }
}

// Сообщение уже в чате — сворачиваем приложение, чтобы человек сразу его увидел.
function toChat(text) {
  toast(text, true);
  if (tg) setTimeout(() => tg.close(), 700);
}

function closePage() {
  current = null;
  $("#page").hidden = true;
  if (tg) tg.BackButton.hide();
}

function chooseQuality(v) {
  const qs = v.qualities || [];
  const mk = (q) => q.locked ? "💎" : q.gift ? "🎁" : q.cached ? "⚡" : q.key === "audio" ? "🎵" : "⬇️";
  const legend = [];
  if (qs.some((q) => mk(q) === "⚡")) legend.push("⚡ — уже готово, придёт сразу");
  if (qs.some((q) => q.size && !q.exact)) legend.push("~ — примерный размер");
  if (qs.some((q) => q.locked)) legend.push("💎 — в Премиуме");
  if (qs.some((q) => q.gift)) legend.push("🎁 — бонусное скачивание в HD");
  if (qs.some((q) => q.parts)) legend.push("✂️ — придёт несколькими частями");
  const rows = qs.map((q) => {
    const mark = mk(q);
    const size = q.size ? hsize(q.size, q.exact) : (v.sizes_pending ? "…" : "");
    return `<button class="qrow${q.default && !q.locked ? " def" : ""}${q.locked ? " locked" : ""}" data-q="${q.key}" data-locked="${q.locked ? 1 : ""}">
      <span class="qm">${mark}</span><span class="ql">${esc(q.label)}${q.default ? ` <small>по умолчанию</small>` : ""}</span>
      <span class="qs">${q.parts ? "✂️ " : ""}${size}</span></button>`;
  }).join("");
  sheet(`<h3>⬇️ Скачать</h3><div class="hint">Файл придёт в чат с ботом.${v.sizes_pending ? " ⏳ Считаю размеры…" : ""}</div>
    <div class="qlist">${rows}</div>${legend.length ? `<div class="hint legend">${legend.join(" · ")}</div>` : ""}`,
    (el) => el.querySelectorAll("[data-q]").forEach((b) => {
      b.onclick = () => {
        closeSheet();
        if (b.dataset.locked) { premiumHint("Это качество — в Премиуме."); return; }
        doAction(v.video_id, "download", b.dataset.q);
      };
    }));
  $("#sheet").dataset.vid = v.video_id;
}

function premiumHint(text) {
  sheet(`<h3>⭐ Премиум</h3><p>${esc(text)}</p><div class="hint">В Премиуме — видео в полном качестве, больше конспектов
    и скачиваний, короткие видео без лимита и без очереди.</div><button class="btn" id="goPrem">Смотреть тарифы</button>`,
    (el) => { $("#goPrem", el).onclick = () => { closeSheet(); closePage(); state.tab = "profile"; render(); }; });
}

async function doAction(vid, action, quality) {
  try {
    const r = await api(`/api/video/${encodeURIComponent(vid)}/action`, { method: "POST", body: { action, quality } });
    if (r.ok) { haptic("success"); toast(r.message, true); return; }
    haptic("warning");
    premiumHint(r.message);
  } catch (err) { toast(err.message); }
}

// ---------- строка сверху: ссылка или поиск ----------
async function onLink(e) {
  e.preventDefault();
  const text = $("#linkInput").value.trim();
  if (!text) return;
  const looksLikeLink = /https?:\/\/|\.(com|ru|be|tv|me|video)\//i.test(text);
  if (!looksLikeLink) { state.q = text; state.tab = "library"; closePage(); render(); return; }
  try {
    const r = await api("/api/link", { method: "POST", body: { text } });
    $("#linkInput").value = "";
    if (r.kind === "video") openVideo(r.video_id);
    else if (r.kind === "playlist") choosePlaylistMode(r.playlist_id);
    else if (r.kind === "channel") { toast(r.message, true); }
    else toast(r.message);
  } catch (err) { toast(err.message); }
}

function choosePlaylistMode(pid) {
  sheet(`<h3>📋 Плейлист для автозагрузки</h3><div class="hint">Всё, что вы добавите в плейлист, я пришлю в чат сам. Что делать с новыми видео?</div>`
    + Object.entries(MODES).map(([m, t]) => `<button class="btn ${m === "both" ? "" : "ghost"}" data-mode="${m}">${t}</button>`).join(""),
    (el) => el.querySelectorAll("[data-mode]").forEach((b) => {
      b.onclick = async () => {
        closeSheet();
        const r = await api("/api/playlists", { method: "POST", body: { playlist_id: pid, mode: b.dataset.mode } });
        toast(r.message, r.ok);
        if (r.ok) { state.tab = "playlists"; render(); }
      };
    }));
}

// ---------- запуск ----------
function start() {
  if (tg) {
    tg.ready();
    tg.expand();
    try { if (tg.disableVerticalSwipes) tg.disableVerticalSwipes(); } catch (e) { /* старый Telegram */ }
    tg.BackButton.onClick(() => { if (!$("#sheet").hidden) closeSheet(); else closePage(); });
  }
  document.querySelectorAll(".tabs button").forEach((b) => { b.onclick = () => { state.tab = b.dataset.tab; closePage(); render(); }; });
  $("#linkForm").addEventListener("submit", onLink);
  const startParam = tg && tg.initDataUnsafe ? tg.initDataUnsafe.start_param : "";
  if (startParam && startParam.startsWith("v_")) openVideo(startParam.slice(2));
  render();
}
start();
