"""Sources end to end: @usernames and t.me / tg:// links resolved by the App with the fake
TDLib layer, `tgdl download` with several sources and with post links, `--from-file`, the
paste entry of the menu, and the offline commands. Nothing here joins a chat."""

from __future__ import annotations

import asyncio
import dataclasses
import io
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console
from ui_fakes import (
    FakeApi,
    FakeApp,
    FakeClient,
    FakeManager,
    ScriptedPrompts,
    console_text,
    install_fake_pipeline,
    make_settings,
)

from factories import doc, photo, text, video
from tgdl import cli
from tgdl.app import (
    EXIT_ERROR,
    EXIT_INTERRUPTED,
    EXIT_OK,
    EXIT_USAGE,
    AmbiguousChatError,
    App,
    AppError,
    ChatNotFoundError,
    SourceError,
    SourceUsageError,
)
from tgdl.indexer.filters import MediaFilter
from tgdl.models import ChannelInfo, Chat, ChatKind, Message
from tgdl.store.cache import MessageCache
from tgdl.store.layout import meta_dir
from tgdl.tdlib.normalize import InviteLink
from tgdl.ui import flows
from tgdl.ui.flows.download import DownloadOptions, download_sources
from tgdl.ui.flows.sources import PASTE
from tgdl.ui.prompts import BACK, PromptBack


def n(number: int) -> int:
    """`Message.id` of post `number`."""
    return number << 20


ALBUM = 4242
CHANNEL = Chat(-1001234567890, "Photo Club", ChatKind.CHANNEL, usernames=("photoclub", "photo_club_old"))
PRIVATE = Chat(-1009876543210, "Private Notes", ChatKind.CHANNEL)
LOOKALIKE = Chat(-1005550001111, "somechannel", ChatKind.SUPERGROUP)  # a title that looks like a username
BOT = Chat(42, "Helper Bot", ChatKind.PRIVATE, usernames=("helper_bot",))  # a bot with a conversation
PUBLIC = Chat(-1007770002222, "Open Kitchen", ChatKind.CHANNEL, usernames=("openkitchen",))  # not joined
STRANGER = Chat(77, "Someone", ChatKind.PRIVATE, usernames=("someone_else",))  # a user, no conversation


def moved(chat: Chat, *messages: Message) -> list[Message]:
    return [dataclasses.replace(m, chat_id=chat.id) for m in messages]


def histories() -> dict[int, list[Message]]:
    """The fake pipeline files a message under the first word of its caption."""
    return {
        CHANNEL.id: moved(
            CHANNEL,
            text("index", id=n(9)),
            video("Intro", file_name="intro.mp4", size=100, id=n(10)),
            photo("Album of the trip", id=n(11), album_id=ALBUM),
            photo("Album", id=n(12), album_id=ALBUM),
            doc("sheet.pdf", "Album", size=50, id=n(13), album_id=ALBUM),
            text("only words", id=n(14)),
            video("Outro", file_name="outro.mp4", size=100, id=n(15)),
        ),
        PRIVATE.id: moved(
            PRIVATE,
            doc("private.pdf", "Private", size=10, id=n(5)),
            video("Private talk", file_name="talk.mp4", size=10, id=n(6)),
        ),
        LOOKALIKE.id: moved(LOOKALIKE, video("Group clip", file_name="clip.mp4", size=10, id=n(3))),
        PUBLIC.id: moved(PUBLIC, video("Kitchen tour", file_name="kitchen.mp4", size=10, id=n(100))),
    }


def make_api() -> FakeApi:
    api = FakeApi([CHANNEL, PRIVATE, LOOKALIKE, BOT], histories(), public=[PUBLIC, STRANGER])
    api.invites = {
        "MemberCode": InviteLink(CHANNEL.id, CHANNEL.title),
        "StrangerCode": InviteLink(0, "Secret Society"),
    }
    return api


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeApp:
    install_fake_pipeline(monkeypatch)
    return FakeApp(make_settings(tmp_path), make_api())


def squeezed(value: object) -> str:
    """`value` without white space: long lines are wrapped by the console."""
    return "".join(str(value).split())


# ─── every form names its chat (and its post) ─────────────────


@pytest.mark.parametrize(
    ("typed", "chat", "post", "album"),
    [
        # a chat, by username or by link
        ("@photoclub", CHANNEL, 0, False),
        ("@PhotoClub", CHANNEL, 0, False),
        ("@photo_club_old", CHANNEL, 0, False),  # a second username of the chat
        ("t.me/photoclub", CHANNEL, 0, False),
        ("https://t.me/photoclub", CHANNEL, 0, False),
        ("http://t.me/photoclub", CHANNEL, 0, False),
        ("HTTPS://T.ME/PhotoClub/", CHANNEL, 0, False),
        ("https://telegram.me/photoclub", CHANNEL, 0, False),
        ("telegram.dog/photoclub", CHANNEL, 0, False),
        ("https://photoclub.t.me", CHANNEL, 0, False),
        ("https://t.me/s/photoclub", CHANNEL, 0, False),
        ("tg://resolve?domain=photoclub", CHANNEL, 0, False),
        ("TG:resolve?domain=photoclub", CHANNEL, 0, False),
        ("<https://t.me/photoclub>", CHANNEL, 0, False),
        ("  \t https://t.me/photoclub \r\n", CHANNEL, 0, False),
        (" < t.me/photoclub/ > ", CHANNEL, 0, False),
        ("https://t.me/c/1234567890", CHANNEL, 0, False),  # a private link without its post
        # a post
        ("https://t.me/photoclub/15", CHANNEL, 15, False),
        ("t.me/photoclub/15/", CHANNEL, 15, False),
        ("https://T.me/s/photoclub/15", CHANNEL, 15, False),
        ("https://t.me/photoclub/15?t=30", CHANNEL, 15, False),
        ("https://t.me/photoclub/3/15", CHANNEL, 15, False),  # in a forum topic
        ("https://t.me/photoclub/12", CHANNEL, 12, True),  # part of an album: the whole album
        ("https://t.me/photoclub/12?single", CHANNEL, 12, False),
        ("https://t.me/photoclub/12?t=5&single", CHANNEL, 12, False),
        ("https://t.me/photoclub/12?single&t=5", CHANNEL, 12, False),
        ("<HTTP://TELEGRAM.ME/photoclub/12/?single>", CHANNEL, 12, False),
        ("https://t.me/c/1234567890/15", CHANNEL, 15, False),
        ("https://t.me/c/1234567890/3/12", CHANNEL, 12, True),
        ("t.me/c/1234567890/12?single", CHANNEL, 12, False),
        ("tg://resolve?domain=photoclub&post=15", CHANNEL, 15, False),
        ("tg://resolve?post=12&domain=photoclub", CHANNEL, 12, True),
        ("tg://resolve?single&post=12&domain=photoclub", CHANNEL, 12, False),
        ("tg://privatepost?channel=1234567890&post=15", CHANNEL, 15, False),
        ("tg://privatepost?post=12&channel=1234567890", CHANNEL, 12, True),
        ("https://t.me/c/9876543210/6", PRIVATE, 6, False),
        # an invitation to a chat this account is in
        ("https://t.me/+MemberCode", CHANNEL, 0, False),
        ("t.me/joinchat/MemberCode", CHANNEL, 0, False),
        ("tg://join?invite=MemberCode", CHANNEL, 0, False),
        # a bot this account talks to
        ("@helper_bot", BOT, 0, False),
    ],
)
async def test_every_form_names_its_chat_and_post(
    app: FakeApp, typed: str, chat: Chat, post: int, album: bool
) -> None:
    resolved = await app.resolve_source(typed)
    assert resolved.chat == chat
    assert resolved.listed is True
    if post:
        assert resolved.post is not None and resolved.post.number == post
        assert resolved.post.album_id == (ALBUM if album else 0)
    else:
        assert resolved.post is None and resolved.only is None
    # TDLib decides what a link is; an @username goes straight to the username search.
    asked = [method for method, _ in app.fake_api.link_calls]
    if typed.strip().startswith("@"):
        assert asked == ["search_public_chat"]
    elif "t.me/c/1234567890" in typed and not post:
        assert asked == []  # TDLib has no such link: the number is the chat's id
    else:
        assert asked[0] == "link_type"


@pytest.mark.parametrize(
    "typed", ["@openkitchen", "https://t.me/openkitchen", "https://t.me/openkitchen/100"]
)
async def test_a_public_chat_is_read_without_joining_and_says_so(app: FakeApp, typed: str) -> None:
    resolved = await app.resolve_source(typed)
    assert resolved.chat == PUBLIC and resolved.listed is False
    assert resolved.notes() == [
        "Open Kitchen is not in your chat list: Telegram lets this account read it without "
        "joining it, and tgdl does not join."
    ]


async def test_titles_that_look_like_usernames_stay_titles(app: FakeApp) -> None:
    assert (await app.resolve_source("somechannel")).chat == LOOKALIKE
    assert (await app.resolve_chat("somechannel")) == LOOKALIKE
    assert (await app.resolve_chat("Photo Club")) == CHANNEL
    assert (await app.resolve_chat(str(PRIVATE.id))) == PRIVATE
    # Without "@" a username is a title like any other text: no chat is called that.
    with pytest.raises(ChatNotFoundError, match="No chat matches 'photoclub'"):
        await app.resolve_chat("photoclub")
    with pytest.raises(AmbiguousChatError):
        await app.resolve_chat("o")  # the ambiguity error is the one it always was
    assert app.fake_api.link_calls == []  # nothing was taken for a username or a link


async def test_an_at_sign_that_is_no_username_falls_back_to_the_titles(app: FakeApp) -> None:
    app.fake_api.chats.append(Chat(-1004440003333, "@home recipes", ChatKind.CHANNEL))
    assert (await app.resolve_chat("@home")).title == "@home recipes"


# ─── what cannot be used: one line each ───────────────────────


FAILURES = [
    (
        "@nobody_here",
        ChatNotFoundError,
        "No public chat has the username @nobody_here (Telegram: USERNAME_NOT_OCCUPIED).",
    ),
    (
        "https://t.me/nobody_here",
        ChatNotFoundError,
        "No public chat has the username @nobody_here (Telegram: USERNAME_NOT_OCCUPIED).",
    ),
    ("https://t.me/nobody_here/5", ChatNotFoundError, "No public chat has the username @nobody_here."),
    (
        "@someone_else",
        SourceError,
        "@someone_else is a user or a bot, not a channel or a group, and this account has no "
        "conversation with it: there is nothing to download from.",
    ),
    (
        "https://t.me/c/5550009999/7",
        SourceError,
        "https://t.me/c/5550009999/7 is a link to a private chat this account is not in. Join it in "
        "your Telegram app first; tgdl never joins a chat.",
    ),
    (
        "https://t.me/c/5550009999",
        SourceError,
        "https://t.me/c/5550009999 is a link to a private chat this account is not in. Join it in "
        "your Telegram app first; tgdl never joins a chat.",
    ),
    (
        "https://t.me/photoclub/999",
        SourceError,
        "Post 999 of Photo Club does not exist or was deleted (https://t.me/photoclub/999).",
    ),
    (
        "https://t.me/addstickers/Animals",
        SourceUsageError,
        "https://t.me/addstickers/Animals is a Telegram link of another kind (sticker set), not "
        "something to download from.",
    ),
    (
        "https://t.me/proxy?server=1.2.3.4&port=443&secret=abc",
        SourceUsageError,
        "https://t.me/proxy?server=1.2.3.4&port=443&secret=abc is a Telegram link of another kind "
        "(proxy), not something to download from.",
    ),
    (
        "https://t.me/helper_bot?start=abc",
        SourceUsageError,
        "https://t.me/helper_bot?start=abc is a Telegram link of another kind (bot start), not "
        "something to download from.",
    ),
    (
        "tg://resolve?domain=helper_bot&start=abc",
        SourceUsageError,
        "tg://resolve?domain=helper_bot&start=abc is a Telegram link of another kind (bot start), "
        "not something to download from.",
    ),
    (
        "https://t.me/photoclub/s/5",
        SourceUsageError,
        "https://t.me/photoclub/s/5 is a Telegram link of another kind (story), not something to "
        "download from.",
    ),
    (
        "tg://settings",
        SourceUsageError,
        "tg://settings is a Telegram link of another kind (unknown deep link), not something to "
        "download from.",
    ),
    (
        "https://t.me/photoclub/15?comment=3",
        SourceUsageError,
        "https://t.me/photoclub/15?comment=3 is a link to a comment below a post, not something to "
        "download from: comments are in another chat. Use the link of the post itself.",
    ),
    (
        "https://t.me/+ExpiredCode",
        SourceError,
        "That invite link does not work (Telegram: INVITE_HASH_EXPIRED).",
    ),
    (
        "https://t.me/+StrangerCode",
        SourceError,
        "That invite link is for “Secret Society”, which this account has not joined. Join it in your "
        "Telegram app first, then run tgdl again; tgdl never joins a chat.",
    ),
    (
        "https://t.me/",
        SourceUsageError,
        "https://t.me/ names no chat: a link looks like https://t.me/username or https://t.me/username/123.",
    ),
    (
        "https://t.me/c/1234567890/x",
        SourceUsageError,
        "Telegram does not read https://t.me/c/1234567890/x as one of its links (Telegram: Not Found).",
    ),
]


@pytest.mark.parametrize(("typed", "error", "message"), FAILURES)
async def test_each_failure_is_one_clear_line(
    app: FakeApp, typed: str, error: type[AppError], message: str
) -> None:
    with pytest.raises(error) as raised:
        await app.resolve_source(typed)
    assert str(raised.value) == message
    assert type(raised.value) is error

    async def main(a: App) -> int:
        await a.resolve_chat(typed)
        return 0

    code = await app.run(main)
    out = console_text(app.console)
    assert code == raised.value.exit_code == (EXIT_USAGE if error is not SourceError else EXIT_ERROR)
    assert squeezed(f"Error: {message}") in squeezed(out)
    assert "Traceback" not in out and "Unexpected error" not in out


async def test_invite_links_name_a_chat_only_when_the_account_is_in_it(app: FakeApp) -> None:
    assert (await app.resolve_source("https://t.me/+MemberCode")).chat == CHANNEL
    with pytest.raises(SourceError, match="Secret Society"):
        await app.resolve_source("https://t.me/joinchat/StrangerCode")
    asked = [method for method, _ in app.fake_api.link_calls]
    assert asked == ["link_type", "check_invite_link", "link_type", "check_invite_link"]
    # The fake API mirrors TdApi: there is no request that joins, so none could be sent.
    assert not [name for name in dir(app.fake_api) if "join" in name.lower()]


@pytest.mark.parametrize(
    "typed",
    [
        "https://t.me/c/3336669999",
        "https://t.me/c/3336669999/5",
        "tg://privatepost?channel=3336669999&post=5",
    ],
)
async def test_a_private_link_to_a_chat_this_account_left_says_so(app: FakeApp, typed: str) -> None:
    # TDLib still knows a private chat the account has left: getChat answers, and
    # getMessageLinkInfo names the chat, without the message the server no longer shows.
    app.fake_api.public.append(Chat(-1003336669999, "Left Behind", ChatKind.CHANNEL))
    with pytest.raises(SourceError) as raised:
        await app.resolve_source(typed)
    assert str(raised.value) == (
        f"{typed} is a link to a private chat this account is not in. Join it in your Telegram app "
        "first; tgdl never joins a chat."
    )


async def test_a_private_link_to_a_public_chat_is_read_without_joining(app: FakeApp) -> None:
    resolved = await app.resolve_source("https://t.me/c/7770002222/100")
    assert resolved.chat == PUBLIC and resolved.listed is False and resolved.post is not None


@pytest.mark.parametrize(
    ("chat", "invite"),
    [
        # `chatInviteLinkInfo.chat_id` is not 0 when the account can read the chat before
        # joining it: for `accessible_for` seconds, ...
        (Chat(-1006660007777, "Peek Club", ChatKind.SUPERGROUP), 300),
        # ... or for good, a public chat.
        (PUBLIC, 0),
    ],
)
async def test_an_invite_link_to_a_chat_this_account_is_not_in_names_no_chat(
    app: FakeApp, chat: Chat, invite: int
) -> None:
    if chat not in app.fake_api.public:
        app.fake_api.public.append(chat)  # TDLib knows the chat
    app.fake_api.invites["ReadableCode"] = InviteLink(chat.id, chat.title, accessible_for=invite)
    with pytest.raises(SourceError) as raised:
        await app.resolve_source("https://t.me/+ReadableCode")
    assert str(raised.value) == (
        f"That invite link is for “{chat.title}”, which this account has not joined. Join it in your "
        "Telegram app first, then run tgdl again; tgdl never joins a chat."
    )


# ─── a post link downloads that post ──────────────────────────


def run_cli(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *argv: str, api: FakeApi | None = None
) -> tuple[int, str, FakeApi, FakeManager, list[FakeClient]]:
    """`tgdl ...` end to end, with fakes below the App."""
    console = Console(file=io.StringIO(), width=220, force_terminal=False, color_system=None, record=True)
    import tgdl.log

    install_fake_pipeline(monkeypatch)
    monkeypatch.setattr(tgdl.log, "console", console)
    monkeypatch.setenv("TGDL_API_ID", "1")
    monkeypatch.setenv("TGDL_API_HASH", "0123456789abcdef0123456789abcdef")
    api = api or make_api()
    manager = FakeManager()
    clients: list[FakeClient] = []

    def new_client(self: App, settings: Any) -> FakeClient:
        clients.append(FakeClient())
        return clients[-1]

    monkeypatch.setattr(App, "_new_client", new_client)
    monkeypatch.setattr(App, "_new_api", lambda self, client: api)
    monkeypatch.setattr(App, "_new_manager", lambda self, api_: manager)
    code = cli.main(["--root", str(tmp_path), *argv])
    return code, console.export_text(), api, manager, clients


def full_layout(tmp_path: Path, chat: Chat) -> dict[int, str]:
    """Where every file of `chat` lands in a download of the whole channel."""
    from tgdl.store.manifest import Manifest

    manifest = Manifest.load(meta_dir(tmp_path / "export" / str(chat.id)))
    return {record.msg_id: record.path for record in manifest.records}


def test_a_post_link_downloads_that_post_where_a_full_download_puts_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    code, out, _, manager, _ = run_cli(monkeypatch, tmp_path, "download", "https://t.me/photoclub/15", "-y")
    assert code == EXIT_OK, out
    assert manager.runs == [[n(15)]]
    assert "Selection: message 15 — 1 of 5 pending files matches" in out
    out_dir = tmp_path / "export" / str(CHANNEL.id)
    assert (out_dir / "Outro" / "outro.mp4").is_file()
    # The whole channel was indexed: a later full download puts the other files beside it.
    code, out, _, manager, _ = run_cli(monkeypatch, tmp_path / "full", "download", "Photo Club", "-y")
    assert full_layout(tmp_path / "full", CHANNEL)[n(15)] == "Outro/outro.mp4"


@pytest.mark.parametrize(
    ("link", "downloaded"),
    [
        ("https://t.me/photoclub/12", [11, 12, 13]),  # the post and the rest of its album
        ("https://t.me/photoclub/11", [11, 12, 13]),
        ("https://t.me/photoclub/12?single", [12]),  # the post alone
        ("https://t.me/c/1234567890/13?single", [13]),
        ("tg://privatepost?channel=1234567890&post=13", [11, 12, 13]),
    ],
)
def test_a_post_link_takes_its_album_unless_single(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, link: str, downloaded: list[int]
) -> None:
    code, out, _, manager, _ = run_cli(monkeypatch, tmp_path, "download", link, "--yes")
    assert code == EXIT_OK, out
    assert manager.runs == [[n(number) for number in downloaded]]


@pytest.mark.parametrize(
    "link",
    [
        "https://t.me/photoclub/0",
        "https://t.me/photoclub/+15",
        "https://t.me/photoclub/-15",
        "https://t.me/photoclub/１５",  # full-width digits
        "https://t.me/photoclub/0/15",
        "tg://resolve?domain=photoclub&POST=15",
    ],
)
def test_a_post_link_telegram_reads_as_the_whole_chat_downloads_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, link: str
) -> None:
    # TDLib reads a username followed by what it cannot read as the public chat itself: that
    # is not a reason to download the whole channel the user wanted one post of.
    code, out, _, manager, _ = run_cli(monkeypatch, tmp_path, "download", link, "--yes")
    assert code == EXIT_USAGE, out
    assert manager.runs == []
    assert squeezed("Telegram reads it as the whole chat @photoclub") in squeezed(out)


@pytest.mark.parametrize(
    "link",
    [
        "https://t.me/photoclub/15?comment=3",
        "https://t.me/photoclub/15.?comment=3",  # TDLib reads the post as 15 all the same
        "https://t.me/photoclub/15)?comment=3",
        "https://t.me/photoclub/15?single&comment=3&comment=9",
    ],
)
def test_a_comment_link_never_downloads_from_the_discussion_group(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, link: str
) -> None:
    api = make_api()
    api.discussions[CHANNEL.id] = LOOKALIKE  # TDLib answers with the comment, in that chat
    code, out, _, manager, _ = run_cli(monkeypatch, tmp_path, "download", link, "--yes", api=api)
    assert code == EXIT_USAGE, out
    assert squeezed("is a link to a comment below a post") in squeezed(out)
    assert manager.runs == [] and api.fetch_calls == []


def test_the_options_of_a_link_are_read_as_telegram_reads_them(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # TDLib reads `single` as it is written: `?SINGLE` is no option, and the link stands for
    # the album, of which --messages takes 11. Nothing contradicts the link.
    code, out, _, manager, _ = run_cli(
        monkeypatch, tmp_path, "download", "https://t.me/photoclub/12?SINGLE", "--messages", "11", "-y"
    )
    assert code == EXIT_OK, out
    assert manager.runs == [[n(11)]]


def test_a_repeated_option_of_a_link_is_read_as_telegram_reads_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # TDLib takes the first `domain`: the channel on the disk is not the one the link names.
    cache_channel(tmp_path, CHANNEL, CHANNEL.usernames)
    code, out, api, _, clients = run_cli(
        monkeypatch,
        tmp_path,
        "export",
        "tg://resolve?domain=openkitchen&domain=photoclub",
        "--format",
        "json",
    )
    assert code == EXIT_OK, out
    assert len(clients) == 1 and api.link_calls[-1] == ("search_public_chat", "openkitchen")
    assert (tmp_path / "export" / str(PUBLIC.id) / "index.json").is_file()
    assert not (tmp_path / "export" / str(CHANNEL.id) / "index.json").exists()


def test_several_post_links_of_one_chat_are_one_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    code, out, api, manager, _ = run_cli(
        monkeypatch,
        tmp_path,
        "download",
        "https://t.me/photoclub/15",
        "tg://resolve?domain=photoclub&post=10",
        "https://t.me/c/1234567890/12?single",
        "-y",
    )
    assert code == EXIT_OK, out
    assert manager.runs == [[n(10), n(12), n(15)]]
    assert out.count("Selection:") == 1 and [chat for chat, _ in api.fetch_calls] == [CHANNEL.id]
    assert "posts 15, 10, 12" in out  # what the plan says before it starts


def test_a_post_named_alone_and_with_its_album_is_named_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    code, out, _, manager, _ = run_cli(
        monkeypatch,
        tmp_path,
        "download",
        "https://t.me/photoclub/12?single",
        "https://t.me/photoclub/12",
        "-y",
    )
    assert code == EXIT_OK, out
    assert manager.runs == [[n(11), n(12), n(13)]]  # the union: the album
    assert "post 12 and its album" in out and "posts 12, 12" not in out


def test_a_whole_chat_and_one_of_its_posts_is_the_whole_chat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    code, out, _, manager, _ = run_cli(
        monkeypatch, tmp_path, "download", "https://t.me/photoclub/15", "@PhotoClub", "-y"
    )
    assert code == EXIT_OK, out
    assert manager.runs == [[n(10), n(11), n(12), n(13), n(15)]]
    assert "Selection:" not in out


def test_every_other_option_must_hold_for_a_post_link(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    code, out, _, manager, _ = run_cli(
        monkeypatch, tmp_path, "download", "https://t.me/photoclub/12", "--name", "*.pdf", "-y"
    )
    assert code == EXIT_OK, out
    assert manager.runs == [[n(13)]]
    code, out, _, manager, _ = run_cli(
        monkeypatch, tmp_path / "2", "download", "https://t.me/photoclub/12", "--messages", "12-20", "-y"
    )
    assert manager.runs == [[n(12), n(13)]]  # 11 is in the album, but --messages leaves it out


def test_a_post_link_that_messages_rules_out_is_a_usage_error_before_anything_starts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as stopped:
        run_cli(monkeypatch, tmp_path, "download", "https://t.me/photoclub/15", "--messages", "100-200", "-y")
    assert stopped.value.code == EXIT_USAGE
    error = squeezed(capsys.readouterr().err)
    assert (
        squeezed(
            "--messages leaves out post 15 of https://t.me/photoclub/15, nor any message of an album it "
            "is part of: nothing could be downloaded from that link"
        )
        in error
    )
    assert not (tmp_path / "data").exists()  # no App, no session, no log


def test_once_telegram_tells_the_post_is_alone_the_contradiction_is_still_a_usage_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 16 could be in an album with 15: only Telegram can say it is not.
    code, out, api, manager, _ = run_cli(
        monkeypatch, tmp_path, "download", "https://t.me/photoclub/15", "--messages", "16", "-y"
    )
    assert code == EXIT_USAGE, out
    assert "Error: --messages leaves out post 15: nothing could be downloaded from that link" in out
    assert manager.runs == [] and api.fetch_calls == []


def test_a_post_without_a_file_says_why(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    code, out, _, manager, _ = run_cli(monkeypatch, tmp_path, "download", "https://t.me/photoclub/14", "-y")
    assert code == EXIT_OK, out  # nothing to download is not an error, as for any selection
    assert manager.runs == []
    assert "Selection: message 14 — no file matches it (0 of 5 pending)" in out
    assert "Nothing to download from post 14: it has no file, only text." in out


def test_a_post_whose_file_type_is_not_chosen_says_why(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    code, out, _, manager, _ = run_cli(
        monkeypatch, tmp_path, "download", "https://t.me/photoclub/15", "--types", "pdf", "-y"
    )
    assert code == EXIT_OK, out
    assert manager.runs == []
    assert "Nothing to download from post 15: the file types chosen leave out its video." in out


async def test_without_yes_the_page_opens_with_the_post_chosen(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    seen: list[list[str]] = []
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("choose_media_filter", MediaFilter.all()),
            ("select", lambda m, c: (seen.append([getattr(x, "title", "") for x in c]), BACK)[1]),
        ],
    )
    code = await download_sources(app, ["https://t.me/photoclub/12"], DownloadOptions())
    assert code == EXIT_OK and not script.answers
    assert seen[0][0].startswith("Download the 3 chosen files")
    assert app.fake_manager.runs == []


# ─── several sources ──────────────────────────────────────────


def test_with_yes_a_source_that_fails_does_not_stop_the_others(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    code, out, _, manager, clients = run_cli(
        monkeypatch,
        tmp_path,
        "download",
        "@photoclub",
        "@nobody_here",
        "Private Notes",
        "https://t.me/addstickers/Animals",
        "--yes",
    )
    assert code == EXIT_ERROR, out
    assert manager.runs == [[n(10), n(11), n(12), n(13), n(15)], [n(5), n(6)]]
    assert len(clients) == 1  # one TDLib client for the whole command
    # Every unusable source is reported before anything is downloaded.
    assert out.index("2 sources cannot be used") < out.index("Going on with the 2 chats that can be used")
    assert out.index("Going on with") < out.index("Photo Club ─")  # before the first chat starts
    summary = out[out.index("Summary") :]
    for line in ("Photo Club", "Private Notes", "@nobody_here", "https://t.me/addstickers/Animals"):
        assert line in summary
    assert squeezed("No public chat has the username @nobody_here") in squeezed(summary)


def test_with_yes_a_chat_that_fails_is_reported_and_the_next_goes_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from tgdl.tdlib.client import TdError

    api = make_api()
    real_fetch = api.fetch_history

    async def fetch(chat_id: int, **kwargs: Any) -> list[Message]:
        if chat_id == CHANNEL.id:
            raise TdError(400, "CHANNEL_PRIVATE")
        return await real_fetch(chat_id, **kwargs)

    api.fetch_history = fetch  # type: ignore[method-assign]
    code, out, _, manager, _ = run_cli(
        monkeypatch, tmp_path, "download", "@photoclub", "https://t.me/c/9876543210/6", "-y", api=api
    )
    assert code == EXIT_ERROR, out
    assert manager.runs == [[n(6)]]
    summary = squeezed(out[out.index("Summary") :])
    assert squeezed("error: Telegram error 400: CHANNEL_PRIVATE") in summary


async def test_with_yes_failed_files_make_the_exit_code_1(app: FakeApp) -> None:
    app.fake_manager.fail = {n(5)}
    app.interactive = False
    code = await download_sources(
        app, ["@photoclub", "Private Notes"], DownloadOptions(media_filter=MediaFilter.all(), yes=True)
    )
    assert code == EXIT_ERROR
    out = console_text(app.console)
    rows = [line for line in out[out.index("Summary") :].splitlines() if "│" in line]
    assert any("Photo Club" in row and "5" in row and " 0 " in row for row in rows)
    assert any("Private Notes" in row and " 1 " in row for row in rows)


async def test_ctrl_c_stops_the_run_with_the_interrupted_code(app: FakeApp) -> None:
    app.fake_manager.block = True
    app.interactive = False

    async def main(a: App) -> int:
        task = asyncio.create_task(
            download_sources(
                a, ["Photo Club", "Private Notes"], DownloadOptions(media_filter=MediaFilter.all(), yes=True)
            )
        )
        while not app.fake_manager.runs:
            await asyncio.sleep(0)
        await asyncio.sleep(0)
        a.interrupts.dispatch()  # Ctrl+C: the download is cancelled gracefully
        return await task

    assert await app.run(main) == EXIT_INTERRUPTED
    out = console_text(app.console)
    summary = out[out.index("Summary") :]
    assert "cancelled" in summary and "not started" in summary
    assert len(app.fake_manager.runs) == 1


def test_the_same_chat_named_in_several_ways_is_downloaded_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    code, out, _, manager, _ = run_cli(
        monkeypatch,
        tmp_path,
        "download",
        "@photoclub",
        "https://t.me/photoclub",
        "Photo Club",
        str(CHANNEL.id),
        "https://t.me/+MemberCode",
        "-y",
    )
    assert code == EXIT_OK, out
    assert len(manager.runs) == 1
    assert "named by 5 sources" in out


async def test_without_yes_several_sources_are_the_batch_of_the_menu(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    script = ScriptedPrompts(
        monkeypatch,
        [("select", "auto"), ("choose_media_filter", MediaFilter.all())],  # the questions of the batch
    )
    code = await download_sources(
        app, ["https://t.me/photoclub/12?single", "@openkitchen"], DownloadOptions()
    )
    assert code == EXIT_OK and not script.answers
    assert app.fake_manager.runs == [[n(12)], [n(100)]]
    out = console_text(app.console)
    assert "Batch summary" in out
    assert "not in your chat list: read without joining" in out


@pytest.mark.parametrize(
    ("go_on", "runs", "code"), [(False, [], EXIT_ERROR), (True, [[n(5), n(6)]], EXIT_ERROR)]
)
async def test_without_yes_the_user_decides_whether_to_go_on_without_the_unusable_sources(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp, go_on: bool, runs: list[list[int]], code: int
) -> None:
    answers: list[tuple[str, Any]] = [("confirm", go_on)]
    if go_on:
        answers += [("choose_media_filter", MediaFilter.all()), ("select", "all"), ("confirm", True)]
        answers += [("select", BACK)]
    script = ScriptedPrompts(monkeypatch, answers)
    result = await download_sources(app, ["@nobody_here", "Private Notes"], DownloadOptions())
    assert result == code and not script.answers
    assert app.fake_manager.runs == runs
    confirm = next(message for kind, message, _ in script.calls if kind == "confirm")
    assert confirm == "Go on with the 1 chat that can be used?"


async def test_a_drive_folder_cannot_be_shared_by_several_chats(app: FakeApp) -> None:
    app.drive_folder_choice = "Shared/Folder"
    with pytest.raises(SourceUsageError, match="--drive-folder names the folder of one chat"):
        await download_sources(app, ["@photoclub", "Private Notes"], DownloadOptions(yes=True))
    assert app.fake_manager.runs == []


# ─── --from-file ──────────────────────────────────────────────


def test_sources_from_a_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    listing = tmp_path / "sources.txt"
    listing.write_bytes(
        b"\xef\xbb\xbf# my channels\r\n"
        b"Private Notes\r\n"
        b"\r\n"
        b"   https://t.me/photoclub/15   \r\n"
        b"#@openkitchen\r\n"
        b"private notes\r\n"  # the same source again
        b"https://t.me/c/9876543210\r\n"  # the same chat again, by another form
    )
    code, out, _, manager, _ = run_cli(monkeypatch, tmp_path, "download", "--from-file", str(listing), "-y")
    assert code == EXIT_OK, out
    assert manager.runs == [[n(5), n(6)], [n(15)]]  # in the order of the file
    assert "Kitchen" not in out  # the commented line


def test_typed_sources_come_before_those_of_the_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    listing = tmp_path / "sources.txt"
    listing.write_text("Private Notes\n@PHOTOCLUB\n", encoding="utf-8")
    code, out, _, manager, _ = run_cli(
        monkeypatch, tmp_path, "download", "@photoclub", "--from-file", str(listing), "-y"
    )
    assert code == EXIT_OK, out
    assert [run[0] for run in manager.runs] == [n(10), n(5)]


def test_sources_from_standard_input(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class Stdin:
        buffer = io.BytesIO(b"\xef\xbb\xbf@openkitchen\r\n# skipped\r\nhttps://t.me/c/9876543210/6\r\n")

    monkeypatch.setattr("sys.stdin", Stdin())
    code, out, _, manager, _ = run_cli(monkeypatch, tmp_path, "download", "--from-file", "-", "--yes")
    assert code == EXIT_OK, out
    assert manager.runs == [[n(100)], [n(6)]]


def test_standard_input_without_yes_is_a_usage_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as stopped:
        run_cli(monkeypatch, tmp_path, "download", "--from-file", "-")
    assert stopped.value.code == EXIT_USAGE
    assert "no question can be asked: add --yes" in capsys.readouterr().err


def test_no_source_at_all_is_a_usage_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as stopped:
        run_cli(monkeypatch, tmp_path, "download", "--yes")
    assert stopped.value.code == EXIT_USAGE
    assert "no source given" in capsys.readouterr().err


# ─── the menu: paste a link or an @username ───────────────────


async def test_the_menu_takes_a_pasted_post_link(monkeypatch: pytest.MonkeyPatch, app: FakeApp) -> None:
    seen: list[list[str]] = []
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("choose_chat", PASTE),
            ("text", "  <https://t.me/photoclub/12>  "),
            ("choose_media_filter", MediaFilter.all()),
            ("select", lambda m, c: (seen.append([getattr(x, "title", "") for x in c]), "chosen")[1]),
            ("confirm", True),
            ("select", BACK),
            ("choose_chat", None),
        ],
    )
    await flows.download_flow(app)
    assert not script.answers
    assert seen[0][0].startswith("Download the 3 chosen files")
    assert app.fake_manager.runs == [[n(11), n(12), n(13)]]
    paste = next(c for kind, _, c in script.calls if kind == "choose_chat")
    assert paste == [CHANNEL, PRIVATE, LOOKALIKE, BOT]  # the chats are listed as ever


async def test_the_paste_page_goes_back_and_explains(monkeypatch: pytest.MonkeyPatch, app: FakeApp) -> None:
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("choose_chat", PASTE),
            ("text", PromptBack),  # Esc: the list again
            ("choose_chat", PASTE),
            ("text", "@nobody_here"),  # cannot be used: said on the page, asked again
            ("text", lambda m, c: "https://t.me/proxy?server=x"),
            ("text", ""),  # nothing typed: the list again
            ("choose_chat", PASTE),
            ("text", "@openkitchen"),
            ("choose_media_filter", PromptBack),  # Esc in the channel: the list again
            ("choose_chat", None),
        ],
    )
    await flows.download_flow(app)
    assert not script.answers
    out = console_text(app.console)
    assert squeezed(
        "✖ No public chat has the username @nobody_here (Telegram: USERNAME_NOT_OCCUPIED)."
    ) in squeezed(out)
    assert squeezed("is a Telegram link of another kind (proxy)") in squeezed(out)
    assert "Open Kitchen is not in your chat list" in out
    texts = [kind for kind, _, _ in script.calls if kind == "text"]
    assert len(texts) == 5
    assert app.fake_api.fetch_calls == []


async def test_the_batch_takes_pasted_links(monkeypatch: pytest.MonkeyPatch, app: FakeApp) -> None:
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("choose_chats", [PASTE]),
            ("text", "@openkitchen @nobody_here"),  # every one must resolve: asked again
            ("text", PromptBack),  # Esc: the list again
            ("choose_chats", [PRIVATE, PASTE]),
            ("text", "https://t.me/photoclub/15, @openkitchen"),
            ("select", "auto"),
            ("choose_media_filter", MediaFilter.all()),
        ],
    )
    results = await flows.batch_flow(app)
    assert not script.answers
    assert [chat.title for chat, _ in results] == ["Private Notes", "Photo Club", "Open Kitchen"]
    assert app.fake_manager.runs == [[n(5), n(6)], [n(15)], [n(100)]]
    out = console_text(app.console)
    assert squeezed("✖ @nobody_here  No public chat has the username @nobody_here") in squeezed(out)


async def test_a_chat_picked_whole_after_going_back_forgets_its_pasted_post(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("choose_chats", [PASTE]),
            ("text", "https://t.me/photoclub/15"),
            ("select", BACK),  # Esc at the mode: the chats again
            ("choose_chats", [CHANNEL]),  # the whole chat this time, from the list
            ("select", "auto"),
            ("choose_media_filter", MediaFilter.all()),
        ],
    )
    await flows.batch_flow(app)
    assert not script.answers
    assert app.fake_manager.runs == [[n(10), n(11), n(12), n(13), n(15)]]


async def test_a_chat_pasted_whole_after_going_back_forgets_its_pasted_post(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("choose_chats", [PASTE]),
            ("text", "https://t.me/photoclub/15"),
            ("select", BACK),
            ("choose_chats", [PASTE]),
            ("text", "@photoclub"),
            ("select", "auto"),
            ("choose_media_filter", MediaFilter.all()),
        ],
    )
    await flows.batch_flow(app)
    assert not script.answers
    assert app.fake_manager.runs == [[n(10), n(11), n(12), n(13), n(15)]]


# ─── everywhere CHAT is taken ─────────────────────────────────


def cache_channel(tmp_path: Path, chat: Chat, usernames: tuple[str, ...]) -> None:
    messages = histories()[chat.id]
    cache = MessageCache(meta_dir(tmp_path / "export" / str(chat.id)))
    cache.save(ChannelInfo(chat_id=chat.id, title=chat.title, usernames=usernames), messages)


@pytest.mark.parametrize(
    "typed",
    [
        "@photoclub",
        "@Photo_Club_Old",
        "https://t.me/photoclub",
        "t.me/s/photoclub/15",
        "tg://resolve?domain=photoclub&post=15",
        "https://t.me/c/1234567890/15",
        "tg://privatepost?channel=1234567890&post=15",
    ],
)
def test_offline_commands_stay_offline_for_a_channel_on_the_disk(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, typed: str
) -> None:
    cache_channel(tmp_path, CHANNEL, CHANNEL.usernames)
    code, out, api, _, clients = run_cli(monkeypatch, tmp_path, "export", typed, "--format", "json")
    assert code == EXIT_OK, out
    assert clients == [] and api.link_calls == []  # not connected
    assert (tmp_path / "export" / str(CHANNEL.id) / "index.json").is_file()
    if "15" in typed:
        assert "The link is to post 15; this command works on its whole chat, Photo Club." in out


def test_an_unknown_username_connects_as_an_unknown_title_does(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cache_channel(tmp_path, CHANNEL, ())  # a cache written before usernames were kept
    code, out, api, _, clients = run_cli(monkeypatch, tmp_path, "export", "@photoclub", "--format", "json")
    assert code == EXIT_OK, out
    assert len(clients) == 1 and api.link_calls == [("search_public_chat", "photoclub")]


def test_search_takes_a_username_offline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cache_channel(tmp_path, CHANNEL, CHANNEL.usernames)
    code, out, _, _, clients = run_cli(monkeypatch, tmp_path, "search", "anything", "--chat", "@photoclub")
    assert clients == [] and "Error" not in out
    code, out, _, _, clients = run_cli(monkeypatch, tmp_path, "search", "anything", "--chat", "@nobody_here")
    assert code == EXIT_USAGE and "No downloaded channel matches '@nobody_here'" in out


def test_two_downloaded_channels_with_one_username_are_ambiguous_offline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cache_channel(tmp_path, CHANNEL, ("photoclub",))
    cache_channel(tmp_path, PRIVATE, ("photoclub",))  # it had the username when it was downloaded
    code, out, _, _, clients = run_cli(monkeypatch, tmp_path, "search", "anything", "--chat", "@photoclub")
    assert code == EXIT_USAGE and clients == []
    assert "2 chats match '@photoclub'" in out
    assert "Photo Club" in out and "Private Notes" in out


def test_dump_takes_a_post_link_and_says_it_dumps_the_chat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    target = tmp_path / "dump.json"
    code, out, _, _, _ = run_cli(
        monkeypatch, tmp_path, "dump", "https://t.me/openkitchen/100", "-o", str(target)
    )
    assert code == EXIT_OK, out
    assert target.is_file()
    assert "Open Kitchen is not in your chat list" in out
    assert "The link is to post 100; this command works on its whole chat, Open Kitchen." in out


def test_chats_shows_usernames(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    code, out, _, _, _ = run_cli(monkeypatch, tmp_path, "chats")
    assert code == EXIT_OK
    row = next(line for line in out.splitlines() if "Photo Club" in line)
    assert "@photoclub" in row and "photo_club_old" not in row
    code, out, _, _, _ = run_cli(monkeypatch, tmp_path, "chats", "--filter", "@HELPER")
    assert "Helper Bot" in out and "Photo Club" not in out
    code, out, _, _, _ = run_cli(monkeypatch, tmp_path, "chats", "--filter", "club_old")
    assert "Photo Club" in out and "Helper Bot" not in out  # any of its usernames


# ─── hostile text ─────────────────────────────────────────────

HOSTILE = [
    "@[bold]x[/bold]",
    "https://t.me/[red]x[/red]",
    "https://t.me/photoclub/999\u202e",
    "https://t.me/c/5550009999/7?[/]",
    "tg://[link]x",
    "https://t.me/+[b]Code",
    "@" + "a" * 100_000,
    "https://t.me/photoclub/" + "9" * 5000,
    "https://t.me/photoclub\x1b[2J",
    "https://t.me/?[bold]x",  # names no chat
    "https://t.me/photoclub/15?comment=[b]1\u202e",  # a comment
    "https://t.me/addstickers/[red]x[/red]\u2066",  # another kind
]


@pytest.mark.parametrize("typed", HOSTILE)
async def test_hostile_text_is_shown_as_typed_and_harmless(app: FakeApp, typed: str) -> None:
    async def main(a: App) -> int:
        await a.resolve_chat(typed)
        return 0

    code = await app.run(main)
    out = console_text(app.console)
    assert code in (EXIT_USAGE, EXIT_ERROR)
    assert "Traceback" not in out and "Unexpected error" not in out
    assert "\x1b" not in out and "\u202e" not in out
    assert len(out) < 1200  # cut, not printed whole
    if "+" not in typed:  # an invite link is not repeated: it is a key to its chat
        for part in ("[bold]", "[/bold]", "[red]", "[/red]", "[/]", "[link]"):
            if part in typed:
                assert part in out  # not read as markup


async def test_hostile_titles_and_sources_in_the_tables(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    app.fake_api.invites["Evil"] = InviteLink(0, "[bold]Evil[/bold] \x1b[31mclub\u202e")
    app.fake_api.public.append(
        Chat(-1003330004444, "[red]Loud[/red]\u2067", ChatKind.CHANNEL, usernames=("loud_one",))
    )
    app.interactive = False
    code = await download_sources(
        app,
        [
            "https://t.me/+Evil",
            "@loud_one",
            "@[x]bad\x07",
            "https://t.me/[i]x[/i]/1",
            "https://t.me/loud_one/5",
        ],
        DownloadOptions(media_filter=MediaFilter.all(), yes=True),
    )
    assert code == EXIT_ERROR
    out = console_text(app.console)
    assert "[bold]Evil[/bold]" in squeezed(out) and "\x1b" not in out and "\u202e" not in out
    assert "[red]Loud[/red]" in out and "\x07" not in out
    assert "[i]x[/i]" in squeezed(out)
    assert squeezed("Post 5 of [red]Loud[/red]\ufffd does not exist or was deleted") in squeezed(out)
    tables = out[: out.index("Going on with")] + out[out.index("Summary") :]  # what this feature prints
    assert "[red]Loud[/red]\ufffd" in tables and "\u2067" not in tables


async def test_an_invite_link_is_not_repeated_in_the_tables(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    app.interactive = False
    code = await download_sources(
        app,
        ["https://t.me/+StrangerCode", "tg://join?invite=ExpiredCode", "@photoclub"],
        DownloadOptions(media_filter=MediaFilter.all(), yes=True),
    )
    assert code == EXIT_ERROR
    out = console_text(app.console)
    assert "Secret Society" in out  # the reason is there ...
    assert "StrangerCode" not in out and "ExpiredCode" not in out  # ... the keys are not
    assert "https://t.me/+Stra…" in out and "tg://join?invite=Expi…" in out  # which ones they were
    # The menu's page for several links says which one cannot be used the same way.
    ScriptedPrompts(
        monkeypatch,
        [
            ("choose_chats", [PASTE]),
            ("text", "https://t.me/+StrangerCode"),  # cannot be used: said, asked again
            ("text", ""),  # back to the list
            ("choose_chats", []),  # and out
        ],
    )
    await flows.batch_flow(app)
    out = console_text(app.console)
    assert "StrangerCode" not in out and "https://t.me/+Stra…" in out


async def test_a_telegram_error_text_is_quoted_harmlessly(app: FakeApp) -> None:
    from tgdl.tdlib.client import TdError

    async def refuse(url: str) -> Any:
        raise TdError(400, "[bold]MESSAGE_ID_INVALID[/bold]\x1b")

    app.fake_api.message_link_info = refuse  # type: ignore[method-assign]
    with pytest.raises(SourceError) as raised:
        await app.resolve_source("https://t.me/photoclub/15")
    assert str(raised.value) == (
        "Telegram cannot open https://t.me/photoclub/15 (Telegram: [bold]MESSAGE_ID_INVALID[/bold]\ufffd)."
    )


def test_a_name_pattern_in_the_explanation_is_not_markup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    code, out, _, manager, _ = run_cli(
        monkeypatch, tmp_path, "download", "https://t.me/photoclub/15", "--name", "[bold]*.pdf", "-y"
    )
    assert code == EXIT_OK and manager.runs == []
    assert (
        'Nothing to download from post 15: the other options (name "[bold]*.pdf") leave out its file.' in out
    )


async def test_the_paste_page_shows_hostile_text_as_typed(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("choose_chat", PASTE),
            ("text", "https://t.me/[b]x[/b]\u202e"),
            ("text", ""),
            ("choose_chat", None),
        ],
    )
    await flows.download_flow(app)
    assert not script.answers
    out = console_text(app.console)
    assert squeezed("Telegram does not read https://t.me/[b]x[/b]\ufffd as one of its links") in squeezed(out)
    assert "\u202e" not in out


def test_the_fake_api_mirrors_the_link_requests_of_tdapi() -> None:
    import inspect

    from tgdl.tdlib.api import TdApi

    for name in ("search_public_chat", "link_type", "message_link_info", "check_invite_link", "get_chat"):
        real, fake = getattr(TdApi, name), getattr(FakeApi, name)
        assert inspect.iscoroutinefunction(fake), name
        assert list(inspect.signature(fake).parameters) == list(inspect.signature(real).parameters), name
