"""Convert raw TDLib JSON objects into the shared models.

Port of ``core/messages.js`` (file extraction, largest photo size, extension rules) extended
with entities, albums, replies, forum topics, pinned flag, forward origin, ``remote.unique_id``,
original file names and durations. Every accessor tolerates missing fields.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from tgdl.models import Chat, ChatKind, LinkButton, Media, MediaKind, Message, TextEntity

#: TDLib content type → media kind.
CONTENT_KINDS: dict[str, MediaKind] = {
    "messagePhoto": MediaKind.PHOTO,
    "messageVideo": MediaKind.VIDEO,
    "messageVideoNote": MediaKind.VIDEO_NOTE,
    "messageAnimation": MediaKind.ANIMATION,
    "messageAudio": MediaKind.AUDIO,
    "messageVoiceNote": MediaKind.VOICE,
    "messageDocument": MediaKind.DOCUMENT,
    "messageSticker": MediaKind.STICKER,
}

#: (content field, file field) holding the downloadable ``file`` for each content type.
_FILE_PATH: dict[str, tuple[str, str]] = {
    "messageVideo": ("video", "video"),
    "messageVideoNote": ("video_note", "video"),
    "messageAnimation": ("animation", "animation"),
    "messageAudio": ("audio", "audio"),
    "messageVoiceNote": ("voice_note", "voice"),
    "messageDocument": ("document", "document"),
    "messageSticker": ("sticker", "sticker"),
}

#: MIME subtypes whose literal value is a poor file extension.
_MIME_SUBTYPE_EXT: dict[str, str] = {
    "quicktime": "mov",
    "x-matroska": "mkv",
    "x-msvideo": "avi",
    "x-ms-wmv": "wmv",
    "x-flv": "flv",
    "3gpp": "3gp",
    "mpeg": "mp3",  # audio/mpeg; video/mpeg is handled below
    "x-m4a": "m4a",
    "x-wav": "wav",
    "vnd.wave": "wav",
    "x-flac": "flac",
    "x-tgsticker": "tgs",
    "vnd.rar": "rar",
    "x-rar-compressed": "rar",
    "x-rar": "rar",
    "x-zip-compressed": "zip",
    "x-7z-compressed": "7z",
    "x-tar": "tar",
    "gzip": "gz",
    "x-gzip": "gz",
    "x-bzip2": "bz2",
    "octet-stream": "bin",
    "msword": "doc",
    "vnd.ms-excel": "xls",
    "vnd.ms-powerpoint": "ppt",
    "vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
    "vnd.android.package-archive": "apk",
    "x-python": "py",
    "x-python-script": "py",
    "plain": "txt",
    "javascript": "js",
    "svg+xml": "svg",
    "x-subrip": "srt",
    "epub+zip": "epub",
    "x-mobipocket-ebook": "mobi",
}

_EXT_RE = re.compile(r"[0-9a-z]{1,5}")


def _int(value: Any, default: int = 0) -> int:
    """TDLib int64 values arrive as strings; int53 values as numbers."""
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _obj(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _type(value: Any) -> str:
    return str(_obj(value).get("@type", ""))


def _mime_ext(mime: str | None, default: str, *, audio: bool = False) -> str:
    """Extension from a MIME type (Node: ``mime.split("/")[1] || default``), cleaned up."""
    if not mime or "/" not in mime:
        return default
    major, _, subtype = mime.lower().partition("/")
    subtype = subtype.split(";", 1)[0].strip()
    if not subtype:
        return default
    if subtype == "mpeg" and major == "video":
        return "mpg"
    if subtype == "mp4" and (audio or major == "audio"):
        return "m4a"
    if subtype in _MIME_SUBTYPE_EXT:
        return _MIME_SUBTYPE_EXT[subtype]
    if _EXT_RE.fullmatch(subtype):
        return subtype
    return default


def file_name_ext(file_name: str | None) -> str | None:
    """Extension of an original file name: text after the last dot, ≤5 chars (Node rule)."""
    if not file_name:
        return None
    dot = file_name.rfind(".")
    if dot <= 0:
        return None
    ext = file_name[dot + 1 :].strip().lower()
    return ext if _EXT_RE.fullmatch(ext) else None


def _largest_photo_file(photo: dict[str, Any]) -> dict[str, Any] | None:
    sizes = [s for s in photo.get("sizes") or () if isinstance(s, dict) and _obj(s.get("photo"))]
    if not sizes:
        return None
    # TDLib lists sizes from smallest to largest; pick by area and size to be safe.
    best = max(
        enumerate(sizes),
        key=lambda p: (
            _int(p[1].get("width")) * _int(p[1].get("height")),
            _int(_obj(p[1].get("photo")).get("size")),
            p[0],
        ),
    )[1]
    return _obj(best.get("photo"))


def _file_of(content: dict[str, Any]) -> dict[str, Any] | None:
    ctype = _type(content)
    if ctype == "messagePhoto":
        return _largest_photo_file(_obj(content.get("photo")))
    path = _FILE_PATH.get(ctype)
    if path is None:
        return None
    holder = _obj(content.get(path[0]))
    file = _obj(holder.get(path[1]))
    return file or None


def _ext_and_mime(ctype: str, holder: dict[str, Any]) -> tuple[str, str | None]:
    mime = holder.get("mime_type") or None
    match ctype:
        case "messagePhoto":
            return "jpg", "image/jpeg"
        case "messageVideo":
            return _mime_ext(mime, "mp4"), mime
        case "messageVideoNote":
            return "mp4", "video/mp4"
        case "messageAnimation":
            return _mime_ext(mime, "gif"), mime
        case "messageAudio":
            return _mime_ext(mime, "mp3", audio=True), mime
        case "messageVoiceNote":
            return "ogg", mime or "audio/ogg"
        case "messageDocument":
            ext = file_name_ext(holder.get("file_name")) or _mime_ext(mime, "bin")
            return ext, mime
        case "messageSticker":
            fmt = _type(holder.get("format"))
            if fmt == "stickerFormatTgs" or holder.get("is_animated"):
                return "tgs", "application/x-tgsticker"
            if fmt == "stickerFormatWebm" or holder.get("is_video"):
                return "webm", "video/webm"
            return "webp", "image/webp"
    return "bin", mime


def _media_of(content: dict[str, Any]) -> Media | None:
    ctype = _type(content)
    kind = CONTENT_KINDS.get(ctype)
    if kind is None:
        return None
    file = _file_of(content)
    if not file:
        return None
    holder = _obj(content.get(_FILE_PATH[ctype][0])) if ctype in _FILE_PATH else {}
    ext, mime = _ext_and_mime(ctype, holder)
    file_name = holder.get("file_name") or None
    if ctype not in ("messageDocument", "messageVideo", "messageAudio", "messageAnimation"):
        file_name = None
    duration = holder.get("duration")
    return Media(
        kind=kind,
        file_id=_int(file.get("id")),
        unique_id=str(_obj(file.get("remote")).get("unique_id") or ""),
        size=_int(file.get("size")) or _int(file.get("expected_size")),
        ext=ext,
        mime_type=mime,
        file_name=str(file_name) if file_name else None,
        duration=_int(duration) if duration is not None else None,
    )


def _formatted_text(content: dict[str, Any]) -> dict[str, Any]:
    """The caption (media) or the text (text message) of a content object."""
    caption = _obj(content.get("caption"))
    if caption.get("text"):
        return caption
    text = _obj(content.get("text"))
    if text.get("text"):
        return text
    return caption or text


def entity_type_name(tdlib_type: str) -> str:
    """``"textEntityTypeTextUrl"`` → ``"textUrl"``."""
    name = tdlib_type.removeprefix("textEntityType")
    return name[:1].lower() + name[1:] if name else ""


def _entities(formatted: dict[str, Any]) -> tuple[TextEntity, ...]:
    out: list[TextEntity] = []
    for raw in formatted.get("entities") or ():
        if not isinstance(raw, dict):
            continue
        etype = _obj(raw.get("type"))
        name = entity_type_name(_type(etype))
        if not name:
            continue
        url = etype.get("url") if name == "textUrl" else None
        out.append(
            TextEntity(
                offset=_int(raw.get("offset")),
                length=_int(raw.get("length")),
                type=name,
                url=str(url) if url else None,
            )
        )
    return tuple(out)


def forward_origin_name(origin: Any, chat_titles: Mapping[int, str] | None = None) -> str | None:
    """Readable name of a ``MessageOrigin`` (chat titles are looked up in ``chat_titles``)."""
    origin = _obj(origin)
    titles = chat_titles or {}
    match _type(origin):
        case "messageOriginUser":
            user_id = _int(origin.get("sender_user_id"))
            # A private chat with a user has the user's id as chat id.
            return titles.get(user_id) or f"user {user_id}"
        case "messageOriginHiddenUser":
            return str(origin.get("sender_name") or "") or "hidden user"
        case "messageOriginChat":
            chat_id = _int(origin.get("sender_chat_id"))
            return titles.get(chat_id) or str(origin.get("author_signature") or "") or f"chat {chat_id}"
        case "messageOriginChannel":
            chat_id = _int(origin.get("chat_id"))
            return titles.get(chat_id) or str(origin.get("author_signature") or "") or f"chat {chat_id}"
    return None


def forward_ids(forward_info: Any) -> tuple[int | None, int | None]:
    """``(chat_id, message_id)`` of the post a message was forwarded from, when known.

    Prefers the original channel post (``messageOriginChannel``); otherwise the last hop
    (``forward_info.source``, set for Saved Messages / discussion groups); otherwise the
    sending chat of a ``messageOriginChat`` (no message id).
    """
    info = _obj(forward_info)
    origin = _obj(info.get("origin"))
    if _type(origin) == "messageOriginChannel":
        chat_id = _int(origin.get("chat_id"))
        if chat_id:
            return chat_id, _int(origin.get("message_id")) or None
    source = _obj(info.get("source"))
    if source and _int(source.get("chat_id")):
        return _int(source.get("chat_id")), _int(source.get("message_id")) or None
    if _type(origin) == "messageOriginChat" and _int(origin.get("sender_chat_id")):
        return _int(origin.get("sender_chat_id")), None
    return None, None


def active_usernames(usernames: Any) -> tuple[str, ...]:
    """Active public usernames of a TDLib ``usernames`` object: lowercase, no "@", de-duplicated.

    ``editable_username`` is appended when it is not already listed and not disabled (since
    TDLib 1.8.7x it may name a disabled username). Empty for private chats.
    """
    obj = _obj(usernames)
    names = list(obj.get("active_usernames") or ())
    disabled = {str(n).lower() for n in obj.get("disabled_usernames") or ()}
    editable = str(obj.get("editable_username") or "")
    if editable and editable.lower() not in disabled:
        names.append(editable)
    out: list[str] = []
    for name in names:
        clean = str(name).strip().lstrip("@").lower()
        if clean and clean not in out:
            out.append(clean)
    return tuple(out)


def link_buttons(reply_markup: Any) -> tuple[LinkButton, ...]:
    """URL buttons of an inline keyboard, row by row (other button types are ignored)."""
    markup = _obj(reply_markup)
    if _type(markup) != "replyMarkupInlineKeyboard":
        return ()
    buttons: list[LinkButton] = []
    for row in markup.get("rows") or ():
        if not isinstance(row, list):
            continue
        for button in row:
            button_type = _obj(_obj(button).get("type"))
            url = button_type.get("url")
            if _type(button_type) == "inlineKeyboardButtonTypeUrl" and url:
                buttons.append(LinkButton(text=str(_obj(button).get("text") or ""), url=str(url)))
    return tuple(buttons)


def normalize_message(raw: Mapping[str, Any], chat_titles: Mapping[int, str] | None = None) -> Message:
    """Convert a TDLib ``message`` object into a :class:`Message`."""
    content = _obj(raw.get("content"))
    ctype = _type(content)
    chat_id = _int(raw.get("chat_id"))
    formatted = _formatted_text(content)

    reply_to_id: int | None = None
    reply = _obj(raw.get("reply_to"))
    if _type(reply) == "messageReplyToMessage":
        reply_chat = _int(reply.get("chat_id"))
        reply_msg = _int(reply.get("message_id"))
        if reply_msg and reply_chat == chat_id:
            reply_to_id = reply_msg

    topic_id: int | None = None
    topic = _obj(raw.get("topic_id"))
    if _type(topic) == "messageTopicForum":
        topic_id = _int(topic.get("forum_topic_id")) or None

    forward_origin = None
    forward_chat_id: int | None = None
    forward_message_id: int | None = None
    forward_info = _obj(raw.get("forward_info"))
    if forward_info:
        forward_origin = forward_origin_name(forward_info.get("origin"), chat_titles)
        forward_chat_id, forward_message_id = forward_ids(forward_info)

    return Message(
        id=_int(raw.get("id")),
        chat_id=chat_id,
        date=_int(raw.get("date")),
        text=str(formatted.get("text") or ""),
        entities=_entities(formatted),
        media=_media_of(content),
        content_type=ctype,
        album_id=_int(raw.get("media_album_id")),
        reply_to_id=reply_to_id,
        topic_id=topic_id,
        is_pinned=bool(raw.get("is_pinned", False)),
        forward_origin=forward_origin,
        forward_chat_id=forward_chat_id,
        forward_message_id=forward_message_id,
        buttons=link_buttons(raw.get("reply_markup")),
        edit_date=_int(raw.get("edit_date")),
    )


_CHAT_KINDS: dict[str, ChatKind] = {
    "chatTypePrivate": ChatKind.PRIVATE,
    "chatTypeBasicGroup": ChatKind.GROUP,
    "chatTypeSecret": ChatKind.SECRET,
}


def chat_kind(chat_type: Any) -> ChatKind:
    ctype = _type(chat_type)
    if ctype == "chatTypeSupergroup":
        return ChatKind.CHANNEL if _obj(chat_type).get("is_channel") else ChatKind.SUPERGROUP
    return _CHAT_KINDS.get(ctype, ChatKind.UNKNOWN)


def normalize_chat(raw: Mapping[str, Any]) -> Chat:
    """Convert a TDLib ``chat`` object into a :class:`Chat`.

    ``is_forum`` is not part of the ``chat`` object (it lives on the supergroup);
    :class:`~tgdl.tdlib.api.TdApi` fills it in. ``view_as_topics`` is used as a hint.
    """
    chat_id = _int(raw.get("id"))
    title = str(raw.get("title") or "") or f"chat {chat_id}"
    return Chat(
        id=chat_id,
        title=title,
        kind=chat_kind(raw.get("type")),
        is_forum=bool(raw.get("view_as_topics", False)),
    )


# ─── Links ────────────────────────────────────────────────────

#: `LinkType.kind` of the three kinds of link that name something to download from.
LINK_MESSAGE = "message"
LINK_PUBLIC_CHAT = "public chat"
LINK_CHAT_INVITE = "chat invite"


@dataclass(frozen=True, slots=True)
class LinkType:
    """What a Telegram link is, as TDLib classifies it (`getInternalLinkType`)."""

    #: TDLib's name of the kind, in words: "message", "public chat", "chat invite",
    #: "sticker set", "proxy", "bot start", "story", …
    kind: str
    #: What the next request takes: the URL for `getMessageLinkInfo` (message), the
    #: username (public chat) or the invite link (chat invite). Empty for any other kind.
    value: str = ""


@dataclass(frozen=True, slots=True)
class MessageLink:
    """The chat and the message a message link names (`getMessageLinkInfo`)."""

    #: 0 when the chat is unknown to this account or closed to it.
    chat_id: int
    #: None when the message does not exist (any more) or cannot be read.
    message: Message | None = None
    #: The link stands for the whole album of the message (false with `?single`).
    for_album: bool = False


@dataclass(frozen=True, slots=True)
class InviteLink:
    """What an invite link is for (`checkChatInviteLink`; nothing is joined)."""

    #: 0 unless this account already has access to the chat.
    chat_id: int
    title: str = ""
    #: When not 0: seconds for which the chat stays readable without joining.
    accessible_for: int = 0


def link_kind(tdlib_type: str) -> str:
    """``"internalLinkTypeStickerSet"`` → ``"sticker set"``."""
    name = tdlib_type.removeprefix("internalLinkType")
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name).lower()


def normalize_link_type(raw: Mapping[str, Any]) -> LinkType:
    """Convert a TDLib ``InternalLinkType`` object into a :class:`LinkType`."""
    kind = link_kind(_type(raw))
    field = {LINK_MESSAGE: "url", LINK_PUBLIC_CHAT: "chat_username", LINK_CHAT_INVITE: "invite_link"}
    return LinkType(kind=kind, value=str(raw.get(field[kind]) or "") if kind in field else "")


def normalize_message_link(
    raw: Mapping[str, Any], chat_titles: Mapping[int, str] | None = None
) -> MessageLink:
    """Convert a TDLib ``messageLinkInfo`` object into a :class:`MessageLink`."""
    message = _obj(raw.get("message"))
    found = normalize_message(message, chat_titles) if _int(message.get("id")) else None
    if found is not None and not found.chat_id:
        found = None
    return MessageLink(
        chat_id=_int(raw.get("chat_id")), message=found, for_album=bool(raw.get("for_album", False))
    )


def normalize_invite_link(raw: Mapping[str, Any]) -> InviteLink:
    """Convert a TDLib ``chatInviteLinkInfo`` object into an :class:`InviteLink`."""
    return InviteLink(
        chat_id=_int(raw.get("chat_id")),
        title=str(raw.get("title") or ""),
        accessible_for=_int(raw.get("accessible_for")),
    )
