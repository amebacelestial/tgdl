[tgdl](../README.md) › [Documentation](README.md)

# Development

The program is the Python project in `tgdl-py/` (Python 3.12+, managed with
[uv](https://docs.astral.sh/uv/)). Its module contracts and design rules are in
[ARCHITECTURE.md](../tgdl-py/ARCHITECTURE.md); the patched TDLib build is in
[tdlib-stream](../tdlib-stream/README.md).

## Checks

Run from `tgdl-py/`; all of them pass before a change is done:

```powershell
uv run pytest -o addopts="" -q  # tests (fully offline; Telegram is faked)
uv run ruff check .
uv run ruff format --check .
uv run mypy
```

The tests never reach Telegram or Google: they use fakes (`tests/ui_app/ui_fakes.py`,
`tests/drive/drive_fakes.py`). `tests/meta/test_docs.py` keeps this documentation honest: every
relative link and anchor resolves, every pointer the program prints to a page of it names a
section that exists, every `tgdl` command and option it shows exists, and the README stays short.

`uv run python tools/index_snapshot.py --folder <dumps>` compares the indexing of a private set
of real channel dumps with their validated result. It must stay identical unless an indexing
change is meant.

## Documenting a change

- **One subject, one page.** [The index](README.md) says which page holds what. A new fact goes in
  the page of its subject, next to the text it qualifies. The root README holds only what a new
  user needs for a first download, in 150 lines at most.
- **Pointers from the program.** A text the program prints that sends the user to the
  documentation names a constant of `tgdl/docref.py`, never a literal: add
  `DocRef("docs/drive.md", "Setup", "step 1")` there and use it in an f-string; it prints as
  `docs/drive.md › Setup, step 1` (the page from the root of the repository, then the heading as
  it reads). Comments and docstrings name a section the same way.
- **A new page** is linked from the index, starts with the way back
  (`[tgdl](../README.md) › [Documentation](README.md)`) and ends with `## See also`. New files
  are CRLF.
- **Renaming a heading** breaks the links to its anchor and the pointers that name it: update
  them and `tgdl/docref.py` in the same change.
- **What `tests/meta/test_docs.py` demands**: every relative link and `#anchor` of the README, the
  pages, `tgdl-py/README.md`, ARCHITECTURE.md and `tdlib-stream/README.md` resolves (GitHub's
  anchor rule); every `DocRef` names a heading that exists, and no other program text names a
  page; every `page.md › heading` in a comment, a docstring or a page starts with a heading that
  exists; every `tgdl` command and option shown in the README and the pages exists in the parser,
  for the command it follows; the README stays within 150 lines; every page is in the index and
  starts with the way back. `tests/ui_app/test_ui_status.py` also reads the `tgdl status` section
  of [status-and-doctor.md](status-and-doctor.md) for every value its `--json` can write.

## Continuous integration

[`.github/workflows/ci.yml`](../.github/workflows/ci.yml) runs on every push and pull request,
on Windows, with Python 3.12 and 3.14: `uv sync --locked`, then the four checks above. The
index snapshot is not part of it: it needs the private channel dumps, which are not in the
repository. Run it by hand where the dumps are.

## See also

- [ARCHITECTURE.md](../tgdl-py/ARCHITECTURE.md) — the module contracts.
- [tdlib-stream/README.md](../tdlib-stream/README.md) — building and checking the patched TDLib.
- [Documentation index](README.md) — the user documentation.
