from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from factories import doc, video
from tgdl.models import Context, Entry, EntryStatus
from tgdl.store import layout
from tgdl.store.layout import meta_dir
from tgdl.store.manifest import MANIFEST_VERSION, Manifest, ManifestRecord


def make_entries(cdir: Path) -> list[Entry]:
    v = video("Faixa 1", size=1234)
    d = doc("encarte.pdf", size=99)
    return [
        Entry(v, Context(folders=("Álbum 1",)), cdir / "Álbum 1" / "01. Faixa 1.mp4", EntryStatus.DONE),
        Entry(d, Context(folders=("Álbum 1",)), cdir / "Álbum 1" / "material" / "encarte.pdf"),
    ]


def test_round_trip(tmp_path: Path) -> None:
    cdir = tmp_path / "-100"
    mdir = meta_dir(cdir)
    entries = make_entries(cdir)
    m = Manifest.load(mdir)
    assert len(m) == 0 and m.strategy == ""
    rec = m.record(entries[0], cdir, "toc_hierarchical")
    assert rec.path == "Álbum 1/01. Faixa 1.mp4"
    assert rec.unique_id == entries[0].msg.media.unique_id and rec.size == 1234
    assert rec.status is EntryStatus.DONE and rec.strategy == "toc_hierarchical"
    assert rec.updated_at.endswith("Z")
    m.record(entries[1])  # channel dir defaults to meta_dir.parent, strategy to the current one
    m.save()

    raw = json.loads(m.path.read_text(encoding="utf-8"))
    assert raw["version"] == MANIFEST_VERSION and raw["strategy"] == "toc_hierarchical"
    assert {"msg_id", "path", "unique_id", "size", "status", "strategy", "updated_at"} <= set(
        raw["records"][0]
    )

    loaded = Manifest.load(mdir)
    assert loaded.strategy == "toc_hierarchical"
    assert loaded.records == m.records
    r2 = loaded.get(entries[1].msg.id)
    assert r2 is not None and r2.path == "Álbum 1/material/encarte.pdf"
    assert r2.status is EntryStatus.PENDING and r2.strategy == "toc_hierarchical"
    assert r2.resolve(cdir) == entries[1].path
    assert entries[0].msg.id in loaded and loaded.get(424242) is None
    assert loaded.find_by_unique_id(entries[1].msg.media.unique_id) == r2


def test_record_many_forget_and_outside_path(tmp_path: Path) -> None:
    cdir = tmp_path / "c"
    m = Manifest(meta_dir(cdir))
    entries = make_entries(cdir)
    assert m.record_many(entries, strategy="by_type") == 2
    assert m.strategy == "by_type"
    assert m.forget(entries[0].msg.id) is True
    assert m.forget(entries[0].msg.id) is False
    assert [r.msg_id for r in m.records] == [entries[1].msg.id]
    outside = Entry(video("x"), Context(), tmp_path / "other" / "x.mp4")
    rec = m.record(outside)
    assert rec.path == (tmp_path / "other" / "x.mp4").as_posix()
    assert rec.resolve(cdir) == tmp_path / "other" / "x.mp4"


def test_tolerates_unknown_fields(tmp_path: Path) -> None:
    mdir = meta_dir(tmp_path / "c")
    (mdir / "manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "strategy": "albums",
                "future_top_level": {"a": 1},
                "records": [
                    {"msg_id": 5, "path": "A/b.mp4", "status": "done", "future_field": True},
                    {"msg_id": 6, "path": "A/c.mp4", "status": "weird-status"},
                    {"path": "no id"},
                ],
            }
        ),
        encoding="utf-8",
    )
    m = Manifest.load(mdir)
    assert [r.msg_id for r in m.records] == [5, 6]
    assert m.get(5).status is EntryStatus.DONE
    assert m.get(6).status is EntryStatus.PENDING
    m.save()
    raw = json.loads(m.path.read_text(encoding="utf-8"))
    assert raw["future_top_level"] == {"a": 1}  # preserved
    assert "future_field" not in raw["records"][0]


def test_corrupt_manifest_is_backed_up(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    mdir = meta_dir(tmp_path / "c")
    (mdir / "manifest.json").write_text("{not json", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="tgdl.store.manifest"):
        m = Manifest.load(mdir)
    assert len(m) == 0
    backups = list(mdir.glob("manifest.corrupt-*.json"))
    assert len(backups) == 1 and backups[0].read_text(encoding="utf-8") == "{not json"


def test_atomic_save_keeps_old_file_on_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cdir = tmp_path / "c"
    mdir = meta_dir(cdir)
    m = Manifest(mdir)
    m.record(make_entries(cdir)[0], strategy="s1")
    m.save()
    before = m.path.read_bytes()

    def boom(src: object, dst: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(layout.os, "replace", boom)
    m.strategy = "s2"
    with pytest.raises(OSError, match="disk full"):
        m.save()
    assert m.path.read_bytes() == before
    assert [p.name for p in mdir.iterdir() if p.name.endswith(".tmp")] == []


def test_record_dict_round_trip() -> None:
    r = ManifestRecord(
        msg_id=1, path="a/b", unique_id="u", size=3, status=EntryStatus.PARTIAL, strategy="s", updated_at="t"
    )
    assert ManifestRecord.from_dict(r.to_dict()) == r
    assert r.to_dict()["status"] == "partial"


@pytest.mark.parametrize(
    "content",
    [
        "[" * 100_000,  # too deep to parse
        b"\xff\xfe\x00not text",
        '{"version": 1, "records": 5}',
        '{"version": 1, "records": {"a": 1}}',
    ],
)
def test_a_manifest_that_cannot_be_read_is_backed_up(tmp_path: Path, content: str | bytes) -> None:
    mdir = meta_dir(tmp_path / "c")
    data = content if isinstance(content, bytes) else content.encode()
    (mdir / "manifest.json").write_bytes(data)
    assert len(Manifest.load(mdir)) == 0
    backups = list(mdir.glob("manifest.corrupt-*.json"))
    assert len(backups) == 1 and backups[0].read_bytes() == data


def test_records_with_absurd_values_are_skipped(tmp_path: Path) -> None:
    """One bad record does not take the others with it (1e400 reads as infinity)."""
    mdir = meta_dir(tmp_path / "c")
    (mdir / "manifest.json").write_text(
        '{"version": 1, "strategy": "s", "records": ['
        '{"msg_id": 1e400, "path": "a.mp4"}, {"msg_id": NaN, "path": "b.mp4"},'
        '{"msg_id": 3, "path": "c.mp4", "size": 1e400}, {"msg_id": 4, "path": "d.mp4", "size": Infinity},'
        '{"msg_id": [5], "path": "e.mp4"}, {"msg_id": 6, "path": "f.mp4", "size": 7, "status": "done"}]}',
        encoding="utf-8",
    )
    m = Manifest.load(mdir)
    assert [r.msg_id for r in m.records] == [6] and m.strategy == "s"
    assert not list(mdir.glob("manifest.corrupt-*.json"))
