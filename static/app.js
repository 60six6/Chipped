let REF_ID = localStorage.getItem("chipped_ref") || "";
let PHONE = localStorage.getItem("chipped_phone") || "";
let DASH = null;
let LAST_TEAM_REPORT = null;
let TRANSFER_PLAN_MODE = "combined";
let pollTimer = null;

const PATH_TO_VIEW = {
  "/": "hub",
  "/squad": "squad",
  "/captains": "captains",
  "/prices": "prices",
  "/players": "players",
  "/scout": "scout",
  "/fixtures": "fixtures",
  "/my-team": "myteam",
  "/accuracy": "accuracy",
  "/changelog": "changelog",
  "/privacy": "privacy",
  "/how-it-works": "guide",
};

const VIEW_TO_PATH = {
  hub: "/",
  squad: "/squad",
  captains: "/captains",
  prices: "/prices",
  players: "/players",
  scout: "/scout",
  fixtures: "/fixtures",
  myteam: "/my-team",
  accuracy: "/accuracy",
  changelog: "/changelog",
  privacy: "/privacy",
  guide: "/how-it-works",
};

function esc(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

// 1. Official 2026/27 Premier League Club Kit Colors & Patterns
const CLUB_KITS = {
  ARS: { primary: "#EF0107", secondary: "#FFFFFF", trim: "#063672", pattern: "sleeves" },
  AVL: { primary: "#670E36", secondary: "#95BFE5", trim: "#FEE505", pattern: "sleeves" },
  BOU: { primary: "#DA291C", secondary: "#1A1A1A", trim: "#D4AF37", pattern: "stripes" },
  BRE: { primary: "#E30613", secondary: "#FFFFFF", trim: "#FBB800", pattern: "stripes" },
  BHA: { primary: "#0057B8", secondary: "#FFFFFF", trim: "#FFCD00", pattern: "stripes" },
  CHE: { primary: "#034694", secondary: "#034694", trim: "#DBA111", pattern: "solid" },
  COV: { primary: "#27A9E1", secondary: "#132257", trim: "#FFFFFF", pattern: "stripes" },
  CRY: { primary: "#1B458F", secondary: "#C4122E", trim: "#A7A5A6", pattern: "sash" },
  EVE: { primary: "#003399", secondary: "#003399", trim: "#FFFFFF", pattern: "solid" },
  FUL: { primary: "#FFFFFF", secondary: "#111111", trim: "#CC0000", pattern: "sleeves" },
  HUL: { primary: "#F5A12D", secondary: "#181818", trim: "#FFFFFF", pattern: "stripes" },
  IPS: { primary: "#0044A9", secondary: "#0044A9", trim: "#FFFFFF", pattern: "solid" },
  LEE: { primary: "#FFFFFF", secondary: "#1D428A", trim: "#FFCD00", pattern: "solid" },
  LIV: { primary: "#C8102E", secondary: "#C8102E", trim: "#F6EB61", pattern: "solid" },
  MCI: { primary: "#6CABDD", secondary: "#6CABDD", trim: "#1C2C5B", pattern: "solid" },
  MUN: { primary: "#DA291C", secondary: "#DA291C", trim: "#FBE122", pattern: "solid" },
  NEW: { primary: "#181818", secondary: "#FFFFFF", trim: "#41B6E6", pattern: "stripes" },
  NFO: { primary: "#DD0000", secondary: "#DD0000", trim: "#FFFFFF", pattern: "solid" },
  SUN: { primary: "#EB172B", secondary: "#FFFFFF", trim: "#181818", pattern: "stripes" },
  TOT: { primary: "#FFFFFF", secondary: "#132257", trim: "#132257", pattern: "solid" },
};

const GK_KIT = { primary: "#10B981", secondary: "#064E3B", trim: "#FEF08A", pattern: "solid" };

function renderKitSvg(teamShort, isGk = false) {
  const code = String(teamShort || "").toUpperCase();
  const kit = isGk
    ? GK_KIT
    : CLUB_KITS[code] || { primary: "#7C3AED", secondary: "#00FF87", trim: "#FFFFFF", pattern: "solid" };
  const uid = `kit_${code}_${isGk ? "gk" : "out"}_${Math.random().toString(36).slice(2, 6)}`;

  let patternDef = "";
  let torsoFill = kit.primary;
  const sleeveFill = kit.pattern === "sleeves" ? kit.secondary : kit.primary;

  if (kit.pattern === "stripes") {
    patternDef = `
      <pattern id="${uid}" width="8" height="40" patternUnits="userSpaceOnUse">
        <rect width="4" height="40" fill="${kit.primary}" />
        <rect x="4" width="4" height="40" fill="${kit.secondary}" />
      </pattern>`;
    torsoFill = `url(#${uid})`;
  } else if (kit.pattern === "sash") {
    patternDef = `
      <linearGradient id="${uid}" x1="0%" y1="0%" x2="100%" y2="100%">
        <stop offset="0%" stop-color="${kit.primary}" />
        <stop offset="42%" stop-color="${kit.primary}" />
        <stop offset="43%" stop-color="${kit.secondary}" />
        <stop offset="57%" stop-color="${kit.secondary}" />
        <stop offset="58%" stop-color="${kit.primary}" />
        <stop offset="100%" stop-color="${kit.primary}" />
      </linearGradient>`;
    torsoFill = `url(#${uid})`;
  }

  return `
    <svg viewBox="0 0 64 56" width="40" height="36" aria-hidden="true">
      <defs>${patternDef}</defs>
      <path d="M16 8 L4 18 L11 26 L18 20 Z" fill="${sleeveFill}" stroke="rgba(255,255,255,0.28)" stroke-width="1.2" />
      <path d="M48 8 L60 18 L53 26 L46 20 Z" fill="${sleeveFill}" stroke="rgba(255,255,255,0.28)" stroke-width="1.2" />
      <path d="M16 8 L24 5 Q32 10 40 5 L48 8 L46 51 L18 51 Z" fill="${torsoFill}" stroke="rgba(255,255,255,0.32)" stroke-width="1.2" />
      <path d="M24 5 Q32 11 40 5" fill="none" stroke="${kit.trim}" stroke-width="2.4" stroke-linecap="round" />
    </svg>`;
}

function getFormationLabel(xiPlayers) {
  const counts = { DEF: 0, MID: 0, FWD: 0 };
  (xiPlayers || []).forEach(p => {
    if (counts[p.pos] !== undefined) counts[p.pos] += 1;
  });
  return `${counts.DEF}-${counts.MID}-${counts.FWD}`;
}

function renderPlayerJerseyCard(p, options = {}) {
  const { captainId = null, viceId = null, showOwned = false } = options;
  const isLocked = Boolean(p.locked);
  const isCap = !isLocked && captainId && p.id === captainId;
  const isVice = !isLocked && viceId && p.id === viceId;
  const fdr = Number(p.fdr) || 3;
  const chance = p.chance !== undefined && p.chance !== null ? Number(p.chance) : 100;

  const fitnessHtml = !isLocked && chance < 50
    ? `<span class="fitness-dot out" title="Doubtful / Out (${chance}%)"></span>`
    : !isLocked && chance < 100
      ? `<span class="fitness-dot doubt" title="Fitness flag (${chance}%)"></span>`
      : "";

  const armbandHtml = isCap
    ? `<span class="cap-badge" title="Captain (2× xPts)">C</span>`
    : isVice
      ? `<span class="cap-badge vc" title="Vice-Captain">VC</span>`
      : "";

  const oppLabel = p.opp && p.opp !== "TBD" ? p.opp : "BLANK";
  const fdrClass = oppLabel === "BLANK" ? "fdr-5" : `fdr-${Math.min(5, Math.max(1, fdr))}`;
  const subTag = showOwned && p.selected_by !== undefined ? ` · ${p.selected_by}%` : "";

  return `
    <div class="jersey-card ${isLocked ? "locked" : ""}">
      ${fitnessHtml}
      ${armbandHtml}
      <div class="kit-svg-wrap">${renderKitSvg(p.team || p.team_short, p.pos === "GKP")}</div>
      <div class="j-club-tag">${esc(p.team || p.team_short || "")} · ${esc(p.pos)}${esc(subTag)}</div>
      <div class="j-name">${esc(p.name || "Player")}</div>
      <div class="j-opp-pill ${fdrClass}">${esc(oppLabel)}</div>
      <div class="j-xpts">${Number(p.xpts || 0).toFixed(1)} xPts</div>
    </div>`;
}

function renderFormationPitch(containerId, xiPlayers, options = {}) {
  const container = document.getElementById(containerId);
  if (!container) return;

  const { formationBadgeId = null, legendContainerId = null } = options;
  const rows = ["GKP", "DEF", "MID", "FWD"];

  if (formationBadgeId) {
    const badge = document.getElementById(formationBadgeId);
    if (badge) badge.textContent = getFormationLabel(xiPlayers);
  }

  container.innerHTML = rows.map(pos => {
    const line = (xiPlayers || []).filter(p => p.pos === pos);
    const rowClass = line.length >= 5 ? "pitch-row row-5" : "pitch-row";
    return `<div class="${rowClass}">${line.map(p => renderPlayerJerseyCard(p, options)).join("")}</div>`;
  }).join("");

  if (legendContainerId) {
    const leg = document.getElementById(legendContainerId);
    if (leg) {
      leg.innerHTML = `
        <span class="legend-item"><strong style="color:var(--fpl-amber);">C</strong> Captain (2×)</span>
        <span class="legend-item"><strong style="color:var(--fpl-cyan);">VC</strong> Vice</span>
        <span class="legend-item"><span class="legend-swatch fdr-1"></span><span class="legend-swatch fdr-2"></span> Easy FDR</span>
        <span class="legend-item"><span class="legend-swatch fdr-4"></span><span class="legend-swatch fdr-5"></span> Tough FDR</span>
        <span class="legend-item"><span class="legend-swatch" style="background:var(--fpl-amber);border-radius:50%;"></span> Fitness Flag</span>
      `;
    }
  }
}

function closeModals() {
  document.getElementById("payModal")?.classList.remove("open");
  document.getElementById("restoreModal")?.classList.remove("open");
}

function openPayModal() {
  const input = document.getElementById("payPhone");
  const msg = document.getElementById("payMsg");
  if (input) input.value = PHONE || "";
  if (msg) { msg.textContent = ""; msg.className = "msg"; }
  document.getElementById("payModal")?.classList.add("open");
}

function openRestoreModal() {
  const input = document.getElementById("restorePhone");
  const msg = document.getElementById("restoreMsg");
  if (input) input.value = PHONE || "";
  if (msg) { msg.textContent = ""; msg.className = "msg"; }
  document.getElementById("restoreModal")?.classList.add("open");
}

function applyView(viewName) {
  const target = VIEW_TO_PATH[viewName] ? viewName : "hub";
  document.querySelectorAll(".view-section").forEach(v => v.classList.remove("active"));
  document.getElementById("view-" + target)?.classList.add("active");
  document.querySelectorAll("[data-view]").forEach(btn => {
    btn.classList.toggle("active", btn.getAttribute("data-view") === target);
  });
  if (target === "accuracy") loadAccuracy();
  if (target === "changelog") loadChangelog();
}

function switchView(viewName) {
  const target = VIEW_TO_PATH[viewName] ? viewName : "hub";
  const nextPath = VIEW_TO_PATH[target] || "/";
  if (window.location.pathname !== nextPath) {
    window.history.pushState({ view: target }, "", nextPath);
  }
  applyView(target);
  window.scrollTo({ top: 0, behavior: "smooth" });
}

function scrollToHowItWorks() {
  if (!document.getElementById("view-hub")?.classList.contains("active")) {
    switchView("hub");
    setTimeout(() => document.getElementById("howItWorksSection")?.scrollIntoView({ behavior: "smooth" }), 90);
    return;
  }
  document.getElementById("howItWorksSection")?.scrollIntoView({ behavior: "smooth" });
}

async function copyTextToClipboard(text, targetMsgId, doneLabel) {
  const msgEl = document.getElementById(targetMsgId);
  try {
    await navigator.clipboard.writeText(text);
    if (msgEl) { msgEl.className = "msg"; msgEl.textContent = doneLabel; }
  } catch (_) {
    if (msgEl) { msgEl.className = "msg"; msgEl.textContent = "Summary ready — screenshot the card above to share!"; }
  }
}

function copyBestXiShareText() {
  if (!DASH || !DASH.best_xi) return;
  const xi = DASH.best_xi.xi || [];
  const cap = xi.find(p => p.id === DASH.best_xi.captain_id && !p.locked);
  const lines = [
    `Chipped GW${DASH.gw} Optimal Best XI (${getFormationLabel(xi)}) — ${DASH.best_xi.total_xpts} xPts`,
    cap ? `Captain (C): ${cap.name} (${cap.xpts} xPts)` : `Unlock full Best XI & Captaincy on Chipped`,
    `chipped.co.ke`
  ];
  copyTextToClipboard(lines.join("\n"), "shareMsg", "Copied GW Best XI summary for your mini-league chat.");
}

function copyTeamShareText() {
  if (!LAST_TEAM_REPORT) return;
  const r = LAST_TEAM_REPORT;
  const capText = r.recommended_captain ? `${r.recommended_captain.name} (${r.recommended_captain.xpts} xPts)` : "N/A";
  const moveText = r.transfer_out && r.transfer_in ? `${r.transfer_out.name} -> ${r.transfer_in.name}` : "Hold / Roll";
  const lines = [
    `Rate My Team — ${r.team_name} (GW${r.gw})`,
    `Grade ${r.grade} · ${r.squad_rating}/100 (${r.squad_xpts} / ${r.optimal_xpts} xPts)`,
    `Captain Pick: ${capText} | Move: ${moveText} | Chip: ${r.recommended_chip}`,
    `chipped.co.ke`
  ];
  copyTextToClipboard(lines.join("\n"), "teamShareMsg", "Copied Rate My Team scorecard summary.");
}

async function initiatePayment() {
  const phone = document.getElementById("payPhone")?.value.trim() || "";
  const msg = document.getElementById("payMsg");
  if (msg) { msg.className = "msg"; msg.textContent = "Sending M-Pesa prompt..."; }

  const res = await fetch("/api/pay/stk-push", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ phone, gw: DASH ? DASH.gw : null })
  }).then(r => r.json());

  if (!res.ok) {
    if (msg) { msg.className = "msg err"; msg.textContent = res.error || "Payment initiation failed."; }
    return;
  }

  REF_ID = res.ref_id;
  PHONE = res.phone || phone;
  localStorage.setItem("chipped_ref", REF_ID);
  localStorage.setItem("chipped_phone", PHONE);
  if (msg) msg.textContent = res.message;

  if (res.paid) {
    setTimeout(() => { closeModals(); loadDashboard(); }, 600);
    return;
  }

  if (pollTimer) clearInterval(pollTimer);
  pollTimer = setInterval(async () => {
    const q = PHONE ? `?phone=${encodeURIComponent(PHONE)}` : "";
    const st = await fetch(`/api/pay/status/${encodeURIComponent(REF_ID)}${q}`).then(r => r.json());
    if (st.paid) {
      clearInterval(pollTimer);
      if (msg) msg.textContent = "Payment confirmed! Unlocking Pro...";
      setTimeout(() => { closeModals(); loadDashboard(); }, 600);
    }
  }, 3500);
}

async function restoreWithPhone() {
  const phone = document.getElementById("restorePhone")?.value.trim() || "";
  const msg = document.getElementById("restoreMsg");
  if (msg) { msg.className = "msg"; msg.textContent = "Verifying payment for this Gameweek..."; }

  const res = await fetch("/api/pay/restore-phone", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ phone, gw: DASH ? DASH.gw : null })
  }).then(r => r.json());

  if (!res.ok || !res.paid) {
    if (msg) { msg.className = "msg err"; msg.textContent = res.error || "Could not verify payment for that phone number."; }
    return;
  }

  PHONE = res.phone || phone;
  localStorage.setItem("chipped_phone", PHONE);
  if (msg) msg.textContent = res.message;
  setTimeout(() => { closeModals(); loadDashboard(); }, 600);
}

function updateCountdown(iso) {
  if (!iso) return;
  const target = new Date(iso).getTime();
  const diff = Math.max(0, target - Date.now());
  const d = Math.floor(diff / 86400000);
  const h = Math.floor((diff % 86400000) / 3600000);
  const m = Math.floor((diff % 3600000) / 60000);
  const el = document.getElementById("statCountdown");
  if (el) el.textContent = `${d}d ${String(h).padStart(2, "0")}h ${String(m).padStart(2, "0")}m`;
}

function buildAuthQuery() {
  const params = new URLSearchParams();
  if (REF_ID) params.set("ref_id", REF_ID);
  if (PHONE) params.set("phone", PHONE);
  const qs = params.toString();
  return qs ? `?${qs}` : "";
}

async function loadDashboard() {
  DASH = await fetch(`/api/dashboard${buildAuthQuery()}`).then(r => r.json());

  ["navPrice", "heroPrice", "bannerPrice", "guidePrice", "modalPrice", "payBtnPrice"].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.textContent = DASH.price_kes;
  });

  if (document.getElementById("statGw")) document.getElementById("statGw").textContent = `GW ${DASH.gw}`;
  if (document.getElementById("pitchWatermarkText")) {
    document.getElementById("pitchWatermarkText").textContent = `chipped.co.ke · GW ${DASH.gw} Best XI`;
  }
  updateCountdown(DASH.deadline_time);

  if (DASH.public_top?.length && document.getElementById("statTopPick")) {
    document.getElementById("statTopPick").textContent = `${DASH.public_top[0].name} (${DASH.public_top[0].xpts})`;
  }
  if (document.getElementById("statXiPts") && DASH.best_xi) {
    document.getElementById("statXiPts").textContent = `${DASH.best_xi.total_xpts} xPts`;
  }

  const nav = document.getElementById("navActions");
  if (nav) {
    nav.innerHTML = DASH.is_pro
      ? `${PHONE ? `<span class="pill">+${esc(PHONE)}</span>` : ""}<span class="pill pro">PRO ACTIVE</span>`
      : `<button class="btn btn-ghost" onclick="openRestoreModal()">Paid Number</button>
         <button class="btn btn-primary" onclick="openPayModal()">Unlock Pro · KES ${DASH.price_kes}</button>`;
  }

  if (document.getElementById("proBadge")) {
    document.getElementById("proBadge").textContent = DASH.is_pro ? "PRO UNLOCKED" : "PREVIEW MODE";
  }
  if (document.getElementById("lockBanner")) {
    document.getElementById("lockBanner").style.display = DASH.is_pro ? "none" : "flex";
  }

  const xi = DASH.best_xi?.xi || [];
  renderFormationPitch("bestXiPitch", xi, {
    captainId: DASH.best_xi?.captain_id,
    viceId: DASH.best_xi?.vice_id,
    formationBadgeId: "formationPill",
    legendContainerId: "bestXiLegend",
  });
  renderFormationPitch("squadViewPitch", xi, {
    captainId: DASH.best_xi?.captain_id,
    viceId: DASH.best_xi?.vice_id,
    formationBadgeId: "squadViewFormation",
    legendContainerId: "squadViewLegend",
  });

  const capCandidates = [...xi].sort((a, b) => b.xpts - a.xpts).slice(0, 3);
  const capHtml = capCandidates.map((p, i) => `
    <div class="cap-item ${p.locked ? "locked" : ""}">
      <div style="display:flex;align-items:center;gap:10px;">
        <div class="cap-rank">#${i + 1}</div>
        <div>
          <div style="font-weight:800;font-size:0.92rem;">${esc(p.name)} <span style="color:var(--muted);font-size:0.76rem;">(${esc(p.team)})</span></div>
          <div style="font-size:0.76rem;color:var(--muted);">${esc(p.opp)} · FDR ${p.fdr}</div>
        </div>
      </div>
      <div style="text-align:right;" class="num">
        <div style="font-weight:900;color:var(--fpl-mint);font-size:0.94rem;">${(p.xpts * 2).toFixed(1)} pts</div>
        <div style="font-size:0.7rem;color:var(--muted);">2× Captain</div>
      </div>
    </div>
  `).join("");
  if (document.getElementById("captainSpotlight")) document.getElementById("captainSpotlight").innerHTML = capHtml;
  if (document.getElementById("captainsViewList")) document.getElementById("captainsViewList").innerHTML = capHtml;

  const topHtml = (DASH.public_top || []).map(p => `
    <tr>
      <td><strong>${esc(p.name)}</strong> <span style="color:var(--muted);font-size:0.76rem;">${esc(p.team)}</span></td>
      <td>${esc(p.pos)}</td>
      <td class="num">£${Number(p.price).toFixed(1)}m</td>
      <td>${esc(p.opp)}</td>
      <td><span class="fdr fdr-${p.fdr}">${p.fdr}</span></td>
      <td class="num"><strong>${p.xpts}</strong></td>
    </tr>
  `).join("");
  if (document.getElementById("publicTopBody")) document.getElementById("publicTopBody").innerHTML = topHtml;
  if (document.getElementById("playersViewBody")) document.getElementById("playersViewBody").innerHTML = topHtml;

  const diffHtml = (DASH.differentials || []).map(p => `
    <tr class="${p.locked ? "locked-row" : ""}">
      <td><strong>${esc(p.name)}</strong> <span style="color:var(--muted);font-size:0.76rem;">${esc(p.team)}</span></td>
      <td class="num">${p.selected_by}%</td>
      <td>${esc(p.opp)}</td>
      <td class="num" style="color:var(--fpl-mint);"><strong>${p.xpts}</strong></td>
    </tr>
  `).join("");
  if (document.getElementById("differentialsBody")) document.getElementById("differentialsBody").innerHTML = diffHtml;
  if (document.getElementById("scoutViewBody")) document.getElementById("scoutViewBody").innerHTML = diffHtml;

  if (document.getElementById("valueBody")) {
    document.getElementById("valueBody").innerHTML = (DASH.value_picks || []).map(p => `
      <tr>
        <td><strong>${esc(p.name)}</strong> <span style="color:var(--muted);font-size:0.76rem;">${esc(p.team)}</span></td>
        <td class="num">£${Number(p.price).toFixed(1)}m</td>
        <td class="num">${p.xpts}</td>
        <td class="num" style="color:var(--fpl-cyan);"><strong>${p.value_ratio}</strong></td>
      </tr>
    `).join("");
  }

  if (document.getElementById("trendingBody")) {
    document.getElementById("trendingBody").innerHTML = (DASH.trending_in || []).map(p => `
      <tr>
        <td><strong>${esc(p.name)}</strong></td>
        <td>${esc(p.team)}</td>
        <td class="num">£${Number(p.price).toFixed(1)}m</td>
        <td class="num" style="color:var(--fpl-mint);">+${Number(p.transfers_in).toLocaleString()}</td>
      </tr>
    `).join("");
  }

  const moversHtml = (DASH.price_movers && DASH.price_movers.length)
    ? DASH.price_movers.map(p => `
        <tr>
          <td><strong>${esc(p.name)}</strong></td>
          <td>${esc(p.team)}</td>
          <td class="num">£${Number(p.price).toFixed(1)}m</td>
          <td class="num" style="color:${p.price_delta > 0 ? "var(--fpl-mint)" : "var(--fpl-pink)"};">
            <strong>${p.price_delta > 0 ? "+" : ""}£${Number(p.price_delta).toFixed(1)}m</strong>
          </td>
        </tr>
      `).join("")
    : `<tr><td colspan="4" style="color:var(--muted);">No price changes recorded yet this Gameweek.</td></tr>`;
  if (document.getElementById("priceMoversBody")) document.getElementById("priceMoversBody").innerHTML = moversHtml;
  if (document.getElementById("pricesViewBody")) document.getElementById("pricesViewBody").innerHTML = moversHtml;

  const fixHtml = (DASH.fixtures || []).map(f => `
    <tr>
      <td><strong>${esc(f.home_name)}</strong> (${esc(f.home)})</td>
      <td><span class="fdr fdr-${f.home_fdr}">${f.home_fdr}</span></td>
      <td><strong>${esc(f.away_name)}</strong> (${esc(f.away)})</td>
      <td><span class="fdr fdr-${f.away_fdr}">${f.away_fdr}</span></td>
    </tr>
  `).join("");
  if (document.getElementById("fixturesBody")) document.getElementById("fixturesBody").innerHTML = fixHtml;
  if (document.getElementById("fixturesViewBody")) document.getElementById("fixturesViewBody").innerHTML = fixHtml;

  if (document.getElementById("injuriesBody")) {
    document.getElementById("injuriesBody").innerHTML = (DASH.injuries || []).map(p => `
      <tr>
        <td><strong>${esc(p.name)}</strong></td>
        <td>${esc(p.team)}</td>
        <td class="num">${p.chance}%</td>
        <td style="color:var(--muted);font-size:0.8rem;">${esc(p.news || "Doubtful")}</td>
      </tr>
    `).join("");
  }

  const links = [];
  if (DASH.support?.email) links.push(`<a href="mailto:${esc(DASH.support.email)}">${esc(DASH.support.email)}</a>`);
  if (DASH.support?.whatsapp) links.push(`<a href="https://wa.me/${esc(DASH.support.whatsapp)}" target="_blank">WhatsApp</a>`);
  if (DASH.support?.x_url) links.push(`<a href="${esc(DASH.support.x_url)}" target="_blank">X</a>`);
  if (document.getElementById("footerLinks")) {
    document.getElementById("footerLinks").innerHTML = links.length ? " · " + links.join(" · ") : "";
  }
}

function setTransferPlanMode(mode) {
  TRANSFER_PLAN_MODE = mode;
  if (LAST_TEAM_REPORT) renderMyTeamReport(LAST_TEAM_REPORT);
}

function renderMyTeamReport(res) {
  const out = document.getElementById("myTeamResult");
  if (!out) return;

  const barsHtml = ["GKP", "DEF", "MID", "FWD"].map(pos => {
    const pct = (res.pos_bars && res.pos_bars[pos]) || 75;
    return `
      <div class="pos-bar-row">
        <span>${pos}</span>
        <div class="pos-track"><div class="pos-fill" style="width:${pct}%;"></div></div>
        <span class="num">${pct}%</span>
      </div>`;
  }).join("");

  const insightsHtml = (res.insights || []).map(line => `<li>${esc(line)}</li>`).join("");

  const activeMoves = TRANSFER_PLAN_MODE === "combined" ? (res.combined_plan || []) : (res.pick_one_plan || []);
  const movesHtml = activeMoves.length
    ? activeMoves.map(m => `
        <div class="transfer-card">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
            <strong style="color:var(--fpl-mint);">+${m.gain_5gw} xPts over the next 5 gameweeks</strong>
            ${m.hit_cost > 0 ? `<span class="hit-pill">-${m.hit_cost} HIT</span>` : `<span class="pill pro">FREE TRANSFER</span>`}
          </div>
          <div class="transfer-pair">
            <div class="info-box">
              <div class="sec-kicker" style="color:var(--fpl-pink);">OUT</div>
              <strong>${esc(m.out.name)}</strong> <span class="muted">(${esc(m.out.team)} · £${Number(m.out.price).toFixed(1)}m)</span>
              <div class="muted">${esc(m.out.opp)} · ${m.out.xpts} GW xPts</div>
            </div>
            <div style="text-align:center;font-weight:900;color:var(--fpl-mint);">→</div>
            <div class="info-box">
              <div class="sec-kicker">IN</div>
              <strong>${esc(m.in.name)}</strong> <span class="muted">(${esc(m.in.team)} · £${Number(m.in.price).toFixed(1)}m)</span>
              <div class="muted">${esc(m.in.opp)} · ${m.in.xpts} GW xPts</div>
            </div>
          </div>
        </div>
      `).join("")
    : `<p class="muted" style="margin-top:8px;">No urgent transfer upgrade clears the net xPts threshold — rolling your transfer is viable.</p>`;

  const leaguesHtml = (res.mini_leagues || []).length
    ? (res.mini_leagues || []).map(lg => `
        <div class="league-row">
          <div>
            <strong>${esc(lg.name)}</strong>
            <div class="muted">League ID: ${lg.id} · You're #${lg.rank || "-"}</div>
          </div>
          <button class="btn btn-sm btn-ghost" onclick="inspectMiniLeague(${lg.id})">Inspect</button>
        </div>
      `).join("")
    : `<p class="muted" style="margin-top:8px;">No classic private mini-leagues found on this entry.</p>`;

  const availHtml = (res.available_chips || []).length
    ? (res.available_chips || []).map(c => `<span class="pill pro">${esc(c.label)}</span>`).join(" ")
    : `<span class="pill used">None left this half</span>`;

  const usedHtml = (res.used_chips || []).length
    ? (res.used_chips || []).map(u => `<span class="pill used">${esc(u.chip)} (GW${u.gw})</span>`).join(" ")
    : `<span class="muted">None used yet this half</span>`;

  out.innerHTML = `
    <div class="share-card">
      <div class="share-card-header">
        <div class="grade-hero">
          <div class="grade-letter grade-${esc(res.grade)}">${esc(res.grade)}</div>
          <div>
            <div class="sec-kicker">AI Squad Rating · GW ${res.gw}</div>
            <div style="font-size:1.35rem;font-weight:900;" class="num">${res.squad_rating}/100 <span class="muted">vs. today's optimal squad</span></div>
            <div class="muted">${esc(res.team_name)} · ${esc(res.manager)}</div>
          </div>
        </div>
        <button class="btn btn-sm btn-primary" onclick="copyTeamShareText()">Copy Scorecard</button>
      </div>

      <div class="pos-bars">${barsHtml}</div>
      <ul class="insight-list">${insightsHtml}</ul>

      <div class="grid-3" style="margin-top:14px;">
        <div class="info-box">
          <div class="metric-label">Projected Score (XI, 2× C)</div>
          <div class="metric-val mint num">${res.squad_xpts} xPts</div>
        </div>
        <div class="info-box">
          <div class="metric-label">Squad Sell Value + Bank</div>
          <div class="metric-val num">£${Number(res.sell_value).toFixed(1)}m <span class="muted">(£${Number(res.bank).toFixed(1)}m ITB)</span></div>
        </div>
        <div class="info-box">
          <div class="metric-label">Chip Call</div>
          <div class="metric-val" style="color:var(--fpl-cyan);">${esc(res.recommended_chip)}</div>
        </div>
      </div>

      <div class="share-card-footer">
        <span>Screenshot &amp; share in your mini-league chat</span>
        <span class="watermark-brand">chipped.co.ke</span>
      </div>
      <div class="msg" id="teamShareMsg"></div>
    </div>

    <div class="card" style="margin-top:16px;background:rgba(21,0,24,0.72);">
      <div class="card-header">
        <div>
          <div class="sec-kicker">Your Pitch &amp; Bench · <span id="userTeamFormation">${esc(res.formation)}</span></div>
          <h3 class="card-title">Starting XI &amp; Bench Breakdown</h3>
        </div>
      </div>
      <div class="pitch-wrap" id="userTeamPitch"></div>
      <div class="pitch-legend" id="userTeamLegend"></div>
      <div class="bench-strip">
        <div class="sec-kicker">Bench</div>
        <div class="bench-row">${(res.bench || []).map(p => renderPlayerJerseyCard(p, { showOwned: true })).join("")}</div>
      </div>
    </div>

    <div class="card" style="margin-top:16px;background:rgba(21,0,24,0.72);">
      <div class="card-header">
        <div>
          <div class="sec-kicker">5-Gameweek Horizon</div>
          <h3 class="card-title">Suggested Transfers</h3>
        </div>
        <div class="plan-toggle">
          <button class="btn btn-sm ${TRANSFER_PLAN_MODE === "combined" ? "btn-primary" : "btn-ghost"}" onclick="setTransferPlanMode('combined')">Combined Plan</button>
          <button class="btn btn-sm ${TRANSFER_PLAN_MODE === "pick_one" ? "btn-primary" : "btn-ghost"}" onclick="setTransferPlanMode('pick_one')">Pick One</button>
        </div>
      </div>
      ${movesHtml}
    </div>

    <div class="grid-2" style="margin-top:16px;">
      <div class="card" style="background:rgba(21,0,24,0.72);">
        <div class="card-header">
          <h3 class="card-title">4-Chip Strategy: ${esc(res.recommended_chip)}</h3>
          <span class="pill pro">CHIP ADVISOR</span>
        </div>
        <p style="font-size:0.88rem;margin-bottom:10px;">${esc(res.chip_advice)}</p>
        ${res.expiry_note ? `<p style="font-size:0.82rem;color:var(--fpl-amber);margin-bottom:10px;">${esc(res.expiry_note)}</p>` : ""}
        <div style="display:flex;flex-direction:column;gap:8px;font-size:0.82rem;">
          <div><span class="muted">Available:</span> ${availHtml}</div>
          <div><span class="muted">Used:</span> ${usedHtml}</div>
        </div>
      </div>

      <div class="card" style="background:rgba(21,0,24,0.72);">
        <div class="card-header">
          <h3 class="card-title">Check Your Mini-Leagues</h3>
        </div>
        ${leaguesHtml}
        <div class="rmt-form" style="margin-top:12px;">
          <input type="text" inputmode="numeric" id="customLeagueIdInput" placeholder="Enter League ID directly" />
          <button class="btn btn-sm btn-ghost" onclick="inspectMiniLeague()">Load League</button>
        </div>
        <div id="miniLeagueDetail" style="margin-top:10px;"></div>
      </div>
    </div>
  `;

  renderFormationPitch("userTeamPitch", res.xi || [], {
    captainId: res.captain_id,
    viceId: res.vice_id,
    showOwned: true,
    formationBadgeId: "userTeamFormation",
    legendContainerId: "userTeamLegend",
  });
}

async function analyzeMyTeam() {
  const tid = document.getElementById("teamIdInput")?.value.trim() || "";
  const out = document.getElementById("myTeamResult");
  if (!out) return;
  if (!tid || !/^\d+$/.test(tid)) {
    out.textContent = "Please enter a valid numeric FPL Team ID.";
    return;
  }
  out.textContent = "Grading your squad, positional efficiency, 5-GW transfers, and mini-leagues...";
  const res = await fetch(`/api/my-team/${encodeURIComponent(tid)}${buildAuthQuery()}`).then(r => r.json());
  if (!res.ok) {
    out.innerHTML = `<span style="color:#ff85a8;">${esc(res.error)}</span>`;
    if (res.locked) openPayModal();
    return;
  }
  LAST_TEAM_REPORT = res;
  renderMyTeamReport(res);
}

async function inspectMiniLeague(passedId = null) {
  const lid = passedId || document.getElementById("customLeagueIdInput")?.value.trim() || "";
  const box = document.getElementById("miniLeagueDetail");
  if (!box || !lid) return;
  box.textContent = "Loading mini-league standings...";
  const res = await fetch(`/api/league/${encodeURIComponent(lid)}${buildAuthQuery()}`).then(r => r.json());
  if (!res.ok) {
    box.innerHTML = `<span style="color:#ff85a8;">${esc(res.error)}</span>`;
    return;
  }
  const rows = (res.top_entries || []).map(r => `
    <tr>
      <td class="num">#${r.rank}</td>
      <td><strong>${esc(r.team_name)}</strong> <span class="muted">(${esc(r.manager)})</span></td>
      <td class="num">${r.event_total}</td>
      <td class="num"><strong>${r.total}</strong></td>
    </tr>
  `).join("");
  box.innerHTML = `
    <div class="sec-kicker" style="margin-bottom:6px;">${esc(res.name)} · Top ${res.managers_count} Shown</div>
    <div class="table-wrap"><table><thead><tr><th>Rank</th><th>Team</th><th>GW</th><th>Total</th></tr></thead><tbody>${rows}</tbody></table></div>
  `;
}

async function loadAccuracy() {
  const box = document.getElementById("accuracyContainer");
  if (!box) return;
  const data = await fetch("/api/accuracy").then(r => r.json());
  const rows = (data.history || []).map(r => `
    <tr>
      <td class="num">GW ${r.gw}</td>
      <td><strong>${esc(r.player_name)}</strong></td>
      <td class="num">${r.predicted_xpts} xPts</td>
      <td class="num">${r.actual_pts !== null && r.actual_pts !== undefined ? r.actual_pts + " pts" : "Pending"}</td>
    </tr>
  `).join("");
  box.innerHTML = `
    <div class="grid-2" style="margin-bottom:14px;">
      <div class="info-box"><div class="metric-label">Settled Gameweeks</div><div class="metric-val mint num">${data.settled_count || 0}</div></div>
      <div class="info-box"><div class="metric-label">6+ Raw Points Hit Rate</div><div class="metric-val mint num">${data.hit_rate || 0}%</div></div>
    </div>
    ${rows ? `<div class="table-wrap"><table><thead><tr><th>GW</th><th>Top Captain Pick</th><th>Predicted</th><th>Actual</th></tr></thead><tbody>${rows}</tbody></table></div>` : `<p class="muted">No settled Gameweek logs recorded in SQLite yet — picks will populate automatically as Gameweeks complete.</p>`}
  `;
}

async function loadChangelog() {
  const box = document.getElementById("changelogList");
  if (!box) return;
  const data = await fetch("/api/changelog").then(r => r.json());
  box.innerHTML = (data.entries || []).map(e => `
    <div class="faq-item" style="margin-bottom:10px;">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:6px;">
        <strong>${esc(e.version)} — ${esc(e.title)}</strong>
        <span class="pill pro">${esc(e.date)}</span>
      </div>
      <ul class="insight-list">${(e.items || []).map(i => `<li>${esc(i)}</li>`).join("")}</ul>
    </div>
  `).join("");
}

window.addEventListener("popstate", () => {
  applyView(PATH_TO_VIEW[window.location.pathname] || "hub");
});

document.addEventListener("DOMContentLoaded", () => {
  applyView(PATH_TO_VIEW[window.location.pathname] || "hub");
  loadDashboard();
});