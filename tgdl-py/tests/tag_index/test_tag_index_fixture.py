from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from tag_helpers import folders_of

from tgdl.indexer.strategies.tag_index import STRATEGY
from tgdl.indexer.tags import collect_hashtags, compare_indexes, local_tag_index
from tgdl.models import load_channel

SECTION_1 = "01 Cidades históricas e vilarejos litorâneos"
SECTION_2 = "02 Estações de montanha"


def test_series_fixture_with_server_index(fixtures_dir: Path) -> None:
    info, msgs = load_channel(fixtures_dir / "tag_series.json")
    assert info.tag_index  # persisted server index survives the dump format
    assert collect_hashtags(msgs) == [
        "doc001",
        "f001",
        "f002",
        "f003",
        "f004",
        "f005",
        "f006",
        "f007",
        "f008",
        "f009",
    ]

    diff = compare_indexes(info.tag_index, local_tag_index(msgs))
    assert diff.tags_disagreeing == 1 and diff.server_extra_ids == 1

    result = STRATEGY.analyze(msgs, info)
    assert result is not None
    assert folders_of(result, msgs) == {
        "#Doc001": ("Arquivos",),
        "🎬 Aula 01 - Praia do Farol #F001": (SECTION_1,),
        "#F002 Resumo em PDF": (SECTION_1,),
        "#F003\nRua das Flores": (SECTION_1, "Roteiros"),
        "Ponte Velha #F004": (SECTION_1, "Roteiros"),
        "Episódio 05 - Estação do vale": (SECTION_2,),  # placed by the server answer for #F005
        "Estação de inverno #F006": (SECTION_2,),
        "#F007": (SECTION_2, "Excursões"),
        "Passeios da lista 1 #F007": (SECTION_2, "Excursões"),
        "Encerramento": (),
    }
    assert len(result.excluded_ids) == 2
    assert result.stats["tag_source"] == "server"

    offline = STRATEGY.analyze(msgs, replace(info, tag_index={}))
    assert offline is not None
    assert offline.stats["tag_source"] == "local"
    assert offline.score < result.score  # the stale caption leaves one more file unplaced
