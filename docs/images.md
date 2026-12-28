# Images that load fast by themselves

Most pages are slow because of their images: files far bigger than the screen needs, in old
formats, all loaded at once. Fixing that by hand means resizing every picture several times,
converting formats, writing `srcset` and `sizes`, and remembering lazy loading. salama does all
of it for you.

## One line on the server

```python
from salama import Salama

app = Salama()
app.images("/img", directory="images")                 # files in ./images
app.images("/img", sources=["s4.anilist.co"])          # or pictures from another site (allowed hosts only)
app.images("/img", directory="images", sources=["cdn.example.com"])  # both
```

- `/img/poster.jpg?w=300` is `images/poster.jpg`, 384 pixels wide.
- `/img/cdn.example.com/a/b.jpg?w=300` is `https://cdn.example.com/a/b.jpg`. It is fetched once and
  then kept on disk.

## One line in the page

Python templates:

```python
from salama import img_tag
img_tag("poster.jpg", "Poster", width=180, height=270)
img_tag(hero_url, "Banner", width=1200, height=400, priority=True)   # the big image at the top
```

Plain JavaScript (`app.images` serves the helper at `/_salama/img.js`):

```html
<script src="/_salama/img.js"></script>
<script>
  card.innerHTML = salamaImg(anime.poster_url, { width: 180, height: 270, alt: anime.title });
</script>
```

Both write an `<img>` with:

- `srcset` and `sizes` (1x and 2x screens);
- `width` and `height`, so the page does not jump when the image arrives;
- `loading="lazy"` and `decoding="async"`, or `fetchpriority="high"` for `priority`.

## What the server does

| | |
|---|---|
| Size | `?w=` is rounded up to 32, 64, 128, 256, 384, 512, 768, 1024, 1536 or 2048. Random widths cannot fill the cache. Images are never enlarged; without `w`, at most 2048 wide. |
| Format | Picked from the browser's `Accept` header: AVIF, then WebP, then JPEG, or PNG for transparent images. Sent with `Vary: Accept`. An opaque PNG that compresses like a photo (less than half the size as JPEG) is sent as JPEG; drawings and screenshots stay PNG. `Content-Disposition` gives the real extension, so "Save image as" saves `poster.avif`, not an AVIF named `poster.jpg`. |
| AVIF | Takes about 1 s per poster, so the first request gets WebP and the AVIF is made in the background. That WebP answer has `max-age=60`, so the browser asks again later and gets the AVIF. |
| Quality | Chosen once for photos and artwork: AVIF 62, WebP 75, JPEG 78. |
| Clean-up | EXIF rotation is applied and metadata is dropped. If the result is not smaller and nothing needed resizing, the original is sent. GIFs are sent as they are, to keep the animation. |
| Cache | Results are kept in memory (`memory_mb`, least recently used dropped first) and on disk (`cache_dir`). Many requests for the same new variant share one conversion. |
| HTTP | Strong `ETag` and `304`. With `?v=<version>` in the URL: `Cache-Control: public, max-age=31536000, immutable`. Otherwise one day, plus `stale-while-revalidate`. |
| Server load | Conversions run on a few blocking threads (half the CPUs; AVIF a quarter), so request threads keep answering. |

## Safety

- **Paths:** plain file names only. No `..`, no hidden files, no backslashes, no drive letters,
  nothing outside `directory` (symbolic links included).
- **Remote images:** only from hosts listed in `sources`, and only over https on port 443.
  - Only public IP addresses are allowed, checked before connecting; the connection goes to the
    checked address.
  - Redirects are not followed.
  - Only `image/*` content types are accepted.
  - Downloads are limited to `max_source_mb` and 10 seconds.
- **Large or broken input:**
  - Images over `max_pixels` (default 40 MP) or `max_source_mb` (default 20) get `413`.
  - Broken files get `422`.
  - The decoder has memory limits, so a small file that claims a huge size cannot use up memory.

## Also usable from Python

```python
from salama import images
data, content_type = images.transform(upload_bytes, width=800, format="webp")  # "avif", "webp", "jpeg", "auto"
images.stats()   # hits, disk hits, conversions, errors, memory use
```

## Measured on the anime test site

Home page, 1024 px wide window, 39 images:

| | Bytes |
|---|---|
| Before (original AniList posters) | 7.43 MB |
| After, JPEG/PNG (old browsers) | 1.55 MB (−79%) |
| After, WebP | 490 KB (−93%) |
| After, AVIF | 380 KB (−95%) |

See the [Thai README](../README.th.md) for timings.
