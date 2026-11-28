"""discover.py: suggest similar channels. Never edits channels.json; you approve manually.

Queries = (a) recurring topics from your tracked titles, minus the tracked channels'
own brand words, plus (b) seed queries from channels.json -> settings.discover_queries,
so there is always something to search. ~100 quota units per query; run weekly.
"""
import re
from collections import Counter
from datetime import datetime, timedelta, timezone

from fetch_stats import CONFIG_FILE, RESOLVED_FILE, STATE_FILE, esc, load_json, send_telegram, yt_get

MAX_TOPIC_QUERIES = 3
MIN_SUBS = 1000
DEFAULT_SEEDS = ["malayalam troll", "malayalam roast"]


def main():
    cfg = load_json(CONFIG_FILE, {})
    state = load_json(STATE_FILE, {})
    resolved = load_json(RESOLVED_FILE, {})
    recs = [c["record"] for c in resolved.values() if c.get("record")]
    tracked = {r["id"] for r in recs}
    if not tracked:
        if not resolved:
            print("channels_resolved.json is missing or empty in the repo: the radar workflow has not "
                  "committed it yet. Run 'Competitor Viral Radar' first and check its commit step.")
        else:
            pend = [n for n, c in resolved.items() if c.get("status") != "ok"]
            print("These channels are unresolved (ambiguous name): " + ", ".join(pend)
                  + ". Add a handle or channel_id in channels.json, then run the radar again.")
        return

    # words that identify the tracked channels themselves: useless as search topics
    brand = set()
    for name, c in resolved.items():
        for src in (name, (c.get("record") or {}).get("title", ""), (c.get("record") or {}).get("handle", "")):
            brand.update(re.findall(r"[a-z0-9]{3,}", src.lower()))

    freq = Counter()
    for s in state.values():
        for k in set(s.get("kw", [])):
            if " " in k and not any(w in brand for w in k.split()):
                freq[k] += 1
    topics = [k for k, n in freq.most_common(MAX_TOPIC_QUERIES) if n >= 2]
    seeds = cfg.get("settings", {}).get("discover_queries", DEFAULT_SEEDS)
    queries = list(dict.fromkeys(topics + seeds))
    print("Queries:", queries)

    after = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    hits, total_results, own = Counter(), 0, 0
    for q in queries:
        res = yt_get("search", part="snippet", type="video", q=q, order="viewCount",
                     regionCode="IN", relevanceLanguage="ml", publishedAfter=after,
                     maxResults=50).get("items", [])
        mine = sum(1 for i in res if i["snippet"]["channelId"] in tracked)
        total_results += len(res)
        own += mine
        print(f"  '{q}': {len(res)} videos, {mine} from tracked channels")
        for i in res:
            if i["snippet"]["channelId"] not in tracked:
                hits[i["snippet"]["channelId"]] += 1

    if not hits:
        print(f"Nothing new: {total_results} videos returned, {own} were your tracked channels.")
        send_telegram("🔎 <b>Discovery</b>: no new channels found this week.\nSearched: "
                      + esc(", ".join(queries)) + "\nTip: add more phrases to settings.discover_queries in channels.json.")
        return

    items = yt_get("channels", part="snippet,statistics",
                   id=",".join(c for c, _ in hits.most_common(50))).get("items", [])
    ranked = sorted((i for i in items if int(i["statistics"].get("subscriberCount") or 0) >= MIN_SUBS),
                    key=lambda i: (-hits[i["id"]], -int(i["statistics"].get("subscriberCount") or 0)))[:8]
    print(f"{len(hits)} new channels found, {len(ranked)} with >= {MIN_SUBS} subs.")
    if not ranked:
        return
    lines = [f"• <b>{esc(i['snippet']['title'])}</b> {esc(i['snippet'].get('customUrl', ''))} "
             f"({int(i['statistics'].get('subscriberCount') or 0):,} subs, {hits[i['id']]} hits)\n"
             f"  https://youtube.com/channel/{i['id']}" for i in ranked]
    send_telegram("🔎 <b>Channel suggestions</b> (searched: " + esc(", ".join(queries)) + ")\n\n"
                  + "\n".join(lines)
                  + "\n\nTo track one, add its name or <code>\"handle\"</code> to channels.json.")


if __name__ == "__main__":
    main()