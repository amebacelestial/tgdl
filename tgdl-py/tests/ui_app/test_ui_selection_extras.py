"""`tgdl download` and `tgdl sync` with `--topic`, `--tag` and `--pinned`: the command line,
automatic mode, several sources, post links, the channel page, and what the next sync takes.
Fake TDLib, pipeline and downloader; nothing connects."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest
from test_ui_sources import n, run_cli, squeezed
from ui_fakes import FakeApi, FakeApp, ScriptedPrompts, console_text, install_fake_pipeline, make_settings

from factories import doc, photo, text, video
from tgdl import cli, sync
from tgdl.app import EXIT_ERROR, EXIT_OK, EXIT_USAGE, App
from tgdl.indexer.filters import MediaFilter
from tgdl.models import ChannelInfo, Chat, ChatKind, Message
from tgdl.selection import Selection
from tgdl.store.layout import meta_dir
from tgdl.ui.flows import ChannelFlow, SyncStatus, sync_round
from tgdl.ui.prompts import BACK

FORUM = Chat(-1001, "Hobby Forum", ChatKind.SUPERGROUP, is_forum=True, usernames=("hobbyforum",))
PLAIN = Chat(-1002, "Plain Channel", ChatKind.CHANNEL, usernames=("plainchannel",))
OTHER = Chat(-1003, "Other Forum", ChatKind.SUPERGROUP, is_forum=True)
TOPICS = {12: "News", 15: "Newsletter", 20: "Câmera"}


def moved(chat: Chat, *messages: Message) -> list[Message]:
    return [dataclasses.replace(m, chat_id=chat.id) for m in messages]


def histories() -> dict[int, list[Message]]:
    """The fake pipeline files a message under the first word of its caption."""
    return {
        FORUM.id: moved(
            FORUM,
            text("Menu #jazz #blues", id=n(1)),
            video("Intro #Jazz", file_name="intro.mp4", size=100, id=n(2), topic_id=12),
            photo("Album #Decoração", size=10, id=n(3), album_id=7, topic_id=12),
            photo("", size=10, id=n(4), album_id=7, topic_id=12),
            doc("notes.pdf", "", size=50, id=n(5), album_id=7, topic_id=12),
            text("Header #blues", id=n(6)),
            video("Shot", file_name="shot.mp4", size=100, id=n(7), topic_id=20),
            doc("rules.pdf", "Rules", size=20, id=n(8), is_pinned=True),
            video("Outro", file_name="outro.mp4", size=100, id=n(9), topic_id=15),
        ),
        PLAIN.id: moved(
            PLAIN,
            video("Talk #jazz", file_name="talk.mp4", size=10, id=n(1)),
            doc("plain.pdf", "Paper", size=10, id=n(2)),
        ),
        OTHER.id: moved(OTHER, video("Clip", file_name="clip.mp4", size=10, id=n(1), topic_id=3)),
    }


def make_api(topics: dict[int, str] | None = None) -> FakeApi:
    api = FakeApi([FORUM, PLAIN, OTHER], histories())
    api.infos[FORUM.id] = ChannelInfo(
        chat_id=FORUM.id, is_forum=True, topics=dict(topics or TOPICS), pinned_ids=frozenset({n(4)})
    )
    api.infos[OTHER.id] = ChannelInfo(chat_id=OTHER.id, is_forum=True, topics={3: "Clips"})
    return api


def download(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *argv: str, api: FakeApi | None = None) -> Any:
    """`tgdl download ...` end to end: (exit code, output, the downloads)."""
    code, out, _, manager, _ = run_cli(monkeypatch, tmp_path, "download", *argv, api=api or make_api())
    return code, out, manager.runs


# ─── each option ──────────────────────────────────────────────


@pytest.mark.parametrize(
    ("argv", "files", "line"),
    [
        (["--topic", "news"], [2, 3, 4, 5], 'Selection: topic "News" — 4 of 7 pending files match'),
        (["--topic", "camera", "--topic", "15"], [7, 9], 'topic "Câmera" or "Newsletter" — 2 of 7'),
        (["--topic", "general"], [8], 'Selection: topic "General" — 1 of 7 pending files matches'),
        (["--tag", "#JAZZ"], [2], "Selection: tag #jazz — 1 of 7 pending files matches"),
        (["--tag", "decoracao"], [3, 4, 5], "Selection: tag #decoracao — 3 of 7"),  # the album
        (["--tag", "jazz", "--tag", "Decoração"], [2, 3, 4, 5], "tag #jazz or #decoração — 4 of 7"),
        (["--pinned"], [3, 4, 5, 8], "Selection: pinned — 4 of 7 pending files match"),  # the album
    ],
)
def test_each_option(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, argv: list[str], files: list[int], line: str
) -> None:
    code, out, runs = download(monkeypatch, tmp_path, "Hobby Forum", *argv, "--yes")
    assert code == EXIT_OK, out
    assert runs == [[n(number) for number in files]]
    assert line in out


@pytest.mark.parametrize(
    ("argv", "files"),
    [
        (["--topic", "news", "--pinned"], [3, 4, 5]),
        (["--topic", "12", "--tag", "jazz", "--name", "*.mp4"], [2]),
        (["--pinned", "--types", "pdf"], [5, 8]),
        (["--tag", "decoracao", "--max-size", "20"], [3, 4]),
        (["--topic", "news", "--messages", "3-4", "9"], [3, 4]),
        (["--pinned", "--until", "2000-01-01"], []),
    ],
)
def test_every_option_must_hold(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, argv: list[str], files: list[int]
) -> None:
    code, out, runs = download(monkeypatch, tmp_path, "Hobby Forum", *argv, "--yes")
    assert code == EXIT_OK, out
    assert runs == ([[n(number) for number in files]] if files else [])


def test_a_hashtag_only_a_menu_and_a_header_carry_takes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    code, out, runs = download(monkeypatch, tmp_path, "Hobby Forum", "--tag", "blues", "--yes")
    assert (code, runs) == (EXIT_OK, [])
    assert "Selection: tag #blues — no file matches it (0 of 7 pending)" in out
    assert "carries" not in out  # posts carry it: that is no typo

    code, out, runs = download(monkeypatch, tmp_path / "2", "Hobby Forum", "--tag", "pyhton", "--yes")
    assert (code, runs) == (EXIT_OK, [])
    assert "No message of this channel carries #pyhton." in out


def test_no_pinned_post_is_said_plainly(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    code, out, runs = download(monkeypatch, tmp_path, "Plain Channel", "--pinned", "--yes")
    assert (code, runs) == (EXIT_OK, [])
    assert "Selection: pinned — no file matches it (0 of 2 pending)" in out
    assert "No message of this channel is pinned." in out


# ─── topics that are not there ────────────────────────────────


@pytest.mark.parametrize(
    ("chat", "topic", "error"),
    [
        (
            "Hobby Forum",
            "sports",
            "Hobby Forum: --topic 'sports': no topic of this chat has that name or id. Its topics: "
            "'Câmera' (20), 'General' (1), 'News' (12), 'Newsletter' (15)",
        ),
        (
            "Hobby Forum",
            "new",
            "Hobby Forum: --topic 'new' matches 2 topics: 'News' (12), 'Newsletter' (15). To take one, "
            "give more of the name, or the topic id (--topic 12)",
        ),
        (
            "Plain Channel",
            "news",
            "Plain Channel: --topic 'news': this chat is not a forum, so it has no topics",
        ),
    ],
)
def test_a_topic_that_is_not_there_is_a_usage_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, chat: str, topic: str, error: str
) -> None:
    code, out, runs = download(monkeypatch, tmp_path, chat, "--topic", topic, "--yes")
    assert (code, runs) == (EXIT_USAGE, [])
    assert squeezed(error) in squeezed(out)


def test_with_several_sources_the_chat_without_the_topic_fails_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    code, out, runs = download(
        monkeypatch, tmp_path, "Plain Channel", "Hobby Forum", "Other Forum", "--topic", "News", "--yes"
    )
    assert code == EXIT_ERROR, out
    assert runs == [[n(2), n(3), n(4), n(5)]]
    summary = squeezed(out[out.index("Summary") :])
    assert squeezed("error: Plain Channel: --topic 'News': this chat is not a forum") in summary
    assert (
        squeezed("error: Other Forum: --topic 'News': no topic of this chat has that name or id") in summary
    )


async def test_without_yes_the_batch_reports_the_chat_without_the_topic(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from tgdl.ui.flows.download import DownloadOptions, download_sources

    install_fake_pipeline(monkeypatch)
    app = FakeApp(make_settings(tmp_path), make_api())
    script = ScriptedPrompts(monkeypatch, [("select", "auto"), ("choose_media_filter", MediaFilter.all())])
    code = await download_sources(
        app, ["Plain Channel", "Hobby Forum"], DownloadOptions(only=Selection(topics=("news",)))
    )
    assert code == EXIT_ERROR and not script.answers
    assert app.fake_manager.runs == [[n(2), n(3), n(4), n(5)]]
    out = squeezed(console_text(app.console))
    assert squeezed("Plain Channel: --topic 'news': this chat is not a forum") in out


# ─── with a post link ─────────────────────────────────────────


@pytest.mark.parametrize(
    ("argv", "files", "why"),
    [
        (["https://t.me/hobbyforum/4", "--topic", "news"], [3, 4, 5], ""),  # the link's album, in the topic
        (["https://t.me/hobbyforum/3?single", "--tag", "decoracao"], [3], ""),
        (["https://t.me/hobbyforum/4", "--pinned", "--types", "pdf"], [5], ""),
        (
            ["https://t.me/hobbyforum/9", "--topic", "news"],
            [],
            'Nothing to download from post 9: the other options (topic "news") leave out its file.',
        ),
        (
            ["https://t.me/hobbyforum/2", "--pinned"],
            [],
            "Nothing to download from post 2: the other options (pinned) leave out its file.",
        ),
    ],
)
def test_a_post_link_with_the_options(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, argv: list[str], files: list[int], why: str
) -> None:
    code, out, runs = download(monkeypatch, tmp_path, *argv, "--yes")
    assert code == EXIT_OK, out
    assert runs == ([[n(number) for number in files]] if files else [])
    assert squeezed(why) in squeezed(out)


def test_a_post_link_in_a_chat_that_is_no_forum(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    code, out, runs = download(
        monkeypatch, tmp_path, "https://t.me/plainchannel/1", "--topic", "news", "--yes"
    )
    assert (code, runs) == (EXIT_USAGE, [])
    assert squeezed("Plain Channel: --topic 'news': this chat is not a forum") in squeezed(out)


# ─── the channel page ─────────────────────────────────────────


async def test_the_page_opens_with_the_matching_files_chosen(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    install_fake_pipeline(monkeypatch)
    app = FakeApp(make_settings(tmp_path), make_api())
    seen: list[list[str]] = []

    def look(message: str, choices: Any) -> Any:
        seen.append([c.title for c in choices if isinstance(getattr(c, "title", None), str)])
        return "chosen"

    script = ScriptedPrompts(monkeypatch, [("select", look), ("confirm", True), ("select", BACK)])
    only = Selection(topics=("news",), pinned=True)
    outcome = await ChannelFlow(app, FORUM, media_filter=MediaFilter.all(), only=only).run()
    assert not script.answers
    assert seen[0][0] == "Download the 3 chosen files (~70 B)"
    assert outcome is not None and sorted(e.msg.id for e in outcome.done) == [n(3), n(4), n(5)]
    out = console_text(app.console)
    assert 'Selection: topic "News" · pinned — 3 of 7 pending files match' in out
    # A choice of pinned posts is for once, and the channel was never downloaded before: sync
    # does not follow it (no mark, no filter).
    state = sync.load_state(meta_dir(app.settings.export_dir / str(FORUM.id)))
    assert (state.followed, state.mark, state.filter) == (False, None, None)


# ─── what the next sync takes ─────────────────────────────────


def sync_state(tmp_path: Path, chat: Chat = FORUM) -> sync.SyncState:
    return sync.load_state(meta_dir(tmp_path / "export" / str(chat.id)))


def posted(api: FakeApi, chat: Chat, *messages: Message) -> None:
    api.histories[chat.id].extend(moved(chat, *messages))


def test_a_topic_is_standing_for_sync(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """`tgdl download CHAT --topic News --yes`, then a plain `tgdl sync`: what came in to
    that topic, nothing else — also after the topic was renamed."""
    api = make_api()
    code, out, runs = download(monkeypatch, tmp_path, "Hobby Forum", "--topic", "News", "--yes", api=api)
    assert code == EXIT_OK and runs == [[n(2), n(3), n(4), n(5)]]
    standing = sync.StandingFilter(types=sync.DEFAULT_TYPES, topics=((12, "News"),))
    assert sync_state(tmp_path).filter == standing

    posted(api, FORUM, video("New in news", file_name="a.mp4", size=5, id=n(30), topic_id=12))
    posted(api, FORUM, video("New elsewhere", file_name="b.mp4", size=5, id=n(31), topic_id=15))
    api.infos[FORUM.id] = dataclasses.replace(api.infos[FORUM.id], topics={**TOPICS, 12: "World news"})
    code, out, _, manager, _ = run_cli(monkeypatch, tmp_path, "sync", api=api)
    assert code == EXIT_OK, out
    assert manager.runs == [[n(30)]]
    assert 'archive · topic "News"' in out  # the name it had when it was chosen
    code, out, _, _, _ = run_cli(monkeypatch, tmp_path, "sync", "--list", api=api)
    assert code == EXIT_OK and 'topic "News"' in out


def test_a_hashtag_is_standing_for_sync(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    api = make_api()
    code, _, runs = download(monkeypatch, tmp_path, "Hobby Forum", "--tag", "jazz", "--yes", api=api)
    assert code == EXIT_OK and runs == [[n(2)]]
    assert sync_state(tmp_path).filter == sync.StandingFilter(types=sync.DEFAULT_TYPES, tags=("jazz",))

    posted(api, FORUM, video("Again #jazz", file_name="a.mp4", size=5, id=n(30)))
    posted(api, FORUM, video("Other #blues", file_name="b.mp4", size=5, id=n(31)))
    code, out, _, manager, _ = run_cli(monkeypatch, tmp_path, "sync", api=api)
    assert code == EXIT_OK, out
    assert manager.runs == [[n(30)]]


def test_pinned_is_for_once(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Posts are pinned after they came in, below the mark: a standing --pinned would miss
    them. The download stores no filter; as a one-off on a channel never downloaded before,
    it leaves the channel not followed. Followed, sync goes on with what was downloaded."""
    api = make_api()
    code, _, runs = download(monkeypatch, tmp_path, "Hobby Forum", "--pinned", "--yes", api=api)
    assert code == EXIT_OK and runs == [[n(3), n(4), n(5), n(8)]]
    assert (sync_state(tmp_path).followed, sync_state(tmp_path).filter) == (False, None)

    posted(api, FORUM, doc("later.pdf", "Later", size=5, id=n(30)))  # not pinned
    code, out, _, manager, _ = run_cli(monkeypatch, tmp_path, "sync", api=api)
    assert code == EXIT_OK and manager.runs == [], out
    assert squeezed("1 channel not followed left out: Hobby Forum") in squeezed(out)
    code, out, _, _, _ = run_cli(monkeypatch, tmp_path, "sync", "--resume", "Hobby Forum", api=api)
    assert code == EXIT_OK, out
    code, out, _, manager, _ = run_cli(monkeypatch, tmp_path, "sync", api=api)
    assert code == EXIT_OK, out
    assert manager.runs == [[n(30)]]  # the kinds of files downloaded: photos and documents
    assert "pinned" not in squeezed(sync_state(tmp_path).filter)


async def test_options_of_a_sync_run_replace_the_stored_ones_and_fail_where_they_cannot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    install_fake_pipeline(monkeypatch)
    app = FakeApp(make_settings(tmp_path), make_api())
    for chat in (FORUM, PLAIN):
        await ChannelFlow(app, chat, auto=True, media_filter=MediaFilter.all()).run()
    marks = {chat.id: sync_state(tmp_path, chat).mark for chat in (FORUM, PLAIN)}
    posted(app.fake_api, FORUM, video("Fresh", file_name="a.mp4", size=5, id=n(30), topic_id=20))
    posted(app.fake_api, FORUM, video("Fresh", file_name="b.mp4", size=5, id=n(31), topic_id=12))
    posted(app.fake_api, PLAIN, video("Fresh", file_name="c.mp4", size=5, id=n(30)))

    channels = [c for c in sync.sync_channels(app.settings.export_dir) if c.candidate]
    reports = await sync_round(app, channels, options=Selection(topics=("camera",)))
    by_title = {report.title: report for report in reports}
    assert by_title["Hobby Forum"].status is SyncStatus.UPDATED
    assert by_title["Hobby Forum"].filter == 'every file · topic "Câmera"'
    assert by_title["Plain Channel"].status is SyncStatus.FAILED
    assert "this chat is not a forum" in by_title["Plain Channel"].error
    assert app.fake_manager.runs[-1] == [n(30)]
    # A run with options of its own moves no mark, and the stored filter stays.
    assert {chat.id: sync_state(tmp_path, chat).mark for chat in (FORUM, PLAIN)} == marks
    assert sync_state(tmp_path).filter == sync.StandingFilter()


# ─── the command line ─────────────────────────────────────────


def test_the_options_end_in_the_selection() -> None:
    args = cli.build_parser().parse_args(
        [
            "download",
            "x",
            "--topic",
            " News ",
            "--topic",
            "12",
            "--tag",
            "#Jazz",
            "--tag",
            "jazz",
            "--pinned",
        ]
    )
    assert cli.selection_from_args(args) == Selection(topics=("News", "12"), tags=("jazz",), pinned=True)
    args = cli.build_parser().parse_args(["sync", "--tag", "blues", "--pinned"])
    assert cli.selection_from_args(args) == Selection(tags=("blues",), pinned=True)
    assert cli.selection_from_args(cli.build_parser().parse_args(["download", "x"])) is None


@pytest.mark.parametrize(
    ("argv", "problem"),
    [
        (["--topic", "  "], "argument --topic: the topic is empty"),
        (["--tag", "two words"], "argument --tag: invalid hashtag 'two words': one hashtag of letters"),
        (["--tag", "#a[b]"], "argument --tag: invalid hashtag '#a[b]'"),
        (["--tag", "#a‮b"], "argument --tag: invalid hashtag '#a\\u202eb'"),
    ],
)
def test_bad_values_are_usage_errors(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], argv: list[str], problem: str
) -> None:
    monkeypatch.setattr(App, "__init__", lambda *a, **k: pytest.fail("the app was started"))
    with pytest.raises(SystemExit) as stop:
        cli.main(["download", "x", *argv, "--yes"])
    assert stop.value.code == EXIT_USAGE
    assert squeezed(problem) in squeezed(capsys.readouterr().err)


def test_the_help_explains_them(capsys: pytest.CaptureFixture[str]) -> None:
    for command in ("download", "sync"):
        with pytest.raises(SystemExit):
            cli.build_parser().parse_args([command, "--help"])
        out = " ".join(capsys.readouterr().out.split())
        assert "--topic NAME" in out and "--tag HASHTAG" in out and "--pinned" in out
        assert "a file that a menu or header post only lists under it is not taken" in out
        assert "an album counts when one of its messages is pinned" in out
    assert "--topic and --tag replace the stored ones" in out


# ─── hostile names ────────────────────────────────────────────


def test_hostile_topic_names_are_shown_as_they_are_and_harmless(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    hostile = {12: "[red]News[/red]\x1b[2J", 15: "Evil‮txt.exe\nnext", 20: "Câmera"}
    api = make_api(hostile)
    code, out, runs = download(monkeypatch, tmp_path, "Hobby Forum", "--topic", "news", "--yes", api=api)
    assert code == EXIT_OK and runs == [[n(2), n(3), n(4), n(5)]]
    assert 'Selection: topic "[red]News[/red]' in out and "\x1b" not in out
    code, out, _ = download(monkeypatch, tmp_path / "2", "Hobby Forum", "--topic", "sports", "--yes", api=api)
    assert code == EXIT_USAGE
    assert "[red]News[/red]" in out and "‮" not in out and "\x1b" not in out
    assert "'Eviltxt.exe next' (15)" in out  # on one line, without what is no text


# ─── with the rest of tgdl: tgdl status, hooks ────────────────


def test_tgdl_status_shows_a_standing_topic_and_counts_its_files_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import json

    api = make_api()
    code, _, runs = download(monkeypatch, tmp_path, "Hobby Forum", "--topic", "News", "--yes", api=api)
    assert code == EXIT_OK and runs == [[n(2), n(3), n(4), n(5)]]
    posted(api, FORUM, video("New in news", file_name="a.mp4", size=5, id=n(30), topic_id=12))
    posted(api, FORUM, video("New elsewhere", file_name="b.mp4", size=7, id=n(31), topic_id=15))
    # A one-off download that takes nothing: the cached history gets the new posts, sync is untouched.
    code, _, runs = download(monkeypatch, tmp_path, "Hobby Forum", "--messages", "99", "--yes", api=api)
    assert code == EXIT_OK and runs == []

    code, out, _, _, _ = run_cli(monkeypatch, tmp_path, "status", "Hobby Forum", api=api)
    assert code == EXIT_OK, out
    assert squeezed(
        'Of the kinds this channel downloads (image, video, audio, pdf, archive · topic "News"): 1 not '
        "downloaded (5 B) — the next `tgdl sync` takes them"
    ) in squeezed(out)

    code, out, _, _, _ = run_cli(monkeypatch, tmp_path, "status", "Hobby Forum", "--json", api=api)
    assert code == EXIT_OK, out
    channel = json.loads(out)["channel"]
    assert channel["sync"]["filter"] == {
        "types": ["image", "video", "audio", "pdf", "archive"],
        "topics": [{"id": 12, "name": "News"}],
    }
    history = channel["history"]
    assert (history["wanted"], history["wanted_bytes"], history["for_sync"]) == (1, 5, 1)


async def test_a_run_narrowed_by_the_options_fires_one_channel_event(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hook_fakes import FakeSpawn, install_hooks
    from tgdl.ui.flows.download import DownloadOptions, download_sources

    install_fake_pipeline(monkeypatch)
    app = FakeApp(make_settings(tmp_path), make_api())
    spawn = FakeSpawn()
    install_hooks(app, spawn)
    only = Selection(topics=("news",), pinned=True)
    options = DownloadOptions(media_filter=MediaFilter.all(), yes=True, only=only)
    assert await download_sources(app, ["Hobby Forum"], options) == EXIT_OK
    assert app.hook_runner is not None
    await app.hook_runner.drain()
    assert spawn.events() == ["file", "file", "file", "channel"]
    (listed,) = spawn.lists
    files = sorted(e["file"]["relative_path"] for e in spawn.of("file"))
    assert sorted(item["relative_path"] for item in listed) == files and len(files) == 3
    (channel,) = spawn.of("channel")
    assert channel["downloaded"]["count"] == 3

    spawn.clear()
    nothing = DownloadOptions(media_filter=MediaFilter.all(), yes=True, only=Selection(tags=("blues",)))
    assert await download_sources(app, ["Hobby Forum"], nothing) == EXIT_OK
    await app.hook_runner.drain()
    assert spawn.requests == []  # a run that takes no file is no download
