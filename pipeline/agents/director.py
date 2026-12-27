#!/usr/bin/env python3
"""Агент-Режиссёр: оркестрация прогона эпизода и решения по хронометражу.

Роль осознанно больше «раннера»:
  * выстраивает порядок активных модулей (кто выключен — пропускает);
  * КОНТРОЛЬ ХРОНОМЕТРАЖА после озвучки: серия длиннее лимита —
      1) просит модуль реплик сжать диалог (режим shorten),
      2) перемеряет тайминги,
      3) если всё ещё длинно — пропускает эпизод (как start.ps1),
         либо продолжает, если включён allow_long;
  * решения публикуются в шину событиями kind="decision" — в пульте они
    подсвечены жёлтым: видно, КТО и ПОЧЕМУ решил продолжить/пропустить.

Режиссёр ничего не рендерит сам — он вызывает модули через оркестратор
(runner.exec_module), чтобы статусы и остановка работали одинаково.
"""

from __future__ import annotations

from ..config import ModuleContext
from ..modules.base import BaseModule, ModuleResult, ModuleStatus


class DirectorAgent(BaseModule):
    id = "director"
    title = "Режиссёр"
    kind = "agent"
    order = 0
    description = ("Ведёт прогон: порядок модулей, контроль лимита 2-3 минут "
                   "по timing.json, сжатие диалогов при перелимите, решения "
                   "видны в консоли пульта.")

    def availability(self) -> tuple[bool, str]:
        # режиссёр — планировщик, он работает даже без движков
        return True, ""

    def run(self, ctx: ModuleContext, orchestrator,
            new_episode: bool = False, allow_long: bool | None = None,
            shorten: bool = True) -> ModuleResult:
        o = orchestrator          # runner: exec_module(mid, ctx, **kwargs)
        cfg = self.cfg
        if allow_long is None:
            allow_long = bool(cfg.pipeline.get("allow_long", False))
        limit = float(cfg.pipeline.get("max_episode_seconds", 190))
        self._decision(f"эпизод {ctx.episode_number}: начинаю прогон "
                       f"(лимит {limit:.0f} c)")

        # --- 1. сценарий ---
        if not ctx.episode_path.exists():
            script_mod = o.registry.get("script")
            if script_mod is None or not script_mod.enabled():
                return self._fail(ctx, "нет файла сценария, а модуль сценария "
                                      "выключен — включите его или положите "
                                      f"{ctx.episode_path.name} вручную")
            res = o.exec_module("script", ctx, **{
                k: v for k, v in cfg.module_args("script").items()
                if k in ("episodes", "model", "plan_season")})
            if not res.ok:
                return self._fail(ctx, f"сценарий не создан: {res.message}")
            # движок пишет следующий номер по памяти сериала — сверяем файл
            if not ctx.episode_path.exists():
                eps = sorted((ctx.root / "episodes").glob("ep*.json"))
                if eps:
                    got = eps[-1]
                    ctx.episode_path = got
                    digits = "".join(ch for ch in got.stem if ch.isdigit())
                    if digits:
                        ctx.episode_number = int(digits)
            self._decision("сценарий готов, иду дальше по цепи")
        else:
            self._decision(f"сценарий уже есть ({ctx.episode_path.name}) — "
                           "генерацию пропускаю")

        # --- 2. реплики (необязательный контур) ---
        dialogue_mod = o.registry.get("dialogue")
        if dialogue_mod is not None and dialogue_mod.enabled():
            res = o.exec_module("dialogue", ctx,
                                mode=cfg.module_args("dialogue").get("mode", "polish"))
            if not res.ok:
                self._log("модуль реплик не справился — продолжаю с прежними "
                          "репликами сценария")
        else:
            self._decision("контур реплик выключен — работаем с репликами "
                           "из сценария")

        # --- 3. озвучка-замер (обязателен) ---
        res = o.exec_module("audio", ctx,
                            engine=cfg.pipeline.get("engine", "auto"))
        if not res.ok:
            return self._fail(ctx, f"озвучка-замер не удался: {res.message}")

        # --- 4. контроль хронометража ---
        timing = ctx.timing_data()
        total = float((timing or {}).get("total_seconds", 0.0))
        if total > limit and not allow_long:
            self._decision(f"озвучка ~{total:.1f} c > лимита {limit:.0f} c")
            if shorten and dialogue_mod is not None:
                avail, note = dialogue_mod.availability()
                if avail:
                    self._decision("прошу модуль реплик сжать диалоги (shorten)")
                    res = o.exec_module("dialogue", ctx, mode="shorten",
                                        target_seconds=limit)
                    if res.ok:
                        res = o.exec_module("audio", ctx,
                                            engine=cfg.pipeline.get("engine", "auto"))
                        if res.ok:
                            timing = ctx.timing_data()
                            total = float((timing or {}).get("total_seconds", 0.0))
                            self._decision(f"после сжатия ~{total:.1f} c")
                    else:
                        self._log(f"сжатие не вышло: {res.message}")
                else:
                    self._log(f"модуль реплик недоступен ({note}) — "
                              "сжать диалоги нельзя")
            if total > limit:
                msg = (f"эпизод {ctx.episode_number}: ~{total:.1f} c > {limit:.0f} c. "
                       "Сократите диалоги (модуль реплик/руками) или включите "
                       "allow_long в настройках")
                self._decision(msg + " — ЭПИЗОД ПРОПУЩЕН")
                return ModuleResult(False, ModuleStatus.SKIPPED, msg)
        else:
            self._decision(f"хронометраж ~{total:.1f} c — в лимите"
                           + (" (allow_long)" if total > limit else ""))

        # --- 5. картинки: прогрев кэша кадров (необязательный контур) ---
        image_mod = o.registry.get("image")
        if image_mod is not None and image_mod.enabled():
            res = o.exec_module("image", ctx, **{
                k: v for k, v in cfg.module_args("image").items()
                if k in ("frame_width", "frame_height", "lora_strength",
                         "multi_lora", "inpaint_denoise")})
            if not res.ok:
                self._log(f"кадровый контур не вышел ({res.message}) — "
                          "видео-контур отрендерит кадры сам")
        else:
            self._decision("кадровый контур выключен — видео-контур сам "
                           "сгенерирует стартовые кадры")

        # --- 6. видео ---
        final = ctx.final_video()
        if final.exists():
            self._decision(f"финальное видео уже собрано ({final.name}) — "
                           "перерендер пропущен (удалите файл для пересборки)")
        else:
            res = o.exec_module("video", ctx, **{
                k: v for k, v in cfg.module_args("video").items()
                if k in ("width", "height", "steps", "shots", "max_wait")})
            if not res.ok:
                return self._fail(ctx, f"видео не собралось: {res.message}")

        # --- 7. монтаж ---
        res = o.exec_module("editor", ctx)
        if not res.ok:
            return self._fail(ctx, f"монтаж не завершился: {res.message}")

        voiced = ctx.voiced_video()
        self._decision(f"эпизод {ctx.episode_number} ГОТОВ: {voiced.name}")
        return ModuleResult(True, ModuleStatus.DONE,
                            f"эпизод {ctx.episode_number} собран и озвучен",
                            artifacts={"voiced": str(voiced), "final": str(final)})

    def _fail(self, ctx: ModuleContext, message: str) -> ModuleResult:
        self.bus.error(self.id, message)
        return ModuleResult(False, ModuleStatus.ERROR, message)
