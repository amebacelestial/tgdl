"""Interactive flows with scripted prompts and fake TDLib / pipeline / downloader."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console
from ui_fakes import (
    FakeApi,
    FakeApp,
    FakeManager,
    ScriptedPrompts,
    chats,
    choice_value,
    console_text,
    install_fake_pipeline,
    make_settings,
    tree_pick,
)

from factories import doc, text, video
from tgdl.app import HistoryMode
from tgdl.indexer.filters import MediaFilter
from tgdl.models import EntryStatus, Message
from tgdl.store.layout import meta_dir
from tgdl.store.manifest import Manifest
from tgdl.ui import flows
from tgdl.ui.flows import ChannelFlow, batch_flow, main_menu
from tgdl.ui.prompts import BACK, PromptBack, PromptCancelled
from tgdl.ui.screen import CLEAR
from tgdl.ui.treepick import PickResult

CHATS = chats("Podcast A", "Podcast B", "Podcast C")


def history(prefix: str) -> list[Message]:
    return [
        text(f"{prefix} index"),
        video(f"Intro {prefix} episode", file_name=f"{prefix}-intro.mp4", size=120),
        video(f"Intro {prefix} more", file_name=f"{prefix}-more.mp4", size=80),
        doc(f"{prefix}-notes.pdf", f"Notes {prefix}", size=50),
    ]


@pytest.fixture
def setup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeApp:
    install_fake_pipeline(monkeypatch)
    histories = {c.id: history(c.title.split()[-1]) for c in CHATS}
    return FakeApp(make_settings(tmp_path), FakeApi(CHATS, histories))


def titles(choices: Any) -> list[str]:
    return [c.title for c in choices if isinstance(getattr(c, "title", None), str)]


def back_after(check: Any) -> Any:
    """Answer a menu with Back, after looking at its choices."""

    def answer(message: str, choices: Any) -> str:
        check(titles(choices))
        return BACK

    return answer


# ─── batch ────────────────────────────────────────────────────


async def test_batch_reuses_the_same_client(setup: FakeApp) -> None:
    app = setup
    results = await batch_flow(app, CHATS, auto=True, media_filter=MediaFilter.all())
    assert [r for _, r in results] == ["3 downloaded"] * 3
    assert len(app.clients) == 1 and app.clients[0].starts == 1  # one client for every channel
    assert app.api_starts == 1
    assert [c for c, _ in app.fake_api.fetch_calls] == [c.id for c in CHATS]
    assert len(app.fake_manager.runs) == 3
    for chat in CHATS:
        out_dir = app.settings.export_dir / str(chat.id)
        manifest = Manifest.load(meta_dir(out_dir))
        assert manifest.strategy == "by_caption"
        assert len(manifest) == 3
        assert (out_dir / "Intro" / f"{chat.title.split()[-1]}-intro.mp4").is_file()
    assert "Batch summary" in console_text(app.console)
    await app.close()
    assert app.clients[0].closed


async def test_batch_interactive_selection(monkeypatch: pytest.MonkeyPatch, setup: FakeApp) -> None:
    app = setup
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("choose_chats", CHATS[:2]),
            ("select", "auto"),
            ("choose_media_filter", MediaFilter.from_choices(["video"])),
        ],
    )
    results = await batch_flow(app)
    assert [r for _, r in results] == ["2 downloaded", "2 downloaded"]  # videos only
    assert not script.answers
    assert len(app.clients) == 1


async def test_batch_questions_can_be_walked_back(monkeypatch: pytest.MonkeyPatch, setup: FakeApp) -> None:
    app = setup
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("choose_chats", CHATS[:2]),
            ("select", "auto"),
            ("choose_media_filter", PromptBack),  # Esc: back to the mode
            ("select", BACK),  # back to the channels
            ("choose_chats", CHATS[:1]),
            ("select", "auto"),
            ("choose_media_filter", MediaFilter.all()),
        ],
    )
    results = await batch_flow(app)
    assert [(c.title, r) for c, r in results] == [("Podcast A", "3 downloaded")]
    assert not script.answers


async def test_batch_esc_at_the_first_question_leaves(
    monkeypatch: pytest.MonkeyPatch, setup: FakeApp
) -> None:
    app = setup
    ScriptedPrompts(monkeypatch, [("choose_chats", PromptBack)])
    assert await batch_flow(app) == []
    assert app.fake_manager.runs == []


async def test_batch_without_channels(monkeypatch: pytest.MonkeyPatch, setup: FakeApp) -> None:
    app = setup
    ScriptedPrompts(monkeypatch, [("choose_chats", [])])
    assert await batch_flow(app) == []
    assert "No channel selected." in console_text(app.console)


async def test_batch_stops_after_cancel(monkeypatch: pytest.MonkeyPatch, setup: FakeApp) -> None:
    app = setup
    original = app.download

    async def download_then_ctrl_c(chat_id, entries):  # type: ignore[no-untyped-def]
        outcome = await original(chat_id, entries[:1])
        outcome.cancelled = True  # as if Ctrl+C was pressed during the first channel
        return outcome

    monkeypatch.setattr(app, "download", download_then_ctrl_c)
    results = await batch_flow(app, CHATS, auto=True, media_filter=MediaFilter.all())
    assert len(results) == 1 and results[0][1] == "1 downloaded (cancelled)"
    assert "Batch stopped" in console_text(app.console)


# ─── the channel page ─────────────────────────────────────────


async def test_interactive_download_flow(monkeypatch: pytest.MonkeyPatch, setup: FakeApp) -> None:
    app = setup
    chat = CHATS[0]
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("choose_media_filter", MediaFilter.all()),
            ("select", choice_value("Show the table of contents")),
            ("select", choice_value("Download all pending (3 files")),
            ("confirm", True),  # download 3 files?
            ("select", "export"),
            ("checkbox", ["md", "json"]),
            ("select", BACK),
        ],
    )
    outcome = await ChannelFlow(app, chat).run()
    assert not script.answers
    assert script.pauses == 1  # the table of contents waits for a key
    assert outcome is not None and len(outcome.done) == 3
    out = console_text(app.console)
    assert "Table of contents" in out and "3 files downloaded" in out
    assert "📁 Intro" in out and "0/2 files" in out  # the outline of the channel page
    out_dir = app.settings.export_dir / str(chat.id)
    assert (out_dir / "INDEX.md").is_file() and (out_dir / "index.json").is_file()
    assert (out_dir / ".tgdl" / "catalog.sqlite").is_file()  # updated automatically


async def test_channel_page_comes_back_after_a_download(
    monkeypatch: pytest.MonkeyPatch, setup: FakeApp
) -> None:
    app = setup

    def nothing_left(choices: list[str]) -> None:
        assert not any("Download all pending" in t or "Choose files" in t for t in choices)
        assert any("Arrange folders" in t for t in choices)

    script = ScriptedPrompts(
        monkeypatch, [("select", "all"), ("confirm", True), ("select", back_after(nothing_left))]
    )
    outcome = await ChannelFlow(app, CHATS[0], media_filter=MediaFilter.all()).run()
    assert not script.answers
    assert outcome is not None and len(outcome.done) == 3  # the last download is what is returned
    assert "3 downloaded" in console_text(app.console)


async def test_leaving_the_channel_without_downloading(
    monkeypatch: pytest.MonkeyPatch, setup: FakeApp
) -> None:
    app = setup
    ScriptedPrompts(monkeypatch, [("select", BACK)])
    assert await ChannelFlow(app, CHATS[0], media_filter=MediaFilter.all()).run() is None
    assert app.fake_manager.runs == []


async def test_declining_the_download_returns_to_the_page(
    monkeypatch: pytest.MonkeyPatch, setup: FakeApp
) -> None:
    app = setup
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("select", "all"),
            ("confirm", False),
            ("select", "all"),
            ("confirm", PromptBack),  # Esc is "no" as well
            ("select", BACK),
        ],
    )
    assert await ChannelFlow(app, CHATS[0], media_filter=MediaFilter.all()).run() is None
    assert not script.answers and app.fake_manager.runs == []


async def test_esc_walks_back_through_the_first_questions(
    monkeypatch: pytest.MonkeyPatch, setup: FakeApp
) -> None:
    app = setup
    chat = CHATS[0]
    await ChannelFlow(app, chat, media_filter=MediaFilter.all(), auto=True).run()  # leaves a cache
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("choose_media_filter", MediaFilter.from_choices(["video"])),
            ("select", BACK),  # history question: back to the file types
            ("choose_media_filter", MediaFilter.from_choices(["pdf"])),
            ("select", HistoryMode.CACHE),
            ("select", BACK),
        ],
    )
    flow = ChannelFlow(app, chat)
    await flow.run()
    assert not script.answers
    assert flow.media_filter == MediaFilter.from_choices(["pdf"])
    assert "File types  video" in console_text(app.console)  # shown while asking the next question


async def test_esc_at_the_first_question_leaves_the_channel(
    monkeypatch: pytest.MonkeyPatch, setup: FakeApp
) -> None:
    app = setup
    ScriptedPrompts(monkeypatch, [("choose_media_filter", PromptBack)])
    assert await ChannelFlow(app, CHATS[0]).run() is None
    assert app.fake_api.fetch_calls == []  # nothing was loaded


async def test_file_types_can_be_changed_on_the_page(monkeypatch: pytest.MonkeyPatch, setup: FakeApp) -> None:
    app = setup
    seen: list[list[str]] = []
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("choose_media_filter", MediaFilter.from_choices(["video"])),
            ("select", lambda m, c: (seen.append(titles(c)), "types")[1]),
            ("choose_media_filter", PromptBack),  # Esc: nothing changes
            ("select", "types"),
            ("choose_media_filter", MediaFilter.all()),
            ("select", back_after(seen.append)),
        ],
    )
    await ChannelFlow(app, CHATS[0]).run()
    assert not script.answers
    assert any("Download all pending (2 files" in t for t in seen[0])
    assert any("File types: video (change)" in t for t in seen[0])
    assert any("Download all pending (3 files" in t for t in seen[1])
    assert any("File types: every file (change)" in t for t in seen[1])


async def test_no_files_for_the_file_types_keeps_the_page_open(
    monkeypatch: pytest.MonkeyPatch, setup: FakeApp
) -> None:
    app = setup

    def only_settings(choices: list[str]) -> None:
        assert not any("Download" in t or "Arrange" in t or "Verify" in t for t in choices)
        assert any("File types: audio" in t for t in choices)

    ScriptedPrompts(
        monkeypatch,
        [("choose_media_filter", MediaFilter.from_choices(["audio"])), ("select", back_after(only_settings))],
    )
    assert await ChannelFlow(app, CHATS[0]).run() is None
    assert "No files match the selected file types." in console_text(app.console)


async def test_retry_failed_downloads(monkeypatch: pytest.MonkeyPatch, setup: FakeApp) -> None:
    app = setup
    chat = CHATS[0]
    failing = app.fake_api.histories[chat.id][1].id
    app.fake_manager = FakeManager(fail={failing})
    ScriptedPrompts(
        monkeypatch,
        [
            ("select", "all"),
            ("confirm", True),
            ("confirm", True),  # retry 1 failed download?
            ("confirm", False),  # still failing: give up
        ],
    )
    outcome = await ChannelFlow(app, chat, media_filter=MediaFilter.all(), post_menu=False).run()
    assert outcome is not None
    assert app.fake_manager.runs[1] == [failing]  # only the failed one was retried
    assert outcome.failed == {failing: "boom"}
    out = console_text(app.console)
    assert "Failed downloads" in out and "1 failed" in out


async def test_verify_redownloads_partial_files(monkeypatch: pytest.MonkeyPatch, setup: FakeApp) -> None:
    app = setup
    chat = CHATS[0]
    await ChannelFlow(app, chat, media_filter=MediaFilter.all(), auto=True).run()
    victim = app.settings.export_dir / str(chat.id) / "Intro" / "A-intro.mp4"
    victim.write_bytes(b"short")
    ScriptedPrompts(
        monkeypatch,
        [
            ("select", HistoryMode.CACHE),  # cached history exists now
            ("select", "all"),  # the partial file is pending
            ("confirm", True),  # download 1 file?
            ("select", "verify"),
            ("select", BACK),
        ],
    )
    await ChannelFlow(app, chat, media_filter=MediaFilter.all()).run()
    assert victim.stat().st_size == 120
    assert "3 ok" in console_text(app.console)

    # And the explicit verify path: corrupt again, then verify → delete → re-download.
    victim.write_bytes(b"short")
    ScriptedPrompts(
        monkeypatch,
        [("select", HistoryMode.CACHE), ("select", "verify"), ("confirm", True), ("select", BACK)],
    )
    await ChannelFlow(app, chat, media_filter=MediaFilter.all()).run()
    assert victim.stat().st_size == 120
    assert "1 partial" in console_text(app.console)


async def test_verify_can_leave_partial_files_alone(monkeypatch: pytest.MonkeyPatch, setup: FakeApp) -> None:
    app = setup
    chat = CHATS[0]
    await ChannelFlow(app, chat, media_filter=MediaFilter.all(), auto=True).run()
    victim = app.settings.export_dir / str(chat.id) / "Intro" / "A-intro.mp4"
    victim.write_bytes(b"short")
    runs = len(app.fake_manager.runs)
    ScriptedPrompts(
        monkeypatch,
        [("select", HistoryMode.CACHE), ("select", "verify"), ("confirm", PromptBack), ("select", BACK)],
    )
    await ChannelFlow(app, chat, media_filter=MediaFilter.all()).run()
    assert victim.read_bytes() == b"short" and len(app.fake_manager.runs) == runs


async def test_strategy_change_offers_reorganize(monkeypatch: pytest.MonkeyPatch, setup: FakeApp) -> None:
    app = setup
    chat = CHATS[1]
    await ChannelFlow(app, chat, media_filter=MediaFilter.all(), auto=True).run()  # by_caption layout
    out_dir = app.settings.export_dir / str(chat.id)
    assert (out_dir / "Intro" / "B-intro.mp4").is_file()
    downloads_before = len(app.fake_manager.runs)

    script = ScriptedPrompts(
        monkeypatch,
        [
            ("select", HistoryMode.CACHE),
            ("select", "strategy"),
            ("select", 1),  # the other strategy ("flat": everything in "All files")
            ("select", "all"),
            ("confirm", True),  # move them to the new layout first?
            ("select", BACK),
        ],
    )
    await ChannelFlow(app, chat, media_filter=MediaFilter.all()).run()
    assert not script.answers
    assert (out_dir / "All files" / "B-intro.mp4").is_file()
    assert not (out_dir / "Intro").exists()  # emptied folders removed
    assert len(app.fake_manager.runs) == downloads_before  # nothing downloaded again
    manifest = Manifest.load(meta_dir(out_dir))
    assert manifest.strategy == "flat"
    assert all(r.path.startswith("All files/") for r in manifest.records)
    assert all(r.status is EntryStatus.DONE for r in manifest.records)
    out = console_text(app.console)
    assert "Organized with “Flat”" in out and "Moved 3 files" in out


async def test_organization_page_details_and_back(monkeypatch: pytest.MonkeyPatch, setup: FakeApp) -> None:
    app = setup
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("select", "strategy"),
            ("select", "details"),
            ("select", BACK),  # nothing changed
            ("select", "strategy"),
            ("select", 0),  # the current one again: nothing changed either
            ("select", BACK),
        ],
    )
    flow = ChannelFlow(app, CHATS[0], media_filter=MediaFilter.all())
    await flow.run()
    assert not script.answers and script.pauses == 1
    assert flow.result is not None and flow.result.strategy == "by_caption"
    out = console_text(app.console)
    assert "Indexing strategies" in out and "edges_reply" in out


# ─── the tree ─────────────────────────────────────────────────


async def test_choosing_in_the_tree_downloads_only_that(
    monkeypatch: pytest.MonkeyPatch, setup: FakeApp
) -> None:
    app = setup
    chat = CHATS[0]
    wanted = app.fake_api.histories[chat.id][1].id
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("select", "pick"),
            ("tree", tree_pick("A-intro.mp4")),
            ("confirm", True),
            ("select", back_after(lambda t: None)),
        ],
    )
    outcome = await ChannelFlow(app, chat, media_filter=MediaFilter.all()).run()
    assert not script.answers
    assert outcome is not None and [e.msg.id for e in outcome.done] == [wanted]
    assert app.fake_manager.runs == [[wanted]]
    options = script.trees[0]
    assert options["title"] == "Podcast A" and options["crumbs"] == ("Podcast A",)
    assert options["can_choose"] is True and options["arrange"] is False
    assert options["stored"] == [] and len(options["base"]) == 3


async def test_declining_the_download_reopens_the_tree_with_the_choice(
    monkeypatch: pytest.MonkeyPatch, setup: FakeApp
) -> None:
    app = setup
    chat = CHATS[0]
    wanted = app.fake_api.histories[chat.id][1].id
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("select", "pick"),
            ("tree", tree_pick("A-intro.mp4")),
            ("confirm", False),  # not yet: back to the tree
            ("tree", tree_pick(keep=True)),  # confirm what was already chosen
            ("confirm", True),
            ("select", BACK),
        ],
    )
    outcome = await ChannelFlow(app, chat, media_filter=MediaFilter.all()).run()
    assert not script.answers
    assert script.trees[1]["chosen"] == {wanted}
    assert outcome is not None and app.fake_manager.runs == [[wanted]]


async def test_going_back_from_the_tree_keeps_the_choice(
    monkeypatch: pytest.MonkeyPatch, setup: FakeApp
) -> None:
    app = setup
    seen: list[list[str]] = []
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("select", "pick"),
            ("tree", tree_pick("A-intro.mp4", "A-notes.pdf", confirmed=False)),
            ("select", lambda m, c: (seen.append(titles(c)), "pick")[1]),
            ("tree", tree_pick(keep=True, confirmed=False)),
            ("select", BACK),
        ],
    )
    await ChannelFlow(app, CHATS[0], media_filter=MediaFilter.all()).run()
    assert not script.answers
    assert "Choose files in the tree (2 chosen)" in seen[0]
    assert len(script.trees[1]["chosen"]) == 2
    assert "2 files chosen in the tree" in console_text(app.console)
    assert app.fake_manager.runs == []


async def test_confirming_the_tree_with_nothing_pending(
    monkeypatch: pytest.MonkeyPatch, setup: FakeApp
) -> None:
    app = setup
    ScriptedPrompts(monkeypatch, [("select", "pick"), ("tree", tree_pick()), ("select", BACK)])
    await ChannelFlow(app, CHATS[0], media_filter=MediaFilter.all()).run()
    assert "Nothing that is still pending was chosen." in console_text(app.console)


RENAME = [{"op": "rename_dir", "path": ["Intro"], "name": "Start here"}]


async def test_arranged_folders_are_stored_and_used(monkeypatch: pytest.MonkeyPatch, setup: FakeApp) -> None:
    app = setup
    chat = CHATS[0]
    out_dir = app.settings.export_dir / str(chat.id)
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("select", "arrange"),
            ("tree", tree_pick(confirmed=False, ops=RENAME)),
            ("select", "all"),
            ("confirm", True),
            ("select", BACK),
        ],
    )
    flow = ChannelFlow(app, chat, media_filter=MediaFilter.all())
    await flow.run()
    assert not script.answers
    assert script.trees[0]["arrange"] is True
    assert (out_dir / "Start here" / "A-intro.mp4").is_file() and not (out_dir / "Intro").exists()
    assert (out_dir / "Notes" / "A-notes.pdf").is_file()
    stored = json.loads((out_dir / ".tgdl" / "arrangement.json").read_text(encoding="utf-8"))
    assert stored == {"version": 1, "strategies": {"by_caption": RENAME}}
    out = console_text(app.console)
    assert "Your folder arrangement was saved." in out
    assert "2 files placed by your own arrangement" in out

    # The next visit starts from the stored arrangement, and nothing is downloaded again.
    runs = len(app.fake_manager.runs)
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("select", HistoryMode.CACHE),
            ("select", "arrange"),
            ("tree", tree_pick(confirmed=False)),
            ("select", BACK),
        ],
    )
    await ChannelFlow(app, chat, media_filter=MediaFilter.all()).run()
    assert script.trees[0]["stored"] == RENAME
    first_video = app.fake_api.histories[chat.id][1].id
    assert script.trees[0]["base"][first_video] == (("Intro",), "A-intro.mp4")
    assert len(app.fake_manager.runs) == runs
    await ChannelFlow(app, chat, media_filter=MediaFilter.all(), auto=True).run()
    assert len(app.fake_manager.runs) == runs  # automatic runs see the same folders


async def test_arranging_moves_what_is_already_downloaded(
    monkeypatch: pytest.MonkeyPatch, setup: FakeApp
) -> None:
    app = setup
    chat = CHATS[0]
    out_dir = app.settings.export_dir / str(chat.id)
    await ChannelFlow(app, chat, media_filter=MediaFilter.all(), auto=True).run()
    assert (out_dir / "Intro" / "A-intro.mp4").is_file()
    runs = len(app.fake_manager.runs)

    script = ScriptedPrompts(
        monkeypatch,
        [
            ("select", HistoryMode.CACHE),
            ("select", "arrange"),
            ("tree", tree_pick(confirmed=False, ops=RENAME)),
            ("confirm", True),  # move 2 downloaded files to the new folders?
            ("select", back_after(lambda t: None)),
        ],
    )
    await ChannelFlow(app, chat, media_filter=MediaFilter.all()).run()
    assert not script.answers
    assert (out_dir / "Start here" / "A-intro.mp4").is_file() and not (out_dir / "Intro").exists()
    manifest = Manifest.load(meta_dir(out_dir))
    assert sorted(r.path for r in manifest.records) == [
        "Notes/A-notes.pdf",
        "Start here/A-intro.mp4",
        "Start here/A-more.mp4",
    ]
    assert "Moved 2 files" in console_text(app.console)

    # Going back to the strategy's folders moves them back.
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("select", HistoryMode.CACHE),
            ("select", "arrange"),
            ("tree", tree_pick(confirmed=False, ops=[])),
            ("confirm", True),
            ("select", BACK),
        ],
    )
    await ChannelFlow(app, chat, media_filter=MediaFilter.all()).run()
    assert (out_dir / "Intro" / "A-intro.mp4").is_file() and not (out_dir / "Start here").exists()
    assert not (out_dir / ".tgdl" / "arrangement.json").exists()
    assert len(app.fake_manager.runs) == runs  # never downloaded again


async def test_declining_the_move_after_arranging(monkeypatch: pytest.MonkeyPatch, setup: FakeApp) -> None:
    app = setup
    chat = CHATS[0]
    out_dir = app.settings.export_dir / str(chat.id)
    await ChannelFlow(app, chat, media_filter=MediaFilter.all(), auto=True).run()
    seen: list[list[str]] = []
    ScriptedPrompts(
        monkeypatch,
        [
            ("select", HistoryMode.CACHE),
            ("select", "arrange"),
            ("tree", tree_pick(confirmed=False, ops=RENAME)),
            ("confirm", False),
            ("select", back_after(seen.append)),
        ],
    )
    await ChannelFlow(app, chat, media_filter=MediaFilter.all()).run()
    assert (out_dir / "Intro" / "A-intro.mp4").is_file()  # left where it was
    assert any("Download all pending (2 files" in t for t in seen[0])
    assert "count as not downloaded" in console_text(app.console).replace("\n", " ")


async def test_arranging_takes_unfinished_downloads_along(
    monkeypatch: pytest.MonkeyPatch, setup: FakeApp
) -> None:
    app = setup
    chat = CHATS[0]
    out_dir = app.settings.export_dir / str(chat.id)
    part = out_dir / "Intro" / "A-intro.mp4.part"
    part.parent.mkdir(parents=True)
    part.write_bytes(b"half")
    ScriptedPrompts(
        monkeypatch,
        [("select", "arrange"), ("tree", tree_pick(confirmed=False, ops=RENAME)), ("select", BACK)],
    )
    await ChannelFlow(app, chat, media_filter=MediaFilter.all()).run()
    assert (out_dir / "Start here" / "A-intro.mp4.part").read_bytes() == b"half"
    assert not part.exists()


async def test_each_strategy_has_its_own_arrangement(monkeypatch: pytest.MonkeyPatch, setup: FakeApp) -> None:
    app = setup
    chat = CHATS[0]
    flat = [{"op": "rename_dir", "path": ["All files"], "name": "Everything"}]
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("select", "arrange"),
            ("tree", tree_pick(confirmed=False, ops=RENAME)),
            ("select", "strategy"),
            ("select", 1),
            ("select", "arrange"),
            ("tree", tree_pick(confirmed=False, ops=flat)),
            ("select", "strategy"),
            ("select", 0),
            ("select", "arrange"),
            ("tree", tree_pick(confirmed=False)),
            ("select", BACK),
        ],
    )
    await ChannelFlow(app, chat, media_filter=MediaFilter.all()).run()
    assert not script.answers
    assert script.trees[1]["stored"] == []  # the other strategy starts clean
    assert script.trees[2]["stored"] == RENAME  # and the first one kept its own
    path = app.settings.export_dir / str(chat.id) / ".tgdl" / "arrangement.json"
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["strategies"] == {"by_caption": RENAME, "flat": flat}


# ─── menu flows ───────────────────────────────────────────────


async def test_inspect_flow_details_and_back(monkeypatch: pytest.MonkeyPatch, setup: FakeApp) -> None:
    app = setup

    def no_downloads(entries: Any, options: dict[str, Any]) -> PickResult:
        assert options["can_choose"] is False
        return PickResult(True, [], list(options["stored"]), False)

    script = ScriptedPrompts(
        monkeypatch,
        [
            ("choose_chat", CHATS[2]),
            ("select", "strategy"),
            ("select", "details"),
            ("select", 1),
            ("select", "arrange"),
            ("tree", no_downloads),
            ("select", back_after(lambda t: None)),
            ("choose_chat", None),  # back from the channel list: the main menu
        ],
    )
    await flows.inspect_flow(app)
    assert not script.answers
    out = console_text(app.console)
    assert "edges_reply" in out  # arbitrary stats keys in the details view
    assert app.fake_manager.runs == []  # inspect never downloads
    inspect_menu = [c for kind, _, c in script.calls if kind == "select"][-1]
    assert not any("Download" in t or "Choose files" in t for t in titles(inspect_menu))


async def test_download_flow_returns_to_the_channel_list(
    monkeypatch: pytest.MonkeyPatch, setup: FakeApp
) -> None:
    app = setup
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("choose_chat", CHATS[0]),
            ("choose_media_filter", PromptBack),  # Esc at the first question: the channel list again
            ("choose_chat", CHATS[1]),
            ("choose_media_filter", MediaFilter.all()),
            ("select", BACK),
            ("choose_chat", None),
        ],
    )
    await flows.download_flow(app)
    assert not script.answers
    assert [c for c, _ in app.fake_api.fetch_calls] == [CHATS[1].id]


async def test_main_menu_survives_errors_and_exits(monkeypatch: pytest.MonkeyPatch, setup: FakeApp) -> None:
    app = setup
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("select", "settings"),
            ("select", BACK),  # the Settings page: Back (or "Check this installation")
            ("select", "download"),
            ("choose_chat", None),  # back
            ("select", PromptBack),  # Esc at the main menu: nothing happens
            ("select", "search"),
            ("text", PromptCancelled),  # Ctrl+C inside a flow: back to the menu
            ("select", "exit"),
        ],
    )
    assert await main_menu(app) == 0
    assert not script.answers and script.pauses == 0  # the Settings page asks (Back), it does not pause
    out = console_text(app.console)
    assert "Settings" in out and "api_hash" in out and "Bye." in out
    assert "Cancelled — back to the main menu." in out
    assert "0123456789abcdef0123456789abcdef" not in out  # the hash is masked


async def test_main_menu_reports_errors_and_goes_on(monkeypatch: pytest.MonkeyPatch, setup: FakeApp) -> None:
    app = setup

    async def broken() -> list[Any]:
        raise RuntimeError("no chats today")

    monkeypatch.setattr(app, "chats", broken)
    ScriptedPrompts(monkeypatch, [("select", "download"), ("select", "exit")])
    assert await main_menu(app) == 0
    assert "no chats today" in console_text(app.console)


async def test_search_page_shows_results_until_left(monkeypatch: pytest.MonkeyPatch, setup: FakeApp) -> None:
    app = setup
    await ChannelFlow(app, CHATS[0], media_filter=MediaFilter.all(), auto=True).run()
    script = ScriptedPrompts(monkeypatch, [("text", "intro"), ("text", "zzzz"), ("text", PromptBack)])
    await flows.search_flow(app)
    assert not script.answers
    out = console_text(app.console)
    assert "result(s) for 'intro'" in out and "No results for 'zzzz'" in out


# ─── pages on a real terminal ─────────────────────────────────


def terminal_app(tmp_path: Path) -> FakeApp:
    console = Console(
        file=io.StringIO(),
        width=120,
        height=40,
        force_terminal=True,
        color_system=None,
        legacy_windows=False,
    )
    histories = {c.id: history(c.title.split()[-1]) for c in CHATS}
    app = FakeApp(make_settings(tmp_path), FakeApi(CHATS, histories), console=console)
    assert app.screen.enabled
    return app


def pages(app: FakeApp) -> list[str]:
    """What each page showed, in order (the screen is cleared between them)."""
    return app.console.file.getvalue().split(CLEAR)[1:]  # type: ignore[attr-defined]


async def test_every_step_is_a_page_of_its_own(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    install_fake_pipeline(monkeypatch)
    app = terminal_app(tmp_path)
    ScriptedPrompts(
        monkeypatch,
        [
            ("select", "download"),
            ("choose_chat", CHATS[0]),
            ("choose_media_filter", MediaFilter.all()),
            ("select", "all"),
            ("confirm", True),
            ("select", BACK),
            ("choose_chat", None),
            ("select", "exit"),
        ],
    )
    assert await main_menu(app) == 0
    shown = pages(app)
    heads = [" ".join(page.splitlines()[0].split()) for page in shown]
    assert heads == [
        "tgdl",  # main menu
        "tgdl › Download",  # channel list
        "tgdl › Download › Podcast A",  # file types
        "tgdl › Download › Podcast A",  # loading
        "tgdl › Download › Podcast A",  # the channel page
        "tgdl › Download › Podcast A › Download",  # the confirmation
        "tgdl › Download › Podcast A › Downloading",
        "tgdl › Download › Podcast A",  # back on the channel page
        "tgdl › Download",
        "tgdl",
    ]
    assert "Telegram channel downloader" in shown[0] and "Telegram channel downloader" in shown[-1]
    assert "3 files" in shown[5] and "Destination" in shown[5]
    # The result of the download is told on the page that follows it, and only there.
    assert "3 files downloaded" in shown[7] and "3 downloaded" in shown[7]
    assert "3 files downloaded" not in shown[8] and "3 files downloaded" not in shown[9]


async def test_errors_become_a_note_of_the_main_menu(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    install_fake_pipeline(monkeypatch)
    app = terminal_app(tmp_path)

    async def broken() -> list[Any]:
        raise RuntimeError("no chats today")

    monkeypatch.setattr(app, "chats", broken)
    ScriptedPrompts(monkeypatch, [("select", "download"), ("select", "exit")])
    assert await main_menu(app) == 0
    shown = pages(app)
    assert "no chats today" not in shown[0]
    assert "no chats today" in shown[-1]  # on the main menu the user came back to
