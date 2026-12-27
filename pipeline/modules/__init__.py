#!/usr/bin/env python3
"""Реестр модулей пайплайна.

Порядок цепи (order): режиссёр (0) -> сценарий (10) -> реплики (20) ->
звук (30) -> картинки (40) -> видео (50) -> монтажёр (60).
Агенты тоже лежат в реестре (kind="agent") — пульт показывает их карточками
рядом с модулями, а «Тест» на агенте запускает его логику в одиночном прогоне.
"""

from __future__ import annotations

from ..config import PipelineConfig
from ..events import EventBus
from .audio_module import AudioModule
from .base import BaseModule
from .dialogue_module import DialogueModule
from .image_module import ImageModule
from .script_module import ScriptModule
from .video_module import VideoModule

MODULE_CLASSES = [
    ScriptModule,      # 10 сценарий
    DialogueModule,   # 20 реплики
    AudioModule,      # 30 звук
    ImageModule,      # 40 картинки (LoRA)
    VideoModule,      # 50 видео
]

KNOWN_MODULE_IDS = {cls.id for cls in MODULE_CLASSES} | {"director", "editor"}


def build_registry(bus: EventBus, cfg: PipelineConfig) -> dict[str, BaseModule]:
    """Собирает все модули + агентов; единая точка для пульта и раннера."""
    from ..agents.director import DirectorAgent
    from ..agents.editor import EditorAgent

    registry: dict[str, BaseModule] = {}
    for cls in [DirectorAgent, *MODULE_CLASSES, EditorAgent]:
        mod = cls(bus, cfg)
        registry[mod.id] = mod
    return registry


def registry_meta(registry: dict[str, BaseModule]) -> list[dict]:
    """Метаданные всех модулей для /api/state (отсортированы по цепи)."""
    return [m.meta() for m in sorted(registry.values(), key=lambda m: m.order)]
