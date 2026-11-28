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
    return True


def yt_get(path, **params):
    params["key"] = API_KEY
    r = requests.get(f"https://www.googleapis.com/youtube/v3/{path}", params=params, timeout=25)
    if r.status_code != 200:
        reason = ""
        try:
            reason = r.json()["error"]["errors"][0]["reason"]
        except Exception:
            pass
        if reason in ("quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded"):
            raise QuotaError(reason)
        raise RuntimeError(f"YouTube {path} HTTP {r.status_code} {reason}")
    return r.json()


def duration_seconds(d):
    m = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$", d or "")
    if not m:
        return 0
    h, mi, s = (int(x or 0) for x in m.groups())
    return h * 3600 + mi * 60 + s


def fmt_duration(sec):
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    return f"{h}h {m}m {s}s" if h else f"{m}m {s}s"


def is_short_video(vid, dur):
    """Reliable test: /shorts/ID returns 200 for Shorts, redirects for normal videos."""
    if dur > 180:
        return False
    try:
        r = requests.head(f"https://www.youtube.com/shorts/{vid}", allow_redirects=False, timeout=10)
        return r.status_code == 200
    except Exception:
        return dur <= 62


# ------------------------------------------------- careful channel resolution
def norm(s):
    return re.sub(r"[^a-z0-9\u0D00-\u0D7F]", "", (s or "").lower())


def sorted_tokens(s):
    return "".join(sorted(re.findall(r"[a-z0-9\u0D00-\u0D7F]+", (s or "").lower())))


def channel_record(it, method):
    sn, st = it.get("snippet", {}), it.get("statistics", {})
    th = sn.get("thumbnails", {})
    return {
        "id": it["id"], "title": sn.get("title", ""), "handle": sn.get("customUrl", ""),
        "subs": int(st.get("subscriberCount") or 0), "views": int(st.get("viewCount") or 0),
        "thumb": (th.get("medium") or th.get("default") or {}).get("url", ""), "method": method,
    }


def resolve_entry(entry):
    """Returns (record|None, candidates). Never guesses: name search must match EXACTLY."""
    if entry.get("channel_id"):
        items = yt_get("channels", part="snippet,statistics", id=entry["channel_id"]).get("items", [])
        return (channel_record(items[0], "channel_id"), []) if items else (None, [])
    if entry.get("handle"):
        h = entry["handle"] if entry["handle"].startswith("@") else "@" + entry["handle"]
        items = yt_get("channels", part="snippet,statistics", forHandle=h).get("items", [])
        return (channel_record(items[0], "handle"), []) if items else (None, [])

    name = entry["name"]
    found = yt_get("search", part="snippet", type="channel", q=name, maxResults=10).get("items", [])
    ids = list(dict.fromkeys(i["snippet"]["channelId"] for i in found))
    items = yt_get("channels", part="snippet,statistics", id=",".join(ids)).get("items", []) if ids else []
    q, qs = norm(name), sorted_tokens(name)
    cands, exact = [], []
    for it in items:
        rec = channel_record(it, "name-search")
        if rec["title"].lower().endswith("- topic"):  # auto-generated music channels
            continue
        h = norm(rec["handle"])
        rec["exact"] = norm(rec["title"]) in (q,) or h == q or sorted_tokens(rec["title"]) == qs
        cands.append(rec)
        if rec["exact"]:
            exact.append(rec)
    min_subs = int(entry.get("min_subscribers", 1000))
    exact = sorted([e for e in exact if e["subs"] >= min_subs], key=lambda x: -x["subs"])
    cands.sort(key=lambda x: (-x["exact"], -x["subs"]))
    if len(exact) == 1:
        return exact[0], cands
    if len(exact) > 1 and exact[0]["subs"] >= 5 * max(exact[1]["subs"], 1):
        return exact[0], cands  # clear winner by a wide margin
    return None, cands  # none or ambiguous: ask the human


def ensure_channels(entries):
    cache = load_json(RESOLVED_FILE, {})
    out = []
    for e in entries:
        key = e.get("channel_id") or e.get("handle") or e["name"]
        c = cache.get(e["name"])
        if c and c.get("key") == key:
            if c.get("status") == "ok":
                out.append({**c["record"], "name": e["name"], "cfg": e})
            continue  # pending: wait for the config to change, don't burn quota
        rec, cands = resolve_entry(e)
        if rec:
            cache[e["name"]] = {"key": key, "status": "ok", "record": rec}
            out.append({**rec, "name": e["name"], "cfg": e})
            send_telegram(f"✅ <b>Channel resolved</b>: {esc(e['name'])} → <b>{esc(rec['title'])}</b> "
                          f"({rec['subs']:,} subs, {esc(rec['handle'] or rec['id'])})\n"
                          f"https://youtube.com/channel/{rec['id']}\nWrong one? Add a handle/channel_id in channels.json.")
        else:
            cache[e["name"]] = {"key": key, "status": "pending", "record": None}
            lines = [f"• {esc(c['title'])} ({c['subs']:,} subs) {esc(c['handle'])} https://youtube.com/channel/{c['id']}"
                     for c in cands[:6]] or ["(no candidates found)"]
            send_telegram(f"⚠️ <b>Could not confidently resolve '{esc(e['name'])}'</b>. I did not pick one.\n"
                          + "\n".join(lines)
                          + f"\n\nAdd <code>\"handle\": \"@...\"</code> to that entry in channels.json.")
    save_json(RESOLVED_FILE, cache)
    return out


# ---------------------------------------------------------------- analysis
def extract_keywords(title, tags):
    words = re.findall(TOKEN_RE, (title or "").lower())
    kws = {w for w in words if w not in STOP and not w.isdigit()}
    for a, b in zip(words, words[1:]):
        if all(x not in STOP and not x.isdigit() for x in (a, b)):
            kws.add(f"{a} {b}")
    for t in tags or []:
        c = re.sub(r"[^a-z0-9\u0D00-\u0D7F ]+", "", t.lower()).strip()
        if len(c) >= 4 and c not in STOP:
            kws.add(c)
    return sorted(kws)


def audience_gaps(vid, limit=3):
    try:
        items = yt_get("commentThreads", part="snippet", videoId=vid, order="relevance",
                       maxResults=35).get("items", [])
    except Exception:
        return []
    scored = []
    for it in items:
        s = it.get("snippet", {}).get("topLevelComment", {}).get("snippet", {})
        txt = (s.get("textOriginal") or "").strip().replace("\n", " ")
        likes = int(s.get("likeCount") or 0)
        if len(txt) < 8:
            continue
        want = any(k in txt.lower() for k in DEMAND)
        if want or likes >= 10:
            scored.append((likes + (25 if want else 0), likes, txt[:140]))
    scored.sort(reverse=True)
    return [f"({l}👍) {t}" for _, l, t in scored[:limit]]


def ai_ideas(title, desc, comments):
    """Optional: 3 reaction/counter angles from Claude. Silent no-op without ANTHROPIC_API_KEY."""
    if not AI_KEY:
        return ""
    try:
        prompt = (f"A competitor's Malayalam video is going viral.\nTitle: {title}\nDescription: {desc}\n"
                  f"Top comments: {comments}\n\nGive 3 short reaction/counter video ideas, each with a "
                  "title in Manglish or English and a one-line angle. No preamble.")
        r = requests.post("https://api.anthropic.com/v1/messages", timeout=40,
                          headers={"x-api-key": AI_KEY, "anthropic-version": "2023-06-01",
                                   "content-type": "application/json"},
                          json={"model": "claude-haiku-5-5", "max_tokens": 400,
                                "messages": [{"role": "user", "content": prompt}]})
        r.raise_for_status()
        return "".join(b.get("text", "") for b in r.json().get("content", []))[:900]
    except Exception as exc:
        print(f"AI ideas failed: {exc}")
        return ""


def get_tier(score, vph, thr, S):
    if score >= S["mega_score"]:
        return 3
    if score >= S["viral_score"] or vph >= thr:
        return 2
    return 1 if score >= S["rising_score"] else 0


def baseline_median(rows, fmt):
    """Median views of matured (>48h) uploads of the same format; falls back gracefully."""
    pools = [[r["views"] for r in rows if r["age"] > 48 and r["fmt"] == fmt],
             [r["views"] for r in rows if r["age"] > 48],
             [r["views"] for r in rows if r["fmt"] == fmt],
             [r["views"] for r in rows]]
    for p in pools:
        if len(p) >= 3:
            return max(statistics.median(p), 1)
    return max(statistics.median(pools[-1]), 1) if pools[-1] else 1


def publish_data(payload):
    """With DASH_USER + DASH_PASS set, writes AES-GCM encrypted data.enc.json (key from PBKDF2)
    and removes the plaintext data.json. Otherwise writes plain data.json."""
    user, pw = os.environ.get("DASH_USER", ""), os.environ.get("DASH_PASS", "")
    if not (user and pw):
        save_json(DATA_FILE, payload)
        return
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    b64 = lambda b: base64.b64encode(b).decode()
    salt = hashlib.sha256(("viral-radar|" + user).encode()).digest()[:16]  # stable so saved sessions survive runs
    iters = 600000
    key = hashlib.pbkdf2_hmac("sha256", (user + "\n" + pw).encode(), salt, iters, 32)
    iv = os.urandom(12)
    ct = AESGCM(key).encrypt(iv, json.dumps(payload, ensure_ascii=False).encode(), None)
    save_json("data.enc.json", {"v": 1, "iter": iters, "salt": b64(salt), "iv": b64(iv), "ct": b64(ct)})
    if os.path.exists(DATA_FILE):
        os.remove(DATA_FILE)


# -------------------------------------------------------------------- main
def run():
    now = datetime.now(timezone.utc)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    cfg = load_json(CONFIG_FILE, {})
    S = {**DEFAULTS, **cfg.get("settings", {})}
    errors = []

    channels = ensure_channels(cfg.get("channels", []))
    if not channels:
        print("No resolved channels yet. Check channels.json / Telegram.")
        return

    state = load_json(STATE_FILE, {})
    alerted = load_json(ALERTS_FILE, {})
    a_viral = alerted.get("viral", {})
    if isinstance(a_viral, list):
        a_viral = {v: 2 for v in a_viral}
    a_ab, a_conv = set(alerted.get("ab_change", [])), set(alerted.get("convergence", []))

    # channel stats -> history
    hist = read_csv(HISTORY_CSV)
    for h in hist:
        h["timestamp"] = iso_z(h["timestamp"])
    try:
        stats = yt_get("channels", part="statistics", id=",".join(c["id"] for c in channels)).get("items", [])
    except Exception as exc:
        stats = []
        errors.append(str(exc))
    for it in stats:
        c = next(c for c in channels if c["id"] == it["id"])
        st = it["statistics"]
        c["subs"], c["views"] = int(st.get("subscriberCount") or c["subs"]), int(st.get("viewCount") or 0)
        hist.append({"timestamp": now_iso, "channel": c["name"], "channel_id": c["id"],
                     "subscribers": c["subs"], "total_views": c["views"],
                     "video_count": int(st.get("videoCount") or 0)})
    cut = (now - timedelta(days=60)).strftime("%Y-%m-%dT")
    hist = [h for h in hist if h["timestamp"] >= cut or h["timestamp"][:2] != "20"]
    write_csv(HISTORY_CSV, ["timestamp", "channel", "channel_id", "subscribers", "total_views", "video_count"], hist)

    snaps = read_csv(SNAP_CSV)
    all_rows = []

    for ch in channels:
        try:
            pl = yt_get("playlistItems", part="contentDetails", playlistId="UU" + ch["id"][2:],
                        maxResults=min(int(S["uploads_per_channel"]), 50)).get("items", [])
            ids = [i["contentDetails"]["videoId"] for i in pl]
            if not ids:
                continue
            details = yt_get("videos", part="snippet,statistics,contentDetails", id=",".join(ids)).get("items", [])
        except QuotaError:
            raise
        except Exception as exc:
            errors.append(f"{ch['name']}: {exc}")
            continue

        rows = []
        for d in details:
            sn, st, cd = d["snippet"], d.get("statistics", {}), d.get("contentDetails", {})
            vid, pub = d["id"], sn.get("publishedAt", "")
            prev = state.get(vid, {})
            dur = duration_seconds(cd.get("duration", ""))
            short = prev["is_short"] if "is_short" in prev else is_short_video(vid, dur)
            age = max((now - parse_dt(pub)).total_seconds() / 3600, 0.25)
            th = sn.get("thumbnails", {})
            rows.append({
                "id": vid, "ch": ch["name"], "title": sn.get("title", "Untitled"), "pub": pub, "age": age,
                "views": int(st.get("viewCount") or 0), "likes": int(st.get("likeCount") or 0),
                "comments": int(st.get("commentCount") or 0), "dur": dur, "fmt": "SHORT" if short else "LONG",
                "tags": sn.get("tags") or [], "desc": (sn.get("description") or "").replace("\n", " ")[:180],
                "thumb": (th.get("maxres") or th.get("high") or th.get("medium") or {}).get("url", ""),
            })

        for fmt in ("SHORT", "LONG"):
            med = baseline_median(rows, fmt)
            for r in [x for x in rows if x["fmt"] == fmt]:
                r["median"] = med
                factor = max(min(1.0, (r["age"] / 48) ** 0.6), 0.08)  # fresh uploads aren't penalised
                r["score"] = round(r["views"] / (med * factor), 2)
                r["vph"] = int(r["views"] / r["age"])

        thr = int(ch["cfg"].get("vph_threshold", S["vph_threshold"]))
        for r in rows:
            vid, prev = r["id"], state.get(r["id"], {})
            # velocity = real views gained since last run
            vel, last_v, last_t = None, prev.get("last_views"), prev.get("last_ts")
            if last_v is not None and last_t:
                hrs = (now - parse_dt(last_t)).total_seconds() / 3600
                if hrs >= 0.2:
                    vel = int(max(r["views"] - last_v, 0) / hrs)
                else:
                    r["views_keep"] = True
            r["vel"] = vel if vel is not None else prev.get("vel", r["vph"])
            eff = max(r["vph"], r["vel"] or 0)
            r["tier"] = get_tier(r["score"], eff, thr, S)

            # A/B packaging change
            if prev and r["age"] <= 72:
                t_ch = prev.get("title") != r["title"]
                th_ch = bool(prev.get("thumb") and r["thumb"] and prev["thumb"] != r["thumb"])
                key = f"{vid}:{r['title']}:{r['thumb']}"
                if (t_ch or th_ch) and key not in a_ab:
                    ch_lines = []
                    if t_ch:
                        ch_lines.append(f"<b>Title:</b>\n<s>{esc(prev.get('title',''))}</s>\n➡️ <b>{esc(r['title'])}</b>")
                    if th_ch:
                        ch_lines.append("<b>Thumbnail:</b> swapped")
                    if send_telegram(f"🔄 <b>A/B PACKAGING CHANGE</b>\n<b>Channel:</b> {esc(ch['name'])}\n"
                                     f"<b>Age:</b> {r['age']:.1f}h | <b>Views:</b> {r['views']:,}\n"
                                     + "\n".join(ch_lines) + f"\nhttps://youtu.be/{vid}"):
                        a_ab.add(key)

            # tiered alert: only when the tier increases
            if (r["age"] <= S["max_age_hours"] and r["tier"] > a_viral.get(vid, 0)
                    and r["views"] >= S["min_views_for_alert"]):
                gaps = audience_gaps(vid)
                idea = ai_ideas(r["title"], r["desc"], gaps) if r["tier"] >= 2 else ""
                msg = (f"{TIER_NAME[r['tier']]} [{r['fmt']}]\n\n<b>Channel:</b> {esc(ch['name'])}\n"
                       f"<b>Title:</b> {esc(r['title'])}\n"
                       f"<b>Views:</b> {r['views']:,} ({r['vph']:,} VPH avg, {r['vel']:,}/h now, "
                       f"<b>{r['score']}x</b> baseline)\n"
                       f"<b>Likes:</b> {r['likes']:,} | <b>Comments:</b> {r['comments']:,}\n"
                       f"<b>Duration:</b> {fmt_duration(r['dur'])} | <b>Age:</b> {r['age']:.1f}h\n"
                       f"<b>Tags:</b> <code>{esc(', '.join(r['tags'][:6]) or 'None')}</code>\n"
                       f"<b>Context:</b> {esc(r['desc'])}")
                if gaps:
                    msg += "\n\n💬 <b>Viewer demands:</b>\n• " + "\n• ".join(esc(g) for g in gaps)
                if idea:
                    msg += "\n\n💡 <b>Reaction ideas:</b>\n" + esc(idea)
                msg += f"\n\n🎬 https://youtu.be/{vid}"
                if send_telegram(msg):
                    a_viral[vid] = r["tier"]

            state[vid] = {
                "channel": ch["name"], "title": r["title"], "thumb": r["thumb"], "publishedAt": r["pub"],
                "is_short": r["fmt"] == "SHORT", "kw": extract_keywords(r["title"], r["tags"]),
                "last_views": prev.get("last_views", r["views"]) if r.get("views_keep") else r["views"],
                "last_ts": prev.get("last_ts", now_iso) if r.get("views_keep") else now_iso,
                "vel": r["vel"], "last_seen": now_iso,
            }
            if r["age"] <= 24 * 7:
                snaps.append({"video_id": vid, "timestamp": now_iso, "views": r["views"],
                              "likes": r["likes"], "comments": r["comments"]})
        all_rows += rows

    # topic convergence across all tracked videos (state persists, so slow waves are caught)
    win = timedelta(hours=S["convergence_window_hours"])
    recent = [(v, s) for v, s in state.items() if now - parse_dt(s["publishedAt"]) <= win]
    df = Counter(k for s in state.values() for k in s.get("kw", []))
    total = len(state)
    mentions = defaultdict(list)
    for v, s in recent:
        for k in s.get("kw", []):
            if total >= 30 and df[k] / total > 0.25:  # too common: ignore ("police", "minister"...)
                continue
            mentions[k].append((s["channel"], s["title"], v))
    for kw, ms in mentions.items():
        chs = {m[0] for m in ms}
        key = f"{now:%Y-%m-%d}:{kw}:{','.join(sorted(chs))}"
        if len(chs) >= S["convergence_min_channels"] and key not in a_conv:
            lines = [f"• <b>{esc(c)}</b>: {esc(t)} https://youtu.be/{v}" for c, t, v in ms[:5]]
            if send_telegram(f"🚨 <b>TOPIC WAVE: {esc(kw)}</b>\n{len(chs)} channels in "
                             f"{S['convergence_window_hours']}h\n\n" + "\n".join(lines)):
                a_conv.add(key)

    # prune + persist
    keep_after = (now - timedelta(days=10)).strftime("%Y-%m-%dT")
    snaps = [s for s in snaps if s["timestamp"] >= keep_after]
    write_csv(SNAP_CSV, ["video_id", "timestamp", "views", "likes", "comments"], snaps)
    state = {v: s for v, s in state.items()
             if now - parse_dt(s.get("last_seen") or s.get("publishedAt")) <= timedelta(days=30)}
    save_json(STATE_FILE, state)
    save_json(ALERTS_FILE, {"viral": dict(list(a_viral.items())[-800:]),
                            "ab_change": sorted(a_ab)[-500:], "convergence": sorted(a_conv)[-300:]})

    # dashboard data
    live = {r["id"] for r in all_rows if r["age"] <= 24 * 7}
    snap_map = defaultdict(list)
    for s in snaps:
        if s["video_id"] in live:
            snap_map[s["video_id"]].append([s["timestamp"], int(s["views"])])
    payload = {
        "generated": now_iso,
        "channels": [{k: c[k] for k in ("name", "id", "title", "handle", "subs", "views", "thumb")} for c in channels],
        "videos": [{"id": r["id"], "ch": r["ch"], "title": r["title"], "fmt": r["fmt"], "pub": r["pub"],
                    "age": round(r["age"], 1), "views": r["views"], "likes": r["likes"], "comments": r["comments"],
                    "vph": r["vph"], "vel": r["vel"], "score": r["score"], "tier": r["tier"],
                    "dur": r["dur"], "thumb": r["thumb"]} for r in all_rows],
        "snapshots": snap_map,
        "history": [{"t": iso_z(h["timestamp"]), "ch": h["channel"], "subs": int(h["subscribers"]),
                     "views": int(h["total_views"])} for h in hist],
    }
    publish_data(payload)

    if errors:
        send_telegram("⚠️ <b>Radar warnings</b>\n" + "\n".join(esc(e)[:300] for e in errors[:5]))
    print(f"Done {now_iso}: {len(all_rows)} videos, {len(errors)} warnings.")


if __name__ == "__main__":
    try:
        run()
    except QuotaError as exc:
        send_telegram(f"🛑 <b>YouTube API quota exhausted</b> ({esc(str(exc))}). Radar paused until reset.")
        sys.exit(0)
    except Exception as exc:
        send_telegram(f"🛑 <b>Radar crashed</b>: {esc(str(exc))[:500]}")
        raise
