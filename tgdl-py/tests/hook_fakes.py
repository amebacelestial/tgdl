"""A fake way of starting hooks, for the tests of `tgdl.hooks` and of the flows that fire
them: `FakeSpawn` records what would have been run instead of starting a process."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from tgdl.hooks.config import parse_hooks
from tgdl.hooks.process import ProcessRequest, ProcessResult, Stop
from tgdl.hooks.runner import HookRunner

#: A program that exists everywhere the tests run (the fake never starts it).
PYTHON = sys.executable
EVERY_EVENT = {
    "file": [PYTHON, "file-hook"],
    "channel": [PYTHON, "channel-hook"],
    "sync": [PYTHON, "sync-hook"],
}


class FakeSpawn:
    """Records every request; with `gate`, each run waits until the gate opens (or tgdl
    stops it). `results` are returned in order (then exit code 0). The list of files of a
    ``channel`` event is read while it exists (`lists`)."""

    def __init__(self, results: list[ProcessResult] | None = None, gate: asyncio.Event | None = None) -> None:
        self.requests: list[ProcessRequest] = []
        self.stops: list[Stop] = []
        self.lists: list[list[dict[str, Any]]] = []
        self.list_paths: list[Path] = []
        self.results = list(results or [])
        self.gate = gate
        self.running = 0
        self.most = 0

    async def __call__(self, request: ProcessRequest, stop: Stop) -> ProcessResult:
        self.requests.append(request)
        self.stops.append(stop)
        document = json.loads(request.stdin)
        if document["event"] == "channel":
            path = Path(document["files"])
            self.list_paths.append(path)
            self.lists.append([json.loads(line) for line in path.read_text(encoding="ascii").splitlines()])
        self.running += 1
        self.most = max(self.most, self.running)
        try:
            while self.gate is not None and not self.gate.is_set():
                if stop.due():
                    return ProcessResult(returncode=1, stopped=True)
                await asyncio.sleep(0.005)
            await asyncio.sleep(0)
        finally:
            self.running -= 1
        return self.results.pop(0) if self.results else ProcessResult(returncode=0)

    @property
    def documents(self) -> list[dict[str, Any]]:
        return [json.loads(r.stdin) for r in self.requests]

    def events(self) -> list[str]:
        """``file``, ``channel`` or ``sync`` of every run, in order."""
        return [d["event"] for d in self.documents]

    def of(self, event: str) -> list[dict[str, Any]]:
        return [d for d in self.documents if d["event"] == event]

    def clear(self) -> None:
        self.requests.clear()
        self.stops.clear()
        self.lists.clear()
        self.list_paths.clear()


def install_hooks(app: Any, spawn: FakeSpawn, hooks: dict[str, Any] | None = None) -> HookRunner:
    """Give `app` (an `App`) the hooks `hooks` (default: one for every event), run by `spawn`."""
    root = app.settings.root
    app.settings.hooks = parse_hooks(EVERY_EVENT if hooks is None else hooks, root)
    app.hook_runner = HookRunner(app.settings.hooks, root=root, spawn=spawn)
    return app.hook_runner
