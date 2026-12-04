/* Jaiden frontend: chat over SSE, Trend Lab, bet tracker, profile. */
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const md = (s) => (window.marked && window.DOMPurify) ? DOMPurify.sanitize(marked.parse(s || "")) : `<p>${esc(s).replace(/\n/g, "<br>")}</p>`;
const css = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();

let chatId = null;
let busy = false;

/* ---------------- navigation ---------------- */
function show(view) {
  $$(".tabs button").forEach((b) => b.classList.toggle("active", b.dataset.view === view));
  $$(".view").forEach((v) => v.classList.toggle("active", v.id === `view-${view}`));
  $("#sidebar").classList.remove("open");
  if (view === "bets") loadBets();
  if (view === "profile") loadProfile();
}
$$(".tabs button").forEach((b) => b.addEventListener("click", () => show(b.dataset.view)));
$("#menu").addEventListener("click", () => $("#sidebar").classList.toggle("open"));

async function api(path, opts = {}) {
  const r = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.detail || r.statusText);
  return data;
}

/* ---------------- status + history ---------------- */
async function loadStatus() {
  try {
    const s = await api("/api/status");
    const c = s.odds_credits || {};
    $("#status").innerHTML = `
      <div><span class="dot" style="background:${s.provisioned ? "var(--good)" : "var(--bad)"}"></span>${s.provisioned ? "Agent ready" : "Run scripts/provision.py"}</div>
      <div><span class="dot" style="background:${s.odds_api_key ? "var(--good)" : "var(--bad)"}"></span>${s.odds_api_key ? `Odds API: ${c.remaining ?? "?"} credits left` : "No Odds API key (live odds off)"}</div>
      <div><span class="dot" style="background:${s.snapshots ? "var(--good)" : "var(--text-2)"}"></span>Line snapshots ${s.snapshots ? "on" : "off"}</div>`;
  } catch { /* ignore */ }
}
async function loadHistory() {
  const chats = await api("/api/chats").catch(() => []);
  $("#history").innerHTML = chats.map((c) => `<li data-id="${esc(c.chat_id)}" class="${c.chat_id === chatId ? "active" : ""}" title="${esc(c.title)}">${esc(c.title)}</li>`).join("");
  $$("#history li").forEach((li) => li.addEventListener("click", () => openChat(li.dataset.id)));
}
async function openChat(id) {
  chatId = id;
  show("chat");
  const msgs = await api(`/api/chats/${id}/messages`);
  $("#messages").innerHTML = "";
  for (const m of msgs) addMessage(m.role, m.content);
  loadHistory();
}
$("#newChat").addEventListener("click", () => {
  chatId = null;
  $("#messages").innerHTML = "";
  $("#messages").append(welcomeEl);
  show("chat");
  loadHistory();
});

/* ---------------- chat ---------------- */
const welcomeEl = $("#welcome");
$$("#suggestions button").forEach((b) => b.addEventListener("click", () => send(b.textContent)));

function addMessage(role, text) {
  welcomeEl.remove();
  const el = document.createElement("div");
  el.className = `msg ${role}`;
  el.innerHTML = role === "user" ? `<div class="bubble">${esc(text)}</div>` : `<div class="tools"></div><div class="bubble">${md(text)}</div>`;
  $("#messages").append(el);
  el.scrollIntoView({ block: "end" });
  return el;
}

const input = $("#input");
input.addEventListener("input", () => { input.style.height = "auto"; input.style.height = Math.min(input.scrollHeight, 180) + "px"; });
input.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); $("#composer").requestSubmit(); } });
$("#composer").addEventListener("submit", (e) => { e.preventDefault(); send(input.value); });
$("#stop").addEventListener("click", () => chatId && fetch(`/api/chats/${chatId}/interrupt`, { method: "POST" }));

async function send(text) {
  text = (text || "").trim();
  if (!text || busy) return;
  busy = true;
  input.value = ""; input.style.height = "auto";
  $("#send").disabled = true; $("#stop").hidden = false;
  addMessage("user", text);
  const el = addMessage("assistant", "");
  const tools = $(".tools", el), bubble = $(".bubble", el);
  bubble.innerHTML = `<p class="thinking">Researching…</p>`;
  const parts = new Map(); // message id -> text
  const render = () => { bubble.innerHTML = md([...parts.values()].join("\n\n")) || `<p class="thinking">Researching…</p>`; };

  try {
    const res = await fetch("/api/chat", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ message: text, chat_id: chatId }) });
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
        else if (ev.type === "delta") { parts.set(ev.id, (parts.get(ev.id) || "") + ev.text); render(); }
        else if (ev.type === "message") { parts.set(ev.id, ev.text); render(); }
        else if (ev.type === "tool_start") {
          const c = document.createElement("span");
          c.className = "chip"; c.dataset.id = ev.id;
          c.innerHTML = `<span class="spin"></span><span>${esc(ev.label)}</span>${ev.detail ? `<span class="detail">${esc(ev.detail)}</span>` : ""}`;
          tools.append(c);
        } else if (ev.type === "tool_end") {
          const c = tools.querySelector(`[data-id="${CSS.escape(ev.id)}"]`);
          if (c) c.classList.add(ev.error ? "err" : "done");
        } else if (ev.type === "error") {
          bubble.insertAdjacentHTML("beforeend", `<p class="error">${esc(ev.message)}</p>`);
        }
        el.scrollIntoView({ block: "end" });
      }
    }
  } catch (err) {
    bubble.insertAdjacentHTML("beforeend", `<p class="error">${esc(err.message)}</p>`);
  } finally {
    $$(".chip:not(.done):not(.err)", tools).forEach((c) => c.classList.add("done"));
    if (!parts.size && !$(".error", bubble)) bubble.innerHTML = `<p class="error">No response.</p>`;
    busy = false; $("#send").disabled = false; $("#stop").hidden = true;
    loadStatus();
  }
}

/* ---------------- Trend Lab ---------------- */
let chart;
function labArgs() {
  const f = Object.fromEntries(new FormData($("#labForm")).entries());
  const filters = {};
  for (const k of ["location", "role", "after"]) if (f[k]) filters[k] = f[k];
  for (const k of ["spread_min", "spread_max", "total_min", "total_max", "wind_min", "season_min"]) if (f[k] !== "") filters[k] = Number(f[k]);
  for (const k of ["div_game", "primetime"]) if (f[k]) filters[k] = f[k] === "true";
  if (f.rest === "off_bye") filters.off_bye = true;
  if (f.rest === "short") filters.rest_max = 5;
  if (f.rest === "b2b") filters.back_to_back = true;
  if (f.rest === "opp_b2b") filters.opp_back_to_back = true;
  const args = { sport: f.sport, bet_type: f.bet_type, filters };
  if (f.team) args.team = f.team;
  if (f.bet_type === "ou") args.side = f.side;
  return args;
}
const tile = (k, v, s = "") => `<div class="tile"><div class="k">${esc(k)}</div><div class="v">${v ?? "-"}</div>${s ? `<div class="s">${esc(s)}</div>` : ""}</div>`;
const pct = (x) => (x == null ? "-" : `${x}%`);

$("#labForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const out = $("#labOut");
  out.innerHTML = `<p class="thinking">Crunching history…</p>`;
  try {
    const d = await api("/api/tools/team_trends", { method: "POST", body: JSON.stringify(labArgs()) });
    const r = d.result;
    const L = d.league_same_situation;
    const roi = r["roi_pct_at_-110"] ?? r.roi_pct;
    out.innerHTML = `
      <div class="tiles">
        ${tile("Record", esc(r.record), `${d.team} · ${d.seasons || ""}`)}
        ${tile("Win rate", pct(r.win_pct), r.ci95_win_pct ? `95% CI ${r.ci95_win_pct[0]}–${r.ci95_win_pct[1]}%` : "")}
        ${tile("ROI", roi == null ? "-" : `<span class="${roi >= 0 ? "pos" : "neg"}">${roi > 0 ? "+" : ""}${roi}%</span>`, r.bet === "ml" ? "at actual moneylines" : "at -110")}
        ${tile("p-value", r.p_value ?? "-", "vs. break-even, one-sided")}
        ${tile("Last 3 seasons", esc(r.last_3_seasons?.record || "-"), r.last_3_seasons ? pct(r.last_3_seasons.win_pct) : "")}
        ${L ? tile("League, same spot", esc(L.record), `${pct(L.win_pct)} · p ${L.p_value ?? "-"}`) : ""}
      </div>
      <div class="verdict"><b>Verdict:</b> ${esc(r.verdict)}${r.split_halves_win_pct ? ` · first/second half of sample: ${r.split_halves_win_pct.map(pct).join(" / ")}` : ""}</div>
      ${r.by_season ? `<div class="card chart-card"><canvas id="seasonChart" aria-label="Win rate by season"></canvas></div>` : ""}
      ${r.recent_games?.length ? `<div class="table-wrap"><table class="data"><thead><tr><th>Date</th><th>Team</th><th>Opp</th><th>Venue</th><th>Score</th><th>Line</th><th>Total</th><th>Result</th></tr></thead><tbody>
        ${r.recent_games.slice().reverse().map((g) => `<tr><td>${g.date}</td><td>${esc(g.team)}</td><td>${esc(g.opp)}</td><td>${g.home ? "home" : "away"}</td><td>${g.score}</td><td>${g.line ?? "-"}</td><td>${g.total ?? "-"}</td><td class="${g.result === "W" ? "pos" : g.result === "L" ? "neg" : ""}">${g.result}</td></tr>`).join("")}
      </tbody></table></div>` : ""}`;
    if (r.by_season) drawSeasons(r.by_season, r.bet);
  } catch (err) {
    out.innerHTML = `<p class="error">${esc(err.message)}</p>`;
  }
});

function drawSeasons(bySeason, bet) {
  if (!window.Chart) return;
  const labels = Object.keys(bySeason);
  const recs = Object.values(bySeason).map((s) => s.split("-").map(Number));
  const vals = recs.map(([w, l]) => (w + l ? +(100 * w / (w + l)).toFixed(1) : null));
  const be = bet === "ml" || bet === "su" ? 50 : 52.4;
  chart?.destroy();
  const text2 = css("--text-2"), border = css("--border");
  chart = new Chart($("#seasonChart"), {
    type: "bar",
    data: {
      labels,
      datasets: [
        { label: "Win %", data: vals, backgroundColor: css("--series-1"), borderRadius: { topLeft: 4, topRight: 4 }, borderSkipped: "bottom", maxBarThickness: 24 },
        { type: "line", label: `Break-even ${be}%`, data: labels.map(() => be), borderColor: css("--ref-line"), borderDash: [5, 4], borderWidth: 1.5, pointRadius: 0, pointHitRadius: 0 },
      ],
    },
    options: {
      maintainAspectRatio: false,
      plugins: {
        legend: { labels: { color: text2, boxWidth: 12 } },
        title: { display: true, text: "Win rate by season", color: css("--text"), align: "start" },
        tooltip: { callbacks: { label: (c) => c.datasetIndex === 0 ? `${c.parsed.y}% (${Object.values(bySeason)[c.dataIndex]})` : c.dataset.label } },
      },
      scales: {
        y: { min: 0, max: 100, ticks: { color: text2, callback: (v) => v + "%" }, grid: { color: border } },
        x: { ticks: { color: text2 }, grid: { display: false } },
      },
    },
  });
}

$("#scanBtn").addEventListener("click", async () => {
  const out = $("#labOut");
  const sport = new FormData($("#labForm")).get("sport");
  out.innerHTML = `<p class="thinking">Testing every situational combination for upcoming ${sport.toUpperCase()} games…</p>`;
  try {
    const d = await api("/api/tools/scan_slate", { method: "POST", body: JSON.stringify({ sport }) });
    if (d.note) { out.innerHTML = `<p>${esc(d.note)}</p>`; return; }
    const rows = (list) => list.map((a) => `<tr><td>${esc(a.game)}</td><td><b>${esc(a.pick)}</b></td><td>${esc(a.situation)}</td><td>${a.record}</td><td>${a.win_pct}%</td><td class="${a["roi_pct_at_-110"] >= 0 ? "pos" : "neg"}">${a["roi_pct_at_-110"]}%</td><td>${a.p_value}</td><td>${a.last_3_seasons}</td><td>${a.halves_win_pct.join(" / ")}</td></tr>`).join("");
    const head = `<thead><tr><th>Game</th><th>Pick</th><th>Situation</th><th>Record</th><th>Win%</th><th>ROI</th><th>p</th><th>Last 3 yrs</th><th>Halves</th></tr></thead>`;
    out.innerHTML = `
      <div class="verdict"><b>${d.survived_fdr}</b> angle(s) survived multiple-testing correction out of <b>${d.tested}</b> tested across ${d.games_scanned.length} games. ${esc(d.method)}</div>
      ${d.angles.length ? `<h3>Angles</h3><div class="table-wrap"><table class="data">${head}<tbody>${rows(d.angles)}</tbody></table></div>` : ""}
      ${d.exploratory_leans?.length ? `<h3>Exploratory leans</h3><p class="thinking">Individually significant and stable across both halves, but not strong enough to survive correction for the number of tests. Treat as context, not a bet on their own.</p><div class="table-wrap"><table class="data">${head}<tbody>${rows(d.exploratory_leans)}</tbody></table></div>` : ""}`;
  } catch (err) {
    out.innerHTML = `<p class="error">${esc(err.message)}</p>`;
  }
});

/* ---------------- bets ---------------- */
async function loadBets() {
  const [bets, perf] = await Promise.all([api("/api/bets"), api("/api/performance")]);
  const o = perf.overall || {};
  $("#perfTiles").innerHTML =
    tile("Record", esc(o.record || "0-0"), `${o.bets || 0} settled`) +
    tile("Profit", o.profit == null ? "-" : `<span class="${o.profit >= 0 ? "pos" : "neg"}">${o.profit >= 0 ? "+" : ""}$${o.profit}</span>`) +
    tile("ROI", pct(o.roi_pct)) +
    tile("Avg CLV", o.avg_clv_pct == null ? "-" : `${o.avg_clv_pct}%`, o.clv_sample ? `${o.clv_sample} bets with a closing line` : "needs closing lines") +
    tile("Beat the close", pct(o.beat_close_pct)) +
    tile("Open exposure", `$${perf.open_exposure ?? 0}`);
  $("#betsTable").innerHTML = `<thead><tr><th>Placed</th><th>Game</th><th>Bet</th><th>Odds</th><th>Stake</th><th>Book</th><th>Close</th><th>Result</th><th>P/L</th><th></th></tr></thead><tbody>` +
    bets.map((b) => `<tr>
      <td>${esc(b.placed_at.slice(0, 10))}</td><td>${esc(b.event)}</td>
      <td>${esc(b.selection)} ${b.line ?? ""} <span class="thinking">${esc(b.market)}</span></td>
      <td>${b.odds > 0 ? "+" : ""}${b.odds}</td><td>$${b.stake}</td><td>${esc(b.book || "")}</td>
      <td>${b.closing_odds ?? "-"}</td>
      <td>${b.result === "pending" ? `<select data-settle="${b.id}"><option value="">pending</option><option>win</option><option>loss</option><option>push</option><option>void</option></select>` : esc(b.result)}</td>
      <td class="${(b.profit || 0) >= 0 ? "pos" : "neg"}">${b.profit == null ? "" : (b.profit >= 0 ? "+" : "") + b.profit}</td>
      <td><button class="secondary" data-del="${b.id}" title="Delete">✕</button></td></tr>`).join("") + "</tbody>";
  $$("[data-settle]").forEach((s) => s.addEventListener("change", async () => {
    if (!s.value) return;
    await api(`/api/bets/${s.dataset.settle}/settle`, { method: "POST", body: JSON.stringify({ result: s.value }) });
    loadBets();
  }));
  $$("[data-del]").forEach((b) => b.addEventListener("click", async () => {
    if (!confirm("Delete this bet?")) return;
    await api(`/api/bets/${b.dataset.del}`, { method: "DELETE" });
    loadBets();
  }));
}
$("#betForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = Object.fromEntries(new FormData(e.target).entries());
  const bet = { ...f, odds: Number(f.odds), stake: Number(f.stake), line: f.line === "" ? null : Number(f.line) };
  for (const k of Object.keys(bet)) if (bet[k] === "" || bet[k] === null) delete bet[k];
  await api("/api/bets", { method: "POST", body: JSON.stringify(bet) });
  e.target.reset();
  loadBets();
});

/* ---------------- profile ---------------- */
const LIST_FIELDS = ["sports", "books", "focus", "favorite_teams"];
const NUM_FIELDS = ["bankroll", "unit_size", "kelly_fraction", "min_edge_pct"];
async function loadProfile() {
  const p = await api("/api/profile");
  const form = $("#profileForm");
  for (const [k, v] of Object.entries(p)) {
    const el = form.elements[k];
    if (el) el.value = Array.isArray(v) ? v.join(", ") : v ?? "";
  }
}
$("#profileForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = Object.fromEntries(new FormData(e.target).entries());
  for (const k of LIST_FIELDS) f[k] = f[k].split(",").map((s) => s.trim().toLowerCase()).filter(Boolean);
  for (const k of NUM_FIELDS) f[k] = Number(f[k]);
  f.favorite_teams = f.favorite_teams.map((s) => s.toUpperCase());
  await api("/api/profile", { method: "PUT", body: JSON.stringify(f) });
  $("#profileSaved").hidden = false;
  setTimeout(() => ($("#profileSaved").hidden = true), 1500);
});

loadStatus();
loadHistory();
