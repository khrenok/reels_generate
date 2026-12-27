#!/usr/bin/env python3
"""Шина событий пайплайна: логи, статусы, прогресс, решения агентов.

Модули и агенты не печатают в stdout напрямую — они эмитят события в шину,
а подписчики (веб-консоль через WebSocket, кольцевой буфер, терминал)
решают, как их показать. Так веб-пульт видит всё, что делает пайплайн,
в реальном времени, а модули остаются чистыми и не зависят от UI.
"""

from __future__ import annotations

import collections
import threading
import time
from dataclasses import dataclass, field, asdict


@dataclass
class Event:
    kind: str                      # log | status | decision | error | done | info
    module: str = ""              # id модуля или "director" / "editor" / "runner"
    message: str = ""
    data: dict = field(default_factory=dict)
    ts: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["ts"] = round(d["ts"], 3)
        return d


class EventBus:
    """Потокобезопасная шина событий с кольцевым буфером истории.

    emit() может вызываться из рабочего потока раннера, из модулей (сабпроцессы
    стримят свои строки лога) и из потока HTTP-сервера.
    """

    def __init__(self, history: int = 3000):
        self._lock = threading.Lock()
        self._subs: list = []
        self.buffer: collections.deque = collections.deque(maxlen=history)

    def subscribe(self, fn):
        """Подписка fn(event: Event); возвращает отписку."""
        with self._lock:
            self._subs.append(fn)

        def _unsubscribe():
            with self._lock:
                try:
                    self._subs.remove(fn)
                except ValueError:
                    pass

        return _unsubscribe

    def emit(self, kind: str, module: str = "", message: str = "", **data) -> Event:
        ev = Event(kind=kind, module=module, message=str(message), data=data)
        with self._lock:
            self.buffer.append(ev)
            subs = list(self._subs)
        for fn in subs:
            try:
                fn(ev)
            except Exception:
                pass        # подписчик не должен ронять шину
        return ev

    # --- удобные сокращения ---

    def log(self, module: str, message: str) -> Event:
        return self.emit("log", module, message)

    def status(self, module: str, message: str, **data) -> Event:
        return self.emit("status", module, message, **data)

    def decision(self, module: str, message: str, **data) -> Event:
        """Решение режиссёра/монтажёра — подсвечивается в консоли отдельно."""
        return self.emit("decision", module, message, **data)

    def error(self, module: str, message: str, **data) -> Event:
        return self.emit("error", module, message, **data)

    def tail(self, n: int = 300) -> list[dict]:
        """Последние n событий (для /api/logs и первичной загрузки консоли)."""
        with self._lock:
            items = list(self.buffer)[-n:]
        return [e.to_dict() for e in items]
