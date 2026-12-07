"""Monotonic snapshot generation counter port and PostgreSQL / file adapters."""

from __future__ import annotations

import fcntl
import os
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

ADVISORY_LOCK_KEY = 79_182_341


@runtime_checkable
class GenerationCounterPort(Protocol):
    """Port returning strictly increasing integer generations (>= 1)."""

    def next_generation(self) -> int:
        """Atomically increment and return the next monotonic generation."""
        ...


class PostgresGenerationCounter:
    """PostgreSQL sequence + transaction advisory lock generation counter (zero ORM tables)."""

    def __init__(self, engine: Any, sequence_name: str = "odkn_generation_seq") -> None:
        if not sequence_name.replace("_", "").isalnum():
            raise ValueError(f"Invalid SQL sequence identifier: {sequence_name!r}")
        self._engine = engine
        self._sequence_name = sequence_name

    def next_generation(self) -> int:
        try:
            from sqlalchemy import text as sql_text
        except ImportError:
            sql_text = str  # type: ignore[assignment]

        with self._engine.begin() as conn:
            conn.execute(
                sql_text(f"SELECT pg_advisory_xact_lock({ADVISORY_LOCK_KEY})")
            )
            conn.execute(
                sql_text(f"CREATE SEQUENCE IF NOT EXISTS {self._sequence_name} START WITH 1")
            )
            row = conn.execute(sql_text(f"SELECT nextval('{self._sequence_name}')")).scalar()
            return int(row)


class FileGenerationCounter:
    """Single-host file-locked counter used strictly in DB-free unit and CLI tests."""

    def __init__(self, state_file: str | Path) -> None:
        self._path = Path(state_file)
        self._path.parent.mkdir(parents=True, exist_ok=True)

    def next_generation(self) -> int:
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            raw = os.read(fd, 64).decode("utf-8").strip()
            current = int(raw) if raw.isdigit() else 0
            nxt = current + 1
            os.lseek(fd, 0, os.SEEK_SET)
            os.ftruncate(fd, 0)
            os.write(fd, f"{nxt}\n".encode())
            os.fsync(fd)
            return nxt
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
