"""Indexing snapshot of real channel dumps (private data, never part of the repository).

For every dump: the ranking of the strategies and the relative path of every file under the
winning strategy. A change to the code must leave the snapshot of the validated channels
identical, unless the change is meant and was agreed with the user first.

    uv run python tools/index_snapshot.py            compare with <folder>/validated.json
    uv run python tools/index_snapshot.py --write    replace validated.json with the current result

The folder with the dumps is ``--folder``, else the TGDL_SNAPSHOT_DIR environment variable,
else ``data/snapshot``. A dump is made with ``tgdl dump CHAT -o <folder>/<name>.json``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from tgdl.indexer.filters import MediaFilter
from tgdl.indexer.pipeline import index_channel
from tgdl.models import load_channel

DEFAULT_FOLDER = Path(__file__).resolve().parent.parent / "data" / "snapshot"
VALIDATED_NAME = "validated.json"
#: Paths are taken relative to this root; it is never created.
ROOT = Path("C:/snapshot-root")


def snapshot(dumps: list[Path]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for path in dumps:
        info, messages = load_channel(path)
        result = index_channel(messages, info, ROOT, MediaFilter.all())
        out[path.stem] = {
            "strategy": result.strategy.strategy,
            "ranking": [[c.strategy, c.score] for c in result.candidates],
            "files": {str(e.msg.id): e.path.relative_to(ROOT).as_posix() for e in result.entries},
        }
    return out


def differences(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    for name in sorted(set(old) | set(new)):
        before, after = old.get(name), new.get(name)
        if before == after:
            continue
        if before is None or after is None:
            lines.append(f"{name}: {'new channel' if before is None else 'dump is missing'}")
            continue
        if before["strategy"] != after["strategy"]:
            lines.append(f"{name}: strategy {before['strategy']} -> {after['strategy']}")
        if before["ranking"] != after["ranking"]:
            lines.append(f"{name}: the ranking of the strategies changed")
        files_before, files_after = before["files"], after["files"]
        changed = [k for k in files_before if k in files_after and files_before[k] != files_after[k]]
        gone = [k for k in files_before if k not in files_after]
        added = [k for k in files_after if k not in files_before]
        if changed or gone or added:
            lines.append(f"{name}: {len(changed)} paths changed, {len(gone)} files gone, {len(added)} new")
        for key in changed[:5]:
            lines.append(f"    {key}: {files_before[key]}  ->  {files_after[key]}")
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--write", action="store_true", help="replace validated.json with the result")
    parser.add_argument("--folder", type=Path, help="folder with the dumps and validated.json")
    args = parser.parse_args()
    folder = args.folder or Path(os.environ.get("TGDL_SNAPSHOT_DIR") or DEFAULT_FOLDER)
    validated = folder / VALIDATED_NAME
    dumps = sorted(p for p in folder.glob("*.json") if p.name != VALIDATED_NAME)
    if not dumps:
        print(f"No dumps in {folder}.")
        return 2
    current = snapshot(dumps)
    for name, data in current.items():
        top = ", ".join(f"{s} {v:.2f}" for s, v in data["ranking"][:4])
        print(f"{name}: {data['strategy']}, {len(data['files'])} files | {top}")
    if args.write:
        validated.write_text(json.dumps(current, ensure_ascii=False, indent=0), encoding="utf-8")
        print(f"Written to {validated}.")
        return 0
    if not validated.is_file():
        print(f"{validated} does not exist yet: run with --write once the result was checked.")
        return 2
    lines = differences(json.loads(validated.read_text(encoding="utf-8")), current)
    if lines:
        print("\nDIFFERENT from the validated snapshot:")
        print("\n".join(lines))
        return 1
    print("\nIdentical to the validated snapshot.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
