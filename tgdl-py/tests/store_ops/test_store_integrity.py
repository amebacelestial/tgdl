from __future__ import annotations

from pathlib import Path

from factories import doc, video
from tgdl.models import Context, Entry, EntryStatus
from tgdl.ops.integrity import clean_part_files, delete_partial, verify
from tgdl.store.layout import disk_status

from .builders import write_file


def entries_on_disk(cdir: Path) -> dict[str, Entry]:
    e = {
        "ok": Entry(video("ok", size=100), Context(), cdir / "A" / "ok.mp4", EntryStatus.PENDING),
        "partial": Entry(video("partial", size=100), Context(), cdir / "A" / "partial.mp4", EntryStatus.DONE),
        "missing": Entry(video("missing", size=100), Context(), cdir / "A" / "missing.mp4", EntryStatus.DONE),
        "unknown": Entry(doc("u.pdf", size=0), Context(), cdir / "u.pdf"),
        "empty": Entry(doc("e.pdf", size=0), Context(), cdir / "e.pdf"),
        "failed": Entry(video("failed", size=10), Context(), cdir / "f.mp4", EntryStatus.FAILED),
    }
    write_file(e["ok"].path, 100)
    write_file(e["partial"].path, 40)
    write_file(e["unknown"].path, 7)
    write_file(e["empty"].path, 0)
    (cdir / "dir.mp4").mkdir()
    return e


def test_verify(tmp_path: Path) -> None:
    e = entries_on_disk(tmp_path)
    as_dir = Entry(video("d", size=5), Context(), tmp_path / "dir.mp4", EntryStatus.DONE)
    report = verify([*e.values(), as_dir])
    assert report.checked == 7
    assert report.ok == [e["ok"], e["unknown"]]
    assert report.partial == [e["partial"], e["empty"]]
    assert report.missing == [e["missing"], e["failed"], as_dir]
    assert report.actual_sizes == {e["partial"].msg.id: 40, e["empty"].msg.id: 0}
    assert not report.all_ok and len(report.problems) == 5
    assert e["ok"].status is EntryStatus.DONE
    assert e["partial"].status is EntryStatus.PARTIAL
    assert e["missing"].status is EntryStatus.PENDING
    assert e["failed"].status is EntryStatus.PENDING
    assert verify([]).all_ok


def test_delete_partial(tmp_path: Path) -> None:
    e = entries_on_disk(tmp_path)
    verify(e.values())
    reset = delete_partial(e.values())
    assert reset == [e["partial"], e["empty"]]
    assert not e["partial"].path.exists() and not e["empty"].path.exists()
    assert e["partial"].status is EntryStatus.PENDING
    assert e["ok"].path.exists() and e["ok"].status is EntryStatus.DONE
    assert delete_partial(e.values()) == []


def test_disk_status(tmp_path: Path) -> None:
    f = write_file(tmp_path / "f.bin", 10)
    assert disk_status(f, 10) is EntryStatus.DONE
    assert disk_status(f, 11) is EntryStatus.PARTIAL
    assert disk_status(f, 0) is EntryStatus.DONE
    assert disk_status(tmp_path / "nope", 10) is EntryStatus.PENDING


def test_clean_part_files(tmp_path: Path) -> None:
    leftover = write_file(tmp_path / "A" / "01. x.mp4.part", 5)
    keep = write_file(tmp_path / ".tgdl" / "tmp.part", 5)
    normal = write_file(tmp_path / "A" / "01. x.mp4", 5)
    assert clean_part_files(tmp_path, dry_run=True) == [leftover]
    assert leftover.exists()
    assert clean_part_files(tmp_path) == [leftover]
    assert not leftover.exists() and keep.exists() and normal.exists()
