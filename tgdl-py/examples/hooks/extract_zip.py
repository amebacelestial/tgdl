"""tgdl hook example: extract each downloaded .zip archive next to itself, safely.

Use it for the "file" event. In config.json (Windows; on Linux and macOS the interpreter is
.venv/bin/python):

    "hooks": {
        "file": [".venv/Scripts/python.exe", "examples/hooks/extract_zip.py"],
        "timeout": {"file": 1800}
    }

"Photos 2024.zip" is extracted into the new folder "Photos 2024 (unzipped)" beside it. Files sent
to Google Drive are not on this computer, so they are left alone; so are split archives
(.zip.001, .z01) and archives of other formats.

An archive comes from a stranger, and its member names can point anywhere: "../../x",
"/etc/x", "C:/Windows/x", "CON", "name.txt:stream". This script:
- extracts into a folder that does not exist yet: first a hidden temporary folder, renamed
  when everything is out, so the final folder is never half full; an archive that was
  already extracted (the folder exists) is left alone, so running it twice is harmless;
- accepts a member only when every part of its name is an ordinary file name: no absolute
  paths, drive letters, "..", empty parts, reserved Windows names, characters Windows
  forbids, or names ending in a dot or a space; and checks again that the resolved target is
  inside the folder ("zip slip");
- never overwrites anything (files are created with exclusive mode), never follows or creates
  links (link members are skipped), skips encrypted members and ".part" names (tgdl's own
  unfinished downloads end in ".part");
- refuses archives that would expand absurdly (zip bombs): too many members, too many bytes,
  or too high a compression ratio, and checks the real size of every member while writing.
Nothing is ever passed to a shell. Exit code 0: extracted, or nothing to do; 1: refused or
failed (tgdl counts the run as failed and its session log has this script's output).
"""

import json
import os
import re
import shutil
import stat
import sys
import unicodedata
import zipfile
from pathlib import Path

MAX_MEMBERS = 10_000
MAX_TOTAL = 20 * 1024**3  # bytes once extracted
MAX_RATIO = 200  # extracted size / compressed size, over the whole archive
CHUNK = 1024 * 1024
# The devices Windows opens whatever the folder and the extension ("CONOUT$.txt" is the console).
RESERVED = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {
    f"{p}{n}" for p in ("COM", "LPT") for n in "123456789\u00b9\u00b2\u00b3"
}
FORBIDDEN = re.compile(r'[<>:"|?*\x00-\x1f]')


def shown(text: str) -> str:
    """A name as it may be printed: invisible and control characters become "?"."""
    return "".join("?" if unicodedata.category(ch).startswith("C") else ch for ch in text)


def safe_parts(name: str) -> list[str] | None:
    """The parts of a member name when every one is an ordinary file name, else None."""
    name = name.replace("\\", "/")
    if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        return None  # absolute, or a drive letter
    parts = [part for part in name.split("/") if part != ""]
    if not parts:
        return None
    for part in parts:
        if part in (".", "..") or FORBIDDEN.search(part) or part.endswith((".", " ")):
            return None
        if part.split(".")[0].strip().upper() in RESERVED:
            return None
    return parts


def is_link(info: zipfile.ZipInfo) -> bool:
    return stat.S_ISLNK(info.external_attr >> 16)


def check_sizes(archive: zipfile.ZipFile) -> str:
    """Why the archive is refused as a whole, or ""."""
    members = archive.infolist()
    if len(members) > MAX_MEMBERS:
        return f"{len(members)} members (at most {MAX_MEMBERS})"
    total = sum(info.file_size for info in members)
    packed = sum(info.compress_size for info in members)
    if total > MAX_TOTAL:
        return f"{total} bytes once extracted (at most {MAX_TOTAL})"
    if total > 10 * CHUNK and total > MAX_RATIO * max(packed, 1):
        return f"compression ratio over {MAX_RATIO}:1 (a zip bomb?)"
    return ""


def copy_member(archive: zipfile.ZipFile, info: zipfile.ZipInfo, target: Path) -> None:
    """Write one member to a new file; never more bytes than the archive declares."""
    written = 0
    with archive.open(info) as source, target.open("xb") as output:  # "x": never overwrite
        while chunk := source.read(CHUNK):
            written += len(chunk)
            if written > info.file_size:
                raise ValueError(f"{shown(info.filename)} is larger than the archive says")
            output.write(chunk)


def extract(archive_path: Path, folder: Path) -> int:
    """Extract into `folder` (must not exist) through a temporary folder; returns the exit code."""
    temporary = folder.with_name(f".{folder.name}.{os.getpid()}.tmp")
    with zipfile.ZipFile(archive_path) as archive:
        refused = check_sizes(archive)
        if refused:
            print(f"Not extracted: {shown(archive_path.name)} has {refused}.")
            return 1
        temporary.mkdir()
        root = temporary.resolve()
        skipped = 0
        try:
            for info in archive.infolist():
                parts = safe_parts(info.filename)
                reason = ""
                if parts is None:
                    reason = "unsafe name"
                elif is_link(info):
                    reason = "a link"
                elif info.flag_bits & 0x1:
                    reason = "encrypted"
                elif not info.is_dir() and parts[-1].lower().endswith(".part"):
                    reason = "a .part name"
                if reason:
                    skipped += 1
                    print(f"Skipped {shown(info.filename)!r}: {reason}.")
                    continue
                assert parts is not None
                target = root.joinpath(*parts)
                if os.path.commonpath([root, target.resolve()]) != str(root):  # zip slip, again
                    skipped += 1
                    print(f"Skipped {shown(info.filename)!r}: outside the folder.")
                    continue
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                try:
                    copy_member(archive, info, target)
                except FileExistsError:
                    skipped += 1
                    print(f"Skipped {shown(info.filename)!r}: a file of that name is already there.")
            if folder.exists():
                raise FileExistsError(f"{shown(folder.name)} appeared meanwhile")
            temporary.rename(folder)
        except BaseException:
            shutil.rmtree(temporary, ignore_errors=True)  # only what this run extracted
            raise
    done = f"Extracted {shown(archive_path.name)} into {shown(folder.name)}"
    print(done + (f" ({skipped} skipped)." if skipped else "."))
    return 0


def main() -> int:
    # What this prints ends up in tgdl's session log, which reads it as UTF-8.
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    event = json.loads(sys.stdin.buffer.read())  # ASCII-only JSON: no encoding question
    if event.get("version") != 1 or event.get("event") != "file":
        return 0
    path = event["file"].get("path")  # None for a file on Google Drive
    if not path or not path.lower().endswith(".zip"):
        return 0
    archive_path = Path(path)
    if not archive_path.is_file():
        print(f"{shown(archive_path.name)} is no longer there.")
        return 1
    folder = archive_path.with_name(archive_path.name[: -len(".zip")] + " (unzipped)")
    if folder.exists():
        return 0  # extracted before
    try:
        return extract(archive_path, folder)
    except (zipfile.BadZipFile, ValueError, OSError, RuntimeError, NotImplementedError) as exc:
        print(f"Not extracted: {shown(archive_path.name)}: {shown(str(exc))}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
