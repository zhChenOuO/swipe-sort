"use strict";

const $ = (id) => document.getElementById(id);
const stage = $("stage");
const PREVIEW = Math.max(screen.width, screen.height) * (devicePixelRatio || 1) > 1600 ? 2400 : 1600;

const state = {
  folder: load("folder", ""),
  muted: load("muted", "1") === "1",
  queue: [],
  pos: 0, // 目前看到佇列的第幾個;前後翻看時還沒決定的會留在佇列裡
  after: "",
  exhausted: false,
  loading: null,
  busy: false,
  folders: [],
  history: [],
  expanded: new Set(JSON.parse(load("expanded", "[]") || "[]")),
  stats: {},
  mode: load("mode", "sort") === "browse" ? "browse" : "sort",
  // 檢視方式:單張,或大(l)、中(m)、小(s)圖示
  // 兩種模式各記各的
  views: { browse: savedView("view"), sort: savedView("sort-view") },
  get view() { return this.views[this.mode]; },
  lastGrid: "m",
  order: load("order", "path"),
  // 瀏覽模式:可以前後翻,不做任何決定
  browse: { items: [], index: 0, after: "", exhausted: false, loading: null },
};
const browsing = () => state.mode === "browse";
const gridding = () => state.view !== "single";
// 目前模式正在看的清單
const sortList = {
  get items() { return state.queue; },
  get index() { return state.pos; },
  set index(i) { state.pos = i; },
  get exhausted() { return state.exhausted; },
};
const list = () => (browsing() ? state.browse : sortList);
const current = () => state.queue[state.pos];

function savedView(k) { const v = load(k, "single"); return ["l", "m", "s"].includes(v) ? v : "single"; }
function load(k, d) { try { return localStorage.getItem("swipe-sort:" + k) ?? d; } catch { return d; } }
function save(k, v) { try { localStorage.setItem("swipe-sort:" + k, v); } catch {} }

async function api(path, body) {
  const opts = body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  };
  const r = await fetch(path, opts);
  const data = await r.json().catch(() => ({}));
  if (r.status === 401) location.reload(); // 登入過期,重新載入會看到登入頁
  if (!r.ok) throw new Error(data.error || `HTTP ${r.status}`);
  return data;
}

const q = (p, extra = "") => `path=${encodeURIComponent(p)}${extra}`;
const videoUrl = (p) => `/api/video?${q(p)}`;
const NATIVE_VIDEO = /\.(mp4|m4v|mov|webm)$/i;
const previewUrl = (p, size, trash) => `/api/preview?${q(p, `&size=${size}${trash ? "&trash=1" : ""}`)}`;
// 圖片可能是資料夾裡的檔案,也可能在壓縮檔裡
const itemUrl = (it, size) => it.arc
  ? `/api/archive/preview?${q(it.arc, `&i=${it.index}&size=${size}&v=${it.mtime}`)}`
  : previewUrl(it.path, size);
const baseName = (p) => p.slice(p.lastIndexOf("/") + 1);
// 外層 rtl 讓過長的路徑從左邊省略,內層 ltr 保持字的順序
function setPath(el, text) {
  const s = document.createElement("span");
  s.className = "ltr";
  s.textContent = text;
  el.replaceChildren(s);
}

function fmtSize(n) {
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(i && n < 10 ? 1 : 0)} ${u[i]}`;
}
const fmtDate = (t) => new Date(t * 1000).toLocaleString("zh-TW", { hour12: false });
const fmtTime = (s) => isFinite(s) ? `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}` : "-:--";

let toastTimer;
function toast(msg) {
  const t = $("toast");
  t.textContent = msg;
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.hidden = true; }, 2500);
}

// ---------- 資料夾與計數 ----------

async function loadFolders() {
  const { folders, stats } = await api("/api/folders");
  state.folders = folders;
  state.stats = stats;
  if (!folders.some((f) => f.path === state.folder) && !stats.scanning) state.folder = "";
  for (let p = parentOf(state.folder); p; p = parentOf(p)) state.expanded.add(p);
  updateCounts();
  if (stats.scanning) {
    toast("正在掃描資料夾，請稍候…");
    setTimeout(() => loadFolders().then(reload).catch(() => {}), 2000);
  }
}

let foldersTimer;
function refreshFoldersSoon() {
  clearTimeout(foldersTimer);
  foldersTimer = setTimeout(() => loadFolders().catch(() => {}), 1500);
}

function updateCounts() {
  const f = state.folders.find((x) => x.path === state.folder);
  setPath($("folder-name"), state.folder || "全部");
  $("count").textContent = f ? `剩 ${f.pending}` : "";
  $("trash-count").textContent = state.stats.trashed ?? 0;
  renderTree();
}

// ---------- 資料夾樹 ----------

const parentOf = (p) => (p.includes("/") ? p.slice(0, p.lastIndexOf("/")) : "");
const isMobile = () => matchMedia("(max-width: 799px)").matches;

function renderTree() {
  const kids = new Map();
  for (const f of state.folders) {
    if (!f.path) continue;
    const p = parentOf(f.path);
    if (!kids.has(p)) kids.set(p, []);
    kids.get(p).push(f);
  }
  const rows = [];
  const add = (f, depth) => {
    const children = kids.get(f.path) || [];
    const open = !f.path || state.expanded.has(f.path);
    const row = document.createElement("div");
    row.className = `node${f.path === state.folder ? " sel" : ""}${f.pending ? "" : " done"}`;
    row.dataset.path = f.path;
    row.setAttribute("role", "treeitem");
    row.setAttribute("aria-level", depth + 1);
    row.setAttribute("aria-selected", f.path === state.folder);
    if (children.length) row.setAttribute("aria-expanded", open);
    row.tabIndex = f.path === state.folder ? 0 : -1;
    row.style.paddingLeft = `${8 + depth * 16}px`;
    const caret = document.createElement("span");
    caret.className = "caret";
    caret.textContent = children.length && f.path ? (open ? "▾" : "▸") : "";
    if (children.length && f.path) {
      caret.onclick = (e) => { e.stopPropagation(); toggleExpand(f.path); };
    }
    const n = document.createElement("span");
    n.className = "n";
    n.textContent = f.path ? baseName(f.path) : "全部";
    n.title = f.path || "全部";
    const c = document.createElement("span");
    c.className = "c";
    c.textContent = `${f.archives ? `📦${f.archives} ` : ""}${f.pending}/${f.total}`;
    row.append(caret, n, c);
    row.onclick = () => selectFolder(f.path);
    rows.push(row);
    if (open) for (const k of children) add(k, depth + 1);
  };
  const root = state.folders.find((f) => !f.path);
  if (root) add(root, 0);
  const focused = $("tree").contains(document.activeElement) ? document.activeElement.dataset.path : null;
  $("tree").replaceChildren(...rows);
  if (!rows.some((r) => r.tabIndex === 0) && rows[0]) rows[0].tabIndex = 0;
  if (focused !== null) focusNode(rows.find((r) => r.dataset.path === focused) ?? rows.find((r) => r.tabIndex === 0));
}

function focusNode(row) {
  if (!row) return;
  $("tree").querySelector('[tabindex="0"]')?.setAttribute("tabindex", -1);
  row.tabIndex = 0;
  row.focus();
}

$("tree").onkeydown = (e) => {
  const row = e.target.closest(".node");
  if (!row || e.metaKey || e.ctrlKey || e.altKey) return;
  const path = row.dataset.path;
  const open = row.getAttribute("aria-expanded");
  const byPath = (p) => [...$("tree").children].find((r) => r.dataset.path === p);
  const keys = {
    ArrowDown: () => focusNode(row.nextElementSibling),
    ArrowUp: () => focusNode(row.previousElementSibling),
    Home: () => focusNode($("tree").firstElementChild),
    End: () => focusNode($("tree").lastElementChild),
    ArrowRight: () => (open === "false" ? toggleExpand(path) : open && focusNode(row.nextElementSibling)),
    ArrowLeft: () => (open === "true" && path ? toggleExpand(path) : path && focusNode(byPath(parentOf(path)))),
    Enter: () => selectFolder(path),
    " ": () => selectFolder(path),
  };
  if (!keys[e.key]) return;
  // 不要讓整頁的快捷鍵(上一張、刪除…)也收到
  e.preventDefault();
  e.stopPropagation();
  keys[e.key]();
};

function toggleExpand(path) {
  state.expanded.has(path) ? state.expanded.delete(path) : state.expanded.add(path);
  save("expanded", JSON.stringify([...state.expanded]));
  renderTree();
}

function selectFolder(path) {
  for (let p = parentOf(path); p; p = parentOf(p)) state.expanded.add(p);
  save("expanded", JSON.stringify([...state.expanded]));
  if (isMobile()) document.body.classList.remove("menu-open");
  if (path === state.folder) return renderTree();
  state.folder = path;
  save("folder", path);
  updateCounts();
  reload();
}

if (load("menu", "open") === "closed") document.body.classList.add("menu-closed");
$("menu-btn").onclick = () => {
  if (isMobile()) return document.body.classList.toggle("menu-open");
  const closed = document.body.classList.toggle("menu-closed");
  save("menu", closed ? "closed" : "open");
};
$("backdrop").onclick = () => document.body.classList.remove("menu-open");

function bump(path, folderDelta, trashDelta) {
  for (const f of state.folders) {
    if (!f.path || path.startsWith(f.path + "/")) f.pending += folderDelta;
  }
  state.stats.trashed = (state.stats.trashed ?? 0) + trashDelta;
  updateCounts();
}

// ---------- 排序 ----------

// 下一頁從最後一個檔案之後開始,排序的依據(大小或時間)也要一起帶過去
const orderField = () => state.order.replace("-", "");
function pageQuery(l, limit) {
  const p = new URLSearchParams({ folder: state.folder, after: l.after, limit, sort: state.order });
  if (l.after && orderField() !== "path") p.set("key", l.afterKey);
  return p;
}
function setAfter(l, items) {
  if (!items.length) return;
  const last = items[items.length - 1];
  l.after = last.path;
  l.afterKey = last[orderField()];
}
function compare(a, b) {
  const f = orderField();
  const cmp = (x, y) => (x < y ? -1 : x > y ? 1 : 0);
  const byName = a.arc ? a.index - b.index : cmp(a.path, b.path); // 壓縮檔裡的編號就是檔名順序
  return (f === "path" ? byName : cmp(a[f], b[f]) || byName) * (state.order.startsWith("-") ? -1 : 1);
}

$("sort-by").value = state.order;
if (!$("sort-by").value) $("sort-by").value = state.order = "path";
$("sort-by").onchange = (e) => {
  state.order = e.target.value;
  save("order", state.order);
  const b = state.browse;
  if (!browsing() || !b.arc) return reload();
  b.items = [...b.items].sort(compare);
  b.index = 0;
  b.parentStale = true; // 外面的清單是舊的順序,離開時重新載入
  render();
};

// ---------- 佇列 ----------

function resetQueue() {
  state.queue = [];
  state.pos = 0;
  state.after = "";
  state.exhausted = false;
  state.loading = null;
  render();
  return refill();
}

function refill(more = false) {
  if (state.loading || state.exhausted || (!more && state.queue.length - state.pos >= 8)) return state.loading;
  const limit = gridding() ? 100 : 30;
  const folder = state.folder;
  const queue = state.queue;
  state.loading = api(`/api/queue?${pageQuery(state, limit)}`)
    .then(({ items }) => {
      if (folder !== state.folder || queue !== state.queue) return; // 已經換資料夾或換排序
      const have = new Set(state.queue.map((i) => i.path));
      state.queue.push(...items.filter((i) => !have.has(i.path)));
      setAfter(state, items);
      if (items.length < limit) state.exhausted = true;
      state.loading = null;
      render();
    })
    .catch((e) => { state.loading = null; loadFailed(e); });
  return state.loading;
}

// ---------- 連線 ----------

// 瀏覽器對同一台伺服器最多同時開 6 條連線。只把元素移出畫面,下載不會停,
// 會擋住後面的清單和圖片,所以不要的下載要主動取消
function discard(el) {
  for (const v of el.querySelectorAll("video")) stopVideo(v);
  for (const img of el.querySelectorAll("img")) {
    if (img.dataset.src) thumbs.cancel(img);
    else if (!img.complete) { img.onerror = null; img.removeAttribute("src"); }
  }
  el.remove();
}
function stopVideo(v) {
  if (!v.hasAttribute("src")) return;
  v.pause();
  v.onerror = null;
  v.removeAttribute("src");
  v.load();
}

// 圖示的縮圖:只載入看得到的,一次最多 4 張,留連線給清單和操作
const thumbs = {
  waiting: new Set(),
  busy: new Set(),
  over: new Set(), // 超過上限、先不排的
  limit: 100,
  seen: new IntersectionObserver((entries) => {
    for (const { target, isIntersecting } of entries) {
      thumbs.waiting.delete(target);
      thumbs.over.delete(target);
      if (isIntersecting) thumbs.waiting.add(target); // 捲過去的就不排了
    }
    for (const img of thumbs.waiting) {
      if (thumbs.waiting.size <= thumbs.limit) break;
      thumbs.waiting.delete(img); // 最早排的離現在的畫面最遠
      thumbs.over.add(img);
    }
    thumbs.next();
  }, { root: $("browse-grid"), rootMargin: "300px" }),
  next() {
    if (!this.waiting.size && this.over.size) {
      for (const img of [...this.over].slice(-this.limit)) { this.over.delete(img); this.waiting.add(img); }
    }
    showJobsSoon();
    for (const img of this.waiting) {
      if (this.busy.size >= 4) return;
      this.waiting.delete(img);
      this.seen.unobserve(img);
      this.busy.add(img);
      img.src = img.dataset.src;
    }
  },
  done(img) { if (this.busy.delete(img)) this.next(); },
  cancel(img) {
    this.seen.unobserve(img);
    this.waiting.delete(img);
    this.over.delete(img);
    if (!this.busy.delete(img)) return;
    img.onerror = null;
    img.removeAttribute("src");
  },
};

// 預先載入後面幾張大圖。停下來才開始,已經翻過去的就取消
const preloaded = new Map();
let preloadTimer;
function preloadAround(items, index) {
  const want = items.slice(index, index + 5).filter((i) => i.kind === "image").map((i) => itemUrl(i, PREVIEW));
  for (const [url, img] of preloaded) {
    if (want.includes(url)) continue;
    if (!img.complete) img.removeAttribute("src");
    preloaded.delete(url);
  }
  clearTimeout(preloadTimer);
  preloadTimer = setTimeout(() => {
    for (const url of want.slice(items[index]?.kind === "image" ? 1 : 0)) {
      if (preloaded.has(url)) continue;
      const img = new Image();
      img.onload = img.onerror = showJobsSoon;
      img.src = url;
      preloaded.set(url, img);
    }
    showJobsSoon();
  }, 250);
}

// ---------- 排隊狀態 ----------

// 有東西在載入超過 1 秒才顯示,並且每 1.5 秒更新
let jobsTimer = null;
const pendingImages = () => thumbs.waiting.size + thumbs.over.size + thumbs.busy.size
  + [...preloaded.values(), ...stage.querySelectorAll(".card:not(.gone) img")].filter((i) => !i.complete).length;
const waitingVideo = () => {
  const v = topCard()?.querySelector("video");
  return v?.hasAttribute("src") && v.readyState < 2 && !NATIVE_VIDEO.test(topCard().dataset.path) ? v : null;
};
function showJobsSoon() { jobsTimer ??= setTimeout(showJobs, 1000); }
async function showJobs() {
  const video = waitingVideo();
  const images = pendingImages();
  const parts = images ? [`圖片 ${images}`] : [];
  if (video) {
    const path = topCard().dataset.path;
    try {
      const { video: s, ahead } = await api(`/api/jobs?${q(path)}`);
      parts.push(`轉檔 ${s.running}${s.waiting ? `，排隊 ${s.waiting}/${s.limit}` : ""}`);
      const k = topCard()?.dataset.path === path && video.readyState < 2 && topCard().querySelector(".kind");
      if (k) k.textContent = ahead ? `影片 · 排隊中，前面還有 ${ahead} 個` : "影片 · 轉檔中…";
    } catch { /* 只是顯示用的,下次再試 */ }
  }
  $("jobs").hidden = !parts.length;
  $("jobs").textContent = parts.length ? `⏳ ${parts.join(" · ")}` : "";
  jobsTimer = parts.length ? setTimeout(showJobs, 1500) : null;
}

// ---------- 卡片 ----------

let rendered = null;

function makeCard(item) {
  const card = document.createElement("div");
  card.className = "card";
  card.dataset.path = item.path;
  const fail = (msg) => {
    const d = document.createElement("div");
    d.className = "err";
    d.textContent = `${msg}\n${baseName(item.path)}`;
    card.querySelector("img,video")?.remove();
    card.prepend(d);
  };
  if (item.kind === "video") {
    const v = document.createElement("video");
    v.dataset.src = videoUrl(item.path); // 輪到這張才載入
    v.poster = previewUrl(item.path, PREVIEW);
    v.playsInline = true;
    v.loop = true;
    v.muted = state.muted;
    v.preload = "metadata";
    const k = document.createElement("span");
    k.className = "kind";
    const converting = !NATIVE_VIDEO.test(item.path);
    k.textContent = converting ? "影片 · 轉檔中…" : "影片 · 載入中…";
    v.onloadeddata = () => { k.textContent = converting ? "影片（預覽版）" : "影片"; };
    v.failed = () => { k.remove(); fail("這個影片沒辦法播放，或排隊已滿"); };
    card.append(v, k);
  } else if (item.kind === "archive") {
    const d = document.createElement("div");
    d.className = "arc";
    d.textContent = "📦";
    const p = document.createElement("p");
    p.textContent = `${baseName(item.path)}（點一下或按 Enter 打開）`;
    d.append(p);
    card.append(d);
  } else {
    const img = document.createElement("img");
    img.src = itemUrl(item, PREVIEW);
    img.alt = "";
    img.draggable = false;
    img.onerror = () => fail("無法顯示這張圖片，還是可以滑");
    card.append(img);
  }
  for (const [cls, text] of [["keep", "保留"], ["trash", "刪除"], ["undo", "還原上一張"], ["move", "搬移"]]) {
    const b = document.createElement("div");
    b.className = `badge ${cls}`;
    b.textContent = text;
    card.append(b);
  }
  return card;
}

function topCard() { return stage.querySelector(".card:not(.back):not(.gone)"); }

// 已經建好的卡片(尤其是預先載好的鄰近幾張)直接沿用,換張時才不會閃
function placeCards(cur, neighbors) {
  if (rendered === (cur?.path ?? null)) return;
  const existing = new Map([...stage.querySelectorAll(".card:not(.gone)")].map((c) => [c.dataset.path, c]));
  const curEl = cur && (existing.get(cur.path) || makeCard(cur));
  const backEls = neighbors.filter(Boolean).map((it) => existing.get(it.path) || makeCard(it));
  for (const c of existing.values()) if (c !== curEl && !backEls.includes(c)) discard(c);
  for (const b of backEls) { b.classList.add("back"); const v = b.querySelector("video"); if (v) stopVideo(v); stage.prepend(b); }
  if (curEl) {
    curEl.classList.remove("back", "snap");
    curEl.style.transform = "";
    stage.insertBefore(curEl, stage.querySelector(".card.gone"));
    const v = curEl.querySelector("video");
    if (v) {
      v.muted = state.muted;
      if (!v.hasAttribute("src")) { v.onerror = v.failed; v.src = v.dataset.src; showJobsSoon(); }
      v.play().catch(() => {}); }
  }
  rendered = cur?.path ?? null;
  bindVideo();
}

function loadFailed(e) {
  toast(`讀取失敗：${e.message}`);
  $("empty-msg").textContent = "讀取失敗，請重新整理網頁";
}

function showEmpty(cur, exhausted, text) {
  const loading = !exhausted || !!state.stats.scanning;
  $("empty").hidden = !!cur;
  $("empty").classList.toggle("loading", loading);
  $("empty-msg").textContent = loading ? "載入中…" : text;
}

function render() {
  $("arc-close").hidden = !(browsing() && state.browse.arc);
  $("arc-close").title = state.browse.arc ?? "";
  if (browsing()) return renderBrowse();
  // 處理完最後一個時,退回前面跳過、還沒決定的
  if (state.exhausted) state.pos = Math.min(state.pos, Math.max(0, state.queue.length - 1));
  const cur = current();
  showEmpty(cur, state.exhausted, "這個資料夾已經整理完了 🎉");
  setPath($("info"), cur ? `${cur.path} · ${fmtSize(cur.size)} · ${fmtDate(cur.mtime)}` : "");
  for (const id of ["trash-action", "keep-action"]) $(id).disabled = !cur;
  $("prev-action").disabled = state.pos <= 0;
  $("next-action").disabled = !cur || (state.pos >= state.queue.length - 1 && state.exhausted);
  if (gridding()) { renderGrid(); refill(); return; }
  $("view-count").textContent = "";
  placeCards(cur, [state.queue[state.pos + 1], state.queue[state.pos - 1]]);
  renderStrip();
  preloadAround(state.queue, state.pos);
  refill();
}

// 縮圖的 <img> 重複使用,搬位置時不會重新載入
const thumbImgs = new Map();
function thumbImg(src) {
  let img = thumbImgs.get(src);
  if (!img) {
    img = document.createElement("img");
    img.src = src;
    img.alt = "";
    img.draggable = false;
    thumbImgs.set(src, img);
    if (thumbImgs.size > 40) thumbImgs.delete(thumbImgs.keys().next().value);
  }
  return img;
}

function thumb(cls, src, fallback) {
  const d = document.createElement("button");
  d.type = "button";
  d.className = `st ${cls}`;
  if (src) {
    const img = thumbImg(src);
    img.onerror = () => { img.remove(); d.prepend(fallback); };
    d.append(img);
  } else {
    d.append(fallback);
  }
  return d;
}

const itemThumb = (it, cls) => {
  const t = it.kind === "archive" ? thumb(cls, null, "📦")
    : thumb(cls, itemUrl(it, 200), it.kind === "video" ? "🎬" : "🖼");
  t.setAttribute("aria-label", baseName(it.path));
  if (cls === "cur") t.setAttribute("aria-current", "true");
  return t;
};

// 縮圖列每次都重建,鍵盤焦點要留在目前這張
function fillStrip(...els) {
  const strip = $("strip");
  const focused = strip.contains(document.activeElement);
  strip.replaceChildren(...els);
  // 已經不在縮圖列、又還沒載入完的,不用再等
  for (const [src, img] of thumbImgs) {
    if (img.complete || strip.contains(img)) continue;
    img.onerror = null;
    img.removeAttribute("src");
    thumbImgs.delete(src);
  }
  if (focused) strip.querySelector(".cur")?.focus();
}

function renderStrip() {
  const prev = state.history.at(-1);
  let p;
  if (!prev) {
    p = thumb("prev none", null, "");
  } else if (prev.batch) {
    p = thumb("prev", null, "");
    p.textContent = `${prev.decision === "trash" ? "✕" : "✓"}${prev.batch}`;
    p.style.color = prev.decision === "trash" ? "var(--bad)" : "var(--good)";
    p.style.fontSize = "13px";
  } else {
    const it = prev.item;
    // 保留的還在原位,刪除的在垃圾桶,搬移的在新位置
    const loc = prev.decision === "keep" ? it.path : prev.trash_path;
    const src = loc ? previewUrl(loc, 200, prev.decision === "trash") : null;
    p = thumb("prev", src, it.kind === "video" ? "🎬" : "🖼");
    const m = document.createElement("span");
    m.className = `mark ${prev.decision}`;
    m.textContent = { keep: "✓", trash: "✕", move: "➜" }[prev.decision];
    p.append(m);
  }
  if (prev) { p.title = "上一個決定（點一下還原）"; p.onclick = undo; }
  const from = Math.max(0, state.pos - 1);
  const rest = state.queue.slice(from, from + 5).map((it, k) => {
    const delta = from + k - state.pos;
    const t = itemThumb(it, delta ? "next" : "cur");
    t.style.cursor = "pointer";
    t.onclick = () => go(delta);
    return t;
  });
  fillStrip(p, ...rest);
}

function bindVideo() {
  const v = topCard()?.querySelector("video");
  $("seek-row").hidden = !v;
  if (!v) return;
  $("mute-btn").textContent = v.muted ? "🔇" : "🔊";
  const upd = () => {
    if (!dragging) $("seek").value = v.duration ? (v.currentTime / v.duration) * 1000 : 0;
    $("time").textContent = `${fmtTime(v.currentTime)} / ${fmtTime(v.duration)}`;
  };
  v.ontimeupdate = upd;
  v.onloadedmetadata = upd;
  upd();
}

$("seek").oninput = (e) => {
  const v = topCard()?.querySelector("video");
  if (v?.duration) v.currentTime = (e.target.value / 1000) * v.duration;
};
$("mute-btn").onclick = () => {
  const v = topCard()?.querySelector("video");
  state.muted = !state.muted;
  save("muted", state.muted ? "1" : "0");
  if (v) { v.muted = state.muted; if (!state.muted) v.play().catch(() => {}); }
  $("mute-btn").textContent = state.muted ? "🔇" : "🔊";
};

// ---------- 決定 ----------

async function decide(decision, target) {
  const pos = state.pos;
  const item = current();
  const card = topCard();
  if (!item || state.busy) return;
  state.busy = true;
  if (card) {
    card.classList.add("fly", "gone");
    const dir = decision === "keep" ? 1 : -1;
    card.style.transform = decision === "move"
      ? "translate(0, 120%) scale(.6)"
      : `translate(${dir * 150}%, 0) rotate(${dir * 25}deg)`;
    card.style.opacity = "0";
    card.querySelector("video")?.pause();
    setTimeout(() => discard(card), 260);
  }
  bump(item.path, -1, decision === "trash" ? 1 : 0);
  const entry = { item, decision };
  state.history.push(entry);
  state.queue.splice(pos, 1);
  render();
  state.busy = false;
  try {
    const r = await api("/api/decide", { path: item.path, decision, target });
    if (decision === "move") toast(`已搬到 ${parentOf(r.trash_path) || "根目錄"}`);
    entry.trash_path = r.trash_path;
    if (state.history.at(-1) === entry && !browsing()) renderStrip();
  } catch (e) {
    toast(`沒處理成功：${e.message}`);
    state.history = state.history.filter((h) => h !== entry);
    bump(item.path, 1, decision === "trash" ? -1 : 0);
    state.pos = Math.min(pos, state.queue.length);
    state.queue.splice(state.pos, 0, item);
    render();
  }
  refreshFoldersSoon();
}

async function undo() {
  try {
    const { item } = await api("/api/undo", {});
    if (!item) return toast("沒有可以還原的動作");
    const top = state.history.at(-1);
    if (item.batch) {
      if (top?.batch) state.history.pop();
      const what = item.undone === "trash" ? "從垃圾桶救回" : "取消保留";
      toast(`已整批${what}（${item.batch} 個）${item.failed?.length ? `，${item.failed.length} 個失敗` : ""}`);
      await loadFolders();
      return browsing() && state.browse.arc ? undefined : reload();
    }
    if (top?.item?.path === item.path) state.history.pop();
    const label = { trash: "已從垃圾桶救回", keep: "已取消保留", move: "已搬回原位" }[item.undone];
    const inFolder = !state.folder || item.path.startsWith(state.folder + "/");
    if (browsing()) {
      if (inFolder && item.kind) browseRestored(item);
    } else if (inFolder && item.kind && item.pending) {
      // 插在目前的位置,還原後馬上看到它,下一張就是剛才在看的
      const old = state.queue.findIndex((i) => i.path === item.path);
      if (old >= 0) state.queue.splice(old, 1);
      if (old >= 0 && old < state.pos) state.pos--;
      state.queue.splice(state.pos, 0, { path: item.path, kind: item.kind, size: item.size, mtime: item.mtime });
      render();
    }
    toast(`${label}：${baseName(item.path)}${inFolder ? "" : "（在其他資料夾）"}`);
    await loadFolders();
  } catch (e) {
    toast(`還原失敗：${e.message}`);
  }
}

// ---------- 瀏覽模式 ----------

// 瀏覽模式的刪除:已經保留的也可以刪
async function browseTrash(item) {
  const b = state.browse;
  if (state.busy) return;
  state.busy = true;
  try {
    const r = await api("/api/trash-item", { path: item.path });
    state.history.push({ item, decision: "trash", trash_path: r.trash_path });
    bump(item.path, r.pending ? -1 : 0, 1);
    const i = b.items.indexOf(item);
    b.items.splice(i, 1);
    if (i < b.index) b.index--;
    b.index = Math.max(0, Math.min(b.index, b.items.length - 1));
    if (b === state.browse && browsing()) render();
    toast(`已移到垃圾桶：${baseName(item.path)}（按右鍵可以還原）`);
    refreshFoldersSoon();
  } catch (e) {
    toast(`沒刪除成功：${e.message}`);
  } finally {
    state.busy = false;
  }
}

// 還原後放回瀏覽清單原本的位置
function browseRestored(item) {
  const b = state.browse.parent ?? state.browse;
  const old = b.items.findIndex((i) => i.path === item.path);
  const entry = { path: item.path, kind: item.kind, size: item.size, mtime: item.mtime, decision: item.decision };
  if (old >= 0) b.items.splice(old, 1, entry);
  else {
    let i = b.items.findIndex((x) => compare(x, entry) > 0);
    if (i < 0) {
      if (!b.exhausted) return; // 還沒載入到那裡,捲下去就會看到
      i = b.items.length;
    }
    b.items.splice(i, 0, entry);
    b.index = i;
  }
  render();
}

function reload() {
  dropGrid();
  rendered = null;
  stage.querySelectorAll(".card").forEach(discard);
  return browsing() ? resetBrowse() : resetQueue();
}

function setModeLabel() {
  $("mode-btn").querySelector(".ic").textContent = browsing() ? "✋" : "👁";
  $("mode-btn").querySelector(".lbl").textContent = browsing() ? " 整理" : " 瀏覽";
}

function setMode(mode) {
  state.mode = mode;
  save("mode", mode);
  applyView();
  setModeLabel();
  $("mode-btn").title = browsing() ? "切回整理模式" : "切到純瀏覽模式（只看不處理）";
  reload();
}

// ---------- 壓縮檔 ----------

async function openArchive(path) {
  const parent = state.browse;
  toast("正在打開壓縮檔…");
  try {
    const { items, mtime, files } = await api(`/api/archive?${q(path)}`);
    if (parent !== state.browse || !browsing()) return; // 等待時已經換到別的地方
    const usable = items.filter((i) => !i.encrypted);
    if (!usable.length) return toast(items.length ? "這個壓縮檔需要密碼，密碼清單裡沒有符合的" : `壓縮檔裡沒有圖片（共 ${files} 個檔案）`);
    const locked = items.length - usable.length;
    toast(locked ? `${locked} 張圖片需要密碼，沒有列出` : `${usable.length} 張圖片`);
    state.browse = {
      parent, arc: path, view: state.view, index: 0, after: "", exhausted: true, loading: null,
      items: usable.map((i) => ({ arc: path, index: i.index, path: `${path}/${i.name}`, kind: "image", size: i.size, mtime })),
    };
    state.browse.items.sort(compare);
    setView(state.view === "single" ? state.lastGrid : state.view);
  } catch (e) { toast(e.message); }
}

function closeArchive() {
  const { parent, view, parentStale } = state.browse;
  if (!parent) return;
  state.browse = parent;
  setView(view);
  if (parentStale) reload();
}
$("arc-close").onclick = closeArchive;

function applyView() {
  if (state.view !== "single") state.lastGrid = state.view;
  document.body.classList.toggle("browse", browsing());
  document.body.classList.toggle("grid", gridding());
  for (const b of $("view-bar").querySelectorAll("button")) {
    b.classList.toggle("on", b.dataset.view === state.view);
    b.setAttribute("aria-pressed", b.dataset.view === state.view);
  }
}

function setView(view) {
  state.views[state.mode] = view;
  save(browsing() ? "view" : "sort-view", view);
  applyView();
  render();
  if (gridding()) gridSelect(list().index);
  else dropGrid();
}
$("view-bar").onclick = (e) => { if (e.target.dataset.view) setView(e.target.dataset.view); };

function makeIcon(it) {
  const el = document.createElement("button");
  el.item = it;
  el.className = "icon";
  el.type = "button";
  el.title = it.path;
  const pic = document.createElement("div");
  pic.className = "pic";
  const img = document.createElement("img");
  img.alt = "";
  img.draggable = false;
  img.onload = () => thumbs.done(img);
  img.onerror = () => { thumbs.done(img); img.replaceWith(it.kind === "video" ? "🎬" : "🖼"); };
  if (it.kind === "archive") {
    pic.append("📦");
  } else {
    img.dataset.src = itemUrl(it, state.view === "s" ? 200 : 400);
    pic.append(img);
    thumbs.seen.observe(img);
  }
  const name = document.createElement("div");
  name.className = "name";
  name.textContent = baseName(it.path);
  el.append(pic, name);
  const mark = (cls, text) => {
    const m = document.createElement("span");
    m.className = cls;
    m.textContent = text;
    el.append(m);
  };
  if (it.decision === "keep") mark("mark", "✓");
  if (it.kind === "video") mark("vid", "▶");
  el.setAttribute("aria-label", name.textContent);
  el.onclick = () => {
    gridSelect(iconIndex(el));
    it.kind === "archive" ? openArchive(it.path) : setView("single");
  };
  return el;
}

// 整理模式和瀏覽模式共用同一套圖示。items 的陣列換掉時(換資料夾)整個重建,
// 其他時候只補上新的、拿掉不在的,已經載好的縮圖不會重來
let gridOf = {};
function renderGrid() {
  const { items, exhausted } = list();
  const grid = $("browse-grid");
  placeCards(undefined, []);
  preloadAround([], 0);
  if (gridOf.items !== items || gridOf.view !== state.view) {
    [...grid.children].forEach(discard);
    grid.className = state.view;
    grid.scrollTop = 0;
    gridOf = { items, view: state.view };
  }
  const focused = grid.contains(document.activeElement);
  const have = new Set(items);
  for (const el of [...grid.children]) if (!have.has(el.item)) discard(el);
  let el = grid.firstElementChild;
  for (const it of items) {
    if (el?.item === it) el = el.nextElementSibling;
    else grid.insertBefore(makeIcon(it), el);
  }
  grid.hidden = !items.length;
  $("view-count").textContent = `${items.length}${exhausted ? "" : "+"} 個`;
  const cur = markCur();
  if (focused && !grid.contains(document.activeElement)) cur?.focus();
  gridMore();
}

function dropGrid() {
  [...$("browse-grid").children].forEach(discard);
  gridOf = {};
}

function markCur() {
  const grid = $("browse-grid");
  const cur = grid.children[list().index];
  const old = grid.querySelector(".cur");
  if (old !== cur) { old?.classList.remove("cur"); cur?.classList.add("cur"); }
  return cur;
}

function gridMore() {
  const g = $("browse-grid");
  if (gridding() && g.scrollHeight - g.scrollTop - g.clientHeight < 800) browsing() ? browseMore() : refill(true);
}
$("browse-grid").addEventListener("scroll", gridMore, { passive: true });

const iconIndex = (el) => [...$("browse-grid").children].indexOf(el);

// 用 Tab 移動時,選取框跟著焦點走
$("browse-grid").addEventListener("focusin", (e) => {
  const i = iconIndex(e.target.closest(".icon"));
  if (i < 0) return;
  list().index = i;
  markCur();
});

function gridSelect(i) {
  const l = list();
  l.index = Math.max(0, Math.min(i, l.items.length - 1));
  const el = markCur();
  el?.focus({ preventScroll: true });
  el?.scrollIntoView({ block: "nearest" });
}

function resetBrowse() {
  state.browse = { items: [], index: 0, after: "", exhausted: false, loading: null };
  render();
  return browseMore();
}

function browseMore() {
  const b = state.browse;
  if (b.loading || b.exhausted) return b.loading;
  const folder = state.folder;
  b.loading = api(`/api/list?${pageQuery(b, 100)}`)
    .then(({ items }) => {
      if (folder !== state.folder || b !== state.browse) return;
      b.items.push(...items);
      setAfter(b, items);
      if (items.length < 100) b.exhausted = true;
      b.loading = null;
      render();
    })
    .catch((e) => { b.loading = null; loadFailed(e); });
  return b.loading;
}

function renderBrowse() {
  const b = state.browse;
  const cur = b.items[b.index];
  showEmpty(cur, b.exhausted, "這個資料夾沒有圖片或影片");
  if (gridding()) return renderGrid();
  $("view-count").textContent = "";
  placeCards(cur, [b.items[b.index + 1], b.items[b.index - 1]]);
  const total = b.exhausted ? b.items.length : `${b.items.length}+`;
  setPath($("info"), cur
    ? `${cur.path} · ${fmtSize(cur.size)} · ${fmtDate(cur.mtime)}${cur.decision === "keep" ? " · ✓ 已保留" : ""} · ${b.index + 1}/${total}`
    : "");
  $("prev-action").disabled = b.index <= 0;
  $("next-action").disabled = !cur || (b.index >= b.items.length - 1 && b.exhausted);
  const from = Math.max(0, b.index - 2);
  fillStrip(...b.items.slice(from, b.index + 4).map((it, k) => {
    const i = from + k;
    const t = itemThumb(it, i === b.index ? "cur" : "next");
    if (it.decision === "keep") {
      const m = document.createElement("span");
      m.className = "mark keep";
      m.textContent = "✓";
      t.append(m);
    }
    t.style.cursor = "pointer";
    t.onclick = () => go(i - b.index);
    return t;
  }));
  preloadAround(b.items, b.index);
  if (b.index >= b.items.length - 10) browseMore();
}

// 前後翻看,兩種模式共用,不做任何決定
function go(delta) {
  const b = state.browse;
  const items = browsing() ? b.items : state.queue;
  const ni = (browsing() ? b.index : state.pos) + delta;
  if (!delta || state.busy) return;
  if (ni < 0) return toast("已經是第一張");
  if (ni >= items.length) {
    if (!(browsing() ? b : state).exhausted) { browsing() ? browseMore() : refill(); return toast("載入中…"); }
    return toast("已經是最後一張");
  }
  const card = topCard();
  if (card) {
    card.classList.add("fly", "gone");
    card.style.transform = `translate(${delta > 0 ? -110 : 110}%, 0)`;
    card.style.opacity = "0";
    card.querySelector("video")?.pause();
    setTimeout(() => discard(card), 260);
  }
  if (browsing()) b.index = ni; else state.pos = ni;
  render();
}

// ---------- 右鍵選單 ----------

const menu = $("item-menu");

function openMenu(x, y) {
  const item = list().items[list().index];
  if (!item || item.arc || item.kind === "archive") return false; // 壓縮檔只能看
  const options = browsing()
    ? [["✕ 刪除（移到垃圾桶）", () => browseTrash(item), "bad"], ["↶ 還原上一步", undo]]
    : [["✓ 保留", () => decide("keep")], ["✕ 刪除（移到垃圾桶）", () => decide("trash"), "bad"],
      ["📁 搬移…", openMove], ["↶ 還原上一步", undo]];
  menu.replaceChildren(...options.map(([text, fn, cls]) => {
    const b = document.createElement("button");
    b.type = "button";
    b.setAttribute("role", "menuitem");
    b.className = cls ?? "";
    b.textContent = text;
    b.onclick = () => { closeMenu(); fn(); };
    return b;
  }));
  menu.returnTo = document.activeElement;
  menu.hidden = false;
  menu.style.left = `${Math.max(4, Math.min(x, innerWidth - menu.offsetWidth - 4))}px`;
  menu.style.top = `${Math.max(4, Math.min(y, innerHeight - menu.offsetHeight - 4))}px`;
  menu.firstElementChild.focus({ preventScroll: true });
  return true;
}

function closeMenu() {
  if (menu.hidden) return;
  const inside = menu.contains(document.activeElement);
  menu.hidden = true;
  if (inside && menu.returnTo?.isConnected) menu.returnTo.focus({ preventScroll: true });
}

$("sort-view").addEventListener("contextmenu", (e) => {
  const icon = e.target.closest(".icon");
  if (!icon && !e.target.closest("#stage")) return;
  if (drag) { // 觸控長按或 Ctrl+點擊會先開始拖曳
    drag.card.style.transform = "";
    drag = null;
    dragging = false;
    stage.classList.remove("dragging");
  }
  if (icon) gridSelect(iconIndex(icon));
  // 用鍵盤的選單鍵打開時沒有滑鼠位置
  const r = (icon ?? stage).getBoundingClientRect();
  const byKey = !e.clientX && !e.clientY;
  if (openMenu(byKey ? r.left + r.width / 2 : e.clientX, byKey ? r.top + r.height / 2 : e.clientY)) e.preventDefault();
});
document.addEventListener("pointerdown", (e) => { if (!menu.contains(e.target)) closeMenu(); }, true);
$("browse-grid").addEventListener("scroll", closeMenu, { passive: true });
addEventListener("resize", closeMenu);
menu.onkeydown = (e) => {
  e.stopPropagation(); // 不要觸發整頁的快捷鍵
  const move = { ArrowDown: 1, ArrowUp: -1 }[e.key];
  if (move) {
    e.preventDefault();
    const all = [...menu.children];
    all[(all.indexOf(document.activeElement) + move + all.length) % all.length].focus();
  } else if (e.key === "Escape" || e.key === "Tab") {
    e.preventDefault();
    closeMenu();
  }
};

// ---------- 拖曳 ----------

let drag = null;
let dragging = false;

stage.addEventListener("pointerdown", (e) => {
  const card = topCard();
  if (!card || state.busy || e.button > 0) return;
  drag = { card, x: e.clientX, y: e.clientY, t: performance.now(), dx: 0, dy: 0 };
  card.classList.remove("snap");
  stage.setPointerCapture(e.pointerId);
});

stage.addEventListener("pointermove", (e) => {
  if (!drag) return;
  drag.dx = e.clientX - drag.x;
  drag.dy = e.clientY - drag.y;
  const { dx, dy } = drag;
  if (Math.abs(dx) > 6 || Math.abs(dy) > 6) { dragging = true; stage.classList.add("dragging"); }
  if (browsing()) {
    drag.card.style.transform = `translate(${dx}px, 0)`;
    return;
  }
  const vert = isVertical(dx, dy);
  drag.card.style.transform = vert
    ? `translate(${dx * 0.3}px, ${dy * 0.6}px)`
    : `translate(${dx}px, ${dy * 0.3}px) rotate(${dx / 18}deg)`;
  const p = Math.min(Math.abs(dx) / (stage.clientWidth * 0.25), 1);
  const q = Math.min(Math.abs(dy) / VERTICAL_DY, 1);
  drag.card.querySelector(".badge.keep").style.opacity = !vert && dx > 0 ? p : 0;
  drag.card.querySelector(".badge.trash").style.opacity = !vert && dx < 0 ? p : 0;
  drag.card.querySelector(".badge.undo").style.opacity = vert && dy < 0 ? q : 0;
  drag.card.querySelector(".badge.move").style.opacity = vert && dy > 0 ? q : 0;
});

const VERTICAL_DY = 90;
// 垂直距離明顯大於水平距離,才算上滑(還原)或下滑(搬移)
const isVertical = (dx, dy) => Math.abs(dy) > 20 && Math.abs(dy) > Math.abs(dx) * 1.2;

function endDrag(e) {
  if (!drag) return;
  const { card, dx, dy, t } = drag;
  stage.classList.remove("dragging");
  const v = Math.abs(dx) / Math.max(performance.now() - t, 1);
  drag = null;
  const vert = isVertical(dx, dy);
  const swiped = !vert && (Math.abs(dx) > stage.clientWidth * 0.25 || (Math.abs(dx) > 40 && v > 0.6));
  if (browsing()) {
    // 跟一般相簿一樣:往左滑看下一張;垂直拖動沒有作用,照常彈回原位
    if (swiped) {
      dragging = false;
      card.classList.add("snap");
      card.style.transform = "";
      return go(dx < 0 ? 1 : -1);
    }
  } else if (vert && Math.abs(dy) > VERTICAL_DY) {
    dragging = false;
    card.classList.add("snap");
    card.style.transform = "";
    card.querySelectorAll(".badge").forEach((b) => { b.style.opacity = 0; });
    return dy < 0 ? undo() : openMove();
  } else if (swiped) {
    dragging = false;
    return decide(dx > 0 ? "keep" : "trash");
  }
  card.classList.add("snap");
  card.style.transform = "";
  card.querySelectorAll(".badge").forEach((b) => { b.style.opacity = 0; });
  if (!dragging && e.type === "pointerup") {
    const it = browsing() && state.browse.items[state.browse.index];
    if (it?.kind === "archive") openArchive(it.path);
    const video = card.querySelector("video");
    if (video) video.paused ? video.play().catch(() => {}) : video.pause();
  }
  dragging = false;
}
stage.addEventListener("pointerup", endDrag);
stage.addEventListener("pointercancel", endDrag);

// ---------- 滾輪 ----------

// 滑鼠滾一格換一張;觸控板會連續送出很多小事件,一次滑動只換一張
const wheel = { sum: 0, last: 0, stepped: 0, smooth: false };
$("sort-view").addEventListener("wheel", (e) => {
  if (e.ctrlKey || e.metaKey || gridding()) return; // 縮放,或捲動圖示
  e.preventDefault();
  if (drag || !e.deltaY || Math.abs(e.deltaX) > Math.abs(e.deltaY)) return;
  const now = performance.now();
  if (now - wheel.last > 150) { wheel.sum = 0; wheel.stepped = 0; wheel.smooth = false; }
  wheel.last = now;
  const notch = e.deltaMode !== 0 || Math.abs(e.deltaY) >= 100;
  if (!notch) wheel.smooth = true;
  wheel.sum += e.deltaY;
  if (wheel.smooth ? wheel.stepped || Math.abs(wheel.sum) < 30 : now - wheel.stepped < 80) return;
  wheel.stepped = now;
  go(e.deltaY > 0 ? 1 : -1);
}, { passive: false });

// ---------- 垃圾桶 ----------

async function showTrash() {
  $("sort-view").hidden = true;
  $("trash-view").hidden = false;
  topCard()?.querySelector("video")?.pause();
  await loadTrash();
}

async function loadTrash() {
  const { items, stats } = await api("/api/trash");
  state.stats = stats;
  updateCounts();
  $("trash-summary").textContent = `${items.length} 個 · ${fmtSize(stats.trash_bytes)}`;
  $("purge-btn").disabled = $("restore-all-btn").disabled = !items.length;
  $("grid").replaceChildren(...items.map((it) => {
    const tile = document.createElement("div");
    tile.className = "tile";
    const thumb = document.createElement("div");
    thumb.className = "thumb";
    const img = document.createElement("img");
    img.loading = "lazy";
    img.src = previewUrl(it.trash_path, 400, true);
    img.onerror = () => { img.replaceWith(it.kind === "video" ? "🎬" : "🖼"); };
    thumb.append(img);
    const name = document.createElement("div");
    name.className = "name";
    setPath(name, it.path);
    name.title = it.path;
    const btn = document.createElement("button");
    btn.textContent = "還原";
    btn.onclick = async () => {
      btn.disabled = true;
      try {
        await api("/api/restore", { path: it.path });
        tile.remove();
        await loadTrash();
      } catch (e) { toast(e.message); btn.disabled = false; }
    };
    tile.append(thumb, name, btn);
    return tile;
  }));
}

$("trash-btn").onclick = () => showTrash().catch((e) => toast(e.message));
$("back-btn").onclick = async () => {
  $("trash-view").hidden = true;
  $("sort-view").hidden = false;
  await loadFolders();
  await reload();
};
$("restore-all-btn").onclick = async () => {
  if (!confirm("把垃圾桶裡的檔案全部搬回原位？")) return;
  try {
    const r = await api("/api/restore", { all: true });
    toast(`還原了 ${r.restored} 個${r.failed.length ? `，${r.failed.length} 個失敗` : ""}`);
  } catch (e) { toast(e.message); }
  await loadTrash();
};
$("purge-btn").onclick = async () => {
  const n = state.stats.trashed ?? 0;
  if (!confirm(`永久刪除垃圾桶裡的 ${n} 個檔案（${fmtSize(state.stats.trash_bytes ?? 0)}）？\n這一步無法還原。`)) return;
  try {
    const r = await api("/api/purge", { confirm: "DELETE" });
    toast(`刪除了 ${r.deleted} 個，釋放 ${fmtSize(r.freed)}${r.failed.length ? `，${r.failed.length} 個失敗` : ""}`);
  } catch (e) { toast(e.message); }
  await loadTrash();
};

// ---------- 其他控制 ----------

$("rescan-btn").onclick = async () => {
  toast("掃描中…");
  try {
    const r = await api("/api/rescan", {});
    toast(`掃描完成，共 ${r.total} 個檔案`);
    await loadFolders();
    await reload();
  } catch (e) { toast(e.message); }
};
$("reset-kept-btn").onclick = async () => {
  try {
    const r = await api("/api/reset-kept", { folder: state.folder });
    toast(`重新列出 ${r.reset} 個`);
    await loadFolders();
    await resetQueue();
  } catch (e) { toast(e.message); }
};
async function decideAll(decision) {
  const f = state.folders.find((x) => x.path === state.folder);
  if (!f?.pending) return toast("這個資料夾已經沒有待處理的檔案");
  const name = state.folder || "全部";
  const what = decision === "keep" ? "全部標成保留" : "全部移到垃圾桶";
  if (!confirm(`把「${name}」剩下的 ${f.pending} 個檔案（含子資料夾）${what}？\n之後可以用「還原上一步」整批撤回。`)) return;
  toast("處理中…");
  try {
    const r = await api("/api/decide-all", { folder: state.folder, decision });
    if (r.count) state.history.push({ batch: r.count, decision });
    toast(`已${decision === "keep" ? "保留" : "移到垃圾桶"} ${r.count} 個${r.failed.length ? `，${r.failed.length} 個失敗` : ""}`);
    await loadFolders();
    await resetQueue();
  } catch (e) { toast(e.message); }
}
$("keep-all-btn").onclick = () => decideAll("keep");
$("trash-all-btn").onclick = () => decideAll("trash");
$("trash-action").onclick = () => decide("trash");
$("keep-action").onclick = () => decide("keep");
$("undo-action").onclick = undo;
$("move-action").onclick = () => openMove();
$("prev-action").onclick = () => go(-1);
$("next-action").onclick = () => go(1);
$("mode-btn").onclick = () => setMode(browsing() ? "sort" : "browse");

// ---------- 搬移 ----------

const recentTargets = () => { try { return JSON.parse(load("recent", "[]")) || []; } catch { return []; } };

function openMove() {
  if (browsing() || !current() || state.busy) return;
  $("move-filter").value = "";
  renderMoveList();
  $("move-dialog").showModal();
  if (!isMobile()) $("move-filter").focus();
}

function renderMoveList() {
  const item = current();
  if (!item) return;
  const here = parentOf(item.path);
  const q = $("move-filter").value.trim().replace(/^\/+|\/+$/g, "");
  const ql = q.toLowerCase();
  const all = state.folders.map((f) => f.path).filter((p) => p !== here);
  const match = (p) => !ql || p.toLowerCase().includes(ql);
  const opt = (path, label, cls = "") => {
    const b = document.createElement("button");
    b.type = "button";
    b.className = `move-opt ${cls}`;
    setPath(b, label ?? (path || "（根目錄）"));
    b.onclick = () => moveTo(path);
    return b;
  };
  const head = (t) => { const d = document.createElement("div"); d.className = "move-head"; d.textContent = t; return d; };
  const rows = [];
  if (q && q !== here && !all.includes(q)) rows.push(opt(q, `＋ 新增資料夾並搬過去：${q}`, "new"));
  const recent = recentTargets().filter((p) => p !== here && match(p));
  if (recent.length) rows.push(head("最近用過"), ...recent.map((p) => opt(p)));
  const rest = all.filter(match);
  if (rest.length) rows.push(head("所有資料夾"), ...rest.slice(0, 300).map((p) => opt(p)));
  if (!rows.length) rows.push(head("沒有符合的資料夾"));
  $("move-list").replaceChildren(...rows);
}

function moveTo(path) {
  $("move-dialog").close();
  save("recent", JSON.stringify([path, ...recentTargets().filter((p) => p !== path)].slice(0, 8)));
  decide("move", path);
}

$("move-filter").oninput = renderMoveList;
$("move-filter").onkeydown = (e) => {
  if (e.key === "Enter") { e.preventDefault(); $("move-list").querySelector(".move-opt")?.click(); }
};
$("move-cancel").onclick = () => $("move-dialog").close();
$("move-dialog").onclick = (e) => { if (e.target === $("move-dialog")) $("move-dialog").close(); };

document.addEventListener("keydown", (e) => {
  if (!$("trash-view").hidden || document.querySelector("dialog[open]") || e.metaKey || e.ctrlKey) return;
  // 用鍵盤把焦點移到按鈕上時,空白鍵和 Enter 是按下那個按鈕
  if ((e.key === " " || e.key === "Enter") && e.target.matches?.("button:focus-visible")) return;
  if (gridding()) {
    if (e.key === "Escape") return browsing() ? closeArchive() : undefined;
    const cols = getComputedStyle($("browse-grid")).gridTemplateColumns.split(" ").length;
    const step = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -cols, ArrowDown: cols }[e.key];
    if (step) { e.preventDefault(); gridSelect(list().index + step); return; }
    // 整理模式的 D、K 等按鍵照常作用在選到的圖示。Enter 和空白鍵由圖示按鈕自己處理,會打開單張
    if (browsing() || e.key === " ") return;
  }
  if (browsing()) {
    if (e.key === "Escape") return setView(state.lastGrid);
    const it = state.browse.items[state.browse.index];
    if (e.key === "Enter" && it?.kind === "archive") { e.preventDefault(); return openArchive(it.path); }
    if (e.key === "ArrowLeft" || e.key === "ArrowUp") { e.preventDefault(); go(-1); }
    else if (e.key === "ArrowRight" || e.key === "ArrowDown") { e.preventDefault(); go(1); }
    else if (e.key === " ") {
      const v = topCard()?.querySelector("video");
      if (v) { e.preventDefault(); v.paused ? v.play().catch(() => {}) : v.pause(); }
    }
    return;
  }
  if (e.key === "Escape") setView(state.lastGrid);
  else if (e.key === "ArrowLeft") { e.preventDefault(); go(-1); }
  else if (e.key === "ArrowRight") { e.preventDefault(); go(1); }
  else if (e.key === "d" || e.key === "D" || e.key === "Delete") { e.preventDefault(); decide("trash"); }
  else if (e.key === "k" || e.key === "K") { e.preventDefault(); decide("keep"); }
  else if (e.key === "ArrowUp" || e.key === "u" || e.key === "U" || e.key === "Backspace") { e.preventDefault(); undo(); }
  else if (e.key === "ArrowDown" || e.key === "m" || e.key === "M") { e.preventDefault(); openMove(); }
  else if (e.key === " ") {
    const v = topCard()?.querySelector("video");
    if (v) { e.preventDefault(); v.paused ? v.play().catch(() => {}) : v.pause(); }
  }
});

// ---------- 帳號 ----------

let me = null;

function accountMsg(msg, bad = false) {
  $("account-msg").textContent = msg;
  $("account-msg").classList.toggle("bad", bad);
}

// 執行帳號操作,把結果顯示在對話框裡(toast 會擋在對話框後面)
async function accountDo(path, body, done) {
  accountMsg("處理中…");
  try {
    await api(path, body);
    if (me.admin) await loadUsers();
    accountMsg(done);
    return true;
  } catch (e) { accountMsg(e.message, true); return false; }
}

async function loadUsers() {
  const { users } = await api("/api/users");
  $("user-list").replaceChildren(...users.map((u) => {
    const row = document.createElement("div");
    row.className = "user-row";
    const name = document.createElement("span");
    name.className = "n";
    name.textContent = u.username + (u.admin ? "（管理員）" : "");
    row.append(name);
    if (!u.admin) {
      const btn = (label, cls, fn) => {
        const b = document.createElement("button");
        b.type = "button";
        b.className = `chip ${cls}`;
        b.textContent = label;
        b.onclick = fn;
        row.append(b);
      };
      btn("重設密碼", "", () => {
        const password = prompt(`輸入「${u.username}」的新密碼（至少 8 個字元）`);
        if (password) accountDo("/api/users/password", { username: u.username, password }, `已重設「${u.username}」的密碼`);
      });
      btn("刪除", "danger", () => {
        if (confirm(`刪除使用者「${u.username}」？`)) accountDo("/api/users/delete", { username: u.username }, `已刪除「${u.username}」`);
      });
    }
    return row;
  }));
}

$("account-btn").onclick = () => {
  if (!me) return;
  accountMsg("");
  $("account-dialog").showModal();
  if (me.admin) Promise.all([loadUsers(), loadArchivePasswords()]).catch((e) => accountMsg(e.message, true));
};

async function loadArchivePasswords() {
  const { passwords } = await api("/api/archive-passwords");
  $("arcpw-form").elements.passwords.value = passwords.join("\n");
}
$("arcpw-form").onsubmit = (e) => {
  e.preventDefault();
  const passwords = e.target.elements.passwords.value.split(/\r?\n/).filter(Boolean);
  accountDo("/api/archive-passwords", { passwords }, `已儲存 ${new Set(passwords).size} 個密碼`);
};
$("account-close").onclick = () => $("account-dialog").close();
$("logout-btn").onclick = async () => {
  try { await api("/api/logout", {}); location.reload(); } catch (e) { accountMsg(e.message, true); }
};
$("password-form").onsubmit = async (e) => {
  e.preventDefault();
  const form = e.target;
  if (await accountDo("/api/password", Object.fromEntries(new FormData(form)), "已更改密碼，其他裝置要重新登入")) form.reset();
};
$("user-form").onsubmit = async (e) => {
  e.preventDefault();
  const form = e.target;
  const body = Object.fromEntries(new FormData(form));
  if (await accountDo("/api/users", body, `已新增「${body.username}」`)) form.reset();
};

api("/api/me").then((u) => {
  me = u;
  $("account-name").textContent = $("account-title").textContent = u.username;
  $("users-section").hidden = $("arcpw-form").hidden = !u.admin;
}).catch(() => {});

// iOS Safari 不理會 user-scalable=no,兩指縮放要在這裡擋
document.addEventListener("gesturestart", (e) => e.preventDefault());

applyView();
setModeLabel();
loadFolders().then(reload).catch((e) => toast(`連不上伺服器：${e.message}`));
