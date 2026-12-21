"use strict";
// Приложение внутри Telegram: библиотека, каналы, плейлисты, профиль. Данные — /api (app/web/api.py).
const tg = window.Telegram ? window.Telegram.WebApp : null;
const $ = (sel, el = document) => el.querySelector(sel);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const ICON = { summary: "📝", transcript: "📄", download: "⬇️" };
const MODES = { summary: "📝 Конспекты", download: "⬇️ Скачивать", both: "📝 + ⬇️" };
const state = { tab: "library", filter: "a", page: 0, q: "", me: null, items: [], pages: 1, sel: null, dirty: false };
const VIEWS = [["a", "Все"], ["s", "📝 Конспекты"], ["d", "⬇️ Скачанные"], ["t", "📄 Тексты"], ["z", "🗄 Архив"]];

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
function toast(text, action) {
  // action: {label, fn} — кнопка в сообщении (например, «Отменить»)
  const el = $("#toast");
  const act = action || null;
  el.innerHTML = `<span style="flex:1">${esc(text)}</span>` + (act ? `<button id="toastAct">${esc(act.label)}</button>` : "");
  el.hidden = false;
  if (act) $("#toastAct").onclick = () => { el.hidden = true; act.fn(); };
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, act ? 6000 : 4500);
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
function statusLine(marks) {
  marks = marks || {};
  const out = [];
  if ("summary" in marks) out.push(`<span>📝 конспект</span>`);
  if ("download" in marks) out.push(`<span>⬇️ ${esc(marks.download || "скачано")}</span>`);
  if ("transcript" in marks) out.push(`<span>📄 текст</span>`);
  return out.length ? `<div class="st">${out.join("")}</div>` : "";
}
function card(v, quick) {
  const bg = v.thumb ? `style="background-image:url('${esc(v.thumb)}')"` : "";
  const picked = state.sel && state.sel.has(v.video_id);
  return `<div class="card${picked ? " picked" : ""}" data-vid="${esc(v.video_id)}">
    <div class="thumb" ${bg}>${state.sel ? `<span class="check">${picked ? "✓" : ""}</span>` : ""}</div>
    <div class="meta"><div class="title">${esc(v.title)}</div>
      <div class="sub">${esc(v.author || v.channel || "")}${v.published_at ? " · " + when(v.published_at) : ""}</div>
      ${quick ? "" : statusLine(v.marks)}</div>
    ${quick ? `<div class="quick"><button data-act="summary">📝 Конспект</button><button data-act="download">⬇️ Скачать</button></div>` : ""}
  </div>`;
}
function bindCards(root, selectable) {
  root.querySelectorAll(".card").forEach((c) => {
    let pressTimer = null, longPressed = false;
    if (selectable) {
      const cancel = () => clearTimeout(pressTimer);
      c.addEventListener("pointerdown", () => {
        longPressed = false;
        pressTimer = setTimeout(() => { longPressed = true; haptic("success"); startSelect(c.dataset.vid); }, 550);
      });
      ["pointerup", "pointerleave", "pointercancel", "scroll"].forEach((ev) => c.addEventListener(ev, cancel));
      c.addEventListener("contextmenu", (e) => e.preventDefault());
    }
    c.onclick = (e) => {
      if (longPressed) { longPressed = false; return; }
      const act = e.target.closest("[data-act]");
      if (act) { e.stopPropagation(); doAction(c.dataset.vid, act.dataset.act, "d"); return; }
      if (selectable && state.sel) { toggleSelect(c.dataset.vid); return; }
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
  if (!append) { state.page = 0; if (!view.querySelector(".grid")) view.innerHTML = `<div class="empty">Загрузка…</div>`; }
  const q = encodeURIComponent(state.q);
  const data = await api(`/api/library?filter=${state.filter}&page=${state.page}&q=${q}`);
  state.items = append ? state.items.concat(data.items) : data.items;
  state.pages = data.pages;
  state.counts = data.counts;
  const c = data.counts;
  if (!c.a && !c.z) {
    endSelect(true);
    view.innerHTML = `<div class="empty">📚 Библиотека пока пуста.<br>Вставьте сверху ссылку на видео — сделаю конспект,
      текст или скачаю. Всё, что вы получаете, собирается здесь.</div>`;
    return;
  }
  const chips = VIEWS.filter(([k]) => k !== "z" || c.z || state.filter === "z")
    .map(([k, label]) => `<button class="chip ${state.filter === k ? "on" : ""}" data-f="${k}">${label} ${c[k] || 0}</button>`).join("");
  const emptyText = { z: "В архиве пусто. Прочитанное и ненужное можно убрать сюда — кнопкой «Выбрать» или со страницы видео." }[state.filter] || "Здесь пока пусто.";
  view.innerHTML = `<div class="chips">${chips}</div>`
    + `<div class="libbar"><span class="hint">${state.filter === "z" ? "🗄 Архив — скрыто из библиотеки" : ""}</span>
        ${state.items.length ? `<button class="selbtn" id="selBtn">${state.sel ? "Отмена" : "☑️ Выбрать"}</button>` : ""}</div>`
    + (state.q ? `<div class="hint" style="margin-bottom:8px">Поиск: «${esc(state.q)}» · <a href="#" id="clearQ">сбросить</a></div>` : "")
    + (state.items.length ? `<div class="grid">${state.items.map((v) => card(v)).join("")}</div>` : `<div class="empty">${state.q ? "Ничего не нашлось." : emptyText}</div>`)
    + (state.page + 1 < state.pages ? `<button class="more" id="more">Показать ещё</button>` : "");
  view.querySelectorAll("[data-f]").forEach((b) => { b.onclick = () => { state.filter = b.dataset.f; endSelect(true); remember({}); renderLibrary(view); }; });
  const clear = $("#clearQ", view);
  if (clear) clear.onclick = (e) => { e.preventDefault(); state.q = ""; $("#linkInput").value = ""; renderLibrary(view); };
  const more = $("#more", view);
  if (more) more.onclick = () => { state.page += 1; renderLibrary(view, true); };
  const sel = $("#selBtn", view);
  if (sel) sel.onclick = () => state.sel ? endSelect() : startSelect();
  bindCards(view, true);
  selectBar();
}

// ---------- выбор нескольких видео: прочитано, просмотрено, в архив ----------
function startSelect(vid) {
  if (!state.sel) state.sel = new Set();
  if (vid) state.sel.add(vid);
  redrawCards();
}
function endSelect(quiet) {
  state.sel = null;
  if (!quiet) redrawCards();
  selectBar();
}
function toggleSelect(vid) {
  if (state.sel.has(vid)) state.sel.delete(vid); else state.sel.add(vid);
  redrawCards();
}
function redrawCards() {
  const grid = $("#view .grid");
  if (grid) { grid.innerHTML = state.items.map((v) => card(v)).join(""); bindCards(grid, true); }
  const btn = $("#selBtn");
  if (btn) btn.textContent = state.sel ? "Отмена" : "☑️ Выбрать";
  selectBar();
}
function selectBar() {
  const bar = $("#selbar");
  document.body.classList.toggle("selecting", !!state.sel && state.tab === "library");
  if (!state.sel || state.tab !== "library") { bar.hidden = true; return; }
  const n = state.sel.size;
  const inArchive = state.filter === "z";
  bar.innerHTML = `<div class="selhead"><b>${n ? "Выбрано: " + n : "Выберите видео"}</b>
      <button id="selAll">${n === state.items.length ? "Снять все" : "Все"}</button></div>
    <div class="selacts">${inArchive
      ? `<button data-st="archived:0" class="arch" ${n ? "" : "disabled"}>↩️ Вернуть в библиотеку${n ? " · " + n : ""}</button>`
      : `<button data-st="archived:1" class="arch" ${n ? "" : "disabled"}>🗄 Убрать в архив${n ? " · " + n : ""}</button>`}</div>`;
  bar.hidden = false;
  $("#selAll", bar).onclick = () => {
    if (state.sel.size === state.items.length) state.sel.clear(); else state.items.forEach((v) => state.sel.add(v.video_id));
    redrawCards();
  };
  bar.querySelectorAll("[data-st]").forEach((b) => {
    b.onclick = () => {
      const [key, val] = b.dataset.st.split(":");
      markVideos([...state.sel], key, val === "1");
    };
  });
}

const STATE_DONE = { "read:true": "Отмечено прочитанным", "watched:true": "Отмечено просмотренным",
  "archived:true": "Убрано в архив", "archived:false": "Возвращено в библиотеку", "read:false": "Отметка снята",
  "watched:false": "Отметка снята" };

async function markVideos(ids, key, value, quiet) {
  if (!ids.length) return;
  try {
    await api("/api/library/state", { method: "POST", body: { video_ids: ids, [key]: value } });
    haptic("success");
    state.dirty = true;
    if (current && current.state && ids.includes(current.video_id)) {
      current.state[key] = value;
      renderVideo($("#page"), current, true);
    }
    if (!quiet) {
      const n = ids.length > 1 ? ` · ${ids.length}` : "";
      const undo = key === "archived" ? { label: "Отменить", fn: () => markVideos(ids, key, !value) } : null;
      toast(STATE_DONE[`${key}:${value}`] + n, undo);
    }
    if (state.tab === "library" && $("#page").hidden) { endSelect(true); renderLibrary($("#view")); }
  } catch (err) { toast(err.message); }
}

async function renderChannels(view, append, cached) {
  let data = cached ? state.chans : null;
  if (!data) {
    if (!append) { state.feedOffset = 0; if (!view.querySelector(".chanbox")) view.innerHTML = `<div class="empty">Загрузка…</div>`; }
    data = await api(`/api/channels?offset=${state.feedOffset || 0}`);
    state.feed = append ? (state.feed || []).concat(data.feed) : data.feed;
    state.chans = data;
  }
  const n = data.channels.length;
  const full = data.limit != null && n >= data.limit;
  // список каналов свёрнут в одну строку; без каналов — сразу открыт, с полем «добавить»
  const open = n === 0 || state.chansOpen;
  const list = data.channels.map((c) => `<div class="row"><div class="grow"><div class="name">${esc(c.title)}</div></div>
    <button class="x" data-unfollow="${esc(c.id)}" aria-label="Не следить">✕</button></div>`).join("");
  const add = `<form class="addch" id="addCh" autocomplete="off">
      <input id="addChIn" type="text" inputmode="url" placeholder="Ссылка на канал или @имя">
      <button type="submit">Добавить</button></form>
    <div class="hint addhint">${full ? `Место для каналов закончилось (${n} из ${data.limit}) — уберите ненужный ✕ или перейдите на Премиум.`
      : "Откройте канал в YouTube → «Поделиться» → «Копировать ссылку» и вставьте сюда. Подойдёт и ссылка на любое видео канала."}</div>`;
  const box = `<div class="chanbox${open ? " open" : ""}">
      <button class="chanhead" id="chanHead"><span class="ic">📺</span>
        <span class="grow"><b>Мои каналы</b> <span class="hint">${n}${data.limit != null ? " из " + data.limit : ""}</span></span>
        ${n ? `<span class="addlink" id="chanAdd">＋ Добавить</span><span class="chev">›</span>` : ""}</button>
      ${open ? `<div class="chanbody">${add}${list ? `<div class="chanlist">${list}</div>` : ""}</div>` : ""}</div>`;
  const howto = `<div class="section howto"><h3>Как это работает</h3>
      <p>Добавьте YouTube-каналы, которые смотрите. Здесь будет лента их новых видео (без Shorts), а раз в день бот
      пришлёт в чат короткую сводку: что вышло и о чём.</p>
      <p>Конспект или скачивание любого видео из ленты — одной кнопкой.${data.can_import ? ` Перенести все подписки
      из своего YouTube можно командой <b>/import</b> в чате.` : ""}</p></div>`;
  let feed;
  if (!n) feed = howto;
  else if (!state.feed.length) feed = `<div class="empty">Новых видео пока нет — они появятся, как только каналы что-то выпустят.</div>` + howto;
  else feed = `<h3 class="feedhead">Новые видео с ваших каналов</h3><div class="grid">${state.feed.map((v) => card(v, true)).join("")}</div>`
    + (data.feed.length >= 40 ? `<button class="more" id="moreFeed">Показать ещё</button>` : "")
    + (state.feed.length < 6 ? `<div class="hint feedtip">Видео пока немного. Добавьте ещё каналы — «＋ Добавить» вверху — и лента станет живее.</div>` : "");
  view.innerHTML = box + feed;

  $("#chanHead", view).onclick = (e) => {
    if (!n) return;
    const wantAdd = !!e.target.closest("#chanAdd");
    state.chansOpen = wantAdd ? true : !state.chansOpen;
    renderChannels(view, false, true).then(() => { if (wantAdd) { const i = $("#addChIn"); if (i) i.focus(); } });
  };
  const form = $("#addCh", view);
  if (form) form.onsubmit = (e) => { e.preventDefault(); addChannel(view, full); };
  view.querySelectorAll("[data-unfollow]").forEach((b) => {
    b.onclick = () => confirmThen("Больше не следить за этим каналом?", async () => {
      await api(`/api/channels/${encodeURIComponent(b.dataset.unfollow)}`, { method: "DELETE" });
      renderChannels(view);
    });
  });
  const more = $("#moreFeed", view);
  if (more) more.onclick = () => { state.feedOffset = (state.feedOffset || 0) + 40; renderChannels(view, true); };
  bindCards(view);
}

async function addChannel(view, full) {
  const input = $("#addChIn");
  const text = input.value.trim();
  if (!text) { input.focus(); return; }
  if (full) { premiumHint("Место для каналов закончилось. В Премиуме каналов больше."); return; }
  try {
    const before = state.chans ? state.chans.channels.length : 0;
    const r = await api("/api/channels", { method: "POST", body: { text } });
    if (!r.ok) {
      haptic("warning");
      if (r.reason === "limit") premiumHint(r.message); else toast(r.message);
      return;
    }
    input.value = "";
    haptic("success");
    toast("🔎 Ищу канал…");
    // канал добавляет фоновая задача — ждём, пока он появится в списке (обычно несколько секунд)
    for (let i = 0; i < 12; i++) {
      await new Promise((res) => setTimeout(res, 2000));
      if (state.tab !== "channels") return;
      const d = await api("/api/channels");
      if (d.channels.length > before) {
        const added = d.channels.find((c) => !state.chans.channels.some((o) => o.id === c.id));
        toast(`✅ Канал «${added ? added.title : "новый"}» добавлен`);
        renderChannels(view);
        return;
      }
    }
    toast("Ответ придёт в чат с ботом");
  } catch (err) { toast(err.message); }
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
  const shortLine = (l) => {
    if (l.short_unlimited) return `<p class="hint" style="margin-top:10px">⚡ Короткие ролики (до 5 мин) — без лимита, скачиваются сразу</p>`;
    const sh = l.short;
    if (!sh) return "";
    const pct = Math.min(100, Math.round((sh.used / Math.max(1, sh.limit)) * 100));
    return `<p style="margin:10px 0 0">⚡ Короткие ролики: ${sh.used} из ${sh.limit} бесплатно</p><div class="bar"><i style="width:${pct}%"></i></div>
      <div class="hint">Рилсы, TikTok, Shorts скачиваются сразу, без выбора качества. Эти ${sh.limit} — сверх лимита, дальше — из скачиваний.</div>`;
  };
  const plan = me.plan;
  const until = plan.until ? ` до ${when(plan.until)}${plan.auto_renew ? " · продлевается сам" : ""}` : "";
  const prices = (me.prices || []).map((p) => `<button class="btn" data-buy="${p.key}">⭐ ${esc(p.title)} — ${p.rub} ₽
      <small>${p.stars} ⭐${p.old_rub ? ` · вместо ${p.old_rub} ₽` : ""}${p.saving ? ` · выгоднее на ${p.saving}%` : ""}${p.until ? ` · до ${when(p.until)}` : ""}</small></button>`).join("");
  view.innerHTML = `<div class="section"><h3>${plan.key === "premium" ? "⭐" : plan.key === "owner" ? "👑" : "🆓"} ${esc(plan.title)}${until}</h3>
      <div class="hint">За ${me.limits.days} дн.${me.limits.reset_at ? ` · обновятся ${when(me.limits.reset_at)}` : ""}</div>
      ${lim("summary", "📝 Конспекты")}${lim("download", "⬇️ Скачивания")}${shortLine(me.limits)}</div>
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
  const cls = primary === true ? " primary" : primary ? " " + primary : "";
  return `<button class="tile${cls}" id="${id}"><span class="ic">${icon}</span>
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
  if (page.hidden) state.listY = window.scrollY;      // вернуться к тому же месту списка
  page.hidden = false;
  document.body.classList.add("paged");
  window.scrollTo(0, 0);
  page.innerHTML = `<div class="empty">Загрузка…</div>`;
  remember({ vid });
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

function renderVideo(page, v, keepScroll) {
  const y = window.scrollY;
  const vid = v.video_id, d = v.downloaded;
  const status = [];
  if (d) status.push(`<span class="chip ok">✅ ${d.audio ? "Звук скачан" : "Скачано · " + esc(d.label)}${d.size ? " · " + hsize(d.size, true) : ""}</span>`);
  if (v.summary_html) status.push(`<span class="chip">📝 Конспект есть</span>`);
  if (v.marks && "transcript" in v.marks) status.push(`<span class="chip">📄 Текст есть</span>`);
  if (v.state && v.state.archived) status.push(`<span class="chip">🗄 В архиве</span>`);
  const tiles = [];
  const si = v.summary_info;
  if (v.can_summary && v.summary_html) {
    tiles.push(tile("tRead", "📝", "Конспект", `Читать ↓${si ? " · " + si.minutes + " мин" : ""}`, true));
  }
  if (d && d.ready) tiles.push(tile("tResend", "📨", d.audio ? "Звук в чат" : "Видео в чат", "Уже скачано · придёт сразу", v.summary_html ? "ok" : true));
  if (v.can_summary) {
    if (v.summary_html) { /* плитка «Конспект» уже первая */ }
    else tiles.push(tile("tSummary", "📝", v.summary_ready ? "Получить конспект" : "Сделать конспект",
      v.summary_ready ? "Готов · придёт сразу" : "Придёт в чат", !(d && d.ready)));
  }
  if (!v.is_file) tiles.push(tile("tDownload", "⬇️", d ? "Скачать ещё" : "Скачать", dlSub(v), !v.can_summary && !(d && d.ready)));
  if (v.can_summary) tiles.push(tile("tText", "📄", "Текст видео", "Файлом в чат"));
  // второстепенное — мелкими ссылками, не плитками
  const minor = v.url ? [`<button class="lnk" id="tOrig">▶️ Открыть на ${esc(v.site)}</button>`] : [];
  if (v.tag) minor.push(`<button class="lnk" id="tTag">🔖 ${esc(v.tag)} — всё по видео в чате</button>`);
  let summary = "";
  if (v.summary_html) {
    const facts = ["сделан ботом по тексту видео"];
    if (si && si.ideas) facts.push(`${si.ideas} ${plural(si.ideas, "идея", "идеи", "идей")}`);
    if (si) facts.push(`~${si.minutes} мин чтения`);
    summary = `<section class="sumwrap" id="sum">
      <div class="sumhead"><div class="kicker">📝 Конспект видео</div><div class="facts">${facts.join(" · ")}</div>
        ${v.short_html ? `<div class="seg"><button class="on" data-sv="full">Полный</button><button data-sv="short">⚡ Коротко</button></div>` : ""}</div>
      <article class="sum" id="sumBody">${v.summary_html}</article>
      ${v.state ? `<div class="sumend"><div class="archbox" data-arch></div></div>` : ""}</section>`;
  } else if (!v.can_summary) {
    summary = `<div class="section hint">Для видео с ${esc(v.site)} делаю только скачивание — конспекты пока для YouTube.</div>`;
  }
  page.innerHTML = (v.thumb ? `<div class="hero" style="background-image:url('${esc(v.thumb.replace("mqdefault", "hqdefault"))}')"></div>` : "")
    + `<div class="head"><h1>${esc(v.title)}</h1><div class="hint">${esc(v.author || "")}${v.author ? " · " : ""}${esc(v.site)}</div>
       ${status.length ? `<div class="status">${status.join("")}</div>` : ""}</div>
       <div class="tiles">${tiles.join("")}</div>
       ${v.state ? `<div class="archbox upper" data-arch></div>` : ""}
       <div class="minor">${minor.join("")}</div>${summary}`;
  const on = (id, fn) => { const el = $("#" + id, page); if (el) el.onclick = fn; };
  on("tResend", () => resend(v));
  on("tRead", () => { const s = $("#sum", page); if (s) window.scrollTo({ top: s.getBoundingClientRect().top + window.scrollY - 8, behavior: "smooth" }); });
  on("tSummary", () => doAction(vid, "summary", "d"));
  on("tDownload", () => chooseQuality(v));
  on("tText", () => doAction(vid, "transcript", "d"));
  on("tOrig", () => openLink(v.url));
  on("tTag", () => sendTag(v));
  drawArchive(v);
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
  if (keepScroll) window.scrollTo(0, y);
}

function plural(n, one, few, many) {
  const m10 = n % 10, m100 = n % 100;
  return m10 === 1 && m100 !== 11 ? one : m10 >= 2 && m10 <= 4 && (m100 < 10 || m100 >= 20) ? few : many;
}

// Кнопка «Убрать в архив» (под плитками и в конце конспекта); в архиве — «Вернуть»
function drawArchive(v) {
  const st = v.state;
  if (!st) return;
  document.querySelectorAll("#page [data-arch]").forEach((box) => {
    const atEnd = !box.classList.contains("upper");
    box.innerHTML = st.archived
      ? `<button class="archbtn back">↩️ Вернуть из архива в библиотеку</button>`
      : `<button class="archbtn">🗄 ${atEnd ? "Прочитано — убрать в архив" : "Убрать в архив"}</button>`;
    $("button", box).onclick = () => markVideos([v.video_id], "archived", !st.archived);
  });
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

// Сообщение уже в чате. Закрывать приложение не будем: Telegram не даёт свернуть его командой, но человек
// сворачивает его сам — жестом вниз; вернуться — нажать на панель приложения внизу чата.
const MOBILE = !!tg && /^(ios|android)/.test(tg.platform || "");
function toChat(text) {
  if (MOBILE && !stored("hintMinimize")) {
    store("hintMinimize", "1");
    $("#toast").hidden = true;
    sheet(`<h3>✅ ${esc(text)}</h3><p>Чтобы посмотреть, <b>смахните приложение вниз</b> за верхнюю полоску — оно свернётся
      в панель внизу чата. Нажмите на панель — и вы вернётесь сюда же.</p><button class="btn" id="hintOk">Понятно</button>`,
      (el) => { $("#hintOk", el).onclick = closeSheet; });
    return;
  }
  toast(MOBILE ? `${text} — смахните приложение вниз, чтобы посмотреть` : text);
}

// ---------- память: где человек был (если приложение всё же закрыли — открыть там же) ----------
function stored(key) { try { return localStorage.getItem(key); } catch (e) { return null; } }
function store(key, value) { try { localStorage.setItem(key, value); } catch (e) { /* без памяти — не страшно */ } }
function remember(extra) {
  store("last", JSON.stringify({ tab: state.tab, filter: state.filter, vid: null, ...extra, t: Date.now() }));
}

function closePage() {
  const wasOpen = !$("#page").hidden;
  current = null;
  $("#page").hidden = true;
  document.body.classList.remove("paged");
  if (tg) tg.BackButton.hide();
  if (!wasOpen) return;
  remember({});
  if (state.dirty && state.tab === "library") { state.dirty = false; renderLibrary($("#view")).then(() => window.scrollTo(0, state.listY || 0)); }
  else window.scrollTo(0, state.listY || 0);
}

// Вернулись в свёрнутое приложение — обновить открытое видео (мог прийти конспект или файл)
async function refreshCurrent() {
  if (!current || $("#page").hidden) return;
  try {
    const v = await api(`/api/video/${encodeURIComponent(current.video_id)}`);
    const changed = ["summary_html", "downloaded", "state", "marks", "tag"].some((k) => JSON.stringify(v[k]) !== JSON.stringify(current[k]));
    if (current && current.video_id === v.video_id && changed) { current = v; renderVideo($("#page"), v, true); }
  } catch (e) { /* не вышло — останется как было */ }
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
    if (r.ok) { haptic("success"); toChat(r.message); return; }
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
    else if (r.kind === "channel") { toChat(r.message); }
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
        if (r.ok) toChat(r.message); else toast(r.message);
        if (r.ok) { state.tab = "playlists"; render(); }
      };
    }));
}

// ---------- запуск ----------
function start() {
  if (tg) {
    tg.ready();
    tg.expand();
    try { if (tg.enableVerticalSwipes) tg.enableVerticalSwipes(); } catch (e) { /* старый Telegram */ }
    tg.BackButton.onClick(() => { if (!$("#sheet").hidden) closeSheet(); else closePage(); });
    try { tg.onEvent("activated", refreshCurrent); } catch (e) { /* старый Telegram */ }
  }
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refreshCurrent(); });
  document.querySelectorAll(".tabs button").forEach((b) => { b.onclick = () => { state.tab = b.dataset.tab; endSelect(true); closePage(); remember({}); render(); }; });
  $("#linkForm").addEventListener("submit", onLink);
  const startParam = tg && tg.initDataUnsafe ? tg.initDataUnsafe.start_param : "";
  let last = null;
  try { last = JSON.parse(stored("last") || "null"); } catch (e) { last = null; }
  if (last && Date.now() - last.t < 30 * 60 * 1000) {     // закрыли недавно — открываем там же
    if (["library", "channels", "playlists", "profile"].includes(last.tab)) state.tab = last.tab;
    if (VIEWS.some(([k]) => k === last.filter)) state.filter = last.filter;
  }
  if (startParam && startParam.startsWith("v_")) openVideo(startParam.slice(2));
  else if (last && last.vid && Date.now() - last.t < 30 * 60 * 1000) openVideo(last.vid);
  render();
}
start();
