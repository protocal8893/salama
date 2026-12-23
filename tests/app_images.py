"""Test app for app.images() (tests/test_app.py images_tests). Makes its own small images."""
import shutil
import struct
import sys
import zlib
from pathlib import Path

from salama import Salama, salama_core

HERE = Path(__file__).resolve().parent
ROOT = HERE / "_images_tmp"


def png(width: int, height: int, rgba: bool = False, color=(200, 80, 40)) -> bytes:
    """A plain PNG (one color, alpha 128 when rgba) without any image library."""
    px = bytes(color) + (b"\x80" if rgba else b"")
    raw = b"".join(b"\x00" + px * width for _ in range(height))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6 if rgba else 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b"")


def noise_png(width: int, height: int) -> bytes:
    """An opaque PNG with smooth gradients and noise: compresses like a photo, not like a drawing."""
    import random

    rnd = random.Random(1)
    rows = []
    for y in range(height):
        row = bytearray()
        for x in range(width):
            row += bytes(((x + rnd.randrange(40)) % 256, (y + rnd.randrange(40)) % 256, (x + y + rnd.randrange(40)) % 256))
        rows.append(b"\x00" + bytes(row))
    raw = b"".join(rows)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b"")


def with_orientation(jpeg: bytes, orientation: int) -> bytes:
    """Insert an EXIF block with this orientation after the JPEG start marker."""
    ifd = struct.pack(">HHHIHH", 1, 0x0112, 3, 1, orientation, 0) + struct.pack(">I", 0)
    tiff = b"MM\x00\x2a" + struct.pack(">I", 8) + ifd
    app1 = b"Exif\x00\x00" + tiff
    return jpeg[:2] + b"\xff\xe1" + struct.pack(">H", len(app1) + 2) + app1 + jpeg[2:]


def make_files() -> None:
    shutil.rmtree(ROOT, ignore_errors=True)
    (ROOT / "img" / "sub").mkdir(parents=True)
    (ROOT / "img" / "photo.png").write_bytes(png(1000, 600))
    (ROOT / "img" / "noise.png").write_bytes(noise_png(512, 512))
    (ROOT / "img" / "alpha.png").write_bytes(png(300, 200, rgba=True))
    jpeg, _ = salama_core.image_transform(png(400, 200), None, "jpeg", 40_000_000)
    (ROOT / "img" / "photo.jpg").write_bytes(bytes(jpeg))
    (ROOT / "img" / "rotated.jpg").write_bytes(with_orientation(bytes(jpeg), 6))  # 400x200 shown as 200x400
    (ROOT / "img" / "sub" / "small.png").write_bytes(png(50, 30))
    (ROOT / "img" / "bomb.png").write_bytes(png(3000, 3000))  # 9 MP, over max_pixels below
    (ROOT / "img" / "huge.png").write_bytes(b"\x89PNG" + bytes(1_200_000))  # over max_source_mb
    (ROOT / "img" / "fake.jpg").write_bytes(b"this is not an image")
    (ROOT / "img" / ".hidden.png").write_bytes(png(10, 10))
    (ROOT / "secret.png").write_bytes(png(10, 10))  # outside the image folder


make_files()
app = Salama()
app.images("/img", directory=str(ROOT / "img"), sources=["localhost"], cache_dir=str(ROOT / "cache"),
           max_pixels=4_000_000, max_source_mb=1)


@app.get("/stats")
def stats() -> list:
    from salama import images

    return images.stats()


if __name__ == "__main__":
    app.run("127.0.0.1", int(sys.argv[1]), threads=4)
