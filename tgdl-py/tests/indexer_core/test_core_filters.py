from __future__ import annotations

from dataclasses import replace

import pytest

from factories import audio, doc, photo, text, video
from tgdl.indexer.filters import CATEGORIES, MediaFilter
from tgdl.models import Media, MediaKind, Message


def _kind(kind: MediaKind, ext: str, file_name: str | None = None) -> Message:
    base = video("x")
    assert base.media is not None
    return replace(base, media=replace(base.media, kind=kind, ext=ext, file_name=file_name))


def _no_name_zip() -> Message:
    m = doc("x.zip")
    assert m.media is not None
    return replace(m, media=Media(kind=MediaKind.DOCUMENT, file_id=1, unique_id="u", size=1, ext="zip"))


SAMPLES: dict[str, Message] = {
    "photo": photo(),
    "video": video("a"),
    "video_note": _kind(MediaKind.VIDEO_NOTE, "mp4"),
    "audio": audio("a", file_name="a.mp3"),
    "voice": _kind(MediaKind.VOICE, "ogg"),
    "sticker": _kind(MediaKind.STICKER, "webp"),
    "animation": _kind(MediaKind.ANIMATION, "mp4", "loop.mp4"),
    "pdf": doc("slides.pdf"),
    "txt": doc("notes.txt"),
    "zip": doc("fontes.zip"),
    "split7z": doc("Album.7z.001"),
    "r00": doc("backup.r00"),
    "part2": doc("Projetos.part2.rar"),
    "zip_no_name": _no_name_zip(),
    "mp4_split": doc("movie.mp4.001"),
}


def accepted(f: MediaFilter) -> set[str]:
    return {name for name, msg in SAMPLES.items() if f.accepts(msg)}


def test_all_accepts_every_media_but_no_text() -> None:
    f = MediaFilter.all()
    assert accepted(f) == set(SAMPLES)
    assert not f.accepts(text("hello"))


@pytest.mark.parametrize(
    ("category", "expected"),
    [
        ("image", {"photo"}),
        ("video", {"video", "video_note"}),
        ("audio", {"audio"}),
        ("pdf", {"pdf"}),
        ("archive", {"zip", "split7z", "r00", "part2", "zip_no_name"}),
        ("document", {"pdf", "txt", "zip", "split7z", "r00", "part2", "zip_no_name", "mp4_split"}),
        ("other", {"voice", "sticker", "animation"}),
    ],
)
def test_categories(category: str, expected: set[str]) -> None:
    assert accepted(MediaFilter.from_choices([category])) == expected


def test_extra_extensions_match_media_or_real_extension() -> None:
    f = MediaFilter.from_choices([], [" .TXT ", "7z"])
    assert f.extensions == frozenset({"txt", "7z"})
    assert accepted(f) == {"txt", "split7z"}


def test_combined_choices() -> None:
    assert accepted(MediaFilter.from_choices(["video", "pdf"], ["webp"])) == {
        "video",
        "video_note",
        "pdf",
        "sticker",
    }


def test_from_choices_all_and_validation() -> None:
    assert MediaFilter.from_choices(["video", "All"]) == MediaFilter.all()
    assert MediaFilter.all().is_all
    with pytest.raises(ValueError):
        MediaFilter.from_choices(["movies"])
    assert set(CATEGORIES) == {"image", "video", "audio", "pdf", "archive", "document", "other"}
