"""`tgdl.ops.space`: what a download needs and where, with the disk replaced by volumes of
the test's own making (the real free space of the machine is never read)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

import pytest

from factories import video
from tgdl.models import Context, Entry
from tgdl.ops import space
from tgdl.ops.space import SpaceNeed, SpaceReport, Volume, existing_ancestor, local_space, remote_space

#: The real function: the suite replaces `space.disk_volume` for every test (conftest).
real_disk_volume = space.disk_volume


class Usage(NamedTuple):
    """What `shutil.disk_usage` returns."""

    total: int
    used: int
    free: int


def entries(folder: Path, *sizes: int) -> list[Entry]:
    return [
        Entry(msg=video(f"v{n}", size=size), ctx=Context(), path=folder / "Folder" / f"{n}.mp4")
        for n, size in enumerate(sizes, 1)
    ]


def volumes(**free: int) -> Callable[[Path], Volume]:
    """A disk where a path belongs to the volume whose name is one of its parts."""

    def probe(path: Path) -> Volume:
        for name, room in free.items():
            if name in path.parts:
                return Volume(key=name, free=room)
        raise FileNotFoundError(2, "The system cannot find the path specified", str(path))

    return probe


# ─── written straight to the destination ──────────────────────


def test_in_place_needs_every_file_once(tmp_path: Path) -> None:
    out = tmp_path / "export" / "-1001"
    report = local_space(entries(out, 100, 250, 50), out, probe=volumes(export=1000))
    assert report.needs == (SpaceNeed(str(out), 400, 1000),)
    assert report.enough and report.short == () and report.unknown_sizes == 0


def test_in_place_counts_what_a_part_file_already_holds(tmp_path: Path) -> None:
    out = tmp_path / "export" / "-1001"
    items = entries(out, 1000, 500, 200)
    (out / "Folder").mkdir(parents=True)
    (out / "Folder" / "1.mp4.part").write_bytes(b"x" * 400)  # 600 to go
    (out / "Folder" / "2.mp4.part").write_bytes(b"x" * 700)  # longer than the file: started again in place
    report = local_space(items, out, probe=volumes(export=10_000))
    assert report.needs[0].needed == 600 + 0 + 200


def test_not_enough_room_is_measured(tmp_path: Path) -> None:
    out = tmp_path / "export" / "-1001"
    report = local_space(entries(out, 700, 500), out, probe=volumes(export=1000))
    need = report.needs[0]
    assert (need.needed, need.free, need.missing) == (1200, 1000, 200)
    assert not report.enough and report.short == (need,)
    exact = local_space(entries(out, 700, 300), out, probe=volumes(export=1000))
    assert exact.enough and exact.needs[0].missing == 0  # exactly what is free still fits


def test_unknown_sizes_count_as_nothing_and_are_reported(tmp_path: Path) -> None:
    out = tmp_path / "export" / "-1001"
    report = local_space(entries(out, 0, 300, 0), out, probe=volumes(export=1000))
    assert (report.needs[0].needed, report.unknown_sizes) == (300, 2)
    staged = local_space(
        entries(out, 0, 300), out, staging=tmp_path / "data", probe=volumes(export=5, data=5)
    )
    assert staged.unknown_sizes == 1 and not staged.enough


# ─── through TDLib's files folder ─────────────────────────────


def test_staging_on_the_same_volume_is_a_rename(tmp_path: Path) -> None:
    out, files = tmp_path / "disk" / "export" / "-1001", tmp_path / "disk" / "data" / "tdlib" / "files"
    report = local_space(
        entries(out, 100, 250, 50), out, staging=files, concurrency=2, probe=volumes(disk=300)
    )
    assert report.needs == (SpaceNeed(str(out), 400, 300),)
    assert not report.enough


def test_staging_does_not_count_part_files(tmp_path: Path) -> None:
    out = tmp_path / "disk" / "export" / "-1001"
    items = entries(out, 1000)
    (out / "Folder").mkdir(parents=True)
    (out / "Folder" / "1.mp4.part").write_bytes(b"x" * 400)  # thrown away by TDLib's downloader
    report = local_space(items, out, staging=tmp_path / "disk" / "data", probe=volumes(disk=5000))
    assert report.needs[0].needed == 1000


def test_staging_on_another_volume_needs_room_for_the_files_in_flight(tmp_path: Path) -> None:
    out, files = tmp_path / "big" / "export" / "-1001", tmp_path / "system" / "data" / "tdlib" / "files"
    items = entries(out, 100, 900, 50, 400, 300)
    report = local_space(items, out, staging=files, concurrency=2, probe=volumes(big=10_000, system=1000))
    destination, staging = report.needs
    assert destination == SpaceNeed(str(out), 1750, 10_000)
    # At most two files at a time sit in TDLib's folder: the two largest in the worst case.
    assert staging == SpaceNeed(str(files), 1300, 1000, temporary=True)
    assert report.short == (staging,) and staging.missing == 300 and not report.enough
    one = local_space(items, out, staging=files, concurrency=1, probe=volumes(big=10_000, system=1000))
    assert one.needs[1].needed == 900 and one.enough
    all_at_once = local_space(
        items, out, staging=files, concurrency=64, probe=volumes(big=10_000, system=1000)
    )
    assert all_at_once.needs[1].needed == 1750


# ─── a disk that cannot be read ───────────────────────────────


def test_a_destination_that_cannot_be_read_never_blocks(tmp_path: Path) -> None:
    out = tmp_path / "gone" / "-1001"
    report = local_space(entries(out, 100), out, probe=volumes(other=1))
    need = report.needs[0]
    assert (need.free, need.missing, need.problem) == (None, 0, "The system cannot find the path specified")
    assert report.enough and report.short == ()


def test_a_staging_folder_that_cannot_be_read_never_blocks(tmp_path: Path) -> None:
    out = tmp_path / "big" / "-1001"
    report = local_space(entries(out, 100), out, staging=tmp_path / "gone", probe=volumes(big=1000))
    destination, staging = report.needs
    assert destination.free == 1000 and staging.free is None and staging.temporary
    assert staging.problem and report.enough


def test_staging_is_measured_when_the_destination_cannot_be_read(tmp_path: Path) -> None:
    """A channel folder that does not answer (a share without free-space information) says
    nothing about the disk TDLib's own files are on: that one still has to hold the files in
    flight."""
    out, files = tmp_path / "gone" / "-1001", tmp_path / "system" / "data" / "tdlib" / "files"
    report = local_space(entries(out, 100, 900), out, staging=files, concurrency=1, probe=volumes(system=500))
    destination, staging = report.needs
    assert (destination.where, destination.needed, destination.free) == (str(out), 1000, None)
    assert destination.problem == "The system cannot find the path specified"
    assert staging == SpaceNeed(str(files), 900, 500, temporary=True)
    assert not report.enough and report.short == (staging,)
    roomy = local_space(entries(out, 100, 900), out, staging=files, concurrency=1, probe=volumes(system=900))
    assert roomy.enough and len(roomy.needs) == 2


def test_nothing_readable_is_one_problem(tmp_path: Path) -> None:
    out = tmp_path / "gone" / "-1001"
    report = local_space(entries(out, 100), out, staging=tmp_path / "gone" / "files", probe=volumes(other=1))
    assert report.enough and len(report.needs) == 1 and report.needs[0].problem


# ─── the cloud account ────────────────────────────────────────


def test_remote_space(tmp_path: Path) -> None:
    items = entries(tmp_path, 700, 500, 0)
    fits = remote_space(items, 5000, label="Google Drive")
    assert fits.needs == (SpaceNeed("Google Drive", 1200, 5000, remote=True),)
    assert fits.enough and fits.unknown_sizes == 1
    short = remote_space(items, 1000, label="Google Drive")
    assert not short.enough and short.needs[0].missing == 200


def test_remote_space_without_a_limit_or_without_an_answer(tmp_path: Path) -> None:
    items = entries(tmp_path, 700)
    unlimited = remote_space(items, None, label="Google Drive")
    assert unlimited.enough and unlimited.needs[0].free is None and unlimited.needs[0].problem == ""
    unreadable = remote_space(items, 1, label="Google Drive", problem="network error")
    need = unreadable.needs[0]
    assert unreadable.enough and need.free is None and need.problem == "network error"


def test_an_empty_report_is_enough() -> None:
    assert SpaceReport().enough


# ─── the real disk probe ──────────────────────────────────────


def test_existing_ancestor(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    assert existing_ancestor(tmp_path / "a") == tmp_path / "a"
    assert existing_ancestor(tmp_path / "a" / "b" / "c" / "file.mp4") == tmp_path / "a"


def test_disk_volume_asks_the_nearest_existing_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[Path] = []

    def usage(path: Path) -> Usage:
        asked.append(Path(path))
        return Usage(total=10_000, used=4_000, free=6_000)

    monkeypatch.setattr(space.shutil, "disk_usage", usage)
    (tmp_path / "export").mkdir()
    wanted = tmp_path / "export" / "-1001" / "Folder 1"  # not created yet
    volume = real_disk_volume(wanted)
    assert asked == [tmp_path / "export"]
    assert volume.free == 6_000
    assert volume.key == real_disk_volume(tmp_path).key  # the same volume as the folder above


def test_a_volume_that_reports_no_size_is_not_known(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Some shares and virtual drives answer with zeros: that says nothing about the room."""
    monkeypatch.setattr(space.shutil, "disk_usage", lambda path: Usage(total=0, used=0, free=0))
    with pytest.raises(OSError, match="the volume does not report its size"):
        real_disk_volume(tmp_path)
    monkeypatch.setattr(space, "disk_volume", real_disk_volume)
    report = local_space(entries(tmp_path, 100), tmp_path)
    assert report.enough and report.needs[0].free is None
    assert report.needs[0].problem == "the volume does not report its size"


def test_disk_volume_raises_for_a_disk_that_is_not_there(monkeypatch: pytest.MonkeyPatch) -> None:
    def gone(path: Path) -> None:
        raise FileNotFoundError(2, "No such file or directory", str(path))

    monkeypatch.setattr(space.shutil, "disk_usage", gone)
    with pytest.raises(OSError, match="No such file or directory"):
        real_disk_volume(Path("no-such-folder-anywhere") / "x")


def test_the_suite_never_reads_the_real_disk(tmp_path: Path) -> None:
    """The conftest fixture: `local_space` without a probe sees one roomy volume."""
    report = local_space(entries(tmp_path, 10**12), tmp_path, staging=tmp_path / "elsewhere")
    assert report.enough and len(report.needs) == 1
