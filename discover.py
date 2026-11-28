"""discover.py: suggest similar channels. Never edits channels.json; you approve manually.

Uses the top recurring topics from your tracked channels' recent titles, searches
recent popular Indian videos on those topics, and ranks unseen channels by how
often they appear. Costs ~300 quota units per run (3 searches), so run weekly.
"""
import json
import os
from collections import Counter
from datetime import datetime, timedelta, timezone

from fetch_stats import STATE_FILE, RESOLVED_FILE, esc, load_json, send_telegram, yt_get

MAX_QUERIES = 3


def main():
    state = load_json(STATE_FILE, {})
    resolved = load_json(RESOLVED_FILE, {})
    tracked = {c["record"]["id"] for c in resolved.values() if c.get("record")}
    if not state:
        print("No state yet; run fetch_stats.py first.")
        return

    freq = Counter(k for s in state.values() for k in s.get("kw", []) if " " in k)
    queries = [k for k, _ in freq.most_common(MAX_QUERIES)]
    after = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")

    seen = Counter()
    for q in queries:
        res = yt_get("search", part="snippet", type="video", q=q, order="viewCount",
                     regionCode="IN", relevanceLanguage="ml", publishedAfter=after, maxResults=25)
        for it in res.get("items", []):
            cid = it["snippet"]["channelId"]
            if cid not in tracked:
                seen[cid] += 1
    if not seen:
        print("Nothing new found.")
        return

    ids = [c for c, _ in seen.most_common(25)]
    items = yt_get("channels", part="snippet,statistics", id=",".join(ids)).get("items", [])
    ranked = sorted(
        (i for i in items if int(i["statistics"].get("subscriberCount") or 0) >= 5000),
        key=lambda i: (-seen[i["id"]], -int(i["statistics"].get("subscriberCount") or 0)))[:8]
    lines = [f"• <b>{esc(i['snippet']['title'])}</b> {esc(i['snippet'].get('customUrl',''))} "
             f"({int(i['statistics'].get('subscriberCount') or 0):,} subs, {seen[i['id']]} hits)\n"
             f"  https://youtube.com/channel/{i['id']}" for i in ranked]
    send_telegram("🔎 <b>Channel suggestions</b> (topics: " + esc(", ".join(queries)) + ")\n\n"
                  + "\n".join(lines)
                  + "\n\nTo track one, add its name or <code>\"handle\"</code> to channels.json.")


if __name__ == "__main__":
    main()