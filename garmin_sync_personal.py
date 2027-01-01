#!/usr/bin/env python3
"""
Garmin Connect sync via the official Personal API (GitHub Actions).

Replaces the unofficial garminconnect token pipeline. Auth: the
GARMIN_PERSONAL_API_KEY secret (created by the account owner in
Garmin Connect Web, max 1-year expiry) is exchanged for a 24h bearer
token on each run. No password, no browser login.

Output schema matches the previous pipeline (data/garmin_data.json):
activities (running, summary + per-lap aggregates, no GPS) and daily
(sleep / HRV / stats). Differences vs the old pipeline:
- Training Readiness is not exposed by the Personal API -> null.
- Weather is not exposed -> omitted.
- Per-lap data comes from parsing the activity FIT file.

Environment:
  GARMIN_PERSONAL_API_KEY  (required)
  LOOKBACK_DAYS            (optional, default 14)
  OUTPUT_PATH              (optional, default data/garmin_data.json)
"""

import io
import zipfile
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

BASE = "https://personal.connectapi.garmin.com"
JST = timezone(timedelta(hours=9))
OUTPUT_PATH = Path(os.environ.get("OUTPUT_PATH", "data/garmin_data.json"))
LOOKBACK_DAYS = int(os.environ.get("LOOKBACK_DAYS", "14"))


def get_token(api_key: str) -> str:
    req = urllib.request.Request(
        f"{BASE}/personalapitoken-service/personal-api/personal-api-key/token",
        method="POST",
        headers={"Authorization": f"ApiKey {api_key}"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = resp.read().decode("utf-8").strip()
    # Endpoint returns the token as plain text or JSON depending on version.
    try:
        data = json.loads(body)
        if isinstance(data, dict):
            for k in ("access_token", "token", "accessToken"):
                if data.get(k):
                    return data[k]
        if isinstance(data, str):
            return data
    except json.JSONDecodeError:
        pass
    return body.strip('"')


def api_get(token: str, path: str, params: dict | None = None):
    url = BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def api_get_bytes(token: str, path: str) -> bytes:
    req = urllib.request.Request(
        BASE + path, headers={"Authorization": f"Bearer {token}"}
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        return resp.read()


def safe(label, fn, default=None):
    try:
        return fn()
    except Exception as e:  # noqa: BLE001
        print(f"WARN: {label} failed: {type(e).__name__}: {e}")
        return default


SUMMARY_KEYS = [
    "activityId", "activityName", "startTimeLocal", "startTimeGMT",
    "activityType", "distance", "duration", "elapsedDuration", "movingDuration",
    "averageSpeed", "maxSpeed", "averageHR", "maxHR",
    "averageRunningCadenceInStepsPerMinute", "maxRunningCadenceInStepsPerMinute",
    "averageStrideLength", "avgGroundContactTime", "avgGroundContactBalance",
    "avgVerticalOscillation", "avgVerticalRatio",
    "avgPower", "maxPower", "normPower",
    "aerobicTrainingEffect", "anaerobicTrainingEffect",
    "trainingEffectLabel", "activityTrainingLoad",
    "elevationGain", "elevationLoss", "minElevation", "maxElevation",
    "calories", "averageTemperature", "maxTemperature", "minTemperature",
    "steps", "lapCount",
]


def pick(d, keys):
    if not isinstance(d, dict):
        return d
    return {k: d.get(k) for k in keys if k in d}


def fit_laps(token: str, activity_id) -> list:
    """Parse lap aggregates from the activity FIT file (no GPS exported)."""
    try:
        from fitparse import FitFile
    except ImportError:
        print("WARN: fitparse not installed; laps omitted")
        return []
    raw = api_get_bytes(token, f"/download-service/files/activity/{activity_id}")
    if raw[:2] == b"PK":  # download endpoint returns a zip containing the .fit
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            names = [n for n in zf.namelist() if n.lower().endswith(".fit")]
            raw = zf.read(names[0]) if names else zf.read(zf.namelist()[0])
    fit = FitFile(io.BytesIO(raw))
    laps = []
    for i, msg in enumerate(fit.get_messages("lap"), start=1):
        v = {f.name: f.value for f in msg}
        laps.append({
            "lapIndex": i,
            "distance": v.get("total_distance"),
            "elapsedDuration": v.get("total_elapsed_time"),
            "movingDuration": v.get("total_timer_time"),
            "averageSpeed": v.get("enhanced_avg_speed") or v.get("avg_speed"),
            "maxSpeed": v.get("enhanced_max_speed") or v.get("max_speed"),
            "averageHR": v.get("avg_heart_rate"),
            "maxHR": v.get("max_heart_rate"),
            "averageRunCadence": (
                v["avg_cadence"] * 2 if v.get("avg_cadence") else None
            ),
            "maxRunCadence": (
                v["max_cadence"] * 2 if v.get("max_cadence") else None
            ),
            "averageStrideLength": (
                v["avg_step_length"] / 1000 if v.get("avg_step_length") else None
            ),
            "groundContactTime": v.get("avg_stance_time"),
            "groundContactBalance": v.get("avg_stance_time_balance"),
            "verticalOscillation": (
                v["avg_vertical_oscillation"] / 10
                if v.get("avg_vertical_oscillation") else None
            ),
            "verticalRatio": (
                v["avg_vertical_ratio"] / 100
                if v.get("avg_vertical_ratio") else None
            ),
            "averagePower": v.get("avg_power"),
            "maxPower": v.get("max_power"),
            "totalAscent": v.get("total_ascent"),
            "totalDescent": v.get("total_descent"),
            "calories": v.get("total_calories"),
        })
    return laps


def fetch_activities(token: str, start: date, today: date) -> list:
    out = []
    page_start = 0
    while True:
        batch = safe(
            "activity search",
            lambda: api_get(token, "/activitylist-service/activities/search/activities", {
                "start": page_start, "limit": 100,
                "startDate": start.isoformat(), "endDate": today.isoformat(),
                "activityType": "running",
            }),
            [],
        ) or []
        if not batch:
            break
        out.extend(batch)
        if len(batch) < 100:
            break
        page_start += 100
    activities = []
    for summary in out:
        entry = pick(summary, SUMMARY_KEYS)
        entry["laps"] = safe(
            f"fit laps {summary.get('activityId')}",
            lambda s=summary: fit_laps(token, s["activityId"]),
            [],
        ) or []
        activities.append(entry)
    activities.sort(key=lambda a: a.get("startTimeLocal") or "")
    return activities


def as_list(resp):
    if isinstance(resp, list):
        return resp
    if isinstance(resp, dict):
        for v in resp.values():
            if isinstance(v, list) and v and isinstance(v[0], dict):
                return v
        if resp.get("calendarDate"):
            return [resp]
    return []


def fetch_daily(token: str, start: date, today: date) -> dict:
    daily = {
        (start + timedelta(days=i)).isoformat(): {
            "date": (start + timedelta(days=i)).isoformat(),
            "sleep": None, "hrv": None, "readiness": None, "stats": None,
        }
        for i in range(LOOKBACK_DAYS + 1)
    }
    sleeps = safe("sleep summaries", lambda: api_get(
        token, "/sleep-service/sleep/dailySleepSummariesByDate",
        {"startDate": start.isoformat(), "endDate": today.isoformat()}), []) or []
    for s in as_list(sleeps):
        d = s.get("calendarDate") or s.get("date")
        if d in daily:
            daily[d]["sleep"] = s
    hrvs = safe("hrv summaries", lambda: api_get(
        token, f"/hrv-service/hrv/daily/{start.isoformat()}/{today.isoformat()}"), []) or []
    for h in as_list(hrvs):
        d = h.get("calendarDate") or h.get("date")
        if d in daily:
            daily[d]["hrv"] = h
    stats = safe("daily summaries", lambda: api_get(
        token, "/usersummary-service/v2/dailysummaries",
        {"startDate": start.isoformat(), "endDate": today.isoformat()}), []) or []
    for st in as_list(stats):
        d = st.get("calendarDate") or st.get("date")
        if d in daily:
            daily[d]["stats"] = st
    return daily


def main() -> None:
    api_key = os.environ.get("GARMIN_PERSONAL_API_KEY", "").strip()
    if not api_key:
        sys.exit("GARMIN_PERSONAL_API_KEY is not set.")
    token = get_token(api_key)
    print("Garmin Personal API token OK.")
    today = datetime.now(JST).date()
    start = today - timedelta(days=LOOKBACK_DAYS)
    activities = fetch_activities(token, start, today)
    print(f"Fetched {len(activities)} running activities "
          f"({start.isoformat()} .. {today.isoformat()}).")
    payload = {
        "generated_at": datetime.now(JST).isoformat(timespec="seconds"),
        "lookback_days": LOOKBACK_DAYS,
        "source": "garmin-personal-api",
        "activities": activities,
        "daily": fetch_daily(token, start, today),
    }
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    print(f"Wrote {OUTPUT_PATH} ({OUTPUT_PATH.stat().st_size} bytes).")


if __name__ == "__main__":
    main()
