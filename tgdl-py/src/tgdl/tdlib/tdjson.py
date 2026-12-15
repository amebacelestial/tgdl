"""TDLib JSON interface binding.

The default binding is the `tdjson` PyPI package (prebuilt TDLib). A custom TDLib build can be
used instead by giving its path explicitly (``Settings.tdjson_path`` or the ``TGDL_TDJSON``
environment variable); it is then loaded through ctypes behind the same bytes protocol.

Every binding exposes the four C functions of the JSON interface, bytes in / bytes out:

- ``td_create_client_id() -> int``
- ``td_send(client_id, request: bytes) -> None``
- ``td_receive(timeout: float) -> bytes | None`` — global across clients; call from ONE thread
- ``td_execute(request: bytes) -> bytes | None`` — synchronous methods only
"""

from __future__ import annotations

import ctypes
import logging
import os
import sys
import threading
from pathlib import Path
from typing import Protocol, runtime_checkable

log = logging.getLogger(__name__)

#: Environment variable pointing to a custom TDLib JSON shared library.
ENV_TDJSON = "TGDL_TDJSON"


@runtime_checkable
class TdJson(Protocol):
    """The TDLib JSON interface (bytes in / bytes out)."""

    def td_create_client_id(self) -> int: ...

    def td_send(self, client_id: int, request: bytes) -> None: ...

    def td_receive(self, timeout: float) -> bytes | None: ...

    def td_execute(self, request: bytes) -> bytes | None: ...


class CtypesTdJson:
    """A TDLib JSON shared library (``tdjson.dll`` / ``libtdjson.so`` / ``.dylib``) via ctypes."""

    def __init__(self, path: Path) -> None:
        self.path = path
        if sys.platform == "win32" and path.parent.is_dir():
            # Let Windows find the DLL's own dependencies (libcrypto, zlib, ...) next to it.
            self._dll_dir = os.add_dll_directory(str(path.parent.resolve()))
        lib = ctypes.CDLL(str(path))

        lib.td_create_client_id.argtypes = []
        lib.td_create_client_id.restype = ctypes.c_int

        lib.td_send.argtypes = [ctypes.c_int, ctypes.c_char_p]
        lib.td_send.restype = None

        lib.td_receive.argtypes = [ctypes.c_double]
        lib.td_receive.restype = ctypes.c_char_p

        lib.td_execute.argtypes = [ctypes.c_char_p]
        lib.td_execute.restype = ctypes.c_char_p

        self._lib = lib

    def td_create_client_id(self) -> int:
        return int(self._lib.td_create_client_id())

    def td_send(self, client_id: int, request: bytes) -> None:
        self._lib.td_send(client_id, request)

    def td_receive(self, timeout: float) -> bytes | None:
        result: bytes | None = self._lib.td_receive(float(timeout))
        return result

    def td_execute(self, request: bytes) -> bytes | None:
        result: bytes | None = self._lib.td_execute(request)
        return result

    def __repr__(self) -> str:
        return f"CtypesTdJson({str(self.path)!r})"


_cache: dict[str, TdJson] = {}
_cache_lock = threading.Lock()


def load_binding(explicit: Path | None = None) -> TdJson:
    """Return the TDLib JSON binding.

    Resolution order: ``explicit`` path → env ``TGDL_TDJSON`` → the ``tdjson`` package.
    Bindings are cached per library so every client of the process shares one receive loop.

    Raises:
        FileNotFoundError: the explicit/env path does not exist.
        ImportError: no path given and the ``tdjson`` package is not installed.
    """
    if explicit is None and (env := os.environ.get(ENV_TDJSON)):
        explicit = Path(env)

    if explicit is None:
        import tdjson  # the PyPI package (absolute import, not this module)

        binding: TdJson = tdjson  # a module satisfies the protocol structurally
        return binding

    path = Path(explicit).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"TDLib library not found: {path}")
    key = str(path.resolve())
    with _cache_lock:
        cached = _cache.get(key)
        if cached is None:
            log.debug("Loading TDLib JSON library from %s", key)
            cached = CtypesTdJson(Path(key))
            _cache[key] = cached
        return cached
