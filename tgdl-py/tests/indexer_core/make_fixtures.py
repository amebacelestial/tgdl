"""Regenerate the indexer-core parity fixtures (tests/fixtures/core_*.json).

Run from the project root:  uv run python tests/indexer_core/make_fixtures.py

The fixtures are channel dumps (`tgdl.models.dump_channel`). They are designed so that
no two files map to the same path (collisions would be resolved differently by the
legacy Node indexer, which simply overwrote files). After changing them, the goldens in
tests/golden/ must be re-captured from the legacy indexer (see tests/golden/README.md).
"""

from __future__ import annotations

from pathlib import Path

from tgdl.models import ChannelInfo, Media, MediaKind, Message, dump_channel

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"
CHAT_ID = -1001987654321
BASE_DATE = 1_700_000_000

_CONTENT_TYPES = {
    MediaKind.PHOTO: "messagePhoto",
    MediaKind.VIDEO: "messageVideo",
    MediaKind.VIDEO_NOTE: "messageVideoNote",
    MediaKind.ANIMATION: "messageAnimation",
    MediaKind.AUDIO: "messageAudio",
    MediaKind.VOICE: "messageVoiceNote",
    MediaKind.DOCUMENT: "messageDocument",
    MediaKind.STICKER: "messageSticker",
}
_DEFAULT_EXT = {
    MediaKind.PHOTO: "jpg",
    MediaKind.VIDEO: "mp4",
    MediaKind.VIDEO_NOTE: "mp4",
    MediaKind.ANIMATION: "mp4",
    MediaKind.AUDIO: "mp3",
    MediaKind.VOICE: "ogg",
    MediaKind.STICKER: "webp",
}
_MIME = {
    MediaKind.PHOTO: "image/jpeg",
    MediaKind.VIDEO: "video/mp4",
    MediaKind.VIDEO_NOTE: "video/mp4",
    MediaKind.ANIMATION: "video/mp4",
    MediaKind.AUDIO: "audio/mpeg",
    MediaKind.VOICE: "audio/ogg",
    MediaKind.STICKER: "image/webp",
}


def _doc_ext(file_name: str) -> str:
    """Extension the way the legacy normalizer computed it (last dot, at most 5 chars)."""
    dot = file_name.rfind(".")
    if dot > 0:
        ext = file_name[dot + 1 :].lower()
        if ext and len(ext) <= 5:
            return ext
    return "bin"


class Channel:
    def __init__(self, title: str) -> None:
        self.title = title
        self.messages: list[Message] = []
        self.pinned: set[int] = set()
        self._n = 0
        self._file = 1000

    def _next(self) -> int:
        self._n += 1
        return self._n * 1_048_576  # TDLib server message ids are multiples of 2**20

    def text(self, body: str, *, pinned: bool = False) -> int:
        mid = self._next()
        self.messages.append(
            Message(
                id=mid, chat_id=CHAT_ID, date=BASE_DATE + self._n * 60, text=body, content_type="messageText"
            )
        )
        if pinned:
            self.pinned.add(mid)
        return mid

    def media(
        self,
        kind: MediaKind,
        caption: str = "",
        *,
        file_name: str | None = None,
        size: int = 0,
        same_as: int | None = None,
    ) -> int:
        """Add a media message; `same_as` re-posts the file of an earlier message (duplicate)."""
        mid = self._next()
        if same_as is not None:
            media = next(m.media for m in self.messages if m.id == same_as)
            assert media is not None
        else:
            self._file += 1
            ext = (
                _doc_ext(file_name)
                if kind is MediaKind.DOCUMENT and file_name
                else _DEFAULT_EXT.get(kind, "bin")
            )
            media = Media(
                kind=kind,
                file_id=self._file,
                unique_id=f"AgADuq{self._file:05d}",
                size=size or 1_000_000 + self._file * 137,
                ext=ext,
                mime_type=_MIME.get(kind),
                file_name=file_name,
                duration=600 if kind in (MediaKind.VIDEO, MediaKind.AUDIO) else None,
            )
        self.messages.append(
            Message(
                id=mid,
                chat_id=CHAT_ID,
                date=BASE_DATE + self._n * 60,
                text=caption,
                media=media,
                content_type=_CONTENT_TYPES[kind],
            )
        )
        return mid

    def video(self, caption: str = "", **kw: object) -> int:
        return self.media(MediaKind.VIDEO, caption, **kw)  # type: ignore[arg-type]

    def doc(self, file_name: str, caption: str = "", **kw: object) -> int:
        return self.media(MediaKind.DOCUMENT, caption, file_name=file_name, **kw)  # type: ignore[arg-type]

    def photo(self, caption: str = "") -> int:
        return self.media(MediaKind.PHOTO, caption)

    def save(self, name: str) -> None:
        info = ChannelInfo(chat_id=CHAT_ID, title=self.title, pinned_ids=frozenset(self.pinned))
        dump_channel(FIXTURES / f"{name}.json", info, self.messages)


# ─── Fixtures ─────────────────────────────────────────────────


def hierarchical() -> None:
    """Real-world style hierarchical TOC split across two messages (first one pinned)."""
    ch = Channel("Diário de Viagem — Série Completa")
    ch.text("Bem-vindos ao diário de viagem! 🚀 Leiam o menu abaixo.")
    ch.text(
        "⚠️ Atenção ⚠️\n\n"
        "Clique aqui para ver o Menu de navegação.\n"
        "Utilize as # para navegar entre os conteúdos.\n\n"
        "Sumário:\nArquivos\n#Doc001\n\n"
        "= 01 Cidades históricas e vilarejos litorâneos\n#F001 #F002 #F003 #F004\n"
        "== Excursões guiadas\n#F005 #F006 #F007\n\n"
        "= 02 Gastronomia típica (parte 1)\n#F008 #F009 #F010 #F011 #F012\n"
        "== Lista de restaurantes\n#F013 #F014",
        pinned=True,
    )
    ch.text("⬇️⬇️")
    ch.text(
        "= 03 Trilhas: caminhadas na serra\n#F015 #F016 #F017\n"
        "== Cachoeiras & mirantes\n#F018 #F019 #F020\n"
        "== Rotas do planalto\n#F021 #F022\n\n"
        "= 04 Festivais\n#F023 #F024 #F025 #F026\n"
        "== Celebrações de inverno\n#F027 #F028 #F029 #F030"
    )
    ch.text("Boa viagem a todos! 📚")
    ch.video("Episódio 01 - Praia do Farol #F001", file_name="farol.mp4")
    ch.doc("Resumo - Cidades históricas.pdf", "#F002 Resumo em PDF")
    ch.video("01. Rua das Flores #F003")
    ch.video("🎬 Vila Alta-Baixa | parte 2 #F004")
    ch.video("#F005 Excursão 1")
    ch.doc("lista-excursoes-01.pdf", "#F006")
    ch.video("Roteiro: paradas 1 a 5 #F007", file_name="roteiro-1-5.mp4")
    ch.doc("Guia completo.pdf", "#Doc001")
    ch.video("Introdução à gastronomia #F008")
    ch.video("Feiras e mercados ⚡ #F009")
    ch.video("Pratos do litoral #F010\nNeste episódio veremos os pratos do litoral.")
    ch.photo("Mapa da cidade 🧠 #F011")
    ch.doc("Litoral - cardápio.pdf", "#F012")
    ch.video("Restaurantes do litoral #F013")
    ch.video("#F014")
    ch.video("Trilha do pico #F015")
    first_016 = ch.video("Subida e descida #F016")
    ch.video("Acampamento #F017")
    ch.video("Repost: Subida e descida #F016", same_as=first_016)
    ch.video("Cachoeira grande #F018")
    ch.video("Cachoeira pequena #F019")
    ch.doc("cachoeiras.pdf", "#F020")
    ch.video("1ª Rota do planalto #F021")
    ch.video("2ª Rota do planalto #F022")
    ch.video("Episódio bônus #F099")
    ch.video("")
    ch.video("Festival de música #F023")
    ch.media(MediaKind.AUDIO, "Podcast: resumo dos festivais #F024", file_name="resumo-festivais.mp3")
    ch.video("2. Desfile de rua #F025")
    ch.media(MediaKind.VOICE, "#F026")
    ch.video("Festa da colheita #F027")
    ch.video("Noite de fogos #F028")
    ch.video("Fogueiras #F029")
    ch.doc("Fotos.zip", "#F030")
    ch.save("core_hierarchical")


def hierarchical_course_tags() -> None:
    """Course tags (`#CS01 = Title`, `#CS02=Title`) and a tag with trailing punctuation."""
    ch = Channel("Cozinha do Zero")
    ch.text(
        "📚 MENU DO CANAL\n"
        "#CS01 = Cozinha Básica\n#P001 #P002 #P003\n"
        "== Pães\n#P004 #P005\n"
        "#CS02=Cozinha Avançada\n#P006 #P007\n"
        "== Decoração de bolos\n#P008 #P009, #P010"
    )
    ch.video("Utensílios #P001")
    ch.video("Temperos #P002")
    ch.doc("tipos-de-farinha.pdf", "#P003")
    ch.video("Pão de forma #P004")
    ch.video("Fermentação natural #P005")
    ch.video("Massa folhada #P006")
    ch.video("Molhos #P007")
    ch.video("Coberturas e recheios #P008")
    ch.video("Glacê #P009")
    ch.video("Confeitos #P010")
    ch.doc("receitas-finais.zip", "#P010")
    ch.video("Encerramento")
    ch.save("core_hier_course_tags")


def blocklist() -> None:
    """Blocklist TOC (`#A01 • Title`) plus section messages; one tag outside the TOC."""
    ch = Channel("Música em Casa")
    ch.text("Seja bem-vindo! Siga a ordem abaixo 👇")
    ch.text(
        "📖 CONTEÚDO DA SÉRIE\n\n"
        "#A01 • Boas-vindas e apresentação\n"
        "#A02 • Músicas e letras (2ª edição)\n"
        "#A03 · Arranjos de cordas\n"
        "#A04 > Canções\n"
        "#A05 • Projeto final: Show ao vivo\n"
        "#A06 • Bônus ✨"
    )
    ch.video("Apresentação do canal")
    ch.text("#A01")
    ch.video("Boas-vindas! #A01")
    ch.video("Afinando o violão em casa")
    ch.doc("guia-afinacao.pdf")
    ch.text("#A02 Começando com as letras")
    ch.video("Letras e entonação")
    ch.video("Ritmos clássicos e modernos")
    ch.photo("Tabela de acordes")
    ch.text("#A03")
    ch.video("Faixa 3: voz/violão <básico> ✅")
    ch.video("Cordas e percussão")
    ch.doc("partituras-cordas.pdf", "Lista de partituras")
    ch.text("#B01\nMaterial extra: gravações de ensaio")
    ch.doc("ensaio.pdf")
    ch.video("Ensaio geral")
    ch.text("#A04")
    ch.video("01. Canções de ninar")
    ch.video("02. Canções de roda")
    ch.text("#A05")
    ch.video("Show ao vivo — parte 1")
    ch.doc("show-ao-vivo.zip", "Faixas-mestre")
    ch.text("#A06")
    ch.video("Dicas de palco 💡")
    ch.save("core_blocklist")


def simple() -> None:
    """Simple tag-list TOC: tags listed there carry no titles (Node keeps 'SemModulo')."""
    ch = Channel("Podcast de Viagens")
    ch.text("Índice do podcast\n#T01 #T02 #T03\n#T04 #T05 #T06")
    ch.text("#T01 Introdução")
    ch.video("Welcome!")
    ch.doc("roteiro-01.pdf")
    ch.text("#T02 Primeiros destinos")
    ch.video("Malas prontas")
    ch.text("#X01\nBônus: entrevistas com viajantes")
    ch.video("Entrevista 1")
    ch.video("Entrevista 2")
    ch.text("#T03")
    ch.video("Dicas de bagagem")
    ch.save("core_simple")


def contextual() -> None:
    """Section messages with tags, no TOC; emoji and illegal characters in captions."""
    ch = Channel("Fotografia Básica")
    ch.text("Canal de Fotografia 📐")
    ch.video("Boas-vindas ao canal")
    ch.photo("Cronograma")
    ch.text("📚 #M01 Álbum 1 – Paisagens")
    ch.video("Episódio 1: O que é uma paisagem?")
    ch.video("02. Composição com paisagens")
    ch.doc("paisagens.pdf")
    ch.text("#M02\nÁlbum 2: Retratos")
    ch.video("Retrato de perfil 📈")
    ch.video("Retrato de grupo (parte 1)")
    ch.doc("retratos.pdf")
    ch.media(MediaKind.AUDIO, "Resumo em áudio", file_name="resumo-retratos.mp3")
    ch.text("Lembrete: passeio na sexta!")
    ch.text("#M03")
    ch.video("Natureza morta")
    ch.text("#M04 🔥🔥")
    ch.video("Arquitetura")
    ch.media(MediaKind.STICKER)
    ch.media(MediaKind.ANIMATION, "Gráfico animado", file_name="grafico-predios.mp4")
    ch.text("#m05 Fotos noturnas")
    ch.video("Luzes da cidade")
    ch.video("🙂")
    ch.video('Longas "exposições" * / \\ |')
    ch.save("core_contextual")


def linear() -> None:
    """No tags anywhere: Node falls back to the linear layout."""
    ch = Channel("Avisos e Vídeos Avulsos")
    ch.text("Avisos gerais")
    ch.video("Vídeo inaugural", file_name="video-inaugural.mp4")
    ch.video("")
    ch.photo("Foto do grupo 📸")
    ch.doc("Agenda.pdf")
    ch.media(MediaKind.AUDIO, "Podcast 1", file_name="podcast-01.mp3")
    ch.media(MediaKind.VOICE)
    ch.text("ok")
    ch.media(MediaKind.VIDEO_NOTE)
    ch.media(MediaKind.STICKER)
    ch.media(MediaKind.ANIMATION, "GIF engraçado", file_name="engracado.mp4")
    ch.video("🙂")
    ch.video("1. Primeiro vídeo: revisão")
    ch.video("Vídeo*2? <final>")
    ch.video("x")
    ch.doc("notas.txt", "📌 Anotações do vídeo")
    ch.save("core_linear")


def archives() -> None:
    """Split archives (.7z.001, .partN.rar, .rNN, .zNN) in contextual sections."""
    ch = Channel("Arquivos do Álbum")
    ch.text("#Z01\nArquivos do álbum")
    ch.doc("Album Completo.7z.001", "Parte 1")
    ch.doc("Album Completo.7z.002", "Parte 2")
    ch.doc("Album Completo.7z.003", "Parte 3")
    ch.doc("Projetos.part1.rar")
    ch.doc("Projetos.part2.rar")
    ch.text("#Z02\nBackups antigos")
    ch.doc("backup.rar")
    ch.doc("backup.r00")
    ch.doc("backup.r01")
    ch.doc("fontes.zip")
    ch.doc("fontes.z01")
    ch.doc("dataset.tar.gz")
    ch.doc("imagem-disco.iso")
    ch.video("Como extrair os arquivos")
    ch.save("core_archives")


def duplicates() -> None:
    """The same file posted several times (same unique_id/file_id): first one wins."""
    ch = Channel("Série com Reposts")
    ch.text("#D01\nSemana 1")
    a = ch.video("Episódio 1")
    b = ch.video("Episódio 2")
    ch.video("Episódio 1 (repost)", same_as=a)
    ch.video("Episódio 3")
    p = ch.doc("material.pdf")
    ch.doc("material.pdf", "de novo", same_as=p)
    ch.text("#D02\nSemana 2")
    ch.video("Episódio 2 de novo", same_as=b)
    ch.video("Episódio 4")
    ch.video("Episódio 5")
    ch.save("core_duplicates")


ALL = (hierarchical, hierarchical_course_tags, blocklist, simple, contextual, linear, archives, duplicates)


def main() -> None:
    for build in ALL:
        build()


if __name__ == "__main__":
    main()
