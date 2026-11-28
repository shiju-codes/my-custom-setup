import csv
from datetime import datetime, timezone
import os
import re
import statistics
import requests

YT_API_KEY = os.environ["YT_API_KEY"]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
TG_TOKEN = os.environ["TG_BOT_TOKEN"]
TG_CHAT_ID = os.environ["TG_CHAT_ID"]
MY_CHANNEL_INPUT = os.environ["MY_CHANNEL_ID"].strip()

# Current free-tier Gemini models in Google AI Studio (with automatic fallback)
GEMINI_MODELS = ["gemini-3.8-flash", "gemini-3.5-flash-lite"]
COMPETITOR_CSV = "videos_latest.csv"


def resolve_channel_id(value: str) -> str:
  if value.startswith("UC"):
    return value
  handle = value if value.startswith("@") else f"@{value}"
  url = (
      "https://www.googleapis.com/youtube/v3/channels"
      f"?part=id&forHandle={requests.utils.quote(handle)}&key={YT_API_KEY}"
  )
  items = requests.get(url, timeout=15).json().get("items", [])
  if not items:
    raise ValueError(f"Could not resolve YouTube channel for: {value}")
  return items[0]["id"]


def parse_duration_sec(iso_dur: str) -> int:
  m = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$", iso_dur or "")
  if not m:
    return 0
  return (
      int(m.group(1) or 0) * 3600
      + int(m.group(2) or 0) * 60
      + int(m.group(3) or 0)
  )


def fetch_my_videos(channel_id: str, max_videos: int = 12) -> list:
  uploads_id = "UU" + channel_id[2:]
  pl_url = (
      "https://www.googleapis.com/youtube/v3/playlistItems"
      f"?part=snippet&playlistId={uploads_id}&maxResults={max_videos}&key={YT_API_KEY}"
  )
  pl_items = requests.get(pl_url, timeout=20).json().get("items", [])
  vid_ids = [
      it["snippet"]["resourceId"]["videoId"]
      for it in pl_items
      if it.get("snippet", {}).get("resourceId", {}).get("videoId")
  ]
  if not vid_ids:
    return []

  vid_url = (
      "https://www.googleapis.com/youtube/v3/videos"
      f"?part=snippet,statistics,contentDetails&id={','.join(vid_ids)}&key={YT_API_KEY}"
  )
  items = requests.get(vid_url, timeout=20).json().get("items", [])
  now = datetime.now(timezone.utc)

  videos = []
  for item in items:
    snip = item.get("snippet", {})
    stats = item.get("statistics", {})
    dur_sec = parse_duration_sec(
        item.get("contentDetails", {}).get("duration", "")
    )
    pub_dt = datetime.fromisoformat(
        snip["publishedAt"].replace("Z", "+00:00")
    )
    age_hours = max((now - pub_dt).total_seconds() / 3600.0, 0.5)

    views = int(stats.get("viewCount") or 0)
    likes = int(stats.get("likeCount") or 0)
    comments = int(stats.get("commentCount") or 0)
    like_rate = round((likes / views) * 100, 2) if views > 0 else 0.0

    videos.append({
        "video_id": item["id"],
        "url": f"https://youtu.be/{item['id']}",
        "title": snip.get("title", ""),
        "format": "SHORT" if dur_sec <= 62 else "LONG",
        "duration_sec": dur_sec,
        "age_hours": round(age_hours, 1),
        "views": views,
        "vph": int(views / age_hours),
        "likes": likes,
        "like_rate_pct": like_rate,
        "comments": comments,
        "tags": (snip.get("tags") or [])[:10],
        "description_preview": (
            (snip.get("description") or "").replace("\n", " ")[:220]
        ),
    })
  return videos


def load_top_competitor_spikes(limit: int = 8) -> list:
  if not os.path.exists(COMPETITOR_CSV):
    return []
  rows = []
  with open(COMPETITOR_CSV, "r", encoding="utf-8") as f:
    for row in csv.DictReader(f):
      rows.append({
          "channel": row.get("channel"),
          "title": row.get("title"),
          "format": row.get("format"),
          "views": row.get("views"),
          "vph": row.get("vph"),
          "outlier_score": row.get("outlier_score"),
      })
  return rows[:limit]


def call_gemini(prompt: str) -> str:
  last_error = ""
  for model in GEMINI_MODELS:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.7,
            "maxOutputTokens": 2048,
        },
    }
    try:
      resp = requests.post(
          url,
          headers={
              "Content-Type": "application/json",
              "x-goog-api-key": GEMINI_API_KEY,
          },
          json=payload,
          timeout=45,
      )
      if resp.status_code == 200:
        data = resp.json()
        return data["candidates"][0]["content"]["parts"][0]["text"]
      last_error = f"{model} HTTP {resp.status_code}: {resp.text[:250]}"
    except Exception as exc:
      last_error = f"{model} exception: {exc}"
  raise RuntimeError(f"All Gemini models failed. Last error: {last_error}")


def send_telegram_chunked(text: str):
  url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
  # Split cleanly under Telegram's 4096-char limit
  chunks = []
  while len(text) > 3800:
    split_at = text.rfind("\n", 0, 3800)
    if split_at == -1:
      split_at = 3800
    chunks.append(text[:split_at])
    text = text[split_at:].lstrip()
  if text:
    chunks.append(text)

  for chunk in chunks:
    resp = requests.post(
        url,
        json={
            "chat_id": TG_CHAT_ID,
            "text": chunk,
            "disable_web_page_preview": True,
        },
        timeout=20,
    )
    resp.raise_for_status()


def main():
  my_cid = resolve_channel_id(MY_CHANNEL_INPUT)
  my_videos = fetch_my_videos(my_cid, max_videos=12)
  if not my_videos:
    print("No videos found on channel.")
    return

  median_views = int(statistics.median([v["views"] for v in my_videos]))
  competitors = load_top_competitor_spikes(limit=8)

  prompt = f"""
You are an expert YouTube growth strategist specializing in fast-moving Malayalam & English reaction, troll, and pop-culture commentary channels.

Analyze my last {len(my_videos)} uploads (channel median views: {median_views:,}) alongside current viral competitor videos in my niche, and give concrete, immediately actionable changes to maximize reach, CTR, and browse/suggested traffic.

MY RECENT VIDEOS (newest first):
{my_videos}

CURRENT COMPETITOR VIRAL BENCHMARKS:
{competitors}

Provide a concise, high-impact Telegram report using plain text and emojis (do NOT use HTML tags or Markdown tables) covering:
1. QUICK FIXES FOR UNDERPERFORMING RECENT VIDEOS: Pick the 2-3 newest videos performing below median ({median_views:,} views). For each, give:
   - Why the current title/packaging is limiting reach
   - 3 high-CTR replacement titles (mix punchy Malayalam/Manglish hooks + English search keywords)
   - Specific thumbnail text/visual tweak (3-4 words max)
   - Missing tags or first-line description keywords to add right now
2. WHAT IS WORKING (DOUBLE DOWN): Identify the highest-performing video above and explain the exact hook/format pattern to repeat.
3. NEXT VIRAL VIDEO TO MAKE TODAY: Based on the competitor viral benchmarks above, suggest 1 untapped reaction/counter-troll video angle I should publish next, with a ready-to-use title and 5-second opening hook.
"""

  advice = call_gemini(prompt)
  header = f"🧠 GEMINI CHANNEL GROWTH AUDIT\nMedian Views (Last {len(my_videos)}): {median_views:,}\n\n"
  send_telegram_chunked(header + advice)
  print("Gemini channel audit sent to Telegram successfully.")


if __name__ == "__main__":
  main()