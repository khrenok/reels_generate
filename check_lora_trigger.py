#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Узнаём trigger-слово обученной LoRA по метаданным .safetensors.

Триггер не «вшит» в веса: это слово, которое стояло в начале КАЖДОЙ подписи
(caption) при обучении. FluxGym (sd-scripts) записывает частоты фрагментов
подписей в метаданные файла — оттуда его и достаём.

Запуск (Python фермы, зависимостей НЕ нужно — только стандартная библиотека):
    python check_lora_trigger.py "C:\\...\\ComfyUI\\models\\loras\\vera.safetensors"
    python check_lora_trigger.py "C:\\...\\ComfyUI\\models\\loras\\*.safetensors"

Если метаданных в файле нет — смотрите captions:
    D:\\fluxgym\\outputs\\<имя>\\dataset\\*.txt
триггер = первое слово каждой подписи (то же поле Trigger word в интерфейсе
FluxGym при создании проекта).
"""
import glob
import json
import struct
import sys
from pathlib import Path

# UTF-8-потоки: не зависеть от ANSI-кодировки консоли фермы (cp1251)
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


# ключи метаданных kohya/sd-scripts, полезные для сверки
INFO_KEYS = ("ss_output_name", "ss_base_model_version", "ss_network_dim",
             "ss_num_train_images", "ss_num_epochs", "ss_learning_rate",
             "ss_epoch", "modelspec.title", "modelspec.trigger_phrase")


def read_metadata(path: Path) -> dict:
    """Читает __metadata__ из заголовка safetensors (без ML-библиотек)."""
    with open(path, "rb") as f:
        raw = f.read(8)
        if len(raw) < 8:
            raise ValueError("файл повреждён или слишком мал")
        n = struct.unpack("<Q", raw)[0]
        if n > 100 * 1024 * 1024:
            raise ValueError("заголовок подозрительно велик")
        header = json.loads(f.read(n).decode("utf-8"))
    return header.get("__metadata__") or {}


def first_word(fragment: str) -> str:
    return next((w for w in fragment.replace(",", " ").split() if w), "")


def likely_triggers(freq: dict) -> list[str]:
    """freq: {фрагмент подписи: счётчик}. Триггер был в каждой подписи,
    поэтому самый частый фрагмент почти всегда начинается с него.
    Берём первые слова топ-фрагментов с максимальным счётчиком."""
    if not freq:
        return []
    top_cnt = max(freq.values())
    cands = []
    for tag, cnt in sorted(freq.items(), key=lambda kv: -kv[1]):
        if cnt < top_cnt and len(cands) >= 1:
            break
        w = first_word(tag)
        if w and w.lower() not in [c.lower() for c in cands]:
            cands.append(w)
        if len(cands) >= 3:
            break
    return cands


def inspect(path: Path):
    print(f"\n=== {path.name}  ({path.stat().st_size / 1e6:.0f} МБ) ===")
    try:
        meta = read_metadata(path)
    except Exception as e:
        print(f"  не удалось прочитать метаданные: {e}")
        return
    if not meta:
        print("  __metadata__ пуст — метаданных обучения в файле нет.")
        print("  Откройте captions: fluxgym\\outputs\\<имя>\\dataset\\*.txt —")
        print("  триггер это первое слово каждой подписи.")
        return

    for key in INFO_KEYS:
        if key in meta and str(meta[key]).strip():
            print(f"  {key}: {meta[key]}")

    tf = meta.get("ss_tag_frequency")
    if not tf:
        print("  ss_tag_frequency отсутствует — по метаданным триггер не определить.")
        print("  Смотрите captions в fluxgym\\outputs\\<имя>\\dataset\\*.txt")
        return
    try:
        freq_all = json.loads(tf)
    except json.JSONDecodeError:
        print("  ss_tag_frequency не распарсился — смотрите captions")
        return

    for ds, freq in freq_all.items():  # обычно датасет один
        print(f"  датасет «{ds}» — топ фрагментов подписей:")
        for tag, cnt in sorted(freq.items(), key=lambda kv: -kv[1])[:10]:
            print(f"    {cnt:5d}  {str(tag).strip()}")
        cands = likely_triggers(freq)
        if cands:
            print(f"  >>> вероятный trigger_en: {' / '.join(cands)}")


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    files = []
    for pattern in sys.argv[1:]:
        hit = glob.glob(pattern)
        files.extend(hit if hit else [pattern])
    if not files:
        print("не найдено ни одного файла по указанным путям")
        sys.exit(1)
    for s in files:
        p = Path(s)
        if p.is_file() and p.suffix.lower() == ".safetensors":
            inspect(p)
        else:
            print(f"\nпропускаю {s}: не .safetensors или файл не существует")


if __name__ == "__main__":
    main()
