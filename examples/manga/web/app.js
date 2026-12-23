// Yomu: a small manga reader on the manga API (same page for salama and FastAPI).
"use strict";
const $ = (s, el = document) => el.querySelector(s);
const view = $("#view");
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
const STATUS = { FINISHED: "จบแล้ว", RELEASING: "กำลังออก", NOT_YET_RELEASED: "ยังไม่ออก", CANCELLED: "ยกเลิก", HIATUS: "พักการตีพิมพ์" };

// ---- session -----------------------------------------------------------------------------
let token = localStorage.getItem("yomu.token");
let me = JSON.parse(localStorage.getItem("yomu.user") || "null");
function setSession(t, u) {
  token = t; me = u;
  if (t) { localStorage.setItem("yomu.token", t); localStorage.setItem("yomu.user", JSON.stringify(u)); }
  else { localStorage.removeItem("yomu.token"); localStorage.removeItem("yomu.user"); }
  renderAccount();
}
function renderAccount() {
  $("#account").innerHTML = me
    ? `<span class="text-stone-400">${esc(me.username)}</span> · <a href="#" id="logout" class="text-rose-300">ออก</a>`
    : `<a href="#/my" class="btn btn-ghost !py-1">เข้าสู่ระบบ</a>`;
  const lo = $("#logout");
  if (lo) lo.onclick = (e) => { e.preventDefault(); setSession(null, null); route(); };
}

async function api(path, opt = {}) {
  const headers = { ...(opt.body ? { "Content-Type": "application/json" } : {}), ...(token ? { Authorization: "Bearer " + token } : {}) };
  const r = await fetch("/api" + path, { ...opt, headers, body: opt.body ? JSON.stringify(opt.body) : undefined });
  if (r.status === 401 && token) { setSession(null, null); }
  const data = r.headers.get("content-type")?.includes("json") ? await r.json() : null;
  if (!r.ok) throw new Error((data && (typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail))) || r.statusText);
  return data;
}
function toast(msg) {
  const t = $("#toast"); t.textContent = msg; t.classList.remove("hidden");
  clearTimeout(toast.t); toast.t = setTimeout(() => t.classList.add("hidden"), 2200);
}

// ---- images: through salama's image pipeline when the server has it -------------------------
// src from the API: "/pages/p0001.jpg", "/covers/x.jpg", "/img/<host>/<path>" (salama) or
// "/static/..." / an https URL (FastAPI: original files).
function pic(src, o = {}) {
  if (!src) return `<div class="w-full h-full grid place-items-center text-stone-600 text-xs">ไม่มีภาพ</div>`;
  const m = /^\/(pages|covers|banners|img)\/(.+)$/.exec(src);
  if (m && window.salamaImg) return salamaImg(m[2], { ...o, prefix: "/" + m[1] });
  const attrs = [`src="${esc(src)}"`, `alt="${esc(o.alt)}"`, `decoding="async"`, o.priority ? `fetchpriority="high"` : `loading="lazy"`];
  if (o.width) attrs.push(`width="${o.width}"`);
  if (o.height) attrs.push(`height="${o.height}"`);
  if (o.cls) attrs.push(`class="${esc(o.cls)}"`);
  return `<img ${attrs.join(" ")}>`;
}
function pageUrl(src, w) {  // for prefetching reader pages
  const m = /^\/(pages)\/(.+)$/.exec(src);
  return m && window.salamaImgUrl ? salamaImgUrl(m[2], w, "/pages") : src;
}

function card(m, i = 9) {
  return `<a href="#/manga/${m.id}" class="card group block">
    <div class="cover">${pic(m.cover, { width: 180, height: 270, alt: m.title, priority: i < 6 })}</div>
    <div class="mt-2 text-sm font-semibold line-clamp-2 group-hover:text-rose-300">${esc(m.title_english || m.title)}</div>
    <div class="text-xs text-stone-400 mt-0.5">${m.score ? "★ " + m.score.toFixed(1) + " · " : ""}${m.chapter_count} ตอน</div>
  </a>`;
}
const section = (title, items, more) => `<section class="mb-10">
  <div class="flex items-baseline justify-between mb-3"><h2 class="text-lg font-bold">${title}</h2>${more ? `<a href="${more}" class="text-sm text-rose-300">ดูทั้งหมด</a>` : ""}</div>
  <div class="grid-cards">${items.map(card).join("")}</div></section>`;

// ---- pages -------------------------------------------------------------------------------
async function home() {
  const h = await api("/home");
  view.innerHTML = section("อัปเดตล่าสุด", h.updated, "#/browse?sort=updated") + section("ยอดนิยม", h.popular, "#/browse")
    + section("คะแนนสูงสุด", h.top, "#/browse?sort=score");
}

async function browse(params) {
  const q = new URLSearchParams(params);
  const [res, genres] = await Promise.all([api("/manga?" + q), api("/genres")]);
  const link = (k, v) => { const p = new URLSearchParams(q); v == null ? p.delete(k) : p.set(k, v); p.delete("page"); return "#/browse?" + p; };
  const chip = (label, k, v) => `<a href="${link(k, v)}" class="chip ${q.get(k) === v || (v == null && !q.get(k)) ? "!bg-rose-500 text-white" : ""}">${esc(label)}</a>`;
  const page = +(q.get("page") || 1), pages = Math.max(1, Math.ceil(res.total / res.per_page));
  const pg = (p) => { const x = new URLSearchParams(q); x.set("page", p); return "#/browse?" + x; };
  view.innerHTML = `
    <h1 class="text-2xl font-bold mb-4">${q.get("q") ? `ผลการค้นหา “${esc(q.get("q"))}”` : "มังงะทั้งหมด"} <span class="text-stone-500 text-base">${res.total} เรื่อง</span></h1>
    <div class="flex flex-wrap gap-2 mb-3">${chip("ทุกหมวด", "genre", null)}${genres.map((g) => chip(g.name, "genre", g.name)).join("")}</div>
    <div class="flex flex-wrap gap-2 mb-3">${chip("ทุกสถานะ", "status", null)}${Object.entries(STATUS).map(([k, v]) => chip(v, "status", k)).join("")}</div>
    <div class="flex flex-wrap gap-2 mb-6 text-sm">เรียงตาม ${[["popularity", "ยอดนิยม"], ["score", "คะแนน"], ["updated", "อัปเดตล่าสุด"], ["newest", "ใหม่สุด"], ["title", "ชื่อ"]]
      .map(([k, v]) => `<a href="${link("sort", k)}" class="chip ${(q.get("sort") || "popularity") === k ? "!bg-rose-500 text-white" : ""}">${v}</a>`).join("")}</div>
    <div class="grid-cards">${res.items.map(card).join("") || `<p class="text-stone-400">ไม่พบมังงะ</p>`}</div>
    <div class="flex justify-center gap-2 mt-8">${page > 1 ? `<a class="btn btn-ghost" href="${pg(page - 1)}">ก่อนหน้า</a>` : ""}
      <span class="btn">${page} / ${pages}</span>${page < pages ? `<a class="btn btn-ghost" href="${pg(page + 1)}">ถัดไป</a>` : ""}</div>`;
}

async function detail(id) {
  const [m, chapters, mine] = await Promise.all([api(`/manga/${id}`), api(`/manga/${id}/chapters`), me ? api(`/me/manga/${id}`).catch(() => null) : null]);
  const prog = mine && mine.progress;
  const readBtn = prog
    ? `<a class="btn btn-primary" href="#/read/${prog.chapter_id}?page=${prog.page}">อ่านต่อ ตอนที่ ${prog.number} หน้า ${prog.page}</a>`
    : m.first_chapter_id ? `<a class="btn btn-primary" href="#/read/${m.first_chapter_id}">เริ่มอ่านตอนที่ 1</a>` : "";
  view.innerHTML = `${m.banner ? `<div class="banner -mx-4 -mt-6 mb-6 h-40 md:h-56 overflow-hidden relative">${pic(m.banner, { width: 1280, height: 320, alt: "", priority: true, sizes: "100vw" })}<div class="absolute inset-0 bg-gradient-to-t from-stone-950 to-transparent"></div></div>` : ""}
    <div class="flex flex-col md:flex-row gap-6">
      <div class="cover w-48 shrink-0">${pic(m.cover, { width: 192, height: 288, alt: m.title, priority: true })}</div>
      <div class="flex-1">
        <h1 class="text-3xl font-extrabold">${esc(m.title_english || m.title)}</h1>
        <div class="text-stone-400 text-sm mt-1">${esc(m.title)}${m.title_native ? " · " + esc(m.title_native) : ""}</div>
        <div class="flex flex-wrap gap-2 mt-3 text-xs">${m.score ? `<span class="chip">★ ${m.score.toFixed(1)}</span>` : ""}
          <span class="chip">${STATUS[m.status] || esc(m.status)}</span>${m.start_year ? `<span class="chip">${m.start_year}${m.end_year ? "–" + m.end_year : ""}</span>` : ""}
          ${m.genres.map((g) => `<a class="chip" href="#/browse?genre=${encodeURIComponent(g)}">${esc(g)}</a>`).join("")}</div>
        ${m.authors ? `<div class="text-sm text-stone-300 mt-3">ผู้แต่ง: ${esc(m.authors)}</div>` : ""}
        <p class="text-sm text-stone-300 mt-4 leading-relaxed max-w-3xl whitespace-pre-line">${esc(m.description || "")}</p>
        <div class="flex flex-wrap gap-2 mt-5">${readBtn}
          <button id="bm" class="btn btn-ghost">${mine && mine.bookmarked ? "★ อยู่ในชั้นหนังสือ" : "☆ เก็บเข้าชั้นหนังสือ"}</button></div>
      </div>
    </div>
    <h2 class="text-lg font-bold mt-10 mb-3">ตอนทั้งหมด (${chapters.length})</h2>
    <div class="grid sm:grid-cols-2 lg:grid-cols-3 gap-2">${chapters.map((c) => `
      <a href="#/read/${c.id}" class="flex justify-between bg-white/5 hover:bg-white/10 rounded-lg px-3 py-2 text-sm ${prog && prog.chapter_id === c.id ? "ring-1 ring-rose-400" : ""}">
        <span>ตอนที่ ${c.number}</span><span class="text-stone-500">${c.pages} หน้า · ${esc(c.published_at.slice(0, 10))}</span></a>`).join("")}</div>`;
  $("#bm").onclick = async () => {
    if (!me) return (location.hash = "#/my");
    const on = !(mine && mine.bookmarked);
    await api(`/me/bookmarks/${id}`, { method: on ? "PUT" : "DELETE" });
    toast(on ? "เก็บเข้าชั้นหนังสือแล้ว" : "เอาออกจากชั้นหนังสือแล้ว");
    detail(id);
  };
}

// The reader: long strip (scroll) or one page at a time (paged, arrow keys). It saves where you
// stopped and loads the next pages ahead of time.
let readerCleanup = null;
async function reader(id, params) {
  const c = await api(`/chapters/${id}`);
  const mode = localStorage.getItem("yomu.mode") || "scroll";
  let current = Math.min(Math.max(1, +(params.page || 1)), c.pages);
  const w = Math.min(820, window.innerWidth);
  view.innerHTML = `
    <div class="reader-bar bg-stone-950/95 backdrop-blur -mx-4 px-4 py-2 flex flex-wrap items-center gap-2 text-sm border-b border-white/5">
      <a href="#/manga/${c.manga_id}" class="font-semibold hover:text-rose-300 truncate max-w-[40%]">${esc(c.manga_title)}</a>
      <span class="text-stone-400">ตอนที่ ${c.number}</span>
      <span id="pos" class="text-stone-400"></span>
      <div class="ml-auto flex gap-2">
        ${c.prev_id ? `<a class="btn btn-ghost !py-1" href="#/read/${c.prev_id}">‹ ตอนก่อน</a>` : ""}
        <button id="mode" class="btn btn-ghost !py-1">${mode === "scroll" ? "อ่านทีละหน้า" : "อ่านแบบเลื่อน"}</button>
        ${c.next_id ? `<a class="btn btn-primary !py-1" href="#/read/${c.next_id}">ตอนถัดไป ›</a>` : ""}
      </div>
    </div>
    <div id="pages" class="reader ${mode === "paged" ? "paged" : ""} mt-3">
      ${c.page_urls.map((u, i) => pic(u, { width: w, height: Math.round(w * c.page_height / c.page_width), alt: `หน้า ${i + 1}`,
        sizes: `min(820px, 100vw)`, priority: i < 2, cls: "page" }).replace("<img ", `<img data-page="${i + 1}" `)).join("")}
    </div>
    <div class="flex justify-center gap-3 my-10">${c.next_id ? `<a class="btn btn-primary" href="#/read/${c.next_id}">อ่านตอนถัดไป ›</a>` : `<span class="text-stone-400">ตอนล่าสุดแล้ว</span>`}</div>`;
  const imgs = [...view.querySelectorAll("img.page")];
  const pos = $("#pos");
  let saveTimer = null;
  const save = () => {
    pos.textContent = `หน้า ${current}/${c.pages}`;
    if (!me) return;
    clearTimeout(saveTimer);
    saveTimer = setTimeout(() => api("/me/progress", { method: "POST", body: { chapter_id: c.id, page: current } }).catch(() => {}), 800);
  };
  const prefetch = (from) => {  // the next 3 pages, at the width this screen uses
    for (let k = from; k < Math.min(from + 3, c.pages); k++) { const im = new Image(); im.decoding = "async"; im.src = pageUrl(c.page_urls[k], w * (devicePixelRatio || 1)); }
  };
  if (mode === "paged") {
    const show = (n) => {
      current = Math.min(Math.max(1, n), c.pages);
      imgs.forEach((im) => im.classList.toggle("current", +im.dataset.page === current));
      imgs[current - 1].loading = "eager";
      save(); prefetch(current);
      window.scrollTo(0, 0);
    };
    const key = (e) => {
      if (e.key === "ArrowRight" || e.key === " ") { if (current < c.pages) show(current + 1); else if (c.next_id) location.hash = `#/read/${c.next_id}`; e.preventDefault(); }
      if (e.key === "ArrowLeft") show(current - 1);
    };
    $("#pages").onclick = (e) => show(current + (e.clientX > window.innerWidth / 2 ? 1 : -1));
    document.addEventListener("keydown", key);
    readerCleanup = () => document.removeEventListener("keydown", key);
    show(current);
  } else {
    const seen = new IntersectionObserver((entries) => {
      for (const e of entries) if (e.isIntersecting) { const n = +e.target.dataset.page; if (n !== current) { current = n; save(); } }
    }, { rootMargin: "-45% 0px -45% 0px" });
    imgs.forEach((im) => seen.observe(im));
    readerCleanup = () => seen.disconnect();
    if (current > 1) setTimeout(() => imgs[current - 1].scrollIntoView(), 50);
    save();
  }
  $("#mode").onclick = () => { localStorage.setItem("yomu.mode", mode === "scroll" ? "paged" : "scroll"); route(); };
}

async function my() {
  if (!me) {
    view.innerHTML = `<div class="max-w-sm mx-auto bg-white/5 rounded-xl p-6">
      <h1 class="text-xl font-bold mb-4">เข้าสู่ระบบ / สมัคร</h1>
      <form id="auth" class="space-y-3">
        <input name="username" placeholder="ชื่อผู้ใช้" required class="w-full bg-stone-900 rounded-lg px-3 py-2">
        <input name="password" type="password" placeholder="รหัสผ่าน (อย่างน้อย 8 ตัว)" required class="w-full bg-stone-900 rounded-lg px-3 py-2">
        <div class="flex gap-2"><button class="btn btn-primary" data-act="login">เข้าสู่ระบบ</button><button class="btn btn-ghost" data-act="register">สมัครใหม่</button></div>
        <p id="err" class="text-rose-300 text-sm"></p>
      </form></div>`;
    $("#auth").onsubmit = async (e) => {
      e.preventDefault();
      const act = e.submitter?.dataset.act || "login", f = new FormData(e.target);
      try { const r = await api(`/auth/${act}`, { method: "POST", body: { username: f.get("username"), password: f.get("password") } }); setSession(r.access_token, r.user); my(); }
      catch (err) { $("#err").textContent = err.message; }
    };
    return;
  }
  const [hist, marks] = await Promise.all([api("/me/history"), api("/me/bookmarks")]);
  view.innerHTML = `<h1 class="text-2xl font-bold mb-6">ชั้นหนังสือของ ${esc(me.username)}</h1>
    <section class="mb-10"><h2 class="text-lg font-bold mb-3">อ่านต่อ</h2>
      <div class="grid sm:grid-cols-2 lg:grid-cols-3 gap-3">${hist.map((h) => `
        <a href="#/read/${h.chapter_id}?page=${h.page}" class="flex gap-3 bg-white/5 hover:bg-white/10 rounded-lg p-2">
          <div class="cover w-14 shrink-0">${pic(h.cover, { width: 56, height: 84, alt: h.title })}</div>
          <div class="text-sm"><div class="font-semibold line-clamp-2">${esc(h.title_english || h.title)}</div>
          <div class="text-stone-400 text-xs mt-1">ตอนที่ ${h.chapter_number} · หน้า ${h.page}/${h.chapter_pages}</div></div></a>`).join("") || `<p class="text-stone-400 text-sm">ยังไม่มีประวัติการอ่าน</p>`}</div></section>
    ${section("ที่เก็บไว้", marks)}`;
}

// ---- router ------------------------------------------------------------------------------
async function route() {
  if (readerCleanup) { readerCleanup(); readerCleanup = null; }
  const [path, qs] = location.hash.slice(1).split("?");
  const params = Object.fromEntries(new URLSearchParams(qs || ""));
  const parts = (path || "/").split("/").filter(Boolean);
  try {
    if (!parts.length) await home();
    else if (parts[0] === "browse") await browse(params);
    else if (parts[0] === "manga") await detail(+parts[1]);
    else if (parts[0] === "read") await reader(+parts[1], params);
    else if (parts[0] === "my") await my();
    else view.innerHTML = `<p>ไม่พบหน้านี้</p>`;
  } catch (e) {
    view.innerHTML = `<p class="text-rose-300">เกิดข้อผิดพลาด: ${esc(e.message)}</p>`;
  }
  if (parts[0] !== "read") window.scrollTo(0, 0);
}
$("#quick-search").onsubmit = (e) => { e.preventDefault(); location.hash = "#/browse?q=" + encodeURIComponent(new FormData(e.target).get("q")); };
window.addEventListener("hashchange", route);
renderAccount();
route();
