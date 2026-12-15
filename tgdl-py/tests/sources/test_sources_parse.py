"""`tgdl.sources`: reading what the user typed (pure: no Telegram, no terminal)."""

from __future__ import annotations

import io
from pathlib import Path

import pytest

from factories import doc, photo, text, video
from tgdl.indexer.filters import MediaFilter
from tgdl.models import Context, Entry
from tgdl.selection import Selection
from tgdl.sources import (
    MAX_SOURCE_LENGTH,
    LinkedPosts,
    Post,
    Source,
    SourceKind,
    messages_conflict,
    parse_source,
    read_source_file,
    shown,
    source_lines,
    sources_from_args,
    unique_sources,
)

CHAT, POST, INVITE, OTHER, QUERY = (
    SourceKind.CHAT,
    SourceKind.POST,
    SourceKind.INVITE,
    SourceKind.OTHER,
    SourceKind.QUERY,
)
PRIVATE = -1001234567890

# ─── a link to a chat ─────────────────────────────────────────


@pytest.mark.parametrize(
    ("typed", "link"),
    [
        ("@somechannel", ""),
        ("t.me/somechannel", "https://t.me/somechannel"),
        ("https://t.me/somechannel", "https://t.me/somechannel"),
        ("http://t.me/somechannel", "https://t.me/somechannel"),
        ("https://telegram.me/somechannel", "https://t.me/somechannel"),
        ("telegram.dog/somechannel", "https://t.me/somechannel"),
        ("https://t.me/s/somechannel", "https://t.me/somechannel"),  # the web preview
        ("https://somechannel.t.me", "https://t.me/somechannel"),
        ("www.t.me/somechannel", "https://t.me/somechannel"),
        ("tg://resolve?domain=somechannel", "tg://resolve?domain=somechannel"),
        ("tg:resolve?domain=somechannel", "tg://resolve?domain=somechannel"),
        # messy input
        ("HTTPS://T.ME/somechannel/", "https://t.me/somechannel"),
        ("Telegram.Me/somechannel//", "https://t.me/somechannel"),
        ("<https://t.me/somechannel>", "https://t.me/somechannel"),
        ("  https://t.me/somechannel \n", "https://t.me/somechannel"),
        (" < t.me/somechannel/ > ", "https://t.me/somechannel"),
        ("https://t.me/somechannel#about", "https://t.me/somechannel"),
        ("https://t.me/somechannel?profile", "https://t.me/somechannel?profile"),
        ("TG://Resolve?domain=somechannel", "tg://resolve?domain=somechannel"),
    ],
)
def test_a_chat_by_username_or_link(typed: str, link: str) -> None:
    source = parse_source(typed)
    assert (source.kind, source.username, source.link) == (CHAT, "somechannel", link)
    assert (source.post, source.channel, source.single, source.comment, source.problem) == (
        0,
        0,
        False,
        False,
        "",
    )
    assert not source.is_query and source.chat_id is None


def test_the_text_of_a_reference_is_what_was_typed_without_its_wrapping() -> None:
    assert parse_source(" <https://T.me/Some_Channel/> ").text == "https://T.me/Some_Channel/"
    assert parse_source("@Some_Channel").username == "Some_Channel"  # case is Telegram's business


# ─── a link to a post ─────────────────────────────────────────


@pytest.mark.parametrize(
    ("typed", "link", "single"),
    [
        ("https://t.me/somechannel/123", "https://t.me/somechannel/123", False),
        ("t.me/somechannel/123/", "https://t.me/somechannel/123", False),
        ("https://t.me/s/somechannel/123", "https://t.me/somechannel/123", False),
        ("https://somechannel.t.me/123", "https://t.me/somechannel/123", False),
        ("https://t.me/somechannel/123?single", "https://t.me/somechannel/123?single", True),
        ("https://t.me/somechannel/123?t=30&single", "https://t.me/somechannel/123?t=30&single", True),
        ("https://t.me/somechannel/123?single&t=30", "https://t.me/somechannel/123?single&t=30", True),
        ("https://t.me/somechannel/123?thread=45", "https://t.me/somechannel/123?thread=45", False),
        ("https://t.me/somechannel/45/123", "https://t.me/somechannel/45/123", False),  # a topic
        ("tg://resolve?domain=somechannel&post=123", "tg://resolve?domain=somechannel&post=123", False),
        ("tg://resolve?post=123&domain=somechannel", "tg://resolve?post=123&domain=somechannel", False),
        (
            "tg://resolve?single&post=123&domain=somechannel",
            "tg://resolve?single&post=123&domain=somechannel",
            True,
        ),
        ("<HTTP://TELEGRAM.ME/somechannel/123/?single>", "https://t.me/somechannel/123?single", True),
    ],
)
def test_a_post_of_a_public_chat(typed: str, link: str, single: bool) -> None:
    source = parse_source(typed)
    assert (source.kind, source.username, source.post, source.link) == (POST, "somechannel", 123, link)
    assert (source.single, source.comment, source.channel) == (single, False, 0)
    assert source.message_id == 123 << 20


@pytest.mark.parametrize(
    ("typed", "link", "single"),
    [
        ("https://t.me/c/1234567890/123", "https://t.me/c/1234567890/123", False),
        ("t.me/c/1234567890/123?single", "https://t.me/c/1234567890/123?single", True),
        ("https://t.me/c/1234567890/45/123", "https://t.me/c/1234567890/45/123", False),  # a topic
        (
            "tg://privatepost?channel=1234567890&post=123",
            "tg://privatepost?channel=1234567890&post=123",
            False,
        ),
        (
            "tg://privatepost?post=123&single&channel=1234567890",
            "tg://privatepost?post=123&single&channel=1234567890",
            True,
        ),
    ],
)
def test_a_post_of_a_private_chat(typed: str, link: str, single: bool) -> None:
    source = parse_source(typed)
    assert (source.kind, source.channel, source.post, source.link) == (POST, 1234567890, 123, link)
    assert (source.single, source.username, source.chat_id) == (single, "", PRIVATE)


def test_a_private_link_without_its_post_names_the_chat() -> None:
    for typed in ("https://t.me/c/1234567890", "t.me/c/1234567890/", "tg://privatepost?channel=1234567890"):
        source = parse_source(typed)
        assert (source.kind, source.chat_id, source.post) == (CHAT, PRIVATE, 0)


def test_a_comment_link_is_marked() -> None:
    source = parse_source("https://t.me/somechannel/123?comment=7")
    assert (source.kind, source.post, source.comment) == (POST, 123, True)
    assert parse_source("tg://resolve?domain=somechannel&post=123&comment=7").comment is True


# ─── invitations, and links of other kinds ────────────────────


@pytest.mark.parametrize(
    ("typed", "link"),
    [
        ("https://t.me/+AbCdEf_123-x", "https://t.me/+AbCdEf_123-x"),
        ("t.me/joinchat/AbCdEf_123-x", "https://t.me/joinchat/AbCdEf_123-x"),
        ("https://telegram.me/joinchat/AbCdEf_123-x/", "https://t.me/joinchat/AbCdEf_123-x"),
        ("https://t.me/%2BAbCdEf_123-x", "https://t.me/%2BAbCdEf_123-x"),
        ("tg://join?invite=AbCdEf_123-x", "tg://join?invite=AbCdEf_123-x"),
        ("tg:join?invite=AbCdEf_123-x", "tg://join?invite=AbCdEf_123-x"),
    ],
)
def test_an_invite_link(typed: str, link: str) -> None:
    source = parse_source(typed)
    assert (source.kind, source.link, source.username, source.post) == (INVITE, link, "", 0)


@pytest.mark.parametrize(
    "typed",
    [
        "https://t.me/addstickers/Animals",
        "https://t.me/proxy?server=1.2.3.4&port=443&secret=abcd",
        "https://t.me/somebot?start=abc",
        "tg://resolve?domain=somebot&start=abc",
        "https://t.me/somechannel?boost",
        "https://t.me/somechannel/s/5",  # a story
        "https://t.me/+15551234567",  # a phone number
        "https://t.me/somechannel/abc",
        "https://t.me/somechannel/0",
        "https://t.me/somechannel/1/2/3",
        "https://t.me/c/notanumber/5",
        "https://t.me/share/url?url=x",
        "https://t.me/abc",  # too short for a username
        "https://t.me/joinchat",
        "tg://settings",
        "tg://join",
        "tg://resolve?post=5",
    ],
)
def test_a_link_this_module_does_not_read_is_left_to_tdlib(typed: str) -> None:
    source = parse_source(typed)
    assert source.kind is OTHER and source.link and not source.problem
    assert not source.is_query


def test_a_link_without_a_chat_is_a_problem() -> None:
    for typed in ("t.me", "https://t.me/", "https://telegram.me", "<https://t.me/?x=1>"):
        source = parse_source(typed)
        assert "names no chat" in source.problem and not source.is_query


# ─── titles stay titles ───────────────────────────────────────


@pytest.mark.parametrize(
    "typed",
    [
        "somechannel",  # looks like a username: still a title
        "some_channel_2024",
        "-1001234567890",
        "42",
        "Travel Diary",
        "My channel @home",
        "@ home",
        "@two words",
        "@",
        "@name!",
        "t.me links collection",
        "https://t.me/a b",
        "https://example.com/somechannel/123",
        "telegram.me.example.com/x",
        "t.me.example.com/x",
        "not-t.me/x",
        "xt.me/somechannel",
        "<My channel>",
        "tg",
        "[bold]x[/bold]",
        "https://t.me/some\x1bchannel",  # a control character: not a link
    ],
)
def test_only_an_at_sign_a_telegram_host_or_the_tg_scheme_make_a_reference(typed: str) -> None:
    source = parse_source(f"  {typed} ")
    assert source == Source(typed.strip())
    assert source.is_query and source.kind is QUERY


def test_absurdly_long_text_is_refused_not_looked_up() -> None:
    for typed in ("@" + "a" * 100_000, "https://t.me/" + "a" * 600, "x" * (MAX_SOURCE_LENGTH + 1)):
        source = parse_source(typed)
        assert not source.is_query and "is too long" in source.problem
        assert len(source.problem) < 200 and len(source.text) <= MAX_SOURCE_LENGTH
    assert parse_source("x" * MAX_SOURCE_LENGTH).is_query


def test_shown_makes_hostile_text_harmless_to_read() -> None:
    assert shown("https://t.me/x") == "https://t.me/x"
    assert shown("a\x1b[31mb\rc\nd\x00e") == "a\ufffd[31mb\ufffdc\ufffdd\ufffde"
    assert shown("abc\u202edef\u2066") == "abc\ufffddef\ufffd"  # text-direction marks
    assert shown("[bold]x[/bold]") == "[bold]x[/bold]"  # brackets are the printer's business
    long = shown("y" * 5000)
    assert long == "y" * 80 + "… (5000 characters)"
    assert shown("z" * 80) == "z" * 80


# ─── several sources ──────────────────────────────────────────


def test_the_same_source_typed_twice_counts_once() -> None:
    typed = [
        "@Chan",
        "@chan",
        "https://t.me/chan",
        "HTTPS://T.me/chan/",
        " ",
        "Title",
        "title ",
        "t.me/chan/5",
    ]
    assert unique_sources(typed) == ["@Chan", "https://t.me/chan", "Title", "t.me/chan/5"]


def test_lines_of_a_sources_file() -> None:
    text = (
        "\ufeff# my channels\r\n@first\r\n\r\n   https://t.me/second/12  \r\n#@skipped\r\nA title # kept\r\n"
    )
    assert source_lines(text) == ["@first", "https://t.me/second/12", "A title # kept"]
    assert source_lines("") == [] and source_lines("\n \n# only a comment\n") == []


@pytest.mark.parametrize(
    "data",
    [
        b"@first\nSecond chat\n",
        b"\xef\xbb\xbf@first\r\nSecond chat\r\n",  # UTF-8 with a byte-order mark, CRLF
        "@first\r\nSecond chat\r\n".encode("utf-16"),  # what Windows PowerShell writes with `>`
        b"\n# comment\n@first\n\nSecond chat",
    ],
)
def test_a_sources_file_is_read_whatever_its_marks(tmp_path: Path, data: bytes) -> None:
    path = tmp_path / "sources.txt"
    path.write_bytes(data)
    assert read_source_file(str(path)) == ["@first", "Second chat"]


class _Stdin:
    def __init__(self, data: bytes) -> None:
        self.buffer = io.BytesIO(data)


def test_a_dash_reads_standard_input(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.stdin", _Stdin(b"\xef\xbb\xbf@first\r\n# no\r\nhttps://t.me/second\r\n"))
    assert read_source_file("-") == ["@first", "https://t.me/second"]
    monkeypatch.setattr("sys.stdin", io.StringIO("\ufeffCanal de Fotografia\n@first\n"))  # no byte stream
    assert read_source_file("-") == ["Canal de Fotografia", "@first"]


def test_a_sources_file_that_cannot_be_read_says_so(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r"--from-file: cannot read the file .*missing\.txt"):
        read_source_file(str(tmp_path / "missing.txt"))
    bad = tmp_path / "latin1.txt"
    bad.write_bytes("Fotografía\n".encode("latin-1"))
    with pytest.raises(ValueError, match="is not UTF-8 text"):
        read_source_file(str(bad))


def test_sources_of_the_command_typed_ones_first_each_once(tmp_path: Path) -> None:
    path = tmp_path / "list.txt"
    path.write_text("# list\n@second\nhttps://t.me/first\n\nThird chat\n", encoding="utf-8")
    assert sources_from_args(["@first", "@second"], str(path)) == [
        "@first",
        "@second",
        "https://t.me/first",
        "Third chat",
    ]
    assert sources_from_args(["one"], None) == ["one"]
    assert sources_from_args([], str(path)) == ["@second", "https://t.me/first", "Third chat"]


def test_no_source_is_a_usage_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match=r"no source given.*PowerShell"):
        sources_from_args([], None)
    empty = tmp_path / "empty.txt"
    empty.write_text("# nothing here\n\n", encoding="utf-8")
    with pytest.raises(ValueError, match="--from-file: no source in it"):
        sources_from_args([], str(empty))
    monkeypatch.setattr("sys.stdin", _Stdin(b"@first\n"))
    with pytest.raises(ValueError, match="standard input, so no question can be asked: add --yes"):
        sources_from_args([], "-")
    assert sources_from_args([], "-", yes=True) == ["@first"]


# ─── a post link and --messages ───────────────────────────────


def ranges(*pairs: tuple[int, int]) -> Selection:
    return Selection(messages=pairs)


def test_messages_that_leave_the_linked_post_out_are_a_contradiction() -> None:
    post = parse_source("https://t.me/somechannel/123")
    alone = parse_source("https://t.me/somechannel/123?single")
    assert messages_conflict(post, ()) is None
    assert messages_conflict(post, [(120, 130)]) is None
    assert messages_conflict(post, [(1, 5), (123, 123)]) is None
    # A TDLib id is written id:N and arrives as an exact id; it is one criterion with the numbers.
    assert messages_conflict(post, [], {123 << 20}) is None
    assert messages_conflict(post, [(1, 5)], {123 << 20}) is None
    assert messages_conflict(post, [], {500 << 20}) is not None
    assert messages_conflict(alone, [], {124 << 20}) is not None
    # A number is always a post number, however large.
    assert messages_conflict(alone, [(123 << 20, 123 << 20)]) is not None
    problem = messages_conflict(post, [(500, 600)])
    assert problem is not None
    assert "--messages leaves out post 123 of https://t.me/somechannel/123" in problem
    assert "nor any message of an album it is part of" in problem
    # Without ?single the link also names its album: at most 9 numbers away.
    assert messages_conflict(post, [(124, 124)]) is None
    assert messages_conflict(post, [(132, 140)]) is None and messages_conflict(post, [(100, 114)]) is None
    assert (
        messages_conflict(post, [(133, 140)]) is not None and messages_conflict(post, [(1, 113)]) is not None
    )
    # With it, only the post itself counts.
    assert messages_conflict(alone, [(123, 123)]) is None
    problem = messages_conflict(alone, [(124, 124)])
    assert problem is not None and "album" not in problem
    # Not a post link: nothing to contradict.
    assert messages_conflict(parse_source("@somechannel"), [(500, 600)]) is None
    assert messages_conflict(parse_source("A title"), [(500, 600)]) is None


def test_the_contradiction_is_a_usage_error_of_the_command() -> None:
    with pytest.raises(ValueError, match=r"--messages leaves out post 7 of t\.me/c/55/7"):
        sources_from_args(["t.me/c/55/7"], None, ranges((500, 600)))
    # With several sources the link is one source that cannot be used, judged once the
    # chats are known: "Some chat" may be the same chat, named whole.
    assert sources_from_args(["Some chat", "t.me/c/55/7"], None, ranges((500, 600))) == [
        "Some chat",
        "t.me/c/55/7",
    ]
    assert sources_from_args(["Some chat", "t.me/c/55/7"], None, ranges((1, 10))) == [
        "Some chat",
        "t.me/c/55/7",
    ]
    assert sources_from_args(["t.me/c/55/7"], None, Selection(names=("*.pdf",))) == ["t.me/c/55/7"]
    with pytest.raises(ValueError) as error:  # what was typed is quoted harmlessly
        sources_from_args(["t.me/c/55/7?x=[b]\u202e"], None, ranges((500, 600)))
    assert "t.me/c/55/7?x=[b]\ufffd" in str(error.value) and "\u202e" not in str(error.value)


# ─── the posts of a chat, as a selection ──────────────────────

ALBUM = 777


def history() -> list:
    return [
        video("intro", id=120 << 20),
        photo("first of the album", id=121 << 20, album_id=ALBUM),
        photo("", id=122 << 20, album_id=ALBUM),
        doc("notes.pdf", "", id=123 << 20, album_id=ALBUM),
        video("another", id=124 << 20),
        photo("another album", id=125 << 20, album_id=888),
        photo("", id=126 << 20, album_id=888),
    ]


def chosen(selection: Selection | None, messages: list) -> list[int]:
    assert selection is not None
    entries = [
        Entry(msg=m, ctx=Context(), path=Path("out") / (m.file_name or f"{m.id}.bin")) for m in messages
    ]
    return [e.msg.id >> 20 for e in selection.filter(entries, Path("out"))]


def test_a_linked_post_alone() -> None:
    messages = history()
    assert chosen(LinkedPosts((Post(124 << 20),))(messages), messages) == [124]
    # ?single: a member of an album, without the album.
    assert chosen(LinkedPosts((Post(122 << 20),))(messages), messages) == [122]


def test_a_linked_post_takes_its_album_from_the_history() -> None:
    messages = history()
    selection = LinkedPosts((Post(122 << 20, ALBUM),))(messages)
    assert chosen(selection, messages) == [121, 122, 123]
    assert selection is not None and selection.describe() == "messages 121-123"


def test_several_posts_of_one_chat_are_one_selection() -> None:
    messages = history()
    selection = LinkedPosts((Post(124 << 20), Post(126 << 20, 888), Post(121 << 20)))(messages)
    assert chosen(selection, messages) == [121, 124, 125, 126]


def test_every_other_criterion_must_hold_as_well() -> None:
    messages = history()
    album = (Post(122 << 20, ALBUM),)
    assert chosen(LinkedPosts(album, Selection(names=("*.pdf",)))(messages), messages) == [123]
    assert chosen(LinkedPosts(album, ranges((122, 200)))(messages), messages) == [122, 123]
    by_id = Selection(message_ids=frozenset({122 << 20}))  # --messages id:N
    assert chosen(LinkedPosts(album, by_id)(messages), messages) == [122]
    both = Selection(messages=((100, 122),), names=("*.pdf",))
    nothing = LinkedPosts(album, both)(messages)
    assert chosen(nothing, messages) == []
    # --messages is not an alternative to the link: what is outside the link stays out.
    assert chosen(LinkedPosts((Post(124 << 20),), ranges((120, 126)))(messages), messages) == [124]
    assert chosen(LinkedPosts((Post(124 << 20),), ranges((1, 5)))(messages), messages) == []
    assert LinkedPosts((Post(124 << 20),), ranges((1, 5)))(messages).describe() == "no message"


def test_a_post_that_is_not_in_the_history_selects_nothing() -> None:
    messages = history()
    assert chosen(LinkedPosts((Post(999 << 20),))(messages), messages) == []
    assert chosen(LinkedPosts((Post(999 << 20, 4242),))(messages), messages) == []


def test_the_code_of_an_invite_link_keeps_its_case() -> None:
    # Two invitations whose codes differ in case only are two invitations.
    typed = ["https://t.me/+AbCdEf", "https://t.me/+abcdef", "T.ME/+AbCdEf/", "tg://join?invite=AbCdEf"]
    assert unique_sources(typed) == [
        "https://t.me/+AbCdEf",
        "https://t.me/+abcdef",
        "tg://join?invite=AbCdEf",
    ]


def test_a_file_name_with_control_characters_is_shown_harmless(tmp_path: Path) -> None:
    with pytest.raises(ValueError) as error:
        read_source_file(str(tmp_path / "evil\x1b[31m.txt"))
    assert "\x1b" not in str(error.value) and "evil\ufffd[31m.txt" in str(error.value)


# ─── once Telegram said which posts are albums ────────────────


def test_messages_that_leave_out_a_resolved_post_are_a_contradiction() -> None:
    alone = LinkedPosts((Post(123 << 20),), ranges((124, 124)))  # not part of an album
    assert alone.conflict() == "--messages leaves out post 123: nothing could be downloaded from that link"
    in_album = LinkedPosts((Post(123 << 20, ALBUM),), ranges((124, 124)))
    assert in_album.conflict() is None  # 124 may be in its album: the history will tell
    far = LinkedPosts((Post(123 << 20, ALBUM),), ranges((140, 150)))
    assert far.conflict() == (
        "--messages leaves out post 123 and its album: nothing could be downloaded from that link"
    )
    two = LinkedPosts((Post(123 << 20), Post(130 << 20)), ranges((1, 5)))
    assert (
        two.conflict() == "--messages leaves out posts 123, 130: nothing could be downloaded from those links"
    )
    assert LinkedPosts((Post(123 << 20), Post(130 << 20)), ranges((130, 130))).conflict() is None
    assert LinkedPosts((Post(123 << 20),)).conflict() is None
    assert LinkedPosts((Post(123 << 20),), Selection(names=("*.pdf",))).conflict() is None


# ─── why a linked post has nothing to download ────────────────


def entries_of(messages: list, media_filter: MediaFilter | None = None) -> list[Entry]:
    return [
        Entry(msg=m, ctx=Context(), path=Path("out") / (m.file_name or f"{m.id}.bin"))
        for m in messages
        if m.media is not None and (media_filter is None or media_filter.accepts(m))
    ]


def test_why_a_linked_post_has_nothing_to_download() -> None:
    messages = [*history(), text("only words", id=130 << 20)]
    entries = entries_of(messages)

    def why(posts: tuple[Post, ...], base: Selection | None = None, kinds: MediaFilter | None = None) -> str:
        shown_entries = entries if kinds is None else entries_of(messages, kinds)
        return LinkedPosts(posts, base).why_nothing(messages, shown_entries, kinds)

    assert why((Post(130 << 20),)) == "Nothing to download from post 130: it has no file, only text."
    assert why((Post(130 << 20), Post(131 << 20))) == (
        "Nothing to download from posts 130, 131: they have no file, only text."
    )
    assert why((Post(999 << 20),)) == (
        "Nothing to download from post 999: it is not in the history tgdl has of this channel "
        "(fetch its new messages first)."
    )
    assert (
        why((Post(124 << 20),), ranges((1, 5)))
        == "Nothing to download from post 124: --messages leaves it out."
    )
    pdf_only = MediaFilter.from_choices(["pdf"])
    assert why((Post(124 << 20),), kinds=pdf_only) == (
        "Nothing to download from post 124: the file types chosen leave out its video."
    )
    assert why((Post(125 << 20, 888),), kinds=pdf_only) == (
        "Nothing to download from post 125 and its album: the file types chosen leave out its photo."
    )
    assert why((Post(124 << 20), Post(125 << 20)), kinds=MediaFilter.from_choices(["audio"])) == (
        "Nothing to download from posts 124, 125: the file types chosen leave out their photo and "
        "video files."
    )
    assert why((Post(124 << 20),), Selection(names=("*.pdf",), max_size=1024)) == (
        'Nothing to download from post 124: the other options (name "*.pdf" · up to 1.0 KB) leave '
        "out its file."
    )
