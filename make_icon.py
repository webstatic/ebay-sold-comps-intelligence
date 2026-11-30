"""Zero-dependency 512x512 PNG icon generator for ebay-sold-comps-intelligence."""

from __future__ import annotations

import math
import pathlib
import struct
import zlib


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def generate_icon(out_path: pathlib.Path, size: int = 512) -> None:
    rows: list[bytes] = []
    cx, cy = size * 0.5, size * 0.5
    bars = [
        (0.24, 0.68, 0.42, 0.34, False),
        (0.39, 0.64, 0.32, 0.24, True),
        (0.54, 0.58, 0.24, 0.18, True),
        (0.69, 0.52, 0.18, 0.12, True),
    ]
    for y in range(size):
        row = bytearray([0])
        ny = y / size
        for x in range(size):
            nx = x / size
            dx = abs(x - cx) - (size * 0.40)
            dy = abs(y - cy) - (size * 0.40)
            corner_d = math.hypot(max(dx, 0.0), max(dy, 0.0)) + min(max(dx, dy), 0.0) - (size * 0.08)
            if corner_d > 1.0:
                row.extend((0, 0, 0, 0))
                continue
            alpha = 255 if corner_d < -1.0 else int(255 * (1.0 - corner_d) * 0.5)
            r = int(12 + 16 * (1.0 - ny))
            g = int(19 + 24 * (1.0 - ny))
            b = int(32 + 34 * (1.0 - nx * 0.5))
            ring = abs(math.hypot(nx - 0.5, ny - 0.5) - 0.37)
            if ring < 0.008:
                t = 1.0 - ring / 0.008
                r = int(r * (1 - t * 0.5) + 245 * t * 0.5)
                g = int(g * (1 - t * 0.5) + 185 * t * 0.5)
                b = int(b * (1 - t * 0.5) + 66 * t * 0.5)
            if abs(ny - 0.38) < 0.006 and 0.16 <= nx <= 0.84 and int(nx * 40) % 2 == 0:
                r, g, b = 245, 190, 72
            for bx, b_bot, b_top, w_top, is_clean in bars:
                if abs(nx - bx) <= 0.006 and w_top <= ny <= b_bot + 0.05:
                    r, g, b = (52, 211, 153) if is_clean else (245, 158, 11)
                if abs(nx - bx) <= 0.042 and b_top <= ny <= b_bot:
                    r, g, b = (16, 185, 129) if is_clean else (217, 119, 6)
            row.extend((min(255, r), min(255, g), min(255, b), alpha))
        rows.append(bytes(row))

    raw = zlib.compress(b"".join(rows), level=9)
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", raw) + _png_chunk(b"IEND", b"")
    out_path.write_bytes(png)


if __name__ == "__main__":
    target = pathlib.Path(__file__).resolve().parent / "store_icon_512.png"
    generate_icon(target)
    print(f"Wrote {target} ({target.stat().st_size} bytes)")
