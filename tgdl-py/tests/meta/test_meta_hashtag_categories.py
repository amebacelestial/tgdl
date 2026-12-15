from __future__ import annotations

from meta_helpers import ctx, folders_by_caption

from factories import channel, doc, info, text, video
from tgdl.indexer.strategies.hashtag_categories import STRATEGY, most_specific, prettify_tag, word_tags


def test_caption_hashtags_become_folders() -> None:
    msgs = channel(
        video("#viagens #show_ao_vivo\nPraias e ilhas"),
        video("Mirantes #viagens"),
        video("#receitas Bolos"),
        doc("x.pdf", "#Receitas sobremesas"),
        video("no tags here"),
    )
    result = STRATEGY.analyze(msgs, info())
    assert result is not None
    assert folders_by_caption(result, msgs) == {
        "#viagens #show_ao_vivo\nPraias e ilhas": ("viagens",),  # show_ao_vivo is used once: not a category
        "Mirantes #viagens": ("viagens",),
        "#receitas Bolos": ("receitas",),
        "#Receitas sobremesas": ("receitas",),  # case-insensitive; first spelling names the folder
        "no tags here": (),
    }
    assert ctx(result, msgs[0]).caption == "Praias e ilhas"
    assert result.stats["categories"] == 2


def test_tags_inherited_from_preceding_text_post() -> None:
    msgs = channel(
        text("#show_ao_vivo\nRecordings of the live shows"),
        video("Live 1"),
        video("Live 2"),
        text("Just a reminder"),  # text without tags keeps the current category
        video("Live 3"),
        text("#roteiros"),
        doc("lista1.pdf"),
        video("#bonus Extra"),  # own caption wins over the inherited one
        text("#bonus more"),
    )
    result = STRATEGY.analyze(msgs, info())
    assert result is not None
    assert folders_by_caption(result, msgs) == {
        "Live 1": ("show ao vivo",),
        "Live 2": ("show ao vivo",),
        "Live 3": ("show ao vivo",),
        "": ("roteiros",),
        "#bonus Extra": ("bonus",),
    }
    assert "1 media tagged in their caption, 4 by a preceding text post" in result.notes


def test_most_specific_tag_wins() -> None:
    msgs = channel(
        video("#canal #viagens a"),
        video("#canal #viagens b"),
        video("#canal #receitas c"),
        video("#canal #receitas d"),
        video("#canal e"),
    )
    result = STRATEGY.analyze(msgs, info())
    assert result is not None
    assert [ctx(result, m).folders for m in msgs] == [
        ("viagens",),
        ("viagens",),
        ("receitas",),
        ("receitas",),
        ("canal",),
    ]


def test_file_tags_and_non_tags_are_ignored() -> None:
    assert word_tags("#F001 #Doc12 #album3 #2024 #a #ok_go C# https://x.com/page#intro /#x &#123;") == [
        "ok_go"
    ]
    assert word_tags("#decoração #Decoração") == ["decoração"]
    assert word_tags(None) == []


def test_file_tags_only_channel_does_not_apply() -> None:
    msgs = channel(text("= Season #F001 #F002"), video("Episódio 1 #F001"), video("Episódio 2 #F002"))
    assert STRATEGY.analyze(msgs, info()) is None


def test_thresholds() -> None:
    few = channel(video("#viagens a"), video("#doces b"), *(video(f"v{i}") for i in range(6)))  # 25% tagged
    assert STRATEGY.analyze(few, info()) is None
    one = channel(video("#viagens a"), video("#viagens b"), video("c"))  # one category
    assert STRATEGY.analyze(one, info()) is None
    assert STRATEGY.analyze(channel(text("#viagens #receitas")), info()) is None  # no media


def test_helpers() -> None:
    assert prettify_tag("show_ao_vivo") == "show ao vivo"
    assert prettify_tag("__live__show") == "live show"
    counts = {"a": 3, "b": 1, "c": 2, "d": 2}
    assert most_specific(["a", "b", "c"], counts) == "c"  # b is a one-off label
    assert most_specific(["a", "d", "c"], counts) == "d"  # tie -> first
    assert most_specific(["b"], counts) == "b"
