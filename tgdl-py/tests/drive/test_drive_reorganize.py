"""Planning and applying a new layout for files that are already on the drive
(`tgdl.ops.reorganize_remote`), against the fake Google Drive."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest
from drive_fakes import FakeDrive

from factories import video
from tgdl.models import Context, Entry, EntryStatus, Message
from tgdl.ops.reorganize_remote import (
    CLASH,
    STALE,
    RemoteMove,
    RemoteMoveReport,
    apply_remote_moves,
    plan_remote_moves,
    recorded_twice,
)
from tgdl.remote.base import RemoteFile
from tgdl.store.layout import META_DIR_NAME, meta_dir
from tgdl.store.manifest import Manifest

OLD, NEW = "by_date", "by_topic"


@pytest.fixture
def drive():
    with FakeDrive() as fake:
        yield fake


def data_of(number: int) -> bytes:
    return f"bytes of file {number};".encode() * (number + 2)


@dataclass
class Channel:
    """A channel whose files were uploaded under `OLD`: the folder on the fake drive, the
    manifest that describes it, and the messages (in the order of the paths given)."""

    drive: FakeDrive
    folder: str
    out_dir: Path
    manifest: Manifest
    messages: list[Message]

    def entries(self, paths: Sequence[str | None]) -> list[Entry]:
        """The entries of a new index: message i at `paths[i]` (None = not in the index)."""
        return [
            Entry(message, Context(), self.out_dir.joinpath(*path.split("/")))
            for message, path in zip(self.messages, paths, strict=True)
            if path is not None
        ]

    def plan(self, paths: Sequence[str | None]) -> list[RemoteMove]:
        return plan_remote_moves(self.entries(paths), self.manifest, self.out_dir)

    async def apply(self, moves: Sequence[RemoteMove], tmp_path: Path, **options) -> RemoteMoveReport:
        store = self.drive.client(tmp_path / "login", retries=options.pop("retries", 4))
        return await apply_remote_moves(store, self.folder, moves, self.manifest, strategy=NEW, **options)

    def remote_id(self, number: int) -> str:
        record = self.manifest.get(self.messages[number].id)
        assert record is not None
        return record.remote_id

    @property
    def tree(self) -> dict[str, bytes | None]:
        return self.drive.tree(self.folder)

    @property
    def files(self) -> dict[str, bytes]:
        return {path: data for path, data in self.tree.items() if data is not None}

    def assert_manifest_matches_the_drive(self) -> None:
        """Every record points to a file that is exactly there on the drive, and the copy of
        the manifest on the disk says the same."""
        saved = Manifest.load(meta_dir(self.out_dir))
        assert [r.to_dict() for r in saved.records] == [r.to_dict() for r in self.manifest.records]
        for record in saved.remote_records:
            assert self.drive.find(record.path, self.folder)["id"] == record.remote_id, record.path


def make(drive: FakeDrive, tmp_path: Path, paths: Sequence[str]) -> Channel:
    folder = drive.add("Channel", drive.add("tgdl"))
    out_dir = tmp_path / "export" / "-100"
    manifest = Manifest(meta_dir(out_dir))
    manifest.remote = {"provider": "gdrive", "folder_id": folder, "folder": "tgdl/Channel"}
    messages: list[Message] = []
    for number, path in enumerate(paths):
        data = data_of(number)
        *folders, name = path.split("/")
        parent = folder
        for part in folders:
            found = drive.children(parent).get(part)
            parent = found["id"] if found else drive.add(part, parent)
        file_id = drive.add(name, parent, content=data)
        message = video(f"File {number}", size=len(data))
        entry = Entry(message, Context(), out_dir.joinpath(*path.split("/")), EntryStatus.DONE)
        remote = RemoteFile(file_id, name, len(data), hashlib.md5(data).hexdigest())
        manifest.record(entry, out_dir, OLD, remote=remote)
        messages.append(message)
    manifest.save()
    return Channel(drive, folder, out_dir, manifest, messages)


def updates(drive: FakeDrive, file_id: str) -> int:
    return len(drive.calls("PATCH", f"/drive/v3/files/{file_id}"))


# ─── the plan ─────────────────────────────────────────────────


def test_plan_after_a_strategy_change_lists_every_file_that_changes_place(
    drive: FakeDrive, tmp_path: Path
) -> None:
    channel = make(drive, tmp_path, ["2024/01/a.mp4", "2024/02/b.mp4", "2025/c.mp4"])
    moves = channel.plan(["Topic 1/01. a.mp4", "Topic 1/02. b.mp4", "Topic 2/01. c.mp4"])
    ids = [m.id for m in channel.messages]
    assert moves == [
        RemoteMove(ids[0], channel.remote_id(0), "2024/01/a.mp4", "Topic 1/01. a.mp4"),
        RemoteMove(ids[1], channel.remote_id(1), "2024/02/b.mp4", "Topic 1/02. b.mp4"),
        RemoteMove(ids[2], channel.remote_id(2), "2025/c.mp4", "Topic 2/01. c.mp4"),
    ]


def test_plan_after_an_arrangement_change_lists_only_the_files_of_the_changed_folder(
    drive: FakeDrive, tmp_path: Path
) -> None:
    channel = make(drive, tmp_path, ["Intro/a.mp4", "Intro/b.mp4", "Extras/c.mp4"])
    moves = channel.plan(["Start here/a.mp4", "Start here/b.mp4", "Extras/c.mp4"])  # one folder renamed
    assert [(m.src, m.dst) for m in moves] == [
        ("Intro/a.mp4", "Start here/a.mp4"),
        ("Intro/b.mp4", "Start here/b.mp4"),
    ]


def test_plan_is_empty_when_nothing_changed_place(drive: FakeDrive, tmp_path: Path) -> None:
    channel = make(drive, tmp_path, ["Intro/a.mp4", "Intro/b.mp4"])
    assert channel.plan(["Intro/a.mp4", "Intro/b.mp4"]) == []
    assert channel.plan([None, None]) == []  # no longer in the index: left alone


def test_plan_only_covers_files_that_are_on_the_drive(drive: FakeDrive, tmp_path: Path) -> None:
    channel = make(drive, tmp_path, ["Intro/a.mp4", "Intro/b.mp4", "Intro/c.mp4", "Intro/d.mp4"])
    never_sent = Entry(video("New", size=10), Context(), channel.out_dir / "Topic" / "new.mp4")
    local_only = channel.manifest.get(channel.messages[1].id)
    replaced = channel.manifest.get(channel.messages[2].id)
    assert local_only is not None and replaced is not None
    local_only.remote_id = ""  # downloaded to this computer, never uploaded
    replaced.size += 1  # the channel replaced the file: the upload is another version
    entries = [*channel.entries(["Topic/a.mp4", "Topic/b.mp4", "Topic/c.mp4", "Topic/d.mp4"]), never_sent]
    moves = plan_remote_moves(entries, channel.manifest, channel.out_dir)
    assert [(m.src, m.dst) for m in moves] == [("Intro/a.mp4", "Topic/a.mp4"), ("Intro/d.mp4", "Topic/d.mp4")]


def test_plan_never_moves_a_file_that_two_records_claim(drive: FakeDrive, tmp_path: Path) -> None:
    # A manifest written by an older version can give two messages the same file on the
    # drive: moving it for one would take it from the other, and the plan would hold it twice.
    channel = make(drive, tmp_path, ["Intro/a.mp4", "Intro/b.mp4", "Intro/c.mp4", "Intro/d.mp4"])
    second = channel.manifest.get(channel.messages[1].id)
    assert second is not None
    second.remote_id = channel.remote_id(0)
    entries = channel.entries(["Topic/a.mp4", "Topic/b.mp4", "Topic/c.mp4", "Intro/d.mp4"])

    moves = plan_remote_moves(entries, channel.manifest, channel.out_dir)
    assert [(m.src, m.dst) for m in moves] == [("Intro/c.mp4", "Topic/c.mp4")]
    twice = recorded_twice(entries, channel.manifest, channel.out_dir)
    assert [(m.msg_id, m.remote_id, m.src) for m in twice] == [
        (channel.messages[0].id, channel.remote_id(0), "Intro/a.mp4"),
        (channel.messages[1].id, channel.remote_id(0), "Intro/b.mp4"),
    ]
    # A record that is not about a planned move still counts as a claim.
    entries = channel.entries(["Topic/a.mp4", "Intro/b.mp4", "Intro/c.mp4", "Intro/d.mp4"])
    assert plan_remote_moves(entries, channel.manifest, channel.out_dir) == []
    assert [m.src for m in recorded_twice(entries, channel.manifest, channel.out_dir)] == ["Intro/a.mp4"]


def test_plan_refuses_paths_outside_the_channel_folder(drive: FakeDrive, tmp_path: Path) -> None:
    channel = make(drive, tmp_path, ["Intro/a.mp4", "Intro/b.mp4", "Intro/c.mp4"])
    outside = channel.manifest.get(channel.messages[0].id)
    assert outside is not None
    outside.path = "../Other channel/a.mp4"
    escaping = Entry(channel.messages[1], Context(), tmp_path / "export" / "elsewhere" / "b.mp4")
    metadata = Entry(channel.messages[2], Context(), channel.out_dir / META_DIR_NAME / "c.mp4")
    first = Entry(channel.messages[0], Context(), channel.out_dir / "Topic" / "a.mp4")
    assert plan_remote_moves([first, escaping, metadata], channel.manifest, channel.out_dir) == []


# ─── applying it ──────────────────────────────────────────────


async def test_files_are_moved_and_renamed_without_sending_them_again(
    drive: FakeDrive, tmp_path: Path
) -> None:
    channel = make(drive, tmp_path, ["2024/a.mp4", "2024/b.mp4", "2025/c.mp4", "2025/d [HD].mp4"])
    before = {number: channel.remote_id(number) for number in range(4)}
    new_paths = [
        "Topic 1/a.mp4",  # another folder
        "2024/01. b.mp4",  # another name
        "Topic 2/Part 1/01. c.mp4",  # both, into folders that do not exist yet
        "Topic 2/02. d [HD].mp4",
    ]
    moves = channel.plan(new_paths)
    seen: list[tuple[int, int]] = []
    report = await channel.apply(moves, tmp_path, on_progress=lambda done, total: seen.append((done, total)))

    assert report.moved == moves and not (report.missing or report.failed or report.not_tried)
    assert report.error == "" and report.total == 4
    assert channel.files == {path: data_of(number) for number, path in enumerate(new_paths)}
    assert seen == [(1, 4), (2, 4), (3, 4), (4, 4)]
    # The same files (same ids), each moved with a single request; no upload was started.
    for number, path in enumerate(new_paths):
        assert drive.find(path, channel.folder)["id"] == before[number]
        assert updates(drive, before[number]) == 1
        assert drive.calls("GET", f"/drive/v3/files/{before[number]}") == []
    assert drive.sessions == {} and drive.count("POST", "/upload/") == 0
    # The manifest follows: new paths and strategy, same remote ids and checksums.
    assert channel.manifest.strategy == NEW
    for number, path in enumerate(new_paths):
        record = channel.manifest.get(channel.messages[number].id)
        assert record is not None
        assert (record.path, record.strategy, record.remote_id) == (path, NEW, before[number])
        assert record.md5 == hashlib.md5(data_of(number)).hexdigest() and record.status is EntryStatus.DONE
    channel.assert_manifest_matches_the_drive()
    assert channel.plan(new_paths) == []  # nothing is left to move


async def test_folders_left_empty_are_named_and_left_where_they_are(drive: FakeDrive, tmp_path: Path) -> None:
    channel = make(
        drive,
        tmp_path,
        [
            "Deep/er/est/a.mp4",
            "Shared/b.mp4",
            "Shared/stays.mp4",
            "Mine/c.mp4",
            "Solo/d.mp4",
            "Twice/Inner/e.mp4",
        ],
    )
    # drive.file: tgdl cannot see what the user put into its folders on the website.
    by_hand = drive.add("notes I added.txt", drive.find("Mine", channel.folder)["id"], content=b"mine")
    hidden = drive.add("hidden.txt", drive.find("Solo", channel.folder)["id"], content=b"x", by_user=True)
    # A second folder of the same name (Drive allows it), holding a file: "Twice" is not empty.
    drive.add("kept.mp4", drive.add("Inner", drive.find("Twice", channel.folder)["id"]), content=b"kept")
    # Another channel next to this one, with the same folder names: never touched.
    other = drive.add("Other channel", drive.find("tgdl")["id"])
    drive.add("leftover.mp4", drive.add("Solo", other), content=b"other")
    drive.add("Deep", other)
    other_before = drive.tree(other)
    before = {path: data for path, data in channel.tree.items() if data is None}

    new = ["All/a.mp4", "All/b.mp4", "Shared/stays.mp4", "All/c.mp4", "All/d.mp4", "All/e.mp4"]
    report = await channel.apply(channel.plan(new), tmp_path)

    assert len(report.moved) == 5
    # The topmost folders with nothing tgdl can see in them; "Mine" holds a file it can see.
    assert report.empty_folders == ["Deep", "Solo", "Twice/Inner"]
    # Nothing goes to the trash: every folder is still there, with what the user put in it.
    assert [item["name"] for item in drive.items.values() if drive.is_trashed(item["id"])] == []
    assert {path: data for path, data in channel.tree.items() if data is None} == {**before, "All": None}
    assert drive.find("Solo/hidden.txt", channel.folder)["id"] == hidden
    assert drive.find("Mine/notes I added.txt", channel.folder)["id"] == by_hand
    assert drive.tree(other) == other_before
    channel.assert_manifest_matches_the_drive()


async def test_a_name_taken_by_another_file_is_never_overwritten(drive: FakeDrive, tmp_path: Path) -> None:
    channel = make(drive, tmp_path, ["Old/a.mp4", "Old/b.mp4", "New/a.mp4"])
    occupant = channel.remote_id(2)
    moves = channel.plan(["New/a.mp4", "New/b.mp4", None])  # "New/a.mp4" is taken and stays
    report = await channel.apply(moves, tmp_path)

    assert [m.src for m in report.moved] == ["Old/b.mp4"]
    assert report.failed == [(moves[0], CLASH)] and report.error == ""
    assert channel.files == {"Old/a.mp4": data_of(0), "New/a.mp4": data_of(2), "New/b.mp4": data_of(1)}
    assert drive.find("New/a.mp4", channel.folder)["id"] == occupant
    assert updates(drive, channel.remote_id(0)) == 0  # the file that clashes was not touched
    assert report.empty_folders == []  # "Old" still holds it
    record = channel.manifest.get(channel.messages[0].id)
    assert record is not None and (record.path, record.strategy) == ("Old/a.mp4", OLD)
    channel.assert_manifest_matches_the_drive()


async def test_files_gone_from_the_drive_are_reported_and_forgotten(drive: FakeDrive, tmp_path: Path) -> None:
    channel = make(drive, tmp_path, ["Old/a.mp4", "Old/b.mp4", "Old/c.mp4", "Gone/d.mp4"])
    del drive.items[channel.remote_id(0)]  # deleted for good
    drive.items[channel.remote_id(1)]["trashed"] = True  # in the trash
    drive.items[drive.find("Gone", channel.folder)["id"]]["trashed"] = True  # its folder is in the trash
    drive.items[channel.remote_id(3)]["trashed"] = True  # (Drive reports the files of a trashed folder so)
    moves = channel.plan(["New/a.mp4", "New/b.mp4", "New/c.mp4", "New/d.mp4"])
    report = await channel.apply(moves, tmp_path)

    assert [m.src for m in report.missing] == ["Old/a.mp4", "Old/b.mp4", "Gone/d.mp4"]
    assert [m.src for m in report.moved] == ["Old/c.mp4"] and not report.failed and report.error == ""
    assert channel.files == {"New/c.mp4": data_of(2)}
    # The records of the missing files are dropped: the files count as not downloaded.
    assert [r.path for r in channel.manifest.records] == ["New/c.mp4"]
    channel.assert_manifest_matches_the_drive()


async def test_an_error_half_way_leaves_a_manifest_that_matches_the_drive(
    drive: FakeDrive, tmp_path: Path
) -> None:
    channel = make(drive, tmp_path, ["Old/a.mp4", "Old/b.mp4", "Old/c.mp4", "Old/d.mp4"])
    new_paths = ["New/a.mp4", "New/b.mp4", "New/c.mp4", "New/d.mp4"]
    moves = channel.plan(new_paths)
    # The third file is refused with an error that would repeat for every file.
    drive.fail_next("PATCH", f"/drive/v3/files/{channel.remote_id(2)}", "quota")
    report = await channel.apply(moves, tmp_path)

    assert [m.src for m in report.moved] == ["Old/a.mp4", "Old/b.mp4"]
    assert [m.src for m, _ in report.failed] == ["Old/c.mp4"] and "quota" in report.failed[0][1]
    assert [m.src for m in report.not_tried] == ["Old/d.mp4"]
    assert "quota" in report.error and report.total == 4
    assert channel.files == {
        "New/a.mp4": data_of(0),
        "New/b.mp4": data_of(1),
        "Old/c.mp4": data_of(2),
        "Old/d.mp4": data_of(3),
    }
    assert [(r.path, r.strategy) for r in channel.manifest.records] == [
        ("New/a.mp4", NEW),
        ("New/b.mp4", NEW),
        ("Old/c.mp4", OLD),
        ("Old/d.mp4", OLD),
    ]
    channel.assert_manifest_matches_the_drive()

    # The next run plans what is left, and finishes the job.
    rest = channel.plan(new_paths)
    assert [m.src for m in rest] == ["Old/c.mp4", "Old/d.mp4"]
    report = await channel.apply(rest, tmp_path / "again")
    assert len(report.moved) == 2 and report.empty_folders == ["Old"]
    assert channel.files == {path: data_of(number) for number, path in enumerate(new_paths)}
    channel.assert_manifest_matches_the_drive()


async def test_an_interruption_saves_what_was_already_moved(drive: FakeDrive, tmp_path: Path) -> None:
    channel = make(drive, tmp_path, ["Old/a.mp4", "Old/b.mp4", "Old/c.mp4"])
    moves = channel.plan(["New/a.mp4", "New/b.mp4", "New/c.mp4"])

    class Interrupted(BaseException):  # like a cancelled task: not an ordinary error
        pass

    def interrupt(done: int, total: int) -> None:
        if done == 2:
            raise Interrupted

    with pytest.raises(Interrupted):
        await channel.apply(moves, tmp_path, on_progress=interrupt)

    assert channel.files == {"New/a.mp4": data_of(0), "New/b.mp4": data_of(1), "Old/c.mp4": data_of(2)}
    channel.assert_manifest_matches_the_drive()
    assert [r.path for r in Manifest.load(meta_dir(channel.out_dir)).records] == [
        "New/a.mp4",
        "New/b.mp4",
        "Old/c.mp4",
    ]


async def test_one_refused_file_does_not_stop_the_others(drive: FakeDrive, tmp_path: Path) -> None:
    channel = make(drive, tmp_path, ["Old/a.mp4", "Old/b.mp4", "Old/c.mp4"])
    moves = channel.plan(["New/a.mp4", "New/b.mp4", "New/c.mp4"])
    # Refused twice: with the folder the listing showed, and again with the file's own parents.
    drive.fail_next("PATCH", f"/drive/v3/files/{channel.remote_id(0)}", "400", times=2)
    report = await channel.apply(moves, tmp_path)

    assert [m.src for m in report.moved] == ["Old/b.mp4", "Old/c.mp4"]
    assert [m.src for m, _ in report.failed] == ["Old/a.mp4"] and "Invalid Value" in report.failed[0][1]
    assert report.error == "" and not report.not_tried
    assert channel.files == {"Old/a.mp4": data_of(0), "New/b.mp4": data_of(1), "New/c.mp4": data_of(2)}
    channel.assert_manifest_matches_the_drive()


async def test_an_outage_ends_the_run_instead_of_failing_file_after_file(
    drive: FakeDrive, tmp_path: Path
) -> None:
    channel = make(drive, tmp_path, [f"Old/{name}.mp4" for name in "abcdef"])
    moves = channel.plan([f"New/{name}.mp4" for name in "abcdef"])
    drive.fail_next("PATCH", f"/drive/v3/files/{channel.remote_id(0)}", "503")  # one hiccup: retried
    for number in (1, 2, 3):
        drive.fail_next("PATCH", f"/drive/v3/files/{channel.remote_id(number)}", "503", times=5)
    report = await channel.apply(moves, tmp_path, retries=1)

    assert [m.src for m in report.moved] == ["Old/a.mp4"]
    assert [m.src for m, _ in report.failed] == ["Old/b.mp4", "Old/c.mp4", "Old/d.mp4"]
    assert [m.src for m in report.not_tried] == ["Old/e.mp4", "Old/f.mp4"]
    assert "Backend Error" in report.error
    assert updates(drive, channel.remote_id(4)) == 0
    channel.assert_manifest_matches_the_drive()


async def test_a_revoked_login_ends_the_run_at_once(drive: FakeDrive, tmp_path: Path) -> None:
    channel = make(drive, tmp_path, ["Old/a.mp4", "Old/b.mp4"])
    moves = channel.plan(["New/a.mp4", "New/b.mp4"])
    store = drive.client(tmp_path / "login")
    drive.valid_tokens.clear()
    drive.refresh_token = ""
    report = await apply_remote_moves(store, channel.folder, moves, channel.manifest, strategy=NEW)

    assert not report.moved and len(report.failed) == 1 and len(report.not_tried) == 1
    assert "tgdl drive login" in report.error
    assert channel.manifest.strategy == OLD  # nothing moved: the manifest is as it was
    assert channel.files == {"Old/a.mp4": data_of(0), "Old/b.mp4": data_of(1)}
    channel.assert_manifest_matches_the_drive()


async def test_a_stop_request_is_honoured_between_files(drive: FakeDrive, tmp_path: Path) -> None:
    channel = make(drive, tmp_path, ["Old/a.mp4", "Old/b.mp4", "Old/c.mp4"])
    moves = channel.plan(["New/a.mp4", "New/b.mp4", "New/c.mp4"])
    done: list[int] = []
    report = await channel.apply(
        moves, tmp_path, on_progress=lambda n, total: done.append(n), should_stop=lambda: bool(done)
    )

    assert [m.src for m in report.moved] == ["Old/a.mp4"]
    assert [m.src for m in report.not_tried] == ["Old/b.mp4", "Old/c.mp4"] and report.error == ""
    assert report.empty_folders == []
    channel.assert_manifest_matches_the_drive()


async def test_files_that_trade_places_are_both_moved(drive: FakeDrive, tmp_path: Path) -> None:
    channel = make(drive, tmp_path, ["Part/01. a.mp4", "Part/02. b.mp4", "Part/03. c.mp4"])
    first, second = channel.remote_id(0), channel.remote_id(1)
    moves = channel.plan(["Part/02. b.mp4", "Part/01. a.mp4", "Part/03. c.mp4"])  # the two swap names
    report = await channel.apply(moves, tmp_path)

    assert len(report.moved) == 2 and not report.failed
    assert drive.find("Part/02. b.mp4", channel.folder)["id"] == first
    assert drive.find("Part/01. a.mp4", channel.folder)["id"] == second
    assert channel.files == {
        "Part/01. a.mp4": data_of(1),
        "Part/02. b.mp4": data_of(0),
        "Part/03. c.mp4": data_of(2),
    }
    channel.assert_manifest_matches_the_drive()


async def test_a_chain_of_renames_frees_each_name_before_it_is_taken(
    drive: FakeDrive, tmp_path: Path
) -> None:
    channel = make(drive, tmp_path, ["Part/01.mp4", "Part/02.mp4", "Part/03.mp4"])
    ids = [channel.remote_id(number) for number in range(3)]
    moves = channel.plan(["Part/02.mp4", "Part/03.mp4", "Part/04.mp4"])  # everything shifts by one
    report = await channel.apply(moves, tmp_path)

    assert [m.src for m in report.moved] == ["Part/03.mp4", "Part/02.mp4", "Part/01.mp4"]  # last first
    assert not report.failed
    assert [drive.find(f"Part/0{n}.mp4", channel.folder)["id"] for n in (2, 3, 4)] == ids
    assert all(updates(drive, file_id) == 1 for file_id in ids)
    channel.assert_manifest_matches_the_drive()


async def test_a_move_that_already_happened_only_updates_the_record(drive: FakeDrive, tmp_path: Path) -> None:
    channel = make(drive, tmp_path, ["Old/a.mp4", "Old/b.mp4"])
    moves = channel.plan(["New/a.mp4", "New/b.mp4"])
    # An earlier run moved the first file and was killed before it could write that down.
    new = drive.add("New", channel.folder)
    drive.items[channel.remote_id(0)]["parents"] = [new]
    report = await channel.apply(moves, tmp_path)

    assert len(report.moved) == 2 and not report.failed
    assert updates(drive, channel.remote_id(0)) == 0 and updates(drive, channel.remote_id(1)) == 1
    assert channel.files == {"New/a.mp4": data_of(0), "New/b.mp4": data_of(1)}
    assert report.empty_folders == ["Old"]
    channel.assert_manifest_matches_the_drive()


async def test_a_file_moved_by_hand_is_found_where_it_is(drive: FakeDrive, tmp_path: Path) -> None:
    channel = make(drive, tmp_path, ["Old/a.mp4", "Old/b.mp4"])
    by_hand = drive.add("Put here by hand", channel.folder)
    drive.items[channel.remote_id(0)]["parents"] = [by_hand]  # not where the manifest says
    moves = channel.plan(["New/a.mp4", "New/b.mp4"])
    report = await channel.apply(moves, tmp_path)

    assert len(report.moved) == 2 and not report.missing
    assert channel.files == {"New/a.mp4": data_of(0), "New/b.mp4": data_of(1)}
    assert len(drive.calls("GET", f"/drive/v3/files/{channel.remote_id(0)}")) == 1  # looked up once
    # Only folders the manifest knew about are looked into.
    assert report.empty_folders == ["Old"] and not drive.is_trashed(by_hand)
    channel.assert_manifest_matches_the_drive()


async def test_a_plan_made_before_the_manifest_changed_is_not_applied(
    drive: FakeDrive, tmp_path: Path
) -> None:
    channel = make(drive, tmp_path, ["Old/a.mp4", "Old/b.mp4"])
    moves = channel.plan(["New/a.mp4", "New/b.mp4"])
    channel.manifest.forget(channel.messages[0].id)
    report = await channel.apply(moves, tmp_path)

    assert report.failed == [(moves[0], STALE)] and [m.src for m in report.moved] == ["Old/b.mp4"]
    assert updates(drive, moves[0].remote_id) == 0


async def test_nothing_to_do_makes_no_request(drive: FakeDrive, tmp_path: Path) -> None:
    channel = make(drive, tmp_path, ["Old/a.mp4"])
    requests = len(drive.requests)
    report = await channel.apply([], tmp_path)
    assert report.total == 0 and report.empty_folders == [] and len(drive.requests) == requests
    assert channel.manifest.strategy == OLD
