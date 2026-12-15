"""The documentation stays true to the files around it and to the program.

- Every relative link of the Markdown pages points to a file that exists, and every ``#anchor``
  to a heading of that file, by GitHub's rule for anchors (`github_anchor`, tested here too).
- Every pointer the program prints (`tgdl.docref`) names a page and a heading that exist, and no
  other text of the program names a page of the documentation.
- Every pointer of the form ``page › heading`` in a comment, a docstring or a page names a
  heading that exists.
- Every ``tgdl COMMAND`` and every ``--option`` the user's pages show exists in the parser, so an
  option that is renamed or removed fails here, not in the reader's terminal.
- The README stays short, and every page of ``docs/`` is in its index and leads back to it.

Pure Python: the pages are read as text, with what GitHub's Markdown needs for these checks.
"""

from __future__ import annotations

import argparse
import ast
import re
import unicodedata
from collections.abc import Iterator
from functools import cache
from pathlib import Path

import pytest

from tgdl import cli, docref

REPO = Path(__file__).resolve().parents[3]
TGDL_PY = REPO / "tgdl-py"
DOCS = REPO / "docs"
README = REPO / "README.md"
#: The pages the user reads: their commands and options are checked against the parser.
USER_PAGES = [README, *sorted(DOCS.glob("*.md"))]
#: Every page whose links are checked.
PAGES = [*USER_PAGES, TGDL_PY / "README.md", TGDL_PY / "ARCHITECTURE.md", REPO / "tdlib-stream" / "README.md"]
#: The README is the first screen of the repository: what a new user needs, and no more.
README_MAX_LINES = 150
#: Where comments, docstrings and pages may name a section as ``page › heading``.
POINTER_SOURCES = [
    *sorted((TGDL_PY / "src").rglob("*.py")),
    *sorted((TGDL_PY / "tests").rglob("*.py")),
    *sorted((TGDL_PY / "tools").rglob("*.py")),
    *sorted(p for p in (TGDL_PY / "examples").rglob("*") if p.suffix in (".py", ".ps1", ".sh")),
    *PAGES,
]

FENCE = re.compile(r"^\s*(`{3,}|~{3,})")
HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
CODE_SPAN = re.compile(r"(`+)(.+?)\1", re.DOTALL)
LINK = re.compile(r"!?\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
#: A section named as ``page › heading``, the page being ``docs/<name>.md`` or the README.
POINTER = re.compile(r"(?P<page>(?:docs/[\w.-]+|README)\.md) › (?P<rest>[^\n]*)")
#: The pointers written before the documentation was split: the README, then the section.
OLD_POINTER = re.compile(r"\bREADME(?: › |, \*[A-Z])")
#: Where a command line of tgdl starts inside a piece of code.
INVOCATION = re.compile(r"(?:^\s*|\brun\s+|\|\s*)tgdl(?=\s|$)")
TOKEN = re.compile(r"\"[^\"]*\"|'[^']*'|\S+")
LONG_OPTION = re.compile(r"--[a-z][a-z0-9-]*")
SHORT_OPTION = re.compile(r"(?<![\w-])-[a-zA-Z](?![\w-])")
STOP_TOKENS = {">", ">>", "2>&1", ";", "&&", "||"}


# ─── Reading Markdown ─────────────────────────────────────────


def shown(path: Path) -> str:
    try:
        return path.relative_to(REPO).as_posix()
    except ValueError:
        return str(path)


def split_fences(text: str) -> tuple[list[str], list[str]]:
    """The page's lines with the fenced code blocks blanked out, and the lines of those blocks."""
    prose: list[str] = []
    code: list[str] = []
    fence = ""
    for line in text.splitlines():
        found = FENCE.match(line)
        if fence:
            if found and found.group(1)[0] == fence[0] and len(found.group(1)) >= len(fence):
                fence = ""
            else:
                code.append(line)
            prose.append("")
        elif found:
            fence = found.group(1)
            prose.append("")
        else:
            prose.append(line)
    return prose, code


def plain(text: str) -> str:
    """A heading as it reads: code spans, links and emphasis without their markup."""
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = CODE_SPAN.sub(lambda m: m.group(2).strip(), text)
    return re.sub(r"(\*\*|\*)(.+?)\1", r"\2", text).strip()


def headings(page: Path) -> list[str]:
    prose, _ = split_fences(page.read_text(encoding="utf-8"))
    return [plain(m.group(2)) for line in prose if (m := HEADING.match(line))]


def github_anchor(text: str) -> str:
    """The anchor GitHub gives a heading (github-slugger): lower case; letters, digits, marks,
    ``-`` and ``_`` kept; every space a ``-``; everything else (punctuation, symbols, emoji)
    dropped."""
    out = []
    for ch in text.lower():
        if ch == " ":
            out.append("-")
        elif ch in "-_" or unicodedata.category(ch)[0] in "LNM":
            out.append(ch)
    return "".join(out)


def anchors(page: Path) -> set[str]:
    """Every anchor of a page: a heading's, then ``-1``, ``-2``… for the same heading again."""
    seen: dict[str, int] = {}
    found = set()
    for title in headings(page):
        slug = github_anchor(title)
        count = seen.get(slug, 0)
        seen[slug] = count + 1
        found.add(slug if count == 0 else f"{slug}-{count}")
    return found


def links(page: Path) -> Iterator[str]:
    prose, _ = split_fences(page.read_text(encoding="utf-8"))
    text = CODE_SPAN.sub("", "\n".join(prose))
    for match in LINK.finditer(text):
        yield match.group(1)


def code_fragments(page: Path) -> Iterator[str]:
    """Every piece of code of a page: each inline code span (on one line, ``\\|`` of a table
    read as ``|``) and each line of a code block."""
    prose, code = split_fences(page.read_text(encoding="utf-8"))
    for match in CODE_SPAN.finditer("\n".join(prose)):
        yield " ".join(match.group(2).split()).replace("\\|", "|")
    yield from code


# ─── The parser ───────────────────────────────────────────────


@cache
def parser_options() -> tuple[dict[str, argparse.Action], dict[str, dict[str, argparse.Action]]]:
    """The global options, and the options of each command."""
    parser = cli.build_parser()
    commands = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    return dict(parser._option_string_actions), {
        name: dict(sub._option_string_actions) for name, sub in commands.choices.items()
    }


def takes_value(action: argparse.Action) -> bool:
    return action.nargs != 0


def option_problems(fragment: str) -> list[str]:
    """What a piece of code shows of tgdl that the parser does not have."""
    global_options, commands = parser_options()
    every_option = set(global_options).union(*commands.values())
    problems: list[str] = []
    comment = next((m.start() for m in TOKEN.finditer(fragment) if m.group(0).startswith("#")), None)
    fragment = fragment[:comment].rstrip()  # what follows a shell comment is not run
    starts = [m.end() for m in INVOCATION.finditer(fragment)]
    if not starts and fragment.lstrip("[").startswith("-"):
        problems += [
            f"{o} is no option of tgdl" for o in LONG_OPTION.findall(fragment) if o not in every_option
        ]
    for start in starts:
        command: str | None = None
        skip = False
        depth = 0
        for token in TOKEN.findall(fragment[start:]):
            if skip:
                skip = False
                continue
            if token.startswith("#") or token in STOP_TOKENS or token.startswith(">"):
                break
            if token == "|" and depth == 0:
                break
            depth += token.count("[") - token.count("]")
            bare = token.strip("[]().,")
            if bare.startswith("-") and not re.match(r"-\d", bare):
                for option in LONG_OPTION.findall(bare) + SHORT_OPTION.findall(bare):
                    if command is None:
                        if option not in global_options:
                            problems.append(f"{option} is no global option of tgdl (in {fragment!r})")
                        elif takes_value(global_options[option]) and "=" not in bare:
                            skip = True
                    elif command == "*":
                        if option not in every_option:
                            problems.append(f"{option} is no option of tgdl (in {fragment!r})")
                    elif option not in commands[command]:
                        problems.append(f"{option} is no option of `tgdl {command}` (in {fragment!r})")
            elif command is None:
                if re.fullmatch(r"[a-z][a-z-]*", bare):
                    if bare not in commands:
                        problems.append(f"`tgdl {bare}` is no command of tgdl (in {fragment!r})")
                        break
                    command = bare
                else:
                    command = "*"  # a placeholder (COMMAND, …): the options are checked against all
    return problems


# ─── The anchor rule ──────────────────────────────────────────


@pytest.mark.parametrize(
    ("heading", "anchor"),
    [
        ("What is downloaded: `tgdl status`", "what-is-downloaded-tgdl-status"),
        ("tgdl — Telegram channel downloader", "tgdl--telegram-channel-downloader"),
        ("Setup, step 1", "setup-step-1"),
        ("tgdl status --json", "tgdl-status---json"),
        ("Ação rápida_2", "ação-rápida_2"),
        ("C++ & C#", "c--c"),
        ("📦 Archives", "-archives"),
        ("[Hooks](hooks.md) reference", "hooks-reference"),
    ],
)
def test_the_anchor_of_a_heading_is_githubs(heading: str, anchor: str) -> None:
    assert github_anchor(plain(heading)) == anchor


def test_a_heading_seen_again_gets_a_number(tmp_path: Path) -> None:
    page = tmp_path / "page.md"
    page.write_text(
        "# Examples\n\n```\n# not a heading\n```\n\n## Examples\n\n### Examples\n", encoding="utf-8"
    )
    assert anchors(page) == {"examples", "examples-1", "examples-2"}


# ─── Links ────────────────────────────────────────────────────


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.relative_to(REPO).as_posix())
def test_every_link_leads_somewhere(page: Path) -> None:
    broken = []
    for target in links(page):
        if SCHEME.match(target):
            continue  # https:, mailto:: not ours to check offline
        path, _, fragment = target.partition("#")
        file = (page.parent / path).resolve() if path else page
        if not file.exists():
            broken.append(f"{target}: there is no {shown(file)}")
        elif fragment and (file.suffix != ".md" or fragment not in anchors(file)):
            broken.append(f"{target}: {shown(file)} has no heading #{fragment}")
    assert not broken, f"{page.relative_to(REPO).as_posix()}: " + "; ".join(broken)


# ─── Pointers ─────────────────────────────────────────────────


def test_every_pointer_of_the_program_names_a_section_that_exists() -> None:
    refs = docref.all_refs()
    assert refs
    for name, ref in refs.items():
        page = REPO / ref.page
        assert page.is_file(), f"docref.{name}: there is no {ref.page}"
        assert ref.section in headings(page), f"docref.{name}: {ref.page} has no heading {ref.section!r}"
    assert str(docref.DRIVE_LIBRARY) == "docs/drive.md › Setup, step 1"


def test_the_program_names_the_documentation_only_through_docref() -> None:
    """A text the program prints (any string that is not a docstring) never names a page of the
    documentation by itself: `tgdl.docref` does, so that the test above sees every pointer."""
    found = []
    for path in sorted((TGDL_PY / "src" / "tgdl").rglob("*.py")):
        if path.name == "docref.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        statements = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in statements
                and ("README" in node.value or re.search(r"\bdocs/[\w.-]+\.md", node.value))
            ):
                found.append(f"{path.relative_to(TGDL_PY).as_posix()}:{node.lineno}: {node.value!r}")
    assert not found, "use a tgdl.docref pointer: " + "; ".join(found)


def test_every_pointer_in_comments_and_pages_names_a_section_that_exists() -> None:
    broken = []
    for source in POINTER_SOURCES:
        text = source.read_text(encoding="utf-8")
        where = source.relative_to(REPO).as_posix()
        broken += [f"{where}: old pointer {m.group(0)!r}" for m in OLD_POINTER.finditer(text)]
        for match in POINTER.finditer(text):
            page = REPO / match.group("page")
            rest = plain(match.group("rest").replace("``", "`"))
            if not page.is_file():
                broken.append(f"{where}: there is no {match.group('page')}")
            elif not any(rest.startswith(title) for title in headings(page)):
                broken.append(f"{where}: {match.group('page')} has no heading that starts {rest!r}")
        for mention in re.findall(r"(?<![\w./-])docs/[\w-]+\.md", text):
            if not (REPO / mention).is_file():
                broken.append(f"{where}: there is no {mention}")
    assert not broken, "; ".join(broken)


# ─── Commands and options ─────────────────────────────────────


def test_the_checker_finds_what_the_parser_does_not_have() -> None:
    assert option_problems("uv run tgdl download CHAT --since DATE --yes") == []
    assert (
        option_problems("uv run tgdl --root D:\\data sync --list   # the --frobnicate here is a comment")
        == []
    )
    assert option_problems("tgdl menu [--no-tag-search | --verify-all-tags] [--drive | --local]") == []
    assert option_problems("--no-space-check") == []
    assert option_problems("another tgdl is running (tgdl menu, process 4242)") == []
    assert option_problems("uv run tgdl downlaod CHAT") == [
        "`tgdl downlaod` is no command of tgdl (in 'uv run tgdl downlaod CHAT')"
    ]
    assert option_problems("tgdl sync --fix") == ["--fix is no option of `tgdl sync` (in 'tgdl sync --fix')"]
    assert option_problems("cat list.txt | tgdl download --from-files -") != []
    assert option_problems("--no-such-option") == ["--no-such-option is no option of tgdl"]


@pytest.mark.parametrize("page", USER_PAGES, ids=lambda p: p.relative_to(REPO).as_posix())
def test_every_command_and_option_shown_exists(page: Path) -> None:
    problems = [problem for fragment in code_fragments(page) for problem in option_problems(fragment)]
    assert not problems, f"{page.relative_to(REPO).as_posix()}: " + "; ".join(problems)


# ─── Shape ────────────────────────────────────────────────────


def test_the_readme_stays_short() -> None:
    lines = README.read_text(encoding="utf-8").splitlines()
    assert len(lines) <= README_MAX_LINES, f"README.md has {len(lines)} lines; move the details to docs/"


def test_every_page_is_in_the_index_and_leads_back_to_it() -> None:
    index = DOCS / "README.md"
    listed = {Path(target.partition("#")[0]).name for target in links(index)}
    for page in sorted(DOCS.glob("*.md")):
        if page == index:
            continue
        assert page.name in listed, f"docs/README.md does not list {page.name}"
        first = page.read_text(encoding="utf-8").lstrip().splitlines()[0]
        assert "(README.md)" in first, f"{page.name} does not start with the way back to the index"
