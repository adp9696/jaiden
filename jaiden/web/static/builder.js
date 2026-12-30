/* Model builder: pick a league, move the sliders, see how it would have done, save it. */
(() => {
  const NAMES = { nfl: "NFL", nba: "NBA", mlb: "MLB", nhl: "NHL" };
  const DEFAULT = 5;
  let info = null, sport = null, editing = null, timer = null, asked = 0, recheck = null;
  const drafts = {};                      // unsaved slider positions per league
  const signed = (v, d = 1) => (v > 0 ? "+" : "") + Number(v).toFixed(d);
  const dollars = (units) => { const d = Math.round(units * 100); return `${d > 0 ? "+" : d < 0 ? "-" : ""}$${Math.abs(d).toLocaleString("en-US")}`; };   // $100 a bet
  const word = (v) => (v == 0 ? "Off" : v <= 3 ? "A little" : v <= 6 ? "Some" : "A lot");
  const league = () => info.leagues.find((l) => l.sport === sport);
  const day = (iso) => new Date(iso + "T12:00:00").toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
  const seasonName = (s) => (sport === "nba" || sport === "nhl" ? `${s - 1}-${String(s).slice(2)}` : String(s));

  window.loadModels = async () => {
    info = await api("/api/models");
    if (!sport) sport = (info.leagues.find((l) => l.open) || info.leagues[0]).sport;
    render();
    watch();
  };

  /* While a league is being set up, look again every 30 seconds and open it without a reload. */
  function watch() {
    clearTimeout(recheck);
    if (!info.leagues.some((l) => l.state === "setup")) return;
    recheck = setTimeout(async () => {
      if ($("#view-models").classList.contains("active") && !document.hidden) {
        try {
          const was = league(), next = await api("/api/models");
          info = next;
          if (JSON.stringify(was) === JSON.stringify(league())) renderLeagues(); else render();
        } catch { /* try again next time */ }
      }
      watch();
    }, 30000);
  }

  function soonText(l) {
    const n = NAMES[l.sport];
    if (l.state === "setup") return `Setting up ${n}. This usually takes 10 to 30 minutes after an update. The page will open it when it's ready.`;
    if (l.state === "failed") return `${n} setup didn't finish. It will try again overnight.${l.error ? ` (${l.error})` : ""}`;
    return `${n} models are coming. Jaiden needs ${l.needs} seasons of past odds and has ${l.seasons.toFixed(1)} so far.`;
  }

  function renderLeagues() {
    $("#mbLeagues").innerHTML = info.leagues.map((l) => `<button type="button" role="tab" data-league="${l.sport}"
      aria-selected="${l.sport === sport}">${NAMES[l.sport]}${l.open ? "" : `<small>${l.state === "setup" ? "Setting up" : "Soon"}</small>`}</button>`).join("");
  }

  function render() {
    renderLeagues();
    const l = league();
    $("#mbSoon").hidden = l.open;
    $("#mbGrid").hidden = !l.open;
    if (!l.open) $("#mbSoonText").textContent = soonText(l);
    $("#mbMarket").textContent = l.market === "spread" ? "Bets on the point spread" : "Bets on who wins";
    const w = drafts[sport] ||= Object.fromEntries(l.factors.map((f) => [f.key, DEFAULT]));
    $("#mbSliders").innerHTML = l.factors.map((f) => `
      <div class="mb-slider">
        <span class="mb-name">${esc(f.label)}</span>
        <span class="mb-val"><small id="word-${f.key}">${word(w[f.key])}</small><output id="out-${f.key}">${w[f.key]}</output></span>
        <p id="about-${f.key}">${esc(f.about)}</p>
        <input type="range" min="0" max="10" step="1" value="${w[f.key]}" data-factor="${f.key}" aria-label="${esc(f.label)}" aria-describedby="about-${f.key}" style="--fill:${w[f.key] * 10}%">
      </div>`).join("");
    renderMine();
    if (l.open) test(0);
  }

  function renderMine() {
    const full = info.models.length >= info.limit;
    $("#mbMine").innerHTML = info.models.length ? info.models.map((m) => `
      <button type="button" class="mb-chip${editing?.id === m.id ? " on" : ""}" data-model="${m.id}"><b>${esc(m.name)}</b><small>${NAMES[m.sport]}</small></button>`).join("")
      + `<button type="button" class="mb-chip new${editing ? "" : " on"}" data-new>New model</button>` : "";
    $("#mbMineWrap").hidden = !info.models.length;
    $("#mbCount").textContent = `${info.models.length} of ${info.limit}`;
    $("#mbSave").textContent = editing ? "Save changes" : "Save model";
    $("#mbSave").disabled = !editing && full;
    $("#mbDelete").hidden = !editing;
    $("#mbNote").textContent = editing ? "Changing the sliders starts this model's record over."
      : full ? "You've used all your models. Delete one to save another." : "";
    if (document.activeElement !== $("#mbName")) $("#mbName").value = editing ? editing.name : $("#mbName").value;
  }

  /* ------------ past results ------------ */
  function test(wait = 140) {
    clearTimeout(timer);
    timer = setTimeout(async () => {
      const mine = ++asked, body = JSON.stringify({ sport, weights: drafts[sport] });
      if (!Object.values(drafts[sport]).some(Boolean)) return message("Move at least one slider above 0.");
      try {
        const r = await api("/api/models/test", { method: "POST", body });
        if (mine === asked) results(r);
      } catch (e) { if (mine === asked) message(e.message); }
    }, wait);
  }
  function message(text) { asked++; $("#mbMini").innerHTML = $("#mbSince").textContent = ""; $("#mbResults").innerHTML = `<p class="mb-empty">${esc(text)}</p>`; }

  function results(r) {
    if (!r.bets) return message("These settings found no bets. Try moving the sliders.");
    const tone = r.units > 0 ? "good" : r.units < 0 ? "bad" : "";
    const record = `${r.wins}-${r.losses}${r.pushes ? `-${r.pushes}` : ""}`;
    const since = `Since ${seasonName(r.seasons.at(-1).season)}`;
    $("#mbSince").textContent = since;
    $("#mbMini").innerHTML = `<span>${since}</span><span><b class="${tone}">${dollars(r.units)}</b> · ${record}</span>`;
    const open = $$("#mbResults details").map((d) => d.open);
    $("#mbResults").innerHTML = `
      <div class="mb-stats">
        <div><span>${r.units < 0 ? "Money lost" : "Money made"}</span><b class="${tone}">${dollars(r.units)}</b></div>
        <div><span>Bets won</span><b>${r.wins}</b></div>
        <div><span>Bets lost</span><b>${r.losses}</b></div>
      </div>
      <p class="mb-if">If you bet $100 on every pick.${r.pushes ? ` ${r.pushes} tied, so you got your money back.` : ""}</p>
      <p class="mb-verdict ${r.verdict.key}">${esc(r.verdict.text)}</p>
      ${league().thin ? `<p class="mb-verdict">${NAMES[sport]} only has about ${league().seasons.toFixed(1)} seasons of past odds, so trust this less.</p>` : ""}
      <div class="mb-chart"><svg id="mbChart" viewBox="0 0 520 190" role="img" aria-label="Money won or lost over past seasons, ending at ${dollars(r.units)}"></svg><div class="mb-tip" id="mbTip"></div></div>
      <details><summary>By season</summary><div class="table-wrap"><table class="mb-table"><thead><tr><th>Season</th><th>Won-lost${r.pushes ? "-tied" : ""}</th><th>Money</th></tr></thead><tbody>
        ${r.seasons.map((s) => `<tr><td>${seasonName(s.season)}</td><td>${s.wins}-${s.losses}${s.pushes ? `-${s.pushes}` : ""}</td><td class="${s.units > 0 ? "good" : s.units < 0 ? "bad" : ""}">${dollars(s.units)}</td></tr>`).join("")}
      </tbody></table></div></details>
      <details><summary>Latest picks</summary><ul class="mb-bets">
        ${r.recent.map((b) => `<li><span class="mb-res ${b.result}">${b.result === "won" ? "Won" : b.result === "lost" ? "Lost" : "Tied"}</span>
          <div><b>${esc(b.team)} ${r.market === "spread" ? (b.line === 0 ? "pick'em" : signed(b.line).replace(".0", "")) : signed(b.price, 0)}</b>
          <small>${esc(b.away)} at ${esc(b.home)}, ${day(b.day)}. ${r.market === "spread" ? margin(b) : `Your model gave ${esc(b.team)} a ${b.model}% chance to win.`}</small></div></li>`).join("")}
      </ul></details>
      <p class="mb-fine">Up to ${r.limit} bets a ${r.per}. ${r.market === "spread" ? "A win pays $91 and a loss costs $100. " : "Wins pay the odds from that day. "}Injuries are not counted. Good past results often don't last.</p>`;
    $$("#mbResults details").forEach((d, i) => { d.open = !!open[i]; });     // moving a slider doesn't close them
    chart($("#mbChart"), $("#mbTip"), r.curve);
  }
  function margin(b) {
    const t = esc(b.team), most = Math.ceil(b.line) - 1;            // the biggest loss that still wins the bet
    const need = b.line < 0 ? `win by ${Math.floor(-b.line) + 1} or more` : most > 0 ? `win, or lose by ${most} or less` : "win";
    const thought = Math.abs(b.model) < 0.05 ? "Your model expected a tie." : `Your model expected ${t} to ${b.model > 0 ? "win" : "lose"} by ${Math.abs(b.model).toFixed(1)}.`;
    return `${t} had to ${need}. ${thought}`;
  }

  function chart(svg, tip, pts) {
    if (pts.length < 2) { svg.parentElement.hidden = true; return; }
    const W = 520, H = 190, L = 58, R = 10, T = 10, B = 24;
    const ys = pts.map((p) => p.units);
    let lo = Math.min(0, ...ys), hi = Math.max(0, ...ys);
    const pad = (hi - lo) * 0.08 || 1; lo -= pad; hi += pad;
    const x = (i) => L + (pts[i].bets - pts[0].bets) / (pts.at(-1).bets - pts[0].bets || 1) * (W - L - R);
    const y = (v) => T + (1 - (v - lo) / (hi - lo)) * (H - T - B);
    const step = [1, 2, 5, 10, 20, 25, 50, 100, 200, 500].find((s) => (hi - lo) / s <= 4) || 1000;
    let g = "";
    for (let v = Math.ceil(lo / step) * step; v <= hi; v += step)
      g += `<line class="${v === 0 ? "zero" : "grid"}" x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}"/><text class="tick" x="${L - 6}" y="${y(v) + 4}" text-anchor="end">${dollars(v).replace("+", "")}</text>`;
    g += `<text class="tick" x="${L}" y="${H - 6}">${esc(pts[0].day.slice(0, 4))}</text><text class="tick" x="${W - R}" y="${H - 6}" text-anchor="end">${esc(pts.at(-1).day.slice(0, 4))}</text>`;
    g += `<polyline class="line" points="${pts.map((p, i) => `${x(i)},${y(p.units)}`).join(" ")}"/><circle class="dot" r="4" style="display:none"/>`;
    svg.innerHTML = g;
    const dot = $(".dot", svg);
    svg.onpointermove = (e) => {
      const r = svg.getBoundingClientRect(), px = (e.clientX - r.left) / r.width * W;
      let i = 0;
      for (let k = 1; k < pts.length; k++) if (Math.abs(x(k) - px) < Math.abs(x(i) - px)) i = k;
      dot.style.display = ""; dot.setAttribute("cx", x(i)); dot.setAttribute("cy", y(pts[i].units));
      tip.style.display = "block";
      tip.innerHTML = `<b>${dollars(pts[i].units)}</b> after ${pts[i].bets} bets<br>${day(pts[i].day)}`;
      tip.style.left = `${Math.min(r.width - 160, Math.max(0, e.clientX - r.left + 10))}px`;
      tip.style.top = `${Math.max(0, e.clientY - r.top - 54)}px`;
    };
    svg.onpointerleave = () => { tip.style.display = dot.style.display = "none"; };
  }

  /* ------------ events ------------ */
  $("#mbLeagues").addEventListener("click", (e) => {
    const b = e.target.closest("[data-league]");
    if (!b || b.dataset.league === sport) return;
    sport = b.dataset.league;
    editing = null;
    $("#mbName").value = "";
    render();
  });
  $("#mbSliders").addEventListener("input", (e) => {
    const k = e.target.dataset.factor;
    if (!k) return;
    drafts[sport][k] = Number(e.target.value);
    e.target.style.setProperty("--fill", `${e.target.value * 10}%`);
    $(`#out-${k}`).textContent = e.target.value;
    $(`#word-${k}`).textContent = word(Number(e.target.value));
    test();
  });
  $("#mbMine").addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (!b) return;
    editing = b.dataset.model ? info.models.find((m) => m.id === Number(b.dataset.model)) : null;
    if (editing) { sport = editing.sport; drafts[sport] = { ...editing.weights }; }
    else delete drafts[sport];
    $("#mbName").value = editing ? editing.name : "";
    render();
  });
  $("#mbForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const body = JSON.stringify({ sport, name: $("#mbName").value, weights: drafts[sport] });
    $("#mbSave").disabled = true;
    try {
      editing = await api(editing ? `/api/models/${editing.id}` : "/api/models", { method: editing ? "PUT" : "POST", body });
      info = await api("/api/models");
      toast("Model saved");
    } catch (err) { toast(err.message); }
    $("#mbSave").disabled = false;
    renderMine();
  });
  $("#mbDelete").addEventListener("click", async () => {
    if (!editing || !confirm(`Delete "${editing.name}"? It will stop betting. Any record it has stays public.`)) return;
    try {
      await api(`/api/models/${editing.id}`, { method: "DELETE" });
      editing = null;
      $("#mbName").value = "";
      info = await api("/api/models");
      toast("Model deleted");
    } catch (err) { toast(err.message); }
    renderMine();
  });
})();
