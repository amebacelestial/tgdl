from __future__ import annotations

from factories import info, photo, text, video
from tgdl.indexer.enrich import ENRICHERS, enrich, propagate_album_captions
from tgdl.models import TextEntity


def test_caption_on_first_item_is_propagated() -> None:
    a = video("Episódio 1 - Intro", album_id=7)
    b = video("", album_id=7)
    c = photo("", album_id=7)
    out = enrich([a, b, c], info())
    assert [m.text for m in out] == ["Episódio 1 - Intro"] * 3


def test_caption_on_second_item_fills_first_and_third() -> None:
    a = video("", album_id=7)
    b = video("Season 2 #F001", album_id=7, entities=(TextEntity(9, 5, "hashtag"),))
    c = video("", album_id=7)
    out = enrich([a, b, c], info())
    assert [m.text for m in out] == ["Season 2 #F001"] * 3
    assert out[0].entities == b.entities  # entities travel with the text they describe
    assert out[1] is b


def test_never_overwrites_and_keeps_order_and_input() -> None:
    before = text("intro post")
    a = video("Caption A", album_id=1)
    b = video("Own caption", album_id=1)  # individually captioned: albums with 2 captions are ambiguous
    c = video("", album_id=1)
    loose = video("")  # not in an album
    other = video("", album_id=2)  # album without any caption
    messages = [before, a, b, c, loose, other]
    out = enrich(messages, info())
    assert out is not messages
    assert [m.id for m in out] == [m.id for m in messages]
    assert [m.text for m in out] == ["intro post", "Caption A", "Own caption", "", "", ""]
    assert messages[3].text == ""  # input untouched (Message is frozen; a new list is returned)


def test_same_caption_on_several_members_is_not_ambiguous() -> None:
    a = video("Episode 3", album_id=5)
    b = video("Episode 3 ", album_id=5)
    c = video("   ", album_id=5)  # whitespace-only counts as empty
    out = propagate_album_captions([a, b, c], info())
    assert out[2].text == "Episode 3"


def test_albums_do_not_mix() -> None:
    a1 = video("First album", album_id=1)
    b1 = video("Second album", album_id=2)
    a2 = video("", album_id=1)
    b2 = video("", album_id=2)
    out = enrich([a1, b1, a2, b2], info())
    assert [m.text for m in out] == ["First album", "Second album", "First album", "Second album"]


def test_no_albums_returns_equal_copy() -> None:
    messages = [text("hello"), video("x")]
    out = enrich(messages, info())
    assert out == messages and out is not messages
    assert enrich([], info()) == []


def test_enrichers_registry() -> None:
    assert propagate_album_captions in ENRICHERS
