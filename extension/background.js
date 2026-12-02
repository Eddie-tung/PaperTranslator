// Paper 雙語閱讀 — browser extension (Chrome / Edge, Manifest V3)
// The PDF is downloaded HERE, with the browser's cookies, so papers behind a university
// login (IEEE, ACM, Springer ...) work. The bytes are then uploaded to the local reader.
const APP = "http://127.0.0.1:8765";

chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.create({ id: "open-link", title: "用 Paper 雙語閱讀開啟此 PDF 連結", contexts: ["link"] });
  chrome.contextMenus.create({ id: "open-page", title: "用 Paper 雙語閱讀開啟這個頁面的 PDF", contexts: ["page", "frame"] });
});

chrome.action.onClicked.addListener((tab) => openInReader(tab.url, tab.id));
chrome.contextMenus.onClicked.addListener((info, tab) => {
  const url = info.menuItemId === "open-link" ? info.linkUrl : (info.frameUrl || info.pageUrl);
  openInReader(url, tab && tab.id);
});

// ---------------------------------------------------------------- URL helpers
function normalize(url) {
  const u = new URL(url);
  // Chrome / Edge built-in PDF viewer wrappers
  if (u.protocol === "chrome-extension:" && u.searchParams.get("src")) return u.searchParams.get("src");
  if (u.protocol === "edge:" && u.searchParams.get("src")) return u.searchParams.get("src");
  // arXiv abstract / HTML page -> PDF
  const m = url.match(/^https?:\/\/(?:www\.)?arxiv\.org\/(?:abs|html|pdf)\/([^?#]+?)(?:\.pdf)?\/?(?:[?#].*)?$/);
  if (m) return `https://arxiv.org/pdf/${m[1]}`;
  // OpenReview forum -> pdf
  if (u.hostname.endsWith("openreview.net") && u.pathname === "/forum") return `https://openreview.net/pdf?id=${u.searchParams.get("id")}`;
  return url;
}

function fileName(url, resp) {
  const cd = resp.headers.get("content-disposition") || "";
  const m = cd.match(/filename\*?=(?:UTF-8'')?"?([^";]+)/i);
  if (m) return decodeURIComponent(m[1]);
  const last = new URL(url).pathname.split("/").filter(Boolean).pop() || "paper";
  return last.toLowerCase().endsWith(".pdf") ? last : last + ".pdf";
}

const isPdf = (buf) => new TextDecoder().decode(new Uint8Array(buf, 0, Math.min(5, buf.byteLength))) === "%PDF-";

// Pages like IEEE "stamp.jsp" are HTML that embed the real PDF in an <iframe>/<embed>.
function findEmbeddedPdf(html, base) {
  const re = /<(?:iframe|embed|object)[^>]+(?:src|data)\s*=\s*["']([^"']+)["']/gi;
  let m;
  while ((m = re.exec(html))) {
    const src = new URL(m[1].replace(/&amp;/g, "&"), base).href;
    if (/\.pdf|ielx|\/pdf|getPDF|stamp/i.test(src)) return src;
  }
  const meta = html.match(/<meta[^>]+name=["']citation_pdf_url["'][^>]+content=["']([^"']+)["']/i);
  return meta ? new URL(meta[1], base).href : null;
}

async function downloadPdf(url, depth = 0) {
  const resp = await fetch(url, { credentials: "include", redirect: "follow" });
  if (!resp.ok) throw new Error(`下載失敗 HTTP ${resp.status}`);
  const buf = await resp.arrayBuffer();
  if (isPdf(buf)) return { buf, name: fileName(resp.url || url, resp) };
  if (depth < 2) {
    const inner = findEmbeddedPdf(new TextDecoder().decode(buf), resp.url || url);
    if (inner) return downloadPdf(inner, depth + 1);
  }
  throw new Error("這個頁面不是 PDF（若需要登入，請先在瀏覽器登入學校帳號）");
}

// ---------------------------------------------------------------- main
async function openInReader(rawUrl, tabId) {
  if (!rawUrl) return;
  const setBadge = (text, color = "#3b6fd8") => {
    chrome.action.setBadgeBackgroundColor({ color, tabId }).catch(() => {});
    chrome.action.setBadgeText({ text, tabId }).catch(() => {});
  };
  setBadge("…");
  try {
    const url = normalize(rawUrl);
    if (url.startsWith("file:") && !(await chrome.extension.isAllowedFileSchemeAccess())) {
      throw new Error("要開本機 PDF，請到擴充功能的「詳細資料」開啟「允許存取檔案網址」");
    }
    const { buf, name } = await downloadPdf(url);
    const fd = new FormData();
    fd.append("file", new Blob([buf], { type: "application/pdf" }), name);
    fd.append("source", url.startsWith("file:") ? "" : url);
    let r;
    try {
      r = await fetch(`${APP}/api/upload`, { method: "POST", body: fd });
    } catch {
      throw new Error("連不到本機的 Paper 雙語閱讀，請先執行 run.bat（或用右鍵開一次 PDF）");
    }
    const data = await r.json();
    if (!r.ok) throw new Error(data.detail || `HTTP ${r.status}`);
    // reuse the open reader tab (switch it to this paper and bring it to the front)
    const target = `${APP}/#doc=${data.id}`;
    const open = await chrome.tabs.query({ url: [`${APP}/*`, "http://localhost:8765/*"] });
    if (open.length) {
      const tab = open.sort((a, b) => (b.lastAccessed || 0) - (a.lastAccessed || 0))[0];
      await chrome.tabs.update(tab.id, { url: target, active: true });
      await chrome.windows.update(tab.windowId, { focused: true });
    } else {
      await chrome.tabs.create({ url: target });
    }
    setBadge("");
  } catch (e) {
    setBadge("!", "#c0392b");
    chrome.notifications.create({
      type: "basic", iconUrl: "icons/128.png", title: "Paper 雙語閱讀", message: String(e.message || e),
    });
  }
}
