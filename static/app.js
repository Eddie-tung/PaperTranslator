// Paper 雙語閱讀 — front end
const $ = (s) => document.querySelector(s);
const store = {
  get(k, d) { try { const v = localStorage.getItem(k); return v === null ? d : JSON.parse(v); } catch { return d; } },
  set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch {} },
};

let cfg = {};
let doc = null;            // current document {id, title, blocks}
let els = new Map();       // block id -> .tr element
let pending = new Set();   // translatable ids without translation yet
let near = new Set();      // ids currently close to the viewport
let running = new Map();   // id -> AbortController
let translateAll = false;
let observer = null;

// ------------------------------------------------------------------ utils
function toast(msg, ms = 3500) {
  const t = $("#toast");
  t.textContent = msg; t.hidden = false;
  clearTimeout(toast._t); toast._t = setTimeout(() => (t.hidden = true), ms);
}
async function api(path, opts = {}) {
  let r;
  try { r = await fetch(path, opts); }
  catch {  // the page is still open but the program behind it was closed
    throw new Error("連不到翻譯程式（它可能被關掉了），請重新雙擊 run.bat");
  }
  if (!r.ok) {
    let msg = r.statusText;
    try { msg = (await r.json()).detail || msg; } catch {}
    throw new Error(msg);
  }
  return r.json();
}

// ------------------------------------------------------------------ parse progress card
// The first open of a paper parses it (layout analysis page by page): the server keeps its progress
// under a job id (/api/progress/<job>). A page that opens a paper picks the id itself; papers opened from
// the right-click menu are announced over /api/events ({parsing: {job, name}}).
const jobs = new Map();  // job -> {stop}
function newJobId() {
  return (crypto.randomUUID ? crypto.randomUUID().replace(/-/g, "") : Math.random().toString(16).slice(2)).slice(0, 12);
}
function fmtElapsed(s) {
  s = Math.floor(s);
  return s < 60 ? `已 ${s} 秒` : `已 ${Math.floor(s / 60)} 分 ${s % 60} 秒`;
}
// own: this page asked for it; the card shows only once the server says it is parsing (a paper opened
// before opens at once, its job already done). Otherwise polling gives up when the job stays unknown.
// eager: show the card at once, before the server knows the job (the right-click launcher opened this
// page and is about to upload the PDF).
function trackJob(job, name = "", { own = false, eager = false } = {}) {
  if (jobs.has(job)) return jobs.get(job);
  let el = null, stopped = false, unknownSince = Date.now(), seen = false;
  const t = {
    stop() { stopped = true; jobs.delete(job); if (el) el.remove(); },
  };
  jobs.set(job, t);
  const render = (p) => {
    if (!el) {
      el = h("div", "parse-card");
      el.innerHTML = `<div class="pc-head"><span class="pc-name"></span><span class="pc-pct"></span></div>
        <div class="pc-bar"><i></i></div><div class="pc-msg"><span class="pc-stage"></span><span class="pc-time"></span></div>`;
      $("#parseJobs").append(el);
    }
    const pct = Math.round((p.frac || 0) * 100);
    el.classList.toggle("indet", !p.frac && !p.done);
    el.querySelector(".pc-name").textContent = p.name || name || "論文";
    el.querySelector(".pc-name").title = p.name || name || "";
    el.querySelector(".pc-pct").textContent = p.frac || p.done ? `${pct}%` : "";
    el.querySelector(".pc-bar i").style.width = `${pct}%`;
    el.querySelector(".pc-stage").textContent = p.label || "";
    el.querySelector(".pc-time").textContent = fmtElapsed(p.elapsed || 0);
  };
  const tick = async () => {
    if (stopped) return;
    let p = null;
    try { p = await api(`/api/progress/${job}`); } catch {}
    if (stopped) return;
    if (p && p.known) {
      unknownSince = Date.now();
      if (p.done && !seen && !el) return own ? undefined : t.stop();  // parsed before: nothing to show
      seen = true;
      render(p);
      if (p.done) {
        if (!own) {  // own requests: the caller removes the card once the paper is on screen
          if (p.error) toast("解析失敗：" + p.error);
          setTimeout(() => t.stop(), p.error ? 0 : 800);
        }
        return;
      }
    } else if (!own && Date.now() - unknownSince > (eager ? 30000 : 10000)) {
      return t.stop();
    }
    setTimeout(tick, 400);
  };
  if (eager) render({ name, label: "準備中…", elapsed: 0 });
  tick();
  return t;
}
// Run an open request (upload / path / url) with a job id and its progress card
async function withProgress(name, run) {
  const job = newJobId();
  const t = trackJob(job, name, { own: true });
  try { return await run(job); }
  finally { t.stop(); }
}
// Rebuild formulas from the original glyph order and relative baselines.
const MATH_SUBSCRIPT = "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎";
const MATH_SUPERSCRIPT = "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾";
const MATH_SCRIPT_CHARS = "0123456789+−=()";

function uprightMath(text) {
  // Some PDFs encode italics in the character itself, beyond font styling.
  return text.replace(/[ℎ\u{1D434}-\u{1D49B}\u{1D63C}-\u{1D66F}\u{1D6E2}-\u{1D755}\u{1D790}-\u{1D7C9}]/gu, ch => {
    const cp = ch.codePointAt(0);
    if ((cp >= 0x1D468 && cp <= 0x1D49B) || (cp >= 0x1D63C && cp <= 0x1D66F)) {
      return String.fromCodePoint(cp - 0x68);
    }
    if (cp >= 0x1D71C && cp <= 0x1D755) return String.fromCodePoint(cp - 0x74);
    if (cp >= 0x1D790 && cp <= 0x1D7C9) return String.fromCodePoint(cp - 0x3A);
    return ch.normalize("NFKC");
  });
}

function mathML(segs, plain, display = false) {
  const ns = "http://www.w3.org/1998/Math/MathML";
  const make = (name) => document.createElementNS(ns, name);
  const math = make("math");
  if (display) math.setAttribute("display", "block");
  math.setAttribute("aria-label", plain);
  const row = make("mrow");
  const atoms = [];
  // A script hangs on the atom before it: a letter, digit, bracket, operator ("≈ᵈ", "∇ₓ") — not on an
  // opening bracket or a comma. Kept in tools/math_report.py (mathml_ok) as well: change both together.
  function attach(nodes, slot, gap, raise = null, size = null) {
    let base = atoms.at(-1);
    if (!base) {  // a script with nothing before it ("ₜ" on its own): an empty base
      base = {node: make("mrow"), empty: true};
      atoms.push(base);
    }
    if (gap > 0.22 || (!base.empty && /[\s([{⟨,;]$/u.test(base.node.textContent))) return false;
    const level = base[slot + "Level"];
    if (raise !== null && level != null && Math.abs(level - raise) > 0.12) {
      // a script of the script ("m" + "y" + "ᵢ" -> m_{y_i}): smaller and further out than the first
      const nest = base[slot + "Nest"];
      if (nest && Math.abs(nest.level - raise) <= 0.12) { nest.row.append(...nodes); return true; }
      const inner = base[slot].lastChild;
      if (nest || size === null || !(size < base[slot + "Size"] - 0.05) || !inner
          || Math.abs(raise) < Math.abs(level)) return false;
      const wrap = make(raise < level ? "msub" : "msup");
      const scriptRow = make("mrow");
      base[slot].replaceChild(wrap, inner);
      wrap.append(inner, scriptRow);
      scriptRow.append(...nodes);
      base[slot + "Nest"] = {level: raise, row: scriptRow};
      return true;
    }
    if (raise !== null && level == null) { base[slot + "Level"] = raise; base[slot + "Size"] = size; }
    if (!base[slot]) base[slot] = make("mrow");
    base[slot].append(...nodes);
    return true;
  }
  for (const [text, size, raise, gap, , bold] of segs) {
    const tokens = uprightMath(text).match(/\d+(?:\.\d+)?|\b(?:REAL|FAKE|log|ln|exp|sin|cos|tan|det|lim|max|min|softmax)\b|\p{L}\p{M}*|[^\s]/gu) || [];
    if (!tokens.length) continue;
    const tokenNode = (token) => {
      const name = /^\d/.test(token) ? "mn" : /^\p{L}/u.test(token) ? "mi" : "mo";
      const node = make(name);
      node.textContent = token;
      if (bold) node.style.fontWeight = "bold";
      if (name === "mi") node.setAttribute("mathvariant", "normal");
      return node;
    };
    if (size < 0.9 && Math.abs(raise) >= 0.08) {
      if (!attach(tokens.map(tokenNode), raise > 0 ? "sup" : "sub", gap, raise, size)) return null;
    } else {
      if (Math.abs(raise) >= 0.15) {
        // full-size pieces above / below a big operator are its limits: <munderover>
        const base = atoms.at(-1);
        if (!base || !/[∑∏⋃⋂⨁]$/u.test(base.node.textContent)) return null;
        const slot = raise > 0 ? "over" : "under";
        if (!base[slot]) base[slot] = make("mrow");
        base[slot].append(...tokens.map(tokenNode));
        continue;
      }
      for (const token of tokens) {
        const sub = MATH_SUBSCRIPT.indexOf(token);
        const sup = MATH_SUPERSCRIPT.indexOf(token);
        if (sub >= 0 || sup >= 0) {
          if (!attach([tokenNode(MATH_SCRIPT_CHARS[Math.max(sub, sup)])], sub >= 0 ? "sub" : "sup", 0)) return null;
        } else {
          atoms.push({node: tokenNode(token)});
        }
      }
    }
  }
  if (!atoms.some(a => !a.empty || a.sub || a.sup)) return null;
  for (const {node, sub, sup, under, over} of atoms) {
    if (under || over) {
      const limits = make(under && over ? "munderover" : under ? "munder" : "mover");
      limits.append(node);
      if (under) limits.append(under);
      if (over) limits.append(over);
      row.append(limits);
      continue;
    }
    if (!sub && !sup) { row.append(node); continue; }
    const script = make(sub && sup ? "msubsup" : sub ? "msub" : "msup");
    script.append(node);
    if (sub) script.append(sub);
    if (sup) script.append(sup);
    row.append(script);
  }
  math.append(row);
  return math;
}

// fraction: [numerator segs, denominator segs, segs before the fraction (optional)]
function mathFraction(fraction, plain) {
  const [top, bottom] = fraction.slice(0, 2).map(segs => mathML(segs, plain));
  const lead = fraction[2] && fraction[2].length ? mathML(fraction[2], plain) : null;
  if (!top || !bottom || (fraction[2] && fraction[2].length && !lead)) return null;
  const frac = document.createElementNS(top.namespaceURI, "mfrac");
  frac.append(top.firstElementChild, bottom.firstElementChild);
  if (lead) { lead.firstElementChild.append(frac); return lead; }
  top.append(frac);
  return top;
}

// text with ⟦n⟧ formula tokens -> text nodes and typeset math, with images for complex formula shapes
// an inline formula rebuilt from the PDF's glyph runs: [text, size, raise, gap before, italic, bold],
// all in the line's font size. vertical-align / margin em count in each span's own size, hence "/ sz"
function mathText(segs, plain) {
  const math = mathML(segs, plain);
  if (math) return math;
  const box = document.createElement("span");
  box.className = "mt";
  box.title = plain;
  for (const [t, sz, up, gap, , bold] of segs) {
    const s = document.createElement("span");
    s.textContent = uprightMath(t);
    if (sz !== 1) s.style.fontSize = `${sz}em`;
    if (up) s.style.verticalAlign = `${(up / sz).toFixed(3)}em`;
    if (gap > 0.04) s.style.marginLeft = `${(gap / sz).toFixed(3)}em`;
    if (bold) s.style.fontWeight = "700";
    box.append(s);
  }
  return box;
}

function fillRich(el, text, b) {
  el.replaceChildren();
  const math = (b && b.math) || {};
  const body = (doc && doc.body_size) || 10;
  for (const part of String(text).split(/(⟦\d+⟧)/)) {
    const m = part.match(/^⟦(\d+)⟧$/);
    const f = m && math[m[1]];
    if (!f) { if (part) el.append(document.createTextNode(m ? "" : part)); continue; }
    const [src, , hgt, drop, plain, segs0, fraction0] = f;
    // a formula whose edge failed the parser's check (math_unsure): its picture, which is always right
    const unsure = b && b.math_unsure && b.math_unsure.includes(m[1]);
    const segs = unsure ? null : segs0, fraction = unsure ? null : fraction0;
    const typesetFraction = fraction && mathFraction(fraction, plain);
    if (typesetFraction) { el.append(typesetFraction); continue; }
    if (segs) { el.append(mathText(segs, plain)); continue; }
    const img = document.createElement("img");
    img.className = "im";
    img.src = `/files/${doc.id}/${src}?r=${doc.rev || 0}`;
    img.alt = plain;
    img.title = plain;
    img.style.height = `${(hgt / body).toFixed(3)}em`;
    img.style.verticalAlign = `-${(drop / body).toFixed(3)}em`;
    el.append(img);
  }
}

function h(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}

// ------------------------------------------------------------------ library
// ------------------------------------------------------------------ side bar: 資料夾 / 最近開啟
// Where a paper lives, as the side bar shows it: its folder under one of the paper folders, else the site
// it was downloaded from, else unknown (dragged into the window / opened with 開啟 PDF).
function whereOf(d) {
  if (d.path) {
    const dir = d.path.replace(/[\\/][^\\/]*$/, "");
    for (const root of cfg.paper_dirs || []) {
      const r = root.replace(/[\\/]+$/, "");
      if (dir.toLowerCase() === r.toLowerCase() || dir.toLowerCase().startsWith(r.toLowerCase() + "\\"))
        // inside a paper folder: just the sub-folders ("anti-spoofing › ICASSP"); the root's own name
        // is the same for every paper and would push the useful part out of the narrow side bar
        return "📁 " + (dir.slice(r.length).replace(/^[\\/]/, "").replace(/[\\/]/g, " › ") || r.split(/[\\/]/).pop());
    }
    return "📁 " + dir;
  }
  if (d.source) { try { return "🌐 " + new URL(d.source).host; } catch {} }
  return "拖進視窗開啟（不知道原始位置）";
}

// How a PDF's file name is shown in the folder tree: {title, year}. The files here are named like
// "2022_AASIST_Audio_Anti-Spoofing_Using_Integrated_Spectro-Temporal_Graph_Attention_Networks.pdf"
// (the auto-renamer's year_Title.pdf), but a folder can hold anything ("A2_SInMT_speaker_identity_2602.20805.pdf").
function displayName(fileName) {
  let s = fileName.replace(/\.pdf$/i, ""), year = "";
  const lead = s.match(/^(?:[a-z]+_)?((?:19|20)\d{2})[_ ]+(.+)$/i);  // "2022_Title", "arch_2023_Title"
  if (lead) {
    [, year, s] = lead;
  } else {
    // no year in front (a reading list's "A2_SInMT_speaker_identity_2602.20805"): a venue tag gives the
    // conference year ("IS2023"), else an arXiv id the year it was posted ("2602.…" -> 2026).
    // Review copies carry neither and stay without a year.
    const venue = s.match(/(?:^|[_ ])[A-Za-z]+((?:19|20)\d{2})(?=$|[_ ])/);
    const arxiv = s.match(/(?:^|[_ ])(\d{2})(?:0[1-9]|1[0-2])\.\d{4,5}(?:v\d+)?(?=$|[_ ])/);
    year = venue ? venue[1] : arxiv ? "20" + arxiv[1] : "";
  }
  return { title: s.replace(/_/g, " ").replace(/\s+/g, " ").trim(), year };  // spaces let the title wrap
}

// ------------------------------------------------------------------ 📬 每日推薦
const DAILY_TAG = { arch: ["🧠", "AI 架構"], audio: ["🔊", "音訊"], spoof: ["🛡️", "anti-spoofing"] };

function dayLabel(iso) {
  const d = new Date(iso + "T00:00:00"), today = new Date(); today.setHours(0, 0, 0, 0);
  const diff = Math.round((today - d) / 86400000);
  const wd = "日一二三四五六"[d.getDay()];
  return (diff === 0 ? "今天" : diff === 1 ? "昨天" : `${d.getMonth() + 1}/${d.getDate()}`) + `（${wd}）`;
}

// A failed load (server restarting, waking from sleep, history.json being rewritten by the recommender)
// keeps what is shown and tries again: only a real "no recommender set up" answer hides the button —
// it used to hide it for good, since nothing but ⚙ 設定 ever asked again.
let dailyRetry = null;
async function refreshDaily() {
  clearTimeout(dailyRetry);
  let days;
  try { ({ days } = await api("/api/daily")); } catch {
    dailyRetry = setTimeout(refreshDaily, 5000);
    return;
  }
  $("#dailyMenu").hidden = !days.length;  // no recommender set up (⚙ 每日推薦資料夾): no button
  const box = $("#dailyList");
  box.replaceChildren();
  for (const day of days) {
    box.append(h("div", "day", dayLabel(day.date)));
    for (const p of day.papers) {
      const [icon, label] = DAILY_TAG[p.bucket] || ["•", ""];
      const a = h("a", p.opened ? "opened" : "");
      a.title = `${label ? label + "：" : ""}${p.title}${p.opened ? "\n（已開過）" : ""}${p.path ? "" : "\n（檔案不在了，會從 arXiv 下載）"}`;
      a.append(h("span", "tag", icon), h("span", "t", p.title), h("span", "y", p.year ? String(p.year) : ""), h("span", "dot"));
      a.onclick = () => {
        $("#dailyMenu").open = false;
        if (p.path) openPath({ path: p.path });
        else if (p.url) openUrl(p.url);
        else toast("找不到這篇的檔案或連結");
      };
      box.append(a);
    }
  }
  if (!days.length) box.append(h("div", "empty", "還沒有推薦紀錄"));
}

function setSideTab(t) {
  for (const b of document.querySelectorAll("#sideTabs button")) b.classList.toggle("on", b.dataset.tab === t);
  $("#folderPane").hidden = t !== "folders";
  $("#library").hidden = t !== "recent";
  store.set("sideTab", t);
}

async function refreshLibrary() {
  const [list, tree] = await Promise.all([api("/api/docs"), api("/api/folders").catch(() => null)]);
  renderRecent(list);
  renderFolders(tree, new Set(list.map((d) => d.id)));
}

function renderFolders(tree, inLibrary) {
  const box = $("#folderTree");
  box.replaceChildren();
  if (!tree || !tree.roots.length) {
    box.append(h("div", "side-empty", "按下方「＋ 加入資料夾」選放論文 PDF 的資料夾，裡面的論文會列在這裡，點一下就能開。"));
    return;
  }
  const openDirs = new Set(store.get("openDirs", []));
  const cur = doc && doc.id;
  const has = (n, id) => n.files.some((f) => f.id === id) || n.dirs.some((d) => has(d, id));
  const count = (n) => n.files.length + n.dirs.reduce((s, d) => s + count(d), 0);

  function dirNode(n, isRoot) {
    const det = h("details");
    const sum = h("summary");
    sum.title = n.path;
    sum.append(h("span", "", n.missing ? `${n.name}（找不到）` : n.name), h("span", "n", String(count(n))));
    if (isRoot) {
      const x = h("button", "root-x", "✕");
      x.title = "從側邊欄移除這個資料夾（不會刪除檔案）";
      x.onclick = (ev) => { ev.preventDefault(); ev.stopPropagation(); setPaperDirs((cfg.paper_dirs || []).filter((p) => p !== n.path)); };
      sum.append(x);
    }
    det.append(sum);
    // open: what the user left open, the folder holding the paper being read, and roots the first time
    det.open = openDirs.has(n.path) || (cur && has(n, cur)) || (isRoot && !store.get("openDirs"));
    det.addEventListener("toggle", () => {
      const s = new Set(store.get("openDirs", []));
      det.open ? s.add(n.path) : s.delete(n.path);
      store.set("openDirs", [...s]);
    });
    const kids = h("div", "kids");
    for (const d of n.dirs) kids.append(dirNode(d, false));
    for (const f of n.files) kids.append(fileNode(f));
    det.append(kids);
    return det;
  }

  function fileNode(f) {
    const { title, year } = displayName(f.name);
    const row = h("div", "pdf" + (f.id && inLibrary.has(f.id) ? " opened" : "") + (f.id && f.id === cur ? " on" : ""));
    row.title = f.path + (f.id && inLibrary.has(f.id) ? "\n（已開過，翻譯在快取裡）" : "");
    row.append(h("span", "dot"), h("span", "t", title));
    if (year) row.append(h("span", "y", year));
    row.onclick = () => openPath(f);
    return row;
  }

  for (const r of tree.roots) box.append(dirNode(r, true));
  if (tree.truncated) box.append(h("div", "side-empty", "資料夾太多，只列出前面一部分；請改選範圍小一點的資料夾。"));
  const on = box.querySelector(".pdf.on");
  if (on) on.scrollIntoView({ block: "nearest" });
}

async function openPath(f) {
  try {
    await withProgress(f.path.split(/[\\/]/).pop(), async (job) => {
      const r = await api("/api/open_path", { method: "POST", headers: { "Content-Type": "application/json" },
                                              body: JSON.stringify({ path: f.path, job }) });
      await openDoc(r.id);
    });
  } catch (e) { toast("開啟失敗：" + e.message); }
}

async function setPaperDirs(dirs) {
  cfg = await api("/api/config", { method: "POST", headers: { "Content-Type": "application/json" },
                                   body: JSON.stringify({ paper_dirs: dirs }) });
  refreshLibrary();
}

async function addFolder() {
  toast("請在跳出的視窗選資料夾", 3000);
  let { path, manual } = await api("/api/pick_folder", { method: "POST" });
  if (manual) {  // no folder dialog where the server runs (a remote Linux server): type the path there
    path = (prompt("這台伺服器沒有選資料夾的視窗，請輸入伺服器上放論文 PDF 的資料夾路徑：") || "").trim();
  }
  if (!path) return;
  const dirs = cfg.paper_dirs || [];
  if (!dirs.includes(path)) await setPaperDirs([...dirs, path]);
  setSideTab("folders");
}

function renderRecent(list) {
  const ul = $("#library");
  ul.replaceChildren();
  for (const d of list) {
    const li = h("li");
    li.classList.toggle("on", doc && doc.id === d.id);
    const col = h("div", "col");
    col.append(h("span", "", d.title), h("span", "where", whereOf(d)));
    col.title = d.path || d.source || "";
    li.append(col);
    const del = h("button", "", "✕");
    del.title = "從論文庫移除";
    del.onclick = async (ev) => {
      ev.stopPropagation();
      if (!confirm(`移除「${d.title}」？（翻譯快取會保留）`)) return;
      await api(`/api/docs/${d.id}`, { method: "DELETE" });
      if (doc && doc.id === d.id) closeDoc();
      refreshLibrary();
    };
    li.append(del);
    li.onclick = () => openDoc(d.id);
    ul.append(li);
  }
}

// ------------------------------------------------------------------ open / render
async function uploadFile(file) {
  if (!file || !/pdf$/i.test(file.type || file.name)) return toast("請選擇 PDF 檔");
  try {
    await withProgress(file.name, async (job) => {
      const fd = new FormData();
      fd.append("file", file);
      fd.append("job", job);
      const r = await api("/api/upload", { method: "POST", body: fd });
      await openDoc(r.id);
    });
  } catch (e) { toast("開啟失敗：" + e.message); }
}

async function openUrl(url) {
  try {
    await withProgress(url.replace(/\/+$/, "").split("/").pop(), async (job) => {
      const r = await api("/api/open_url", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ url, job }),
      });
      await openDoc(r.id);
    });
  } catch (e) { toast("開啟失敗：" + e.message); }
}

function closeDoc() {
  for (const c of running.values()) c.abort();
  running.clear(); pending.clear(); near.clear(); els.clear();
  if (summaryCtrl) { summaryCtrl.abort(); summaryCtrl = null; }
  observer && observer.disconnect();
  doc = null; translateAll = false;
  if (preview) {  // an export preview belongs to the paper it was opened on
    preview = null;
    const m = store.get("mode", "bi");
    for (const b of document.querySelectorAll("#modeSeg button")) b.classList.toggle("on", b.dataset.mode === m);
  }
  $("#paper").hidden = true; $("#welcome").hidden = false; $("#pdfLink").hidden = true; $("#exportMenu").hidden = true;
  $("#readBtn").hidden = true;
  $("#summaryBtn").hidden = true;
  $("#podcastBtn").hidden = true;
  closeSummaryView();
  $("#redoAllBtn").hidden = true;
  $("#reparseBtn").hidden = true;
  forced.clear();
  showPdfView();
  updateProgress();
}

// ☐ 讀完: only for papers in the unread folder (⚙ unread_dir). With category folders (⚙ category_dirs)
// a click opens a menu of where to file it, the registered place first; otherwise it is filed at once.
let unreadInfo = null;
async function refreshUnread(id) {
  const b = $("#readBtn");
  let s = { unread: false };
  try { s = await api(`/api/docs/${id}/unread`); } catch {}
  if (!doc || doc.id !== id) return;  // another paper was opened meanwhile
  unreadInfo = s.unread ? s : null;
  b.hidden = !s.unread; b.disabled = false;
  b.innerHTML = '☐<span class="lbl"> 讀完</span>';  // the label hides when the bar is narrow
  b.title = s.unread ? `讀完了：把這篇從未讀移到「${s.dest}」` : "";
}

function closeReadMenu() { const m = $("#readMenu"); if (m) m.remove(); }

function readClicked(e) {
  if (!unreadInfo || $("#readBtn").disabled) return;
  const choices = unreadInfo.choices || [];
  if (choices.length < 2) return markRead("");
  if ($("#readMenu")) return closeReadMenu();
  e.stopPropagation();
  const m = h("div", "menu-list read-menu");
  m.id = "readMenu";
  m.append(h("div", "read-menu-title", "讀完後放到："));
  choices.forEach((c, i) => {
    const a = h("a", i === 0 ? "default" : "", i === 0 ? `${c}（登記的位置）` : c);
    a.onclick = () => { closeReadMenu(); markRead(c); };
    m.append(a);
  });
  document.body.append(m);
  const r = $("#readBtn").getBoundingClientRect();  // (the button may sit inside the ⋯ menu)
  m.style.top = `${Math.round(r.bottom + 6)}px`;
  m.style.left = `${Math.round(Math.max(8, Math.min(r.left, innerWidth - m.offsetWidth - 8)))}px`;
}
document.addEventListener("click", (e) => { if (!e.target.closest("#readMenu")) closeReadMenu(); });
addEventListener("keydown", (e) => { if (e.key === "Escape") closeReadMenu(); });

async function markRead(dest) {
  const b = $("#readBtn"), id = doc && doc.id;
  if (!id) return;
  b.disabled = true;
  try {
    const r = await api(`/api/docs/${id}/read`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ dest: dest || "" }),
    });
    unreadInfo = null;
    b.innerHTML = '☑<span class="lbl"> 已讀</span>'; b.title = r.path;
    toast(`已歸類到「${r.dest}」`);
    refreshLibrary();
  } catch (e) { b.disabled = false; toast("歸類失敗：" + e.message, 6000); }
}

// ------------------------------------------------------------------ tabs
// Every paper opened in this window gets a tab, like a browser's: click to switch, ✕ (or middle click) to
// close, drag to reorder. Kept across reloads. Switching reloads the paper from the server (translations
// are cached there) and returns to where it was scrolled.
let tabs = store.get("tabs", []).filter((t) => t && /^[0-9a-f]{12}$/.test(t.id));  // [{id, title}]
let dragTab = null;
let loadingId = null;          // the paper openDoc is fetching: it counts as the shown tab meanwhile
const dropped = new Set();     // tabs closed while their paper was still loading: not added back
const shownId = () => (doc ? doc.id : loadingId);
function saveTabs() { store.set("tabs", tabs); renderTabs(); }
function addTab(d) {
  const t = tabs.find((x) => x.id === d.id);
  if (t) t.title = d.title; else tabs.push({ id: d.id, title: d.title });
  saveTabs();
}
function closeTab(id) {
  const i = tabs.findIndex((t) => t.id === id);
  if (i < 0) return;
  tabs.splice(i, 1);
  dropped.add(id);
  saveTabs();
  if (shownId() !== id) return;
  const next = tabs[i] || tabs[i - 1];  // the neighbour to the right, else the left one (as a browser does)
  if (next) { openDoc(next.id).catch((e) => toast(e.message)); return; }
  openSeq++; loadingId = null;  // a paper still loading is not shown after all
  closeDoc();
  store.set("lastDoc", null);
  document.title = "Paper 雙語閱讀";
  history.replaceState(null, "", location.pathname);
  refreshLibrary();
}
function renderTabs() {
  const bar = $("#tabs");
  bar.replaceChildren(...tabs.map((t) => {
    const el = h("div", "tab" + (shownId() === t.id ? " on" : ""));
    el.title = t.title; el.draggable = true; el.dataset.id = t.id;
    const x = h("button", "x", "✕"); x.title = "關閉分頁"; x.type = "button";
    el.append(h("span", "t", t.title), x);
    el.onclick = (e) => {
      if (e.target === x) { closeTab(t.id); return; }
      if (shownId() !== t.id) openDoc(t.id).catch((err) => toast(err.message));
    };
    el.onauxclick = (e) => { if (e.button === 1) { e.preventDefault(); closeTab(t.id); } };
    el.ondragstart = (e) => { dragTab = t.id; el.classList.add("dragging"); e.dataTransfer.effectAllowed = "move"; };
    el.ondragend = () => { dragTab = null; el.classList.remove("dragging"); };
    el.ondragover = (e) => {
      if (!dragTab || dragTab === t.id) return;
      e.preventDefault(); e.stopPropagation();  // not the window's "drop a PDF here"
      const from = tabs.findIndex((x) => x.id === dragTab), to = tabs.findIndex((x) => x.id === t.id);
      const r = el.getBoundingClientRect();
      if ((from < to) !== (e.clientX > r.left + r.width / 2)) return;  // past the middle of the tab it moves over
      tabs.splice(to, 0, tabs.splice(from, 1)[0]);
      saveTabs();
    };
    return el;
  }));
  const was = bar.hidden;
  bar.hidden = !tabs.length;
  document.body.classList.toggle("has-tabs", !bar.hidden);
  const on = bar.querySelector(".tab.on");
  if (on) on.scrollIntoView({ block: "nearest", inline: "nearest" });
  if (was !== bar.hidden) queueFit();
}
$("#tabs").addEventListener("wheel", (e) => {  // a mouse wheel scrolls a long row of tabs sideways
  if (!e.deltaY) return;
  e.preventDefault(); $("#tabs").scrollLeft += e.deltaY;
}, { passive: false });

let openSeq = 0;
async function openDoc(id) {
  const seq = ++openSeq;
  closeDoc();
  dropped.delete(id);
  loadingId = id;
  // its tab shows at once, in the order papers were asked for; the title comes with the paper
  if (!tabs.some((t) => t.id === id)) tabs.push({ id, title: "載入中…" });
  renderTabs();
  let d;
  try { d = await api(`/api/docs/${id}`); }
  catch (e) {  // the paper is gone (deleted, storage limit): drop its tab
    if (seq === openSeq) loadingId = null;
    if (tabs.some((t) => t.id === id)) { tabs = tabs.filter((t) => t.id !== id); saveTabs(); }
    throw e;
  }
  if (dropped.has(id)) { dropped.delete(id); return; }  // its tab was closed while it loaded
  addTab(d);
  // several papers sent at once (the daily push): each gets its tab, the last one asked for is shown
  if (seq !== openSeq) return;
  loadingId = null;
  doc = d;
  renderTabs();
  location.hash = "doc=" + id;
  store.set("lastDoc", id);
  document.title = doc.title + " — Paper 雙語閱讀";
  $("#pdfLink").href = `/api/docs/${id}/pdf`; $("#pdfLink").hidden = false;
  $("#exportMenu").hidden = false;
  $("#summaryBtn").hidden = false;
  $("#podcastBtn").hidden = false;
  if (!$("#podPanel").hidden && podId !== id && $("#podAudio").paused) openPodcast();  // follows the paper unless playing
  $("#redoAllBtn").hidden = false;
  $("#reparseBtn").hidden = false;
  refreshUnread(id);
  render();
  showPdfView();
  refreshLibrary();
  // translate the whole paper in the background; nextId() still serves on-screen paragraphs first.
  // A paper without a 📋 摘要 gets one first (asked for before any translation, so it is first in the
  // server's queue); the rest of the paper waits for it: read it, and 暫停 if the paper isn't worth it
  translateAll = false;
  loadSummary(d).then(() => {
    if (doc === d) { translateAll = cfg.auto_translate !== false; pump(); }
  });
  pump();
  const y = store.get("scroll:" + id, 0);
  requestAnimationFrame(() => window.scrollTo(0, y));
}

// How wide a picture is shown (px; the column caps it at 100%). b.w is its width in PDF points.
//  * equations: their glyphs at the reader's text size (17 px for the paper's body font size)
//  * figures / tables: all scaled by the same FIG_SCALE px per point, so they keep their sizes relative to
//    each other; a one-column figure (~250 pt) about fills the 880 px reader, wider ones stop at 100%
const FIG_SCALE = 3.2;
function pictureWidth(b) {
  const textScale = 17 / ((doc && doc.body_size) || 10);
  if (b.kind === "equation") return b.w * Math.max(1.5, textScale);
  if (b.page === 1 && b.w < 150) return b.w * 1.5;  // a conference / publisher logo on the first page
  return b.w * FIG_SCALE;
}

// a figure / table / equation crop, with ✂ to fix it; a picture the reader dropped leaves a one-line note
function fillPicture(sec, b) {
  sec.replaceChildren();
  sec.classList.toggle("dropped", !!b.hidden);
  sec.classList.toggle("edited", !!b.edited);
  if (b.hidden) {
    const undo = h("button", "", "還原");
    undo.onclick = () => saveCrop(b.id, { reset: true });
    sec.append(document.createTextNode("（已刪除一張圖）"), undo);
    return;
  }
  const img = h("img");
  img.loading = "lazy";
  img.src = `/files/${doc.id}/${b.img}?r=${doc.rev || 0}`;  // new URL after a re-parse
  img.alt = b.text || b.kind;
  // render at roughly PDF size (points * 1.5) so small equations don't get blown up
  if (b.w) img.style.width = `min(100%, ${Math.round(pictureWidth(b))}px)`;
  if (b.kind !== "equation") { img.classList.add("zoomable"); img.onclick = () => showZoom(b, img); }
  const ed = h("button", "imgedit", "✂");
  ed.title = b.edited ? "調整 / 刪除這張圖（已手動調整過）" : "調整 / 刪除這張圖";
  ed.onclick = () => openCropper(b.id);
  const formula = b.kind === "equation" && !b.edited && b.display_math
    ? mathML(b.display_math, b.text, true) : null;
  sec.append(formula || img, ed);
}

// ------------------------------------------------------------------ ✂ crop editor
let crop = null;  // {id, region: [x0,y0,x1,y1] pt, box: [x0,y0,x1,y1] pt}

async function openCropper(id) {
  const r = await fetch(`/api/docs/${doc.id}/region/${id}`);
  if (!r.ok) { toast("無法載入這張圖的頁面"); return; }
  crop = { id, region: JSON.parse(r.headers.get("X-Region")), box: JSON.parse(r.headers.get("X-Box")) };
  const img = $("#cropImg");
  img.onload = () => drawCrop();
  img.src = URL.createObjectURL(await r.blob());
  $("#cropReset").hidden = !doc.blocks[id].edited;
  $("#cropper").showModal();
}

function cropScale() {  // screen px per PDF point
  return $("#cropImg").clientWidth / (crop.region[2] - crop.region[0]);
}

function drawCrop() {
  const s = cropScale(), [rx, ry] = crop.region, [x0, y0, x1, y1] = crop.box, el = $("#cropRect");
  Object.assign(el.style, { left: `${(x0 - rx) * s}px`, top: `${(y0 - ry) * s}px`,
                            width: `${(x1 - x0) * s}px`, height: `${(y1 - y0) * s}px` });
}

// drag an edge / corner handle to resize, the inside to move; the box stays inside the shown page area
$("#cropRect").addEventListener("pointerdown", (e) => {
  e.preventDefault();
  const mode = e.target.dataset.h || "move", start = [...crop.box], sx = e.clientX, sy = e.clientY, s = cropScale();
  const [rx0, ry0, rx1, ry1] = crop.region, MIN = 6;
  const move = (ev) => {
    const dx = (ev.clientX - sx) / s, dy = (ev.clientY - sy) / s;
    let [x0, y0, x1, y1] = start;
    if (mode === "move") {
      const w = x1 - x0, hgt = y1 - y0;
      x0 = Math.min(Math.max(rx0, x0 + dx), rx1 - w); y0 = Math.min(Math.max(ry0, y0 + dy), ry1 - hgt);
      x1 = x0 + w; y1 = y0 + hgt;
    } else {
      if (mode.includes("w")) x0 = Math.min(Math.max(rx0, x0 + dx), x1 - MIN);
      if (mode.includes("e")) x1 = Math.max(Math.min(rx1, x1 + dx), x0 + MIN);
      if (mode.includes("n")) y0 = Math.min(Math.max(ry0, y0 + dy), y1 - MIN);
      if (mode.includes("s")) y1 = Math.max(Math.min(ry1, y1 + dy), y0 + MIN);
    }
    crop.box = [x0, y0, x1, y1];
    drawCrop();
  };
  const up = () => { removeEventListener("pointermove", move); removeEventListener("pointerup", up); };
  addEventListener("pointermove", move);
  addEventListener("pointerup", up);
});

async function saveCrop(id, change) {
  try {
    const b = await api(`/api/docs/${doc.id}/image/${id}`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(change) });
    Object.assign(doc.blocks[id], b);  // (keeps the block's translation fields)
    for (const k of ["hidden", "edited", "auto_box", "auto_img"]) if (!(k in b)) delete doc.blocks[id][k];
    const sec = document.querySelector(`#paper section[data-id="${id}"]`);
    if (sec) fillPicture(sec, doc.blocks[id]);
    $("#cropper").close();
    toast(change.delete ? "已刪除，匯出時也不會出現（可以按「還原」）" : change.reset ? "已還原成自動裁切" : "已儲存，之後重新分析也會保留");
  } catch (e) { toast("儲存失敗：" + e.message); }
}

$("#cropSave").onclick = () => saveCrop(crop.id, { box: crop.box });
$("#cropDelete").onclick = () => saveCrop(crop.id, { delete: true });
$("#cropReset").onclick = () => saveCrop(crop.id, { reset: true });
$("#cropCancel").onclick = () => $("#cropper").close();
addEventListener("resize", () => { if (crop && $("#cropper").open) drawCrop(); });

function render() {
  const art = $("#paper");
  art.replaceChildren();
  observer = new IntersectionObserver(onIntersect, { rootMargin: "900px 0px" });
  art.append(summaryCard());
  let lastPage = 0;
  for (const b of doc.blocks) {
    if (b.page !== lastPage) {
      if (lastPage) art.append(h("div", "page-mark", `第 ${b.page} 頁`));
      lastPage = b.page;
    }
    const sec = h("section", `blk k-${b.kind}${b.in_refs ? " ref" : ""}`);
    sec.dataset.id = b.id;
    if (b.img) {
      fillPicture(sec, b);
    } else if (b.text) {
      const orig = h("div", "orig");
      fillRich(orig, b.mtext || b.text, b);
      sec.append(orig);
      if (b.parts && b.parts.length) {  // a triple click shows the paragraph as printed in the PDF
        sec.classList.add("has-src");
        sec.title = "連按三下：看原文截圖";
        // one click (reading, scrolling, placing the caret) or a double click (selecting a word) must not
        // open it — only the third click of a quick series does (e.detail counts the clicks in a row)
        sec.addEventListener("click", (e) => {
          if (e.detail !== 3) return;
          if (e.target.closest("button, a, input, img:not(.im)")) return;
          getSelection()?.removeAllRanges();  // the browser's own triple click selected the paragraph
          showSource(b);
        });
      }
    }
    if (b.translate && b.text) {
      const tr = h("div", "tr");
      const redo = h("button", "redo", "↻");
      redo.title = "重新翻譯";
      redo.onclick = () => startTranslate(b.id, true);
      sec.append(tr, redo);
      els.set(b.id, tr);
      if (b.tr) setDone(b.id, b.tr);
      else { tr.classList.add("pending"); pending.add(b.id); observer.observe(sec); }
    }
    art.append(sec);
  }
  $("#welcome").hidden = true;
  art.hidden = false;
  updateProgress();
}

// ------------------------------------------------------------------ 📋 摘要
// One request with the whole paper (summary.py, the paper-summary skill's template): problem, method,
// results, limits — enough to decide whether the paper is worth reading. A <pdf>.summary.md that Claude
// wrote with the skill is shown instead of making one.
let summaryCtrl = null;

function summaryCard() {
  const card = h("details");
  card.id = "summaryCard";
  card.open = store.get("summaryOpen", true);
  card.addEventListener("toggle", () => store.set("summaryOpen", card.open));
  const head = h("summary");
  head.append(h("span", null, "📋 論文摘要"), h("span", "sum-meta"), h("span", "sum-act"));
  card.append(head, h("div", "sum-body"));
  return card;
}

function showSummary(s, { loading = false, error = "" } = {}) {
  const card = $("#summaryCard");
  if (!card) return;
  const body = card.querySelector(".sum-body"), meta = card.querySelector(".sum-meta");
  const act = card.querySelector(".sum-act");
  act.replaceChildren();
  body.classList.toggle("loading", loading);
  if (error) {
    body.replaceChildren(h("p", "err", "摘要失敗：" + error));
  } else if (s && s.text) {
    body.innerHTML = mdToHtml(s.text);
  } else if (!loading) {
    body.replaceChildren(h("p", "muted", "還沒有摘要。"));
  } else body.replaceChildren();
  if (loading) meta.textContent = "產生中…";
  else if (s && s.text) {
    const when = s.at ? new Date(s.at * 1000).toLocaleDateString() : "";
    meta.textContent = `${s.model || ""}${when ? " · " + when : ""}${s.cut ? " · 論文太長，後段未讀" : ""}`;
  } else meta.textContent = "";
  if (loading) return;
  const btn = (label, title, fn) => {
    const b = h("button", "btn ghost", label);
    b.title = title; b.type = "button";
    b.onclick = (e) => { e.preventDefault(); e.stopPropagation(); fn(); };
    act.append(b);
  };
  if (!s || !s.text || error) btn("產生摘要", "用目前的翻譯模型摘要整篇（1 個請求）", () => makeSummary(doc, false));
  else if (s.source !== "skill") btn("↻", "重新摘要（用目前的模型）", () => makeSummary(doc, true));
}

async function loadSummary(d) {
  let s = null;
  try { s = await api(`/api/docs/${d.id}/summary`); } catch { return; }
  if (doc !== d) return;
  if (s && s.text) { showSummary(s); return; }
  showSummary(null);
  if (cfg.auto_summary !== false) await makeSummary(d, false);
}

async function makeSummary(d, force) {
  if (!d) return;
  if (summaryCtrl) summaryCtrl.abort();
  const ctrl = summaryCtrl = new AbortController();
  const card = $("#summaryCard");
  if (card) card.open = true;
  let text = "";
  showSummary(null, { loading: true });
  try {
    const r = await fetch(`/api/docs/${d.id}/summary`, {
      method: "POST", signal: ctrl.signal, headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ force }),
    });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    for await (const ev of sseEvents(r)) {
      if (doc !== d) return;
      if (ev.reset) { text = ""; showSummary(null, { loading: true }); }
      else if (ev.t) { text += ev.t; showSummary({ text }, { loading: true }); }
      else if (ev.error) { showSummary(null, { error: ev.error }); return; }
      else if (ev.done) { showSummary(ev); return; }
    }
    throw new Error("伺服器沒有回傳摘要");
  } catch (e) {
    if (e.name !== "AbortError" && doc === d) showSummary(null, { error: e.message });
  } finally {
    if (summaryCtrl === ctrl) summaryCtrl = null;
  }
}

// ------------------------------------------------------------------ 🎧 講解
// The whole paper as the author's own spoken explanation (podcast.py, one LLM request), read into an mp3 by
// Gemini TTS (edge-tts when that fails) on the server. The panel stays beside the paper; the line being read is marked (audio.offsets), and a
// click on a line plays from there. The daily paper push makes these the night before for Discord.
let pod = null;          // {docId, lines, audio, ...} of the paper the panel shows
let podCtrl = null;
let podId = null;        // the paper the panel belongs to (it keeps playing when another one opens)

function podShow(state = {}) {
  const P = $("#podPanel"), au = $("#podAudio");
  const { loading = "", error = "", text = "" } = state;
  const act = P.querySelector(".pod-act"), st = P.querySelector(".pod-status");
  const list = P.querySelector(".pod-lines"), meta = P.querySelector(".pod-meta");
  act.replaceChildren();
  st.textContent = error ? "失敗：" + error : loading;
  st.classList.toggle("err", !!error);
  const btn = (label, title, fn) => {
    const b = h("button", "btn ghost", label);
    b.type = "button"; b.title = title; b.onclick = fn; act.append(b);
  };
  if (text) {  // the script still being written
    list.replaceChildren(h("li", "pod-draft", text));
    list.scrollTop = list.scrollHeight;
  } else if (pod && pod.lines) {
    list.replaceChildren(...pod.lines.map((ln, i) => {
      const li = h("li");
      const t = pod.audio ? pod.audio.offsets[i] || 0 : null;
      li.append(h("b", null, t == null ? "" : `${Math.floor(t / 60)}:${String(Math.floor(t % 60)).padStart(2, "0")}`),
        h("span", null, ln.text));
      li.onclick = () => podSeek(i);
      return li;
    }));
  } else if (!loading) list.replaceChildren(h("li", "muted", "還沒有講解稿。"));
  const a = pod && pod.audio;
  au.hidden = !a;
  if (a && au.dataset.url !== a.url) { au.src = a.url; au.dataset.url = a.url; }
  if (!a) { au.removeAttribute("src"); delete au.dataset.url; }
  meta.textContent = pod && pod.lines ? ` ${pod.model || ""}${a ? " · " + Math.round(a.seconds / 60) + " 分鐘" : ""}${pod.cut ? " · 論文太長，後段未讀" : ""}` : "";
  if (pod && pod.outdated && !loading && !error) {  // made in an older style (two hosts / the author)
    st.textContent = "這是舊版講稿（雙人對談或作者自述），按 ↻ 改寫成教授上課的版本";
  }
  if (loading) return;
  if (!pod || !pod.lines) btn("產生講解稿", "用目前的翻譯模型把整篇寫成講解稿（1 個請求）", () => podMake(false));
  else {
    if (!a) btn("🔊 產生語音", "念成 mp3（⚙ 設定裡選語音）", podAudio);
    else {
      const dl = h("a", "btn ghost", "⬇ mp3");
      dl.href = a.url + "&download=1"; dl.title = "下載音檔"; act.append(dl);
    }
    btn("↻", "重寫講解稿（用目前的模型）", () => podMake(true));
  }
}

async function openPodcast() {
  if (!doc) return;
  const d = doc;
  $("#podPanel").hidden = false;
  if (pod && pod.docId === d.id) { podShow(); return; }
  if (podCtrl) podCtrl.abort();
  $("#podAudio").pause();
  pod = null; podId = d.id;
  podShow({ loading: "讀取中…" });
  try {
    const p = await api(`/api/docs/${d.id}/podcast`);
    if (podId !== d.id) return;
    pod = p.lines ? { ...p, docId: d.id } : null;
    podShow();
  } catch (e) { podShow({ error: e.message }); }
}

function closePodcast() {
  if (podCtrl) podCtrl.abort();
  $("#podAudio").pause();
  $("#podPanel").hidden = true;
}

async function podStream(url, body, onEvent) {
  if (podCtrl) podCtrl.abort();
  const ctrl = podCtrl = new AbortController();
  try {
    const r = await fetch(url, { method: "POST", signal: ctrl.signal, headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}) });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    for await (const ev of sseEvents(r)) if (onEvent(ev) === false) return;
    throw new Error("伺服器沒有回傳結果");
  } catch (e) {
    if (e.name !== "AbortError") podShow({ error: e.message });
  } finally {
    if (podCtrl === ctrl) podCtrl = null;
  }
}

async function podMake(force) {
  const id = podId;
  if (!id) return;
  let text = "";
  $("#podAudio").pause();
  podShow({ loading: "寫講解稿中…（整篇一個請求，約 1–3 分鐘）", text: " " });
  await podStream(`/api/docs/${id}/podcast`, { force }, (ev) => {
    if (podId !== id) return false;
    if (ev.reset) text = "";
    else if (ev.t) { text += ev.t; podShow({ loading: `寫講解稿中…（${text.length} 字）`, text }); }
    else if (ev.error) { podShow({ error: ev.error }); return false; }
    else if (ev.done) { pod = { ...ev, docId: id }; podShow(); podAudio(); return false; }
  });
}

async function podAudio() {
  const id = podId;
  if (!id || !pod || !pod.lines) return;
  podShow({ loading: "語音合成中…" });
  await podStream(`/api/docs/${id}/podcast/audio`, {}, (ev) => {
    if (podId !== id) return false;
    if (ev.progress) podShow({ loading: `語音合成中… ${ev.progress} / ${ev.total}` });
    else if (ev.error) { podShow({ error: ev.error }); return false; }
    else if (ev.done) { pod = { ...ev, docId: id }; podShow(); return false; }
  });
}

function podSeek(i) {
  const a = pod && pod.audio, au = $("#podAudio");
  if (!a) return;
  au.currentTime = a.offsets[i] || 0;
  au.play();
}

$("#podAudio").addEventListener("timeupdate", () => {
  const a = pod && pod.audio;
  if (!a) return;
  const t = $("#podAudio").currentTime;
  let i = 0;
  while (i + 1 < a.offsets.length && a.offsets[i + 1] <= t) i++;
  const list = $("#podPanel .pod-lines");
  const cur = list.querySelector("li.now");
  if (cur === list.children[i]) return;
  if (cur) cur.classList.remove("now");
  const li = list.children[i];
  if (li) { li.classList.add("now"); li.scrollIntoView({ block: "nearest", behavior: "smooth" }); }
});

// 📋 摘要 in the bar: in 原版面 / 對照 (the PDF covers the reader) the card itself moves into a dialog and
// back when it closes, so a summary still being written keeps streaming into it; otherwise it scrolls up
function openSummary() {
  const card = $("#summaryCard");
  if (!doc || !card) return;
  card.open = true;
  if (document.documentElement.classList.contains("pdf-mode")) {
    $("#sumSlot").append(card);
    $("#sumView").showModal();
  } else {
    card.scrollIntoView({ behavior: "smooth", block: "start" });
  }
}

function closeSummaryView() {
  const card = $("#sumSlot").querySelector("#summaryCard");
  if (card) $("#paper").prepend(card);
  if ($("#sumView").open) $("#sumView").close();
}

// The few Markdown pieces a summary uses: # / ## headings, - and 1. lists, | tables, **bold**, `code`,
// [links](https://…), and LaTeX math ($…$, $$…$$, \(…\), \[…\]) drawn as MathML by Temml
// (static/vendor/temml). Math is taken out first (a "|" in it must not split a table row, a "*" not make
// bold) and put back last; the rest is escaped, and only http(s) links become <a>.
const MATH_TOKEN = /\u0001(\d+)\u0001/g;
const DISPLAY_MATH = /\$\$([\s\S]+?)\$\$|\\\[([\s\S]+?)\\\]/g;
// $x$ but not "$5 and $10": no space just inside the dollars, no digit / letter right after the closing one
const INLINE_MATH = /\\\((.+?)\\\)|(?<![\\$\w])\$(?!\s)((?:\\.|[^$\\\n])+?)(?<!\s)\$(?![\w$])/g;

function texToMathML(tex, display) {
  if (!window.temml) return `<code>${mdInline(tex)}</code>`;
  try {
    return temml.renderToString(tex.trim(), { displayMode: display, throwOnError: true, annotate: true });
  } catch { return `<code>${mdInline(tex)}</code>`; }
}

function takeMath(md, maths) {
  const keep = (tex, display) => { maths.push(texToMathML(tex, display)); return `\u0001${maths.length - 1}\u0001`; };
  return md
    .replace(DISPLAY_MATH, (_, a, b) => "\n" + keep(a ?? b, true) + "\n")
    .replace(INLINE_MATH, (_, a, b) => keep(a ?? b, false));
}

function mdInline(t) {
  t = t.replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  return t
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>")
    .replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>')
    .replace(/(^|[\s（(：])(https?:\/\/[^\s<)）]+)/g, '$1<a href="$2" target="_blank" rel="noopener">$2</a>');
}

function mdToHtml(md) {
  const maths = [];
  md = takeMath(md.replace(/^<!--.*?-->\s*/s, ""), maths);
  const out = [];
  let list = null, table = null;
  const close = () => {
    if (list) { out.push(`</${list}>`); list = null; }
    if (table) { out.push("</table>"); table = null; }
  };
  for (const raw of md.split("\n")) {
    const line = raw.trimEnd();
    let m;
    if (/^\s*\|/.test(line)) {
      if (/^\s*\|[\s:|-]+\|\s*$/.test(line)) continue;  // the |---|---| row
      if (!table) { close(); out.push("<table>"); table = "head"; }
      const cells = line.trim().replace(/^\||\|$/g, "").split("|").map((c) => mdInline(c.trim()));
      const tag = table === "head" ? "th" : "td";
      out.push("<tr>" + cells.map((c) => `<${tag}>${c}</${tag}>`).join("") + "</tr>");
      table = "body";
      continue;
    }
    if (table) close();
    // a $$…$$ line after a list item belongs to that item (else "2." would restart the list at 1.)
    if (list && /^\s*\u0001\d+\u0001\s*$/.test(line) && out[out.length - 1].endsWith("</li>")) {
      out[out.length - 1] = out[out.length - 1].slice(0, -5) + line.trim() + "</li>";
      continue;
    }
    if (list && !line.trim()) continue;  // a blank line inside a list (around a formula) doesn't end it
    if ((m = line.match(/^(#{1,3})\s+(.*)/))) {
      close();
      const n = Math.min(2, m[1].length);
      out.push(`<h${n}>${mdInline(m[2])}</h${n}>`);
    } else if ((m = line.match(/^\s*[-*]\s+(.*)/))) {
      if (list !== "ul") { close(); out.push("<ul>"); list = "ul"; }
      out.push(`<li>${mdInline(m[1])}</li>`);
    } else if ((m = line.match(/^\s*\d+[.)]\s+(.*)/))) {
      if (list !== "ol") { close(); out.push("<ol>"); list = "ol"; }
      out.push(`<li>${mdInline(m[1])}</li>`);
    } else if (!line.trim()) close();
    else { close(); out.push(`<p>${mdInline(line)}</p>`); }
  }
  close();
  return out.join("").replace(MATH_TOKEN, (_, i) => maths[+i]);
}

// ------------------------------------------------------------------ 原文截圖
// The paragraph cut out of the PDF, large: for formula-heavy text the original layout is the reference.
// A paragraph continued in another column / page has one piece per part, shown top to bottom.
const SRC_SCALE = 2.3;  // px per PDF point: a 250 pt column shows ~590 px wide

// The whole passage a paragraph belongs to: display equations cut one sentence into "text / equation /
// text" blocks, so the popup walks to the neighbours that the sentence runs on into. linked(a, b) says
// whether block a (just before b) and b are parts of one passage.
const SENTENCE_END = /[.?!]["'”’)]*$/;
const CONTINUES = /^\s*([a-z]|(where|which|with|and|or|for|then|i\.e\.|e\.g\.)\b)/;
const isText = (x) => x && !x.hidden && x.kind === "paragraph" && x.parts && x.parts.length;
const isEq = (x) => x && !x.hidden && x.kind === "equation" && x.box;
function linked(a, b) {
  if (!(isText(a) || isEq(a)) || !(isText(b) || isEq(b))) return false;
  if (isEq(a) && isEq(b)) return true;  // equations stacked one after another
  if (isText(a) && isEq(b)) return !SENTENCE_END.test(a.text.trim());  // "… has the form:" / "… we get"
  if (isEq(a) && isText(b)) return CONTINUES.test(b.text);  // "where …" (a capital starts a new sentence)
  return !/[.?!:]["'”’)]*$/.test(a.text.trim()) && CONTINUES.test(b.text);  // a sentence split some other way
}
function passage(b, reach = 8) {
  let lo = b.id, hi = b.id;
  while (b.id - lo < reach && lo > 0 && linked(doc.blocks[lo - 1], doc.blocks[lo])) lo--;
  while (hi - b.id < reach && hi + 1 < doc.blocks.length && linked(doc.blocks[hi], doc.blocks[hi + 1])) hi++;
  return doc.blocks.slice(lo, hi + 1);
}
// The page areas to show: the passage's pieces in reading order, joined while they stay in one column of
// one page (so whatever sits between them in the PDF, e.g. an inline formula cut out, is in the picture)
function passageRects(blocks) {
  const rects = [];
  for (const x of blocks) {
    for (const p of x.parts || [x.box]) {
      const [pg, x0, y0, x1, y1] = p, r = rects[rects.length - 1];
      const overlap = r && Math.min(r[3], x1) - Math.max(r[1], x0);
      if (r && r[0] === pg && overlap > 0 && y0 - r[4] < 30 && y1 > r[2]) {
        r[1] = Math.min(r[1], x0); r[2] = Math.min(r[2], y0); r[3] = Math.max(r[3], x1); r[4] = Math.max(r[4], y1);
      } else rects.push([pg, x0, y0, x1, y1]);
    }
  }
  return rects;
}
function showSource(b) {
  const body = $("#srcBody");
  body.replaceChildren();
  const blocks = passage(b), rects = passageRects(blocks);
  const pages = [...new Set(rects.map((r) => r[0] + 1))];
  $("#srcWhere").textContent = `　第 ${pages.join("–")} 頁`;
  rects.forEach((r, k) => {
    if (k && r[0] !== rects[k - 1][0]) body.append(h("div", "src-page", `第 ${r[0] + 1} 頁`));
    const [pg, x0, y0, x1, y1] = r.map((v, i) => (i ? Math.round(v * 10) / 10 : v));
    const img = h("img");
    img.src = `/api/docs/${doc.id}/clip/${pg}?x0=${x0}&y0=${y0}&x1=${x1}&y1=${y1}`;
    img.alt = "原文截圖";
    img.style.width = `min(100%, ${Math.round((x1 - x0 + 8) * SRC_SCALE)}px)`;
    body.append(img);
  });
  // the translations of the passage's paragraphs, the clicked one marked, for comparison
  const trText = $("#srcTr");
  trText.replaceChildren();
  for (const x of blocks) {
    const tr = els.get(x.id);
    if (!tr || !tr.textContent.trim() || tr.classList.contains("pending")) continue;
    const p = h("p", x.id === b.id && blocks.length > 1 ? "src-here" : "");
    for (const n of tr.childNodes) p.append(n.cloneNode(true));
    trText.append(p);
  }
  trText.hidden = !trText.childElementCount;
  $("#srcView").showModal();
}
// ------------------------------------------------------------------ 點圖放大
// The figure fitted to the window; a click on it zooms to 2.5x around the clicked point (scroll / drag to
// look around), another click fits it again. The reader's crop shows at once, then a sharper render of the
// same area from the PDF replaces it.
const ZOOM = 2.5;
function showZoom(b, shown) {
  const img = $("#zoomImg"), body = $("#zoomBody");
  const [, x0, y0, x1, y1] = b.box;
  zoomAspect = (y1 - y0) / Math.max(x1 - x0, 1);
  img.src = shown.src;
  img.alt = b.text || b.kind;
  $("#zoomTitle").textContent = (b.kind === "table" ? "表格" : "圖片") + `　第 ${b.box[0] + 1} 頁`;
  const sharp = new Image();
  sharp.onload = () => { if ($("#zoomView").open && img.alt === (b.text || b.kind)) img.src = sharp.src; };
  sharp.src = `/api/docs/${doc.id}/zoom/${b.id}?r=${doc.rev || 0}&e=${b.edited ? b.img : ""}`;
  $("#zoomView").showModal();
  fitZoom();
}
let zoomAspect = 1;
function fitZoom() {  // as large as the window allows, whatever the size of the image file behind it
  const img = $("#zoomImg"), body = $("#zoomBody");
  img.classList.remove("big");
  img.style.width = `${Math.floor(Math.min(body.clientWidth - 32, (body.clientHeight - 32) / zoomAspect))}px`;
  body.scrollTo(0, 0);
}
$("#zoomImg").onclick = (e) => {
  const img = e.currentTarget, body = $("#zoomBody");
  if (img.classList.contains("big")) { fitZoom(); return; }  // back to fitting the window
  const r = img.getBoundingClientRect();
  const fx = (e.clientX - r.left) / r.width, fy = (e.clientY - r.top) / r.height;  // keep this point under the mouse
  img.classList.add("big");
  img.style.width = `${Math.round(r.width * ZOOM)}px`;
  const nr = img.getBoundingClientRect();
  body.scrollLeft += nr.left + fx * nr.width - e.clientX;
  body.scrollTop += nr.top + fy * nr.height - e.clientY;
};
$("#zoomClose").onclick = () => $("#zoomView").close();
addEventListener("resize", () => { if ($("#zoomView").open) fitZoom(); });
$("#zoomView").addEventListener("click", (e) => { if (e.target === $("#zoomView")) $("#zoomView").close(); });

$("#srcClose").onclick = () => $("#srcView").close();
$("#srcView").addEventListener("click", (e) => { if (e.target === $("#srcView")) $("#srcView").close(); });  // backdrop

// ------------------------------------------------------------------ translation queue
function onIntersect(entries) {
  for (const e of entries) {
    const id = +e.target.dataset.id;
    if (e.isIntersecting) near.add(id); else near.delete(id);
  }
  pump();
}

const READ_AHEAD = 8;  // translatable blocks to prepare below the viewport while the GPU is idle

function nextId() {
  // visible paragraphs first (top to bottom), then a few ahead of the reader,
  // then everything else if "全部翻譯" is on
  let best = null;
  for (const id of near) if (pending.has(id) && !running.has(id) && (best === null || id < best)) best = id;
  if (best === null && near.size) {
    const edge = Math.max(...near);
    let n = 0;
    for (const id of els.keys()) {  // insertion order == document order
      if (id <= edge) continue;
      if (++n > READ_AHEAD) break;
      if (pending.has(id) && !running.has(id)) { best = id; break; }
    }
  }
  if (best === null && translateAll)
    for (const id of pending) if (!running.has(id) && (best === null || id < best)) best = id;
  return best;
}

// ↻ 整篇重翻: every paragraph asks the model again, cached or not. The old translation stays on screen
// (marked "…") until its new one arrives; paragraphs on screen go first, as for a new paper
const forced = new Set();
function retranslateDoc() {
  if (!doc) return;
  if (!confirm(`整篇 ${els.size} 段重新翻譯？
舊譯文會先留在畫面上，翻好一段換一段（畫面上的段落優先）。`)) return;
  for (const [id, tr] of els) {
    if (running.has(id)) continue;
    forced.add(id);
    pending.add(id);
    tr.classList.add("pending");
    observer.observe(tr.closest(".blk"));
  }
  translateAll = true;
  pump();
}

// ⟲ 重新解析: parse the PDF again with the current parser (paragraphs cut wrong, 對照 missing parts).
// Block ids change, so translations in flight are stopped first; the server carries finished ones over
// (tr_migrate) and the paper is opened again on the new blocks.
async function reparseDoc() {
  if (!doc) return;
  if (!confirm(`重新解析「${doc.title}」？
用目前的解析程式重切段落、圖片和公式；已翻好的譯文會搬過去，不用重翻。`)) return;
  const id = doc.id, name = doc.title;
  for (const c of running.values()) c.abort();
  running.clear(); pending.clear(); translateAll = false;
  $("#reparseBtn").disabled = true;
  try {
    await withProgress(name, (job) => api(`/api/docs/${id}/reparse?job=${job}`, { method: "POST" }));
    toast("重新解析完成");
  } catch (e) { toast("重新解析失敗：" + e.message); }
  finally { $("#reparseBtn").disabled = false; }
  await openDoc(id);
}

function pump() {
  const limit = Math.max(1, +cfg.concurrency || 2);
  const size = Math.max(1, +cfg.batch_size || 1);
  // requests in flight: a batch shares one AbortController among its paragraphs
  while (new Set(running.values()).size < limit) {
    const id = nextId();
    if (id === null) break;
    if (size > 1) startBatch(batchFrom(id, size));
    else startTranslate(id, forced.delete(id));  // (delete: true when ↻ 整篇重翻 queued it)
  }
  updateProgress();
}

// characters per batch, 600 a paragraph of the batch size: 10 -> 6000, which keeps one request inside Groq's
// 8K tokens a minute; 40 -> 24000 for Gemini (bench of 40 paragraphs: 20 and 40 per batch as good as 10)
const BATCH_CHARS_PER_ITEM = 600;

// `first` and the pending paragraphs right after it in document order, up to `size` / the character cap.
// A heading takes every pending heading of the paper with it: the server translates them in one request
// of their own (translator.HEADING_BATCH_HINT), so paragraph batches leave headings out.
const isHeading = (id) => doc.blocks[id].kind === "heading";
function batchFrom(first, size) {
  if (isHeading(first))
    return [first, ...[...els.keys()].filter((id) => id !== first && isHeading(id) && pending.has(id) && !running.has(id))];
  const ids = [first];
  let chars = doc.blocks[first].text.length, seen = false;
  for (const id of els.keys()) {
    if (id === first) { seen = true; continue; }
    if (!seen || !pending.has(id) || running.has(id) || isHeading(id)) continue;
    chars += doc.blocks[id].text.length;
    if (ids.length >= size || chars > size * BATCH_CHARS_PER_ITEM) break;
    ids.push(id);
  }
  return ids;
}

// one SSE event of /api/translate (st: that paragraph's text so far); throws on an error event
function applyEvent(id, ev, st) {
  const tr = els.get(id);
  if (!tr) return;
  if (ev.error) throw new Error(ev.error);
  if (ev.reset) { st.text = ""; tr.textContent = ""; }  // server retries when formula tokens were lost
  if (ev.t) { st.text += ev.t; fillRich(tr, st.text, doc.blocks[id]); }
  if (ev.done) setDone(id, ev.text || st.text);
}

async function* sseEvents(r) {
  const reader = r.body.getReader();
  const dec = new TextDecoder();
  let buf = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) return;
    buf += dec.decode(value, { stream: true });
    let i;
    while ((i = buf.indexOf("\n\n")) >= 0) {
      const line = buf.slice(0, i); buf = buf.slice(i + 2);
      if (line.startsWith("data:")) yield JSON.parse(line.slice(5));
    }
  }
}

function showFailure(id, msg) {
  const tr = els.get(id);
  if (!tr) return;
  tr.className = "tr error";
  tr.textContent = "翻譯失敗：" + msg + "（點 ↻ 重試）";
  pending.delete(id);  // don't hammer a broken server; user retries manually
}

// several paragraphs in one request (⚙ 每次請求合併段落數): /api/translate_batch tags each event with its id
async function startBatch(ids) {
  if (!doc) return;
  const ctrl = new AbortController();
  const force = ids.filter((id) => forced.delete(id));
  const st = new Map(ids.map((id) => [id, { text: "" }]));
  for (const id of ids) {
    running.set(id, ctrl);
    pending.add(id);
    const tr = els.get(id);
    tr.className = "tr loading";
    if (!force.includes(id)) tr.textContent = "";
  }
  updateProgress();
  const docId = doc.id;
  const open = new Set(ids);
  try {
    const r = await fetch("/api/translate_batch", {
      method: "POST", signal: ctrl.signal, headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ doc_id: docId, block_ids: ids, force }),
    });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    for await (const ev of sseEvents(r)) {
      if (!open.has(ev.id)) continue;
      try { applyEvent(ev.id, ev, st.get(ev.id)); } catch (e) {
        open.delete(ev.id);
        if (doc && doc.id === docId) showFailure(ev.id, e.message);
        continue;
      }
      if (ev.done) open.delete(ev.id);
    }
    if (open.size) throw new Error("伺服器沒有回傳這段");
  } catch (e) {
    if (e.name === "AbortError") return;
    if (doc && doc.id === docId) {
      for (const id of open) showFailure(id, e.message);
      if (/ConnectError|ConnectTimeout|502/.test(e.message)) toast("連不到 LLM 伺服器，請到 ⚙ 設定檢查 Base URL");
    }
  } finally {
    for (const id of ids) if (running.get(id) === ctrl) running.delete(id);
    if (doc && doc.id === docId) pump();
  }
}

function setDone(id, text) {
  const tr = els.get(id);
  if (!tr) return;
  tr.className = "tr";
  fillRich(tr, text, doc.blocks[id]);
  tr.closest(".blk").classList.add("has-tr");
  pending.delete(id);
}

async function startTranslate(id, force = false) {
  if (!doc) return;
  if (running.has(id)) { if (!force) return; running.get(id).abort(); }
  const tr = els.get(id);
  const ctrl = new AbortController();
  running.set(id, ctrl);
  pending.add(id);
  tr.className = "tr loading";
  tr.textContent = "";
  updateProgress();
  const docId = doc.id;
  try {
    const r = await fetch("/api/translate", {
      method: "POST", signal: ctrl.signal, headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ doc_id: docId, block_id: id, force }),
    });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    const st = { text: "" };
    for await (const ev of sseEvents(r)) applyEvent(id, ev, st);
  } catch (e) {
    if (e.name === "AbortError") return;
    if (doc && doc.id === docId) {
      showFailure(id, e.message);
      if (/ConnectError|ConnectTimeout|502/.test(e.message)) toast("連不到 LLM 伺服器，請到 ⚙ 設定檢查 Base URL");
    }
  } finally {
    if (running.get(id) === ctrl) running.delete(id);
    if (doc && doc.id === docId) pump();
  }
}

let lastBarText = 0;
function updateProgress() {
  const p = $("#progress");
  if (!doc) { p.textContent = ""; return; }
  const total = els.size, left = pending.size;
  p.textContent = left ? `已翻譯 ${total - left}/${total}${running.size ? "　翻譯中…" : ""}` : `全部 ${total} 段已翻譯`;
  $("#allBtn").textContent = !left ? "全部翻譯" : translateAll ? "暫停" : "繼續翻譯全部";
  $("#allBtn").disabled = !left;
  const width = p.textContent.length + $("#allBtn").textContent.length;
  if (width !== lastBarText) { lastBarText = width; queueFit(); }  // longer words may no longer fit
  refreshPdfWhenTranslated(left);
}

// Called after every progress change with the number of paragraphs still untranslated. While 原版面 /
// 對照 is open (PDF_MODES[store.get("mode")] && doc), showPdfView() regenerates the PDF from the newest
// translations (~2 s, then the frame reloads at page 1). Today it only happens when the user clicks again.
// Refresh once, at the moment the last paragraph arrives: one rebuild instead of interrupting
// the reader after every paragraph. Opening another paper resets lastLeft (render -> 0 or the new count).
let lastLeft = null;
function refreshPdfWhenTranslated(left) {
  const finished = lastLeft > 0 && left === 0;
  lastLeft = doc ? left : null;
  if (!pdfLayout()) return;
  if (finished) showPdfView();
  else updatePdfBar();  // the count and the download lock follow the translation as it goes
}

// ------------------------------------------------------------------ settings
// reader fonts: Latin first so English keeps a Latin face, then the Chinese font (loaded on demand)
const FONTS = {
  "noto-sans":  { css: '"Segoe UI", "Noto Sans TC", sans-serif', gf: "Noto+Sans+TC:wght@400;500;700" },
  "noto-serif": { css: 'Georgia, "Noto Serif TC", serif', gf: "Noto+Serif+TC:wght@400;600;700" },
  "wenkai":     { css: '"LXGW WenKai TC", "Segoe UI", sans-serif', gf: "LXGW+WenKai+TC:wght@400;700" },
  "jhenghei":   { css: '"Segoe UI", "Microsoft JhengHei", sans-serif', gf: null },
};
function applyFont(name) {
  const f = FONTS[name] || FONTS["noto-sans"];
  if (f.gf && !document.querySelector(`link[data-font="${name}"]`)) {
    const l = document.createElement("link");
    l.rel = "stylesheet"; l.dataset.font = name;
    l.href = `https://fonts.googleapis.com/css2?family=${f.gf}&display=swap`;
    document.head.append(l);
  }
  document.documentElement.style.setProperty("--font-read", f.css);
}
async function loadConfig() { cfg = await api("/api/config"); applyFont(cfg.cjk_font); renderProfiles(); }

function fillSettings() {
  const f = $("#settingsForm");
  for (const [k, v] of Object.entries(cfg)) {
    const el = f.elements[k];
    if (!el) continue;
    if (el.type === "checkbox") el.checked = !!v;
    else el.value = k === "extra_body" && v && typeof v === "object" ? JSON.stringify(v) : v ?? "";
  }
  fillProfileSel();
  $("#testMsg").textContent = "";
  renderProviders();
  resetModelCheck();
  providersReady.then(loadModels);
}

// ------------------------------------------------------------------ service (provider) menu
// static/providers.json: name, Base URL, what its free tier is like, where to get a key. Picking one fills the
// URL; the model menu displays the text models that passed a translation probe.
let providers = [];
const providersReady = fetch("providers.json").then((r) => r.json()).then((d) => { providers = d.providers; })
  .catch(() => {});

const trimUrl = (u) => (u || "").trim().replace(/\/+$/, "");
const providerOf = (url) => providers.find((p) => p.base_url && trimUrl(p.base_url) === trimUrl(url))
  || providers.find((p) => p.id === "custom");

function showProvider(p) {
  $("#sshRow").hidden = !p?.ssh;
  $("#baseUrlRow").hidden = !!p && p.id !== "custom";
  const local = p && p.id.startsWith("ollama");
  $("#keyRow").hidden = !!local;
  const hint = $("#providerHint");
  hint.replaceChildren(p ? p.free : "");
  const kh = $("#keyHint");
  if (p?.key_url) {
    const a = Object.assign(document.createElement("a"), { href: p.key_url, target: "_blank", rel: "noopener",
                                                          textContent: "到這裡申請 API Key" });
    kh.replaceChildren(a, "（自己貼上；只存在這台電腦的 data/config.json）");
  } else kh.textContent = "本機模型通常留空";
}

async function renderProviders() {
  await providersReady;
  const sel = $("#providerSel"), url = $("#settingsForm").elements.base_url.value;
  sel.replaceChildren(...providers.map((p) => Object.assign(h("option"), { value: p.id, textContent: p.name })));
  const p = providerOf(url);
  sel.value = p ? p.id : "";
  showProvider(p);
}

$("#providerSel").onchange = async (e) => {
  const p = providers.find((x) => x.id === e.target.value), f = $("#settingsForm");
  if (p.id !== "custom") {
    const url = trimUrl(p.base_url);
    if (trimUrl(f.elements.base_url.value) === url) {
      showProvider(p);
      return;
    }
    if (Object.hasOwn(cfg.profiles, f.elements.profile.value)) {
      const same = Object.keys(cfg.profiles).find((n) => trimUrl(cfg.profiles[n].base_url) === url);
      if (same) {
        await useProfile(same);
        fillSettings();
        return;
      }
      draftProfile(availableProfileName(p.name.replace(/（.*）/, "")));
    }
    f.elements.api_key.value = "";
  }
  showProvider(p);
  if (p.id === "custom") { f.elements.base_url.focus(); return; }
  f.elements.base_url.value = p.base_url;
  f.elements.model.value = "";
  f.elements.fallback_models.value = "";  // another service's model names
  resetModelCheck();
  await loadModels();
};

// ------------------------------------------------------------------ model menu
// Only the models that translated a test sentence with this key, fastest first (a service without a key,
// such as Ollama: all its text models). A key never checked before is checked by itself; 重新檢查 does it again.
const CUSTOM = "__custom__";
let modelSeq = 0;  // a newer load / check makes the answer of an older one stale
let checkedKey = null;  // the service + key the menu shows: pasting the same key again checks nothing
const short = (m) => m.replace(/^models\//, "");
const keyId = () => {
  const f = $("#settingsForm").elements;
  return trimUrl(f.base_url.value) + "|" + f.api_key.value.trim();
};
const needsKey = () => {
  const f = $("#settingsForm").elements;
  return !!providerOf(f.base_url.value)?.key_url && !f.api_key.value.trim();
};
const postJSON = (path, body) => api(path, {
  method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
});

function renderModelSel(models = [], secs = {}) {
  const sel = $("#modelSel"), f = $("#settingsForm").elements, cur = f.model.value;
  const custom = providerOf(f.base_url.value)?.id === "custom";
  const opts = models.map((m) => Object.assign(h("option"), {
    value: m, textContent: short(m) + (secs[m] != null ? `　${secs[m]} 秒` : ""),
  }));
  if (!models.length && !custom)
    opts.push(Object.assign(h("option"), {
      value: "", disabled: true, textContent: $("#testBtn").disabled ? "檢查中…" : "還沒有可用的模型" }));
  if (custom) opts.push(Object.assign(h("option"), { value: CUSTOM, textContent: "自行輸入…" }));
  sel.replaceChildren(...opts);
  const same = models.find((m) => short(m) === short(cur));
  sel.value = same || (custom && cur ? CUSTOM : models[0] || (custom ? CUSTOM : ""));
  if (sel.value && sel.value !== CUSTOM) f.model.value = sel.value;  // the saved model failed: the fastest one
  f.model.hidden = sel.value !== CUSTOM;
}

function resetModelCheck() {
  ++modelSeq;
  checkedKey = null;
  $("#testBtn").disabled = false;
  $("#testMsg").textContent = "";
  renderModelSel();
}

// the menu as last checked for this key; a key not checked yet is checked now
async function loadModels() {
  const msg = $("#testMsg"), data = settingsPayload();
  if (!data) return;
  if (needsKey()) { renderModelSel(); msg.className = ""; msg.textContent = "貼上 API Key 後會自動檢查能用的模型"; return; }
  const seq = ++modelSeq, id = keyId();
  checkedKey = id;  // (the menu is this key's from now on, even when its check fails)
  try {
    const r = await postJSON("/api/models", { settings: data });
    if (seq !== modelSeq || id !== keyId()) return;  // another profile / key is in the form by now
    renderModelSel(r.models, r.secs);
    if (!r.checked) await checkModels();
  } catch (e) {
    if (seq === modelSeq && id === keyId()) { msg.className = "bad"; msg.textContent = e.message; }
  }
}

async function checkModels() {
  const msg = $("#testMsg"), btn = $("#testBtn"), data = settingsPayload();
  if (!data) return;
  if (needsKey()) { msg.className = "bad"; msg.textContent = "先貼上 API Key"; return; }
  const seq = ++modelSeq, id = keyId();
  checkedKey = id;
  btn.disabled = true;
  if (!$("#modelSel").value) renderModelSel();  // (a key with a menu keeps it while it is checked again)
  msg.className = "";
  msg.textContent = data.api_key ? "檢查這把 Key 能用哪些模型（每個模型試翻一句，約一分鐘）…" : "讀取模型清單…";
  try {
    const r = await postJSON("/api/models/check", { settings: data });
    if (seq !== modelSeq || id !== keyId()) return;
    renderModelSel(r.models, r.secs);
    msg.className = r.models.length ? "ok" : "bad";
    msg.textContent = !r.models.length ? `沒有可用的模型：${(r.errors || []).join("、") || "清單是空的"}`
      : r.tested ? `✓ ${r.models.length} / ${r.tested} 個模型可以用（最快的在最上面）` : `${r.models.length} 個模型`;
  } catch (e) {
    if (seq === modelSeq && id === keyId()) { msg.className = "bad"; msg.textContent = e.message; }
  } finally {
    if (seq === modelSeq) btn.disabled = false;
  }
}

$("#modelSel").onchange = (e) => {
  const input = $("#settingsForm").elements.model, v = e.target.value;
  input.hidden = v !== CUSTOM;
  if (v === CUSTOM) { input.value = ""; input.focus(); return; }
  input.value = v;
};

// a new key: check it (paste, or typed and left)
const keyChanged = () => { if (keyId() !== checkedKey) loadModels(); };
$("#apiKey").addEventListener("change", keyChanged);
$("#apiKey").addEventListener("paste", () => setTimeout(keyChanged, 0));
$("#settingsForm").elements.base_url.addEventListener("input", resetModelCheck);

function fillProfileSel() {
  const sel = $("#profileSel");
  sel.replaceChildren(...Object.keys(cfg.profiles || {}).map((n) => Object.assign(h("option"), { value: n, textContent: n })));
  sel.value = cfg.profile;
  $("#settingsForm").elements.profile.value = cfg.profile;
  $("#profileDel").disabled = sel.options.length < 2;
}

function openSettings() {
  fillSettings();
  $("#settings").showModal();
}

// ------------------------------------------------------------------ translation service profiles
// 🤖 in the bar: switch between saved services (lab Ollama, Gemini …) without retyping URL / key / model.
// Translations already made stay on screen (the cache's "latest" table is per text, not per model);
// paragraphs still to translate go to the newly chosen service.
function renderProfiles() {
  const names = Object.keys(cfg.profiles || {});
  $("#profileMenu").hidden = names.length < 2;
  $("#profileLbl").textContent = " " + (cfg.profile || "");
  $("#profileList").replaceChildren(...names.map((n) => {
    const a = h("a", n === cfg.profile ? "on" : "");
    a.textContent = n;
    a.onclick = () => { $("#profileMenu").open = false; useProfile(n); };
    return a;
  }));
}

async function useProfile(name) {
  if (name === cfg.profile) return;
  cfg = await api("/api/profile/use", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name }),
  });
  renderProfiles();
  toast(`翻譯服務：${name}（${cfg.model}）`);
  pump();  // a larger batch size / concurrency applies right away
}

$("#profileSel").onchange = async (e) => {
  const name = e.target.value;
  if (!Object.hasOwn(cfg.profiles, name)) {  // a new one not saved yet: the form keeps what it shows
    $("#settingsForm").elements.profile.value = name;
    return;
  }
  await useProfile(name);
  fillSettings();  // (edits not saved yet in the form are dropped, as when switching pages)
};

function availableProfileName(base, numbered = false) {
  let name = base.slice(0, 40);
  if (!numbered && !Object.hasOwn(cfg.profiles, name)) return name;
  let number = 2;
  do {
    const suffix = ` ${number++}`;
    name = base.slice(0, 40 - suffix.length) + suffix;
  } while (Object.hasOwn(cfg.profiles, name));
  return name;
}

function draftProfile(name) {
  fillProfileSel();
  const sel = $("#profileSel");
  sel.append(Object.assign(h("option"), { value: name, textContent: name + "（未儲存）" }));
  sel.value = name;
  $("#settingsForm").elements.profile.value = name;
  $("#profileDel").disabled = false;
  $("#testMsg").textContent = "";
}

function nameNewProfile(suggestion = "") {
  const name = (prompt("新設定檔名稱（例如 Gemini 工作、Gemini 個人）", suggestion) || "").trim().slice(0, 40).trimEnd();
  if (!name) return false;
  if (Object.hasOwn(cfg.profiles, name)) { toast("已經有這個名稱"); return false; }
  draftProfile(name);
  $("#settingsForm").elements.api_key.value = "";
  resetModelCheck();
  return true;
}

$("#profileNew").onclick = () => {
  if (!nameNewProfile()) return;
  const f = $("#settingsForm");
  toast("先複製了目前的設定：改好 URL、API Key、模型後按「儲存」", 6000);
  (f.elements.base_url.parentElement.hidden ? $("#providerSel") : f.elements.base_url).focus();
};

$("#profileDel").onclick = async () => {
  const name = $("#profileSel").value;
  if (!Object.hasOwn(cfg.profiles, name)) { fillSettings(); return; }  // the unsaved new one: just drop it
  if (!confirm(`刪除設定檔「${name}」？`)) return;
  cfg = await api("/api/profile/delete", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name }),
  });
  renderProfiles();
  fillSettings();
};

function settingsPayload() {
  const f = $("#settingsForm");
  const data = {};
  for (const el of f.elements) {
    if (!el.name) continue;
    data[el.name] = el.type === "checkbox" ? el.checked : el.type === "number" ? +el.value : el.value;
  }
  data.api_key = data.api_key.trim();
  data.base_url = data.base_url.trim();
  if (data.extra_body.trim()) {
    try {
      const extra = JSON.parse(data.extra_body);
      if (!extra || typeof extra !== "object" || Array.isArray(extra)) throw new Error();
    } catch { toast("額外請求參數必須是 JSON 物件"); return; }
  }
  return data;
}

async function saveConfig() {
  const data = settingsPayload();
  if (!data) return;
  if (!data.model.trim()) { toast("先選一個模型"); return; }
  cfg = await api("/api/config", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data),
  });
  applyFont(cfg.cjk_font);
  renderProfiles();
  fillProfileSel();  // a new profile is saved now
  refreshDaily();  // 每日推薦資料夾 may have changed
  if (doc) openDoc(doc.id);  // cache keys depend on model/lang -> reload translations
  return true;
}

// ------------------------------------------------------------------ wiring
// Every export layout can be looked at in the reader before it is downloaded: 原版面 / 對照 are reading
// modes of their own, and the 匯出 PDF menu opens a preview of the layout picked (雙語 / 只有譯文 too).
// The preview is the very PDF the download gives (the server keeps it), generated from the translations
// done so far. Downloading needs every paragraph translated: an export with English holes is not wanted.
const EXPORTS = {
  reader: "雙語（同網頁排版）", reader_tr: "只有譯文（同網頁排版）",
  translated: "中文版（保留論文原版面）", dual: "左右對照（原文｜中文原版面）",
};
const PDF_MODES = { layout: "translated", dual: "dual" };  // reading mode -> export layout
let preview = null;  // export layout opened from the 匯出 PDF menu (not a reading mode: not remembered)

function pdfLayout() { return preview || PDF_MODES[store.get("mode", "bi")] || null; }

// translatable paragraphs without a translation: still queued, being translated, or failed
function untranslated() {
  return [...els.values()].filter((tr) => !tr.closest(".blk").classList.contains("has-tr")).length;
}

function updatePdfBar() {
  const layout = pdfLayout();
  if (!layout || !doc) return;
  const left = untranslated(), dl = $("#pdfDownload"), note = $("#pdfNote");
  dl.disabled = left > 0;
  dl.title = left ? "全部翻譯完才能匯出" : "";
  $("#pdfAllBtn").hidden = !left;
  $("#pdfAllBtn").textContent = translateAll && running.size ? "翻譯中…" : "全部翻譯";
  if (note.dataset.state === "busy" || note.dataset.state === "error") return;
  note.className = left ? "warn" : "";
  note.textContent = left ? `還有 ${left} 段沒翻譯，翻完才能下載（預覽中先顯示英文）` : "";
}

function showPdfView() {
  const layout = pdfLayout();
  const on = !!(layout && doc);
  // the reader stays laid out underneath (hidden, not removed): its scroll position and the
  // on-screen-first translation queue keep working, and switching back is instant
  document.documentElement.classList.toggle("pdf-mode", on);
  $("#pdfView").hidden = !on;
  // leaving keeps the frame's PDF (hidden): coming back to the same view shows it at once, and at the
  // page it was left on when the server says no translation changed meanwhile (X-Export-Sig)
  if (!on) { pdfSeq++; return; }
  const url = `/api/docs/${doc.id}/export?mode=${layout}&inline=1`, note = $("#pdfNote"), frame = $("#pdfFrame");
  const seq = ++pdfSeq;
  $("#pdfTitle").textContent = (preview ? "匯出預覽：" : "") + EXPORTS[layout];
  $("#pdfClose").hidden = !preview;  // 原版面 / 對照 are left with the reading-mode buttons
  const same = (frame.getAttribute("src") || "").startsWith(url + "&");
  if (!same) { frame.removeAttribute("src"); delete frame.dataset.sig; }
  note.dataset.state = "busy"; note.className = "";
  note.textContent = same ? "更新 PDF 中…（先顯示上次的版本）" : "產生 PDF 中…";
  $("#pdfDownload").disabled = true;
  // the PDF viewer fires "load" before the server has answered, so make the PDF first (the server keeps
  // it), then point the frame at the same URL: it gets the kept copy at once, with the paper's file name
  fetch(url).then((r) => {
    if (!r.ok) throw new Error(r.status);
    if (seq !== pdfSeq) return;  // another view / paper was picked meanwhile
    note.dataset.state = "";
    const sig = r.headers.get("X-Export-Sig");
    if (!(sig && frame.dataset.sig === sig && frame.getAttribute("src"))) {
      frame.src = `${url}&t=${Date.now()}`;
      if (sig) frame.dataset.sig = sig; else delete frame.dataset.sig;
    }
    updatePdfBar();
  }).catch((e) => {
    if (seq !== pdfSeq) return;
    note.dataset.state = "error"; note.className = "warn"; note.textContent = "產生 PDF 失敗：" + e.message;
  });
}
let pdfSeq = 0;

function openPreview(layout) {
  preview = layout;
  for (const b of document.querySelectorAll("#modeSeg button")) b.classList.remove("on");
  showPdfView();
}

function closePreview() {
  preview = null;
  setMode(store.get("mode", "bi"));
}

function setMode(m) {
  preview = null;  // a reading-mode button leaves the export preview
  document.body.classList.remove(...[...document.body.classList].filter((c) => c.startsWith("mode-")));
  document.body.classList.add("mode-" + m);
  for (const b of document.querySelectorAll("#modeSeg button")) b.classList.toggle("on", b.dataset.mode === m);
  store.set("mode", m);
  showPdfView();  // clicking 原版面 / 對照 again regenerates it with the newest translations
}

function setTheme(t) {
  if (t) document.documentElement.dataset.theme = t; else delete document.documentElement.dataset.theme;
  store.set("theme", t);
}

$("#fileInput").onchange = (e) => { uploadFile(e.target.files[0]); e.target.value = ""; };
$("#urlForm").onsubmit = (e) => { e.preventDefault(); const u = $("#urlInput").value.trim(); if (u) openUrl(u); };
$("#modeSeg").onclick = (e) => e.target.dataset.mode && setMode(e.target.dataset.mode);
$("#allBtn").onclick = () => { if (!doc) return; translateAll = !translateAll; pump(); };
$("#toggleSide").onclick = () => {
  document.body.classList.toggle("side-hidden");
  store.set("sideHidden", document.body.classList.contains("side-hidden"));
};
$("#themeBtn").onclick = () => {
  const dark = matchMedia("(prefers-color-scheme: dark)").matches;
  const cur = document.documentElement.dataset.theme || (dark ? "dark" : "light");
  setTheme(cur === "dark" ? "light" : "dark");
};
$("#settingsBtn").onclick = openSettings;
$("#sideTabs").onclick = (e) => e.target.dataset.tab && setSideTab(e.target.dataset.tab);
$("#addFolderBtn").onclick = () => addFolder().catch((e) => toast("選資料夾失敗：" + e.message));
$("#rescanBtn").onclick = () => refreshLibrary();
$("#readBtn").onclick = readClicked;
$("#summaryBtn").onclick = openSummary;
$("#sumClose").onclick = closeSummaryView;
$("#podcastBtn").onclick = openPodcast;
$("#podClose").onclick = closePodcast;
$("#sumView").addEventListener("close", closeSummaryView);
$("#redoAllBtn").onclick = retranslateDoc;
$("#reparseBtn").onclick = reparseDoc;
$("#dailyMenu").addEventListener("toggle", () => { if ($("#dailyMenu").open) refreshDaily(); });  // newest list
$("#exportMenu").addEventListener("click", (e) => {
  const mode = e.target.dataset && e.target.dataset.mode;
  if (!mode || !doc) return;
  $("#exportMenu").open = false;
  openPreview(mode);  // look first; 下載 PDF is in the preview's bar
});
$("#pdfDownload").onclick = () => {
  const layout = pdfLayout();
  if (!layout || !doc) return;
  const left = untranslated();
  if (left) { toast(`還有 ${left} 段沒翻譯，全部翻譯完才能匯出`); return; }
  location.href = `/api/docs/${doc.id}/export?mode=${layout}`;  // the kept copy, served as a download
};
$("#pdfAllBtn").onclick = () => {
  if (!doc) return;
  // failed paragraphs are out of the queue (so a dead server isn't hammered): put them back once
  for (const [id, tr] of els) if (tr.classList.contains("error")) pending.add(id);
  translateAll = true;
  pump();
  updateProgress();
};
$("#pdfClose").onclick = closePreview;
$("#testBtn").onclick = checkModels;
$("#quitBtn").onclick = async () => {
  // started without a window (開啟翻譯程式.vbs / right-click menu) there is no window to close
  if (!confirm("關閉翻譯程式？\n（譯文都已存好；之後雙擊「開啟翻譯程式.vbs」或用右鍵開 PDF 就會再啟動）")) return;
  try { await api("/api/shutdown", { method: "POST" }); } catch {}
  $("#settings").close();
  // an app window left open after this looks alive, but clicking it (or its taskbar button) only brings
  // it to the front: nothing starts the program again. Close it, so the next open goes through the launcher
  if (inAppWindow()) { window.close(); await new Promise((r) => setTimeout(r, 300)); }
  toast("翻譯程式已關閉。要再用時，從開始選單開「Paper 雙語閱讀」或右鍵開 PDF", 60000);
};
$("#settingsForm").addEventListener("submit", (e) => {
  if (e.submitter?.value !== "save") return;
  e.preventDefault();
  saveConfig().then((saved) => { if (saved) $("#settings").close(); }).catch((error) => toast(error.message));
});

// drag & drop anywhere
let dragDepth = 0;
addEventListener("dragenter", (e) => { if (dragTab) return; e.preventDefault(); dragDepth++; $("#drop").hidden = false; });
addEventListener("dragleave", () => { if (dragTab) return; if (--dragDepth <= 0) { dragDepth = 0; $("#drop").hidden = true; } });
addEventListener("dragover", (e) => e.preventDefault());
addEventListener("drop", (e) => {
  e.preventDefault();
  if (dragTab) return;  // a tab being reordered, not a PDF dragDepth = 0; $("#drop").hidden = true;
  const f = e.dataTransfer.files[0];
  if (f) uploadFile(f);
});

// one reader tab: the right-click launcher asks the server to show a paper HERE instead of opening a
// new browser tab. The page that was used last receives it.
let clientId = null;
let uiVersion = null;  // the reader files this page was loaded with (app.py _ui_version)
function connectEvents() {
  const es = new EventSource("/api/events");
  es.onmessage = (e) => {
    const msg = JSON.parse(e.data);
    if (msg.hello) {
      // reconnected to a server with newer reader files: load them (the paper and scroll position come back)
      if (msg.ui && uiVersion && msg.ui !== uiVersion) { location.reload(); return; }
      uiVersion = uiVersion || msg.ui;
      clientId = msg.hello; markActive(document.hasFocus());
    }
    if (msg.parsing) trackJob(msg.parsing.job, msg.parsing.name);  // e.g. a PDF opened from the right-click menu
    if (msg.show) {
      refreshLibrary();
      if (!doc || doc.id !== msg.show) openDoc(msg.show).catch((err) => toast(err.message));
      toast("已開啟新的論文", 2500);
      try { window.focus(); } catch {}
      flashTitle();
    }
  };
}
// The server shows a paper from the right-click menu in ONE reader page: a visible one first, then the one
// used last. touch: this page is being used now (focus, back on screen); without it only says whether
// it is visible — a page loaded in the background (another browser, a hidden pane) must not take the paper
function markActive(touch = true) {
  if (!clientId) return;
  fetch("/api/active", { method: "POST", headers: { "Content-Type": "application/json" },
                         body: JSON.stringify({ client: clientId, visible: !document.hidden,
                                                touch: touch && !document.hidden, app: inAppWindow() }) }).catch(() => {});
}
// opened as an app window of its own (open_pdf.open_app_window: Edge / Chrome --app): no tabs, no address bar
function inAppWindow() {
  return ["standalone", "minimal-ui", "window-controls-overlay"].some((m) => matchMedia(`(display-mode: ${m})`).matches);
}
function flashTitle() {  // the browser may not bring the tab to the front; make it noticeable
  if (document.hasFocus()) return;
  const orig = document.title; let n = 0;
  const t = setInterval(() => {
    document.title = n % 2 ? orig : "● 已開啟新的論文";
    if (++n > 9 || document.hasFocus()) { clearInterval(t); document.title = orig; }
  }, 700);
}
let dailyAt = 0;
addEventListener("focus", () => {
  markActive();
  // the window can stay open for days: pick up today's push (and a button hidden by an old failure)
  if (Date.now() - dailyAt > 60000 && !$("#dailyMenu").open) { dailyAt = Date.now(); refreshDaily(); }
});
document.addEventListener("visibilitychange", () => markActive(!document.hidden));
connectEvents();

addEventListener("hashchange", () => {
  const m = location.hash.match(/doc=([0-9a-f]{12})/);
  if (m && (!doc || doc.id !== m[1])) openDoc(m[1]).catch((e) => toast(e.message));
});

// remember scroll position per paper
let scrollT;
addEventListener("scroll", () => {
  clearTimeout(scrollT);
  scrollT = setTimeout(() => doc && store.set("scroll:" + doc.id, scrollY), 300);
});

// ------------------------------------------------------------------ ⋯ overflow
// when the bar is wider than the window, buttons move into the ⋯ menu instead of falling off the right
// edge. Listed in the order they give way (least used first); moving the element keeps its handlers.
const OVERFLOW = ["#urlForm", "#redoAllBtn", "#reparseBtn","#themeBtn", "#profileMenu", "#connMenu", "#pdfLink", "#settingsBtn", "#exportMenu", "#dailyMenu", "#summaryBtn", "#podcastBtn", "#readBtn"];
const homes = new Map();  // element -> comment marking its place in the bar
const barWatch = new MutationObserver(() => queueFit());
function fitBar() {
  const bar = $("#bar"), more = $("#moreMenu"), list = $("#moreList");
  if ($("#urlForm").contains(document.activeElement)) return;  // moving it now would end the typing
  barWatch.disconnect();  // our own moves / ⋯ showing must not set off another round
  more.hidden = true;
  const items = OVERFLOW.map((q) => $(q));
  for (const el of items) {  // start from everything in the bar
    if (!homes.has(el)) { const m = document.createComment(el.id); el.before(m); homes.set(el, m); }
    homes.get(el).after(el);
  }
  // the bar's own buttons only: an open dropdown hanging below them must not count as width
  const edge = bar.getBoundingClientRect().right - parseFloat(getComputedStyle(bar).paddingRight);
  const fits = () => [...bar.children].every((el) => el.hidden || el.getBoundingClientRect().right <= edge + 1);
  const moved = [];
  if (!fits()) {
    more.hidden = false;  // ⋯ itself needs room too
    for (const el of items) {
      if (fits()) break;
      if (el.hidden) continue;  // takes no room; it stays in its place and is checked again when it shows
      moved.push(el); el.remove();
    }
  }
  list.replaceChildren(...items.filter((el) => moved.includes(el)));  // menu in bar order
  if (!moved.length) { more.hidden = true; more.open = false; }
  // buttons appear / disappear as papers open (原始 PDF, 匯出, ☐ 讀完, 📬): refit then
  barWatch.observe(bar, { subtree: true, attributes: true, attributeFilter: ["hidden"] });
}
let fitQueued = false;
function queueFit() {
  if (fitQueued) return;
  fitQueued = true;
  requestAnimationFrame(() => { fitQueued = false; fitBar(); });
}
addEventListener("resize", queueFit);
$("#moreList").addEventListener("click", (e) => {  // a choice closes ⋯; opening a dropdown inside it does not
  if (e.target.closest("summary") || e.target.closest("form")) return;
  if (e.target.closest("a, button")) $("#moreMenu").open = false;
});

// ------------------------------------------------------------------ connection (⟳ 連線)
// Server mode: the reader runs on a Linux server and reaches this browser through the laptop launcher's SSH
// tunnel (client/connect.py), which also answers on CONTROL. 重新連線 asks it for a new SSH connection — the
// page cannot do that through the tunnel it is losing. 重新啟動 restarts the server to load a new version.
const CONTROL = "http://127.0.0.1:8764";
let serverInfo = { restartable: false, remote: false };
let connDown = false;

async function control(path, method = "GET") {
  const r = await fetch(CONTROL + path, { method, signal: AbortSignal.timeout(4000) });
  return r.json();
}

async function waitForServer(seconds = 90) {
  const end = Date.now() + seconds * 1000;
  while (Date.now() < end) {
    try {
      const r = await fetch("/api/config", { cache: "no-store", signal: AbortSignal.timeout(3000) });
      if (r.ok) return true;
    } catch {}
    await new Promise((r) => setTimeout(r, 1000));
  }
  return false;
}

function showConn(msg, retry = true) {
  $("#connMsg").textContent = msg;
  $("#connRetry").hidden = !retry;
  $("#connBar").hidden = !msg;
}

let connBusy = false;  // a 重新連線 / 重新啟動 in progress: the heartbeat must not overwrite its message

async function reconnect() {
  connBusy = true;
  showConn("重新連線中…", false);
  try { await control("/reconnect", "POST"); }
  catch {
    connBusy = false;
    showConn("這台電腦上的連線程式沒有在執行：請重新開啟 Paper Translator（開啟翻譯程式 / Paper Translator.command）");
    return;
  }
  await new Promise((r) => setTimeout(r, 1500));  // the old connection goes down first
  if (await waitForServer()) location.reload();  // a new connection may lead to a restarted server: reload
  else { connBusy = false; showConn("還是連不到伺服器（網路斷了？不在校內網路？）"); }
}

async function restartServer() {
  if (!confirm("重新啟動伺服器上的翻譯程式（載入新版本）？\n正在翻譯的段落會中斷，重新整理後會繼續。")) return;
  connBusy = true;
  showConn("伺服器重新啟動中…", false);
  let asked = false;
  try { await api("/api/restart", { method: "POST" }); asked = true; } catch {}
  if (!asked) {  // the server itself is stuck: let the launcher restart it over SSH
    try { await control("/restart", "POST"); asked = true; } catch {}
  }
  if (!asked) { connBusy = false; showConn("無法重新啟動：這個翻譯程式不是由監督程序啟動的，請手動關掉再開"); return; }
  await new Promise((r) => setTimeout(r, 1500));  // let the old one go before asking again
  if (await waitForServer()) location.reload();
  else { connBusy = false; showConn("伺服器沒有回來，請到伺服器上執行 ptctl log 看原因"); }
}

// a quiet check every 10 s: when the server stops answering, say so instead of failing silently
let missedBeats = 0;
async function heartbeat() {
  if (connBusy) return;
  let ok = false;
  try { ok = (await fetch("/api/config", { cache: "no-store", signal: AbortSignal.timeout(8000) })).ok; } catch {}
  // one slow answer is a busy server, not a closed one: say 連不到 only after two misses in a row
  missedBeats = ok ? 0 : missedBeats + 1;
  if (missedBeats >= 2 && !connDown) {
    connDown = true;
    showConn(serverInfo.remote ? "與伺服器的連線中斷，正在自動重新連線…" : "連不到翻譯程式（它可能被關掉了）：從開始選單開「Paper 雙語閱讀」，這頁會自己接上", serverInfo.remote);
  } else if (ok && connDown) {
    connDown = false;
    showConn("");
    toast("已重新連上");
    // whatever failed to load while the server was away (a page opened / reloaded meanwhile shows an
    // empty side bar and no paper): load it now instead of leaving the page half empty
    loadConfig().catch(() => {});
    refreshLibrary().catch(() => {});
    refreshDaily();
    const last = store.get("lastDoc", null);
    if (!doc && last) openDoc(last).catch(() => {});
  }
}

$("#connMenu").addEventListener("click", (e) => {
  const act = e.target.dataset && e.target.dataset.act;
  if (!act) return;
  $("#connMenu").open = false;
  if (act === "reconnect") reconnect(); else restartServer();
});
$("#connRetry").onclick = reconnect;

async function loadServerInfo() {
  try { serverInfo = await api("/api/info"); } catch {}
  $("#reconnectItem").hidden = !serverInfo.remote;
  // nothing to offer on an install without a supervisor (the share package): hide the menu
  $("#connMenu").hidden = !serverInfo.remote && !serverInfo.restartable;
  setInterval(heartbeat, 10000);
}

(async function init() {
  renderTabs();
  fitBar();
  setMode(store.get("mode", "bi"));
  setTheme(store.get("theme", null));
  if (store.get("sideHidden", innerWidth < 900)) document.body.classList.add("side-hidden");
  setSideTab(store.get("sideTab", "folders"));
  await loadConfig();
  loadServerInfo();
  await refreshLibrary();
  refreshDaily();
  // #job=…&name=…: opened by the right-click launcher before it sends the PDF — show its parse progress;
  // the paper itself arrives through /api/events ("show") once it is ready
  const hp = new URLSearchParams(location.hash.slice(1));
  if (hp.get("job")) {
    trackJob(hp.get("job"), hp.get("name") || "", { eager: true });
    history.replaceState(null, "", location.pathname);  // a reload should not wait on it again
    return;
  }
  const m = location.hash.match(/doc=([0-9a-f]{12})/);
  const id = (m && m[1]) || store.get("lastDoc", null);
  if (id) openDoc(id).catch((e) => { store.set("lastDoc", null); toast("無法開啟上次的論文：" + e.message); });
})();
