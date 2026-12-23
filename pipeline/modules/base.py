#!/usr/bin/env python3
"""Базовый класс модуля пайплайна.

Контракт модуля:
  * id / title / description / kind / order — метаданные для пульта;
  * availability() — дешёвая проверка зависимостей БЕЗ импорта тяжёлых
    пакетов (find_spec), чтобы пульт открывался даже без torch/ollama;
  * enabled() — галочка в settings.json: модуль можно выключить целиком;
  * run(ctx, **overrides) — один прогон; все логи через шину событий.

Движки (generate_episode.py / generate_audio.py / generate_video.py)
вызываются как сабпроцессы: их боевой код не переписывался — он проверен
фермой. Модуль-обёртка стримит stdout движка в шину событий, так что
веб-консоль видит ровно тот же лог, что и ночной запуск в терминале.

Мок-режим (settings.json -> pipeline.mock): _run_py имитирует работу
движка (логи + пауза), run()-ы рисуют артефакты-заглушки. Это позволяет
открыть пульт и прогнать ЦЕПЬ целиком без Ollama/ComfyUI/TTS —
удобно для демо и для smoke-теста.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from ..config import ModuleContext, PipelineConfig
from ..events import EventBus


class ModuleStatus(str, Enum):
    IDLE = "idle"
    RUNNING = "running"
    DONE = "done"
    ERROR = "error"
    SKIPPED = "skipped"
    UNAVAILABLE = "unavailable"


@dataclass
class ModuleResult:
    ok: bool
    status: ModuleStatus = ModuleStatus.DONE
    message: str = ""
    artifacts: dict = field(default_factory=dict)


def find_spec_ok(name: str) -> bool:
    """Проверка установленного пакета без его импорта (torch не грузим)."""
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError, ModuleNotFoundError):
        return False


class BaseModule:
    id: str = "?"
    title: str = "Модуль"
    description: str = ""
    kind: str = "module"          # module | agent
    order: int = 50               # позиция в цепочке режиссёра
    engine: str | None = None     # какой существующий скрипт является движком

    def __init__(self, bus: EventBus, cfg: PipelineConfig):
        self.bus = bus
        self.cfg = cfg
        self.status = ModuleStatus.IDLE
        self.last_message = ""
        self.last_result: ModuleResult | None = None
        self._stop_event = None            # ставится раннером на время прогона
        self._proc: subprocess.Popen | None = None

    # --- метаданные для пульта ---

    def meta(self) -> dict:
        available, note = self.availability()
        return {
            "id": self.id,
            "title": self.title,
            "description": self.description,
            "kind": self.kind,
            "order": self.order,
            "engine": self.engine,
            "enabled": self.enabled(),
            "available": available,
            "availability_note": note,
            "status": self.status.value,
            "last_message": self.last_message,
        }

    def enabled(self) -> bool:
        return self.cfg.module_enabled(self.id)

    def availability(self) -> tuple[bool, str]:
        """(готов?, причина) — переопределяется в модулях."""
        return True, ""

    def is_mock(self) -> bool:
        return self.cfg.mock

    def stop_requested(self) -> bool:
        return self._stop_event is not None and self._stop_event.is_set()

    # --- запуск ---

    def run(self, ctx: ModuleContext, **overrides: Any) -> ModuleResult:
        raise NotImplementedError

    def kill(self):
        """Раннер просит остановиться: сабпроцесс живого модуля убивается."""
        if self._proc is not None and self._proc.poll() is None:
            try:
                self._proc.kill()
            except Exception:
                pass

    # --- события ---

    def _log(self, message: str):
        self.last_message = str(message)
        self.bus.log(self.id, message)

    def _decision(self, message: str, **data):
        self.bus.decision(self.id, message, **data)

    # --- сабпроцесс движка ---

    def _run_py(self, ctx: ModuleContext, script: str, args: list[str],
                mock_lines: list[str] | None = None) -> int:
        """Запуск python-движка с трансляцией его stdout в шину.

        Возврат: код выхода (0 = успех). Раннер проверяет stop-флаг между
        строк вывода — «Остановить» в пульте убивает движок за секунды.
        """
        if self.is_mock():
            return self._mock_run(script, args, mock_lines or [])

        cmd = [sys.executable, str(ctx.root / script), *map(str, args)]
        return self._run_cmd(ctx, cmd, cwd=str(ctx.root))

    def _run_cmd(self, ctx: ModuleContext, cmd: list[str], cwd: str | None = None) -> int:
        self.bus.log(self.id, "$ " + " ".join(cmd))
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        # Движки на Windows пишут в пайп ANSI-кодировкой (cp1251) — русские
        # логи приходили в пульт как «?????», а print символов вне cp1251
        # (U+2264 «≤») ронял движок. Задаём дочернему питону UTF-8 честно;
        # движки дополнительно сами делают reconfigure (errors="replace").
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            encoding="utf-8",
            errors="replace",
            cwd=cwd,
            env=env,
            creationflags=creationflags,
        )
        assert self._proc.stdout is not None
        for line in self._proc.stdout:
            if self.stop_requested():
                self._log("получен запрос остановки — убиваю процесс движка")
                self.kill()
                return -1
            self._log(line.rstrip())
        try:
            return int(self._proc.wait())
        except TypeError:
            return self._proc.returncode

    def _mock_run(self, script: str, args: list[str], extra: list[str]) -> int:
        """Имитация движка: те же события, без реальной работы."""
        self._log(f"[mock] {script} " + " ".join(args))
        for line in extra or ["[mock] движение: генерация кадров", "[mock] валидация: ok"]:
            if self.stop_requested():
                return -1
            time.sleep(0.15)
            self._log(line)
        time.sleep(0.4)
        self._log("[mock] движок завершился: код 0")
        return 0
