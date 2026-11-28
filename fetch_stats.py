"""Competitor Viral Radar: fetch_stats.py

Resolves channels by name (carefully), tracks uploads, computes age-adjusted
outlier scores + real velocity, sends tiered Telegram alerts and writes
data.json for the dashboard.
"""
import base64
import csv
import hashlib
import html
import json
import os
import re
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

import requests

API_KEY = os.environ["YT_API_KEY"]
TG_TOKEN = os.environ.get("TG_BOT_TOKEN", "")
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "")
AI_KEY = os.environ.get("ANTHROPIC_API_KEY", "")  # optional: AI reaction ideas

CONFIG_FILE = "channels.json"
RESOLVED_FILE = "channels_resolved.json"
HISTORY_CSV = "history.csv"
SNAP_CSV = "snapshots.csv"
STATE_FILE = "video_state.json"
ALERTS_FILE = "alerted_events.json"
DATA_FILE = "data.json"

DEFAULTS = {
    "vph_threshold": 2500, "rising_score": 1.3, "viral_score": 1.75, "mega_score": 5.0,
    "min_views_for_alert": 1000, "max_age_hours": 48, "convergence_window_hours": 12,
    "convergence_min_channels": 2, "uploads_per_channel": 30,
}

STOP = {
    "the", "and", "for", "with", "from", "this", "that", "what", "when", "where", "why", "how",
    "are", "was", "were", "has", "have", "had", "you", "your", "official", "video", "part",
    "episode", "new", "live", "review", "troll", "trolls", "reaction", "malayalam", "tamil",
    "hindi", "shorts", "short", "full", "latest", "update", "news", "about", "after", "before",
    "into", "out", "can", "not", "kerala", "ill",
    # Manglish + Malayalam script fillers
    "oru", "ente", "ninte", "aanu", "alla", "enna", "ithu", "ath", "avan", "aval", "njan", "nee",
    "ini", "pinne", "vannu", "poyi", "ഒരു", "ഈ", "ആ", "എന്ന", "ആണ്", "അല്ല", "ഇത്", "അത്",
    "ഞാൻ", "നീ", "ഇനി",
}
DEMAND = ["part 2", "part2", "reply", "counter", "missed", "what about", "explain", "truth",
          "exposed", "expose", "fake", "context", "update", "?"]
TOKEN_RE = r"[a-zA-Z0-9\u0D00-\u0D7F]{3,}"
TIER_NAME = {1: "📈 RISING", 2: "🔥 VIRAL", 3: "🚀 MEGA VIRAL"}
esc = html.escape


class QuotaError(Exception):
    pass


# ---------------------------------------------------------------- helpers
def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)


def read_csv(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def write_csv(path, fields, rows):
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def parse_dt(s):
    """Accepts ISO-with-Z and the old '2026-11-28 10:00' format; always returns UTC-aware."""
    dt = datetime.fromisoformat((s or "").strip().replace(" ", "T", 1).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def iso_z(s):
    return parse_dt(s).strftime("%Y-%m-%dT%H:%M:%SZ")


def send_telegram(text):
    """Returns True only if every chunk was delivered. Splits on line breaks so tags stay intact."""
    if not TG_TOKEN or not TG_CHAT_ID:
        print("[telegram disabled]\n" + text)
        return False
    chunks, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > 3800:
            chunks.append(cur)
            cur = ""
        cur += line[:1500] + "\n"
    chunks.append(cur)
    for c in chunks:
        for attempt in range(2):
            try:
                r = requests.post(
                    f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                    json={"chat_id": TG_CHAT_ID, "text": c.strip(), "parse_mode": "HTML",
                          "disable_web_page_preview": False}, timeout=20)
                if r.status_code == 429:
                    import time
                    time.sleep(int(r.json().get("parameters", {}).get("retry_after", 3)))
                    continue
                r.raise_for_status()
                break
            except Exception as exc:
                print(f"Telegram error: {exc}")
                if attempt == 1:
                    return False