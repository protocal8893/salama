// Hanabi: test front end for the anime API (plain JS, hash routes, no build step).
"use strict";

const $view = document.getElementById("view");
const DAYS = ["จันทร์", "อังคาร", "พุธ", "พฤหัสบดี", "ศุกร์", "เสาร์", "อาทิตย์"];
const LIST_STATUS = { watching: "กำลังดู", plan_to_watch: "อยากดู", completed: "ดูจบแล้ว", on_hold: "พักไว้", dropped: "เลิกดู" };
const STATUS = { FINISHED: "จบแล้ว", RELEASING: "กำลังฉาย", NOT_YET_RELEASED: "ยังไม่ฉาย", CANCELLED: "ยกเลิก", HIATUS: "พัก" };
const SORTS = { popularity: "ยอดนิยม", score: "คะแนน", newest: "ใหม่ล่าสุด", title: "ชื่อ A-Z", episodes: "จำนวนตอน" };
let cleanup = []; // run when leaving a page (timers, players)

// ---------- helpers ----------
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
const fmtDate = (s) => (s ? new Date(s).toLocaleDateString("th-TH", { year: "numeric", month: "short", day: "numeric" }) : "");
const fmtTime = (sec) => `${Math.floor(sec / 60)}:${String(Math.floor(sec % 60)).padStart(2, "0")}`;
const fmtNum = (n) => (n ?? 0).toLocaleString("th-TH");
const ago = (s) => {
  const d = (Date.now() - new Date(s)) / 1000;
  if (d < 60) return "เมื่อสักครู่";
  if (d < 3600) return `${Math.floor(d / 60)} นาทีที่แล้ว`;
  if (d < 86400) return `${Math.floor(d / 3600)} ชั่วโมงที่แล้ว`;
  if (d < 86400 * 30) return `${Math.floor(d / 86400)} วันที่แล้ว`;
  return fmtDate(s);
};

const session = {
  get token() { return localStorage.getItem("hanabi.token"); },
  get user() { try { return JSON.parse(localStorage.getItem("hanabi.user")); } catch { return null; } },
  set(token, user) { localStorage.setItem("hanabi.token", token); localStorage.setItem("hanabi.user", JSON.stringify(user)); renderAccount(); },
  clear() { localStorage.removeItem("hanabi.token"); localStorage.removeItem("hanabi.user"); renderAccount(); },
};

class ApiError extends Error {
  constructor(status, detail) {
    super(Array.isArray(detail) ? detail.map((d) => `${d.loc.slice(1).join(".")}: ${d.msg}`).join("\n") : String(detail));
    this.status = status;
  }
}

const PERSONAL = [/^\/me(\/|$|\?)/, /^\/anime\/\d+(\/episodes)?(\?|$)/, /^\/episodes\/\d+(\?|$)/];

async function api(path, { method = "GET", body } = {}) {
  const headers = {};
  // Send the token only where the answer depends on who asks. Public pages then come from the
  // server's response cache for logged-in users too (requests with Authorization skip it).
  if (session.token && (method !== "GET" || PERSONAL.some((re) => re.test(path)))) headers.Authorization = `Bearer ${session.token}`;
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const res = await fetch(`/api${path}`, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
  const data = await res.json().catch(() => null);
  if (!res.ok) {
    if (res.status === 401 && session.token) session.clear();
    throw new ApiError(res.status, data?.detail ?? res.statusText);
  }
  return data;
}

// ---------- events (views, clicks, watch time) ----------
// Collected here and sent together every 5 s (and when the page is closed), so a busy page
// makes one small request instead of one per event. The server answers at once and writes them
// in batches; "กำลังฮิตวันนี้" on the home page comes from these counts.
const eventQueue = [];
function track(type, animeId, extra = {}) {
  if (!animeId) return;
  eventQueue.push({ type, anime_id: +animeId, ...extra });
  if (eventQueue.length >= 100) flushEvents();
}
function flushEvents() {
  if (!eventQueue.length) return;
  const events = eventQueue.splice(0, 100);
  const headers = { "Content-Type": "application/json" };
  if (session.token) headers.Authorization = `Bearer ${session.token}`;
  // keepalive: the request survives the page being closed
  fetch("/api/events", { method: "POST", headers, body: JSON.stringify({ events }), keepalive: true }).catch(() => {});
}
setInterval(flushEvents, 5000);
addEventListener("pagehide", flushEvents);
addEventListener("visibilitychange", () => { if (document.visibilityState === "hidden") flushEvents(); });
document.addEventListener("click", (e) => {
  const a = e.target.closest?.('a[href^="#/anime/"]');
  if (a) track("click", a.getAttribute("href").split("/")[2]);
});

function toast(msg, ok = true) {
  const t = document.getElementById("toast");
  t.innerHTML = `<div class="px-4 py-2 rounded-lg shadow-lg text-sm ${ok ? "bg-emerald-600" : "bg-rose-600"}">${esc(msg)}</div>`;
  t.classList.remove("hidden");
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => t.classList.add("hidden"), 2600);
}

function requireLogin() {
  if (session.token) return true;
  location.hash = `#/login?next=${encodeURIComponent(location.hash.slice(1))}`;
  return false;
}

// ---------- components ----------
// Images go through salama's image mount when the server has one (/_salama/img.js defines salamaImg):
// right size for the screen, AVIF/WebP, lazy loading, width/height reserved. Otherwise plain <img>.
function poster(src, o) {
  if (window.salamaImg) return window.salamaImg(src, o);
  const a = [`src="${esc(src)}"`, `alt="${esc(o.alt || "")}"`];
  if (o.cls) a.push(`class="${esc(o.cls)}"`);
  if (!o.priority) a.push('loading="lazy"');
  return `<img ${a.join(" ")}>`;
}
function animeCard(a, extra = "") {
  const title = a.title_english || a.title;
  return `<a href="#/anime/${a.id}" class="group block">
    <div class="relative overflow-hidden rounded-xl">
      ${poster(a.poster_url, { width: 180, height: 270, sizes: "(min-width: 768px) 180px, 45vw", cls: "card-poster group-hover:scale-105 transition duration-300" })}
      ${a.score ? `<span class="absolute top-2 left-2 text-xs font-bold bg-black/70 rounded px-1.5 py-0.5">★ ${a.score.toFixed(1)}</span>` : ""}
      ${a.status === "RELEASING" ? `<span class="absolute top-2 right-2 text-[10px] font-bold bg-pink-500 rounded px-1.5 py-0.5">ON AIR</span>` : ""}
    </div>
    <div class="mt-2 text-sm font-semibold leading-tight line-clamp-2 group-hover:text-pink-300">${esc(title)}</div>
    <div class="text-xs text-slate-400 mt-0.5">${esc([a.type, a.year, a.episodes_total ? `${a.episodes_total} ตอน` : ""].filter(Boolean).join(" · "))}</div>
    ${extra}
  </a>`;
}

function row(title, items, link = "") {
  if (!items.length) return "";
  return `<section class="mb-10">
    <div class="flex items-end justify-between mb-3">
      <h2 class="text-lg md:text-xl font-bold">${esc(title)}</h2>
      ${link ? `<a href="${link}" class="text-sm text-pink-300 hover:underline">ดูทั้งหมด</a>` : ""}
    </div>
    <div class="row-scroll">${items.map((a) => animeCard(a)).join("")}</div>
  </section>`;
}

const skeleton = (n = 12) => `<div class="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-6 gap-4">${Array.from({ length: n },
  () => `<div><div class="skeleton" style="aspect-ratio:2/3"></div><div class="skeleton h-3 mt-2 w-3/4"></div></div>`).join("")}</div>`;

const errorBox = (e) => `<div class="p-6 rounded-xl bg-rose-950/50 border border-rose-800 text-rose-200">
  <div class="font-bold mb-1">${e.status === 404 ? "ไม่พบหน้านี้" : "เกิดข้อผิดพลาด"}</div>
  <pre class="text-xs whitespace-pre-wrap">${esc(e.message)}</pre></div>`;

function pager(page, perPage, total, makeHref) {
  const pages = Math.max(1, Math.ceil(total / perPage));
  if (pages <= 1) return "";
  const nums = [...new Set([1, page - 2, page - 1, page, page + 1, page + 2, pages])].filter((p) => p >= 1 && p <= pages).sort((a, b) => a - b);
  let out = "", last = 0;
  for (const p of nums) {
    if (p - last > 1) out += `<span class="px-2 text-slate-500">…</span>`;
    out += `<a href="${makeHref(p)}" class="px-3 py-1 rounded-lg ${p === page ? "bg-pink-500 text-white" : "bg-white/5 hover:bg-white/10"}">${p}</a>`;
    last = p;
  }
  return `<div class="flex flex-wrap gap-1 justify-center mt-8 text-sm">${out}</div>`;
}

function renderAccount() {
  const u = session.user;
  document.getElementById("account").innerHTML = u
    ? `<div class="flex items-center gap-2"><a href="#/my" class="hidden sm:inline text-slate-300 hover:text-white">${esc(u.display_name || u.username)}</a>
       <button id="logout" class="btn btn-ghost !py-1 !px-3">ออก</button></div>`
    : `<a href="#/login" class="btn btn-primary !py-1.5 !px-3">เข้าสู่ระบบ</a>`;
  document.getElementById("logout")?.addEventListener("click", () => { session.clear(); toast("ออกจากระบบแล้ว"); route(); });
}

// ---------- pages ----------
async function pageHome() {
  $view.innerHTML = `<div class="skeleton h-72 mb-10"></div>${skeleton()}`;
  const [home, cont] = await Promise.all([api("/home"), session.token ? api("/me/continue-watching").catch(() => []) : []]);
  const hero = home.hero[0];
  let heroIdx = 0;
  $view.innerHTML = `
    <section id="hero" class="relative rounded-2xl overflow-hidden mb-10 min-h-[18rem] flex items-end"></section>
    ${cont.length ? `<section class="mb-10"><h2 class="text-lg md:text-xl font-bold mb-3">ดูต่อ</h2>
      <div class="row-scroll" style="grid-auto-columns:minmax(220px,260px)">${cont.map((c) => `
        <a href="#/watch/${c.episode_id}" class="block rounded-xl overflow-hidden bg-white/5 hover:bg-white/10">
          <div class="flex gap-3 p-3">${poster(c.poster_url, { width: 48, height: 64, cls: "w-12 h-16 object-cover rounded" })}
          <div class="min-w-0"><div class="text-sm font-semibold line-clamp-2">${esc(c.anime_title)}</div>
          <div class="text-xs text-slate-400">ตอนที่ ${c.number} · ${fmtTime(c.progress_sec)} / ${fmtTime(c.duration_sec)}</div></div></div>
          <div class="progress"><div style="width:${Math.min(100, (100 * c.progress_sec) / c.duration_sec)}%"></div></div></a>`).join("")}</div></section>` : ""}
    ${row("กำลังฮิตวันนี้", home.today || [])}
    ${row("กำลังมาแรง", home.trending, "#/schedule")}
    <section class="mb-10"><h2 class="text-lg md:text-xl font-bold mb-3">ตอนล่าสุด</h2>
      <div class="grid sm:grid-cols-2 lg:grid-cols-3 gap-3">${home.latest_episodes.map((e) => `
        <a href="#/watch/${e.id}" class="flex gap-3 p-2 rounded-xl bg-white/5 hover:bg-white/10">
          ${poster(e.poster_url, { width: 48, height: 64, cls: "w-12 h-16 object-cover rounded" })}
          <div class="min-w-0"><div class="text-sm font-semibold truncate">${esc(e.anime_title)}</div>
          <div class="text-xs text-slate-400 truncate">ตอนที่ ${e.number} · ${esc(e.title)}</div>
          <div class="text-xs text-slate-500">${ago(e.aired_at)}</div></div></a>`).join("")}</div></section>
    ${row("ยอดนิยมตลอดกาล", home.popular, "#/browse?sort=popularity")}
    ${row("คะแนนสูงสุด", home.top_rated, "#/browse?sort=score")}`;
  const heroEl = document.getElementById("hero");
  const showHero = () => {
    const h = home.hero[heroIdx % home.hero.length];
    heroEl.innerHTML = `
      ${poster(h.poster_url, { width: 48, sizes: "64px", priority: true, cls: "absolute inset-0 w-full h-full object-cover blur-2xl scale-110 opacity-40" })}
      <div class="absolute inset-0 bg-gradient-to-r from-slate-950 via-slate-950/80 to-transparent"></div>
      <div class="relative flex gap-6 p-6 md:p-10 items-end w-full">
        ${poster(h.poster_url, { width: 176, height: 250, priority: true, cls: "hidden sm:block w-36 md:w-44 h-auto rounded-xl shadow-2xl" })}
        <div class="max-w-2xl">
          <div class="text-xs uppercase tracking-widest text-pink-300 mb-2">แนะนำ #${(heroIdx % home.hero.length) + 1}</div>
          <h1 class="text-2xl md:text-4xl font-extrabold mb-2">${esc(h.title_english || h.title)}</h1>
          <div class="flex flex-wrap gap-1 mb-3">${h.genres.map((g) => `<span class="chip">${esc(g)}</span>`).join("")}</div>
          <p class="text-sm text-slate-300 line-clamp-4 mb-4">${esc((h.synopsis || "").replace(/<[^>]+>/g, ""))}</p>
          <div class="flex gap-2"><a href="#/anime/${h.id}" class="btn btn-primary">▶ ดูเลย</a>
          <button id="hero-next" class="btn btn-ghost">ถัดไป ›</button></div>
        </div>
      </div>`;
    document.getElementById("hero-next").onclick = () => { heroIdx++; showHero(); };
  };
  if (hero) showHero();
  const timer = setInterval(() => { heroIdx++; if (document.getElementById("hero")) showHero(); }, 8000);
  cleanup.push(() => clearInterval(timer));
}

let genresCache = null;
async function pageBrowse(params) {
  const q = params.get("q") || "", page = +params.get("page") || 1;
  const genres = params.getAll("genre"), sort = params.get("sort") || "popularity";
  const status = params.get("status") || "", type = params.get("type") || "", year = params.get("year") || "";
  genresCache ??= await api("/genres");
  const qs = new URLSearchParams();
  if (q) qs.set("q", q);
  genres.forEach((g) => qs.append("genre", g));
  for (const [k, v] of [["status", status], ["type", type], ["year", year]]) if (v) qs.set(k, v);
  qs.set("sort", sort); qs.set("page", page); qs.set("per_page", 24);
  $view.innerHTML = `
    <h1 class="text-2xl font-bold mb-4">${q ? `ผลการค้นหา “${esc(q)}”` : "ค้นหาอนิเมะ"}</h1>
    <form id="filters" class="grid gap-3 md:grid-cols-6 mb-4">
      <input name="q" value="${esc(q)}" placeholder="ชื่อเรื่อง (ไทย/อังกฤษ/ญี่ปุ่น)" class="field md:col-span-2">
      <select name="sort" class="field">${Object.entries(SORTS).map(([k, v]) => `<option value="${k}" ${k === sort ? "selected" : ""}>เรียงตาม: ${v}</option>`).join("")}</select>
      <select name="status" class="field"><option value="">ทุกสถานะ</option>${Object.entries(STATUS).map(([k, v]) => `<option value="${k}" ${k === status ? "selected" : ""}>${v}</option>`).join("")}</select>
      <select name="type" class="field"><option value="">ทุกประเภท</option>${["TV", "MOVIE", "ONA", "OVA", "SPECIAL", "TV_SHORT"].map((t) => `<option ${t === type ? "selected" : ""}>${t}</option>`).join("")}</select>
      <input name="year" value="${esc(year)}" type="number" min="1960" max="2030" placeholder="ปี" class="field">
    </form>
    <div class="flex flex-wrap gap-1.5 mb-6">${genresCache.map((g) => `<button data-genre="${esc(g.name)}" class="chip ${genres.includes(g.name) ? "on" : ""}">${esc(g.name)} <span class="text-slate-500">${g.anime_count}</span></button>`).join("")}</div>
    <div id="results">${skeleton(12)}</div>`;
  const form = document.getElementById("filters");
  const go = (over = {}) => {
    const p = new URLSearchParams();
    const fd = new FormData(form);
    for (const k of ["q", "sort", "status", "type", "year"]) if (fd.get(k)) p.set(k, fd.get(k));
    (over.genres ?? genres).forEach((g) => p.append("genre", g));
    if (over.page) p.set("page", over.page);
    location.hash = `#/browse?${p}`;
  };
  form.addEventListener("change", () => go());
  form.addEventListener("submit", (e) => { e.preventDefault(); go(); });
  $view.querySelectorAll("[data-genre]").forEach((b) => b.addEventListener("click", () => {
    const g = b.dataset.genre;
    go({ genres: genres.includes(g) ? genres.filter((x) => x !== g) : [...genres, g] });
  }));
  try {
    const res = await api(`/anime?${qs}`);
    const href = (p) => { const h = new URLSearchParams(params); h.set("page", p); return `#/browse?${h}`; };
    document.getElementById("results").innerHTML = res.items.length
      ? `<div class="text-sm text-slate-400 mb-3">พบ ${fmtNum(res.total)} เรื่อง</div>
         <div class="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-6 gap-4">${res.items.map((a) => animeCard(a)).join("")}</div>
         ${pager(page, 24, res.total, href)}`
      : `<div class="text-center text-slate-400 py-20">ไม่พบอนิเมะที่ตรงกับเงื่อนไข</div>`;
  } catch (e) {
    document.getElementById("results").innerHTML = errorBox(e);
  }
}

async function pageAnime(id, params) {
  $view.innerHTML = `<div class="skeleton h-80 mb-6"></div>`;
  const reviewPage = +params.get("rp") || 1;
  track("view", id);
  const [a, eps, related, reviews] = await Promise.all([api(`/anime/${id}`), api(`/anime/${id}/episodes`),
    api(`/anime/${id}/related`), api(`/anime/${id}/reviews?page=${reviewPage}&per_page=5`)]);
  const title = a.title_english || a.title;
  document.title = `${title} · Hanabi`;
  const synopsis = (a.synopsis || "ไม่มีเรื่องย่อ").replace(/<br\s*\/?>/gi, "\n").replace(/<[^>]+>/g, "");
  $view.innerHTML = `
    <section class="relative rounded-2xl overflow-hidden mb-8">
      ${poster(a.poster_url, { width: 48, sizes: "64px", priority: true, cls: "absolute inset-0 w-full h-full object-cover blur-3xl opacity-30 scale-110" })}
      <div class="relative grid md:grid-cols-[220px_1fr] gap-6 p-6 md:p-8">
        ${poster(a.poster_url, { width: 220, height: 312, priority: true, sizes: "(min-width: 768px) 220px, 160px", cls: "w-40 md:w-full h-auto rounded-xl shadow-2xl" })}
        <div>
          <h1 class="text-2xl md:text-4xl font-extrabold">${esc(title)}</h1>
          <div class="text-slate-400 mt-1">${esc(a.title)}${a.title_japanese ? ` · ${esc(a.title_japanese)}` : ""}</div>
          <div class="flex flex-wrap gap-x-4 gap-y-1 text-sm text-slate-300 mt-3">
            ${a.score ? `<span>★ <b>${a.score.toFixed(1)}</b> (AniList)</span>` : ""}
            ${a.user_rating ? `<span>👥 ${a.user_rating.toFixed(1)}/10 จาก ${a.review_count} รีวิว</span>` : ""}
            <span>${esc(a.type || "")}</span><span>${esc(STATUS[a.status] || a.status || "")}</span>
            ${a.season ? `<span>${esc(a.season)} ${a.year}</span>` : a.year ? `<span>${a.year}</span>` : ""}
            ${a.episodes_total ? `<span>${a.episodes_total} ตอน × ${a.duration_min || "?"} นาที</span>` : ""}
            ${a.studios.length ? `<span>สตูดิโอ: ${esc(a.studios.join(", "))}</span>` : ""}
          </div>
          <div class="flex flex-wrap gap-1.5 mt-3">${a.genres.map((g) => `<a href="#/browse?genre=${encodeURIComponent(g)}" class="chip hover:border-pink-400">${esc(g)}</a>`).join("")}</div>
          <p class="text-sm text-slate-300 mt-4 whitespace-pre-line max-w-3xl">${esc(synopsis)}</p>
          <div class="flex flex-wrap gap-2 mt-5">
            ${a.first_episode_id ? `<a href="#/watch/${a.first_episode_id}" class="btn btn-primary">▶ ดูตอนแรก</a>` : ""}
            <select id="list-status" class="field !w-auto">
              <option value="">${a.my_list_status ? "ลบออกจากรายการ" : "+ เพิ่มในรายการของฉัน"}</option>
              ${Object.entries(LIST_STATUS).map(([k, v]) => `<option value="${k}" ${k === a.my_list_status ? "selected" : ""}>${v}</option>`).join("")}
            </select>
            ${a.trailer_youtube_id ? `<button id="trailer-btn" class="btn btn-ghost">ดูตัวอย่าง</button>` : ""}
          </div>
          <div id="trailer" class="mt-4 max-w-2xl"></div>
        </div>
      </div>
    </section>
    <section class="mb-10">
      <h2 class="text-xl font-bold mb-3">ตอนทั้งหมด <span class="text-slate-500 text-base">(${eps.length})</span></h2>
      <div class="grid sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4 gap-2 max-h-[28rem] overflow-y-auto pr-1">
        ${eps.map((e) => `<a href="#/watch/${e.id}" class="block rounded-lg bg-white/5 hover:bg-white/10 overflow-hidden">
          <div class="p-3"><div class="text-xs text-pink-300">ตอนที่ ${e.number}${e.completed ? " · ✓ ดูแล้ว" : ""}</div>
          <div class="text-sm font-medium truncate">${esc(e.title)}</div>
          <div class="text-xs text-slate-500">${fmtDate(e.aired_at)} · ${fmtNum(e.views)} วิว</div></div>
          ${e.progress_sec ? `<div class="progress"><div style="width:${Math.min(100, (100 * e.progress_sec) / e.duration_sec)}%"></div></div>` : ""}
        </a>`).join("") || `<div class="text-slate-400">ยังไม่มีตอน</div>`}
      </div>
    </section>
    <section class="mb-10 grid lg:grid-cols-[1fr_320px] gap-8">
      <div>
        <h2 class="text-xl font-bold mb-3">รีวิว <span class="text-slate-500 text-base">(${reviews.total})</span></h2>
        <div class="space-y-3">${reviews.items.map((r) => `
          <div class="p-4 rounded-xl bg-white/5"><div class="flex justify-between text-sm">
            <a href="#/user/${esc(r.username)}" class="font-semibold hover:text-pink-300">${esc(r.display_name)}</a>
            <span class="text-amber-300 font-bold">${r.rating}/10</span></div>
            <p class="text-sm text-slate-300 mt-1">${esc(r.text)}</p>
            <div class="text-xs text-slate-500 mt-1">${ago(r.created_at)}</div></div>`).join("") || `<div class="text-slate-400">ยังไม่มีรีวิว</div>`}
        </div>
        ${pager(reviewPage, 5, reviews.total, (p) => `#/anime/${id}?rp=${p}`)}
      </div>
      <form id="review-form" class="p-4 rounded-xl bg-white/5 h-fit space-y-3">
        <h3 class="font-bold">เขียนรีวิว</h3>
        <label class="block text-sm">คะแนน <select name="rating" class="field mt-1">${[10, 9, 8, 7, 6, 5, 4, 3, 2, 1].map((n) => `<option>${n}</option>`).join("")}</select></label>
        <textarea name="text" rows="4" maxlength="2000" required placeholder="คิดว่าเรื่องนี้เป็นยังไง?" class="field"></textarea>
        <button class="btn btn-primary w-full justify-center">ส่งรีวิว</button>
      </form>
    </section>
    ${row("เรื่องที่คล้ายกัน", related)}`;

  document.getElementById("trailer-btn")?.addEventListener("click", () => {
    document.getElementById("trailer").innerHTML = `<div class="player-wrap rounded-xl overflow-hidden">
      <iframe src="https://www.youtube-nocookie.com/embed/${esc(a.trailer_youtube_id)}?autoplay=1&rel=0" allow="autoplay; encrypted-media; picture-in-picture" allowfullscreen></iframe></div>`;
  });
  document.getElementById("list-status").addEventListener("change", async (ev) => {
    if (!requireLogin()) return;
    const v = ev.target.value;
    try {
      if (v) await api(`/me/watchlist/${id}`, { method: "PUT", body: { status: v } });
      else await api(`/me/watchlist/${id}`, { method: "DELETE" });
      toast(v ? `บันทึกเป็น “${LIST_STATUS[v]}” แล้ว` : "ลบออกจากรายการแล้ว");
    } catch (e) { toast(e.message, false); }
  });
  document.getElementById("review-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    if (!requireLogin()) return;
    const fd = new FormData(ev.target);
    try {
      await api(`/anime/${id}/reviews`, { method: "POST", body: { rating: +fd.get("rating"), text: fd.get("text") } });
      toast("ส่งรีวิวแล้ว ขอบคุณ!");
      route();
    } catch (e) { toast(e.message, false); }
  });
}

// YouTube IFrame API, loaded once
let ytReady;
function loadYouTube() {
  ytReady ??= new Promise((resolve) => {
    window.onYouTubeIframeAPIReady = () => resolve(window.YT);
    const s = document.createElement("script");
    s.src = "https://www.youtube.com/iframe_api";
    document.head.appendChild(s);
  });
  return ytReady;
}

async function pageWatch(id, params) {
  $view.innerHTML = `<div class="player-wrap skeleton mb-6"></div>`;
  const ep = await api(`/episodes/${id}`);
  document.title = `${ep.anime_title_english || ep.anime_title} ตอนที่ ${ep.number} · Hanabi`;
  $view.innerHTML = `
    <div class="grid lg:grid-cols-[1fr_340px] gap-6">
      <div>
        <div class="player-wrap rounded-xl overflow-hidden"><div id="player"></div></div>
        <div class="flex flex-wrap items-start justify-between gap-3 mt-4">
          <div><a href="#/anime/${ep.anime_id}" class="text-pink-300 text-sm hover:underline">${esc(ep.anime_title_english || ep.anime_title)}</a>
            <h1 class="text-xl md:text-2xl font-bold">ตอนที่ ${ep.number}: ${esc(ep.title.replace(/^Episode \d+:\s*/, ""))}</h1>
            <div class="text-sm text-slate-400">${fmtNum(ep.views)} วิว · ออกอากาศ ${fmtDate(ep.aired_at)} · ความยาว ${fmtTime(ep.duration_sec)}</div></div>
          <div class="flex gap-2">
            ${ep.prev_episode_id ? `<a href="#/watch/${ep.prev_episode_id}" class="btn btn-ghost">‹ ตอนก่อน</a>` : ""}
            ${ep.next_episode_id ? `<a href="#/watch/${ep.next_episode_id}" class="btn btn-primary">ตอนถัดไป ›</a>` : ""}
          </div>
        </div>
        <div id="save-state" class="text-xs text-slate-500 mt-2">${session.token ? (ep.progress_sec ? `ดูต่อจาก ${fmtTime(ep.progress_sec)}` : "") : "เข้าสู่ระบบเพื่อบันทึกการดู"}</div>
        <div class="text-xs text-slate-500 mt-1">วิดีโอนี้เป็น trailer/หนังสั้นที่ใช้แทนตอนจริง (เว็บทดสอบ)</div>
        <section class="mt-8"><h2 class="text-lg font-bold mb-3">ความคิดเห็น <span id="c-total" class="text-slate-500 text-base"></span></h2>
          <form id="comment-form" class="flex gap-2 mb-4">
            <input name="text" maxlength="1000" required placeholder="${session.token ? "แสดงความคิดเห็น…" : "เข้าสู่ระบบเพื่อแสดงความคิดเห็น"}" class="field">
            <input type="hidden" name="parent_id"><button class="btn btn-primary shrink-0">ส่ง</button></form>
          <div id="reply-to" class="text-xs text-pink-300 mb-2 hidden"></div>
          <div id="comments" class="space-y-3"></div><div id="c-more" class="mt-4 text-center"></div></section>
      </div>
      <aside id="ep-list" class="lg:max-h-[80vh] overflow-y-auto"></aside>
    </div>`;

  // episode list in the sidebar
  api(`/anime/${ep.anime_id}/episodes`).then((eps) => {
    document.getElementById("ep-list").innerHTML = `<div class="font-bold mb-2">ตอนทั้งหมด</div>` + eps.map((e) => `
      <a href="#/watch/${e.id}" class="flex justify-between items-center px-3 py-2 rounded-lg text-sm ${e.id === ep.id ? "bg-pink-500/20 text-pink-200" : "hover:bg-white/5"}">
        <span class="truncate">${e.number}. ${esc(e.title.replace(/^Episode \d+:\s*/, ""))}</span>
        <span class="text-xs text-slate-500 shrink-0 ml-2">${e.completed ? "✓" : fmtTime(e.duration_sec)}</span></a>`).join("");
    document.querySelector("#ep-list .bg-pink-500\\/20")?.scrollIntoView({ block: "nearest" });
  }).catch(() => {});

  // player + progress saving every 15 s
  const YT = await loadYouTube();
  if (!document.getElementById("player")) return; // navigated away meanwhile
  let lastSaved = -1;
  const save = async (completed = false) => {
    if (!session.token || !player?.getCurrentTime) return;
    const t = Math.floor(player.getCurrentTime());
    if (!completed && Math.abs(t - lastSaved) < 2) return;
    lastSaved = t;
    try {
      const r = await api("/me/progress", { method: "POST", body: { episode_id: ep.id, position_sec: t, completed } });
      const el = document.getElementById("save-state");
      if (el) el.textContent = `บันทึกการดูแล้ว ${fmtTime(r.progress_sec)}${r.completed ? " (ดูจบ)" : ""}`;
    } catch { /* keep playing */ }
  };
  const player = new YT.Player("player", {
    host: "https://www.youtube-nocookie.com",
    videoId: ep.youtube_id,
    playerVars: { rel: 0, playsinline: 1, autoplay: params.get("autoplay") === "1" ? 1 : 0 },
    events: {
      onReady: (e) => { if (ep.progress_sec && !ep.completed) { const d = e.target.getDuration(); if (ep.progress_sec < d - 5) e.target.seekTo(ep.progress_sec, true); } },
      onStateChange: (e) => {
        if (e.data === YT.PlayerState.PAUSED) save();
        if (e.data === YT.PlayerState.ENDED) {
          save(true);
          if (ep.next_episode_id) toast("กำลังไปตอนถัดไป…");
          if (ep.next_episode_id) setTimeout(() => { if (location.hash === `#/watch/${id}`) location.hash = `#/watch/${ep.next_episode_id}?autoplay=1`; }, 2500);
        }
      },
    },
  });
  const timer = setInterval(() => {
    if (player.getPlayerState?.() !== YT.PlayerState.PLAYING) return;
    save();
    track("watch", ep.anime_id, { episode_id: ep.id, seconds: 15 });
  }, 15000);
  cleanup.push(() => { clearInterval(timer); save(); player.destroy?.(); });

  // comments
  let cPage = 1;
  const renderComments = async (append = false) => {
    const res = await api(`/episodes/${ep.id}/comments?page=${cPage}&per_page=20`);
    document.getElementById("c-total").textContent = `(${fmtNum(res.total)})`;
    const me = session.user?.username;
    const html = res.items.map((c) => `
      <div class="p-3 rounded-xl bg-white/5 ${c.parent_id ? "ml-6 border-l-2 border-pink-500/40" : ""}" data-cid="${c.id}">
        <div class="flex justify-between text-sm"><a href="#/user/${esc(c.username)}" class="font-semibold hover:text-pink-300">${esc(c.display_name)}</a>
          <span class="text-xs text-slate-500">${ago(c.created_at)}</span></div>
        ${c.parent_id ? `<div class="text-xs text-slate-500">ตอบกลับความคิดเห็น #${c.parent_id}</div>` : ""}
        <p class="text-sm text-slate-200 mt-1">${esc(c.text)}</p>
        <div class="flex gap-3 text-xs text-slate-400 mt-1"><button data-reply="${c.id}" data-name="${esc(c.display_name)}" class="hover:text-pink-300">ตอบกลับ</button>
          ${c.username === me ? `<button data-del="${c.id}" class="hover:text-rose-400">ลบ</button>` : ""}</div>
      </div>`).join("");
    const box = document.getElementById("comments");
    if (!box) return;
    box.innerHTML = (append ? box.innerHTML : "") + (html || (append ? "" : `<div class="text-slate-400 text-sm">ยังไม่มีความคิดเห็น เป็นคนแรกเลย!</div>`));
    document.getElementById("c-more").innerHTML = cPage * 20 < res.total ? `<button id="c-more-btn" class="btn btn-ghost">โหลดเพิ่ม</button>` : "";
    document.getElementById("c-more-btn")?.addEventListener("click", () => { cPage++; renderComments(true); });
  };
  await renderComments();
  const form = document.getElementById("comment-form");
  document.getElementById("comments").addEventListener("click", async (ev) => {
    const reply = ev.target.closest("[data-reply]"), del = ev.target.closest("[data-del]");
    if (reply) {
      form.parent_id.value = reply.dataset.reply;
      const r = document.getElementById("reply-to");
      r.innerHTML = `ตอบกลับ ${esc(reply.dataset.name)} · <button class="underline">ยกเลิก</button>`;
      r.classList.remove("hidden");
      r.querySelector("button").onclick = () => { form.parent_id.value = ""; r.classList.add("hidden"); };
      form.text.focus();
    }
    if (del && confirm("ลบความคิดเห็นนี้?")) {
      try { await api(`/comments/${del.dataset.del}`, { method: "DELETE" }); cPage = 1; await renderComments(); toast("ลบแล้ว"); } catch (e) { toast(e.message, false); }
    }
  });
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    if (!requireLogin()) return;
    try {
      await api(`/episodes/${ep.id}/comments`, { method: "POST", body: { text: form.text.value, parent_id: form.parent_id.value ? +form.parent_id.value : null } });
      form.reset(); document.getElementById("reply-to").classList.add("hidden");
      cPage = 1; await renderComments(); toast("ส่งความคิดเห็นแล้ว");
    } catch (e) { toast(e.message, false); }
  });
}

async function pageSchedule() {
  $view.innerHTML = skeleton(12);
  const days = await api("/schedule");
  const today = (new Date().getDay() + 6) % 7; // Monday = 0
  let active = today;
  const draw = () => {
    $view.innerHTML = `
      <h1 class="text-2xl font-bold mb-1">ตารางฉายประจำสัปดาห์</h1>
      <p class="text-sm text-slate-400 mb-4">จำลองจากวันที่เริ่มฉายของแต่ละเรื่อง (เว็บทดสอบ)</p>
      <div class="flex gap-2 overflow-x-auto mb-6">${days.map((d) => `
        <button data-day="${d.day}" class="btn ${d.day === active ? "btn-primary" : "btn-ghost"} shrink-0">${d.name}${d.day === today ? " (วันนี้)" : ""}
        <span class="text-xs opacity-70">${d.anime.length}</span></button>`).join("")}</div>
      <div class="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-6 gap-4">${days[active].anime.map((a) => animeCard(a)).join("") || `<div class="text-slate-400">ไม่มีเรื่องฉายวันนี้</div>`}</div>`;
    $view.querySelectorAll("[data-day]").forEach((b) => b.addEventListener("click", () => { active = +b.dataset.day; draw(); }));
  };
  draw();
}

function authPage(mode, params) {
  const reg = mode === "register";
  $view.innerHTML = `
    <div class="max-w-sm mx-auto mt-6">
      <h1 class="text-2xl font-bold mb-1">${reg ? "สมัครสมาชิก" : "เข้าสู่ระบบ"}</h1>
      <p class="text-sm text-slate-400 mb-5">${reg ? "บัญชีทดสอบ เก็บในฐานข้อมูลของเครื่องนี้เท่านั้น" : "ผู้ใช้จำลองทุกคนใช้รหัสผ่าน <code>demo1234</code> เช่น <code>malee_senpai001</code>"}</p>
      <form id="auth-form" class="space-y-3">
        <input name="username" required minlength="${reg ? 3 : 1}" maxlength="30" placeholder="ชื่อผู้ใช้" class="field" autocomplete="username">
        ${reg ? `<input name="display_name" maxlength="50" placeholder="ชื่อที่แสดง (ไม่บังคับ)" class="field">
                 <input name="email" type="email" maxlength="120" placeholder="อีเมล (ไม่บังคับ)" class="field">` : ""}
        <input name="password" type="password" required minlength="${reg ? 8 : 1}" placeholder="รหัสผ่าน${reg ? " (อย่างน้อย 8 ตัว)" : ""}" class="field" autocomplete="${reg ? "new-password" : "current-password"}">
        <div id="auth-error" class="text-sm text-rose-300 whitespace-pre-line"></div>
        <button class="btn btn-primary w-full justify-center">${reg ? "สมัคร" : "เข้าสู่ระบบ"}</button>
      </form>
      <p class="text-sm text-slate-400 mt-4 text-center">${reg ? `มีบัญชีแล้ว? <a href="#/login" class="text-pink-300">เข้าสู่ระบบ</a>` : `ยังไม่มีบัญชี? <a href="#/register" class="text-pink-300">สมัครสมาชิก</a>`}</p>
    </div>`;
  document.getElementById("auth-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const fd = Object.fromEntries(new FormData(ev.target));
    if (reg) { if (!fd.display_name) delete fd.display_name; if (!fd.email) delete fd.email; }
    try {
      const res = await api(reg ? "/auth/register" : "/auth/login", { method: "POST", body: fd });
      session.set(res.access_token, res.user);
      toast(`ยินดีต้อนรับ ${res.user.display_name || res.user.username}`);
      location.hash = `#${params.get("next") || "/"}`;
    } catch (e) {
      document.getElementById("auth-error").textContent = e.status === 401 ? "ชื่อผู้ใช้หรือรหัสผ่านไม่ถูกต้อง" : e.status === 409 ? "ชื่อผู้ใช้หรืออีเมลนี้ถูกใช้แล้ว" : e.message;
    }
  });
}

async function pageMy(params) {
  if (!requireLogin()) return;
  const tab = params.get("tab") || "watchlist";
  $view.innerHTML = skeleton(6);
  const me = await api("/me");
  const tabs = { watchlist: "รายการของฉัน", history: "ประวัติการดู", continue: "ดูต่อ" };
  let body = "";
  if (tab === "watchlist") {
    const list = await api("/me/watchlist");
    const filter = params.get("status") || "";
    const items = filter ? list.filter((a) => a.list_status === filter) : list;
    body = `<div class="flex flex-wrap gap-1.5 mb-4"><a href="#/my" class="chip ${!filter ? "on" : ""}">ทั้งหมด ${list.length}</a>
      ${Object.entries(LIST_STATUS).map(([k, v]) => `<a href="#/my?status=${k}" class="chip ${filter === k ? "on" : ""}">${v} ${list.filter((a) => a.list_status === k).length}</a>`).join("")}</div>
      <div class="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-6 gap-4">${items.map((a) => animeCard(a, `<div class="text-xs text-pink-300 mt-0.5">${LIST_STATUS[a.list_status]}</div>`)).join("") || `<div class="text-slate-400">ยังไม่มีเรื่องในรายการ</div>`}</div>`;
  } else if (tab === "history") {
    const page = +params.get("page") || 1;
    const h = await api(`/me/history?page=${page}&per_page=20`);
    body = `<div class="space-y-2">${h.items.map((x) => `
      <a href="#/watch/${x.episode_id}" class="flex gap-3 p-2 rounded-xl bg-white/5 hover:bg-white/10 items-center">
        ${poster(x.poster_url, { width: 40, height: 56, cls: "w-10 h-14 object-cover rounded" })}
        <div class="min-w-0 flex-1"><div class="text-sm font-semibold truncate">${esc(x.anime_title)}</div>
        <div class="text-xs text-slate-400">ตอนที่ ${x.number} · ${x.completed ? "ดูจบแล้ว" : `${fmtTime(x.progress_sec)} / ${fmtTime(x.duration_sec)}`}</div>
        <div class="progress mt-1"><div style="width:${Math.min(100, (100 * x.progress_sec) / x.duration_sec)}%"></div></div></div>
        <div class="text-xs text-slate-500 shrink-0">${ago(x.watched_at)}</div></a>`).join("") || `<div class="text-slate-400">ยังไม่มีประวัติการดู</div>`}</div>
      ${pager(page, 20, h.total, (p) => `#/my?tab=history&page=${p}`)}`;
  } else {
    const c = await api("/me/continue-watching");
    body = `<div class="grid sm:grid-cols-2 lg:grid-cols-3 gap-3">${c.map((x) => `
      <a href="#/watch/${x.episode_id}" class="flex gap-3 p-2 rounded-xl bg-white/5 hover:bg-white/10">
        ${poster(x.poster_url, { width: 48, height: 64, cls: "w-12 h-16 object-cover rounded" })}
        <div class="min-w-0"><div class="text-sm font-semibold truncate">${esc(x.anime_title)}</div>
        <div class="text-xs text-slate-400">ตอนที่ ${x.number} · ค้างที่ ${fmtTime(x.progress_sec)}</div></div></a>`).join("") || `<div class="text-slate-400">ไม่มีเรื่องที่ดูค้างไว้</div>`}</div>`;
  }
  $view.innerHTML = `
    <div class="flex flex-wrap items-end justify-between gap-4 mb-6">
      <div><h1 class="text-2xl font-bold">${esc(me.display_name)}</h1>
      <div class="text-sm text-slate-400">@${esc(me.username)} · สมาชิกตั้งแต่ ${fmtDate(me.created_at)}</div></div>
      <div class="flex gap-6 text-center">${[["ในรายการ", me.watchlist_count], ["ตอนที่ดูจบ", me.episodes_watched], ["รีวิว", me.review_count]].map(([k, v]) => `
        <div><div class="text-xl font-bold">${fmtNum(v)}</div><div class="text-xs text-slate-400">${k}</div></div>`).join("")}</div>
    </div>
    <div class="flex gap-2 mb-6">${Object.entries(tabs).map(([k, v]) => `<a href="#/my?tab=${k}" class="btn ${k === tab ? "btn-primary" : "btn-ghost"}">${v}</a>`).join("")}</div>
    ${body}`;
}

async function pageUser(name) {
  const u = await api(`/users/${encodeURIComponent(name)}`);
  $view.innerHTML = `<h1 class="text-2xl font-bold">${esc(u.display_name)}</h1>
    <div class="text-sm text-slate-400 mb-6">@${esc(u.username)} · สมาชิกตั้งแต่ ${fmtDate(u.created_at)} · ${u.review_count} รีวิว</div>
    <h2 class="font-bold mb-3">รีวิวล่าสุด</h2>
    <div class="space-y-3 max-w-2xl">${u.recent_reviews.map((r) => `<div class="p-4 rounded-xl bg-white/5">
      <div class="flex justify-between text-sm"><a href="#/anime/${r.anime_id}" class="font-semibold hover:text-pink-300">${esc(r.anime_title)}</a>
      <span class="text-amber-300 font-bold">${r.rating}/10</span></div><p class="text-sm text-slate-300 mt-1">${esc(r.text)}</p>
      <div class="text-xs text-slate-500 mt-1">${ago(r.created_at)}</div></div>`).join("") || `<div class="text-slate-400">ยังไม่มีรีวิว</div>`}</div>`;
}

// ---------- router ----------
async function route() {
  cleanup.forEach((f) => { try { f(); } catch { /* ignore */ } });
  cleanup = [];
  document.title = "Hanabi · ดูอนิเมะ (เว็บทดสอบ)";
  const [path, query] = (location.hash.slice(1) || "/").split("?");
  const params = new URLSearchParams(query || "");
  const parts = path.split("/").filter(Boolean);
  const section = parts[0] || "home";
  document.querySelectorAll("[data-nav]").forEach((a) => a.classList.toggle("active", a.dataset.nav === section));
  window.scrollTo(0, 0);
  try {
    if (section === "home") await pageHome();
    else if (section === "browse") await pageBrowse(params);
    else if (section === "anime" && parts[1]) await pageAnime(+parts[1], params);
    else if (section === "watch" && parts[1]) await pageWatch(+parts[1], params);
    else if (section === "schedule") await pageSchedule();
    else if (section === "login" || section === "register") authPage(section, params);
    else if (section === "my") await pageMy(params);
    else if (section === "user" && parts[1]) await pageUser(decodeURIComponent(parts[1]));
    else $view.innerHTML = errorBox({ status: 404, message: "ไม่มีหน้านี้" });
  } catch (e) {
    console.error(e);
    $view.innerHTML = errorBox(e);
  }
}

document.getElementById("quick-search").addEventListener("submit", (ev) => {
  ev.preventDefault();
  const q = ev.target.q.value.trim();
  location.hash = q ? `#/browse?q=${encodeURIComponent(q)}` : "#/browse";
});
window.addEventListener("hashchange", route);
renderAccount();
route();
