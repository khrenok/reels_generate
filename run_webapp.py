#!/usr/bin/env python3
"""Точка входа веб-пульта:  python run_webapp.py [--port 8020]

Зависимости только для пульта:  pip install fastapi uvicorn
(тяжёлые пакеты пайплайна не нужны — карточки модулей покажут, чего не хватает).
"""

from __future__ import annotations

import argparse

import uvicorn


def main():
    p = argparse.ArgumentParser(description="веб-пульт пайплайна reels_generate")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8020)
    p.add_argument("--mock", action="store_true",
                   help="включить демо-режим (settings.json: pipeline.mock=true): "
                        "прогон цепи без Ollama/ComfyUI/TTS")
    args = p.parse_args()

    if args.mock:
        from pipeline import PipelineConfig
        cfg = PipelineConfig()
        cfg.data["pipeline"]["mock"] = True
        cfg.save()
        print("Демо-режим включён (pipeline.mock=true) — движки имитируются.")

    print(f"Пульт: http://{args.host}:{args.port}")
    uvicorn.run("webapp.server:app", host=args.host, port=args.port)


if __name__ == "__main__":
    main()
