"""Generate synthetic site activity (episodes, users, reviews, comments, history, watchlists).

Reads anime.json + fallback_videos.json and writes generated.json. Deterministic for a given --seed.
All users, reviews and comments are synthetic (made-up names, example.com/example.org emails).

Usage: python generate.py [--seed 42]
"""
import argparse
import bisect
import itertools
import json
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)  # fixed "now" so output is stable

TH_FIRST = ["สมชาย", "สมหญิง", "วิชัย", "อรุณี", "ปรีชา", "มาลี", "ธนพล", "กนกวรรณ", "ณัฐพล", "พิมพ์ชนก",
            "อนุชา", "สุดารัตน์", "กิตติ", "ศิริพร", "ภาคิน", "ชนิดา", "วรวุฒิ", "จิราพร", "ธีรภัทร", "ปิยะนุช"]
TH_LAST = ["ใจดี", "รักเรียน", "มีสุข", "ทองดี", "แสงทอง", "ศรีสุข", "บุญมา", "พรหมมา", "สายสวัสดิ์", "วงศ์ใหญ่",
           "ทดสอบ", "ตัวอย่าง", "ขยันดี", "เจริญผล", "สุขสันต์"]
TH_LATIN = {"สมชาย": "somchai", "สมหญิง": "somying", "วิชัย": "wichai", "อรุณี": "arunee", "ปรีชา": "preecha",
            "มาลี": "malee", "ธนพล": "thanapol", "กนกวรรณ": "kanokwan", "ณัฐพล": "nattapol",
            "พิมพ์ชนก": "pimchanok", "อนุชา": "anucha", "สุดารัตน์": "sudarat", "กิตติ": "kitti",
            "ศิริพร": "siriporn", "ภาคิน": "pakin", "ชนิดา": "chanida", "วรวุฒิ": "worawut", "จิราพร": "jiraporn",
            "ธีรภัทร": "teerapat", "ปิยะนุช": "piyanuch"}
EN_FIRST = ["Alex", "Sam", "Jordan", "Taylor", "Casey", "Riley", "Morgan", "Jamie", "Avery", "Quinn",
            "Robin", "Drew", "Kai", "Skyler", "Rowan", "Emery", "Harper", "Logan", "Reese", "Sage"]
EN_LAST = ["Testwell", "Sample", "Demo", "Placeholder", "Mockford", "Fakesley", "Seedling", "Dummy", "Example",
           "Fixture"]
HANDLES = ["otaku", "anifan", "weeb", "binge", "senpai", "mecha", "shoujo", "isekai", "chibi", "kawaii"]

SUBTITLES_EN = ["The Beginning", "A New Rival", "Into the Storm", "Promises", "The Hidden Path", "Reunion",
                "Broken Wings", "Turning Point", "Festival Night", "The Long Road", "Shadows Rising",
                "First Victory", "Lost and Found", "Crossroads", "The Final Gate", "Echoes", "Training Arc",
                "Showdown", "A Quiet Day", "Farewell", "Awakening", "The Secret", "Unexpected Ally", "Dawn"]

REVIEW_TPL = {
    "en": {
        "high": ["Absolutely loved {t}. One of the best I've watched.", "{t} is a masterpiece, the animation is stunning.",
                 "Couldn't stop watching {t}. Highly recommended!", "Great characters and story in {t}."],
        "mid": ["{t} was decent, a few slow episodes but worth it.", "Pretty good overall. {t} has its moments.",
                "Solid show. Not perfect, but I enjoyed {t}.", "{t} is fine if you like the genre."],
        "low": ["{t} didn't work for me.", "Expected more from {t}. The pacing was off.",
                "Dropped {t} halfway, not my thing.", "Overhyped. {t} was boring for me."],
    },
    "th": {
        "high": ["ชอบ {t} มาก เป็นเรื่องที่ดีที่สุดที่เคยดู", "{t} ภาพสวยมาก เนื้อเรื่องดีสุด ๆ",
                 "ดู {t} รวดเดียวจบ แนะนำเลย!", "ตัวละครใน {t} มีเสน่ห์มาก"],
        "mid": ["{t} ก็โอเค มีบางตอนที่ช้าไปหน่อย", "โดยรวมดี {t} มีช่วงที่สนุกมาก",
                "สนุกพอสมควร {t} ไม่ได้สมบูรณ์แบบแต่ดูเพลิน", "ถ้าชอบแนวนี้ {t} ก็ดูได้"],
        "low": ["{t} ไม่ค่อยถูกใจเท่าไหร่", "คาดหวังกับ {t} ไว้มากกว่านี้ จังหวะเรื่องช้า",
                "ดู {t} ได้ครึ่งเรื่องแล้วเลิก", "เกินจริงไปหน่อย {t} น่าเบื่อสำหรับเรา"],
    },
}
COMMENT_TPL = {
    "en": ["This episode was amazing!", "That ending though...", "Who else is here after the trailer?",
           "The soundtrack in this one!", "Can't wait for the next episode.", "Best episode so far.",
           "I need to rewatch this scene.", "The animation quality went up here.", "Plot twist!!",
           "Kind of a filler episode, but fun.", "Watching this for the third time lol", "Underrated episode."],
    "th": ["ตอนนี้สนุกมาก!", "ตอนจบคือพีคมาก", "ใครมาจากตัวอย่างบ้าง", "เพลงประกอบตอนนี้ดีมาก",
           "รอตอนต่อไปไม่ไหวแล้ว", "ตอนที่ดีที่สุดเลย", "ต้องย้อนดูฉากนี้อีกรอบ", "งานภาพตอนนี้ดีขึ้นเยอะ",
           "หักมุมมาก!!", "ตอนนี้เหมือนตอนพักเบรก แต่ก็สนุกดี", "ดูรอบที่สามแล้ว 555", "ตอนนี้ดีกว่าที่คิด"],
}
REPLY_TPL = {
    "en": ["Agreed!", "Same here.", "Totally, that scene was great.", "Not sure about that.", "Haha yes"],
    "th": ["เห็นด้วย!", "เหมือนกันเลย", "ใช่ ฉากนั้นดีมาก", "ไม่แน่ใจนะ", "555 จริง"],
}


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_minutes(duration):
    """'24 min per ep' -> 24; '1 hr 50 min' -> 110; unknown -> 24."""
    if not duration:
        return 24
    words = duration.replace(".", "").split()
    total = 0
    for i, w in enumerate(words):
        if w.isdigit() and i + 1 < len(words):
            unit = words[i + 1]
            if unit.startswith("hr"):
                total += int(w) * 60
            elif unit.startswith("min"):
                total += int(w)
    return total or 24


class Weighted:
    def __init__(self, items, weights):
        self.items = items
        self.cum = list(itertools.accumulate(weights))

    def pick(self, rng):
        return self.items[bisect.bisect_right(self.cum, rng.random() * self.cum[-1])]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()
    rng = random.Random(args.seed)

    anime = json.loads((HERE / "anime.json").read_text(encoding="utf-8"))
    fallback = json.loads((HERE / "fallback_videos.json").read_text(encoding="utf-8"))
    if not fallback:
        print("fallback_videos.json is empty: run check_trailers.py first", file=sys.stderr)
        return 1
    anime.sort(key=lambda a: a["mal_id"])
    by_id = {a["mal_id"]: a for a in anime}

    # Episodes
    episodes = []
    eps_by_anime = {}
    eid = 1
    for a in anime:
        n = a.get("episodes")
        n = 12 if n is None else max(1, min(int(n), 24))
        if a.get("aired_from"):
            start = datetime.fromisoformat(a["aired_from"]).replace(tzinfo=timezone.utc, hour=15)
        else:
            year = a.get("year") or 2015
            start = datetime(year, 1 + rng.randrange(12), 1 + rng.randrange(28), 15, tzinfo=timezone.utc)
        minutes = parse_minutes(a.get("duration"))
        if a.get("trailer_ok") and a.get("trailer_youtube_id"):
            yt = a["trailer_youtube_id"]
        else:
            yt = fallback[a["mal_id"] % len(fallback)]["youtube_id"]
        base_views = max(1000, (a.get("members") or 10000) // 20)
        eps_by_anime[a["mal_id"]] = []
        for num in range(1, n + 1):
            ep = {
                "id": eid,
                "anime_mal_id": a["mal_id"],
                "number": num,
                "title": f"Episode {num}: {rng.choice(SUBTITLES_EN)}",
                "duration_sec": minutes * 60 + rng.randrange(-30, 31) if minutes >= 5 else minutes * 60,
                "aired_at": iso(start + timedelta(weeks=num - 1)),
                "youtube_id": yt,
                "views": int(base_views * rng.uniform(0.5, 1.5) * (0.97 ** (num - 1))),
            }
            episodes.append(ep)
            eps_by_anime[a["mal_id"]].append(ep)
            eid += 1

    # Users
    users = []
    used_names = set()
    for uid in range(1, 301):
        lang = "th" if rng.random() < 0.55 else "en"
        if lang == "th":
            first, last = rng.choice(TH_FIRST), rng.choice(TH_LAST)
            latin = TH_LATIN[first]
        else:
            first, last = rng.choice(EN_FIRST), rng.choice(EN_LAST)
            latin = first.lower()
        username = f"{latin}_{rng.choice(HANDLES)}{uid:03d}"
        used_names.add(username)
        created = NOW - timedelta(days=rng.randrange(30, 1500), seconds=rng.randrange(86400))
        users.append({
            "id": uid,
            "username": username,
            "display_name": f"{first} {last}",
            "email": f"{username}@{'example.com' if uid % 2 else 'example.org'}",
            "lang": lang,
            "created_at": iso(created),
            "avatar_seed": f"seed-{args.seed}-{uid}",
            "synthetic": True,
        })
    user_created = {u["id"]: datetime.fromisoformat(u["created_at"].replace("Z", "+00:00")) for u in users}

    # Popularity weighting by members
    pick_anime = Weighted([a["mal_id"] for a in anime], [max(a.get("members") or 1, 1) ** 0.8 for a in anime])
    pick_user = Weighted([u["id"] for u in users], [rng.paretovariate(1.5) for _ in users])

    def after(start, rng=rng):
        lo = max(start, user_start)
        span = max(int((NOW - lo).total_seconds()), 3600)
        return lo + timedelta(seconds=rng.randrange(span))

    def title_of(a):
        return a.get("title_english") or a.get("title")

    # Reviews (one per user/anime pair)
    reviews = []
    pairs = set()
    tries = 0
    while len(reviews) < 1500 and tries < 20000:
        tries += 1
        u = users[pick_user.pick(rng) - 1]
        mid = pick_anime.pick(rng)
        if (u["id"], mid) in pairs:
            continue
        pairs.add((u["id"], mid))
        a = by_id[mid]
        base = a.get("score") or 7.0
        rating = int(round(min(10, max(1, rng.gauss(base, 1.4)))))
        band = "high" if rating >= 8 else "mid" if rating >= 5 else "low"
        user_start = user_created[u["id"]]
        first_ep = eps_by_anime[mid][0]
        aired = datetime.fromisoformat(first_ep["aired_at"].replace("Z", "+00:00"))
        reviews.append({
            "id": len(reviews) + 1,
            "user_id": u["id"],
            "anime_mal_id": mid,
            "rating": rating,
            "text": rng.choice(REVIEW_TPL[u["lang"]][band]).format(t=title_of(a)),
            "created_at": iso(after(aired)),
        })

    # Comments on episodes (~20% replies)
    comments = []
    for cid in range(1, 4001):
        u = users[pick_user.pick(rng) - 1]
        user_start = user_created[u["id"]]
        if comments and rng.random() < 0.2:
            parent = comments[rng.randrange(len(comments))]
            ep_id = parent["episode_id"]
            text = rng.choice(REPLY_TPL[u["lang"]])
            base_time = datetime.fromisoformat(parent["created_at"].replace("Z", "+00:00"))
            parent_id = parent["id"]
        else:
            ep = rng.choice(eps_by_anime[pick_anime.pick(rng)])
            ep_id = ep["id"]
            text = rng.choice(COMMENT_TPL[u["lang"]])
            base_time = datetime.fromisoformat(ep["aired_at"].replace("Z", "+00:00"))
            parent_id = None
        comments.append({
            "id": cid,
            "episode_id": ep_id,
            "user_id": u["id"],
            "parent_id": parent_id,
            "text": text,
            "created_at": iso(after(base_time)),
        })

    # Watch history
    watch_history = []
    seen_pairs = set()
    tries = 0
    while len(watch_history) < 6000 and tries < 60000:
        tries += 1
        u = users[pick_user.pick(rng) - 1]
        eps = eps_by_anime[pick_anime.pick(rng)]
        ep = eps[min(int(rng.expovariate(0.25)), len(eps) - 1)]
        if (u["id"], ep["id"]) in seen_pairs:
            continue
        seen_pairs.add((u["id"], ep["id"]))
        user_start = user_created[u["id"]]
        completed = rng.random() < 0.65
        progress = ep["duration_sec"] if completed else rng.randrange(30, max(31, ep["duration_sec"]))
        watch_history.append({
            "id": len(watch_history) + 1,
            "user_id": u["id"],
            "episode_id": ep["id"],
            "progress_sec": progress,
            "completed": completed,
            "watched_at": iso(after(datetime.fromisoformat(ep["aired_at"].replace("Z", "+00:00")))),
        })

    # Watchlists
    watchlists = []
    wl_pairs = set()
    statuses = ["watching", "completed", "plan_to_watch", "dropped"]
    tries = 0
    while len(watchlists) < 2000 and tries < 30000:
        tries += 1
        u = users[pick_user.pick(rng) - 1]
        mid = pick_anime.pick(rng)
        if (u["id"], mid) in wl_pairs:
            continue
        wl_pairs.add((u["id"], mid))
        user_start = user_created[u["id"]]
        watchlists.append({
            "id": len(watchlists) + 1,
            "user_id": u["id"],
            "anime_mal_id": mid,
            "status": rng.choices(statuses, weights=[30, 35, 25, 10])[0],
            "added_at": iso(after(user_start)),
        })

    out = {
        "meta": {"seed": args.seed, "note": "Synthetic test data. Users, reviews and comments are made up.",
                 "generated_for": "internal testing only"},
        "episodes": episodes,
        "users": users,
        "reviews": reviews,
        "comments": comments,
        "watch_history": watch_history,
        "watchlists": watchlists,
    }
    (HERE / "generated.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    counts = {k: len(v) for k, v in out.items() if isinstance(v, list)}
    counts["replies"] = sum(1 for c in comments if c["parent_id"])
    print(json.dumps(counts, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
