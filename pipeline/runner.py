#!/usr/bin/env python3
"""Раннер: один прогон за раз, статусы модулей, остановка по кнопке.

Правила:
  * одновременно выполняется ОДИН прогон (одиночный модуль или цепь
    режиссёра) — гонки за ComfyUI/Ollama недопустимы;
  * прогон живёт в рабочем потоке; HTTP-поток пульта не блокируется;
  * «Остановить» выставляет threading.Event; BaseModule убивает сабпроцесс
    между строками вывода, а раннер дожидается поток и закрывает прогон;
  * exec_module() — единая точка вызова для одиночных тестов и для цепи
    режиссёра: статус модуля, события статусов, перехват исключений.
"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime

from .config import ModuleContext, next_episode_number, PipelineConfig
from .events import EventBus
from .modules import build_registry
from .modules.base import ModuleResult, ModuleStatus


@dataclass
class RunState:
    """Снимок текущего прогона для /api/state."""

    run_id: str = ""
    mode: str = "idle"            # idle | module | pipeline
    started_at: float | None = None
    target_episode: int | None = None
    current_module: str = ""
    stop_requested: bool = False
    module_states: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "mode": self.mode,
            "started_at": self.started_at,
            "started_at_iso": (datetime.fromtimestamp(self.started_at).isoformat()
                               if self.started_at else None),
            "target_episode": self.target_episode,
            "current_module": self.current_module,
            "stop_requested": self.stop_requested,
            "module_states": self.module_states,
        }


class PipelineRunner:
    def __init__(self, bus: EventBus, cfg: PipelineConfig):
        self.bus = bus
        self.cfg = cfg
        self.registry = build_registry(bus, cfg)
        self.state = RunState(module_states={
            mid: {"status": ModuleStatus.IDLE.value, "message": ""}
            for mid in self.registry
        })
        self.history: list[dict] = []
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.RLock()

    # ------------------------------------------------------------ публичное

    def busy(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def snapshot(self) -> dict:
        with self._lock:
            d = self.state.to_dict()
            d["busy"] = self.busy()
            return d

    def stop(self) -> dict:
        if not self.busy():
            return {"stopped": False, "reason": "прогон не идёт"}
        self.state.stop_requested = True
        self._stop.set()
        self.bus.emit("status", "runner", "запрошена остановка прогона")
        return {"stopped": True}

    def run_module(self, module_id: str, episode_number: int | None = None,
                   args: dict | None = None) -> tuple[bool, str]:
        """Одиночный прогон модуля (кнопка «Тест» на карточке)."""
        if self.busy():
            return False, "прогон уже идёт — дождитесь или остановите"
        if module_id not in self.registry:
            return False, f"неизвестный модуль: {module_id}"
        if module_id == "director":
            return False, ("режиссёр запускается кнопкой «Прогон» "
                           "(это цепь модулей, а не одиночный модуль)")

        def work():
            ctx = self._ctx_for(episode_number)
            if ctx is None:
                self.bus.error("runner", "не удалось определить эпизод: "
                                "укажите номер или инициализируйте bible")
                self._finish()
                return
            res = self.exec_module(module_id, ctx, **(args or {}))
            self._record(module_id, ctx, res)

        return self._spawn("module", episode_number, work)

    def run_pipeline(self, episode_number: int | None = None,
                     new_episode: bool = False) -> tuple[bool, str]:
        """Полный прогон цепи под управлением режиссёра."""
        if self.busy():
            return False, "прогон уже идёт — дождитесь или остановите"

        def work():
            ctx = self._ctx_for(episode_number)
            if ctx is None:
                self.bus.error("runner", "не удалось определить эпизод: "
                                "укажите номер или инициализируйте bible")
                self._finish()
                return
            new_ep = new_episode
            if not ctx.episode_path.exists() and not new_ep \
                    and episode_number is None:
                new_ep = True     # прогон без указания эпизода = следующий
            director = self.registry["director"]
            res = director.run(ctx, orchestrator=self, new_episode=new_ep)
            self._record("director", ctx, res)

        return self._spawn("pipeline", episode_number, work)

    # ------------------------------------------------- вызов модуля изнутри

    def exec_module(self, module_id: str, ctx: ModuleContext,
                    **kwargs) -> ModuleResult:
        """Единая точка запуска модуля: статусы, события, перехват ошибок.

        Вызывается и кнопкой «Тест» (через run_module), и режиссёром по цепи.
        Выключенный модуль исполняется только по явному вызову (режиссёр
        обязан сам решать, кого звать).
        """
        mod = self.registry[module_id]
        self.state.current_module = module_id
        self.state.module_states[module_id] = {
            "status": ModuleStatus.RUNNING.value, "message": ""}
        self.bus.status("runner", f"запуск модуля {module_id}")
        self.bus.status(module_id, "статус: выполняется")

        mod._stop_event = self._stop
        started = time.time()
        # детальный лог вызова: модуль, эпизод, аргументы (что реально уходит)
        kwargs_s = ", ".join(f"{k}={v!r}" for k, v in kwargs.items()) or "—"
        self.bus.log("runner",
                     f"вызов модуля {module_id}: эпизод {ctx.episode_number}, "
                     f"аргументы: {kwargs_s}")
        try:
            res = mod.run(ctx, **kwargs)
        except Exception as e:
            res = ModuleResult(False, ModuleStatus.ERROR,
                               f"исключение в модуле {module_id}: {e!r}")
        finally:
            mod._stop_event = None

        st = {"status": res.status.value, "message": res.message,
              "seconds": round(time.time() - started, 1)}
        self.state.module_states[module_id] = st
        self.state.current_module = ""
        kind = "status" if res.ok else "error"
        self.bus.emit(kind, module_id,
                      f"статус: {res.status.value}; {res.message}")
        # детальный лог результата: сколько работал и что вышло
        self.bus.log("runner",
                     f"модуль {module_id}: завершён за {st['seconds']} c "
                     f"({res.status.value}, артефакты: "
                     f"{', '.join(res.artifacts) or 'нет'})")
        return res

    # ------------------------------------------------------------- сервисное

    def _ctx_for(self, episode_number: int | None) -> ModuleContext | None:
        try:
            number = int(episode_number or next_episode_number(
                self.cfg.root() / "story_bible.json"))
        except Exception:
            return None
        return ModuleContext.for_episode(self.cfg.root(), number)

    def _spawn(self, mode: str, episode_number, work) -> tuple[bool, str]:
        self._stop.clear()
        with self._lock:
            self.state = RunState(
                run_id=uuid.uuid4().hex[:8],
                mode=mode,
                started_at=time.time(),
                target_episode=episode_number,
                module_states={mid: {"status": m.status.value, "message": ""}
                               for mid, m in self.registry.items()},
            )
            self._thread = threading.Thread(target=work, daemon=True,
                                            name=f"pipeline-{mode}")
            self._thread.start()
        self.bus.emit("info", "runner",
                      f"прогон запущен (режим {mode}, "
                      f"эпизод {episode_number or '—'})")
        return True, "прогон запущен"

    def _record(self, module_id: str, ctx: ModuleContext, res: ModuleResult):
        self.history.append({
            "ts": time.time(),
            "run_id": self.state.run_id,
            "mode": self.state.mode,
            "module": module_id,
            "episode": ctx.episode_number,
            "ok": res.ok,
            "status": res.status.value,
            "message": res.message,
            "artifacts": res.artifacts,
        })
        self.history = self.history[-100:]
        self._finish()

    def _finish(self):
        self.state.mode = "idle"
        self.state.stop_requested = False
        self.bus.emit("done", "runner", "прогон завершён")
