// Shared by the four MktFlow apps: styles, API calls, business picker, small helpers. No build step.
(function () {
  const css = `
:root{--ink:#18212f;--muted:#5b6474;--line:#dde2ea;--bg:#f5f7fa;--card:#fff;--accent:#2457c5;--ok:#1d7a46;--warn:#9a5b00;--bad:#b42318;--focus:#ffbf47}
*{box-sizing:border-box}body{margin:0;font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif;color:var(--ink);background:var(--bg)}
a{color:var(--accent)}:focus-visible{outline:3px solid var(--focus);outline-offset:2px}
.skip{position:absolute;left:-999px}.skip:focus{left:8px;top:8px;background:#fff;padding:8px;z-index:9}
header{display:flex;gap:12px;align-items:center;padding:10px 18px;background:#111827;color:#fff;flex-wrap:wrap}
header h1{font-size:16px;margin:0 8px 0 0}header a{color:#cbd5e1;text-decoration:none;padding:4px 8px;border-radius:6px}
header a[aria-current=page]{background:#1f2937;color:#fff}header label{color:#cbd5e1;font-size:13px}header .tag{background:#e8edf5;color:#111827;font-weight:600}
select,input,textarea,button{font:inherit}select,input,textarea{border:1px solid #8a93a5;border-radius:6px;padding:6px 8px;background:#fff;color:var(--ink)}
button{border:1px solid var(--accent);background:var(--accent);color:#fff;border-radius:6px;padding:6px 12px;cursor:pointer}
button.secondary{background:#fff;color:var(--accent)}button.danger{background:var(--bad);border-color:var(--bad)}button:disabled{opacity:.5}
main{padding:18px;max-width:1360px;margin:0 auto}.grid{display:grid;gap:12px;grid-template-columns:repeat(auto-fit,minmax(160px,1fr))}
.two{display:grid;gap:14px;grid-template-columns:minmax(0,3fr) minmax(0,2fr)}@media(max-width:900px){.two{grid-template-columns:1fr}}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px;margin-bottom:12px}.card h2,.card h3{margin:0 0 8px;font-size:16px}
.kpi b{display:block;font-size:22px}.kpi span{color:var(--muted);font-size:13px}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:top}
th{font-size:13px;color:var(--muted);font-weight:600}td.num,th.num{text-align:right}.muted,.note{color:var(--muted)}.note{font-size:13px}
.tag{display:inline-block;padding:1px 8px;border-radius:99px;font-size:12px;background:#e8edf5;margin:1px}
.tag.ok{background:#e5f4ea;color:var(--ok)}.tag.warn{background:#fff4e0;color:var(--warn)}.tag.bad{background:#fde8e7;color:var(--bad)}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}label{display:block;font-size:13px;color:var(--muted);margin:6px 0 2px}
textarea.code{font:12px/1.4 ui-monospace,monospace;width:100%;min-height:160px}pre{white-space:pre-wrap;overflow-wrap:anywhere;font:13px/1.45 ui-monospace,monospace;background:#f8fafc;padding:8px;border-radius:6px}
#toast{position:fixed;bottom:16px;right:16px;background:var(--ink);color:#fff;padding:10px 14px;border-radius:8px;display:none;max-width:460px;z-index:5}
.banner{background:#fde8e7;color:var(--bad);padding:8px 18px;font-weight:600}.bar{height:10px;background:#e8edf5;border-radius:99px;overflow:hidden}.bar i{display:block;height:100%;background:var(--accent)}`;
  const st = document.createElement("style"); st.textContent = css; document.head.appendChild(st);
})();

const $ = s => document.querySelector(s);
const esc = v => String(v ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const money = v => v == null || v === "" ? "–" : "$" + Number(v).toLocaleString(undefined, {minimumFractionDigits: 0, maximumFractionDigits: 2});
const pct = v => v == null ? "–" : `${Math.round(v * 1000) / 10}%`;
const dev = () => { try { return localStorage.getItem("devEmail") || ""; } catch (_) { return ""; } };
let ME = null, BIZ = null;
const RANK = {viewer: 0, marketer: 1, manager: 2, owner: 3};
const role = () => ME?.businesses.find(b => b.tenant_id === BIZ)?.role || "";
const can = r => RANK[role()] >= RANK[r];
const T = p => `/tenants/${BIZ}${p}`;

function toast(m) { const t = $("#toast"); t.textContent = m; t.style.display = "block"; clearTimeout(t._h); t._h = setTimeout(() => t.style.display = "none", 4500); }
async function api(path, opts = {}) {
  const h = Object.assign({}, opts.headers || {}); if (dev()) h["X-User-Email"] = dev();
  if (opts.json) { h["Content-Type"] = "application/json"; opts.body = JSON.stringify(opts.json); }
  const r = await fetch(path, Object.assign({}, opts, {headers: h}));
  if (!r.ok) { let d = ""; try { d = (await r.json()).detail; } catch (_) {} throw new Error(typeof d === "string" ? d : JSON.stringify(d || r.status)); }
  return (r.headers.get("content-type") || "").includes("json") ? r.json() : r;
}
async function run(fn) { try { await fn(); } catch (e) { toast(e.message); } }
async function openBlob(path) { const r = await api(path); window.open(URL.createObjectURL(await r.blob()), "_blank", "noopener"); }
const wait = ms => new Promise(r => setTimeout(r, ms));

// Header with app links, business picker and (locally) a dev sign-in box. ``onChange`` reloads the page's view.
async function shell(current, onChange) {
  const apps = [["/", "Dashboard"], ["/portal", "Business portal"], ["/studio", "Creative studio"], ["/sales", "Sales portal"]];
  document.body.insertAdjacentHTML("afterbegin", `<a class="skip" href="#main">Skip to content</a><header><h1>MktFlow</h1>
  <nav aria-label="Apps" class="row">${apps.map(([h, n]) => `<a href="${h}" ${h === current ? 'aria-current="page"' : ""}>${n}</a>`).join("")}</nav>
  <span style="flex:1"></span><label class="row" style="margin:0">Business <select id="biz" aria-label="Business"></select></label><span id="role" class="tag"></span>
  <label class="row" style="margin:0" id="devwrap" hidden>Dev sign-in <input id="devemail" size="24"></label></header><div id="pausebar"></div>`);
  document.body.insertAdjacentHTML("beforeend", '<div id="toast" role="status"></div>');
  if (["localhost", "127.0.0.1"].includes(location.hostname)) {
    $("#devwrap").hidden = false; $("#devemail").value = dev();
    $("#devemail").onchange = e => { try { localStorage.setItem("devEmail", e.target.value); } catch (_) {} location.reload(); };
  }
  try { ME = await api("/me"); } catch (e) { $("#main").innerHTML = `<div class="card">Sign in to continue. ${esc(e.message)}</div>`; return false; }
  if (!ME.businesses.length) { $("#main").innerHTML = `<div class="card">You are not a member of any business yet.</div>`; return false; }
  let saved = ""; try { saved = localStorage.getItem("biz") || ""; } catch (_) {}
  BIZ = ME.businesses.some(b => b.tenant_id === saved) ? saved : ME.businesses[0].tenant_id;
  $("#biz").innerHTML = ME.businesses.map(b => `<option value="${b.tenant_id}">${esc(b.name)}${b.paused ? " (paused)" : ""}</option>`).join("");
  $("#biz").value = BIZ;
  const sync = () => {
    $("#role").textContent = role(); const b = ME.businesses.find(x => x.tenant_id === BIZ);
    $("#pausebar").innerHTML = b?.paused ? `<div class="banner" role="alert">${esc(b.name)} is paused: no outbound email, posts or launches.</div>` : "";
  };
  $("#biz").onchange = e => { BIZ = e.target.value; try { localStorage.setItem("biz", BIZ); } catch (_) {} sync(); run(onChange); };
  sync(); await run(onChange); return true;
}
function claimFindings(cc) {
  if (!cc || !cc.findings || !cc.findings.length) return '<span class="tag ok">claims ok</span>';
  return cc.findings.map(f => `<div class="note"><span class="tag ${f.severity === "block" ? "bad" : "warn"}">${esc(f.severity)}</span> ${esc(f.issue)}: <i>${esc(f.sentence)}</i></div>`).join("");
}
