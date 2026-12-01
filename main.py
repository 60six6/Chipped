import os
import re
import time
import json
import random
import sqlite3
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Optional

import requests
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse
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


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    ensure_extra_tables()
    sync_fpl_data(force=True)
    yield


app = FastAPI(title="Chipped — FPL xPts, Best XI & Squad Advisor", lifespan=lifespan)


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


# --- Fantasy Premier League Styled Matchday Frontend ---
HTML_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Chipped — FPL xPts, Best XI & Squad Advisor</title>
<style>
  :root {
    --fpl-purple: #37003c;
    --fpl-purple-dark: #220026;
    --fpl-purple-deep: #150018;
    --fpl-card: #2b0630;
    --fpl-card-hover: #38093f;
    --fpl-mint: #00ff87;
    --fpl-mint-dim: rgba(0, 255, 135, 0.14);
    --fpl-cyan: #04f5ff;
    --fpl-pink: #ff2882;
    --fpl-amber: #ffbe0b;
    --fpl-rose: #ff3b6b;
    --text: #ffffff;
    --muted: #d4b8dc;
    --border: rgba(255, 255, 255, 0.14);
    --border-mint: rgba(0, 255, 135, 0.48);
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
    background:
      radial-gradient(960px 440px at 12% -8%, rgba(0, 255, 135, 0.18), transparent 60%),
      radial-gradient(820px 420px at 92% -4%, rgba(4, 245, 255, 0.16), transparent 58%),
      linear-gradient(180deg, var(--fpl-purple) 0%, var(--fpl-purple-dark) 48%, var(--fpl-purple-deep) 100%);
    color: var(--text);
    min-height: 100vh;
    line-height: 1.5;
  }
  .num { font-variant-numeric: tabular-nums; }
  .container { max-width: 1120px; margin: 0 auto; padding: 0 18px 64px; }

  .topbar {
    position: sticky; top: 0; z-index: 40;
    backdrop-filter: blur(14px);
    background: rgba(27, 2, 30, 0.88);
    border-bottom: 2px solid var(--fpl-mint);
  }
  .topbar-inner {
    max-width: 1120px; margin: 0 auto; padding: 12px 18px;
    display: flex; align-items: center; justify-content: space-between; gap: 12px;
  }
  .brand { display: flex; align-items: center; gap: 10px; font-weight: 900; font-size: 1.25rem; letter-spacing: -0.02em; }
  .brand-badge {
    width: 34px; height: 34px; border-radius: 8px;
    background: linear-gradient(135deg, var(--fpl-mint), var(--fpl-cyan));
    color: var(--fpl-purple-deep); font-weight: 900; display: grid; place-items: center;
    box-shadow: 0 0 18px rgba(0, 255, 135, 0.35);
  }
  .brand span.sub {
    font-size: 0.7rem; font-weight: 800; color: var(--fpl-purple-deep);
    background: var(--fpl-mint); padding: 2px 8px; border-radius: 4px; text-transform: uppercase;
  }
  .nav-actions { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }

  .btn {
    border: 1px solid var(--border); background: var(--fpl-card); color: var(--text);
    padding: 9px 15px; border-radius: 6px; font-weight: 700; font-size: 0.88rem;
    cursor: pointer; transition: all 0.15s ease; display: inline-flex; align-items: center; gap: 7px;
  }
  .btn:hover { background: var(--fpl-card-hover); border-color: var(--fpl-cyan); }
  .btn-primary {
    background: var(--fpl-mint);
    color: var(--fpl-purple-deep); border: none; font-weight: 900;
    box-shadow: 0 6px 20px rgba(0, 255, 135, 0.28);
  }
  .btn-primary:hover { background: var(--fpl-cyan); transform: translateY(-1px); }
  .btn-ghost { background: transparent; border-color: rgba(255, 255, 255, 0.22); }

  .hero {
    margin-top: 22px; padding: 24px; border-radius: 12px;
    background: linear-gradient(135deg, rgba(55, 0, 60, 0.95), rgba(29, 2, 33, 0.98));
    border: 1px solid var(--border-mint);
    box-shadow: 0 18px 44px rgba(0, 0, 0, 0.45);
    display: grid; grid-template-columns: 1.35fr 1fr; gap: 20px; align-items: center;
  }
  @media (max-width: 820px) { .hero { grid-template-columns: 1fr; } }
  .hero-kicker {
    display: inline-flex; align-items: center; gap: 8px; font-size: 0.76rem; font-weight: 800;
    color: var(--fpl-mint); text-transform: uppercase; letter-spacing: 0.08em; margin-bottom: 8px;
  }
  .hero h1 { font-size: clamp(1.45rem, 2.7vw, 2.05rem); line-height: 1.16; letter-spacing: -0.02em; margin-bottom: 10px; }
  .hero p { color: var(--muted); font-size: 0.94rem; max-width: 56ch; margin-bottom: 16px; }
  .hero-cta-row { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }

  .gw-box {
    background: rgba(21, 0, 24, 0.78); border: 1px solid var(--border); border-radius: 10px; padding: 14px;
    display: grid; grid-template-columns: repeat(2, 1fr); gap: 10px;
  }
  .stat-tile { background: var(--fpl-card); border: 1px solid var(--border); border-radius: 8px; padding: 12px; }
  .stat-label { font-size: 0.72rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.05em; font-weight: 700; }
  .stat-val { font-size: 1.25rem; font-weight: 900; margin-top: 2px; color: var(--text); }
  .stat-val.accent { color: var(--fpl-mint); }

  .tabs { display: flex; gap: 8px; margin: 22px 0 16px; overflow-x: auto; padding-bottom: 4px; }
  .tab-btn {
    padding: 9px 16px; border-radius: 6px; border: 1px solid var(--border);
    background: var(--fpl-card); color: var(--muted); font-weight: 800; font-size: 0.88rem; cursor: pointer;
    white-space: nowrap;
  }
  .tab-btn.active {
    background: var(--fpl-mint); color: var(--fpl-purple-deep); border-color: var(--fpl-mint);
  }
  .panel { display: none; }
  .panel.active { display: block; }

  .grid-2 { display: grid; grid-template-columns: 1.2fr 0.8fr; gap: 18px; }
  @media (max-width: 860px) { .grid-2 { grid-template-columns: 1fr; } }
  .card {
    background: var(--fpl-card); border: 1px solid var(--border); border-radius: 12px; padding: 18px;
  }
  .card-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 14px; gap: 10px; }
  .card-title { font-size: 1.02rem; font-weight: 900; letter-spacing: -0.01em; }
  .pill {
    font-size: 0.72rem; font-weight: 800; padding: 3px 9px; border-radius: 4px;
    background: rgba(4, 245, 255, 0.15); color: var(--fpl-cyan); text-transform: uppercase;
  }
  .pill.pro { background: var(--fpl-mint-dim); color: var(--fpl-mint); border: 1px solid var(--border-mint); }

  table { width: 100%; border-collapse: collapse; font-size: 0.88rem; }
  th { text-align: left; color: var(--muted); font-size: 0.72rem; text-transform: uppercase; padding: 8px 6px; border-bottom: 1px solid var(--border); }
  td { padding: 10px 6px; border-bottom: 1px solid rgba(255, 255, 255, 0.08); }
  tr:last-child td { border-bottom: none; }

  .fdr { display: inline-block; min-width: 24px; text-align: center; padding: 2px 7px; border-radius: 3px; font-weight: 900; font-size: 0.76rem; }
  .fdr-1 { background: #00ff87; color: #150018; }
  .fdr-2 { background: #01b863; color: #ffffff; }
  .fdr-3 { background: #e7e7e7; color: #1e1e1e; }
  .fdr-4 { background: #ff005a; color: #ffffff; }
  .fdr-5 { background: #80072d; color: #ffffff; }

  .pitch {
    background:
      linear-gradient(180deg, rgba(0, 168, 89, 0.32) 0%, rgba(0, 128, 66, 0.42) 50%, rgba(0, 168, 89, 0.32) 100%),
      repeating-linear-gradient(180deg, rgba(255,255,255,0.06) 0px, rgba(255,255,255,0.06) 40px, transparent 40px, transparent 80px);
    border: 2px solid rgba(0, 255, 135, 0.45); border-radius: 10px; padding: 16px;
    display: grid; grid-template-columns: repeat(auto-fill, minmax(145px, 1fr)); gap: 10px;
  }
  .p-node {
    background: rgba(25, 2, 29, 0.94); border: 1px solid rgba(255, 255, 255, 0.22); border-radius: 8px; padding: 10px;
    position: relative;
  }
  .p-node.locked { filter: blur(3px); user-select: none; opacity: 0.65; }
  .p-pos { font-size: 0.68rem; font-weight: 900; color: var(--fpl-mint); }
  .p-name { font-weight: 800; font-size: 0.92rem; margin: 2px 0; color: #ffffff; }
  .p-meta { font-size: 0.76rem; color: var(--muted); display: flex; justify-content: space-between; }
  .cap-tag {
    position: absolute; top: 8px; right: 8px; background: var(--fpl-amber); color: #150018;
    font-weight: 900; font-size: 0.68rem; padding: 1px 6px; border-radius: 4px;
  }

  .lock-banner {
    margin-top: 14px; padding: 14px 16px; border-radius: 8px;
    background: linear-gradient(135deg, rgba(0, 255, 135, 0.16), rgba(4, 245, 255, 0.10));
    border: 1px solid var(--border-mint);
    display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap;
  }

  .field { margin-bottom: 12px; }
  .field label { display: block; font-size: 0.8rem; color: var(--muted); margin-bottom: 4px; font-weight: 700; }
  .input {
    width: 100%; padding: 10px 12px; border-radius: 6px;
    background: var(--fpl-purple-deep); border: 1px solid var(--border); color: var(--text); font-size: 0.92rem;
  }
  .input:focus { outline: none; border-color: var(--fpl-mint); }

  .modal-backdrop {
    position: fixed; inset: 0; background: rgba(15, 0, 24, 0.82); backdrop-filter: blur(8px);
    display: none; place-items: center; padding: 16px; z-index: 60;
  }
  .modal-backdrop.open { display: grid; }
  .modal {
    width: 100%; max-width: 420px; background: var(--fpl-purple-dark);
    border: 1px solid var(--border-mint); border-radius: 12px; padding: 22px;
    box-shadow: 0 24px 60px rgba(0,0,0,0.65);
  }
  .modal-tabs { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; margin: 12px 0 16px; background: var(--fpl-purple-deep); padding: 4px; border-radius: 6px; }
  .modal-tab { padding: 8px; border: none; border-radius: 4px; background: transparent; color: var(--muted); font-weight: 800; cursor: pointer; }
  .modal-tab.active { background: var(--fpl-mint); color: var(--fpl-purple-deep); }
  .msg { font-size: 0.84rem; margin-top: 10px; color: var(--fpl-mint); min-height: 20px; }
  .msg.err { color: #ff85a8; }

  footer {
    margin-top: 38px; padding-top: 18px; border-top: 1px solid var(--border);
    display: flex; justify-content: space-between; flex-wrap: wrap; gap: 10px;
    color: var(--muted); font-size: 0.82rem;
  }
  footer a { color: var(--fpl-mint); text-decoration: none; font-weight: 700; }
</style>
</head>
<body>

<header class="topbar">
  <div class="topbar-inner">
    <div class="brand">
      <div class="brand-badge">C</div>
      <span>Chipped</span>
      <span class="sub">FPL</span>
    </div>
    <div class="nav-actions" id="navActions">
      <button class="btn btn-ghost" onclick="openAuthModal('login')">Log In</button>
      <button class="btn btn-primary" onclick="handleUnlockClick()">Unlock Pro · KES <span id="navPrice">20</span></button>
    </div>
  </div>
</header>

<main class="container">
  <section class="hero">
    <div>
      <div class="hero-kicker">Fantasy Premier League Hub · Kenya</div>
      <h1>Outsmart every Gameweek deadline with xPts, Best XI &amp; Squad Advisor.</h1>
      <p>Preview top projected scorers and fixture difficulty free. Sign in to link your FPL Team ID and unlock full Best XI captaincy, transfer upgrades, and chip timing for KES <span id="heroPrice">20</span>.</p>
      <div class="hero-cta-row">
        <button class="btn btn-primary" onclick="handleUnlockClick()">Unlock Full GW Pro (KES <span id="ctaPrice">20</span>)</button>
        <button class="btn" onclick="openAuthModal('register')">Create Account (OTP)</button>
      </div>
    </div>
    <div class="gw-box">
      <div class="stat-tile">
        <div class="stat-label">Target Gameweek</div>
        <div class="stat-val accent num" id="statGw">GW --</div>
      </div>
      <div class="stat-tile">
        <div class="stat-label">Deadline Countdown</div>
        <div class="stat-val num" id="statCountdown">--:--:--</div>
      </div>
      <div class="stat-tile">
        <div class="stat-label">Top Projected Pick</div>
        <div class="stat-val" id="statTopPick">Loading...</div>
      </div>
      <div class="stat-tile">
        <div class="stat-label">Pro XI Projected</div>
        <div class="stat-val accent num" id="statXiPts">-- xPts</div>
      </div>
    </div>
  </section>

  <div class="tabs">
    <button class="tab-btn active" onclick="switchTab('overview', this)">Overview &amp; Best XI</button>
    <button class="tab-btn" onclick="switchTab('myteam', this)">My FPL Team</button>
    <button class="tab-btn" onclick="switchTab('fixtures', this)">Fixtures &amp; Injury Ticker</button>
  </div>

  <section id="tab-overview" class="panel active">
    <div class="grid-2">
      <div class="card">
        <div class="card-head">
          <div class="card-title">GW Optimal Best XI</div>
          <span class="pill pro" id="proBadge">PREVIEW MODE</span>
        </div>
        <div class="pitch" id="bestXiPitch"></div>
        <div class="lock-banner" id="lockBanner">
          <div>
            <strong>Full Best XI &amp; Captaincy Locked</strong>
            <div style="font-size:0.84rem;color:var(--muted);">Log in and unlock Pro for KES <span id="bannerPrice">20</span> to reveal all 11 picks and squad transfers.</div>
          </div>
          <button class="btn btn-primary" onclick="handleUnlockClick()">Unlock Now</button>
        </div>
      </div>

      <div class="card">
        <div class="card-head">
          <div class="card-title">Free xPts Leaderboard</div>
          <span class="pill">PUBLIC PREVIEW</span>
        </div>
        <table>
          <thead>
            <tr><th>Player</th><th>Pos</th><th>Fixture</th><th>FDR</th><th>xPts</th></tr>
          </thead>
          <tbody id="publicTopBody"></tbody>
        </table>
      </div>
    </div>
  </section>

  <section id="tab-myteam" class="panel">
    <div class="card">
      <div class="card-head">
        <div class="card-title">My FPL Squad &amp; Transfer Advisor</div>
        <span class="pill pro">PRO FEATURE</span>
      </div>
      <div style="display:flex;gap:10px;flex-wrap:wrap;max-width:520px;margin-bottom:14px;">
        <input class="input" id="teamIdInput" type="number" placeholder="Enter your FPL Team ID (e.g. 123456)" style="flex:1;" />
        <button class="btn btn-primary" onclick="analyzeMyTeam()">Analyze Squad</button>
      </div>
      <div id="myTeamResult" style="color:var(--muted);font-size:0.92rem;">
        Enter your FPL Team ID to inspect captaincy, weakest starter, recommended transfer, and chip strategy.
      </div>
    </div>
  </section>

  <section id="tab-fixtures" class="panel">
    <div class="grid-2">
      <div class="card">
        <div class="card-head">
          <div class="card-title">Gameweek Fixtures &amp; FDR</div>
          <span class="pill">LIVE SCHEDULE</span>
        </div>
        <table>
          <thead><tr><th>Home</th><th>FDR</th><th>Away</th><th>Away FDR</th></tr></thead>
          <tbody id="fixturesBody"></tbody>
        </table>
      </div>
      <div class="card">
        <div class="card-head">
          <div class="card-title">Flagged &amp; Injury Watch</div>
          <span class="pill">TEAM NEWS</span>
        </div>
        <table>
          <thead><tr><th>Player</th><th>Team</th><th>Chance</th><th>Note</th></tr></thead>
          <tbody id="injuriesBody"></tbody>
        </table>
      </div>
    </div>
  </section>

  <footer>
    <div><strong>Chipped</strong> — Smart FPL Analytics &amp; Squad Decisions</div>
    <div id="footerLinks"></div>
  </footer>
</main>

<div class="modal-backdrop" id="authModal">
  <div class="modal">
    <div style="display:flex;justify-content:space-between;align-items:center;">
      <strong style="font-size:1.1rem;">Chipped Account</strong>
      <button class="btn btn-ghost" style="padding:4px 10px;" onclick="closeModals()">✕</button>
    </div>
    <div class="modal-tabs">
      <button class="modal-tab active" id="tabLoginBtn" onclick="setAuthMode('login')">Log In</button>
      <button class="modal-tab" id="tabRegBtn" onclick="setAuthMode('register')">Register (OTP)</button>
    </div>

    <div id="loginForm">
      <div class="field">
        <label>Kenyan Phone Number</label>
        <input class="input" id="loginPhone" placeholder="0712345678" />
      </div>
      <div class="field">
        <label>Password</label>
        <input class="input" id="loginPass" type="password" placeholder="••••••" />
      </div>
      <button class="btn btn-primary" style="width:100%;justify-content:center;" onclick="submitLogin()">Log In to Chipped</button>
    </div>

    <div id="registerForm" style="display:none;">
      <div class="field">
        <label>Kenyan Phone Number</label>
        <div style="display:flex;gap:8px;">
          <input class="input" id="regPhone" placeholder="0712345678" />
          <button class="btn" type="button" onclick="sendOtp()" style="white-space:nowrap;">Send OTP</button>
        </div>
      </div>
      <div class="field">
        <label>6-Digit OTP Code</label>
        <input class="input num" id="regOtp" placeholder="123456" />
      </div>
      <div class="field">
        <label>Create Password</label>
        <input class="input" id="regPass" type="password" placeholder="Min 4 characters" />
      </div>
      <div class="field">
        <label>FPL Team ID (Optional)</label>
        <input class="input num" id="regTeamId" type="number" placeholder="e.g. 458912" />
      </div>
      <button class="btn btn-primary" style="width:100%;justify-content:center;" onclick="submitRegister()">Verify OTP &amp; Create Account</button>
    </div>

    <div class="msg" id="authMsg"></div>
  </div>
</div>

<div class="modal-backdrop" id="payModal">
  <div class="modal">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;">
      <strong style="font-size:1.1rem;">Unlock Gameweek Pro</strong>
      <button class="btn btn-ghost" style="padding:4px 10px;" onclick="closeModals()">✕</button>
    </div>
    <p style="font-size:0.88rem;color:var(--muted);margin-bottom:14px;">
      Instant access to full Best XI, Captaincy picks, and My Team transfer &amp; chip advisor for <strong>KES <span id="modalPrice">20</span></strong>.
    </p>
    <div class="field">
      <label>Mobile Number for Payment Prompt</label>
      <input class="input" id="payPhone" placeholder="0712345678" />
    </div>
    <button class="btn btn-primary" style="width:100%;justify-content:center;" onclick="initiatePayment()">Send Payment Prompt (KES <span id="payBtnPrice">20</span>)</button>
    <div class="msg" id="payMsg"></div>
  </div>
</div>

<script>
let TOKEN = localStorage.getItem("chipped_token") || "";
let REF_ID = localStorage.getItem("chipped_ref") || "";
let DASH = null;
let pollTimer = null;

function authHeaders() {
  return TOKEN ? { "Authorization": "Bearer " + TOKEN, "Content-Type": "application/json" } : { "Content-Type": "application/json" };
}

function openAuthModal(mode) {
  setAuthMode(mode || "login");
  document.getElementById("authMsg").textContent = "";
  document.getElementById("authModal").classList.add("open");
}

function setAuthMode(mode) {
  document.getElementById("loginForm").style.display = mode === "login" ? "block" : "none";
  document.getElementById("registerForm").style.display = mode === "register" ? "block" : "none";
  document.getElementById("tabLoginBtn").classList.toggle("active", mode === "login");
  document.getElementById("tabRegBtn").classList.toggle("active", mode === "register");
}

function closeModals() {
  document.getElementById("authModal").classList.remove("open");
  document.getElementById("payModal").classList.remove("open");
}

function handleUnlockClick() {
  if (!DASH || !DASH.user) {
    openAuthModal("login");
    document.getElementById("authMsg").textContent = "Sign in or register first so your Pro unlock stays linked to your account.";
    return;
  }
  document.getElementById("payPhone").value = DASH.user.identifier || "";
  document.getElementById("payMsg").textContent = "";
  document.getElementById("payModal").classList.add("open");
}

async function sendOtp() {
  const phone = document.getElementById("regPhone").value.trim();
  const msg = document.getElementById("authMsg");
  msg.className = "msg";
  msg.textContent = "Requesting OTP...";
  const res = await fetch("/api/auth/request-otp", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ phone })
  }).then(r => r.json());
  if (!res.ok) {
    msg.className = "msg err";
    msg.textContent = res.error || "Could not send OTP.";
    return;
  }
  msg.textContent = res.dev_otp ? `${res.message} Code: ${res.dev_otp}` : res.message;
}

async function submitRegister() {
  const phone = document.getElementById("regPhone").value.trim();
  const otp = document.getElementById("regOtp").value.trim();
  const password = document.getElementById("regPass").value;
  const tid = document.getElementById("regTeamId").value.trim();
  const msg = document.getElementById("authMsg");
  const res = await fetch("/api/auth/register", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ phone, otp, password, fpl_team_id: tid ? Number(tid) : null })
  }).then(r => r.json());
  if (!res.ok) {
    msg.className = "msg err";
    msg.textContent = res.error || "Registration failed.";
    return;
  }
  TOKEN = res.token;
  localStorage.setItem("chipped_token", TOKEN);
  closeModals();
  loadDashboard();
}

async function submitLogin() {
  const phone = document.getElementById("loginPhone").value.trim();
  const password = document.getElementById("loginPass").value;
  const msg = document.getElementById("authMsg");
  const res = await fetch("/api/auth/login", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ phone, password })
  }).then(r => r.json());
  if (!res.ok) {
    msg.className = "msg err";
    msg.textContent = res.error || "Invalid credentials.";
    return;
  }
  TOKEN = res.token;
  localStorage.setItem("chipped_token", TOKEN);
  closeModals();
  loadDashboard();
}

function logout() {
  TOKEN = "";
  localStorage.removeItem("chipped_token");
  loadDashboard();
}

async function initiatePayment() {
  const phone = document.getElementById("payPhone").value.trim();
  const msg = document.getElementById("payMsg");
  msg.className = "msg";
  msg.textContent = "Sending payment request...";
  const res = await fetch("/api/pay/stk-push", {
    method: "POST",
    headers: authHeaders(),
    body: JSON.stringify({ phone, gw: DASH ? DASH.gw : null })
  }).then(r => r.json());

  if (!res.ok) {
    msg.className = "msg err";
    msg.textContent = res.error || "Payment initiation failed.";
    return;
  }
  REF_ID = res.ref_id;
  localStorage.setItem("chipped_ref", REF_ID);
  msg.textContent = res.message;

  if (res.paid) {
    setTimeout(() => { closeModals(); loadDashboard(); }, 700);
    return;
  }
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = setInterval(async () => {
    const st = await fetch(`/api/pay/status/${REF_ID}`, { headers: authHeaders() }).then(r => r.json());
    if (st.paid) {
      clearInterval(pollTimer);
      msg.textContent = "Payment confirmed! Unlocking Pro...";
      setTimeout(() => { closeModals(); loadDashboard(); }, 700);
    }
  }, 3500);
}

function switchTab(name, btn) {
  document.querySelectorAll(".tab-btn").forEach(b => b.classList.remove("active"));
  document.querySelectorAll(".panel").forEach(p => p.classList.remove("active"));
  btn.classList.add("active");
  document.getElementById("tab-" + name).classList.add("active");
}

function updateCountdown(iso) {
  if (!iso) return;
  const target = new Date(iso).getTime();
  const tick = () => {
    const diff = Math.max(0, target - Date.now());
    const d = Math.floor(diff / 86400000);
    const h = Math.floor((diff % 86400000) / 3600000);
    const m = Math.floor((diff % 3600000) / 60000);
    document.getElementById("statCountdown").textContent = `${d}d ${String(h).padStart(2,"0")}h ${String(m).padStart(2,"0")}m`;
  };
  tick();
}

async function loadDashboard() {
  const url = REF_ID ? `/api/dashboard?ref_id=${encodeURIComponent(REF_ID)}` : "/api/dashboard";
  DASH = await fetch(url, { headers: authHeaders() }).then(r => r.json());

  ["navPrice", "heroPrice", "ctaPrice", "bannerPrice", "modalPrice", "payBtnPrice"].forEach(id => {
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
  if (DASH.user) {
    nav.innerHTML = `
      <span class="pill">${DASH.user.identifier}</span>
      ${DASH.is_pro ? `<span class="pill pro">PRO ACTIVE</span>` : `<button class="btn btn-primary" onclick="handleUnlockClick()">Unlock Pro · KES ${DASH.price_kes}</button>`}
      <button class="btn btn-ghost" onclick="logout()">Sign Out</button>
    `;
    if (DASH.user.fpl_team_id && !document.getElementById("teamIdInput").value) {
      document.getElementById("teamIdInput").value = DASH.user.fpl_team_id;
    }
  } else {
    nav.innerHTML = `
      <button class="btn btn-ghost" onclick="openAuthModal('login')">Log In</button>
      <button class="btn btn-primary" onclick="handleUnlockClick()">Unlock Pro · KES ${DASH.price_kes}</button>
    `;
  }

  document.getElementById("proBadge").textContent = DASH.is_pro ? "PRO UNLOCKED" : "PREVIEW MODE";
  document.getElementById("lockBanner").style.display = DASH.is_pro ? "none" : "flex";

  document.getElementById("bestXiPitch").innerHTML = DASH.best_xi.xi.map(p => `
    <div class="p-node ${p.locked ? "locked" : ""}">
      ${p.id === DASH.best_xi.captain_id && !p.locked ? `<span class="cap-tag">C</span>` : ""}
      ${p.id === DASH.best_xi.vice_id && !p.locked ? `<span class="cap-tag" style="background:var(--fpl-cyan);">VC</span>` : ""}
      <div class="p-pos">${p.pos} · ${p.team}</div>
      <div class="p-name">${p.name}</div>
      <div class="p-meta num"><span>${p.opp}</span><strong>${p.xpts} xPts</strong></div>
    </div>
  `).join("");

  document.getElementById("publicTopBody").innerHTML = DASH.public_top.map(p => `
    <tr>
      <td><strong>${p.name}</strong> <span style="color:var(--muted);font-size:0.78rem;">${p.team}</span></td>
      <td>${p.pos}</td>
      <td>${p.opp}</td>
      <td><span class="fdr fdr-${p.fdr}">${p.fdr}</span></td>
      <td class="num"><strong>${p.xpts}</strong></td>
    </tr>
  `).join("");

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
      <td style="color:var(--muted);font-size:0.8rem;">${p.news || "Doubtful"}</td>
    </tr>
  `).join("");

  const links = [];
  if (DASH.support.email) links.push(`<a href="mailto:${DASH.support.email}">${DASH.support.email}</a>`);
  if (DASH.support.whatsapp) links.push(`<a href="https://wa.me/${DASH.support.whatsapp}" target="_blank">WhatsApp Support</a>`);
  if (DASH.support.x_url) links.push(`<a href="${DASH.support.x_url}" target="_blank">X / Updates</a>`);
  document.getElementById("footerLinks").innerHTML = links.join(" · ");
}

async function analyzeMyTeam() {
  const tid = document.getElementById("teamIdInput").value.trim();
  const out = document.getElementById("myTeamResult");
  if (!tid) {
    out.textContent = "Please enter a valid numeric FPL Team ID.";
    return;
  }
  if (TOKEN) {
    fetch("/api/user/team", {
      method: "POST",
      headers: authHeaders(),
      body: JSON.stringify({ fpl_team_id: Number(tid) })
    });
  }
  out.textContent = "Loading your squad and calculating optimal moves...";
  const q = REF_ID ? `?ref_id=${encodeURIComponent(REF_ID)}` : "";
  const res = await fetch(`/api/my-team/${tid}${q}`, { headers: authHeaders() }).then(r => r.json());
  if (!res.ok) {
    out.innerHTML = `<span style="color:#ff85a8;">${res.error}</span>`;
    if (res.locked) handleUnlockClick();
    return;
  }
  out.innerHTML = `
    <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px;margin-top:8px;">
      <div class="stat-tile"><div class="stat-label">Manager &amp; Team</div><div class="stat-val" style="font-size:1rem;">${res.team_name} (${res.manager})</div></div>
      <div class="stat-tile"><div class="stat-label">Recommended Captain</div><div class="stat-val accent" style="font-size:1rem;">${res.recommended_captain ? res.recommended_captain.name + " (" + res.recommended_captain.xpts + " xPts)" : "N/A"}</div></div>
      <div class="stat-tile"><div class="stat-label">Suggested Transfer</div><div class="stat-val" style="font-size:0.95rem;">Out: ${res.transfer_out ? res.transfer_out.name : "-"} → In: ${res.transfer_in ? res.transfer_in.name : "-"}</div></div>
      <div class="stat-tile"><div class="stat-label">Chip Strategy</div><div style="font-size:0.86rem;margin-top:4px;color:var(--text);">${res.chip_advice}</div></div>
    </div>
  `;
}

loadDashboard();
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
def home():
    return HTML_PAGE