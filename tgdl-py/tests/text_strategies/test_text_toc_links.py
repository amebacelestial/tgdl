"""Tests for the `toc_links` strategy."""

from __future__ import annotations

from textstrat_util import CHAT_ID, by_folder, link, rich, sid, url_entities

from factories import doc, info, photo, text, video
from tgdl.indexer.strategies.toc_links import STRATEGY
from tgdl.models import LinkButton, Message


def _series_posts(start: int) -> tuple[list[Message], dict[str, int]]:
    """Two seasons, five episodes; returns posts and server ids of each episode's first post."""
    posts: list[Message] = []
    first: dict[str, int] = {}
    n = start
    for episode, files in (("e1", 2), ("e2", 3), ("e3", 2), ("e4", 2), ("e5", 3)):
        first[episode] = n
        posts.append(video(f"Episódio {episode[1]} - parte 1", id=sid(n)))
        n += 1
        for k in range(files - 1):
            posts.append(doc(f"extras_{episode}_{k}.pdf", id=sid(n)))
            n += 1
    return posts, first


def test_toc_with_text_url_entities_and_parent_lines() -> None:
    posts, first = _series_posts(start=10)
    body, ents = rich(
        "📚📚 ÍNDICE DA SÉRIE 📚📚\n\n🧠 TEMPORADA 1 – Origens\n",
        "👉 ", ("Episódio 1 - Chegada", link(first["e1"])), "\n",
        "👉 ", ("Episódio 2 - Vizinhos", link(first["e2"])), "\n",
        "🧠 TEMPORADA 2 – Viagem\n",
        "👉 ", ("Episódio 3 - Partida", link(first["e3"])), "\n",
        "👉 ", ("Episódio 4 - Estrada", link(first["e4"])), "\n",
        "👉 ", ("Episódio 5 - Retorno", link(first["e5"])),
    )  # fmt: skip
    toc = text(body, entities=ents, id=sid(5))
    msgs = [toc, *posts]
    res = STRATEGY.analyze(msgs, info(pinned_ids=frozenset({toc.id})))
    assert res is not None
    assert res.excluded_ids == frozenset({toc.id})
    assert by_folder(res) == {
        ("TEMPORADA 1 – Origens", "Episódio 1 - Chegada"): 2,
        ("TEMPORADA 1 – Origens", "Episódio 2 - Vizinhos"): 3,
        ("TEMPORADA 2 – Viagem", "Episódio 3 - Partida"): 2,
        ("TEMPORADA 2 – Viagem", "Episódio 4 - Estrada"): 2,
        ("TEMPORADA 2 – Viagem", "Episódio 5 - Retorno"): 3,
    }
    assert res.score >= 0.9
    assert any("TOC found in message" in n and "5 links" in n and "pinned" in n for n in res.notes)
    assert res.contexts[posts[0].id].seq_hint == 1  # "Episódio 1 - parte 1"
    assert res.toc is not None and [c.title for c in res.toc.children] == [
        "TEMPORADA 1 – Origens",
        "TEMPORADA 2 – Viagem",
    ]
    assert res.toc.children[0].children[0].msg_id == sid(first["e1"])


def test_utf16_offsets_with_emoji_before_link() -> None:
    """Astral-plane emoji count as two UTF-16 units: titles must not shift by one char."""
    posts, first = _series_posts(start=40)
    body, ents = rich(
        "🔥🔥🔥 ", ("Episódio 1", link(first["e1"])), " ✅\n",
        "🎬🎬 ", ("Episódio 2", link(first["e2"])), "\n",
        "🎬 ", ("Episódio 3", link(first["e3"])), " | ", ("Episódio 4", link(first["e4"])), "\n",
        "💡💡💡💡 ", ("Episódio 5", link(first["e5"])),
    )  # fmt: skip
    res = STRATEGY.analyze([text(body, entities=ents, id=sid(30)), *posts], info())
    assert res is not None
    assert sorted({ctx.folders for ctx in res.contexts.values()}) == [
        ("Episódio 1",),
        ("Episódio 2",),
        ("Episódio 3",),
        ("Episódio 4",),
        ("Episódio 5",),
    ]


def test_raw_urls_server_id_mapping_and_alternating_lines() -> None:
    posts, first = _series_posts(start=100)
    body = (
        "Conteúdo:\n"
        f"Episódio 1 - Intro: {link(first['e1'])}\n"
        "Episódio 2 - Vizinhos\n"
        f"{link(first['e2'])}\n"
        "Episódio 3 - Mudança\n"
        f"{link(first['e3'])}\n"
        f"Episódio 4 - Estrada → {link(first['e4'])}\n"
        f"Episódio 5 - Final {link(first['e5'])}?single"
    )
    toc = text(body, entities=url_entities(body), id=sid(99))
    res = STRATEGY.analyze([toc, *posts], info())
    assert res is not None
    names = sorted({ctx.folders for ctx in res.contexts.values()})
    assert names == [
        ("Episódio 1 - Intro",),
        ("Episódio 2 - Vizinhos",),
        ("Episódio 3 - Mudança",),
        ("Episódio 4 - Estrada",),
        ("Episódio 5 - Final",),
    ]
    # The section of episode 2 starts exactly at TDLib id server_id << 20.
    a2 = [m for m in posts if m.id >= sid(first["e2"]) and m.id < sid(first["e3"])]
    assert all(res.contexts[m.id].folders == ("Episódio 2 - Vizinhos",) for m in a2)


def test_identity_ids_are_supported() -> None:
    """Dumps whose message ids are plain server ids still resolve."""
    msgs: list[Message] = [video(f"v{i}", id=i) for i in range(10, 20)]
    body = "\n".join(f"Parte {k}: {link(i)}" for k, i in enumerate((10, 13, 16), 1))
    res = STRATEGY.analyze([text(body, id=5), *msgs], info())
    assert res is not None
    assert by_folder(res) == {("Parte 1",): 3, ("Parte 2",): 3, ("Parte 3",): 4}


def test_username_links_need_channel_username() -> None:
    posts, first = _series_posts(start=200)
    body = "\n".join(
        f"Episódio {k} https://t.me/DiarioDeViagem/{first[k]}" for k in ("e1", "e2", "e3", "e4", "e5")
    )
    msgs = [text(body, id=sid(199)), *posts]
    assert STRATEGY.analyze(msgs, info(usernames=("diariodeviagem",))) is not None
    assert STRATEGY.analyze(msgs, info(usernames=("otherchannel",))) is None
    assert STRATEGY.analyze(msgs, info()) is not None  # unknown usernames: targets exist -> accepted


def test_links_to_another_channel_are_ignored() -> None:
    posts, first = _series_posts(start=300)
    body = "\n".join(
        f"Episódio {k} {link(first[k], internal='999999')}" for k in ("e1", "e2", "e3", "e4", "e5")
    )
    assert STRATEGY.analyze([text(body, id=sid(299)), *posts], info()) is None


def test_button_toc_and_multi_message_merge() -> None:
    posts, first = _series_posts(start=400)
    part1 = text(
        "TEMPORADA 1",
        id=sid(390),
        buttons=(
            LinkButton("Episódio 1 - Intro", link(first["e1"])),
            LinkButton("Episódio 2 - Vizinhos", link(first["e2"])),
            LinkButton("Episódio 3 - Mudança", link(first["e3"])),
        ),
    )
    part2 = text(
        f"TEMPORADA 2\nEpisódio 4 - Estrada {link(first['e4'])}\nEpisódio 5 - Final {link(first['e5'])}",
        id=sid(391),
    )
    res = STRATEGY.analyze([part1, part2, *posts], info(chat_id=CHAT_ID))
    assert res is not None
    assert res.excluded_ids == frozenset({part1.id, part2.id})
    assert set(by_folder(res)) == {
        ("TEMPORADA 1", "Episódio 1 - Intro"),
        ("TEMPORADA 1", "Episódio 2 - Vizinhos"),
        ("TEMPORADA 1", "Episódio 3 - Mudança"),
        ("TEMPORADA 2", "Episódio 4 - Estrada"),
        ("TEMPORADA 2", "Episódio 5 - Final"),
    }
    assert any("Merged 2 TOC messages" in n for n in res.notes)


def test_media_before_first_target_and_after_late_toc_are_unplaced() -> None:
    intro = photo("capa da série", id=sid(1))
    posts, first = _series_posts(start=10)
    late = video("bônus postado depois", id=sid(60))
    body = "\n".join(f"Episódio {k[1]} {link(first[k])}" for k in ("e1", "e2", "e3", "e4", "e5"))
    toc = text(body, id=sid(50))
    res = STRATEGY.analyze([intro, *posts, toc, late], info())
    assert res is not None
    assert res.contexts[intro.id].folders == ()
    assert res.contexts[late.id].folders == ()
    assert any("after the TOC" in n for n in res.notes)


def test_no_toc_returns_none() -> None:
    msgs = [
        text("Bem-vindos ao canal! Grupo: https://t.me/joinchat/AAAA"),
        video("Episódio 1"),
        video("Episódio 2"),
    ]
    assert STRATEGY.analyze(msgs, info()) is None
    two_links = text(f"Veja {link(1)} e {link(2)}")
    assert STRATEGY.analyze([two_links, video("a", id=sid(1)), video("b", id=sid(2))], info()) is None


def test_names_survive_in_toc_sections() -> None:
    """The section title is the leaf folder; files keep their own names (or file name stems)."""
    a = video("Episódio 1", file_name="abertura da serie.mp4", id=sid(701))  # generic caption
    b = video("Ensaio aberto", id=sid(702))
    c = video("Episódio 2", id=sid(703))  # nothing meaningful anywhere
    d = video("Cenas cortadas", id=sid(704))
    e = video("Revisão", id=sid(705))
    body = "\n".join(f"Capítulo {k} - Tema {k} {link(s)}" for k, s in ((1, 701), (2, 703), (3, 705)))
    res = STRATEGY.analyze([text(body, id=sid(700)), a, b, c, d, e], info())
    assert res is not None
    assert res.contexts[a.id].caption == "abertura da serie"
    assert res.contexts[b.id].caption == "Ensaio aberto"
    assert res.contexts[c.id].caption == "Episódio 2"
    assert res.contexts[d.id].folders == ("Capítulo 2 - Tema 2",)


def test_prose_with_cross_links_is_not_a_toc() -> None:
    posts, first = _series_posts(start=800)
    prose = text(
        "Pessoal, hoje relembramos tudo o que vimos até aqui e respondemos às perguntas do grupo.\n"
        f"Quem perdeu a abertura pode rever aqui {link(first['e1'])} e depois seguir para a parte da "
        f"viagem {link(first['e2'])}; as cenas extras da estrada estão em {link(first['e3'])}.\n"
        "Lembrem de mandar as sugestões até sexta-feira, combinado? Bom fim de semana a todos!\n"
        "Qualquer problema com os arquivos é só chamar o suporte no privado.",
        id=sid(799),
    )
    assert STRATEGY.analyze([prose, *posts], info()) is None
    backwards = text(
        "\n".join(f"Episódio {k} {link(first[k])}" for k in ("e5", "e4", "e3", "e2")), id=sid(798)
    )
    assert STRATEGY.analyze([backwards, *posts], info()) is None
