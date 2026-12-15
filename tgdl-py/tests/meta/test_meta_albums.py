from __future__ import annotations

from meta_helpers import ctx, ts

from factories import channel, doc, info, photo, text, video
from tgdl.indexer.strategies.albums import STRATEGY, album_name


def test_each_album_is_a_folder() -> None:
    a1 = video("Episódio 1 - Praias #F001\nmore details", album_id=10)
    a2 = video("", album_id=10)
    b1 = doc("letras.pdf", "", album_id=20)
    b2 = doc("letras2.pdf", "Músicas", album_id=20)  # caption on the second item
    loose = video("Loose video")
    msgs = channel(text("Gallery"), a1, a2, b1, b2, loose)

    result = STRATEGY.analyze(msgs, info())
    assert result is not None
    assert ctx(result, a1).folders == ("Episódio 1 - Praias",)
    assert ctx(result, a2).folders == ("Episódio 1 - Praias",)
    assert ctx(result, b1).folders == ("Músicas",)
    assert ctx(result, b2).folders == ("Músicas",)
    assert ctx(result, loose).folders == ()
    assert ctx(result, loose).caption == "Loose video"
    assert result.stats["albums"] == 2
    assert result.stats["coverage"] == 0.8


def test_fallback_and_duplicate_names() -> None:
    day = ts("2024-03-05T23:30")
    p1, p2 = photo("", album_id=1, date=day), photo("", album_id=1, date=day)
    q1, q2 = photo("", album_id=2, date=day), photo("", album_id=2, date=day)
    result = STRATEGY.analyze(channel(p1, p2, q1, q2), info())
    assert result is not None
    assert ctx(result, p1).folders == ("Album 2024-03-05",)
    assert ctx(result, q2).folders == ("Album 2024-03-05 (2)",)
    assert result.stats["sections"] == 2


def test_album_name_skips_tag_only_first_line() -> None:
    assert album_name([photo("#viagens #ao_vivo\nRoteiros"), photo("")]) == "Roteiros"


def test_low_coverage_does_not_apply() -> None:
    msgs = channel(
        photo("a", album_id=1),
        photo("", album_id=1),
        photo("b", album_id=2),
        photo("", album_id=2),
        *(video(f"v{i}") for i in range(7)),
    )
    assert STRATEGY.analyze(msgs, info()) is None  # 4 of 11 media in albums


def test_single_album_or_single_member_does_not_apply() -> None:
    assert STRATEGY.analyze(channel(photo("a", album_id=1), photo("", album_id=1)), info()) is None
    # album ids whose other members are missing do not count as albums
    assert STRATEGY.analyze(channel(photo("a", album_id=1), photo("b", album_id=2)), info()) is None
    assert STRATEGY.analyze([], info()) is None
