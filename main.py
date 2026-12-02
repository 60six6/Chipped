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
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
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

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
TEMPLATE_PATH = os.path.join(BASE_DIR, "templates", "index.html")

PAYMENT_PROVIDER = os.getenv("PAYMENT_PROVIDER", "DEMO").upper()
PAYSTACK_SECRET_KEY = os.getenv("PAYSTACK_SECRET_KEY", "").strip()
UNLOCK_PRICE_KES = int(os.getenv("UNLOCK_PRICE_KES", "20"))

SUPPORT_WHATSAPP = os.getenv("SUPPORT_WHATSAPP", "")
SUPPORT_EMAIL = os.getenv("SUPPORT_EMAIL", "support@chipped.co.ke")
SOCIAL_X_URL = os.getenv("SOCIAL_X_URL", "")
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

if os.path.isdir(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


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
        return {
            "id": p["id"], "name": p["name"], "team": p["team"], "pos": p["pos"], "price": p["price"],
            "xpts": p["xpts"], "opp": p["opp"], "fdr": p["fdr"], "locked": False,
        }

    def masked(p, i):
        return {
            "id": -(i + 1), "name": "PRO PICK", "team": "•••", "pos": p["pos"], "price": p["price"],
            "xpts": p["xpts"], "opp": "Unlock Pro", "fdr": p["fdr"], "locked": True,
        }

    if is_pro:
        xi_v = [full(p) for p in xi]
        bench_v = [full(p) for p in sd["bench"]]
    else:
        xi_v = [full(p) if i < 2 else masked(p, i) for i, p in enumerate(xi)]
        bench_v = [masked(p, 100 + i) for i, p in enumerate(sd["bench"])]
    return {
        "xi": xi_v, "bench": bench_v, "formation": sd["formation"], "cost": sd["cost"],
        "budget": sd["budget"], "xi_xpts": sd["xi_xpts"], "squad_xpts": sd["squad_xpts"],
    }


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


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    logo_path = os.path.join(STATIC_DIR, "logo.jpg")
    if os.path.isfile(logo_path):
        return FileResponse(logo_path, media_type="image/jpeg")
    raise HTTPException(status_code=404, detail="Logo not found")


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
        rows.sort(key=lambda r: r["id"])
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


@app.get("/", response_class=HTMLResponse)
def home():
    if not os.path.isfile(TEMPLATE_PATH):
        raise HTTPException(status_code=500, detail="Frontend template missing at templates/index.html")
    with open(TEMPLATE_PATH, "r", encoding="utf-8") as f:
        return HTMLResponse(content=f.read())