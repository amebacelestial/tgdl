from __future__ import annotations

import pytest
from meta_helpers import ctx, media_msg

from factories import audio, channel, doc, info, photo, text, video
from tgdl.indexer.strategies.by_type import STRATEGY, is_archive
from tgdl.models import Media, MediaKind


def test_folders_per_type() -> None:
    v1, v2 = video("Episódio 1"), video("Episódio 2")
    p = photo("cover")
    pdf = doc("slides.pdf", "Slides")
    z = doc("photos.zip")
    split = doc("photos.7z.001")
    a = audio("podcast")
    voice = media_msg(MediaKind.VOICE, "ogg")
    sticker = media_msg(MediaKind.STICKER, "webp")
    note = media_msg(MediaKind.VIDEO_NOTE, "mp4")
    msgs = channel(text("welcome"), v1, v2, p, pdf, z, split, a, voice, sticker, note)

    result = STRATEGY.analyze(msgs, info())
    assert result is not None
    folders = {m.id: result.contexts[m.id].folders for m in msgs if m.media}
    assert folders == {
        v1.id: ("Videos",),
        v2.id: ("Videos",),
        note.id: ("Videos",),
        p.id: ("Photos",),
        pdf.id: ("Documents",),
        z.id: ("Archives",),
        split.id: ("Archives",),
        a.id: ("Audio",),
        voice.id: ("Other",),
        sticker.id: ("Other",),
    }
    assert ctx(result, v1).caption == "Episódio 1"
    assert result.stats["sections"] == 6
    assert 0 < result.score <= STRATEGY.prior
    assert result.notes and "Videos 3" in result.notes[0]


def test_pure_video_channel_does_not_apply() -> None:
    assert STRATEGY.analyze(channel(video("a"), video("b"), text("x")), info()) is None
    assert STRATEGY.analyze([], info()) is None


@pytest.mark.parametrize(
    ("file_name", "ext", "expected"),
    [
        ("photos.zip", "zip", True),
        ("photos.RAR", "rar", True),
        ("backup.tar.gz", "gz", True),
        ("photos.7z.001", "001", True),
        ("photos.zip.002", "002", True),
        ("photos.part1.rar", "rar", True),
        ("photos.part02.rar", "rar", True),
        ("photos.r00", "r00", True),
        ("photos.z01", "z01", True),
        ("movie.mkv.001", "001", False),
        ("notes.pdf", "pdf", False),
        ("README", "zip", True),  # no extension in the name: fall back to Media.ext
        (None, "7z", True),
        (None, "pdf", False),
    ],
)
def test_is_archive(file_name: str | None, ext: str, expected: bool) -> None:
    media = Media(kind=MediaKind.DOCUMENT, file_id=1, unique_id="u", size=1, ext=ext, file_name=file_name)
    assert is_archive(media) is expected
