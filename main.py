import os
import re
import time
import json
import random
import sqlite3
import logging
from pathlib import Path
from datetime import datetime, timezone
from typing import Optional

import requests
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from database import (
    DB_PATH,
    init_db,
    register_user,
    login_user,
    get_user_by_token,
    save_team_id,
    record_payment,
    mark_payment_paid,
    check_access,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("chipped")

app = FastAPI(title="Chipped — FPL xPts, Best XI & Squad Advisor")

STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# Environment configuration
PAYMENT_PROVIDER = os.getenv("PAYMENT_PROVIDER", "DEMO").upper()
PAYSTACK_SECRET_KEY = os.getenv("PAYSTACK_SECRET_KEY", "")
INTASEND_SECRET_KEY = os.getenv("INTASEND_SECRET_KEY", "")
UNLOCK_PRICE_KES = int(os.getenv("UNLOCK_PRICE_KES", "20"))
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "chipped_secret_2026")

AT_USERNAME = os.getenv("AT_USERNAME", "")
AT_API_KEY = os.getenv("AT_API_KEY", "")
AT_SENDER_ID = os.getenv("AT_SENDER_ID", "")

SUPPORT_WHATSAPP = os.getenv("SUPPORT_WHATSAPP", "")
SUPPORT_EMAIL = os.getenv("SUPPORT_EMAIL", "support@chipped.co.ke")
SOCIAL_X_URL = os.getenv("SOCIAL_X_URL", "")

FPL_BOOTSTRAP_URL = "https://fantasy.premierleague.com/api/bootstrap-static/"
FPL_FIXTURES_URL = "https://fantasy.premierleague.com/api/fixtures/"

STATE = {
    "next_gw": 1,
    "deadline_time": "",
    "players": [],
    "teams": {},
    "fixtures": [],
    "last_sync": 0,
}


def ensure_extra_tables():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS otp_codes (
            phone TEXT PRIMARY KEY,
            code TEXT NOT NULL,
            expires_at REAL NOT NULL
        )
        """
    )
    conn.commit()
    conn.close()


def normalize_ke_phone(raw: str) -> str:
    digits = re.sub(r"\D+", "", raw or "")
    if digits.startswith("0") and len(digits) == 10:
        return "254" + digits[1:]
    if digits.startswith("254") and len(digits) == 12:
        return digits
    if len(digits) == 9 and digits[0] in ("7", "1"):
        return "254" + digits
    return ""


def sync_fpl_data(force: bool = False):
    now = time.time()
    if not force and STATE["players"] and (now - STATE["last_sync"] < 600):
        return
    try:
        boot = requests.get(FPL_BOOTSTRAP_URL, timeout=15).json()
        events = boot.get("events", [])
        next_ev = next((e for e in events if e.get("is_next")), None) or next(
            (e for e in events if e.get("is_current")), events[0] if events else {"id": 1, "deadline_time": ""}
        )
        STATE["next_gw"] = next_ev.get("id", 1)
        STATE["deadline_time"] = next_ev.get("deadline_time", "")

        teams = {
            t["id"]: {
                "id": t["id"],
                "name": t["name"],
                "short": t["short_name"],
                "strength_att_h": t.get("strength_attack_home", 1100),
                "strength_att_a": t.get("strength_attack_away", 1100),
                "strength_def_h": t.get("strength_defence_home", 1100),
                "strength_def_a": t.get("strength_defence_away", 1100),
            }
            for t in boot.get("teams", [])
        }
        STATE["teams"] = teams

        fixtures = requests.get(f"{FPL_FIXTURES_URL}?event={STATE['next_gw']}", timeout=15).json()
        STATE["fixtures"] = fixtures

        team_fdr = {}
        team_opp = {}
        for fx in fixtures:
            h, a = fx.get("team_h"), fx.get("team_a")
            if h in teams and a in teams:
                team_fdr[h] = fx.get("team_h_difficulty", 3)
                team_opp[h] = f"{teams[a]['short']} (H)"
                team_fdr[a] = fx.get("team_a_difficulty", 3)
                team_opp[a] = f"{teams[h]['short']} (A)"

        pos_map = {1: "GKP", 2: "DEF", 3: "MID", 4: "FWD"}
        players = []
        for el in boot.get("elements", []):
            chance = el.get("chance_of_playing_next_round")
            if chance is None:
                chance = 100 if el.get("status") == "a" else 50
            ep = float(el.get("ep_next") or 0.0)
            form = float(el.get("form") or 0.0)
            fdr = team_fdr.get(el["team"], 3)
            fdr_mult = {1: 1.18, 2: 1.09, 3: 1.0, 4: 0.91, 5: 0.82}.get(fdr, 1.0)
            xpts = round(((ep * 0.65) + (form * 0.35)) * fdr_mult * (chance / 100.0), 2)
            players.append(
                {
                    "id": el["id"],
                    "name": el["web_name"],
                    "full_name": f"{el['first_name']} {el['second_name']}",
                    "team_id": el["team"],
                    "team": teams.get(el["team"], {}).get("short", "UNK"),
                    "pos": pos_map.get(el["element_type"], "MID"),
                    "price": round(el.get("now_cost", 50) / 10.0, 1),
                    "form": form,
                    "ep_next": ep,
                    "xpts": xpts,
                    "selected_by": float(el.get("selected_by_percent") or 0.0),
                    "status": el.get("status", "a"),
                    "news": el.get("news", ""),
                    "chance": chance,
                    "opp": team_opp.get(el["team"], "TBD"),
                    "fdr": fdr,
                }
            )
        players.sort(key=lambda x: x["xpts"], reverse=True)
        STATE["players"] = players
        STATE["last_sync"] = now
    except Exception as exc:
        logger.warning("FPL sync warning: %s", exc)


@app.on_event("startup")
def on_startup():
    init_db()
    ensure_extra_tables()
    sync_fpl_data(force=True)


# --- Request Models ---
class OtpRequest(BaseModel):
    phone: str


class RegisterRequest(BaseModel):
    phone: str
    otp: str
    password: str
    fpl_team_id: Optional[int] = None


class LoginRequest(BaseModel):
    phone: str
    password: str


class TeamSaveRequest(BaseModel):
    fpl_team_id: int


class StkRequest(BaseModel):
    phone: str
    gw: Optional[int] = None


# --- Auth & OTP Endpoints ---
@app.post("/api/auth/request-otp")
def api_request_otp(req: OtpRequest):
    phone_254 = normalize_ke_phone(req.phone)
    if not phone_254:
        return {"ok": False, "error": "Enter a valid Kenyan mobile number (e.g. 0712345678)."}

    code = f"{random.randint(100000, 999999)}"
    expires_at = time.time() + 300

    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.execute(
        "INSERT OR REPLACE INTO otp_codes (phone, code, expires_at) VALUES (?, ?, ?)",
        (phone_254, code, expires_at),
    )
    conn.commit()
    conn.close()

    sms_sent = False
    if AT_USERNAME and AT_API_KEY:
        try:
            url = (
                "https://api.sandbox.africastalking.com/version1/messaging"
                if AT_USERNAME == "sandbox"
                else "https://api.africastalking.com/version1/messaging"
            )
            payload = {
                "username": AT_USERNAME,
                "to": f"+{phone_254}",
                "message": f"Your Chipped verification code is {code}. Expires in 5 minutes.",
            }
            if AT_SENDER_ID:
                payload["from"] = AT_SENDER_ID
            resp = requests.post(
                url,
                data=payload,
                headers={"apiKey": AT_API_KEY, "Accept": "application/json"},
                timeout=12,
            )
            sms_sent = resp.status_code in (200, 201)
        except Exception as exc:
            logger.warning("Africa's Talking SMS error: %s", exc)

    res = {
        "ok": True,
        "phone": phone_254,
        "sms_sent": sms_sent,
        "message": f"OTP sent to +{phone_254}" if sms_sent else "OTP generated (test mode active).",
    }
    if not sms_sent:
        res["dev_otp"] = code
    return res


@app.post("/api/auth/register")
def api_register(req: RegisterRequest):
    phone_254 = normalize_ke_phone(req.phone)
    if not phone_254:
        return {"ok": False, "error": "Invalid Kenyan mobile number."}
    if len(req.password or "") < 4:
        return {"ok": False, "error": "Password must be at least 4 characters."}

    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute("SELECT * FROM otp_codes WHERE phone = ?", (phone_254,))
    row = cur.fetchone()
    if not row or row["code"] != (req.otp or "").strip():
        conn.close()
        return {"ok": False, "error": "Invalid verification code."}
    if time.time() > row["expires_at"]:
        conn.close()
        return {"ok": False, "error": "Verification code expired. Request a new OTP."}

    cur.execute("DELETE FROM otp_codes WHERE phone = ?", (phone_254,))
    conn.commit()
    conn.close()

    return register_user(phone_254, req.password, req.fpl_team_id)


@app.post("/api/auth/login")
def api_login(req: LoginRequest):
    phone_254 = normalize_ke_phone(req.phone) or (req.phone or "").strip().lower()
    if not phone_254 or not req.password:
        return {"ok": False, "error": "Enter your phone number and password."}
    return login_user(phone_254, req.password)


@app.get("/api/auth/me")
def api_me(authorization: Optional[str] = Header(None)):
    token = authorization.replace("Bearer ", "") if authorization else None
    user = get_user_by_token(token)
    if not user:
        return {"authenticated": False}
    return {
        "authenticated": True,
        "user": {
            "id": user["id"],
            "identifier": user["identifier"],
            "fpl_team_id": user["fpl_team_id"],
            "paid_gw": user["paid_gw"],
        },
    }


@app.post("/api/user/team")
def api_save_team(req: TeamSaveRequest, authorization: Optional[str] = Header(None)):
    token = authorization.replace("Bearer ", "") if authorization else None
    user = get_user_by_token(token)
    if not user:
        raise HTTPException(status_code=401, detail="Sign in required.")
    save_team_id(user["id"], req.fpl_team_id)
    return {"ok": True, "fpl_team_id": req.fpl_team_id}


# --- FPL Data & Pro Endpoints ---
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


@app.get("/api/dashboard")
def api_dashboard(ref_id: Optional[str] = None, authorization: Optional[str] = Header(None)):
    sync_fpl_data()
    token = authorization.replace("Bearer ", "") if authorization else None
    user = get_user_by_token(token)
    gw = STATE["next_gw"]
    is_pro = check_access(token, ref_id, gw)

    players = STATE["players"]
    best = build_best_xi(players)
    injuries = [p for p in players if p["chance"] < 100 and p["selected_by"] >= 3.0][:12]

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

    # Preview-first payload: top 6 public xPts + blurred/masked Pro XI if locked
    public_top = players[:6]
    pro_xi = best["xi"] if is_pro else [
        {
            "id": p["id"],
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

    return {
        "gw": gw,
        "deadline_time": STATE["deadline_time"],
        "price_kes": UNLOCK_PRICE_KES,
        "payment_provider": PAYMENT_PROVIDER,
        "is_pro": is_pro,
        "user": {
            "id": user["id"],
            "identifier": user["identifier"],
            "fpl_team_id": user["fpl_team_id"],
            "paid_gw": user["paid_gw"],
        }
        if user
        else None,
        "public_top": public_top,
        "best_xi": {
            "xi": pro_xi,
            "captain_id": best["captain_id"],
            "vice_id": best["vice_id"],
            "total_xpts": best["total_xpts"],
        },
        "fixtures": fixtures_view,
        "injuries": injuries,
        "support": {
            "whatsapp": SUPPORT_WHATSAPP,
            "email": SUPPORT_EMAIL,
            "x_url": SOCIAL_X_URL,
        },
    }


@app.get("/api/my-team/{team_id}")
def api_my_team(team_id: int, ref_id: Optional[str] = None, authorization: Optional[str] = Header(None)):
    sync_fpl_data()
    token = authorization.replace("Bearer ", "") if authorization else None
    gw = STATE["next_gw"]
    if not check_access(token, ref_id, gw):
        return {"ok": False, "locked": True, "error": f"Unlock Pro (KES {UNLOCK_PRICE_KES}) to analyze your squad."}

    try:
        entry = requests.get(f"https://fantasy.premierleague.com/api/entry/{team_id}/", timeout=12).json()
        current_ev = entry.get("current_event") or max(1, gw - 1)
        picks_data = requests.get(
            f"https://fantasy.premierleague.com/api/entry/{team_id}/event/{current_ev}/picks/", timeout=12
        ).json()
        player_map = {p["id"]: p for p in STATE["players"]}
        squad = []
        for pk in picks_data.get("picks", []):
            pl = player_map.get(pk["element"])
            if pl:
                squad.append({**pl, "multiplier": pk["multiplier"], "is_captain": pk["is_captain"]})

        squad_sorted = sorted(squad, key=lambda x: x["xpts"], reverse=True)
        weakest = sorted(squad, key=lambda x: x["xpts"])[0] if squad else None
        upgrade = None
        if weakest:
            squad_ids = {s["id"] for s in squad}
            candidates = [
                p
                for p in STATE["players"]
                if p["pos"] == weakest["pos"]
                and p["id"] not in squad_ids
                and p["price"] <= weakest["price"] + 1.0
                and p["chance"] >= 75
            ]
            if candidates:
                upgrade = candidates[0]

        bank = round((picks_data.get("entry_history", {}).get("bank", 0)) / 10.0, 1)
        chip_advice = (
            "Hold Wildcard/Free Hit unless you have 3+ flagged starters."
            if sum(1 for s in squad if s["chance"] < 75) < 3
            else "3+ squad flags detected — consider Free Hit or Wildcard before deadline."
        )

        return {
            "ok": True,
            "manager": f"{entry.get('player_first_name', '')} {entry.get('player_last_name', '')}".strip(),
            "team_name": entry.get("name", f"Team #{team_id}"),
            "overall_rank": entry.get("summary_overall_rank"),
            "bank": bank,
            "squad": squad,
            "recommended_captain": squad_sorted[0] if squad_sorted else None,
            "transfer_out": weakest,
            "transfer_in": upgrade,
            "chip_advice": chip_advice,
        }
    except Exception as exc:
        return {"ok": False, "error": f"Could not load FPL Team #{team_id}: {exc}"}


# --- Paystack & Payment Endpoints ---
@app.post("/api/pay/stk-push")
def api_stk_push(req: StkRequest, authorization: Optional[str] = Header(None)):
    token = authorization.replace("Bearer ", "") if authorization else None
    user = get_user_by_token(token)
    if not user:
        return {"ok": False, "auth_required": True, "error": "Please log in or register first."}

    phone_254 = normalize_ke_phone(req.phone or user["identifier"])
    if not phone_254:
        return {"ok": False, "error": "Enter a valid Kenyan M-Pesa number (07... or 2547...)."}

    gw = req.gw or STATE["next_gw"]
    ref_id = f"CHIP_{gw}_{user['id']}_{int(time.time())}"

    if PAYMENT_PROVIDER == "DEMO":
        record_payment(ref_id, user["id"], phone_254, gw, UNLOCK_PRICE_KES)
        mark_payment_paid(ref_id)
        return {
            "ok": True,
            "mode": "DEMO",
            "ref_id": ref_id,
            "paid": True,
            "message": f"Demo mode: Pro unlocked for GW{gw}!",
        }

    if PAYMENT_PROVIDER == "PAYSTACK":
        if not PAYSTACK_SECRET_KEY:
            return {"ok": False, "error": "PAYSTACK_SECRET_KEY is not configured on the server."}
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
                    "mobile_money": {
                        "phone": f"+{phone_254}",
                        "provider": "mpesa",
                    },
                },
                timeout=20,
            ).json()

            if res.get("status"):
                record_payment(ref_id, user["id"], phone_254, gw, UNLOCK_PRICE_KES)
                return {
                    "ok": True,
                    "mode": "PAYSTACK",
                    "ref_id": ref_id,
                    "paid": False,
                    "message": res.get("data", {}).get(
                        "display_text", f"Payment prompt sent to +{phone_254}. Enter your PIN to unlock Pro."
                    ),
                }
            return {"ok": False, "error": res.get("message", "Paystack charge request failed.")}
        except Exception as exc:
            return {"ok": False, "error": f"Paystack connection error: {exc}"}

    return {"ok": False, "error": f"Unsupported PAYMENT_PROVIDER: {PAYMENT_PROVIDER}"}


@app.post("/api/payments/stk-callback")
async def payment_webhook_callback(payload: dict, ref: Optional[str] = None):
    if payload.get("event") == "charge.success":
        ps_ref = payload.get("data", {}).get("reference")
        if ps_ref:
            mark_payment_paid(ps_ref)
    if ref:
        mark_payment_paid(ref)
    return {"status": "ok"}


@app.get("/api/pay/status/{ref_id}")
def api_pay_status(ref_id: str, authorization: Optional[str] = Header(None)):
    token = authorization.replace("Bearer ", "") if authorization else None
    paid = check_access(token, ref_id, STATE["next_gw"])

    if not paid and PAYMENT_PROVIDER == "PAYSTACK" and PAYSTACK_SECRET_KEY:
        try:
            verify = requests.get(
                f"https://api.paystack.co/transaction/verify/{ref_id}",
                headers={"Authorization": f"Bearer {PAYSTACK_SECRET_KEY}"},
                timeout=10,
            ).json()
            if verify.get("status") and verify.get("data", {}).get("status") == "success":
                mark_payment_paid(ref_id)
                paid = True
        except Exception:
            pass

    return {"paid": paid}


# --- Original Slate/Emerald/Cyan Matchday Frontend with Chipped Symbol ---
HTML_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Chipped — FPL xPts, Best XI & Squad Advisor</title>
<link rel="icon" type="image/jpeg" href="/static/hero.jpg" />
<style>
  :root {
    --bg: #070b14;
    --bg-elevated: #0e1525;
    --bg-card: #121b2e;
    --bg-card-hover: #17233b;
    --border: rgba(148, 163, 184, 0.14);
    --border-accent: rgba(16, 185, 129, 0.42);
    --text: #f1f5f9;
    --muted: #94a3b8;
    --emerald: #10b981;
    --emerald-bright: #34d399;
    --cyan: #22d3ee;
    --amber: #f59e0b;
    --rose: #f43f5e;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
    background:
      radial-gradient(900px 420px at 15% -5%, rgba(16, 185, 129, 0.14), transparent 60%),
      radial-gradient(750px 380px at 90% 0%, rgba(34, 211, 238, 0.10), transparent 55%),
      var(--bg);
    color: var(--text);
    min-height: 100vh;
    line-height: 1.5;
  }
  .num { font-variant-numeric: tabular-nums; }
  .container { max-width: 1120px; margin: 0 auto; padding: 0 18px 64px; }

  /* Top Navigation */
  .topbar {
    position: sticky; top: 0; z-index: 40;
    backdrop-filter: blur(14px);
    background: rgba(7, 11, 20, 0.84);
    border-bottom: 1px solid var(--border);
  }
  .topbar-inner {
    max-width: 1120px; margin: 0 auto; padding: 14px 18px;
    display: flex; align-items: center; justify-content: space-between; gap: 12px;
  }
  .brand { display: flex; align-items: center; gap: 10px; font-weight: 800; font-size: 1.25rem; letter-spacing: -0.02em; }
  .brand-badge {
    width: 36px; height: 36px; border-radius: 10px; overflow: hidden;
    border: 1.5px solid var(--border-accent);
    background: linear-gradient(135deg, var(--emerald), var(--cyan));
    display: grid; place-items: center;
    box-shadow: 0 6px 20px rgba(16, 185, 129, 0.25);
  }
  .brand-badge img { width: 100%; height: 100%; object-fit: cover; display: block; }
  .brand span.sub { font-size: 0.72rem; font-weight: 700; color: var(--emerald-bright); background: rgba(16,185,129,0.12); padding: 2px 8px; border-radius: 999px; border: 1px solid var(--border-accent); }
  .nav-actions { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }

  /* Buttons */
  .btn {
    border: 1px solid var(--border); background: var(--bg-card); color: var(--text);
    padding: 9px 15px; border-radius: 10px; font-weight: 600; font-size: 0.88rem;
    cursor: pointer; transition: all 0.16s ease; display: inline-flex; align-items: center; gap: 7px;
  }
  .btn:hover { background: var(--bg-card-hover); border-color: rgba(148,163,184,0.3); }
  .btn-primary {
    background: linear-gradient(135deg, var(--emerald), #059669);
    color: #03150e; border: none; font-weight: 800;
    box-shadow: 0 8px 24px rgba(16, 185, 129, 0.28);
  }
  .btn-primary:hover { filter: brightness(1.06); transform: translateY(-1px); }
  .btn-ghost { background: transparent; }

  /* Hero Preview Strip */
  .hero {
    margin-top: 22px; padding: 24px; border-radius: 18px;
    background: linear-gradient(145deg, rgba(18, 27, 46, 0.95), rgba(11, 18, 32, 0.98));
    border: 1px solid var(--border);
    box-shadow: 0 20px 50px rgba(0, 0, 0, 0.35);
    display: grid; grid-template-columns: 1.35fr 1fr; gap: 20px; align-items: center;
  }
  @media (max-width: 820px) { .hero { grid-template-columns: 1fr; } }
  .hero-kicker {
    display: inline-flex; align-items: center; gap: 8px; font-size: 0.78rem; font-weight: 700;
    color: var(--cyan); text-transform: uppercase; letter-spacing: 0.06em; margin-bottom: 8px;
  }
  .hero-symbol {
    width: 24px; height: 24px; border-radius: 6px; object-fit: cover;
    border: 1px solid var(--border-accent);
  }
  .hero h1 { font-size: clamp(1.45rem, 2.7vw, 2.05rem); line-height: 1.18; letter-spacing: -0.02em; margin-bottom: 10px; }
  .hero p { color: var(--muted); font-size: 0.94rem; max-width: 56ch; margin-bottom: 16px; }
  .hero-cta-row { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }

  .gw-box {
    background: rgba(7, 11, 20, 0.65); border: 1px solid var(--border); border-radius: 14px; padding: 16px;
    display: grid; grid-template-columns: repeat(2, 1fr); gap: 12px;
  }
  .stat-tile { background: var(--bg-card); border: 1px solid var(--border); border-radius: 11px; padding: 12px; }
  .stat-label { font-size: 0.74rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; }
  .stat-val { font-size: 1.25rem; font-weight: 800; margin-top: 2px; color: var(--text); }
  .stat-val.accent { color: var(--emerald-bright); }

  /* Tabs */
  .tabs { display: flex; gap: 8px; margin: 22px 0 16px; overflow-x: auto; padding-bottom: 4px; }
  .tab-btn {
    padding: 9px 16px; border-radius: 10px; border: 1px solid var(--border);
    background: var(--bg-elevated); color: var(--muted); font-weight: 700; font-size: 0.88rem; cursor: pointer;
    white-space: nowrap;
  }
  .tab-btn.active {
    background: rgba(16, 185, 129, 0.14); color: var(--emerald-bright); border-color: var(--border-accent);
  }
  .panel { display: none; }
  .panel.active { display: block; }

  /* Cards & Tables */
  .grid-2 { display: grid; grid-template-columns: 1.2fr 0.8fr; gap: 18px; }
  @media (max-width: 860px) { .grid-2 { grid-template-columns: 1fr; } }
  .card {
    background: var(--bg-card); border: 1px solid var(--border); border-radius: 16px; padding: 18px;
  }
  .card-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 14px; gap: 10px; }
  .card-title { font-size: 1.02rem; font-weight: 800; }
  .pill { font-size: 0.74rem; font-weight: 700; padding: 3px 9px; border-radius: 999px; background: rgba(34,211,238,0.12); color: var(--cyan); }
  .pill.pro { background: rgba(16,185,129,0.15); color: var(--emerald-bright); }

  table { width: 100%; border-collapse: collapse; font-size: 0.88rem; }
  th { text-align: left; color: var(--muted); font-size: 0.74rem; text-transform: uppercase; padding: 8px 6px; border-bottom: 1px solid var(--border); }
  td { padding: 10px 6px; border-bottom: 1px solid rgba(148,163,184,0.08); }
  tr:last-child td { border-bottom: none; }

  .fdr { display: inline-block; min-width: 24px; text-align: center; padding: 2px 7px; border-radius: 6px; font-weight: 800; font-size: 0.76rem; }
  .fdr-1, .fdr-2 { background: rgba(16, 185, 129, 0.2); color: #6ee7b7; }
  .fdr-3 { background: rgba(148, 163, 184, 0.2); color: #e2e8f0; }
  .fdr-4, .fdr-5 { background: rgba(244, 63, 94, 0.22); color: #fda4af; }

  /* Pitch Grid */
  .pitch {
    background:
      repeating-linear-gradient(180deg, rgba(16,185,129,0.09) 0px, rgba(16,185,129,