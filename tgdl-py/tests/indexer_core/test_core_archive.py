from __future__ import annotations

from dataclasses import dataclass

import pytest

from factories import doc, video
from tgdl.indexer.archive import (
    ARCHIVE_EXTS,
    group_archive_entries,
    is_archive_message,
    is_archive_name,
    is_split_part,
    real_ext,
    split_group_key,
    split_part_seq,
    split_suffix,
)
from tgdl.models import Message


@pytest.mark.parametrize(
    ("name", "ext"),
    [
        ("Album.7z.001", "7z"),
        ("Album.ZIP.002", "zip"),
        ("Projetos.part1.rar", "rar"),
        ("Projetos.part12.7z", "7z"),
        ("backup.r00", "rar"),
        ("backup.R123", "rar"),
        ("fontes.z01", "zip"),
        ("dataset.tar.gz", "gz"),
        ("Faixa 01.MP4", "mp4"),
        ("movie.mp4.001", "mp4"),
        ("README", None),
        ("", None),
        (None, None),
    ],
)
def test_real_ext(name: str | None, ext: str | None) -> None:
    assert real_ext(name) == ext


def test_is_archive_name() -> None:
    assert is_archive_name("Album.7z.001")
    assert is_archive_name("x.part2.rar")
    assert is_archive_name("x.r05")
    assert is_archive_name("disk.iso")
    assert not is_archive_name("movie.mp4.001")
    assert not is_archive_name("slides.pdf")
    assert not is_archive_name(None)
    assert {"zip", "rar", "7z", "tar", "gz", "iso", "apk"} <= ARCHIVE_EXTS


def test_is_archive_message() -> None:
    assert is_archive_message(doc("fontes.z01"))
    assert not is_archive_message(doc("slides.pdf"))
    assert not is_archive_message(video("x"))


def test_is_split_part() -> None:
    for name in ("a.7z.001", "a.part1.rar", "a.part3.zip", "a.r00", "a.z12", "a.mp4.002"):
        assert is_split_part(name), name
    for name in ("a.rar", "a.zip", "a.7z", "a.pdf", "", None):
        assert not is_split_part(name), name


@pytest.mark.parametrize(
    ("name", "key"),
    [
        ("Album Completo.7z.003", "album completo.7z"),
        ("Projetos.part2.RAR", "Projetos.rar"),
        ("Backup.r01", "Backup.rar"),
        ("Fontes.Z01", "Fontes.zip"),
        ("backup.rar", None),  # first volume of an old-style set is not grouped (Node)
        ("x.pdf", None),
    ],
)
def test_split_group_key(name: str, key: str | None) -> None:
    assert split_group_key(name) == key


@pytest.mark.parametrize(
    ("name", "seq"),
    [
        ("a.7z.001", 1),
        ("a.7z.010", 10),
        ("a.part3.rar", 3),
        ("a.part3.7z", 0),  # Node only reads ".partN.<letters>"
        ("a.r00", 0),
        ("a.r07", 7),
        ("a.z02", 2),
        ("a.rar", 0),
    ],
)
def test_split_part_seq(name: str, seq: int) -> None:
    assert split_part_seq(name) == seq


def test_split_suffix() -> None:
    assert split_suffix("Album.7z.001") == ".7z.001"
    assert split_suffix("Projetos.Part1.RAR") == ".Part1.RAR"
    assert split_suffix("backup.r00") == ".r00"
    assert split_suffix("backup.rar") == ""
    assert split_suffix(None) == ""


@dataclass
class _Item:
    msg: Message


def test_group_archive_entries() -> None:
    names = [
        "Album.7z.003",
        "Album.7z.001",
        "faixa.mp4",
        "Projetos.part2.rar",
        "backup.rar",
        "Album.7z.002",
        "Projetos.part1.rar",
        "backup.r01",
        "backup.r00",
        "slides.pdf",
    ]
    items = [_Item(doc(n)) for n in names]
    grouping = group_archive_entries(items)

    assert [i.msg.file_name for i in grouping.non_archive] == ["faixa.mp4", "slides.pdf"]
    assert [i.msg.file_name for i in grouping.singles] == ["backup.rar"]
    assert list(grouping.groups) == ["album.7z", "Projetos.rar", "backup.rar"]
    album = grouping.groups["album.7z"]
    assert album.base_ext == "7z"
    assert [i.msg.file_name for i in album.parts] == ["Album.7z.001", "Album.7z.002", "Album.7z.003"]
    assert [i.msg.file_name for i in grouping.groups["Projetos.rar"].parts] == [
        "Projetos.part1.rar",
        "Projetos.part2.rar",
    ]
    assert [i.msg.file_name for i in grouping.groups["backup.rar"].parts] == ["backup.r00", "backup.r01"]
