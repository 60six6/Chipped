import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from html import escape as html_escape
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import database as db

log = logging.getLogger("chipped")

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"
INDEX_HTML_PATH = TEMPLATES_DIR / "index.html"
LOGO_PATH = STATIC_DIR / "logo.jpg"

FPL_BASE = "https://fantasy.premierleague.com/api"
SITE_URL = os.getenv("SITE_URL", "https://chipped.co.ke").rstrip("/")
PAYSTACK_SECRET_KEY = os.getenv("PAYSTACK_SECRET_KEY", "").strip()
# Fail closed: if PAYMENT_PROVIDER is not set, a configured Paystack key means REAL payments.
PAYMENT_PROVIDER = (os.getenv("PAYMENT_PROVIDER") or ("PAYSTACK" if PAYSTACK_SECRET_KEY else "DEMO")).strip().upper()
UNLOCK_PRICE_KES = int(os.getenv("UNLOCK_PRICE_KES", "20"))
SUPPORT_EMAIL = os.getenv("SUPPORT_EMAIL", "support@chipped.co.ke").strip()
SUPPORT_WHATSAPP = os.getenv("SUPPORT_WHATSAPP", "").strip()
SUPPORT_X_URL = os.getenv("SUPPORT_X_URL", "").strip()

# ---------------------------------------------------------------------------
# Model constants. Everything the methodology page says is generated from these,
# so the published description can never drift from the code.
# ---------------------------------------------------------------------------
APP_VERSION = "2.5.0"
W_EP_NEXT, W_FORM, W_PPG = 0.48, 0.30, 0.22          # xPts blend (this gameweek)
ICT_DIVISOR, ICT_CAP = 120.0, 1.1                      # + min(ICT / 120, 1.1)
W5_FORM, W5_PPG, W5_EP = 0.45, 0.40, 0.15              # 5-GW projection blend (per gameweek)
FDR_MULT = {1: 1.18, 2: 1.09, 3: 1.0, 4: 0.90, 5: 0.80}
DGW_MULT = 1.85                                        # two fixtures in one gameweek
MIN_CHANCE_OPTIMAL = 75                                # minimum chance of playing for optimiser / transfers
BENCH_WEIGHT = 0.10                                    # bench xPts weight inside the optimiser objective
GRADE_BANDS = ((90, "A"), (80, "B"), (70, "C"), (0, "D"))   # min rating % -> letter grade
TRANSFER_HIT_COST = 4
HIT_THRESHOLD_EXTRA = 1.5                              # a transfer must beat (hit + 1.5) xPts over 5 GWs
MAX_PLAN_STEPS = 3
CAPTAIN_HIT_PTS = 6                                    # captain "hit" = scored at least this many points
LEAGUE_SAMPLE_SIZE = max(5, min(50, int(os.getenv("LEAGUE_SAMPLE_SIZE", "30"))))
LEAGUE_TEMPLATE_PCT = 50                               # template = owned by >= 50% of sampled rivals
LEAGUE_DIFF_PCT = 20                                   # differential = you own it, <= 20% of rivals do
MINI_LEAGUE_LIST_FREE = False                          # True = list leagues free, analysis stays Pro
CTX_STALE_MAX_AGE = 6 * 3600                           # serve last good FPL data for up to 6h if FPL is down
PAYSTACK_LOOKBACK_DAYS = 14

DATA_ATTRIBUTION = (
    "Player, fixture, price and ownership data comes from the official Fantasy Premier League (FPL) API. "
    "Chipped's expected points (xPts), rankings and ratings are model estimates, not guarantees. "
    "Chipped is an independent project and is not affiliated with or endorsed by the Premier League or Fantasy Premier League."
)

app = FastAPI(title="Chipped — FPL Analytics & Squad Decisions", docs_url=None, redoc_url=None)
app.add_middleware(GZipMiddleware, minimum_size=800)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# In-memory TTL caches & rate limiting
_CACHE: Dict[str, Tuple[float, Any]] = {}
_RATE_BUCKETS: Dict[str, List[float]] = defaultdict(list)
VERIFIED_PRO_CACHE: Dict[str, float] = {}
_NEG_PRO_CACHE: Dict[str, float] = {}
_CACHE_MAX_ENTRIES = 3000

REF_RE = re.compile(r"^CHIP_(\d+)_(254\d{9})_(\d+)$")

CHANGELOG_ENTRIES = [
    {
        "date": "2026-12-03",
        "version": "v2.5.0",
        "title": "Rate My Team Upgrade, Mini-League Check & Trust Pages",
        "items": [
            "Rate My Team now has a free team rating, pitch view and transfer preview; Pro unlocks the full transfer plan and the mini-league check (template, differentials, exposure).",
            "Transfer ideas now use estimated sell prices, an estimated free-transfer count and fixture-aware 5-GW projections, all marked as estimates.",
            "Added a Data & Methodology page and a Terms page, and refreshed the Privacy Policy draft so it matches what the site actually does.",
            "Captain accuracy now reports misses and averages alongside the hit rate.",
            "Fixed Bench Boost tracking, tightened payment checks and added a live price/transfer ticker feed."
        ]
    },
    {
        "date": "2026-12-02",
        "version": "v2.4.0",
        "title": "Club-Authentic SVG Kits, Dynamic Formations & Upgraded Rate My Team",
        "items": [
            "Added 20-club SVG jersey system with real club kit patterns and goalkeeper contrast kits.",
            "Replaced fixed 1-4-4-2 pitch with dynamic formation detection (3-4-3, 3-5-2, 4-3-3, 4-4-2, 5-3-2, etc.).",
            "Upgraded Rate My Team with A–D grades, GKP/DEF/MID/FWD efficiency bars, Squad Sell Value, Combined vs. Pick One transfer plans, and Mini-League rankings.",
            "Published Privacy Policy (/privacy), public Changelog (/changelog), and official FPL data attribution."
        ]
    },
    {
        "date": "2026-11-18",
        "version": "v2.3.0",
        "title": "4-Chip Strategy Advisor & Shareable Scorecards",
        "items": [
            "Added Wildcard, Free Hit, Bench Boost, and Triple Captain availability tracking and timing advice.",
            "Added one-tap shareable summaries for Optimal Best XI and Rate My Team scorecards."
        ]
    },
    {
        "date": "2026-11-04",
        "version": "v2.2.0",
        "title": "M-Pesa Paid Number Restore & Hardened Paystack Verification",
        "items": [
            "Added instant cross-device unlock restoration using your M-Pesa phone number.",
            "Enforced server-side Gameweek and KES amount verification with HMAC-SHA512 webhook checks."
        ]
    },
    {
        "date": "2026-10-20",
        "version": "v2.1.0",
        "title": "Live Captain Pick Accuracy Tracker",
        "items": [
            "Launched public pre-deadline vs. settled Gameweek captaincy accuracy logging."
        ]
    }
]

SHELL_PATHS = {
    "/",
    "/squad",
    "/captains",
    "/prices",
    "/players",
    "/scout",
    "/fixtures",
    "/my-team",
    "/accuracy",
    "/cup",
    "/how-it-works",
    "/privacy",
    "/terms",
    "/data-and-methodology",
    "/changelog",
}

SEO_META: Dict[str, Tuple[str, str]] = {
    "/": (
        "Chipped — FPL xPts, Optimal Squad & Rate My Team",
        "Mathematically optimal FPL Best XI, expected points (xPts), club kits, differentials, and Rate My Team advisor for Kenya."
    ),
    "/squad": (
        "Optimal FPL Squad — Chipped xPts Best XI",
        "The model's best 15-man FPL squad and Best XI within £100m, ranked by expected points (xPts)."
    ),
    "/captains": (
        "FPL Captain Picks — Chipped xPts Rankings",
        "Top FPL captain options this gameweek ranked by expected points, plus Chipped's public captain accuracy record."
    ),
    "/prices": (
        "FPL Price Changes & Transfer Trends — Chipped",
        "Latest FPL price movers and most-transferred players this gameweek, from official FPL data."
    ),
    "/players": (
        "All FPL Players — xPts, Value & Form | Chipped",
        "Search and sort every FPL player by expected points, price, value and form."
    ),
    "/scout": (
        "FPL Differentials & Value Picks — Chipped",
        "Low-ownership FPL differentials and best-value players ranked by expected points."
    ),
    "/fixtures": (
        "FPL Fixtures & Injury Watch — Chipped",
        "This gameweek's fixtures with difficulty ratings, plus popular players with fitness doubts."
    ),
    "/my-team": (
        "Rate My Team — Chipped FPL Squad Audit & Transfer Planner",
        "Grade your FPL squad (A–D), check positional strength bars, simulate Combined vs Pick One transfers, and inspect mini-leagues."
    ),
    "/accuracy": (
        "Captain Pick Accuracy — Chipped FPL",
        "Chipped's public record of pre-deadline captain picks versus points actually scored, misses included."
    ),
    "/cup": (
        "Pro Cup — Chipped FPL",
        "The Chipped Pro Cup for Kenyan FPL managers."
    ),
    "/how-it-works": (
        "How Chipped Works — xPts, Best XI & Rate My Team",
        "How Chipped turns official FPL data into expected points, the Best XI and your team rating."
    ),
    "/privacy": (
        "Privacy Policy — Chipped FPL",
        "Zero-login privacy policy: how Chipped handles M-Pesa unlock verification and public FPL Team IDs without passwords."
    ),
    "/terms": (
        "Terms of Use — Chipped FPL",
        "Terms for using Chipped: predictions are estimates, how the KES unlock works, and how to reach support."
    ),
    "/data-and-methodology": (
        "Data & Methodology — Chipped FPL xPts Model",
        "Where Chipped's data comes from and exactly how xPts, the Best XI and team ratings are calculated."
    ),
    "/changelog": (
        "Changelog — Chipped FPL Updates & Model Releases",
        "Track feature releases, xPts model improvements, and transparency updates on Chipped."
    ),
}


def _prune_cache() -> None:
    now = time.time()
    for k in [k for k, (exp, _) in _CACHE.items() if exp < now]:
        _CACHE.pop(k, None)
    target = int(_CACHE_MAX_ENTRIES * 0.9)
    if len(_CACHE) > target:
        for k, _ in sorted(_CACHE.items(), key=lambda kv: kv[1][0])[: len(_CACHE) - target]:
            _CACHE.pop(k, None)


def _prune_verified() -> None:
    now = time.time()
    for store in (VERIFIED_PRO_CACHE, _NEG_PRO_CACHE):
        for k in [k for k, v in store.items() if v <= now]:
            store.pop(k, None)


def cache_get(key: str) -> Optional[Any]:
    item = _CACHE.get(key)
    if not item:
        return None
    exp, val = item
    if time.time() > exp:
        _CACHE.pop(key, None)
        return None
    return val


def cache_set(key: str, val: Any, ttl: int = 300) -> Any:
    _CACHE[key] = (time.time() + ttl, val)
    if len(_CACHE) > _CACHE_MAX_ENTRIES:
        _prune_cache()
    return val


def client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        first = xff.split(",")[0].strip()
        if first:
            return first[:64]
    return request.client.host if request.client else "unknown"


def check_rate_limit(ip: str, bucket: str, limit: int = 30, window: int = 60) -> None:
    now = time.time()
    key = f"{bucket}:{ip}"
    hits = [t for t in _RATE_BUCKETS[key] if now - t < window]
    if len(hits) >= limit:
        raise HTTPException(status_code=429, detail="Too many requests. Please slow down.")
    hits.append(now)
    _RATE_BUCKETS[key] = hits
    if len(_RATE_BUCKETS) > 5000:
        for k in [k for k, v in _RATE_BUCKETS.items() if not v or now - v[-1] > 3600]:
            _RATE_BUCKETS.pop(k, None)


_NO_STORE_PREFIXES = ("/api/pay", "/api/payments", "/api/my-team", "/api/league", "/api/dashboard")


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    if request.url.path.startswith(_NO_STORE_PREFIXES):
        response.headers["Cache-Control"] = "no-store"
    return response


def normalize_ke_phone(raw: str) -> Optional[str]:
    digits = re.sub(r"\D+", "", raw or "")
    if digits.startswith("0") and len(digits) == 10 and digits[1] in {"1", "7"}:
        return "254" + digits[1:]
    if digits.startswith("254") and len(digits) == 12 and digits[3] in {"1", "7"}:
        return digits
    if len(digits) == 9 and digits[0] in {"1", "7"}:
        return "254" + digits
    return None


_SHELL_CACHE: Dict[str, Any] = {"mtime": 0.0, "html": ""}


def _read_shell() -> Optional[str]:
    try:
        mtime = INDEX_HTML_PATH.stat().st_mtime
    except OSError:
        return None
    if _SHELL_CACHE["html"] and _SHELL_CACHE["mtime"] == mtime:
        return _SHELL_CACHE["html"]
    text = INDEX_HTML_PATH.read_text(encoding="utf-8")
    _SHELL_CACHE["mtime"] = mtime
    _SHELL_CACHE["html"] = text
    return text


def _set_head_tag(html: str, pattern: str, replacement: str, inject_if_missing: bool = True) -> str:
    new, n = re.subn(pattern, lambda _m: replacement, html, count=1, flags=re.S | re.I)
    if n:
        return new
    if inject_if_missing and "</head>" in html:
        return html.replace("</head>", replacement + "\n</head>", 1)
    return html


def _render_shell_html(path: str = "/", status_code: int = 200) -> HTMLResponse:
    html = _read_shell()
    if html is None:
        return HTMLResponse("<h1>templates/index.html missing</h1>", status_code=500)
    title, desc = SEO_META.get(path, SEO_META["/"])
    canonical = f"{SITE_URL}{path}"
    t = html_escape(title)
    d = html_escape(desc, quote=True)
    c = html_escape(canonical, quote=True)
    html = _set_head_tag(html, r"<title>.*?</title>", f"<title>{t}</title>")
    html = _set_head_tag(html, r"<meta\s+name=[\"']description[\"'][^>]*>", f'<meta name="description" content="{d}" />')
    html = _set_head_tag(html, r"<link\s+rel=[\"']canonical[\"'][^>]*>", f'<link rel="canonical" href="{c}" />')
    html = _set_head_tag(html, r"<meta\s+property=[\"']og:title[\"'][^>]*>", f'<meta property="og:title" content="{html_escape(title, quote=True)}" />', False)
    html = _set_head_tag(html, r"<meta\s+property=[\"']og:description[\"'][^>]*>", f'<meta property="og:description" content="{d}" />', False)
    html = _set_head_tag(html, r"<meta\s+property=[\"']og:url[\"'][^>]*>", f'<meta property="og:url" content="{c}" />', False)
    if status_code == 404:
        html = html.replace("</head>", '<meta name="robots" content="noindex" />\n</head>', 1)
    return HTMLResponse(html, status_code=status_code)


@app.get("/health")
@app.get("/healthz")
async def health():
    return {"ok": True, "service": "chipped", "provider": PAYMENT_PROVIDER}


@app.get("/favicon.ico")
async def favicon():
    if LOGO_PATH.exists():
        return FileResponse(str(LOGO_PATH), media_type="image/jpeg")
    return Response(status_code=204)


@app.get("/robots.txt", response_class=PlainTextResponse)
async def robots():
    return f"User-agent: *\nAllow: /\nSitemap: {SITE_URL}/sitemap.xml\n"


@app.get("/sitemap.xml")
async def sitemap():
    urls = "\n".join(
        f"  <url><loc>{SITE_URL}{p}</loc><changefreq>daily</changefreq></url>"
        for p in sorted(SHELL_PATHS)
    )
    xml = f'<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n{urls}\n</urlset>'
    return Response(content=xml, media_type="application/xml")


# ---------------------------------------------------------------------------
# HTTP helpers using requests + asyncio.to_thread (no httpx dependency)
# ---------------------------------------------------------------------------
_CTX_LOCK: Optional[asyncio.Lock] = None
_CTX_STALE: Optional[Tuple[float, Dict[str, Any]]] = None
_FPL_SEM: Optional[asyncio.Semaphore] = None


def _ctx_lock() -> asyncio.Lock:
    global _CTX_LOCK
    if _CTX_LOCK is None:
        _CTX_LOCK = asyncio.Lock()
    return _CTX_LOCK


def _fpl_sem() -> asyncio.Semaphore:
    global _FPL_SEM
    if _FPL_SEM is None:
        _FPL_SEM = asyncio.Semaphore(8)
    return _FPL_SEM


def _get_json_sync(url: str, headers: Optional[Dict[str, str]] = None, params: Optional[Dict[str, Any]] = None, timeout: float = 15.0) -> Any:
    req_headers = {"User-Agent": f"ChippedFPL/{APP_VERSION}"}
    if headers:
        req_headers.update(headers)
    resp = requests.get(url, headers=req_headers, params=params, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


async def fetch_json(url: str, ttl: int = 300) -> Any:
    cached = cache_get(f"http:{url}")
    if cached is not None:
        return cached
    data = await asyncio.to_thread(_get_json_sync, url, None, None, 15.0)
    return cache_set(f"http:{url}", data, ttl=ttl)


def _round_half_up(x: float) -> int:
    return int(x + 0.5)


def _fixture_multiplier(fdrs: List[int]) -> float:
    if not fdrs:
        return 0.0
    avg = _round_half_up(sum(fdrs) / len(fdrs))
    return FDR_MULT.get(avg, 1.0) * (DGW_MULT if len(fdrs) > 1 else 1.0)


def _c10(price: float) -> int:
    return int(round(float(price) * 10))


async def get_fpl_context() -> Dict[str, Any]:
    global _CTX_STALE
    cached = cache_get("fpl:context")
    if cached is not None:
        return cached
    async with _ctx_lock():
        cached = cache_get("fpl:context")
        if cached is not None:
            return cached
        try:
            ctx = await _build_fpl_context()
        except Exception:
            log.warning("FPL context build failed", exc_info=True)
            if _CTX_STALE and time.time() - _CTX_STALE[0] < CTX_STALE_MAX_AGE:
                stale = dict(_CTX_STALE[1])
                stale["stale"] = True
                return cache_set("fpl:context", stale, ttl=60)
            raise HTTPException(status_code=503, detail="Official FPL data is temporarily unavailable. Please try again shortly.")
        _CTX_STALE = (time.time(), ctx)
        return cache_set("fpl:context", ctx, ttl=300)


async def _build_fpl_context() -> Dict[str, Any]:
    bootstrap, fixtures = await asyncio.gather(
        fetch_json(f"{FPL_BASE}/bootstrap-static/", ttl=300),
        fetch_json(f"{FPL_BASE}/fixtures/", ttl=300),
    )

    events = bootstrap.get("events", [])
    current_ev = next((e for e in events if e.get("is_next")), None) or next(
        (e for e in events if e.get("is_current")), events[0] if events else {"id": 1}
    )
    gw = int(current_ev.get("id", 1))
    deadline_time = current_ev.get("deadline_time", "")

    teams_by_id = {t["id"]: t for t in bootstrap.get("teams", [])}
    pos_map = {1: "GKP", 2: "DEF", 3: "MID", 4: "FWD"}

    team_fdrs: Dict[int, Dict[int, List[int]]] = defaultdict(lambda: defaultdict(list))
    for f in fixtures:
        ev = f.get("event")
        if ev is None:
            continue
        ev = int(ev)
        team_fdrs[f.get("team_h")][ev].append(int(f.get("team_h_difficulty") or 3))
        team_fdrs[f.get("team_a")][ev].append(int(f.get("team_a_difficulty") or 3))

    gw_fixtures = [f for f in fixtures if f.get("event") == gw]
    team_opp: Dict[int, List[Tuple[str, int]]] = defaultdict(list)
    fixture_rows = []
    for f in gw_fixtures:
        h_id, a_id = f.get("team_h"), f.get("team_a")
        h_t, a_t = teams_by_id.get(h_id, {}), teams_by_id.get(a_id, {})
        h_short, a_short = h_t.get("short_name", "TBD"), a_t.get("short_name", "TBD")
        h_fdr = int(f.get("team_h_difficulty") or 3)
        a_fdr = int(f.get("team_a_difficulty") or 3)
        team_opp[h_id].append((f"{a_short} (H)", h_fdr))
        team_opp[a_id].append((f"{h_short} (A)", a_fdr))
        fixture_rows.append(
            {
                "home": h_short,
                "home_name": h_t.get("name", h_short),
                "home_fdr": h_fdr,
                "away": a_short,
                "away_name": a_t.get("name", a_short),
                "away_fdr": a_fdr,
            }
        )

    horizon = range(gw, gw + 5)
    players: List[Dict[str, Any]] = []
    players_by_id: Dict[int, Dict[str, Any]] = {}
    for el in bootstrap.get("elements", []):
        pid = int(el["id"])
        tid = int(el["team"])
        team_obj = teams_by_id.get(tid, {})
        t_short = team_obj.get("short_name", "UNK")
        pos = pos_map.get(int(el.get("element_type", 3)), "MID")
        now_cost = int(el.get("now_cost") or 50)
        price = round(now_cost / 10.0, 1)
        form = float(el.get("form") or 0.0)
        ppg = float(el.get("points_per_game") or 0.0)
        ep_next = float(el.get("ep_next") or 0.0)
        ict = float(el.get("ict_index") or 0.0)
        sel = float(el.get("selected_by_percent") or 0.0)
        status = el.get("status") or "a"
        chance = el.get("chance_of_playing_next_round")
        if chance is None:
            chance = {"a": 100, "d": 50}.get(status, 0)
        chance = int(chance)

        opps = team_opp.get(tid, [])
        fdrs_now = [o[1] for o in opps]
        if opps:
            opp_label = " + ".join(o[0] for o in opps)
            avg_fdr = _round_half_up(sum(fdrs_now) / len(fdrs_now))
        else:
            opp_label = "TBD"
            avg_fdr = 3
        gw_mult = _fixture_multiplier(fdrs_now)

        base_signal = (ep_next * W_EP_NEXT) + (form * W_FORM) + (ppg * W_PPG) + min(ict / ICT_DIVISOR, ICT_CAP)
        avail_mult = (chance / 100.0) if chance > 0 else 0.0
        xpts = round(max(0.0, base_signal * gw_mult * avail_mult), 1)

        signal_5gw = (form * W5_FORM) + (ppg * W5_PPG) + (ep_next * W5_EP)
        fixtures_5gw = sum(_fixture_multiplier(team_fdrs.get(tid, {}).get(e, [])) for e in horizon)
        xpts_5gw = round(max(0.0, signal_5gw * fixtures_5gw * avail_mult), 1)

        val_ratio = round(xpts / price, 2) if price > 0 else 0.0
        price_delta = round(float(el.get("cost_change_event") or 0) / 10.0, 1)

        p_obj = {
            "id": pid,
            "name": el.get("web_name", "Player"),
            "full_name": f"{el.get('first_name', '')} {el.get('second_name', '')}".strip(),
            "team": t_short,
            "team_id": tid,
            "pos": pos,
            "price": price,
            "xpts": xpts,
            "xpts_5gw": xpts_5gw,
            "selected_by": round(sel, 1),
            "opp": opp_label,
            "fdr": avg_fdr,
            "chance": chance,
            "news": el.get("news") or "",
            "transfers_in": int(el.get("transfers_in_event") or 0),
            "transfers_out": int(el.get("transfers_out_event") or 0),
            "price_delta": price_delta,
            "value_ratio": val_ratio,
            "form": form,
            "now_cost": now_cost,
            "start_cost": now_cost - int(el.get("cost_change_start") or 0),
        }
        players.append(p_obj)
        players_by_id[pid] = p_obj

    optimal = solve_optimal_squad(players)
    return {
        "gw": gw,
        "deadline_time": deadline_time,
        "players": players,
        "players_by_id": players_by_id,
        "fixtures": fixture_rows,
        "optimal": optimal,
        "built_at": time.time(),
        "stale": False,
    }


def _best_xi(squad: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    key = lambda x: x["xpts"]
    gkp = sorted([p for p in squad if p["pos"] == "GKP"], key=key, reverse=True)
    defs = sorted([p for p in squad if p["pos"] == "DEF"], key=key, reverse=True)
    mids = sorted([p for p in squad if p["pos"] == "MID"], key=key, reverse=True)
    fwds = sorted([p for p in squad if p["pos"] == "FWD"], key=key, reverse=True)
    xi = gkp[:1] + defs[:3] + mids[:2] + fwds[:1]
    flex = sorted(defs[3:] + mids[2:] + fwds[1:], key=key, reverse=True)
    xi.extend(flex[:4])
    return xi


def _squad_objective(squad: List[Dict[str, Any]]) -> float:
    xi = _best_xi(squad)
    xi_ids = {p["id"] for p in xi}
    top = max((p["xpts"] for p in xi), default=0.0)
    bench = sum(p["xpts"] for p in squad if p["id"] not in xi_ids)
    return sum(p["xpts"] for p in xi) + top + BENCH_WEIGHT * bench


def _greedy_build(
    pool: Dict[str, List[Dict[str, Any]]],
    min10: Dict[str, int],
    quotas: Dict[str, int],
    order: Tuple[str, ...],
    lam: float,
) -> Tuple[List[Dict[str, Any]], Dict[int, int], int, bool]:
    squad: List[Dict[str, Any]] = []
    club_counts: Dict[int, int] = defaultdict(int)
    budget10 = 1000
    need = dict(quotas)
    for pos in order:
        ranked = sorted(pool[pos], key=lambda p: p["xpts"] - lam * p["price"], reverse=True)
        for cand in ranked:
            if need[pos] == 0:
                break
            if club_counts[cand["team_id"]] >= 3:
                continue
            after = dict(need)
            after[pos] -= 1
            reserve = sum(after[k] * min10[k] for k in after)
            if budget10 - _c10(cand["price"]) >= reserve:
                squad.append(cand)
                club_counts[cand["team_id"]] += 1
                budget10 -= _c10(cand["price"])
                need[pos] -= 1
    return squad, club_counts, budget10, all(v == 0 for v in need.values())


def solve_optimal_squad(players: List[Dict[str, Any]]) -> Dict[str, Any]:
    quotas = {"GKP": 2, "DEF": 5, "MID": 5, "FWD": 3}
    pool = {
        pos: sorted([p for p in players if p["pos"] == pos and p["chance"] >= MIN_CHANCE_OPTIMAL], key=lambda x: x["xpts"], reverse=True)
        for pos in quotas
    }
    min10 = {pos: min((_c10(p["price"]) for p in pool[pos]), default=45) for pos in quotas}

    best: Optional[Tuple[float, List[Dict[str, Any]], Dict[int, int], int]] = None
    fallback_build = None
    for order in (("FWD", "MID", "DEF", "GKP"), ("MID", "FWD", "DEF", "GKP"), ("MID", "DEF", "FWD", "GKP")):
        for step in range(0, 25):
            lam = step * 0.05
            sq, cc, b10, complete = _greedy_build(pool, min10, quotas, order, lam)
            if fallback_build is None:
                fallback_build = (sq, cc, b10)
            if not complete:
                continue
            score = _squad_objective(sq)
            if best is None or score > best[0]:
                best = (score, sq, cc, b10)
    if best is not None:
        _, squad, club_counts, budget10 = best
    else:
        squad, club_counts, budget10 = fallback_build if fallback_build else ([], defaultdict(int), 1000)
        club_counts = defaultdict(int, club_counts)

    over_budget = False
    for pos, q in quotas.items():
        have = sum(1 for p in squad if p["pos"] == pos)
        if have >= q:
            continue
        used = {p["id"] for p in squad}
        cheap = sorted(
            [p for p in players if p["pos"] == pos and p["id"] not in used],
            key=lambda x: (x["chance"] < MIN_CHANCE_OPTIMAL, x["price"], -x["xpts"]),
        )
        for cand in cheap:
            if have >= q:
                break
            if club_counts[cand["team_id"]] >= 3:
                continue
            squad.append(cand)
            club_counts[cand["team_id"]] += 1
            budget10 -= _c10(cand["price"])
            have += 1
    if budget10 < 0:
        over_budget = True

    for _ in range(10):
        base = _squad_objective(squad)
        ids = {p["id"] for p in squad}
        best_gain, best_move = 1e-9, None
        for out in squad:
            room10 = budget10 + _c10(out["price"])
            for cand in pool[out["pos"]]:
                if cand["xpts"] <= out["xpts"]:
                    break
                if cand["id"] in ids or _c10(cand["price"]) > room10:
                    continue
                if cand["team_id"] != out["team_id"] and club_counts[cand["team_id"]] >= 3:
                    continue
                trial = [p for p in squad if p["id"] != out["id"]] + [cand]
                gain = _squad_objective(trial) - base
                if gain > best_gain:
                    best_gain, best_move = gain, (out, cand)
        if not best_move:
            break
        out, cand = best_move
        squad = [p for p in squad if p["id"] != out["id"]] + [cand]
        club_counts[out["team_id"]] -= 1
        club_counts[cand["team_id"]] += 1
        budget10 += _c10(out["price"]) - _c10(cand["price"])

    xi = _best_xi(squad)
    pos_order = {"GKP": 0, "DEF": 1, "MID": 2, "FWD": 3}
    xi.sort(key=lambda x: (pos_order[x["pos"]], -x["xpts"]))
    xi_ids = {x["id"] for x in xi}
    bench = [p for p in squad if p["id"] not in xi_ids]
    squad.sort(key=lambda x: (pos_order[x["pos"]], -x["xpts"]))

    ranked_xi = sorted(xi, key=lambda x: x["xpts"], reverse=True)
    cap_id = ranked_xi[0]["id"] if ranked_xi else None
    vice_id = ranked_xi[1]["id"] if len(ranked_xi) > 1 else None
    cap_bonus = ranked_xi[0]["xpts"] if ranked_xi else 0.0
    total_xpts = round(sum(p["xpts"] for p in xi) + cap_bonus, 1)

    d_c = sum(1 for p in xi if p["pos"] == "DEF")
    m_c = sum(1 for p in xi if p["pos"] == "MID")
    f_c = sum(1 for p in xi if p["pos"] == "FWD")

    return {
        "squad": squad,
        "xi": xi,
        "bench": bench,
        "formation": f"{d_c}-{m_c}-{f_c}",
        "captain_id": cap_id,
        "vice_id": vice_id,
        "total_xpts": total_xpts,
        "cost": round((1000 - budget10) / 10.0, 1),
        "bank": round(budget10 / 10.0, 1),
        "over_budget": over_budget,
        "method": "price-aware greedy builds + swap search",
    }


def _verify_paystack_tx_sync(ref_id: str, expected_gw: int) -> bool:
    if not PAYSTACK_SECRET_KEY:
        return False
    url = f"https://api.paystack.co/transaction/verify/{ref_id}"
    try:
        r = requests.get(url, headers={"Authorization": f"Bearer {PAYSTACK_SECRET_KEY}"}, timeout=12)
        if r.status_code != 200:
            return False
        body = r.json().get("data") or {}
    except (requests.RequestException, ValueError):
        return False
    if body.get("status") != "success":
        return False
    if body.get("currency") != "KES":
        return False
    if int(body.get("amount") or 0) < UNLOCK_PRICE_KES * 100:
        return False
    m = REF_RE.match(body.get("reference") or "")
    if not m or int(m.group(1)) != expected_gw:
        return False
    VERIFIED_PRO_CACHE[f"{expected_gw}:{m.group(2)}"] = time.time() + 86400
    VERIFIED_PRO_CACHE[f"ref:{ref_id}"] = time.time() + 86400
    return True


async def verify_paystack_tx(ref_id: str, expected_gw: int) -> bool:
    return await asyncio.to_thread(_verify_paystack_tx_sync, ref_id, expected_gw)


def _verify_paystack_phone_sync(phone_254: str, expected_gw: int) -> Optional[str]:
    if not PAYSTACK_SECRET_KEY:
        return None
    since = (datetime.now(timezone.utc) - timedelta(days=PAYSTACK_LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    prefix = f"CHIP_{expected_gw}_{phone_254}_"
    headers = {"Authorization": f"Bearer {PAYSTACK_SECRET_KEY}"}
    try:
        for page in range(1, 6):
            r = requests.get(
                "https://api.paystack.co/transaction",
                params={"status": "success", "perPage": 100, "page": page, "from": since},
                headers=headers,
                timeout=15,
            )
            if r.status_code != 200:
                return None
            txs = r.json().get("data") or []
            for tx in txs:
                if tx.get("status") != "success" or tx.get("currency") != "KES":
                    continue
                if int(tx.get("amount") or 0) < UNLOCK_PRICE_KES * 100:
                    continue
                ref = tx.get("reference") or ""
                if ref.startswith(prefix):
                    VERIFIED_PRO_CACHE[f"{expected_gw}:{phone_254}"] = time.time() + 86400
                    VERIFIED_PRO_CACHE[f"ref:{ref}"] = time.time() + 86400
                    return ref
            if len(txs) < 100:
                break
    except (requests.RequestException, ValueError):
        return None
    return None


async def verify_paystack_phone(phone_254: str, expected_gw: int) -> Optional[str]:
    return await asyncio.to_thread(_verify_paystack_phone_sync, phone_254, expected_gw)


async def has_pro_access(gw: int, ref_id: Optional[str] = None, phone: Optional[str] = None) -> bool:
    now = time.time()
    if len(VERIFIED_PRO_CACHE) > 2000 or len(_NEG_PRO_CACHE) > 2000:
        _prune_verified()
    norm_phone = normalize_ke_phone(phone or "")
    ref_id = (ref_id or "").strip() or None
    if ref_id and len(ref_id) > 80:
        ref_id = None
    if norm_phone and VERIFIED_PRO_CACHE.get(f"{gw}:{norm_phone}", 0) > now:
        return True
    if ref_id and VERIFIED_PRO_CACHE.get(f"ref:{ref_id}", 0) > now:
        return True

    if ref_id:
        m = REF_RE.match(ref_id)
        if m and int(m.group(1)) == gw:
            if PAYMENT_PROVIDER == "DEMO":
                VERIFIED_PRO_CACHE[f"{gw}:{m.group(2)}"] = now + 86400
                VERIFIED_PRO_CACHE[f"ref:{ref_id}"] = now + 86400
                return True
            if _NEG_PRO_CACHE.get(f"ref:{ref_id}", 0) <= now:
                ok = await verify_paystack_tx(ref_id, gw)
                if ok:
                    return True
                _NEG_PRO_CACHE[f"ref:{ref_id}"] = now + 4

    if norm_phone and PAYMENT_PROVIDER != "DEMO" and PAYSTACK_SECRET_KEY:
        neg_key = f"phone:{gw}:{norm_phone}"
        if _NEG_PRO_CACHE.get(neg_key, 0) <= now:
            found_ref = await verify_paystack_phone(norm_phone, gw)
            if found_ref:
                return True
            _NEG_PRO_CACHE[neg_key] = now + 10

    return False


class StkPushReq(BaseModel):
    phone: str
    gw: Optional[int] = None


class RestorePhoneReq(BaseModel):
    phone: str
    gw: Optional[int] = None


def _charge_paystack_sync(phone_254: str, ref_id: str, gw: int) -> Tuple[int, Dict[str, Any]]:
    body = {
        "email": f"{phone_254}@chipped.co.ke",
        "amount": UNLOCK_PRICE_KES * 100,
        "currency": "KES",
        "reference": ref_id,
        "mobile_money": {"phone": f"+{phone_254}", "provider": "mpesa"},
        "metadata": {"gw": gw, "phone": phone_254},
    }
    r = requests.post(
        "https://api.paystack.co/charge",
        headers={"Authorization": f"Bearer {PAYSTACK_SECRET_KEY}", "Content-Type": "application/json"},
        json=body,
        timeout=15,
    )
    try:
        data = r.json()
    except ValueError:
        data = {}
    return r.status_code, data


@app.post("/api/pay/stk-push")
async def api_stk_push(payload: StkPushReq, request: Request):
    check_rate_limit(client_ip(request), "stk", limit=10, window=60)
    phone_254 = normalize_ke_phone(payload.phone)
    if not phone_254:
        return JSONResponse({"ok": False, "error": "Enter a valid Kenyan phone number (07... or 2547...)."}, status_code=400)

    ctx = await get_fpl_context()
    gw = ctx["gw"]
    ref_id = f"CHIP_{gw}_{phone_254}_{int(time.time())}"

    if PAYMENT_PROVIDER == "DEMO":
        VERIFIED_PRO_CACHE[f"{gw}:{phone_254}"] = time.time() + 86400
        VERIFIED_PRO_CACHE[f"ref:{ref_id}"] = time.time() + 86400
        return {
            "ok": True,
            "paid": True,
            "ref_id": ref_id,
            "phone": phone_254,
            "message": f"Demo mode: GW{gw} Pro unlocked for +{phone_254}.",
        }

    if not PAYSTACK_SECRET_KEY:
        log.error("PAYMENT_PROVIDER=%s but PAYSTACK_SECRET_KEY is empty", PAYMENT_PROVIDER)
        return JSONResponse({"ok": False, "error": "Payments are temporarily unavailable. Please contact support."}, status_code=503)

    try:
        status_code, res_json = await asyncio.to_thread(_charge_paystack_sync, phone_254, ref_id, gw)
    except requests.RequestException:
        return JSONResponse({"ok": False, "error": "Could not reach the payment provider. Please try again."}, status_code=502)

    if status_code >= 400 or not res_json.get("status"):
        return JSONResponse(
            {"ok": False, "error": res_json.get("message") or "Could not trigger M-Pesa prompt."},
            status_code=400,
        )

    return {
        "ok": True,
        "paid": False,
        "ref_id": ref_id,
        "phone": phone_254,
        "message": f"M-Pesa prompt sent to +{phone_254}. Enter your PIN to unlock GW{gw}.",
    }


@app.get("/api/pay/status/{ref_id}")
async def api_pay_status(ref_id: str, request: Request, phone: Optional[str] = None):
    check_rate_limit(client_ip(request), "paystatus", limit=60, window=60)
    ctx = await get_fpl_context()
    paid = await has_pro_access(ctx["gw"], ref_id=ref_id, phone=phone)
    return {"ok": True, "paid": paid, "gw": ctx["gw"]}


@app.post("/api/pay/restore-phone")
async def api_restore_phone(payload: RestorePhoneReq, request: Request):
    check_rate_limit(client_ip(request), "restore", limit=15, window=60)
    phone_254 = normalize_ke_phone(payload.phone)
    if not phone_254:
        return JSONResponse({"ok": False, "paid": False, "error": "Enter a valid Kenyan phone number."}, status_code=400)

    ctx = await get_fpl_context()
    gw = ctx["gw"]
    paid = await has_pro_access(gw, phone=phone_254)
    if not paid:
        return JSONResponse(
            {
                "ok": False,
                "paid": False,
                "error": f"No successful KES {UNLOCK_PRICE_KES} GW{gw} payment found for +{phone_254}.",
            },
            status_code=404,
        )
    return {
        "ok": True,
        "paid": True,
        "phone": phone_254,
        "message": f"GW{gw} Pro access restored for +{phone_254}.",
    }


@app.post("/api/payments/stk-callback")
async def paystack_webhook(request: Request):
    raw = await request.body()
    if PAYSTACK_SECRET_KEY:
        sig = request.headers.get("x-paystack-signature", "")
        expected = hmac.new(PAYSTACK_SECRET_KEY.encode("utf-8"), raw, hashlib.sha512).hexdigest()
        if not hmac.compare_digest(expected, sig):
            raise HTTPException(status_code=401, detail="Invalid signature")
    elif PAYMENT_PROVIDER != "DEMO":
        raise HTTPException(status_code=503, detail="Payments are not configured")
    try:
        payload = json.loads(raw.decode("utf-8") or "{}")
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid payload")
    data = payload.get("data") or {}
    if payload.get("event") == "charge.success" and data.get("status") == "success":
        m = REF_RE.match(data.get("reference") or "")
        currency_ok = (data.get("currency") or "KES") == "KES"
        if m and currency_ok and int(data.get("amount") or 0) >= UNLOCK_PRICE_KES * 100:
            gw_num, ph = int(m.group(1)), m.group(2)
            VERIFIED_PRO_CACHE[f"{gw_num}:{ph}"] = time.time() + 86400
            VERIFIED_PRO_CACHE[f"ref:{data['reference']}"] = time.time() + 86400
    return {"ok": True}


_PREDICTED_KEYS = ("predicted_xpts", "pred_xpts", "predicted_points", "predicted", "xpts")


def _mean(values: List[float]) -> Optional[float]:
    return round(sum(values) / len(values), 2) if values else None


@app.get("/api/accuracy")
async def api_accuracy(limit: int = 15):
    limit = max(1, min(int(limit), 200))
    cache_key = f"fpl:accuracy:{limit}"
    cached = cache_get(cache_key)
    if cached is not None:
        return cached
    try:
        raw_rows = db.get_captain_history() if hasattr(db, "get_captain_history") else []
        rows = [dict(r) if isinstance(r, dict) else {} for r in raw_rows]
    except Exception:
        log.warning("Captain history unavailable", exc_info=True)
        rows = []
    if rows and all(isinstance(r.get("gw"), (int, float)) for r in rows):
        rows.sort(key=lambda r: r["gw"], reverse=True)

    def _is_settled(r: Dict[str, Any]) -> bool:
        return r.get("actual_pts") is not None

    settled = [r for r in rows if _is_settled(r)]
    hits = [r for r in settled if int(r.get("actual_pts") or 0) >= CAPTAIN_HIT_PTS]
    hit_rate = round((len(hits) / len(settled)) * 100, 1) if settled else 0.0

    pred_key = next((k for k in _PREDICTED_KEYS if any(isinstance(r.get(k), (int, float)) for r in settled)), None)
    pred_vals = [float(r[pred_key]) for r in settled if pred_key and isinstance(r.get(pred_key), (int, float))]
    actual_vals = [float(r["actual_pts"]) for r in settled]

    history = []
    for r in rows[:limit]:
        row = dict(r)
        row["settled"] = _is_settled(r)
        row["hit"] = (int(r.get("actual_pts") or 0) >= CAPTAIN_HIT_PTS) if _is_settled(r) else None
        history.append(row)

    out = {
        "ok": True,
        "settled_count": len(settled),
        "hit_rate": hit_rate,
        "hits": len(hits),
        "misses": len(settled) - len(hits),
        "hit_threshold_pts": CAPTAIN_HIT_PTS,
        "avg_actual_pts": _mean(actual_vals),
        "avg_predicted_xpts": _mean(pred_vals),
        "history": history,
        "note": (
            f"A captain pick counts as a hit when the player scored {CAPTAIN_HIT_PTS}+ points. "
            "Every settled pick is listed, misses included. Picks are logged before the deadline and settled after the gameweek."
        ),
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    return cache_set(cache_key, out, ttl=300)


def _locked_stub(p: Dict[str, Any], label: str) -> Dict[str, Any]:
    return {
        "id": 0,
        "name": label,
        "full_name": "",
        "team": "",
        "team_id": 0,
        "pos": p["pos"],
        "price": 0.0,
        "xpts": p["xpts"],
        "xpts_5gw": 0.0,
        "selected_by": 0.0,
        "opp": "",
        "fdr": 3,
        "chance": 100,
        "news": "",
        "transfers_in": 0,
        "transfers_out": 0,
        "price_delta": 0.0,
        "value_ratio": 0.0,
        "form": 0.0,
        "locked": True,
    }


@app.get("/api/dashboard")
async def api_dashboard(ref_id: Optional[str] = None, phone: Optional[str] = None):
    ctx = await get_fpl_context()
    gw = ctx["gw"]
    is_pro = await has_pro_access(gw, ref_id=ref_id, phone=phone)
    players = ctx["players"]
    opt = ctx["optimal"]

    xi_out = []
    for idx, p in enumerate(opt["xi"]):
        locked = (not is_pro) and (idx >= 4)
        xi_out.append(_locked_stub(p, "PRO PICK") if locked else {**p, "locked": False})

    public_top = sorted([p for p in players if p["chance"] >= 75], key=lambda x: x["xpts"], reverse=True)[:10]
    diffs_raw = sorted(
        [p for p in players if p["selected_by"] < 8.0 and p["chance"] >= 75],
        key=lambda x: x["xpts"],
        reverse=True,
    )[:8]
    differentials = [
        _locked_stub(p, "PRO DIFFERENTIAL") if (not is_pro and i >= 2) else {**p, "locked": False}
        for i, p in enumerate(diffs_raw)
    ]

    value_picks = sorted(
        [p for p in players if p["chance"] >= 75 and p["xpts"] >= 3.0],
        key=lambda x: x["value_ratio"],
        reverse=True,
    )[:8]
    trending_in = sorted(players, key=lambda x: x["transfers_in"], reverse=True)[:8]
    price_movers = sorted(
        [p for p in players if p["price_delta"] != 0],
        key=lambda x: abs(x["price_delta"]),
        reverse=True,
    )[:8]
    injuries = sorted(
        [p for p in players if p["chance"] < 100 and p["selected_by"] >= 3.0],
        key=lambda x: x["selected_by"],
        reverse=True,
    )[:10]

    return {
        "ok": True,
        "gw": gw,
        "deadline_time": ctx["deadline_time"],
        "price_kes": UNLOCK_PRICE_KES,
        "is_pro": is_pro,
        "data_stale": bool(ctx.get("stale")),
        "best_xi": {
            "xi": xi_out,
            "bench": opt["bench"] if is_pro else [],
            "formation": opt["formation"],
            "captain_id": opt["captain_id"] if is_pro else None,
            "vice_id": opt["vice_id"] if is_pro else None,
            "total_xpts": opt["total_xpts"],
        },
        "public_top": public_top,
        "differentials": differentials,
        "value_picks": value_picks,
        "trending_in": trending_in,
        "price_movers": price_movers,
        "fixtures": ctx["fixtures"],
        "injuries": injuries,
        "support": {
            "email": SUPPORT_EMAIL,
            "whatsapp": SUPPORT_WHATSAPP,
            "x_url": SUPPORT_X_URL,
        },
    }


@app.get("/api/changelog")
async def api_changelog():
    return {"ok": True, "entries": CHANGELOG_ENTRIES}


def _compute_grade(rating_pct: float) -> str:
    for floor, letter in GRADE_BANDS:
        if rating_pct >= floor:
            return letter
    return GRADE_BANDS[-1][1]


_CHIP_CODES = {"WILDCARD": "WILDCARD", "FREEHIT": "FREEHIT", "BBOOST": "BB", "BB": "BB", "3XC": "3XC"}
_CHIP_LABELS = {"WILDCARD": "Wildcard", "FREEHIT": "Free Hit", "BB": "Bench Boost", "3XC": "Triple Captain"}


def _estimate_free_transfers(hist_data: Dict[str, Any], gw: int) -> int:
    rows = {int(r.get("event") or 0): r for r in (hist_data.get("current") or []) if r.get("event")}
    chips = {int(c.get("event") or 0): (c.get("name") or "").lower() for c in (hist_data.get("chips") or [])}
    ft = 1
    for ev in sorted(rows):
        if ev < 2 or ev >= gw:
            continue
        if chips.get(ev) in ("wildcard", "freehit"):
            continue
        used = int(rows[ev].get("event_transfers") or 0)
        ft = min(5, max(ft - used, 0) + 1)
    return max(1, min(5, ft))


def _compute_sell_prices(squad: List[Dict[str, Any]], transfers: Optional[List[Dict[str, Any]]]) -> Dict[int, float]:
    last_buy: Dict[int, Tuple[str, int]] = {}
    for t in transfers or []:
        pid, cost, when = t.get("element_in"), t.get("element_in_cost"), str(t.get("time") or "")
        if pid is None or cost is None:
            continue
        prev = last_buy.get(int(pid))
        if prev is None or when > prev[0]:
            last_buy[int(pid)] = (when, int(cost))
    out: Dict[int, float] = {}
    for p in squad:
        now = int(p.get("now_cost") or _c10(p["price"]))
        buy = last_buy[p["id"]][1] if p["id"] in last_buy else int(p.get("start_cost") or now)
        sell = buy + (now - buy) // 2 if now > buy else now
        out[p["id"]] = round(sell / 10.0, 1)
    return out


def _best_replacement(
    p_out: Dict[str, Any],
    all_players: List[Dict[str, Any]],
    bank: float,
    owned_ids: set,
    club_counts: Dict[int, int],
) -> Optional[Dict[str, Any]]:
    max_buy10 = _c10(p_out.get("sell_price", p_out["price"])) + _c10(bank)
    best: Optional[Dict[str, Any]] = None
    for cand in all_players:
        if cand["pos"] != p_out["pos"] or cand["id"] in owned_ids:
            continue
        if cand["chance"] < MIN_CHANCE_OPTIMAL or _c10(cand["price"]) > max_buy10:
            continue
        if cand["team_id"] != p_out["team_id"] and club_counts.get(cand["team_id"], 0) >= 3:
            continue
        if best is None or cand["xpts_5gw"] > best["xpts_5gw"]:
            best = cand
    return best


def _build_transfer_plans(
    squad_players: List[Dict[str, Any]],
    all_players: List[Dict[str, Any]],
    bank: float,
    free_transfers: int,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    owned = {p["id"] for p in squad_players}
    clubs: Dict[int, int] = defaultdict(int)
    for p in squad_players:
        clubs[p["team_id"]] += 1

    def weight(p: Dict[str, Any]) -> float:
        return 1.0 if p.get("in_xi", True) else 0.25

    options = []
    for p_out in squad_players:
        best = _best_replacement(p_out, all_players, bank, owned, clubs)
        if not best:
            continue
        gain = round(best["xpts_5gw"] - p_out["xpts_5gw"], 1)
        if gain > 0.5:
            options.append((gain * weight(p_out), gain, p_out, best))
    options.sort(key=lambda t: t[0], reverse=True)
    pick_one = [
        {
            "step": i + 1,
            "hit_cost": 0,
            "out": p_out,
            "in": best,
            "gain_5gw": gain,
            "gain_gw": round(best["xpts"] - p_out["xpts"], 1),
            "estimate": True,
        }
        for i, (_, gain, p_out, best) in enumerate(options[:3])
    ]

    combined: List[Dict[str, Any]] = []
    cur_bank = bank
    cur_owned = set(owned)
    cur_clubs: Dict[int, int] = dict(clubs)
    cur_squad = list(squad_players)
    bought: set = set()
    for idx in range(MAX_PLAN_STEPS):
        hit = 0 if idx < max(1, free_transfers) else TRANSFER_HIT_COST
        choice = None
        for p_out in cur_squad:
            if p_out["id"] in bought:
                continue
            cand = _best_replacement(p_out, all_players, cur_bank, cur_owned, cur_clubs)
            if not cand:
                continue
            gain = round(cand["xpts_5gw"] - p_out["xpts_5gw"], 1)
            score = gain * weight(p_out)
            if choice is None or score > choice[0]:
                choice = (score, gain, p_out, cand)
        if not choice:
            break
        _, gain, p_out, cand = choice
        if gain <= hit + HIT_THRESHOLD_EXTRA:
            break
        combined.append(
            {
                "step": len(combined) + 1,
                "hit_cost": hit,
                "out": p_out,
                "in": cand,
                "gain_5gw": gain,
                "gain_gw": round(cand["xpts"] - p_out["xpts"], 1),
                "estimate": True,
            }
        )
        cur_bank = round(cur_bank + p_out.get("sell_price", p_out["price"]) - cand["price"], 1)
        cur_owned.discard(p_out["id"])
        cur_owned.add(cand["id"])
        cur_clubs[p_out["team_id"]] = max(0, cur_clubs.get(p_out["team_id"], 1) - 1)
        cur_clubs[cand["team_id"]] = cur_clubs.get(cand["team_id"], 0) + 1
        bought.add(cand["id"])
        replacement = {**cand, "in_xi": p_out.get("in_xi", True), "sell_price": cand["price"]}
        cur_squad = [replacement if x["id"] == p_out["id"] else x for x in cur_squad]

    return combined, pick_one


class TeamLoadError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


async def _load_team_raw(team_id: int, gw: int) -> Dict[str, Any]:
    try:
        entry = await fetch_json(f"{FPL_BASE}/entry/{team_id}/", ttl=180)
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 404:
            raise TeamLoadError(404, f"FPL Team ID {team_id} was not found.")
        raise TeamLoadError(503, "The official FPL service is busy right now. Please try again in a minute.")
    except (requests.RequestException, ValueError):
        raise TeamLoadError(503, "The official FPL service is busy right now. Please try again in a minute.")

    picks_data, picks_gw, tried = None, None, []
    for try_gw in (gw, max(1, gw - 1)):
        if try_gw in tried:
            continue
        tried.append(try_gw)
        try:
            picks_data = await fetch_json(f"{FPL_BASE}/entry/{team_id}/event/{try_gw}/picks/", ttl=180)
            picks_gw = try_gw
            break
        except (requests.RequestException, ValueError):
            continue
    if not picks_data or not picks_data.get("picks"):
        raise TeamLoadError(404, "Could not load picks for this FPL Team ID yet.")

    try:
        hist = await fetch_json(f"{FPL_BASE}/entry/{team_id}/history/", ttl=300)
    except (requests.RequestException, ValueError):
        hist = {"chips": [], "current": []}
    try:
        transfers = await fetch_json(f"{FPL_BASE}/entry/{team_id}/transfers/", ttl=300)
        if not isinstance(transfers, list):
            transfers = None
    except (requests.RequestException, ValueError):
        transfers = None
    return {"entry": entry, "picks": picks_data, "picks_gw": picks_gw, "history": hist, "transfers": transfers}


def _analyse_team(team_id: int, ctx: Dict[str, Any], raw: Dict[str, Any]) -> Dict[str, Any]:
    gw = ctx["gw"]
    entry, picks_data, hist_data = raw["entry"], raw["picks"], raw["history"]
    p_map = ctx["players_by_id"]
    entry_hist = picks_data.get("entry_history") or {}
    bank = round(float(entry_hist.get("bank") or 0) / 10.0, 1)

    squad_players: List[Dict[str, Any]] = []
    xi_players: List[Dict[str, Any]] = []
    bench_players: List[Dict[str, Any]] = []
    user_cap_id = None
    user_vice_id = None
    exact_sell = {}
    for pk in picks_data.get("picks", []):
        pid = int(pk["element"])
        base = p_map.get(pid)
        if not base:
            continue
        squad_pos = int(pk.get("position") or 15)
        item = {
            **base,
            "multiplier": int(pk.get("multiplier") or 1),
            "is_captain": bool(pk.get("is_captain")),
            "is_vice_captain": bool(pk.get("is_vice_captain")),
            "squad_position": squad_pos,
            "in_xi": squad_pos <= 11,
        }
        if pk.get("selling_price") is not None:
            exact_sell[pid] = round(float(pk["selling_price"]) / 10.0, 1)
        if item["is_captain"]:
            user_cap_id = pid
        if item["is_vice_captain"]:
            user_vice_id = pid
        squad_players.append(item)
        (xi_players if item["in_xi"] else bench_players).append(item)

    sell_prices = _compute_sell_prices(squad_players, raw.get("transfers"))
    sell_prices.update(exact_sell)
    for item in squad_players:
        item["sell_price"] = sell_prices.get(item["id"], item["price"])
    sell_value = round(sum(p["sell_price"] for p in squad_players) + bank, 1)
    sell_method = "exact" if (raw.get("transfers") is not None or exact_sell) else "market_value"

    pos_order = {"GKP": 0, "DEF": 1, "MID": 2, "FWD": 3}
    xi_players.sort(key=lambda x: (pos_order[x["pos"]], -x["xpts"]))
    bench_players.sort(key=lambda x: x["squad_position"])

    ranked_user_xi = sorted(xi_players, key=lambda x: x["xpts"], reverse=True)
    rec_cap = ranked_user_xi[0] if ranked_user_xi else None
    current_cap = next((p for p in xi_players if p["id"] == user_cap_id), rec_cap)
    cap_xpts = current_cap["xpts"] if current_cap else 0.0
    squad_xpts = round(sum(p["xpts"] for p in xi_players) + cap_xpts, 1)

    opt = ctx["optimal"]
    opt_xpts = max(1.0, float(opt["total_xpts"]))
    rating_pct = int(min(100, max(0, round((squad_xpts / opt_xpts) * 100))))
    grade = _compute_grade(rating_pct)

    pos_bars: Dict[str, int] = {}
    for pos in ["GKP", "DEF", "MID", "FWD"]:
        u_avg = sum(p["xpts"] for p in xi_players if p["pos"] == pos) / max(1, sum(1 for p in xi_players if p["pos"] == pos))
        o_avg = sum(p["xpts"] for p in opt["xi"] if p["pos"] == pos) / max(1, sum(1 for p in opt["xi"] if p["pos"] == pos))
        pos_bars[pos] = int(min(100, max(0, round((u_avg / max(0.5, o_avg)) * 100))))
    strongest_pos = max(pos_bars, key=lambda k: pos_bars[k])
    weakest_pos = min(pos_bars, key=lambda k: pos_bars[k])

    ft_count = _estimate_free_transfers(hist_data, gw)
    combined_plan, pick_one_plan = _build_transfer_plans(squad_players, ctx["players"], bank, ft_count)
    top_move = combined_plan[0] if combined_plan else (pick_one_plan[0] if pick_one_plan else None)

    price_flagged = sum(1 for p in squad_players if abs(p.get("transfers_in", 0) - p.get("transfers_out", 0)) >= 80000)

    explanation = (
        f"Your starting XI projects {squad_xpts} xPts this week (captain counted twice) versus {opt_xpts} for the best XI the model can build today. "
        f"That is {rating_pct}/100, grade {grade}."
    )
    insights = [
        f"Strongest position: {strongest_pos} at {pos_bars[strongest_pos]}% of what's optimal there.",
        f"Weakest position: {weakest_pos} at {pos_bars[weakest_pos]}% — the clearest place to find an upgrade.",
    ]
    if rec_cap and current_cap:
        if rec_cap["id"] != current_cap["id"]:
            insights.append(
                f"The model's top captain pick this week is {rec_cap['name']} ({rec_cap['xpts']} xPts) — your armband is on {current_cap['name']} ({current_cap['xpts']} xPts)."
            )
        else:
            insights.append(f"Your captaincy is locked on the model's top pick: {rec_cap['name']} ({rec_cap['xpts']} xPts).")
    if top_move:
        insights.append(
            f"Transfer opportunity: moving on from {top_move['out']['name']} to {top_move['in']['name']} is worth +{top_move['gain_5gw']} xPts over the next 5 GWs (estimate)."
        )
    insights.append(
        f"{price_flagged} player{'s' if price_flagged != 1 else ''} in your squad flagged for high transfer price-change pressure tonight."
    )

    half_start = 1 if gw <= 19 else 20
    half_end = 19 if gw <= 19 else 38
    used_chips = []
    for c in (hist_data.get("chips") or []):
        ev = int(c.get("event") or 0)
        if not (half_start <= ev <= half_end):
            continue
        raw_name = (c.get("name") or "").upper().replace(" ", "")
        code = _CHIP_CODES.get(raw_name, raw_name)
        used_chips.append({"chip": raw_name, "code": code, "label": _CHIP_LABELS.get(code, raw_name.title()), "gw": ev})
    used_names = {u["code"] for u in used_chips}
    available_chips = [{"code": code, "label": label} for code, label in _CHIP_LABELS.items() if code not in used_names]

    flagged_starters = sum(1 for p in xi_players if p["chance"] < 75 or p["opp"] == "TBD")
    bench_xpts = round(sum(p["xpts"] for p in bench_players), 1)
    if flagged_starters >= 3 and "FREEHIT" not in used_names:
        rec_chip = "Free Hit"
        chip_advice = f"{flagged_starters} of your starters face blank or fitness flags — Free Hit protects your GW{gw} score."
    elif flagged_starters >= 3 and "WILDCARD" not in used_names:
        rec_chip = "Wildcard"
        chip_advice = f"With {flagged_starters} flagged starters and {pos_bars[weakest_pos]}% efficiency in {weakest_pos}, a Wildcard rebuild unlocks major upside."
    elif bench_xpts >= 16.0 and "BB" not in used_names:
        rec_chip = "Bench Boost"
        chip_advice = f"Your bench projects {bench_xpts} xPts this week — strong timing for Bench Boost."
    elif rec_cap and rec_cap["xpts"] >= 7.5 and "3XC" not in used_names:
        rec_chip = "Triple Captain"
        chip_advice = f"{rec_cap['name']} projects {rec_cap['xpts']} xPts ({rec_cap['opp']}) — prime Triple Captain ceiling."
    else:
        rec_chip = "Save Chips"
        chip_advice = "No emergency chip trigger detected — hold your remaining chips for Double or Blank Gameweeks."

    expiry_note = (
        f"First-half chips must be played before the GW19 deadline ({20 - gw} GWs left including GW{gw})."
        if gw <= 19 and available_chips
        else ""
    )

    classic_leagues = []
    for lg in ((entry.get("leagues") or {}).get("classic") or []):
        if lg.get("league_type") == "x":
            classic_leagues.append(
                {
                    "id": lg.get("id"),
                    "name": lg.get("name"),
                    "rank": lg.get("entry_rank"),
                    "last_rank": lg.get("entry_last_rank"),
                }
            )

    d_c = sum(1 for p in xi_players if p["pos"] == "DEF")
    m_c = sum(1 for p in xi_players if p["pos"] == "MID")
    f_c = sum(1 for p in xi_players if p["pos"] == "FWD")

    return {
        "gw": gw,
        "picks_gw": raw["picks_gw"],
        "team_id": team_id,
        "team_name": entry.get("name", f"Team {team_id}"),
        "manager": f"{entry.get('player_first_name', '')} {entry.get('player_last_name', '')}".strip(),
        "grade": grade,
        "rating_pct": rating_pct,
        "squad_xpts": squad_xpts,
        "opt_xpts": opt_xpts,
        "sell_value": sell_value,
        "sell_value_method": sell_method,
        "bank": bank,
        "formation": f"{d_c}-{m_c}-{f_c}",
        "squad_players": squad_players,
        "xi_players": xi_players,
        "bench_players": bench_players,
        "user_cap_id": user_cap_id,
        "user_vice_id": user_vice_id,
        "pos_bars": pos_bars,
        "strongest_pos": strongest_pos,
        "weakest_pos": weakest_pos,
        "explanation": explanation,
        "insights": insights,
        "rec_cap": rec_cap,
        "free_transfers": ft_count,
        "combined_plan": combined_plan,
        "pick_one_plan": pick_one_plan,
        "top_move": top_move,
        "rec_chip": rec_chip,
        "chip_advice": chip_advice,
        "expiry_note": expiry_note,
        "available_chips": available_chips,
        "used_chips": used_chips,
        "mini_leagues": classic_leagues[:12],
    }


def _brief(p: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": p["id"],
        "name": p["name"],
        "team": p["team"],
        "team_id": p["team_id"],
        "pos": p["pos"],
        "price": p["price"],
        "selected_by": p["selected_by"],
        "xpts": p["xpts"],
        "opp": p["opp"],
        "fdr": p["fdr"],
        "chance": p["chance"],
    }


def _pitch_player(p: Dict[str, Any]) -> Dict[str, Any]:
    return {
        **_brief(p),
        "news": p.get("news", ""),
        "is_captain": bool(p.get("is_captain")),
        "is_vice_captain": bool(p.get("is_vice_captain")),
        "squad_position": p.get("squad_position"),
        "flagged": p["chance"] < 100,
    }


def _transfer_teasers(plan: List[Dict[str, Any]], is_pro: bool) -> Dict[str, Any]:
    items = []
    for t in plan:
        out = {**_brief(t["out"]), "sell_price": t["out"].get("sell_price", t["out"]["price"])}
        item: Dict[str, Any] = {
            "step": t["step"],
            "hit_cost": t["hit_cost"],
            "hit": t["hit_cost"] > 0,
            "out": out,
            "gain_5gw": t["gain_5gw"],
            "estimate": True,
        }
        if is_pro:
            item["in"] = {**_brief(t["in"]), "locked": False}
            item["gain_gw"] = t["gain_gw"]
        else:
            item["in"] = {"locked": True, "pos": t["in"]["pos"]}
        items.append(item)
    total_gain = round(sum(t["gain_5gw"] for t in plan), 1)
    total_hits = sum(t["hit_cost"] for t in plan)
    return {
        "count": len(items),
        "total_gain_5gw": total_gain,
        "total_hit_cost": total_hits,
        "net_gain_5gw": round(total_gain - total_hits, 1),
        "items": items,
    }


LOCKED_TEAM_MSG = "Unlock GW{gw} Pro (KES {price}) or tap Paid Number to unlock your full squad grade, pitch audit, and transfer planner."


def _locked_json(gw: int, message: Optional[str] = None) -> JSONResponse:
    return JSONResponse(
        {"ok": False, "locked": True, "error": message or LOCKED_TEAM_MSG.format(gw=gw, price=UNLOCK_PRICE_KES)},
        status_code=402,
    )


async def _get_analysis(team_id: int, request: Request) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], Optional[JSONResponse]]:
    check_rate_limit(client_ip(request), "myteam2", limit=45, window=60)
    if team_id < 1 or team_id > 99_999_999:
        return None, None, JSONResponse({"ok": False, "error": "Enter a valid FPL Team ID."}, status_code=400)
    ctx = await get_fpl_context()
    try:
        raw = await _load_team_raw(team_id, ctx["gw"])
    except TeamLoadError as e:
        return None, ctx, JSONResponse({"ok": False, "error": e.message}, status_code=e.status)
    return _analyse_team(team_id, ctx, raw), ctx, None


def _team_header(A: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "ok": True,
        "gw": A["gw"],
        "picks_gw": A["picks_gw"],
        "team_id": A["team_id"],
        "team_name": A["team_name"],
        "manager": A["manager"],
        "attribution": DATA_ATTRIBUTION,
    }


# NOTE: specific /api/my-team/<word> routes stay ABOVE /api/my-team/{team_id}

@app.get("/api/my-team/rating")
async def api_my_team_rating(team_id: int, request: Request):
    A, _ctx, err = await _get_analysis(team_id, request)
    if err:
        return err
    return {
        **_team_header(A),
        "grade": A["grade"],
        "score": A["rating_pct"],
        "score_out_of": 100,
        "grade_bands": [{"min": lo, "grade": g} for lo, g in GRADE_BANDS],
        "squad_xpts": A["squad_xpts"],
        "optimal_xpts": A["opt_xpts"],
        "pos_bars": A["pos_bars"],
        "strongest_pos": A["strongest_pos"],
        "weakest_pos": A["weakest_pos"],
        "explanation": A["explanation"],
        "insights": A["insights"],
        "recommended_captain": _brief(A["rec_cap"]) if A["rec_cap"] else None,
        "bank": A["bank"],
        "sell_value": A["sell_value"],
        "sell_value_method": A["sell_value_method"],
    }


@app.get("/api/my-team/pitch")
async def api_my_team_pitch(team_id: int, request: Request):
    A, _ctx, err = await _get_analysis(team_id, request)
    if err:
        return err
    by_pos: Dict[str, List[Dict[str, Any]]] = {"GKP": [], "DEF": [], "MID": [], "FWD": []}
    for p in sorted(A["xi_players"], key=lambda x: x["squad_position"]):
        by_pos[p["pos"]].append(_pitch_player(p))
    return {
        **_team_header(A),
        "formation": A["formation"],
        "rows": [{"pos": pos, "players": by_pos[pos]} for pos in ("GKP", "DEF", "MID", "FWD")],
        "bench": [_pitch_player(p) for p in A["bench_players"]],
        "captain_id": A["user_cap_id"],
        "vice_id": A["user_vice_id"],
    }


@app.get("/api/my-team/transfers")
async def api_my_team_transfers(team_id: int, request: Request, ref_id: Optional[str] = None, phone: Optional[str] = None):
    A, ctx, err = await _get_analysis(team_id, request)
    if err:
        return err
    is_pro = await has_pro_access(ctx["gw"], ref_id=ref_id, phone=phone)
    plan = _transfer_teasers(A["combined_plan"], is_pro)
    out = {
        **_team_header(A),
        "is_pro": is_pro,
        "locked": not is_pro,
        "free_transfers": A["free_transfers"],
        "free_transfers_estimated": True,
        "bank": A["bank"],
        "estimate_note": "Gains are 5-gameweek estimates, not guarantees. Free transfers are estimated from your public FPL history.",
        "plan": plan,
        "headline": (
            f"{plan['count']} transfer{'s' if plan['count'] != 1 else ''} that fix your team"
            if plan["count"]
            else "No transfer clears the bar this week — rolling your free transfer is fine."
        ),
        "cta": None if is_pro else f"See the {plan['count']} transfers that fix your team — Unlock KES {UNLOCK_PRICE_KES}" if plan["count"] else None,
        "pick_one": [],
    }
    if is_pro:
        out["pick_one"] = _transfer_teasers(A["pick_one_plan"], True)["items"]
    return out


async def _league_size(league_id: int) -> Tuple[Optional[int], bool]:
    try:
        data = await fetch_json(f"{FPL_BASE}/leagues-classic/{league_id}/standings/", ttl=600)
    except (requests.RequestException, ValueError):
        return None, False
    st = data.get("standings") or {}
    return len(st.get("results") or []), bool(st.get("has_next"))


@app.get("/api/my-team/leagues")
async def api_my_team_leagues(team_id: int, request: Request, ref_id: Optional[str] = None, phone: Optional[str] = None):
    A, ctx, err = await _get_analysis(team_id, request)
    if err:
        return err
    if not MINI_LEAGUE_LIST_FREE and not await has_pro_access(ctx["gw"], ref_id=ref_id, phone=phone):
        return _locked_json(ctx["gw"], f"Unlock GW{ctx['gw']} Pro (KES {UNLOCK_PRICE_KES}) to check your mini-leagues.")
    leagues = A["mini_leagues"][:8]
    sizes = await asyncio.gather(*(_league_size(int(lg["id"])) for lg in leagues if lg.get("id") is not None))
    out = []
    for lg, (size, capped) in zip([l for l in leagues if l.get("id") is not None], sizes):
        out.append({**lg, "managers_count": size, "managers_capped": capped})
    return {**_team_header(A), "leagues": out, "can_enter_league_id": True}


@app.get("/api/my-team/league/{league_id}")
async def api_my_team_league(
    league_id: int,
    team_id: int,
    request: Request,
    ref_id: Optional[str] = None,
    phone: Optional[str] = None,
):
    check_rate_limit(client_ip(request), "leaguecheck", limit=10, window=60)
    if league_id < 1 or league_id > 999_999_999:
        return JSONResponse({"ok": False, "error": "Enter a valid league ID."}, status_code=400)
    A, ctx, err = await _get_analysis(team_id, request)
    if err:
        return err
    if not await has_pro_access(ctx["gw"], ref_id=ref_id, phone=phone):
        return _locked_json(ctx["gw"], f"Unlock GW{ctx['gw']} Pro (KES {UNLOCK_PRICE_KES}) to inspect your mini-leagues.")
    try:
        data = await fetch_json(f"{FPL_BASE}/leagues-classic/{league_id}/standings/", ttl=300)
    except (requests.RequestException, ValueError):
        return JSONResponse(
            {"ok": False, "error": f"Mini-league {league_id} could not be loaded. It may be private, or the FPL service is busy."},
            status_code=404,
        )
    st = data.get("standings") or {}
    results = st.get("results") or []
    rivals = [r for r in results if r.get("entry") and int(r["entry"]) != team_id][:LEAGUE_SAMPLE_SIZE]
    if not rivals:
        return JSONResponse({"ok": False, "error": "This league has no other managers to compare with yet."}, status_code=404)

    async def _picks_of(entry_id: int) -> Optional[List[int]]:
        async with _fpl_sem():
            try:
                d = await fetch_json(f"{FPL_BASE}/entry/{entry_id}/event/{A['picks_gw']}/picks/", ttl=600)
            except (requests.RequestException, ValueError):
                return None
        return [int(p["element"]) for p in (d.get("picks") or [])] or None

    rival_picks = [p for p in await asyncio.gather(*(_picks_of(int(r["entry"])) for r in rivals)) if p]
    n = len(rival_picks)
    if n == 0:
        return JSONResponse({"ok": False, "error": "Could not read rival squads right now. Try again shortly."}, status_code=503)

    counts = Counter(pid for picks in rival_picks for pid in picks)
    mine = {p["id"] for p in A["squad_players"]}
    p_map = ctx["players_by_id"]

    def row(pid: int) -> Optional[Dict[str, Any]]:
        p = p_map.get(pid)
        if not p:
            return None
        return {**_brief(p), "rival_pct": round(100.0 * counts.get(pid, 0) / n), "owned_by_you": pid in mine}

    template = [r for r in (row(pid) for pid, c in counts.items() if 100.0 * c / n >= LEAGUE_TEMPLATE_PCT) if r]
    template.sort(key=lambda r: (-r["rival_pct"], -r["xpts"]))
    differentials = [r for r in (row(pid) for pid in mine) if r and r["rival_pct"] <= LEAGUE_DIFF_PCT]
    differentials.sort(key=lambda r: (r["rival_pct"], -r["xpts"]))
    exposure = [r for r in template if not r["owned_by_you"]]

    league_info = data.get("league") or {}
    return {
        **_team_header(A),
        "league": {"id": league_info.get("id", league_id), "name": league_info.get("name", f"League {league_id}")},
        "sample_size": n,
        "league_has_more_managers": bool(st.get("has_next")),
        "sample_note": f"Based on the {n} other top-ranked managers in this league, using GW{A['picks_gw']} squads.",
        "template": template[:12],
        "differentials": differentials[:12],
        "exposure": exposure[:12],
        "thresholds": {"template_pct": LEAGUE_TEMPLATE_PCT, "differential_pct": LEAGUE_DIFF_PCT},
    }


@app.get("/api/ticker")
async def api_ticker():
    ctx = await get_fpl_context()
    players = ctx["players"]
    movers = sorted([p for p in players if p["price_delta"] != 0], key=lambda x: abs(x["price_delta"]), reverse=True)[:5]
    net = sorted(players, key=lambda x: abs(x["transfers_in"] - x["transfers_out"]), reverse=True)[:5]
    items = [
        {"type": "price", "name": p["name"], "team": p["team"], "pos": p["pos"], "price": p["price"],
         "change": p["price_delta"], "direction": "up" if p["price_delta"] > 0 else "down"}
        for p in movers
    ] + [
        {"type": "transfers", "name": p["name"], "team": p["team"], "pos": p["pos"], "price": p["price"],
         "net": p["transfers_in"] - p["transfers_out"], "direction": "up" if p["transfers_in"] >= p["transfers_out"] else "down"}
        for p in net
    ]
    return {"ok": True, "gw": ctx["gw"], "items": items, "data_stale": bool(ctx.get("stale")), "source": "Official FPL data"}


@app.get("/api/meta")
async def api_meta():
    gw, stale, built = None, False, None
    try:
        ctx = await get_fpl_context()
        gw, stale = ctx["gw"], bool(ctx.get("stale"))
        built = datetime.fromtimestamp(ctx["built_at"], tz=timezone.utc).isoformat(timespec="seconds")
    except HTTPException:
        pass
    return {
        "ok": True,
        "app": "Chipped",
        "version": APP_VERSION,
        "gw": gw,
        "data_source": "Official Fantasy Premier League API",
        "data_updated_at": built,
        "data_stale": stale,
        "attribution": DATA_ATTRIBUTION,
        "price_kes": UNLOCK_PRICE_KES,
        "support": {"email": SUPPORT_EMAIL, "whatsapp": SUPPORT_WHATSAPP, "x_url": SUPPORT_X_URL},
        "pages": {
            "privacy": "/privacy",
            "terms": "/terms",
            "methodology": "/data-and-methodology",
            "changelog": "/changelog",
            "accuracy": "/accuracy",
        },
    }


def _doc(title: str, sections: List[Tuple[str, List[str]]], confirm: Optional[List[str]] = None, draft: bool = False) -> Dict[str, Any]:
    return {
        "ok": True,
        "title": title,
        "status": "DRAFT" if draft else "LIVE",
        "version": APP_VERSION,
        "updated": "2026-12-03",
        "sections": [{"heading": h, "body": b} for h, b in sections],
        "confirm": confirm or [],
    }


@app.get("/api/methodology")
async def api_methodology():
    fdr = ", ".join(f"FDR {k} ×{v}" for k, v in sorted(FDR_MULT.items()))
    sections = [
        (
            "Where the data comes from",
            [
                "All player, fixture, price, ownership, squad and league data comes from the official Fantasy Premier League (FPL) API.",
                "We cache it for a few minutes. If the FPL service is down we may show the last good data for up to "
                f"{CTX_STALE_MAX_AGE // 3600} hours and flag it as out of date.",
                "Chipped is independent and not affiliated with or endorsed by the Premier League or FPL.",
            ],
        ),
        (
            "Expected points (xPts) for this gameweek",
            [
                f"Base signal = {W_EP_NEXT} × FPL's own expected points for the next round + {W_FORM} × recent form + {W_PPG} × points per game "
                f"+ the ICT index divided by {int(ICT_DIVISOR)} (capped at {ICT_CAP}).",
                f"The base signal is multiplied by a fixture factor from the official difficulty rating ({fdr}).",
                f"A double gameweek uses ×{DGW_MULT} instead of the single-fixture factor. A blank gameweek is 0 xPts.",
                "It is then multiplied by the chance of playing. If FPL gives no figure we use 100% for available players, 50% for doubtful and 0% for injured, suspended or unavailable players.",
            ],
        ),
        (
            "5-gameweek projection (estimate)",
            [
                f"Per gameweek signal = {W5_FORM} × form + {W5_PPG} × points per game + {W5_EP} × FPL expected points.",
                "That signal is multiplied by the fixture factor of each of the next 5 gameweeks (blanks count as 0, doubles as above) and by the chance of playing.",
                "It does not predict injuries, rotation or form changes, so treat every 5-gameweek number as an estimate.",
            ],
        ),
        (
            "Best XI and optimal squad",
            [
                f"Rules: 15 players (2 GKP, 5 DEF, 5 MID, 3 FWD), £100.0m, max 3 per club, only players with at least {MIN_CHANCE_OPTIMAL}% chance of playing.",
                "Method: a greedy build that always keeps enough money to complete the squad, followed by a swap search that upgrades single players while budget and club limits allow. "
                "It is a strong heuristic, not an exhaustive solver, so the result is near-optimal rather than guaranteed optimal.",
                "The Best XI is the highest-xPts valid formation from the 15. The captain is the highest-xPts starter and counts twice.",
            ],
        ),
        (
            "Team rating",
            [
                "Score = your starting XI's xPts (captain counted twice) divided by the Best XI total the model can build today, as a percentage out of 100.",
                "Position bars compare the average xPts of your starters in each position with the model's starters in that position.",
                "Grades: " + ", ".join(f"{g} = {lo}+" if lo else f"{g} = below {GRADE_BANDS[-2][0]}" for lo, g in GRADE_BANDS) + ".",
                "Your squad is read from your last started gameweek, so transfers made since then may not appear yet.",
            ],
        ),
        (
            "Transfer suggestions",
            [
                "Swaps must be the same position, affordable using estimated sell prices (profit is halved and rounded down to £0.1m), respect the 3-per-club limit, and target players with at least "
                f"{MIN_CHANCE_OPTIMAL}% chance of playing.",
                f"A move beyond your free transfers costs {TRANSFER_HIT_COST} points. We only suggest it when the 5-gameweek gain beats the hit plus {HIT_THRESHOLD_EXTRA} xPts.",
                "Free transfers are estimated from your public history (one per week, banking up to 5, chips keep banked transfers). FPL does not publish the live number, so this is an estimate.",
            ],
        ),
        (
            "Mini-league check",
            [
                f"We compare your squad with up to {LEAGUE_SAMPLE_SIZE} other top-ranked managers in the league.",
                f"Template = owned by at least {LEAGUE_TEMPLATE_PCT}% of them. Differential = you own it and {LEAGUE_DIFF_PCT}% or fewer of them do. Exposure = template players you do not own.",
            ],
        ),
        (
            "Captain accuracy",
            [
                "Captain picks are logged before the deadline and settled after the gameweek.",
                f"A pick is a hit when the player scored {CAPTAIN_HIT_PTS}+ points. Misses are shown alongside hits on the Accuracy page.",
            ],
        ),
    ]
    return _doc("Data & Methodology", sections)


@app.get("/api/privacy")
async def api_privacy():
    sections = [
        (
            "In short",
            [
                "Chipped has no accounts and no passwords. We handle the least information we need: your M-Pesa number only if you unlock Pro, your public FPL Team ID only if you use Rate My Team, and ordinary technical data.",
            ],
        ),
        (
            "What we handle and why",
            [
                "M-Pesa phone number: used to send the payment request and to restore your unlock on another device. It is passed to Paystack, our payment processor, which contacts M-Pesa. "
                "It also appears inside the payment reference (CHIP_<gameweek>_<number>_<time>) and the payment details held by Paystack.",
                "Unlock status: kept in the server's memory for up to 24 hours per gameweek unlock. A restart clears it; restoring re-checks your payment with Paystack.",
                "FPL Team ID and league IDs: used to read public FPL data for you. Results are cached in memory for a few minutes. We do not create an account from them.",
                "Captain accuracy records: a public log of our own picks and the points they scored. It contains no personal data.",
                "Technical data: your IP address is held in memory for up to a minute for rate limiting. Our hosting provider also logs requests (IP address, address visited, time).",
                "Cookies and device storage: the server sets no cookies. The website may keep your Team ID or paid number in your browser's local storage so you do not have to re-enter it.",
            ],
        ),
        (
            "Who else sees it",
            [
                "Paystack (payments) and M-Pesa through Paystack, for unlocks.",
                "Our hosting provider, which runs the servers.",
                "The official FPL service receives the Team ID or league ID we look up for you. That data is already public.",
                "We do not sell personal data.",
            ],
        ),
        (
            "How long we keep it",
            [
                "Unlock status in memory: up to 24 hours. Rate-limit data: about a minute. FPL data cache: a few minutes.",
                "Paystack keeps payment records under its own policy.",
            ],
        ),
        (
            "Your rights (Kenya Data Protection Act, 2019)",
            [
                f"You can ask to see, correct or delete personal data we hold about you, or object to how it is used. Email {SUPPORT_EMAIL}.",
                "If you are unhappy with our response you can complain to the Office of the Data Protection Commissioner (ODPC) in Kenya.",
            ],
        ),
        (
            "Security",
            [
                "Payment confirmations are checked directly with Paystack, and Paystack callbacks must carry a valid signature before they unlock anything.",
                "Requests are rate-limited to reduce abuse.",
            ],
        ),
        (
            "Changes",
            ["We will update this page when what we do changes. The date above shows the latest update."],
        ),
    ]
    return _doc("Privacy Policy", sections)


@app.get("/api/terms")
async def api_terms():
    sections = [
        (
            "About Chipped",
            ["Chipped provides FPL analysis tools. It is independent and not affiliated with or endorsed by the Premier League or Fantasy Premier League."],
        ),
        (
            "Predictions are estimates",
            [
                "Expected points, rankings, ratings and transfer suggestions are model estimates built from official FPL data. They are not guarantees and not advice.",
                "You are responsible for your own FPL decisions.",
            ],
        ),
        (
            "Pro access",
            [
                f"Pro access costs KES {UNLOCK_PRICE_KES} per gameweek, paid by M-Pesa through Paystack. It unlocks the Pro features for the gameweek you paid for and ends when the next gameweek begins.",
                "To restore access on another device, use the same M-Pesa number you paid with.",
            ],
        ),
        (
            "Fair use",
            ["Please do not overload the service or try to bypass payment or rate limits. We may block abusive traffic."],
        ),
        (
            "Availability and liability",
            [
                "The service depends on the official FPL service and may be slow, out of date or unavailable at times. It is provided as is.",
                "To the extent the law allows, we are not liable for decisions made using the site or for losses from downtime.",
            ],
        ),
        ("Contact", [f"Email {SUPPORT_EMAIL}."]),
    ]
    return _doc("Terms of Use", sections)


@app.get("/api/my-team/{team_id}")
async def api_my_team(team_id: int, request: Request, ref_id: Optional[str] = None, phone: Optional[str] = None):
    check_rate_limit(client_ip(request), "myteam", limit=20, window=60)
    ctx = await get_fpl_context()
    gw = ctx["gw"]
    is_pro = await has_pro_access(gw, ref_id=ref_id, phone=phone)
    if not is_pro:
        return _locked_json(gw)
    if team_id < 1 or team_id > 99_999_999:
        return JSONResponse({"ok": False, "error": "Enter a valid FPL Team ID."}, status_code=400)

    try:
        raw = await _load_team_raw(team_id, gw)
    except TeamLoadError as e:
        return JSONResponse({"ok": False, "error": e.message}, status_code=e.status)
    A = _analyse_team(team_id, ctx, raw)
    top_move = A["top_move"]

    return {
        "ok": True,
        "gw": gw,
        "picks_gw": A["picks_gw"],
        "team_id": team_id,
        "team_name": A["team_name"],
        "manager": A["manager"],
        "grade": A["grade"],
        "squad_rating": A["rating_pct"],
        "squad_xpts": A["squad_xpts"],
        "optimal_xpts": A["opt_xpts"],
        "sell_value": A["sell_value"],
        "sell_value_method": A["sell_value_method"],
        "bank": A["bank"],
        "formation": A["formation"],
        "xi": A["xi_players"],
        "bench": A["bench_players"],
        "captain_id": A["user_cap_id"],
        "vice_id": A["user_vice_id"],
        "pos_bars": A["pos_bars"],
        "strongest_pos": A["strongest_pos"],
        "weakest_pos": A["weakest_pos"],
        "explanation": A["explanation"],
        "insights": A["insights"],
        "recommended_captain": A["rec_cap"],
        "transfer_out": top_move["out"] if top_move else None,
        "transfer_in": top_move["in"] if top_move else None,
        "combined_plan": A["combined_plan"],
        "pick_one_plan": A["pick_one_plan"],
        "free_transfers": A["free_transfers"],
        "free_transfers_estimated": True,
        "estimate_note": "5-gameweek gains and free transfers are estimates.",
        "recommended_chip": A["rec_chip"],
        "chip_advice": A["chip_advice"],
        "expiry_note": A["expiry_note"],
        "available_chips": A["available_chips"],
        "used_chips": A["used_chips"],
        "mini_leagues": A["mini_leagues"],
        "attribution": DATA_ATTRIBUTION,
    }


@app.get("/api/league/{league_id}")
async def api_league_standings(league_id: int, request: Request, ref_id: Optional[str] = None, phone: Optional[str] = None):
    check_rate_limit(client_ip(request), "league", limit=20, window=60)
    ctx = await get_fpl_context()
    if not await has_pro_access(ctx["gw"], ref_id=ref_id, phone=phone):
        return JSONResponse({"ok": False, "locked": True, "error": "Unlock Gameweek Pro to inspect mini-league standings."}, status_code=402)
    try:
        data = await fetch_json(f"{FPL_BASE}/leagues-classic/{league_id}/standings/", ttl=300)
    except (requests.RequestException, ValueError):
        return JSONResponse({"ok": False, "error": f"Mini-league {league_id} could not be loaded."}, status_code=404)
    league_info = data.get("league") or {}
    standings = data.get("standings") or {}
    results = standings.get("results") or []
    return {
        "ok": True,
        "id": league_info.get("id", league_id),
        "name": league_info.get("name", f"League {league_id}"),
        "managers_count": len(results),
        "managers_count_capped": bool(standings.get("has_next")),
        "top_entries": [
            {
                "rank": r.get("rank"),
                "entry": r.get("entry"),
                "team_name": r.get("entry_name"),
                "manager": r.get("player_name"),
                "event_total": r.get("event_total"),
                "total": r.get("total"),
            }
            for r in results[:15]
        ],
    }


@app.get("/api/player/{player_id}")
async def api_player_detail(player_id: int, ref_id: Optional[str] = None, phone: Optional[str] = None):
    ctx = await get_fpl_context()
    gw = ctx["gw"]
    is_pro = await has_pro_access(gw, ref_id=ref_id, phone=phone)
    player = ctx["players_by_id"].get(player_id)
    if not player:
        raise HTTPException(status_code=404, detail="Player not found")

    mult = FDR_MULT.get(int(player.get("fdr") or 3), 1.0)

    try:
        summary = await fetch_json(f"{FPL_BASE}/element-summary/{player_id}/", ttl=300)
    except (requests.RequestException, ValueError):
        summary = {"fixtures": [], "history": []}

    upcoming_fx = [
        {
            "gw": fx.get("event"),
            "opp_team": fx.get("team_a") if fx.get("is_home") else fx.get("team_h"),
            "is_home": bool(fx.get("is_home")),
            "difficulty": int(fx.get("difficulty") or 3),
            "kickoff_time": fx.get("kickoff_time"),
        }
        for fx in (summary.get("fixtures") or [])[:5]
    ]

    recent_history = [
        {
            "gw": h.get("round"),
            "minutes": h.get("minutes"),
            "total_points": h.get("total_points"),
            "goals_scored": h.get("goals_scored"),
            "assists": h.get("assists"),
            "clean_sheets": h.get("clean_sheets"),
            "expected_goals": h.get("expected_goals"),
            "expected_assists": h.get("expected_assists"),
        }
        for h in (summary.get("history") or [])[-5:]
    ]

    return {
        "ok": True,
        "gw": gw,
        "is_pro": is_pro,
        "player": player,
        "fdr_multiplier": mult,
        "upcoming_fixtures": upcoming_fx,
        "recent_history": recent_history,
    }


@app.api_route("/{full_path:path}", methods=["GET", "HEAD"])
async def catch_all_shell(full_path: str):
    path = "/" + full_path.strip("/")
    if path == "/api" or path.startswith("/api/"):
        raise HTTPException(status_code=404, detail="API route not found")
    if path in SHELL_PATHS:
        return _render_shell_html(path)
    return _render_shell_html("/", status_code=404)