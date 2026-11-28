import csv
import json
import os
import re
import statistics
from collections import defaultdict
from datetime import datetime, timezone
import requests

API_KEY = os.environ["YT_API_KEY"]
TG_TOKEN = os.environ["TG_BOT_TOKEN"]
TG_CHAT_ID = os.environ["TG_CHAT_ID"]

# Replace with actual Channel IDs (UC...)
# Tip: Resolve @handle via https://www.googleapis.com/youtube/v3/channels?part=id&forHandle=@handle&key=API_KEY
CHANNELS = {
    "Reference Creator 1": "UC_REPLACE_ME_1",
    "Competitor 2": "UC_REPLACE_ME_2",
    "Competitor 3": "UC_REPLACE_ME_3",
}

# Viral & Outlier thresholds
VPH_THRESHOLD = 2500          # Minimum views/hour for direct viral alert
OUTLIER_THRESHOLD = 1.75      # >= 1.75x channel median views of recent uploads
MAX_AGE_HOURS = 48            # Only alert on uploads newer than 48 hours
CONVERGENCE_WINDOW_HOURS = 6  # Window to spot multiple channels covering same topic
CONVERGENCE_MIN_CHANNELS = 2  # Alert when >= N channels hit the same keyword

STOPWORDS = {
    "the", "and", "for", "with", "from", "this", "that", "what", "when", "where",
    "why", "how", "are", "was", "were", "has", "have", "had", "ill", "you", "your",
    "official", "video", "part", "episode", "ep", "new", "live", "review", "troll",
    "reaction", "malayalam", "tamil", "hindi", "shorts", "short", "full", "latest",
    "update", "news", "vs", "about", "after", "before", "into", "out", "can", "not"
}

DEMAND_KEYWORDS = [
    "part 2", "part2", "reply", "counter", "missed", "what about", "explain",
    "truth", "exposed", "expose", "fake", "real", "context", "update", "?"
]

HISTORY_CSV = "history.csv"
VIDEOS_CSV = "videos_latest.csv"
STATE_FILE = "video_state.json"
ALERTS_FILE = "alerted_events.json"


def send_telegram(text: str):
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    try:
        resp = requests.post(
            url,
            json={
                "chat_id": TG_CHAT_ID,
                "text": text[:4000],
                "parse_mode": "HTML",
                "disable_web_page_preview": False,
            },
            timeout=20,
        )
        resp.raise_for_status()
    except Exception as exc:
        print(f"Telegram send error: {exc}")


def parse_iso_duration_seconds(duration_str: str) -> int:
    match = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$", duration_str or "")
    if not match:
        return 0
    h = int(match.group(1) or 0)
    m = int(match.group(2) or 0)
    s = int(match.group(3) or 0)
    return h * 3600 + m * 60 + s


def format_duration(seconds: int) -> str:
    mins, secs = divmod(seconds, 60)
    hrs, mins = divmod(mins, 60)
    if hrs > 0:
        return f"{hrs}h {mins}m {secs}s"
    return f"{mins}m {secs}s"


def extract_keywords(title: str, tags: list) -> set:
    tokens = set()
    # Keep multi-word capitalized terms or hashtags first
    for tag in (tags or []):
        clean = re.sub(r"[^a-zA-Z0-9\u0D00-\u0D7F]+", "", tag.lower())
        if len(clean) >= 3 and clean not in STOPWORDS:
            tokens.add(clean)

    words = re.findall(r"[a-zA-Z0-9\u0D00-\u0D7F]{3,}", (title or "").lower())
    for w in words:
        if w not in STOPWORDS and not w.isdigit():
            tokens.add(w)
    return tokens


def fetch_audience_gap_comments(video_id: str, limit: int = 3) -> list:
    url = (
        "https://www.googleapis.com/youtube/v3/commentThreads"
        f"?part=snippet&videoId={video_id}&order=relevance&maxResults=35&key={API_KEY}"
    )
    try:
        r = requests.get(url, timeout=15)
        if r.status_code != 200:
            return []
        items = r.json().get("items", [])
    except Exception:
        return []

    scored = []
    for item in items:
        top = item.get("snippet", {}).get("topLevelComment", {}).get("snippet", {})
        txt = (top.get("textOriginal") or "").strip().replace("\n", " ")
        likes = int(top.get("likeCount") or 0)
        if not txt or len(txt) < 8:
            continue
        low = txt.lower()
        has_demand = any(k in low for k in DEMAND_KEYWORDS)
        score = likes + (25 if has_demand else 0)
        if has_demand or likes >= 10:
            scored.append((score, likes, txt[:140]))

    scored.sort(key=lambda x: x[0], reverse=True)
    return [f"({likes}👍) {txt}" for _, likes, txt in scored[:limit]]


def load_json(path: str, default):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default
    return default


def save_json(path: str, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def main():
    now = datetime.now(timezone.utc)
    now_iso = now.strftime("%Y-%m-%d %H:%M")

    video_state = load_json(STATE_FILE, {})
    alerted = load_json(ALERTS_FILE, {"viral": [], "ab_change": [], "convergence": []})
    alerted_viral = set(alerted.get("viral", []))
    alerted_ab = set(alerted.get("ab_change", []))
    alerted_conv = set(alerted.get("convergence", []))

    # 1. Fetch Channel Statistics
    channel_ids = [cid for cid in CHANNELS.values() if cid and not cid.startswith("UC_REPLACE_ME")]
    if not channel_ids:
        print("Please configure real Channel IDs in CHANNELS.")
        return

    ch_url = (
        "https://www.googleapis.com/youtube/v3/channels"
        f"?part=snippet,statistics&id={','.join(channel_ids)}&key={API_KEY}"
    )
    ch_items = requests.get(ch_url, timeout=20).json().get("items", [])

    id_to_name = {v: k for k, v in CHANNELS.items()}
    history_exists = os.path.isfile(HISTORY_CSV)

    with open(HISTORY_CSV, "a", newline="", encoding="utf-8") as hf:
        h_writer = csv.writer(hf)
        if not history_exists:
            h_writer.writerow(["timestamp", "channel", "channel_id", "subscribers", "total_views", "video_count"])

        for ch in ch_items:
            cid = ch["id"]
            name = id_to_name.get(cid, ch.get("snippet", {}).get("title", cid))
            stats = ch.get("statistics", {})
            h_writer.writerow([
                now_iso,
                name,
                cid,
                int(stats.get("subscriberCount") or 0),
                int(stats.get("viewCount") or 0),
                int(stats.get("videoCount") or 0),
            ])

    # 2. Fetch Recent Uploads per Channel & Compute Metrics
    all_video_rows = []
    recent_topic_mentions = defaultdict(list)  # keyword -> list of (timestamp_hours, channel, title, vid_id)

    for name, cid in CHANNELS.items():
        if not cid or cid.startswith("UC_REPLACE_ME"):
            continue

        uploads_playlist = "UU" + cid[2:]
        pl_url = (
            "https://www.googleapis.com/youtube/v3/playlistItems"
            f"?part=snippet&playlistId={uploads_playlist}&maxResults=12&key={API_KEY}"
        )
        pl_items = requests.get(pl_url, timeout=20).json().get("items", [])
        vids = [it["snippet"]["resourceId"]["videoId"] for it in pl_items if it.get("snippet", {}).get("resourceId", {}).get("videoId")]
        if not vids:
            continue

        vid_url = (
            "https://www.googleapis.com/youtube/v3/videos"
            f"?part=snippet,statistics,contentDetails&id={','.join(vids)}&key={API_KEY}"
        )
        details = requests.get(vid_url, timeout=20).json().get("items", [])

        # Compute channel median views across fetched recent videos for Outlier Score
        view_counts = [int(d.get("statistics", {}).get("viewCount") or 0) for d in details]
        median_views = statistics.median(view_counts) if view_counts else 1
        median_views = max(median_views, 1)

        for d in details:
            vid_id = d["id"]
            snip = d.get("snippet", {})
            st = d.get("statistics", {})
            cd = d.get("contentDetails", {})

            title = snip.get("title", "Untitled")
            pub_str = snip.get("publishedAt", "")
            pub_dt = datetime.fromisoformat(pub_str.replace("Z", "+00:00"))
            age_hours = max((now - pub_dt).total_seconds() / 3600.0, 0.25)

            views = int(st.get("viewCount") or 0)
            likes = int(st.get("likeCount") or 0)
            comments = int(st.get("commentCount") or 0)
            vph = int(views / age_hours)
            outlier_score = round(views / median_views, 2)

            dur_sec = parse_iso_duration_seconds(cd.get("duration", ""))
            is_short = dur_sec <= 180 and ("#shorts" in title.lower() or "#short" in title.lower() or dur_sec <= 62)
            fmt_tag = "SHORT" if is_short else "LONG"

            thumbs = snip.get("thumbnails", {})
            thumb_url = (
                thumbs.get("maxres", {}).get("url")
                or thumbs.get("high", {}).get("url")
                or thumbs.get("medium", {}).get("url")
                or ""
            )
            tags = snip.get("tags") or []
            desc_snippet = (snip.get("description") or "").strip().replace("\n", " ")[:180]

            # Track topic keywords for recent uploads
            if age_hours <= CONVERGENCE_WINDOW_HOURS:
                for kw in extract_keywords(title, tags):
                    recent_topic_mentions[kw].append({
                        "channel": name,
                        "title": title,
                        "vid_id": vid_id,
                        "age_hours": round(age_hours, 1),
                    })

            # 3. Title & Thumbnail A/B Change Detection
            prev = video_state.get(vid_id)
            if prev:
                title_changed = prev.get("title") != title
                thumb_changed = bool(prev.get("thumb") and thumb_url and prev.get("thumb") != thumb_url)
                ab_key = f"{vid_id}:{title}:{thumb_url}"
                if (title_changed or thumb_changed) and age_hours <= 72 and ab_key not in alerted_ab:
                    changes = []
                    if title_changed:
                        changes.append(f"<b>Title:</b>\n<s>{prev.get('title')}</s>\n➡️ <b>{title}</b>")
                    if thumb_changed:
                        changes.append("<b>Thumbnail:</b> Swapped image URL")
                    send_telegram(
                        f"🔄 <b>A/B PACKAGING CHANGE</b>\n\n"
                        f"<b>Channel:</b> {name}\n"
                        f"<b>Age:</b> {age_hours:.1f} hrs | <b>Views:</b> {views:,}\n"
                        + "\n".join(changes)
                        + f"\nhttps://youtu.be/{vid_id}"
                    )
                    alerted_ab.add(ab_key)

            video_state[vid_id] = {
                "channel": name,
                "title": title,
                "thumb": thumb_url,
                "publishedAt": pub_str,
                "last_seen": now_iso,
            }

            # 4. Viral / Outlier Alert + Audience Gap Comments + Reaction Prep
            is_viral = (age_hours <= MAX_AGE_HOURS) and (vph >= VPH_THRESHOLD or outlier_score >= OUTLIER_THRESHOLD)
            if is_viral and vid_id not in alerted_viral:
                gaps = fetch_audience_gap_comments(vid_id, limit=3)
                gap_block = ""
                if gaps:
                    gap_block = "\n\n💬 <b>Audience Gap / Viewer Demands:</b>\n• " + "\n• ".join(gaps)

                tags_str = ", ".join(tags[:6]) if tags else "None"
                msg = (
                    f"🔥 <b>VIRAL / OUTLIER ALERT [{fmt_tag}]</b>\n\n"
                    f"<b>Channel:</b> {name}\n"
                    f"<b>Title:</b> {title}\n"
                    f"<b>Views:</b> {views:,} ({vph:,} VPH | <b>{outlier_score}x</b> median)\n"
                    f"<b>Duration:</b> {format_duration(dur_sec)} | <b>Age:</b> {age_hours:.1f} hrs\n"
                    f"<b>Tags:</b> <code>{tags_str}</code>\n"
                    f"<b>Context:</b> {desc_snippet}"
                    f"{gap_block}\n\n"
                    f"🎬 <b>Clip & Counter Link:</b> https://youtu.be/{vid_id}"
                )
                send_telegram(msg)
                alerted_viral.add(vid_id)

            all_video_rows.append({
                "timestamp": now_iso,
                "channel": name,
                "video_id": vid_id,
                "title": title,
                "format": fmt_tag,
                "published_at": pub_str,
                "publish_hour_utc": pub_dt.hour,
                "publish_weekday_utc": pub_dt.strftime("%a"),
                "views": views,
                "likes": likes,
                "comments": comments,
                "vph": vph,
                "outlier_score": outlier_score,
            })

    # 5. Topic Convergence Alerts (Multiple channels covering same keyword within window)
    for kw, mentions in recent_topic_mentions.items():
        distinct_channels = {m["channel"] for m in mentions}
        if len(distinct_channels) >= CONVERGENCE_MIN_CHANNELS:
            conv_key = f"{now.strftime('%Y-%m-%d')}:{kw}:{','.join(sorted(distinct_channels))}"
            if conv_key not in alerted_conv:
                lines = [
                    f"• <b>{m['channel']}</b> ({m['age_hours']}h ago): {m['title']} — https://youtu.be/{m['vid_id']}"
                    for m in mentions[:5]
                ]
                send_telegram(
                    f"🚨 <b>TOPIC CONVERGENCE WAVE: #{kw}</b>\n\n"
                    f"<b>{len(distinct_channels)} channels</b> uploaded around this topic within {CONVERGENCE_WINDOW_HOURS}h:\n\n"
                    + "\n".join(lines)
                )
                alerted_conv.add(conv_key)

    # Write latest video snapshot CSV for web dashboard
    with open(VIDEOS_CSV, "w", newline="", encoding="utf-8") as vf:
        v_writer = csv.DictWriter(
            vf,
            fieldnames=[
                "timestamp", "channel", "video_id", "title", "format",
                "published_at", "publish_hour_utc", "publish_weekday_utc",
                "views", "likes", "comments", "vph", "outlier_score"
            ],
        )
        v_writer.writeheader()
        all_video_rows.sort(key=lambda r: r["outlier_score"], reverse=True)
        v_writer.writerows(all_video_rows)

    save_json(STATE_FILE, video_state)
    save_json(
        ALERTS_FILE,
        {
            "viral": sorted(alerted_viral)[-500:],
            "ab_change": sorted(alerted_ab)[-500:],
            "convergence": sorted(alerted_conv)[-200:],
        },
    )
    print(f"Completed run at {now_iso}. Tracked {len(all_video_rows)} recent videos.")


if __name__ == "__main__":
    main()