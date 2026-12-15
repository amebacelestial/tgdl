"""`tgdl download` with a selection (`--since`, `--until`, `--messages`, `--name`, `--max-size`):
the command line, automatic mode and the channel page, with fake TDLib / pipeline / downloader."""

from __future__ import annotations

import argparse
import dataclasses
import io
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console
from ui_fakes import (
    FakeApi,
    FakeApp,
    FakeClient,
    FakeManager,
    ScriptedPrompts,
    chats,
    console_text,
    install_fake_pipeline,
    make_settings,
    tree_pick,
)

from factories import doc, text, video
from tgdl import cli
from tgdl.app import App
from tgdl.indexer.filters import MediaFilter
from tgdl.models import Context, Entry, EntryStatus, Message
from tgdl.selection import Selection, parse_since, parse_until
from tgdl.store.layout import meta_dir
from tgdl.store.manifest import Manifest
from tgdl.ui.flows import ChannelFlow
from tgdl.ui.prompts import BACK
from tgdl.ui.treepick import ARRANGE, TreeModel

CHATS = chats("Channel A", "Channel B")
INTRO, SECOND, SLIDES, NOTES = (n << 20 for n in (120, 150, 200, 250))


def stamp(*parts: int) -> int:
    return int(datetime(*parts).timestamp())  # type: ignore[arg-type]


def history() -> list[Message]:
    """The fake pipeline files a message under the first word of its caption."""
    return [
        text("index"),
        video("Intro first", file_name="intro.mp4", size=120, id=INTRO, date=stamp(2026, 1, 5, 10)),
        video("Intro second", file_name="second.mp4", size=80, id=SECOND, date=stamp(2026, 1, 20, 10)),
        doc("slides.pdf", "Slides one", size=50, id=SLIDES, date=stamp(2026, 2, 3, 10)),
        doc("notes.pdf", "Slides two", size=4000, id=NOTES, date=stamp(2026, 2, 10, 10)),
    ]


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeApp:
    install_fake_pipeline(monkeypatch)
    return FakeApp(make_settings(tmp_path), FakeApi(CHATS, {c.id: history() for c in CHATS}))


def out_dir_of(app: App) -> Path:
    return app.settings.export_dir / str(CHATS[0].id)


def on_disk(app: App) -> list[str]:
    out = out_dir_of(app)
    return sorted(
        p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file() and ".tgdl" not in p.parts
    )


def recorded(app: App) -> set[int]:
    return {r.msg_id for r in Manifest.load(meta_dir(out_dir_of(app))).records}


def titles(choices: Any) -> list[str]:
    return [c.title for c in choices if isinstance(getattr(c, "title", None), str)]


def squeezed(value: object) -> str:
    """`value` without white space: long lines are wrapped by the console."""
    return "".join(str(value).split())


def auto(app: App, only: Selection | None, **kw: Any) -> ChannelFlow:
    kw.setdefault("media_filter", MediaFilter.all())
    return ChannelFlow(app, CHATS[0], auto=True, only=only, **kw)


# ─── the command line ─────────────────────────────────────────


def parse(*argv: str) -> argparse.Namespace:
    return cli.build_parser().parse_args(["download", "x", *argv])


def test_no_option_is_no_selection() -> None:
    assert cli.selection_from_args(parse()) is None
    assert cli.selection_from_args(parse("--types", "video", "-y")) is None
    assert parse().no_space_check is False and parse("--no-space-check").no_space_check is True


def test_every_option_ends_in_the_selection() -> None:
    args = parse(
        *("--since", "2026-01-01", "--until", "2026-01-31T18:30"),
        *("--messages", "120-180", "250,300-310"),
        *("--name", "*.pdf", "--name", "Extras/"),
        *("--max-size", "1.5g", "--types", "video", "pdf"),
    )
    assert cli.selection_from_args(args) == Selection(
        since=datetime(2026, 1, 1),
        until=datetime(2026, 1, 31, 18, 30),
        messages=((120, 180), (250, 250), (300, 310)),
        names=("*.pdf", "Extras/"),
        max_size=int(1.5 * 1024**3),
    )
    assert args.types == ["video", "pdf"]  # --types is still its own option


def test_messages_given_twice_add_up() -> None:
    """Like `--name`: a second `--messages` adds to the first instead of replacing it."""
    args = parse("--messages", "120-180", "--name", "*.pdf", "--messages", "250", "300,310")
    selection = cli.selection_from_args(args)
    assert selection is not None
    assert selection.messages == ((120, 180), (250, 250), (300, 300), (310, 310))


@pytest.mark.parametrize(
    ("argv", "problem"),
    [
        (["--since", "tomorrow"], "argument --since: invalid date 'tomorrow': use YYYY-MM-DD"),
        (["--until", "31/01/2026"], "argument --until: invalid date '31/01/2026'"),
        (["--messages", "12", "x-9"], "argument --messages: invalid message number 'x-9'"),
        (["--messages", "180-120"], "argument --messages: invalid message range '180-120'"),
        (["--messages", "id:5-9"], "argument --messages: invalid message id 'id:5-9'"),
        (["--name", " "], "argument --name: the name pattern is empty"),
        (
            ["--max-size", "huge"],
            "argument --max-size: invalid size 'huge': use bytes or a number with a unit",
        ),
        (["--max-size", "0"], "argument --max-size: invalid size '0': it must be greater than 0"),
        (["--max-size", "9" * 400], f"argument --max-size: invalid size '{'9' * 400}': it is too large"),
        (["--max-size", f"{'1' * 320}.5 TB"], "': it is too large"),  # too large once the unit applies
    ],
)
def test_a_bad_value_is_an_ordinary_usage_error(
    argv: list[str], problem: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as stop:
        parse(*argv)
    assert stop.value.code == 2
    assert problem in " ".join(capsys.readouterr().err.split())


def test_since_after_until_is_a_usage_error_before_anything_starts(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(App, "__init__", lambda *a, **k: pytest.fail("the app was started"))
    with pytest.raises(SystemExit) as stop:
        cli.main(["download", "x", "--since", "2026-02-01", "--until", "2026-01-01"])
    assert stop.value.code == 2
    assert "nothing can match: since 2026-02-01 is after until 2026-01-01" in capsys.readouterr().err


def test_since_after_until_long_ago_is_a_usage_error_too(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(App, "__init__", lambda *a, **k: pytest.fail("the app was started"))
    with pytest.raises(SystemExit) as stop:
        cli.main(["download", "x", "--since", "1970-01-01", "--until", "1960-12-31"])
    assert stop.value.code == 2
    assert "nothing can match: since 1970-01-01 is after until 1960-12-31" in capsys.readouterr().err


def test_help_explains_every_option(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stop:
        parse("--help")
    assert stop.value.code == 0
    out = " ".join(capsys.readouterr().out.split())
    for option, example in (
        ("--since DATE", "--since 2026-01-01"),
        ("--until DATE", "--until 2026-01-31"),
        ("--messages SPEC [SPEC ...]", "--messages 120-180 250"),
        ("--name PATTERN", '--name "*.pdf" --name "Extras/"'),
        ("--max-size SIZE", "--max-size 2GB"),
        ("--no-space-check", "free space"),
    ):
        assert option in out and example in out
    assert "is written id:478150656" in out and "[478150656]" in out


def test_a_path_glob_starts_at_any_folder() -> None:
    """`--name "material/*.pdf"` is about the folder "material" wherever it is; a `/` in
    front anchors the pattern at the channel folder."""
    out = Path("export") / "-1001"
    files = [
        Entry(msg=doc(Path(path).name), ctx=Context(), path=out / path)
        for path in ("material/a.pdf", "S1/material/b.pdf", "S1/material/c.mp4", "S1/xmaterial/d.pdf")
    ]
    for pattern, expected in (("material/*.pdf", ["a.pdf", "b.pdf"]), ("/material/*.pdf", ["a.pdf"])):
        selection = cli.selection_from_args(parse("--name", pattern))
        assert selection is not None
        assert [e.path.name for e in selection.filter(files, out)] == expected


@pytest.mark.parametrize("typed", ["musica", "MÚSICA", "acao", "ﬁnal", "AÇÃO", "faixa 2"])
def test_names_are_compared_like_the_tree_search_compares_them(typed: str) -> None:
    """`--name musica` finds `Música`, exactly the files the tree's search shows."""
    out = Path("export") / "-1001"
    paths = ("Música/Faixa 1.mp4", "Ação/final.pdf", "Outros/Faixa  2.pdf", "Outros/fine.pdf")
    files = [Entry(msg=doc(Path(p).name), ctx=Context(), path=out / p) for p in paths]
    selection = cli.selection_from_args(parse("--name", typed))
    assert selection is not None
    model = TreeModel(files, out)
    model.set_filter(typed)
    shown = [e.path for e in files if any(row.item and e in row.item.entries for row in model.rows)]
    assert [e.path for e in selection.filter(files, out)] == shown != []


def test_a_tdlib_message_id_is_written_with_id() -> None:
    args = parse("--messages", "120-180", "id:478150656", "--messages", "250,id:7")
    assert cli.selection_from_args(args) == Selection(
        messages=((120, 180), (250, 250)), message_ids=frozenset({478150656, 7})
    )
    only_ids = cli.selection_from_args(parse("--messages", "id:478150656"))
    assert only_ids == Selection(message_ids=frozenset({478150656}))


async def test_numbers_are_post_numbers_in_a_chat_of_millions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`--messages 1048576` in a chat with more than 1048576 posts is that post, not also
    post 1 (whose TDLib id is 1048576); a range of such numbers holds no small post."""
    install_fake_pipeline(monkeypatch)
    posts = (1, 2, 1_048_576, 1_500_000)
    messages = [doc(f"post{n}.pdf", "Files", size=10, id=n << 20) for n in posts]
    for argv, expected in ((["1048576"], [1_048_576]), (["1048576-2097152"], [1_048_576, 1_500_000])):
        app = FakeApp(make_settings(tmp_path / argv[0]), FakeApi(CHATS, {CHATS[0].id: messages}))
        outcome = await auto(app, cli.selection_from_args(parse("--messages", *argv))).run()
        assert outcome is not None and [e.msg.id >> 20 for e in outcome.done] == expected


# ─── automatic mode ───────────────────────────────────────────


async def test_auto_downloads_only_what_matches(app: FakeApp) -> None:
    flow = auto(app, Selection(names=("*.pdf",)))
    outcome = await flow.run()
    assert outcome is not None and sorted(e.msg.id for e in outcome.done) == [SLIDES, NOTES]
    assert app.fake_manager.runs == [[SLIDES, NOTES]]
    assert on_disk(app) == ["Slides/notes.pdf", "Slides/slides.pdf"]
    assert 'Selection: name "*.pdf" — 2 of 4 pending files match' in console_text(app.console)

    # The rest of the channel is indexed and placed as ever, still pending, and not in the manifest.
    assert flow.index is not None
    out = out_dir_of(app)
    assert {e.msg.id: (e.path.relative_to(out).as_posix(), e.status) for e in flow.index.entries} == {
        INTRO: ("Intro/intro.mp4", EntryStatus.PENDING),
        SECOND: ("Intro/second.mp4", EntryStatus.PENDING),
        SLIDES: ("Slides/slides.pdf", EntryStatus.DONE),
        NOTES: ("Slides/notes.pdf", EntryStatus.DONE),
    }
    assert recorded(app) == {SLIDES, NOTES}

    # A later run without a selection finds them pending and downloads them.
    rest = await auto(app, None).run()
    assert rest is not None and sorted(e.msg.id for e in rest.done) == [INTRO, SECOND]
    assert recorded(app) == {INTRO, SECOND, SLIDES, NOTES}


async def test_auto_indexes_the_same_with_and_without_a_selection(app: FakeApp, tmp_path: Path) -> None:
    other = FakeApp(make_settings(tmp_path / "other"), app.fake_api)
    plain = auto(other, Selection.of_messages([]))  # downloads nothing at all
    await plain.run()
    chosen = auto(app, Selection(messages=((150, 150),)))
    await chosen.run()
    assert plain.index is not None and chosen.index is not None

    def layout(flow: ChannelFlow, root: Path) -> list[tuple[int, str]]:
        assert flow.index is not None
        return [(e.msg.id, e.path.relative_to(root).as_posix()) for e in flow.index.entries]

    assert layout(chosen, out_dir_of(app)) == layout(plain, out_dir_of(other))
    assert app.fake_manager.runs == [[SECOND]] and other.fake_manager.runs == []


@pytest.mark.parametrize(
    ("only", "expected"),
    [
        (Selection(since=parse_since("2026-01-20")), [SECOND, SLIDES, NOTES]),
        (Selection(until=parse_until("2026-01-20")), [INTRO, SECOND]),
        (Selection(since=parse_since("2026-01-06"), until=parse_until("2026-02-03")), [SECOND, SLIDES]),
        (Selection(messages=((120, 160), (250, 250))), [INTRO, SECOND, NOTES]),
        (Selection(messages=((120, 120),), message_ids=frozenset({SLIDES})), [INTRO, SLIDES]),  # id:N too
        (Selection.of_messages([INTRO, NOTES]), [INTRO, NOTES]),
        (Selection(names=("intro",)), [INTRO, SECOND]),  # the folder "Intro" is part of the path
        (Selection(names=("intro*",)), [INTRO]),  # a glob is matched on the file name
        (Selection(names=("slides/*", "second.mp4")), [SECOND, SLIDES, NOTES]),
        (Selection(max_size=100), [SECOND, SLIDES]),
        (Selection(names=("*.pdf",), max_size=100, since=parse_since("2026-01-01")), [SLIDES]),
    ],
)
async def test_auto_with_each_criterion(app: FakeApp, only: Selection, expected: list[int]) -> None:
    outcome = await auto(app, only).run()
    assert outcome is not None and sorted(e.msg.id for e in outcome.done) == expected
    assert recorded(app) == set(expected)


async def test_types_and_the_selection_both_apply(app: FakeApp) -> None:
    flow = auto(app, Selection(max_size=100), media_filter=MediaFilter.from_choices(["video"]))
    outcome = await flow.run()
    assert outcome is not None and [e.msg.id for e in outcome.done] == [SECOND]
    assert "1 of 2 pending files matches" in console_text(app.console)  # --types left two files


async def test_auto_with_nothing_matching_downloads_nothing(app: FakeApp) -> None:
    flow = auto(app, Selection(names=("no-such-file",)))
    assert await flow.run() is None
    assert app.fake_manager.runs == [] and on_disk(app) == [] and recorded(app) == set()
    out = console_text(app.console)
    assert 'Selection: name "no-such-file" — no file matches it (0 of 4 pending)' in out
    assert "already downloaded" not in out
    assert flow.index is not None and all(e.status is EntryStatus.PENDING for e in flow.index.entries)


async def test_auto_with_nothing_to_do_still_records_the_index(app: FakeApp) -> None:
    """A run that downloads nothing is a finished run: the catalog `tgdl search` reads is there."""
    from tgdl.store.catalog import search

    assert search(app.settings.export_dir, "notes") == []
    assert await auto(app, Selection(names=("no-such-file",))).run() is None
    assert [hit.msg_id for hit in search(app.settings.export_dir, "notes")] == [NOTES]


async def test_auto_when_what_matches_is_already_downloaded(app: FakeApp) -> None:
    only = Selection(names=("*.pdf",))
    await auto(app, only).run()
    again = FakeApp(app.settings, app.fake_api)
    assert await auto(again, only).run() is None
    assert again.fake_manager.runs == []
    assert "nothing to download: the 2 files it matches are already downloaded" in console_text(again.console)
    assert recorded(again) == {SLIDES, NOTES}


async def test_an_empty_selection_is_no_selection(app: FakeApp) -> None:
    flow = auto(app, Selection())
    assert flow.only is None
    outcome = await flow.run()
    assert outcome is not None and len(outcome.done) == 4
    assert "Selection:" not in console_text(app.console)


def run_cli(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *argv: str) -> tuple[int, str, FakeManager]:
    """`tgdl download ...` end to end, with fakes below the App."""
    console = Console(file=io.StringIO(), width=200, force_terminal=False, color_system=None, record=True)
    import tgdl.log

    install_fake_pipeline(monkeypatch)
    monkeypatch.setattr(tgdl.log, "console", console)
    monkeypatch.setenv("TGDL_API_ID", "1")
    monkeypatch.setenv("TGDL_API_HASH", "0123456789abcdef0123456789abcdef")
    api = FakeApi(CHATS, {c.id: history() for c in CHATS})
    manager = FakeManager()
    monkeypatch.setattr(App, "_new_client", lambda self, settings: FakeClient())
    monkeypatch.setattr(App, "_new_api", lambda self, client: api)
    monkeypatch.setattr(App, "_new_manager", lambda self, api: manager)
    code = cli.main(["--root", str(tmp_path), "download", "Channel A", "--yes", *argv])
    return code, console.export_text(), manager


def test_cli_downloads_the_selection(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    code, out, manager = run_cli(
        monkeypatch, tmp_path, "--since", "2026-01-10", "--until", "2026-02-05", "--max-size", "1k"
    )
    assert code == 0, out
    assert manager.runs == [[SECOND, SLIDES]]
    assert "Selection: since 2026-01-10 · until 2026-02-05 · up to 1.0 KB — 2 of 4 pending files match" in out


def test_cli_messages_and_names(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    code, out, manager = run_cli(monkeypatch, tmp_path, "--messages", "100-160", "250", "--name", "*.mp4")
    assert code == 0, out
    assert manager.runs == [[INTRO, SECOND]]  # 250 is a pdf: every criterion must hold
    assert 'Selection: messages 100-160, 250 · name "*.mp4" — 2 of 4 pending files match' in out


def test_cli_a_tdlib_message_id(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    code, out, manager = run_cli(monkeypatch, tmp_path, "--messages", f"id:{SLIDES}")
    assert code == 0, out
    assert manager.runs == [[SLIDES]]
    assert "Selection: message 200 — 1 of 4 pending files matches" in out


def test_cli_since_the_beginning_and_without_an_end(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    code, out, manager = run_cli(monkeypatch, tmp_path, "--since", "1970-01-01", "--until", "9999-12-31")
    assert code == 0, out
    assert manager.runs == [[INTRO, SECOND, SLIDES, NOTES]]
    assert "Selection: since 1970-01-01 · until 9999-12-31 — 4 of 4 pending files match" in out


def test_cli_nothing_matching_is_not_an_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    code, out, manager = run_cli(monkeypatch, tmp_path, "--name", "no-such-file")
    assert code == 0, out
    assert manager.runs == []
    assert "no file matches it (0 of 4 pending)" in out and "Error" not in out


# ─── the channel page ─────────────────────────────────────────


async def test_the_page_opens_with_the_selection_chosen(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    seen: list[list[str]] = []
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("select", lambda m, c: (seen.append(titles(c)), "chosen")[1]),
            ("confirm", True),  # download 2 files?
            ("select", lambda m, c: (seen.append(titles(c)), BACK)[1]),
        ],
    )
    flow = ChannelFlow(app, CHATS[0], media_filter=MediaFilter.all(), only=Selection(names=("*.pdf",)))
    outcome = await flow.run()
    assert not script.answers
    assert outcome is not None and sorted(e.msg.id for e in outcome.done) == [SLIDES, NOTES]
    assert app.fake_manager.runs == [[SLIDES, NOTES]]
    # The first entry of the menu downloads what was asked for; everything else is still there.
    assert seen[0][0] == "Download the 2 chosen files (~4.0 KB)"
    assert seen[0][1].startswith("Download all pending (4 files")
    assert "Choose files in the tree (2 chosen)" in seen[0]
    out = console_text(app.console)
    assert 'Selection: name "*.pdf" — 2 of 4 pending files match' in out
    assert '2 files chosen by the selection (~4.0 KB): name "*.pdf"' in out
    assert "Files        2 files (~4.0 KB)" in out  # the download summary
    # Once downloaded the choice is over: the page is the ordinary one again.
    assert not any("chosen" in t for t in seen[1])
    assert seen[1][0].startswith("Download all pending (2 files")
    assert flow.selection == set()
    assert recorded(app) == {SLIDES, NOTES}


async def test_the_tree_opens_with_the_selection_and_can_change_it(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    seen: list[list[str]] = []
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("select", "pick"),
            ("tree", tree_pick("intro.mp4", confirmed=False)),  # another choice, then Esc
            ("select", lambda m, c: (seen.append(titles(c)), "chosen")[1]),
            ("confirm", True),
            ("select", BACK),
        ],
    )
    flow = ChannelFlow(app, CHATS[0], media_filter=MediaFilter.all(), only=Selection(names=("*.pdf",)))
    outcome = await flow.run()
    assert not script.answers
    assert script.trees[0]["chosen"] == {SLIDES, NOTES}  # ticked when the tree opens
    assert seen[0][0] == "Download the 1 chosen file (~120 B)"
    assert outcome is not None and [e.msg.id for e in outcome.done] == [INTRO]
    out = console_text(app.console)
    assert "1 file chosen in the tree (~120 B)" in out  # no longer what the selection chose


async def test_the_selection_can_be_cleared_in_the_tree(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    seen: list[list[str]] = []
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("select", "pick"),
            ("tree", tree_pick(confirmed=False)),  # nothing chosen, then Esc
            ("select", lambda m, c: (seen.append(titles(c)), "all")[1]),
            ("confirm", True),
            ("select", BACK),
        ],
    )
    flow = ChannelFlow(app, CHATS[0], media_filter=MediaFilter.all(), only=Selection(names=("*.pdf",)))
    outcome = await flow.run()
    assert not script.answers
    assert not any("chosen" in t for t in seen[0]) and "Choose files in the tree" in seen[0]
    assert outcome is not None and len(outcome.done) == 4  # the whole channel can still be downloaded


async def test_download_all_ignores_the_selection(monkeypatch: pytest.MonkeyPatch, app: FakeApp) -> None:
    ScriptedPrompts(monkeypatch, [("select", "all"), ("confirm", True), ("select", BACK)])
    only = Selection.of_messages([INTRO])
    outcome = await ChannelFlow(app, CHATS[0], media_filter=MediaFilter.all(), only=only).run()
    assert outcome is not None and len(outcome.done) == 4
    assert "Selection: message 120 — 1 of 4 pending files matches" in console_text(app.console)


async def test_declining_keeps_the_choice(monkeypatch: pytest.MonkeyPatch, app: FakeApp) -> None:
    seen: list[list[str]] = []
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("select", "chosen"),
            ("confirm", False),
            ("select", lambda m, c: (seen.append(titles(c)), BACK)[1]),
        ],
    )
    flow = ChannelFlow(app, CHATS[0], media_filter=MediaFilter.all(), only=Selection(max_size=100))
    assert await flow.run() is None
    assert not script.answers and app.fake_manager.runs == []
    assert seen[0][0] == "Download the 2 chosen files (~130 B)"
    assert flow.selection == {SECOND, SLIDES}


async def test_a_selection_matching_nothing_leaves_an_ordinary_page(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    seen: list[list[str]] = []
    ScriptedPrompts(monkeypatch, [("select", lambda m, c: (seen.append(titles(c)), BACK)[1])])
    flow = ChannelFlow(app, CHATS[0], media_filter=MediaFilter.all(), only=Selection(names=("zzz",)))
    assert await flow.run() is None
    out = console_text(app.console)
    assert 'Selection: name "zzz" — no file matches it (0 of 4 pending)' in out
    assert seen[0][0].startswith("Download all pending (4 files") and not any("chosen" in t for t in seen[0])
    assert "chosen by the selection" not in out


async def test_the_selection_follows_another_organization(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    """Names are matched on the paths of the layout in use: with the other strategy every
    file is in "All files", so the folder "Slides" is gone and "all files/n*" is there."""
    seen: list[list[str]] = []
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("select", lambda m, c: (seen.append(titles(c)), "strategy")[1]),
            ("select", 1),  # "flat"
            ("select", lambda m, c: (seen.append(titles(c)), BACK)[1]),
        ],
    )
    only = Selection(names=("slides/", "all files/n*"))
    flow = ChannelFlow(app, CHATS[0], media_filter=MediaFilter.all(), only=only)
    await flow.run()
    assert not script.answers
    assert seen[0][0] == "Download the 2 chosen files (~4.0 KB)"  # Slides/slides.pdf, Slides/notes.pdf
    assert seen[1][0] == "Download the 1 chosen file (~3.9 KB)"  # All files/notes.pdf
    assert flow.selection == {NOTES}
    out = console_text(app.console)
    assert "— 2 of 4 pending files match" in out and "— 1 of 4 pending files matches" in out


async def test_the_selection_follows_other_file_types(monkeypatch: pytest.MonkeyPatch, app: FakeApp) -> None:
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("select", "types"),
            ("choose_media_filter", MediaFilter.all()),
            ("select", BACK),
        ],
    )
    only = Selection(max_size=100)
    flow = ChannelFlow(app, CHATS[0], media_filter=MediaFilter.from_choices(["video"]), only=only)
    await flow.run()
    assert not script.answers
    assert flow.selection == {SECOND, SLIDES}  # the pdf counts now
    out = console_text(app.console)
    assert "— 1 of 2 pending files matches" in out and "— 2 of 4 pending files match" in out


#: What the tree hands back when "intro.mp4" was moved into the folder "Slides".
INTRO_TO_SLIDES = [{"op": "move", "ids": [INTRO], "to": ["Slides"]}]


async def test_the_selection_follows_the_arranged_folders(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    """Folders arranged in the tree are other paths too: a file moved into "Slides" is part
    of `--name "slides/"` from then on."""
    seen: list[list[str]] = []
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("select", "arrange"),
            ("tree", tree_pick(confirmed=False, keep=True, ops=INTRO_TO_SLIDES)),  # then Esc
            ("select", lambda m, c: (seen.append(titles(c)), BACK)[1]),
        ],
    )
    flow = ChannelFlow(app, CHATS[0], media_filter=MediaFilter.all(), only=Selection(names=("slides/",)))
    await flow.run()
    assert not script.answers
    assert script.trees[0]["chosen"] == {SLIDES, NOTES}
    assert flow.selection == {INTRO, SLIDES, NOTES}
    assert seen[0][0] == "Download the 3 chosen files (~4.1 KB)"
    out = console_text(app.console)
    assert "— 2 of 4 pending files match" in out and "— 3 of 4 pending files match" in out
    assert '3 files chosen by the selection (~4.1 KB): name "slides/"' in out


async def test_arranging_keeps_a_choice_the_user_changed(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("select", "arrange"),
            ("tree", tree_pick("second.mp4", confirmed=False, ops=INTRO_TO_SLIDES)),  # another choice
            ("select", BACK),
        ],
    )
    flow = ChannelFlow(app, CHATS[0], media_filter=MediaFilter.all(), only=Selection(names=("slides/",)))
    await flow.run()
    assert not script.answers
    assert flow.selection == {SECOND}
    out = console_text(app.console)
    assert out.count("Selection:") == 1 and "1 file chosen in the tree (~80 B)" in out


async def test_a_download_confirmed_in_the_tree_takes_what_is_ticked_there(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    """Arranged and confirmed in one visit: what was ticked in the tree is downloaded, not
    what the selection would take on the new paths."""
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("select", "arrange"),
            ("tree", tree_pick(confirmed=True, keep=True, ops=INTRO_TO_SLIDES)),
            ("confirm", True),
            ("select", BACK),
        ],
    )
    flow = ChannelFlow(app, CHATS[0], media_filter=MediaFilter.all(), only=Selection(names=("slides/",)))
    outcome = await flow.run()
    assert not script.answers
    assert outcome is not None and sorted(e.msg.id for e in outcome.done) == [SLIDES, NOTES]


async def test_the_selection_follows_folders_arranged_before_a_declined_download(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    """Declining goes back to the tree; leaving it then is leaving after the arrangement."""
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("select", "arrange"),
            ("tree", tree_pick(confirmed=True, keep=True, ops=INTRO_TO_SLIDES)),
            ("confirm", False),  # download 2 files? no: the tree again
            ("tree", tree_pick(confirmed=False, keep=True)),  # Esc
            ("select", BACK),
        ],
    )
    flow = ChannelFlow(app, CHATS[0], media_filter=MediaFilter.all(), only=Selection(names=("slides/",)))
    assert await flow.run() is None
    assert not script.answers and app.fake_manager.runs == []
    assert flow.selection == {INTRO, SLIDES, NOTES}


async def test_a_choice_the_user_changed_is_not_made_again(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("select", "pick"),
            ("tree", tree_pick("intro.mp4", confirmed=False)),  # the user's own choice
            ("select", "strategy"),
            ("select", 1),
            ("select", BACK),
        ],
    )
    flow = ChannelFlow(app, CHATS[0], media_filter=MediaFilter.all(), only=Selection(names=("*.pdf",)))
    await flow.run()
    assert not script.answers
    assert flow.selection == {INTRO}
    assert console_text(app.console).count("Selection:") == 1  # said once, when the page opened


async def test_a_choice_made_in_the_tree_can_be_downloaded_from_the_page(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    """Without any selection: the entry is there for whatever is chosen."""
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("select", "pick"),
            ("tree", tree_pick("second.mp4", "slides.pdf", confirmed=False)),
            ("select", "chosen"),
            ("confirm", True),
        ],
    )
    flow = ChannelFlow(app, CHATS[0], media_filter=MediaFilter.all(), post_menu=False)
    outcome = await flow.run()
    assert not script.answers  # post_menu=False: the flow leaves once a download ran
    assert outcome is not None and sorted(e.msg.id for e in outcome.done) == [SECOND, SLIDES]


# ─── leaving the tree without a change ────────────────────────

#: A split archive of 100, 100 and 30 bytes and a file of 10: `--max-size 50` takes the last
#: part of the archive and the small file.
PART1, PART2, PART3, SMALL = (n << 20 for n in (300, 301, 302, 303))
ARCHIVE = "pack.rar (3 parts)"


def archive_history() -> list[Message]:
    return [
        doc("pack.part1.rar", "Files", size=100, id=PART1),
        doc("pack.part2.rar", "Files", size=100, id=PART2),
        doc("pack.part3.rar", "Files", size=30, id=PART3),
        doc("notes.txt", "Files", size=10, id=SMALL),
    ]


@pytest.fixture
def archive_app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeApp:
    install_fake_pipeline(monkeypatch)
    return FakeApp(make_settings(tmp_path), FakeApi(CHATS, {CHATS[0].id: archive_history()}))


def line(name: str) -> Callable[[TreeModel], object]:
    """A step in the tree: put the cursor on the line called `name`."""
    return lambda model: model.go_to(next(n for n, row in enumerate(model.rows) if row.name == name))


def real_tree(
    out_dir: Path, *steps: Callable[[TreeModel], object], confirmed: bool = False
) -> Callable[[Sequence[Entry], dict[str, Any]], Any]:
    """The tree as the user drives it: the `TreeModel` that `pick_files` builds, the keys
    as model calls (`steps`), then Esc (or Enter with `confirmed`)."""

    def pick(entries: Sequence[Entry], options: dict[str, Any]) -> Any:
        model = TreeModel(
            entries,
            out_dir,
            chosen=options.get("chosen"),
            base=options.get("base"),
            stored=options.get("stored") or (),
            can_choose=options.get("can_choose", True),
        )
        if options.get("arrange"):
            model.mode = ARRANGE
        for step in steps:
            step(model)
        return model.result(confirmed)

    return pick


async def visit_the_tree(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp, tree: Any, action: str = "pick"
) -> tuple[ChannelFlow, list[list[str]], str]:
    seen: list[list[str]] = []
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("select", lambda m, c: (seen.append(titles(c)), action)[1]),
            ("tree", tree),
            ("select", lambda m, c: (seen.append(titles(c)), BACK)[1]),
        ],
    )
    flow = ChannelFlow(app, CHATS[0], media_filter=MediaFilter.all(), only=Selection(max_size=50))
    await flow.run()
    assert not script.answers
    return flow, seen, console_text(app.console)


BY_THE_SELECTION = "2 files chosen by the selection (~40 B): up to 50 B"


async def test_leaving_the_tree_untouched_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, archive_app: FakeApp
) -> None:
    """The tree shows the archive as one line: reading the choice back from it took the
    whole archive (4 files, 240 B) although nothing was touched."""
    flow, seen, out = await visit_the_tree(monkeypatch, archive_app, real_tree(out_dir_of(archive_app)))
    assert flow.selection == {PART3, SMALL}
    assert seen[0][0] == seen[1][0] == "Download the 2 chosen files (~40 B)"
    assert out.count(BY_THE_SELECTION) == 2 and "chosen in the tree" not in out


async def test_undoing_every_change_in_the_tree_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, archive_app: FakeApp
) -> None:
    changes = (line(ARCHIVE), TreeModel.toggle, line("notes.txt"), TreeModel.toggle)
    tree = real_tree(out_dir_of(archive_app), *changes, TreeModel.undo, TreeModel.undo)
    flow, _seen, out = await visit_the_tree(monkeypatch, archive_app, tree)
    assert flow.selection == {PART3, SMALL}
    assert out.count(BY_THE_SELECTION) == 2 and "chosen in the tree" not in out


async def test_a_change_in_the_tree_is_a_choice_made_there(
    monkeypatch: pytest.MonkeyPatch, archive_app: FakeApp
) -> None:
    tree = real_tree(out_dir_of(archive_app), line(ARCHIVE), TreeModel.toggle)  # the whole archive
    flow, seen, out = await visit_the_tree(monkeypatch, archive_app, tree)
    assert flow.selection == {PART1, PART2, PART3, SMALL}
    assert seen[1][0] == "Download the 4 chosen files (~240 B)"
    assert "4 files chosen in the tree (~240 B)" in out


async def test_arranging_with_the_ticks_untouched_selects_again(
    monkeypatch: pytest.MonkeyPatch, archive_app: FakeApp
) -> None:
    """Folders arranged in the visit, no tick changed: the choice is still the selection's,
    made again on the new paths."""
    new_group = (line("notes.txt"), TreeModel.toggle, line("Files"), lambda model: model.new_folder("Small"))
    tree = real_tree(out_dir_of(archive_app), *new_group)
    flow, seen, out = await visit_the_tree(monkeypatch, archive_app, tree, action="arrange")
    assert "Your folder arrangement was saved" in out
    assert flow.index is not None and flow.index.arranged == 1
    assert flow.selection == {PART3, SMALL} and seen[1][0] == "Download the 2 chosen files (~40 B)"
    assert out.count("Selection: up to 50 B — 2 of 4 pending files match") == 2
    assert out.count(BY_THE_SELECTION) == 2


# ─── a file posted again ──────────────────────────────────────

#: Post 300 posts the file of post 200 again: the index lists that file once, under 200.
FIRST, OTHER, AGAIN = (n << 20 for n in (200, 250, 300))


def repost_history() -> list[Message]:
    first = doc("slides.pdf", "Slides", size=50, id=FIRST, date=stamp(2026, 1, 5, 10))
    return [
        first,
        doc("notes.pdf", "Notes", size=40, id=OTHER, date=stamp(2026, 1, 6, 10)),
        dataclasses.replace(first, id=AGAIN, text="Slides again", date=stamp(2026, 2, 1, 10)),
    ]


@pytest.fixture
def repost_app(tmp_path: Path) -> FakeApp:
    """The real indexing pipeline: it is the one that leaves out a file posted again."""
    return FakeApp(make_settings(tmp_path), FakeApi(CHATS, {CHATS[0].id: repost_history()}))


async def test_a_file_posted_again_is_selected_by_either_message(repost_app: FakeApp) -> None:
    flow = auto(repost_app, cli.selection_from_args(parse("--messages", "300")))
    outcome = await flow.run()
    assert flow.index is not None and flow.index.duplicates == 1
    assert outcome is not None and [e.msg.id for e in outcome.done] == [FIRST]
    out = console_text(repost_app.console)
    assert "Selection: message 300 — 1 of 2 pending files matches" in out
    assert "Message 300 repeats the file of message 200, so that file is selected." in out


async def test_a_post_link_of_a_file_posted_again_opens_with_it_chosen(
    monkeypatch: pytest.MonkeyPatch, repost_app: FakeApp
) -> None:
    seen: list[list[str]] = []
    ScriptedPrompts(monkeypatch, [("select", lambda m, c: (seen.append(titles(c)), BACK)[1])])
    only = Selection.of_messages([AGAIN])
    flow = ChannelFlow(repost_app, CHATS[0], media_filter=MediaFilter.all(), only=only)
    await flow.run()
    assert flow.selection == {FIRST} and seen[0][0] == "Download the 1 chosen file (~50 B)"
    assert "Message 300 repeats the file of message 200" in console_text(repost_app.console)


def test_several_repeats_are_one_line() -> None:
    from tgdl.ui.flows.render import repeats_text

    pairs = [(n << 20, 200 << 20) for n in range(300, 308)] + [(7, 5)]  # 7: an id without a post number
    assert repeats_text(pairs).plain == (
        "9 messages repeat files posted earlier, so those files are selected: 300 (the file of 200), "
        "301 (the file of 200), 302 (the file of 200), 303 (the file of 200), 304 (the file of 200), "
        "305 (the file of 200), … 3 more."
    )
    one = repeats_text([(7, 5)]).plain
    assert one == "Message id:7 repeats the file of message id:5, so that file is selected."


@pytest.mark.parametrize(
    ("only", "expected", "said"),
    [
        (Selection(messages=((250, 250),)), [OTHER], False),  # the repeat is not named: nothing to say
        (Selection(messages=((200, 300),)), [FIRST, OTHER], True),  # named twice: one file
        (Selection(messages=((300, 300),), since=parse_since("2026-02-01")), [FIRST], True),  # 300's date
        (Selection(messages=((300, 300),), names=("*.mp4",)), None, False),  # every criterion holds
        (Selection(since=parse_since("2026-02-01")), None, False),  # only named messages count
    ],
)
async def test_a_file_posted_again_and_the_other_criteria(
    repost_app: FakeApp, only: Selection, expected: list[int] | None, said: bool
) -> None:
    outcome = await auto(repost_app, only).run()
    assert (None if outcome is None else sorted(e.msg.id for e in outcome.done)) == expected
    assert ("repeats the file of message 200" in console_text(repost_app.console)) is said


# ─── names with square brackets ───────────────────────────────

BRACKETS = Selection(names=("[legendado]*", "[/] x [red]"))
DESCRIBED = 'name "[legendado]*" or "[/] x [red]"'


def bracket_history() -> list[Message]:
    return [
        video("[legendado] first", file_name="[legendado] Parte 01 [pt-br].mp4", size=120),
        video("[legendado] second", file_name="[dublado] Parte 02.mp4", size=80),
    ]


@pytest.fixture
def bracket_app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeApp:
    install_fake_pipeline(monkeypatch)
    return FakeApp(make_settings(tmp_path), FakeApi(CHATS, {CHATS[0].id: bracket_history()}))


async def test_auto_prints_the_selection_as_it_was_typed(bracket_app: FakeApp) -> None:
    outcome = await auto(bracket_app, BRACKETS).run()
    assert outcome is not None and [e.path.name for e in outcome.done] == ["[legendado] Parte 01 [pt-br].mp4"]
    out = squeezed(console_text(bracket_app.console))
    assert squeezed(f"Selection: {DESCRIBED} — 1 of 2 pending files matches") in out


async def test_the_page_prints_the_selection_as_it_was_typed(
    monkeypatch: pytest.MonkeyPatch, bracket_app: FakeApp
) -> None:
    ScriptedPrompts(monkeypatch, [("select", "chosen"), ("confirm", False), ("select", BACK)])
    await ChannelFlow(bracket_app, CHATS[0], media_filter=MediaFilter.all(), only=BRACKETS).run()
    out = squeezed(console_text(bracket_app.console))
    assert squeezed(f"Selection: {DESCRIBED} — 1 of 2 pending files matches") in out
    assert squeezed(f"1 file chosen by the selection (~120 B): {DESCRIBED}") in out
