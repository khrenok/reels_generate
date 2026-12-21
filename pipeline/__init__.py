#!/usr/bin/env python3
"""Модульный каркас пайплайна reels_generate.

Быстрый старт (в корне проекта):
    from pipeline import EventBus, PipelineConfig, PipelineRunner

    bus = EventBus(); cfg = PipelineConfig()
    runner = PipelineRunner(bus, cfg)          # реестр: 5 модулей + 2 агента
    runner.run_pipeline(new_episode=True)      # цепь под управлением режиссёра

См. ARCHITECTURE.md — карта модулей, контракты и протокол событий.
"""

__all__ = ["EventBus", "Event", "PipelineConfig", "ModuleContext",
           "PipelineRunner", "build_registry"]

from .config import PipelineConfig, ModuleContext
from .events import EventBus, Event
from .modules import build_registry
from .runner import PipelineRunner
