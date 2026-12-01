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

    public_top = players[:8]
    pro_xi = best["xi"] if is_pro else [
        {
            "id": p["id"],
            "name": p["name"] if idx < 2 else "PRO PICK",
            "team": p["team"] if idx < 2 else "•••",
            "pos": p["pos"],
            "price": p["price"],
            "form": p["form"],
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


# --- Premium Football Pitch & Gold Frontend ---
HTML_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Chipped — Matchday FPL Intelligence &amp; Best XI</title>
<link rel="preconnect" href="https://fonts.googleapis.com" />
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
<link href="https://fonts.googleapis.com/css2?family=Bebas+Neue&family=Oswald:wght@500;600;700&family=Plus+Jakarta+Sans:wght@400;500;600;700;800&display=swap" rel="stylesheet" />
<style>
  :root {
    --pitch: #0B6B3A;
    --pitch-deep: #063d21;
    --pitch-bright: #128c4e;
    --gold: #F5C542;
    --gold-bright: #ffd86b;
    --gold-dim: rgba(245, 197, 66, 0.16);
    --bg: #050b08;
    --surface: #0b1610;
    --card: #0f1e16;
    --card-hover: #152b20;
    --border: rgba(245, 197, 66, 0.22);
    --border-subtle: rgba(182, 224, 199, 0.14);
    --text: #f4f9f6;
    --muted: #9eb8a8;
    --cyan: #38bdf8;
    --rose: #fb7185;
  }

  * { box-sizing: border-box; margin: 0; padding: 0; }
  html { scroll-behavior: smooth; }
  body {
    font-family: "Plus Jakarta Sans", -apple-system, BlinkMacSystemFont, sans-serif;
    background:
      radial-gradient(1000px 500px at 15% 0%, rgba(11, 107, 58, 0.28), transparent 62%),
      radial-gradient(800px 420px at 88% 8%, rgba(245, 197, 66, 0.11), transparent 58%),
      var(--bg);
    color: var(--text);
    min-height: 100vh;
    line-height: 1.5;
  }

  .display-font { font-family: "Bebas Neue", "Oswald", sans-serif; letter-spacing: 0.04em; }
  .sport-font { font-family: "Oswald", sans-serif; letter-spacing: 0.03em; }
  .num { font-variant-numeric: tabular-nums; }

  /* Navbar */
  .topbar {
    position: sticky; top: 0; z-index: 45;
    backdrop-filter: blur(14px);
    background: rgba(5, 11, 8, 0.88);
    border-bottom: 1px solid var(--border);
  }
  .topbar-inner {
    max-width: 1180px; margin: 0 auto; padding: 12px 18px;
    display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap;
  }
  .brand { display: flex; align-items: center; gap: 10px; }
  .brand-crest {
    width: 38px; height: 38px; border-radius: 10px;
    background: linear-gradient(145deg, var(--pitch), var(--pitch-deep));
    border: 1.5px solid var(--gold);
    color: var(--gold);
    display: grid; place-items: center;
    box-shadow: 0 4px 18px rgba(245, 197, 66, 0.22);
  }
  .brand-name { font-family: "Bebas Neue", sans-serif; font-size: 1.75rem; line-height: 1; color: var(--text); letter-spacing: 0.05em; }
  .brand-tag {
    font-size: 0.7rem; font-weight: 800; text-transform: uppercase; letter-spacing: 0.08em;
    color: var(--gold); background: var(--gold-dim); border: 1px solid var(--border);
    padding: 3px 9px; border-radius: 999px;
  }
  .nav-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }

  /* Buttons */
  .btn {
    border: 1px solid var(--border-subtle); background: var(--card); color: var(--text);
    padding: 9px 15px; border-radius: 10px; font-weight: 700; font-size: 0.86rem;
    cursor: pointer; transition: transform 0.16s ease, background 0.16s ease, border-color 0.16s ease;
    display: inline-flex; align-items: center; justify-content: center; gap: 7px;
  }
  .btn:hover { background: var(--card-hover); border-color: var(--gold); }
  .btn-gold {
    background: linear-gradient(135deg, var(--gold), #e0ab1c);
    color: #09120c; border: none; font-weight: 800;
    box-shadow: 0 8px 24px rgba(245, 197, 66, 0.28);
  }
  .btn-gold:hover { filter: brightness(1.06); transform: translateY(-1px); }
  .btn-pitch {
    background: linear-gradient(135deg, var(--pitch-bright), var(--pitch));
    color: var(--text); border: 1px solid rgba(245, 197, 66, 0.45); font-weight: 700;
  }
  .btn-pitch:hover { filter: brightness(1.08); transform: translateY(-1px); }
  .btn-ghost { background: transparent; }

  /* Full-Width Hero with hero.jpg */
  .hero-full {
    position: relative;
    width: 100%;
    min-height: 440px;
    display: flex;
    align-items: center;
    overflow: hidden;
    background:
      linear-gradient(95deg, rgba(5, 11, 8, 0.94) 0%, rgba(6, 61, 33, 0.84) 52%, rgba(5, 11, 8, 0.68) 100%),
      url("/static/hero.jpg") center/cover no-repeat,
      linear-gradient(135deg, var(--pitch-deep), var(--bg));
    border-bottom: 2px solid var(--gold);
  }
  .hero-content {
    position: relative; z-index: 2;
    max-width: 1180px; width: 100%; margin: 0 auto; padding: 48px 18px;
    display: grid; grid-template-columns: 1.25fr 0.85fr; gap: 24px; align-items: center;
  }
  @media (max-width: 860px) {
    .hero-full { min-height: 390px; }
    .hero-content { grid-template-columns: 1fr; padding: 36px 18px; }
  }
  .hero-eyebrow {
    display: inline-flex; align-items: center; gap: 8px;
    background: rgba(11, 107, 58, 0.55); border: 1px solid var(--gold);
    color: var(--gold-bright); padding: 4px 12px; border-radius: 999px;
    font-size: 0.75rem; font-weight: 800; text-transform: uppercase; letter-spacing: 0.08em;
    margin-bottom: 12px;
  }
  .hero-full h1 {
    font-family: "Bebas Neue", "Oswald", sans-serif;
    font-size: clamp(2.6rem, 5.2vw, 4.1rem);
    line-height: 0.98; letter-spacing: 0.03em;
    color: var(--text); margin-bottom: 12px;
    text-shadow: 0 4px 24px rgba(0, 0, 0, 0.65);
  }
  .hero-full h1 span { color: var(--gold); }
  .hero-sub {
    color: #d6e7dc; font-size: 0.98rem; max-width: 54ch; margin-bottom: 20px;
  }
  .hero-btns { display: flex; gap: 12px; flex-wrap: wrap; align-items: center; }

  .matchday-strip {
    background: rgba(9, 18, 13, 0.86);
    backdrop-filter: blur(10px);
    border: 1px solid var(--border);
    border-radius: 16px; padding: 16px;
    display: grid; grid-template-columns: repeat(2, 1fr); gap: 12px;
  }
  .kpi-box {
    background: rgba(15, 30, 22, 0.9);
    border: 1px solid var(--border-subtle);
    border-radius: 12px; padding: 12px;
  }
  .kpi-label { font-size: 0.7rem; text-transform: uppercase; letter-spacing: 0.07em; color: var(--muted); font-weight: 700; }
  .kpi-val { font-family: "Oswald", sans-serif; font-size: 1.35rem; font-weight: 700; margin-top: 2px; }
  .kpi-val.gold { color: var(--gold); }
  .kpi-val.pitch-txt { color: #5eead4; }

  /* Pitch-Line & Football Icon Divider */
  .pitch-divider {
    max-width: 1180px; margin: 24px auto 0; padding: 0 18px;
    display: flex; align-items: center; gap: 14px;
  }
  .pitch-line-track {
    flex: 1; height: 2px; position: relative;
    background: linear-gradient(90deg, transparent, rgba(245, 197, 66, 0.45), rgba(18, 140, 78, 0.55), transparent);
  }
  .pitch-line-track::after {
    content: ""; position: absolute; left: 50%; top: 50%;
    width: 24px; height: 24px; border-radius: 50%;
    border: 1.5px solid rgba(245, 197, 66, 0.35);
    transform: translate(-50%, -50%);
    pointer-events: none;
  }
  .ball-icon {
    width: 34px; height: 34px; border-radius: 50%;
    background: var(--card); border: 1.5px solid var(--gold);
    color: var(--gold); display: grid; place-items: center; flex-shrink: 0;
    box-shadow: 0 0 16px rgba(245, 197, 66, 0.2);
  }

  /* Container & Navigation Tabs */
  .container { max-width: 1180px; margin: 0 auto; padding: 18px 18px 64px; }
  .tabs { display: flex; gap: 8px; margin-bottom: 18px; overflow-x: auto; padding-bottom: 4px; }
  .tab-btn {
    font-family: "Oswald", sans-serif; letter-spacing: 0.04em; text-transform: uppercase;
    padding: 9px 18px; border-radius: 10px; border: 1px solid var(--border-subtle);
    background: var(--surface); color: var(--muted); font-weight: 600; font-size: 0.92rem;
    cursor: pointer; white-space: nowrap; transition: all 0.15s ease;
  }
  .tab-btn:hover { color: var(--text); border-color: var(--border); }
  .tab-btn.active {
    background: linear-gradient(135deg, rgba(11, 107, 58, 0.45), rgba(245, 197, 66, 0.16));
    color: var(--gold); border-color: var(--gold);
  }
  .panel { display: none; }
  .panel.active { display: block; }

  /* Cards & Grids */
  .grid-2 { display: grid; grid-template-columns: 1.2fr 0.85fr; gap: 18px; }
  @media (max-width: 900px) { .grid-2 { grid-template-columns: 1fr; } }

  .card {
    background: var(--card); border: 1px solid var(--border-subtle);
    border-radius: 16px; padding: 18px;
    box-shadow: 0 12px 32px rgba(0, 0, 0, 0.35);
  }
  .card-head {
    display: flex; justify-content: space-between; align-items: center;
    margin-bottom: 14px; gap: 10px; padding-bottom: 10px;
    border-bottom: 1px solid var(--border-subtle);
  }
  .card-title { font-family: "Oswald", sans-serif; font-size: 1.15rem; font-weight: 700; text-transform: uppercase; letter-spacing: 0.03em; }
  .badge {
    font-size: 0.72rem; font-weight: 800; padding: 3px 10px; border-radius: 999px;
    text-transform: uppercase; letter-spacing: 0.05em;
  }
  .badge-gold { background: var(--gold-dim); color: var(--gold); border: 1px solid var(--border); }
  .badge-pitch { background: rgba(11, 107, 58, 0.35); color: #86efac; border: 1px solid rgba(18, 140, 78, 0.55); }

  /* Player Cards with Position Badges, Form & Hover */
  .player-grid {
    display: grid; grid-template-columns: repeat(auto-fill, minmax(160px, 1fr)); gap: 11px;
  }
  .player-card {
    position: relative;
    background: linear-gradient(165deg, rgba(16, 36, 25, 0.96), rgba(8, 17, 12, 0.98));
    border: 1px solid rgba(245, 197, 66, 0.24);
    border-radius: 13px; padding: 12px;
    transition: transform 0.18s ease, border-color 0.18s ease, box-shadow 0.18s ease;
  }
  .player-card:hover {
    transform: translateY(-3px);
    border-color: var(--gold);
    box-shadow: 0 10px 24px rgba(0, 0, 0, 0.45), 0 0 0 1px rgba(245, 197, 66, 0.25);
  }
  .player-card.locked { filter: blur(3.5px); user-select: none; opacity: 0.62; }
  .pos-pill {
    display: inline-block; font-family: "Oswald", sans-serif; font-size: 0.72rem; font-weight: 700;
    padding: 2px 8px; border-radius: 6px; letter-spacing: 0.05em;
  }
  .pos-GKP { background: rgba(245, 197, 66, 0.2); color: var(--gold); border: 1px solid rgba(245, 197, 66, 0.4); }
  .pos-DEF { background: rgba(56, 189, 248, 0.18); color: #7dd3fc; border: 1px solid rgba(56, 189, 248, 0.35); }
  .pos-MID { background: rgba(18, 140, 78, 0.35); color: #86efac; border: 1px solid rgba(18, 140, 78, 0.6); }
  .pos-FWD { background: rgba(251, 113, 133, 0.2); color: #fda4af; border: 1px solid rgba(251, 113, 133, 0.4); }

  .cap-badge {
    position: absolute; top: 10px; right: 10px;
    background: var(--gold); color: #07110b;
    font-family: "Oswald", sans-serif; font-weight: 700; font-size: 0.74rem;
    padding: 1px 7px; border-radius: 6px;
  }
  .cap-badge.vc { background: var(--pitch-bright); color: #fff; border: 1px solid var(--gold); }

  .p-title { font-weight: 800; font-size: 0.96rem; margin-top: 7px; color: var(--text); }
  .p-sub { font-size: 0.76rem; color: var(--muted); margin-bottom: 8px; }
  .p-stats {
    display: flex; justify-content: space-between; align-items: center;
    padding-top: 7px; border-top: 1px dashed rgba(245, 197, 66, 0.18);
    font-size: 0.78rem;
  }
  .p-xpts { font-family: "Oswald", sans-serif; font-size: 1rem; font-weight: 700; color: var(--gold); }

  /* Pitch Best XI Wrapper */
  .pitch-arena {
    background:
      repeating-linear-gradient(
        180deg,
        rgba(11, 107, 58, 0.26) 0px,
        rgba(11, 107, 58, 0.26) 44px,
        rgba(6, 61, 33, 0.34) 44px,
        rgba(6, 61, 33, 0.34) 88px
      );
    border: 1.5px solid rgba(245, 197, 66, 0.35);
    border-radius: 14px; padding: 14px;
  }

  .unlock-strip {
    margin-top: 14px; padding: 14px 16px; border-radius: 12px;
    background: linear-gradient(135deg, rgba(11, 107, 58, 0.32), rgba(245, 197, 66, 0.12));
    border: 1px solid var(--gold);
    display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap;
  }

  /* Matchday Scoreboard Table */
  .scoreboard-wrap { overflow-x: auto; }
  table.scoreboard { width: 100%; border-collapse: collapse; font-size: 0.87rem; }
  table.scoreboard thead th {
    font-family: "Oswald", sans-serif; text-transform: uppercase; letter-spacing: 0.06em;
    font-size: 0.76rem; color: var(--gold);
    background: rgba(11, 107, 58, 0.28);
    padding: 10px 8px; text-align: left;
    border-top: 1px solid var(--border); border-bottom: 1.5px solid var(--gold);
  }
  table.scoreboard tbody tr {
    background: rgba(8, 17, 12, 0.65);
    transition: background 0.14s ease;
  }
  table.scoreboard tbody tr:nth-child(even) { background: rgba(11, 107, 58, 0.1); }
  table.scoreboard tbody tr:hover { background: rgba(245, 197, 66, 0.09); }
  table.scoreboard tbody td { padding: 10px 8px; border-bottom: 1px solid var(--border-subtle); }

  .fdr { display: inline-block; min-width: 24px; text-align: center; padding: 2px 7px; border-radius: 6px; font-weight: 800; font-size: 0.75rem; }
  .fdr-1, .fdr-2 { background: rgba(18, 140, 78, 0.35); color: #86efac; border: 1px solid rgba(18, 140, 78, 0.6); }
  .fdr-3 { background: rgba(245, 197, 66, 0.16); color: var(--gold-bright); }
  .fdr-4, .fdr-5 { background: rgba(251, 113, 133, 0.22); color: #fda4af; }

  /* Inputs & Modals */
  .field { margin-bottom: 12px; }
  .field label { display: block; font-size: 0.8rem; color: var(--muted); margin-bottom: 4px; font-weight: 600; }
  .input {
    width: 100%; padding: 10px 12px; border-radius: 10px;
    background: #060d09; border: 1px solid var(--border-subtle); color: var(--text); font-size: 0.92rem;
  }
  .input:focus { outline: none; border-color: var(--gold); }

  .modal-backdrop {
    position: fixed; inset: 0; background: rgba(2, 7, 4, 0.82); backdrop-filter: blur(8px);
    display: none; place-items: center; padding: 16px; z-index: 60;
  }
  .modal-backdrop.open { display: grid; }
  .modal {
    width: 100%; max-width: 420px; background: var(--surface);
    border: 1px solid var(--gold); border-radius: 18px; padding: 22px;
    box-shadow: 0 24px 60px rgba(0, 0, 0, 0.65);
  }
  .modal-tabs { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; margin: 12px 0 16px; background: #050b08; padding: 4px; border-radius: 10px; }
  .modal-tab { padding: 8px; border: none; border-radius: 8px; background: transparent; color: var(--muted); font-weight: 700; cursor: pointer; }
  .modal-tab.active { background: var(--pitch); color: var(--gold); }
  .msg { font-size: 0.84rem; margin-top: 10px; color: #86efac; min-height: 20px; }
  .msg.err { color: #fda4af; }

  footer {
    margin-top: 32px; padding-top: 18px; border-top: 1px solid var(--border);
    display: flex; justify-content: space-between; flex-wrap: wrap; gap: 10px;
    color: var(--muted); font-size: 0.83rem;
  }
  footer a { color: var(--gold); text-decoration: none; }
</style>
</head>
<body>

<header class="topbar">
  <div class="topbar-inner">
    <div class="brand">
      <div class="brand-crest" aria-hidden="true">
        <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
          <circle cx="12" cy="12" r="9"/>
          <polygon points="12,7.5 15.8,10.3 14.3,14.8 9.7,14.8 8.2,10.3" fill="currentColor" stroke="none"/>
        </svg>
      </div>
      <span class="brand-name">CHIPPED</span>
      <span class="brand-tag">Matchday XI</span>
    </div>
    <div class="nav-actions" id="navActions">
      <button class="btn btn-ghost" onclick="openAuthModal('login')">Log In</button>
      <button class="btn btn-gold" onclick="handleUnlockClick()">Unlock Pro · KES <span id="navPrice">20</span></button>
    </div>
  </div>
</header>

<!-- Full-Width Hero Section with hero.jpg -->
<section class="hero-full">
  <div class="hero-content">
    <div>
      <div class="hero-eyebrow">
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2">
          <circle cx="12" cy="12" r="9"/>
          <path d="M12 3v18M3 12h18"/>
        </svg>
        <span>Premier League Gameweek Hub</span>
      </div>
      <h1>Rule the Pitch Every <span>Gameweek</span></h1>
      <p class="hero-sub">
        Data-backed xPts projections, optimal captaincy picks, fixture difficulty ratings, and squad transfer advice built for serious FPL managers—unlock full Pro matchday intelligence for KES <span id="heroPrice">20</span>.
      </p>
      <div class="hero-btns">
        <button class="btn btn-gold" onclick="pickYourTeam()">Pick Your Team</button>
        <button class="btn btn-pitch" onclick="handleUnlockClick()">Unlock Pro · KES <span id="ctaPrice">20</span></button>
        <button class="btn" onclick="openAuthModal('register')">Register (OTP)</button>
      </div>
    </div>

    <div class="matchday-strip">
      <div class="kpi-box">
        <div class="kpi-label">Active Gameweek</div>
        <div class="kpi-val gold num" id="statGw">GW --</div>
      </div>
      <div class="kpi-box">
        <div class="kpi-label">Deadline Clock</div>
        <div class="kpi-val num" id="statCountdown">--:--:--</div>
      </div>
      <div class="kpi-box">
        <div class="kpi-label">Top xPts Pick</div>
        <div class="kpi-val pitch-txt" id="statTopPick">Loading...</div>
      </div>
      <div class="kpi-box">
        <div class="kpi-label">Best XI Projection</div>
        <div class="kpi-val gold num" id="statXiPts">-- xPts</div>
      </div>
    </div>
  </div>
</section>

<!-- Pitch-Line & Football Divider -->
<div class="pitch-divider" role="separator" aria-label="Pitch divider">
  <div class="pitch-line-track"></div>
  <div class="ball-icon" title="Chipped Matchday">
    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
      <circle cx="12" cy="12" r="9"/>
      <polygon points="12,7.5 15.8,10.3 14.3,14.8 9.7,14.8 8.2,10.3" fill="currentColor" stroke="none"/>
    </svg>
  </div>
  <div class="pitch-line-track"></div>
</div>

<main class="container">
  <div class="tabs" id="mainTabs">
    <button class="tab-btn active" id="tabBtn-overview" onclick="switchTab('overview', this)">Best XI &amp; Player Cards</button>
    <button class="tab-btn" id="tabBtn-myteam" onclick="switchTab('myteam', this)">Pick Your Team</button>
    <button class="tab-btn" id="tabBtn-fixtures" onclick="switchTab('fixtures', this)">Scoreboard &amp; Watchlist</button>
  </div>

  <!-- Tab 1: Best XI & Top Player Cards -->
  <section id="tab-overview" class="panel active">
    <div class="grid-2">
      <div class="card">
        <div class="card-head">
          <div class="card-title">GW Optimal Best XI</div>
          <span class="badge badge-gold" id="proBadge">PREVIEW MODE</span>
        </div>
        <div class="pitch-arena">
          <div class="player-grid" id="bestXiPitch"></div>
        </div>
        <div class="unlock-strip" id="lockBanner">
          <div>
            <strong style="color:var(--gold-bright);">Full 11-Man XI, Captaincy &amp; Squad Advisor Locked</strong>
            <div style="font-size:0.84rem;color:var(--muted);">Sign in and unlock Pro for KES <span id="bannerPrice">20</span> to reveal all picks and transfer upgrades.</div>
          </div>
          <button class="btn btn-gold" onclick="handleUnlockClick()">Unlock Pro · KES <span id="stripPrice">20</span></button>
        </div>
      </div>

      <div class="card">
        <div class="card-head">
          <div class="card-title">Top Form &amp; xPts Cards</div>
          <span class="badge badge-pitch">LIVE FORM</span>
        </div>
        <div class="player-grid" id="topPlayerCards"></div>
      </div>
    </div>

    <!-- Pitch Divider before Scoreboard -->
    <div class="pitch-divider" style="padding:0;margin:24px 0 18px;" role="separator">
      <div class="pitch-line-track"></div>
      <div class="ball-icon">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
          <circle cx="12" cy="12" r="9"/>
          <path d="M12 3v18M3 12h18"/>
        </svg>
      </div>
      <div class="pitch-line-track"></div>
    </div>

    <div class="card">
      <div class="card-head">
        <div class="card-title">Matchday xPts Scoreboard</div>
        <span class="badge badge-gold">GAMEWEEK RANKINGS</span>
      </div>
      <div class="scoreboard-wrap">
        <table class="scoreboard">
          <thead>
            <tr>
              <th>#</th>
              <th>Player</th>
              <th>Pos</th>
              <th>Fixture</th>
              <th>FDR</th>
              <th>Form</th>
              <th>xPts</th>
            </tr>
          </thead>
          <tbody id="publicTopBody"></tbody>
        </table>
      </div>
    </div>
  </section>

  <!-- Tab 2: Pick Your Team / My FPL Squad -->
  <section id="tab-myteam" class="panel">
    <div class="card" id="pickTeamCard">
      <div class="card-head">
        <div class="card-title">Pick Your Team · Squad &amp; Transfer Advisor</div>
        <span class="badge badge-gold">PRO SQUAD TOOL</span>
      </div>
      <p style="font-size:0.9rem;color:var(--muted);margin-bottom:14px;">
        Enter your official FPL Team ID to load your squad, save it to your Chipped account, and get captaincy, transfer, and chip recommendations.
      </p>
      <div style="display:flex;gap:10px;flex-wrap:wrap;max-width:540px;margin-bottom:16px;">
        <input class="input num" id="teamIdInput" type="number" placeholder="Enter your FPL Team ID (e.g. 123456)" style="flex:1;" />
        <button class="btn btn-gold" onclick="analyzeMyTeam()">Load My Team</button>
      </div>
      <div id="myTeamResult" style="color:var(--muted);font-size:0.92rem;">
        Enter your FPL Team ID above to inspect captaincy, weakest starter, suggested transfer, and chip strategy.
      </div>
    </div>
  </section>

  <!-- Tab 3: Fixtures & Flagged Players Scoreboard -->
  <section id="tab-fixtures" class="panel">
    <div class="grid-2">
      <div class="card">
        <div class="card-head">
          <div class="card-title">Gameweek Fixtures Scoreboard</div>
          <span class="badge badge-pitch">FDR MATRIX</span>
        </div>
        <div class="scoreboard-wrap">
          <table class="scoreboard">
            <thead><tr><th>Home</th><th>FDR</th><th>Away</th><th>Away FDR</th></tr></thead>
            <tbody id="fixturesBody"></tbody>
          </table>
        </div>
      </div>
      <div class="card">
        <div class="card-head">
          <div class="card-title">Injury &amp; Flag Watch</div>
          <span class="badge badge-gold">TEAM NEWS</span>
        </div>
        <div class="scoreboard-wrap">
          <table class="scoreboard">
            <thead><tr><th>Player</th><th>Team</th><th>Chance</th><th>Status</th></tr></thead>
            <tbody id="injuriesBody"></tbody>
          </table>
        </div>
      </div>
    </div>
  </section>

  <footer>
    <div><strong class="sport-font" style="color:var(--gold);">CHIPPED</strong> · FPL Matchday Analytics &amp; Squad Advisor</div>
    <div id="footerLinks"></div>
  </footer>
</main>

<!-- Auth Modal (Login / Register with OTP) -->
<div class="modal-backdrop" id="authModal">
  <div class="modal">
    <div style="display:flex;justify-content:space-between;align-items:center;">
      <strong class="sport-font" style="font-size:1.15rem;color:var(--gold);">CHIPPED ACCOUNT</strong>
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
      <button class="btn btn-gold" style="width:100%;" onclick="submitLogin()">Log In to Chipped</button>
    </div>

    <div id="registerForm" style="display:none;">
      <div class="field">
        <label>Kenyan Phone Number</label>
        <div style="display:flex;gap:8px;">
          <input class="input" id="regPhone" placeholder="0712345678" />
          <button class="btn btn-pitch" type="button" onclick="sendOtp()" style="white-space:nowrap;">Send OTP</button>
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
      <button class="btn btn-gold" style="width:100%;" onclick="submitRegister()">Verify OTP &amp; Join</button>
    </div>

    <div class="msg" id="authMsg"></div>
  </div>
</div>

<!-- Paystack Pro Unlock Modal -->
<div class="modal-backdrop" id="payModal">
  <div class="modal">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;">
      <strong class="sport-font" style="font-size:1.15rem;color:var(--gold);">UNLOCK GAMEWEEK PRO</strong>
      <button class="btn btn-ghost" style="padding:4px 10px;" onclick="closeModals()">✕</button>
    </div>
    <p style="font-size:0.88rem;color:var(--muted);margin-bottom:14px;">
      Unlock full Best XI, captaincy picks, and My Team transfer &amp; chip advisor for <strong style="color:var(--gold);">KES <span id="modalPrice">20</span></strong>.
    </p>
    <div class="field">
      <label>Mobile Number for Payment Prompt</label>
      <input class="input" id="payPhone" placeholder="0712345678" />
    </div>
    <button class="btn btn-gold" style="width:100%;" onclick="initiatePayment()">Pay KES <span id="payBtnPrice">20</span> Now</button>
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

function pickYourTeam() {
  const btn = document.getElementById("tabBtn-myteam");
  switchTab("myteam", btn);
  const card = document.getElementById("pickTeamCard");
  card.scrollIntoView({ behavior: "smooth", block: "start" });
  setTimeout(() => {
    const inp = document.getElementById("teamIdInput");
    if (inp) inp.focus();
  }, 250);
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
  if (btn) btn.classList.add("active");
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

function renderPlayerCard(p, opts = {}) {
  const isCap = p.id === opts.captainId && !p.locked;
  const isVc = p.id === opts.viceId && !p.locked;
  return `
    <div class="player-card ${p.locked ? "locked" : ""}">
      ${isCap ? `<span class="cap-badge">C</span>` : ""}
      ${isVc ? `<span class="cap-badge vc">VC</span>` : ""}
      <span class="pos-pill pos-${p.pos}">${p.pos}</span>
      <div class="p-title">${p.name}</div>
      <div class="p-sub">${p.team} · ${p.opp}</div>
      <div class="p-stats num">
        <span>Form <strong>${p.form ?? "-"}</strong></span>
        <span class="p-xpts">${p.xpts} xPts</span>
      </div>
    </div>
  `;
}

async function loadDashboard() {
  const url = REF_ID ? `/api/dashboard?ref_id=${encodeURIComponent(REF_ID)}` : "/api/dashboard";
  DASH = await fetch(url, { headers: authHeaders() }).then(r => r.json());

  ["navPrice", "heroPrice", "ctaPrice", "bannerPrice", "stripPrice", "modalPrice", "payBtnPrice"].forEach(id => {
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
      <span class="badge badge-pitch">${DASH.user.identifier}</span>
      ${DASH.is_pro ? `<span class="badge badge-gold">PRO ACTIVE</span>` : `<button class="btn btn-gold" onclick="handleUnlockClick()">Unlock Pro · KES ${DASH.price_kes}</button>`}
      <button class="btn btn-ghost" onclick="logout()">Sign Out</button>
    `;
    if (DASH.user.fpl_team_id && !document.getElementById("teamIdInput").value) {
      document.getElementById("teamIdInput").value = DASH.user.fpl_team_id;
    }
  } else {
    nav.innerHTML = `
      <button class="btn btn-ghost" onclick="openAuthModal('login')">Log In</button>
      <button class="btn btn-gold" onclick="handleUnlockClick()">Unlock Pro · KES ${DASH.price_kes}</button>
    `;
  }

  document.getElementById("proBadge").textContent = DASH.is_pro ? "PRO UNLOCKED" : "PREVIEW MODE";
  document.getElementById("lockBanner").style.display = DASH.is_pro ? "none" : "flex";

  document.getElementById("bestXiPitch").innerHTML = DASH.best_xi.xi.map(p =>
    renderPlayerCard(p, { captainId: DASH.best_xi.captain_id, viceId: DASH.best_xi.vice_id })
  ).join("");

  document.getElementById("topPlayerCards").innerHTML = DASH.public_top.slice(0, 6).map(p =>
    renderPlayerCard(p)
  ).join("");

  document.getElementById("publicTopBody").innerHTML = DASH.public_top.map((p, i) => `
    <tr>
      <td class="num" style="color:var(--gold);font-weight:800;">${i + 1}</td>
      <td><strong>${p.name}</strong> <span style="color:var(--muted);font-size:0.78rem;">${p.team}</span></td>
      <td><span class="pos-pill pos-${p.pos}">${p.pos}</span></td>
      <td>${p.opp}</td>
      <td><span class="fdr fdr-${p.fdr}">${p.fdr}</span></td>
      <td class="num">${p.form}</td>
      <td class="num" style="color:var(--gold);font-weight:800;">${p.xpts}</td>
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
    out.innerHTML = `<span style="color:var(--rose);">${res.error}</span>`;
    if (res.locked) handleUnlockClick();
    return;
  }
  out.innerHTML = `
    <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px;margin-top:8px;">
      <div class="kpi-box"><div class="kpi-label">Manager &amp; Team</div><div class="kpi-val" style="font-size:1.05rem;">${res.team_name} (${res.manager})</div></div>
      <div class="kpi-box"><div class="kpi-label">Recommended Captain</div><div class="kpi-val gold" style="font-size:1.05rem;">${res.recommended_captain ? res.recommended_captain.name + " (" + res.recommended_captain.xpts + " xPts)" : "N/A"}</div></div>
      <div class="kpi-box"><div class="kpi-label">Suggested Transfer</div><div class="kpi-val" style="font-size:0.95rem;">Out: ${res.transfer_out ? res.transfer_out.name : "-"} → In: ${res.transfer_in ? res.transfer_in.name : "-"}</div></div>
      <div class="kpi-box"><div class="kpi-label">Chip Strategy</div><div style="font-size:0.86rem;margin-top:4px;color:var(--text);">${res.chip_advice}</div></div>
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