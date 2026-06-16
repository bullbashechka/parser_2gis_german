"""Per-session дедупликация по «Наименованию» (без учёта регистра и пробелов).

Инстанс Dedup создаётся внутри одного хендлера /parse, живёт до конца merge
и затем уничтожается. Между разными /parse-вызовами state не делится —
два юзера не блокируют друг друга.
"""
from __future__ import annotations


class Dedup:
    def __init__(self) -> None:
        self._urls: set[str] = set()
        self._phones: set[str] = set()
        self._names: set[str] = set()

    @staticmethod
    def _normalize_name(name: str) -> str:
        return ' '.join(name.strip().lower().split())

    @staticmethod
    def _normalize_url(url: str) -> str:
        return (url or '').strip()

    def seen(self, url: str = '', phone: str = '', fallback: str = '') -> bool:
        """Записать ключи и вернуть True, если хотя бы один уже встречался.

        `phone` ожидается уже нормализованным (digits-only).
        """
        u = self._normalize_url(url)
        p = (phone or '').strip()
        f = self._normalize_name(fallback) if fallback else ''

        is_dup = False
        if u and u in self._urls:
            is_dup = True
        if p and p in self._phones:
            is_dup = True
        if f and f in self._names:
            is_dup = True

        if u:
            self._urls.add(u)
        if p:
            self._phones.add(p)
        if f:
            self._names.add(f)
        return is_dup

    def is_duplicate(self, name: str) -> bool:
        """Legacy API — name-only dedup. Preserved for tests."""
        if not name:
            return False
        key = self._normalize_name(name)
        if key in self._names:
            return True
        self._names.add(key)
        return False

    def __len__(self) -> int:
        return len(self._urls) + len(self._phones) + len(self._names)


def normalize_phone(value: str) -> str:
    """Привести телефон к каноничной форме для сравнения (только цифры)."""
    if not value:
        return ''
    return ''.join(ch for ch in value if ch.isdigit())
