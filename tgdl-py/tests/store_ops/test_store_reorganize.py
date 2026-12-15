from __future__ import annotations

import dataclasses
from pathlib import Path

from factories import doc, video
from tgdl.models import Context, Entry, EntryStatus
from tgdl.ops.reorganize import Move, apply_moves, plan_moves
from tgdl.store.layout import meta_dir
from tgdl.store.manifest import Manifest

from .builders import write_file


def setup_channel(tmp_path: Path) -> tuple[Path, Manifest, list[Entry]]:
    """Files downloaded with an old strategy (recorded in the manifest), and entries of a new one."""
    cdir = tmp_path / "-100"
    manifest = Manifest(meta_dir(cdir))
    msgs = [video("Faixa 1", size=10), video("Faixa 2", size=20), doc("notas.pdf", size=5)]
    old_rel = ["Old/A/01. Faixa 1.mp4", "Old/A/02. Faixa 2.mp4", "Old/notas.pdf"]
    new_rel = ["Álbum 1/01. Faixa 1.mp4", "Álbum 1/02. Faixa 2.mp4", "Álbum 1/material/notas.pdf"]
    for m, rel in zip(msgs, old_rel, strict=True):
        old = Entry(m, Context(), cdir / rel, EntryStatus.DONE)
        write_file(old.path, old.size)
        manifest.record(old, strategy="by_type")
    entries = [
        Entry(m, Context(folders=("Álbum 1",)), cdir / rel) for m, rel in zip(msgs, new_rel, strict=True)
    ]
    (cdir / "Keep").mkdir()  # unrelated empty folder: must survive
    return cdir, manifest, entries


def test_plan_moves(tmp_path: Path) -> None:
    cdir, manifest, entries = setup_channel(tmp_path)
    moves = plan_moves(entries, manifest, cdir)
    assert moves == [
        Move(entries[0].msg.id, cdir / "Old" / "A" / "01. Faixa 1.mp4", entries[0].path),
        Move(entries[1].msg.id, cdir / "Old" / "A" / "02. Faixa 2.mp4", entries[1].path),
        Move(entries[2].msg.id, cdir / "Old" / "notas.pdf", entries[2].path),
    ]


def test_plan_skips(tmp_path: Path) -> None:
    cdir, manifest, entries = setup_channel(tmp_path)
    write_file(entries[0].path, 10)  # destination already there
    (cdir / "Old" / "A" / "02. Faixa 2.mp4").unlink()  # source gone
    same = Entry(entries[2].msg, Context(), cdir / "Old" / "notas.pdf")  # unchanged path
    unknown = Entry(video("never downloaded"), Context(), cdir / "x.mp4")
    assert plan_moves([entries[0], entries[1], same, unknown], manifest, cdir) == []


def test_plan_matches_by_unique_id(tmp_path: Path) -> None:
    cdir, manifest, entries = setup_channel(tmp_path)
    reposted = dataclasses.replace(entries[2].msg, id=999_999_999)  # same file, new message id
    entry = Entry(reposted, Context(), cdir / "New" / "notas.pdf")
    moves = plan_moves([entry], manifest, cdir)
    assert moves == [Move(999_999_999, cdir / "Old" / "notas.pdf", cdir / "New" / "notas.pdf")]


def test_dry_run_changes_nothing(tmp_path: Path) -> None:
    cdir, manifest, entries = setup_channel(tmp_path)
    moves = plan_moves(entries, manifest, cdir)
    report = apply_moves(moves, dry_run=True, channel_dir=cdir)
    assert report.dry_run and report.ok == moves and report.failed == [] and report.removed_dirs == []
    assert all(m.src.is_file() and not m.dst.exists() for m in moves)


def test_apply_moves_and_cleanup(tmp_path: Path) -> None:
    cdir, manifest, entries = setup_channel(tmp_path)
    moves = plan_moves(entries, manifest, cdir)
    report = apply_moves(moves, channel_dir=cdir)
    assert report.ok == moves and report.failed == [] and report.total == 3
    for e in entries:
        assert e.path.is_file() and e.path.stat().st_size == e.size
    assert not (cdir / "Old").exists()
    assert set(report.removed_dirs) == {cdir / "Old" / "A", cdir / "Old"}
    assert cdir.is_dir() and (cdir / ".tgdl").is_dir() and (cdir / "Keep").is_dir()

    # Re-recording after the move makes the plan empty (idempotent).
    manifest.record_many(entries, strategy="toc_hierarchical")
    assert plan_moves(entries, manifest, cdir) == []


def test_apply_reports_failures(tmp_path: Path) -> None:
    cdir, manifest, entries = setup_channel(tmp_path)
    moves = plan_moves(entries, manifest, cdir)
    write_file(moves[0].dst, 1)  # appeared after planning
    moves[1].src.unlink()
    report = apply_moves(moves, channel_dir=cdir)
    assert report.ok == [moves[2]]
    assert report.failed == [(moves[0], "destination already exists"), (moves[1], "source file not found")]
    assert (cdir / "Old" / "A" / "01. Faixa 1.mp4").is_file()  # untouched
    assert (cdir / "Old").is_dir()  # still holds a file


def test_dry_run_detects_duplicate_destinations(tmp_path: Path) -> None:
    a = write_file(tmp_path / "a.mp4", 1)
    b = write_file(tmp_path / "b.mp4", 1)
    dst = tmp_path / "x" / "same.mp4"
    report = apply_moves([Move(1, a, dst), Move(2, b, dst)], dry_run=True)
    assert len(report.ok) == 1 and report.failed[0][1] == "destination already exists"


def test_cleanup_never_removes_root_without_channel_dir(tmp_path: Path) -> None:
    cdir = tmp_path / "chan"
    src = write_file(cdir / "Old" / "Deep" / "f.mp4", 3)
    dst = cdir / "New" / "f.mp4"
    report = apply_moves([Move(1, src, dst)])  # root inferred: common folder of src and dst
    assert dst.is_file() and not (cdir / "Old").exists()
    assert cdir.is_dir() and set(report.removed_dirs) == {cdir / "Old" / "Deep", cdir / "Old"}

    # Moving the only file out of the channel root's subfolder keeps the channel folder itself.
    src2 = write_file(tmp_path / "solo" / "Sub" / "g.mp4", 1)
    report2 = apply_moves([Move(2, src2, tmp_path / "solo" / "g.mp4")], channel_dir=tmp_path / "solo")
    assert report2.removed_dirs == [tmp_path / "solo" / "Sub"] and (tmp_path / "solo").is_dir()
