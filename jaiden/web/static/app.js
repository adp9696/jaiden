/* Jaiden frontend: chat over SSE, tonight's slate, bet tracker, profile. */
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const md = (s) => (window.marked && window.DOMPurify) ? DOMPurify.sanitize(marked.parse(s || "")) : `<p>${esc(s).replace(/\n/g, "<br>")}</p>`;
const css = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();
const reducedMotion = () => window.matchMedia("(prefers-reduced-motion: reduce)").matches;
const ICON = {
  check: `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg>`,
  x: `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M7 7l10 10M17 7 7 17"/></svg>`,
  chev: `<svg class="chev" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg>`,
  copy: `<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V5a2 2 0 0 1 2-2h8"/></svg>`,
};

let chatId = null;
let busy = false;
let profile = {};
let me = null;   // {mode, user, usage, plans, billing} from /api/me

/* ---------------- shared helpers ---------------- */
async function api(path, opts = {}) {
  const r = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts });
  const data = await r.json().catch(() => ({}));
  if (r.status === 401 && me?.mode === "saas") { location.href = "/login"; throw new Error("Please log in."); }
  if (!r.ok) throw new Error(data.detail || r.statusText);
  return data;
}
let toastTimer;
function toast(text) {
  const t = $("#toast");
  t.textContent = text;
  t.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove("show"), 1800);
}
function countUp(root) {
  $$("[data-count]", root).forEach((el) => {
    const end = Number(el.dataset.count), dec = Number(el.dataset.dec || 0);
    const pre = el.dataset.pre || "", suf = el.dataset.suf || "";
    const fmt = (v) => `${v < 0 ? "-" : el.dataset.sign && v > 0 ? "+" : ""}${pre}${Math.abs(v).toLocaleString(undefined, { minimumFractionDigits: dec, maximumFractionDigits: dec })}${suf}`;
    if (reducedMotion() || !isFinite(end)) { el.textContent = fmt(end); return; }
    const t0 = performance.now(), dur = 700;
    const step = (t) => {
      const p = Math.min(1, (t - t0) / dur), e = 1 - Math.pow(1 - p, 3);
      el.textContent = fmt(end * e);
      if (p < 1) requestAnimationFrame(step);
    };
    requestAnimationFrame(step);
  });
}

/* ---------------- theme ---------------- */
function currentTheme() {
  return document.documentElement.dataset.theme || (window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
}
$("#themeToggle").addEventListener("click", () => {
  const next = currentTheme() === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = next;
  try { localStorage.setItem("jaiden-theme", next); } catch { /* storage unavailable */ }
  if ($("#view-bets").classList.contains("active")) loadBets();
});

/* ---------------- navigation ---------------- */
function show(view) {
  $$(".tabs button").forEach((b) => b.classList.toggle("active", b.dataset.view === view));
  $$(".view").forEach((v) => v.classList.toggle("active", v.id === `view-${view}`));
  $("#sidebar").classList.remove("open");
  if (view === "bets") loadBets();
  if (view === "models") loadModels().catch((e) => toast(e.message));
  if (view === "profile") loadProfileForm();
}
$$(".tabs button").forEach((b) => b.addEventListener("click", () => show(b.dataset.view)));
$("#menu").addEventListener("click", () => $("#sidebar").classList.toggle("open"));
document.addEventListener("keydown", (e) => {
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") { e.preventDefault(); newChat(); }
});

/* ---------------- status + history ---------------- */
async function loadStatus() {
  try {
    const s = await api("/api/status");
    const c = s.odds_credits || {};
    const row = (ok, text, off = "var(--bad)") => `<div><span class="dot" style="background:${ok ? "var(--good)" : off}"></span>${text}</div>`;
    if (me?.mode === "saas" && !me.user?.is_admin) {
      $("#status").innerHTML = row(s.provisioned && s.odds_api_key, s.provisioned && s.odds_api_key ? "All systems live" : "Limited: some data is offline", "#d98b10");
      return;
    }
    $("#status").innerHTML =
      row(s.provisioned, s.provisioned ? "Agent ready" : "Run scripts/provision.py") +
      row(s.odds_api_key, s.odds_api_key ? `${c.remaining ?? "?"} odds credits left` : "Live odds off (no key)") +
      row(s.snapshots, `Line tracking ${s.snapshots ? "on" : "off"}`, "var(--text-3)");
  } catch { /* ignore */ }
}
async function loadHistory() {
  const chats = await api("/api/chats").catch(() => []);
  $("#history").innerHTML = chats.length
    ? chats.map((c) => `<li data-id="${esc(c.chat_id)}" class="${c.chat_id === chatId ? "active" : ""}" title="${esc(c.title)}">${esc(c.title)}</li>`).join("")
    : `<li class="empty">No research yet</li>`;
  $$("#history li[data-id]").forEach((li) => li.addEventListener("click", () => openChat(li.dataset.id)));
}
async function openChat(id) {
  chatId = id;
  show("chat");
  const msgs = await api(`/api/chats/${id}/messages`);
  $("#messages").innerHTML = "";
  for (const m of msgs) addMessage(m.role, m.content);
  loadHistory();
}
function newChat() {
  chatId = null;
  $("#messages").innerHTML = "";
  $("#messages").append(welcomeEl);
  show("chat");
  loadHistory();
  input.focus();
}
$("#newChat").addEventListener("click", newChat);

/* ---------------- welcome: greeting + slate ---------------- */
const welcomeEl = $("#welcome");
$$("#suggestions button").forEach((b) => b.addEventListener("click", () => send(b.dataset.prompt)));

function renderGreeting() {
  const h = new Date().getHours();
  const part = h < 5 ? "Late night" : h < 12 ? "Good morning" : h < 17 ? "Good afternoon" : "Good evening";
  const name = (profile.name || "").trim().split(/\s+/)[0];
  $("#greeting").innerHTML = name ? `${part}, <span class="name">${esc(name)}</span>.` : `${part}.`;
  $("#todayLabel").textContent = `${new Date().toLocaleDateString(undefined, { weekday: "long", month: "short", day: "numeric" })} · Markets open`;
}

const slate = {};      // sport -> games
let slateSport = null;
const isFinal = (g) => /^final/i.test(g.status || "");
const isLive = (g) => !isFinal(g) && !/^(scheduled|postponed|canceled|cancelled|delayed)/i.test(g.status || "") && g.status;
function spreadText(g) {
  if (g.home_spread == null) return null;
  if (g.home_spread === 0) return "PK";
  return g.home_spread < 0 ? `${g.home} ${g.home_spread}` : `${g.away} -${g.home_spread}`;
}
async function loadSlate() {
  const sports = (profile.sports && profile.sports.length ? profile.sports : ["nfl", "nba", "mlb", "nhl"]).map((s) => s.toLowerCase());
  const res = await Promise.allSettled(sports.map((s) => api("/api/tools/schedule", { method: "POST", body: JSON.stringify({ sport: s }) })));
  res.forEach((r, i) => { if (r.status === "fulfilled" && r.value.games?.length) slate[sports[i]] = r.value.games; });
  const avail = Object.keys(slate);
  if (!avail.length) { $("#slate").hidden = true; return; }
  slateSport = avail.find((s) => slate[s].some((g) => !isFinal(g))) || avail[0];
  $("#sportSwitch").innerHTML = avail.map((s) =>
    `<button role="tab" data-sport="${s}" aria-selected="${s === slateSport}" class="${s === slateSport ? "active" : ""}">${s.toUpperCase()}<span class="count">${slate[s].length}</span></button>`).join("");
  $$("#sportSwitch button").forEach((b) => b.addEventListener("click", () => {
    slateSport = b.dataset.sport;
    $$("#sportSwitch button").forEach((x) => { x.classList.toggle("active", x === b); x.setAttribute("aria-selected", x === b); });
    renderSlate();
  }));
  $("#slate").hidden = false;
  renderSlate();
}
function renderSlate() {
  const order = (g) => (isLive(g) ? 0 : isFinal(g) ? 2 : 1);
  const games = [...slate[slateSport]].sort((a, b) => order(a) - order(b) || new Date(a.date) - new Date(b.date));
  $("#slateStrip").innerHTML = games.map((g, i) => {
    const live = isLive(g), fin = isFinal(g);
    const d = new Date(g.date);
    const sameDay = d.toDateString() === new Date().toDateString();
    const when = live ? `<span class="live-dot red"></span>${esc(/in progress/i.test(g.status) ? "Live" : g.status)}`
      : fin ? "Final"
      : `${sameDay ? "" : d.toLocaleDateString(undefined, { weekday: "short" }) + " · "}${d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })}`;
    const score = (v) => (live || fin) && v != null ? `<span class="sc">${v}</span>` : "<span></span>";
    const rec = (r) => (r ? `<span class="rec">${esc(r)}</span>` : "");
    const sp = spreadText(g);
    const lines = [sp && `<span>${esc(sp)}</span>`, g.total_line != null && `<span>O/U ${g.total_line}</span>`].filter(Boolean).join("");
    return `<button class="game${fin ? " is-final" : ""}" style="animation-delay:${Math.min(i, 8) * 35}ms" data-i="${i}">
      <span class="when${live ? " live" : fin ? " final" : ""}">${when}</span>
      <span class="teams"><span><b>${esc(g.away)}</b>${rec(g.away_record)}</span>${score(g.away_score)}<span><b>${esc(g.home)}</b>${rec(g.home_record)}</span>${score(g.home_score)}</span>
      ${lines ? `<span class="lines">${lines}</span>` : ""}
      <span class="ask">Ask Jaiden →</span>
    </button>`;
  }).join("");
  $$("#slateStrip .game").forEach((b) => b.addEventListener("click", () => {
    const g = games[Number(b.dataset.i)], L = slateSport.toUpperCase(), m = `${g.away} @ ${g.home}`;
    send(isLive(g) ? `${m} (${L}) is live right now. Any in-game angles worth a look?`
      : isFinal(g) ? `Recap ${m} (${L}): how did the closing line and the trends call it?`
      : `Break down ${m} (${L}) for me. Where's the value?`);
  }));
}

/* ---------------- chat ---------------- */
function addMessage(role, text) {
  welcomeEl.remove();
  const el = document.createElement("div");
  el.className = `msg ${role}`;
  if (role === "user") {
    el.innerHTML = `<div class="bubble">${esc(text)}</div>`;
  } else {
    el.innerHTML = `<div class="avatar" aria-hidden="true">J</div><div class="body">
      <details class="trail" hidden><summary><span class="tick">${ICON.check}</span><span class="t"></span>${ICON.chev}</summary><ol class="steps"></ol></details>
      <div class="bubble"></div>
      <div class="working" hidden aria-live="polite"><svg class="orb" viewBox="0 0 24 24" aria-hidden="true"><circle class="orb-track" cx="12" cy="12" r="9"/><circle class="orb-arc" cx="12" cy="12" r="9"/></svg><span class="phrase"></span><span class="where"></span></div>
      <div class="msg-actions"><button type="button" class="copy">${ICON.copy}Copy</button></div></div>`;
    el.raw = text || "";
    const bubble = $(".bubble", el);
    bubble.innerHTML = md(text);
    enhance(bubble);
    $(".copy", el).addEventListener("click", async () => {
      try { await navigator.clipboard.writeText(el.raw); toast("Copied"); } catch { toast("Couldn't copy"); }
    });
  }
  $("#messages").append(el);
  el.scrollIntoView({ block: "end" });
  return el;
}

/* Number highlights: EV / edge / CLV / ROI percentages and p-values become pills. */
const HL = /((?:[+\-−]\s?)?\d+(?:\.\d+)?%\s?(?:EV|edge|CLV|ROI|hold)\b)|(\b(?:EV|edge|CLV|ROI)\b(?:\s?(?:of|:|=))?\s?[+\-−]?\d+(?:\.\d+)?%)|(\bp\s?(?:=|<|≈)\s?0?\.\d+)/gi;
function pillClass(m) {
  if (/^p/i.test(m)) return parseFloat(m.replace(/^[^.\d]*/, "")) < 0.05 ? "pos" : "neu";
  if (/hold/i.test(m)) return "neu";
  const n = parseFloat(m.match(/[+\-−]?\s?\d+(?:\.\d+)?/)[0].replace(/\s|−/g, (c) => (c === "−" ? "-" : "")));
  return n > 0 ? "pos" : n < 0 ? "neg" : "neu";
}
function enhance(root) {
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
    acceptNode: (n) => (n.parentElement.closest("code, pre, .pill") ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT),
  });
  const nodes = [];
  while (walker.nextNode()) nodes.push(walker.currentNode);
  for (const node of nodes) {
    const text = node.nodeValue;
    HL.lastIndex = 0;
    if (!HL.test(text)) continue;
    HL.lastIndex = 0;
    const frag = document.createDocumentFragment();
    let last = 0, m;
    while ((m = HL.exec(text))) {
      frag.append(text.slice(last, m.index));
      const span = document.createElement("span");
      span.className = `pill ${pillClass(m[0])}`;
      span.textContent = m[0];
      frag.append(span);
      last = m.index + m[0].length;
    }
    frag.append(text.slice(last));
    node.replaceWith(frag);
  }
  $$("td", root).forEach((td) => { if (/^[+\-−$]?\$?\d[\d,.]*%?$|^[+\-]\d+$/.test(td.textContent.trim())) td.classList.add("n"); });
}

const input = $("#input");
const grow = () => { input.style.height = "auto"; input.style.height = Math.min(input.scrollHeight, 200) + "px"; };
input.addEventListener("input", grow);
input.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); $("#composer").requestSubmit(); } });
$("#composer").addEventListener("submit", (e) => { e.preventDefault(); send(input.value); });
$("#stop").addEventListener("click", () => chatId && fetch(`/api/chats/${chatId}/interrupt`, { method: "POST" }));

/* While Jaiden works: one compact line with a rotating status, not a live checklist. */
const QUIPS = [
  "Interrogating the closing line",
  "Removing the vig, gently",
  "Asking the sharp books what they really think",
  "Reading box scores so you don't have to",
  "Fading recency bias",
  "Running the numbers. Then running them again",
  "Ignoring a guy online with a 'lock of the century'",
  "Talking myself out of a 12-leg parlay",
  "Checking which way the wind is blowing",
  "Separating signal from noise",
  "Doing the math the books hope you skip",
  "Looking for steam",
  "Consulting 20 years of closing lines",
  "Pretending a 3-game sample means nothing",
  "Sharpening pencils",
  "Checking who's actually playing tonight",
  "Squinting at the injury report",
  "Converting vibes into probabilities",
];
const shuffle = (a) => { a = [...a]; for (let i = a.length - 1; i > 0; i--) { const j = Math.floor(Math.random() * (i + 1)); [a[i], a[j]] = [a[j], a[i]]; } return a; };
function stepLabel(ev) {
  if (/\/mnt\/memory/.test(ev.detail || "")) return { label: "Recalling what I know about you", detail: "" };
  return { label: ev.label, detail: ev.detail || "" };
}
// One shuffled deck shared across messages: no repeats until every line has been shown,
// and a new deck never starts with the line that was just on screen.
let quipDeck = [], lastQuip = "";
function nextQuip() {
  if (!quipDeck.length) {
    quipDeck = shuffle(QUIPS);
    if (quipDeck[quipDeck.length - 1] === lastQuip) quipDeck.unshift(quipDeck.pop());
  }
  return (lastQuip = quipDeck.pop());
}
function startWorking(el) {
  const box = $(".working", el), phrase = $(".phrase", box);
  let timer;
  const swap = () => {
    phrase.classList.add("out");
    setTimeout(() => { phrase.textContent = `${nextQuip()}…`; phrase.classList.remove("out"); }, 220);
    timer = setTimeout(swap, 2200 + Math.random() * 2000);  // 2.2 to 4.2 s, never a fixed beat
  };
  phrase.textContent = `${nextQuip()}…`;
  box.hidden = false;
  timer = setTimeout(swap, 2200 + Math.random() * 2000);
  return {
    step: (n, label) => { $(".where", box).textContent = label.charAt(0).toLowerCase() + label.slice(1); },
    stop: () => { clearTimeout(timer); box.hidden = true; },
  };
}

async function send(text) {
  text = (text || "").trim();
  if (!text || busy) return;
  busy = true;
  input.value = ""; grow();
  $("#send").disabled = true; $("#stop").hidden = false;
  addMessage("user", text);
  const el = addMessage("assistant", "");
  el.classList.add("busy");
  const trail = $(".trail", el), steps = $(".steps", trail), bubble = $(".bubble", el);
  const working = startWorking(el);
  const parts = new Map(); // message id -> text
  let finished = false; // the server sent "done" (otherwise the connection dropped)
  const render = () => {
    const raw = [...parts.values()].join("\n\n");
    el.raw = raw;
    bubble.innerHTML = raw.trim() ? md(raw) : "";
    enhance(bubble);
  };

  try {
    const res = await fetch("/api/chat", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ message: text, chat_id: chatId }) });
    if (res.status === 401 && me?.mode === "saas") { location.href = "/login"; return; }
    if (res.status === 402) {
      const data = await res.json().catch(() => ({}));
      bubble.innerHTML = limitCard(data.detail || "You're out of questions on your plan.", data.plan);
      parts.set("limit", "");
      el.scrollIntoView({ block: "end" });
      return;
    }
    if (!res.ok || !res.body) throw new Error((await res.json().catch(() => ({}))).detail || res.statusText);
    const reader = res.body.getReader();
    const dec = new TextDecoder();
    let buf = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      let i;
      while ((i = buf.indexOf("\n\n")) >= 0) {
        const line = buf.slice(0, i); buf = buf.slice(i + 2);
        if (!line.startsWith("data: ")) continue;
        const ev = JSON.parse(line.slice(6));
        if (ev.type === "chat") { const isNew = chatId !== ev.chat_id; chatId = ev.chat_id; if (isNew) loadHistory(); }
        else if (ev.type === "message_start") { parts.set(ev.id, ""); }
        else if (ev.type === "done") { finished = true; }
        else if (ev.type === "delta") { parts.set(ev.id, (parts.get(ev.id) || "") + ev.text); render(); }
        else if (ev.type === "message") { parts.set(ev.id, ev.text); render(); }
        else if (ev.type === "tool_start") {
          const { label, detail } = stepLabel(ev);
          const li = document.createElement("li");
          li.className = "step"; li.dataset.id = ev.id;
          li.innerHTML = `<span class="no">${steps.children.length + 1}</span><span class="lbl">${esc(label)}${detail ? `<small>${esc(detail)}</small>` : ""}</span><span class="st"></span>`;
          steps.append(li);
          working.step(steps.children.length, label);
        } else if (ev.type === "tool_end") {
          const li = steps.querySelector(`[data-id="${CSS.escape(ev.id)}"]`);
          if (li) { li.classList.add(ev.error ? "err" : "done"); $(".st", li).innerHTML = ev.error ? ICON.x : ICON.check; }
        } else if (ev.type === "error") {
          bubble.insertAdjacentHTML("beforeend", `<p class="error">${esc(ev.message)}</p>`);
        }
        el.scrollIntoView({ block: "end" });
      }
    }
  } catch (err) {
    if (!parts.size) bubble.innerHTML = "";
    bubble.insertAdjacentHTML("beforeend", `<p class="error">${esc(err.message)}</p>`);
  } finally {
    working.stop();
    el.classList.remove("busy");
    $$(".step:not(.done):not(.err) .st", steps).forEach((st) => { st.innerHTML = ICON.check; st.parentElement.classList.add("done"); });
    const n = steps.children.length;
    if (n) {
      trail.hidden = false;
      trail.open = false;
      $(".t", trail).textContent = `Researched with ${n} tool${n === 1 ? "" : "s"}`;
    }
    if (!parts.size && !$(".error", bubble)) bubble.innerHTML = `<p class="error">${finished ? "No response." : "The connection dropped before Jaiden finished. Reload this chat in a minute to see the answer, or ask again."}</p>`;
    busy = false; $("#send").disabled = false; $("#stop").hidden = true;
    loadStatus();
    loadMe();
  }
}

/* ---------------- bets ---------------- */
const tile = (k, v, s = "", hero = false) => `<div class="tile${hero ? " hero" : ""}"><div class="k">${esc(k)}</div><div class="v">${v ?? "-"}</div>${s ? `<div class="s">${esc(s)}</div>` : ""}</div>`;
const num = (v, { dec = 0, pre = "", suf = "", sign = false, color = false } = {}) => v == null ? "-"
  : `<span class="${color ? (v > 0 ? "pos" : v < 0 ? "neg" : "") : ""}" data-count="${v}" data-dec="${dec}" data-pre="${pre}" data-suf="${suf}"${sign ? ' data-sign="1"' : ""}>${v}</span>`;
let plChart;

async function loadBets() {
  const [bets, perf] = await Promise.all([api("/api/bets"), api("/api/performance")]);
  const o = perf.overall || {};
  $("#perfTiles").innerHTML =
    tile("Profit", num(o.profit, { dec: 2, pre: "$", sign: true, color: true }), `${o.bets || 0} settled bets`, true) +
    tile("ROI", num(o.roi_pct, { dec: 1, suf: "%", sign: true, color: true }), "return on amount staked", true) +
    tile("Avg CLV", num(o.avg_clv_pct, { dec: 2, suf: "%", sign: true, color: true }), o.clv_sample ? `${o.clv_sample} bets with a closing line` : "needs closing lines", true) +
    tile("Record", esc(o.record || "0-0")) +
    tile("Beat the close", num(o.beat_close_pct, { dec: 0, suf: "%" })) +
    tile("Open exposure", num(perf.open_exposure ?? 0, { dec: 0, pre: "$" }));
  $$("#perfTiles .tile").forEach((t, i) => (t.style.animationDelay = `${i * 40}ms`));
  countUp($("#perfTiles"));
  drawPL(bets);
  drawInsights(perf.insights);

  $("#betsTable").innerHTML = `<thead><tr><th>Placed</th><th>Game</th><th>Bet</th><th>Odds</th><th>Stake</th><th>Book</th><th>Close</th><th>Result</th><th>P/L</th><th></th></tr></thead><tbody>` +
    (bets.length ? bets.map((b) => `<tr>
      <td>${esc(b.placed_at.slice(0, 10))}</td><td>${esc(b.event)}</td>
      <td>${b.player ? `${esc(b.player)} ` : ""}<b>${esc(b.selection)}</b> ${b.line ?? ""}<span class="mk">${esc(b.stat ? b.stat.replace(/_/g, " ") : b.market)}</span></td>
      <td class="n">${b.odds > 0 ? "+" : ""}${b.odds}</td><td class="n">$${b.stake}</td><td>${b.book ? bookLabel(b.book) : ""}</td>
      <td class="n">${b.closing_odds ?? "-"}</td>
      <td>${b.result === "pending" ? `${b.grade_note ? `<span class="sub" title="${esc(b.grade_note)}">${b.home ? "auto " : ""}</span>` : ""}<select data-settle="${b.id}" aria-label="Settle bet"><option value="">pending</option><option>win</option><option>loss</option><option>push</option><option>void</option></select>` : `<span class="res ${esc(b.result)}">${esc(b.result)}</span>`}</td>
      <td class="n ${(b.profit || 0) > 0 ? "pos" : (b.profit || 0) < 0 ? "neg" : ""}">${b.profit == null ? "" : (b.profit >= 0 ? "+" : "") + b.profit}</td>
      <td><button class="secondary" data-del="${b.id}" title="Delete bet" aria-label="Delete bet">✕</button></td></tr>`).join("")
      : `<tr class="empty-row"><td colspan="10">No bets yet. Log one above, or tell Jaiden "log 1 unit on KC -3 at -110".</td></tr>`) + "</tbody>";
  $$("[data-settle]").forEach((s) => s.addEventListener("change", async () => {
    if (!s.value) return;
    await api(`/api/bets/${s.dataset.settle}/settle`, { method: "POST", body: JSON.stringify({ result: s.value }) });
    toast(`Settled as ${s.value}`);
    loadBets();
  }));
  $$("[data-del]").forEach((b) => b.addEventListener("click", async () => {
    if (!confirm("Delete this bet?")) return;
    await api(`/api/bets/${b.dataset.del}`, { method: "DELETE" });
    loadBets();
  }));
}

function drawInsights(ins) {
  const el = $("#insights");
  if (!ins || (!ins.leaks.length && !ins.strengths.length)) { el.hidden = true; return; }
  const line = (r) => `<li><b>${esc(r.name)}</b> <span class="sub">(${esc(r.kind)}, ${r.bets} bets)</span> ROI ${r.roi_pct == null ? "-" : (r.roi_pct > 0 ? "+" : "") + r.roi_pct.toFixed(1) + "%"}${r.avg_clv_pct == null ? "" : `, CLV ${r.avg_clv_pct > 0 ? "+" : ""}${r.avg_clv_pct.toFixed(1)}%`}</li>`;
  el.hidden = false;
  el.innerHTML = `<div class="card-head"><h2>Where you win and where you leak</h2><span class="sub">groups of ${ins.min_bets}+ bets</span></div>
    <div class="ins-grid">${ins.strengths.length ? `<div><h3 class="pos">Working</h3><ul>${ins.strengths.map(line).join("")}</ul></div>` : ""}
    ${ins.leaks.length ? `<div><h3 class="neg">Leaking</h3><ul>${ins.leaks.map(line).join("")}</ul></div>` : ""}</div>`;
}

function drawPL(bets) {
  const settled = bets.filter((b) => b.result !== "pending" && b.profit != null)
    .sort((a, b) => a.placed_at.localeCompare(b.placed_at) || a.id - b.id);
  plChart?.destroy();
  if (settled.length < 2 || !window.Chart) { $("#plCard").hidden = true; return; }
  $("#plCard").hidden = false;
  let run = 0;
  const pts = [0, ...settled.map((b) => (run = +(run + b.profit).toFixed(2)))];
  $("#plSub").textContent = `${settled.length} settled bets`;
  const line = css("--accent"), text2 = css("--text-2"), grid = css("--grid"), ref = css("--ref-line");
  const ctx = $("#plChart").getContext("2d");
  const fill = ctx.createLinearGradient(0, 0, 0, 240);
  fill.addColorStop(0, line + "33"); fill.addColorStop(1, line + "00");
  plChart = new Chart(ctx, {
    type: "line",
    data: {
      labels: ["Start", ...settled.map((b) => b.placed_at.slice(5, 10))],
      datasets: [{ data: pts, borderColor: line, backgroundColor: fill, fill: "origin", borderWidth: 2, tension: 0,
        pointRadius: 0, pointHoverRadius: 5, pointHoverBackgroundColor: line, pointHoverBorderColor: css("--surface"), pointHoverBorderWidth: 2 }],
    },
    options: {
      maintainAspectRatio: false,
      animation: reducedMotion() ? false : { duration: 600 },
      interaction: { mode: "index", intersect: false },
      plugins: {
        legend: { display: false },
        tooltip: {
          displayColors: false, padding: 10,
          callbacks: {
            title: (c) => { const b = settled[c[0].dataIndex - 1]; return b ? `${b.event} · ${b.placed_at.slice(0, 10)}` : "Start"; },
            label: (c) => { const b = settled[c.dataIndex - 1]; if (!b) return "Running total: $0"; return [`${b.selection} ${b.line ?? ""} (${b.result}, ${b.profit >= 0 ? "+" : ""}$${b.profit})`, `Running total: ${c.parsed.y >= 0 ? "+" : ""}$${c.parsed.y}`]; },
          },
        },
      },
      scales: {
        y: { ticks: { color: text2, callback: (v) => `${v < 0 ? "-" : ""}$${Math.abs(v)}` }, border: { display: false },
          grid: { color: (c) => (c.tick.value === 0 ? ref : grid), lineWidth: (c) => (c.tick.value === 0 ? 1.5 : 1) } },
        x: { ticks: { color: text2, maxTicksLimit: 8, maxRotation: 0 }, grid: { display: false }, border: { display: false } },
      },
    },
  });
}

/* log a bet: the game comes from the schedule so Jaiden can grade it and capture the closing line */
const PROP_STATS = { nba: ["points", "rebounds", "assists", "threes"], nfl: ["passing_yards", "rushing_yards", "receiving_yards", "receptions"],
  mlb: ["strikeouts", "hits", "total_bases"], nhl: ["shots_on_goal", "points", "saves"] };
let betGames = [];
const gameTime = (iso) => new Date(iso).toLocaleString("en-US", { timeZone: "America/New_York", weekday: "short", hour: "numeric", minute: "2-digit" }) + " ET";

async function loadGames() {
  const sport = $("#bfSport").value, sel = $("#bfGame");
  sel.innerHTML = `<option value="">Loading games…</option>`;
  try { betGames = await api(`/api/games?sport=${sport}`); } catch { betGames = []; }
  sel.innerHTML = betGames.length
    ? betGames.map((g, i) => `<option value="${i}">${esc(g.away)} @ ${esc(g.home)} · ${esc(gameTime(g.start))}</option>`).join("")
    : `<option value="">No upcoming ${sport.toUpperCase()} games today or tomorrow</option>`;
  window.booksReady.then((o) => { const b = $("#bfBook"); if (b.options.length < 2) b.innerHTML = `<option value="">Choose…</option>` + o.books.map((x) => `<option value="${x.key}">${esc(x.name)}</option>`).join(""); });
  $("#bfStat").innerHTML = PROP_STATS[sport].map((s) => `<option value="${s}">${s.replace(/_/g, " ")}</option>`).join("");
  syncBetForm();
}
function syncBetForm() {
  const g = betGames[Number($("#bfGame").value)], m = $("#bfMarket").value;
  const sides = m === "totals" || m === "prop" ? ["Over", "Under"] : g ? [g.away, g.home] : [];
  $("#bfSide").innerHTML = sides.map((s) => `<option>${esc(s)}</option>`).join("");
  $$("#betForm [data-prop]").forEach((el) => { el.hidden = m !== "prop"; });
  $("#bfPlayer").required = m === "prop";
  $("#bfLineWrap").hidden = m === "h2h";
  $("#bfLine").required = m !== "h2h";
  $("#bfLine").placeholder = m === "spreads" ? "-3.5 (that team's line)" : "6.5";
}
$("#bfSport").addEventListener("change", loadGames);
$("#bfGame").addEventListener("change", syncBetForm);
$("#bfMarket").addEventListener("change", syncBetForm);
$("#betForm").closest("details").addEventListener("toggle", (e) => { if (e.target.open && !betGames.length) loadGames(); });

$("#betForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = Object.fromEntries(new FormData(e.target).entries()), g = betGames[Number(f.game)];
  if (!g) { toast("Pick a game first"); return; }
  const bet = { sport: f.sport, event: `${g.away} @ ${g.home}`, home: g.home, away: g.away, commence_time: g.start, market: f.market,
    selection: f.selection, odds: Number(f.odds), stake: Number(f.stake), book: f.book,
    line: f.market === "h2h" || f.line === "" ? null : Number(f.line) };
  if (f.market === "prop") { bet.player = f.player.trim(); bet.stat = f.stat; }
  for (const k of Object.keys(bet)) if (bet[k] === "" || bet[k] === null) delete bet[k];
  try { await api("/api/bets", { method: "POST", body: JSON.stringify(bet) }); } catch (err) { toast(err.message); return; }
  e.target.reset();
  loadGames();
  toast("Bet logged. Jaiden will grade it after the game.");
  loadBets();
});

/* ---------------- profile ---------------- */
const NUM_FIELDS = ["bankroll", "unit_size", "kelly_fraction", "min_edge_pct"];

/* A multi-select dropdown: a button showing what is chosen, a searchable checklist underneath. `options` are
   {value, label, icon (html), group, hint}. get() returns the chosen values. */
function multiSelect(root, { options, selected = [], placeholder = "Select…", search = true, noun = "selected" }) {
  const chosen = new Set(selected);
  const uid = "ms" + Math.random().toString(36).slice(2, 7);
  root.classList.add("ms");
  root.innerHTML = `<button type="button" class="ms-btn" aria-haspopup="listbox" aria-expanded="false"><span class="ms-val"></span>
      <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg></button>
    <div class="ms-panel" hidden>${search ? `<input class="ms-search" type="search" placeholder="Search" aria-label="Search">` : ""}
      <div class="ms-list" role="listbox" aria-multiselectable="true" id="${uid}"></div>
      <div class="ms-foot"><button type="button" data-all>Select all</button><button type="button" data-none>Clear</button></div></div>`;
  const btn = $(".ms-btn", root), panel = $(".ms-panel", root), list = $(".ms-list", root), val = $(".ms-val", root);
  const label = (v) => options.find((o) => o.value === v);
  function summary() {
    const vals = [...chosen];
    val.innerHTML = vals.length
      ? (vals.length <= 4 ? vals.map((v) => `<span class="ms-chip">${label(v)?.icon || ""}${esc(label(v)?.label || v)}</span>`).join("")
        : `<span class="ms-count">${vals.length} ${noun}</span>`)
      : `<span class="ms-ph">${esc(placeholder)}</span>`;
  }
  function paint() {
    const q = (($(".ms-search", root)?.value) || "").toLowerCase().trim();
    let lastGroup = null, html = "";
    for (const o of options) {
      if (q && !(o.label + " " + (o.hint || "") + " " + (o.group || "")).toLowerCase().includes(q)) continue;
      if (o.group && o.group !== lastGroup) { html += `<div class="ms-group">${esc(o.group)}</div>`; lastGroup = o.group; }
      html += `<label class="ms-opt" role="option" aria-selected="${chosen.has(o.value)}"><input type="checkbox" value="${esc(o.value)}"${chosen.has(o.value) ? " checked" : ""}>
        <span class="ms-ico">${o.icon || ""}</span><span class="ms-name">${esc(o.label)}</span>${o.hint ? `<span class="ms-hint">${esc(o.hint)}</span>` : ""}</label>`;
    }
    list.innerHTML = html || `<div class="ms-empty">No matches</div>`;
  }
  const setOpen = (open) => { panel.hidden = !open; btn.setAttribute("aria-expanded", String(open)); if (open) { paint(); $(".ms-search", root)?.focus(); } };
  btn.addEventListener("click", () => setOpen(panel.hidden));
  list.addEventListener("change", (e) => {
    const cb = e.target.closest("input[type=checkbox]"); if (!cb) return;
    cb.checked ? chosen.add(cb.value) : chosen.delete(cb.value);
    cb.closest(".ms-opt").setAttribute("aria-selected", String(cb.checked)); summary();
  });
  $(".ms-search", root)?.addEventListener("input", paint);
  $("[data-all]", root).addEventListener("click", () => { options.forEach((o) => chosen.add(o.value)); paint(); summary(); });
  $("[data-none]", root).addEventListener("click", () => { chosen.clear(); paint(); summary(); });
  root.addEventListener("keydown", (e) => { if (e.key === "Escape" && !panel.hidden) { setOpen(false); btn.focus(); } });
  document.addEventListener("click", (e) => { if (!panel.hidden && !root.contains(e.target)) setOpen(false); });
  summary();
  return { get: () => [...chosen], set: (vals) => { chosen.clear(); vals.forEach((v) => chosen.add(v)); summary(); } };
}

let opts = null, pickers = {};
async function loadProfileForm() {
  const [prof, o] = await Promise.all([api("/api/profile"), window.booksReady]);
  profile = prof; opts = o;
  const form = $("#profileForm");
  for (const [k, v] of Object.entries(profile)) {
    const el = form.elements[k];
    if (el && !Array.isArray(v)) {
      if (k === "kelly_fraction" && ![...el.options].some((x) => Number(x.value) === Number(v))) el.add(new Option(`Custom (${v})`, String(v)));
      el.value = v ?? "";
    }
  }
  const upper = (s) => s.toUpperCase();
  const defs = {
    books: ["#msBooks", o.books.map((b) => ({ value: b.key, label: b.name, icon: bookBadge(b.key), hint: b.pick ? "Jaiden picks here" : "" })), "Choose your sportsbooks", "books"],
    sports: ["#msSports", o.sports.map((s) => ({ value: s, label: upper(s) })), "Choose leagues", "leagues"],
    focus: ["#msFocus", o.focus.map((f) => ({ value: f, label: f[0].toUpperCase() + f.slice(1) })), "Choose what you bet", "selected"],
    favorite_teams: ["#msTeams", o.sports.flatMap((s) => (o.teams[s] || []).map((t) => ({ value: t.code, label: t.name, group: upper(s), hint: t.code }))), "Choose teams", "teams"],
  };
  for (const [k, [sel, options, ph, noun]] of Object.entries(defs)) {
    if (pickers[k]) { pickers[k].set(profile[k] || []); continue; }
    pickers[k] = multiSelect($(sel), { options, selected: profile[k] || [], placeholder: ph, noun, search: options.length > 8 });
  }
}
$("#profileForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = Object.fromEntries(new FormData(e.target).entries());
  for (const k of NUM_FIELDS) f[k] = Number(f[k]);
  for (const k of Object.keys(pickers)) f[k] = pickers[k].get();
  profile = await api("/api/profile", { method: "PUT", body: JSON.stringify(f) });
  renderGreeting();
  toast("Profile saved");
});

/* ---------------- account, usage and billing (hosted version) ---------------- */
const PLAN_ORDER = ["free", "pro"];
function renderAccount() {
  const box = $("#account");
  if (!me || me.mode !== "saas" || !me.user) { box.hidden = true; return; }
  const u = me.usage;
  box.hidden = false;
  $("#legalLinks").hidden = false;
  $("#planName").textContent = u.plan_name + (u.status === "trialing" ? " trial" : "");
  $("#acctEmail").textContent = me.user.email;
  $("#acctEmail").title = me.user.email;
  const pct = u.limit ? Math.min(100, (u.used / u.limit) * 100) : 0;
  $("#meterFill").style.width = `${pct}%`;
  $("#meter").classList.toggle("low", u.remaining > 0 && u.remaining <= Math.max(1, Math.ceil(u.limit * 0.1)));
  $("#meter").classList.toggle("out", u.remaining <= 0);
  $("#meter").setAttribute("aria-valuenow", String(u.used));
  $("#meter").setAttribute("aria-valuemax", String(u.limit));
  const reset = u.resets_at ? ` · resets ${new Date(u.resets_at).toLocaleDateString(undefined, { month: "short", day: "numeric" })}` : "";
  $("#meterText").textContent = `${u.used} of ${u.limit} questions this ${u.period}${reset}`;
  const top = u.plan === "pro";
  $("#upgradeBtn").hidden = top || !me.billing;
  $("#upgradeBtn").textContent = u.plan === "free" ? (u.had_trial ? "Upgrade" : "Try Pro free for 7 days") : "Upgrade";
  $("#billingBtn").hidden = u.plan === "free" && !u.status;
  $("#adminLink").hidden = !me.user.is_admin;
}
async function loadMe() {
  try { me = await api("/api/me"); } catch { me = me || { mode: "local" }; }
  renderAccount();
  $("#modelsTab").hidden = !me.models;
  return me;
}
function limitCard(message, plan) {
  const can = me?.billing && plan !== "pro" && plan !== "service";
  return `<div class="limit-card"><p>${esc(message)}</p>${can ? `<div class="row">
    <button type="button" class="primary-btn" data-plans>See plans</button></div>` : ""}</div>`;
}
function openPlans() {
  const plans = me?.plans || [], cur = me?.usage?.plan || "free";
  const trial = !me?.usage?.had_trial;
  $("#plansSub").textContent = trial ? "Paid plans start with a 7-day free trial. Cancel anytime." : "Cancel anytime from Manage billing.";
  $("#pdPlans").innerHTML = plans.filter((p) => p.price).map((p) => {
    const save = p.annual_price ? Math.round((1 - p.annual_price / (p.price * 12)) * 100) : 0;
    const label = trial && cur === "free" ? "Start 7-day trial" : "Subscribe";
    return `
    <div class="pd-plan pop">
      <h3>${esc(p.name)}</h3>
      <div class="price">$${p.price}<small> / month</small></div>
      <p>${p.questions} questions a ${esc(p.period)}. ${esc(p.blurb)}.</p>
      ${p.key === cur ? `<div class="current">Your current plan</div>`
        : `<button type="button" class="primary" data-checkout="${esc(p.key)}" data-interval="month">${label}: $${p.price}/month</button>
           ${p.annual_price ? `<button type="button" class="ghost" data-checkout="${esc(p.key)}" data-interval="year">${label}: $${p.annual_price}/year (save ${save}%)</button>` : ""}`}
    </div>`;
  }).join("");
  $("#pdPlans").style.gridTemplateColumns = "1fr";
  $("#plansDialog").showModal();
}
async function checkout(plan, btn, interval = "month") {
  if (btn) btn.disabled = true;
  try { const { url } = await api("/api/billing/checkout", { method: "POST", body: JSON.stringify({ plan, interval }) }); location.href = url; }
  catch (e) { toast(e.message); if (btn) btn.disabled = false; }
}
document.addEventListener("click", (e) => {
  if (e.target.closest("[data-plans]")) openPlans();
  const c = e.target.closest("[data-checkout]");
  if (c) checkout(c.dataset.checkout, c, c.dataset.interval || "month");
});
$("#upgradeBtn").addEventListener("click", () => {
  const u = me?.usage;
  if (u && u.plan !== "free" && u.status) return $("#billingBtn").click();  // paid plan changes happen in Stripe's portal
  openPlans();
});
$("#billingBtn").addEventListener("click", async (e) => {
  e.target.disabled = true;
  try { const { url } = await api("/api/billing/portal", { method: "POST" }); location.href = url; }
  catch (err) { toast(err.message); e.target.disabled = false; }
});
$("#logoutBtn").addEventListener("click", async () => {
  await fetch("/api/auth/logout", { method: "POST" }).catch(() => {});
  location.href = "/";
});

/* ---------------- boot ---------------- */
(async () => {
  await loadMe();
  const billing = new URLSearchParams(location.search).get("billing");
  if (billing) {
    history.replaceState(null, "", location.pathname);
    if (billing === "success") toast(me?.usage?.status === "trialing" ? "Your trial has started. Enjoy!" : "You're all set. Thanks!");
    if (billing === "success" && me?.usage?.plan === "free") setTimeout(loadMe, 2500);  // the webhook can land a moment later
  }
  try { profile = await api("/api/profile"); } catch { profile = {}; }
  renderGreeting();
  loadSlate().catch(() => ($("#slate").hidden = true));
  loadStatus();
  loadHistory();
})();
