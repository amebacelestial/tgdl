from __future__ import annotations

from meta_helpers import ctx, ts

from factories import channel, doc, info, text, video
from tgdl.indexer.strategies.by_date import STRATEGY, month_folders


def test_year_month_folders() -> None:
    a = video("Jan", date=ts("2023-01-10T12:00"))
    b = video("Jan 2", date=ts("2023-01-20T12:00"))
    c = doc("x.pdf", "Mar", date=ts("2023-03-02T08:00"))
    d = video("Next year", date=ts("2024-02-01T08:00"))
    msgs = channel(text("hi", date=ts("2022-12-01T00:00")), a, b, c, d)
    result = STRATEGY.analyze(msgs, info())
    assert result is not None
    assert ctx(result, a).folders == ("2023", "2023-01")
    assert ctx(result, b).folders == ("2023", "2023-01")
    assert ctx(result, c).folders == ("2023", "2023-03")
    assert ctx(result, d).folders == ("2024", "2024-02")
    assert ctx(result, d).caption == "Next year"
    assert result.stats["months"] == 3
    assert "2023-01 to 2024-02" in result.notes[0]


def test_month_boundaries_use_utc() -> None:
    # Ahead of UTC this is already March; behind UTC the second one is still February.
    assert month_folders(ts("2024-02-29T23:59:59")) == ("2024", "2024-02")
    assert month_folders(ts("2024-03-01T00:00:01")) == ("2024", "2024-03")
    assert month_folders(0) == ()


def test_single_month_does_not_apply() -> None:
    msgs = channel(
        video("a", date=ts("2024-05-01T00:00")),
        video("b", date=ts("2024-05-31T23:00")),
        text("other month", date=ts("2024-07-01T00:00")),  # text-only messages do not count
    )
    assert STRATEGY.analyze(msgs, info()) is None


def test_undated_media_left_unplaced() -> None:
    a = video("a", date=ts("2024-05-01T00:00"))
    b = video("b", date=ts("2024-06-01T00:00"))
    undated = video("c", date=0)
    result = STRATEGY.analyze(channel(a, b, undated), info())
    assert result is not None
    assert ctx(result, undated).folders == ()
    assert any("without a date" in n for n in result.notes)
