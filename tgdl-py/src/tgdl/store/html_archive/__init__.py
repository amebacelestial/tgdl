"""The browsable offline copy of a channel: static HTML pages next to the downloaded files.

`export_html` is the ``html`` export format (`tgdl.store.catalog.export_all`). The modules:

- `markup` — the escaping contexts (text, attributes, URLs, JSON data) and the
  Content-Security-Policy; every value reaches a page through it.
- `text` — a message's text with its formatting entities (UTF-16 offsets).
- `build` — the pages, from the channel's data (pure, deterministic).
- `files` — where each file is (disk, manifest), atomic writing and stale-page cleanup.
- `assets` — the stylesheet and the search script.
"""

from tgdl.store.html_archive.build import (
    ENTRY_FILE_NAME,
    Archive,
    FileLocation,
    FileState,
    RemoteFolder,
    build_archive,
)
from tgdl.store.html_archive.files import (
    LIST_FILE_NAME,
    PAGES_DIR_NAME,
    ArchiveError,
    WriteReport,
    export_html,
    locate_files,
    pages_dir,
    write_archive,
)

__all__ = [
    "ENTRY_FILE_NAME",
    "LIST_FILE_NAME",
    "PAGES_DIR_NAME",
    "Archive",
    "ArchiveError",
    "FileLocation",
    "FileState",
    "RemoteFolder",
    "WriteReport",
    "build_archive",
    "export_html",
    "locate_files",
    "pages_dir",
    "write_archive",
]
