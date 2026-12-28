"""Redirecionador de logs para arquivo físico.

Ao chamar setup_logging(), todo print() e erro do Python vão para
~/.local/share/peek/peek.log (sobrescrito a cada sessão — sem acúmulo de lixo).

O log_path é exposto como constante pública para que o Control Center
possa abri-lo na UI de diagnóstico.
"""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path


# Caminho canônico do arquivo de log e limite máximo (1 MiB) por sessão
LOG_DIR: Path = Path.home() / ".local" / "share" / "peek"
LOG_PATH: Path = LOG_DIR / "peek.log"
MAX_LOG_BYTES: int = 1_048_576


class _Tee:
    """Espelha escrita para o arquivo de log com rotação por tamanho e flush por linha."""

    def __init__(
        self,
        original,
        file_obj,
        *,
        log_path: Path | None = None,
        max_bytes: int = MAX_LOG_BYTES,
    ) -> None:
        self._original = original
        self._file = file_obj
        self._log_path = log_path
        self._max_bytes = max(0, int(max_bytes))
        self._lock = threading.Lock()
        try:
            self._written_bytes: int = (
                int(file_obj.tell()) if getattr(file_obj, "seekable", lambda: False)() else 0
            )
        except (OSError, ValueError):
            self._written_bytes = 0

    def _rotate_locked(self) -> None:
        try:
            self._file.flush()
        except OSError:
            pass
        if self._log_path is not None:
            backup = self._log_path.with_name(f"{self._log_path.name}.1")
            try:
                self._file.close()
            except OSError:
                pass
            try:
                os.replace(self._log_path, backup)
            except OSError:
                pass
            self._file = open(self._log_path, "w", encoding="utf-8")  # noqa: SIM115
            self._written_bytes = 0
        else:
            try:
                if getattr(self._file, "seekable", lambda: False)():
                    self._file.seek(0)
                    self._file.truncate(0)
                    self._written_bytes = 0
            except (OSError, ValueError):
                pass

    def write(self, data: str) -> int:
        if not data:
            return 0
        n_bytes = len(data.encode("utf-8", errors="replace"))
        with self._lock:
            if (
                self._max_bytes > 0
                and self._written_bytes > 0
                and (self._written_bytes + n_bytes) > self._max_bytes
            ):
                self._rotate_locked()
            self._file.write(data)
            self._written_bytes += n_bytes
            if "\n" in data:
                self._file.flush()
        return len(data)

    def flush(self) -> None:
        with self._lock:
            self._file.flush()

    def fileno(self):
        return self._original.fileno()


def setup_logging(is_daemon: bool = True, max_bytes: int = MAX_LOG_BYTES) -> Path:
    """Redireciona stdout e stderr para LOG_PATH com teto de tamanho.

    Parameters
    ----------
    is_daemon : bool
        Se True, usa mode='w' para limpar o log anterior. Se False, usa mode='a'.
    max_bytes : int
        Tamanho máximo antes de rotacionar para ``peek.log.1``.

    Returns
    -------
    Path
        Caminho do arquivo de log criado.
    """
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    if not is_daemon and max_bytes > 0 and LOG_PATH.exists():
        try:
            if LOG_PATH.stat().st_size >= max_bytes:
                os.replace(LOG_PATH, LOG_PATH.with_name(f"{LOG_PATH.name}.1"))
        except OSError:
            pass

    mode = "w" if is_daemon else "a"
    log_file = open(LOG_PATH, mode, encoding="utf-8")  # noqa: SIM115

    tee = _Tee(sys.__stdout__, log_file, log_path=LOG_PATH, max_bytes=max_bytes)
    sys.stdout = tee
    sys.stderr = tee

    return LOG_PATH
