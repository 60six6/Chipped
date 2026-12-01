import os
import sqlite3
import hashlib
import secrets
import time
from typing import Optional

# Point DB_PATH at a persistent disk (e.g. /var/data/fpl_alpha.db on Render) so payments and the
# captain accuracy log survive redeploys. Defaults to the original file.
DB_PATH = os.getenv("DB_PATH", "fpl_alpha.db")


def get_conn():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_conn()
    cur = conn.cursor()
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            identifier TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            fpl_team_id INTEGER,
            paid_gw INTEGER DEFAULT 0,
            created_at REAL
        );
        CREATE TABLE IF NOT EXISTS sessions (
            token TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            created_at REAL
        );
        CREATE TABLE IF NOT EXISTS payments (
            ref_id TEXT PRIMARY KEY,
            user_id INTEGER,
            phone TEXT,
            gw INTEGER,
            amount INTEGER,
            invoice_id TEXT,
            status TEXT DEFAULT 'PENDING',
            created_at REAL
        );
        CREATE TABLE IF NOT EXISTS captain_log (
            gw INTEGER PRIMARY KEY,
            player_id INTEGER,
            player_name TEXT,
            team TEXT,
            predicted_xpts REAL,
            actual_points INTEGER,
            created_at REAL,
            settled_at REAL
        );
        CREATE TABLE IF NOT EXISTS leak_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            player_id INTEGER,
            player_name TEXT,
            status TEXT,
            source TEXT,
            raw_text TEXT,
            created_at REAL
        );
    """)
    conn.commit()
    conn.close()


def hash_password(password: str) -> str:
    return hashlib.sha256(("fpl_alpha_salt_" + password).encode()).hexdigest()


def register_user(identifier: str, password: str, fpl_team_id: Optional[int] = None) -> dict:
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO users (identifier, password_hash, fpl_team_id, created_at) VALUES (?, ?, ?, ?)",
            (identifier.strip().lower(), hash_password(password), fpl_team_id, time.time()),
        )
        user_id = cur.lastrowid
        token = secrets.token_hex(24)
        cur.execute("INSERT INTO sessions (token, user_id, created_at) VALUES (?, ?, ?)", (token, user_id, time.time()))
        conn.commit()
        return {"ok": True, "token": token, "user": {"id": user_id, "identifier": identifier, "fpl_team_id": fpl_team_id, "paid_gw": 0}}
    except sqlite3.IntegrityError:
        return {"ok": False, "error": "Account already exists. Please log in instead."}
    finally:
        conn.close()


def login_user(identifier: str, password: str) -> dict:
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        "SELECT * FROM users WHERE identifier = ? AND password_hash = ?",
        (identifier.strip().lower(), hash_password(password)),
    )
    row = cur.fetchone()
    if not row:
        conn.close()
        return {"ok": False, "error": "Invalid phone/email or password."}

    token = secrets.token_hex(24)
    cur.execute("INSERT INTO sessions (token, user_id, created_at) VALUES (?, ?, ?)", (token, row["id"], time.time()))
    conn.commit()
    conn.close()
    return {
        "ok": True,
        "token": token,
        "user": {
            "id": row["id"],
            "identifier": row["identifier"],
            "fpl_team_id": row["fpl_team_id"],
            "paid_gw": row["paid_gw"],
        },
    }


def get_user_by_token(token: Optional[str]) -> Optional[dict]:
    if not token:
        return None
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""
        SELECT u.* FROM users u
        JOIN sessions s ON s.user_id = u.id
        WHERE s.token = ?
    """, (token,))
    row = cur.fetchone()
    conn.close()
    return dict(row) if row else None


def save_team_id(user_id: int, fpl_team_id: int):
    conn = get_conn()
    conn.execute("UPDATE users SET fpl_team_id = ? WHERE id = ?", (fpl_team_id, user_id))
    conn.commit()
    conn.close()


def record_payment(ref_id: str, user_id: Optional[int], phone: str, gw: int, amount: int, invoice_id: str = ""):
    conn = get_conn()
    conn.execute(
        "INSERT OR REPLACE INTO payments (ref_id, user_id, phone, gw, amount, invoice_id, status, created_at) VALUES (?, ?, ?, ?, ?, ?, 'PENDING', ?)",
        (ref_id, user_id, phone, gw, amount, invoice_id, time.time()),
    )
    conn.commit()
    conn.close()


def mark_payment_paid(ref_id: str) -> Optional[dict]:
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT * FROM payments WHERE ref_id = ?", (ref_id,))
    pay = cur.fetchone()
    if not pay:
        conn.close()
        return None
    cur.execute("UPDATE payments SET status = 'PAID' WHERE ref_id = ?", (ref_id,))
    if pay["user_id"]:
        cur.execute("UPDATE users SET paid_gw = ? WHERE id = ?", (pay["gw"], pay["user_id"]))
    conn.commit()
    conn.close()
    return dict(pay)


def check_access(token: Optional[str], ref_id: Optional[str], target_gw: int) -> bool:
    user = get_user_by_token(token)
    if user and user.get("paid_gw", 0) >= target_gw:
        return True
    if ref_id:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("SELECT * FROM payments WHERE ref_id = ? AND status = 'PAID'", (ref_id,))
        row = cur.fetchone()
        conn.close()
        if row and row["gw"] >= target_gw:
            return True
    return False


# ---- Captain accuracy log ----------------------------------------------------
def log_captain_pick(gw: int, player_id: int, name: str, team: str, xpts: float):
    """Insert or refresh the model's captain pick for a GW. Settled rows are never changed."""
    conn = get_conn()
    conn.execute(
        """
        INSERT INTO captain_log (gw, player_id, player_name, team, predicted_xpts, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(gw) DO UPDATE SET
            player_id = excluded.player_id,
            player_name = excluded.player_name,
            team = excluded.team,
            predicted_xpts = excluded.predicted_xpts
        WHERE captain_log.actual_points IS NULL
        """,
        (gw, player_id, name, team, xpts, time.time()),
    )
    conn.commit()
    conn.close()


def pending_captain_picks() -> list:
    conn = get_conn()
    rows = conn.execute("SELECT gw, player_id FROM captain_log WHERE actual_points IS NULL").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def settle_captain(gw: int, points: int):
    conn = get_conn()
    conn.execute(
        "UPDATE captain_log SET actual_points = ?, settled_at = ? WHERE gw = ? AND actual_points IS NULL",
        (points, time.time(), gw),
    )
    conn.commit()
    conn.close()


def recent_captain_log(limit: int = 12) -> list:
    conn = get_conn()
    rows = conn.execute(
        "SELECT gw, player_name, team, predicted_xpts, actual_points FROM captain_log ORDER BY gw DESC LIMIT ?",
        (limit,),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]