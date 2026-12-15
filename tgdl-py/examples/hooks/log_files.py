"""tgdl hook example: append one line per downloaded file to a log file.

Use it for the "file" event. In config.json (Windows; on Linux and macOS the interpreter is
.venv/bin/python):

    "hooks": {
        "file": [".venv/Scripts/python.exe", "examples/hooks/log_files.py", "data/logs/files.log"]
    }

The last item is the log file (relative paths are relative to the tgdl-py folder, where tgdl
runs its hooks); without it the lines go to data/logs/downloaded-files.log. Each line is

    2026-12-14T21:03:10Z <tab> channel title <tab> path inside the channel folder <tab> size

How it is safe by construction:
- the event comes as JSON on standard input and is read as JSON: nothing is ever handed to a
  shell or pasted into a command;
- the titles and names in it were written by strangers: control characters, line breaks and
  the invisible characters that reorder text (U+202E...) are taken out before they are
  written, so a name can neither add a line to the log nor disguise itself when the log is
  shown in a terminal.
"""

import json
import sys
import unicodedata
from pathlib import Path

DEFAULT_LOG = Path("data") / "logs" / "downloaded-files.log"


def clean(value: object) -> str:
    """One line of visible text: control and format characters become spaces."""
    text = "".join(" " if unicodedata.category(ch).startswith("C") else ch for ch in str(value or ""))
    return " ".join(text.split())


def main() -> int:
    # Bytes in, JSON out: tgdl writes ASCII-only JSON, so no text encoding can get in the way.
    event = json.loads(sys.stdin.buffer.read())
    if event.get("version") != 1 or event.get("event") != "file":
        return 0  # not an event this script knows: nothing to do, and not an error
    log_file = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_LOG
    file = event["file"]
    where = file["relative_path"]
    if file.get("drive") and file["drive"].get("url"):
        where += " (" + file["drive"]["url"] + ")"
    line = "\t".join(
        [
            clean(event.get("time")),
            clean(event["chat"]["title"]),
            clean(where),
            str(int(file.get("size") or 0)),
        ]
    )
    log_file.parent.mkdir(parents=True, exist_ok=True)
    with log_file.open("a", encoding="utf-8") as handle:  # tgdl runs one hook at a time
        handle.write(line + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
