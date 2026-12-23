#!/usr/bin/env python3
"""ru_stress_offline — офлайн-словарь русских ударений без внешних зависимостей.

Замена пакету russian_text_stresser, который chatterbox пытается использовать
для авто-расстановки ударений: тот требует spacy==3.6 и не ставится на
Python 3.13+. Здесь та же словарная база (Ruwiktionary, CC BY-SA), но без
spacy — только stdlib (sqlite3), файл ru_stress.sqlite рядом с модулем.

Словарь: ru_stress.sqlite, таблица s(w TEXT PRIMARY KEY, d INTEGER):
  w — слово в нижнем регистре, е-написание (без «ё», без знаков ударения);
  d = (a << 24) | m, где a — позиция ударной гласной (1-based; 0 = ударение
  на «ё»), m — битовая маска позиций «ё» (бит i-1 = позиция i).
Омографы (за́мок/замо́к) в словарь НЕ входят — их решает поле stress_map
голоса персонажа в story_bible.json или inline-маркеры «за+мок»; полный
список вариантов — omographs.txt рядом со словарём.

Использование (из generate_audio.py):
    import ru_stress_offline
    stresser = ru_stress_offline.OfflineStresser()   # файл не нужен до первого lookup
    form = stresser.stress_word("позвонил")           # -> "позвони́л" (U+0301) или None
    n = stresser.entries()                            # размер словаря (для логов)

Слово с уже стоявшим U+0301 не трогаем (ручная разметка важнее словаря).
Регистр сохраняется: «Вера» -> «Ве́ра», «АЛИСА» -> «АЛИ́СА».
"""

import sqlite3
import sys
from pathlib import Path

# UTF-8-потоки: печать слов с U+0301 не зависит от ANSI-кодировки консоли
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


ACCENT = "\u0301"           # combining acute — тот же знак, что даёт russiangram
VOWELS = set("аеёиоуыэюя")
_DB_NAME = "ru_stress.sqlite"


class OfflineStresser:
    """Ленивая обёртка над ru_stress.sqlite: файл открывается при первом
    запросе; если его нет — stress_word просто возвращает None (пайплайн
    продолжит работать на STRESS_MAP / inline-маркерах, как раньше)."""

    def __init__(self, db_path=None):
        self._db = Path(db_path) if db_path else Path(__file__).parent / _DB_NAME
        self._con = None
        self._hits = set()     # слов помечено словарём (уникальные, для лога)
        self._misses = set()   # слов в словаре не нашлось (омографы/редкие)
        self._entries = None

    # ---------- внутреннее ----------

    def _connect(self):
        if self._con is None:
            if not self._db.is_file():
                return None
            # immutable: файл поставляется готовым и не меняется во время работы
            uri = f"file:{self._db.as_posix()}?mode=ro&immutable=1"
            self._con = sqlite3.connect(uri, uri=True, check_same_thread=False)
        return self._con

    @staticmethod
    def _restore_case(orig: str, marked: str) -> str:
        """Регистр исходного слова переносится на помеченную форму."""
        if orig.isupper() and len(orig) > 1:
            return marked.upper()
        if orig[:1].isupper():
            return marked[:1].upper() + marked[1:]
        return marked

    @staticmethod
    def _reconstruct(key: str, d: int) -> str:
        """Ключ + дельта -> форма с «ё» и знаком U+0301."""
        a, m = d >> 24, d & 0xFFFFFF
        chars = list(key)
        pos = 1
        while m:
            if m & 1 and pos <= len(chars):
                chars[pos - 1] = "ё"
            m >>= 1
            pos += 1
        out = []
        for i, ch in enumerate(chars, 1):
            out.append(ch)
            if i == a:
                out.append(ACCENT)
        return "".join(out)

    # ---------- публичное ----------

    def available(self) -> bool:
        """Есть ли файл словаря (для preflight-сообщений)."""
        return self._db.is_file()

    def entries(self) -> int:
        """Размер словаря в словах; 0, если файла нет."""
        con = self._connect()
        if con is None:
            return 0
        if self._entries is None:
            self._entries = con.execute("SELECT COUNT(*) FROM s").fetchone()[0]
        return self._entries

    def stress_word(self, word: str):
        """Слово -> форма с U+0301 («позвонил» -> «позвони́л») или None.

        None значит «не трогать»: короткие слова (ударение не нужно), слова
        с уже стоящим знаком (ручная разметка), несловарные и омографы."""
        if not word or len(word) < 2 or len(word) > 22:
            return None
        if ACCENT in word:
            return None                        # уже помечено вручную
        if not word[0].isalpha():
            return None
        con = self._connect()
        if con is None:
            return None
        # NFKD НЕ используем: он разлагает «ё» на «е»+диерезис и портит ключи
        # («ещё» не нашлось бы в словаре). Снимаем только реально встречающиеся
        # знаки ударения; «ё» сводим к «е» — ключи словаря в е-написании.
        base = word.replace("\u0300", "").replace(ACCENT, "")
        key = base.lower().replace("ё", "е")
        if not key.isalpha():                  # дефисы/цифры — не для словаря
            return None
        row = con.execute("SELECT d FROM s WHERE w=?", (key,)).fetchone()
        if row is None:
            self._misses.add(key)
            return None
        self._hits.add(key)
        return self._restore_case(word, self._reconstruct(key, row[0]))

    def stats(self) -> str:
        """Строка для итогового лога озвучки."""
        if self._con is None:
            return ""
        if self._hits or self._misses:
            return (f"офлайн-словарь: помечено {len(self._hits)}, "
                    f"не найдено {len(self._misses)} (омографы/редкие слова — "
                    "см. STRESS_MAP)")
        return ""


def stress_text(text: str, db_path=None) -> str:
    """Расстановка ударений по словарю во всём тексте (отдельная утилита,
    пайплайн использует apply_stress в generate_audio.py, где словарь —
    последний приоритет после inline-маркеров и STRESS_MAP)."""
    import re
    stresser = OfflineStresser(db_path)
    out = []
    for token in re.split(r"(\W+)", text):
        marked = stresser.stress_word(token) if token and token[0].isalpha() else None
        out.append(marked if marked is not None else token)
    return "".join(out)


if __name__ == "__main__":
    import sys
    words = sys.argv[1:] or ["позвонил", "Вера", "договор", "звонит", "замок", "еще"]
    st = OfflineStresser()
    print(f"словарь: {st.entries()} слов ({_DB_NAME})")
    for w in words:
        print(f"  {w} -> {st.stress_word(w)!r}")
