import os
import time
import uuid
import base64
from datetime import datetime
from zoneinfo import ZoneInfo
from typing import Optional
import requests
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from apscheduler.schedulers.background import BackgroundScheduler
import uvicorn

from database import (
    init_db,
    register_user,
    login_user,
    get_user_by_token,
    save_team_id,
    record_payment,
    mark_payment_paid,
    check_access,
    get_conn,
)
from engine import (
    STATE,
    LIVE_LEAKS,
    sync_fpl_api,
    auto_scan_team_news_and_leaks,
    poll_twitter_rss_feeds,
    parse_and_apply_leak_tweet,
    recompute_predictions,
    get_dashboard_data,
    optimize_best_xi,
    analyze_manager_squad,
)

# ==============================================================================
# YOUR CONTACT & PAYMENT SETTINGS (Edit here locally or via Render Env Vars)
# ==============================================================================
SUPPORT_WHATSAPP = os.getenv("SUPPORT_WHATSAPP", "254712345678")  # Format: 2547XXXXXXXX (no +)
SUPPORT_EMAIL = os.getenv("SUPPORT_EMAIL", "support@fantasypredictor.co.ke")
SOCIAL_X_URL = os.getenv("SOCIAL_X_URL", "https://x.com")

PAYMENT_PROVIDER = os.getenv("PAYMENT_PROVIDER", "DEMO")  # DEMO | INTASEND | DARAJA
UNLOCK_PRICE_KES = 20
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "fpl_secret_2026")
TWITTER_RSS_FEEDS = os.getenv("TWITTER_RSS_FEEDS", "").split(",")

INTASEND_SECRET_KEY = os.getenv("INTASEND_SECRET_KEY", "")
DARAJA_CONSUMER_KEY = os.getenv("DARAJA_CONSUMER_KEY", "")
DARAJA_CONSUMER_SECRET = os.getenv("DARAJA_CONSUMER_SECRET", "")
DARAJA_SHORTCODE = os.getenv("DARAJA_SHORTCODE", "174379")
DARAJA_PASSKEY = os.getenv("DARAJA_PASSKEY", "")
PUBLIC_CALLBACK_URL = os.getenv("PUBLIC_CALLBACK_URL", "https://your-app.onrender.com/api/payments/stk-callback")

app = FastAPI(title="Fantasy Predictor — Kenya Edition", version="9.1.0")
scheduler = BackgroundScheduler()


def ensure_extra_tables():
    conn = get_conn()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS user_feedback (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rating INTEGER,
            message TEXT,
            created_at REAL
        )
        """
    )
    conn.commit()
    conn.close()


@app.on_event("startup")
def on_startup():
    init_db()
    ensure_extra_tables()
    sync_fpl_api(force=True)
    scheduler.add_job(lambda: sync_fpl_api(force=True), "interval", minutes=5, id="fpl_5min_sync")
    scheduler.add_job(auto_scan_team_news_and_leaks, "interval", minutes=2, id="auto_leak_scanner")
    if any(u.strip() for u in TWITTER_RSS_FEEDS):
        scheduler.add_job(lambda: poll_twitter_rss_feeds(TWITTER_RSS_FEEDS), "interval", minutes=2, id="x_rss_poll")
    scheduler.start()


@app.on_event("shutdown")
def on_shutdown():
    scheduler.shutdown(wait=False)


class AuthPayload(BaseModel):
    identifier: str
    password: str
    fpl_team_id: Optional[int] = None


class ProfileUpdatePayload(BaseModel):
    fpl_team_id: Optional[int] = None


class TwitterWebhookPayload(BaseModel):
    secret: str
    tweet_text: str
    author: str = "X/Twitter Insider"


class StkRequest(BaseModel):
    phone: str
    gw: int


class FeedbackPayload(BaseModel):
    rating: int
    message: str = ""


@app.post("/api/auth/register")
def api_register(payload: AuthPayload):
    return register_user(payload.identifier, payload.password, payload.fpl_team_id)


@app.post("/api/auth/login")
def api_login(payload: AuthPayload):
    return login_user(payload.identifier, payload.password)


@app.get("/api/auth/me")
def api_me(authorization: Optional[str] = Header(None)):
    token = authorization.replace("Bearer ", "") if authorization else None
    user = get_user_by_token(token)
    if not user:
        return {"authenticated": False}

    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        "SELECT ref_id, phone, gw, amount, status, created_at FROM payments WHERE user_id = ? ORDER BY id DESC LIMIT 10",
        (user["id"],),
    )
    history = [dict(r) for r in cur.fetchall()]
    conn.close()

    return {
        "authenticated": True,
        "user": {
            "id": user["id"],
            "identifier": user["identifier"],
            "fpl_team_id": user["fpl_team_id"],
            "paid_gw": user["paid_gw"],
        },
        "payments": history,
    }


@app.post("/api/auth/profile")
def api_update_profile(payload: ProfileUpdatePayload, authorization: Optional[str] = Header(None)):
    token = authorization.replace("Bearer ", "") if authorization else None
    user = get_user_by_token(token)
    if not user:
        raise HTTPException(status_code=401, detail="Not signed in")
    if payload.fpl_team_id:
        save_team_id(user["id"], payload.fpl_team_id)
    return {"ok": True}


@app.post("/api/feedback")
def api_feedback(payload: FeedbackPayload):
    conn = get_conn()
    conn.execute(
        "INSERT INTO user_feedback (rating, message, created_at) VALUES (?, ?, ?)",
        (max(1, min(5, payload.rating)), payload.message[:400], time.time()),
    )
    conn.commit()
    conn.close()
    return {"ok": True}


def normalize_kenyan_phone(phone: str) -> str:
    digits = "".join(ch for ch in phone if ch.isdigit())
    if digits.startswith("0") and len(digits) == 10:
        return "254" + digits[1:]
    if (digits.startswith("7") or digits.startswith("1")) and len(digits) == 9:
        return "254" + digits
    return digits


@app.post("/api/pay/stk-push")
def initiate_stk_push(req: StkRequest, authorization: Optional[str] = Header(None)):
    token = authorization.replace("Bearer ", "") if authorization else None
    user = get_user_by_token(token)
    user_id = user["id"] if user else None

    phone_254 = normalize_kenyan_phone(req.phone)
    if len(phone_254) != 12 or not phone_254.startswith("254"):
        return {"ok": False, "error": "Enter a valid Kenyan phone number (e.g., 0712345678)."}

    ref_id = str(uuid.uuid4())[:12]

    if PAYMENT_PROVIDER == "DEMO":
        record_payment(ref_id, user_id, phone_254, req.gw, UNLOCK_PRICE_KES)
        return {
            "ok": True,
            "mode": "DEMO",
            "ref_id": ref_id,
            "message": f"DEMO MODE: Simulated KES {UNLOCK_PRICE_KES} prompt sent to {phone_254}.",
        }

    try:
        if PAYMENT_PROVIDER == "INTASEND":
            res = requests.post(
                "https://api.intasend.com/api/v1/payment/mpesa-stk-push/",
                headers={"Authorization": f"Bearer {INTASEND_SECRET_KEY}", "Content-Type": "application/json"},
                json={"amount": UNLOCK_PRICE_KES, "phone_number": phone_254, "api_ref": ref_id},
                timeout=20,
            ).json()
            invoice_id = res.get("invoice", {}).get("invoice_id", "")
            record_payment(ref_id, user_id, phone_254, req.gw, UNLOCK_PRICE_KES, invoice_id=invoice_id)
            return {"ok": True, "mode": "LIVE", "ref_id": ref_id, "message": f"Payment prompt sent to {phone_254}. Enter PIN!"}

        elif PAYMENT_PROVIDER == "DARAJA":
            auth_str = base64.b64encode(f"{DARAJA_CONSUMER_KEY}:{DARAJA_CONSUMER_SECRET}".encode()).decode()
            token_res = requests.get(
                "https://api.safaricom.co.ke/oauth/v1/generate?grant_type=client_credentials",
                headers={"Authorization": f"Basic {auth_str}"},
                timeout=15,
            ).json()
            access_token = token_res.get("access_token")

            nairobi_now = datetime.now(ZoneInfo("Africa/Nairobi")).strftime("%Y%m%d%H%M%S")
            password = base64.b64encode(f"{DARAJA_SHORTCODE}{DARAJA_PASSKEY}{nairobi_now}".encode()).decode()

            stk_res = requests.post(
                "https://api.safaricom.co.ke/mpesa/stkpush/v1/processrequest",
                headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
                json={
                    "BusinessShortCode": DARAJA_SHORTCODE,
                    "Password": password,
                    "Timestamp": nairobi_now,
                    "TransactionType": "CustomerPayBillOnline",
                    "Amount": int(UNLOCK_PRICE_KES),
                    "PartyA": phone_254,
                    "PartyB": DARAJA_SHORTCODE,
                    "PhoneNumber": phone_254,
                    "CallBackURL": f"{PUBLIC_CALLBACK_URL}?ref={ref_id}",
                    "AccountReference": "FantasyPredictor",
                    "TransactionDesc": "FPL Best XI & Individual Squad Pro",
                },
                timeout=20,
            ).json()

            if str(stk_res.get("ResponseCode")) == "0":
                record_payment(ref_id, user_id, phone_254, req.gw, UNLOCK_PRICE_KES)
                return {"ok": True, "mode": "LIVE", "ref_id": ref_id, "message": f"Payment prompt sent to {phone_254}. Enter PIN!"}
            return {"ok": False, "error": stk_res.get("errorMessage", "Safaricom request failed.")}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


@app.post("/api/pay/demo-confirm/{ref_id}")
def confirm_demo_pay(ref_id: str):
    pay = mark_payment_paid(ref_id)
    return {"ok": bool(pay), "paid": bool(pay)}


@app.post("/api/payments/stk-callback")
async def payment_webhook_callback(payload: dict, ref: Optional[str] = None):
    stk = payload.get("Body", {}).get("stkCallback", {})
    if stk and str(stk.get("ResultCode")) == "0" and ref:
        mark_payment_paid(ref)

    api_ref = payload.get("api_ref")
    if api_ref and payload.get("state") == "COMPLETE":
        mark_payment_paid(api_ref)

    return {"ResultCode": 0, "ResultDesc": "Accepted"}


@app.get("/api/pay/status/{ref_id}")
def api_pay_status(ref_id: str, authorization: Optional[str] = Header(None)):
    token = authorization.replace("Bearer ", "") if authorization else None
    paid = check_access(token, ref_id, STATE["next_gw"])
    return {"paid": paid}


@app.post("/api/webhooks/twitter-leak")
def twitter_scraper_webhook(payload: TwitterWebhookPayload):
    if payload.secret != WEBHOOK_SECRET:
        raise HTTPException(status_code=401, detail="Invalid webhook secret")
    matches = parse_and_apply_leak_tweet(payload.tweet_text, source=payload.author)
    return {"ok": True, "matched_players": matches}


@app.get("/api/predictions")
def api_predictions(horizon: int = 1, refresh: bool = False):
    if refresh:
        sync_fpl_api(force=True)
    return get_dashboard_data(horizon=horizon)


@app.get("/api/optimal-xi")
def api_optimal_xi(
    horizon: int = 1,
    budget: float = 83.0,
    ref_id: Optional[str] = None,
    authorization: Optional[str] = Header(None),
):
    token = authorization.replace("Bearer ", "") if authorization else None
    if not check_access(token, ref_id, STATE["next_gw"]):
        return {"locked": True, "error": "Unlock Pro (KES 20) to view Best 11 Pitch."}
    return optimize_best_xi(budget=budget, horizon=horizon)


@app.get("/api/my-team/{manager_id}")
def api_my_team(
    manager_id: int,
    horizon: int = 1,
    ref_id: Optional[str] = None,
    authorization: Optional[str] = Header(None),
):
    token = authorization.replace("Bearer ", "") if authorization else None
    if not check_access(token, ref_id, STATE["next_gw"]):
        return {"locked": True, "error": "Unlock Pro (KES 20) to view Individual Squad Transfers & Chip Advisor."}

    user = get_user_by_token(token)
    if user:
        save_team_id(user["id"], manager_id)
    return analyze_manager_squad(manager_id=manager_id, horizon=horizon)


@app.exception_handler(404)
async def custom_404_handler(request: Request, exc):
    return HTMLResponse(
        status_code=404,
        content="""
        <!DOCTYPE html>
        <html lang="en">
        <head>
          <meta charset="UTF-8" />
          <meta name="viewport" content="width=device-width, initial-scale=1.0" />
          <title>404 — Offside! Page Not Found</title>
          <script src="https://cdn.tailwindcss.com"></script>
        </head>
        <body class="bg-[#37003c] text-white min-h-screen flex items-center justify-center p-6 text-center font-sans">
          <div class="max-w-md space-y-4">
            <div class="text-6xl font-black text-[#00ff87]">404</div>
            <h1 class="text-2xl font-extrabold">Caught Offside!</h1>
            <p class="text-sm text-purple-200">The page you are looking for does not exist or has been moved.</p>
            <a href="/" class="inline-block bg-[#00ff87] text-[#37003c] font-black px-6 py-3 rounded-xl text-sm shadow-lg">
              ← Back to Dashboard
            </a>
          </div>
        </body>
        </html>
        """,
    )


@app.get("/", response_class=HTMLResponse)
def index():
    html = """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Fantasy Predictor — Live xPts, Pro Best XI & Individual Squad Transfers</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&display=swap" rel="stylesheet">
  <style>
    html { scroll-behavior: smooth; }
    body { font-family: 'Plus Jakarta Sans', sans-serif; background-color: #f4f5f7; color: #37003c; transition: background-color 0.2s, color 0.2s; }
    body.dark-mode { background-color: #120616; color: #f5e9f8; }
    body.dark-mode .surface-card { background-color: #1e0b24; border-color: #3a1944; color: #f5e9f8; }
    body.dark-mode .sub-panel { background-color: #16081b; border-color: #35163f; color: #e9d8ee; }
    body.dark-mode .muted-copy { color: #c4a9cc; }
    body.dark-mode .tbl-head { background-color: #280e31; color: #e2c8eb; border-color: #3f1c4b; }
    body.dark-mode .tbl-row:hover { background-color: #2a1033; }
    body.dark-mode .input-field { background-color: #15071a; border-color: #462052; color: #ffffff; }

    .fpl-purple { background-color: #37003c; }
    .fpl-gradient { background: linear-gradient(90deg, #00ff87 0%, #02efff 100%); }
    .fpl-hero-bg { background: linear-gradient(135deg, #37003c 0%, #5a0063 55%, #240028 100%); }
    .fpl-pitch {
      background:
        linear-gradient(to bottom, rgba(255,255,255,0.28) 2px, transparent 2px),
        repeating-linear-gradient(
          to bottom,
          #00b159 0px,
          #00b159 54px,
          #009e4f 54px,
          #009e4f 108px
        );
      box-shadow: inset 0 0 30px rgba(0, 60, 25, 0.35);
    }
    .fdr-1 { background-color: #375523; color: #ffffff; }
    .fdr-2 { background-color: #01fc7a; color: #37003c; }
    .fdr-3 { background-color: #e7e7e7; color: #37003c; }
    .fdr-4 { background-color: #ff1751; color: #ffffff; }
    .fdr-5 { background-color: #80072d; color: #ffffff; }
    .tab-active {
      background: linear-gradient(90deg, #00ff87 0%, #02efff 100%);
      color: #37003c !important;
      font-weight: 800;
    }
    @keyframes spin { to { transform: rotate(360deg); } }
    .spinner {
      width: 22px; height: 22px;
      border: 3px solid rgba(55, 0, 60, 0.2);
      border-top-color: #00ff87;
      border-radius: 50%;
      animation: spin 0.7s linear infinite;
      display: inline-block;
    }
  </style>
</head>
<body class="min-h-screen flex flex-col">

  <!-- Toast Notification -->
  <div id="toast" class="hidden fixed bottom-5 left-5 z-50 fpl-purple text-white text-xs font-bold px-4 py-3 rounded-xl shadow-2xl border-2 border-[#00ff87]"></div>

  <!-- Back-to-Top Button -->
  <button id="back-to-top" onclick="window.scrollTo({top: 0, behavior: 'smooth'})"
    class="hidden fixed bottom-5 right-5 z-40 fpl-purple text-[#00ff87] border border-[#00ff87] w-10 h-10 rounded-full shadow-xl font-black text-sm hover:scale-105 transition"
    title="Back to Top">
    ↑
  </button>

  <!-- Announcements / Updates Bar -->
  <div id="announcement-bar" class="bg-[#00ff87] text-[#37003c] text-xs font-extrabold px-4 py-1.5">
    <div class="max-w-7xl mx-auto flex items-center justify-between gap-2">
      <span id="announcement-text">PRO BUNDLE (KES 20): Unlock the Best XI Pitch + Individual Squad Transfers & Chip Guidance for this Gameweek!</span>
      <button onclick="document.getElementById('announcement-bar').classList.add('hidden')" class="text-[#37003c] hover:opacity-70 font-black">✕</button>
    </div>
  </div>

  <!-- Top Navigation Bar -->
  <header class="fpl-purple text-white sticky top-0 z-40 shadow-lg">
    <div class="max-w-7xl mx-auto px-4">
      <div class="flex flex-wrap items-center justify-between py-3 gap-3 border-b border-white/10">
        <div class="flex items-center gap-3">
          <div class="w-10 h-10 rounded-xl fpl-gradient flex items-center justify-center text-[#37003c] font-black text-xl shadow">
            PL
          </div>
          <div>
            <div class="flex items-center gap-2">
              <span class="text-lg sm:text-xl font-extrabold tracking-tight">Fantasy <span class="text-[#00ff87]">Predictor</span></span>
              <span id="gw-badge" class="text-[11px] bg-white/15 text-[#00ff87] px-2.5 py-0.5 rounded-full font-bold">GW --</span>
            </div>
            <p id="sync-status" class="text-[11px] text-purple-200">Connecting to official Premier League servers...</p>
          </div>
        </div>

        <div class="flex flex-wrap items-center gap-2">
          <div class="hidden sm:block bg-black/30 border border-white/15 rounded-lg px-3 py-1 text-right">
            <div class="text-[9px] uppercase tracking-wider text-[#02efff] font-bold">Gameweek Deadline</div>
            <div id="deadline-timer" class="text-xs font-extrabold text-white">--d --h --m</div>
          </div>

          <div class="bg-black/30 border border-white/15 rounded-lg p-1 flex text-xs font-bold">
            <button onclick="setHorizon(1)" id="h-btn-1" class="px-2.5 py-1 rounded tab-active">GW+1</button>
            <button onclick="setHorizon(3)" id="h-btn-3" class="px-2.5 py-1 rounded text-white/80 hover:text-white">3 GWs</button>
            <button onclick="setHorizon(5)" id="h-btn-5" class="px-2.5 py-1 rounded text-white/80 hover:text-white">5 GWs</button>
          </div>

          <button id="theme-btn" onclick="toggleDarkMode()" class="bg-white/15 hover:bg-white/25 text-[#00ff87] text-xs font-extrabold px-3 py-2 rounded-lg" title="Toggle Dark Mode">
            🌙 Dark
          </button>

          <button id="auth-btn" onclick="openAccountOrAuth()" class="bg-white/15 hover:bg-white/25 text-white text-xs font-bold px-3 py-2 rounded-lg">
            Sign In
          </button>

          <span id="pro-badge" class="hidden text-xs font-extrabold bg-[#00ff87] text-[#37003c] px-3 py-1.5 rounded-full">
            PRO UNLOCKED ✓
          </span>
          <button id="unlock-header-btn" onclick="openPayModal()"
            class="bg-green-500 hover:bg-green-400 text-[#37003c] text-xs font-black px-3.5 py-2 rounded-lg shadow-lg">
            Unlock Pro (KES 20)
          </button>
        </div>
      </div>

      <!-- FPL Navigation Tabs -->
      <nav class="flex items-center gap-1.5 py-2 overflow-x-auto text-xs font-bold">
        <button onclick="switchTab('best-xi')" id="nav-best-xi" class="px-4 py-2 rounded-lg tab-active transition">
          Best XI Pitch ★
        </button>
        <button onclick="switchTab('my-team')" id="nav-my-team" class="px-4 py-2 rounded-lg text-white/85 hover:bg-white/10 transition">
          My FPL Team & Transfers ★
        </button>
        <button onclick="switchTab('fixtures')" id="nav-fixtures" class="px-4 py-2 rounded-lg text-white/85 hover:bg-white/10 transition">
          Fixtures & FDR
        </button>
        <button onclick="switchTab('stats')" id="nav-stats" class="px-4 py-2 rounded-lg text-white/85 hover:bg-white/10 transition">
          Player xPts Table
        </button>
        <button onclick="syncNow()" class="ml-auto px-3 py-1.5 rounded-lg bg-white/10 hover:bg-white/20 text-[#00ff87] text-[11px] font-bold">
          ↻ Sync Live Data
        </button>
      </nav>
    </div>
  </header>

  <!-- Hero Banner with 3 Distinct Picks -->
  <section class="fpl-hero-bg text-white py-5 px-4 shadow-inner">
    <div class="max-w-7xl mx-auto">
      <div id="highlights-grid" class="grid grid-cols-1 md:grid-cols-3 gap-4">
        <div class="bg-white/10 rounded-2xl p-4 animate-pulse h-24"></div>
        <div class="bg-white/10 rounded-2xl p-4 animate-pulse h-24"></div>
        <div class="bg-white/10 rounded-2xl p-4 animate-pulse h-24"></div>
      </div>
    </div>
  </section>

  <!-- Main Workspace -->
  <main class="max-w-7xl mx-auto w-full px-4 py-6 flex-1 space-y-6">

    <!-- TAB 1: PRO BEST XI PITCH + AUTOMATED LINEUP UPDATES & INJURY NEWS -->
    <div id="tab-best-xi" class="grid grid-cols-1 lg:grid-cols-3 gap-6">
      <div class="lg:col-span-2 surface-card bg-white rounded-2xl shadow-sm border border-slate-200 overflow-hidden">
        <div class="fpl-purple text-white px-5 py-3.5 flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 class="text-base font-extrabold">Pro Best Starting XI (<span id="xi-horizon-text">GW+1</span>)</h2>
            <p class="text-[11px] text-purple-200">Optimal £83.0m starting lineup • Automatically recalculates as team news & feeds update</p>
          </div>
          <div class="flex items-center gap-3">
            <button onclick="shareWhatsApp()" class="bg-[#25D366] hover:opacity-95 text-white text-xs font-extrabold px-3 py-1.5 rounded-lg shadow">
              Share to WhatsApp
            </button>
            <div id="xi-metrics" class="text-right"></div>
          </div>
        </div>

        <div class="p-4">
          <!-- Locked Paywall Banner -->
          <div id="xi-locked-box" class="fpl-pitch rounded-2xl p-8 text-center text-white border-2 border-[#008744] space-y-3">
            <div class="inline-flex items-center justify-center w-12 h-12 rounded-full bg-[#37003c] border-2 border-[#00ff87] text-2xl shadow-lg">🔒</div>
            <h3 class="text-xl font-extrabold">Pro Feature: Best Starting XI & Captaincy</h3>
            <p class="text-xs text-white/95 max-w-md mx-auto leading-relaxed">
              Unlock both the <span class="font-extrabold text-[#00ff87]">Best 11 Pitch Lineup</span> and <span class="font-extrabold text-[#00ff87]">Individual Squad Transfers & Chip Guidance</span> for <span class="bg-[#37003c] text-[#00ff87] px-2 py-0.5 rounded font-extrabold">KES 20</span>.
            </p>
            <button onclick="openPayModal()" class="bg-[#37003c] hover:bg-black text-[#00ff87] border-2 border-[#00ff87] font-black px-6 py-3 rounded-xl text-sm shadow-xl transition">
              Unlock Pro Bundle — KES 20
            </button>
          </div>

          <!-- Unlocked Official FPL Pitch -->
          <div id="best-xi-pitch" class="hidden fpl-pitch rounded-2xl p-4 sm:p-6 border-2 border-[#008744] space-y-4"></div>
        </div>
      </div>

      <!-- Right Col: Automated Lineup Scanner & Injury News -->
      <div class="space-y-6">
        <div class="surface-card bg-white rounded-2xl shadow-sm border border-slate-200 overflow-hidden">
          <div class="bg-[#37003c] text-white px-4 py-3 flex items-center justify-between">
            <h3 class="text-sm font-extrabold">Automated Lineup & Leak Sync</h3>
            <span class="text-[10px] font-extrabold bg-[#00ff87] text-[#37003c] px-2 py-0.5 rounded">AUTO-ACTIVE</span>
          </div>
          <div class="p-4 space-y-3">
            <p class="text-xs muted-copy text-slate-600">
              Automatically scans live FPL availability news and incoming webhook/RSS feeds to adjust minutes and recalculate projections without manual overrides.
            </p>
            <div class="space-y-1.5 max-h-44 overflow-y-auto text-xs" id="active-leaks-list"></div>
          </div>
        </div>

        <div class="surface-card bg-white rounded-2xl shadow-sm border border-slate-200 overflow-hidden">
          <div class="bg-rose-600 text-white px-4 py-3 flex items-center justify-between">
            <h3 class="text-sm font-extrabold">FPL Injury & Suspension News</h3>
            <span class="text-[10px] font-bold bg-white/20 px-2 py-0.5 rounded">OFFICIAL</span>
          </div>
          <div id="injury-feed" class="p-3 space-y-2 max-h-64 overflow-y-auto text-xs"></div>
        </div>
      </div>
    </div>

    <!-- TAB 2: PRO INDIVIDUAL FPL TEAM, TARGETED TRANSFERS & RULE-BASED CHIP GUIDANCE -->
    <div id="tab-my-team" class="hidden space-y-6">
      <div class="surface-card bg-white rounded-2xl shadow-sm border border-slate-200 overflow-hidden">
        <div class="fpl-purple text-white px-5 py-4 flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 class="text-lg font-extrabold">Pro Individual Squad Analyzer, Transfers & Chip Guidance</h2>
            <p class="text-xs text-purple-200">
              Load your FPL team for personalized transfer priorities and chip timing based on free transfer banking (1/GW, max 5), -4 hits, and season chip sets.
            </p>
          </div>
          <span class="text-[11px] font-black bg-[#00ff87] text-[#37003c] px-3 py-1 rounded-full">PRO FEATURE • KES 20</span>
        </div>

        <div class="p-5 space-y-5">
          <!-- Locked State for My Team -->
          <div id="team-locked-box" class="sub-panel bg-slate-50 border border-slate-200 rounded-2xl p-6 text-center space-y-3">
            <div class="text-2xl">🔒</div>
            <h3 class="text-base font-extrabold">Unlock Individual Squad Transfers & Chip Guidance</h3>
            <p class="text-xs muted-copy text-slate-600 max-w-lg mx-auto">
              Enter your FPL Manager ID and unlock both the <b>Best XI Pitch</b> and your <b>Individual Squad & Chip Guidance</b> with one <b>KES 20</b> unlock.
            </p>
            <button onclick="openPayModal()" class="bg-green-600 hover:bg-green-500 text-white font-black px-5 py-2.5 rounded-xl text-xs shadow">
              Unlock Pro — KES 20
            </button>
          </div>

          <!-- Unlocked Squad Analyzer -->
          <div id="team-unlocked-box" class="hidden space-y-5">
            <div class="flex flex-wrap gap-3 max-w-xl">
              <input id="manager-id-input" type="number" placeholder="Enter FPL Manager ID (e.g. 895045)"
                class="input-field flex-1 bg-slate-50 border border-slate-300 rounded-xl px-4 py-2.5 text-sm font-bold" />
              <button onclick="analyzeMyTeam()" class="fpl-gradient text-[#37003c] font-extrabold px-6 py-2.5 rounded-xl text-sm shadow">
                Load My Team
              </button>
            </div>
            <div id="my-team-output"></div>
          </div>
        </div>
      </div>
    </div>

    <!-- TAB 3: UPCOMING GAMEWEEK FIXTURES & FDR -->
    <div id="tab-fixtures" class="hidden space-y-6">
      <div class="surface-card bg-white rounded-2xl shadow-sm border border-slate-200 overflow-hidden">
        <div class="fpl-purple text-white px-5 py-4 flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 id="fixtures-heading" class="text-lg font-extrabold">Gameweek Fixtures & Difficulty Ratings</h2>
            <p class="text-xs text-purple-200">Official Premier League kickoff times and Fixture Difficulty Ratings (1 = Easiest, 5 = Hardest)</p>
          </div>
          <div class="flex items-center gap-1.5 text-[11px] font-extrabold">
            <span class="px-2 py-0.5 rounded fdr-1">1</span>
            <span class="px-2 py-0.5 rounded fdr-2">2</span>
            <span class="px-2 py-0.5 rounded fdr-3">3</span>
            <span class="px-2 py-0.5 rounded fdr-4">4</span>
            <span class="px-2 py-0.5 rounded fdr-5">5</span>
          </div>
        </div>
        <div id="fixtures-grid" class="p-5 grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3"></div>
      </div>
    </div>

    <!-- TAB 4: FULL PLAYER EXPECTED POINTS TABLE -->
    <div id="tab-stats" class="hidden surface-card bg-white rounded-2xl shadow-sm border border-slate-200 overflow-hidden">
      <div class="fpl-purple text-white px-5 py-4 flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 class="text-lg font-extrabold">Player Expected Points (xPts) Projections</h2>
          <p class="text-xs text-purple-200">Full statistical rankings across GW+1, 3-GW, and 5-GW horizons</p>
        </div>
        <div class="flex flex-wrap items-center gap-2 text-xs text-[#37003c]">
          <input id="table-search" type="text" placeholder="Search player or club..." oninput="renderTable()"
            class="bg-white rounded-lg px-3 py-1.5 font-semibold" />
          <select id="pos-filter" onchange="renderTable()" class="bg-white rounded-lg px-3 py-1.5 font-bold">
            <option value="ALL">All Positions</option>
            <option value="GKP">Goalkeepers</option>
            <option value="DEF">Defenders</option>
            <option value="MID">Midfielders</option>
            <option value="FWD">Forwards</option>
          </select>
          <div class="bg-white rounded-lg px-2.5 py-1.5 font-bold flex items-center gap-1">
            <span>Max £:</span>
            <input id="price-filter" type="number" step="0.5" value="16.0" onchange="renderTable()" class="w-14 text-right font-extrabold" />
          </div>
        </div>
      </div>

      <div class="overflow-x-auto">
        <table class="w-full text-left border-collapse text-sm">
          <thead>
            <tr class="tbl-head bg-slate-100 border-b border-slate-200 text-slate-600 text-[11px] uppercase font-extrabold">
              <th class="py-3 px-3">#</th>
              <th class="py-3 px-3">Player</th>
              <th class="py-3 px-3">Club</th>
              <th class="py-3 px-3">Pos</th>
              <th class="py-3 px-3">Price</th>
              <th class="py-3 px-3">Next Fixtures</th>
              <th class="py-3 px-3">Status</th>
              <th class="py-3 px-3 text-right">xMins</th>
              <th class="py-3 px-3 text-right">GW+1</th>
              <th class="py-3 px-3 text-right">3-GW</th>
              <th class="py-3 px-3 text-right">5-GW</th>
              <th class="py-3 px-3 text-right">Pts/£m</th>
            </tr>
          </thead>
          <tbody id="predictions-body" class="divide-y divide-slate-200 dark:divide-purple-900"></tbody>
        </table>
      </div>
    </div>

  </main>

  <!-- Professional Footer -->
  <footer class="fpl-purple text-white border-t border-white/10 mt-10">
    <div class="max-w-7xl mx-auto px-4 py-8 grid grid-cols-1 md:grid-cols-3 gap-6 text-xs">
      <div class="space-y-2.5">
        <div class="font-extrabold text-base">Fantasy <span class="text-[#00ff87]">Predictor</span> KE</div>
        <p class="text-purple-200 leading-relaxed">
          Data-driven Fantasy Premier League xPts projections, Pro Best XI & individual squad transfer/chip guidance.
        </p>
        <div class="flex flex-wrap items-center gap-2 pt-1">
          <a href="__WA_LINK__" target="_blank" class="bg-[#25D366] text-white font-extrabold px-3 py-1.5 rounded-lg">WhatsApp Support</a>
          <a href="__X_LINK__" target="_blank" class="bg-white/15 hover:bg-white/25 text-white font-bold px-3 py-1.5 rounded-lg">Follow on X</a>
          <button onclick="openHelpModal()" class="bg-white/15 hover:bg-white/25 text-[#00ff87] font-bold px-3 py-1.5 rounded-lg">Quick FAQ</button>
        </div>
      </div>

      <div class="space-y-2 bg-black/25 p-4 rounded-xl border border-white/10">
        <div class="font-extrabold text-[#00ff87]">Rate Our Predictions</div>
        <div class="flex items-center gap-1.5 text-lg">
          <button onclick="setRating(1)" id="star-1" class="text-amber-400">★</button>
          <button onclick="setRating(2)" id="star-2" class="text-amber-400">★</button>
          <button onclick="setRating(3)" id="star-3" class="text-amber-400">★</button>
          <button onclick="setRating(4)" id="star-4" class="text-amber-400">★</button>
          <button onclick="setRating(5)" id="star-5" class="text-amber-400">★</button>
        </div>
        <div class="flex gap-2">
          <input id="feedback-msg" type="text" placeholder="Suggest a feature or leave feedback..."
            class="flex-1 bg-white/10 border border-white/20 rounded-lg px-2.5 py-1.5 text-white placeholder-purple-300" />
          <button onclick="sendFeedback()" class="bg-[#00ff87] text-[#37003c] font-extrabold px-3 py-1.5 rounded-lg">Send</button>
        </div>
      </div>

      <div class="space-y-2 text-purple-200">
        <div class="font-extrabold text-white">Contact & Compliance</div>
        <p>Support Email: <span class="text-[#00ff87] font-bold">__SUPPORT_EMAIL__</span></p>
        <p class="text-[11px] leading-relaxed">
          <b>Cookie & Storage Notice:</b> We use essential browser local storage strictly to save your login session, dark mode preference, and Pro unlock receipt for the active Gameweek.
        </p>
        <p class="text-[11px] text-purple-300 pt-1 border-t border-white/10">
          Independent analytics tool. Not affiliated with, endorsed by, or connected to the Premier League or Fantasy Premier League.
        </p>
      </div>
    </div>
  </footer>

  <!-- Checkout Modal -->
  <div id="pay-modal" class="hidden fixed inset-0 z-50 bg-black/75 backdrop-blur-sm flex items-center justify-center p-4">
    <div class="surface-card bg-white rounded-2xl max-w-md w-full overflow-hidden shadow-2xl border-2 border-green-500">
      <div class="bg-green-600 text-white px-5 py-4 flex justify-between items-center">
        <span class="font-black text-sm tracking-wide">PRO UNLOCK • KES 20</span>
        <button onclick="closePayModal()" class="text-white/90 hover:text-white text-lg">✕</button>
      </div>
      <div class="p-5 space-y-4">
        <div>
          <h3 class="text-lg font-extrabold">Unlock Pro Bundle (Best XI + My Squad)</h3>
          <p class="text-xs muted-copy text-slate-600 mt-1">Enter your mobile number to trigger a <b class="text-green-600">KES 20</b> prompt unlocking both the Best XI Pitch and Individual Squad Transfers & Chip Guidance.</p>
        </div>
        <input id="mpesa-phone" type="tel" placeholder="e.g. 0712345678"
          class="input-field w-full bg-slate-50 border border-slate-300 rounded-xl px-4 py-3 text-base font-bold" />
        <button id="send-stk-btn" onclick="sendMpesaPrompt()"
          class="w-full bg-green-600 hover:bg-green-500 text-white font-extrabold py-3 rounded-xl text-sm shadow">
          Send KES 20 Prompt
        </button>
        <div id="stk-status-box" class="sub-panel hidden bg-slate-50 border border-slate-200 rounded-xl p-3 text-xs space-y-2">
          <div class="flex items-center gap-2">
            <span id="stk-spinner" class="spinner"></span>
            <p id="stk-status-text" class="text-emerald-600 font-bold"></p>
          </div>
          <button id="demo-confirm-btn" onclick="confirmDemoPay()"
            class="hidden w-full fpl-purple text-[#00ff87] font-extrabold py-2.5 rounded-lg">
            [Local Demo] Confirm Payment
          </button>
        </div>
        <div class="text-center pt-1">
          <a href="__WA_LINK__" target="_blank" class="text-[11px] font-bold muted-copy text-slate-500 hover:text-green-600 underline">
            Need help with payment confirmation? Chat on WhatsApp
          </a>
        </div>
      </div>
    </div>
  </div>

  <!-- User Login / Profile & Payment History Modal -->
  <div id="auth-modal" class="hidden fixed inset-0 z-50 bg-black/70 backdrop-blur-sm flex items-center justify-center p-4">
    <div class="surface-card bg-white rounded-2xl max-w-md w-full overflow-hidden shadow-2xl">
      <div class="fpl-purple text-white px-5 py-4 flex justify-between items-center">
        <h3 id="auth-modal-title" class="text-base font-extrabold">Fantasy Predictor Account</h3>
        <button onclick="closeAuthModal()" class="text-white/80 hover:text-white text-lg">✕</button>
      </div>

      <div id="guest-auth-view" class="p-5 space-y-3">
        <input id="auth-id" type="text" placeholder="Phone Number or Email"
          class="input-field w-full bg-slate-50 border border-slate-300 rounded-xl px-3.5 py-2.5 text-sm font-semibold" />
        <input id="auth-pass" type="password" placeholder="Password"
          class="input-field w-full bg-slate-50 border border-slate-300 rounded-xl px-3.5 py-2.5 text-sm font-semibold" />
        <input id="auth-team" type="number" placeholder="Optional: Your FPL Manager ID"
          class="input-field w-full bg-slate-50 border border-slate-300 rounded-xl px-3.5 py-2.5 text-sm font-semibold" />
        <p id="auth-error" class="text-xs text-rose-500 font-bold"></p>
        <div class="grid grid-cols-2 gap-2 pt-1">
          <button onclick="submitAuth('login')" class="fpl-purple text-white font-extrabold py-2.5 rounded-xl text-sm">Log In</button>
          <button onclick="submitAuth('register')" class="fpl-gradient text-[#37003c] font-extrabold py-2.5 rounded-xl text-sm">Create Account</button>
        </div>
      </div>

      <div id="user-profile-view" class="hidden p-5 space-y-4 text-xs">
        <div class="sub-panel bg-slate-50 border border-slate-200 rounded-xl p-3 space-y-1">
          <div class="muted-copy text-slate-500">Signed in as</div>
          <div id="profile-identifier" class="font-extrabold text-sm"></div>
          <div id="profile-status" class="text-emerald-600 font-bold"></div>
        </div>

        <div class="space-y-1.5">
          <label class="font-extrabold">Saved FPL Manager ID</label>
          <div class="flex gap-2">
            <input id="profile-team-id" type="number" class="input-field flex-1 bg-slate-50 border border-slate-300 rounded-lg px-3 py-2 font-bold" />
            <button onclick="saveProfileTeamId()" class="fpl-purple text-[#00ff87] font-bold px-3 py-2 rounded-lg">Save</button>
          </div>
        </div>

        <div>
          <div class="font-extrabold mb-1.5">Payment History</div>
          <div id="payment-history-list" class="space-y-1.5 max-h-32 overflow-y-auto"></div>
        </div>

        <button onclick="logoutUser()" class="w-full bg-rose-100 hover:bg-rose-200 text-rose-700 font-extrabold py-2.5 rounded-xl">
          Sign Out
        </button>
      </div>
    </div>
  </div>

  <!-- Quick FAQ Modal -->
  <div id="help-modal" class="hidden fixed inset-0 z-50 bg-black/70 backdrop-blur-sm flex items-center justify-center p-4">
    <div class="surface-card bg-white rounded-2xl max-w-lg w-full overflow-hidden shadow-2xl">
      <div class="fpl-purple text-white px-5 py-4 flex justify-between items-center">
        <h3 class="text-base font-extrabold">Quick FAQ</h3>
        <button onclick="document.getElementById('help-modal').classList.add('hidden')" class="text-white/80 hover:text-white text-lg">✕</button>
      </div>
      <div class="p-5 space-y-3 text-xs leading-relaxed">
        <div>
          <div class="font-extrabold">Where is my FPL Manager ID?</div>
          <p class="muted-copy text-slate-600">Check your FPL Points page URL: <code>fantasy.premierleague.com/entry/<b>YOUR_ID</b>/event/...</code>.</p>
        </div>
        <div>
          <div class="font-extrabold">How does Pro unlock work?</div>
          <p class="muted-copy text-slate-600">One KES 20 unlock per active Gameweek activates both the Best XI Pitch and Individual Squad Transfers & Chip Guidance.</p>
        </div>
      </div>
    </div>
  </div>

  <script>
    let allPlayers = [];
    let currentGw = 1;
    let horizon = 1;
    let deadlineIso = "";
    let authToken = localStorage.getItem("fpl_token") || "";
    let activeRefId = localStorage.getItem("fpl_pro_ref") || "";
    let pollTimer = null;
    let selectedRating = 5;
    let isLoggedIn = false;
    let isProUnlocked = false;

    const CLUB_COLORS = {
      ARS: ["#EF0107", "#FFFFFF"], AVL: ["#670E36", "#95BFE5"], BOU: ["#DA291C", "#000000"],
      BRE: ["#E30613", "#FFFFFF"], BHA: ["#0057B8", "#FFFFFF"], BUR: ["#6C1D45", "#99D6EA"],
      CHE: ["#034694", "#FFFFFF"], CRY: ["#1B458F", "#C4122E"], EVE: ["#003399", "#FFFFFF"],
      FUL: ["#FFFFFF", "#000000"], IPS: ["#0033A0", "#FFFFFF"], LEI: ["#003090", "#FDBE11"],
      LIV: ["#C8102E", "#F6EB61"], MCI: ["#6CABDD", "#FFFFFF"], MUN: ["#DA291C", "#000000"],
      NEW: ["#241F20", "#FFFFFF"], NFO: ["#DD0000", "#FFFFFF"], SOU: ["#D71920", "#FFFFFF"],
      TOT: ["#FFFFFF", "#132257"], WHU: ["#7A263A", "#1BB1E7"], WOL: ["#FDB913", "#231F20"],
      LEE: ["#FFFFFF", "#1D428A"], SUN: ["#EB172B", "#FFFFFF"]
    };

    function applyTheme(dark) {
      document.body.classList.toggle("dark-mode", dark);
      localStorage.setItem("fpl_dark_mode", dark ? "1" : "0");
      document.getElementById("theme-btn").innerText = dark ? "☀️ Light" : "🌙 Dark";
    }

    function toggleDarkMode() {
      applyTheme(!document.body.classList.contains("dark-mode"));
    }

    window.addEventListener("scroll", () => {
      document.getElementById("back-to-top").classList.toggle("hidden", window.scrollY < 320);
    });

    function jerseySvg(teamShort, isGk) {
      const colors = isGk ? ["#1e293b", "#00ff87"] : (CLUB_COLORS[teamShort] || ["#37003c", "#00ff87"]);
      return `
        <svg viewBox="0 0 64 56" class="w-11 h-10 mx-auto drop-shadow">
          <path d="M16 6 L24 2 L40 2 L48 6 L60 16 L52 25 L46 20 L46 52 L18 52 L18 20 L12 25 L4 16 Z"
                fill="${colors[0]}" stroke="${colors[1]}" stroke-width="2.5" />
          <path d="M24 2 Q32 10 40 2" fill="none" stroke="${colors[1]}" stroke-width="2.5" />
        </svg>
      `;
    }

    function showToast(msg) {
      const t = document.getElementById("toast");
      t.innerText = msg;
      t.classList.remove("hidden");
      setTimeout(() => t.classList.add("hidden"), 3500);
    }

    function authHeaders() {
      return authToken
        ? { "Authorization": `Bearer ${authToken}`, "Content-Type": "application/json" }
        : { "Content-Type": "application/json" };
    }

    function switchTab(tabName) {
      ["best-xi", "my-team", "fixtures", "stats"].forEach(name => {
        document.getElementById(`tab-${name}`).classList.toggle("hidden", name !== tabName);
        const btn = document.getElementById(`nav-${name}`);
        if (name === tabName) {
          btn.classList.add("tab-active");
          btn.classList.remove("text-white/85");
        } else {
          btn.classList.remove("tab-active");
          btn.classList.add("text-white/85");
        }
      });
    }

    function openPayModal() { document.getElementById("pay-modal").classList.remove("hidden"); }
    function closePayModal() { document.getElementById("pay-modal").classList.add("hidden"); }
    function openHelpModal() { document.getElementById("help-modal").classList.remove("hidden"); }
    function openAccountOrAuth() {
      document.getElementById("auth-modal").classList.remove("hidden");
      document.getElementById("guest-auth-view").classList.toggle("hidden", isLoggedIn);
      document.getElementById("user-profile-view").classList.toggle("hidden", !isLoggedIn);
      document.getElementById("auth-modal-title").innerText = isLoggedIn ? "My Profile & Receipts" : "Fantasy Predictor Account";
    }
    function closeAuthModal() { document.getElementById("auth-modal").classList.add("hidden"); }

    function shareWhatsApp() {
      const top3 = allPlayers.slice(0, 3).map(p => `${p.name} (${p.xPts} xPts)`).join(", ");
      const msg = encodeURIComponent(`GW ${currentGw} FPL Best XI & top xPts picks (${top3}) on Fantasy Predictor: ${window.location.origin}`);
      window.open(`https://wa.me/?text=${msg}`, "_blank");
    }

    function setRating(n) {
      selectedRating = n;
      for (let i = 1; i <= 5; i++) {
        document.getElementById(`star-${i}`).className = i <= n ? "text-amber-400" : "text-purple-400";
      }
    }

    async function sendFeedback() {
      const message = document.getElementById("feedback-msg").value.trim();
      await fetch("/api/feedback", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ rating: selectedRating, message })
      });
      document.getElementById("feedback-msg").value = "";
      showToast("Thank you! Your rating & feedback were recorded.");
    }

    function updateCountdown() {
      if (!deadlineIso) return;
      const diff = new Date(deadlineIso).getTime() - Date.now();
      const el = document.getElementById("deadline-timer");
      if (diff <= 0) {
        el.innerText = "GAMEWEEK LIVE";
        return;
      }
      const d = Math.floor(diff / 86400000);
      const h = Math.floor((diff % 86400000) / 3600000);
      const m = Math.floor((diff % 3600000) / 60000);
      el.innerText = `${d}d ${h}h ${m}m`;
    }
    setInterval(updateCountdown, 30000);

    async function submitAuth(mode) {
      const identifier = document.getElementById("auth-id").value.trim();
      const password = document.getElementById("auth-pass").value;
      const fpl_team_id = parseInt(document.getElementById("auth-team").value) || null;
      const res = await fetch(`/api/auth/${mode}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ identifier, password, fpl_team_id })
      });
      const data = await res.json();
      if (!data.ok) {
        document.getElementById("auth-error").innerText = data.error;
        return;
      }
      authToken = data.token;
      localStorage.setItem("fpl_token", authToken);
      closeAuthModal();
      showToast("Signed in!");
      checkUserSession();
    }

    async function saveProfileTeamId() {
      const tid = parseInt(document.getElementById("profile-team-id").value) || null;
      await fetch("/api/auth/profile", {
        method: "POST",
        headers: authHeaders(),
        body: JSON.stringify({ fpl_team_id: tid })
      });
      if (tid) document.getElementById("manager-id-input").value = tid;
      showToast("FPL Manager ID saved to your profile!");
    }

    function logoutUser() {
      localStorage.removeItem("fpl_token");
      authToken = "";
      isLoggedIn = false;
      document.getElementById("auth-btn").innerText = "Sign In";
      closeAuthModal();
      showToast("Signed out.");
    }

    async function checkUserSession() {
      if (!authToken) return;
      const res = await fetch("/api/auth/me", { headers: authHeaders() });
      const data = await res.json();
      if (data.authenticated) {
        isLoggedIn = true;
        document.getElementById("auth-btn").innerText = `👤 ${data.user.identifier}`;
        document.getElementById("profile-identifier").innerText = data.user.identifier;
        document.getElementById("profile-status").innerText =
          data.user.paid_gw >= currentGw ? `Pro Active for Gameweek ${currentGw} ✓` : "Free Plan (Upgrade for KES 20)";
        if (data.user.fpl_team_id) {
          document.getElementById("manager-id-input").value = data.user.fpl_team_id;
          document.getElementById("profile-team-id").value = data.user.fpl_team_id;
        }
        const histEl = document.getElementById("payment-history-list");
        histEl.innerHTML = (data.payments && data.payments.length)
          ? data.payments.map(p => `
              <div class="sub-panel bg-slate-50 border border-slate-200 rounded-lg p-2 flex justify-between">
                <span>GW ${p.gw} • Ref <b>${p.ref_id}</b></span>
                <span class="font-extrabold ${p.status === 'PAID' ? 'text-emerald-600' : 'text-amber-500'}">KES ${p.amount} (${p.status})</span>
              </div>
            `).join("")
          : `<div class="muted-copy text-slate-400">No payments recorded yet.</div>`;

        if (data.user.paid_gw >= currentGw) {
          await unlockProFeatures();
        }
      }
    }

    async function sendMpesaPrompt() {
      const phone = document.getElementById("mpesa-phone").value.trim();
      const res = await fetch("/api/pay/stk-push", {
        method: "POST",
        headers: authHeaders(),
        body: JSON.stringify({ phone, gw: currentGw })
      });
      const data = await res.json();
      const box = document.getElementById("stk-status-box");
      const txt = document.getElementById("stk-status-text");
      const demoBtn = document.getElementById("demo-confirm-btn");
      box.classList.remove("hidden");

      if (!data.ok) {
        document.getElementById("stk-spinner").classList.add("hidden");
        txt.className = "text-rose-500 font-bold";
        txt.innerText = data.error;
        return;
      }
      document.getElementById("stk-spinner").classList.remove("hidden");
      activeRefId = data.ref_id;
      localStorage.setItem("fpl_pro_ref", activeRefId);
      txt.className = "text-emerald-600 font-bold";
      txt.innerText = data.message;

      if (data.mode === "DEMO") {
        demoBtn.classList.remove("hidden");
      } else {
        demoBtn.classList.add("hidden");
        if (pollTimer) clearInterval(pollTimer);
        pollTimer = setInterval(async () => {
          const st = await (await fetch(`/api/pay/status/${activeRefId}`, { headers: authHeaders() })).json();
          if (st.paid) {
            clearInterval(pollTimer);
            await unlockProFeatures();
            closePayModal();
            showToast("Payment confirmed! Best XI & Squad Guidance unlocked.");
          }
        }, 2500);
      }
    }

    async function confirmDemoPay() {
      await fetch(`/api/pay/demo-confirm/${activeRefId}`, { method: "POST" });
      await unlockProFeatures();
      closePayModal();
      showToast("Pro Unlocked! Best XI & Individual Squad Guidance active.");
    }

    async function unlockProFeatures() {
      isProUnlocked = true;
      document.getElementById("pro-badge").classList.remove("hidden");
      document.getElementById("unlock-header-btn").classList.add("hidden");
      document.getElementById("xi-locked-box").classList.add("hidden");
      document.getElementById("best-xi-pitch").classList.remove("hidden");
      document.getElementById("team-locked-box").classList.add("hidden");
      document.getElementById("team-unlocked-box").classList.remove("hidden");
      await loadOptimalXI();
    }

    function setHorizon(h) {
      horizon = h;
      [1, 3, 5].forEach(val => {
        const btn = document.getElementById(`h-btn-${val}`);
        btn.className = val === h ? "px-2.5 py-1 rounded tab-active" : "px-2.5 py-1 rounded text-white/80 hover:text-white";
      });
      document.getElementById("xi-horizon-text").innerText = h === 1 ? "GW+1" : `Next ${h} GWs`;
      loadAll(false);
    }

    async function syncNow() {
      showToast("Syncing official Premier League data & automated lineup scan...");
      await loadAll(true);
      showToast("Live FPL stats & automated adjustments updated!");
    }

    function renderPitchRows(playersList, pitchElId) {
      const rows = ["GKP", "DEF", "MID", "FWD"];
      const container = document.getElementById(pitchElId);
      container.innerHTML = rows.map(pos => {
        const group = playersList.filter(p => p.pos === pos);
        if (!group.length) return "";
        return `
          <div class="flex flex-wrap justify-center gap-2 sm:gap-4">
            ${group.map(p => `
              <div class="w-24 sm:w-28 text-center relative group">
                ${p.is_captain ? '<span class="absolute top-0 right-2 bg-[#37003c] text-[#00ff87] border border-[#00ff87] text-[10px] font-black w-5 h-5 rounded-full flex items-center justify-center shadow-md z-10">C</span>' : ''}
                ${p.is_vice ? '<span class="absolute top-0 right-2 bg-[#37003c] text-white text-[10px] font-black w-5 h-5 rounded-full flex items-center justify-center shadow-md z-10">V</span>' : ''}
                ${jerseySvg(p.team, p.pos === "GKP")}
                <div class="mt-1 rounded-lg overflow-hidden shadow-md border border-black/15">
                  <div class="bg-[#37003c] text-white font-extrabold text-[11px] px-1.5 py-0.5 truncate">
                    ${p.name}
                  </div>
                  <div class="bg-white text-[#37003c] text-[10px] font-bold px-1 py-0.5 truncate">
                    ${p.fixture} • £${p.price}m
                  </div>
                  <div class="fdr-${p.fdr || 3} font-black text-xs py-0.5">
                    ${p.display_pts} pts
                  </div>
                </div>
              </div>
            `).join("")}
          </div>
        `;
      }).join("");
    }

    async function loadOptimalXI() {
      if (!isProUnlocked) return;
      const res = await fetch(`/api/optimal-xi?horizon=${horizon}&ref_id=${activeRefId}`, { headers: authHeaders() });
      const data = await res.json();
      if (data.locked || !data.lineup) return;

      document.getElementById("xi-metrics").innerHTML = `
        <div class="text-[#00ff87] font-black text-xl">${data.projected_xpts} xPts</div>
        <div class="text-[11px] text-purple-200">Formation ${data.formation} • Squad Cost £${data.total_cost}m</div>
      `;
      renderPitchRows(data.lineup, "best-xi-pitch");
    }

    function renderFixtures(fixtures, gw) {
      document.getElementById("fixtures-heading").innerText = `Gameweek ${gw} Fixtures & Difficulty Ratings`;
      const grid = document.getElementById("fixtures-grid");
      if (!fixtures || !fixtures.length) {
        grid.innerHTML = `<div class="text-xs muted-copy text-slate-500">No fixtures found for Gameweek ${gw}.</div>`;
        return;
      }
      grid.innerHTML = fixtures.map(f => {
        const dt = f.kickoff_time
          ? new Date(f.kickoff_time).toLocaleString([], { weekday: 'short', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })
          : "Kickoff TBD";
        const scoreText = (f.home_score !== null && f.away_score !== null)
          ? `${f.home_score} - ${f.away_score}`
          : "VS";
        return `
          <div class="sub-panel bg-slate-50 border border-slate-200 rounded-xl p-3.5 hover:border-[#00ff87] transition">
            <div class="text-[11px] font-bold muted-copy text-slate-500 mb-2 flex justify-between">
              <span>${dt}</span>
              <span>GW ${gw}</span>
            </div>
            <div class="flex items-center justify-between gap-2">
              <div class="flex-1 text-right">
                <div class="font-extrabold text-sm">${f.home_team}</div>
                <span class="inline-block mt-1 text-[10px] font-extrabold px-2 py-0.5 rounded fdr-${f.home_fdr}">FDR ${f.home_fdr}</span>
              </div>
              <div class="px-3 py-1.5 rounded-lg bg-[#37003c] text-white font-black text-xs">
                ${scoreText}
              </div>
              <div class="flex-1 text-left">
                <div class="font-extrabold text-sm">${f.away_team}</div>
                <span class="inline-block mt-1 text-[10px] font-extrabold px-2 py-0.5 rounded fdr-${f.away_fdr}">FDR ${f.away_fdr}</span>
              </div>
            </div>
          </div>
        `;
      }).join("");
    }

    function renderHighlights(players) {
      if (!players.length) return;
      const captain = players[0];
      const diff = players.find(p => p.id !== captain.id && p.ownership < 12.0 && p.xPts >= 4.0) || players[1];
      const valuePick = [...players]
        .filter(p => p.id !== captain.id && p.id !== diff.id && p.xPts >= 4.0)
        .sort((a, b) => b.value - a.value)[0] || players[2];

      document.getElementById("highlights-grid").innerHTML = `
        <div class="bg-white/10 backdrop-blur border border-white/15 rounded-2xl p-4 flex items-center justify-between">
          <div>
            <span class="text-[10px] font-extrabold uppercase tracking-wider bg-[#00ff87] text-[#37003c] px-2 py-0.5 rounded">#1 Captain Pick</span>
            <div class="text-lg font-extrabold text-white mt-1">${captain.name} <span class="text-xs font-normal text-purple-200">(${captain.team})</span></div>
            <div class="text-xs text-purple-200">${captain.fixture} • ${captain.ownership}% Selected</div>
          </div>
          <div class="text-right">
            <div class="text-2xl font-black text-[#00ff87]">${captain.xPts}</div>
            <div class="text-[10px] uppercase text-purple-200 font-bold">xPts</div>
          </div>
        </div>
        <div class="bg-white/10 backdrop-blur border border-white/15 rounded-2xl p-4 flex items-center justify-between">
          <div>
            <span class="text-[10px] font-extrabold uppercase tracking-wider bg-[#02efff] text-[#37003c] px-2 py-0.5 rounded">Top Differential (&lt;12%)</span>
            <div class="text-lg font-extrabold text-white mt-1">${diff.name} <span class="text-xs font-normal text-purple-200">(${diff.team})</span></div>
            <div class="text-xs text-purple-200">${diff.fixture} • ${diff.ownership}% Selected</div>
          </div>
          <div class="text-right">
            <div class="text-2xl font-black text-[#02efff]">${diff.xPts}</div>
            <div class="text-[10px] uppercase text-purple-200 font-bold">xPts</div>
          </div>
        </div>
        <div class="bg-white/10 backdrop-blur border border-white/15 rounded-2xl p-4 flex items-center justify-between">
          <div>
            <span class="text-[10px] font-extrabold uppercase tracking-wider bg-amber-300 text-[#37003c] px-2 py-0.5 rounded">Best Budget Value</span>
            <div class="text-lg font-extrabold text-white mt-1">${valuePick.name} <span class="text-xs font-normal text-purple-200">(£${valuePick.price}m)</span></div>
            <div class="text-xs text-purple-200">${valuePick.fixture} • ${valuePick.value} Pts/£m</div>
          </div>
          <div class="text-right">
            <div class="text-2xl font-black text-amber-300">${valuePick.xPts}</div>
            <div class="text-[10px] uppercase text-purple-200 font-bold">xPts</div>
          </div>
        </div>
      `;
    }

    async function loadAll(refresh = false) {
      const res = await fetch(`/api/predictions?horizon=${horizon}&refresh=${refresh}`);
      const data = await res.json();
      allPlayers = data.predictions || [];
      currentGw = data.gameweek;
      deadlineIso = data.deadline_time;

      document.getElementById("gw-badge").innerText = `GAMEWEEK ${data.gameweek}`;
      document.getElementById("sync-status").innerText = `Live API Synced: ${data.last_updated}`;
      updateCountdown();

      renderHighlights(allPlayers);
      renderFixtures(data.gw_fixtures, data.gameweek);
      renderAutoLeaks(data.auto_detected_leaks, data.recent_leak_logs);
      renderInjuryFeed(data.injury_feed);
      renderTable();

      await checkUserSession();
      if (activeRefId) {
        const st = await (await fetch(`/api/pay/status/${activeRefId}`, { headers: authHeaders() })).json();
        if (st.paid) await unlockProFeatures();
      }
    }

    function renderAutoLeaks(autoList, webhookLogs) {
      const el = document.getElementById("active-leaks-list");
      const combined = [
        ...(autoList || []),
        ...(webhookLogs || []).map(l => ({ player_name: l.player_name, status: l.status, source: l.source }))
      ];
      el.innerHTML = combined.length
        ? combined.slice(0, 8).map(l => `
            <div class="sub-panel bg-slate-50 border border-slate-200 rounded-lg px-2.5 py-1.5 flex justify-between items-center">
              <span><b>${l.player_name}</b> <span class="muted-copy text-slate-500">(${l.source})</span></span>
              <span class="bg-[#37003c] text-[#00ff87] text-[10px] font-extrabold px-2 py-0.5 rounded">${l.status}</span>
            </div>
          `).join("")
        : `<div class="muted-copy text-slate-400">No flagged or leaked lineup changes detected right now.</div>`;
    }

    function renderInjuryFeed(feed) {
      document.getElementById("injury-feed").innerHTML = (feed || []).map(p => `
        <div class="sub-panel bg-slate-50 border border-slate-200 rounded-xl p-2.5">
          <div class="flex justify-between font-extrabold">
            <span>${p.name} <span class="muted-copy text-slate-500">(${p.team})</span></span>
            <span class="text-rose-500">${p.avail_tag}</span>
          </div>
          <p class="muted-copy text-slate-600 mt-0.5 leading-snug">${p.news}</p>
        </div>
      `).join("");
    }

    function renderTable() {
      const pos = document.getElementById("pos-filter").value;
      const maxPrice = parseFloat(document.getElementById("price-filter").value) || 16.0;
      const q = document.getElementById("table-search").value.toLowerCase();

      const filtered = allPlayers.filter(p =>
        (pos === "ALL" || p.pos === pos) &&
        p.price <= maxPrice &&
        (p.name.toLowerCase().includes(q) || p.team.toLowerCase().includes(q))
      ).slice(0, 50);

      document.getElementById("predictions-body").innerHTML = filtered.map((p, idx) => {
        const badge = p.avail_tag.includes("AUTO")
          ? "bg-amber-100 text-amber-800 border border-amber-300"
          : p.avail_tag === "FIT" ? "bg-emerald-100 text-emerald-800" : "bg-rose-100 text-rose-800";
        return `
          <tr class="tbl-row hover:bg-purple-50/60">
            <td class="py-2.5 px-3 muted-copy text-slate-400 font-bold text-xs">${idx + 1}</td>
            <td class="py-2.5 px-3 font-extrabold">${p.name}</td>
            <td class="py-2.5 px-3 muted-copy font-semibold text-slate-600">${p.team}</td>
            <td class="py-2.5 px-3"><span class="px-2 py-0.5 rounded bg-slate-200 text-[#37003c] text-[11px] font-extrabold">${p.pos}</span></td>
            <td class="py-2.5 px-3 font-bold">£${p.price.toFixed(1)}m</td>
            <td class="py-2.5 px-3 text-xs font-semibold">${horizon === 1 ? p.fixture : p.horizon_fixtures}</td>
            <td class="py-2.5 px-3"><span class="px-2 py-0.5 rounded text-[11px] font-bold ${badge}">${p.avail_tag}</span></td>
            <td class="py-2.5 px-3 text-right font-semibold text-xs">${p.xMins}</td>
            <td class="py-2.5 px-3 text-right font-black">${p.xPts.toFixed(1)}</td>
            <td class="py-2.5 px-3 text-right font-bold text-sky-500">${p.xPts_3gw.toFixed(1)}</td>
            <td class="py-2.5 px-3 text-right font-bold text-purple-400">${p.xPts_5gw.toFixed(1)}</td>
            <td class="py-2.5 px-3 text-right text-xs muted-copy font-bold text-slate-500">${p.value.toFixed(2)}</td>
          </tr>
        `;
      }).join("");
    }

    async function analyzeMyTeam() {
      const id = document.getElementById("manager-id-input").value;
      if (!id) return showToast("Enter your FPL Manager ID first.");
      const out = document.getElementById("my-team-output");
      out.innerHTML = `<div class="flex items-center gap-2 text-xs font-bold"><span class="spinner"></span> Loading official FPL squad #${id}...</div>`;

      const res = await fetch(`/api/my-team/${id}?horizon=${horizon}&ref_id=${activeRefId}`, { headers: authHeaders() });
      const data = await res.json();
      if (data.locked) {
        document.getElementById("team-locked-box").classList.remove("hidden");
        document.getElementById("team-unlocked-box").classList.add("hidden");
        return;
      }
      if (data.error) {
        out.innerHTML = `<span class="text-rose-500 font-bold text-xs">${data.error}</span>`;
        return;
      }

      const chip = data.chip_recommendation || {};
      const rules = data.rules_summary || {};
      const transfersHtml = data.recommended_transfers.length
        ? data.recommended_transfers.map(t => `
            <div class="sub-panel flex flex-wrap items-center justify-between bg-slate-50 border border-slate-200 rounded-xl px-4 py-2.5 text-xs gap-2">
              <div>
                <span class="text-rose-500 font-extrabold">SELL ${t.sell_name}</span> (£${t.sell_price}m • ${t.sell_pts} xPts • ${t.sell_reason})
                <span class="mx-2 muted-copy font-bold">→</span>
                <span class="text-emerald-600 font-extrabold">BUY ${t.buy_name}</span> (£${t.buy_price}m • ${t.buy_pts} xPts • ${t.buy_fixture})
                <div class="text-[11px] muted-copy text-slate-500 mt-0.5">${t.hit_verdict}</div>
              </div>
              <span class="bg-[#37003c] text-[#00ff87] font-extrabold px-2.5 py-1 rounded-lg">+${t.gain} xPts</span>
            </div>
          `).join("")
        : `<div class="sub-panel bg-slate-50 border border-slate-200 rounded-xl p-3 text-xs font-semibold">Your squad has no urgent problem spots—banking your 1 free transfer (up to 5 max) is the cleanest play.</div>`;

      const starters = data.squad.filter(p => p.squad_slot <= 11);
      const bench = data.squad.filter(p => p.squad_slot > 11);

      out.innerHTML = `
        <div class="space-y-5">
          <div class="flex flex-wrap items-center justify-between fpl-purple text-white rounded-2xl p-4 text-xs">
            <div>
              <div class="font-extrabold text-base">${data.team_name} <span class="text-purple-200 font-normal">(${data.manager_name})</span></div>
              <div class="text-purple-200 mt-0.5">${data.season_half} • Bank: <b class="text-[#00ff87]">£${data.bank}m</b> • Bench xPts: <b>${data.bench_xpts}</b> • Rank: <b>${data.overall_rank ? data.overall_rank.toLocaleString() : 'N/A'}</b></div>
            </div>
            <div class="text-right">
              <div class="text-[#00ff87] font-black text-xl">${data.projected_squad_pts} xPts</div>
              <div class="text-[11px] text-purple-200">Projected Starting XI</div>
            </div>
          </div>

          <!-- Individual Chip & Transfer Guidance Based on FPL Rules -->
          <div class="sub-panel bg-slate-50 border-2 border-[#00ff87]/60 rounded-2xl p-4 space-y-2">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <span class="text-xs font-black uppercase text-[#00ff87] bg-[#37003c] px-2.5 py-1 rounded-lg">
                Recommended Move / Chip: ${chip.action || "1 Free Transfer"}
              </span>
              <span class="text-[11px] font-bold">TC Ceiling Pick: <b>${chip.top_tc_candidate || "N/A"}</b></span>
            </div>
            <p class="text-xs leading-relaxed">${chip.reason || ""}</p>
            <div class="pt-2 border-t border-slate-200 dark:border-purple-900 text-[11px] muted-copy text-slate-600 space-y-1">
              <div><b>Transfers & Hits:</b> ${rules.ft_rule || ""}</div>
              <div><b>Chips:</b> ${rules.chip_rule || ""}</div>
            </div>
          </div>

          <div class="space-y-2">
            <div class="text-xs font-extrabold uppercase">Targeted Transfer Options (Within £${data.bank}m Bank & Max 3/Club)</div>
            ${transfersHtml}
          </div>

          <div id="my-squad-pitch" class="fpl-pitch rounded-2xl p-4 sm:p-6 border-2 border-[#008744] space-y-4"></div>

          <div class="sub-panel bg-slate-100 border border-slate-200 rounded-2xl p-4">
            <div class="text-xs font-extrabold uppercase muted-copy text-slate-600 mb-2.5">Substitutes Bench (${data.bench_xpts} Combined xPts)</div>
            <div class="grid grid-cols-2 sm:grid-cols-4 gap-3 text-xs">
              ${bench.map(b => `
                <div class="surface-card bg-white border border-slate-200 rounded-xl p-2.5 text-center shadow-sm">
                  <div class="text-[10px] font-extrabold muted-copy text-slate-500">${b.pos} • ${b.team}</div>
                  <div class="font-extrabold truncate my-0.5">${b.name}</div>
                  <div class="text-emerald-600 font-black">${b.display_pts} xPts</div>
                </div>
              `).join("")}
            </div>
          </div>
        </div>
      `;
      renderPitchRows(starters, "my-squad-pitch");
    }

    applyTheme(localStorage.getItem("fpl_dark_mode") === "1");
    setInterval(() => loadAll(false), 300000);
    loadAll(false);
  </script>
</body>
</html>
"""
    wa_link = f"https://wa.me/{SUPPORT_WHATSAPP}?text=Hi%20Fantasy%20Predictor%20Support%2C%20I%20need%20help%20with%20my%20FPL%20Pro%20unlock."
    html = (
        html.replace("__WA_LINK__", wa_link)
        .replace("__X_LINK__", SOCIAL_X_URL)
        .replace("__SUPPORT_EMAIL__", SUPPORT_EMAIL)
    )
    return html


if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=False)