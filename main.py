import os
import time
import uuid
import base64
import secrets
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
    sync_fpl_api,
    auto_scan_team_news_and_leaks,
    poll_twitter_rss_feeds,
    parse_and_apply_leak_tweet,
    optimize_best_xi,
    analyze_manager_squad,
)

# ==============================================================================
# CHIPPED — CONTACT, PAYMENT & OTP SETTINGS (Configure via Render Env Vars)
# ==============================================================================
BRAND_NAME = "Chipped"
SUPPORT_WHATSAPP = os.getenv("SUPPORT_WHATSAPP", "254712345678")
SUPPORT_EMAIL = os.getenv("SUPPORT_EMAIL", "support@chipped.co.ke")
SOCIAL_X_URL = os.getenv("SOCIAL_X_URL", "https://x.com")

PAYMENT_PROVIDER = os.getenv("PAYMENT_PROVIDER", "PAYSTACK")  # DEMO | PAYSTACK | INTASEND | DARAJA
UNLOCK_PRICE_KES = 20
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "chipped_secret_2026")
TWITTER_RSS_FEEDS = os.getenv("TWITTER_RSS_FEEDS", "").split(",")

PAYSTACK_SECRET_KEY = os.getenv("PAYSTACK_SECRET_KEY", "")
INTASEND_SECRET_KEY = os.getenv("INTASEND_SECRET_KEY", "")
DARAJA_CONSUMER_KEY = os.getenv("DARAJA_CONSUMER_KEY", "")
DARAJA_CONSUMER_SECRET = os.getenv("DARAJA_CONSUMER_SECRET", "")
DARAJA_SHORTCODE = os.getenv("DARAJA_SHORTCODE", "174379")
DARAJA_PASSKEY = os.getenv("DARAJA_PASSKEY", "")
PUBLIC_CALLBACK_URL = os.getenv("PUBLIC_CALLBACK_URL", "https://your-app.onrender.com/api/payments/stk-callback")

# Optional Africa's Talking SMS OTP settings
AT_USERNAME = os.getenv("AT_USERNAME", "")
AT_API_KEY = os.getenv("AT_API_KEY", "")
AT_SENDER_ID = os.getenv("AT_SENDER_ID", "")

app = FastAPI(title="Chipped — FPL Analytics", version="10.0.0")
scheduler = BackgroundScheduler()


def normalize_kenyan_phone(phone: str) -> str:
    digits = "".join(ch for ch in phone if ch.isdigit())
    if digits.startswith("0") and len(digits) == 10:
        return "254" + digits[1:]
    if (digits.startswith("7") or digits.startswith("1")) and len(digits) == 9:
        return "254" + digits
    return digits


def ensure_extra_tables():
    conn = get_conn()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS user_feedback (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rating INTEGER,
            message TEXT,
            created_at REAL
        );
        CREATE TABLE IF NOT EXISTS otp_codes (
            phone TEXT PRIMARY KEY,
            code TEXT NOT NULL,
            expires_at REAL NOT NULL
        );
        """
    )
    conn.commit()
    conn.close()


def send_sms_otp(phone_254: str, code: str) -> bool:
    if not AT_USERNAME or not AT_API_KEY:
        return False
    try:
        payload = {
            "username": AT_USERNAME,
            "to": f"+{phone_254}",
            "message": f"Your Chipped verification code is {code}. Valid for 5 minutes.",
        }
        if AT_SENDER_ID.strip():
            payload["from"] = AT_SENDER_ID.strip()
        res = requests.post(
            "https://api.africastalking.com/version1/messaging",
            headers={
                "apiKey": AT_API_KEY,
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
            data=payload,
            timeout=15,
        )
        return res.status_code in (200, 201)
    except Exception:
        return False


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


class OtpRequestPayload(BaseModel):
    phone: str


class RegisterOtpPayload(BaseModel):
    phone: str
    otp: str
    password: str
    fpl_team_id: Optional[int] = None


class LoginPayload(BaseModel):
    identifier: str
    password: str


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


@app.post("/api/auth/request-otp")
def api_request_otp(payload: OtpRequestPayload):
    phone_254 = normalize_kenyan_phone(payload.phone)
    if len(phone_254) != 12 or not phone_254.startswith("254"):
        return {"ok": False, "error": "Enter a valid Kenyan phone number (e.g., 0712345678)."}

    code = f"{secrets.randbelow(900000) + 100000}"
    expires_at = time.time() + 300
    conn = get_conn()
    conn.execute(
        "INSERT OR REPLACE INTO otp_codes (phone, code, expires_at) VALUES (?, ?, ?)",
        (phone_254, code, expires_at),
    )
    conn.commit()
    conn.close()

    sms_sent = send_sms_otp(phone_254, code)
    if sms_sent:
        return {"ok": True, "sms_sent": True, "message": f"OTP sent via SMS to +{phone_254}."}
    return {
        "ok": True,
        "sms_sent": False,
        "dev_otp": code,
        "message": f"OTP generated for +{phone_254} (SMS gateway not configured—use test code {code} to verify).",
    }


@app.post("/api/auth/register")
def api_register(payload: RegisterOtpPayload):
    phone_254 = normalize_kenyan_phone(payload.phone)
    if len(phone_254) != 12 or not phone_254.startswith("254"):
        return {"ok": False, "error": "Enter a valid Kenyan phone number (e.g., 0712345678)."}
    if len(payload.password) < 4:
        return {"ok": False, "error": "Password must be at least 4 characters."}

    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT code, expires_at FROM otp_codes WHERE phone = ?", (phone_254,))
    row = cur.fetchone()
    if not row or row["code"] != payload.otp.strip() or time.time() > float(row["expires_at"]):
        conn.close()
        return {"ok": False, "error": "Invalid or expired OTP. Request a new code first."}

    cur.execute("DELETE FROM otp_codes WHERE phone = ?", (phone_254,))
    conn.commit()
    conn.close()

    return register_user(phone_254, payload.password, payload.fpl_team_id)


@app.post("/api/auth/login")
def api_login(payload: LoginPayload):
    norm = normalize_kenyan_phone(payload.identifier)
    ident = norm if (len(norm) == 12 and norm.startswith("254")) else payload.identifier.strip().lower()
    return login_user(ident, payload.password)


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
        if PAYMENT_PROVIDER == "PAYSTACK":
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
                record_payment(ref_id, user_id, phone_254, req.gw, UNLOCK_PRICE_KES)
                return {
                    "ok": True,
                    "mode": "LIVE",
                    "ref_id": ref_id,
                    "message": f"Payment prompt sent to +{phone_254}. Enter your PIN to unlock.",
                }
            return {"ok": False, "error": res.get("message", "Paystack payment request failed.")}

        elif PAYMENT_PROVIDER == "INTASEND":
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
                    "AccountReference": "Chipped",
                    "TransactionDesc": "Chipped FPL Best XI & Squad Pro",
                },
                timeout=20,
            ).json()

            if str(stk_res.get("ResponseCode")) == "0":
                record_payment(ref_id, user_id, phone_254, req.gw, UNLOCK_PRICE_KES)
                return {"ok": True, "mode": "LIVE", "ref_id": ref_id, "message": f"Payment prompt sent to {phone_254}. Enter PIN!"}
            return {"ok": False, "error": stk_res.get("errorMessage", "Safaricom request failed.")}

        return {"ok": False, "error": "Unsupported payment provider configured."}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


@app.post("/api/pay/demo-confirm/{ref_id}")
def confirm_demo_pay(ref_id: str):
    pay = mark_payment_paid(ref_id)
    return {"ok": bool(pay), "paid": bool(pay)}


@app.post("/api/payments/stk-callback")
async def payment_webhook_callback(request: Request, ref: Optional[str] = None):
    try:
        payload = await request.json()
    except Exception:
        payload = {}

    stk = payload.get("Body", {}).get("stkCallback", {})
    if stk and str(stk.get("ResultCode")) == "0" and ref:
        mark_payment_paid(ref)

    api_ref = payload.get("api_ref")
    if api_ref and payload.get("state") == "COMPLETE":
        mark_payment_paid(api_ref)

    if payload.get("event") == "charge.success":
        ps_ref = payload.get("data", {}).get("reference")
        if ps_ref:
            mark_payment_paid(ps_ref)

    return {"ResultCode": 0, "ResultDesc": "Accepted"}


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
    from engine import get_dashboard_data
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
          <title>404 — Chipped</title>
          <script src="https://cdn.tailwindcss.com"></script>
        </head>
        <body class="bg-[#37003c] text-white min-h-screen flex items-center justify-center p-6 text-center font-sans">
          <div class="max-w-md space-y-4">
            <div class="text-6xl font-black text-[#00ff87]">404</div>
            <h1 class="text-2xl font-extrabold">Caught Offside!</h1>
            <p class="text-sm text-purple-200">The page you are looking for does not exist.</p>
            <a href="/" class="inline-block bg-[#00ff87] text-[#37003c] font-black px-6 py-3 rounded-xl text-sm shadow-lg">
              ← Back to Chipped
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
  <title>Chipped — Live xPts, Pro Best XI & Individual Squad Transfers</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&display=swap" rel="stylesheet">
  <style>
    html { scroll-behavior: smooth; }
    body { font-family: 'Plus Jakarta Sans', sans-serif; background-color: #f4f5f7; color: #37003c; }
    .fpl-purple { background-color: #37003c; }
    .fpl-gradient { background: linear-gradient(90deg, #00ff87 0%, #02efff 100%); }
    .fpl-hero-bg { background: linear-gradient(135deg, #37003c 0%, #5a0063 55%, #240028 100%); }
    .fpl-pitch {
      background:
        linear-gradient(to bottom, rgba(255,255,255,0.28) 2px, transparent 2px),
        repeating-linear-gradient(to bottom, #00b159 0px, #00b159 54px, #009e4f 54px, #009e4f 108px);
    }
    .fdr-1 { background-color: #375523; color: #ffffff; }
    .fdr-2 { background-color: #01fc7a; color: #37003c; }
    .fdr-3 { background-color: #e7e7e7; color: #37003c; }
    .fdr-4 { background-color: #ff1751; color: #ffffff; }
    .fdr-5 { background-color: #80072d; color: #ffffff; }
    .tab-active { background: linear-gradient(90deg, #00ff87 0%, #02efff 100%); color: #37003c !important; font-weight: 800; }
    @keyframes spin { to { transform: rotate(360deg); } }
    .spinner { width: 20px; height: 20px; border: 3px solid rgba(55,0,60,0.2); border-top-color: #00ff87; border-radius: 50%; animation: spin 0.7s linear infinite; display: inline-block; }
  </style>
</head>
<body class="min-h-screen flex flex-col">

  <div id="toast" class="hidden fixed bottom-5 left-5 z-50 fpl-purple text-white text-xs font-bold px-4 py-3 rounded-xl shadow-2xl border-2 border-[#00ff87]"></div>

  <!-- MANDATORY ENTRY AUTH GATE (Shown until registered/logged in) -->
  <div id="entry-auth-gate" class="fixed inset-0 z-50 fpl-hero-bg flex items-center justify-center p-4 overflow-y-auto">
    <div class="bg-white text-[#37003c] rounded-3xl max-w-md w-full overflow-hidden shadow-2xl border-2 border-[#00ff87]">
      <div class="fpl-purple text-white px-6 py-5">
        <div class="flex items-center gap-3">
          <div class="w-10 h-10 rounded-xl fpl-gradient flex items-center justify-center text-[#37003c] font-black text-lg">CH</div>
          <div>
            <h1 class="text-xl font-black tracking-tight">Chipped</h1>
            <p class="text-xs text-purple-200">Register with your phone & OTP or sign in to enter</p>
          </div>
        </div>
        <div class="grid grid-cols-2 gap-2 mt-4 bg-black/30 p-1 rounded-xl text-xs font-extrabold">
          <button id="mode-register-btn" onclick="setAuthMode('register')" class="py-2 rounded-lg tab-active">Register (OTP)</button>
          <button id="mode-login-btn" onclick="setAuthMode('login')" class="py-2 rounded-lg text-white/80">Log In</button>
        </div>
      </div>

      <!-- REGISTER WITH PHONE + OTP -->
      <div id="gate-register-form" class="p-6 space-y-3.5 text-sm">
        <div>
          <label class="block text-xs font-extrabold mb-1">Phone Number (Kenya)</label>
          <div class="flex gap-2">
            <input id="reg-phone" type="tel" placeholder="0712345678"
              class="flex-1 bg-slate-50 border border-slate-300 rounded-xl px-3.5 py-2.5 font-bold" />
            <button onclick="requestOtp()" class="fpl-purple text-[#00ff87] font-extrabold px-3.5 py-2.5 rounded-xl text-xs whitespace-nowrap">
              Send OTP
            </button>
          </div>
          <p id="otp-hint" class="text-[11px] text-emerald-700 font-bold mt-1"></p>
        </div>

        <div>
          <label class="block text-xs font-extrabold mb-1">6-Digit OTP Code</label>
          <input id="reg-otp" type="text" maxlength="6" placeholder="Enter 6-digit OTP"
            class="w-full bg-slate-50 border border-slate-300 rounded-xl px-3.5 py-2.5 font-bold tracking-widest" />
        </div>

        <div>
          <label class="block text-xs font-extrabold mb-1">Create Password</label>
          <input id="reg-password" type="password" placeholder="At least 4 characters"
            class="w-full bg-slate-50 border border-slate-300 rounded-xl px-3.5 py-2.5 font-semibold" />
        </div>

        <div>
          <label class="block text-xs font-extrabold mb-1">FPL Team ID (Optional)</label>
          <input id="reg-team-id" type="number" placeholder="e.g. 895045"
            class="w-full bg-slate-50 border border-slate-300 rounded-xl px-3.5 py-2.5 font-semibold" />
        </div>

        <p id="gate-error" class="text-xs text-rose-600 font-bold"></p>
        <button onclick="submitRegister()" class="w-full fpl-gradient text-[#37003c] font-black py-3 rounded-xl text-sm shadow-lg">
          Verify OTP & Enter Chipped
        </button>
      </div>

      <!-- LOGIN FORM -->
      <div id="gate-login-form" class="hidden p-6 space-y-3.5 text-sm">
        <div>
          <label class="block text-xs font-extrabold mb-1">Phone Number or Account ID</label>
          <input id="login-id" type="text" placeholder="0712345678"
            class="w-full bg-slate-50 border border-slate-300 rounded-xl px-3.5 py-2.5 font-bold" />
        </div>
        <div>
          <label class="block text-xs font-extrabold mb-1">Password</label>
          <input id="login-pass" type="password" placeholder="Your password"
            class="w-full bg-slate-50 border border-slate-300 rounded-xl px-3.5 py-2.5 font-semibold" />
        </div>
        <p id="login-error" class="text-xs text-rose-600 font-bold"></p>
        <button onclick="submitLogin()" class="w-full fpl-purple text-[#00ff87] font-black py-3 rounded-xl text-sm shadow-lg">
          Log In to Chipped
        </button>
      </div>
    </div>
  </div>

  <!-- MAIN APP (Visible once authenticated) -->
  <div id="app-shell" class="hidden min-h-screen flex flex-col">
    <header class="fpl-purple text-white sticky top-0 z-40 shadow-lg">
      <div class="max-w-7xl mx-auto px-4 py-3 flex flex-wrap items-center justify-between gap-3">
        <div class="flex items-center gap-3">
          <div class="w-10 h-10 rounded-xl fpl-gradient flex items-center justify-center text-[#37003c] font-black text-xl">CH</div>
          <div>
            <div class="flex items-center gap-2">
              <span class="text-xl font-extrabold tracking-tight">Chip<span class="text-[#00ff87]">ped</span></span>
              <span id="gw-badge" class="text-[11px] bg-white/15 text-[#00ff87] px-2.5 py-0.5 rounded-full font-bold">GW --</span>
            </div>
            <p id="sync-status" class="text-[11px] text-purple-200">Syncing FPL data...</p>
          </div>
        </div>

        <div class="flex flex-wrap items-center gap-2">
          <span id="user-badge" class="text-xs font-bold bg-white/10 px-3 py-1.5 rounded-lg"></span>
          <span id="pro-badge" class="hidden text-xs font-extrabold bg-[#00ff87] text-[#37003c] px-3 py-1.5 rounded-full">PRO UNLOCKED ✓</span>
          <button id="unlock-header-btn" onclick="openPayModal()" class="bg-green-500 hover:bg-green-400 text-[#37003c] text-xs font-black px-3.5 py-2 rounded-lg">
            Unlock Pro (KES 20)
          </button>
          <button onclick="logoutUser()" class="bg-white/15 hover:bg-white/25 text-xs font-bold px-3 py-2 rounded-lg">
            Sign Out
          </button>
        </div>
      </div>

      <nav class="max-w-7xl mx-auto px-4 flex items-center gap-1.5 pb-2.5 overflow-x-auto text-xs font-bold">
        <button onclick="switchTab('best-xi')" id="nav-best-xi" class="px-4 py-2 rounded-lg tab-active">Best XI Pitch ★</button>
        <button onclick="switchTab('my-team')" id="nav-my-team" class="px-4 py-2 rounded-lg text-white/85 hover:bg-white/10">My FPL Team & Transfers ★</button>
        <button onclick="switchTab('fixtures')" id="nav-fixtures" class="px-4 py-2 rounded-lg text-white/85 hover:bg-white/10">Fixtures & FDR</button>
        <button onclick="switchTab('stats')" id="nav-stats" class="px-4 py-2 rounded-lg text-white/85 hover:bg-white/10">Player xPts Table</button>
      </nav>
    </header>

    <section class="fpl-hero-bg text-white py-5 px-4">
      <div id="highlights-grid" class="max-w-7xl mx-auto grid grid-cols-1 md:grid-cols-3 gap-4"></div>
    </section>

    <main class="max-w-7xl mx-auto w-full px-4 py-6 flex-1 space-y-6">
      <div id="tab-best-xi" class="bg-white rounded-2xl shadow-sm border border-slate-200 overflow-hidden">
        <div class="fpl-purple text-white px-5 py-3.5 flex items-center justify-between">
          <div>
            <h2 class="text-base font-extrabold">Pro Best Starting XI</h2>
            <p class="text-[11px] text-purple-200">Optimal £83.0m starting lineup • Automatically updates with team news</p>
          </div>
          <div id="xi-metrics" class="text-right"></div>
        </div>
        <div class="p-4">
          <div id="xi-locked-box" class="fpl-pitch rounded-2xl p-8 text-center text-white space-y-3">
            <div class="text-2xl">🔒</div>
            <h3 class="text-xl font-extrabold">Unlock Best XI & Squad Advisor</h3>
            <p class="text-xs text-white/90 max-w-md mx-auto">Unlock both the Best XI Pitch and Individual Squad Transfers & Chip Guidance for KES 20.</p>
            <button onclick="openPayModal()" class="bg-[#37003c] text-[#00ff87] border-2 border-[#00ff87] font-black px-6 py-3 rounded-xl text-sm">
              Unlock Pro — KES 20
            </button>
          </div>
          <div id="best-xi-pitch" class="hidden fpl-pitch rounded-2xl p-4 sm:p-6 space-y-4"></div>
        </div>
      </div>

      <div id="tab-my-team" class="hidden bg-white rounded-2xl shadow-sm border border-slate-200 p-5 space-y-4">
        <h2 class="text-lg font-extrabold">Individual Squad Analyzer, Transfers & Chip Guidance</h2>
        <div id="team-locked-box" class="bg-slate-50 border border-slate-200 rounded-2xl p-6 text-center space-y-3">
          <p class="text-xs text-slate-600">Unlock Pro (KES 20) to load your FPL squad, transfer targets, and chip guidance.</p>
          <button onclick="openPayModal()" class="bg-green-600 text-white font-black px-5 py-2.5 rounded-xl text-xs">Unlock Pro — KES 20</button>
        </div>
        <div id="team-unlocked-box" class="hidden space-y-4">
          <div class="flex gap-3 max-w-xl">
            <input id="manager-id-input" type="number" placeholder="Enter FPL Manager ID" class="flex-1 bg-slate-50 border border-slate-300 rounded-xl px-4 py-2.5 text-sm font-bold" />
            <button onclick="analyzeMyTeam()" class="fpl-gradient text-[#37003c] font-extrabold px-6 py-2.5 rounded-xl text-sm">Load My Team</button>
          </div>
          <div id="my-team-output"></div>
        </div>
      </div>

      <div id="tab-fixtures" class="hidden bg-white rounded-2xl shadow-sm border border-slate-200 p-5">
        <h2 id="fixtures-heading" class="text-lg font-extrabold mb-4">Fixtures & FDR</h2>
        <div id="fixtures-grid" class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3"></div>
      </div>

      <div id="tab-stats" class="hidden bg-white rounded-2xl shadow-sm border border-slate-200 overflow-hidden">
        <div class="overflow-x-auto">
          <table class="w-full text-left border-collapse text-sm">
            <thead>
              <tr class="bg-slate-100 border-b text-slate-600 text-[11px] uppercase font-extrabold">
                <th class="py-3 px-3">#</th>
                <th class="py-3 px-3">Player</th>
                <th class="py-3 px-3">Club</th>
                <th class="py-3 px-3">Pos</th>
                <th class="py-3 px-3">Price</th>
                <th class="py-3 px-3">Fixture</th>
                <th class="py-3 px-3">Status</th>
                <th class="py-3 px-3 text-right">xPts</th>
              </tr>
            </thead>
            <tbody id="predictions-body" class="divide-y"></tbody>
          </table>
        </div>
      </div>
    </main>

    <footer class="fpl-purple text-white border-t border-white/10 mt-10">
      <div class="max-w-7xl mx-auto px-4 py-6 flex flex-wrap items-center justify-between gap-4 text-xs">
        <div>
          <span class="font-extrabold text-sm">Chipped</span> • Support: <span class="text-[#00ff87] font-bold">__SUPPORT_EMAIL__</span>
        </div>
        <div class="flex items-center gap-2">
          <a href="__WA_LINK__" target="_blank" class="bg-[#25D366] text-white font-extrabold px-3 py-1.5 rounded-lg">WhatsApp Support</a>
          <a href="__X_LINK__" target="_blank" class="bg-white/15 px-3 py-1.5 rounded-lg font-bold">X</a>
        </div>
        <div class="text-[11px] text-purple-300">Independent FPL analytics tool. Not affiliated with the Premier League.</div>
      </div>
    </footer>
  </div>

  <!-- PAYMENT MODAL -->
  <div id="pay-modal" class="hidden fixed inset-0 z-50 bg-black/75 flex items-center justify-center p-4">
    <div class="bg-white rounded-2xl max-w-md w-full overflow-hidden shadow-2xl border-2 border-green-500">
      <div class="bg-green-600 text-white px-5 py-4 flex justify-between items-center">
        <span class="font-black text-sm">CHIPPED PRO • KES 20</span>
        <button onclick="closePayModal()" class="text-lg">✕</button>
      </div>
      <div class="p-5 space-y-4">
        <h3 class="text-lg font-extrabold">Unlock Best XI & Individual Squad Advisor</h3>
        <p class="text-xs text-slate-600">Enter your mobile number to receive a <b>KES 20</b> payment prompt.</p>
        <input id="mpesa-phone" type="tel" placeholder="0712345678" class="w-full bg-slate-50 border border-slate-300 rounded-xl px-4 py-3 text-base font-bold" />
        <button onclick="sendStkPrompt()" class="w-full bg-green-600 hover:bg-green-500 text-white font-extrabold py-3 rounded-xl text-sm">
          Send KES 20 Prompt
        </button>
        <div id="stk-status-box" class="hidden bg-slate-50 border border-slate-200 rounded-xl p-3 text-xs space-y-2">
          <div class="flex items-center gap-2">
            <span id="stk-spinner" class="spinner"></span>
            <p id="stk-status-text" class="text-emerald-700 font-bold"></p>
          </div>
          <button id="demo-confirm-btn" onclick="confirmDemoPay()" class="hidden w-full fpl-purple text-[#00ff87] font-extrabold py-2 rounded-lg">
            [Demo] Confirm Payment
          </button>
        </div>
      </div>
    </div>
  </div>

  <script>
    let allPlayers = [];
    let currentGw = 1;
    let authToken = localStorage.getItem("chipped_token") || "";
    let activeRefId = localStorage.getItem("chipped_pro_ref") || "";
    let pollTimer = null;
    let isProUnlocked = false;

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

    function setAuthMode(mode) {
      const isReg = mode === "register";
      document.getElementById("gate-register-form").classList.toggle("hidden", !isReg);
      document.getElementById("gate-login-form").classList.toggle("hidden", isReg);
      document.getElementById("mode-register-btn").className = isReg ? "py-2 rounded-lg tab-active" : "py-2 rounded-lg text-white/80";
      document.getElementById("mode-login-btn").className = !isReg ? "py-2 rounded-lg tab-active" : "py-2 rounded-lg text-white/80";
    }

    async function requestOtp() {
      const phone = document.getElementById("reg-phone").value.trim();
      const res = await fetch("/api/auth/request-otp", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ phone })
      });
      const data = await res.json();
      document.getElementById("gate-error").innerText = data.ok ? "" : data.error;
      if (data.ok) {
        document.getElementById("otp-hint").innerText = data.message;
        if (data.dev_otp) document.getElementById("reg-otp").value = data.dev_otp;
      }
    }

    async function submitRegister() {
      const phone = document.getElementById("reg-phone").value.trim();
      const otp = document.getElementById("reg-otp").value.trim();
      const password = document.getElementById("reg-password").value;
      const fpl_team_id = parseInt(document.getElementById("reg-team-id").value) || null;
      const res = await fetch("/api/auth/register", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ phone, otp, password, fpl_team_id })
      });
      const data = await res.json();
      if (!data.ok) {
        document.getElementById("gate-error").innerText = data.error;
        return;
      }
      authToken = data.token;
      localStorage.setItem("chipped_token", authToken);
      await enterApp(data.user);
    }

    async function submitLogin() {
      const identifier = document.getElementById("login-id").value.trim();
      const password = document.getElementById("login-pass").value;
      const res = await fetch("/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ identifier, password })
      });
      const data = await res.json();
      if (!data.ok) {
        document.getElementById("login-error").innerText = data.error;
        return;
      }
      authToken = data.token;
      localStorage.setItem("chipped_token", authToken);
      await enterApp(data.user);
    }

    function logoutUser() {
      localStorage.removeItem("chipped_token");
      authToken = "";
      isProUnlocked = false;
      document.getElementById("app-shell").classList.add("hidden");
      document.getElementById("entry-auth-gate").classList.remove("hidden");
    }

    async function enterApp(user) {
      document.getElementById("entry-auth-gate").classList.add("hidden");
      document.getElementById("app-shell").classList.remove("hidden");
      document.getElementById("user-badge").innerText = `👤 ${user.identifier}`;
      if (user.fpl_team_id) document.getElementById("manager-id-input").value = user.fpl_team_id;
      await loadAll(false);
      if (user.paid_gw >= currentGw) await unlockProFeatures();
    }

    function switchTab(tabName) {
      ["best-xi", "my-team", "fixtures", "stats"].forEach(name => {
        document.getElementById(`tab-${name}`).classList.toggle("hidden", name !== tabName);
        const btn = document.getElementById(`nav-${name}`);
        btn.className = name === tabName ? "px-4 py-2 rounded-lg tab-active" : "px-4 py-2 rounded-lg text-white/85 hover:bg-white/10";
      });
    }

    function openPayModal() { document.getElementById("pay-modal").classList.remove("hidden"); }
    function closePayModal() { document.getElementById("pay-modal").classList.add("hidden"); }

    async function sendStkPrompt() {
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
        txt.className = "text-rose-600 font-bold";
        txt.innerText = data.error;
        return;
      }
      document.getElementById("stk-spinner").classList.remove("hidden");
      activeRefId = data.ref_id;
      localStorage.setItem("chipped_pro_ref", activeRefId);
      txt.className = "text-emerald-700 font-bold";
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
            showToast("Chipped Pro unlocked!");
          }
        }, 2500);
      }
    }

    async function confirmDemoPay() {
      await fetch(`/api/pay/demo-confirm/${activeRefId}`, { method: "POST" });
      await unlockProFeatures();
      closePayModal();
      showToast("Chipped Pro unlocked!");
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

    async function loadOptimalXI() {
      if (!isProUnlocked) return;
      const res = await fetch(`/api/optimal-xi?horizon=1&ref_id=${activeRefId}`, { headers: authHeaders() });
      const data = await res.json();
      if (data.locked || !data.lineup) return;
      document.getElementById("xi-metrics").innerHTML = `<div class="text-[#00ff87] font-black text-xl">${data.projected_xpts} xPts</div><div class="text-[11px] text-purple-200">${data.formation} • £${data.total_cost}m</div>`;
      const rows = ["GKP", "DEF", "MID", "FWD"];
      document.getElementById("best-xi-pitch").innerHTML = rows.map(pos => {
        const grp = data.lineup.filter(p => p.pos === pos);
        if (!grp.length) return "";
        return `<div class="flex flex-wrap justify-center gap-3">${grp.map(p => `
          <div class="w-24 text-center rounded-lg overflow-hidden shadow border border-black/15">
            <div class="bg-[#37003c] text-white font-extrabold text-[11px] px-1.5 py-1 truncate">${p.name} ${p.is_captain ? '(C)' : p.is_vice ? '(V)' : ''}</div>
            <div class="bg-white text-[#37003c] text-[10px] font-bold px-1 py-0.5">${p.fixture} • £${p.price}m</div>
            <div class="fdr-${p.fdr || 3} font-black text-xs py-0.5">${p.display_pts} pts</div>
          </div>`).join("")}</div>`;
      }).join("");
    }

    async function loadAll(refresh = false) {
      const res = await fetch(`/api/predictions?horizon=1&refresh=${refresh}`);
      const data = await res.json();
      allPlayers = data.predictions || [];
      currentGw = data.gameweek;
      document.getElementById("gw-badge").innerText = `GAMEWEEK ${data.gameweek}`;
      document.getElementById("sync-status").innerText = `Synced: ${data.last_updated}`;

      const cap = allPlayers[0];
      const diff = allPlayers.find(p => p.id !== cap?.id && p.ownership < 12.0) || allPlayers[1];
      const val = [...allPlayers].sort((a, b) => b.value - a.value)[0] || allPlayers[2];
      if (cap && diff && val) {
        document.getElementById("highlights-grid").innerHTML = [
          ["#1 Captain", cap, "text-[#00ff87]"],
          ["Differential", diff, "text-[#02efff]"],
          ["Best Value", val, "text-amber-300"]
        ].map(([label, p, cls]) => `
          <div class="bg-white/10 border border-white/15 rounded-2xl p-4 flex justify-between items-center">
            <div><span class="text-[10px] font-extrabold uppercase bg-white/15 px-2 py-0.5 rounded">${label}</span><div class="text-lg font-extrabold mt-1">${p.name} <span class="text-xs font-normal text-purple-200">(${p.team})</span></div><div class="text-xs text-purple-200">${p.fixture} • £${p.price}m</div></div>
            <div class="text-right"><div class="text-2xl font-black ${cls}">${p.xPts}</div><div class="text-[10px] uppercase text-purple-200">xPts</div></div>
          </div>`).join("");
      }

      document.getElementById("fixtures-grid").innerHTML = (data.gw_fixtures || []).map(f => `
        <div class="bg-slate-50 border border-slate-200 rounded-xl p-3 flex items-center justify-between text-xs">
          <span class="font-extrabold">${f.home_team} <span class="px-1.5 py-0.5 rounded fdr-${f.home_fdr}">${f.home_fdr}</span></span>
          <span class="font-black text-slate-400">VS</span>
          <span class="font-extrabold"><span class="px-1.5 py-0.5 rounded fdr-${f.away_fdr}">${f.away_fdr}</span> ${f.away_team}</span>
        </div>`).join("");

      document.getElementById("predictions-body").innerHTML = allPlayers.slice(0, 50).map((p, i) => `
        <tr class="hover:bg-purple-50/60">
          <td class="py-2 px-3 text-slate-400 font-bold text-xs">${i + 1}</td>
          <td class="py-2 px-3 font-extrabold">${p.name}</td>
          <td class="py-2 px-3 text-slate-600 font-semibold">${p.team}</td>
          <td class="py-2 px-3 font-bold text-xs">${p.pos}</td>
          <td class="py-2 px-3 font-bold">£${p.price.toFixed(1)}m</td>
          <td class="py-2 px-3 text-xs font-semibold">${p.fixture}</td>
          <td class="py-2 px-3 text-xs font-bold">${p.avail_tag}</td>
          <td class="py-2 px-3 text-right font-black">${p.xPts.toFixed(1)}</td>
        </tr>`).join("");
    }

    async function analyzeMyTeam() {
      const id = document.getElementById("manager-id-input").value;
      if (!id) return showToast("Enter your FPL Manager ID first.");
      const res = await fetch(`/api/my-team/${id}?horizon=1&ref_id=${activeRefId}`, { headers: authHeaders() });
      const data = await res.json();
      if (data.error) return showToast(data.error);
      const chip = data.chip_recommendation || {};
      const tHtml = (data.recommended_transfers || []).map(t => `
        <div class="bg-slate-50 border border-slate-200 rounded-xl p-3 text-xs flex justify-between items-center">
          <span><b class="text-rose-600">SELL ${t.sell_name}</b> → <b class="text-emerald-600">BUY ${t.buy_name}</b> (${t.hit_verdict})</span>
          <span class="bg-[#37003c] text-[#00ff87] font-extrabold px-2.5 py-1 rounded">+${t.gain} xPts</span>
        </div>`).join("");
      document.getElementById("my-team-output").innerHTML = `
        <div class="space-y-3 text-xs">
          <div class="fpl-purple text-white rounded-xl p-4 flex justify-between items-center">
            <div><div class="font-extrabold text-base">${data.team_name}</div><div class="text-purple-200">Bank: £${data.bank}m • ${data.season_half}</div></div>
            <div class="text-[#00ff87] font-black text-xl">${data.projected_squad_pts} xPts</div>
          </div>
          <div class="bg-slate-50 border border-slate-200 rounded-xl p-3.5 space-y-1">
            <div class="font-black text-[#37003c]">Recommended: ${chip.action || "1 Free Transfer"}</div>
            <p>${chip.reason || ""}</p>
            <p class="text-[11px] text-slate-500">${(data.rules_summary || {}).ft_rule || ""} • ${(data.rules_summary || {}).chip_rule || ""}</p>
          </div>
          ${tHtml}
        </div>`;
    }

    (async function initGate() {
      if (authToken) {
        const me = await (await fetch("/api/auth/me", { headers: authHeaders() })).json();
        if (me.authenticated) {
          await enterApp(me.user);
          if (activeRefId) {
            const st = await (await fetch(`/api/pay/status/${activeRefId}`, { headers: authHeaders() })).json();
            if (st.paid) await unlockProFeatures();
          }
          return;
        }
      }
      document.getElementById("entry-auth-gate").classList.remove("hidden");
    })();
  </script>
</body>
</html>
"""
    wa_link = f"https://wa.me/{SUPPORT_WHATSAPP}?text=Hi%20Chipped%20Support%2C%20I%20need%20help."
    return (
        html.replace("__WA_LINK__", wa_link)
        .replace("__X_LINK__", SOCIAL_X_URL)
        .replace("__SUPPORT_EMAIL__", SUPPORT_EMAIL)
    )


if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=False)