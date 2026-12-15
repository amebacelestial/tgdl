"""Pointers from what the program prints to the documentation.

A text that sends the user to the documentation names the page and its section in one form,
``docs/drive.md › Setup, step 1``: the page's path from the root of the repository, then the
heading as it reads on the page, then, when needed, a detail inside it. Every such pointer is a
`DocRef` defined here and printed with ``str()`` or an f-string, never typed as a literal, so
that ``tests/meta/test_docs.py`` checks each one against the pages: a page that moves or a
heading that is renamed fails the tests instead of sending the user nowhere.

This module imports nothing: `tgdl.cli` builds its help from it before anything else is loaded.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class DocRef:
    """A section of a page of the documentation."""

    #: The page, relative to the root of the repository (``docs/drive.md``, ``README.md``).
    page: str
    #: A heading of that page, as it reads (Markdown markup left out).
    section: str
    #: What to look for inside the section (``step 1``), or "".
    detail: str = ""

    def __str__(self) -> str:
        where = f"{self.page} › {self.section}"
        return f"{where}, {self.detail}" if self.detail else where


REQUIREMENTS = DocRef("README.md", "Requirements")
CREDENTIALS = DocRef("docs/configuration.md", "Credentials")
SETTINGS = DocRef("docs/configuration.md", "Settings")
DRIVE_SETUP = DocRef("docs/drive.md", "Setup")
DRIVE_LIBRARY = DocRef("docs/drive.md", "Setup", "step 1")
HOOKS = DocRef("docs/hooks.md", "Configuration")
LONG_PATHS = DocRef("docs/troubleshooting.md", "Windows and the terminal")
STATUS_JSON = DocRef("docs/status-and-doctor.md", "tgdl status --json")
DOCTOR_JSON = DocRef("docs/status-and-doctor.md", "tgdl doctor --json")


def all_refs() -> dict[str, DocRef]:
    """Every pointer of this module, by name."""
    return {name: value for name, value in globals().items() if isinstance(value, DocRef)}
