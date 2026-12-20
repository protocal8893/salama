# NOTICE: internal test data only

## English

- `anime.json` and everything in `.cache/` come from the AniList API (https://anilist.co), or from
  MyAnimeList through the unofficial Jikan API (https://jikan.moe) when `fetch_jikan.py` is used.
  That includes titles, synopses, scores, tags, poster image URLs and trailer links.
  It is used **only for internal testing** of the demo anime site and is **not for public use**.
- Do **not** publish this data or serve it on a public website, and do **not** commit `anime.json`,
  `generated.json` or `.cache/` to a public repository. They are listed in the project `.gitignore`.
- Poster images and trailers belong to their rights holders. The site only links or embeds them
  (YouTube embeds) and does not copy them.
- Fallback videos in `fallback_videos.json` are Blender Studio / Blender Foundation open movies
  (Creative Commons Attribution). Credit "Blender Foundation | studio.blender.org" wherever they are shown.
- Everything in `generated.json` (users, reviews, comments, watch history, watchlists, episode titles,
  view counts) is **synthetic**. Users are made-up people with `example.com` / `example.org` emails.
  Any resemblance to real people is a coincidence.

## ภาษาไทย

- `anime.json` และทุกไฟล์ใน `.cache/` มาจาก AniList API (https://anilist.co)
  หรือจาก MyAnimeList ผ่าน Jikan API (ไม่เป็นทางการ, https://jikan.moe) เมื่อใช้ `fetch_jikan.py`
  รวมถึงชื่อเรื่อง เรื่องย่อ คะแนน แท็ก ลิงก์รูปโปสเตอร์ และลิงก์ตัวอย่าง (trailer)
  ใช้ **เพื่อทดสอบภายในเท่านั้น** สำหรับเว็บอนิเมะทดสอบ **ไม่ใช่สำหรับใช้งานสาธารณะ**
- **ห้าม** เผยแพร่ข้อมูลนี้ หรือเปิดให้บริการบนเว็บไซต์สาธารณะ และ **ห้าม** commit `anime.json`,
  `generated.json` หรือ `.cache/` ขึ้น repository สาธารณะ (ไฟล์เหล่านี้อยู่ใน `.gitignore` แล้ว)
- รูปโปสเตอร์และวิดีโอตัวอย่างเป็นลิขสิทธิ์ของเจ้าของ เว็บเพียงลิงก์หรือฝัง (YouTube embed) ไม่ได้คัดลอกมาเก็บไว้
- วิดีโอสำรองใน `fallback_videos.json` เป็นภาพยนตร์เปิดของ Blender Studio / Blender Foundation
  (Creative Commons Attribution) ต้องให้เครดิต "Blender Foundation | studio.blender.org" ทุกที่ที่แสดง
- ข้อมูลทั้งหมดใน `generated.json` (ผู้ใช้ รีวิว ความคิดเห็น ประวัติการดู รายการที่จะดู ชื่อตอน ยอดวิว)
  เป็น **ข้อมูลสมมติ** ผู้ใช้เป็นบุคคลสมมติ อีเมลเป็น `example.com` / `example.org` เท่านั้น
  หากคล้ายกับบุคคลจริงเป็นเรื่องบังเอิญ
