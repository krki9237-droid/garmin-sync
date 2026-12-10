"""One-off: fetch daily steps for 2026-01-01 to 2026-12-10.

Reuses the token restore method from garmin_sync.py: the
GARMIN_TOKENS_B64 environment variable holds a Base64-encoded zip
of the Garmin token directory. It is Base64-decoded, unzipped to
~/.garmin_tokens, and the client logs in with Garmin().login(str(TOKEN_DIR)).
No username/password login to Garmin Connect is used.

Output: data/steps_2026.json as
[{"date": "2026-01-01", "steps": 12345}, ...]
Days that could not be fetched get steps=null.
"""

import base64
import io
import json
import os
import zipfile
from datetime import date, timedelta
from pathlib import Path

from garminconnect import Garmin

START = date(2026, 1, 1)
END = date(2026, 12, 10)
TOKEN_DIR = Path.home() / ".garmin_tokens"
OUTPUT = os.path.join(os.path.dirname(__file__), "data", "steps_2026.json")


def restore_tokens():
    b64 = os.environ.get("GARMIN_TOKENS_B64", "").strip()
    if not b64:
        raise SystemExit("GARMIN_TOKENS_B64 is not set")
    raw = base64.b64decode(b64)
    TOKEN_DIR.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        zf.extractall(TOKEN_DIR)
    files = [p.name for p in TOKEN_DIR.rglob("*") if p.is_file()]
    print(f"Restored tokens to {TOKEN_DIR}: {files}")
    return TOKEN_DIR


def login():
    token_dir = restore_tokens()
    api = Garmin()
    api.login(str(token_dir))
    return api


def extract_steps(item):
    if isinstance(item, dict):
        for key in ("totalSteps", "steps", "stepCount", "total_steps"):
            value = item.get(key)
            if isinstance(value, int):
                return value
            if isinstance(value, float):
                return int(value)
        for key in ("summary", "data"):
            nested = item.get(key)
            if nested is not None:
                result = extract_steps(nested)
                if result is not None:
                    return result
    if isinstance(item, list):
        for entry in item:
            result = extract_steps(entry)
            if result is not None:
                return result
    return None


def extract_date(item):
    if isinstance(item, dict):
        for key in ("calendarDate", "date", "day", "startDate"):
            value = item.get(key)
            if isinstance(value, str) and len(value) >= 10:
                return value[:10]
    return None


def try_range(api):
    """Try a range API (get_daily_steps) first. Return dict or None."""
    if not hasattr(api, "get_daily_steps"):
        print("get_daily_steps not available, using per-day fetch")
        return None
    for args in ((START.isoformat(), END.isoformat()), (START, END)):
        try:
            data = api.get_daily_steps(*args)
        except Exception as exc:
            print(f"get_daily_steps{args} failed: {exc}")
            continue
        if not data:
            print(f"get_daily_steps{args} returned no data")
            continue
        print(f"get_daily_steps returned: {type(data).__name__}")
        results = {}
        items = data if isinstance(data, list) else data.get("steps") or data.get("data") or []
        if isinstance(items, dict):
            items = [items]
        for item in items or []:
            day = extract_date(item)
            steps = extract_steps(item)
            if day:
                results[day] = steps
        if results:
            return results
        print("get_daily_steps result had no per-day entries, using per-day fetch")
        return None
    return None


def fetch_one_day(api, day):
    """Fetch one day via get_user_summary, falling back to get_stats."""
    for method_name, arg in (
        ("get_user_summary", day),
        ("get_user_summary", day.isoformat()),
        ("get_stats", day.isoformat()),
        ("get_stats", day),
    ):
        method = getattr(api, method_name, None)
        if method is None:
            continue
        try:
            data = method(arg)
        except Exception as exc:
            print(f"{day} {method_name} failed: {exc}")
            continue
        steps = extract_steps(data)
        if steps is not None:
            return steps
        print(f"{day} {method_name} returned no totalSteps")
    return None


def main():
    api = login()
    print("Logged in to Garmin Connect with restored tokens")
    ranged = try_range(api)
    results = []
    day = START
    while day <= END:
        iso = day.isoformat()
        if ranged is not None and iso in ranged:
            steps = ranged[iso]
        elif ranged is not None:
            steps = None
        else:
            steps = fetch_one_day(api, day)
        results.append({"date": iso, "steps": steps})
        if steps is None:
            print(f"{iso}: no data")
        day += timedelta(days=1)
    os.makedirs(os.path.dirname(OUTPUT), exist_ok=True)
    with open(OUTPUT, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
        f.write("\n")
    ok = sum(1 for r in results if r["steps"] is not None)
    print(f"Wrote {len(results)} days to {OUTPUT} ({ok} with steps)")


if __name__ == "__main__":
    main()
