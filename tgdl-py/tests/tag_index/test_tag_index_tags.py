from __future__ import annotations

from tag_helpers import hashtag_entities, ttext, tvideo, utf16_len

from factories import text, video
from tgdl.indexer.tags import (
    collect_hashtags,
    compare_indexes,
    entity_hashtags,
    local_tag_index,
    normalize_index,
    normalize_tag,
    own_caption,
    raw_hashtags,
)
from tgdl.models import TextEntity


def test_normalize_tag() -> None:
    assert normalize_tag("#F001") == "f001"
    assert normalize_tag("F001") == "f001"
    assert normalize_tag("#Decoração") == "decoração"
    assert normalize_tag("  #Show_Ao_Vivo, ") == "show_ao_vivo"
    assert normalize_tag("#tag@canal") == "tag"
    assert normalize_tag("#ÓPERA") == "ópera"
    assert normalize_tag("#") == ""


def test_entity_slicing_is_utf16_correct_with_emoji_and_accents() -> None:
    body = "🎬🔥 Faixa 1 #F001 — seleção de #Música 👇 #show_ao_vivo"
    entities = hashtag_entities(body)
    assert [e.length for e in entities] == [5, 7, 13]
    # Two astral emoji before the first tag: UTF-16 offsets differ from str indexes.
    first = entities[0]
    assert body[first.offset : first.offset + first.length] != "#F001"
    msg = video(body, entities=entities)
    assert raw_hashtags(msg) == ["F001", "Música", "show_ao_vivo"]
    assert entity_hashtags(msg) == ["f001", "música", "show_ao_vivo"]


def test_entities_decide_when_present() -> None:
    body = "#F001 negrito #F002"
    # Telegram parsed the message and found only a bold span: no hashtags at all.
    bold_only = text(body, entities=[TextEntity(offset=6, length=7, type="bold")])
    assert entity_hashtags(bold_only) == []
    # Only the tagged span counts, even if the text holds more '#' words.
    one = text(body, entities=[TextEntity(offset=14, length=5, type="hashtag")])
    assert entity_hashtags(one) == ["f002"]


def test_entity_with_code_point_offsets_is_tolerated() -> None:
    body = "📚 #Música1 intro"
    msg = text(body, entities=[TextEntity(offset=2, length=8, type="hashtag")])  # code points, not UTF-16
    assert entity_hashtags(msg) == ["música1"]


def test_regex_fallback_follows_telegram_rules() -> None:
    body = (
        "Faixa #1 de 2024 #F001 #show_ao_vivo #ab#cd x#colado https://site.com/p/#frag "
        "#Decoração ##duplo #F001 #2024"
    )
    msg = text(body)  # no entities at all -> regex fallback
    assert raw_hashtags(msg) == ["F001", "show_ao_vivo", "Decoração", "duplo"]
    assert entity_hashtags(msg) == ["f001", "show_ao_vivo", "decoração", "duplo"]
    assert entity_hashtags(text("")) == []


def test_collect_hashtags_by_first_appearance() -> None:
    msgs = [ttext("#B02 #a"), tvideo("#A #c"), ttext("nothing"), tvideo("#C #B02 #d")]
    assert collect_hashtags(msgs) == ["b02", "a", "c", "d"]


def test_local_tag_index() -> None:
    a, b, c = ttext("#F001 #F002"), tvideo("#F001 Faixa"), tvideo("#f002")
    assert local_tag_index([a, b, c]) == {"f001": (a.id, b.id), "f002": (a.id, c.id)}


def test_normalize_index_merges_keys() -> None:
    assert normalize_index({"#F001": [3, 1], "f001": [2], "x": []}) == {"f001": (1, 2, 3), "x": ()}


def test_compare_indexes() -> None:
    server = {"f001": (1, 2, 3), "f002": (4,), "x": (9,), "empty": ()}
    local = {"F001": (1, 2), "f002": (4, 5), "y": (7,)}
    diff = compare_indexes(server, local)
    assert diff.server_only_tags == ("x",)
    assert diff.local_only_tags == ("y",)
    assert dict(diff.server_extra) == {"f001": (3,)}
    assert dict(diff.local_extra) == {"f002": (5,)}
    assert diff.common_tags == 2
    assert diff.tags_disagreeing == 2
    assert not diff.identical
    assert diff.summary() == (
        "1 tag(s) only on the server; 1 tag(s) only in entities; "
        "2 tag(s) differ (+1 message(s) only on the server, 1 only in entities)"
    )
    same = compare_indexes({"a": (1,)}, {"A": [1]})
    assert same.identical
    assert same.summary() == "server and entities agree on 1 tag(s)"


def test_own_caption() -> None:
    assert own_caption("#F012") is None
    assert own_caption("#show_ao_vivo\nPraias e ilhas") == "Praias e ilhas"
    assert own_caption("🎬 Praia do Farol #F001") == "Praia do Farol"
    assert own_caption("https://t.me/x/1\nParte 2 #Decoração") == "Parte 2"


def test_utf16_helper() -> None:
    assert utf16_len("🎬a") == 3
