#!/usr/bin/env python3
"""Отрисовка превью-обложки эпизода (9:16) с текстом — для монтажного стола.

Превью — это обложка ролика под вертикальную ленту: базовый кадр сцены
(или тёмный градиент, если кадров ещё нет), затемнение снизу и крупный
заголовок эпизода + подпись-хук. Отрисовка двумя путями:

  * Pillow (основной): честный перенос строк по ширине, скрим-градиент;
  * ffmpeg drawtext (запасной, когда нет PIL): строки нарезаны заранее.

Никаких тяжёлых зависимостей: PIL опционален (image-контур и так просит
pillow), ffmpeg уже обязателен для монтажа.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

W, H = 704, 1280            # стандарт вертикали пайплайна (как кадры Flux)
ACCENT = (242, 181, 68)     # фирменный янтарный дизайн-системы пульта
BG_TOP = (26, 42, 58)       # тёмно-синий градиент заглушки
BG_BOTTOM = (10, 12, 16)

# шрифты с кириллицей: Windows-ферма, Linux, macOS — что найдётся
FONT_CANDIDATES = [
    "C:/Windows/Fonts/arialbd.ttf",
    "C:/Windows/Fonts/segoeuib.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
]


def _find_font(size: int):
    from PIL import ImageFont
    for name in FONT_CANDIDATES:
        p = Path(name)
        if p.exists():
            try:
                return ImageFont.truetype(str(p), size)
            except Exception:
                continue
    return ImageFont.load_default(size) if hasattr(ImageFont, "load_default") \
        else ImageFont.load_default()


def _wrap(draw, text: str, font, max_w: int) -> list[str]:
    """Перенос слов по ширине; длинное слово режется по символам."""
    lines, cur = [], ""
    for word in text.split():
        probe = (cur + " " + word).strip()
        if draw.textlength(probe, font=font) <= max_w or not cur:
            cur = probe
        else:
            lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines or [""]


def _cover_resize(im):
    """Кадр любого размера -> 704x1280 по принципу cover (кроп центра)."""
    from PIL import Image
    src_w, src_h = im.size
    scale = max(W / src_w, H / src_h)
    im = im.resize((max(W, int(src_w * scale + 0.5)), max(H, int(src_h * scale + 0.5))))
    left = (im.width - W) // 2
    top = (im.height - H) // 2
    return im.crop((left, top, left + W, top + H)).convert("RGB")


def render_with_pil(base: Path | None, out: Path, text: str, sub: str,
                    font_size: int) -> bool:
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return False

    if base and base.exists():
        try:
            im = _cover_resize(Image.open(base))
        except Exception:
            im = None
    else:
        im = None
    if im is None:                       # фон-заглушка: тёмный вертикальный градиент
        im = Image.new("RGB", (W, H))
        px = im.load()
        for y in range(H):
            k = y / H
            col = tuple(int(BG_TOP[i] + (BG_BOTTOM[i] - BG_TOP[i]) * k)
                        for i in range(3))
            for x in range(0, W, 4):
                for dx in range(4):
                    if x + dx < W:
                        px[x + dx, y] = col
    draw = ImageDraw.Draw(im, "RGBA")

    # скрим-затемнение нижней трети: текст читается на любом кадре
    scrim_top = int(H * 0.62)
    for y in range(scrim_top, H):
        k = (y - scrim_top) / max(1, H - scrim_top)
        alpha = int(120 * k)
        draw.line([(0, y), (W, y)], fill=(0, 0, 0, alpha))

    title_font = _find_font(int(font_size))
    sub_font = _find_font(max(18, int(font_size * 0.45)))
    max_w = W - 80
    t_lines = _wrap(draw, text, title_font, max_w)[:4]
    s_lines = _wrap(draw, sub, sub_font, max_w)[:2] if sub else []

    line_h = int(font_size * 1.22)
    sub_h = int(font_size * 0.45 * 1.3)
    block_h = len(t_lines) * line_h + (len(s_lines) * sub_h + 18 if s_lines else 0)
    y = H - 90 - block_h
    for ln in t_lines:                   # заголовок: по центру, белый
        w = draw.textlength(ln, font=title_font)
        draw.text(((W - w) / 2, y), ln, font=title_font,
                  fill=(255, 255, 255), stroke_width=2, stroke_fill=(0, 0, 0))
        y += line_h
    if s_lines:                           # хук: янтарная подпись под заголовком
        y += 6
        for ln in s_lines:
            w = draw.textlength(ln, font=sub_font)
            draw.text(((W - w) / 2, y), ln, font=sub_font, fill=ACCENT)
            y += sub_h
    im.save(out, "PNG")
    return True


def render_with_ffmpeg(base: Path | None, out: Path, text: str, sub: str,
                       font_size: int) -> bool:
    """Запасной путь без PIL: drawtext, строки нарезаны по ~20 символов."""
    if not shutil.which("ffmpeg"):
        return False

    def esc_ff(s: str) -> str:
        return (s.replace("\\", "\\\\").replace(":", "\\:")
                .replace("'", "\u2019").replace("%", ""))

    def chunks(s: str, n: int) -> list[str]:
        words, lines, cur = s.split(), [], ""
        for w in words:
            if len(cur) + len(w) + 1 <= n:
                cur = (cur + " " + w).strip()
            else:
                if cur:
                    lines.append(cur)
                cur = w[:n]
        if cur:
            lines.append(cur)
        return lines

    per_line = max(12, int(W * 1.9 / font_size))     # ~ширина строки в символах
    t_lines = chunks(text, per_line)[:4]
    s_lines = chunks(sub, int(per_line * 1.4))[:2] if sub else []
    line_h = int(font_size * 1.25)
    sub_size = max(18, int(font_size * 0.45))
    sub_h = int(sub_size * 1.3)

    inputs, filters = [], []
    if base and base.exists():
        inputs = ["-i", str(base)]
        filters.append(
            f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H}")
    else:
        inputs = ["-f", "lavfi", "-i",
                  f"color=c=0x1a2a3a:s={W}x{H}:d=1"]
    total_h = len(t_lines) * line_h + (len(s_lines) * sub_h + 24 if s_lines else 0)
    y0 = H - 90 - total_h
    for i, ln in enumerate(t_lines):
        filters.append(
            f"drawtext=text='{esc_ff(ln)}':fontsize={font_size}:fontcolor=white:"
            f"borderw=2:bordercolor=black:x=(w-text_w)/2:y={y0 + i * line_h}")
    if s_lines:
        y1 = y0 + len(t_lines) * line_h + 18
        for i, ln in enumerate(s_lines):
            filters.append(
                f"drawtext=text='{esc_ff(ln)}':fontsize={sub_size}:"
                f"fontcolor=0xF2B544:x=(w-text_w)/2:y={y1 + i * sub_h}")
    # затемнение нижней трети, чтобы текст читался
    filters.append(
        f"drawbox=x=0:y={int(H * 0.62)}:w={W}:h={int(H * 0.38)}:color=black@0.45:t=fill")
    cmd = ["ffmpeg", "-y", *inputs, "-vf", ",".join(filters),
           "-frames:v", "1", str(out)]
    try:
        subprocess.run(cmd, check=True, capture_output=True)
        return out.exists()
    except Exception:
        return False


def render_preview(base: Path | None, out: Path, text: str, sub: str = "",
                   font_size: int = 56) -> tuple[bool, str]:
    """Собрать превью. Возвращает (успех, чем отрисовано)."""
    text = str(text or "").strip() or "ТРЕЙЛЕР"
    sub = str(sub or "").strip()
    font_size = int(min(96, max(24, font_size or 56)))
    out.parent.mkdir(parents=True, exist_ok=True)
    if render_with_pil(base, out, text, sub, font_size):
        return True, "PIL"
    if render_with_ffmpeg(base, out, text, sub, font_size):
        return True, "ffmpeg"
    # совсем ничего нет — хотя бы валидный однотонный PNG (заглушка стола)
    try:
        import struct
        import zlib

        def chunk(t: bytes, d: bytes) -> bytes:
            return (struct.pack(">I", len(d)) + t + d +
                    struct.pack(">I", zlib.crc32(t + d) & 0xffffffff))

        raw = b"".join(b"\x00" + bytes(BG_TOP) * W for _ in range(H))
        out.write_bytes(
            b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", W, H, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw))
            + chunk(b"IEND", b""))
        return True, "заглушка (нет PIL и ffmpeg)"
    except Exception:
        return False, "не удалось отрисовать превью"
