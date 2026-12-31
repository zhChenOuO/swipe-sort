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
  views: { browse: savedView("browse-view"), sort: savedView("sort-view2") },
  get view() { return this.views[this.mode]; },
  lastGrid: "l",
  order: load("order", "path"),
  // 瀏覽模式:可以前後翻,不做任何決定
  browse: { items: [], index: 0, after: "", exhausted: false, loading: null },
};
// 選取多個:圖示(清單裡的物件)或左側的資料夾(路徑),一次只會有一種
const picked = new Set();
const pickedFolders = new Set();
let picking = false; // 「選取」開著時,點圖示是選取,不是打開
let iconAnchor = null;
let folderAnchor = null; // 按 Shift 選一段時的起點
let dnd = null; // 正在拖拉的東西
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

function savedView(k) { const v = load(k, "l"); return ["single", "m", "s"].includes(v) ? v : "l"; }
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
// 網址裡的 2:影片加進來之後編號變了,瀏覽器不能再用舊的快取
const arcQuery = (it, more = "") => q(it.arc, `&i=${it.index}${more}&v=2-${it.mtime}`);
const videoUrl = (it) => (it.arc ? `/api/archive/video?${arcQuery(it)}` : `/api/video?${q(it.path)}`);
const NATIVE_VIDEO = /\.(mp4|m4v|mov|webm)$/i;
const previewUrl = (p, size, trash) => `/api/preview?${q(p, `&size=${size}${trash ? "&trash=1" : ""}`)}`;
// 圖片可能是資料夾裡的檔案,也可能在壓縮檔裡
const itemUrl = (it, size) => it.arc
  ? `/api/archive/preview?${arcQuery(it, `&size=${size}`)}`
  : previewUrl(it.path, size);
const baseName = (p) => p.slice(p.lastIndexOf("/") + 1);
// 外層 rtl 讓過長的路徑從左邊省略,內層 ltr 保持字的順序
function setPath(el, text) {
  const s = document.createElement("span");
  s.className = "ltr";
  s.textContent = text;
  el.replaceChildren(s);
}

// 目前檔案的路徑,每一段都可以點,在左側的目錄裡找到那個資料夾
function showInfo(it, rest) {
  setPath($("info"), rest);
  if (!it) return;
  const link = (text, folder) => {
    const a = document.createElement("a");
    a.href = "#";
    a.draggable = false;
    a.textContent = text;
    a.title = `在左側目錄顯示「${folder || "全部"}」`;
    a.onclick = (e) => { e.preventDefault(); revealFolder(folder, !e.detail); };
    return a;
  };
  const folder = parentOf(it.arc ?? it.path); // 壓縮檔裡的圖片,找到壓縮檔所在的資料夾
  const parts = [];
  let at = "";
  for (const name of folder ? folder.split("/") : []) {
    at = at ? `${at}/${name}` : name;
    parts.push(link(name, at), "/");
  }
  parts.push(link(folder ? it.path.slice(folder.length + 1) : it.path, folder));
  $("info").firstChild.prepend(...parts);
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

let rev = null; // 畫面上的清單是哪一次掃描的
let firstScan = false;
async function loadFolders() {
  const { folders, stats } = await api("/api/folders");
  state.folders = folders;
  state.stats = stats;
  if (rev === null || firstScan) rev = stats.rev;
  firstScan = stats.scanning;
  if (!folders.some((f) => f.path === state.folder) && !stats.scanning) state.folder = "";
  for (let p = parentOf(state.folder); p; p = parentOf(p)) state.expanded.add(p);
  const alive = new Set(folders.map((f) => f.path));
  for (const p of pickedFolders) if (!alive.has(p)) pickedFolders.delete(p);
  showPicked();
  updateCounts();
  if (stats.scanning) {
    toast("正在掃描資料夾，請稍候…");
    setTimeout(() => loadFolders().then(reload).catch(() => {}), 2000);
  }
}

// 別的裝置在 NAS 上搬走或新增檔案時,更新畫面。伺服器收到詢問才會重新掃描,
// 所以沒有人開著網頁時不會讀 NAS
let changesTimer;
async function checkChanges() {
  clearTimeout(changesTimer);
  if (document.hidden) return; // 回到這個分頁時會再檢查
  let wait = 60000;
  try {
    const r = await api("/api/changes");
    if (r.scanning) wait = 3000;
    if (r.rev && r.rev !== rev && !bulk && !state.busy && !dnd) {
      const seen = state.folder;
      await loadFolders();
      rev = r.rev;
      // 正在看的資料夾不見了,一定要換;不然只有停在清單最上面、沒有選取時才更新,免得打斷操作
      const l = list();
      const idle = !l.items.length || (gridding() && !$("browse-grid").scrollTop && !l.index && !picking && !selection());
      if (seen !== state.folder || (idle && !state.browse?.arc && !document.querySelector("dialog[open]"))) reload();
      else {
        $("rescan-btn").classList.add("new");
        toast("資料夾裡的檔案有變更，按 ⟳ 更新清單");
      }
    }
  } catch { /* 連線斷了,下次再試 */ }
  clearTimeout(changesTimer);
  changesTimer = setTimeout(checkChanges, wait);
}
document.addEventListener("visibilitychange", checkChanges);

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

let found = null; // 剛從路徑找到的資料夾,標示幾秒
let foundTimer;

function renderTree() {
  if (dnd?.on) return void (dnd.stale = true); // 拖到一半換掉整棵樹,會找不到放下的位置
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
    row.className = `node${f.path === state.folder ? " sel" : ""}${f.pending ? "" : " done"}${f.path === found ? " found" : ""}${pickedFolders.has(f.path) ? " picked" : ""}`;
    row.dataset.path = f.path;
    row.setAttribute("role", "treeitem");
    row.setAttribute("aria-level", depth + 1);
    row.setAttribute("aria-selected", f.path === state.folder || pickedFolders.has(f.path));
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
    if (f.path && f.path === state.folder) { // iPhone 沒有右鍵,長按也不會打開選單
      const more = document.createElement("button");
      more.type = "button";
      more.className = "more";
      more.tabIndex = -1; // 鍵盤用選單鍵或 Shift+F10
      more.textContent = "⋯";
      more.setAttribute("aria-label", `${baseName(f.path)} 的選單`);
      more.onclick = (e) => {
        e.stopPropagation();
        const r = more.getBoundingClientRect();
        folderMenu(f.path, r.left, r.bottom);
      };
      row.append(more);
    }
    row.onclick = (e) => clickFolder(e, f.path);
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
  const leave = !$("dup-view").hidden;
  if (leave) hideDupes();
  if (path === state.folder) return leave ? void reload() : renderTree();
  state.folder = path;
  save("folder", path);
  updateCounts();
  reload();
}

// 只在目錄裡展開並捲動到 path,不換資料夾,目前看的檔案不會跑掉
function revealFolder(path, byKey) {
  while (path && !state.folders.some((f) => f.path === path)) path = parentOf(path);
  for (let p = parentOf(path); p; p = parentOf(p)) state.expanded.add(p);
  save("expanded", JSON.stringify([...state.expanded]));
  if (isMobile()) document.body.classList.add("menu-open");
  else if (document.body.classList.contains("menu-closed")) {
    document.body.classList.remove("menu-closed");
    save("menu", "open");
  }
  found = path;
  renderTree();
  const row = [...$("tree").children].find((r) => r.dataset.path === path);
  row?.scrollIntoView({ block: "center" });
  if (byKey) focusNode(row); // 用滑鼠點的不移動焦點,方向鍵才能繼續換張
  clearTimeout(foundTimer);
  foundTimer = setTimeout(() => {
    found = null;
    $("tree").querySelector(".found")?.classList.remove("found");
  }, 4000);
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
  state.exhausted = deletingHere();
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
  onSeen(entries) {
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
  },
  observe(img, root) {
    img.seenBy = this.seen[root] ??= new IntersectionObserver(this.onSeen, { root: $(root), rootMargin: "300px" });
    img.seenBy.observe(img);
  },
  seen: {},
  next() {
    if (!this.waiting.size && this.over.size) {
      for (const img of [...this.over].slice(-this.limit)) { this.over.delete(img); this.waiting.add(img); }
    }
    showJobsSoon();
    for (const img of this.waiting) {
      if (this.busy.size >= 4) return;
      this.waiting.delete(img);
      img.seenBy.unobserve(img);
      this.busy.add(img);
      img.src = img.dataset.src;
    }
  },
  done(img) { if (this.busy.delete(img)) this.next(); },
  cancel(img) {
    img.seenBy?.unobserve(img);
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
  return v?.hasAttribute("src") && v.readyState < 2 && (v.item.arc || !NATIVE_VIDEO.test(v.item.path)) ? v : null;
};
function showJobsSoon() { jobsTimer ??= setTimeout(showJobs, 1000); }
async function showJobs() {
  const video = waitingVideo();
  const images = pendingImages();
  const parts = images ? [`圖片 ${images}`] : [];
  if (video) {
    const path = topCard().dataset.path;
    try {
      const { video: s, ahead } = await api(`/api/jobs?${video.item.arc ? arcQuery(video.item) : q(path)}`);
      parts.push(`轉檔 ${s.running}${s.waiting ? `，排隊 ${s.waiting}/${s.limit}` : ""}`);
      const k = topCard()?.dataset.path === path && video.readyState < 2 && topCard().querySelector(".kind");
      if (k) k.textContent = ahead ? `影片 · 排隊中，前面還有 ${ahead} 個` : workingText(video.item);
    } catch { /* 只是顯示用的,下次再試 */ }
  }
  $("jobs").hidden = !parts.length;
  $("jobs").textContent = parts.length ? `⏳ ${parts.join(" · ")}` : "";
  jobsTimer = parts.length ? setTimeout(showJobs, 1500) : null;
}

// ---------- 卡片 ----------

let rendered = null;

const workingText = (it) => {
  const steps = [it.arc && "解壓縮", !NATIVE_VIDEO.test(it.path) && "轉檔"].filter(Boolean).join("和");
  return `影片 · ${steps || "載入"}中…`;
};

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
    v.dataset.src = videoUrl(item); // 輪到這張才載入
    v.item = item;
    if (!item.arc) v.poster = previewUrl(item.path, PREVIEW); // 壓縮檔裡的要先整支解開才有畫面
    v.playsInline = true;
    v.loop = true;
    v.muted = state.muted;
    v.preload = "metadata";
    const k = document.createElement("span");
    k.className = "kind";
    const converting = !NATIVE_VIDEO.test(item.path);
    k.textContent = workingText(item);
    v.onloadeddata = () => { k.textContent = converting ? "影片（預覽版）" : "影片"; };
    v.failed = async () => {
      k.remove();
      fail("這個影片沒辦法播放，或排隊已滿");
      if (!item.arc) return;
      // 影片標籤拿不到伺服器說的原因(太大、解不開…),再問一次
      const r = await fetch(videoUrl(item), { headers: { Range: "bytes=0-0" } }).catch(() => null);
      const { error } = r && !r.ok ? await r.json().catch(() => ({})) : {};
      if (error) card.querySelector(".err").textContent = `${error}\n${baseName(item.path)}`;
    };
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
  document.body.classList.toggle("in-archive", !$("arc-close").hidden);
  if (browsing()) return renderBrowse();
  // 處理完最後一個時,退回前面跳過、還沒決定的
  if (state.exhausted) state.pos = Math.min(state.pos, Math.max(0, state.queue.length - 1));
  const cur = current();
  showEmpty(cur, state.exhausted, deletingHere() ? DELETING : "這個資料夾已經整理完了 🎉");
  showInfo(cur, cur ? ` · ${fmtSize(cur.size)} · ${fmtDate(cur.mtime)}` : "");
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
    : it.arc && it.kind === "video" ? thumb(cls, null, "🎬")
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
    p.textContent = `${{ trash: "✕", keep: "✓", move: "➜" }[prev.decision]}${prev.batch}`;
    p.style.color = prev.decision === "trash" ? "var(--bad)" : "var(--good)";
    p.style.fontSize = "13px";
  } else {
    const it = prev.item;
    // 保留的還在原位,刪除的在垃圾桶,搬移的在新位置
    const loc = prev.decision === "keep" ? it.path : prev.trash_path;
    const src = loc && it.kind !== "archive" ? previewUrl(loc, 200, prev.decision === "trash") : null;
    p = thumb("prev", src, { video: "🎬", archive: "📦" }[it.kind] ?? "🖼");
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
  if (picked.size) return toast(`已選取 ${picked.size} 個，這個動作一次只能處理一個，請先取消選取`);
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
      const what = { trash: "從垃圾桶救回", keep: "取消保留", move: "搬回原位" }[item.undone];
      if (item.moved) followFolders(item.moved);
      toast(`已整批${what}（${item.batch} 個）${item.failed?.length ? `，${item.failed.length} 個失敗：${item.failed[0]}` : ""}`);
      await loadFolders();
      if (!$("dup-view").hidden) return loadDupes();
      return browsing() && state.browse.arc ? undefined : reload();
    }
    if (top?.item?.path === item.path) state.history.pop();
    const label = { trash: "已從垃圾桶救回", keep: "已取消保留", move: "已搬回原位" }[item.undone];
    const inFolder = !state.folder || item.path.startsWith(state.folder + "/");
    if (browsing()) {
      if (inFolder && item.kind) browseRestored(item);
    } else if (inFolder && item.kind && item.kind !== "archive" && item.pending) {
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
    const n = r.count ?? 1; // 壓縮檔會連同所有分卷一起刪除
    state.history.push(n > 1 ? { batch: n, decision: "trash" } : { item, decision: "trash", trash_path: r.trash_path });
    bump(item.path, r.pending ? -1 : 0, n);
    const i = b.items.indexOf(item);
    b.items.splice(i, 1);
    if (i < b.index) b.index--;
    b.index = Math.max(0, Math.min(b.index, b.items.length - 1));
    if (b === state.browse && browsing()) render();
    toast(`已移到垃圾桶：${baseName(item.path)}${n > 1 ? `（共 ${n} 個分卷）` : ""}（按右鍵可以還原）`);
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
  $("rescan-btn").classList.remove("new");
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
    if (!usable.length) return toast(items.length ? "這個壓縮檔需要密碼，密碼清單裡沒有符合的" : `壓縮檔裡沒有圖片或影片（共 ${files} 個檔案）`);
    const locked = items.length - usable.length;
    const videos = usable.filter((i) => i.kind === "video").length;
    const what = [usable.length - videos && `${usable.length - videos} 張圖片`, videos && `${videos} 支影片`].filter(Boolean).join("、");
    toast(what + (locked ? `，另外 ${locked} 個需要密碼，沒有列出` : ""));
    state.browse = {
      parent, arc: path, view: state.view, index: 0, after: "", exhausted: true, loading: null,
      items: usable.map((i) => ({ arc: path, index: i.index, path: `${path}/${i.name}`, kind: i.kind, size: i.size, mtime })),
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
  applyView();
  render();
  if (gridding()) gridSelect(list().index);
  else dropGrid();
}
$("view-bar").onclick = (e) => {
  const { view } = e.target.dataset;
  if (!view) return;
  save(browsing() ? "browse-view" : "sort-view2", view); // 點圖示打開單張只是暫時的,不記住
  setView(view);
};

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
  } else if (it.arc && it.kind === "video") {
    pic.append("🎬");
  } else {
    img.dataset.src = itemUrl(it, state.view === "s" ? 200 : 400);
    pic.append(img);
    thumbs.observe(img, "browse-grid");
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
  el.onclick = (e) => {
    if (!it.arc && (picking || picked.size || e.shiftKey || e.ctrlKey || e.metaKey)) return pickIcon(el, e.shiftKey);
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
    clearPicked();
    grid.className = state.view;
    grid.scrollTop = 0;
    gridOf = { items, view: state.view };
  }
  const focused = grid.contains(document.activeElement);
  const have = new Set(items);
  for (const el of [...grid.children]) if (!have.has(el.item)) discard(el);
  for (const it of picked) if (!have.has(it)) picked.delete(it);
  showPicked();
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
  clearPicked();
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
  state.browse = { items: [], index: 0, after: "", exhausted: deletingHere(), loading: null };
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
  showEmpty(cur, b.exhausted, deletingHere() ? DELETING : "這個資料夾沒有圖片或影片");
  if (gridding()) return renderGrid();
  $("view-count").textContent = "";
  placeCards(cur, [b.items[b.index + 1], b.items[b.index - 1]]);
  const total = b.exhausted ? b.items.length : `${b.items.length}+`;
  showInfo(cur, cur
    ? ` · ${fmtSize(cur.size)} · ${fmtDate(cur.mtime)}${cur.decision === "keep" ? " · ✓ 已保留" : ""} · ${b.index + 1}/${total}`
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
  if (!item) return false;
  if (item.arc) return showMenu([["✕ 刪除整個壓縮檔（移到垃圾桶）", () => trashOpenArchive(item.arc), "bad"]], x, y);
  if (item.kind === "archive") {
    clearPicked();
    return showMenu([["📦 打開", () => openArchive(item.path)], ["✕ 刪除（移到垃圾桶）", () => browseTrash(item), "bad"],
      ["↶ 還原上一步", undo]], x, y);
  }
  if (picked.has(item)) return showMenu([[`📁 搬移選取的 ${picked.size} 個…`, () => openMove()], ["取消選取", clearPicked], ["↶ 還原上一步", undo]], x, y);
  clearPicked();
  const options = browsing()
    ? [["✕ 刪除（移到垃圾桶）", () => browseTrash(item), "bad"], ["📁 搬移…", () => openMove({ files: [item], folders: [] })],
      ["↶ 還原上一步", undo]]
    : [["✓ 保留", () => decide("keep")], ["✕ 刪除（移到垃圾桶）", () => decide("trash"), "bad"],
      ["📁 搬移…", () => openMove()], ["↶ 還原上一步", undo]];
  return showMenu(options, x, y);
}

// 壓縮檔裡的檔案不能單獨刪除,只能刪除整個壓縮檔
function trashOpenArchive(path) {
  if (!confirm(`把整個壓縮檔「${baseName(path)}」移到垃圾桶？\n裡面的所有檔案會一起移走。之後可以用「還原上一步」撤回。`)) return;
  closeArchive();
  const item = state.browse.items.find((i) => i.path === path);
  if (item) browseTrash(item);
}

function folderMenu(path, x, y) {
  if (pickedFolders.size > 1 && pickedFolders.has(path)) {
    return showMenu([[`📁 搬移選取的 ${pickedFolders.size} 個資料夾…`, () => openMove()], ["取消選取", clearPicked], ["↶ 還原上一步", undo]], x, y);
  }
  const options = [["⧉ 找出重複檔案", () => openDupes(path)]];
  if (path) options.push(["📁 搬移資料夾…", () => openMove({ files: [], folders: [path] })], ["✕ 移除資料夾（移到垃圾桶）", () => trashFolder(path), "bad"]);
  return showMenu([...options, ["↶ 還原上一步", undo]], x, y);
}

$("tree").addEventListener("contextmenu", (e) => {
  const row = e.target.closest(".node");
  if (!row) return;
  e.preventDefault();
  const r = row.getBoundingClientRect();
  const byKey = !e.clientX && !e.clientY;
  if (!byKey) focusNode(row); // 選單關掉後,焦點回到這個資料夾
  folderMenu(row.dataset.path, byKey ? r.left + 40 : e.clientX, byKey ? r.bottom : e.clientY);
});
$("tree").addEventListener("scroll", closeMenu, { passive: true });

// ---------- 分批刪除 ----------

// 伺服器在背景分批刪除,這裡顯示進度。同一時間只有一次
let bulk = null;
const DELETING = "正在刪除這個資料夾裡的檔案，進度在最上方";
const covers = (folder, path) => !folder || inside(path, folder);
// 目前的資料夾正在整個刪掉:先不列出檔案,不然會看到剛刪掉的
const deletingHere = () => !!bulk && covers(bulk.folder, state.folder) && (bulk.kind === "folder" || (bulk.kind === "trash" && !browsing()));

function showBulk() {
  $("bulk").hidden = !bulk;
  if (!bulk) return;
  const { kind, folder, done, total, failed, stopping } = bulk;
  const what = kind === "purge" ? "正在永久刪除垃圾桶裡的檔案"
    : kind === "duplicates" ? "正在把重複檔案移到垃圾桶" : `正在把「${folder || "全部"}」移到垃圾桶`;
  $("bulk-text").textContent = `${stopping ? "正在停止" : what}：${done} / ${total}${failed ? `，${failed} 個失敗` : ""}`;
  $("bulk-progress").value = total ? done / total : 0;
  $("bulk-stop").disabled = stopping;
}

async function runBulk(t, mine = true) {
  const at = state.history.length;
  bulk = t;
  if (deletingHere()) reload();
  for (let wait = 150; bulk.running; wait = 500) {
    await new Promise((r) => setTimeout(r, wait));
    try {
      const now = await api("/api/bulk");
      bulk = now.id === t.id ? now : { ...bulk, running: false, error: "伺服器重新啟動了，沒有做完" };
      if (bulk.running) showBulk();
    } catch { // 連線斷了,伺服器還在繼續刪
      showBulk();
      $("bulk-text").textContent += "（連線中斷，正在重試）";
    }
  }
  const r = bulk;
  bulk = null;
  showBulk();
  const purge = r.kind === "purge";
  // 刪除的時候可能又處理了別的檔案,那些排在這一批後面
  if (mine && r.count && !purge) state.history.splice(at, 0, { batch: r.count, decision: "trash" });
  const seen = state.folder;
  if (r.kind === "folder" && !r.stopped && !r.error && inside(seen, r.folder)) save("folder", state.folder = parentOf(r.folder));
  await loadFolders().catch(() => {});
  if (!$("trash-view").hidden) await loadTrash().catch(() => {});
  else if (!$("dup-view").hidden) { if (!purge) await loadDupes().catch(() => {}); }
  else if (seen !== state.folder || (!purge && (covers(r.folder, seen) || covers(seen, r.folder)))) reload();
  const done = purge ? `永久刪除了 ${r.count} 個，釋放 ${fmtSize(r.freed)}` : `已把 ${r.count} 個檔案移到垃圾桶`;
  toast((r.error ? `刪除中斷：${r.error}。${done}` : r.stopped ? `已停止。${done}，剩下 ${r.total - r.done} 個沒有動` : done)
    + (r.failed ? `，${r.failed} 個失敗：${r.errors[0]}` : "")
    + (r.left && !r.failed ? "，隱藏檔案留在原位" : ""));
}
$("bulk-stop").onclick = () => {
  $("bulk-stop").disabled = true;
  api("/api/bulk/stop", {}).catch((e) => { toast(e.message); $("bulk-stop").disabled = false; });
};

let removing = false;
async function trashFolder(path) {
  if (removing) return;
  removing = true;
  try {
    const f = await api(`/api/folder-info?${q(path)}`);
    const kinds = [["圖片", f.image], ["影片", f.video], ["壓縮檔", f.archive], ["其他檔案", f.other]]
      .filter(([, n]) => n).map(([k, n]) => `${k} ${n} 個`).join("、");
    const kept = f.kept ? `\n其中 ${f.kept} 個已經標成保留，也會一起移走。` : "";
    if (!confirm(`把資料夾「${path}」和所有子資料夾移到垃圾桶？\n${kinds || "沒有檔案"}（${fmtSize(f.bytes)}）${kept}\n之後可以用「還原上一步」整批撤回。`)) return;
    runBulk(await api("/api/trash-folder", { path, files: f.files }));
  } catch (e) {
    toast(`沒移除成功：${e.message}`);
  } finally {
    removing = false;
  }
}

function showMenu(options, x, y) {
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
  hideDupes();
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
    if (it.kind === "image" || it.kind === "video") {
      img.src = previewUrl(it.trash_path, 400, true);
      img.onerror = () => { img.replaceWith(it.kind === "video" ? "🎬" : "🖼"); };
      thumb.append(img);
    } else thumb.append(it.kind === "archive" ? "📦" : "📄");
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
    runBulk(await api("/api/purge", { confirm: "DELETE" }));
  } catch (e) { toast(e.message); }
};

// ---------- 重複檔案 ----------

// groups:每組是內容相同的檔案,第一個是伺服器建議留下的。del:要刪除的 id
const dupes = { run: 0, groups: [], del: new Set(), shown: 0, timer: null, folder: "" };
const DUP_PAGE = 60;

async function openDupes(folder) {
  topCard()?.querySelector("video")?.pause();
  if (isMobile()) document.body.classList.remove("menu-open");
  clearDupes();
  $("sort-view").hidden = $("trash-view").hidden = true;
  $("dup-view").hidden = false;
  document.body.classList.add("dupes");
  $("dup-summary").textContent = "";
  dropGrid();
  stage.querySelectorAll(".card").forEach(discard);
  try {
    const s = await api("/api/duplicates?groups=0");
    // 同一個資料夾已經找過(或正在找)就直接看結果
    if (!s.running && !(s.finished_at && !s.error && s.folder === folder)) await api("/api/duplicates/start", { folder });
    await loadDupes();
  } catch (e) { toast(e.message); }
}

function hideDupes() {
  clearTimeout(dupes.timer);
  if ($("dup-view").hidden) return;
  clearDupes();
  $("dup-view").hidden = true;
  document.body.classList.remove("dupes");
  $("sort-view").hidden = false;
}

function clearDupes() {
  $("dup-list").querySelectorAll("img").forEach((img) => thumbs.cancel(img));
  $("dup-list").replaceChildren();
  Object.assign(dupes, { groups: [], del: new Set(), shown: 0 });
  dupSummary();
}

async function loadDupes() {
  clearTimeout(dupes.timer);
  const s = await api("/api/duplicates");
  if ($("dup-view").hidden) return;
  clearDupes();
  dupes.run = s.run;
  dupes.folder = s.folder;
  $("dup-stop").hidden = $("dup-progress").hidden = !s.running;
  $("dup-again").hidden = s.running;
  const where = s.folder || "全部";
  if (s.running) {
    const p = s.total ? s.done / s.total : 0;
    $("dup-progress").value = p;
    $("dup-summary").textContent = `「${where}」${s.stage === "edge" ? `1/2 比對大小相同的檔案：${s.done}/${s.total}`
      : `2/2 比對完整內容：${fmtSize(s.done)} / ${fmtSize(s.total)}`}`;
    dupes.timer = setTimeout(() => loadDupes().catch((e) => toast(e.message)), 1000);
    return;
  }
  dupes.groups = s.groups;
  for (const g of s.groups) for (const it of g.slice(1)) dupes.del.add(it.id);
  dupes.note = `「${where}」${s.error ? `${s.error} · ` : ""}${s.groups.length ? "" : s.error ? "" : "沒有重複的檔案"}`
    + (s.unreadable && !s.error ? `（${s.unreadable} 個檔案讀不到或已經改過）` : "");
  dupSummary();
  dupMore();
}

function dupSummary() {
  const gone = dupes.groups.flat().filter((i) => dupes.del.has(i.id));
  const n = dupes.groups.length;
  $("dup-trash").hidden = $("dup-help").hidden = !n;
  $("dup-trash").disabled = !gone.length;
  $("dup-trash").textContent = `把 ${gone.length} 個移到垃圾桶（${fmtSize(gone.reduce((a, i) => a + i.size, 0))}）`;
  $("dup-summary").textContent = (dupes.note ?? "") + (n ? ` ${n} 組` : "");
}

function dupMore() {
  const l = $("dup-list");
  while (dupes.shown < dupes.groups.length && l.scrollHeight - l.scrollTop - l.clientHeight < 800) {
    l.append(...dupes.groups.slice(dupes.shown, dupes.shown += DUP_PAGE).map(dupGroup));
  }
}
$("dup-list").addEventListener("scroll", dupMore, { passive: true });

function dupGroup(items) {
  const box = document.createElement("section");
  box.className = "dup";
  const top = document.createElement("div");
  top.className = "dup-top";
  const label = document.createElement("span");
  label.textContent = `${items.length} 個相同 · 每個 ${fmtSize(items[0].size)}`;
  const all = document.createElement("button");
  all.type = "button";
  all.className = "chip";
  top.append(label, all);
  const row = document.createElement("div");
  row.className = "dup-items";
  const update = () => {
    for (const b of row.children) {
      const del = dupes.del.has(b.item.id);
      b.classList.toggle("del", del);
      b.setAttribute("aria-pressed", del);
      b.querySelector(".state").textContent = del ? "✕ 刪除" : "✓ 保留";
    }
    all.textContent = items.some((i) => dupes.del.has(i.id)) ? "這組全部保留" : "只保留第一個";
    dupSummary();
  };
  all.onclick = () => {
    const any = items.some((i) => dupes.del.has(i.id));
    items.forEach((it, i) => (any || !i ? dupes.del.delete(it.id) : dupes.del.add(it.id)));
    update();
  };
  row.append(...items.map((it) => {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "dup-item";
    b.item = it;
    b.title = `${it.path}\n${fmtDate(it.mtime)}`;
    const pic = document.createElement("div");
    pic.className = "pic";
    const img = document.createElement("img");
    img.alt = "";
    img.draggable = false;
    img.dataset.src = itemUrl(it, 400);
    img.onload = () => thumbs.done(img);
    img.onerror = () => { thumbs.done(img); img.replaceWith(it.kind === "video" ? "🎬" : "🖼"); };
    pic.append(img);
    thumbs.observe(img, "dup-list");
    const line = (cls, text) => { const d = document.createElement("div"); d.className = cls; d.textContent = text; return d; };
    const dir = line("dir", "");
    setPath(dir, parentOf(it.path) || "（根目錄）");
    b.append(pic, line("name", `${it.kind === "video" ? "▶ " : ""}${baseName(it.path)}${it.decision === "keep" ? "（已保留）" : ""}`),
      dir, line("state", ""));
    b.onclick = () => {
      if (dupes.del.has(it.id)) dupes.del.delete(it.id);
      else if (items.filter((i) => !dupes.del.has(i.id)).length > 1) dupes.del.add(it.id);
      else return toast("每一組至少要保留一個，請先選另一個保留");
      update();
    };
    return b;
  }));
  box.append(top, row);
  update();
  return box;
}

$("dup-btn").onclick = () => openDupes(state.folder);
$("dup-back").onclick = async () => {
  hideDupes();
  await loadFolders().catch((e) => toast(e.message));
  reload();
};
$("dup-again").onclick = async () => {
  try {
    await api("/api/duplicates/start", { folder: dupes.folder });
    await loadDupes();
  } catch (e) { toast(e.message); }
};
$("dup-stop").onclick = () => api("/api/duplicates/stop", {}).catch((e) => toast(e.message));
$("dup-trash").onclick = async () => {
  const items = dupes.groups.flat().filter((i) => dupes.del.has(i.id));
  const size = fmtSize(items.reduce((a, i) => a + i.size, 0));
  if (!confirm(`把 ${items.length} 個重複檔案（${size}）移到垃圾桶？\n每一組都會留下至少一個相同的檔案，包含還沒捲到的組。\n之後可以用「還原上一步」整批撤回。`)) return;
  $("dup-trash").disabled = true;
  try {
    runBulk(await api("/api/duplicates/trash", { run: dupes.run, ids: items.map((i) => i.id) }));
  } catch (e) {
    toast(e.message);
    dupSummary();
  }
};

// ---------- 其他控制 ----------

$("rescan-btn").onclick = async () => {
  toast("掃描中…");
  try {
    const r = await api("/api/rescan", {});
    toast(`掃描完成，共 ${r.total} 個檔案${r.followed ? `，認出 ${r.followed} 個搬走的檔案` : ""}`);
    rev = r.rev;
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
  try {
    const r = await api("/api/decide-all", { folder: state.folder, decision });
    if (decision === "trash") return void runBulk(r);
    if (r.count) state.history.push({ batch: r.count, decision });
    toast(`已保留 ${r.count} 個`);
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
$("pick-move").onclick = () => openMove();
$("pick-clear").onclick = () => clearPicked();
$("pick-btn").onclick = () => {
  if (picking || picked.size) return clearPicked();
  picking = true;
  showPicked();
};
$("prev-action").onclick = () => go(-1);
$("next-action").onclick = () => go(1);
$("mode-btn").onclick = () => setMode(browsing() ? "sort" : "browse");

// ---------- 搬移 ----------

const recentTargets = () => { try { return JSON.parse(load("recent", "[]")) || []; } catch { return []; } };

// 要搬的東西:指定的、選取的;都沒有時是整理模式目前這一個
let moving = null;
function openMove(sel = selection()) {
  if (state.busy || (!sel && (browsing() || !current()))) return;
  moving = sel;
  $("move-title").textContent = sel ? `把${describe(sel)}搬到哪個資料夾？` : "搬到哪個資料夾？";
  $("move-filter").value = "";
  renderMoveList();
  $("move-dialog").showModal();
  if (!isMobile()) $("move-filter").focus();
}

function renderMoveList() {
  const item = current();
  if (!moving && !item) return;
  const sel = moving ?? { files: [item], folders: [] };
  const q = $("move-filter").value.trim().replace(/^\/+|\/+$/g, "");
  const ql = q.toLowerCase();
  const all = state.folders.map((f) => f.path).filter((p) => canMove(sel, p));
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
  if (q && canMove(sel, q) && !all.includes(q)) rows.push(opt(q, `＋ 新增資料夾並搬過去：${q}`, "new"));
  const recent = recentTargets().filter((p) => canMove(sel, p) && match(p));
  if (recent.length) rows.push(head("最近用過"), ...recent.map((p) => opt(p)));
  const rest = all.filter(match);
  if (rest.length) rows.push(head("所有資料夾"), ...rest.slice(0, 300).map((p) => opt(p)));
  if (!rows.length) rows.push(head("沒有符合的資料夾"));
  $("move-list").replaceChildren(...rows);
}

function moveTo(path) {
  $("move-dialog").close();
  save("recent", JSON.stringify([path, ...recentTargets().filter((p) => p !== path)].slice(0, 8)));
  if (moving) moveTogether(moving, path); else decide("move", path);
}

$("move-filter").oninput = renderMoveList;
$("move-filter").onkeydown = (e) => {
  if (e.key === "Enter") { e.preventDefault(); $("move-list").querySelector(".move-opt")?.click(); }
};
$("move-cancel").onclick = () => $("move-dialog").close();
$("move-dialog").onclick = (e) => { if (e.target === $("move-dialog")) $("move-dialog").close(); };

document.addEventListener("keydown", (e) => {
  if (!$("trash-view").hidden || !$("dup-view").hidden || document.querySelector("dialog[open]") || e.metaKey || e.ctrlKey) return;
  // 用鍵盤把焦點移到按鈕上時,空白鍵和 Enter 是按下那個按鈕
  if ((e.key === " " || e.key === "Enter") && e.target.matches?.("button:focus-visible, #info a:focus-visible")) return;
  if (e.key === "Escape" && (picking || selection())) return clearPicked();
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

// ---------- 選取多個、拖拉到資料夾 ----------

function clickFolder(e, path) {
  if (path && (e.ctrlKey || e.metaKey || e.shiftKey)) {
    clearPicked("files");
    const rows = [...$("tree").children].map((r) => r.dataset.path);
    const from = rows.indexOf(folderAnchor);
    if (e.shiftKey && from >= 0) {
      const to = rows.indexOf(path);
      for (const p of rows.slice(Math.min(from, to), Math.max(from, to) + 1)) if (p) pickedFolders.add(p);
    } else {
      pickedFolders.has(path) ? pickedFolders.delete(path) : pickedFolders.add(path);
      folderAnchor = path;
    }
    showPicked();
    return renderTree();
  }
  clearPicked("folders");
  selectFolder(path);
}

function pickIcon(el, range) {
  const it = el.item;
  if (it.kind === "archive") return toast("壓縮檔不能單獨搬移，可以搬移整個資料夾");
  clearPicked("folders");
  const { items } = list();
  const from = items.indexOf(iconAnchor);
  if (range && from >= 0) {
    const to = items.indexOf(it);
    for (const i of items.slice(Math.min(from, to), Math.max(from, to) + 1)) if (i.kind !== "archive") picked.add(i);
  } else {
    picked.has(it) ? picked.delete(it) : picked.add(it);
    iconAnchor = it;
  }
  gridSelect(iconIndex(el));
  showPicked();
}

function clearPicked(what) {
  if (what !== "folders") { picked.clear(); picking = false; iconAnchor = null; }
  if (what !== "files") {
    folderAnchor = null;
    if (pickedFolders.size) { pickedFolders.clear(); renderTree(); }
  }
  showPicked();
}

function showPicked() {
  for (const el of $("browse-grid").children) {
    el.classList.toggle("picked", picked.has(el.item));
    if (picking || picked.size) el.setAttribute("aria-pressed", picked.has(el.item)); else el.removeAttribute("aria-pressed");
  }
  const sel = selection();
  $("pick-btn").setAttribute("aria-pressed", picking || picked.size > 0);
  $("pick-bar").hidden = !picking && !sel;
  $("pick-count").textContent = sel ? `已選取${describe(sel)}` : "點圖示選取";
  $("pick-move").disabled = !sel;
}

function selection() {
  return picked.size || pickedFolders.size ? { files: [...picked], folders: [...pickedFolders] } : null;
}
const describe = ({ files, folders }) => (folders.length === 1 ? `「${baseName(folders[0])}」`
  : folders.length ? ` ${folders.length} 個資料夾` : files.length === 1 ? `「${baseName(files[0].path)}」` : ` ${files.length} 個檔案`);
const inside = (path, folder) => path === folder || path.startsWith(folder + "/");
const canMove = ({ files, folders }, target) => !folders.some((f) => inside(target, f))
  && [...files.map((i) => i.path), ...folders].some((p) => parentOf(p) !== target);

// 資料夾換了位置,目前的資料夾和展開的狀態跟著走
function followFolders(moved) {
  const follow = (p) => {
    const m = moved.find(([from]) => inside(p, from));
    return m ? m[1] + p.slice(m[0].length) : p;
  };
  save("folder", state.folder = follow(state.folder));
  state.expanded = new Set([...state.expanded].map(follow));
  save("expanded", JSON.stringify([...state.expanded]));
}

let movingNow = false;
async function moveTogether(sel, target) {
  if (movingNow || !canMove(sel, target)) return;
  const where = target || "全部（最上層）";
  if (sel.folders.length && !confirm(`把${describe(sel)}搬到「${where}」？\n資料夾裡的所有檔案會一起搬過去。之後可以用「還原上一步」撤回。`)) return;
  movingNow = true;
  try {
    toast("搬移中…");
    const r = await api("/api/move", { files: sel.files.map((i) => i.path), folders: sel.folders, target, settle: !browsing() });
    const all = [...r.files, ...r.folders];
    if (all.length) state.history.push({ batch: all.length, decision: "move" });
    clearPicked();
    if (r.folders.length) {
      followFolders(r.folders);
      await loadFolders();
      if ($("dup-view").hidden) reload(); else await loadDupes();
    } else {
      relocate(sel.files, new Map(r.files));
      await loadFolders();
    }
    const renamed = all.filter(([a, b]) => baseName(a) !== baseName(b)).length;
    toast(`已搬 ${all.length} 個到「${where}」${renamed ? `，${renamed} 個因為同名改了名字` : ""}`
      + (r.failed.length ? `，${r.failed.length} 個失敗：${r.failed[0]}` : ""));
  } catch (e) {
    toast(`沒搬成功：${e.message}`);
  } finally {
    movingNow = false;
  }
}

// 只更新搬走的那幾個,其他圖示和捲動的位置不變
function relocate(files, moved) {
  const l = list();
  for (const it of files) {
    const to = moved.get(it.path);
    const i = l.items.indexOf(it);
    if (!to || i < 0) continue;
    l.items.splice(i, 1);
    if (i < l.index) l.index--;
    if (!browsing() || (state.folder && !inside(to, state.folder))) continue;
    const entry = { ...it, path: to }; // 瀏覽模式:新的位置也在這個資料夾裡
    let at = l.items.findIndex((x) => compare(x, entry) > 0);
    if (at < 0) {
      if (!l.exhausted) continue; // 還沒載入到那裡,捲下去就會看到
      at = l.items.length;
    }
    l.items.splice(at, 0, entry);
    if (at <= l.index && l.items.length > 1) l.index++;
  }
  l.index = Math.max(0, Math.min(l.index, l.items.length - 1));
  render();
}

// 不用瀏覽器內建的拖放:Firefox 不能拖按鈕,而且拖到一半不能捲動目錄。觸控用「搬移…」
function dndStart(e, sel) {
  if (e.button || e.pointerType === "touch" || e.ctrlKey || e.metaKey || e.shiftKey || movingNow || e.target.closest(".more, .caret")) return;
  dnd = { sel, x: e.clientX, y: e.clientY, sx: e.clientX, sy: e.clientY, id: e.pointerId };
}
$("tree").addEventListener("pointerdown", (e) => {
  const path = e.target.closest(".node")?.dataset.path;
  if (path) dndStart(e, () => ({ files: [], folders: pickedFolders.has(path) ? [...pickedFolders] : [path] }));
});
$("browse-grid").addEventListener("pointerdown", (e) => {
  const it = e.target.closest(".icon")?.item;
  if (it && !it.arc && it.kind !== "archive") dndStart(e, () => ({ files: picked.has(it) ? [...picked] : [it], folders: [] }));
});
addEventListener("pointermove", (e) => {
  if (!dnd || e.pointerId !== dnd.id) return;
  if (!e.buttons) return dndEnd(); // 在視窗外放開
  dnd.x = e.clientX;
  dnd.y = e.clientY;
  if (!dnd.on) {
    if (Math.hypot(dnd.x - dnd.sx, dnd.y - dnd.sy) < 6) return;
    dnd.sel = dnd.sel();
    dnd.on = true;
    closeMenu();
    document.body.classList.add("dnd");
    // 目錄收起來時,拖曳期間先打開
    const cls = isMobile() ? "menu-open" : "menu-closed";
    if (document.body.classList.contains(cls) !== isMobile()) {
      document.body.classList.toggle(cls);
      dnd.restore = cls;
    }
    dnd.ghost = document.createElement("div");
    dnd.ghost.id = "dnd-ghost";
    document.body.append(dnd.ghost);
    dnd.timer = setInterval(dndTick, 50);
  }
  dndTick();
});

// 找出滑鼠下的資料夾。靠近目錄的上下邊緣會捲動,停在收合的資料夾上會展開
function dndTick() {
  const tree = $("tree");
  const box = tree.getBoundingClientRect();
  const overTree = dnd.x >= box.left && dnd.x <= box.right;
  if (overTree && dnd.y < box.top + 32) tree.scrollTop -= 12;
  if (overTree && dnd.y > box.bottom - 32) tree.scrollTop += 12;
  const row = document.elementFromPoint(dnd.x, dnd.y)?.closest(".node");
  const ok = row && canMove(dnd.sel, row.dataset.path);
  if (row !== dnd.row) {
    dnd.row?.classList.remove("drop");
    dnd.row = row;
    dnd.since = performance.now();
  }
  row?.classList.toggle("drop", !!ok);
  dnd.target = ok ? row.dataset.path : null;
  dnd.ghost.className = ok ? "" : "no";
  const what = describe(dnd.sel).trim();
  dnd.ghost.textContent = ok ? `${what} → ${baseName(row.dataset.path) || "全部（最上層）"}` : what;
  dnd.ghost.style.transform = `translate(${Math.min(dnd.x + 14, innerWidth - dnd.ghost.offsetWidth - 4)}px, ${Math.min(dnd.y + 14, innerHeight - 36)}px)`;
  if (row?.getAttribute("aria-expanded") === "false" && performance.now() - dnd.since > 700) {
    const { path } = row.dataset;
    dnd.on = false; // 這一次要重畫
    toggleExpand(path);
    dnd.on = true;
  }
}

function dndEnd() {
  const d = dnd;
  dnd = null;
  if (!d?.on) return null;
  clearInterval(d.timer);
  d.ghost.remove();
  document.body.classList.remove("dnd");
  if (d.restore) document.body.classList.toggle(d.restore);
  $("tree").querySelector(".drop")?.classList.remove("drop");
  if (d.stale) renderTree();
  // 放開後瀏覽器還會送出一次 click,不要當成點了資料夾或圖示
  const stop = (e) => { e.stopPropagation(); e.preventDefault(); };
  addEventListener("click", stop, { capture: true, once: true });
  setTimeout(() => removeEventListener("click", stop, true), 0);
  return d;
}
addEventListener("pointerup", (e) => {
  if (!dnd || e.pointerId !== dnd.id) return;
  if (dnd.on) dndTick();
  const d = dndEnd();
  if (d?.target != null) setTimeout(() => moveTogether(d.sel, d.target), 0); // 先讓 click 過去,再跳出確認
});
addEventListener("pointercancel", dndEnd);
addEventListener("blur", dndEnd);
addEventListener("keydown", (e) => {
  if (!dnd?.on) return;
  e.preventDefault();
  e.stopPropagation(); // 拖曳時不要觸發刪除等快捷鍵
  if (e.key === "Escape") dndEnd();
}, true);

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
loadFolders().then(reload).catch((e) => toast(`連不上伺服器：${e.message}`))
  .then(() => api("/api/bulk")).then((t) => { if (t.running) runBulk(t, false); }).catch(() => {}) // 重新整理後接著顯示進度
  .then(checkChanges);
