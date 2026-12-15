"""Moving the files of a drive channel to another layout, through the real `App` and
`ChannelFlow`: the channel-page action, the offer before a download after the strategy
changed, and the offer after the folders were arranged."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import pytest
from drive_fakes import REASON_MESSAGES, AppApi, FakeDrive
from rich.console import Console
from test_drive_app import DriveApp, channel, content, expected_tree, make_channel, run_download, uploaded

from factories import CHAT_ID, video
from tgdl.app import AppError, HistoryMode
from tgdl.config import Settings
from tgdl.indexer.filters import MediaFilter
from tgdl.models import EntryStatus, IndexResult
from tgdl.ops.reorganize_remote import CLASH, RemoteMove, RemoteMoveReport
from tgdl.store.layout import META_DIR_NAME
from tgdl.store.manifest import Manifest
from tgdl.ui.flows import ChannelFlow
from tgdl.ui.flows.render import DRIVE_MOVES_HELP, drive_moves_result
from tgdl.ui.prompts import BACK, PromptBack

MENU_ACTION = "Move the files on the drive to this layout"
BY_TYPE = 2  # position of the "by_type" strategy among the candidates of the test channel
OLD_LAYOUT = [
    "Season A/01. Episode 1.mp4",
    "Season A/02. Episode 2.mp4",
    "Season A/03. Episode 3.mp4",
    "Season B/01. Episode 4.mp4",
    "Season B/02. Episode 5.mp4",
    "Season B/material/Summary.pdf",
]
NEW_LAYOUT = [
    "Documents/material/Summary.pdf",
    "Videos/01. Episode 1.mp4",
    "Videos/02. Episode 2.mp4",
    "Videos/03. Episode 3.mp4",
    "Videos/04. Episode 4.mp4",
    "Videos/05. Episode 5.mp4",
]


@pytest.fixture
def drive():
    with FakeDrive() as fake:
        yield fake


class Script:
    """Answers the prompts in order (`(kind, answer)`; an exception is raised). `asked`
    lists what was asked, `menus` the choices every menu offered. A ``"tree"`` answer is
    the arrangement the tree picker hands back."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, answers: list[tuple[str, Any]]) -> None:
        from tgdl.ui import prompts, treepick

        self.left = list(answers)
        self.asked: list[tuple[str, str]] = []
        self.menus: list[list[str]] = []
        for kind in ("select", "confirm"):
            monkeypatch.setattr(prompts, kind, self._prompt(kind))
        monkeypatch.setattr(prompts, "pause", self._pause)
        monkeypatch.setattr(treepick, "pick_files", self._tree)

    def _take(self, kind: str, message: str) -> Any:
        if not self.left or self.left[0][0] != kind:
            raise AssertionError(f"unexpected {kind} prompt: {message!r}; left: {self.left}")
        return self.left.pop(0)[1]

    def _prompt(self, kind: str):
        async def fake(message: str, *args: Any, **kwargs: Any) -> Any:
            self.asked.append((kind, message))
            if kind == "select":
                self.menus.append([c.title for c in args[0] if isinstance(getattr(c, "title", None), str)])
            answer = self._take(kind, message)
            if isinstance(answer, BaseException):
                raise answer
            return answer

        return fake

    async def _pause(self, *args: Any, **kwargs: Any) -> None:
        self.asked.append(("pause", ""))

    async def _tree(self, entries: Any, out_dir: Path, **options: Any) -> Any:
        from tgdl.ui.treepick import PickResult

        ops = self._take("tree", "the tree picker")
        return PickResult(confirmed=False, chosen=[], ops=list(ops), arranged=True, chosen_ids=set())

    def confirms(self) -> list[str]:
        return [message for kind, message in self.asked if kind == "confirm"]


async def on_the_drive(tmp_path: Path, drive: FakeDrive):
    """A channel whose six files were sent to the drive in an earlier session, under the
    layout of the strategy that scored best."""
    messages, files = make_channel()
    api = AppApi(messages, files)
    app = DriveApp(tmp_path, api, drive)
    app.drive = True
    flow, outcome = await run_download(app)
    assert outcome is not None and len(outcome.done) == 6 and sorted(uploaded(drive, flow)) == OLD_LAYOUT
    return files, api, flow


def ids_by_path(drive: FakeDrive, flow: ChannelFlow) -> dict[str, str]:
    folder = remote(flow)["folder_id"]
    return {path: drive.find(path, folder)["id"] for path in uploaded(drive, flow)}


def remote(flow: ChannelFlow) -> dict[str, Any]:
    return Manifest.load(flow.data.out_dir / META_DIR_NAME).remote


def records(flow: ChannelFlow) -> list[str]:
    return sorted(r.path for r in Manifest.load(flow.data.out_dir / META_DIR_NAME).records)


def lines(app: DriveApp) -> list[str]:
    """The output, one entry per line, with runs of spaces collapsed (tables pad their cells)."""
    return [" ".join(line.replace("│", " ").split()) for line in app.output.splitlines()]


async def interactive(app: DriveApp, api: AppApi) -> ChannelFlow:
    flow = ChannelFlow(app, await api.get_chat(CHAT_ID), media_filter=MediaFilter.all())
    await flow.run()
    return flow


def index_for(app: DriveApp, data: Any, first: ChannelFlow, strategy: str) -> IndexResult:
    chosen = next(c for c in first.candidates if c.strategy == strategy)
    return app.build_index(data, chosen, MediaFilter.all(), first.candidates)


# ─── the App ──────────────────────────────────────────────────


async def test_app_plans_and_applies_the_layout_of_another_strategy(drive: FakeDrive, tmp_path: Path) -> None:
    files, api, first = await on_the_drive(tmp_path, drive)
    before = ids_by_path(drive, first)
    sessions, reads = len(drive.sessions), len(api.reads)

    app = DriveApp(tmp_path, api, drive)
    data = await channel(app)
    assert app.plan_drive_moves(data, index_for(app, data, first, "caption_sections")) == []
    assert app.drive_misplaced(data) == 0
    index = index_for(app, data, first, "by_type")
    assert app.drive_misplaced(data) == 6
    assert "6 files already on the drive are stored under another layout; they are not sent again." in (
        " ".join(app.output.split())
    )
    moves = app.plan_drive_moves(data, index)
    assert sorted(m.src for m in moves) == OLD_LAYOUT and sorted(m.dst for m in moves) == NEW_LAYOUT

    report = await app.apply_drive_moves(data, index, moves)

    assert len(report.moved) == 6 and not (report.failed or report.missing or report.not_tried)
    assert report.empty_folders == ["Season A", "Season B"]  # left on the drive, named
    assert uploaded(drive, first) == {
        e.path.relative_to(data.out_dir).as_posix(): files[e.msg.id] for e in index.entries
    }
    assert sorted(uploaded(drive, first)) == NEW_LAYOUT
    assert sorted(ids_by_path(drive, first).values()) == sorted(before.values())  # the same files
    assert (len(drive.sessions), len(api.reads)) == (sessions, reads)  # nothing sent, nothing read
    assert all(e.status is EntryStatus.DONE for e in index.entries)
    assert app.drive_misplaced(data) == 0 and app.plan_drive_moves(data, index) == []
    manifest = Manifest.load(data.out_dir / META_DIR_NAME)
    assert manifest.strategy == "by_type" and records(first) == NEW_LAYOUT
    assert {r.strategy for r in manifest.records} == {"by_type"}
    # The integrity check, which compares the manifest with the drive, agrees.
    verified = await app.verify_entries(data, index.entries)
    assert (len(verified.ok), verified.partial, verified.missing) == (6, [], [])

    # A later session with that strategy finds everything in place.
    later = DriveApp(tmp_path, api, drive)
    data = await channel(later)
    index = index_for(later, data, first, "by_type")
    assert all(e.status is EntryStatus.DONE for e in index.entries)
    assert later.drive_misplaced(data) == 0 and "another layout" not in later.output


async def test_a_folder_left_empty_is_never_put_in_the_trash(drive: FakeDrive, tmp_path: Path) -> None:
    # With the drive.file scope tgdl only sees what it created: a file or a folder the user put
    # into one of the channel's folders on the website is not in the listings tgdl reads, and
    # a folder in the trash takes everything in it along (and Google deletes it after 30 days).
    _, api, first = await on_the_drive(tmp_path, drive)
    folder = remote(first)["folder_id"]
    season_a = drive.find("Season A", folder)["id"]
    notes = drive.add("my notes.txt", season_a, content=b"mine", by_user=True)
    material = drive.find("Season B/material", folder)["id"]
    mine = drive.add("My extras", material, by_user=True)

    app = DriveApp(tmp_path, api, drive)
    data = await channel(app)
    index = index_for(app, data, first, "by_type")
    report = await app.apply_drive_moves(data, index, app.plan_drive_moves(data, index))

    assert len(report.moved) == 6 and not (report.failed or report.missing or report.not_tried)
    assert sorted(uploaded(drive, first)) == sorted([*NEW_LAYOUT, "Season A/my notes.txt"])
    # Nothing went to the trash: the user's file and folder are where the user put them.
    assert [item["name"] for item in drive.items.values() if drive.is_trashed(item["id"])] == []
    assert drive.find("Season A/my notes.txt", folder)["id"] == notes
    assert drive.find("Season B/material/My extras", folder)["id"] == mine
    # The folders that look empty to tgdl are named, so the user can remove them by hand.
    assert report.empty_folders == ["Season A", "Season B"]


async def test_ctrl_c_stops_after_the_file_being_moved(drive: FakeDrive, tmp_path: Path) -> None:
    _, api, first = await on_the_drive(tmp_path, drive)

    class Interrupted(DriveApp):
        def _new_store(self, settings: Settings) -> Any:
            store = super()._new_store(settings)
            move = store.move

            async def move_then_ctrl_c(*args: Any, **kwargs: Any) -> Any:
                moved = await move(*args, **kwargs)
                self.interrupts.dispatch()  # Ctrl+C arrives while the first file is being moved
                return moved

            store.move = move_then_ctrl_c
            return store

    app = Interrupted(tmp_path, api, drive)
    data = await channel(app)
    index = index_for(app, data, first, "by_type")
    moves = app.plan_drive_moves(data, index)
    report = await app.apply_drive_moves(data, index, moves)

    assert len(report.moved) == 1 and len(report.not_tried) == 5 and report.error == ""
    assert "Stopping after the file being moved" in app.output
    assert app.drive_misplaced(data) == 5
    # The manifest says exactly what is where: one file in the new layout, five in the old one.
    manifest = Manifest.load(data.out_dir / META_DIR_NAME)
    for record in manifest.records:
        assert drive.find(record.path, manifest.remote["folder_id"])["id"] == record.remote_id
    assert len(set(records(first)) & set(NEW_LAYOUT)) == 1
    assert len(app.plan_drive_moves(data, index)) == 5


async def test_a_second_ctrl_c_during_a_move_says_the_file_may_have_moved(
    drive: FakeDrive, tmp_path: Path
) -> None:
    import asyncio

    _, api, first = await on_the_drive(tmp_path, drive)

    class TwiceCtrlC(DriveApp):
        def _new_store(self, settings: Settings) -> Any:
            store = super()._new_store(settings)
            move = store.move

            async def move_with_two_ctrl_c(*args: Any, **kwargs: Any) -> Any:
                work = asyncio.ensure_future(move(*args, **kwargs))
                await asyncio.sleep(0)  # the request is on its way, in a worker thread
                self.interrupts.dispatch()  # "stopping after the file being moved"
                self.interrupts.dispatch()  # "stop immediately"
                return await work

            store.move = move_with_two_ctrl_c
            return store

    app = TwiceCtrlC(tmp_path, api, drive)
    data = await channel(app)
    index = index_for(app, data, first, "by_type")
    moves = app.plan_drive_moves(data, index)

    async def session() -> Any:  # what `App.run` does around a command
        app.interrupts.install()
        try:
            return await app.apply_drive_moves(data, index, moves)
        finally:
            app.interrupts.uninstall()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.ensure_future(session())
    moved = drive.items[moves[0].remote_id]
    for _ in range(500):  # the thread cannot be stopped: the request finishes on its own
        if drive.calls("PATCH", f"/drive/v3/files/{moves[0].remote_id}"):
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.1)
    assert moved["name"] == moves[0].dst.rsplit("/", 1)[1]  # it did move...
    record = Manifest.load(data.out_dir / META_DIR_NAME).get(moves[0].msg_id)
    assert record is not None and record.path == moves[0].src  # ...and the manifest cannot know
    # The user is told, and where to set it right.
    text = " ".join(app.output.split())
    assert (
        "Moving the files on the drive was stopped at once: a file whose move was under way may "
        "already be in its new place while tgdl still has it in the old one." in text
    )
    # Moving again finds it there.
    later = DriveApp(tmp_path, api, drive)
    data = await channel(later)
    index = index_for(later, data, first, "by_type")
    report = await later.apply_drive_moves(data, index, later.plan_drive_moves(data, index))
    assert len(report.moved) == 6 and sorted(uploaded(drive, first)) == NEW_LAYOUT


async def test_a_swap_stopped_half_way_is_verified_without_mixing_up_the_two_files(
    drive: FakeDrive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files, api, first = await on_the_drive(tmp_path, drive)
    assert first.index is not None
    one, two = (
        next(e.msg.id for e in first.index.entries if e.path.name == name)
        for name in ("01. Episode 1.mp4", "02. Episode 2.mp4")
    )
    folder = remote(first)["folder_id"]

    class CtrlC(DriveApp):
        def _new_store(self, settings: Settings) -> Any:
            store = super()._new_store(settings)
            move = store.move

            async def move_then_ctrl_c(*args: Any, **kwargs: Any) -> Any:
                moved = await move(*args, **kwargs)
                self.interrupts.dispatch()  # Ctrl+C while the first of the two is being moved
                return moved

            store.move = move_then_ctrl_c
            return store

    # The user gives the two files each other's name; the moves stop after the first one.
    swap = [
        {"op": "rename", "id": one, "name": "02. Episode 2.mp4"},
        {"op": "rename", "id": two, "name": "01. Episode 1.mp4"},
    ]
    script = Script(
        monkeypatch,
        [
            ("select", HistoryMode.CACHE),
            ("select", "arrange"),
            ("tree", swap),
            ("confirm", True),
            ("select", BACK),
        ],
    )
    await interactive(CtrlC(tmp_path, api, drive), api)
    assert not script.left
    season_a = [i for i in drive.items.values() if drive.find("Season A", folder)["id"] in i["parents"]]
    assert sorted(i["name"] for i in season_a) == [
        "01. Episode 1.mp4",
        "01. Episode 1.mp4",
        "03. Episode 3.mp4",
    ]

    # The integrity check, and "Delete and re-download" for what it calls partial.
    app = DriveApp(tmp_path, api, drive)
    data = await channel(app)
    index = index_for(app, data, first, first.index.strategy.strategy)
    report = await app.verify_entries(data, index.entries)
    await app.reset_partial(data, report.partial)

    assert (len(report.ok), report.partial, report.missing) == (6, [], [])
    assert not any(drive.is_trashed(item["id"]) for item in drive.items.values())
    manifest = Manifest.load(data.out_dir / META_DIR_NAME)
    for record in manifest.records:  # each record still names its own file, with its own bytes
        assert drive.items[record.remote_id]["content"] == files[record.msg_id]
        parent = drive.find(record.path.rsplit("/", 1)[0], folder)["id"]
        assert drive.items[record.remote_id]["parents"] == [parent]

    # Moving again finishes the swap.
    moves = app.plan_drive_moves(data, index)
    assert [(m.src, m.dst) for m in moves] == [("Season A/01. Episode 1.mp4", "Season A/02. Episode 2.mp4")]
    assert len((await app.apply_drive_moves(data, index, moves)).moved) == 1
    assert uploaded(drive, first) == expected_tree(first, files) | {
        "Season A/01. Episode 1.mp4": files[two],
        "Season A/02. Episode 2.mp4": files[one],
    }


async def test_a_channel_on_this_computer_has_no_drive_moves(drive: FakeDrive, tmp_path: Path) -> None:
    messages, files = make_channel(1)
    api = AppApi(messages, files)
    flow, _ = await run_download(DriveApp(tmp_path, api, drive))
    app = DriveApp(tmp_path, api, drive)
    data = await channel(app)
    index = index_for(app, data, flow, "by_type")
    assert data.drive is False and app.drive_misplaced(data) == 0
    assert app.plan_drive_moves(data, index) == []
    report = await app.apply_drive_moves(data, index, [])
    assert report.total == 0 and app.stores == 0  # the drive is not even contacted
    assert len(app.plan_reorganize(data, index)) == 2  # the local feature is the one that applies


# ─── the channel page: "Move the files on the drive to this layout" ───


async def test_the_channel_page_moves_the_files_after_a_strategy_change(
    drive: FakeDrive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files, api, _ = await on_the_drive(tmp_path, drive)
    sessions, reads = len(drive.sessions), len(api.reads)
    app = DriveApp(tmp_path, api, drive)
    script = Script(
        monkeypatch,
        [
            ("select", HistoryMode.CACHE),
            ("select", "strategy"),
            ("select", BY_TYPE),
            ("select", "reorganize"),
            ("confirm", PromptBack()),  # Esc at the question: one step back, nothing moved
            ("select", "reorganize"),
            ("confirm", True),
            ("select", BACK),
        ],
    )
    flow = await interactive(app, api)

    assert not script.left
    channel_menus = [menu for menu in script.menus if any(t.startswith("Organization:") for t in menu)]
    assert all(MENU_ACTION in menu for menu in channel_menus) and len(channel_menus) == 4
    assert not any("Move downloaded files" in title for menu in script.menus for title in menu)
    assert script.confirms() == ["Move 6 files on the drive?", "Move 6 files on the drive?"]
    assert sorted(uploaded(drive, flow)) == NEW_LAYOUT and uploaded(drive, flow) == expected_tree(flow, files)
    assert (len(drive.sessions), len(api.reads)) == (sessions, reads)
    assert records(flow) == NEW_LAYOUT

    shown = lines(app)
    text = " ".join(shown)
    assert "Planned moves (6)" in shown
    assert "Season A/01. Episode 1.mp4 Videos/01. Episode 1.mp4" in shown
    assert "Season B/material/Summary.pdf Documents/material/Summary.pdf" in shown
    assert " ".join(DRIVE_MOVES_HELP.split()) in text
    assert "nothing is downloaded or sent again" in text and "Folders the moves leave empty stay" in text
    assert "✔ Moved 6 files on the drive" in shown
    empty = (
        "2 folders left empty by the moves (as far as tgdl can see) stayed on the drive; remove them "
        "there if nothing of yours is in them:"
    )
    assert shown[shown.index(empty) + 1 :][:2] == ["Season A", "Season B"]
    # While the files are elsewhere the channel page says so; afterwards it no longer does.
    notice = "On the drive 6 files under another layout (not sent again; they can be moved)"
    assert shown.count(notice) == 2 and shown.index(notice) < shown.index("Planned moves (6)")
    assert notice not in shown[len(shown) - shown[::-1].index("Planned moves (6)") :]


async def test_a_file_recorded_twice_is_left_where_it_is_and_named(
    drive: FakeDrive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _files, api, first = await on_the_drive(tmp_path, drive)
    ids = ids_by_path(drive, first)
    # A manifest damaged by an older version: Episode 2's record names Episode 1's file.
    manifest = Manifest.load(first.data.out_dir / META_DIR_NAME)
    damaged = next(r for r in manifest.records if r.path == "Season A/02. Episode 2.mp4")
    damaged.remote_id = ids["Season A/01. Episode 1.mp4"]
    manifest.save()
    app = DriveApp(tmp_path, api, drive)
    script = Script(
        monkeypatch,
        [
            ("select", HistoryMode.CACHE),
            ("select", "strategy"),
            ("select", BY_TYPE),
            ("select", "reorganize"),
            ("confirm", True),
            ("select", BACK),
        ],
    )
    flow = await interactive(app, api)

    assert not script.left and script.confirms() == ["Move 4 files on the drive?"]
    shown = lines(app)
    assert "Planned moves (4)" in shown
    before = "1 file is recorded twice and is left where it is:"
    after = "1 file is recorded twice and was left where it is:"
    both = "Season A/01. Episode 1.mp4 · Season A/02. Episode 2.mp4"
    assert shown[shown.index(before) + 1] == both  # on the page that asks
    assert "✔ Moved 4 files on the drive" in shown
    assert shown[shown.index(after) + 1] == both  # and in the result
    # Neither file was touched, and neither record.
    for path in ("Season A/01. Episode 1.mp4", "Season A/02. Episode 2.mp4"):
        assert drive.find(path, remote(flow)["folder_id"])["id"] == ids[path]
        assert drive.calls("PATCH", f"/drive/v3/files/{ids[path]}") == []
    assert [p for p in records(flow) if p.startswith("Season A")] == [
        "Season A/01. Episode 1.mp4",
        "Season A/02. Episode 2.mp4",
    ]


async def test_when_only_files_recorded_twice_would_move_the_page_says_so(
    drive: FakeDrive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, api, first = await on_the_drive(tmp_path, drive)
    assert first.index is not None
    ids = ids_by_path(drive, first)
    manifest = Manifest.load(first.data.out_dir / META_DIR_NAME)
    damaged = next(r for r in manifest.records if r.path == "Season A/02. Episode 2.mp4")
    damaged.remote_id = ids["Season A/01. Episode 1.mp4"]
    manifest.save()
    episode_1 = next(e.msg.id for e in first.index.entries if e.path.name == "01. Episode 1.mp4")
    script = Script(
        monkeypatch,
        [
            ("select", HistoryMode.CACHE),
            ("select", "arrange"),
            ("tree", [{"op": "rename", "id": episode_1, "name": "00. Episode 1.mp4"}]),
            ("select", "reorganize"),
            ("select", BACK),
        ],
    )
    app = DriveApp(tmp_path, api, drive)
    await interactive(app, api)

    assert not script.left and script.confirms() == []  # nothing that may be moved: no question
    shown = lines(app)
    assert "1 file is recorded twice and is left where it is:" in shown
    assert not any(line.startswith("Nothing to move") for line in shown)
    assert drive.count("PATCH", "/drive/v3/files/") == 0


async def test_verify_gives_back_a_record_its_own_file(drive: FakeDrive, tmp_path: Path) -> None:
    # The damage above, when the second record still names the place of its own file.
    _files, api, first = await on_the_drive(tmp_path, drive)
    ids = ids_by_path(drive, first)
    manifest = Manifest.load(first.data.out_dir / META_DIR_NAME)
    damaged = next(r for r in manifest.records if r.path == "Season A/02. Episode 2.mp4")
    damaged.remote_id = ids["Season A/01. Episode 1.mp4"]
    manifest.save()
    app = DriveApp(tmp_path, api, drive)
    data = await channel(app)
    index = index_for(app, data, first, "by_type")
    assert len(app.plan_drive_moves(data, index)) == 4 and len(app.drive_recorded_twice(data, index)) == 2

    report = await app.verify_entries(data, index.entries)
    assert (len(report.ok), report.partial, report.missing) == (6, [], [])
    assert Manifest.load(data.out_dir / META_DIR_NAME).get(damaged.msg_id).remote_id == ids[damaged.path]
    assert len(app.plan_drive_moves(data, index)) == 6 and app.drive_recorded_twice(data, index) == []


async def test_the_channel_page_says_when_nothing_has_to_move(
    drive: FakeDrive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, api, _ = await on_the_drive(tmp_path, drive)
    before = drive.tree()
    app = DriveApp(tmp_path, api, drive)
    script = Script(monkeypatch, [("select", HistoryMode.CACHE), ("select", "reorganize"), ("select", BACK)])
    await interactive(app, api)

    assert not script.left and script.confirms() == []
    assert "Nothing to move: the files on the drive already match this layout." in lines(app)
    assert drive.tree() == before and drive.count("PATCH", "/drive/v3/files/") == 0


async def test_missing_files_and_clashes_are_reported_on_the_next_page(
    drive: FakeDrive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, api, first = await on_the_drive(tmp_path, drive)
    ids = ids_by_path(drive, first)
    folder = remote(first)["folder_id"]
    drive.items[ids["Season A/02. Episode 2.mp4"]]["trashed"] = True  # deleted on the drive's website
    by_hand = drive.add("01. Episode 1.mp4", drive.add("Videos", folder), content=b"put here by hand")
    app = DriveApp(tmp_path, api, drive)
    script = Script(
        monkeypatch,
        [
            ("select", HistoryMode.CACHE),
            ("select", "strategy"),
            ("select", BY_TYPE),
            ("select", "reorganize"),
            ("confirm", True),
            ("select", BACK),
        ],
    )
    flow = await interactive(app, api)

    assert not script.left
    shown = lines(app)
    assert "✔ Moved 4 files on the drive, 1 failed" in shown
    assert f"✖ Season A/01. Episode 1.mp4: {CLASH}" in shown
    assert (
        "1 file not found on the drive (deleted, in the trash, or not visible to this login); "
        "the next download sends it again:" in shown
    )
    assert "? Season A/02. Episode 2.mp4" in shown
    # Nothing was overwritten, the file that clashes stayed where it was, and its folder too.
    assert drive.items[by_hand]["content"] == b"put here by hand" and not drive.items[by_hand]["trashed"]
    assert drive.find("Season A/01. Episode 1.mp4", folder)["id"] == ids["Season A/01. Episode 1.mp4"]
    assert sorted(records(flow)) == sorted(
        [
            "Season A/01. Episode 1.mp4",
            *[p for p in NEW_LAYOUT if "Episode 1" not in p and "Episode 2" not in p],
        ]
    )
    # The channel page counts the missing file as pending again and the other one as elsewhere.
    assert any(title.startswith("Download all pending (1 file") for title in script.menus[-1])
    assert "On the drive 1 file under another layout (not sent again; it can be moved)" in shown
    assert (
        "1 file already on the drive is stored under another layout; it is not sent again. "
        "“Move the files on the drive to this layout”, on the channel's page, moves it." in " ".join(shown)
    )


async def test_a_file_this_login_cannot_see_is_not_called_deleted(drive: FakeDrive, tmp_path: Path) -> None:
    # With the drive.file scope a file this login may no longer see (its access was removed,
    # or another OAuth client owns it) answers 404 exactly like a deleted one.
    files, api, first = await on_the_drive(tmp_path, drive)
    hidden = ids_by_path(drive, first)["Season A/02. Episode 2.mp4"]
    drive.items[hidden]["by_app"] = False
    app = DriveApp(tmp_path, api, drive)
    data = await channel(app)
    index = index_for(app, data, first, "by_type")
    report = await app.apply_drive_moves(data, index, app.plan_drive_moves(data, index))

    assert [move.src for move in report.missing] == ["Season A/02. Episode 2.mp4"]
    assert not drive.is_trashed(hidden) and drive.items[hidden]["content"] is not None  # still there
    note = [str(line) for line in drive_moves_result(report) if "not found" in str(line)]
    assert note == [
        "1 file not found on the drive (deleted, in the trash, or not visible to this login); "
        "the next download sends it again:"
    ]
    # The record is dropped and the next download sends the file again.
    [pending] = [e for e in index.entries if e.status is EntryStatus.PENDING]
    assert pending.path.name == "02. Episode 2.mp4"
    outcome = await app.download(CHAT_ID, [pending])
    assert len(outcome.done) == 1
    new_layout = {e.path.relative_to(data.out_dir).as_posix(): files[e.msg.id] for e in index.entries}
    # (the fake shows everything; tgdl never sees the hidden copy again)
    assert uploaded(drive, first) == new_layout | {"Season A/02. Episode 2.mp4": files[pending.msg.id]}


async def test_a_limit_of_google_ends_the_moves_at_once(drive: FakeDrive, tmp_path: Path) -> None:
    _, api, first = await on_the_drive(tmp_path, drive)
    app = DriveApp(tmp_path, api, drive)
    data = await channel(app)
    index = index_for(app, data, first, "by_type")
    moves = app.plan_drive_moves(data, index)
    before = len(drive.requests)
    for method in ("GET", "POST", "PATCH"):  # from now on Google answers every request so
        drive.fail_next(method, "/drive/v3/files", "403:dailyLimitExceeded", times=50)
    report = await app.apply_drive_moves(data, index, moves)

    assert not report.moved and len(report.failed) == 1 and len(report.not_tried) == 5
    assert len(drive.requests) - before == 1  # one request, not one (or more) per file
    shown = [str(line) for line in drive_moves_result(report)]
    assert shown[:2] == [
        "✔ Moved 0 files on the drive, 1 failed, 5 not tried",
        "  The moves were stopped: Google Drive could not list a folder: the Google Cloud project of the "
        "drive login reached the daily request limit set for it (its Queries per day quota in the Google "
        "Cloud console: raise it there, or try again tomorrow) (a Google limit: Daily Limit Exceeded)",
    ]
    assert records(first) == OLD_LAYOUT


async def test_a_file_the_drive_refuses_to_move_fails_alone(drive: FakeDrive, tmp_path: Path) -> None:
    _, api, first = await on_the_drive(tmp_path, drive)
    refused = ids_by_path(drive, first)["Season A/02. Episode 2.mp4"]
    drive.fail_next("PATCH", f"/drive/v3/files/{refused}", "403:insufficientFilePermissions", times=5)
    app = DriveApp(tmp_path, api, drive)
    data = await channel(app)
    index = index_for(app, data, first, "by_type")
    report = await app.apply_drive_moves(data, index, app.plan_drive_moves(data, index))

    assert len(report.moved) == 5 and report.error == "" and not report.not_tried
    [(move, reason)] = report.failed
    assert move.src == "Season A/02. Episode 2.mp4"
    assert reason == f"Google Drive could not move the file: {REASON_MESSAGES['insufficientFilePermissions']}"
    assert sorted(records(first)) == sorted(
        ["Season A/02. Episode 2.mp4", *[p for p in NEW_LAYOUT if "Episode 2" not in p]]
    )


async def test_the_offer_to_move_a_single_file_speaks_of_one_file(
    drive: FakeDrive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    messages, files = make_channel(0)  # one file only
    api = AppApi(messages, files)
    app = DriveApp(tmp_path, api, drive)
    app.drive = True
    first, _ = await run_download(app)
    assert first.index is not None and first.index.strategy.strategy != "by_type"
    await new_message(api)
    later = DriveApp(tmp_path, api, drive)
    script = Script(
        monkeypatch,
        [
            ("select", HistoryMode.INCREMENTAL),
            ("select", "all"),
            ("confirm", False),  # do not move it
            ("confirm", False),  # do not send the new one either
            ("select", BACK),
        ],
    )
    chat = await api.get_chat(CHAT_ID)
    await ChannelFlow(later, chat, media_filter=MediaFilter.all(), strategy_id="by_type").run()

    assert not script.left and script.confirms()[0] == "Move it to the new layout first?"
    assert (
        f"1 file already on the drive was sent with strategy '{first.index.strategy.strategy}'. It is "
        "not sent again; it stays under that layout unless it is moved." in " ".join(lines(later))
    )


async def test_an_error_of_the_drive_login_is_shown_as_it_is(
    drive: FakeDrive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, api, first = await on_the_drive(tmp_path, drive)
    before = drive.tree()
    app = DriveApp(tmp_path, api, drive)

    async def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AppError("Not logged in to Google Drive [expired]. Run: tgdl drive login")

    monkeypatch.setattr(app, "remote_store", refuse)
    script = Script(
        monkeypatch,
        [
            ("select", HistoryMode.CACHE),
            ("select", "strategy"),
            ("select", BY_TYPE),
            ("select", "reorganize"),
            ("confirm", True),
            ("select", BACK),
        ],
    )
    await interactive(app, api)

    assert not script.left
    assert (
        "The files on the drive were not moved: Not logged in to Google Drive [expired]. "
        "Run: tgdl drive login" in lines(app)
    )
    assert drive.tree() == before and records(first) == OLD_LAYOUT


# ─── the offer before a download, after the strategy changed ──


async def new_message(api: AppApi) -> int:
    new = video("Episode 9\nSeason B", size=222_222)
    api.messages.append(new)
    api.files[new.id] = content(new.id, 222_222)
    return new.id


async def test_a_download_after_a_strategy_change_offers_to_move_first(
    drive: FakeDrive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, api, _ = await on_the_drive(tmp_path, drive)
    new_id = await new_message(api)
    sessions, reads = len(drive.sessions), len(api.reads)
    app = DriveApp(tmp_path, api, drive)
    script = Script(
        monkeypatch,
        [
            ("select", HistoryMode.INCREMENTAL),
            ("select", "strategy"),
            ("select", BY_TYPE),
            ("select", "all"),
            ("confirm", True),  # move them to the new layout first?
            ("confirm", True),  # send the new file
            ("select", BACK),
        ],
    )
    flow = await interactive(app, api)

    assert not script.left
    assert script.confirms() == [
        "Move them to the new layout first?",
        "Send 1 file (~217.0 KB) to the drive?",
    ]
    shown = lines(app)
    assert (
        "6 files already on the drive were sent with strategy 'caption_sections'. They are not sent "
        "again; they stay under that layout unless they are moved." in shown
    )
    assert "Planned moves (6)" in shown
    assert "✔ Moved 6 files on the drive" in shown
    # Everything is in the new layout: the six files moved, the new one sent there.
    assert uploaded(drive, flow) == expected_tree(flow, api.files)
    assert sorted(uploaded(drive, flow)) == sorted([*NEW_LAYOUT, "Videos/06. Episode 9.mp4"])
    assert len(drive.sessions) == sessions + 1
    assert {message_id for message_id, _ in api.reads[reads:]} == {new_id}
    assert Manifest.load(flow.data.out_dir / META_DIR_NAME).strategy == "by_type"


async def test_declining_the_offer_leaves_the_files_and_sends_only_the_new_one(
    drive: FakeDrive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, api, first = await on_the_drive(tmp_path, drive)
    before = ids_by_path(drive, first)
    new_id = await new_message(api)
    sessions = len(drive.sessions)
    app = DriveApp(tmp_path, api, drive)
    script = Script(
        monkeypatch,
        [
            ("select", HistoryMode.INCREMENTAL),
            ("select", "strategy"),
            ("select", BY_TYPE),
            ("select", "all"),
            ("confirm", False),  # leave them where they are
            ("confirm", True),
            ("select", BACK),
        ],
    )
    flow = await interactive(app, api)

    assert not script.left
    assert sorted(uploaded(drive, flow)) == sorted([*OLD_LAYOUT, "Videos/06. Episode 9.mp4"])
    assert {p: i for p, i in ids_by_path(drive, flow).items() if p in before} == before
    assert len(drive.sessions) == sessions + 1  # the six files were not sent again
    assert drive.count("PATCH", "/drive/v3/files/") == 0
    # The move stays available on the channel page.
    assert MENU_ACTION in script.menus[-1]
    assert "On the drive 6 files under another layout (not sent again; they can be moved)" in lines(app)
    assert new_id in {e.msg.id for e in flow.index.entries if e.status is EntryStatus.DONE}


async def test_a_new_file_never_replaces_a_file_left_under_another_layout(
    drive: FakeDrive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files, api, first = await on_the_drive(tmp_path, drive)
    assert first.index is not None
    episode_1 = next(e.msg.id for e in first.index.entries if e.path.name == "01. Episode 1.mp4")
    before = ids_by_path(drive, first)
    new_id = await new_message(api)
    # The user renames Episode 1 and gives its old name to the new message, then declines to move
    # Episode 1 on the drive: the new file's place is where Episode 1 still is.
    arrange = [
        {"op": "rename", "id": episode_1, "name": "00. Episode 1.mp4"},
        {"op": "move", "ids": [new_id], "to": ["Season A"]},
        {"op": "rename", "id": new_id, "name": "01. Episode 1.mp4"},
    ]
    script = Script(
        monkeypatch,
        [
            ("select", HistoryMode.INCREMENTAL),
            ("select", "arrange"),
            ("tree", arrange),
            ("confirm", False),  # leave Episode 1 where it is
            ("select", "all"),
            ("confirm", True),  # send the new file
            ("select", BACK),
        ],
    )
    flow = await interactive(DriveApp(tmp_path, api, drive), api)

    assert not script.left
    assert script.confirms()[-1] == "Send 1 file (~217.0 KB) to the drive?"
    # Episode 1 is still on the drive, out of the trash, and its record still finds it.
    assert not any(drive.is_trashed(item["id"]) for item in drive.items.values())
    manifest = Manifest.load(flow.data.out_dir / META_DIR_NAME)
    record = manifest.get(episode_1)
    assert record is not None and record.remote_id == before["Season A/01. Episode 1.mp4"]
    assert drive.items[record.remote_id]["content"] == files[episode_1]
    new = manifest.get(new_id)
    assert new is not None and new.remote_id != record.remote_id
    assert drive.items[new.remote_id]["content"] == api.files[new_id]
    # Moving Episode 1 to its new name afterwards puts everything in place.
    app = DriveApp(tmp_path, api, drive)
    data = await channel(app)
    index = index_for(app, data, first, first.index.strategy.strategy)
    report = await app.verify_entries(data, index.entries)
    assert (len(report.ok), report.partial, report.missing) == (7, [], [])
    moved = await app.apply_drive_moves(data, index, app.plan_drive_moves(data, index))
    assert len(moved.moved) == 1 and uploaded(drive, flow) == expected_tree(flow, api.files)


async def test_verify_never_gives_a_record_the_file_of_another_message(
    drive: FakeDrive, tmp_path: Path
) -> None:
    _files, api, first = await on_the_drive(tmp_path, drive)
    assert first.index is not None
    episode_1 = next(e.msg.id for e in first.index.entries if e.path.name == "01. Episode 1.mp4")
    new_id = await new_message(api)
    # As above: the new file is sent next to Episode 1, which was not moved to its new name.
    app = DriveApp(tmp_path, api, drive)
    data = await channel(app)
    strategy = first.index.strategy.strategy
    app.save_arrangement(
        data,
        strategy,
        [
            {"op": "rename", "id": episode_1, "name": "00. Episode 1.mp4"},
            {"op": "move", "ids": [new_id], "to": ["Season A"]},
            {"op": "rename", "id": new_id, "name": "01. Episode 1.mp4"},
        ],
    )
    index = index_for(app, data, first, strategy)
    outcome = await app.download(CHAT_ID, [e for e in index.entries if e.msg.id == new_id])
    assert len(outcome.done) == 1
    manifest = Manifest.load(data.out_dir / META_DIR_NAME)
    old, new = manifest.get(episode_1), manifest.get(new_id)
    assert old is not None and new is not None and old.path == new.path == "Season A/01. Episode 1.mp4"
    drive.items[old.remote_id]["trashed"] = True  # the user deletes Episode 1 on the website

    checker = DriveApp(tmp_path, api, drive)
    data = await channel(checker)
    index = index_for(checker, data, first, strategy)
    report = await checker.verify_entries(data, index.entries)
    await checker.reset_partial(data, report.partial)

    # Episode 1 is missing (sent again by the next download); the new file is its own and stays.
    assert [e.msg.id for e in report.missing] == [episode_1] and report.partial == []
    after = Manifest.load(data.out_dir / META_DIR_NAME)
    assert after.get(episode_1) is None
    assert after.get(new_id).remote_id == new.remote_id and not drive.is_trashed(new.remote_id)
    assert drive.items[new.remote_id]["content"] == api.files[new_id]


async def test_automatic_mode_never_moves_and_says_where_to_do_it(drive: FakeDrive, tmp_path: Path) -> None:
    _, api, _ = await on_the_drive(tmp_path, drive)
    await new_message(api)
    app = DriveApp(tmp_path, api, drive)
    flow = ChannelFlow(
        app, await api.get_chat(CHAT_ID), media_filter=MediaFilter.all(), strategy_id="by_type", auto=True
    )
    outcome = await flow.run()

    assert outcome is not None and len(outcome.done) == 1
    assert sorted(uploaded(drive, flow)) == sorted([*OLD_LAYOUT, "Videos/06. Episode 9.mp4"])
    assert drive.count("PATCH", "/drive/v3/files/") == 0
    text = " ".join(app.output.split())
    assert "6 files already on the drive are stored under another layout; they are not sent again." in text
    assert "“Move the files on the drive to this layout”, on the channel's page, moves them." in text


# ─── the offer after the folders were arranged ────────────────

RENAME = [{"op": "rename_dir", "path": ["Season A"], "name": "[Start] here"}]
ARRANGED = [path.replace("Season A/", "[Start] here/") for path in OLD_LAYOUT]


async def test_arranging_the_folders_offers_to_move_the_files_on_the_drive(
    drive: FakeDrive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files, api, first = await on_the_drive(tmp_path, drive)
    before = ids_by_path(drive, first)
    old_folder = drive.find("Season A", remote(first)["folder_id"])["id"]
    sessions, reads = len(drive.sessions), len(api.reads)
    app = DriveApp(tmp_path, api, drive)
    script = Script(
        monkeypatch,
        [
            ("select", HistoryMode.CACHE),
            ("select", "arrange"),
            ("tree", RENAME),
            ("confirm", True),
            ("select", BACK),
        ],
    )
    flow = await interactive(app, api)

    assert not script.left
    assert script.confirms() == ["Move 3 files on the drive to the new folders?"]
    assert sorted(uploaded(drive, flow)) == sorted(ARRANGED)
    assert uploaded(drive, flow) == expected_tree(flow, files)
    after = ids_by_path(drive, flow)
    assert after["[Start] here/01. Episode 1.mp4"] == before["Season A/01. Episode 1.mp4"]
    assert not drive.is_trashed(old_folder)  # the emptied folder stays where it is
    assert (len(drive.sessions), len(api.reads)) == (sessions, reads)
    assert records(flow) == sorted(ARRANGED)
    shown = lines(app)
    assert "✔ Your folder arrangement was saved." in shown
    assert "Planned moves (3)" in shown
    # "[Start]" is not rich markup: the folder name is printed whole.
    assert "Season A/01. Episode 1.mp4 [Start] here/01. Episode 1.mp4" in shown
    assert "✔ Moved 3 files on the drive" in shown

    # Going back to the folders of the strategy moves them back, into the same "Season A".
    again = DriveApp(tmp_path, api, drive)
    script = Script(
        monkeypatch,
        [
            ("select", HistoryMode.CACHE),
            ("select", "arrange"),
            ("tree", []),
            ("confirm", True),
            ("select", BACK),
        ],
    )
    flow = await interactive(again, api)
    assert not script.left and sorted(uploaded(drive, flow)) == OLD_LAYOUT
    assert ids_by_path(drive, flow) == before
    assert drive.find("Season A", remote(flow)["folder_id"])["id"] == old_folder
    assert (len(drive.sessions), len(api.reads)) == (sessions, reads)


async def test_declining_after_arranging_leaves_the_drive_alone(
    drive: FakeDrive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, api, _ = await on_the_drive(tmp_path, drive)
    before = drive.tree()
    app = DriveApp(tmp_path, api, drive)
    script = Script(
        monkeypatch,
        [
            ("select", HistoryMode.CACHE),
            ("select", "arrange"),
            ("tree", RENAME),
            ("confirm", False),
            ("select", BACK),
        ],
    )
    flow = await interactive(app, api)

    assert not script.left and drive.tree() == before and records(flow) == OLD_LAYOUT
    assert "The files on the drive were left where they are; they are not sent again." in " ".join(
        app.output.split()
    )
    # They still count as downloaded (nothing is pending), and the move stays on offer.
    assert not any(title.startswith("Download all pending") for title in script.menus[-1])
    assert MENU_ACTION in script.menus[-1]
    assert "On the drive 3 files under another layout (not sent again; they can be moved)" in lines(app)


# ─── the texts ────────────────────────────────────────────────


def test_the_result_note_prints_names_and_errors_as_they_are() -> None:
    def move(number: int, name: str) -> RemoteMove:
        return RemoteMove(number, f"f{number}", f"Old/{name}", f"New [2024]/{name}")

    report = RemoteMoveReport(
        moved=[move(1, "a.mp4")],
        missing=[move(2, "[HD] b.mp4")],
        failed=[(move(3, "[red]c[/red].mp4"), "Google Drive could not move the file: [quota] exceeded")],
        not_tried=[move(4, "d.mp4"), move(5, "e.mp4")],
        empty_folders=["Old/[x]"],
        error="Google Drive could not move the file: [quota] exceeded",
    )
    console = Console(file=io.StringIO(), width=200, force_terminal=False, color_system=None, record=True)
    for renderable in drive_moves_result(report):
        console.print(renderable)
    assert console.export_text().splitlines() == [
        "✔ Moved 1 file on the drive, 1 failed, 2 not tried",
        "  The moves were stopped: Google Drive could not move the file: [quota] exceeded",
        "  ✖ Old/[red]c[/red].mp4: Google Drive could not move the file: [quota] exceeded",
        "1 file not found on the drive (deleted, in the trash, or not visible to this login); the next "
        "download sends it again:",
        "  ? Old/[HD] b.mp4",
        "1 folder left empty by the moves (as far as tgdl can see) stayed on the drive; remove it there "
        "if nothing of yours is in it:",
        "  Old/[x]",
    ]
