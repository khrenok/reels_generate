#!/usr/bin/env python3
"""Точка входа веб-пульта:  python run_webapp.py [--port 8020]

Зависимости только для пульта:  pip install fastapi uvicorn
(тяжёлые пакеты пайплайна не нужны — карточки модулей покажут, чего не хватает).

Режимы:
  * БОЕВОЙ (по умолчанию) — генерация по-настоящему: Ollama-сценарии,
    ComfyUI-кадры, TTS-озвучка. Если settings.json остался с
    pipeline.mock=true (после демо), пульт скажет об этом в шапке —
    выключить можно кнопкой в шапке или флагом --no-mock.
  * ДЕМО (--mock) — движки имитируются, артефакты-заглушки (для знакомства
    с пультом и smoke-тестов).

Режим хранится в settings.json (pipeline.mock) и переживает перезапуски:
--mock включает его, --no-mock выключает; запуск без флагов не трогает.
"""

from __future__ import annotations

import argparse
import sys

import uvicorn

# UTF-8-потоки: логи пульта не зависят от ANSI-кодировки консоли фермы
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


def main():
    p = argparse.ArgumentParser(description="веб-пульт пайплайна reels_generate")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8020)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--mock", action="store_true",
                      help="включить демо-режим (pipeline.mock=true): "
                           "прогон цепи без Ollama/ComfyUI/TTS")
    mode.add_argument("--no-mock", action="store_true",
                      help="выключить демо-режим и запуститься в боевом режиме "
                           "(pipeline.mock=false) — снимает залипший mock "
                           "из settings.json")
    args = p.parse_args()

    if args.mock or args.no_mock:
        from pipeline import PipelineConfig
        cfg = PipelineConfig()
        wanted = args.mock          # --no-mock -> False
        if cfg.mock != wanted:
            cfg.data["pipeline"]["mock"] = wanted
            cfg.save()
        print(("Демо-режим включён (--mock)" if wanted else
               "Боевой режим (--no-mock): демо выключен") +
              " (pipeline.mock=" + ("true" if wanted else "false") + ")")
    else:
        from pipeline import PipelineConfig
        cfg = PipelineConfig()
        if cfg.mock:
            print("ВНИМАНИЕ: включён демо-режим (settings.json: pipeline.mock=true) — "
                  "движки имитируются. Выключить: кнопка в шапке пульта или --no-mock.")

    print(f"Пульт: http://{args.host}:{args.port}")
    uvicorn.run("webapp.server:app", host=args.host, port=args.port)


if __name__ == "__main__":
    main()
