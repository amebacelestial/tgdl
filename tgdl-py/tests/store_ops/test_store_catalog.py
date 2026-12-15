from __future__ import annotations

import csv
import dataclasses
import json
import sqlite3
from pathlib import Path

import pytest

from factories import doc, video
from tgdl.models import ChannelInfo, Context, Entry, EntryStatus, IndexResult, TocNode
from tgdl.store import catalog
from tgdl.store.catalog import (
    SearchHit,
    build_fts_query,
    export_all,
    export_csv,
    export_json,
    export_markdown,
    export_sqlite,
    fold,
    human_size,
    render_markdown,
    search,
)

from .builders import M1, M2, fixture_result, strategy

CHAT = -1009876543210


@pytest.fixture
def channel(tmp_path: Path) -> tuple[Path, ChannelInfo, list, IndexResult]:
    cdir = tmp_path / "export" / str(CHAT)
    info, messages, result = fixture_result(cdir)
    return cdir, info, messages, result


def with_toc(result: IndexResult) -> IndexResult:
    toc = TocNode(
        "Canal",
        children=[
            TocNode(M1, msg_id=1048576, media_ids=[2097152], children=[TocNode("Faixa *bônus*")]),
            TocNode(M2, media_ids=[3145728, 4194304]),
        ],
    )
    return dataclasses.replace(result, strategy=dataclasses.replace(result.strategy, toc=toc))


# ─── Markdown ─────────────────────────────────────────────────


def test_markdown(channel) -> None:
    cdir, info, _, result = channel
    path = export_markdown(result, cdir, info.title)
    assert path == cdir / "INDEX.md"
    md = path.read_text(encoding="utf-8")
    lines = md.splitlines()
    assert lines[0] == "# Clube de Música Clássica"
    assert "Table of contents (hierarchical) (`toc_hierarchical`, structured layout, score 0.91)" in md
    assert "- **Files:** 4 — 1 downloaded, 1 partial, 2 pending" in md
    assert "- **Skipped duplicates:** 1" in md
    assert f"## 📁 {M1}" in lines and f"## 📁 {M2}" in lines and "### 📁 material" in lines
    assert "## 📁 \\_extras" in lines  # markdown-escaped
    assert "- ✅ 01. Serenata em violões acústicos.mp4 (1000 B)" in lines
    assert "- ⚠️ 01. Músicas e cânticos.mp4 (2.0 KB)" in lines
    assert "- ⬜ letras\\_estudio.pdf (500 B)" in lines
    assert "*2 files · 2.4 KB*" in lines  # M2 totals (2000 + 500)
    assert lines.index(f"## 📁 {M1}") < lines.index(f"## 📁 {M2}") < lines.index("### 📁 material")
    assert "Table of contents" not in md.split("Legend:")[1]  # no TOC section without a toc


def test_markdown_toc_section(channel) -> None:
    cdir, info, _, result = channel
    md = render_markdown(with_toc(result), cdir, info.title)
    section = md.split("## Table of contents\n\n", 1)[1].split("\n\n", 1)[0].splitlines()
    assert section == [
        f"- {M1} (1 file)",
        "  - Faixa \\*bônus\\*",
        f"- {M2} (2 files)",
    ]


def test_markdown_deep_and_empty(tmp_path: Path) -> None:
    cdir = tmp_path / "c"
    parts = [f"L{i}" for i in range(1, 9)]
    entry = Entry(video("x", size=0), Context(folders=tuple(parts)), cdir.joinpath(*parts, "x.mp4"))
    result = IndexResult([entry], strategy("by_date"), [])
    md = render_markdown(result, cdir)
    assert md.startswith("# c\n")
    assert "###### 📁 L5" in md and "###### 📁 L5/L6" in md and "###### 📁 L5/L6/L7/L8" in md
    assert "- ⬜ x.mp4\n" in md  # no size when unknown
    empty = render_markdown(IndexResult([], strategy(), []), cdir, "T")
    assert "No files matched" in empty


# ─── JSON / CSV ───────────────────────────────────────────────


def test_json(channel) -> None:
    cdir, info, _, result = channel
    data = json.loads(export_json(with_toc(result), cdir, info).read_text(encoding="utf-8"))
    assert {
        "format",
        "generated_at",
        "channel",
        "strategy",
        "candidates",
        "toc",
        "summary",
        "entries",
    } <= set(data)
    assert data["channel"]["title"] == "Clube de Música Clássica"
    assert data["strategy"]["id"] == "toc_hierarchical"
    assert data["strategy"]["stats"]["ids"] == [1, 3]  # sets become sorted lists
    assert [c["id"] for c in data["candidates"]] == ["toc_hierarchical", "linear"]
    assert data["summary"]["entries"] == 4 and data["summary"]["done"] == 1
    assert data["summary"]["partial"] == 1 and data["summary"]["duplicates"] == 1
    assert data["toc"]["children"][0]["title"] == M1
    assert data["toc"]["children"][0]["children"][0]["title"] == "Faixa *bônus*"
    assert data["toc"]["children"][1]["media_ids"] == [3145728, 4194304]
    first = data["entries"][0]
    assert {"msg_id", "date", "path", "status", "size", "caption", "folders", "text"} <= set(first)
    assert first["path"] == f"{M1}/01. Serenata em violões acústicos.mp4"
    assert first["folders"] == [M1] and first["status"] == "done"
    assert first["date"].endswith("Z") and first["text"].startswith("Faixa 01")
    assert json.loads(export_json(result, cdir).read_text(encoding="utf-8"))["toc"] is None


def test_csv(channel) -> None:
    cdir, _, _, result = channel
    path = export_csv(result, cdir)
    assert path.read_bytes().startswith(b"\xef\xbb\xbf")
    with path.open(encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 4
    assert rows[0]["path"] == f"{M1}/01. Serenata em violões acústicos.mp4"
    assert rows[1]["status"] == "partial" and rows[1]["folders"] == M2
    assert rows[2]["file_name"] == "letras_estudio.pdf"


def test_export_all(channel) -> None:
    cdir, info, messages, result = channel
    out = export_all(result, cdir, messages, info, formats=("md", "csv"))
    assert set(out) == {"md", "csv"} and all(p.is_file() for p in out.values())
    with pytest.raises(ValueError, match="pdf"):
        export_all(result, cdir, formats=("pdf",))


# ─── SQLite + search ──────────────────────────────────────────


def test_sqlite_tables_and_idempotence(channel) -> None:
    cdir, info, messages, result = channel
    result = with_toc(result)
    path = export_sqlite(result, cdir, messages, info)
    assert path == cdir / ".tgdl" / "catalog.sqlite"
    export_sqlite(result, cdir, messages, info)  # rebuild
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT count(*) FROM messages").fetchone()[0] == len(messages) == 6
        assert conn.execute("SELECT count(*) FROM entries").fetchone()[0] == 4
        assert conn.execute("SELECT chat_id, title, strategy FROM channel").fetchall() == [
            (CHAT, "Clube de Música Clássica", "toc_hierarchical")
        ]
        if catalog.fts5_available():
            assert conn.execute("SELECT count(*) FROM fts").fetchone()[0] == 6  # photo: by file name
        toc = conn.execute("SELECT id, parent_id, title, msg_id, position FROM toc ORDER BY id").fetchall()
        assert toc == [
            (1, None, "Canal", None, 0),
            (2, 1, M1, 1048576, 0),
            (3, 2, "Faixa *bônus*", None, 0),
            (4, 1, M2, None, 1),
        ]
        assert conn.execute("SELECT toc_id FROM toc_media WHERE msg_id = 4194304").fetchone() == (4,)
    export_sqlite(result, cdir)  # without messages/info: still valid
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT count(*) FROM messages").fetchone()[0] == 4
        assert conn.execute("SELECT chat_id, title FROM channel").fetchone() == (CHAT, str(CHAT))


def test_search_accent_insensitive(channel) -> None:
    cdir, info, messages, result = channel
    export_sqlite(result, cdir, messages, info)
    export_dir = cdir.parent
    for q in ("acusticos", "Acústicos", "ACUSTICOS", "acús"):
        hits = search(export_dir, q)
        ids = {h.msg_id for h in hits}
        assert {2097152, 5242880} <= ids, q
    hit = next(h for h in search(export_dir, "serenata") if h.msg_id == 2097152)
    assert isinstance(hit, SearchHit)
    assert hit.chat_id == CHAT and hit.chat_title == "Clube de Música Clássica"
    assert hit.path == f"{M1}/01. Serenata em violões acústicos.mp4" and hit.status == "done"
    assert hit.file_path == cdir / M1 / "01. Serenata em violões acústicos.mp4"
    assert "«" in hit.snippet and "»" in hit.snippet
    text_only = next(h for h in search(export_dir, "gravações históricas") if h.msg_id == 5242880)
    assert text_only.path == "" and text_only.status == "" and text_only.file_path is None
    # file names, folders and phrases
    assert [h.msg_id for h in search(export_dir, "letras_estudio")] == [4194304]
    assert 4194304 in {h.msg_id for h in search(export_dir, "material")}
    assert 3145728 in {h.msg_id for h in search(export_dir, '"musicas e canticos"')}
    assert search(export_dir, '"canticos musicas"') == []
    partial = next(h for h in search(export_dir, "cânticos") if h.msg_id == 3145728)
    assert partial.status == "partial"


@pytest.mark.parametrize(
    "query",
    [
        '"foo',
        "a OR",
        "OR",
        "AND NOT",
        "NEAR(",
        "*",
        "-x",
        "^acus",
        "col:val",
        "'",
        ")",
        "(",
        '"',
        '""',
        "🎬",
        "%",
        "_",
        "\\",
        "a* b*",
        "serenata OR",
        '"canções" "',
        "x" * 500,
        "'; DROP TABLE fts; --",
        "NEAR/3",
        "a NEAR/2 b",
        "\x00",
        "\x1b[2J",
        "\ud83d",  # half a surrogate pair: pasted, or passed on the command line
    ],
)
def test_tricky_queries_do_not_crash(channel, query: str) -> None:
    cdir, info, messages, result = channel
    export_sqlite(result, cdir, messages, info)
    hits = search(cdir.parent, query)
    assert isinstance(hits, list)


def test_tricky_queries_still_match(channel) -> None:
    cdir, info, messages, result = channel
    export_sqlite(result, cdir, messages, info)
    assert 2097152 in {h.msg_id for h in search(cdir.parent, '"serenata')}
    assert 2097152 in {h.msg_id for h in search(cdir.parent, "serenata OR")}
    assert search(cdir.parent, "   ") == [] and search(cdir.parent, "serenata", limit=0) == []


def test_search_like_fallback(channel, monkeypatch: pytest.MonkeyPatch) -> None:
    cdir, info, messages, result = channel
    monkeypatch.setattr(catalog, "fts5_available", lambda: False)
    export_sqlite(result, cdir, messages, info)
    with sqlite3.connect(cdir / ".tgdl" / "catalog.sqlite") as conn:
        assert conn.execute("SELECT fts FROM channel").fetchone() == (0,)
        assert conn.execute("SELECT count(*) FROM sqlite_master WHERE name = 'fts'").fetchone() == (0,)
    hits = search(cdir.parent, "ACUSTICOS")
    assert {h.msg_id for h in hits} == {2097152, 5242880}
    serenata = next(h for h in hits if h.msg_id == 2097152)
    assert "«acústicos»" in serenata.snippet and serenata.status == "done"
    assert [h.msg_id for h in search(cdir.parent, "letras_estudio")] == [4194304]
    assert search(cdir.parent, '"foo') == []
    assert search(cdir.parent, "%") == []


def test_search_multiple_channels_and_filter(channel, tmp_path: Path) -> None:
    cdir, info, messages, result = channel
    export_sqlite(result, cdir, messages, info)
    other_dir = cdir.parent / "-100555"
    other = Entry(
        dataclasses.replace(video("Violões acústicos revisão"), chat_id=-100555),
        Context(),
        other_dir / "_extras" / "rev.mp4",
    )
    export_sqlite(IndexResult([other], strategy(), []), other_dir, info=ChannelInfo(-100555, "Outro"))
    hits = search(cdir.parent, "acústicos")
    assert {h.chat_id for h in hits} == {CHAT, -100555}
    only = search(cdir.parent, "acústicos", chat_id=-100555)
    assert [h.chat_title for h in only] == ["Outro"] and only[0].status == "pending"
    assert len(search(cdir.parent, "acústicos", limit=1)) == 1
    assert search(tmp_path / "missing", "x") == []


def test_search_reports_live_status(channel) -> None:
    cdir, info, messages, result = channel
    export_sqlite(result, cdir, messages, info)
    (cdir / M1 / "01. Serenata em violões acústicos.mp4").unlink()
    hit = next(h for h in search(cdir.parent, "serenata") if h.msg_id == 2097152)
    assert hit.status == EntryStatus.PENDING.value


def test_corrupt_catalog_is_skipped(channel) -> None:
    cdir, info, messages, result = channel
    export_sqlite(result, cdir, messages, info)
    bad = cdir.parent / "-1" / ".tgdl"
    bad.mkdir(parents=True)
    (bad / "catalog.sqlite").write_bytes(b"not a database at all" * 10)
    assert 2097152 in {h.msg_id for h in search(cdir.parent, "serenata")}


# ─── helpers ──────────────────────────────────────────────────


def test_build_fts_query() -> None:
    assert build_fts_query("foo bar") == '"foo"* "bar"*'
    assert build_fts_query('"foo bar" baz') == '"foo bar" "baz"*'
    assert build_fts_query('"foo') == '"foo"*'
    assert build_fts_query('"a b" "c') == '"a"* "b"* "c"*'  # unbalanced: plain words
    assert build_fts_query("a OR") == '"a"*'
    assert build_fts_query("a OR b") == '"a"* OR "b"*'
    assert build_fts_query("NOT x") == '"x"*'
    assert build_fts_query("x NOT y AND z") == '"x"* NOT "y"* "z"*'
    assert build_fts_query("x or y") == '"x"* "or"* "y"*'
    assert build_fts_query("NEAR(x, y)") == '"NEAR"* "x"* "y"*'
    assert build_fts_query("!!! 🎬") is None


def test_fold_and_human_size() -> None:
    assert fold("Acústicos CANÇÕES Straße") == "acusticos cancoes strasse"
    assert fold(None) == ""
    assert human_size(0) == "0 B" and human_size(512) == "512 B"
    assert human_size(1536) == "1.5 KB" and human_size(5 * 1024**2) == "5.0 MB"
    assert human_size(3 * 1024**3) == "3.00 GB"


# ─── hostile names and damaged files ──────────────────────────


def hostile_result(cdir: Path, names: list[str]) -> IndexResult:
    entries = [
        Entry(doc(name, caption, size=10), Context(folders=("Docs",), caption=caption), cdir / "Docs" / name)
        for name, caption in zip(names, names, strict=True)
    ]
    return IndexResult(entries, strategy("by_type"), [])


def test_markdown_title_cannot_add_lines_or_drive_a_terminal(tmp_path: Path) -> None:
    """A title with line breaks would start headings and list items of its own, and the file
    is read with `type` and `cat` too."""
    cdir = tmp_path / "c"
    title = "Channel\n# Injected heading\r\n- ✅ fake.pdf\u2028<b>x</b>\x1b]0;PWNED\x07 \u202egpj.exe"
    toc = TocNode("", children=[TocNode("Folder\n## Injected\x1b[2J", media_ids=[1])])
    result = hostile_result(cdir, ["a.pdf"])
    result = dataclasses.replace(result, strategy=dataclasses.replace(result.strategy, toc=toc))
    md = render_markdown(result, cdir, title)
    lines = md.splitlines()
    assert lines[0] == "# Channel # Injected heading - ✅ fake.pdf \\<b\\>x\\</b\\>\\]0;PWNED gpj.exe"
    assert "- Folder ## Injected\\[2J (1 file)" in lines
    assert not [line for line in lines[1:] if line.startswith(("# ", "## Injected", "- ✅ fake"))]
    assert not [
        ch for ch in md if ch != "\n" and (ord(ch) < 32 or 0x7F <= ord(ch) < 0xA0 or ch in "\u202e\u2028")
    ]


def test_markdown_does_not_read_entities_in_names(tmp_path: Path) -> None:
    """``&#x202e;`` in a name would be the override again once the document is rendered."""
    cdir = tmp_path / "c"
    md = render_markdown(
        hostile_result(cdir, ["photo&#x202e;gpj.exe", "Q&A &lt;b&gt;.pdf", "R&D.pdf"]), cdir, "T"
    )
    assert "- ⬜ photo\\&#x202e;gpj.exe (10 B)" in md
    assert "- ⬜ Q&A \\&lt;b\\&gt;.pdf (10 B)" in md
    assert "- ⬜ R&D.pdf (10 B)" in md  # an ordinary ampersand is left alone


FORMULAS = [
    "=cmd|' /C calc'!A0",
    "+1+1",
    "-2+3",
    "@SUM(1,2)",
    "\t=1+1",
    "\r=1+1",
    '=HYPERLINK("http://x","y")',
]


def test_csv_cells_are_never_formulas(tmp_path: Path) -> None:
    """A spreadsheet runs a cell that starts with =, +, - or @ (or a tab or a return before
    one) as a formula: such a cell gets an apostrophe in front, which makes it text."""
    cdir = tmp_path / "c"
    names = [f"{n} {f}" for n, f in enumerate(FORMULAS)]
    result = hostile_result(cdir, names)
    for entry, formula in zip(result.entries, FORMULAS, strict=True):
        entry.ctx.caption = formula
        entry.ctx.folders = (formula.strip(),)
        entry.msg = dataclasses.replace(
            entry.msg, text=formula, media=dataclasses.replace(entry.msg.media, file_name=formula)
        )
        entry.path = cdir / formula.strip().replace("|", "_").replace('"', "_").replace("/", "_") / "x.pdf"
    path = export_csv(result, cdir)
    with path.open(encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == len(FORMULAS)
    for row, formula in zip(rows, FORMULAS, strict=True):
        for column in ("path", "folders", "caption", "file_name", "text"):
            assert row[column][:1] == "'" and row[column][1:2] in "=+-@\t\r", (column, row[column])
        assert row["caption"] == row["file_name"] == row["text"] == "'" + formula
        assert row["msg_id"].isdigit() and row["size"] == "10"  # numbers stay numbers


def test_csv_keeps_ordinary_cells_as_they_are(tmp_path: Path) -> None:
    cdir = tmp_path / "c"
    names = ['line one\nline "two", with a comma', "a - b = c + d @ e", "'quoted'", "1+1", "(-1)", ""]
    result = hostile_result(cdir, ["x.pdf"] * len(names))
    for entry, name in zip(result.entries, names, strict=True):
        entry.msg = dataclasses.replace(entry.msg, text=name)
    with export_csv(result, cdir).open(encoding="utf-8-sig", newline="") as fh:
        assert [row["text"] for row in csv.DictReader(fh)] == names


def test_exports_survive_a_date_that_is_not_a_date(tmp_path: Path) -> None:
    cdir = tmp_path / "c"
    result = hostile_result(cdir, ["a.pdf", "b.pdf", "c.pdf"])
    for entry, date in zip(result.entries, (10**20, -(10**12), 1700000000), strict=True):
        entry.msg = dataclasses.replace(entry.msg, date=date)
    with export_csv(result, cdir).open(encoding="utf-8-sig", newline="") as fh:
        assert [row["date"] for row in csv.DictReader(fh)] == ["", "", "2023-11-14T22:13:20Z"]
    payload = json.loads(export_json(result, cdir).read_text(encoding="utf-8"))
    assert [e["date"] for e in payload["entries"]] == ["", "", "2023-11-14T22:13:20Z"]


@pytest.mark.parametrize("damage", ["truncated", "garbage", "header"])
def test_a_damaged_catalog_is_rebuilt(channel, damage: str, caplog: pytest.LogCaptureFixture) -> None:
    """The catalog is rebuilt from scratch on every export: a file that is not a database any
    more is replaced, instead of failing every time from then on."""
    cdir, info, messages, result = channel
    path = export_sqlite(result, cdir, messages, info)
    good = path.read_bytes()
    path.write_bytes(
        {"truncated": good[:3000], "garbage": b"not a database" * 500, "header": good[:100]}[damage]
    )
    assert search(cdir.parent, "serenata") == []
    with caplog.at_level("WARNING", logger="tgdl.store.catalog"):
        assert export_sqlite(result, cdir, iter(messages), info) == path
    assert any("damaged catalog" in r.getMessage() for r in caplog.records)
    assert 2097152 in {h.msg_id for h in search(cdir.parent, "serenata")}
    conn = sqlite3.connect(path)
    try:
        assert conn.execute("SELECT count(*) FROM messages").fetchone()[0] == len(messages)
    finally:
        conn.close()


def test_a_locked_catalog_is_not_thrown_away(channel) -> None:
    """Only a file that is not a database is replaced: any other failure is the caller's."""
    cdir, info, messages, result = channel
    path = export_sqlite(result, cdir, messages, info)
    other = sqlite3.connect(path, isolation_level=None, timeout=0)
    try:
        other.execute("BEGIN EXCLUSIVE")
        with pytest.raises(sqlite3.OperationalError):
            export_sqlite_quickly(result, cdir, messages, info)
    finally:
        other.execute("ROLLBACK")
        other.close()
    assert 2097152 in {h.msg_id for h in search(cdir.parent, "serenata")}


def export_sqlite_quickly(result: IndexResult, cdir: Path, messages: list, info: ChannelInfo) -> Path:
    """`export_sqlite` without the five seconds sqlite waits for a lock."""
    real = sqlite3.connect

    def connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        kwargs.setdefault("timeout", 0)
        return real(*args, **kwargs)  # type: ignore[arg-type]

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(sqlite3, "connect", connect)
        return export_sqlite(result, cdir, messages, info)
