import re
import math
import time
import xml.etree.ElementTree as ET
import requests
import pandas as pd
import numpy as np
from typing import Dict, List, Optional
from database import get_conn

FPL_BASE = "https://fantasy.premierleague.com/api"
HEADERS = {"User-Agent": "Mozilla/5.0 (FPL-Alpha-Pro/9.1)"}

STATE = {
    "last_sync": 0.0,
    "last_auto_leak_scan": 0.0,
    "bootstrap": None,
    "fixtures": None,
    "next_gw": 1,
    "deadline_time": "",
    "gw_fixtures_list": [],
    "players_cache": [],
    "injury_feed": [],
}

LIVE_LEAKS: Dict[int, dict] = {}


def safe_float(val, default: float = 0.0) -> float:
    try:
        if val is None or pd.isna(val):
            return default
        f = float(val)
        return default if (math.isnan(f) or math.isinf(f)) else f
    except Exception:
        return default


def safe_int(val) -> Optional[int]:
    try:
        if val is None or pd.isna(val):
            return None
        return int(float(val))
    except Exception:
        return None


def auto_scan_team_news_and_leaks():
    """Automatically detects availability/status changes from FPL news and any active webhook/RSS logs."""
    if not STATE["bootstrap"]:
        return

    now = time.time()
    if now - STATE["last_auto_leak_scan"] < 120:
        return
    STATE["last_auto_leak_scan"] = now

    changed = False
    for p in STATE["bootstrap"].get("elements", []):
        pid = int(p["id"])
        # Preserve explicit webhook/feed overrides unless player is clearly back fit with no news
        if pid in LIVE_LEAKS and LIVE_LEAKS[pid].get("source") != "Auto FPL News Scanner":
            continue

        news = str(p.get("news") or "").strip()
        news_l = news.lower()
        status = str(p.get("status") or "a")

        auto_status = None
        if status in ["i", "s", "u"] or any(k in news_l for k in ["ruled out", "hamstring", "knee", "ankle", "groin", "thigh", "calf", "concussion", "suspension", "suspended", "illness"]):
            auto_status = "OUT"
        elif any(k in news_l for k in ["benched", "dropped", "rotation", "fitness test", "minor knock", "doubt"]):
            auto_status = "BENCHED"

        if auto_status:
            prev = LIVE_LEAKS.get(pid)
            if not prev or prev.get("status") != auto_status:
                LIVE_LEAKS[pid] = {
                    "status": auto_status,
                    "source": "Auto FPL News Scanner",
                    "updated_at": time.strftime("%H:%M:%S UTC", time.gmtime()),
                }
                changed = True
        elif pid in LIVE_LEAKS and LIVE_LEAKS[pid].get("source") == "Auto FPL News Scanner":
            LIVE_LEAKS.pop(pid, None)
            changed = True

    if changed:
        recompute_predictions()


def sync_fpl_api(force: bool = False):
    now = time.time()
    if not force and STATE["bootstrap"] and (now - STATE["last_sync"] < 280):
        auto_scan_team_news_and_leaks()
        return

    try:
        bootstrap = requests.get(f"{FPL_BASE}/bootstrap-static/", headers=HEADERS, timeout=25).json()
        fixtures = requests.get(f"{FPL_BASE}/fixtures/", headers=HEADERS, timeout=25).json()
        STATE["bootstrap"] = bootstrap
        STATE["fixtures"] = fixtures
        STATE["last_sync"] = now

        next_event = None
        for e in bootstrap["events"]:
            if e.get("is_next"):
                next_event = e
                break
        if not next_event:
            for e in bootstrap["events"]:
                if not e.get("finished"):
                    next_event = e
                    break
        if not next_event:
            next_event = bootstrap["events"][-1]

        STATE["next_gw"] = int(next_event["id"])
        STATE["deadline_time"] = str(next_event.get("deadline_time") or "")

        recompute_predictions()
        auto_scan_team_news_and_leaks()
        print(f"[{time.strftime('%H:%M:%S')}] FPL API synced cleanly for GW {STATE['next_gw']}")
    except Exception as exc:
        print(f"[SYNC ERROR] {exc}")


def poll_twitter_rss_feeds(rss_urls: List[str]):
    for url in rss_urls:
        if not url.strip():
            continue
        try:
            xml_text = requests.get(url.strip(), headers=HEADERS, timeout=15).text
            root = ET.fromstring(xml_text)
            for item in root.findall(".//item")[:5]:
                title = item.findtext("title") or ""
                parse_and_apply_leak_tweet(title, source="X/RSS Auto-Feed")
        except Exception:
            continue


def parse_and_apply_leak_tweet(tweet_text: str, source: str = "X Webhook") -> List[dict]:
    if not STATE["bootstrap"]:
        sync_fpl_api(force=True)

    text_lower = tweet_text.lower()
    elements = STATE["bootstrap"]["elements"]
    applied = []

    start_kw = ["starts", "starting", "in the xi", "confirmed start", "in line-up", "in lineup"]
    bench_kw = ["benched", "on the bench", "dropped", "sub", "does not start", "doesn't start"]
    out_kw = ["ruled out", "not in squad", "misses out", "injured", "absent", "not travelled"]

    detected_status = None
    if any(k in text_lower for k in out_kw):
        detected_status = "OUT"
    elif any(k in text_lower for k in bench_kw):
        detected_status = "BENCHED"
    elif any(k in text_lower for k in start_kw):
        detected_status = "CONFIRMED_START"

    if not detected_status:
        return applied

    for p in elements:
        wname = p["web_name"].lower()
        if len(wname) >= 4 and re.search(rf"\b{re.escape(wname)}\b", text_lower):
            pid = int(p["id"])
            LIVE_LEAKS[pid] = {
                "status": detected_status,
                "source": source,
                "updated_at": time.strftime("%H:%M:%S UTC", time.gmtime()),
            }
            conn = get_conn()
            conn.execute(
                "INSERT INTO leak_logs (player_id, player_name, status, source, raw_text, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (pid, p["web_name"], detected_status, source, tweet_text[:240], time.time()),
            )
            conn.commit()
            conn.close()
            applied.append({"player": p["web_name"], "status": detected_status})

    if applied:
        recompute_predictions()
    return applied


def recompute_predictions():
    if not STATE["bootstrap"]:
        return

    bootstrap = STATE["bootstrap"]
    fixtures_df = pd.DataFrame(STATE["fixtures"])
    next_gw = STATE["next_gw"]

    players = pd.DataFrame(bootstrap["elements"])
    teams = pd.DataFrame(bootstrap["teams"]).set_index("id")
    positions = pd.DataFrame(bootstrap["element_types"]).set_index("id")

    gw_matches = fixtures_df[fixtures_df["event"] == next_gw].sort_values(by="kickoff_time")
    fixtures_list = []
    for _, m in gw_matches.iterrows():
        h_id, a_id = int(m["team_h"]), int(m["team_a"])
        fixtures_list.append({
            "id": int(m["id"]),
            "home_team": str(teams.loc[h_id, "name"]),
            "home_short": str(teams.loc[h_id, "short_name"]),
            "away_team": str(teams.loc[a_id, "name"]),
            "away_short": str(teams.loc[a_id, "short_name"]),
            "home_fdr": safe_int(m["team_h_difficulty"]) or 3,
            "away_fdr": safe_int(m["team_a_difficulty"]) or 3,
            "kickoff_time": "" if pd.isna(m.get("kickoff_time")) else str(m.get("kickoff_time")),
            "started": bool(m.get("started")) if not pd.isna(m.get("started")) else False,
            "finished": bool(m.get("finished")) if not pd.isna(m.get("finished")) else False,
            "home_score": safe_int(m.get("team_h_score")),
            "away_score": safe_int(m.get("team_a_score")),
        })
    STATE["gw_fixtures_list"] = fixtures_list

    players["team_name"] = players["team"].map(teams["short_name"])
    players["position"] = players["element_type"].map(positions["singular_name_short"])
    players["price"] = players["now_cost"] / 10.0

    num_cols = [
        "minutes", "starts", "expected_goals_per_90", "expected_assists_per_90",
        "expected_goals_conceded_per_90", "bps", "form", "selected_by_percent", "total_points"
    ]
    for col in num_cols:
        players[col] = pd.to_numeric(players.get(col, 0.0), errors="coerce").fillna(0.0)

    goal_pts = {"GKP": 10, "DEF": 6, "MID": 5, "FWD": 4}
    cs_pts = {"GKP": 4, "DEF": 4, "MID": 1, "FWD": 0}

    def estimate_xmins(row, gw_offset: int):
        pid = int(row["id"])
        if gw_offset == 0 and pid in LIVE_LEAKS:
            st = LIVE_LEAKS[pid]["status"]
            if st == "CONFIRMED_START":
                return 85.0, "AUTO: START"
            if st == "BENCHED":
                return 16.0, "AUTO: BENCH"
            if st == "OUT":
                return 0.0, "AUTO: OUT"

        if row["status"] in ["i", "s", "u"]:
            return 0.0, f"FPL: {row['status'].upper()}"

        chance = row["chance_of_playing_next_round"]
        avail_prob = 1.0 if pd.isna(chance) else (float(chance) / 100.0)
        if gw_offset >= 1 and avail_prob > 0:
            avail_prob = min(1.0, avail_prob + 0.25 * gw_offset)

        starts = max(float(row["starts"]), 1.0)
        mins = float(row["minutes"])
        base_mins = min(90.0, mins / starts) if mins > 0 else 0.0
        if mins < 180:
            base_mins *= 0.40
        elif mins < 360:
            base_mins *= 0.72

        tag = "FIT" if avail_prob >= 0.99 else f"DOUBT ({int(avail_prob*100)}%)"
        return round(base_mins * avail_prob, 1), tag

    records = []
    for _, p in players.iterrows():
        team_id = int(p["team"])
        gw_scores = []
        gw1_opponents = []
        gw1_fdr = 3
        horizon_opponents = []
        gw1_xmins, gw1_tag = estimate_xmins(p, 0)

        mins_played = safe_float(p["minutes"])
        sample_weight = min(1.0, mins_played / 450.0)

        for offset in range(5):
            gw_num = next_gw + offset
            if gw_num > 38:
                gw_scores.append(0.0)
                continue

            xmins_h, _ = estimate_xmins(p, offset)
            matches = fixtures_df[
                (fixtures_df["event"] == gw_num)
                & ((fixtures_df["team_h"] == team_id) | (fixtures_df["team_a"] == team_id))
            ]

            if matches.empty or xmins_h <= 0:
                gw_scores.append(0.0)
                if offset == 0:
                    gw1_opponents.append("BLANK")
                horizon_opponents.append("BLK")
                continue

            gw_pts = 0.0
            for _, m in matches.iterrows():
                is_home = int(m["team_h"]) == team_id
                opp_id = int(m["team_a"] if is_home else m["team_h"])
                opp_short = str(teams.loc[opp_id, "short_name"])
                fdr = safe_int(m["team_h_difficulty"] if is_home else m["team_a_difficulty"]) or 3
                label = f"{opp_short}({'H' if is_home else 'A'})"

                if offset == 0:
                    gw1_opponents.append(label)
                    gw1_fdr = fdr
                horizon_opponents.append(label)

                raw_def = safe_float(teams.loc[opp_id, "strength_defence_away" if is_home else "strength_defence_home"], 1150.0)
                raw_att = safe_float(teams.loc[opp_id, "strength_attack_away" if is_home else "strength_attack_home"], 1150.0)
                opp_def = max(raw_def, 950.0)
                opp_att = max(raw_att, 950.0)

                att_mult = (opp_def / 1150.0) * (1.08 if is_home else 0.94)
                def_mult = (1150.0 / opp_att) * (1.10 if is_home else 0.92)

                mins_factor = xmins_h / 90.0
                app_pts = 2.0 if xmins_h >= 60 else (1.0 if xmins_h >= 10 else 0.3)

                xg90 = safe_float(p["expected_goals_per_90"]) * sample_weight
                xa90 = safe_float(p["expected_assists_per_90"]) * sample_weight

                xg_pts = xg90 * goal_pts[p["position"]] * att_mult * mins_factor
                xa_pts = xa90 * 3.0 * att_mult * mins_factor

                adj_xgc = max(0.35, safe_float(p["expected_goals_conceded_per_90"], 1.2) / max(def_mult, 0.5))
                cs_prob = float(np.exp(-adj_xgc)) if xmins_h >= 60 else 0.0
                clean_sheet_pts = cs_prob * cs_pts[p["position"]]

                def_contrib_pts = 0.0
                if p["position"] == "DEF" and xmins_h >= 60:
                    def_contrib_pts = 0.35 * (1.0 / max(def_mult, 0.5))
                elif p["position"] == "GKP" and xmins_h >= 60:
                    def_contrib_pts = min(1.2, adj_xgc * 0.65)

                bps_per_90 = (safe_float(p["bps"]) / max(mins_played, 90.0)) * 90.0
                bonus_pts = min(1.6, bps_per_90 / 34.0) * mins_factor
                form_adj = safe_float(p["form"]) * (0.14 if offset == 0 else 0.07)

                gw_pts += (app_pts + xg_pts + xa_pts + clean_sheet_pts + def_contrib_pts + bonus_pts) * 0.85 + form_adj

            gw_scores.append(round(safe_float(gw_pts), 2))

        xpts_1 = gw_scores[0]
        xpts_3 = round(sum(gw_scores[:3]), 2)
        xpts_5 = round(sum(gw_scores[:5]), 2)
        price = round(safe_float(p["price"], 4.5), 1)
        news_str = "" if pd.isna(p.get("news")) else str(p.get("news") or "")

        records.append({
            "id": int(p["id"]),
            "name": str(p["web_name"]),
            "team": str(p["team_name"]),
            "team_id": team_id,
            "pos": str(p["position"]),
            "price": price,
            "ownership": safe_float(p["selected_by_percent"]),
            "total_points": int(safe_float(p["total_points"])),
            "form": safe_float(p["form"]),
            "fixture": ", ".join(gw1_opponents) if gw1_opponents else "BLANK",
            "fdr": gw1_fdr,
            "horizon_fixtures": " → ".join(horizon_opponents[:5]),
            "avail_tag": gw1_tag,
            "news": news_str,
            "xMins": gw1_xmins,
            "xPts": xpts_1,
            "xPts_3gw": xpts_3,
            "xPts_5gw": xpts_5,
            "value": round(xpts_1 / price, 2) if price > 0 else 0.0,
        })

    df = pd.DataFrame(records).sort_values(by="xPts", ascending=False)
    STATE["players_cache"] = df.to_dict(orient="records")
    STATE["injury_feed"] = (
        df[df["news"] != ""].sort_values(by="ownership", ascending=False).head(30).to_dict(orient="records")
    )


def get_dashboard_data(horizon: int = 1) -> dict:
    if not STATE["players_cache"]:
        sync_fpl_api(force=True)
    else:
        auto_scan_team_news_and_leaks()

    sort_key = "xPts" if horizon == 1 else ("xPts_3gw" if horizon == 3 else "xPts_5gw")
    sorted_players = sorted(STATE["players_cache"], key=lambda x: x[sort_key], reverse=True)

    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT * FROM leak_logs ORDER BY id DESC LIMIT 12")
    recent_leaks = [dict(r) for r in cur.fetchall()]
    conn.close()

    auto_items = [
        {"player_name": p["name"], "status": LIVE_LEAKS[p["id"]]["status"], "source": LIVE_LEAKS[p["id"]]["source"]}
        for p in STATE["players_cache"]
        if p["id"] in LIVE_LEAKS
    ][:10]

    return {
        "gameweek": STATE["next_gw"],
        "deadline_time": STATE["deadline_time"],
        "gw_fixtures": STATE["gw_fixtures_list"],
        "horizon": horizon,
        "last_updated": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(STATE["last_sync"])),
        "active_leaks": LIVE_LEAKS,
        "auto_detected_leaks": auto_items,
        "recent_leak_logs": recent_leaks,
        "predictions": sorted_players,
        "injury_feed": STATE["injury_feed"],
    }


def optimize_best_xi(budget: float = 83.0, horizon: int = 1) -> dict:
    if not STATE["players_cache"]:
        sync_fpl_api(force=True)

    metric = "xPts" if horizon == 1 else ("xPts_3gw" if horizon == 3 else "xPts_5gw")
    pool = [p for p in STATE["players_cache"] if p[metric] > 0 and p["xMins"] >= 15]
    pool.sort(key=lambda p: p[metric], reverse=True)

    best_xi = []
    best_score = -1.0
    best_cost = 0.0

    formations = [(3, 4, 3), (3, 5, 2), (4, 4, 2), (4, 3, 3), (4, 5, 1), (5, 3, 2), (5, 4, 1)]

    for n_def, n_mid, n_fwd in formations:
        limits = {"GKP": 1, "DEF": n_def, "MID": n_mid, "FWD": n_fwd}
        counts = {"GKP": 0, "DEF": 0, "MID": 0, "FWD": 0}
        club_counts: Dict[int, int] = {}
        picked = []
        cost = 0.0

        for p in pool:
            pos = p["pos"]
            tid = p["team_id"]
            if counts[pos] >= limits[pos]:
                continue
            if club_counts.get(tid, 0) >= 3:
                continue

            slots_left = 10 - len(picked)
            if cost + p["price"] + (slots_left * 4.5) > budget:
                continue

            picked.append(p)
            counts[pos] += 1
            club_counts[tid] = club_counts.get(tid, 0) + 1
            cost += p["price"]

            if len(picked) == 11:
                break

        if len(picked) == 11:
            top_pts = max(p[metric] for p in picked)
            score = sum(p[metric] for p in picked) + top_pts
            if score > best_score:
                best_score = score
                best_xi = picked
                best_cost = cost

    xi = []
    sorted_by_pts = sorted(best_xi, key=lambda item: item[metric], reverse=True)
    cap_id = sorted_by_pts[0]["id"] if len(sorted_by_pts) >= 1 else -1
    vice_id = sorted_by_pts[1]["id"] if len(sorted_by_pts) >= 2 else -1

    for p in best_xi:
        item = dict(p)
        item["is_captain"] = (p["id"] == cap_id)
        item["is_vice"] = (p["id"] == vice_id)
        item["display_pts"] = round(p[metric], 2)
        xi.append(item)

    pos_order = {"GKP": 1, "DEF": 2, "MID": 3, "FWD": 4}
    xi.sort(key=lambda item: (pos_order[item["pos"]], -item["display_pts"]))

    defs = sum(1 for p in xi if p["pos"] == "DEF")
    mids = sum(1 for p in xi if p["pos"] == "MID")
    fwds = sum(1 for p in xi if p["pos"] == "FWD")

    return {
        "gameweek": STATE["next_gw"],
        "horizon": horizon,
        "formation": f"{defs}-{mids}-{fwds}",
        "total_cost": round(best_cost, 1),
        "projected_xpts": round(max(0.0, best_score), 2),
        "lineup": xi,
    }


def analyze_manager_squad(manager_id: int, horizon: int = 1) -> dict:
    if not STATE["players_cache"]:
        sync_fpl_api(force=True)

    target_gw = STATE["next_gw"]
    metric = "xPts" if horizon == 1 else ("xPts_3gw" if horizon == 3 else "xPts_5gw")
    pred_map = {p["id"]: p for p in STATE["players_cache"]}
    ranked = sorted(STATE["players_cache"], key=lambda x: x[metric], reverse=True)

    entry_res = requests.get(f"{FPL_BASE}/entry/{manager_id}/", headers=HEADERS, timeout=15)
    if entry_res.status_code != 200:
        return {"error": f"FPL Manager ID {manager_id} not found on fantasy.premierleague.com."}
    entry_info = entry_res.json()

    picks_gw = max(1, target_gw - 1)
    picks_res = requests.get(f"{FPL_BASE}/entry/{manager_id}/event/{picks_gw}/picks/", headers=HEADERS, timeout=15)
    if picks_res.status_code != 200:
        return {"error": f"Could not load GW {picks_gw} picks for Manager ID {manager_id}."}

    picks_json = picks_res.json()
    bank = round(safe_float(picks_json.get("entry_history", {}).get("bank", 0)) / 10.0, 1)

    squad = []
    squad_ids = []
    for item in picks_json.get("picks", []):
        pid = int(item["element"])
        squad_ids.append(pid)
        if pid in pred_map:
            p_copy = dict(pred_map[pid])
            p_copy["is_captain"] = bool(item.get("is_captain"))
            p_copy["is_vice"] = bool(item.get("is_vice_captain"))
            p_copy["squad_slot"] = int(item.get("position", 1))
            p_copy["display_pts"] = round(p_copy[metric], 2)
            squad.append(p_copy)

    # Focused transfer suggestions respecting budget & club limits
    club_map: Dict[int, int] = {}
    for s in squad:
        club_map[s["team_id"]] = club_map.get(s["team_id"], 0) + 1

    recommendations = []
    threshold = 3.6 * horizon
    for p in sorted(squad, key=lambda x: x[metric]):
        is_flagged = ("OUT" in p["avail_tag"] or "BENCH" in p["avail_tag"] or "DOUBT" in p["avail_tag"] or "BLANK" in p["fixture"])
        if p[metric] < threshold or is_flagged:
            max_afford = p["price"] + bank
            alts = [
                c for c in ranked
                if c["pos"] == p["pos"]
                and c["id"] not in squad_ids
                and c["price"] <= max_afford
                and (c["team_id"] == p["team_id"] or club_map.get(c["team_id"], 0) < 3)
                and c[metric] > p[metric] + (1.0 * horizon)
            ]
            if alts:
                best = alts[0]
                gain = round(best[metric] - p[metric], 2)
                recommendations.append({
                    "sell_name": p["name"],
                    "sell_team": p["team"],
                    "sell_price": p["price"],
                    "sell_pts": p[metric],
                    "sell_reason": "BLANK fixture" if "BLANK" in p["fixture"] else (p["avail_tag"] if p["avail_tag"] != "FIT" else f"Low {horizon}-GW xPts"),
                    "buy_name": best["name"],
                    "buy_team": best["team"],
                    "buy_price": best["price"],
                    "buy_pts": best[metric],
                    "buy_fixture": best["fixture"],
                    "gain": gain,
                    "hit_verdict": "Worth a -4 hit if urgent" if gain >= 4.5 else "Use Free Transfer (avoid -4 hit)",
                })

    starters = [p for p in squad if p["squad_slot"] <= 11]
    bench = [p for p in squad if p["squad_slot"] > 11]

    starters_xpts = sum(p["display_pts"] * (2 if p.get("is_captain") else 1) for p in starters)
    bench_xpts = round(sum(p["display_pts"] for p in bench), 2)
    flagged_count = sum(1 for p in starters if ("OUT" in p["avail_tag"] or "BLANK" in p["fixture"]))
    top_starter = max(starters, key=lambda x: x["display_pts"]) if starters else None

    season_half = "First Half (GW1–GW19)" if target_gw <= 19 else "Second Half (GW20–GW38)"

    if flagged_count >= 5:
        primary_chip = "Wildcard"
        chip_reason = f"{flagged_count} starters have OUT/BLANK issues—Wildcard overhauls multiple spots permanently without hits while preserving banked free transfers (1/GW, max 5 banked)."
    elif flagged_count >= 3 and target_gw > 1:
        primary_chip = "Free Hit"
        chip_reason = f"{flagged_count} starters face OUT/BLANK issues this GW—Free Hit reshapes your squad for this Gameweek only, reverts at next deadline, and keeps banked free transfers."
    elif bench_xpts >= 16.0:
        primary_chip = "Bench Boost"
        chip_reason = f"Your 4 bench players project {bench_xpts} xPts—Bench Boost adds all 4 bench scores to your GW total (can be cancelled before the deadline)."
    elif top_starter and top_starter["display_pts"] >= 7.5:
        primary_chip = "Triple Captain"
        chip_reason = f"{top_starter['name']} ({top_starter['team']}) projects {top_starter['display_pts']} xPts—strong 3x ceiling candidate (can be cancelled before the deadline)."
    elif not recommendations:
        primary_chip = "Bank Free Transfer"
        chip_reason = "No urgent starter flags or major upgrades found—bank your 1 free transfer (up to 5 max) and avoid unnecessary -4 hits."
    else:
        primary_chip = "1 Free Transfer (No Hit)"
        chip_reason = "Address your top flagged/low-xPts spot using a free transfer (1/GW, up to 5 banked) and only take a -4 hit when net gain justifies the deduction."

    return {
        "manager_id": manager_id,
        "manager_name": f"{entry_info.get('player_first_name', '')} {entry_info.get('player_last_name', '')}".strip(),
        "team_name": entry_info.get("name", "FPL Squad"),
        "overall_rank": entry_info.get("summary_overall_rank"),
        "bank": bank,
        "gameweek": target_gw,
        "season_half": season_half,
        "horizon": horizon,
        "projected_squad_pts": round(starters_xpts, 2),
        "bench_xpts": bench_xpts,
        "flagged_starters": flagged_count,
        "rules_summary": {
            "ft_rule": "1 free transfer per GW (bankable up to 5); extra transfers cost -4 pts; max 3 players per club; locks at GW deadline.",
            "chip_rule": f"{season_half}: 2 sets of 4 chips per season (pre-GW19 & GW20+). Max 1 chip per GW; banked FTs stay after WC/FH.",
        },
        "chip_recommendation": {
            "action": primary_chip,
            "reason": chip_reason,
            "top_tc_candidate": top_starter["name"] if top_starter else "N/A",
        },
        "squad": squad,
        "recommended_transfers": recommendations[:3],
    }