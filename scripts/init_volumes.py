#!/usr/bin/env python3
"""scripts/init_volumes.py — инициализация docker-стека (фаза 0, ветка feature/orchestrator).

Что делает:
  1. проверяет окружение: docker / docker compose / nvidia-smi (список GPU);
  2. создаёт раскладку volumes/: модели ComfyUI, модели Ollama, shared/
     (workflows, story_bible, голоса, episodes, music, outputs, backups);
  3. копирует starter-файлы из репо (workflows/*.json, story_bible.json или
     шаблон, voices/*.wav) — существующие не перезаписывает (кроме --force);
  4. создаёт .env из .env.example, если его ещё нет;
  5. печатает итоговую раскладку и команды запуска.

Запуск (из корня репо или откуда угодно):
    python scripts/init_volumes.py [--force] [--root PATH]

Красная линия: скрипт ничего не удаляет и не правит существующие файлы
репозитория — только создаёт недостающее (перезапись копий в volumes/
только по явному --force).
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Windows-ферма: консоль/пайп в ANSI-кодировке — переводим потоки в UTF-8
# (тот же паттерн, что в движках, чтобы печать не роняла скрипт).
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

# Раскладка томов внутри volumes/
COMFY_DIRS = [
    "comfyui/models/diffusion_models",
    "comfyui/models/loras",
    "comfyui/models/vae",
    "comfyui/models/text_encoders",
    "comfyui/models/clip_vision",
    "comfyui/models/upscale_models",
    "comfyui/models/controlnet",
    "comfyui/output",
    "comfyui/user",
    "ollama",
]
SHARED_DIRS = [
    "shared/workflows",
    "shared/voices",
    "shared/episodes",
    "shared/backups",
    "shared/music",
    "shared/outputs",
]


def run(cmd: list[str]) -> tuple[int, str] | None:
    """Безопасный запуск внешней утилиты: (код, вывод) или None, если её нет."""
    exe = shutil.which(cmd[0])
    if exe is None:
        return None
    try:
        p = subprocess.run([exe, *cmd[1:]], capture_output=True, text=True,
                           timeout=60)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as e:
        return None, f"не удалось запустить {cmd[0]}: {e}"


def check_docker() -> None:
    print("\n--- Окружение -----------------------------------------------------")
    v = run(["docker", "--version"])
    if v is None:
        print("!! docker не найден в PATH — установите Docker Desktop / Engine")
    else:
        print(f"docker: {v[1].strip().splitlines()[0]}")
        c = run(["docker", "compose", "version"])
        print(f"compose: {(c[1] if c else 'не проверен').strip().splitlines()[0]}"
              if c else "!! docker compose plugin не найден")


def check_gpus() -> list[str]:
    gpus: list[str] = []
    r = run(["nvidia-smi", "--query-gpu=index,name,memory.total",
             "--format=csv,noheader"])
    if r and r[0] == 0:
        gpus = [line.strip() for line in r[1].splitlines() if line.strip()]
    if gpus:
        print(f"GPU ({len(gpus)}):")
        for g in gpus:
            print(f"  {g}")
        if len(gpus) > 1:
            print(f"  подсказка: GPU_COUNT={len(gpus)} в .env (фаза 1: worker-gpu-N)")
    else:
        print("GPU: nvidia-smi не найден/пусто — контейнеры будут CPU "
              "(для ComfyUI/Ollama это медленно; GPU-блоки см. docker-compose.yml)")
    return gpus


def ensure_dirs(base: Path) -> list[Path]:
    made: list[Path] = []
    for rel in COMFY_DIRS + SHARED_DIRS:
        p = base / rel
        if not p.exists():
            p.mkdir(parents=True, exist_ok=True)
            made.append(p)
    return made


def copy_file(src: Path, dst: Path, force: bool) -> str:
    """Копирует файл, если источника нет/цель существует — возвращает статус."""
    if not src.exists():
        return "нет источника"
    if dst.exists() and not force:
        return "уже есть"
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    return "скопирован"


def read_env_model(env_path: Path) -> str:
    """OLLAMA_LLM_MODEL из .env (если уже создан)."""
    try:
        text = env_path.read_text(encoding="utf-8")
        m = re.search(r"^OLLAMA_LLM_MODEL=(\S+)", text, flags=re.M)
        if m:
            return m.group(1)
    except Exception:
        pass
    return "t-tech/T-pro-it-2.1:q4_K_M"


def main() -> int:
    ap = argparse.ArgumentParser(description="инициализация docker-стека фазы 0")
    ap.add_argument("--root", default=str(ROOT), help="корень репо (по умолчанию — рядом со scripts/)")
    ap.add_argument("--force", action="store_true",
                    help="перезаписывать существующие копии в volumes/")
    args = ap.parse_args()
    root = Path(args.root).resolve()
    volumes = root / "volumes"

    print(f"Инициализация docker-стека: root={root}")

    check_docker()
    check_gpus()

    # --- тома ---
    made = ensure_dirs(volumes)
    print(f"\n--- Том volumes/ (создано папок: {len(made)}) -------------------")
    for rel in COMFY_DIRS + SHARED_DIRS:
        tag = "" if (volumes / rel) in made else "  (уже была)"
        print(f"  volumes/{rel}{tag}")

    # --- starter-файлы ---
    print("\n--- Starter-файлы ------------------------------------------------")
    n_wf = 0
    wf_dir = root / "workflows"
    if wf_dir.is_dir():
        for f in sorted(wf_dir.glob("*.json")):
            status = copy_file(f, volumes / "shared" / "workflows" / f.name,
                               args.force)
            print(f"  workflows/{f.name}: {status}")
            n_wf += 1
    if n_wf == 0:
        print("  workflows/*.json не найдены — экспортируйте API-workflows "
              "из ComfyUI (см. README, раздел «Быстрый старт»)")

    bible_src = (root / "story_bible.json" if (root / "story_bible.json").exists()
                 else root / "story_bible_template.json")
    status = copy_file(bible_src, volumes / "shared" / "story_bible.json",
                       args.force)
    print(f"  {bible_src.name} -> shared/story_bible.json: {status}")

    voices = sorted((root / "voices").glob("*.wav")) \
        if (root / "voices").is_dir() else []
    if voices:
        for f in voices:
            s = copy_file(f, volumes / "shared" / "voices" / f.name, args.force)
            print(f"  voices/{f.name}: {s}")
    else:
        print("  voices/*.wav не найдены (референсы голосов — см. docs/VOICES_GUIDE.md)")

    if not (root / "ru_stress.sqlite").exists():
        print("  ПРЕДУПРЕЖДЕНИЕ: ru_stress.sqlite (~104 МБ) не найден в корне — "
              "озвучка будет на встроенном STRESS_MAP (см. README)")

    # --- .env ---
    print("\n--- .env ---------------------------------------------------------")
    env_path = root / ".env"
    env_example = root / ".env.example"
    if not env_path.exists():
        if env_example.exists():
            shutil.copy2(env_example, env_path)
            print("  .env создан из .env.example — проверьте пути моделей "
                  "(COMFYUI_MODELS_DIR / OLLAMA_MODELS_DIR)")
        else:
            print("  .env.example не найден — .env не создан")
    else:
        print("  .env уже существует — не трогаю")

    # --- что дальше ---
    model = read_env_model(env_path)
    print("\n--- Дальнейшие команды -------------------------------------------")
    print("  python scripts/init_volumes.py            # повторить (идемпотентно)")
    print("  docker compose up -d                    # инфраструктура: comfyui/ollama/redis/postgres")
    print(f"  docker compose exec ollama ollama pull {model}")
    print("  docker compose --profile app up -d       # веб-пульт в контейнере (демо-режим)")
    print("  docker compose logs -f comfyui           # логи ComfyUI (прогрев — минуты)")
    print("\nСуществующий пайплайн (start.ps1 / python generate_*.py) продолжает")
    print("работать как раньше: порты 8188/11434 опубликованы на хост.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
