"""add_channel.py <name | @handle | channel URL | UC-id> [display name]

Appends an entry to channels.json (no API calls). The radar resolves it carefully on its
next run and tells you on Telegram which channel it picked, or lists candidates if unsure.
"""
import json
import re
import sys

q = sys.argv[1].strip()
display = (sys.argv[2].strip() if len(sys.argv) > 2 else "")
entry = {}
m_id = re.search(r"(UC[\w-]{22})", q)
m_h = re.search(r"@([\w.\-]+)", q)
if m_id:
    entry["channel_id"] = m_id.group(1)
    entry["name"] = display or m_id.group(1)
elif m_h:
    entry["handle"] = "@" + m_h.group(1)
    entry["name"] = display or m_h.group(1)
else:
    entry["name"] = display or q

cfg = json.load(open("channels.json", encoding="utf-8"))
chans = cfg.setdefault("channels", [])
dupe = lambda e: any(c["name"].lower() == e["name"].lower()
                     or (e.get("handle") and c.get("handle", "").lower() == e["handle"].lower())
                     or (e.get("channel_id") and c.get("channel_id") == e["channel_id"]) for c in chans)
if dupe(entry):
    print(f"Already tracked: {entry['name']}")
else:
    chans.append(entry)
    json.dump(cfg, open("channels.json", "w", encoding="utf-8"), indent=2, ensure_ascii=False)
    print(f"Added: {entry}")
