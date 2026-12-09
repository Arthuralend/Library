"use strict";

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const PAGE = 300;
const state = {
  coll: null,
  tab: "authors",
  letter: { authors: "", series: "" },
  sideItem: null,       // выбранный автор / серия / жанр
  bookParams: null,     // параметры текущего списка книг
  offset: 0,
  selectedBook: null,
};

function store(key, value) {
  try { if (value === undefined) return localStorage.getItem(key); localStorage.setItem(key, value); }
  catch { return null; }
}

async function api(path, options = {}) {
  const res = await fetch(path, options);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || res.statusText);
  return data;
}

function toast(text) {
  const el = $("#toast");
  el.textContent = text;
  el.hidden = false;
  clearTimeout(toast.t);
  toast.t = setTimeout(() => (el.hidden = true), 3000);
}

const fmtSize = (n) => (n >= 1048576 ? (n / 1048576).toFixed(1) + " МБ" : Math.max(1, Math.round(n / 1024)) + " КБ");

// ------------------------------------------------------------------ коллекции
async function loadCollections(selectId) {
  const list = await api("/api/collections");
  const sel = $("#collection");
  sel.innerHTML = list.map((c) => `<option value="${c.id}">${esc(c.name)} (${c.book_count})</option>`).join("");
  state.collections = list;
  renderCollectionList(list);
  if (!list.length) {
    state.coll = null;
    $("#side-list").innerHTML = `<div class="hint">Коллекций пока нет. Нажмите «⚙ Коллекции» и импортируйте файл INPX.</div>`;
    $("#letters").innerHTML = "";
    $("#dlg-collections").showModal();
    return;
  }
  const saved = Number(selectId || store("coll"));
  state.coll = list.some((c) => c.id === saved) ? saved : list[0].id;
  sel.value = state.coll;
  await onCollectionChanged();
}

function renderCollectionList(list) {
  $("#coll-list").innerHTML = list.length
    ? list.map((c) => `<div class="coll"><div><b>${esc(c.name)}</b> — ${c.book_count} книг${c.version ? `, версия ${esc(c.version)}` : ""}
        ${c.lib_dir.startsWith("torrent:")
          ? `<small class="warn">Добавлена из торрента — этот режим удалён. Удалите коллекцию и импортируйте INPX из папки.</small>`
          : `<small>INPX: ${esc(c.inpx_path)}</small><small>Книги: ${esc(c.lib_dir)}</small>`}</div>
        <span class="coll-actions">${c.lib_dir.startsWith("torrent:") ? "" : `<button data-reimport="${c.id}" title="Перечитать INPX: новые архивы попадут в раздел «Новинки»">↻ Обновить</button>`}
        <button data-del="${c.id}">Удалить</button></span></div>`).join("")
    : `<p class="hint">Нет импортированных коллекций.</p>`;
}

async function onCollectionChanged() {
  store("coll", state.coll);
  state.sideItem = null;
  await loadLanguages();
  const news = await refreshNews();
  await showTab(state.tab === "news" && !news.count ? "authors" : state.tab);
}

async function loadLanguages() {
  const langs = await api(`/api/c/${state.coll}/languages`);
  const opts = langs.map((l) => `<option value="${esc(l.lang)}">${esc(l.lang || "—")} (${l.count})</option>`).join("");
  $("#lang-filter").innerHTML = `<option value="">все языки</option>` + opts;
  $("#lang-filter").value = store("lang") || "";
  if ($("#lang-filter").value !== (store("lang") || "")) $("#lang-filter").value = "";
  $("#search-form select[name=lang]").innerHTML = `<option value="">— любой —</option>` + opts;
}

// ---------------------------------------------------------------------- вкладки
async function showTab(tab) {
  state.tab = tab;
  $$("#tabs button").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
  const isList = tab === "authors" || tab === "series";
  $("#letters").hidden = !isList;
  $("#side-filter").hidden = !isList;
  $("#side-list").hidden = tab === "search";
  $("#search-form").hidden = tab !== "search";
  $("#side-filter").value = "";
  if (!state.coll) return;
  if (isList) {
    await loadLetters();
    await loadSideList();
    setBooksPlaceholder(tab === "authors" ? "Выберите автора" : "Выберите серию");
  } else if (tab === "genres") {
    await loadGenres();
    setBooksPlaceholder("Выберите жанр");
  } else if (tab === "search") {
    await fillGenreSelect();
    setBooksPlaceholder("Задайте условия поиска");
  } else if (tab === "news") {
    await loadNewsSide();
    loadBooks({ new: "1" }, "Новинки");
  } else if (tab === "favorites") {
    $("#side-list").innerHTML = `<div class="hint">Отмечайте книги звёздочкой ☆, чтобы они появились здесь.</div>`;
    loadBooks({ favorites: "1" }, "Избранное");
  }
}

function setBooksPlaceholder(text) {
  state.bookParams = null;
  $("#list-title").textContent = text;
  $("#books tbody").innerHTML = "";
  $("#empty").textContent = "";
  $("#more").hidden = true;
}

async function loadLetters() {
  const kind = state.tab;
  const letters = await api(`/api/c/${state.coll}/letters?kind=${kind}`);
  if (!state.letter[kind] && letters.length) state.letter[kind] = letters[0].letter;
  $("#letters").innerHTML = letters.map((l) =>
    `<button data-letter="${esc(l.letter)}" title="${l.count}" class="${l.letter === state.letter[kind] ? "active" : ""}">${esc(l.letter)}</button>`).join("");
}

async function loadSideList() {
  const kind = state.tab;
  const filter = $("#side-filter").value.trim();
  const params = new URLSearchParams({ limit: 2000 });
  if (filter) params.set("q", filter); else params.set("letter", state.letter[kind] || "");
  const res = await api(`/api/c/${state.coll}/${kind}?${params}`);
  const more = res.total > res.items.length ? `<div class="hint">Показано ${res.items.length} из ${res.total}. Уточните фильтр.</div>` : "";
  $("#side-list").innerHTML = res.items.map((i) =>
    `<div class="item" data-id="${i.id}" data-name="${esc(i.name)}"><span>${esc(i.name)}</span><span class="count">${i.book_count}</span></div>`).join("")
    + more || `<div class="hint">Ничего не найдено</div>`;
}

async function loadGenres() {
  const tree = await api(`/api/c/${state.coll}/genres`);
  $("#side-list").innerHTML = tree.map((g) =>
    `<div class="group"><span>${esc(g.group)}</span><span class="count">${g.count}</span></div>
     <div class="sub">${g.genres.map((x) =>
       `<div class="item" data-genre="${esc(x.code)}" data-name="${esc(x.name)}"><span>${esc(x.name)}</span><span class="count">${x.count}</span></div>`).join("")}</div>`
  ).join("") || `<div class="hint">Нет жанров</div>`;
}

async function fillGenreSelect() {
  const sel = $("#search-form select[name=genre]");
  if (sel.dataset.coll === String(state.coll)) return;
  const tree = await api(`/api/c/${state.coll}/genres`);
  sel.innerHTML = `<option value="">— любой —</option>` + tree.map((g) =>
    `<optgroup label="${esc(g.group)}">${g.genres.map((x) => `<option value="${esc(x.code)}">${esc(x.name)}</option>`).join("")}</optgroup>`).join("");
  sel.dataset.coll = state.coll;
}

// ------------------------------------------------------------------------ книги
async function loadBooks(params, title, append = false) {
  if (!append) {
    state.bookParams = params;
    state.offset = 0;
    $("#list-title").textContent = title;
  }
  const p = new URLSearchParams({ ...state.bookParams, limit: PAGE, offset: state.offset });
  if ($("#show-deleted").checked) p.set("deleted", "1");
  if ($("#sort").value) p.set("sort", $("#sort").value);
  const lang = $("#lang-filter").value;
  if (lang && !state.bookParams.lang) p.set("lang", lang);
  const res = await api(`/api/c/${state.coll}/books?${p}`);
  const groupBySeries = !!state.bookParams.author && !$("#sort").value;
  const tbody = $("#books tbody");
  if (!append) { tbody.innerHTML = ""; tbody.dataset.lastSeries = ""; }
  let html = "";
  let last = tbody.dataset.lastSeries;
  for (const b of res.items) {
    if (groupBySeries && (b.series || "") !== last) {
      last = b.series || "";
      html += `<tr class="series-row"><td></td><td colspan="8">${last ? "Серия: " + esc(last) : "Вне серий"}</td></tr>`;
    }
    html += `<tr data-id="${b.id}" class="${b.deleted ? "deleted" : ""} ${b.id === state.selectedBook ? "selected" : ""}">
      <td class="c-fav"><span class="star" data-fav="${b.id}">${b.favorite ? "★" : "☆"}</span></td>
      <td>${esc(b.title)}${b.is_new && state.tab !== "news" ? ` <span class="badge-new">новинка</span>` : ""}</td><td>${esc(b.authors)}</td><td>${esc(b.series || "")}</td>
      <td class="c-num">${b.serno || ""}</td>
      <td class="genre">${esc(b.genre_list.map((g) => g.name).join(", "))}</td>
      <td class="c-num">${fmtSize(b.size)}</td><td>${esc(b.lang || "")}</td><td>${esc(b.date || "")}</td></tr>`;
  }
  tbody.dataset.lastSeries = last;
  tbody.insertAdjacentHTML("beforeend", html);
  state.offset += res.items.length;
  $("#more").hidden = state.offset >= res.total;
  $("#more").textContent = `Показать ещё (${state.offset} из ${res.total})`;
  $("#empty").textContent = res.total ? "" : "Книг не найдено";
  if (!append) $("#list-title").textContent = `${title} — ${res.total}`;
}

async function showBook(id) {
  state.selectedBook = id;
  $$("#books tbody tr").forEach((tr) => tr.classList.toggle("selected", Number(tr.dataset.id) === id));
  const box = $("#details");
  box.innerHTML = `<div class="placeholder">Загрузка…</div>`;
  let b;
  try { b = await api(`/api/books/${id}`); }
  catch (e) { box.innerHTML = `<div class="warn">${esc(e.message)}</div>`; return; }
  if (state.selectedBook !== id) return;
  const authors = b.author_list.map((a) => `<a data-author="${a.id}" data-name="${esc(a.name)}">${esc(a.name)}</a>`).join(", ");
  const series = b.series ? `<div class="meta">Серия: <a data-series="${b.series_id}" data-name="${esc(b.series)}">${esc(b.series)}</a>${b.serno ? " #" + b.serno : ""}</div>` : "";
  const pub = [b.publisher, b.city, b.year].filter(Boolean).join(", ");
  box.innerHTML = `
    ${b.has_cover ? `<img class="cover" src="/api/books/${id}/cover" alt="Обложка">` : ""}
    <h2>${esc(b.title)}</h2>
    <div class="meta">${authors}</div>
    ${series}
    <div class="meta">${b.genre_list.map((g) => `<a data-genre="${esc(g.code)}" data-name="${esc(g.name)}">${esc(g.name)}</a>`).join(", ")}</div>
    <div class="meta">${esc(b.ext.toUpperCase())}, ${fmtSize(b.size)}${b.lang ? ", язык: " + esc(b.lang) : ""}${b.date ? ", добавлена " + esc(b.date) : ""}${b.libid ? ", ID " + esc(b.libid) : ""}</div>
    ${b.translators && b.translators.length ? `<div class="meta">Перевод: ${esc(b.translators.join(", "))}</div>` : ""}
    ${pub ? `<div class="meta">Издание: ${esc(pub)}${b.isbn ? ", ISBN " + esc(b.isbn) : ""}</div>` : ""}
    ${b.deleted ? `<div class="warn">Книга помечена как удалённая из библиотеки</div>` : ""}
    ${b.available ? "" : `<div class="warn">Архив не найден: ${esc(b.archive)}</div>`}
    <div class="actions">
      ${b.ext === "fb2" && b.available ? `<a href="/api/books/${id}/read" target="_blank"><button class="primary">📖 Читать</button></a>` : ""}
      ${b.available ? `<a href="/api/books/${id}/download"><button>⬇ ${esc(b.ext.toUpperCase())}</button></a>
      ${b.ext === "fb2" ? `<a href="/api/books/${id}/download?fmt=epub" title="Сконвертировать в EPUB"><button>⬇ EPUB</button></a>` : ""}
      <a href="/api/books/${id}/download?fmt=zip"><button>⬇ ZIP</button></a>` : ""}
      <button data-fav="${id}">${b.favorite ? "★ В избранном" : "☆ В избранное"}</button>
    </div>
    ${b.annotation ? `<div class="annotation">${b.annotation}</div>` : ""}
    ${b.parse_error ? `<div class="warn">Не удалось разобрать FB2: ${esc(b.parse_error)}</div>` : ""}`;
}

async function toggleFavorite(id) {
  const row = $(`#books tr[data-id="${id}"] .star`);
  const btn = $(`#details button[data-fav="${id}"]`);
  const now = row ? row.textContent === "☆" : (btn && btn.textContent.startsWith("☆"));
  await api(`/api/books/${id}/favorite`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ value: now }) });
  if (row) row.textContent = now ? "★" : "☆";
  if (btn) btn.textContent = now ? "★ В избранном" : "☆ В избранное";
  toast(now ? "Добавлено в избранное" : "Убрано из избранного");
}

// ---------------------------------------------------------------------- переходы
async function openAuthor(id, name) {
  if (state.tab !== "authors") await showTab("authors");
  loadBooks({ author: id }, name);
}
async function openSeries(id, name) {
  if (state.tab !== "series") await showTab("series");
  loadBooks({ series: id }, "Серия: " + name);
}
async function openGenre(code, name) {
  if (state.tab !== "genres") await showTab("genres");
  loadBooks({ genre: code }, "Жанр: " + name);
}

// ----------------------------------------------------------------------- события
function bind() {
  $("#collection").addEventListener("change", (e) => { state.coll = Number(e.target.value); onCollectionChanged(); });
  $("#tabs").addEventListener("click", (e) => {
    if (e.target.closest(".tab-close")) { e.stopPropagation(); dismissNews(); return; }
    const b = e.target.closest("button"); if (b) showTab(b.dataset.tab);
  });
  $("#letters").addEventListener("click", (e) => {
    const b = e.target.closest("button[data-letter]"); if (!b) return;
    state.letter[state.tab] = b.dataset.letter;
    $$("#letters button").forEach((x) => x.classList.toggle("active", x === b));
    $("#side-filter").value = "";
    loadSideList();
  });
  let t;
  $("#side-filter").addEventListener("input", () => { clearTimeout(t); t = setTimeout(loadSideList, 250); });
  $("#side-list").addEventListener("click", (e) => {
    const group = e.target.closest(".group");
    if (group) { group.classList.toggle("open"); return; }
    if (e.target.closest("[data-dismiss-news]")) { dismissNews(); return; }
    const item = e.target.closest(".item"); if (!item) return;
    if (state.tab === "news") {
      $$("#side-list .item").forEach((x) => x.classList.toggle("active", x === item));
      if (item.dataset.newsGenre) loadBooks({ new: "1", genre: item.dataset.newsGenre }, "Новинки: " + item.dataset.name);
      else loadBooks({ new: "1" }, "Новинки");
      return;
    }
    $$("#side-list .item").forEach((x) => x.classList.toggle("active", x === item));
    if (state.tab === "authors") loadBooks({ author: item.dataset.id }, item.dataset.name);
    else if (state.tab === "series") loadBooks({ series: item.dataset.id }, "Серия: " + item.dataset.name);
    else if (state.tab === "genres") loadBooks({ genre: item.dataset.genre }, "Жанр: " + item.dataset.name);
  });
  $("#search-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const params = Object.fromEntries([...new FormData(e.target)].filter(([, v]) => v));
    if (!Object.keys(params).length) return toast("Заполните хотя бы одно поле");
    loadBooks(params, "Результаты поиска");
  });
  $("#quick-search").addEventListener("submit", async (e) => {
    e.preventDefault();
    const q = $("#quick-q").value.trim(); if (!q || !state.coll) return;
    if (state.tab !== "search") await showTab("search");
    $("#search-form [name=q]").value = q;
    loadBooks({ q }, `Поиск: «${q}»`);
  });
  for (const id of ["#show-deleted", "#sort", "#lang-filter"]) {
    $(id).addEventListener("change", () => {
      if (id === "#lang-filter") store("lang", $(id).value);
      if (state.bookParams) loadBooks(state.bookParams, $("#list-title").textContent.replace(/ — \d+$/, ""));
    });
  }
  $("#more").addEventListener("click", () => loadBooks(state.bookParams, "", true));
  $("#books tbody").addEventListener("click", (e) => {
    const fav = e.target.closest("[data-fav]");
    if (fav) { toggleFavorite(Number(fav.dataset.fav)); return; }
    const tr = e.target.closest("tr[data-id]"); if (tr) showBook(Number(tr.dataset.id));
  });
  $("#books tbody").addEventListener("dblclick", (e) => {
    const tr = e.target.closest("tr[data-id]"); if (tr) openReader(Number(tr.dataset.id));
  });
  $("#details").addEventListener("click", (e) => {
    const a = e.target.closest("[data-author],[data-series],[data-genre],[data-fav],[data-fetch]"); if (!a) return;
    if (a.dataset.fetch) return showBook(Number(a.dataset.fetch), true);
    if (a.dataset.fav) return toggleFavorite(Number(a.dataset.fav));
    if (a.dataset.author) return openAuthor(a.dataset.author, a.dataset.name);
    if (a.dataset.series) return openSeries(a.dataset.series, a.dataset.name);
    if (a.dataset.genre) return openGenre(a.dataset.genre, a.dataset.name);
  });
  document.addEventListener("keydown", (e) => {
    if (e.target.matches("input, select, textarea")) return;
    const rows = $$("#books tbody tr[data-id]");
    if (!rows.length || !["ArrowDown", "ArrowUp", "Enter"].includes(e.key)) return;
    const i = rows.findIndex((r) => Number(r.dataset.id) === state.selectedBook);
    if (e.key === "Enter" && i >= 0) { openReader(state.selectedBook); return; }
    const next = rows[Math.min(rows.length - 1, Math.max(0, i + (e.key === "ArrowDown" ? 1 : -1)))];
    e.preventDefault();
    showBook(Number(next.dataset.id));
    next.scrollIntoView({ block: "nearest" });
  });

  // диалог коллекций
  $("#btn-collections").addEventListener("click", () => $("#dlg-collections").showModal());
  $("#coll-list").addEventListener("click", async (e) => {
    const r = e.target.closest("[data-reimport]"); if (!r) return;
    try {
      await api(`/api/collections/${r.dataset.reimport}/reimport`, { method: "POST" });
      pollImport();
    } catch (err) { toast(err.message); }
  });
  $("#coll-list").addEventListener("click", async (e) => {
    const b = e.target.closest("[data-del]"); if (!b) return;
    if (!confirm("Удалить коллекцию из базы? Файлы книг не будут затронуты.")) return;
    await api(`/api/collections/${b.dataset.del}`, { method: "DELETE" });
    toast("Коллекция удалена");
    loadCollections();
  });
  $("#import-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const body = Object.fromEntries(new FormData(e.target));
    const status = $("#import-status");
    status.classList.remove("error");
    try {
      await api("/api/collections", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
      pollImport();
    } catch (err) { status.textContent = err.message; status.classList.add("error"); }
  });
}

async function pollImport() {
  const status = $("#import-status");
  const s = await api("/api/import-status");
  status.classList.toggle("error", !!s.error);
  status.textContent = s.error || (s.running ? `${s.message} обработано книг: ${s.count}` : s.message);
  if (s.running) setTimeout(pollImport, 700);
  else if (!s.error) {
    toast(s.message);
    $("#import-form").reset();
    await loadCollections(state.coll);
    if (s.news) $("#tab-news").classList.add("pulse");
  }
}

// ---------------------------------------------------------------- новинки
async function refreshNews() {
  let news = { count: 0 };
  if (state.coll) news = await api(`/api/c/${state.coll}/news`).catch(() => ({ count: 0 }));
  state.news = news;
  const tab = $("#tab-news");
  tab.hidden = !news.count;
  $(".news-count", tab).textContent = news.count ? news.count.toLocaleString("ru-RU") : "";
  if (!news.count) tab.classList.remove("pulse");
  return news;
}

async function loadNewsSide() {
  const n = await refreshNews();
  $("#tab-news").classList.remove("pulse");
  const when = n.since ? new Date(n.since * 1000).toLocaleDateString("ru-RU", { day: "numeric", month: "long", year: "numeric" }) : "";
  $("#side-list").innerHTML = `
    <div class="news-head">
      <div class="news-title">✨ ${n.count.toLocaleString("ru-RU")} новых книг</div>
      ${when ? `<div class="news-when">добавлены ${esc(when)}</div>` : ""}
      <button class="news-dismiss" data-dismiss-news>✓ Просмотрено — закрыть раздел</button>
    </div>
    <div class="item active" data-news-all><span>Все новинки</span><span class="count">${n.count}</span></div>
    ${n.genres.map((g) => `<div class="item" data-news-genre="${esc(g.code)}" data-name="${esc(g.name)}"><span>${esc(g.name)}</span><span class="count">${g.count}</span></div>`).join("")}`;
}

async function dismissNews() {
  if (!state.coll) return;
  await api(`/api/c/${state.coll}/news`, { method: "DELETE" });
  await refreshNews();
  toast("Раздел новинок закрыт");
  if (state.tab === "news") showTab("authors");
  else if (state.bookParams) loadBooks(state.bookParams, $("#list-title").textContent.replace(/ — \d+$/, ""));
}

// Режим окна приложения (pywebview): чтение в отдельном окне, системные диалоги.
const desktop = { on: false };

function openReader(id) {
  if (desktop.on) {
    window.pywebview.api.open_reader(id).catch((e) => toast("Ошибка: " + (e.message || e)));
    return;
  }
  window.open(`/api/books/${id}/read`, "_blank");
}

async function saveBook(id, fmt) {
  try {
    const path = await window.pywebview.api.save_book(id, fmt || "");
    if (path) toast("Сохранено: " + path.split(/[\\/]/).pop());
  } catch (e) { toast("Ошибка: " + (e.message || e)); }
}

async function pickPath(kind) {
  if (desktop.on) return window.pywebview.api.pick(kind);
  const res = await api("/api/pick", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ kind }) });
  return res.path;
}

function pywebviewReady() {
  return new Promise((resolve) => {
    if (window.pywebview && window.pywebview.api && window.pywebview.api.pick) return resolve();
    window.addEventListener("pywebviewready", resolve, { once: true });
  });
}

async function initAppFeatures() {
  const info = await api("/api/ping").catch(() => ({}));
  if (!info.local) return;
  $("#dlg-collections").addEventListener("click", async (e) => {
    const b = e.target.closest(".pick"); if (!b) return;
    b.disabled = true;
    try {
      const path = await pickPath(b.dataset.pick);
      if (path) b.closest("form").querySelector(`[name=${b.dataset.target}]`).value = path;
    } catch (err) { toast("Ошибка: " + (err.message || err)); }
    finally { b.disabled = false; }
  });

  if (info.desktop) {
    await pywebviewReady();
    desktop.on = true;
    document.body.classList.add("desktop");
    $$(".pick").forEach((b) => (b.hidden = false));
    document.addEventListener("click", (e) => {
      const a = e.target.closest("a[href]"); if (!a) return;
      const m = a.getAttribute("href").match(/^\/api\/books\/(\d+)\/(read|download)(?:\?fmt=(\w+))?$/);
      if (!m) return;
      e.preventDefault();
      if (m[2] === "read") openReader(Number(m[1])); else saveBook(Number(m[1]), m[3]);
    }, true);
    return;
  }

  $("#btn-quit").hidden = false;
  if (info.can_pick) $$(".pick").forEach((b) => (b.hidden = false));
  $("#btn-quit").addEventListener("click", async () => {
    if (!confirm("Остановить HomeLib? Окно браузера можно будет закрыть.")) return;
    await api("/api/shutdown", { method: "POST" }).catch(() => {});
    document.body.innerHTML = `<div class="stopped">HomeLib остановлен. Эту вкладку можно закрыть.<br>
      Чтобы снова открыть библиотеку, запустите приложение HomeLib.</div>`;
  });
}

bind();
initAppFeatures();
loadCollections().catch((e) => toast("Ошибка: " + e.message));
api("/api/import-status").then((s) => { if (s.running) { $("#dlg-collections").showModal(); pollImport(); } });
