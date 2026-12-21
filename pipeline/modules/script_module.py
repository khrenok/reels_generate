#!/usr/bin/env python3
"""Модуль 1: генерация сценария (обёртка над generate_episode.py).

Движок: generate_episode.py — Ollama + story_bible.json, pydantic-схемы,
валидатор имён/бюджета слов, season_plan.json, continuity-дайджест в bible.
Модуль лишь активирует его по кнопке в пульте и следит за артефактом.
"""

from __future__ import annotations

import sys
from pathlib import Path

from ..config import ModuleContext, next_episode_number
from .base import BaseModule, ModuleResult, ModuleStatus, find_spec_ok


class ScriptModule(BaseModule):
    id = "script"
    title = "Сценарий"
    kind = "module"
    order = 10
    engine = "generate_episode.py"
    description = ("Сценарий эпизода через Ollama по story_bible.json: сцены, "
                   "реплики, валидатор бюджета слов и continuity-память сериала.")

    def availability(self) -> tuple[bool, str]:
        if not find_spec_ok("ollama"):
            return False, "нет пакета ollama: pip install ollama"
        if not (self.cfg.root() / self.engine).exists():
            return False, f"нет {self.engine} в корне проекта"
        return True, ""

    def run(self, ctx: ModuleContext, episodes: int = 1,
            model: str | None = None, plan_season: int | None = None) -> ModuleResult:
        args = ["--episodes", str(int(episodes))]
        if plan_season:
            args += ["--plan-season", str(int(plan_season))]

        # модель контура: явный аргумент -> models.script (пульт) -> paths.model
        chosen = str(model or "").strip() or self.cfg.llm_model("script")
        if chosen:
            args += ["--model", chosen]
        # детальный лог вызова: что и с какими параметрами уходит в движок
        self._log(f"вызов движка: {self.engine} " +
                  " ".join(args) +
                  f" (python: {sys.executable})")
        self._decision(f"модель сценария: {chosen}"
                       + ("" if self.is_mock() else " (Ollama, structured output)"))

        code = self._run_py(
            ctx, self.engine, args,
            mock_lines=[
                "[mock] генерирую эпизод по story_bible...",
                f"[mock] модель сценария: {chosen}",
                "[mock] валидатор: проблем нет",
                "[mock] story_bible обновлён",
            ],
        )
        if code != 0:
            return ModuleResult(False, ModuleStatus.ERROR,
                                f"generate_episode.py завершился с кодом {code}")

        # движок пишет следующий номер по памяти сериала: сверяем с ожиданием
        found = self._locate_new_episode(ctx)
        if self.is_mock():
            found = self._mock_episode(ctx)

        if found is None:
            return ModuleResult(
                False, ModuleStatus.ERROR,
                "движок отработал, но файл эпизода не найден в episodes/",
            )
        ctx.episode_path = found
        ctx.episode_number = _episode_number_of(found)
        self._log(f"сценарий готов: {found.name}")
        return ModuleResult(True, ModuleStatus.DONE, "сценарий сгенерирован",
                            artifacts={"episode": str(found)})

    # --- внутреннее ---

    def _locate_new_episode(self, ctx: ModuleContext) -> Path | None:
        """Файл эпизода после прогона: ожидаемый номер, иначе самый свежий."""
        expected = ctx.root / "episodes" / f"ep{ctx.episode_number:03d}.json"
        if expected.exists():
            return expected
        eps = sorted((ctx.root / "episodes").glob("ep*.json"))
        return eps[-1] if eps else None

    def _mock_episode(self, ctx: ModuleContext) -> Path:
        """В мок-режиме рисуем правдоподобный epNNN.json, чтобы цепь поехала."""
        ep_path = ctx.episode_path
        if not ep_path.exists():
            number = ctx.episode_number or next_episode_number(ctx.bible_path)
            scene = {
                "scene_number": 1,
                "location": "мастерская, у зеркала",
                "time_of_day": "вечер",
                "characters": ["Вера"],
                "layout": {},
                "action": "Вера протирает зеркало и видит движение отражения.",
                "dialogue": [
                    {
                        "character": "Вера",
                        "line": "Я три недели реставрировала это зеркало, "
                                "и вчера в нём не было этой трещины.",
                        "emotion": "тревожно",
                    }
                ],
                "visual_prompt": "a woman in a workshop at dusk near an antique mirror, "
                                 "cinematic, 9:16 vertical",
                "shot_notes": "средний план, статичная камера",
            }
            ep = {
                "episode_number": number,
                "title": "Трещина изнутри (mock)",
                "hook": "трещина появляется изнутри зеркала",
                "scenes": [scene],
                "cliffhanger": "отражение поворачивается первым",
                "recap_text": "Вера находит трещину, которой не было",
            }
            ep_path.parent.mkdir(parents=True, exist_ok=True)
            ep_path.write_text(
                __import__("json").dumps(ep, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        return ep_path


def _episode_number_of(path: Path) -> int:
    digits = "".join(ch for ch in path.stem if ch.isdigit())
    return int(digits) if digits else 0
