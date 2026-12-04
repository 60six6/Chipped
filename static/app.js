const CLUB_COLORS = {
  ARS: { primary: "#EF0107", secondary: "#FFFFFF", pattern: "sleeves" },
  AVL: { primary: "#670E36", secondary: "#95BFE5", pattern: "sleeves" },
  BOU: { primary: "#DA291C", secondary: "#000000", pattern: "halves" },
  BRE: { primary: "#E30613", secondary: "#FFFFFF", pattern: "stripes" },
  BHA: { primary: "#0057B8", secondary: "#FFFFFF", pattern: "stripes" },
  CHE: { primary: "#034694", secondary: "#FFFFFF", pattern: "solid" },
  COV: { primary: "#63B1E5", secondary: "#002D62", pattern: "solid" },
  CRY: { primary: "#1B458F", secondary: "#C4122E", pattern: "stripes" },
  EVE: { primary: "#003399", secondary: "#FFFFFF", pattern: "solid" },
  FUL: { primary: "#FFFFFF", secondary: "#000000", pattern: "sleeves" },
  HUL: { primary: "#F5A12D", secondary: "#111111", pattern: "halves" },
  IPS: { primary: "#0033A0", secondary: "#FFFFFF", pattern: "solid" },
  LEE: { primary: "#FFFFFF", secondary: "#1D428A", pattern: "solid" },
  LIV: { primary: "#C8102E", secondary: "#F6EB61", pattern: "solid" },
  MCI: { primary: "#6CABDD", secondary: "#FFFFFF", pattern: "solid" },
  MUN: { primary: "#DA291C", secondary: "#FBE122", pattern: "solid" },
  NEW: { primary: "#241F20", secondary: "#FFFFFF", pattern: "stripes" },
  NFO: { primary: "#DD0000", secondary: "#FFFFFF", pattern: "solid" },
  SUN: { primary: "#EB172B", secondary: "#FFFFFF", pattern: "sleeves" },
  TOT: { primary: "#FFFFFF", secondary: "#132257", pattern: "solid" },
};

function readStore(key, fallback = "") {
  try {
    return localStorage.getItem(key) || fallback;
  } catch (_) {
    return fallback;
  }
}

function writeStore(key, val) {
  try {
    if (!val) localStorage.removeItem(key);
    else localStorage.setItem(key, String(val));
  } catch (_) {}
}

const state = {
  view: "hub",
  teamId: readStore("chipped_team_id", ""),
  transferMode: "combined",
  activeLeagueId: null,
  dashboard: null,
  playersPool: [],
  myTeam: null,
  accuracy: null,
  changelog: [],
  refId: readStore("chipped_ref_id", ""),
  phone: readStore("chipped_phone", ""),
  gw: null,
  deadline: "",
  priceKes: 20,
  isPro: false,
  confirmNotice: "",
  pollTimer: null,
  countdownTimer: null,
};

function esc(v) {
  return String(v ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function fdrColor(fdr) {
  const n = Number(fdr || 3);
  if (n <= 1) return "#00ff87";
  if (n === 2) return "#01b863";
  if (n === 3) return "#e7e7e7";
  if (n === 4) return "#ff005a";
  return "#80072d";
}

function renderKitSvg(clubCode, isGkp = false) {
  const code = String(clubCode || "UNK").toUpperCase();
  const kit = isGkp
    ? { primary: "#00ff87", secondary: "#110214", pattern: "solid" }
    : CLUB_COLORS[code] || { primary: "#37003c", secondary: "#00ff87", pattern: "solid" };

  let detail = "";
  if (kit.pattern === "stripes") {
    detail = `<rect x="24" y="14" width="5" height="36" fill="${kit.secondary}" opacity="0.85"/><rect x="34" y="14" width="5" height="36" fill="${kit.secondary}" opacity="0.85"/>`;
  } else if (kit.pattern === "halves") {
    detail = `<rect x="31" y="14" width="16" height="36" fill="${kit.secondary}" opacity="0.82"/>`;
  } else if (kit.pattern === "sleeves") {
    detail = `<polygon points="15,14 6,24 12,31 18,24" fill="${kit.secondary}"/><polygon points="47,14 56,24 50,31 44,24" fill="${kit.secondary}"/>`;
  }

  return `<svg viewBox="0 0 62 54" class="kit-svg" aria-hidden="true">
    <polygon points="16,14 46,14 56,24 50,31 44,25 44,50 18,50 18,25 12,31 6,24" fill="${kit.primary}" stroke="#0b010d" stroke-width="2"/>
    ${detail}
    <path d="M24,14 Q31,21 38,14" fill="none" stroke="${kit.secondary}" stroke-width="2.2"/>
  </svg>`;
}

function renderPlayerCard(p, opts = {}) {
  if (!p) return "";
  const isLocked = Boolean(p.locked || p.name === "PRO PICK" || p.name === "PRO BENCH");
  const isCap = !isLocked && Boolean(p.is_captain || opts.isCaptain);
  const isVice = !isLocked && Boolean(p.is_vice_captain || opts.isVice);
  const isBlank = p.opp === "TBD";
  const chance = Number(p.chance ?? 100);
  const dotClass = isBlank ? "dot-blank" : chance < 55 ? "dot-red" : chance < 85 ? "dot-amber" : "dot-ok";
  const badgeHtml = isCap
    ? `<span class="armband-mark cap" title="Captain (2x)">C</span>`
    : isVice
      ? `<span class="armband-mark vc" title="Vice-Captain">V</span>`
      : `<span class="fit-dot ${dotClass}" title="${esc(p.news || `Fitness ${chance}%`)}"></span>`;

  const fdrNum = Number(p.fdr ?? 3);
  const fdrMark = isBlank
    ? `<span class="fdr-mark" style="background:#3a2740;color:#fff;">Blank</span>`
    : `<span class="fdr-mark" style="background:${fdrColor(fdrNum)};color:${fdrNum >= 4 ? "#fff" : "#110214"};">FDR ${esc(fdrNum)}</span>`;

  return `<div class="pitch-card ${isLocked ? "locked" : ""}" ${isLocked ? 'onclick="openPayModal()" style="cursor:pointer;"' : ""}>
    <div class="pitch-card-top">
      <span class="pos-label">${esc(p.pos || "MID")}</span>
      ${badgeHtml}
    </div>
    ${renderKitSvg(p.team, p.pos === "GKP")}
    <div class="p-name">${isLocked ? "Pro pick" : esc(p.name || "Player")}</div>
    <div class="p-meta">${esc(p.team || "UNK")} · ${isLocked ? "Locked" : esc(p.opp || "TBD")}</div>
    <div class="p-foot">
      ${fdrMark}
      <span class="xpts-val">${esc(p.xpts ?? 0)} xPts</span>
    </div>
  </div>`;
}

function renderPitchBlock(starters, bench, capId, vcId) {
  const safeStarters = Array.isArray(starters) ? starters.filter(Boolean) : [];
  const safeBench = Array.isArray(bench) ? bench.filter(Boolean) : [];
  const gkp = safeStarters.filter((p) => p.pos === "GKP");
  const defs = safeStarters.filter((p) => p.pos === "DEF");
  const mids = safeStarters.filter((p) => p.pos === "MID");
  const fwds = safeStarters.filter((p) => p.pos === "FWD");
  const formation = `${defs.length || 3}-${mids.length || 4}-${fwds.length || 3}`;

  const makeRow = (arr) =>
    `<div class="pitch-row">${arr.map((p) => renderPlayerCard(p, { isCaptain: p.id === capId, isVice: p.id === vcId })).join("")}</div>`;

  return `<div>
    <div class="section-header">
      <h2>Optimal Best XI</h2>
      <span class="meta-inline num">Formation ${esc(formation)}</span>
    </div>
    <div class="pitch-turf">
      ${makeRow(gkp)}
      ${makeRow(defs)}
      ${makeRow(mids)}
      ${makeRow(fwds)}
    </div>
    <div class="bench-strip">
      <div class="bench-heading">Substitutes bench</div>
      <div class="pitch-row">
        ${safeBench.map((p) => renderPlayerCard(p)).join("")}
      </div>
    </div>
    <div class="legend-bar">
      <span><strong class="armband-mark cap">C</strong> Captain (2x)</span>
      <span><strong class="armband-mark vc">V</strong> Vice-Captain</span>
      <span><i class="fdr-dot" style="background:#00ff87"></i>FDR 1-2 Easy</span>
      <span><i class="fdr-dot" style="background:#e7e7e7"></i>FDR 3 Neutral</span>
      <span><i class="fdr-dot" style="background:#ff005a"></i>FDR 4-5 Hard</span>
      <span><i class="fit-dot dot-amber"></i>Doubt</span>
      <span><i class="fit-dot dot-red"></i>Flagged</span>
    </div>
  </div>`;
}

function renderProBanner() {
  if (state.isPro && state.confirmNotice) {
    return `<div class="notice-strip" role="status">
      <p><strong>Pro unlocked:</strong> ${esc(state.confirmNotice)}</p>
      <button type="button" class="text-action" onclick="clearConfirmNotice()">Dismiss</button>
    </div>`;
  }

  if (!state.isPro) {
    return `<div class="notice-strip">
      <p>Unlock full Gameweek ${esc(state.gw ?? "")} Best XI picks, captain rankings, differentials, and Rate My Team transfer plans for <strong>KES ${esc(state.priceKes)}</strong>.</p>
      <div class="notice-actions">
        <button type="button" class="text-action" onclick="openRestoreModal()">Paid number</button>
        <button type="button" class="btn btn-primary" onclick="openPayModal()">Unlock · KES ${esc(state.priceKes)}</button>
      </div>
    </div>`;
  }

  return "";
}

function renderProFeatureLock(featureName) {
  if (state.isPro) return "";
  return `<div class="lock-inline">
    <span class="body-muted">Unlock Gameweek ${esc(state.gw ?? "")} Pro (KES ${esc(state.priceKes)}) to view full ${esc(featureName)}.</span>
    <div class="notice-actions">
      <button type="button" class="text-action" onclick="openRestoreModal()">Paid number</button>
      <button type="button" class="btn btn-primary" onclick="openPayModal()">Unlock · KES ${esc(state.priceKes)}</button>
    </div>
  </div>`;
}

function clearConfirmNotice() {
  state.confirmNotice = "";
  renderView(state.view, false);
}

function startCountdown(isoDate) {
  if (state.countdownTimer) clearInterval(state.countdownTimer);
  const el = document.getElementById("gwCountdown");
  if (!el) return;
  const target = isoDate ? new Date(isoDate).getTime() : NaN;
  if (!target || Number.isNaN(target)) {
    el.textContent = "Deadline TBA";
    return;
  }
  const tick = () => {
    const curEl = document.getElementById("gwCountdown");
    if (!curEl) return;
    const diff = Math.max(0, target - Date.now());
    const d = Math.floor(diff / 86400000);
    const h = Math.floor((diff % 86400000) / 3600000);
    const m = Math.floor((diff % 3600000) / 60000);
    curEl.textContent = `${d}d ${String(h).padStart(2, "0")}h ${String(m).padStart(2, "0")}m`;
  };
  tick();
  state.countdownTimer = setInterval(tick, 30000);
}

function authQuery() {
  const params = new URLSearchParams();
  if (state.refId) params.set("ref_id", state.refId);
  if (state.phone) params.set("phone", state.phone);
  const qs = params.toString();
  return qs ? `?${qs}` : "";
}

function syncChrome() {
  const gwBadge = document.getElementById("topGwBadge");
  if (gwBadge && state.gw) gwBadge.textContent = `GW ${state.gw}`;
  if (state.deadline) startCountdown(state.deadline);

  document.querySelectorAll("[data-price-kes]").forEach((el) => {
    el.textContent = `KES ${state.priceKes}`;
  });

  const navActions = document.getElementById("navActions");
  if (navActions) {
    if (state.isPro) {
      navActions.innerHTML = `<span class="pro-active-label num">Pro active${state.phone ? ` · +${esc(state.phone)}` : ""}</span>`;
    } else {
      navActions.innerHTML = `
        <button type="button" class="text-action" onclick="openRestoreModal()">Paid number</button>
        <button type="button" class="btn btn-primary" onclick="openPayModal()">Unlock · KES ${esc(state.priceKes)}</button>
      `;
    }
  }

  document.querySelectorAll("[data-route]").forEach((link) => {
    const target = link.getAttribute("data-route");
    const isActive = target === state.view;
    link.classList.toggle("active", isActive);
    if (isActive) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  });
}

function normalizeDashboardPayload(raw) {
  const data = raw || {};
  const bestXi = data.best_xi || {};
  const starters = bestXi.xi || [];
  const bench = bestXi.bench || [];
  const squad = data.squad || {
    starters,
    bench,
    captain: starters.find((p) => p && p.id === bestXi.captain_id) || null,
    vice_captain: starters.find((p) => p && p.id === bestXi.vice_id) || null,
  };
  const topPick = data.top_pick || (Array.isArray(data.public_top) ? data.public_top[0] : null);
  return {
    ...data,
    deadline: data.deadline || data.deadline_time || "",
    optimal_xi_xpts: data.optimal_xi_xpts ?? bestXi.total_xpts ?? 0,
    top_pick: topPick,
    squad,
    captain_picks: data.captain_picks || [...starters].sort((a, b) => Number(b.xpts || 0) - Number(a.xpts || 0)).slice(0, 5),
  };
}

async function loadDashboard() {
  const res = await fetch(`/api/dashboard${authQuery()}`, { cache: "no-store" });
  if (!res.ok) throw new Error(`Dashboard request failed (${res.status})`);
  const raw = await res.json();
  const data = normalizeDashboardPayload(raw);
  state.dashboard = data;
  state.gw = data.gw ?? state.gw;
  state.deadline = data.deadline ?? state.deadline;
  state.priceKes = Number(data.price_kes || 20);
  state.isPro = Boolean(data.is_pro);
  syncChrome();
  return state.dashboard;
}

async function loadPlayersPool() {
  try {
    const res = await fetch(`/api/players${authQuery()}`, { cache: "no-store" });
    if (!res.ok) return state.playersPool;
    const data = await res.json();
    state.playersPool = Array.isArray(data.players) ? data.players : [];
    return state.playersPool;
  } catch (_) {
    return state.playersPool;
  }
}

async function loadAccuracy() {
  try {
    const res = await fetch("/api/accuracy");
    if (!res.ok) return state.accuracy;
    const data = await res.json();
    state.accuracy = data;
    return data;
  } catch (_) {
    return state.accuracy;
  }
}

async function loadChangelog() {
  try {
    const res = await fetch("/api/changelog");
    if (!res.ok) return state.changelog;
    const data = await res.json();
    state.changelog = Array.isArray(data.entries) ? data.entries : [];
    return state.changelog;
  } catch (_) {
    return state.changelog;
  }
}

function renderPlayerTable(rows, emptyMsg = "No players match.") {
  const list = Array.isArray(rows) ? rows.filter(Boolean) : [];
  if (!list.length) return `<p class="body-muted">${esc(emptyMsg)}</p>`;
  return `<div class="table-wrap"><table class="data-table">
    <thead><tr><th>Player</th><th>Club</th><th>Pos</th><th>Price</th><th>Owned</th><th>Next fixture</th><th>xPts</th></tr></thead>
    <tbody>${list.map((p) => {
      const isLocked = Boolean(p.locked || p.name === "PRO PICK");
      return `<tr ${isLocked ? 'onclick="openPayModal()" style="cursor:pointer;"' : ""}>
        <td><strong>${isLocked ? "Pro pick" : esc(p.name)}</strong></td>
        <td>${esc(p.team)}</td>
        <td>${esc(p.pos)}</td>
        <td class="num">£${esc(p.cost ?? p.price ?? 0)}m</td>
        <td class="num">${esc(p.ownership ?? p.selected_by ?? 0)}%</td>
        <td>${esc(p.opp || "TBD")}</td>
        <td class="num"><strong class="xpts-val">${esc(p.xpts ?? 0)}</strong></td>
      </tr>`;
    }).join("")}</tbody>
  </table></div>`;
}

function renderMyTeamHtml(mt) {
  if (!mt) return "";
  const starters = Array.isArray(mt.starters) ? mt.starters : (Array.isArray(mt.xi) ? mt.xi : []);
  const bench = Array.isArray(mt.bench) ? mt.bench : [];
  const capId = mt.captain_id || starters.find((p) => p && p.is_captain)?.id;
  const vcId = mt.vice_id || starters.find((p) => p && p.is_vice_captain)?.id;
  const posEff = mt.pos_efficiency || mt.pos_bars || {};
  const activeMoves = state.transferMode === "combined"
    ? (Array.isArray(mt.combined_plan) ? mt.combined_plan : [])
    : (Array.isArray(mt.pick_one) ? mt.pick_one : (Array.isArray(mt.pick_one_plan) ? mt.pick_one_plan : []));
  const chip = mt.chip_strategy || {
    recommended: mt.recommended_chip || "HOLD",
    reason: mt.chip_advice || "",
    available: (mt.available_chips || []).map((c) => ({ code: c.label || c.code || c })),
    used: (mt.used_chips || []).map((u) => ({ code: u.chip || u.code || u, event: u.gw || u.event || "" })),
  };
  const leagues = Array.isArray(mt.mini_leagues) ? mt.mini_leagues : [];

  const posBars = ["GKP", "DEF", "MID", "FWD"].map((pos) => {
    const pct = Number(posEff[pos] ?? 0);
    return `<div class="pos-bar-row">
      <div class="pos-bar-meta"><span>${pos} strength</span><strong class="num">${pct}%</strong></div>
      <div class="bar-track"><div class="bar-fill" style="width:${Math.min(100, Math.max(4, pct))}%"></div></div>
    </div>`;
  }).join("");

  const transferHtml = activeMoves.length
    ? activeMoves.filter((mv) => mv && mv.out && mv.in).map((mv) => `<div class="transfer-row">
        <div><strong>Out:</strong> ${esc(mv.out.name)} (${esc(mv.out.team)}, £${esc(mv.out.cost ?? mv.out.price ?? 0)}m, ${esc(mv.out.xpts)} xPts)</div>
        <div><strong>In:</strong> ${esc(mv.in.name)} (${esc(mv.in.team)}, £${esc(mv.in.cost ?? mv.in.price ?? 0)}m, ${esc(mv.in.xpts)} xPts)</div>
        <div class="meta-inline num">Projected gain: +${esc(mv.gain_5gw ?? mv.gain ?? 0)} xPts over 5 GWs</div>
      </div>`).join("")
    : `<p class="body-muted">No clear upgrade swap found within current budget and club limits.</p>`;

  const leaguesHtml = leagues.length
    ? `<div class="table-wrap"><table class="data-table">
        <thead><tr><th>League</th><th>Your rank</th><th>Standings</th></tr></thead>
        <tbody>${leagues.map((lg) => `<tr>
          <td><strong>${esc(lg.name)}</strong></td>
          <td class="num">#${esc(lg.rank ?? "-")}</td>
          <td><button type="button" class="text-action" onclick="inspectLeague(${Number(lg.id)})">View table</button></td>
        </tr>`).join("")}</tbody>
      </table></div>`
    : `<p class="body-muted">No classic mini-leagues returned for this team.</p>`;

  return `<section class="section-block">
    <div class="rmt-summary">
      <div class="grade-box">
        <span class="meta-inline">Squad grade</span>
        <div class="grade-letter">${esc(mt.grade || "C")}</div>
        <strong class="num">${esc(mt.rating ?? mt.squad_rating ?? 0)} / 100</strong>
        <p class="meta-inline" style="margin-top:6px;">${esc(mt.team_name || "")}</p>
      </div>
      <div>
        <div class="stat-grid-4">
          <div><span>Projected XI</span><strong class="num">${esc(mt.projected_xi_xpts ?? mt.squad_xpts ?? 0)} xPts</strong></div>
          <div><span>Optimal XI</span><strong class="num">${esc(mt.optimal_xi_xpts ?? mt.optimal_xpts ?? 0)} xPts</strong></div>
          <div><span>Sell value</span><strong class="num">£${esc(mt.sell_value ?? 0)}m</strong></div>
          <div><span>In the bank</span><strong class="num">£${esc(mt.bank ?? 0)}m</strong></div>
        </div>
        ${posBars}
      </div>
    </div>
    <div style="margin-top:16px;padding-top:14px;border-top:1px solid var(--border);">
      <ul class="body-list">${(Array.isArray(mt.insights) ? mt.insights : []).map((line) => `<li>${esc(line)}</li>`).join("")}</ul>
    </div>
  </section>

  <section class="section-block">
    ${renderPitchBlock(starters, bench, capId, vcId)}
  </section>

  <section class="section-block">
    <div class="section-header">
      <h2>Suggested transfer moves</h2>
      <div class="segmented-control" role="tablist" aria-label="Transfer plan mode">
        <button type="button" role="tab" class="seg-tab" aria-selected="${state.transferMode === "combined"}" onclick="setTransferMode('combined')">Combined plan</button>
        <button type="button" role="tab" class="seg-tab" aria-selected="${state.transferMode === "one"}" onclick="setTransferMode('one')">Single transfer</button>
      </div>
    </div>
    ${transferHtml}
    ${renderProFeatureLock("multi-transfer plans")}
  </section>

  <section class="section-block">
    <div class="section-header">
      <h2>Chip timing strategy</h2>
      <span class="meta-inline">Action: <strong style="color:var(--accent);">${esc(chip.recommended || "HOLD")}</strong></span>
    </div>
    <p class="body-muted">${esc(chip.reason || "")}</p>
    <div class="chip-summary">
      <div><strong>Available chips:</strong> ${(Array.isArray(chip.available) ? chip.available : []).map((c) => esc(c.code)).join(", ") || "None"}</div>
      <div><strong>Used chips:</strong> ${(Array.isArray(chip.used) ? chip.used : []).map((c) => `${esc(c.code)} (GW${esc(c.event)})`).join(", ") || "None"}</div>
    </div>
  </section>

  <section class="section-block">
    <div class="section-header">
      <h2>Your classic mini-leagues</h2>
    </div>
    ${leaguesHtml}
    <div id="leagueStandingsBox"></div>
  </section>`;
}

async function analyzeMyTeam(teamIdVal) {
  const inputEl = document.getElementById("teamIdInput");
  const raw = String(teamIdVal ?? inputEl?.value ?? "").trim();
  const tid = Number(raw);
  const box = document.getElementById("myTeamResult");

  if (!Number.isInteger(tid) || tid <= 0) {
    if (box) {
      box.innerHTML = `<section class="section-block"><p class="body-muted">Enter a valid numeric FPL Team ID (for example, 123456).</p></section>`;
    }
    return;
  }

  state.teamId = String(tid);
  writeStore("chipped_team_id", state.teamId);

  if (box) box.innerHTML = `<section class="section-block"><p class="body-muted">Analysing FPL squad #${esc(tid)}...</p></section>`;

  try {
    const res = await fetch(`/api/my-team/${tid}${authQuery()}`, { cache: "no-store" });
    const data = await res.json();
    if (!res.ok || data.ok === false) {
      if (box) {
        box.innerHTML = `<section class="section-block">
          <p class="body-muted">${esc(data.detail || data.error || "Could not load squad.")}</p>
          ${data.locked ? `<button type="button" class="btn btn-primary" style="margin-top:12px;" onclick="openPayModal()">Unlock · KES ${esc(state.priceKes)}</button>` : ""}
        </section>`;
      }
      if (data.locked) openPayModal();
      return;
    }
    state.myTeam = data;
    if (box) box.innerHTML = renderMyTeamHtml(data);
  } catch (_) {
    if (box) {
      box.innerHTML = `<section class="section-block"><p class="body-muted">Network error while loading squad #${esc(tid)}.</p></section>`;
    }
  }
}

function setTransferMode(mode) {
  state.transferMode = mode === "one" ? "one" : "combined";
  const box = document.getElementById("myTeamResult");
  if (box && state.myTeam) box.innerHTML = renderMyTeamHtml(state.myTeam);
}

async function inspectLeague(leagueId) {
  state.activeLeagueId = leagueId;
  const box = document.getElementById("leagueStandingsBox");
  if (!box) return;
  box.innerHTML = `<p class="body-muted" style="margin-top:14px">Loading standings...</p>`;
  const tidParam = state.teamId ? `team_id=${encodeURIComponent(state.teamId)}` : "";
  const baseAuth = authQuery();
  const qs = baseAuth
    ? (tidParam ? `${baseAuth}&${tidParam}` : baseAuth)
    : (tidParam ? `?${tidParam}` : "");

  try {
    const res = await fetch(`/api/league/${leagueId}${qs}`, { cache: "no-store" });
    const data = await res.json();
    if (!res.ok || data.ok === false) {
      box.innerHTML = `<div class="lock-inline">
        <span class="body-muted">${esc(data.detail || data.error || "Unlock Pro to view full league standings.")}</span>
        <button type="button" class="btn btn-primary" onclick="openPayModal()">Unlock · KES ${esc(state.priceKes)}</button>
      </div>`;
      return;
    }
    const rows = Array.isArray(data.top_entries) ? data.top_entries : [];
    box.innerHTML = `<div style="margin-top:18px;padding-top:14px;border-top:1px solid var(--border);">
      <h3 style="margin-bottom:10px;">${esc(data.name)}</h3>
      <div class="table-wrap"><table class="data-table">
        <thead><tr><th>Rank</th><th>Team</th><th>Manager</th><th>GW pts</th><th>Total</th></tr></thead>
        <tbody>${rows.map((r) => `<tr>
          <td class="num">${esc(r.rank)}</td>
          <td><strong>${esc(r.team_name)}</strong></td>
          <td>${esc(r.manager)}</td>
          <td class="num">${esc(r.event_total)}</td>
          <td class="num">${esc(r.total)}</td>
        </tr>`).join("")}</tbody>
      </table></div>
    </div>`;
  } catch (_) {
    box.innerHTML = `<p class="body-muted" style="margin-top:14px">Could not load standings right now.</p>`;
  }
}

async function renderView(viewName, push = true) {
  const pathMap = {
    hub: "/",
    squad: "/squad",
    captains: "/captains",
    prices: "/prices",
    players: "/players",
    scout: "/scout",
    fixtures: "/fixtures",
    "my-team": "/my-team",
    accuracy: "/accuracy",
    cup: "/cup",
    "how-it-works": "/how-it-works",
    privacy: "/privacy",
    terms: "/terms",
    "data-and-methodology": "/data-and-methodology",
    changelog: "/changelog",
  };
  state.view = pathMap[viewName] ? viewName : "hub";
  if (push && window.location.pathname !== pathMap[state.view]) {
    try {
      history.pushState({ view: state.view }, "", pathMap[state.view]);
    } catch (_) {}
  }
  syncChrome();

  const main = document.getElementById("viewContainer");
  if (!main) return;

  let dash = state.dashboard;
  if (!dash) {
    try {
      dash = await loadDashboard();
    } catch (err) {
      main.innerHTML = `<section class="section-block">
        <h2>Unable to load Gameweek data</h2>
        <p class="body-muted" style="margin:8px 0 14px;">${esc(err?.message || "Please check your connection and try again.")}</p>
        <button type="button" class="btn btn-primary" onclick="renderView('${esc(state.view)}', false)">Retry</button>
      </section>`;
      return;
    }
  }

  const sq = dash.squad || {};
  const capId = sq.captain?.id;
  const vcId = sq.vice_captain?.id;
  const bannerHtml = renderProBanner();

  if (state.view === "hub") {
    main.innerHTML = `
      <section class="stage-head">
        <div>
          <h1>Gameweek ${esc(dash.gw ?? "--")} Optimal XI &amp; Projections</h1>
          <p class="body-muted">Live expected points, captaincy rankings, and squad audit built from official FPL data.</p>
        </div>
        <div class="stage-meta">
          <span class="deadline-readout num">Deadline: <strong id="gwCountdown">Loading...</strong></span>
          <button type="button" class="btn btn-primary" onclick="renderView('my-team')">Rate my team</button>
        </div>
      </section>

      ${bannerHtml}

      <div class="metrics-strip">
        <div class="metric-cell">
          <span class="metric-label">Optimal XI projection</span>
          <strong class="metric-value accent num">${esc(dash.optimal_xi_xpts ?? 0)} xPts</strong>
        </div>
        <div class="metric-cell">
          <span class="metric-label">Top projected player</span>
          <strong class="metric-value num">${esc(dash.top_pick?.name || "-")} (${esc(dash.top_pick?.xpts ?? 0)})</strong>
        </div>
        <div class="metric-cell">
          <span class="metric-label">Recommended captain</span>
          <strong class="metric-value">${esc(sq.captain?.name || "-")}</strong>
        </div>
        <div class="metric-cell">
          <span class="metric-label">Gameweek Pro pass</span>
          <strong class="metric-value num">KES ${esc(state.priceKes)}</strong>
        </div>
      </div>

      <section class="section-block">
        ${renderPitchBlock(sq.starters || [], sq.bench || [], capId, vcId)}
        ${renderProFeatureLock("Optimal Best XI and bench")}
      </section>

      <div class="two-col">
        <section class="section-block">
          <div class="section-header">
            <h2>Low-ownership differentials</h2>
            <span class="meta-inline">Under 8% owned</span>
          </div>
          ${renderPlayerTable(dash.differentials || [])}
          ${renderProFeatureLock("differentials")}
        </section>
        <section class="section-block">
          <div class="section-header">
            <h2>Best value per million</h2>
            <span class="meta-inline">xPts / £m</span>
          </div>
          ${renderPlayerTable(dash.value_picks || [])}
        </section>
      </div>

      <div class="two-col">
        <section class="section-block">
          <div class="section-header">
            <h2>Most transferred in</h2>
            <span class="meta-inline">GW ${esc(dash.gw ?? "--")}</span>
          </div>
          ${renderPlayerTable(dash.trending_in || [])}
        </section>
        <section class="section-block">
          <div class="section-header">
            <h2>Gameweek price movers</h2>
            <span class="meta-inline">Net change</span>
          </div>
          ${renderPlayerTable(dash.price_movers || [])}
        </section>
      </div>
    `;
    startCountdown(dash.deadline);
  } else if (state.view === "squad") {
    main.innerHTML = `${bannerHtml}<section class="section-block">${renderPitchBlock(sq.starters || [], sq.bench || [], capId, vcId)}${renderProFeatureLock("Optimal Best XI")}</section>`;
  } else if (state.view === "captains") {
    main.innerHTML = `${bannerHtml}<section class="section-block"><div class="section-header"><h2>Top Gameweek captain picks</h2><span class="meta-inline">2x expected points</span></div>${renderPlayerTable(dash.captain_picks || [])}${renderProFeatureLock("captain rankings")}</section>`;
  } else if (state.view === "prices") {
    main.innerHTML = `${bannerHtml}<section class="section-block"><div class="section-header"><h2>Gameweek price risers and fallers</h2></div>${renderPlayerTable(dash.price_movers || [])}</section>`;
  } else if (state.view === "players") {
    const pool = await loadPlayersPool();
    const list = pool.length ? pool : (Array.isArray(dash.public_top) ? dash.public_top : []);
    main.innerHTML = `${bannerHtml}<section class="section-block"><div class="section-header"><h2>Projected xPts player rankings</h2><span class="meta-inline num">${esc(list.length)} shown</span></div>${renderPlayerTable(list)}${renderProFeatureLock("full 80-player rankings")}</section>`;
  } else if (state.view === "scout") {
    main.innerHTML = `${bannerHtml}<div class="two-col">
      <section class="section-block"><div class="section-header"><h2>Low-ownership differentials</h2><span class="meta-inline">&lt;8% owned</span></div>${renderPlayerTable(dash.differentials || [])}${renderProFeatureLock("differentials")}</section>
      <section class="section-block"><div class="section-header"><h2>Best budget value picks</h2><span class="meta-inline">xPts / £m</span></div>${renderPlayerTable(dash.value_picks || [])}</section>
    </div>`;
  } else if (state.view === "fixtures") {
    const fxList = Array.isArray(dash.fixtures) ? dash.fixtures : [];
    const teamsMap = dash.teams || {};
    const fxRows = fxList.map((f) => {
      const homeLabel = f.home_name || f.home || teamsMap[f.team_h]?.name || teamsMap[f.team_h]?.short_name || f.team_h;
      const awayLabel = f.away_name || f.away || teamsMap[f.team_a]?.name || teamsMap[f.team_a]?.short_name || f.team_a;
      return `<tr>
        <td class="num">GW ${esc(f.event ?? dash.gw ?? "")}</td>
        <td><strong>${esc(homeLabel)}</strong></td>
        <td><strong>${esc(awayLabel)}</strong></td>
        <td class="num">${esc(f.home_fdr ?? f.team_h_difficulty ?? 3)} / ${esc(f.away_fdr ?? f.team_a_difficulty ?? 3)}</td>
      </tr>`;
    }).join("");
    main.innerHTML = `${bannerHtml}<section class="section-block"><div class="section-header"><h2>Upcoming Premier League fixtures</h2></div>
      <div class="table-wrap"><table class="data-table"><thead><tr><th>Gameweek</th><th>Home</th><th>Away</th><th>FDR (H / A)</th></tr></thead><tbody>${fxRows || `<tr><td colspan="4">No fixtures available right now.</td></tr>`}</tbody></table></div>
    </section>`;
  } else if (state.view === "my-team") {
    const savedTid = readStore("chipped_team_id", state.teamId || "");
    main.innerHTML = `${bannerHtml}<section class="section-block">
      <div class="section-header">
        <h2>Rate my team and transfer planner</h2>
      </div>
      <p class="body-muted">Enter your numeric FPL Team ID to grade your squad, compare positional strength, plan transfers, check chip timing, and inspect mini-leagues.</p>
      <div class="inline-form">
        <label for="teamIdInput" class="sr-only">FPL Team ID</label>
        <input id="teamIdInput" class="input" type="number" inputmode="numeric" placeholder="e.g. 123456" value="${esc(savedTid)}" />
        <button type="button" class="btn btn-primary" onclick="analyzeMyTeam()">Analyse squad</button>
      </div>
    </section>
    <div id="myTeamResult"></div>`;
    if (savedTid) {
      await analyzeMyTeam(savedTid);
    }
  } else if (state.view === "accuracy") {
    const acc = await loadAccuracy();
    const hist = Array.isArray(acc?.history) ? acc.history : [];
    main.innerHTML = `${bannerHtml}<section class="section-block">
      <div class="section-header">
        <h2>Captain pick track record</h2>
      </div>
      <p class="body-muted" style="margin-bottom:16px;">Pre-deadline captain projections tracked transparently against settled FPL Gameweek points.</p>
      <div class="metrics-strip">
        <div class="metric-cell"><span class="metric-label">Avg actual points</span><strong class="metric-value accent num">${esc(acc?.actual_pts ?? acc?.avg_actual_pts ?? 0)}</strong></div>
        <div class="metric-cell"><span class="metric-label">Avg predicted xPts</span><strong class="metric-value num">${esc(acc?.predicted_xpts ?? acc?.avg_predicted_xpts ?? 0)}</strong></div>
        <div class="metric-cell"><span class="metric-label">6+ point returns</span><strong class="metric-value num">${esc(acc?.hits_6plus ?? acc?.hits ?? 0)}</strong></div>
        <div class="metric-cell"><span class="metric-label">Settled Gameweeks</span><strong class="metric-value num">${esc(acc?.settled_count ?? 0)}</strong></div>
      </div>
      <div class="table-wrap" style="margin-top:18px"><table class="data-table">
        <thead><tr><th>Gameweek</th><th>Captain</th><th>Predicted xPts</th><th>Actual pts</th><th>Status</th></tr></thead>
        <tbody>${hist.map((h) => `<tr>
          <td class="num">GW ${esc(h.gw)}</td>
          <td><strong>${esc(h.player_name)}</strong></td>
          <td class="num">${esc(h.predicted_xpts)}</td>
          <td class="num">${h.actual_pts ?? "-"}</td>
          <td>${h.settled ? `<strong style="color:var(--accent);">Settled</strong>` : "Pending"}</td>
        </tr>`).join("") || `<tr><td colspan="5">No captain picks logged yet.</td></tr>`}</tbody>
      </table></div>
    </section>`;
  } else if (state.view === "cup") {
    main.innerHTML = `${bannerHtml}<section class="section-block">
      <div class="section-header"><h2>Chipped Pro Cup and mini-leagues</h2></div>
      <p class="body-muted" style="margin-bottom:14px;">Inspect live classic mini-league standings and weekly Gameweek scores for your squad.</p>
      <button type="button" class="btn btn-primary" onclick="renderView('my-team')">Check my mini-leagues</button>
    </section>`;
  } else if (state.view === "how-it-works") {
    main.innerHTML = `${bannerHtml}<section class="section-block">
      <div class="section-header"><h2>How Chipped works</h2></div>
      <ol class="body-list">
        <li><strong>Live FPL sync and xPts projections:</strong> Pulls player form, fixture difficulty ratings (FDR), and injury availability to rank expected points.</li>
        <li><strong>Unlock Gameweek Pro (KES ${esc(state.priceKes)}):</strong> Send an M-Pesa prompt for the active Gameweek with zero passwords or account signups.</li>
        <li><strong>Restore anytime:</strong> Paid on another device or cleared your browser? Select Paid number in the header to restore access for the active Gameweek.</li>
      </ol>
      <p class="attribution-note">${esc(dash.attribution || "Data sourced from the official Fantasy Premier League API. Independent tool, not affiliated with the Premier League.")}</p>
    </section>`;
  } else if (state.view === "privacy") {
    main.innerHTML = `${bannerHtml}<section class="section-block">
      <div class="section-header"><h2>Privacy policy</h2></div>
      <p class="body-muted">Chipped requires no accounts and no passwords. Your M-Pesa number is used solely to initiate your Gameweek payment prompt and restore active Pro access, and public FPL Team IDs are queried only to display public squad and league data.</p>
    </section>`;
  } else if (state.view === "terms") {
    main.innerHTML = `${bannerHtml}<section class="section-block">
      <div class="section-header"><h2>Terms of use</h2></div>
      <p class="body-muted">Expected points, squad ratings, and transfer suggestions are statistical estimates built from official FPL data, not guaranteed match outcomes.</p>
    </section>`;
  } else if (state.view === "data-and-methodology") {
    main.innerHTML = `${bannerHtml}<section class="section-block">
      <div class="section-header"><h2>Data and methodology</h2></div>
      <p class="body-muted">Projections combine official FPL expected points, recent form, fixture difficulty multipliers, double-Gameweek adjustments, and fitness availability within a £100.0m 15-player squad budget.</p>
    </section>`;
  } else if (state.view === "changelog") {
    const entries = await loadChangelog();
    main.innerHTML = `${bannerHtml}<section class="section-block">
      <div class="section-header"><h2>Product changelog</h2></div>
      ${entries.map((e) => `<div class="changelog-entry">
        <div class="section-header" style="margin-bottom:8px;">
          <h3>${esc(e.version)} · ${esc(e.title)}</h3>
          <span class="meta-inline num">${esc(e.date)}</span>
        </div>
        <ul class="body-list">${(Array.isArray(e.items) ? e.items : []).map((it) => `<li>${esc(it)}</li>`).join("")}</ul>
      </div>`).join("")}
    </section>`;
  }
}

function openPayModal() {
  const m = document.getElementById("payModal");
  if (m) m.classList.add("open");
  const inp = document.getElementById("payPhone");
  if (inp) {
    if (state.phone) inp.value = state.phone;
    inp.focus();
  }
  const statusEl = document.getElementById("payStatus");
  if (statusEl) {
    statusEl.style.color = "";
    statusEl.textContent = `Enter your Safaricom M-Pesa number to receive a KES ${state.priceKes} prompt for GW ${state.gw ?? ""}.`;
  }
}

function openRestoreModal() {
  const m = document.getElementById("restoreModal");
  if (m) m.classList.add("open");
  const inp = document.getElementById("restorePhone");
  if (inp) {
    if (state.phone) inp.value = state.phone;
    inp.focus();
  }
  const statusEl = document.getElementById("restoreStatus");
  if (statusEl) {
    statusEl.style.color = "";
    statusEl.textContent = "";
  }
}

function closeModals() {
  if (state.pollTimer) {
    clearInterval(state.pollTimer);
    state.pollTimer = null;
  }
  document.querySelectorAll(".modal-backdrop").forEach((m) => m.classList.remove("open"));
}

async function submitStkPush(ev) {
  if (ev) ev.preventDefault();
  const phoneEl = document.getElementById("payPhone");
  const statusEl = document.getElementById("payStatus");
  const phone = (phoneEl?.value || "").trim();
  if (statusEl) {
    statusEl.style.color = "#00ff87";
    statusEl.textContent = "Sending M-Pesa prompt to your phone...";
  }

  try {
    const res = await fetch("/api/pay/stk-push", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ phone, gw: state.gw }),
    });
    const data = await res.json();
    if (!res.ok || data.ok === false) {
      if (statusEl) {
        statusEl.style.color = "#ff85a8";
        statusEl.textContent = data.detail || data.error || "Could not send M-Pesa prompt.";
      }
      return;
    }

    state.refId = data.ref_id || "";
    state.phone = data.phone || phone;
    writeStore("chipped_ref_id", state.refId);
    writeStore("chipped_phone", state.phone);

    if (data.status === "paid" || data.paid) {
      state.isPro = true;
      state.confirmNotice = data.message || `GW ${state.gw} Pro unlocked for +${state.phone}.`;
      if (statusEl) {
        statusEl.style.color = "#00ff87";
        statusEl.textContent = `Confirmed! ${state.confirmNotice}`;
      }
      syncChrome();
      setTimeout(async () => {
        closeModals();
        await loadDashboard();
        await renderView(state.view, false);
      }, 1100);
      return;
    }

    if (statusEl) {
      statusEl.style.color = "#00ff87";
      statusEl.textContent = data.message || `M-Pesa prompt sent to +${state.phone}. Enter your PIN on your phone.`;
    }

    if (state.pollTimer) clearInterval(state.pollTimer);
    let tries = 0;
    state.pollTimer = setInterval(async () => {
      tries += 1;
      if (statusEl) {
        statusEl.textContent = `M-Pesa prompt sent to +${state.phone}. Checking payment confirmation (${tries}/24)...`;
      }
      try {
        const sRes = await fetch(`/api/pay/status/${encodeURIComponent(state.refId)}?phone=${encodeURIComponent(state.phone)}`, { cache: "no-store" });
        const sData = await sRes.json();
        if (sData.unlocked || sData.paid) {
          clearInterval(state.pollTimer);
          state.pollTimer = null;
          state.isPro = true;
          state.confirmNotice = `Payment confirmed for +${state.phone}. GW ${state.gw} Pro is now active.`;
          if (statusEl) {
            statusEl.style.color = "#00ff87";
            statusEl.textContent = `Payment confirmed! Unlocking GW ${state.gw} Pro...`;
          }
          syncChrome();
          setTimeout(async () => {
            closeModals();
            await loadDashboard();
            await renderView(state.view, false);
          }, 1000);
        } else if (tries >= 24) {
          clearInterval(state.pollTimer);
          state.pollTimer = null;
          if (statusEl) {
            statusEl.style.color = "#ff85a8";
            statusEl.textContent = "Confirmation timed out. If you entered your M-Pesa PIN, select Paid number to verify and unlock.";
          }
        }
      } catch (_) {}
    }, 3000);
  } catch (_) {
    if (statusEl) {
      statusEl.style.color = "#ff85a8";
      statusEl.textContent = "Network error while sending M-Pesa prompt.";
    }
  }
}

async function submitRestorePhone(ev) {
  if (ev) ev.preventDefault();
  const phoneEl = document.getElementById("restorePhone");
  const statusEl = document.getElementById("restoreStatus");
  const phone = (phoneEl?.value || "").trim();
  if (statusEl) {
    statusEl.style.color = "#00ff87";
    statusEl.textContent = "Checking M-Pesa payment for active Gameweek...";
  }

  try {
    const res = await fetch("/api/pay/restore-phone", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ phone, gw: state.gw }),
    });
    const data = await res.json();
    if (!res.ok || (!data.unlocked && !data.paid)) {
      if (statusEl) {
        statusEl.style.color = "#ff85a8";
        statusEl.textContent = data.message || data.detail || data.error || "No active unlock found for this number.";
      }
      return;
    }

    state.phone = data.phone || phone;
    state.refId = data.ref_id || state.refId;
    state.isPro = true;
    state.confirmNotice = data.message || `Pro access restored for +${state.phone} (GW ${state.gw}).`;
    writeStore("chipped_phone", state.phone);
    if (state.refId) writeStore("chipped_ref_id", state.refId);
    if (statusEl) {
      statusEl.style.color = "#00ff87";
      statusEl.textContent = `Confirmed! ${state.confirmNotice}`;
    }
    syncChrome();
    setTimeout(async () => {
      closeModals();
      await loadDashboard();
      await renderView(state.view, false);
    }, 900);
  } catch (_) {
    if (statusEl) {
      statusEl.style.color = "#ff85a8";
      statusEl.textContent = "Network error while checking unlock.";
    }
  }
}

window.addEventListener("scroll", () => {
  const topbar = document.getElementById("topbar");
  if (topbar) topbar.classList.toggle("scrolled", window.scrollY > 8);
}, { passive: true });

window.addEventListener("keydown", (ev) => {
  if (ev.key === "Escape") closeModals();
});

window.addEventListener("popstate", (ev) => {
  const v = ev.state?.view || "hub";
  renderView(v, false);
});

window.addEventListener("DOMContentLoaded", async () => {
  const p = window.location.pathname;
  const reverseMap = {
    "/": "hub",
    "/squad": "squad",
    "/captains": "captains",
    "/prices": "prices",
    "/players": "players",
    "/scout": "scout",
    "/fixtures": "fixtures",
    "/my-team": "my-team",
    "/accuracy": "accuracy",
    "/cup": "cup",
    "/how-it-works": "how-it-works",
    "/privacy": "privacy",
    "/terms": "terms",
    "/data-and-methodology": "data-and-methodology",
    "/changelog": "changelog",
  };
  const initialView = reverseMap[p] || "hub";
  try {
    await loadDashboard();
  } catch (_) {}
  await renderView(initialView, false);
});