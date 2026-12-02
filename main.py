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
from typing import Optional

import requests
from fastapi import FastAPI, Header, HTTPException, Path, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field

from database import (
    check_access,
    init_db,
    log_captain_pick,
    mark_payment_paid,
    pending_captain_picks,
    recent_captain_log,
    record_payment,
    settle_captain,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("chipped")

# Environment configuration
PAYMENT_PROVIDER = os.getenv("PAYMENT_PROVIDER", "DEMO").upper()
PAYSTACK_SECRET_KEY = os.getenv("PAYSTACK_SECRET_KEY", "").strip()
UNLOCK_PRICE_KES = int(os.getenv("UNLOCK_PRICE_KES", "20"))

SUPPORT_WHATSAPP = os.getenv("SUPPORT_WHATSAPP", "")
SUPPORT_EMAIL = os.getenv("SUPPORT_EMAIL", "support@chipped.co.ke")
SOCIAL_X_URL = os.getenv("SOCIAL_X_URL", "")
# Render sets RENDER_EXTERNAL_URL automatically; used only to keep the free instance warm.
RENDER_URL = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
KEEPALIVE_SEC = int(os.getenv("KEEPALIVE_SEC", "600"))

FPL_BOOTSTRAP_URL = "https://fantasy.premierleague.com/api/bootstrap-static/"
FPL_FIXTURES_URL = "https://fantasy.premierleague.com/api/fixtures/"
FPL_LIVE_URL = "https://fantasy.premierleague.com/api/event/{gw}/live/"

STATE = {
    "next_gw": 1,
    "deadline_time": "",
    "players": [],
    "teams": {},
    "fixtures": [],
    "last_sync": 0,
    "upcoming": {},
    "squad": None,
    "finished_gws": set(),
}

# In-memory cache & rate limiters
VERIFIED_PRO_CACHE: dict[str, float] = {}
_RATE_HITS: dict[str, list[float]] = defaultdict(list)
_PHONE_COOLDOWN: dict[str, float] = {}

REF_PATTERN = re.compile(r"^CHIP_(\d+)_(254[17]\d{8})_\d+$")


def normalize_ke_phone(raw: str) -> str:
    digits = re.sub(r"\D+", "", raw or "")
    normalized = ""
    if digits.startswith("0") and len(digits) == 10:
        normalized = "254" + digits[1:]
    elif digits.startswith("254") and len(digits) == 12:
        normalized = digits
    elif len(digits) == 9 and digits[0] in ("7", "1"):
        normalized = "254" + digits

    if re.match(r"^254[17]\d{8}$", normalized):
        return normalized
    return ""


def _get_client_ip(request: Optional[Request]) -> str:
    if request is None:
        return "unknown"
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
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


def _parse_ref(ref_id: str) -> Optional[tuple[int, str]]:
    match = REF_PATTERN.match((ref_id or "").strip())
    if not match:
        return None
    return int(match.group(1)), match.group(2)


def _is_valid_paystack_tx(tx: dict, gw: int, expected_phone_254: Optional[str] = None) -> bool:
    if not isinstance(tx, dict) or tx.get("status") != "success":
        return False
    if (tx.get("currency") or "").upper() != "KES":
        return False
    expected_kobo = int(UNLOCK_PRICE_KES) * 100
    if int(tx.get("amount") or 0) < expected_kobo:
        return False

    parsed = _parse_ref(str(tx.get("reference") or ""))
    if not parsed:
        return False
    tx_gw, tx_phone = parsed
    if tx_gw != gw:
        return False
    if expected_phone_254 and tx_phone != expected_phone_254:
        return False
    return True


def sync_fpl_data(force: bool = False):
    now = time.time()
    if not force and STATE["players"] and (now - STATE["last_sync"] < 600):
        return
    try:
        boot = requests.get(FPL_BOOTSTRAP_URL, timeout=15).json()
        events = boot.get("events", [])
        next_ev = next((e for e in events if e.get("is_next")), None) or next(
            (e for e in events if e.get("is_current")),
            events[0] if events else {"id": 1, "deadline_time": ""},
        )
        STATE["next_gw"] = next_ev.get("id", 1)
        STATE["deadline_time"] = next_ev.get("deadline_time", "")
        STATE["finished_gws"] = {
            e["id"] for e in events if e.get("finished") and e.get("data_checked")
        }
        total_players = int(boot.get("total_players") or 0)

        teams = {
            t["id"]: {
                "id": t["id"],
                "name": t["name"],
                "short": t["short_name"],
            }
            for t in boot.get("teams", [])
        }
        STATE["teams"] = teams

        fixtures = requests.get(f"{FPL_FIXTURES_URL}?event={STATE['next_gw']}", timeout=15).json()
        STATE["fixtures"] = fixtures

        upcoming = defaultdict(list)
        try:
            all_fx = requests.get(FPL_FIXTURES_URL, timeout=15).json()
            horizon = range(STATE["next_gw"], STATE["next_gw"] + 5)
            for fx in all_fx:
                ev = fx.get("event")
                h, a = fx.get("team_h"), fx.get("team_a")
                if ev in horizon and h in teams and a in teams:
                    upcoming[h].append({"gw": ev, "opp": teams[a]["short"], "home": True, "fdr": fx.get("team_h_difficulty", 3)})
                    upcoming[a].append({"gw": ev, "opp": teams[h]["short"], "home": False, "fdr": fx.get("team_a_difficulty", 3)})
        except Exception as exc:
            logger.warning("FPL 5-GW fixtures warning: %s", exc)
        STATE["upcoming"] = {tid: sorted(v, key=lambda x: x["gw"]) for tid, v in upcoming.items()}

        team_fdr = {}
        team_opp = {}
        team_fixture_count = defaultdict(int)
        for fx in fixtures:
            h, a = fx.get("team_h"), fx.get("team_a")
            if h in teams and a in teams:
                team_fixture_count[h] += 1
                team_fixture_count[a] += 1
                if h not in team_fdr:
                    team_fdr[h] = fx.get("team_h_difficulty", 3)
                    team_opp[h] = f"{teams[a]['short']} (H)"
                else:
                    team_opp[h] += f" + {teams[a]['short']} (H)"
                if a not in team_fdr:
                    team_fdr[a] = fx.get("team_a_difficulty", 3)
                    team_opp[a] = f"{teams[h]['short']} (A)"
                else:
                    team_opp[a] += f" + {teams[h]['short']} (A)"

        pos_map = {1: "GKP", 2: "DEF", 3: "MID", 4: "FWD"}
        players = []
        for el in boot.get("elements", []):
            chance = el.get("chance_of_playing_next_round")
            if chance is None:
                chance = 100 if el.get("status") == "a" else 50
            ep = float(el.get("ep_next") or 0.0)
            form = float(el.get("form") or 0.0)
            price = round(el.get("now_cost", 50) / 10.0, 1)
            fdr = team_fdr.get(el["team"], 3)
            fx_count = team_fixture_count.get(el["team"], 0)
            fdr_mult = {1: 1.18, 2: 1.09, 3: 1.0, 4: 0.91, 5: 0.82}.get(fdr, 1.0)
            xpts = (
                0.0
                if fx_count == 0
                else round(((ep * 0.65) + (form * 0.35)) * fdr_mult * (chance / 100.0), 2)
            )
            value_ratio = round(xpts / price, 2) if price > 0 else 0.0
            t_in = int(el.get("transfers_in_event") or 0)
            t_out = int(el.get("transfers_out_event") or 0)
            price_delta = round((el.get("cost_change_event") or 0) / 10.0, 1)
            # Heuristic only: FPL's real price algorithm is private. Net transfers this GW relative to ownership.
            owners = float(el.get("selected_by_percent") or 0.0) * total_players / 100.0
            pressure = int(max(-100, min(100, round((t_in - t_out) / max(owners * 0.012, 8000.0) * 100))))

            players.append(
                {
                    "id": el["id"],
                    "name": el["web_name"],
                    "team_id": el["team"],
                    "team": teams.get(el["team"], {}).get("short", "UNK"),
                    "pos": pos_map.get(el["element_type"], "MID"),
                    "price": price,
                    "price_delta": price_delta,
                    "form": form,
                    "ep_next": ep,
                    "xpts": xpts,
                    "value_ratio": value_ratio,
                    "selected_by": float(el.get("selected_by_percent") or 0.0),
                    "transfers_in": t_in,
                    "transfers_out": t_out,
                    "net_transfers": t_in - t_out,
                    "price_pressure": pressure,
                    "status": el.get("status", "a"),
                    "news": el.get("news", ""),
                    "chance": chance,
                    "opp": team_opp.get(el["team"], "BLANK"),
                    "fdr": fdr,
                    "fixture_count": fx_count,
                }
            )
        players.sort(key=lambda x: x["xpts"], reverse=True)
        STATE["players"] = players
        STATE["last_sync"] = now
        try:
            STATE["squad"] = build_best_squad(players)
        except Exception as exc:
            logger.warning("Squad optimiser warning: %s", exc)
            STATE["squad"] = None
        _log_and_settle_captains()
    except Exception as exc:
        logger.warning("FPL sync warning: %s", exc)


def _log_and_settle_captains():
    """Record the model's top captain each GW (refreshed until settled) and fill in real points once FPL finalises a GW."""
    try:
        cap = next((p for p in STATE["players"] if p["chance"] >= 75 and p["fixture_count"] > 0), None)
        if cap:
            log_captain_pick(STATE["next_gw"], cap["id"], cap["name"], cap["team"], cap["xpts"])
        for row in pending_captain_picks():
            if row["gw"] not in STATE["finished_gws"]:
                continue
            live = requests.get(FPL_LIVE_URL.format(gw=row["gw"]), timeout=15).json()
            el = next((e for e in live.get("elements", []) if e.get("id") == row["player_id"]), None)
            if el is not None:
                settle_captain(row["gw"], int((el.get("stats") or {}).get("total_points", 0)))
    except Exception as exc:
        logger.warning("Captain log warning: %s", exc)


def next5_for(team_id: int) -> list:
    return STATE["upcoming"].get(team_id, [])


async def _keepalive():
    """Ping our own /health so Render's free instance is less likely to sleep between visitors."""
    while True:
        await asyncio.sleep(max(60, KEEPALIVE_SEC))
        try:
            await asyncio.to_thread(requests.get, f"{RENDER_URL}/health", timeout=10)
        except Exception:
            pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    sync_fpl_data(force=True)
    task = asyncio.create_task(_keepalive()) if RENDER_URL else None
    yield
    if task:
        task.cancel()


app = FastAPI(title="Chipped — FPL xPts, Best XI & Squad Advisor", lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=1024)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    return response


class StkRequest(BaseModel):
    phone: str = Field(..., min_length=9, max_length=16)
    gw: Optional[int] = None


class RestorePhoneRequest(BaseModel):
    phone: str = Field(..., min_length=9, max_length=16)
    gw: Optional[int] = None


def _cache_key(gw: int, phone_254: Optional[str] = None, ref_id: Optional[str] = None) -> str:
    if phone_254:
        return f"gw:{gw}:phone:{phone_254}"
    return f"gw:{gw}:ref:{ref_id or ''}"


def _is_cached(gw: int, phone_254: Optional[str] = None, ref_id: Optional[str] = None) -> bool:
    key = _cache_key(gw, phone_254, ref_id)
    exp = VERIFIED_PRO_CACHE.get(key, 0)
    return time.time() < exp


def _set_cached(gw: int, phone_254: Optional[str] = None, ref_id: Optional[str] = None):
    if phone_254:
        VERIFIED_PRO_CACHE[_cache_key(gw, phone_254=phone_254)] = time.time() + (7 * 86400)
    if ref_id:
        VERIFIED_PRO_CACHE[_cache_key(gw, ref_id=ref_id)] = time.time() + (7 * 86400)


def verify_paystack_ref(ref_id: str, gw: int, expected_phone: Optional[str] = None) -> bool:
    parsed = _parse_ref(ref_id or "")
    if not parsed:
        return False
    ref_gw, ref_phone = parsed
    if ref_gw != gw:
        return False

    norm_expected = normalize_ke_phone(expected_phone or "") if expected_phone else ""
    if norm_expected and ref_phone != norm_expected:
        return False

    if _is_cached(gw, ref_id=ref_id):
        return True
    if PAYMENT_PROVIDER != "PAYSTACK" or not PAYSTACK_SECRET_KEY:
        return False
    try:
        resp = requests.get(
            f"https://api.paystack.co/transaction/verify/{ref_id}",
            headers={"Authorization": f"Bearer {PAYSTACK_SECRET_KEY}"},
            timeout=10,
        ).json()
        data = resp.get("data") or {}
        if resp.get("status") and _is_valid_paystack_tx(data, gw=gw, expected_phone_254=norm_expected or None):
            _set_cached(gw, phone_254=ref_phone, ref_id=ref_id)
            try:
                mark_payment_paid(ref_id)
            except Exception:
                pass
            return True
    except Exception as exc:
        logger.warning("Paystack verify error: %s", exc)
    return False


def verify_paystack_phone(phone_raw: Optional[str], gw: int) -> bool:
    phone_254 = normalize_ke_phone(phone_raw or "")
    if not phone_254:
        return False
    if _is_cached(gw, phone_254=phone_254):
        return True
    if PAYMENT_PROVIDER == "DEMO":
        return False
    if PAYMENT_PROVIDER != "PAYSTACK" or not PAYSTACK_SECRET_KEY:
        return False

    target_email = f"{phone_254}@chipped.co.ke"
    try:
        resp = requests.get(
            "https://api.paystack.co/transaction?status=success&perPage=100",
            headers={"Authorization": f"Bearer {PAYSTACK_SECRET_KEY}"},
            timeout=12,
        ).json()
        for tx in resp.get("data") or []:
            if not _is_valid_paystack_tx(tx, gw=gw, expected_phone_254=phone_254):
                continue
            cust_email = ((tx.get("customer") or {}).get("email") or "").strip().lower()
            meta_phone = normalize_ke_phone(str((tx.get("metadata") or {}).get("phone") or ""))
            parsed = _parse_ref(str(tx.get("reference") or ""))
            ref_phone = parsed[1] if parsed else ""
            if ref_phone == phone_254 or cust_email == target_email or meta_phone == phone_254:
                ref = str(tx.get("reference"))
                _set_cached(gw, phone_254=phone_254, ref_id=ref)
                try:
                    mark_payment_paid(ref)
                except Exception:
                    pass
                return True
    except Exception as exc:
        logger.warning("Paystack phone lookup error: %s", exc)
    return False


def has_pro_access(gw: int, ref_id: Optional[str] = None, phone: Optional[str] = None) -> bool:
    norm_phone = normalize_ke_phone(phone or "") if phone else ""
    clean_ref = (ref_id or "").strip()

    if clean_ref:
        parsed = _parse_ref(clean_ref)
        if not parsed or parsed[0] != gw:
            clean_ref = ""
        elif norm_phone and parsed[1] != norm_phone:
            clean_ref = ""

    if clean_ref:
        if verify_paystack_ref(clean_ref, gw, expected_phone=norm_phone or None):
            return True
        if PAYMENT_PROVIDER == "DEMO":
            try:
                if check_access(None, clean_ref, gw):
                    return True
            except Exception:
                pass

    if norm_phone and verify_paystack_phone(norm_phone, gw):
        return True

    return False


def _select_xi(squad: list):
    """Pick the best valid XI (and bench order) from a 15-man squad."""
    gks = sorted([p for p in squad if p["pos"] == "GKP"], key=lambda x: x["xpts"], reverse=True)
    out = sorted([p for p in squad if p["pos"] != "GKP"], key=lambda x: x["xpts"], reverse=True)
    mins = {"DEF": 3, "MID": 2, "FWD": 1}
    maxs = {"DEF": 5, "MID": 5, "FWD": 3}
    xi = [gks[0]]
    chosen = {gks[0]["id"]}
    counts = {"DEF": 0, "MID": 0, "FWD": 0}
    for pos, m in mins.items():
        for p in [o for o in out if o["pos"] == pos][:m]:
            xi.append(p)
            chosen.add(p["id"])
            counts[pos] += 1
    for p in out:
        if len(xi) >= 11:
            break
        if p["id"] not in chosen and counts[p["pos"]] < maxs[p["pos"]]:
            xi.append(p)
            chosen.add(p["id"])
            counts[p["pos"]] += 1
    bench = gks[1:2] + [p for p in out if p["id"] not in chosen]
    return xi, bench, f"{counts['DEF']}-{counts['MID']}-{counts['FWD']}"


def build_best_squad(players: list, budget: float = 100.0) -> Optional[dict]:
    """Highest total-xPts 15-man squad under budget: 2 GKP / 5 DEF / 5 MID / 3 FWD, max 3 per club.

    Lagrangian search on price, then single-swap polishing. Players under 75% chance of playing are excluded.
    """
    need = {"GKP": 2, "DEF": 5, "MID": 5, "FWD": 3}
    pool = [p for p in players if p["chance"] >= 75 and p["price"] > 0]

    def pick(lam: float):
        left = dict(need)
        clubs = defaultdict(int)
        squad = []
        for p in sorted(pool, key=lambda q: q["xpts"] - lam * q["price"], reverse=True):
            if left[p["pos"]] > 0 and clubs[p["team_id"]] < 3:
                squad.append(p)
                left[p["pos"]] -= 1
                clubs[p["team_id"]] += 1
        return squad if len(squad) == 15 else None

    def cost(sq):
        return round(sum(p["price"] for p in sq), 1)

    def total(sq):
        return sum(p["xpts"] for p in sq)

    best = None
    lo, hi = 0.0, 3.0
    if pick(hi) is None:
        return None
    for _ in range(30):
        mid = (lo + hi) / 2
        sq = pick(mid)
        if sq and cost(sq) <= budget:
            hi = mid
            if best is None or total(sq) > total(best):
                best = sq
        else:
            lo = mid
    sq = pick(hi)
    if sq and cost(sq) <= budget and (best is None or total(sq) > total(best)):
        best = sq
    if best is None:
        return None

    best = list(best)
    for _ in range(40):
        ids = {p["id"] for p in best}
        clubs = defaultdict(int)
        for p in best:
            clubs[p["team_id"]] += 1
        spent = cost(best)
        top = None
        for out_p in best:
            for cand in pool:
                if cand["pos"] != out_p["pos"] or cand["id"] in ids:
                    continue
                if cand["team_id"] != out_p["team_id"] and clubs[cand["team_id"]] >= 3:
                    continue
                if round(spent - out_p["price"] + cand["price"], 1) > budget:
                    continue
                gain = cand["xpts"] - out_p["xpts"]
                if gain > 1e-9 and (top is None or gain > top[0]):
                    top = (gain, out_p, cand)
        if not top:
            break
        best[best.index(top[1])] = top[2]

    xi, bench, formation = _select_xi(best)
    ranked = sorted(xi, key=lambda x: x["xpts"], reverse=True)
    cap, vice = ranked[0], ranked[1]
    xi_xpts = round(sum(p["xpts"] * (2 if p["id"] == cap["id"] else 1) for p in xi), 1)
    return {
        "squad": best,
        "xi": xi,
        "bench": bench,
        "formation": formation,
        "captain_id": cap["id"],
        "vice_id": vice["id"],
        "xi_xpts": xi_xpts,
        "squad_xpts": round(xi_xpts + sum(p["xpts"] for p in bench), 1),
        "cost": cost(best),
        "budget": budget,
    }


def _squad_view(sd: dict, is_pro: bool) -> dict:
    order = {"GKP": 0, "DEF": 1, "MID": 2, "FWD": 3}
    xi = sorted(sd["xi"], key=lambda p: (order[p["pos"]], -p["xpts"]))

    def full(p):
        return {"id": p["id"], "name": p["name"], "team": p["team"], "pos": p["pos"], "price": p["price"],
                "xpts": p["xpts"], "opp": p["opp"], "fdr": p["fdr"], "locked": False}

    def masked(p, i):
        return {"id": -(i + 1), "name": "PRO PICK", "team": "•••", "pos": p["pos"], "price": p["price"],
                "xpts": p["xpts"], "opp": "Unlock Pro", "fdr": p["fdr"], "locked": True}

    if is_pro:
        xi_v = [full(p) for p in xi]
        bench_v = [full(p) for p in sd["bench"]]
    else:
        xi_v = [full(p) if i < 2 else masked(p, i) for i, p in enumerate(xi)]
        bench_v = [masked(p, 100 + i) for i, p in enumerate(sd["bench"])]
    return {"xi": xi_v, "bench": bench_v, "formation": sd["formation"], "cost": sd["cost"],
            "budget": sd["budget"], "xi_xpts": sd["xi_xpts"], "squad_xpts": sd["squad_xpts"]}


def build_best_xi(players: list) -> dict:
    quotas = {"GKP": 1, "DEF": 4, "MID": 4, "FWD": 2}
    xi = []
    used_teams = {}
    for pos, count in quotas.items():
        picked = 0
        for p in players:
            if p["pos"] != pos or p["chance"] < 50:
                continue
            if used_teams.get(p["team_id"], 0) >= 3:
                continue
            xi.append(p)
            used_teams[p["team_id"]] = used_teams.get(p["team_id"], 0) + 1
            picked += 1
            if picked >= count:
                break
    xi_sorted = sorted(xi, key=lambda x: x["xpts"], reverse=True)
    cap_id = xi_sorted[0]["id"] if xi_sorted else None
    vice_id = xi_sorted[1]["id"] if len(xi_sorted) > 1 else None
    total_xpts = round(sum(p["xpts"] * (2 if p["id"] == cap_id else 1) for p in xi), 1)
    return {"xi": xi, "captain_id": cap_id, "vice_id": vice_id, "total_xpts": total_xpts}


def evaluate_chip_strategy(
    gw: int,
    starters: list,
    bench: list,
    best_cap: Optional[dict],
    squad_rating: int,
    chips_used_raw: list,
) -> dict:
    """Evaluates available FPL chips (GW1-19 & GW20-38 halves) against live squad data."""
    chip_labels = {
        "wildcard": "Wildcard",
        "freehit": "Free Hit",
        "3xc": "Triple Captain",
        "bboost": "Bench Boost",
    }
    half_start = 1 if gw <= 19 else 20
    half_end = 19 if gw <= 19 else 38

    used_in_half = {}
    for item in chips_used_raw or []:
        ev = int(item.get("event") or 0)
        name = str(item.get("name") or "").lower()
        if half_start <= ev <= half_end and name in chip_labels:
            used_in_half[name] = ev

    available = [label for key, label in chip_labels.items() if key not in used_in_half]
    used_list = [f"{chip_labels[k]} (GW{v})" for k, v in used_in_half.items()]

    flagged_starters = sum(1 for s in starters if s["chance"] < 75)
    blank_starters = sum(1 for s in starters if s.get("fixture_count", 1) == 0)
    dgw_starters = sum(1 for s in starters if s.get("fixture_count", 1) >= 2)
    bench_xpts = round(sum(b["xpts"] for b in bench), 1)
    bench_all_fit = len(bench) == 4 and all(b["chance"] >= 75 and b.get("fixture_count", 1) >= 1 for b in bench)
    bench_dgw = sum(1 for b in bench if b.get("fixture_count", 1) >= 2)

    recommended = "Save Chips"
    reason = "Squad is healthy with standard single fixtures. Hold your chips for a Double/Blank Gameweek swing."

    if "wildcard" not in used_in_half and (flagged_starters >= 3 or squad_rating < 72):
        recommended = "Play Wildcard"
        reason = (
            f"{flagged_starters} flagged starters and {squad_rating}% squad rating — "
            "restructure your 15-man squad cleanly without taking point hits."
        )
    elif "freehit" not in used_in_half and (blank_starters >= 3 or (flagged_starters >= 3 and squad_rating >= 75)):
        recommended = "Play Free Hit"
        reason = (
            f"{blank_starters} blanking / {flagged_starters} flagged starters detected for GW{gw} — "
            "field an optimal one-week XI without breaking your long-term squad."
        )
    elif "bboost" not in used_in_half and bench_all_fit and (bench_xpts >= 16.0 or bench_dgw >= 2):
        recommended = "Play Bench Boost"
        reason = (
            f"All 4 bench players are fit and project {bench_xpts} xPts combined "
            f"({bench_dgw} with Double Gameweeks) — ideal week to cash in bench points."
        )
    elif (
        "3xc" not in used_in_half
        and best_cap
        and (
            best_cap.get("fixture_count", 1) >= 2
            or (best_cap["xpts"] >= 8.5 and best_cap["fdr"] <= 2 and "(H)" in best_cap["opp"])
        )
    ):
        recommended = "Play Triple Captain"
        reason = (
            f"{best_cap['name']} projects {best_cap['xpts']} xPts ({best_cap['opp']}, FDR {best_cap['fdr']}) — "
            "prime 3× captaincy upside."
        )
    elif gw in (18, 19) and available:
        recommended = f"Use {', '.join(available[:2])} Before GW19"
        reason = (
            f"First-half chips expire at the GW19 deadline! You still have {', '.join(available)} unused."
        )
    elif dgw_starters >= 3 and ("bboost" not in used_in_half or "3xc" not in used_in_half):
        recommended = "Prep Bench Boost / Triple Captain"
        reason = f"You already have {dgw_starters} Double Gameweek starters — maximize your DGW upside."

    return {
        "recommended_chip": recommended,
        "chip_advice": reason,
        "available_chips": available,
        "used_chips": used_list,
        "bench_xpts": bench_xpts,
    }


@app.get("/robots.txt", response_class=PlainTextResponse, include_in_schema=False)
def robots_txt():
    return (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /api/\n"
        "Sitemap: https://chipped.co.ke/sitemap.xml\n"
    )


@app.get("/sitemap.xml", include_in_schema=False)
def sitemap_xml():
    xml = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url>
    <loc>https://chipped.co.ke/</loc>
    <changefreq>daily</changefreq>
    <priority>1.0</priority>
  </url>
</urlset>"""
    return Response(content=xml, media_type="application/xml")


@app.get("/api/dashboard")
def api_dashboard(ref_id: Optional[str] = None, phone: Optional[str] = None):
    sync_fpl_data()
    gw = STATE["next_gw"]
    norm_phone = normalize_ke_phone(phone or "")
    is_pro = has_pro_access(gw, ref_id=ref_id, phone=norm_phone)

    players = STATE["players"]
    best = build_best_xi(players)
    injuries = [p for p in players if p["chance"] < 100 and p["selected_by"] >= 3.0][:12]

    differentials_pool = [
        p for p in players if p["selected_by"] < 8.0 and p["chance"] >= 75 and p["xpts"] > 0
    ]
    differentials = (
        differentials_pool[:8]
        if is_pro
        else [
            {
                "name": p["name"] if idx < 2 else "PRO GEM",
                "team": p["team"] if idx < 2 else "•••",
                "opp": p["opp"] if idx < 2 else "Unlock Pro",
                "selected_by": p["selected_by"],
                "xpts": p["xpts"],
                "locked": idx >= 2,
            }
            for idx, p in enumerate(differentials_pool[:6])
        ]
    )

    value_picks = sorted(
        [p for p in players if p["chance"] >= 75 and p["price"] > 0],
        key=lambda x: x["value_ratio"],
        reverse=True,
    )[:8]

    trending_in = sorted(players, key=lambda x: x["transfers_in"], reverse=True)[:6]
    trending_out = sorted(players, key=lambda x: x["transfers_out"], reverse=True)[:6]

    def _pw(p):
        return {
            "name": p["name"], "team": p["team"], "price": p["price"],
            "selected_by": p["selected_by"], "pressure": p["price_pressure"],
        }

    risers = sorted([p for p in players if p["price_pressure"] > 0 and p["selected_by"] >= 0.5],
                    key=lambda x: x["price_pressure"], reverse=True)[:8]
    fallers = sorted([p for p in players if p["price_pressure"] < 0 and p["selected_by"] >= 0.5],
                     key=lambda x: x["price_pressure"])[:8]
    price_watch = [_pw(p) for p in risers + fallers]

    cap_pool = [p for p in players if p["chance"] >= 75 and p["fixture_count"] > 0][:8]
    captain_options = (
        [
            {"name": p["name"], "team": p["team"], "opp": p["opp"], "fdr": p["fdr"],
             "xpts": p["xpts"], "next5": next5_for(p["team_id"]), "locked": False}
            for p in cap_pool
        ]
        if is_pro
        else [
            {"name": "PRO PICK", "team": "•••", "opp": "Unlock Pro", "fdr": 3,
             "xpts": p["xpts"], "next5": [], "locked": True}
            for p in cap_pool[:3]
        ]
    )

    price_movers = [p for p in players if p["price_delta"] != 0]
    price_movers.sort(key=lambda x: abs(x["price_delta"]), reverse=True)

    fixtures_view = []
    for fx in STATE["fixtures"]:
        h = STATE["teams"].get(fx.get("team_h"), {})
        a = STATE["teams"].get(fx.get("team_a"), {})
        if h and a:
            fixtures_view.append(
                {
                    "home": h["short"],
                    "home_name": h["name"],
                    "away": a["short"],
                    "away_name": a["name"],
                    "home_fdr": fx.get("team_h_difficulty", 3),
                    "away_fdr": fx.get("team_a_difficulty", 3),
                    "kickoff": fx.get("kickoff_time", ""),
                }
            )

    public_top = players[:8]
    pro_xi = (
        best["xi"]
        if is_pro
        else [
            {
                "id": -(idx + 1),
                "name": p["name"] if idx < 2 else "PRO PICK",
                "team": p["team"] if idx < 2 else "•••",
                "pos": p["pos"],
                "price": p["price"],
                "xpts": p["xpts"],
                "opp": p["opp"] if idx < 2 else "Unlock Pro",
                "fdr": p["fdr"],
                "locked": idx >= 2,
            }
            for idx, p in enumerate(best["xi"])
        ]
    )

    squad_data = STATE.get("squad")
    squad_view = None
    if squad_data:
        squad_view = _squad_view(squad_data, is_pro)
        pro_xi = squad_view["xi"]
        best = {
            "xi": squad_data["xi"],
            "captain_id": squad_data["captain_id"],
            "vice_id": squad_data["vice_id"],
            "total_xpts": squad_data["xi_xpts"],
        }

    strong_up = sum(1 for p in players if p["price_pressure"] >= 60 and p["selected_by"] >= 0.5)
    strong_down = sum(1 for p in players if p["price_pressure"] <= -60 and p["selected_by"] >= 0.5)
    brief = [f"GW{gw}:"]
    if is_pro and captain_options and not captain_options[0]["locked"]:
        c0 = captain_options[0]
        brief.append(f"{c0['name']} leads our captain list at {c0['xpts'] * 2:.1f} points with the armband ({c0['opp']}).")
    elif players:
        brief.append(f"{players[0]['name']} tops our xPts table at {players[0]['xpts']} ({players[0]['opp']}).")
    brief.append(
        f"{strong_up} players face strong rise pressure and {strong_down} strong fall pressure, so check Price Watch before you lock your team."
    )
    if value_picks:
        v0 = value_picks[0]
        brief.append(f"Best value right now: {v0['name']} at £{v0['price']:.1f}m ({v0['xpts']} xPts).")

    return {
        "briefing": " ".join(brief),
        "squad": squad_view,
        "gw": gw,
        "deadline_time": STATE["deadline_time"],
        "price_kes": UNLOCK_PRICE_KES,
        "payment_provider": PAYMENT_PROVIDER,
        "is_pro": is_pro,
        "active_phone": norm_phone,
        "public_top": public_top,
        "best_xi": {
            "xi": pro_xi,
            "captain_id": best["captain_id"] if is_pro else None,
            "vice_id": best["vice_id"] if is_pro else None,
            "total_xpts": best["total_xpts"],
        },
        "differentials": differentials,
        "value_picks": value_picks,
        "trending_in": trending_in,
        "trending_out": trending_out,
        "price_watch": price_watch,
        "captain_options": captain_options,
        "price_movers": price_movers[:8],
        "fixtures": fixtures_view,
        "injuries": injuries,
        "support": {
            "whatsapp": SUPPORT_WHATSAPP,
            "email": SUPPORT_EMAIL,
            "x_url": SOCIAL_X_URL,
        },
    }


@app.get("/api/my-team/{team_id}")
def api_my_team(
    request: Request,
    team_id: int = Path(..., ge=1, le=25_000_000),
    ref_id: Optional[str] = None,
    phone: Optional[str] = None,
):
    client_ip = _get_client_ip(request)
    if not _allow_rate(f"myteam:ip:{client_ip}", limit=25, window_sec=300):
        return {"ok": False, "error": "Too many requests. Please wait a few minutes."}

    sync_fpl_data()
    gw = STATE["next_gw"]
    if not has_pro_access(gw, ref_id=ref_id, phone=phone):
        return {
            "ok": False,
            "locked": True,
            "error": f"Unlock Pro (KES {UNLOCK_PRICE_KES}) or enter your paid phone number to rate your squad.",
        }

    try:
        entry_resp = requests.get(f"https://fantasy.premierleague.com/api/entry/{team_id}/", timeout=12)
        if entry_resp.status_code != 200:
            return {"ok": False, "error": f"FPL Team #{team_id} was not found."}
        entry = entry_resp.json()

        current_ev = entry.get("current_event") or max(1, gw - 1)
        picks_resp = requests.get(
            f"https://fantasy.premierleague.com/api/entry/{team_id}/event/{current_ev}/picks/",
            timeout=12,
        )
        if picks_resp.status_code != 200:
            return {"ok": False, "error": f"Could not load picks for FPL Team #{team_id}."}
        picks_data = picks_resp.json()

        chips_used_raw = []
        try:
            hist_resp = requests.get(
                f"https://fantasy.premierleague.com/api/entry/{team_id}/history/",
                timeout=10,
            )
            if hist_resp.status_code == 200:
                chips_used_raw = hist_resp.json().get("chips", [])
        except Exception:
            pass

        player_map = {p["id"]: p for p in STATE["players"]}
        squad = []
        for pk in picks_data.get("picks", []):
            pl = player_map.get(pk["element"])
            if pl:
                squad.append(
                    {
                        **pl,
                        "position_slot": pk.get("position", 15),
                        "multiplier": pk["multiplier"],
                        "is_captain": pk["is_captain"],
                    }
                )

        # Preserve official starting XI (slots 1..11) and bench (slots 12..15) for accurate Bench Boost analysis
        ordered_picks = sorted(squad, key=lambda x: x["position_slot"])
        starters = ordered_picks[:11] if len(ordered_picks) >= 11 else sorted(squad, key=lambda x: x["xpts"], reverse=True)[:11]
        bench = ordered_picks[11:15] if len(ordered_picks) >= 15 else []

        best_cap = max(starters, key=lambda x: x["xpts"]) if starters else None
        squad_xpts = round(
            sum(p["xpts"] * (2 if best_cap and p["id"] == best_cap["id"] else 1) for p in starters),
            1,
        )
        optimal_xpts = build_best_xi(STATE["players"])["total_xpts"] or 1.0
        squad_rating = min(100, max(10, round((squad_xpts / optimal_xpts) * 100)))

        weakest = sorted(starters, key=lambda x: x["xpts"])[0] if starters else None
        bank = round((picks_data.get("entry_history", {}).get("bank", 0)) / 10.0, 1)
        upgrade = None
        if weakest:
            squad_ids = {s["id"] for s in squad}
            max_budget = round(weakest["price"] + bank, 1)
            candidates = [
                p
                for p in STATE["players"]
                if p["pos"] == weakest["pos"]
                and p["id"] not in squad_ids
                and p["price"] <= max_budget
                and p["chance"] >= 75
            ]
            if candidates:
                upgrade = candidates[0]

        chip_eval = evaluate_chip_strategy(
            gw=gw,
            starters=starters,
            bench=bench,
            best_cap=best_cap,
            squad_rating=squad_rating,
            chips_used_raw=chips_used_raw,
        )

        return {
            "ok": True,
            "manager": f"{entry.get('player_first_name', '')} {entry.get('player_last_name', '')}".strip(),
            "team_name": entry.get("name", f"Team #{team_id}"),
            "overall_rank": entry.get("summary_overall_rank"),
            "bank": bank,
            "squad_xpts": squad_xpts,
            "optimal_xpts": optimal_xpts,
            "squad_rating": squad_rating,
            "squad": squad,
            "recommended_captain": best_cap,
            "transfer_out": weakest,
            "transfer_in": upgrade,
            "recommended_chip": chip_eval["recommended_chip"],
            "chip_advice": chip_eval["chip_advice"],
            "available_chips": chip_eval["available_chips"],
            "used_chips": chip_eval["used_chips"],
            "bench_xpts": chip_eval["bench_xpts"],
        }
    except Exception as exc:
        logger.warning("My team fetch error for %s: %s", team_id, exc)
        return {"ok": False, "error": f"Could not load FPL Team #{team_id}. Please try again shortly."}


@app.post("/api/pay/stk-push")
def api_stk_push(req: StkRequest, request: Request):
    phone_254 = normalize_ke_phone(req.phone)
    if not phone_254:
        return {"ok": False, "error": "Enter a valid Kenyan M-Pesa number (07... or 2547...)."}

    client_ip = _get_client_ip(request)
    if not _allow_rate(f"stk:ip:{client_ip}", limit=4, window_sec=600):
        return {"ok": False, "error": "Too many payment requests. Please wait a few minutes."}

    now = time.time()
    last_sent = _PHONE_COOLDOWN.get(phone_254, 0.0)
    if now - last_sent < 45:
        wait_sec = int(45 - (now - last_sent))
        return {"ok": False, "error": f"Please wait {wait_sec}s before requesting another M-Pesa prompt."}
    _PHONE_COOLDOWN[phone_254] = now

    gw = STATE["next_gw"]
    ref_id = f"CHIP_{gw}_{phone_254}_{int(now)}"

    if PAYMENT_PROVIDER == "DEMO":
        _set_cached(gw, phone_254=phone_254, ref_id=ref_id)
        try:
            record_payment(ref_id, 0, phone_254, gw, UNLOCK_PRICE_KES)
            mark_payment_paid(ref_id)
        except Exception:
            pass
        return {
            "ok": True,
            "mode": "DEMO",
            "ref_id": ref_id,
            "phone": phone_254,
            "paid": True,
            "message": f"Demo mode: Pro unlocked for GW{gw} using +{phone_254}!",
        }

    if PAYMENT_PROVIDER == "PAYSTACK":
        if not PAYSTACK_SECRET_KEY:
            return {"ok": False, "error": "Payment configuration missing on the server."}
        try:
            res = requests.post(
                "https://api.paystack.co/charge",
                headers={
                    "Authorization": f"Bearer {PAYSTACK_SECRET_KEY}",
                    "Content-Type": "application/json",
                },
                json={
                    "email": f"{phone_254}@chipped.co.ke",
                    "amount": int(UNLOCK_PRICE_KES) * 100,
                    "currency": "KES",
                    "reference": ref_id,
                    "metadata": {"phone": phone_254, "gw": gw},
                    "mobile_money": {
                        "phone": f"+{phone_254}",
                        "provider": "mpesa",
                    },
                },
                timeout=20,
            ).json()

            if res.get("status"):
                try:
                    record_payment(ref_id, 0, phone_254, gw, UNLOCK_PRICE_KES)
                except Exception:
                    pass
                return {
                    "ok": True,
                    "mode": "PAYSTACK",
                    "ref_id": ref_id,
                    "phone": phone_254,
                    "paid": False,
                    "message": res.get("data", {}).get(
                        "display_text", f"Payment prompt sent to +{phone_254}. Enter your PIN to unlock Pro."
                    ),
                }
            return {"ok": False, "error": res.get("message", "Payment request failed. Please try again.")}
        except Exception as exc:
            logger.warning("Paystack STK error: %s", exc)
            return {"ok": False, "error": "Payment service temporarily unavailable. Please try again."}

    return {"ok": False, "error": "Unsupported payment provider configured."}


@app.post("/api/pay/restore-phone")
def api_restore_phone(req: RestorePhoneRequest, request: Request):
    phone_254 = normalize_ke_phone(req.phone)
    if not phone_254:
        return {"ok": False, "paid": False, "error": "Enter a valid Kenyan phone number (07... or 2547...)."}

    client_ip = _get_client_ip(request)
    if not _allow_rate(f"restore:ip:{client_ip}", limit=12, window_sec=300):
        return {"ok": False, "paid": False, "error": "Too many restore checks. Please wait a few minutes."}

    gw = STATE["next_gw"]
    paid = verify_paystack_phone(phone_254, gw)
    if paid:
        return {
            "ok": True,
            "paid": True,
            "phone": phone_254,
            "message": f"Verified paid Pro access for +{phone_254} (GW{gw}).",
        }
    return {
        "ok": False,
        "paid": False,
        "error": f"No successful KES {UNLOCK_PRICE_KES} GW{gw} payment found for +{phone_254}.",
    }


@app.post("/api/payments/stk-callback")
async def payment_webhook_callback(
    request: Request,
    x_paystack_signature: Optional[str] = Header(default=None),
):
    raw_body = await request.body()

    if PAYMENT_PROVIDER == "PAYSTACK":
        if not PAYSTACK_SECRET_KEY or not x_paystack_signature:
            raise HTTPException(status_code=401, detail="Unauthorized webhook")
        expected_sig = hmac.new(
            PAYSTACK_SECRET_KEY.encode("utf-8"),
            raw_body,
            hashlib.sha512,
        ).hexdigest()
        if not hmac.compare_digest(expected_sig, x_paystack_signature):
            raise HTTPException(status_code=401, detail="Invalid signature")

    try:
        payload = json.loads(raw_body.decode("utf-8") or "{}")
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    if payload.get("event") == "charge.success":
        data = payload.get("data") or {}
        ps_ref = str(data.get("reference") or "")
        gw = STATE["next_gw"]
        if _is_valid_paystack_tx(data, gw=gw):
            parsed = _parse_ref(ps_ref)
            if parsed:
                _set_cached(gw, phone_254=parsed[1], ref_id=ps_ref)
            try:
                mark_payment_paid(ps_ref)
            except Exception:
                pass
    return {"status": "ok"}


@app.get("/api/pay/status/{ref_id}")
def api_pay_status(ref_id: str, phone: Optional[str] = None):
    gw = STATE["next_gw"]
    if not _parse_ref(ref_id):
        return {"paid": False}
    paid = has_pro_access(gw, ref_id=ref_id, phone=phone)
    return {"paid": paid}


@app.get("/api/players")
def api_players(ref_id: Optional[str] = None, phone: Optional[str] = None):
    sync_fpl_data()
    gw = STATE["next_gw"]
    is_pro = has_pro_access(gw, ref_id=ref_id, phone=normalize_ke_phone(phone or ""))
    rows = []
    for rank, p in enumerate(STATE["players"]):
        visible = is_pro or rank < 15
        rows.append({
            "id": p["id"], "name": p["name"], "team_id": p["team_id"], "team": p["team"], "pos": p["pos"],
            "price": p["price"], "selected_by": p["selected_by"], "form": p["form"], "ep_next": p["ep_next"],
            "chance": p["chance"], "opp": p["opp"], "fdr": p["fdr"], "fixture_count": p["fixture_count"],
            "news": p["news"], "price_pressure": p["price_pressure"], "net_transfers": p["net_transfers"],
            "xpts": p["xpts"] if visible else None,
            "value_ratio": p["value_ratio"] if visible else None,
        })
    if not is_pro:
        rows.sort(key=lambda r: r["id"])  # do not leak the xPts ranking through ordering
    return {
        "ok": True, "gw": gw, "is_pro": is_pro, "free_rows": 15, "players": rows,
        "teams": sorted(
            [{"id": t["id"], "short": t["short"], "name": t["name"]} for t in STATE["teams"].values()],
            key=lambda t: t["name"],
        ),
        "fixtures": {str(tid): fx for tid, fx in STATE["upcoming"].items()},
    }


@app.get("/health")
def health():
    return {"ok": True, "gw": STATE["next_gw"], "players": len(STATE["players"])}


@app.get("/api/accuracy")
def api_accuracy():
    rows = recent_captain_log(12)
    settled = [r for r in rows if r["actual_points"] is not None]
    n = len(settled)
    return {
        "ok": True,
        "rows": rows,
        "settled": n,
        "avg_actual": round(sum(r["actual_points"] for r in settled) / n, 1) if n else None,
        "avg_predicted": round(sum(r["predicted_xpts"] for r in settled) / n, 1) if n else None,
        "hits": sum(1 for r in settled if r["actual_points"] >= 6),
        "hit_threshold": 6,
    }


HTML_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
<meta name="theme-color" content="#37003c" />
<title>Chipped — FPL xPts, Optimal Squad &amp; Rate My Team</title>
<meta name="description" content="Mathematically optimal FPL Best XI, expected points (xPts), low-ownership differentials, and Rate My Team advisor for Kenya. Unlock Pro with M-Pesa." />
<meta name="robots" content="index, follow" />
<link rel="canonical" href="https://chipped.co.ke/" />
<meta property="og:title" content="Chipped — FPL xPts, Optimal Squad &amp; Rate My Team" />
<meta property="og:description" content="Mathematically optimal FPL Best XI, expected points (xPts), low-ownership differentials, and Rate My Team advisor for Kenya." />
<meta property="og:type" content="website" />
<meta property="og:url" content="https://chipped.co.ke/" />
<style>
  :root {
    --fpl-purple: #37003c;
    --fpl-purple-dark: #210025;
    --fpl-purple-deep: #130016;
    --surface: rgba(42, 6, 47, 0.88);
    --surface-solid: #29052e;
    --surface-elevated: #36083d;
    --fpl-mint: #00ff87;
    --fpl-mint-dim: rgba(0, 255, 135, 0.14);
    --fpl-cyan: #04f5ff;
    --fpl-amber: #ffbe0b;
    --fpl-pink: #ff2882;
    --text: #ffffff;
    --muted: #cfb3d8;
    --muted-soft: #9e7fa8;
    --border: rgba(255, 255, 255, 0.12);
    --border-mint: rgba(0, 255, 135, 0.45);
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  html, body {
    max-width: 100%;
    overflow-x: clip;
  }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
    background:
      radial-gradient(900px 420px at 50% -120px, rgba(0, 255, 135, 0.18), transparent 65%),
      radial-gradient(700px 380px at 90% 10%, rgba(4, 245, 255, 0.12), transparent 60%),
      linear-gradient(180deg, var(--fpl-purple) 0%, var(--fpl-purple-dark) 42%, var(--fpl-purple-deep) 100%);
    color: var(--text);
    min-height: 100vh;
    line-height: 1.5;
    -webkit-font-smoothing: antialiased;
  }
  .num { font-variant-numeric: tabular-nums; }
  .container { max-width: 1080px; margin: 0 auto; padding: 0 20px 80px; }

  .topbar {
    position: sticky; top: 0; z-index: 40;
    backdrop-filter: blur(16px);
    background: rgba(22, 1, 25, 0.86);
    border-bottom: 1px solid rgba(0, 255, 135, 0.32);
  }
  .topbar-inner {
    max-width: 1080px; margin: 0 auto; padding: 12px 20px;
    display: flex; align-items: center; justify-content: space-between; gap: 12px;
  }
  .brand { display: flex; align-items: center; gap: 10px; font-weight: 900; font-size: 1.18rem; letter-spacing: -0.02em; }
  .brand-badge {
    width: 32px; height: 32px; border-radius: 8px;
    background: linear-gradient(135deg, var(--fpl-mint), var(--fpl-cyan));
    color: var(--fpl-purple-deep); font-weight: 900; display: grid; place-items: center;
  }
  .brand-tag {
    font-size: 0.68rem; font-weight: 800; color: var(--fpl-purple-deep);
    background: var(--fpl-mint); padding: 2px 7px; border-radius: 4px; letter-spacing: 0.04em;
  }
  .nav-links { display: flex; align-items: center; gap: 6px; }
  @media (max-width: 720px) { .nav-links { display: none; } }
  .nav-link {
    background: transparent; border: none; color: var(--muted); font-weight: 700; font-size: 0.86rem;
    padding: 7px 12px; border-radius: 6px; cursor: pointer; transition: 0.15s;
  }
  .nav-link:hover, .nav-link.active { color: var(--text); background: rgba(255, 255, 255, 0.08); }
  .nav-actions { display: flex; align-items: center; gap: 8px; }

  .btn {
    border: 1px solid var(--border); background: var(--surface-solid); color: var(--text);
    padding: 9px 15px; border-radius: 8px; font-weight: 700; font-size: 0.86rem;
    cursor: pointer; transition: all 0.15s ease; display: inline-flex; align-items: center; gap: 7px;
  }
  .btn:hover { background: var(--surface-elevated); border-color: var(--fpl-cyan); }
  .btn-primary {
    background: var(--fpl-mint); color: var(--fpl-purple-deep); border: none; font-weight: 900;
    box-shadow: 0 6px 22px rgba(0, 255, 135, 0.25);
  }
  .btn-primary:hover { background: var(--fpl-cyan); transform: translateY(-1px); }
  .btn-ghost { background: transparent; border-color: rgba(255, 255, 255, 0.2); }

  .hero {
    text-align: center;
    padding: 38px 16px 26px;
    max-width: 760px;
    margin: 0 auto;
  }
  .hero-badge {
    display: inline-flex; align-items: center; gap: 8px;
    padding: 5px 12px; border-radius: 999px;
    background: rgba(0, 255, 135, 0.12); border: 1px solid var(--border-mint);
    color: var(--fpl-mint); font-size: 0.76rem; font-weight: 800; letter-spacing: 0.04em;
    margin-bottom: 14px;
  }
  .hero h1 {
    font-size: clamp(1.85rem, 4vw, 2.75rem);
    font-weight: 900;
    line-height: 1.12;
    letter-spacing: -0.03em;
    margin-bottom: 14px;
  }
  .hero p {
    color: var(--muted);
    font-size: 1.02rem;
    max-width: 58ch;
    margin: 0 auto 20px;
  }
  .hero-actions { display: flex; justify-content: center; gap: 12px; flex-wrap: wrap; margin-bottom: 16px; }
  .trust-row {
    display: flex; justify-content: center; flex-wrap: wrap; gap: 16px;
    font-size: 0.78rem; color: var(--muted); font-weight: 600;
  }
  .trust-row span { display: inline-flex; align-items: center; gap: 5px; }
  .trust-row strong { color: var(--fpl-mint); }

  .ribbon {
    display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px;
    margin: 8px 0 26px;
  }
  @media (max-width: 760px) { .ribbon { grid-template-columns: repeat(2, 1fr); } }
  .metric-card {
    background: var(--surface); border: 1px solid var(--border); border-radius: 12px;
    padding: 14px 16px; text-align: left;
  }
  .metric-label { font-size: 0.71rem; text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted-soft); font-weight: 800; }
  .metric-val { font-size: 1.25rem; font-weight: 900; margin-top: 3px; color: var(--text); }
  .metric-val.mint { color: var(--fpl-mint); }

  .mobile-tabs {
    display: none; gap: 8px; overflow-x: auto; padding-bottom: 6px; margin-bottom: 18px;
  }
  @media (max-width: 720px) { .mobile-tabs { display: flex; } }
  .m-tab {
    padding: 8px 14px; border-radius: 999px; border: 1px solid var(--border);
    background: var(--surface-solid); color: var(--muted); font-weight: 800; font-size: 0.82rem;
    white-space: nowrap; cursor: pointer;
  }
  .m-tab.active { background: var(--fpl-mint); color: var(--fpl-purple-deep); border-color: var(--fpl-mint); }

  .view-section { display: none; }
  .view-section.active { display: block; }

  .sec-kicker {
    font-size: 0.72rem; font-weight: 900; letter-spacing: 0.1em; text-transform: uppercase;
    color: var(--fpl-mint); margin-bottom: 4px;
  }
  .sec-header {
    display: flex; justify-content: space-between; align-items: flex-end; flex-wrap: wrap;
    gap: 10px; margin-bottom: 14px;
  }
  .sec-header h2 { font-size: 1.28rem; font-weight: 900; letter-spacing: -0.02em; }
  .sec-sub { font-size: 0.85rem; color: var(--muted); }

  .optimize-grid { display: grid; grid-template-columns: 1.45fr 0.85fr; gap: 18px; margin-bottom: 30px; }
  .two-col { display: grid; grid-template-columns: 1fr 1fr; gap: 18px; margin-bottom: 28px; }
  .three-col { display: grid; grid-template-columns: repeat(3, 1fr); gap: 16px; margin-bottom: 30px; }
  @media (max-width: 880px) { .optimize-grid, .two-col, .three-col { grid-template-columns: 1fr; } }

  .card {
    background: var(--surface); border: 1px solid var(--border); border-radius: 14px; padding: 20px;
    box-shadow: 0 12px 30px rgba(0, 0, 0, 0.25);
  }
  .card-top { display: flex; justify-content: space-between; align-items: flex-start; gap: 10px; margin-bottom: 14px; }
  .card-title { font-size: 1.04rem; font-weight: 900; letter-spacing: -0.01em; }
  .card-desc { font-size: 0.8rem; color: var(--muted); margin-top: 2px; }
  .pill {
    font-size: 0.69rem; font-weight: 800; padding: 3px 9px; border-radius: 999px;
    background: rgba(4, 245, 255, 0.14); color: var(--fpl-cyan); text-transform: uppercase; white-space: nowrap;
  }
  .pill.pro { background: var(--fpl-mint-dim); color: var(--fpl-mint); border: 1px solid var(--border-mint); }
  .pill.used { background: rgba(255, 255, 255, 0.08); color: var(--muted-soft); border: 1px solid var(--border); }

  .guide-step {
    display: inline-flex; align-items: center; justify-content: center;
    width: 28px; height: 28px; border-radius: 8px;
    background: var(--fpl-mint-dim); border: 1px solid var(--border-mint);
    color: var(--fpl-mint); font-weight: 900; font-size: 0.82rem; margin-bottom: 10px;
  }
  .guide-list {
    list-style: none; margin-top: 10px; display: flex; flex-direction: column; gap: 7px;
    font-size: 0.84rem; color: var(--muted);
  }
  .guide-list li strong { color: var(--text); }

  .pitch-wrap {
    background:
      radial-gradient(circle at 50% 50%, rgba(0, 255, 135, 0.14), transparent 70%),
      linear-gradient(180deg, rgba(0, 155, 82, 0.34) 0%, rgba(0, 112, 58, 0.44) 50%, rgba(0, 155, 82, 0.34) 100%);
    border: 1.5px solid rgba(0, 255, 135, 0.42);
    border-radius: 12px;
    padding: 16px 12px;
    display: flex;
    flex-direction: column;
    gap: 12px;
  }
  .pitch-row {
    display: flex;
    justify-content: center;
    gap: 8px;
    flex-wrap: wrap;
  }
  .jersey-card {
    flex: 1 1 112px;
    max-width: 142px;
    background: rgba(21, 0, 24, 0.92);
    border: 1px solid rgba(255, 255, 255, 0.2);
    border-radius: 10px;
    padding: 9px 8px;
    text-align: center;
    position: relative;
    transition: transform 0.15s ease;
  }
  .jersey-card:hover { transform: translateY(-2px); border-color: var(--fpl-mint); }
  .jersey-card.locked { filter: blur(3.5px); user-select: none; opacity: 0.65; }
  .j-top { font-size: 0.66rem; font-weight: 800; color: var(--fpl-cyan); text-transform: uppercase; }
  .j-name { font-weight: 900; font-size: 0.88rem; margin: 3px 0; color: #ffffff; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .j-opp { font-size: 0.72rem; color: var(--muted); margin-bottom: 5px; }
  .j-xpts {
    display: inline-block; width: 100%; padding: 2px 6px; border-radius: 5px;
    background: rgba(0, 255, 135, 0.16); color: var(--fpl-mint); font-weight: 900; font-size: 0.75rem;
  }
  .cap-badge {
    position: absolute; top: -6px; right: -6px; width: 20px; height: 20px; border-radius: 50%;
    background: var(--fpl-amber); color: #150018; font-weight: 900; font-size: 0.68rem;
    display: grid; place-items: center; box-shadow: 0 2px 8px rgba(0,0,0,0.5);
  }

  .cap-list { display: flex; flex-direction: column; gap: 10px; }
  .cap-item {
    display: flex; justify-content: space-between; align-items: center; gap: 10px;
    padding: 11px 12px; border-radius: 10px;
    background: rgba(21, 0, 24, 0.65); border: 1px solid var(--border);
  }
  .cap-item.locked { filter: blur(3.5px); user-select: none; opacity: 0.65; }
  .cap-rank {
    width: 24px; height: 24px; border-radius: 6px; background: var(--fpl-mint-dim);
    color: var(--fpl-mint); font-weight: 900; font-size: 0.76rem; display: grid; place-items: center;
  }

  .table-wrap {
    width: 100%;
    overflow-x: auto;
    -webkit-overflow-scrolling: touch;
  }
  table { width: 100%; border-collapse: collapse; font-size: 0.85rem; }
  th { text-align: left; color: var(--muted-soft); font-size: 0.69rem; text-transform: uppercase; letter-spacing: 0.04em; padding: 8px 6px; border-bottom: 1px solid var(--border); white-space: nowrap; }
  td { padding: 9px 6px; border-bottom: 1px solid rgba(255, 255, 255, 0.07); }
  tr:last-child td { border-bottom: none; }
  tr.locked-row td { filter: blur(3.5px); user-select: none; opacity: 0.65; }

  .fdr { display: inline-block; min-width: 24px; text-align: center; padding: 2px 7px; border-radius: 4px; font-weight: 900; font-size: 0.74rem; }
  .fdr-1 { background: #00ff87; color: #150018; }
  .fdr-2 { background: #01b863; color: #ffffff; }
  .fdr-3 { background: #e7e7e7; color: #1e1e1e; }
  .fdr-4 { background: #ff005a; color: #ffffff; }
  .fdr-5 { background: #80072d; color: #ffffff; }

  .lock-banner {
    margin-top: 14px; padding: 14px 16px; border-radius: 10px;
    background: linear-gradient(135deg, rgba(0, 255, 135, 0.16), rgba(4, 245, 255, 0.10));
    border: 1px solid var(--border-mint);
    display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap;
  }

  .perks-list {
    list-style: none; margin: 12px 0 16px; padding: 12px; border-radius: 8px;
    background: rgba(21, 0, 24, 0.75); border: 1px solid var(--border);
    font-size: 0.83rem; color: var(--muted);
  }
  .perks-list li { margin-bottom: 6px; }
  .perks-list li:last-child { margin-bottom: 0; }

  .field { margin-bottom: 12px; }
  .field label { display: block; font-size: 0.8rem; color: var(--muted); margin-bottom: 4px; font-weight: 700; }
  .input {
    width: 100%; padding: 11px 13px; border-radius: 8px;
    background: var(--fpl-purple-deep); border: 1px solid var(--border); color: var(--text); font-size: 16px;
  }
  .input:focus { outline: none; border-color: var(--fpl-mint); }

  .chip-pills { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }

  .modal-backdrop {
    position: fixed; inset: 0; background: rgba(13, 0, 16, 0.84); backdrop-filter: blur(8px);
    display: none; place-items: center; padding: 16px; z-index: 60;
  }
  .modal-backdrop.open { display: grid; }
  .modal {
    width: 100%; max-width: 430px; background: var(--fpl-purple-dark);
    border: 1px solid var(--border-mint); border-radius: 14px; padding: 22px;
    box-shadow: 0 24px 60px rgba(0,0,0,0.65);
  }
  .msg { font-size: 0.84rem; margin-top: 10px; color: var(--fpl-mint); min-height: 20px; }
  .msg.err { color: #ff85a8; }

  footer {
    margin-top: 42px; padding-top: 20px; border-top: 1px solid var(--border);
    display: flex; justify-content: space-between; flex-wrap: wrap; gap: 10px;
    color: var(--muted); font-size: 0.82rem;
  }
  footer a { color: var(--fpl-mint); text-decoration: none; font-weight: 700; }

  @media (max-width: 600px) {
    .container { padding: 0 14px 64px; }
    .topbar-inner { padding: 10px 14px; gap: 8px; }
    .brand { font-size: 1.05rem; gap: 7px; }
    .brand-tag { display: none; }
    .btn { padding: 8px 11px; font-size: 0.8rem; }
    .hero { padding: 26px 8px 20px; }
    .hero h1 { font-size: 1.65rem; }
    .card { padding: 15px; }
    .table-wrap table { min-width: 410px; }
    .jersey-card {
      flex: 1 1 calc(50% - 8px);
      max-width: calc(50% - 4px);
      padding: 8px 6px;
    }
    .pitch-row:first-child .jersey-card {
      max-width: 180px;
    }
  }

  /* ---- Upgrade layer: loading states, mobile bottom nav, new sections ---- */
  .load-status { display: none; margin: 0 0 16px; padding: 12px 14px; border-radius: 10px; background: var(--fpl-mint-dim); border: 1px solid var(--border-mint); color: var(--text); font-size: 0.86rem; }
  .load-status.show { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
  .load-status.err { background: rgba(255, 40, 130, 0.12); border-color: rgba(255, 40, 130, 0.5); }
  .skel { display: block; height: 14px; border-radius: 6px; background: linear-gradient(90deg, rgba(255,255,255,0.06), rgba(255,255,255,0.16), rgba(255,255,255,0.06)); background-size: 200% 100%; animation: skel 1.3s linear infinite; }
  .skel-card { flex: 1 1 112px; max-width: 142px; height: 84px; border-radius: 10px; background: rgba(21, 0, 24, 0.7); border: 1px solid var(--border); }
  @keyframes skel { from { background-position: 200% 0; } to { background-position: -200% 0; } }

  .steps-row { display: grid; grid-template-columns: repeat(4, 1fr); gap: 14px; margin-bottom: 18px; }
  @media (max-width: 880px) { .steps-row { grid-template-columns: repeat(2, 1fr); } }
  @media (max-width: 520px) { .steps-row { grid-template-columns: 1fr; } }
  .step-card { background: var(--surface); border: 1px solid var(--border); border-radius: 12px; padding: 16px; }
  .step-card h3 { font-size: 0.96rem; font-weight: 900; margin: 8px 0 4px; }
  .step-card p { font-size: 0.82rem; color: var(--muted); }

  .faq { display: flex; flex-direction: column; gap: 8px; margin-bottom: 8px; }
  .faq details { background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 0 14px; }
  .faq summary { cursor: pointer; padding: 13px 0; font-weight: 800; font-size: 0.9rem; list-style: none; display: flex; justify-content: space-between; gap: 10px; }
  .faq summary::-webkit-details-marker { display: none; }
  .faq summary::after { content: "+"; color: var(--fpl-mint); font-weight: 900; }
  .faq details[open] summary::after { content: "–"; }
  .faq details p { font-size: 0.85rem; color: var(--muted); padding-bottom: 13px; }

  .outlook { display: flex; gap: 4px; flex-wrap: wrap; margin-top: 6px; }
  .fdr.sm { min-width: 0; font-size: 0.66rem; padding: 2px 5px; }
  .cap-main { flex: 1; min-width: 0; }
  .pressure { display: inline-flex; align-items: center; gap: 8px; }
  .pbar { width: 54px; height: 6px; border-radius: 999px; background: rgba(255,255,255,0.1); overflow: hidden; }
  .pbar i { display: block; height: 100%; border-radius: 999px; }
  .pill.rise { background: var(--fpl-mint-dim); color: var(--fpl-mint); border: 1px solid var(--border-mint); }
  .pill.fall { background: rgba(255, 40, 130, 0.14); color: var(--fpl-pink); border: 1px solid rgba(255, 40, 130, 0.45); }
  .acc-summary { display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; margin-bottom: 14px; }
  @media (max-width: 520px) { .acc-summary { grid-template-columns: 1fr; } }
  .note { font-size: 0.76rem; color: var(--muted-soft); margin-top: 10px; }

  .modal { max-height: 92vh; overflow-y: auto; }
  .btn, .nav-link, .m-tab { min-height: 40px; }
  .btn:focus-visible, .nav-link:focus-visible, .m-tab:focus-visible, .input:focus-visible, summary:focus-visible { outline: 2px solid var(--fpl-cyan); outline-offset: 2px; }
  @media (prefers-reduced-motion: reduce) { * { animation: none !important; transition: none !important; scroll-behavior: auto !important; } }

  @media (max-width: 720px) {
    .topbar { padding-top: env(safe-area-inset-top); }
    .mobile-tabs {
      position: fixed; left: 0; right: 0; bottom: 0; z-index: 45; margin: 0; gap: 6px; overflow-x: visible;
      padding: 8px 10px calc(8px + env(safe-area-inset-bottom));
      background: rgba(22, 1, 25, 0.95); backdrop-filter: blur(16px);
      border-top: 1px solid rgba(0, 255, 135, 0.32);
    }
    .m-tab { flex: 1; text-align: center; padding: 10px 4px; font-size: 0.76rem; border-radius: 10px; }
    .container { padding-bottom: calc(96px + env(safe-area-inset-bottom)); }
    .modal-backdrop { align-items: end; padding: 0; }
    .modal { max-width: none; border-radius: 16px 16px 0 0; padding-bottom: calc(22px + env(safe-area-inset-bottom)); }
  }
  @media (max-width: 600px) {
    .hero-actions .btn { flex: 1 1 100%; justify-content: center; }
    .nav-actions .btn { padding: 8px 10px; }
  }

  /* ---- v3: multi-page layout ---- */
  .briefing { margin-bottom: 22px; border-color: var(--border-mint); }
  .briefing-text { font-size: 1rem; color: var(--text); max-width: 80ch; }
  .tool-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 14px; margin-bottom: 30px; }
  @media (max-width: 880px) { .tool-grid { grid-template-columns: repeat(2, 1fr); } }
  @media (max-width: 520px) { .tool-grid { grid-template-columns: 1fr; } }
  .tool-tile { text-align: left; cursor: pointer; font: inherit; color: var(--text); background: var(--surface); border: 1px solid var(--border); border-radius: 12px; padding: 16px; display: flex; flex-direction: column; gap: 4px; transition: border-color 0.15s; }
  .tool-tile:hover { border-color: var(--fpl-mint); }
  .tool-tile strong { font-size: 0.98rem; font-weight: 900; }
  .tool-tile span { font-size: 0.82rem; color: var(--muted); }
  .bench-title { font-size: 0.76rem; font-weight: 800; color: var(--muted-soft); margin: 16px 0 8px; }
  #squadBench { padding: 10px 6px; border: 1px dashed var(--border); border-radius: 10px; }
  .metric-val .of { font-size: 0.78rem; color: var(--muted); font-weight: 700; }
  .filters { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 10px; margin-bottom: 12px; }
  tr.clickable { cursor: pointer; }
  tr.clickable:hover td, tr.clickable:focus td { background: rgba(255, 255, 255, 0.05); }
  .more-list { display: flex; flex-direction: column; gap: 8px; }
  .more-list .btn { justify-content: flex-start; width: 100%; padding: 12px 14px; }
  #playerDetail .metric-card { padding: 10px 12px; }
  .detail-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 10px; margin-bottom: 12px; }
  @media (max-width: 980px) {
    .nav-links { display: none; }
    .topbar { padding-top: env(safe-area-inset-top); }
    .mobile-tabs {
      display: flex; position: fixed; left: 0; right: 0; bottom: 0; z-index: 45; margin: 0; gap: 6px; overflow-x: visible;
      padding: 8px 10px calc(8px + env(safe-area-inset-bottom));
      background: rgba(22, 1, 25, 0.95); backdrop-filter: blur(16px);
      border-top: 1px solid rgba(0, 255, 135, 0.32);
    }
    .m-tab { flex: 1; text-align: center; padding: 10px 4px; font-size: 0.76rem; border-radius: 10px; }
    .container { padding-bottom: calc(96px + env(safe-area-inset-bottom)); }
  }
  @media (min-width: 981px) { .nav-link { padding: 7px 9px; font-size: 0.84rem; } }
</style>
</head>
<body>

<header class="topbar">
  <div class="topbar-inner">
    <div class="brand">
      <div class="brand-badge">C</div>
      <span>Chipped</span>
      <span class="brand-tag">FPL</span>
    </div>

    <nav class="nav-links">
      <button class="nav-link active" data-view="hub" onclick="switchView('hub')">Hub</button>
      <button class="nav-link" data-view="squad" onclick="switchView('squad')">Squad</button>
      <button class="nav-link" data-view="captains" onclick="switchView('captains')">Captains</button>
      <button class="nav-link" data-view="prices" onclick="switchView('prices')">Prices</button>
      <button class="nav-link" data-view="players" onclick="switchView('players')">Players</button>
      <button class="nav-link" data-view="scout" onclick="switchView('scout')">Scout</button>
      <button class="nav-link" data-view="myteam" onclick="switchView('myteam')">My Team</button>
      <button class="nav-link" data-view="fixtures" onclick="switchView('fixtures')">Fixtures</button>
    </nav>

    <div class="nav-actions" id="navActions">
      <button class="btn btn-ghost" onclick="openRestoreModal()">Paid Number</button>
      <button class="btn btn-primary" onclick="openPayModal()">Unlock Pro · KES <span id="navPrice">20</span></button>
    </div>
  </div>
</header>

<main class="container">
  <section class="hero">
    <div class="hero-badge">KENYA FPL ANALYTICS · NO LOGIN REQUIRED</div>
    <h1>The mathematically optimal FPL squad, every Gameweek.</h1>
    <p>See this week’s highest-xPts XI, rate your own squad against it, and spot low-ownership differentials—unlocked instantly for KES <span id="heroPrice">20</span> via M-Pesa.</p>
    <div class="hero-actions">
      <button class="btn btn-primary" onclick="openPayModal()">Unlock GW Pro · KES <span id="ctaPrice">20</span></button>
      <button class="btn" onclick="switchView('myteam')">Rate my team →</button>
      <button class="btn btn-ghost" onclick="scrollToHowItWorks()">How Chipped works</button>
    </div>
    <div class="trust-row">
      <span><strong>✓</strong> Updated from official FPL data</span>
      <span><strong>✓</strong> Instant M-Pesa STK Push</span>
      <span><strong>✓</strong> Restore anytime with paid number</span>
    </div>
  </section>

  <section class="ribbon">
    <div class="metric-card">
      <div class="metric-label">Target Gameweek</div>
      <div class="metric-val mint num" id="statGw">GW --</div>
    </div>
    <div class="metric-card">
      <div class="metric-label">Deadline Countdown</div>
      <div class="metric-val num" id="statCountdown">--:--:--</div>
    </div>
    <div class="metric-card">
      <div class="metric-label">Top Projected Pick</div>
      <div class="metric-val" id="statTopPick">Loading...</div>
    </div>
    <div class="metric-card">
      <div class="metric-label">Optimal XI xPts</div>
      <div class="metric-val mint num" id="statXiPts">-- xPts</div>
    </div>
  </section>

  <div class="mobile-tabs">
    <button class="m-tab active" data-view="hub" onclick="switchView('hub')">Hub</button>
    <button class="m-tab" data-view="squad" onclick="switchView('squad')">Squad</button>
    <button class="m-tab" data-view="players" onclick="switchView('players')">Players</button>
    <button class="m-tab" data-view="myteam" onclick="switchView('myteam')">My Team</button>
    <button class="m-tab" onclick="openMore()">More</button>
  </div>

  <div class="load-status" id="loadStatus" role="status" aria-live="polite"></div>

  <!-- HUB VIEW -->
  <div id="view-hub" class="view-section active">
    <div class="card briefing">
      <div class="sec-kicker">Gameweek <span id="briefGw">--</span> briefing</div>
      <p id="briefingText" class="briefing-text">Loading this week’s briefing…</p>
    </div>

    <div class="sec-kicker">Optimize</div>
    <div class="sec-header">
      <div>
        <h2>Best possible squad &amp; captaincy</h2>
        <div class="sec-sub">The highest-xPts 15-man squad that fits a £100m budget, with at most 3 players per club.</div>
      </div>
      <span class="pill pro" id="proBadge">PREVIEW MODE</span>
    </div>

    <div class="optimize-grid">
      <div class="card">
        <div class="card-top">
          <div>
            <div class="card-title">GW Optimal Best XI</div>
            <div class="card-desc" id="squadMeta">Budget-aware formation view</div>
          </div>
          <span class="pill" id="formationPill">--</span>
        </div>
        <div class="pitch-wrap" id="bestXiPitch"></div>
        <div class="lock-banner" id="lockBanner">
          <div>
            <strong>Full Best XI &amp; Captaincy Locked</strong>
            <div style="font-size:0.82rem;color:var(--muted);">Pay KES <span id="bannerPrice">20</span> via M-Pesa, or verify a phone number that already paid for this GW.</div>
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            <button class="btn" onclick="openRestoreModal()">Paid Number</button>
            <button class="btn btn-primary" onclick="openPayModal()">Unlock Now</button>
          </div>
        </div>
        <div style="margin-top:12px;"><button class="btn" onclick="switchView('squad')">See the full 15-man squad &amp; bench →</button></div>
      </div>

      <div class="card">
        <div class="card-top">
          <div>
            <div class="card-title">Captain this week</div>
            <div class="card-desc">Top armband picks (2× points) with a 5-Gameweek fixture outlook</div>
          </div>
          <span class="pill pro">2× XPTS</span>
        </div>
        <div class="cap-list" id="captainSpotlight"></div>
        <div style="margin-top:12px;"><button class="btn" onclick="switchView('captains')">All captain picks →</button></div>
      </div>
    </div>

    <div class="two-col">
      <div class="card">
        <div class="card-top">
          <div>
            <div class="card-title">Top Projected by xPts</div>
            <div class="card-desc">Highest projected scorers across all positions</div>
          </div>
          <span class="pill">PUBLIC</span>
        </div>
        <div class="table-wrap">
          <table>
            <thead><tr><th>Player</th><th>Pos</th><th>Price</th><th>Fixture</th><th>FDR</th><th>xPts</th></tr></thead>
            <tbody id="publicTopBody"></tbody>
          </table>
        </div>
        <div style="margin-top:12px;"><button class="btn" onclick="switchView('players')">Explore all players →</button></div>
      </div>

      <div class="card">
        <div class="card-top">
          <div>
            <div class="card-title">Price Watch</div>
            <div class="card-desc">Players under the most rise or fall pressure</div>
          </div>
          <span class="pill">ESTIMATE</span>
        </div>
        <div class="table-wrap">
          <table>
            <thead><tr><th>Player</th><th>Price</th><th>Pressure</th><th>Call</th></tr></thead>
            <tbody id="priceWatchBody"></tbody>
          </table>
        </div>
        <div style="margin-top:12px;"><button class="btn" onclick="switchView('prices')">Full price watch →</button></div>
      </div>
    </div>

    <div id="accuracySection">
      <div class="sec-kicker">Track record</div>
      <div class="sec-header">
        <div>
          <h2>Captain pick accuracy</h2>
          <div class="sec-sub">Our top captain pick each Gameweek and how it actually scored, good weeks and bad.</div>
        </div>
        <span class="pill">PUBLIC</span>
      </div>
      <div class="card" style="margin-bottom:30px;">
        <div class="acc-summary" id="accSummary"></div>
        <div class="table-wrap">
          <table>
            <thead><tr><th>GW</th><th>Captain pick</th><th>Predicted</th><th>Scored</th><th>6+ pts</th></tr></thead>
            <tbody id="accBody"></tbody>
          </table>
        </div>
        <div class="note">Picks refresh until the deadline, then lock. Points are filled in once FPL finalises the Gameweek. “Scored” is the player’s raw points (before the 2× armband).</div>
      </div>
    </div>

    <div class="sec-kicker">Tools</div>
    <div class="sec-header"><div><h2>Explore every angle</h2></div></div>
    <div class="tool-grid">
      <button class="tool-tile" onclick="switchView('squad')"><strong>Best Squad</strong><span>15 players, bench and formation under £100m</span></button>
      <button class="tool-tile" onclick="switchView('captains')"><strong>Captain Picks</strong><span>Armband candidates with a 5-GW fixture outlook</span></button>
      <button class="tool-tile" onclick="switchView('prices')"><strong>Price Watch</strong><span>Rises, falls, and who managers are moving</span></button>
      <button class="tool-tile" onclick="switchView('players')"><strong>All Players</strong><span>Search, filter and sort every player</span></button>
      <button class="tool-tile" onclick="switchView('scout')"><strong>Differentials &amp; Value</strong><span>Low-owned picks and best points per £1m</span></button>
      <button class="tool-tile" onclick="switchView('myteam')"><strong>Rate My Team</strong><span>Squad rating, transfer and chip advice</span></button>
    </div>
  </div>

  <!-- SQUAD VIEW -->
  <div id="view-squad" class="view-section">
    <div class="sec-kicker">Optimize</div>
    <div class="sec-header">
      <div>
        <h2>Best possible squad</h2>
        <div class="sec-sub">15 players under £100m: 2 goalkeepers, 5 defenders, 5 midfielders, 3 forwards, at most 3 per club. Players under a 75% chance of playing are left out.</div>
      </div>
      <span class="pill pro" id="squadBadge">PREVIEW MODE</span>
    </div>
    <div class="ribbon" id="squadStats"></div>
    <div class="card">
      <div class="pitch-wrap" id="squadPitch"></div>
      <div class="bench-title">Bench, in substitution order</div>
      <div class="pitch-row" id="squadBench"></div>
      <div class="note">xPts shown are for the next Gameweek only.</div>
      <div class="lock-banner">
          <div>
            <strong>Full Best Squad &amp; Captaincy Locked</strong>
            <div style="font-size:0.82rem;color:var(--muted);">Pay KES <span class="priceFill">20</span> via M-Pesa, or verify a phone number that already paid for this GW.</div>
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            <button class="btn" onclick="openRestoreModal()">Paid Number</button>
            <button class="btn btn-primary" onclick="openPayModal()">Unlock Now</button>
          </div>
        </div>
    </div>
  </div>

  <!-- CAPTAINS VIEW -->
  <div id="view-captains" class="view-section">
    <div class="sec-kicker">Captaincy</div>
    <div class="sec-header">
      <div>
        <h2>Captain picks</h2>
        <div class="sec-sub">Top armband candidates (2× points). The coloured chips show the next 5 fixtures by difficulty; * marks an away game.</div>
      </div>
      <span class="pill pro">PRO FEATURE</span>
    </div>
    <div class="card">
      <div class="cap-list" id="captainFull"></div>
      <div class="lock-banner">
          <div>
            <strong>Full Best Squad &amp; Captaincy Locked</strong>
            <div style="font-size:0.82rem;color:var(--muted);">Pay KES <span class="priceFill">20</span> via M-Pesa, or verify a phone number that already paid for this GW.</div>
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            <button class="btn" onclick="openRestoreModal()">Paid Number</button>
            <button class="btn btn-primary" onclick="openPayModal()">Unlock Now</button>
          </div>
        </div>
      <div style="margin-top:12px;"><button class="btn" onclick="goAccuracy()">See how past picks scored →</button></div>
    </div>
  </div>

  <!-- PRICES VIEW -->
  <div id="view-prices" class="view-section">
    <div class="sec-kicker">Track</div>
    <div class="sec-header">
      <div>
        <h2>Price watch &amp; transfers</h2>
        <div class="sec-sub">Act before a price change locks in, and see who managers are piling into or bailing on.</div>
      </div>
    </div>
    <div class="card" style="margin-bottom:18px;">
      <div class="card-top">
        <div>
          <div class="card-title">Price Watch</div>
          <div class="card-desc">Estimated from net transfers vs ownership. FPL’s real price algorithm is private, so treat this as a guide.</div>
        </div>
        <span class="pill">ESTIMATE</span>
      </div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>Player</th><th>Price</th><th>Pressure</th><th>Call</th></tr></thead>
          <tbody id="priceWatchFull"></tbody>
        </table>
      </div>
    </div>
    <div class="two-col">
      <div class="card">
        <div class="card-top">
          <div>
            <div class="card-title">Most Transferred In (GW)</div>
            <div class="card-desc">Biggest ownership inflows ahead of deadline</div>
          </div>
          <span class="pill">MARKET</span>
        </div>
        <div class="table-wrap">
          <table>
            <thead><tr><th>Player</th><th>Team</th><th>Price</th><th>Transfers In</th></tr></thead>
            <tbody id="trendingBody"></tbody>
          </table>
        </div>
      </div>
      <div class="card">
        <div class="card-top">
          <div>
            <div class="card-title">Most Transferred Out (GW)</div>
            <div class="card-desc">Who managers are selling before the deadline</div>
          </div>
          <span class="pill">MARKET</span>
        </div>
        <div class="table-wrap">
          <table>
            <thead><tr><th>Player</th><th>Team</th><th>Price</th><th>Transfers Out</th></tr></thead>
            <tbody id="trendingOutBody"></tbody>
          </table>
        </div>
      </div>
    </div>
    <div class="card" style="margin-bottom:30px;">
      <div class="card-top">
        <div>
          <div class="card-title">Price Changes This Gameweek</div>
          <div class="card-desc">Official FPL price rises and drops recorded so far this GW</div>
        </div>
        <span class="pill">PRICES</span>
      </div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>Player</th><th>Team</th><th>Current Price</th><th>GW Change</th></tr></thead>
          <tbody id="priceMoversBody"></tbody>
        </table>
      </div>
    </div>
  </div>

  <!-- SCOUT VIEW -->
  <div id="view-scout" class="view-section">
    <div class="sec-kicker">Discover</div>
    <div class="sec-header">
      <div>
        <h2>Differentials &amp; best value</h2>
        <div class="sec-sub">Low-ownership picks to separate from your mini-league, and the most points per £1m.</div>
      </div>
    </div>
    <div class="two-col">
      <div class="card">
        <div class="card-top">
          <div>
            <div class="card-title">Differentials (&lt; 8% owned)</div>
            <div class="card-desc">High xPts, low ownership</div>
          </div>
          <span class="pill pro">SCOUT</span>
        </div>
        <div class="table-wrap">
          <table>
            <thead><tr><th>Player</th><th>Own%</th><th>Fixture</th><th>xPts</th></tr></thead>
            <tbody id="differentialsBody"></tbody>
          </table>
        </div>
      </div>
      <div class="card">
        <div class="card-top">
          <div>
            <div class="card-title">Best Value (xPts per £1m)</div>
            <div class="card-desc">Budget picks returning the most xPts for their price</div>
          </div>
          <span class="pill">VALUE</span>
        </div>
        <div class="table-wrap">
          <table>
            <thead><tr><th>Player</th><th>Price</th><th>xPts</th><th>xPts/£m</th></tr></thead>
            <tbody id="valueBody"></tbody>
          </table>
        </div>
      </div>
    </div>
  </div>

  <!-- PLAYERS VIEW -->
  <div id="view-players" class="view-section">
    <div class="sec-kicker">Explore</div>
    <div class="sec-header">
      <div>
        <h2>All players</h2>
        <div class="sec-sub">Search, filter and sort every FPL player. Tap a row for the xPts breakdown and next 5 fixtures.</div>
      </div>
      <span class="pill" id="plBadge">TOP 15 FREE</span>
    </div>
    <div class="card">
      <div class="filters">
        <input class="input" id="plSearch" type="search" placeholder="Search player or club" oninput="plRender(true)" />
        <select class="input" id="plPos" onchange="plRender(true)">
          <option value="">All positions</option><option value="GKP">Goalkeepers</option><option value="DEF">Defenders</option><option value="MID">Midfielders</option><option value="FWD">Forwards</option>
        </select>
        <select class="input" id="plTeam" onchange="plRender(true)"><option value="">All clubs</option></select>
        <select class="input" id="plMaxPrice" onchange="plRender(true)">
          <option value="">Any price</option><option value="5">Up to £5.0m</option><option value="6">Up to £6.0m</option><option value="7">Up to £7.0m</option><option value="8">Up to £8.0m</option><option value="10">Up to £10.0m</option>
        </select>
        <select class="input" id="plSort" onchange="plRender(true)">
          <option value="xpts">Sort: xPts</option><option value="price">Sort: price</option><option value="selected_by">Sort: ownership</option><option value="form">Sort: form</option><option value="value_ratio">Sort: value</option><option value="net_transfers">Sort: net transfers</option>
        </select>
      </div>
      <div class="note" id="plCount" style="margin:0 0 8px;"></div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>Player</th><th>Pos</th><th>Price</th><th>Own%</th><th>Form</th><th>Next</th><th>xPts</th></tr></thead>
          <tbody id="playersBody"></tbody>
        </table>
      </div>
      <div style="text-align:center;margin-top:12px;"><button class="btn" id="plMore" onclick="plMore()" style="display:none;">Show more</button></div>
      <div class="note" id="plNote" style="display:none;">Full xPts for every player is part of Pro. Price, ownership, form and fixtures are always free.</div>
    </div>
  </div>

  <!-- GUIDE VIEW -->
  <div id="view-guide" class="view-section">
    <div id="howItWorksSection">
      <div class="sec-kicker">Getting Started</div>
      <div class="sec-header">
        <div>
          <h2>How Chipped works</h2>
          <div class="sec-sub">Built for Kenyan FPL managers—no sign-ups or passwords, instant M-Pesa unlocks, and automated Gameweek data.</div>
        </div>
        <span class="pill pro">KES <span id="guidePrice">20</span> / GW</span>
      </div>

      <div class="steps-row">
        <div class="step-card"><div class="guide-step">1</div><h3>Check the Gameweek</h3><p>Chipped always targets the next deadline. The countdown at the top shows how long you have.</p></div>
        <div class="step-card"><div class="guide-step">2</div><h3>Browse for free</h3><p>Top xPts, value picks, price watch, transfers, fixtures, injuries and our captain track record need no sign-up.</p></div>
        <div class="step-card"><div class="guide-step">3</div><h3>Unlock with M-Pesa</h3><p>Tap Unlock, enter your Safaricom number and approve the prompt on your phone. One pass covers this Gameweek.</p></div>
        <div class="step-card"><div class="guide-step">4</div><h3>Rate your team</h3><p>Enter your FPL Team ID for your squad rating, captain, best transfer and chip call.</p></div>
      </div>

      <div class="three-col">
        <div class="card">
          <div class="guide-step">i</div>
          <div class="card-title">What Chipped is about</div>
          <div class="card-desc">Automated FPL projections &amp; decision support</div>
          <ul class="guide-list">
            <li><strong>Live FPL Sync:</strong> Pulls player form, fixture difficulty (FDR), prices, and injury flags automatically.</li>
            <li><strong>No Login Friction:</strong> Browse public xPts, value picks, transfer trends, and fixtures right away.</li>
            <li><strong>Kenya-First Payments:</strong> Pay in KES via M-Pesa STK push—no international card or account needed.</li>
          </ul>
        </div>

        <div class="card">
          <div class="guide-step">★</div>
          <div class="card-title">Unlocking Pro (KES <span id="guideUnlockPrice">20</span> / GW)</div>
          <div class="card-desc">Predicted XI + FPL Squad &amp; Chip Advisor</div>
          <ul class="guide-list">
            <li><strong>Full Best Squad:</strong> Unlocks all 15 players, the bench order, plus Captain (C) and Vice-Captain (VC) picks.</li>
            <li><strong>Rate My Team &amp; Chip Advisor:</strong> Enter your FPL Team ID to check squad rating, transfers, and live Wildcard, Free Hit, Bench Boost &amp; Triple Captain timing.</li>
            <li><strong>Easy Restore:</strong> Paid already for this Gameweek? Tap <strong>Paid Number</strong> anytime to restore access.</li>
          </ul>
        </div>

        <div class="card">
          <div class="guide-step">+</div>
          <div class="card-title">What else to expect from us</div>
          <div class="card-desc">Consistent weekly updates &amp; upcoming features</div>
          <ul class="guide-list">
            <li><strong>Differentials &amp; Market Watch:</strong> Spot low-ownership (&lt;8%) rank climbers and GW transfer momentum.</li>
            <li><strong>Steady Gameweek Improvements:</strong> Refinements shipped week by week ahead of Premier League deadlines.</li>
            <li><strong>Pro Tournaments Coming Soon:</strong> Competitive weekly Gameweek leaderboards for Pro managers.</li>
          </ul>
        </div>
      </div>

      <div class="sec-header" style="margin-top:6px;"><div><h2>Frequently asked questions</h2></div></div>
      <div class="faq">
        <details><summary>What does xPts mean?</summary><p>Expected points for the next Gameweek. We blend FPL’s own expected points (65%) with recent form (35%), boost easier fixtures and trim tougher ones, then multiply by the player’s chance of playing. A blank Gameweek is 0.</p></details>
        <details><summary>How is the Best Squad picked?</summary><p>An optimiser picks the 15 players with the highest total xPts that fit a £100m budget: 2 goalkeepers, 5 defenders, 5 midfielders, 3 forwards and at most 3 per club. Anyone below a 75% chance of playing is left out. The best XI and formation come from that squad, and the captain is its top xPts player.</p></details>
        <details><summary>How accurate is the Price Watch?</summary><p>It is an estimate from net transfers relative to ownership. FPL does not publish its price algorithm, so a high pressure score means a move is more likely, not guaranteed.</p></details>
        <details><summary>I paid already. How do I get access back?</summary><p>Tap <strong>Paid Number</strong> and enter the phone number you paid with. Your pass covers the current Gameweek on any device.</p></details>
        <details><summary>Is paying safe?</summary><p>You approve an M-Pesa prompt on your own phone with your own PIN. Chipped never sees or stores your PIN.</p></details>
        <details><summary>How do you track accuracy?</summary><p>Each Gameweek we log the top captain pick before the deadline, then record the points it scored after FPL finalises the results. The accuracy table on the Hub shows every settled week.</p></details>
        <details><summary>Does Chipped work on my phone?</summary><p>Yes. The layout adapts to phones and desktops, and on a phone the main sections sit in a bar at the bottom of the screen.</p></details>
      </div>
    </div>
  </div>

  <!-- MY TEAM VIEW -->
  <div id="view-myteam" class="view-section">
    <div class="sec-kicker">Squad Rating &amp; Chips</div>
    <div class="sec-header">
      <div>
        <h2>Rate My Team, Transfers &amp; Chip Advisor</h2>
        <div class="sec-sub">Benchmark your 15-man FPL squad against the optimal Pro XI and evaluate your remaining chips.</div>
      </div>
      <span class="pill pro">PRO FEATURE</span>
    </div>

    <div class="card">
      <div style="display:flex;gap:10px;flex-wrap:wrap;max-width:540px;margin-bottom:14px;">
        <input class="input" id="teamIdInput" type="number" inputmode="numeric" placeholder="Enter your FPL Team ID (e.g. 123456)" style="flex:1;" />
        <button class="btn btn-primary" onclick="analyzeMyTeam()">Rate My Squad</button>
      </div>
      <div id="myTeamResult" style="color:var(--muted);font-size:0.92rem;">
        Enter your FPL Team ID to get your Squad Rating %, recommended Captain, weakest starter upgrade, and live Wildcard / Free Hit / Bench Boost / Triple Captain strategy.
      </div>
    </div>
  </div>

  <!-- FIXTURES & NEWS VIEW -->
  <div id="view-fixtures" class="view-section">
    <div class="sec-kicker">Matchday Schedule</div>
    <div class="sec-header">
      <div>
        <h2>Fixtures, FDR &amp; Injury Watch</h2>
        <div class="sec-sub">Live Fixture Difficulty Ratings and flagged player availability before kickoff.</div>
      </div>
    </div>

    <div class="two-col">
      <div class="card">
        <div class="card-top">
          <div>
            <div class="card-title">Gameweek Fixtures &amp; FDR</div>
            <div class="card-desc">1 = easiest fixture · 5 = toughest fixture</div>
          </div>
          <span class="pill">SCHEDULE</span>
        </div>
        <div class="table-wrap">
          <table>
            <thead><tr><th>Home</th><th>FDR</th><th>Away</th><th>Away FDR</th></tr></thead>
            <tbody id="fixturesBody"></tbody>
          </table>
        </div>
      </div>

      <div class="card">
        <div class="card-top">
          <div>
            <div class="card-title">Flagged &amp; Injury Watch</div>
            <div class="card-desc">Key FPL assets with &lt;100% chance of playing</div>
          </div>
          <span class="pill">TEAM NEWS</span>
        </div>
        <div class="table-wrap">
          <table>
            <thead><tr><th>Player</th><th>Team</th><th>Chance</th><th>Note</th></tr></thead>
            <tbody id="injuriesBody"></tbody>
          </table>
        </div>
      </div>
    </div>
  </div>

  <footer>
    <div><strong>Chipped</strong> — Smart FPL Analytics &amp; Squad Decisions · Built for Kenya</div>
    <div id="footerLinks"></div>
  </footer>
</main>

<!-- PLAYER MODAL -->
<div class="modal-backdrop" id="playerModal">
  <div class="modal">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;">
      <strong id="playerTitle" style="font-size:1.1rem;"></strong>
      <button class="btn btn-ghost" style="padding:4px 10px;" onclick="closeModals()">✕</button>
    </div>
    <div id="playerDetail"></div>
  </div>
</div>

<!-- MORE MODAL (mobile menu) -->
<div class="modal-backdrop" id="moreModal">
  <div class="modal">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;">
      <strong style="font-size:1.1rem;">More</strong>
      <button class="btn btn-ghost" style="padding:4px 10px;" onclick="closeModals()">✕</button>
    </div>
    <div class="more-list">
      <button class="btn" onclick="closeModals();switchView('captains')">Captain Picks</button>
      <button class="btn" onclick="closeModals();switchView('prices')">Price Watch &amp; Transfers</button>
      <button class="btn" onclick="closeModals();switchView('scout')">Differentials &amp; Value</button>
      <button class="btn" onclick="closeModals();switchView('fixtures')">Fixtures &amp; News</button>
      <button class="btn" onclick="closeModals();switchView('guide')">How It Works &amp; FAQ</button>
      <button class="btn" onclick="closeModals();openRestoreModal()">Paid Number</button>
    </div>
  </div>
</div>

<!-- PAY MODAL -->
<div class="modal-backdrop" id="payModal">
  <div class="modal">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
      <strong style="font-size:1.1rem;">Unlock Gameweek Pro</strong>
      <button class="btn btn-ghost" style="padding:4px 10px;" onclick="closeModals()">✕</button>
    </div>
    <p style="font-size:0.86rem;color:var(--muted);">
      One-time Gameweek pass for <strong>KES <span id="modalPrice">20</span></strong> via M-Pesa STK Push:
    </p>
    <ul class="perks-list">
      <li>✓ Full budget-aware Best Squad (15 players + bench) with Captain &amp; Vice-Captain</li>
      <li>✓ Rate My Team score vs. Optimal Squad + Transfer &amp; 4-Chip Advisor</li>
      <li>✓ Full Low-Ownership (&lt;8%) Differentials list</li>
      <li>✓ Captain picks with a 5-Gameweek fixture outlook</li>
    </ul>
    <div class="field">
      <label>Kenyan Phone Number (M-Pesa)</label>
      <input class="input" id="payPhone" type="tel" inputmode="tel" autocomplete="tel" placeholder="0712345678" />
    </div>
    <button class="btn btn-primary" style="width:100%;justify-content:center;" onclick="initiatePayment()">Pay KES <span id="payBtnPrice">20</span> to Unlock</button>
    <div class="msg" id="payMsg"></div>
  </div>
</div>

<!-- RESTORE MODAL -->
<div class="modal-backdrop" id="restoreModal">
  <div class="modal">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;">
      <strong style="font-size:1.1rem;">Unlock with Paid Phone Number</strong>
      <button class="btn btn-ghost" style="padding:4px 10px;" onclick="closeModals()">✕</button>
    </div>
    <p style="font-size:0.88rem;color:var(--muted);margin-bottom:14px;">
      Already paid for this Gameweek? Enter the phone number you paid with to restore Pro access.
    </p>
    <div class="field">
      <label>Paid Phone Number</label>
      <input class="input" id="restorePhone" type="tel" inputmode="tel" autocomplete="tel" placeholder="0712345678" />
    </div>
    <button class="btn btn-primary" style="width:100%;justify-content:center;" onclick="restoreWithPhone()">Verify &amp; Unlock Pro</button>
    <div class="msg" id="restoreMsg"></div>
  </div>
</div>

<script>
let REF_ID = localStorage.getItem("chipped_ref") || "";
let PHONE = localStorage.getItem("chipped_phone") || "";
let DASH = null;
let pollTimer = null;
let countdownTimer = null;

function esc(v) {
  return String(v ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

async function fetchJSON(url, tries) {
  for (let i = 0; i < tries; i++) {
    try {
      const r = await fetch(url);
      if (r.ok) return await r.json();
    } catch (e) { /* retry */ }
    await new Promise(res => setTimeout(res, 2500 * (i + 1)));
  }
  throw new Error("unreachable");
}

function paintSkeletons() {
  const rows = n => Array.from({ length: n }, () => `<tr><td colspan="6"><span class="skel"></span></td></tr>`).join("");
  ["publicTopBody", "differentialsBody", "valueBody", "trendingBody", "trendingOutBody", "priceWatchBody", "priceWatchFull", "priceMoversBody", "fixturesBody", "injuriesBody", "accBody"]
    .forEach(id => { const el = document.getElementById(id); if (el) el.innerHTML = rows(3); });
  const pitch = document.getElementById("bestXiPitch");
  if (pitch) pitch.innerHTML = `<div class="pitch-row"><div class="skel-card"></div></div><div class="pitch-row"><div class="skel-card"></div><div class="skel-card"></div><div class="skel-card"></div><div class="skel-card"></div></div>`;
  const cap = document.getElementById("captainSpotlight");
  if (cap) cap.innerHTML = `<div class="skel" style="height:54px"></div><div class="skel" style="height:54px"></div>`;
}

function setStatus(text, isErr) {
  const el = document.getElementById("loadStatus");
  if (!text) { el.className = "load-status"; el.innerHTML = ""; return; }
  el.className = "load-status show" + (isErr ? " err" : "");
  el.innerHTML = `<span>${text}</span>` + (isErr ? `<button class="btn" onclick="loadDashboard()">Try again</button>` : "");
}

function outlookChips(list) {
  return (list || []).map(f => `<span class="fdr fdr-${f.fdr} sm" title="GW${f.gw} ${f.home ? "vs" : "@"} ${esc(f.opp)}">${esc(f.opp)}${f.home ? "" : "*"}</span>`).join("");
}

function closeModals() {
  document.querySelectorAll(".modal-backdrop").forEach(m => m.classList.remove("open"));
}

function openMore() {
  document.getElementById("moreModal").classList.add("open");
}

function openPayModal() {
  document.getElementById("payPhone").value = PHONE || "";
  document.getElementById("payMsg").textContent = "";
  document.getElementById("payMsg").className = "msg";
  document.getElementById("payModal").classList.add("open");
}

function openRestoreModal() {
  document.getElementById("restorePhone").value = PHONE || "";
  document.getElementById("restoreMsg").textContent = "";
  document.getElementById("restoreMsg").className = "msg";
  document.getElementById("restoreModal").classList.add("open");
}

const VIEWS = ["hub", "squad", "captains", "prices", "players", "scout", "myteam", "fixtures", "guide"];
let CURRENT_VIEW = "hub";
let PL = null;
let PL_SHOWN = 40;
const FDR_MULT = { 1: 1.18, 2: 1.09, 3: 1.0, 4: 0.91, 5: 0.82 };

function showView(name) {
  if (!VIEWS.includes(name)) name = "hub";
  CURRENT_VIEW = name;
  document.querySelectorAll(".view-section").forEach(v => v.classList.remove("active"));
  document.getElementById("view-" + name).classList.add("active");
  document.querySelectorAll("[data-view]").forEach(btn => {
    btn.classList.toggle("active", btn.getAttribute("data-view") === name);
  });
  window.scrollTo({ top: 0, behavior: "smooth" });
  if (name === "players" && !PL) loadPlayers();
}

function switchView(name) {
  if (location.hash.slice(1) === name) showView(name);
  else location.hash = name;
}

window.addEventListener("hashchange", () => showView(location.hash.slice(1)));

function scrollToHowItWorks() { switchView("guide"); }

function goAccuracy() {
  switchView("hub");
  setTimeout(() => document.getElementById("accuracySection")?.scrollIntoView({ behavior: "smooth" }), 150);
}

async function initiatePayment() {
  const phone = document.getElementById("payPhone").value.trim();
  const msg = document.getElementById("payMsg");
  msg.className = "msg";
  msg.textContent = "Sending payment request...";

  const res = await fetch("/api/pay/stk-push", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ phone, gw: DASH ? DASH.gw : null })
  }).then(r => r.json());

  if (!res.ok) {
    msg.className = "msg err";
    msg.textContent = res.error || "Payment initiation failed.";
    return;
  }

  REF_ID = res.ref_id;
  PHONE = res.phone || phone;
  localStorage.setItem("chipped_ref", REF_ID);
  localStorage.setItem("chipped_phone", PHONE);
  msg.textContent = res.message;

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
      msg.textContent = "Payment confirmed! Unlocking Pro...";
      setTimeout(() => { closeModals(); loadDashboard(); }, 600);
    }
  }, 3500);
}

async function restoreWithPhone() {
  const phone = document.getElementById("restorePhone").value.trim();
  const msg = document.getElementById("restoreMsg");
  msg.className = "msg";
  msg.textContent = "Checking your payment for this Gameweek...";

  const res = await fetch("/api/pay/restore-phone", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ phone, gw: DASH ? DASH.gw : null })
  }).then(r => r.json());

  if (!res.ok || !res.paid) {
    msg.className = "msg err";
    msg.textContent = res.error || "Could not verify payment for that phone number.";
    return;
  }

  PHONE = res.phone || phone;
  localStorage.setItem("chipped_phone", PHONE);
  msg.textContent = res.message;
  setTimeout(() => { closeModals(); loadDashboard(); }, 600);
}

function updateCountdown(iso) {
  if (!iso) return;
  const target = new Date(iso).getTime();
  if (countdownTimer) clearInterval(countdownTimer);
  const tick = () => {
    const diff = Math.max(0, target - Date.now());
    const d = Math.floor(diff / 86400000);
    const h = Math.floor((diff % 86400000) / 3600000);
    const m = Math.floor((diff % 3600000) / 60000);
    document.getElementById("statCountdown").textContent = `${d}d ${String(h).padStart(2,"0")}h ${String(m).padStart(2,"0")}m`;
  };
  tick();
  countdownTimer = setInterval(tick, 30000);
}

function buildDashUrl() {
  const params = new URLSearchParams();
  if (REF_ID) params.set("ref_id", REF_ID);
  if (PHONE) params.set("phone", PHONE);
  const qs = params.toString();
  return qs ? `/api/dashboard?${qs}` : "/api/dashboard";
}

function renderJerseyCard(p, capId, viceId) {
  const isCap = p.id === capId && !p.locked;
  const isVice = p.id === viceId && !p.locked;
  return `
    <div class="jersey-card ${p.locked ? "locked" : ""}">
      ${isCap ? `<span class="cap-badge">C</span>` : ""}
      ${isVice ? `<span class="cap-badge" style="background:var(--fpl-cyan);">VC</span>` : ""}
      <div class="j-top">${p.pos} · ${p.team}</div>
      <div class="j-name">${p.name}</div>
      <div class="j-opp">${p.opp}</div>
      <div class="j-xpts num">${p.xpts} xPts</div>
    </div>
  `;
}

async function loadDashboard() {
  const slow = setTimeout(() => setStatus("Waking up the server. The first load can take up to a minute, hang tight."), 3500);
  try {
    DASH = await fetchJSON(buildDashUrl(), 5);
  } catch (e) {
    clearTimeout(slow);
    setStatus("Couldn’t reach Chipped. Check your connection and try again.", true);
    return;
  }
  clearTimeout(slow);
  setStatus("");

  ["navPrice", "heroPrice", "ctaPrice", "bannerPrice", "guidePrice", "guideUnlockPrice", "modalPrice", "payBtnPrice"].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.textContent = DASH.price_kes;
  });

  document.getElementById("statGw").textContent = `GW ${DASH.gw}`;
  updateCountdown(DASH.deadline_time);
  if (DASH.public_top && DASH.public_top.length) {
    document.getElementById("statTopPick").textContent = `${DASH.public_top[0].name} (${DASH.public_top[0].xpts})`;
  }
  document.getElementById("statXiPts").textContent = `${DASH.best_xi.total_xpts} xPts`;

  const nav = document.getElementById("navActions");
  if (DASH.is_pro) {
    nav.innerHTML = `
      ${PHONE ? `<span class="pill">+${PHONE}</span>` : ""}
      <span class="pill pro">PRO ACTIVE</span>
    `;
  } else {
    nav.innerHTML = `
      <button class="btn btn-ghost" onclick="openRestoreModal()">Paid Number</button>
      <button class="btn btn-primary" onclick="openPayModal()">Unlock Pro · KES ${DASH.price_kes}</button>
    `;
  }

  document.getElementById("proBadge").textContent = DASH.is_pro ? "PRO UNLOCKED" : "PREVIEW MODE";
  document.querySelectorAll(".lock-banner").forEach(el => { el.style.display = DASH.is_pro ? "none" : "flex"; });
  document.querySelectorAll(".priceFill").forEach(el => { el.textContent = DASH.price_kes; });
  document.getElementById("briefGw").textContent = DASH.gw;
  document.getElementById("briefingText").textContent = DASH.briefing || "";
  if (DASH.squad) {
    document.getElementById("formationPill").textContent = DASH.squad.formation;
    document.getElementById("squadMeta").textContent = `£${DASH.squad.cost.toFixed(1)}m of £${DASH.squad.budget.toFixed(1)}m · Max 3 per club`;
  }

  const xi = DASH.best_xi.xi || [];
  const rows = ["GKP", "DEF", "MID", "FWD"].map(pos => {
    const group = xi.filter(p => p.pos === pos);
    return `<div class="pitch-row">${group.map(p => renderJerseyCard(p, DASH.best_xi.captain_id, DASH.best_xi.vice_id)).join("")}</div>`;
  });
  document.getElementById("bestXiPitch").innerHTML = rows.join("");

  const capCandidates = DASH.captain_options || [];
  document.getElementById("captainSpotlight").innerHTML = capCandidates.slice(0, 3).map(capItemHTML).join("");
  document.getElementById("captainFull").innerHTML = capCandidates.map(capItemHTML).join("");
  renderSquadPage();

  document.getElementById("publicTopBody").innerHTML = DASH.public_top.map(p => `
    <tr>
      <td><strong>${p.name}</strong> <span style="color:var(--muted);font-size:0.76rem;">${p.team}</span></td>
      <td>${p.pos}</td>
      <td class="num">£${p.price.toFixed(1)}m</td>
      <td>${p.opp}</td>
      <td><span class="fdr fdr-${p.fdr}">${p.fdr}</span></td>
      <td class="num"><strong>${p.xpts}</strong></td>
    </tr>
  `).join("");

  document.getElementById("differentialsBody").innerHTML = (DASH.differentials || []).map(p => `
    <tr class="${p.locked ? "locked-row" : ""}">
      <td><strong>${p.name}</strong> <span style="color:var(--muted);font-size:0.76rem;">${p.team}</span></td>
      <td class="num">${p.selected_by}%</td>
      <td>${p.opp}</td>
      <td class="num" style="color:var(--fpl-mint);"><strong>${p.xpts}</strong></td>
    </tr>
  `).join("");

  document.getElementById("valueBody").innerHTML = (DASH.value_picks || []).map(p => `
    <tr>
      <td><strong>${p.name}</strong> <span style="color:var(--muted);font-size:0.76rem;">${p.team}</span></td>
      <td class="num">£${p.price.toFixed(1)}m</td>
      <td class="num">${p.xpts}</td>
      <td class="num" style="color:var(--fpl-cyan);"><strong>${p.value_ratio}</strong></td>
    </tr>
  `).join("");

  document.getElementById("trendingBody").innerHTML = (DASH.trending_in || []).map(p => `
    <tr>
      <td><strong>${p.name}</strong></td>
      <td>${p.team}</td>
      <td class="num">£${p.price.toFixed(1)}m</td>
      <td class="num" style="color:var(--fpl-mint);">+${Number(p.transfers_in).toLocaleString()}</td>
    </tr>
  `).join("");

  document.getElementById("trendingOutBody").innerHTML = (DASH.trending_out || []).map(p => `
    <tr>
      <td><strong>${esc(p.name)}</strong></td>
      <td>${esc(p.team)}</td>
      <td class="num">£${p.price.toFixed(1)}m</td>
      <td class="num" style="color:var(--fpl-pink);">-${Number(p.transfers_out).toLocaleString()}</td>
    </tr>
  `).join("");

  const pw = DASH.price_watch || [];
  const pwUp = pw.filter(p => p.pressure > 0);
  const pwDown = pw.filter(p => p.pressure < 0);
  document.getElementById("priceWatchBody").innerHTML = priceWatchRowsHTML([...pwUp.slice(0, 3), ...pwDown.slice(0, 3)]);
  document.getElementById("priceWatchFull").innerHTML = priceWatchRowsHTML([...pwUp, ...pwDown]);

  document.getElementById("priceMoversBody").innerHTML = (DASH.price_movers && DASH.price_movers.length)
    ? DASH.price_movers.map(p => `
        <tr>
          <td><strong>${p.name}</strong></td>
          <td>${p.team}</td>
          <td class="num">£${p.price.toFixed(1)}m</td>
          <td class="num" style="color:${p.price_delta > 0 ? "var(--fpl-mint)" : "var(--fpl-pink)"};">
            <strong>${p.price_delta > 0 ? "+" : ""}£${p.price_delta.toFixed(1)}m</strong>
          </td>
        </tr>
      `).join("")
    : `<tr><td colspan="4" style="color:var(--muted);">No price changes recorded yet this Gameweek.</td></tr>`;

  document.getElementById("fixturesBody").innerHTML = DASH.fixtures.map(f => `
    <tr>
      <td><strong>${f.home_name}</strong> (${f.home})</td>
      <td><span class="fdr fdr-${f.home_fdr}">${f.home_fdr}</span></td>
      <td><strong>${f.away_name}</strong> (${f.away})</td>
      <td><span class="fdr fdr-${f.away_fdr}">${f.away_fdr}</span></td>
    </tr>
  `).join("");

  document.getElementById("injuriesBody").innerHTML = DASH.injuries.map(p => `
    <tr>
      <td><strong>${p.name}</strong></td>
      <td>${p.team}</td>
      <td class="num">${p.chance}%</td>
      <td style="color:var(--muted);font-size:0.8rem;">${esc(p.news || "Doubtful")}</td>
    </tr>
  `).join("");

  const links = [];
  if (DASH.support.email) links.push(`<a href="mailto:${DASH.support.email}">${DASH.support.email}</a>`);
  if (DASH.support.whatsapp) links.push(`<a href="https://wa.me/${DASH.support.whatsapp}" target="_blank">WhatsApp Support</a>`);
  if (DASH.support.x_url) links.push(`<a href="${DASH.support.x_url}" target="_blank">X / Updates</a>`);
  document.getElementById("footerLinks").innerHTML = links.join(" · ");

  PL = null;
  if (CURRENT_VIEW === "players") loadPlayers();
}

function capItemHTML(p, i) {
  return `
    <div class="cap-item ${p.locked ? "locked" : ""}">
      <div style="display:flex;align-items:flex-start;gap:10px;min-width:0;">
        <div class="cap-rank">#${i + 1}</div>
        <div class="cap-main">
          <div style="font-weight:800;font-size:0.92rem;">${esc(p.name)} <span style="color:var(--muted);font-size:0.76rem;">(${esc(p.team)})</span></div>
          <div style="font-size:0.76rem;color:var(--muted);">${esc(p.opp)} · FDR ${p.fdr}</div>
          ${p.locked ? "" : `<div class="outlook">${outlookChips(p.next5)}</div>`}
        </div>
      </div>
      <div style="text-align:right;" class="num">
        <div style="font-weight:900;color:var(--fpl-mint);font-size:0.94rem;">${(p.xpts * 2).toFixed(1)} pts</div>
        <div style="font-size:0.7rem;color:var(--muted);">2× Captain</div>
      </div>
    </div>`;
}

function priceWatchRowsHTML(list) {
  if (!list.length) return `<tr><td colspan="4" style="color:var(--muted);">No strong price pressure right now.</td></tr>`;
  return list.map(p => {
    const up = p.pressure > 0;
    const mag = Math.abs(p.pressure);
    const conf = mag >= 85 ? "Very likely" : mag >= 60 ? "Likely" : "Possible";
    return `
      <tr>
        <td><strong>${esc(p.name)}</strong> <span style="color:var(--muted);font-size:0.76rem;">${esc(p.team)}</span></td>
        <td class="num">£${p.price.toFixed(1)}m</td>
        <td><span class="pressure num">${mag}%<span class="pbar"><i style="width:${mag}%;background:${up ? "var(--fpl-mint)" : "var(--fpl-pink)"};"></i></span></span></td>
        <td><span class="pill ${up ? "rise" : "fall"}">${conf} ${up ? "rise" : "fall"}</span></td>
      </tr>`;
  }).join("");
}

function pitchHTML(xi, capId, viceId) {
  return ["GKP", "DEF", "MID", "FWD"].map(pos =>
    `<div class="pitch-row">${xi.filter(p => p.pos === pos).map(p => renderJerseyCard(p, capId, viceId)).join("")}</div>`
  ).join("");
}

function renderSquadPage() {
  const sq = DASH.squad;
  const pitch = document.getElementById("squadPitch");
  const bench = document.getElementById("squadBench");
  const stats = document.getElementById("squadStats");
  document.getElementById("squadBadge").textContent = DASH.is_pro ? "PRO UNLOCKED" : "PREVIEW MODE";
  if (!sq) {
    stats.innerHTML = "";
    bench.innerHTML = "";
    pitch.innerHTML = `<div style="color:var(--muted);padding:12px;">The squad optimiser is warming up. Try again in a minute.</div>`;
    return;
  }
  const m = (label, val, mint) => `<div class="metric-card"><div class="metric-label">${label}</div><div class="metric-val ${mint ? "mint " : ""}num">${val}</div></div>`;
  stats.innerHTML =
    m("Cost", `£${sq.cost.toFixed(1)}m <span class="of">of £${sq.budget.toFixed(1)}m</span>`) +
    m("XI xPts (with captain)", sq.xi_xpts, true) +
    m("Squad xPts (15)", sq.squad_xpts, true) +
    m("Formation", sq.formation);
  pitch.innerHTML = pitchHTML(sq.xi, DASH.best_xi.captain_id, DASH.best_xi.vice_id);
  bench.innerHTML = sq.bench.map(p => renderJerseyCard(p, null, null)).join("");
}

async function loadPlayers() {
  const body = document.getElementById("playersBody");
  body.innerHTML = Array.from({ length: 6 }, () => `<tr><td colspan="7"><span class="skel"></span></td></tr>`).join("");
  const params = new URLSearchParams();
  if (REF_ID) params.set("ref_id", REF_ID);
  if (PHONE) params.set("phone", PHONE);
  const qs = params.toString();
  try {
    PL = await fetchJSON(qs ? `/api/players?${qs}` : "/api/players", 4);
  } catch (e) {
    body.innerHTML = `<tr><td colspan="7" style="color:var(--muted);">Couldn’t load players. Check your connection and reopen this page.</td></tr>`;
    return;
  }
  const sel = document.getElementById("plTeam");
  if (sel.options.length <= 1) PL.teams.forEach(t => sel.add(new Option(t.name, t.id)));
  document.getElementById("plBadge").textContent = PL.is_pro ? "PRO UNLOCKED" : `TOP ${PL.free_rows} FREE`;
  document.getElementById("plNote").style.display = PL.is_pro ? "none" : "block";
  plRender(true);
}

function plMore() { PL_SHOWN += 40; plRender(false); }

function plRender(reset) {
  if (!PL) return;
  if (reset) PL_SHOWN = 40;
  const q = document.getElementById("plSearch").value.trim().toLowerCase();
  const pos = document.getElementById("plPos").value;
  const team = document.getElementById("plTeam").value;
  const maxP = parseFloat(document.getElementById("plMaxPrice").value) || 999;
  const sort = document.getElementById("plSort").value;
  const rows = PL.players.filter(p =>
    (!q || p.name.toLowerCase().includes(q) || p.team.toLowerCase().includes(q)) &&
    (!pos || p.pos === pos) && (!team || String(p.team_id) === team) && p.price <= maxP);
  rows.sort((a, b) => {
    const x = a[sort], y = b[sort];
    if (x == null && y == null) return 0;
    if (x == null) return 1;
    if (y == null) return -1;
    return y - x;
  });
  document.getElementById("plCount").textContent = `${rows.length} players`;
  document.getElementById("playersBody").innerHTML = rows.length
    ? rows.slice(0, PL_SHOWN).map(p => `
      <tr class="clickable" tabindex="0" onclick="openPlayer(${p.id})" onkeydown="if(event.key==='Enter')openPlayer(${p.id})">
        <td><strong>${esc(p.name)}</strong> <span style="color:var(--muted);font-size:0.76rem;">${esc(p.team)}</span></td>
        <td>${p.pos}</td>
        <td class="num">£${p.price.toFixed(1)}m</td>
        <td class="num">${p.selected_by}%</td>
        <td class="num">${p.form}</td>
        <td>${esc(p.opp)} <span class="fdr sm fdr-${p.fdr}">${p.fdr}</span></td>
        <td class="num">${p.xpts == null ? `<span class="pill pro">Pro</span>` : `<strong>${p.xpts}</strong>`}</td>
      </tr>`).join("")
    : `<tr><td colspan="7" style="color:var(--muted);">No players match those filters.</td></tr>`;
  document.getElementById("plMore").style.display = rows.length > PL_SHOWN ? "inline-flex" : "none";
}

function openPlayer(id) {
  const p = PL && PL.players.find(x => x.id === id);
  if (!p) return;
  document.getElementById("playerTitle").textContent = `${p.name} · ${p.team}`;
  const stat = (l, v) => `<div class="metric-card"><div class="metric-label">${l}</div><div class="metric-val num" style="font-size:1.05rem;">${v}</div></div>`;
  let breakdown;
  if (p.xpts == null) {
    breakdown = `<div class="lock-banner" style="display:flex;"><div><strong>xPts breakdown is Pro</strong><div style="font-size:0.82rem;color:var(--muted);">Unlock this Gameweek to see how every player’s xPts is built.</div></div><button class="btn btn-primary" onclick="closeModals();openPayModal()">Unlock</button></div>`;
  } else if (p.fixture_count === 0) {
    breakdown = `<p class="note">Blank Gameweek: no fixture, so xPts is 0.</p>`;
  } else {
    const blend = p.ep_next * 0.65 + p.form * 0.35;
    const mult = FDR_MULT[p.fdr] ?? 1;
    breakdown = `<ul class="perks-list">
      <li>FPL expected points <strong>${p.ep_next}</strong> × 65% + form <strong>${p.form}</strong> × 35% = ${blend.toFixed(2)}</li>
      <li>Fixture ${esc(p.opp)} (FDR ${p.fdr}): × ${mult}</li>
      <li>Chance of playing: × ${p.chance}%</li>
      <li><strong>= ${p.xpts} xPts</strong></li></ul>`;
  }
  const fx = (PL.fixtures && PL.fixtures[String(p.team_id)]) || [];
  document.getElementById("playerDetail").innerHTML = `
    <div class="detail-grid">
      ${stat("Price", `£${p.price.toFixed(1)}m`)}
      ${stat("Owned by", `${p.selected_by}%`)}
      ${stat("xPts (next GW)", p.xpts == null ? "Pro" : p.xpts)}
      ${stat("Chance of playing", `${p.chance}%`)}
    </div>
    ${breakdown}
    <div class="metric-label" style="margin:10px 0 4px;">Next 5 fixtures</div>
    <div class="outlook">${fx.length ? outlookChips(fx) : `<span class="note">No fixtures listed.</span>`}</div>
    ${p.news ? `<p class="note">News: ${esc(p.news)}</p>` : ""}`;
  document.getElementById("playerModal").classList.add("open");
}

async function loadAccuracy() {
  const body = document.getElementById("accBody");
  const sum = document.getElementById("accSummary");
  try {
    const a = await fetchJSON("/api/accuracy", 3);
    if (!a.rows.length) {
      sum.innerHTML = "";
      body.innerHTML = `<tr><td colspan="5" style="color:var(--muted);">Tracking starts with this Gameweek. Results appear here once FPL finalises the points.</td></tr>`;
      return;
    }
    const m = (label, val) => `<div class="metric-card"><div class="metric-label">${label}</div><div class="metric-val mint num">${val}</div></div>`;
    sum.innerHTML = a.settled
      ? m("Settled weeks", a.settled) + m("Avg predicted / scored", `${a.avg_predicted} / ${a.avg_actual}`) + m("Picks with 6+ pts", `${a.hits} of ${a.settled}`)
      : m("Settled weeks", 0) + m("Picks logged", a.rows.length) + m("Status", "Awaiting results");
    body.innerHTML = a.rows.map(r => {
      const done = r.actual_points !== null && r.actual_points !== undefined;
      return `<tr>
        <td class="num">GW${r.gw}</td>
        <td><strong>${esc(r.player_name)}</strong> <span style="color:var(--muted);font-size:0.76rem;">${esc(r.team)}</span></td>
        <td class="num">${Number(r.predicted_xpts).toFixed(1)}</td>
        <td class="num">${done ? `<strong>${r.actual_points}</strong>` : "Pending"}</td>
        <td>${done ? (r.actual_points >= 6 ? "✓" : "✗") : "–"}</td>
      </tr>`;
    }).join("");
  } catch (e) {
    body.innerHTML = `<tr><td colspan="5" style="color:var(--muted);">Accuracy log is unavailable right now.</td></tr>`;
  }
}

document.addEventListener("keydown", e => { if (e.key === "Escape") closeModals(); });
document.querySelectorAll(".modal-backdrop").forEach(b => b.addEventListener("click", e => { if (e.target === b) closeModals(); }));

async function analyzeMyTeam() {
  const tid = document.getElementById("teamIdInput").value.trim();
  const out = document.getElementById("myTeamResult");
  if (!tid) {
    out.textContent = "Please enter a valid numeric FPL Team ID.";
    return;
  }
  out.textContent = "Loading your squad, chip history, and rating it against the Optimal Best XI...";
  const params = new URLSearchParams();
  if (REF_ID) params.set("ref_id", REF_ID);
  if (PHONE) params.set("phone", PHONE);
  const qs = params.toString() ? `?${params.toString()}` : "";

  const res = await fetch(`/api/my-team/${tid}${qs}`).then(r => r.json());
  if (!res.ok) {
    out.innerHTML = `<span style="color:#ff85a8;">${res.error}</span>`;
    if (res.locked) openRestoreModal();
    return;
  }

  const availPills = (res.available_chips || []).length
    ? res.available_chips.map(c => `<span class="pill pro">${c}</span>`).join("")
    : `<span class="pill used">No chips left this half</span>`;
  const usedPills = (res.used_chips || []).map(c => `<span class="pill used">Used: ${c}</span>`).join("");

  out.innerHTML = `
    <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px;margin-top:8px;">
      <div class="metric-card">
        <div class="metric-label">Squad Rating vs Optimal</div>
        <div class="metric-val mint num">${res.squad_rating}% <span style="font-size:0.8rem;color:var(--muted);">(${res.squad_xpts} / ${res.optimal_xpts} xPts)</span></div>
      </div>
      <div class="metric-card">
        <div class="metric-label">Manager &amp; Bank</div>
        <div class="metric-val" style="font-size:1rem;">${res.team_name} <span style="font-size:0.8rem;color:var(--muted);">(£${res.bank.toFixed(1)}m ITB)</span></div>
      </div>
      <div class="metric-card">
        <div class="metric-label">Recommended Captain</div>
        <div class="metric-val mint" style="font-size:1rem;">${res.recommended_captain ? res.recommended_captain.name + " (" + res.recommended_captain.xpts + " xPts)" : "N/A"}</div>
      </div>
      <div class="metric-card">
        <div class="metric-label">Suggested Transfer (Within Budget)</div>
        <div class="metric-val" style="font-size:0.95rem;">Out: ${res.transfer_out ? res.transfer_out.name : "-"} → In: ${res.transfer_in ? res.transfer_in.name : "-"}</div>
      </div>
    </div>

    <div class="metric-card" style="margin-top:12px;">
      <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
        <div class="metric-label">Chip Strategy Call</div>
        <span class="pill pro">${res.recommended_chip}</span>
      </div>
      <div style="font-size:0.9rem;margin-top:6px;color:var(--text);">${res.chip_advice}</div>
      <div style="font-size:0.76rem;color:var(--muted-soft);margin-top:8px;">Bench Projected Output: <strong style="color:var(--text);">${res.bench_xpts} xPts</strong></div>
      <div class="chip-pills">${availPills}${usedPills}</div>
    </div>
  `;
}

showView(location.hash.slice(1) || "hub");
paintSkeletons();
loadDashboard();
loadAccuracy();
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
def home():
    return HTML_PAGE