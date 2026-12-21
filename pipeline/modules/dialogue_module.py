#!/usr/bin/env python3
"""Модуль 2: генерация реплик (самостоятельный LLM-контур).

Отделяется от модуля сценария осознанно: сценарий даёт структуру сцены
(локация, действие, персонажи), реплики — плотность диалога. Раньше всё
приходило одним вызовом модели и править можно было только вручную.

Два режима:
  polish  — переписать диалоги всех сцен, сохранив структуру (эмоции из
            фиксированного словаря, 15-25 слов на реплику, речь в характере);
  shorten — сократить диалоги под бюджет секунд: режиссёр зовёт этот режим,
            когда озвучка выбилась из лимита 2-3 минут.

Реuses: схемы и промпт-фрагменты импортируются из generate_episode.py,
валидатор имён — как в контуре 1. Файл эпизода перезаписывается, .md
переделывается save_episode() из движка.
"""

from __future__ import annotations

import json

from ..config import ModuleContext
from .base import BaseModule, ModuleResult, ModuleStatus, find_spec_ok

# Фиксированный словарь эмоций (контракт generate_episode.py / VOICES_GUIDE.md)
EMOTIONS = [
    "нейтрально", "спокойно", "тревожно", "взволнованно", "тихо", "громко",
    "иронично", "холодно", "умоляюще", "с надрывом", "радостно",
]
WORDS_PER_SECOND = 1.9          # тот же темп TTS, что в контуре 1


class DialogueModule(BaseModule):
    id = "dialogue"
    title = "Реплики"
    kind = "module"
    order = 20
    engine = "generate_episode.py (импорт схем)"
    description = ("Перегенерация диалогов сцена-за-сценой: эмоции из "
                   "фиксированного словаря, 15-25 слов на реплику, речь в "
                   "характере персонажей bible. Режим shorten — сжатие под лимит.")

    def availability(self) -> tuple[bool, str]:
        if not find_spec_ok("ollama"):
            return False, "нет пакета ollama: pip install ollama"
        if not (self.cfg.root() / "generate_episode.py").exists():
            return False, "нет generate_episode.py в корне проекта"
        return True, ""

    # ------------------------------------------------------------------ run

    def run(self, ctx: ModuleContext, mode: str = "polish",
            model: str | None = None, target_seconds: float | None = None,
            scenes: list[int] | None = None) -> ModuleResult:
        if mode not in ("polish", "shorten"):
            return ModuleResult(False, ModuleStatus.ERROR,
                                f"неизвестный режим: {mode} (polish|shorten)")
        if not ctx.episode_path.exists():
            return ModuleResult(False, ModuleStatus.ERROR,
                                f"нет файла эпизода: {ctx.episode_path.name}")

        # модель контура резолвится ДО мока: решение «какой моделью будем
        # править» видно в консоли и в демо-режиме (в моке контур не зовёт LLM)
        model = str(model or "").strip() or self.cfg.llm_model("dialogue")
        n_scenes = len([s for s in ctx.episode_data()["scenes"]
                        if not scenes or s["scene_number"] in scenes]) \
            if ctx.episode_path.exists() else 0
        self._decision(f"модель реплик: {model} ({n_scenes} сцен на контур)")

        if self.is_mock():
            return self._mock(ctx, mode)

        # тяжёлые импорты — только в рантайме (пульт грузится без ollama)
        from generate_episode import (Episode, save_episode, WORDS_PER_EPISODE_MAX)
        from pydantic import BaseModel

        class SceneDialogue(BaseModel):
            dialogue: list  # list[DialogueLine] из generate_episode

        ep_dict = ctx.episode_data()
        bible = json.loads(ctx.bible_path.read_text(encoding="utf-8"))

        # бюджет слов на эпизод в режиме shorten
        budget_words = None
        if mode == "shorten":
            target = float(target_seconds or self.cfg.pipeline.get("max_episode_seconds", 190))
            budget_words = max(80, int((target - 20) * WORDS_PER_SECOND))
            self._decision(f"режим shorten: цель {target:.0f} c -> бюджет ~{budget_words} слов")

        total_rewritten = 0
        for s in ep_dict["scenes"]:
            if scenes and s["scene_number"] not in scenes:
                continue
            new_dialogue, note = self._regen_scene(
                ctx, s, ep_dict, bible, model, SceneDialogue, mode, budget_words)
            if new_dialogue is None:
                self._log(f"сцена {s['scene_number']}: {note}")
                continue
            s["dialogue"] = new_dialogue
            total_rewritten += 1
            self._log(f"сцена {s['scene_number']}: реплики обновлены "
                      f"({len(new_dialogue)} шт., {note})")

        if total_rewritten == 0:
            return ModuleResult(False, ModuleStatus.ERROR,
                                "ни одна сцена не переписана (см. лог)")

        # перезапись эпизода + .md через валидатор движка
        ep = Episode.model_validate(ep_dict)
        save_episode(ep)
        wc = sum(len(d.line.split()) for s2 in ep.scenes for d in s2.dialogue)
        self._log(f"итог: {wc} слов (~{wc / WORDS_PER_SECOND:.0f} c озвучки), "
                  f"предел {WORDS_PER_EPISODE_MAX}")
        return ModuleResult(True, ModuleStatus.DONE,
                            f"реплики переписаны: сцен {total_rewritten}, слов {wc}",
                            artifacts={"episode": str(ctx.episode_path)})

    # ------------------------------------------------------------ сцена

    def _regen_scene(self, ctx, scene, ep_dict, bible, model, schema, mode, budget_words):
        """Один вызов LLM на сцену + ретрай с обратной связью при провале валидатора."""
        from generate_episode import bible_context, chat_structured

        scene_budget = None
        if budget_words:
            n_scenes = max(1, len(ep_dict["scenes"]))
            scene_budget = max(12, budget_words // n_scenes)
        sys_prompt = self._system_prompt(mode, scene_budget)
        user_prompt = self._user_prompt(scene, bible, bible_context(bible), mode)
        # детальный лог вызова LLM: модель, режим, размеры промптов — видно
        # в консоли пульта, что именно вызывается и с чем
        self._log(f"сцена {scene['scene_number']}: LLM-вызов {model} "
                  f"(mode={mode}, system {len(sys_prompt)} симв., "
                  f"user {len(user_prompt)} симв., temperature=0.85, "
                  f"schema={schema.__name__})")
        feedback = ""
        for attempt in (1, 2):
            try:
                sd = chat_structured(model, sys_prompt,
                                     user_prompt + (f"\n\nОТКЛОНЕНО ВАЛИДАТОРОМ:\n{feedback}" if feedback else ""),
                                     schema, temperature=0.85)
            except Exception as e:
                return None, f"модель не ответила ({e})"
            problems = self._validate(sd.dialogue, scene, bible)
            if not problems:
                if attempt > 1:
                    self._log(f"сцена {scene['scene_number']}: со второй "
                              f"попытки валидация прошла")
                return [d.model_dump() for d in sd.dialogue], "валидация ок"
            feedback = "; ".join(problems)
            self._log(f"сцена {scene['scene_number']}: валидатор вернул "
                      f"реплики на доработку ({attempt}/2): {feedback[:100]}")
        return None, f"провалидировать не удалось ({feedback[:120]})"

    def _system_prompt(self, mode: str, scene_budget: int | None) -> str:
        base = (
            "Ты — диалогист мистического сериала для вертикальных коротких форматов. "
            "Пиши на русском.\n"
            "- Каждая реплика: 15-25 слов (1-3 предложения), ЗАКОНЧЕННАЯ мысль с "
            "подтекстом: утверждение плюс деталь, упрёк, причина или вопрос.\n"
            f"- Поле emotion — ОДНО значение строго из списка: {', '.join(EMOTIONS)}.\n"
            "- Говорящий — только из персонажей ЭТОЙ сцены, никаких новых имён.\n"
            "- Речь строго в характере персонажей (см. стиль речи в библии).\n"
            "- В 4-8 реплик на сцену, настоящий обмен, а не монолог.\n"
        )
        if mode == "shorten":
            base += (
                "- ЗАДАЧА: СЖАТЬ диалог. Убери повторы и «воду», оставь плотные "
                "реплики короче прежних (10-16 слов), смысл сцены сохрани.\n"
                + (f"- Бюджет слов на ВСЮ сцену: ~{scene_budget}." if scene_budget else "")
            )
        return base

    def _user_prompt(self, scene, bible, bible_ctx: str, mode: str) -> str:
        chars = ", ".join(scene.get("characters", []))
        cur = "\n".join(f"- {d['character']}: {d['line']}" for d in scene.get("dialogue", []))
        return (
            f"{bible_ctx}\n\n"
            f"СЦЕНА {scene['scene_number']}: {scene.get('location','')}, {scene.get('time_of_day','')}. "
            f"Персонажи сцены: {chars}.\n"
            f"Действие: {scene.get('action','')}\n"
            f"ТЕКУЩИЕ РЕПЛИКИ:\n{cur or '(пусто)'}\n\n"
            + ("Перепиши реплики плотнее и живее." if mode == "polish" else
               "Сократи: тот же смысл, меньше слов.")
        )

    def _validate(self, dialogue, scene, bible) -> list[str]:
        """Мини-валидатор той же строгости, что контур 1."""
        problems = []
        scene_chars = {c.strip().lower() for c in scene.get("characters", [])}
        if not (1 <= len(dialogue) <= 12):
            problems.append(f"реплик {len(dialogue)} — нужно 4-8")
        for d in dialogue:
            name = d.character.strip().lower()
            if name not in scene_chars:
                problems.append(f"говорит {d.character}, которого нет в персонажах сцены")
            wc = sum(1 for w in d.line.split() if any(ch.isalpha() for ch in w))
            if wc < 10:
                problems.append(f"реплика «{d.line[:30]}…» короче 10 слов ({wc})")
            if (d.emotion or "").strip().lower() not in EMOTIONS:
                problems.append(f"эмоция «{d.emotion}» не из списка")
        return problems

    # ------------------------------------------------------------ мок

    def _mock(self, ctx: ModuleContext, mode: str) -> ModuleResult:
        self._log(f"[mock] перегенерация реплик ({mode}) по сценам...")
        self._log("[mock] сцена 1: 4 реплики, эмоции валидны")
        self._log(f"[mock] эпизод сохранён: {ctx.episode_path.name}")
        return ModuleResult(True, ModuleStatus.DONE, "[mock] реплики обновлены",
                            artifacts={"episode": str(ctx.episode_path)})
