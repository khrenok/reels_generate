#!/usr/bin/env bash
# scripts/phase0_ci.sh — Фаза 0: единый CI-скрипт (вызывается .github/workflows/ci.yml).
#
# Часть 1 (одноразовая): если в ветке есть .phase0/trigger.txt — механическое
# применение микро-патчей движков и документации из b64-пар (.phase0/*.b64,
# раннер scripts/phase0_engine_patch.py) к ЧИСТОЙ базе 90b907e (feature/
# montage-editor) и перезапись ветки одним аккуратным коммитом поверх
# коммита, в котором появился ci.yml (workflow-файлы GITHUB_TOKEN'ом не
# создаются — поэтому базой ребилда служит коммит с ci.yml, а не чистая
# база). С текущего типа ветки забирается docker-скаффолд. После ребилда
# trigger.txt исчезает из ветки — контур гаснет и больше не срабатывает.
#
# Часть 2 (всегда): лёгкие зависимости пульта + оба смок-теста (25+80
# проверок, мок-режим — без GPU/Ollama/ComfyUI/TTS). После ребилда часть 1
# завершает прогон сразу (exit 0): тесты гонит СЛЕДУЮЩИЙ запуск — на
# перезаписанной (чистой) ветке.

set -euo pipefail

BASE=90b907ee95082b59737d39e62e7877c7b5b24ea7   # feature/montage-editor: чистая база

if [ -f .phase0/trigger.txt ] && { [ "${GITHUB_EVENT_NAME:-push}" = "push" ] || [ "${GITHUB_EVENT_NAME:-push}" = "workflow_dispatch" ]; }; then
  echo "=== Фаза 0: одноразовый ребилд ветки из чистой базы $BASE ==="
  git config user.name "github-actions[bot]"
  git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
  TIP=$(git rev-parse HEAD)
  C0=$(git log --diff-filter=A --format=%H -- .github/workflows/ci.yml | tail -1)
  echo "TIP=$TIP  C0(коммит с ci.yml)=$C0"
  git fetch origin "$BASE"

  # чистые версии целей патчей из базы -> рабочая копия, затем микро-патчи
  git checkout "$BASE" -- generate_video.py generate_audio.py README.md docs/ARCHITECTURE.md .gitignore
  python3 scripts/phase0_engine_patch.py
  python3 -m py_compile generate_video.py generate_audio.py
  rm -rf __pycache__

  mkdir -p /tmp/p0
  cp generate_video.py generate_audio.py README.md .gitignore /tmp/p0/
  cp docs/ARCHITECTURE.md /tmp/p0/ARCHITECTURE.md
  git reset --hard "$TIP"
  git checkout -B phase0-clean "$C0"
  cp /tmp/p0/generate_video.py /tmp/p0/generate_audio.py /tmp/p0/README.md /tmp/p0/.gitignore .
  cp /tmp/p0/ARCHITECTURE.md docs/ARCHITECTURE.md
  # docker-скаффолд — с текущего типа ветки (запушен поверх C0)
  git checkout "$TIP" -- docker-compose.yml docker-compose.gpu.yml .env.example .dockerignore docker docs/DOCKER.md
  git add -A
  git commit -m "Фаза 0: docker-обёртка (микро-патчи движков + compose + CI + доки)"
  git push --force origin phase0-clean:feature/factory-phase0
  echo "=== Ребилд выполнен: ветка перезаписана одним коммитом поверх C0; тесты — следующим прогоном ==="
  exit 0
fi

echo "=== Фаза 0: зависимости + смок-тесты (мок-режим, без GPU) ==="
sudo apt-get update -qq && sudo apt-get install -y -qq ffmpeg
pip install -r docker/requirements-app.txt 2>/dev/null || pip install fastapi "uvicorn[standard]" httpx pydantic requests pillow ollama
python3 tests/smoke_test.py
python3 tests/editor_smoke_test.py
