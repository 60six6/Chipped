import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests
from fastapi import FastAPI, Header, HTTPException, Path as ApiPath, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import database as db

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("chipped")

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"
INDEX_HTML_PATH = TEMPLATES_DIR / "index.html"
LOGO_PATH = STATIC_DIR / "logo.jpg"

SITE_URL = os.getenv("SITE_URL", "https://chipped.co.ke").rstrip("/")
PAYMENT_PROVIDER = os.getenv("PAYMENT_PROVIDER", "DEMO").strip().upper()
PAYSTACK_SECRET_KEY = os.getenv("PAYSTACK_SECRET_KEY", "").strip()
UNLOCK_PRICE_KES = int(os.getenv("UNLOCK_PRICE_KES", "20"))
SUPPORT_EMAIL = os.getenv("SUPPORT_EMAIL", "support@chipped.co.ke").strip()
SUPPORT_WHATSAPP = os.getenv("SUPPORT_WHATSAPP", "").strip()
SUPPORT_X_URL = os.getenv("SOCIAL_X_URL", os.getenv("SUPPORT_X_URL", "")).strip()

FPL_BOOTSTRAP_URL = "https://fantasy.premierleague.com/api/bootstrap-static/"
FPL_FIXTURES_URL = "https://fantasy.premierleague.com/api/fixtures/"
FPL_ENTRY_URL = "https://fantasy.premierleague.com/api/entry/{team_id}/"
FPL_PICKS_URL = "https://fantasy.premierleague.com/api/entry/{team_id}/event/{gw}/picks/"
FPL_HISTORY_URL = "https://fantasy.premierleague.com/api/entry/{team_id}/history/"
FPL_LEAGUE_URL = "https://fantasy.premierleague.com/api/leagues-classic/{league_id}/standings/"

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
    "/changelog",
}

SEO_META: Dict[str, tuple[str, str]] = {
    "/": ("Chipped — FPL xPts, Optimal Best XI & Squad Advisor for Kenya", "Data-driven Fantasy Premier League xPts, Best XI pitch optimizer, Rate My Team, and M-Pesa Pro unlock."),
    "/squad": ("Optimal Best XI Pitch — Chipped FPL", "Projected optimal FPL Starting XI and bench ordered by expected points (xPts)."),
    "/captains": ("Top FPL Captain Picks — Chipped FPL", "Ranked Gameweek captaincy picks with fixture difficulty and 2x expected points."),
    "/prices": ("FPL Price Watch & Movers — Chipped FPL", "Track Gameweek price risers, fallers, and most transferred-in players."),
    "/players": ("Projected xPts Player Rankings — Chipped FPL", "Full Fantasy Premier League player pool ranked by expected points."),
    "/scout": ("FPL Differentials & Value Gems — Chipped FPL", "Low-ownership differentials (<8%) and top xPts-per-million value picks."),
    "/fixtures": ("Upcoming Premier League Fixtures & FDR — Chipped FPL", "Gameweek fixture schedule and Fixture Difficulty Ratings."),
    "/my-team": ("Rate My Team & Transfer Planner — Chipped FPL", "Audit your FPL squad, grade positions, plan transfers, and check chip strategy."),
    "/accuracy": ("Captain Pick Track Record — Chipped FPL", "Transparent pre-deadline captain projections compared against settled FPL points."),
    "/cup": ("Chipped Pro Cup & Mini-Leagues — Chipped FPL", "Track mini-league standings and weekly Pro performance."),
    "/how-it-works": ("How Chipped Works — Chipped FPL", "Learn how xPts projections, zero-login M-Pesa unlocks, and phone restore work."),
    "/privacy": ("Privacy Policy — Chipped FPL", "Zero-login privacy commitment for Chipped FPL."),
    "/changelog": ("Changelog — Chipped FPL", "Latest model, UI, and feature updates for Chipped FPL."),
}

STATE: Dict[str, Any] = {
    "next_gw": 1,
    "deadline_time": "",
    "players": [],
    "teams": {},
    "fixtures": [],
    "upcoming": {},
    "squad": None,
    "last_sync": 0.0,
}

VERIFIED_PRO_CACHE: Dict[str, float] = {}
_RATE_HITS: Dict[str, List[float]] = defaultdict(list)
_PHONE_COOLDOWN: Dict[str, float] = {}
REF_PATTERN = re.compile(r"^CHIP_(\d+)_(254[17]\d{8})_\d+$")
POS_MAP = {1: "GKP", 2: "DEF", 3: "MID", 4: "FWD"}


def _get_json_sync(url: str, headers: Optional[Dict[str, str]] = None, timeout: float = 15.0) -> Any:
    req_headers = {"User-Agent": "ChippedFPL/2.6"}
    if headers:
        req_headers.update(headers)
    resp = requests.get(url, headers=req_headers, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def _post_json_sync(url: str, payload: Dict[str, Any], headers: Dict[str, str], timeout: float = 15.0) -> Any:
    resp = requests.post(url, json=payload, headers=headers, timeout=timeout)
    return resp.status_code, resp.json()


def normalize_ke_phone(raw_phone: str) -> str:
    digits = re.sub(r"\D", "", raw_phone or "")
    if digits.startswith("254") and len(digits) == 12:
        norm = digits
    elif digits.startswith("0") and len(digits) == 10:
        norm = "254" + digits[1:]
    else:
        return ""
    return norm if re.match(r"^254[17]\d{8}$", norm) else ""


def _get_client_ip(request: Optional[Request]) -> str:
    if not request:
        return "unknown"
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _allow_rate(bucket: str, limit: int, window_sec: int) -> bool:
    now = time.time()
    recent = [t for t in _RATE_HITS[bucket] if now - t < window_sec]
    if len(recent) >= limit:
        _RATE_HITS[bucket] = recent
        return False
    recent.append(now)
    _RATE_HITS[bucket] = recent
    return True


def _set_cached_pro(gw: int, phone_254: str = "", ref_id: str = "") -> None:
    exp = time.time() + 7 * 86400
    if phone_254:
        VERIFIED_PRO_CACHE[f"gw:{gw}:phone:{phone_254}"] = exp
    if ref_id:
        VERIFIED_PRO_CACHE[f"gw:{gw}:ref:{ref_id}"] = exp


def _is_cached_pro(gw: int, phone_254: str = "", ref_id: str = "") -> bool:
    now = time.time()
    if phone_254 and VERIFIED_PRO_CACHE.get(f"gw:{gw}:phone:{phone_254}", 0) > now:
        return True
    if ref_id and VERIFIED_PRO_CACHE.get(f"gw:{gw}:ref:{ref_id}", 0) > now:
        return True
    return False


def _parse_ref(ref_id: str) -> Optional[tuple[int, str]]:
    m = REF_PATTERN.match((ref_id or "").strip())
    if not m:
        return None
    return int(m.group(1)), m.group(2)


def _is_valid_paystack_tx(tx: Dict[str, Any], gw: int, expected_phone: str = "") -> bool:
    if not isinstance(tx, dict) or tx.get("status") != "success":
        return False
    if (tx.get("currency") or "").upper() != "KES":
        return False
    if int(tx.get("amount") or 0) < int(UNLOCK_PRICE_KES) * 100:
        return False
    parsed = _parse_ref(str(tx.get("reference") or ""))
    if not parsed:
        return False
    tx_gw, tx_phone = parsed
    if tx_gw != gw:
        return False
    if expected_phone and tx_phone != expected_phone:
        return False
    return True


def verify_paystack_ref(ref_id: str, gw: int, expected_phone: str = "") -> bool:
    parsed = _parse_ref(ref_id)
    if not parsed or parsed[0] != gw:
        return False
    if expected_phone and parsed[1] != expected_phone:
        return False
    if _is_cached_pro(gw, phone_254=parsed[1], ref_id=ref_id):
        return True
    if PAYMENT_PROVIDER != "PAYSTACK" or not PAYSTACK_SECRET_KEY:
        return False
    try:
        resp = _get_json_sync(
            f"https://api.paystack.co/transaction/verify/{ref_id}",
            headers={"Authorization": f"Bearer {PAYSTACK_SECRET_KEY}"},
            timeout=10.0,
        )
        data = resp.get("data") or {}
        if resp.get("status") and _is_valid_paystack_tx(data, gw=gw, expected_phone=expected_phone):
            _set_cached_pro(gw, phone_254=parsed[1], ref_id=ref_id)
            if hasattr(db, "mark_payment_paid"):
                try:
                    db.mark_payment_paid(ref_id)
                except Exception:
                    pass
            return True
    except Exception as exc:
        logger.warning("Paystack verify_ref error: %s", exc)
    return False


def verify_paystack_phone(phone_254: str, gw: int) -> Optional[str]:
    if not phone_254:
        return None
    if _is_cached_pro(gw, phone_254=phone_254):
        return f"CHIP_{gw}_{phone_254}_0"
    if PAYMENT_PROVIDER != "PAYSTACK" or not PAYSTACK_SECRET_KEY:
        return None
    try:
        resp = _get_json_sync(
            "https://api.paystack.co/transaction?status=success&perPage=80",
            headers={"Authorization": f"Bearer {PAYSTACK_SECRET_KEY}"},
            timeout=12.0,
        )
        for tx in resp.get("data") or []:
            if _is_valid_paystack_tx(tx, gw=gw, expected_phone=phone_254):
                ref = str(tx.get("reference") or "")
                _set_cached_pro(gw, phone_254=phone_254, ref_id=ref)
                if hasattr(db, "mark_payment_paid"):
                    try:
                        db.mark_payment_paid(ref)
                    except Exception:
                        pass
                return ref
    except Exception as exc:
        logger.warning("Paystack verify_phone error: %s", exc)
    return None


def has_pro_access(gw: int, ref_id: Optional[str] = None, phone: Optional[str] = None) -> bool:
    norm_phone = normalize_ke_phone(phone or "")
    clean_ref = (ref_id or "").strip()

    if _is_cached_pro(gw, phone_254=norm_phone, ref_id=clean_ref):
        return True

    if clean_ref:
        parsed = _parse_ref(clean_ref)
        if parsed and parsed[0] == gw and (not norm_phone or parsed[1] == norm_phone):
            if verify_paystack_ref(clean_ref, gw, expected_phone=norm_phone):
                return True
            if PAYMENT_PROVIDER == "DEMO" and hasattr(db, "check_access"):
                try:
                    if db.check_access(None, clean_ref, gw):
                        _set_cached_pro(gw, phone_254=parsed[1], ref_id=clean_ref)
                        return True
                except Exception:
                    pass

    if norm_phone:
        matched_ref = verify_paystack_phone(norm_phone, gw)
        if matched_ref:
            return True

    return False


def _compute_xpts(el: Dict[str, Any], opp_info: Dict[str, Any]) -> float:
    chance = el.get("chance_of_playing_next_round")
    if chance is None:
        chance = 100 if el.get("status") == "a" else 50
    chance = int(chance)
    if chance <= 0 or not opp_info.get("fixtures"):
        return 0.0

    ep_next = float(el.get("ep_next") or 0.0)
    form = float(el.get("form") or 0.0)
    ppg = float(el.get("points_per_game") or 0.0)
    base = ep_next if ep_next > 0 else (form * 0.65 + ppg * 0.35)

    fdr = int(opp_info.get("fdr", 3))
    fdr_mult = {1: 1.16, 2: 1.08, 3: 1.0, 4: 0.92, 5: 0.84}.get(fdr, 1.0)
    dgw_mult = 1.75 if len(opp_info["fixtures"]) >= 2 else 1.0
    fit_mult = max(0.25, chance / 100.0)

    xpts = base * fdr_mult * dgw_mult * fit_mult
    return round(max(0.0, xpts), 1)


def build_best_squad(players: List[Dict[str, Any]]) -> Dict[str, Any]:
    by_pos = {"GKP": [], "DEF": [], "MID": [], "FWD": []}
    for p in players:
        if p["pos"] in by_pos:
            by_pos[p["pos"]].append(p)

    quotas = {"GKP": 2, "DEF": 5, "MID": 5, "FWD": 3}
    club_counts: Dict[int, int] = defaultdict(int)
    squad: List[Dict[str, Any]] = []
    budget = 100.0

    for pos, need in quotas.items():
        picked = 0
        for p in by_pos[pos]:
            if picked >= need:
                break
            if club_counts[p["team_id"]] >= 3:
                continue
            rem_slots = 15 - len(squad) - 1
            if budget - p["cost"] < rem_slots * 4.0:
                continue
            squad.append(dict(p))
            club_counts[p["team_id"]] += 1
            budget = round(budget - p["cost"], 1)
            picked += 1

    if len(squad) < 15:
        used_ids = {p["id"] for p in squad}
        for pos, need in quotas.items():
            cur = sum(1 for p in squad if p["pos"] == pos)
            for p in sorted(by_pos[pos], key=lambda x: (x["cost"], -x["xpts"])):
                if cur >= need:
                    break
                if p["id"] in used_ids or club_counts[p["team_id"]] >= 3:
                    continue
                squad.append(dict(p))
                used_ids.add(p["id"])
                club_counts[p["team_id"]] += 1
                cur += 1

    gkps = sorted([p for p in squad if p["pos"] == "GKP"], key=lambda x: x["xpts"], reverse=True)
    defs = sorted([p for p in squad if p["pos"] == "DEF"], key=lambda x: x["xpts"], reverse=True)
    mids = sorted([p for p in squad if p["pos"] == "MID"], key=lambda x: x["xpts"], reverse=True)
    fwds = sorted([p for p in squad if p["pos"] == "FWD"], key=lambda x: x["xpts"], reverse=True)

    starters: List[Dict[str, Any]] = []
    if gkps:
        starters.append(gkps[0])
    starters.extend(defs[:3])
    starters.extend(mids[:2])
    starters.extend(fwds[:1])

    starter_ids = {p["id"] for p in starters}
    flex_pool = [p for p in (defs[3:5] + mids[2:5] + fwds[1:3]) if p["id"] not in starter_ids]
    flex_pool.sort(key=lambda x: x["xpts"], reverse=True)
    for p in flex_pool:
        if len(starters) >= 11:
            break
        starters.append(p)
        starter_ids.add(p["id"])

    bench = [p for p in squad if p["id"] not in starter_ids]
    bench.sort(key=lambda x: (0 if x["pos"] == "GKP" else 1, -x["xpts"]))

    starters_sorted = sorted(starters, key=lambda x: x["xpts"], reverse=True)
    cap = starters_sorted[0] if starters_sorted else None
    vc = starters_sorted[1] if len(starters_sorted) > 1 else cap

    for p in starters:
        p["is_captain"] = bool(cap and p["id"] == cap["id"])
        p["is_vice_captain"] = bool(vc and p["id"] == vc["id"])
    for p in bench:
        p["is_captain"] = False
        p["is_vice_captain"] = False

    xi_xpts = round(sum(p["xpts"] for p in starters) + (cap["xpts"] if cap else 0.0), 1)
    return {
        "starters": starters,
        "bench": bench,
        "captain": cap,
        "vice_captain": vc,
        "xi_xpts": xi_xpts,
    }


def sync_fpl_data(force: bool = False) -> None:
    now = time.time()
    if not force and STATE["players"] and (now - STATE["last_sync"] < 600):
        return

    bootstrap = _get_json_sync(FPL_BOOTSTRAP_URL, timeout=15.0)
    fixtures = _get_json_sync(FPL_FIXTURES_URL, timeout=15.0)

    events = bootstrap.get("events") or []
    next_ev = next((e for e in events if e.get("is_next")), None)
    if not next_ev:
        next_ev = next((e for e in events if e.get("is_current")), None)
    if not next_ev and events:
        next_ev = events[-1]

    gw = int(next_ev["id"]) if next_ev else 1
    deadline = str(next_ev.get("deadline_time") or "") if next_ev else ""

    teams: Dict[int, Dict[str, Any]] = {}
    for t in bootstrap.get("teams") or []:
        tid = int(t["id"])
        teams[tid] = {
            "id": tid,
            "name": t.get("name", ""),
            "short_name": t.get("short_name", "UNK"),
        }

    gw_fixtures = [f for f in fixtures if f.get("event") == gw]
    upcoming_fixtures = [f for f in fixtures if f.get("event") and int(f["event"]) >= gw][:30]

    team_opp: Dict[int, Dict[str, Any]] = defaultdict(lambda: {"fixtures": [], "labels": [], "fdr": 3})
    for fx in gw_fixtures:
        th = int(fx["team_h"])
        ta = int(fx["team_a"])
        h_short = teams.get(th, {}).get("short_name", str(th))
        a_short = teams.get(ta, {}).get("short_name", str(ta))
        h_fdr = int(fx.get("team_h_difficulty") or 3)
        a_fdr = int(fx.get("team_a_difficulty") or 3)

        team_opp[th]["fixtures"].append(fx)
        team_opp[th]["labels"].append(f"{a_short} (H)")
        team_opp[th]["fdr"] = h_fdr

        team_opp[ta]["fixtures"].append(fx)
        team_opp[ta]["labels"].append(f"{h_short} (A)")
        team_opp[ta]["fdr"] = a_fdr

    players: List[Dict[str, Any]] = []
    for el in bootstrap.get("elements") or []:
        tid = int(el["team"])
        pos = POS_MAP.get(int(el.get("element_type") or 3), "MID")
        cost = round(float(el.get("now_cost") or 50) / 10.0, 1)
        opp_info = team_opp.get(tid, {"fixtures": [], "labels": [], "fdr": 3})
        opp_str = ", ".join(opp_info["labels"]) if opp_info["labels"] else "TBD"
        chance = el.get("chance_of_playing_next_round")
        if chance is None:
            chance = 100 if el.get("status") == "a" else 50
        xpts = _compute_xpts(el, opp_info)
        value_ratio = round(xpts / cost, 2) if cost > 0 else 0.0

        players.append({
            "id": int(el["id"]),
            "name": el.get("web_name") or el.get("second_name") or "Player",
            "team_id": tid,
            "team": teams.get(tid, {}).get("short_name", "UNK"),
            "pos": pos,
            "cost": cost,
            "ownership": float(el.get("selected_by_percent") or 0.0),
            "opp": opp_str,
            "fdr": int(opp_info["fdr"]),
            "chance": int(chance),
            "news": str(el.get("news") or ""),
            "xpts": xpts,
            "value_ratio": value_ratio,
            "transfers_in": int(el.get("transfers_in_event") or 0),
            "transfers_out": int(el.get("transfers_out_event") or 0),
            "price_delta": round(float(el.get("cost_change_event") or 0) / 10.0, 1),
        })

    players.sort(key=lambda x: x["xpts"], reverse=True)
    squad = build_best_squad(players)

    STATE["next_gw"] = gw
    STATE["deadline_time"] = deadline
    STATE["teams"] = teams
    STATE["fixtures"] = upcoming_fixtures
    STATE["players"] = players
    STATE["squad"] = squad
    STATE["last_sync"] = now

    if squad.get("captain") and hasattr(db, "log_captain_pick"):
        try:
            cap = squad["captain"]
            db.log_captain_pick(gw, cap["id"], cap["name"], cap["xpts"])
        except Exception:
            pass

    logger.info("Synced FPL GW %s (%s players, %s fixtures)", gw, len(players), len(gw_fixtures))


async def ensure_fpl_synced(force: bool = False) -> None:
    await asyncio.to_thread(sync_fpl_data, force)


def _render_shell_html(path: str = "/") -> HTMLResponse:
    if not INDEX_HTML_PATH.exists():
        return HTMLResponse("<h1>templates/index.html missing</h1>", status_code=500)
    html = INDEX_HTML_PATH.read_text(encoding="utf-8")
    title, desc = SEO_META.get(path, SEO_META["/"])
    canonical = f"{SITE_URL}{path if path != '/' else '/'}"
    html = re.sub(r"<title>.*?</title>", f"<title>{title}</title>", html, count=1, flags=re.S)
    html = re.sub(r'<meta name="description" content=".*?"\s*/?>', f'<meta name="description" content="{desc}" />', html, count=1)
    html = re.sub(r'<link rel="canonical" href=".*?"\s*/?>', f'<link rel="canonical" href="{canonical}" />', html, count=1)
    return HTMLResponse(html)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if hasattr(db, "init_db"):
        try:
            db.init_db()
        except Exception as exc:
            logger.warning("init_db warning: %s", exc)
    try:
        await ensure_fpl_synced(force=True)
    except Exception as exc:
        logger.warning("Initial FPL sync warning: %s", exc)
    yield


app = FastAPI(title="Chipped — FPL xPts, Best XI & Squad Advisor", docs_url=None, redoc_url=None, lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=800)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return resp


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/health")
@app.get("/healthz")
async def health():
    return {"ok": True, "gw": STATE["next_gw"], "players": len(STATE["players"])}


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    if LOGO_PATH.exists():
        return FileResponse(str(LOGO_PATH), media_type="image/jpeg")
    return Response(status_code=204)


@app.get("/robots.txt", response_class=PlainTextResponse)
async def robots():
    return f"User-agent: *\nAllow: /\nSitemap: {SITE_URL}/sitemap.xml\n"


@app.get("/sitemap.xml")
async def sitemap():
    urls = "\n".join(f"  <url><loc>{SITE_URL}{p}</loc><changefreq>daily</changefreq></url>" for p in sorted(SHELL_PATHS))
    xml = f'<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n{urls}\n</urlset>'
    return Response(content=xml, media_type="application/xml")


def _mask_squad_for_free(squad: Dict[str, Any]) -> Dict[str, Any]:
    starters = []
    for idx, p in enumerate(squad.get("starters") or []):
        item = dict(p)
        if idx >= 4:
            item["name"] = "PRO PICK"
            item["team"] = "UNK"
            item["opp"] = "Unlock Pro"
        starters.append(item)
    bench = []
    for p in squad.get("bench") or []:
        item = dict(p)
        item["name"] = "PRO BENCH"
        item["team"] = "UNK"
        item["opp"] = "Unlock Pro"
        bench.append(item)
    return {
        "starters": starters,
        "bench": bench,
        "captain": squad.get("captain"),
        "vice_captain": squad.get("vice_captain"),
        "xi_xpts": squad.get("xi_xpts", 0),
    }


@app.get("/api/dashboard")
@app.get("/api/hub")
async def api_dashboard(ref_id: Optional[str] = None, phone: Optional[str] = None):
    await ensure_fpl_synced()
    gw = STATE["next_gw"]
    is_pro = has_pro_access(gw, ref_id=ref_id, phone=phone)
    players = STATE["players"]
    raw_squad = STATE["squad"] or {"starters": [], "bench": [], "captain": None, "vice_captain": None, "xi_xpts": 0}
    squad_out = raw_squad if is_pro else _mask_squad_for_free(raw_squad)

    differentials = [p for p in players if p["ownership"] < 8.0 and p["chance"] >= 75][:8]
    value_picks = sorted([p for p in players if p["chance"] >= 75], key=lambda x: x["value_ratio"], reverse=True)[:8]
    trending_in = sorted(players, key=lambda x: x["transfers_in"], reverse=True)[:8]
    price_movers = sorted([p for p in players if p["price_delta"] != 0], key=lambda x: abs(x["price_delta"]), reverse=True)[:10]
    captain_picks = [p for p in players if p["chance"] >= 75 and p["opp"] != "TBD"][:10]

    return {
        "ok": True,
        "gw": gw,
        "deadline": STATE["deadline_time"],
        "price_kes": UNLOCK_PRICE_KES,
        "is_pro": is_pro,
        "optimal_xi_xpts": raw_squad.get("xi_xpts", 0),
        "top_pick": players[0] if players else None,
        "squad": squad_out,
        "differentials": differentials if is_pro else differentials[:3],
        "value_picks": value_picks if is_pro else value_picks[:3],
        "trending_in": trending_in[:6],
        "price_movers": price_movers,
        "captain_picks": captain_picks if is_pro else captain_picks[:3],
        "fixtures": STATE["fixtures"],
        "teams": STATE["teams"],
        "attribution": "Data sourced from the official Fantasy Premier League API. Independent tool — not affiliated with the Premier League.",
    }


@app.get("/api/players")
async def api_players(ref_id: Optional[str] = None, phone: Optional[str] = None):
    await ensure_fpl_synced()
    gw = STATE["next_gw"]
    is_pro = has_pro_access(gw, ref_id=ref_id, phone=phone)
    players = STATE["players"]
    return {
        "ok": True,
        "gw": gw,
        "is_pro": is_pro,
        "players": players[:80] if is_pro else players[:15],
    }


@app.get("/api/my-team/{team_id}")
async def api_my_team(
    request: Request,
    team_id: int = ApiPath(..., ge=1, le=25_000_000),
    ref_id: Optional[str] = None,
    phone: Optional[str] = None,
):
    client_ip = _get_client_ip(request)
    if not _allow_rate(f"myteam:{client_ip}", limit=25, window_sec=300):
        raise HTTPException(status_code=429, detail="Too many requests. Please wait a few minutes.")

    await ensure_fpl_synced()
    gw = STATE["next_gw"]
    is_pro = has_pro_access(gw, ref_id=ref_id, phone=phone)
    pmap = {p["id"]: p for p in STATE["players"]}

    try:
        entry = await asyncio.to_thread(_get_json_sync, FPL_ENTRY_URL.format(team_id=team_id), None, 12.0)
    except Exception:
        raise HTTPException(status_code=404, detail=f"FPL Team #{team_id} was not found.")

    current_event = int(entry.get("current_event") or max(1, gw - 1))
    picks_data = None
    for try_gw in [gw, current_event, max(1, current_event - 1)]:
        try:
            picks_data = await asyncio.to_thread(_get_json_sync, FPL_PICKS_URL.format(team_id=team_id, gw=try_gw), None, 12.0)
            if picks_data and picks_data.get("picks"):
                break
        except Exception:
            continue

    if not picks_data or not picks_data.get("picks"):
        raise HTTPException(status_code=404, detail="Could not load squad picks for this Team ID.")

    history_data = {}
    try:
        history_data = await asyncio.to_thread(_get_json_sync, FPL_HISTORY_URL.format(team_id=team_id), None, 12.0)
    except Exception:
        pass

    starters: List[Dict[str, Any]] = []
    bench: List[Dict[str, Any]] = []
    for pk in picks_data["picks"]:
        pid = int(pk["element"])
        base = dict(pmap.get(pid, {"id": pid, "name": f"Player #{pid}", "team_id": 0, "team": "UNK", "pos": "MID", "cost": 5.0, "ownership": 0.0, "opp": "TBD", "fdr": 3, "chance": 100, "news": "", "xpts": 2.0}))
        base["is_captain"] = bool(pk.get("is_captain"))
        base["is_vice_captain"] = bool(pk.get("is_vice_captain"))
        if int(pk.get("position") or 12) <= 11:
            starters.append(base)
        else:
            bench.append(base)

    all_15 = starters + bench
    proj_xi = round(sum(p["xpts"] * (2 if p["is_captain"] else 1) for p in starters), 1)
    opt_xi = (STATE["squad"] or {}).get("xi_xpts", proj_xi)
    rating = min(99, max(45, int(round((proj_xi / max(1.0, opt_xi)) * 88))))
    grade = "A" if rating >= 84 else "B" if rating >= 74 else "C" if rating >= 64 else "D"

    pos_efficiency = {}
    for pos in ("GKP", "DEF", "MID", "FWD"):
        mine = sum(p["xpts"] for p in starters if p["pos"] == pos)
        best_pos = sum(p["xpts"] for p in ((STATE["squad"] or {}).get("starters") or []) if p["pos"] == pos)
        pos_efficiency[pos] = min(100, max(20, int(round((mine / max(1.0, best_pos)) * 90))))

    bank = round(float((picks_data.get("entry_history") or {}).get("bank") or 0) / 10.0, 1)
    sell_value = round(sum(p["cost"] for p in all_15), 1)

    club_counts: Dict[int, int] = defaultdict(int)
    for p in all_15:
        club_counts[p["team_id"]] += 1
    owned_ids = {p["id"] for p in all_15}

    moves = []
    for out_p in sorted(all_15, key=lambda x: x["xpts"]):
        max_afford = round(out_p["cost"] + bank, 1)
        for cand in STATE["players"]:
            if cand["id"] in owned_ids or cand["pos"] != out_p["pos"]:
                continue
            if cand["cost"] > max_afford or cand["chance"] < 75:
                continue
            if cand["team_id"] != out_p["team_id"] and club_counts[cand["team_id"]] >= 3:
                continue
            gain = round((cand["xpts"] - out_p["xpts"]) * 4.5, 1)
            if gain >= 3.0:
                moves.append({"out": out_p, "in": cand, "gain_5gw": gain})
                break
        if len(moves) >= 2:
            break

    used_chips = [{"code": c.get("name", "").upper(), "event": c.get("event")} for c in (history_data.get("chips") or [])]
    used_codes = {c["code"] for c in used_chips}
    all_chips = ["WILDCARD", "FREEHIT", "BBOOST", "3XC"]
    avail_chips = [{"code": c} for c in all_chips if c not in used_codes]

    insights = [
        f"Your Starting XI projects {proj_xi} xPts compared to {opt_xi} xPts for the optimal GW{gw} XI.",
    ]
    flagged = [p["name"] for p in starters if p["chance"] < 75]
    if flagged:
        insights.append(f"Fitness alert in Starting XI: {', '.join(flagged)}.")
    else:
        insights.append("All 11 starters currently show full fitness availability.")

    classic_leagues = [
        {
            "id": lg.get("id"),
            "name": lg.get("name"),
            "rank": lg.get("entry_rank"),
            "manager_count": lg.get("rank_count"),
        }
        for lg in ((entry.get("leagues") or {}).get("classic") or [])
        if lg.get("league_type") == "x"
    ][:10]

    return {
        "ok": True,
        "gw": gw,
        "is_pro": is_pro,
        "team_id": team_id,
        "team_name": entry.get("name") or f"Team #{team_id}",
        "manager_name": f"{entry.get('player_first_name', '')} {entry.get('player_last_name', '')}".strip(),
        "grade": grade,
        "rating": rating,
        "projected_xi_xpts": proj_xi,
        "optimal_xi_xpts": opt_xi,
        "sell_value": sell_value,
        "bank": bank,
        "pos_efficiency": pos_efficiency,
        "insights": insights,
        "starters": starters,
        "bench": bench,
        "combined_plan": moves if is_pro else moves[:1],
        "pick_one": moves[:1],
        "chip_strategy": {
            "season_half": 1 if gw <= 19 else 2,
            "recommended": "HOLD" if not flagged else "FREEHIT / SUB",
            "reason": "Save Bench Boost and Triple Captain for Double Gameweeks where top assets play twice.",
            "available": avail_chips,
            "used": used_chips,
        },
        "mini_leagues": classic_leagues,
    }


@app.get("/api/league/{league_id}")
async def api_league(
    league_id: int = ApiPath(..., ge=1),
    team_id: Optional[int] = None,
    ref_id: Optional[str] = None,
    phone: Optional[str] = None,
):
    await ensure_fpl_synced()
    gw = STATE["next_gw"]
    if not has_pro_access(gw, ref_id=ref_id, phone=phone):
        raise HTTPException(status_code=403, detail="Unlock Pro to inspect full mini-league standings.")

    try:
        data = await asyncio.to_thread(_get_json_sync, FPL_LEAGUE_URL.format(league_id=league_id), None, 12.0)
    except Exception:
        raise HTTPException(status_code=404, detail="Could not load mini-league standings.")

    results = ((data.get("standings") or {}).get("results") or [])[:25]
    your_rank = None
    top_entries = []
    for r in results:
        if team_id and int(r.get("entry") or 0) == int(team_id):
            your_rank = r.get("rank")
        top_entries.append({
            "rank": r.get("rank"),
            "team_name": r.get("entry_name"),
            "manager": r.get("player_name"),
            "event_total": r.get("event_total"),
            "total": r.get("total"),
        })

    return {
        "ok": True,
        "name": (data.get("league") or {}).get("name") or f"League #{league_id}",
        "your_rank": your_rank,
        "top_entries": top_entries,
    }


@app.get("/api/accuracy")
async def api_accuracy():
    rows = []
    if hasattr(db, "recent_captain_log"):
        try:
            rows = db.recent_captain_log(20) or []
        except Exception:
            rows = []

    history = []
    settled_actual = []
    settled_pred = []
    for r in rows:
        item = dict(r) if not isinstance(r, dict) else r
        actual = item.get("actual_points")
        pred = float(item.get("predicted_xpts") or 0.0)
        settled = actual is not None
        if settled:
            settled_actual.append(float(actual))
            settled_pred.append(pred)
        history.append({
            "gw": item.get("gw"),
            "player_name": item.get("player_name"),
            "predicted_xpts": pred,
            "actual_pts": actual,
            "settled": settled,
        })

    n = len(settled_actual)
    return {
        "ok": True,
        "actual_pts": round(sum(settled_actual) / n, 1) if n else 0,
        "predicted_xpts": round(sum(settled_pred) / n, 1) if n else 0,
        "hits_6plus": sum(1 for a in settled_actual if a >= 6),
        "settled_count": n,
        "history": history,
    }


@app.get("/api/changelog")
async def api_changelog():
    return {
        "ok": True,
        "entries": [
            {
                "version": "v2.6",
                "title": "Unified Frontend & Hardened M-Pesa Unlocks",
                "date": "2026-12",
                "items": [
                    "Separated static/app.css and static/app.js for fast browser caching.",
                    "Added strict GW and KES amount verification on Paystack callbacks and phone restore.",
                    "Added Rate My Team positional grading, transfer planner, and mini-league standings.",
                ],
            }
        ],
    }


class StkPushReq(BaseModel):
    phone: str
    gw: Optional[int] = None


class RestorePhoneReq(BaseModel):
    phone: str
    gw: Optional[int] = None


@app.post("/api/pay/stk-push")
async def api_stk_push(request: Request, body: StkPushReq):
    client_ip = _get_client_ip(request)
    if not _allow_rate(f"stk:ip:{client_ip}", limit=4, window_sec=600):
        raise HTTPException(status_code=429, detail="Too many payment requests. Please wait a few minutes.")

    phone_254 = normalize_ke_phone(body.phone)
    if not phone_254:
        raise HTTPException(status_code=400, detail="Enter a valid Kenyan mobile number (07XX or 01XX).")

    now = time.time()
    if now - _PHONE_COOLDOWN.get(phone_254, 0.0) < 45:
        raise HTTPException(status_code=429, detail="Please wait 45 seconds before requesting another M-Pesa prompt.")
    _PHONE_COOLDOWN[phone_254] = now

    await ensure_fpl_synced()
    gw = STATE["next_gw"]
    ref_id = f"CHIP_{gw}_{phone_254}_{int(now)}"

    if hasattr(db, "record_payment"):
        try:
            db.record_payment(ref_id, None, phone_254, gw, UNLOCK_PRICE_KES)
        except Exception:
            pass

    if PAYMENT_PROVIDER == "DEMO" or not PAYSTACK_SECRET_KEY:
        _set_cached_pro(gw, phone_254=phone_254, ref_id=ref_id)
        if hasattr(db, "mark_payment_paid"):
            try:
                db.mark_payment_paid(ref_id)
            except Exception:
                pass
        return {
            "ok": True,
            "status": "paid",
            "ref_id": ref_id,
            "phone": phone_254,
            "message": "Pro unlocked!",
        }

    payload = {
        "amount": int(UNLOCK_PRICE_KES) * 100,
        "email": f"{phone_254}@chipped.co.ke",
        "currency": "KES",
        "reference": ref_id,
        "mobile_money": {"phone": f"+{phone_254}", "provider": "mpesa"},
        "metadata": {"phone": phone_254, "gw": gw},
    }
    try:
        status_code, data = await asyncio.to_thread(
            _post_json_sync,
            "https://api.paystack.co/charge",
            payload,
            {"Authorization": f"Bearer {PAYSTACK_SECRET_KEY}", "Content-Type": "application/json"},
            15.0,
        )
        if status_code >= 400 or not data.get("status"):
            raise HTTPException(status_code=502, detail=data.get("message") or "Could not initiate M-Pesa prompt.")
        return {
            "ok": True,
            "status": "pending",
            "ref_id": ref_id,
            "phone": phone_254,
            "message": "Check your phone and enter your M-Pesa PIN.",
        }
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=502, detail="Payment gateway temporarily unavailable.")


@app.post("/api/pay/restore-phone")
async def api_restore_phone(request: Request, body: RestorePhoneReq):
    client_ip = _get_client_ip(request)
    if not _allow_rate(f"restore:ip:{client_ip}", limit=12, window_sec=300):
        raise HTTPException(status_code=429, detail="Too many restore attempts. Please wait a few minutes.")

    phone_254 = normalize_ke_phone(body.phone)
    if not phone_254:
        raise HTTPException(status_code=400, detail="Enter a valid Kenyan mobile number (07XX or 01XX).")

    await ensure_fpl_synced()
    gw = STATE["next_gw"]
    matched_ref = verify_paystack_phone(phone_254, gw)
    if matched_ref:
        return {
            "ok": True,
            "unlocked": True,
            "phone": phone_254,
            "ref_id": matched_ref,
            "message": "Pro access restored!",
        }

    return {
        "ok": True,
        "unlocked": False,
        "message": f"No active GW{gw} payment found for {phone_254}.",
    }


@app.get("/api/pay/status/{ref_id}")
async def api_pay_status(ref_id: str, phone: Optional[str] = None):
    await ensure_fpl_synced()
    gw = STATE["next_gw"]
    unlocked = has_pro_access(gw, ref_id=ref_id, phone=phone)
    return {"ok": True, "gw": gw, "unlocked": unlocked}


@app.post("/api/payments/stk-callback")
async def api_paystack_webhook(request: Request, x_paystack_signature: Optional[str] = Header(None)):
    raw_body = await request.body()
    if PAYSTACK_SECRET_KEY:
        expected = hmac.new(PAYSTACK_SECRET_KEY.encode("utf-8"), raw_body, hashlib.sha512).hexdigest()
        if not x_paystack_signature or not hmac.compare_digest(expected, x_paystack_signature):
            raise HTTPException(status_code=401, detail="Invalid signature")

    event = json.loads(raw_body.decode("utf-8") or "{}")
    if event.get("event") == "charge.success":
        data = event.get("data") or {}
        ref = str(data.get("reference") or "")
        parsed = _parse_ref(ref)
        if parsed and _is_valid_paystack_tx(data, gw=parsed[0]):
            _set_cached_pro(parsed[0], phone_254=parsed[1], ref_id=ref)
            if hasattr(db, "mark_payment_paid"):
                try:
                    db.mark_payment_paid(ref)
                except Exception:
                    pass
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
async def root_page():
    return _render_shell_html("/")


@app.get("/{full_path:path}", response_class=HTMLResponse, include_in_schema=False)
async def catch_all_pages(full_path: str):
    clean = (full_path or "").strip("/")
    first = clean.split("/")[0].lower() if clean else ""
    if first in {"api", "static", "health", "healthz", "favicon.ico", "robots.txt", "sitemap.xml"}:
        raise HTTPException(status_code=404, detail="Not found")
    candidate = "/" + clean if clean else "/"
    if candidate not in SHELL_PATHS:
        raise HTTPException(status_code=404, detail="Not found")
    return _render_shell_html(candidate)