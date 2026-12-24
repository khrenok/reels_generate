#!/usr/bin/env python3
"""Фаза 0, раннер: применяет микро-патчи движков из пар .phase0/*.b64.

Пары хранятся в base64 (ASCII-транспорт без искажений), decode -> точные
замены байт в байт. Каждый якорь обязан встречаться в файле ровно один раз;
иначе — ошибка и ветка НЕ перезаписывается.

Запускается из GitHub Actions (см. .github/workflows/phase0-fix-engines.yml):
движки сначала восстанавливаются из чистой базы 90b907e (feature/montage-editor),
затем сюда применяются микро-патчи:
  gv  — generate_video.py читает COMFY_URL из env (адрес сервиса comfyui);
  ga1 — докстринг: офлайн-словарь ru_stress.sqlite (описание поведения);
  ga2 — интеграция OfflineStresser в apply_stress (приоритет 4, защита
        ручных маркеров ударения);
  ga3 — preflight-строка о наличии/отсутствии словаря в логе озвучки;
  ga4 — сводка «офлайн-словарь: помечено N, не найдено M» после прохода реплик;
  readme1/readme2, arch1, gitignore1 — секции Docker в README/ARCHITECTURE и
  .gitignore (.env, docker-data/, ru_stress.sqlite) из того же коммита Фазы 0.
"""
import base64
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent

PAIRS = [
    ("generate_video.py", "gv"),
    ("generate_audio.py", "ga1"),
    ("generate_audio.py", "ga2"),
    ("generate_audio.py", "ga3"),
    ("generate_audio.py", "ga4"),
    ("README.md", "readme1"),
    ("README.md", "readme2"),
    ("docs/ARCHITECTURE.md", "arch1"),
    (".gitignore", "gitignore1"),
]


def read_pair(name: str) -> str:
    b64 = (ROOT / ".phase0" / f"{name}.b64").read_text(encoding="ascii").strip()
    return base64.b64decode(b64).decode("utf-8")


def main() -> int:
    for target, name in PAIRS:
        old = read_pair(f"{name}_old")
        new = read_pair(f"{name}_new")
        p = ROOT / target
        src = p.read_text(encoding="utf-8")
        n = src.count(old)
        if n != 1:
            print(f"FAIL {name}: якорь встречается {n} раз (нужно 1) в {target}")
            return 1
        p.write_text(src.replace(old, new), encoding="utf-8")
        print(f"OK {name}: {len(old)} -> {len(new)} символов в {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
