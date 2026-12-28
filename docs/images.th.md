# รูปภาพที่โหลดเร็วได้เอง

เว็บส่วนใหญ่ช้าเพราะรูปภาพ: ไฟล์ใหญ่เกินกว่าที่จอต้องใช้ เป็น format เก่า และโหลดพร้อมกันหมด
ถ้าแก้เองต้องย่อรูปทุกรูปหลายขนาด แปลง format เขียน `srcset` กับ `sizes` และจำใส่ lazy loading
salama ทำทั้งหมดนี้ให้

## ฝั่ง server: บรรทัดเดียว

```python
from salama import Salama

app = Salama()
app.images("/img", directory="images")                 # ไฟล์ในโฟลเดอร์ ./images
app.images("/img", sources=["s4.anilist.co"])          # หรือรูปจากเว็บอื่น (เฉพาะ host ที่อนุญาต)
app.images("/img", directory="images", sources=["cdn.example.com"])  # ใช้ทั้งสองแบบ
```

- `/img/poster.jpg?w=300` คือ `images/poster.jpg` ที่ย่อเป็นกว้าง 384 px
- `/img/cdn.example.com/a/b.jpg?w=300` คือ `https://cdn.example.com/a/b.jpg` ดึงมาครั้งเดียวแล้วเก็บไว้บนดิสก์

## ฝั่งหน้าเว็บ: บรรทัดเดียว

template ใน Python:

```python
from salama import img_tag
img_tag("poster.jpg", "โปสเตอร์", width=180, height=270)
img_tag(hero_url, "แบนเนอร์", width=1200, height=400, priority=True)   # รูปใหญ่บนสุดของหน้า
```

JavaScript ธรรมดา (`app.images` เสิร์ฟ helper ไว้ที่ `/_salama/img.js`):

```html
<script src="/_salama/img.js"></script>
<script>
  card.innerHTML = salamaImg(anime.poster_url, { width: 180, height: 270, alt: anime.title });
</script>
```

ทั้งสองแบบสร้าง `<img>` ที่มี:

- `srcset` และ `sizes` (รองรับจอ 1x และ 2x)
- `width` และ `height` หน้าเว็บจึงไม่กระตุกตอนรูปโหลดเสร็จ
- `loading="lazy"` และ `decoding="async"` หรือ `fetchpriority="high"` ถ้าใส่ `priority`

## สิ่งที่ server ทำให้

| | |
|---|---|
| ขนาด | ปัด `?w=` ขึ้นเป็น 32, 64, 128, 256, 384, 512, 768, 1024, 1536 หรือ 2048 การสุ่มความกว้างจึงทำให้ cache เต็มไม่ได้ ไม่ขยายรูปให้ใหญ่กว่าต้นฉบับ ถ้าไม่ใส่ `w` กว้างไม่เกิน 2048 |
| format | เลือกตาม header `Accept` ของ browser: AVIF ก่อน รองลงมาคือ WebP แล้วจึงเป็น JPEG หรือ PNG สำหรับรูปโปร่งใส ส่งพร้อม `Vary: Accept` PNG ที่ไม่โปร่งใสและบีบอัดได้แบบภาพถ่าย (เป็น JPEG แล้วเล็กกว่าครึ่ง) ส่งเป็น JPEG ส่วนภาพวาดเส้นและภาพหน้าจอยังเป็น PNG และใส่ `Content-Disposition` ที่มีนามสกุลจริง เวลากด "บันทึกรูปภาพ" จึงได้ไฟล์ `poster.avif` ไม่ใช่ไฟล์ AVIF ที่ชื่อ `poster.jpg` |
| AVIF | ใช้เวลาราว 1 วินาทีต่อโปสเตอร์ คำขอแรกจึงได้ WebP แล้ว server ทำ AVIF เบื้องหลัง คำตอบ WebP นั้นตั้ง `max-age=60` browser จึงขอใหม่ทีหลังและได้ AVIF |
| คุณภาพ | ตั้งไว้แล้วให้เหมาะกับรูปถ่ายและภาพวาด: AVIF 62, WebP 75, JPEG 78 |
| ทำความสะอาด | หมุนรูปตาม EXIF และตัด metadata ออก ถ้าผลลัพธ์ไม่เล็กกว่าเดิมและไม่ต้องย่อ ส่งต้นฉบับแทน GIF ส่งตามเดิมเพื่อเก็บภาพเคลื่อนไหวไว้ |
| cache | เก็บใน memory (`memory_mb` ลบรูปที่ไม่ได้ใช้นานที่สุดก่อน) และบนดิสก์ (`cache_dir`) ถ้ามีหลายคำขอขอรูปเดียวกันที่ยังไม่มีพร้อมกัน แปลงเพียงครั้งเดียว |
| HTTP | ส่ง `ETag` แบบ strong และตอบ `304` ถ้าใส่ `?v=<เวอร์ชัน>` ใน URL จะได้ `Cache-Control: public, max-age=31536000, immutable` ถ้าไม่ใส่ cache ไว้ 1 วันพร้อม `stale-while-revalidate` |
| โหลดของ server | การแปลงรูปใช้เธรดจำนวนจำกัด (ครึ่งหนึ่งของ CPU ส่วน AVIF ใช้หนึ่งในสี่) เธรดที่รับคำขอจึงยังตอบได้ตามปกติ |

## ความปลอดภัย

- **path:** รับเฉพาะชื่อไฟล์ธรรมดา ไม่รับ `..` ไฟล์ซ่อน backslash หรือชื่อไดรฟ์ และไม่ให้ออกนอก `directory` (รวมถึงผ่าน symbolic link)
- **รูปจากเว็บอื่น:** ดึงเฉพาะจาก host ใน `sources` ผ่าน https port 443 เท่านั้น
  - รับเฉพาะ IP สาธารณะ ตรวจก่อนเชื่อมต่อ และเชื่อมต่อไปยัง IP ที่ตรวจแล้ว
  - ไม่ตาม redirect
  - รับเฉพาะ content type `image/*`
  - ดาวน์โหลดได้ไม่เกิน `max_source_mb` และไม่เกิน 10 วินาที
- **รูปใหญ่หรือไฟล์เสีย:**
  - รูปเกิน `max_pixels` (ค่าเริ่มต้น 40 ล้านพิกเซล) หรือ `max_source_mb` (ค่าเริ่มต้น 20) ได้ `413`
  - ไฟล์เสียได้ `422`
  - ตัวถอดรหัสรูปจำกัด memory ไว้ ไฟล์เล็กที่อ้างว่าเป็นรูปขนาดมหึมาจึงใช้ memory จนหมดไม่ได้

## ใช้จาก Python ได้ด้วย

```python
from salama import images
data, content_type = images.transform(upload_bytes, width=800, format="webp")  # "avif", "webp", "jpeg", "auto"
images.stats()   # จำนวน hit, hit จากดิสก์, จำนวนที่แปลง, error และ memory ที่ใช้
```

## ผลวัดบนเว็บอนิเมะทดสอบ

หน้าแรก หน้าต่างกว้าง 1024 px มีรูป 39 รูป:

| | ขนาดรวม |
|---|---|
| ก่อน (โปสเตอร์ต้นฉบับจาก AniList) | 7.43 MB |
| หลัง, JPEG/PNG (browser รุ่นเก่า) | 1.55 MB (−79%) |
| หลัง, WebP | 490 KB (−93%) |
| หลัง, AVIF | 380 KB (−95%) |

เวลาที่วัดได้อยู่ใน [README](../README.th.md)
