"""The browsable offline copy of a channel (`tgdl.store.html_archive`): pages, files, safety."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from tgdl.models import (
    ChannelInfo,
    Context,
    Entry,
    EntryStatus,
    IndexResult,
    Layout,
    LinkButton,
    Media,
    MediaKind,
    Message,
    StrategyResult,
    TextEntity,
    TocNode,
)
from tgdl.store import catalog
from tgdl.store.html_archive import (
    ENTRY_FILE_NAME,
    ArchiveError,
    FileLocation,
    FileState,
    build,
    build_archive,
    export_html,
    locate_files,
    pages_dir,
)
from tgdl.store.html_archive.assets import SCRIPT, STYLE
from tgdl.store.html_archive.markup import clean, content_security_policy, name_text, safe_part
from tgdl.store.manifest import Manifest, ManifestRecord

from .html_check import Checked, Node, check_archive, parse_ok

CHAT = -1001234567890
T0 = 1_700_000_000  # Tuesday, 14 November 2023, 22:13:20 UTC
DAY = 86_400
WHEN = datetime(2026, 1, 2, 3, 4, tzinfo=UTC)

NOTES = frozenset({"blocked", "real-target"})
HOSTILE = [
    "<script>alert(1)</script>",
    '"><img src=x onerror=alert(1)>',
    "'><svg onload=alert(1)>",
    "</script><script>alert(1)</script>",
    "<!-- x --> <![CDATA[ ]]>",
    "javascript:alert(1)",
    "\u2028\u2029 ' \" \\ ` ${x} {{x}}",
    "a\u202egpj.exe",
    "&amp; &lt; &#x3c; &#0;",
    "\x00\x07\x1b\x7f\ud800 control",
]


def mid(n: int) -> int:
    return n << 20


def media(
    kind: MediaKind, name: str | None, size: int = 1000, ext: str | None = None, uid: str = ""
) -> Media:
    if ext is None:
        ext = name.rsplit(".", 1)[-1].lower() if name and "." in name else "bin"
    return Media(kind=kind, file_id=1, unique_id=uid, size=size, ext=ext, file_name=name)


def msg(n: int, text: str = "", *, date: int | None = None, **kw: Any) -> Message:
    return Message(id=mid(n), chat_id=CHAT, date=T0 + n * 60 if date is None else date, text=text, **kw)


@dataclass
class Channel:
    """A channel to export: its messages and, per message id, the file's folders and how it
    is on the disk (None: not written; an int: that many bytes)."""

    messages: list[Message] = field(default_factory=list)
    files: dict[int, tuple[tuple[str, ...], int | None]] = field(default_factory=dict)
    info: ChannelInfo = field(default_factory=lambda: ChannelInfo(CHAT, "Test channel"))
    toc: TocNode | None = None

    def add(self, m: Message, folders: tuple[str, ...] | None = None, written: int | None = None) -> Message:
        self.messages.append(m)
        if m.media is not None and folders is not None:
            self.files[m.id] = (folders, written)
        return m

    def index(self, cdir: Path) -> IndexResult:
        entries = []
        by_id = {m.id: m for m in self.messages}
        for msg_id, (folders, written) in self.files.items():
            m = by_id[msg_id]
            assert m.media is not None
            name = (m.media.file_name or f"{m.id}.{m.media.ext}").replace("/", "_").replace("\\", "_")
            path = cdir.joinpath(*folders, name)  # the indexer keeps separators out of names
            if written is not None:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"x" * written)
            status = EntryStatus.DONE if written == m.media.size else EntryStatus.PENDING
            entries.append(Entry(m, Context(folders=folders), path, status))
        sr = StrategyResult("test", "Test strategy", Layout.STRUCTURED, {}, 0.9, toc=self.toc)
        return IndexResult(entries, sr, [sr])


def export(
    tmp_path: Path,
    channel: Channel,
    *,
    manifest: Manifest | None = None,
    others: frozenset[str] = frozenset(),
) -> tuple[Path, Checked]:
    cdir = tmp_path / "export" / str(CHAT)
    cdir.mkdir(parents=True, exist_ok=True)
    index = channel.index(cdir)
    if manifest is not None:
        manifest.save()
    path = export_html(index, cdir, channel.messages, channel.info, generated_at=WHEN)
    assert path == cdir / ENTRY_FILE_NAME
    return cdir, read_checked(cdir, others=others)


def read_pages(cdir: Path, *, others: frozenset[str] = frozenset()) -> tuple[str, dict[str, str]]:
    """The entry page and the pages `archive.json` lists, which must be every file of the pages
    folder but the list itself and `others`."""
    folder = pages_dir(cdir)
    listed = json.loads((folder / "archive.json").read_text(encoding="utf-8"))["pages"]
    pages = {name: (folder / name).read_text(encoding="utf-8") for name in listed}
    on_disk = sorted(p.name for p in folder.iterdir() if p.name != "archive.json" and p.name not in others)
    assert on_disk == sorted(listed)
    return (cdir / ENTRY_FILE_NAME).read_text(encoding="utf-8"), pages


def read_checked(cdir: Path, *, others: frozenset[str] = frozenset()) -> Checked:
    entry, pages = read_pages(cdir, others=others)
    return check_archive(entry, pages, file_exists=lambda p: (cdir / p).is_file(), script=SCRIPT)


def page(checked: Checked, name: str) -> Node:
    return checked.pages[f".tgdl/html/{name}" if name != ENTRY_FILE_NAME else name]


def article(checked: Checked, msg_id: int) -> Node:
    for root in checked.pages.values():
        found = [n for n in root.find_all("article") if n.attrs.get("id") == f"m{msg_id}"]
        if found:
            return found[0]
    raise AssertionError(f"no post m{msg_id}")


def post_pages(checked: Checked) -> list[str]:
    return sorted(p.rsplit("/", 1)[-1] for p in checked.pages if p.rsplit("/", 1)[-1][:4].isdigit())


# ─── Layout and page types ────────────────────────────────────


def test_layout_on_disk_and_page_types(tmp_path: Path) -> None:
    ch = Channel(toc=TocNode("", children=[TocNode("Section A", msg_id=mid(1), media_ids=[mid(2)])]))
    ch.add(msg(1, "Hello #news", entities=(TextEntity(6, 5, "hashtag"),)))
    ch.add(msg(2, "A file", media=media(MediaKind.DOCUMENT, "notes.pdf")), ("Section A",), 1000)
    cdir, checked = export(tmp_path, ch)
    assert sorted(p.name for p in cdir.iterdir()) == [".tgdl", "CHANNEL.html", "Section A"]
    names = {p.rsplit("/", 1)[-1] for p in checked.pages}
    assert names >= {
        "CHANNEL.html",
        "2023-11.html",
        "contents.html",
        "folders.html",
        "tags.html",
        "search.html",
    }
    assert any(n.startswith("tag-") for n in names)
    assert (cdir / "Section A" / "notes.pdf").read_bytes() == b"x" * 1000  # untouched
    # every page has the head the policy relies on
    for path, root in checked.pages.items():
        metas = root.find_all("meta")
        assert metas[0].attrs == {"charset": "utf-8"}
        csp = metas[1]
        assert csp.attrs["http-equiv"] == "Content-Security-Policy"
        style = root.find("style").text()
        assert style == STYLE
        expected = content_security_policy(
            style=STYLE,
            script=SCRIPT if path.endswith("search.html") else None,
            media=path.rsplit("/", 1)[-1][:4].isdigit(),
        )
        assert csp.attrs["content"] == expected
        assert root.find("meta", name="referrer").attrs["content"] == "no-referrer"
        assert root.find("html").attrs["lang"] == "en"
        assert root.find("main").attrs["id"] == "main"


def css_rules(selector: str) -> list[str]:
    """The declarations of the stylesheet's rules whose selector list holds `selector`."""
    import re

    found = []
    for selectors, body in re.findall(r"([^{}]+)\{([^{}]*)\}", STYLE.replace("\n", "")):
        if selector in [s.strip() for s in selectors.split(",")]:
            found.append(body)
    return found


def test_a_picture_smaller_than_the_column_is_not_stretched() -> None:
    rules = ";".join(css_rules("img"))
    assert "max-width:100%" in rules
    assert "width:100%" not in rules.replace("max-width:100%", "")  # its own size, at most the column
    assert "width:100%" in ";".join(css_rules("video"))  # a player has no size before it loads


def test_a_post_shows_its_date_text_and_marks(tmp_path: Path) -> None:
    info = ChannelInfo(CHAT, "Forum", is_forum=True, topics={7: "General talk"}, usernames=("mychan",))
    ch = Channel(info=info)
    text = "Bold and a link to the first post"
    ch.add(msg(1, "First", is_pinned=True))
    ch.add(
        msg(
            2,
            text,
            entities=(
                TextEntity(0, 4, "bold"),
                TextEntity(11, 22, "textUrl", "https://t.me/mychan/1"),
            ),
            edit_date=T0 + 5 * DAY,
            forward_origin="Another channel",
            reply_to_id=mid(1),
            topic_id=7,
            buttons=(
                LinkButton("Open", "https://example.org/"),
                LinkButton("paypal.com", "https://evil.example/"),
            ),
        )
    )
    _, checked = export(tmp_path, ch)
    post = article(checked, mid(2))
    meta = post.find("header", cls="meta")
    time = meta.find("time")
    assert time.attrs["datetime"] == "2023-11-14T22:15:20Z" and time.text() == "22:15"
    assert meta.find("span", cls="num").text() == "#2"
    assert "Edited" in meta.text() and "Pinned" not in meta.text()
    assert meta.find("a", href="topic-7.html").text() == "Topic: General talk"
    assert meta.find("a", href="https://t.me/mychan/2").attrs["rel"] == "noopener noreferrer"
    assert "Pinned" in article(checked, mid(1)).find("header").text()
    assert post.find("p", cls="fwd").text() == "Forwarded from Another channel"
    reply = post.find("p", cls="reply")
    assert reply.find("a").attrs["href"] == f"#m{mid(1)}" and reply.text() == "In reply to First"
    body = post.find("div", cls="text")
    assert body.attrs["dir"] == "auto" and body.find("b").text() == "Bold"
    assert body.find("a").attrs == {"href": f"#m{mid(1)}"}  # a post of this channel: the copy's own
    button = post.find("p", cls="buttons").find("a")
    assert button.text() == "Open" and button.attrs["href"] == "https://example.org/"
    assert "ext" in button.classes() and button.attrs["rel"] == "noopener noreferrer"
    notes = post.find("p", cls="buttons").find_all("span", cls="real-target")
    assert [n.text() for n in notes] == ["(https://evil.example/)"]  # the label names another site
    day = page(checked, "2023-11.html").find("h2", cls="day")
    assert day.text() == "Tuesday, 14 November 2023" and day.attrs["id"] == "d2023-11-14"
    topics = page(checked, "topics.html")
    assert "General talk" in topics.text()
    assert (
        page(checked, "topic-7.html")
        .find("ol", cls="rows")
        .find("a")
        .attrs["href"]
        .startswith("2023-11.html#m")
    )


def test_a_button_naming_another_page_of_the_same_site_shows_the_target(tmp_path: Path) -> None:
    ch = Channel()
    buttons = (
        LinkButton("t.me/official", "https://t.me/scam_copy"),
        LinkButton("example.com/", "https://www.example.com"),  # the same address
    )
    ch.add(msg(1, "Links", buttons=buttons))
    _, checked = export(tmp_path, ch)
    notes = article(checked, mid(1)).find("p", cls="buttons").find_all("span", cls="real-target")
    assert [n.text() for n in notes] == ["(https://t.me/scam_copy)"]


def test_files_downloaded_missing_and_incomplete(tmp_path: Path) -> None:
    ch = Channel()
    ch.add(msg(1, media=media(MediaKind.PHOTO, None, 100, "jpg")), ("Pics",), 100)
    ch.add(msg(2, media=media(MediaKind.VIDEO, "clip #1.mp4", 200)), ("Video #2",), 200)
    ch.add(msg(3, media=media(MediaKind.AUDIO, "song 100%.mp3", 300)), ("Música",), 300)
    ch.add(msg(4, media=media(MediaKind.DOCUMENT, "book.pdf", 2048)), ("Docs",), 2048)
    ch.add(msg(5, media=media(MediaKind.PHOTO, None, 100, "jpg")), ("Pics",), None)  # not downloaded
    ch.add(msg(6, media=media(MediaKind.VIDEO, "half.mp4", 400)), ("Video #2",), 100)  # incomplete
    ch.add(msg(7, media=media(MediaKind.DOCUMENT, "big.png", 30 * 1024 * 1024)), ("Docs",), None)
    ch.add(msg(8, media=media(MediaKind.DOCUMENT, "page.html", 10)), ("Docs",), 10)
    ch.add(msg(9, media=media(MediaKind.VOICE, None, 50, "ogg")))  # a type that was not chosen
    cdir, checked = export(tmp_path, ch)
    img = article(checked, mid(1)).find("img")
    assert img.attrs["loading"] == "lazy" and img.attrs["alt"] == f"{mid(1)}.jpg"
    assert (cdir / ".tgdl" / "html" / img.attrs["src"]).resolve() == (
        cdir / "Pics" / f"{mid(1)}.jpg"
    ).resolve()
    video = article(checked, mid(2)).find("video")
    assert video.attrs["preload"] == "none" and "controls" in video.attrs
    assert video.attrs["src"] == "../../Video%20%232/clip%20%231.mp4"
    audio = article(checked, mid(3)).find("audio")
    assert audio.attrs["preload"] == "none" and audio.attrs["src"] == "../../M%C3%BAsica/song%20100%25.mp3"
    pdf = article(checked, mid(4))
    assert pdf.find("a", cls="name").attrs["href"] == "../../Docs/book.pdf"
    assert pdf.find("span", cls="type").text() == "PDF" and pdf.find("span", cls="size").text() == "2.0 KB"
    for msg_id, label in (
        (mid(5), "not downloaded"),
        (mid(6), "incomplete download"),
        (mid(9), "not downloaded"),
    ):
        post = article(checked, msg_id)
        assert not post.find_all("img") and not post.find_all("video") and not post.find_all("audio")
        assert not post.find("span", cls="name").find_all("a")
        assert label in post.text()
    big = article(checked, mid(7))
    assert not big.find_all("img") and "not downloaded" in big.text()
    page_post = article(checked, mid(8))  # a web page: never opened from the copy
    assert not page_post.find_all("a", href="../../Docs/page.html")
    assert page_post.find("span", cls="local").find("code").text() == "Docs"
    assert set(checked.file_links) == {
        f"Pics/{mid(1)}.jpg",
        "Video #2/clip #1.mp4",
        "Música/song 100%.mp3",
        "Docs/book.pdf",
    }  # only complete files of a passive type on this computer are linked, every link reaches its file
    folders = page(checked, "folders.html")
    for n in (1, 2, 3, 4, 5, 6, 7, 8):
        row = folders.by_id(f"f{mid(n)}")
        assert row.find("a", href=f"2023-11.html#m{mid(n)}")  # back to the post
    assert folders.by_id(f"f{mid(5)}").find("span", cls="st").text() == "not downloaded"
    assert folders.by_id(f"f{mid(1)}").find("span", cls="st").text() == "downloaded"


#: Downloaded files whose type a browser would open as a document (with its scripts), or whose
#: type a browser may not know and then reads from the content, which can be anything.
NOT_LINKED = [
    ("page.html", MediaKind.DOCUMENT),
    ("page.HTM", MediaKind.DOCUMENT),
    ("drawing.svg", MediaKind.DOCUMENT),
    ("style.xsl", MediaKind.DOCUMENT),
    ("feed.xml", MediaKind.DOCUMENT),
    ("saved.mht", MediaKind.DOCUMENT),
    ("README", MediaKind.DOCUMENT),
    ("archive.rar", MediaKind.DOCUMENT),
    ("photo.heic", MediaKind.DOCUMENT),
    ("movie.flv", MediaKind.VIDEO),
    ("clip.mkv", MediaKind.VIDEO),
    ("notes.md", MediaKind.DOCUMENT),
    ("subs.srt", MediaKind.DOCUMENT),
]
LINKED = [
    ("a.jpg", MediaKind.DOCUMENT),
    ("b.mp4", MediaKind.VIDEO),
    ("c.mp3", MediaKind.AUDIO),
    ("d.pdf", MediaKind.DOCUMENT),
    ("e.txt", MediaKind.DOCUMENT),
    ("f.zip", MediaKind.DOCUMENT),
    ("g.docx", MediaKind.DOCUMENT),
    ("h.epub", MediaKind.DOCUMENT),
]


def test_only_passive_types_are_linked_and_the_others_say_where_they_are(tmp_path: Path) -> None:
    ch = Channel()
    for n, (name, kind) in enumerate(NOT_LINKED + LINKED, start=1):
        folders = ("Top",) if n % 2 else ("Deep", "Er")
        ch.add(
            msg(n, media=media(kind, name, 5, ext=name.rsplit(".", 1)[-1].lower() if "." in name else "")),
            folders,
            5,
        )
    ch.add(msg(90, media=media(MediaKind.DOCUMENT, "top.html", 5)), (), 5)  # at the top of the folder
    cdir, checked = export(tmp_path, ch)
    linked = {p.rsplit("/", 1)[-1] for p in checked.file_links}
    assert linked == {name for name, _ in LINKED}
    for root in checked.pages.values():
        for node in root.walk():
            for attr in ("href", "src"):
                target = node.attrs.get(attr) or ""
                assert not any(target.endswith(name.replace(" ", "%20")) for name, _ in NOT_LINKED)
    for n, (name, _kind) in enumerate(NOT_LINKED, start=1):
        post = article(checked, mid(n))
        assert post.find("span", cls="name").text() == name
        assert not post.find_all("img") and not post.find_all("video") and not post.find_all("audio")
        local = post.find("span", cls="local")
        assert local.find("code").text() == ("Top" if n % 2 else "Deep/Er")  # to select and copy
        assert "open it from there" in local.text()
        row = page(checked, "folders.html").by_id(f"f{mid(n)}")
        assert not row.find_all("a", cls="name") and row.find("span", cls="local")
    top = article(checked, mid(90)).find("span", cls="local")
    assert not top.find_all("code") and "channel folder itself" in top.text()
    assert (cdir / "Top" / "page.html").is_file()  # the file itself is there, untouched


def test_an_album_is_one_post(tmp_path: Path) -> None:
    ch = Channel()
    ch.add(msg(1, "Caption", album_id=9, media=media(MediaKind.PHOTO, None, 10, "jpg")), ("A",), 10)
    ch.add(msg(2, album_id=9, media=media(MediaKind.PHOTO, None, 10, "jpg")), ("A",), 10)
    ch.add(msg(3, album_id=9, media=media(MediaKind.VIDEO, "v.mp4", 10)), ("A",), 10)
    ch.add(msg(4, "Next post"))
    ch.add(msg(5, "reply to the second picture", reply_to_id=mid(2)))
    _, checked = export(tmp_path, ch)
    posts = page(checked, "2023-11.html").find_all("article")
    assert [p.attrs["id"] for p in posts] == [f"m{mid(n)}" for n in (1, 4, 5)]
    album = posts[0]
    files = album.find("div", cls="files")
    assert "grid" in files.classes() and len(album.find_all("img")) == 2 and len(album.find_all("video")) == 1
    assert album.find(id=f"m{mid(2)}").tag == "figure" and album.find(id=f"m{mid(3)}").tag == "figure"
    assert album.find("div", cls="text").text() == "Caption"
    assert article(checked, mid(5)).find("p", cls="reply").find("a").attrs["href"] == f"#m{mid(2)}"


def test_replies_to_another_page_and_to_a_missing_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(build, "POSTS_PER_PAGE", 2)
    ch = Channel()
    ch.add(msg(1, "January", date=T0))
    ch.add(msg(2, "February", date=T0 + 40 * DAY, reply_to_id=mid(1)))
    ch.add(msg(3, "Lost", date=T0 + 41 * DAY, reply_to_id=mid(99)))
    _, checked = export(tmp_path, ch)
    assert post_pages(checked) == ["2023-11.html", "2023-12.html"]
    reply = article(checked, mid(2)).find("p", cls="reply").find("a")
    assert reply.attrs["href"] == f"2023-11.html#m{mid(1)}"
    lost = article(checked, mid(3)).find("p", cls="reply")
    assert lost.text() == "In reply to a message that is not in this copy" and not lost.find_all("a")


# ─── Drive ────────────────────────────────────────────────────


def test_files_on_google_drive(tmp_path: Path) -> None:
    ch = Channel()
    ch.add(msg(1, media=media(MediaKind.PHOTO, None, 100, "jpg")), ("Pics",), None)
    ch.add(msg(2, media=media(MediaKind.DOCUMENT, "a.pdf", 50)), ("Docs",), None)
    ch.add(msg(3, media=media(MediaKind.DOCUMENT, "b.pdf", 70)), ("Docs",), 70)  # also on this computer
    ch.add(msg(4, media=media(MediaKind.DOCUMENT, "c.pdf", 80)), ("Docs",), None)  # bad id
    cdir = tmp_path / "export" / str(CHAT)
    manifest = Manifest(cdir / ".tgdl")
    manifest.remote = {"provider": "gdrive", "folder_id": "FOLDER_1", "folder": "tgdl/Test <b>"}
    for n, rid, size in ((1, "ID_photo-1", 100), (2, "ID_pdf", 50), (3, "ID_b", 70), (4, "bad/../id", 80)):
        manifest._records[mid(n)] = ManifestRecord(mid(n), f"x/{n}", size=size, remote_id=rid)
    _, checked = export(tmp_path, ch, manifest=manifest)
    photo = article(checked, mid(1))
    assert not photo.find_all("img")  # never a remote image
    link = photo.find("a", cls="name")
    assert link.attrs["href"] == "https://drive.google.com/file/d/ID_photo-1/view"
    assert link.attrs["rel"] == "noopener noreferrer" and "ext" in link.classes()
    assert "on Google Drive" in photo.text()
    assert article(checked, mid(3)).find("a", cls="name").attrs["href"] == "../../Docs/b.pdf"  # local wins
    bad = article(checked, mid(4))
    assert not bad.find("span", cls="name").find_all("a") and "on Google Drive" in bad.text()
    home = page(checked, ENTRY_FILE_NAME)
    notice = home.find("p", cls="notice")
    assert "on Google Drive" in notice.text() and "drive.google.com" in notice.text()
    assert notice.find("a").attrs["href"] == "https://drive.google.com/drive/folders/FOLDER_1"
    assert notice.find("a").text() == "tgdl/Test <b>"
    assert all(
        u.startswith("https://drive.google.com/") or u.startswith("https://t.me/") for u in checked.external
    )


def test_a_file_where_an_earlier_layout_put_it(tmp_path: Path) -> None:
    ch = Channel()
    ch.add(msg(1, media=media(MediaKind.DOCUMENT, "a.pdf", 5)), ("New",), None)
    cdir = tmp_path / "export" / str(CHAT)
    (cdir / "Old").mkdir(parents=True)
    (cdir / "Old" / "a.pdf").write_bytes(b"12345")
    manifest = Manifest(cdir / ".tgdl")
    manifest._records[mid(1)] = ManifestRecord(mid(1), "Old/a.pdf", size=5, status=EntryStatus.DONE)
    _, checked = export(tmp_path, ch, manifest=manifest)
    assert article(checked, mid(1)).find("a", cls="name").attrs["href"] == "../../Old/a.pdf"
    manifest._records[mid(1)] = ManifestRecord(mid(1), "../../outside.pdf", size=5)
    manifest.save()
    _, checked = export(tmp_path, ch)
    assert "not downloaded" in article(checked, mid(1)).text()


@pytest.mark.parametrize("recorded", ["../outside.pdf", "Docs/../../outside.pdf", "ABSOLUTE"])
def test_a_record_that_leaves_the_channel_folder_is_never_linked(tmp_path: Path, recorded: str) -> None:
    outside = tmp_path / "export" / "outside.pdf"  # a file of the right size, out of the channel folder
    outside.parent.mkdir(parents=True)
    outside.write_bytes(b"12345")
    path = outside.as_posix() if recorded == "ABSOLUTE" else recorded
    ch = Channel()
    ch.add(msg(1, media=media(MediaKind.DOCUMENT, "a.pdf", 5)), ("Docs",), None)
    ch.add(msg(2, media=media(MediaKind.DOCUMENT, "b.pdf", 5)))  # not in the index
    cdir = tmp_path / "export" / str(CHAT)
    manifest = Manifest(cdir / ".tgdl")
    for n in (1, 2):
        manifest._records[mid(n)] = ManifestRecord(mid(n), path, size=5, status=EntryStatus.DONE)
    cdir, checked = export(tmp_path, ch, manifest=manifest)
    assert not checked.file_links
    assert "not downloaded" in article(checked, mid(1)).text()
    assert "not downloaded" in article(checked, mid(2)).text()
    located = locate_files(ch.index(cdir), cdir, Manifest.load(cdir / ".tgdl"))
    assert located[mid(1)].state is FileState.MISSING and not located[mid(1)].local
    assert mid(2) not in located


def test_a_file_posted_again_shows_the_first_copy(tmp_path: Path) -> None:
    ch = Channel()
    ch.add(msg(1, media=media(MediaKind.DOCUMENT, "a.pdf", 5, uid="U1")), ("D",), 5)
    ch.add(msg(2, "again", media=media(MediaKind.DOCUMENT, "a.pdf", 5, uid="U1")))  # no entry of its own
    _, checked = export(tmp_path, ch)
    again = article(checked, mid(2))
    assert again.find("a", cls="name").attrs["href"] == "../../D/a.pdf"
    assert again.find("a", cls="where").attrs["href"] == f"folders.html#f{mid(1)}"


# ─── Safety ───────────────────────────────────────────────────


@pytest.mark.parametrize("bad", HOSTILE)
def test_hostile_text_in_every_place(tmp_path: Path, bad: str) -> None:
    folder_name = bad.replace("/", "_").replace("\\", "_")
    info = ChannelInfo(CHAT, f"Title {bad}", is_forum=True, topics={3: f"Topic {bad}"}, usernames=("chan",))
    ch = Channel(info=info, toc=TocNode("", children=[TocNode(f"Section {bad}", msg_id=mid(1))]))
    text = f"Post {bad} #tag{bad} end"
    tag_start = len(f"Post {bad} ".encode("utf-16-le", "surrogatepass")) // 2
    ch.add(
        msg(
            1,
            text,
            entities=(
                TextEntity(tag_start, 4 + len(bad.encode("utf-16-le", "surrogatepass")) // 2, "hashtag"),
                TextEntity(0, 4, "textUrl", bad),
                TextEntity(0, 4, "textUrl", f"https://example.com/{bad}"),
            ),
            forward_origin=f"Origin {bad}",
            topic_id=3,
            buttons=(LinkButton(f"Label {bad}", bad), LinkButton("ok", f"https://x.example/?q={bad}")),
            media=media(MediaKind.DOCUMENT, f"file {bad}.pdf", 10),
        ),
        (f"Folder {folder_name}",),
    )
    _, checked = export(tmp_path, ch)
    post = article(checked, mid(1))
    assert post.find("div", cls="text").text(skip=NOTES) == clean(text)
    assert clean(bad) in post.find("span", cls="blocked").text()  # the target that is not a link
    assert post.find("p", cls="fwd").find("bdi").text() == clean(f"Origin {bad}")
    assert clean(f"Label {bad}") in post.find("p", cls="buttons").text()
    assert post.find("span", cls="name").text() == name_text(f"file {folder_name}.pdf")
    assert clean(f"Topic {bad}") in post.find("header").text()
    home = page(checked, ENTRY_FILE_NAME)
    assert home.find("title").text() == clean(f"Title {bad}")
    assert home.find("h1").text() == clean(f"Title {bad}")
    assert clean(f"Section {bad}") in home.text()
    if safe_part(f"Folder {folder_name}"):
        assert name_text(f"Folder {folder_name}") in page(checked, "folders.html").text()
    else:  # a name with control characters is no path inside the channel folder: no row, no link
        assert not [p for p in checked.pages if p.endswith("folders.html")]
        assert not post.find_all("a", cls="where")
    assert "#tag" in page(checked, "tags.html").text()
    data = json.loads(page(checked, "search.html").find("script", type="application/json").text())
    assert clean(text) in data["posts"][0][3]
    raw = (tmp_path / "export" / str(CHAT) / ".tgdl" / "html" / "search.html").read_text(encoding="utf-8")
    block = raw.split('<script type="application/json" id="search-data">', 1)[1].split("</script>", 1)[0]
    assert "<" not in block and "\u2028" not in block
    for href in checked.external:
        assert href.split(":", 1)[0] in ("https", "http", "tg", "mailto")


def test_link_targets_by_scheme(tmp_path: Path) -> None:
    targets = {
        "https://ok.example/": True,
        "http://ok.example/": True,
        "tg://resolve?domain=x": True,
        "mailto:a@b.example": True,
        "javascript:alert(1)": False,
        "JAVASCRIPT:alert(1)": False,
        " \tjava\nscript:alert(1)": False,
        "data:text/html,x": False,
        "file:///C:/x": False,
        "vbscript:x": False,
        "ftp://files.example/x": False,
    }
    ch = Channel()
    for i, target in enumerate(targets, start=1):
        ch.add(
            msg(
                i, "link", entities=(TextEntity(0, 4, "textUrl", target),), buttons=(LinkButton("b", target),)
            )
        )
    _, checked = export(tmp_path, ch)
    for i, (target, allowed) in enumerate(targets.items(), start=1):
        post = article(checked, mid(i))
        hrefs = [a.attrs["href"] for a in post.find_all("a") if "when" not in a.classes()]
        assert bool(hrefs) is allowed, target
        if not allowed:
            assert len(post.find_all("span", cls="blocked")) == 2


# ─── Pagination ───────────────────────────────────────────────


def test_pages_pack_months_and_split_long_ones(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(build, "POSTS_PER_PAGE", 3)
    ch = Channel()
    n = 0

    def post(day: int) -> None:
        nonlocal n
        n += 1
        ch.add(msg(n, f"post {n}", date=T0 + day * DAY))

    for d in (0, 1):  # November: 2 posts
        post(d)
    post(20)  # December: 1 post -> packed with November (3)
    for d in range(50, 54):  # January: 4 posts -> split in 2 parts of 2
        post(d)
    for d in (90, 91, 92):  # February: exactly 3 -> its own page
        post(d)
    _, checked = export(tmp_path, ch)
    assert post_pages(checked) == ["2023-11.html", "2024-01-2.html", "2024-01.html", "2024-02.html"]
    titles = {name: page(checked, name).find("h1").text() for name in post_pages(checked)}
    assert titles == {
        "2023-11.html": "November – December 2023",
        "2024-01.html": "January 2024, part 1 of 2",
        "2024-01-2.html": "January 2024, part 2 of 2",
        "2024-02.html": "February 2024",
    }
    counts = {name: len(page(checked, name).find_all("article")) for name in post_pages(checked)}
    assert counts == {"2023-11.html": 3, "2024-01.html": 2, "2024-01-2.html": 2, "2024-02.html": 3}
    first = page(checked, "2023-11.html").find("nav", cls="pager")
    assert not first.find_all("a", rel="prev") and first.find("a", rel="next").attrs["href"] == "2024-01.html"
    middle = page(checked, "2024-01-2.html").find("nav", cls="pager")
    assert middle.find("a", rel="prev").attrs["href"] == "2024-01.html"
    assert middle.find("a", rel="next").attrs["href"] == "2024-02.html"
    assert not page(checked, "2024-02.html").find("nav", cls="pager").find_all("a", rel="next")
    home = page(checked, ENTRY_FILE_NAME)
    months = {a.text(): a.attrs["href"] for ul in home.find_all("ul", cls="months") for a in ul.find_all("a")}
    assert months == {
        "November": f".tgdl/html/2023-11.html#m{mid(1)}",
        "December": f".tgdl/html/2023-11.html#m{mid(3)}",
        "January": f".tgdl/html/2024-01.html#m{mid(4)}",
        "February": f".tgdl/html/2024-02.html#m{mid(8)}",
    }


def test_an_empty_channel(tmp_path: Path) -> None:
    _, checked = export(tmp_path, Channel())
    assert {p.rsplit("/", 1)[-1] for p in checked.pages} == {ENTRY_FILE_NAME, "search.html"}
    home = page(checked, ENTRY_FILE_NAME)
    assert "Posts" in home.find("dl").text() and "none" in home.find("dl").text()
    assert home.find("p", cls="generated").text() == "Made on 2026-01-02 03:04 UTC."
    age = home.find("footer").find("p", cls="age").text()
    assert age.startswith("Files downloaded, moved or arranged after that are not shown until the copy")
    assert "tgdl export CHAT --format html" in age


def test_a_text_only_channel_and_one_post(tmp_path: Path) -> None:
    ch = Channel()
    ch.add(msg(1, "Only words here"))
    _, checked = export(tmp_path, ch)
    assert {p.rsplit("/", 1)[-1] for p in checked.pages} == {ENTRY_FILE_NAME, "2023-11.html", "search.html"}
    nav = [a.text() for a in page(checked, "2023-11.html").find("nav", cls="site").find_all("a")]
    assert nav == ["Home", "Search"]
    assert article(checked, mid(1)).find("div", cls="text").text() == "Only words here"


def test_messages_without_text_or_file(tmp_path: Path) -> None:
    ch = Channel()
    ch.add(msg(1, content_type="messagePoll"))
    ch.add(msg(2, content_type="messageSomethingNew"))
    _, checked = export(tmp_path, ch)
    assert article(checked, mid(1)).find("p", cls="svc").text() == "A poll"
    assert article(checked, mid(2)).find("p", cls="svc").text() == "A message (something new)"


# ─── Navigation pages ─────────────────────────────────────────


def test_hashtags_folders_and_contents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(build, "ROWS_PER_PAGE", 2)
    toc = TocNode(
        "", children=[TocNode("Part one", msg_id=mid(1), children=[TocNode("Sub", media_ids=[mid(3)])])]
    )
    ch = Channel(toc=toc)
    ch.add(msg(1, "#Intro first", entities=(TextEntity(0, 6, "hashtag"),)))
    for n in (2, 3, 4):
        ch.add(
            msg(
                n,
                f"#intro file {n}",
                entities=(TextEntity(0, 6, "hashtag"),),
                media=media(MediaKind.DOCUMENT, f"{n}.pdf"),
            ),
            ("Top", "Inner") if n == 4 else ("Top",),
            None,
        )
    _, checked = export(tmp_path, ch)
    tags = page(checked, "tags.html")
    link = tags.find("ul", cls="tags").find("a")
    assert link.text() == "#Intro"  # shown as first written; "#intro" is the same tag
    tag_page = page(checked, link.attrs["href"])
    rows = tag_page.find("ol", cls="rows").find_all("li")
    assert len(rows) == 2 and "Part 1 of 2" in tag_page.text()  # four posts, two a page
    assert article(checked, mid(1)).find("div", cls="text").find("a").attrs["href"] == link.attrs["href"]
    folders = page(checked, "folders.html")
    outline = folders.find("ul", cls="tree")
    assert [a.text() for a in outline.find_all("a")] == ["Top", "Inner"]
    second = page(checked, "folders-2.html")
    assert second.by_id(f"f{mid(4)}") and "Inner" in second.find("h2").text()
    assert outline.find_all("a")[1].attrs["href"] == "folders-2.html#d2"
    contents = page(checked, "contents.html")
    titles = {a.text(): a.attrs["href"] for a in contents.find("ul", cls="tree").find_all("a")}
    assert titles == {"Part one": f"2023-11.html#m{mid(1)}", "Sub": f"2023-11.html#m{mid(3)}"}


@pytest.mark.parametrize(("posts", "parts"), [(1, 1), (2, 1), (3, 2), (4, 2), (5, 3)])
def test_list_and_folder_pages_at_their_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, posts: int, parts: int
) -> None:
    monkeypatch.setattr(build, "ROWS_PER_PAGE", 2)
    ch = Channel()
    for n in range(1, posts + 1):
        ch.add(
            msg(
                n,
                "#same",
                entities=(TextEntity(0, 5, "hashtag"),),
                media=media(MediaKind.DOCUMENT, f"{n}.pdf"),
            ),
            ("One folder",),
            None,
        )
    _, checked = export(tmp_path, ch)
    names = {p.rsplit("/", 1)[-1] for p in checked.pages}
    tag_pages = sorted(n for n in names if n.startswith("tag-"))
    folder_pages = sorted(
        (n for n in names if n.startswith("folders")), key=lambda n: (n != "folders.html", n)
    )
    assert len(tag_pages) == parts and len(folder_pages) == parts
    rows = [len(page(checked, n).find("ol", cls="rows").find_all("li")) for n in tag_pages]
    assert sum(rows) == posts and max(rows) <= 2
    headings = [page(checked, n).find("h2") for n in folder_pages]
    assert headings[0].attrs.get("id") == "d1" and "(continued)" not in headings[0].text()
    for h in headings[1:]:  # the folder goes on: same heading, no second id
        assert h.text() == "One folder (continued)" and "id" not in h.attrs
    pager = [page(checked, n).find_all("nav", cls="pager") for n in tag_pages]
    assert all(bool(p) is (parts > 1) for p in pager)


def test_counts_have_thousands_separators(tmp_path: Path) -> None:
    ch = Channel()
    for n in range(1, 1235):
        ch.add(msg(n, f"post {n} #news", entities=(TextEntity(len(f"post {n} "), 5, "hashtag"),), date=T0))
    ch.add(msg(1235, "pinned", is_pinned=True, date=T0), None)
    for n in range(1236, 1236 + 1001):
        ch.add(msg(n, media=media(MediaKind.DOCUMENT, f"f{n}.pdf", 3), date=T0), ("F",), None)
    _, checked = export(tmp_path, ch)
    home = page(checked, ENTRY_FILE_NAME)
    facts = home.find("dl", cls="facts").text()
    assert "2,236, from 14 Nov 2023" in facts  # posts
    assert "1,001: 1,001 not downloaded" in facts  # files
    assert home.find("ul", cls="months").find("span", cls="count").text() == "(2,236)"
    assert home.find("ul", cls="tags").find("span", cls="count").text() == "1,234"
    tags = page(checked, "tags.html")
    assert tags.find("ul", cls="tags").find("span", cls="count").text() == "1,234"
    tag_page = next(n for n in checked.pages if "/tag-" in n and n.endswith(".html") and "-p" not in n)
    assert checked.pages[tag_page].find("p", cls="lead").text().startswith("1,234 posts with this hashtag")
    assert "Where the files are saved: 1,001 files" in page(checked, "folders.html").text()
    assert "of the 2,236 posts" in page(checked, "search.html").text()


def test_dates_that_go_backwards_list_each_month_once(tmp_path: Path) -> None:
    """Posts are in message order; their dates need not be (imported or re-posted history).
    Each month is listed once, in date order, with all its posts."""

    def day(y: int, m: int, d: int) -> int:
        return int(datetime(y, m, d, 12, tzinfo=UTC).timestamp())

    ch = Channel()
    for n, when in enumerate(
        [
            day(2024, 1, 15),
            day(2024, 3, 10),
            day(2024, 2, 5),
            day(2024, 3, 20),
            day(2023, 12, 1),
            day(2024, 3, 25),
        ],
        start=1,
    ):
        ch.add(msg(n, f"post {n}", date=when))
    _, checked = export(tmp_path, ch)
    home = page(checked, ENTRY_FILE_NAME)
    years = [h.text() for h in home.find_all("h3")]
    assert years == ["2023", "2024"]
    months = [
        [(a.find("a").text(), a.find("span", cls="count").text()) for a in ul.find_all("li")]
        for ul in home.find_all("ul", cls="months")
    ]
    assert months == [[("December", "(1)")], [("January", "(1)"), ("February", "(1)"), ("March", "(3)")]]
    march = home.find_all("ul", cls="months")[1].find_all("a")[2]
    assert march.attrs["href"].endswith(f"#m{mid(2)}")  # the first post of March in the channel
    facts = home.find("dl", cls="facts").text()
    assert "from 1 Dec 2023 to 25 Mar 2024" in facts
    (only,) = post_pages(checked)
    assert page(checked, only).find("h1").text() == "December 2023 – March 2024"


def test_search_data(tmp_path: Path) -> None:
    ch = Channel(info=ChannelInfo(CHAT, "S"))
    ch.add(msg(1, "Água fresca", forward_origin="Fonte"))
    ch.add(msg(2, "", media=media(MediaKind.DOCUMENT, "relatório.pdf")), ("D",), None)
    ch.add(msg(3, "x" * 10_000))
    _, checked = export(tmp_path, ch)
    search = page(checked, "search.html")
    data = json.loads(search.find("script", type="application/json").text())
    assert data["pages"] == ["2023-11.html"]
    assert data["posts"][0] == [0, mid(1), "2023-11-14", "Água fresca\nFonte", "agua fresca fonte"]
    assert data["posts"][1][3] == "relatório.pdf"
    assert len(data["posts"][2][3]) == build.SEARCH_TEXT
    assert search.find("div", id="search-form").attrs.get("hidden", "") is None  # shown by the script
    assert search.find("noscript").text().startswith("Searching needs JavaScript")


# ─── Determinism and writing ──────────────────────────────────


def _sample() -> Channel:
    ch = Channel(toc=TocNode("", children=[TocNode("A", msg_id=mid(1))]))
    ch.add(msg(1, "one #a", entities=(TextEntity(4, 2, "hashtag"),)))
    ch.add(msg(2, "two", date=T0 + 40 * DAY, media=media(MediaKind.DOCUMENT, "f.pdf", 3)), ("F",), 3)
    return ch


def _big_sample() -> Channel:
    """Hashtags and topics with lists of several parts, folders over several pages, a contents
    page: every kind of page, some named while others are built."""
    ch = Channel(
        info=ChannelInfo(CHAT, "Big", is_forum=True, topics={7: "News", 9: "Chat"}),
        toc=TocNode("", children=[TocNode("A", msg_id=mid(1))]),
    )
    for n in range(1, 1300):
        ch.add(
            msg(
                n,
                f"post {n} #t{n % 3}",
                entities=(TextEntity(len(f"post {n} "), 3, "hashtag"),),
                topic_id=7 if n % 2 else 9,
                date=T0 + n * 3600,
            ),
            None,
        )
    for n in range(1300, 1300 + 1200):
        ch.add(msg(n, media=media(MediaKind.DOCUMENT, f"f{n}.pdf", 3), date=T0 + n * 3600), ("F",), None)
    return ch


def test_built_one_page_at_a_time_it_is_the_same_copy(tmp_path: Path) -> None:
    from tgdl.store.html_archive.build import stream_archive

    ch = _big_sample()
    index = ch.index(tmp_path / "c")
    where = {e.msg.id: FileLocation(FileState.MISSING, ("F", e.path.name)) for e in index.entries}
    whole = build_archive(ch.info, ch.messages, index, where, generated="x")
    stream = stream_archive(ch.info, ch.messages, index, where, generated="x")
    names = list(stream.names)  # all known before the first page is built
    pages = list(stream.pages)
    assert [name for name, _ in pages] == names
    assert dict(pages) == whole.pages and stream.entry() == whole.entry
    assert any("-p2.html" in n for n in names) and "folders-2.html" in names


def test_the_search_data_made_a_post_at_a_time_is_the_json_block_of_it_all(tmp_path: Path) -> None:
    from tgdl.store.html_archive.build import _Builder
    from tgdl.store.html_archive.fold import fold, search_table
    from tgdl.store.html_archive.markup import json_block

    ch = _big_sample()
    ch.add(msg(9000, "<b>Ação</b> & \u2028 straße 😀"))
    builder = _Builder(ch.info, ch.messages, ch.index(tmp_path / "c"), {}, "T", None, "")
    data = json.loads(builder.search_data())
    texts = [row[3] for row in data["posts"]]
    assert [row[4] for row in data["posts"]] == [fold(t) for t in texts]
    assert data["fold"] == search_table(fold(t) for t in texts)
    text = builder.search_data()
    assert text.isascii() is False  # the texts as they are; the table escaped (it holds rare marks)
    pages, posts = json_block(data["pages"]), json_block(data["posts"])
    assert text == f'{{"pages":{pages},"posts":{posts},"fold":{json_block(data["fold"], ascii=True)}}}'


def test_a_page_that_was_not_announced_is_refused(tmp_path: Path) -> None:
    from tgdl.store.html_archive.build import ArchiveStream
    from tgdl.store.html_archive.files import write_archive

    cdir = tmp_path / "c"
    sneaky = ArchiveStream(["a.html"], iter([("a.html", "<p>a"), ("b.html", "<p>b")]), lambda: "<p>entry")
    with pytest.raises(ValueError, match="was not announced"):
        write_archive(cdir, sneaky)
    missing = ArchiveStream(["a.html", "b.html"], iter([("a.html", "<p>a")]), lambda: "<p>entry")
    with pytest.raises(ValueError, match="announced but not built"):
        write_archive(cdir, missing)
    assert not (cdir / ENTRY_FILE_NAME).exists()  # the entry page comes last


def test_same_input_same_bytes(tmp_path: Path) -> None:
    ch = _sample()
    cdir = tmp_path / "c"
    index = ch.index(cdir)
    locations = {
        e.msg.id: FileLocation(FileState.LOCAL, ("F", "f.pdf"), ("F", "f.pdf")) for e in index.entries
    }
    a = build_archive(ch.info, ch.messages, index, locations, generated="x")
    b = build_archive(
        ch.info, list(reversed(ch.messages)), index, dict(reversed(locations.items())), generated="x"
    )
    assert a == b
    c = build_archive(ch.info, ch.messages, index, locations, generated="y")
    assert c.pages == a.pages and c.entry != a.entry  # the generated line is the only difference


OLD = 1_000_000_000 * 10**9  # 2001, in nanoseconds


def aged(cdir: Path) -> dict[str, bytes]:
    """Every file of the copy, made old (a file written again gets a new time), by path."""
    files = [cdir / ENTRY_FILE_NAME, *pages_dir(cdir).iterdir()]
    for path in files:
        os.utime(path, ns=(OLD, OLD))
    return {path.name: path.read_bytes() for path in files}


def rewritten(cdir: Path) -> list[str]:
    files = [cdir / ENTRY_FILE_NAME, *pages_dir(cdir).iterdir()]
    return sorted(p.name for p in files if p.stat().st_mtime_ns != OLD)


def test_writing_again_with_nothing_changed_rewrites_nothing(tmp_path: Path) -> None:
    """The "Made on" line changes every minute; when no page changed, the line of the last
    run stays, so no file is written again, the entry page and the list of pages included.
    (Before, the entry page was written again with a new line every time.)"""
    ch = _sample()
    cdir, _ = export(tmp_path, ch)
    before = aged(cdir)
    later = datetime(2026, 1, 3, 4, 5, tzinfo=UTC)
    export_html(ch.index(cdir), cdir, ch.messages, ch.info, generated_at=later)
    assert rewritten(cdir) == []
    assert {
        name: (pages_dir(cdir) / name if name != ENTRY_FILE_NAME else cdir / name).read_bytes()
        for name in before
    } == before
    assert "Made on 2026-01-02 03:04 UTC." in before[ENTRY_FILE_NAME].decode()


def test_a_change_rewrites_the_pages_it_touches_and_dates_the_entry_page(tmp_path: Path) -> None:
    ch = _sample()
    cdir, _ = export(tmp_path, ch)
    aged(cdir)
    ch.messages[0] = replace(ch.messages[0], text="one, edited #a")
    later = datetime(2026, 1, 3, 4, 5, tzinfo=UTC)
    export_html(ch.index(cdir), cdir, ch.messages, ch.info, generated_at=later)
    changed = rewritten(cdir)
    assert "2023-11.html" in changed and "search.html" in changed and "2023-12.html" not in changed
    assert ENTRY_FILE_NAME in changed  # a page changed: the copy is of this moment
    assert "Made on 2026-01-03 04:05 UTC." in (cdir / ENTRY_FILE_NAME).read_text(encoding="utf-8")
    assert "archive.json" in changed  # the digests of the pages that changed


def test_a_run_stopped_half_way_leaves_a_list_the_next_run_can_trust(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pages are listed with an unknown digest before the first one is written: a run that
    stops after writing some pages never leaves a digest that does not match the file."""
    from tgdl.store.html_archive import files as files_module

    ch = _sample()
    cdir, _ = export(tmp_path, ch)
    edited = Channel(info=ch.info, toc=ch.toc)
    edited.add(replace(ch.messages[0], text="one, edited #a"))
    edited.add(ch.messages[1], ("F",), 3)
    real_write = files_module.atomic_write_bytes
    writes = 0

    def fails_on_the_second_page(path: Path, data: bytes) -> None:
        nonlocal writes
        writes += 1
        if writes == 2:
            raise OSError("disk unplugged")
        real_write(path, data)

    monkeypatch.setattr(files_module, "atomic_write_bytes", fails_on_the_second_page)
    with pytest.raises(OSError, match="disk unplugged"):
        export_html(edited.index(cdir), cdir, edited.messages, edited.info, generated_at=WHEN)
    monkeypatch.undo()
    export(tmp_path, ch)  # back to the first content: every page the stopped run wrote is put back
    fresh = tmp_path / "fresh"
    export(fresh, ch)
    _, pages_a = read_pages(cdir)
    _, pages_b = read_pages(fresh / "export" / str(CHAT))
    assert pages_a == pages_b


def test_stale_pages_are_removed_and_nothing_else(tmp_path: Path) -> None:
    ch = _sample()
    cdir, checked = export(tmp_path, ch)
    folder = pages_dir(cdir)
    assert {"contents.html", "folders.html"} <= {p.rsplit("/", 1)[-1] for p in checked.pages}
    mine = folder / "notes-of-the-user.html"
    mine.write_text("mine")
    other = cdir / ".tgdl" / "manifest-extra.json"
    other.write_text("{}")
    download = cdir / "F" / "f.pdf"
    download_bytes = download.read_bytes()
    listed = json.loads((folder / "archive.json").read_text(encoding="utf-8"))
    listed["pages"] += ["../../F/f.pdf", "..\\..\\F\\f.pdf", "../manifest-extra.json", "archive.json"]
    (folder / "archive.json").write_text(json.dumps(listed), encoding="utf-8")
    old_pages = set(listed["pages"])
    smaller = Channel(info=ch.info)
    smaller.add(ch.messages[0])  # the file's post and its month are gone, and the folders page
    cdir2, checked2 = export(tmp_path, smaller, others=frozenset({mine.name}))
    assert cdir2 == cdir
    now = {p.name for p in folder.iterdir()}
    assert mine.read_text() == "mine" and other.read_text() == "{}"
    assert download.read_bytes() == download_bytes
    assert "folders.html" not in now and "folders.html" in old_pages
    assert now == {
        "archive.json",
        "notes-of-the-user.html",
        *(p.rsplit("/", 1)[-1] for p in checked2.pages if "/" in p),
    }
    assert json.loads((folder / "archive.json").read_text(encoding="utf-8"))["pages"] == sorted(
        p.rsplit("/", 1)[-1] for p in checked2.pages if "/" in p
    )


@pytest.mark.parametrize("damage", ["{damaged", '{"pages": "not a list"}', None])
def test_stale_pages_go_even_when_the_list_was_lost(tmp_path: Path, damage: str | None) -> None:
    ch = Channel()
    ch.add(msg(1, "one #a", entities=(TextEntity(4, 2, "hashtag"),)))
    cdir, checked = export(tmp_path, ch)
    folder = pages_dir(cdir)
    tag_pages = {p.rsplit("/", 1)[-1] for p in checked.pages if p.endswith("tags.html") or "/tag-" in p}
    assert len(tag_pages) == 2
    mine = folder / "my-notes.html"
    mine.write_text("<p>notes of the user</p>")
    if damage is None:
        (folder / "archive.json").unlink()
    else:
        (folder / "archive.json").write_text(damage, encoding="utf-8")
    smaller = Channel(info=ch.info)
    smaller.add(msg(1, "one"))  # no hashtag any more: its pages are stale
    _, checked = export(tmp_path, smaller, others=frozenset({mine.name}))  # every file listed or mine
    assert not tag_pages & {p.name for p in folder.iterdir()}
    assert mine.read_text() == "<p>notes of the user</p>"
    export(tmp_path, smaller, others=frozenset({mine.name}))  # and the run after it is clean too


def test_a_copy_written_by_another_version_of_tgdl_is_updated(tmp_path: Path) -> None:
    ch = _sample()
    cdir, _ = export(tmp_path, ch)
    folder = pages_dir(cdir)
    mark = f'<meta name="generator" content="{build.GENERATOR}">'
    older = '<meta name="generator" content="tgdl html archive 0">'
    entry = cdir / ENTRY_FILE_NAME
    entry.write_text(entry.read_text(encoding="utf-8").replace(mark, older), encoding="utf-8")
    stale = folder / "2020-01.html"  # a page of that version that is no longer part of the copy
    page_text = (folder / "2023-11.html").read_text(encoding="utf-8")
    stale.write_text(page_text.replace(mark, older), encoding="utf-8")
    listed = json.loads((folder / "archive.json").read_text(encoding="utf-8"))
    listed["pages"].append(stale.name)
    (folder / "archive.json").write_text(json.dumps(listed), encoding="utf-8")
    export(tmp_path, ch)
    assert mark in entry.read_text(encoding="utf-8")
    assert not stale.exists()


def dead_pid() -> int:
    """The id of a process that has ended."""
    import subprocess

    child = subprocess.Popen([sys.executable, "-I", "-c", "pass"])
    child.wait()
    return child.pid


def test_temporary_files_of_a_killed_export_are_removed_and_nothing_else(tmp_path: Path) -> None:
    ch = _sample()
    cdir, _ = export(tmp_path, ch)
    folder = pages_dir(cdir)
    dead, alive = dead_pid(), os.getppid()
    left = [
        cdir / f".CHANNEL.html.{dead}.tmp",
        cdir / f".INDEX.md.{dead}.tmp",
        cdir / f".index.json.{dead}.tmp",
        cdir / f".index.csv.{dead}.tmp",
        folder / f".2023-11.html.{dead}.tmp",
        folder / f".archive.json.{dead}.tmp",
    ]
    kept = [
        cdir / f".CHANNEL.html.{alive}.tmp",  # a tgdl that is still writing
        folder / f".search.html.{os.getpid()}.tmp",  # this one
        cdir / f".notes.txt.{dead}.tmp",  # not a name tgdl writes there
        cdir / f".2023-11.html.{dead}.tmp",  # a page's name, but pages are not written there
        cdir / "F" / f".CHANNEL.html.{dead}.tmp",  # a folder of the downloads, not tgdl's place
        cdir / f".CHANNEL.html.{dead}.tmp.bak",
        cdir / f"CHANNEL.html.{dead}.tmp",
    ]
    for path in left + kept:
        path.write_text("half written")
    export_html(ch.index(cdir), cdir, ch.messages, ch.info, generated_at=WHEN)
    catalog.export_all(ch.index(cdir), cdir, ch.messages, ch.info, formats=("md", "json", "csv"))
    assert [p.name for p in left if p.exists()] == []
    assert all(p.read_text() == "half written" for p in kept)


def test_a_listed_file_that_tgdl_did_not_write_is_never_removed(tmp_path: Path) -> None:
    ch = _sample()
    cdir, _ = export(tmp_path, ch)
    folder = pages_dir(cdir)
    mine = folder / "my-notes.html"
    mine.write_text("<p>notes of the user</p>")
    listed = json.loads((folder / "archive.json").read_text(encoding="utf-8"))
    listed["pages"].append(mine.name)  # a hand-edited or foreign list names the user's file
    (folder / "archive.json").write_text(json.dumps(listed), encoding="utf-8")
    export(tmp_path, ch, others=frozenset({mine.name}))
    assert mine.read_text() == "<p>notes of the user</p>"


def test_a_page_that_tgdl_did_not_write_is_never_replaced(tmp_path: Path) -> None:
    cdir = tmp_path / "export" / str(CHAT)
    cdir.mkdir(parents=True)
    (cdir / ENTRY_FILE_NAME).write_text("<html>the user's own page</html>")
    ch = _sample()
    with pytest.raises(ArchiveError, match="was not written by tgdl"):
        export_html(ch.index(cdir), cdir, ch.messages, ch.info)
    assert (cdir / ENTRY_FILE_NAME).read_text() == "<html>the user's own page</html>"
    assert not pages_dir(cdir).exists()


@pytest.mark.parametrize("where", [(), (".tgdl",), (".tgdl", "html")])
def test_a_downloaded_file_in_the_way_stops_the_export(tmp_path: Path, where: tuple[str, ...]) -> None:
    cdir = tmp_path / "export" / str(CHAT)
    name = ENTRY_FILE_NAME.lower() if not where else "x.html"
    ch = Channel()
    ch.add(msg(1, media=media(MediaKind.DOCUMENT, name, 3)), where, 3)
    with pytest.raises(ArchiveError, match="where the offline copy would be written"):
        export_html(ch.index(cdir), cdir, ch.messages, ch.info)
    assert not (cdir / ENTRY_FILE_NAME).exists() or where == ()


def test_a_download_at_the_entry_page_left_out_of_the_index_stops_the_export(tmp_path: Path) -> None:
    ch = _sample()
    cdir, _ = export(tmp_path, ch)
    shared = (cdir / ENTRY_FILE_NAME).read_bytes()  # a copy someone made with tgdl and posted
    (cdir / ENTRY_FILE_NAME).unlink()
    posted = ch.add(msg(3, "my copy", media=media(MediaKind.DOCUMENT, ENTRY_FILE_NAME, len(shared))))
    (cdir / ENTRY_FILE_NAME).write_bytes(shared)  # downloaded and moved to the top of the folder
    manifest = Manifest.load(cdir / ".tgdl")
    manifest._records[posted.id] = ManifestRecord(posted.id, ENTRY_FILE_NAME, size=len(shared))
    manifest.save()
    with pytest.raises(ArchiveError, match="where the offline copy would be written"):
        export_html(ch.index(cdir), cdir, ch.messages, ch.info)  # an index without that document
    assert (cdir / ENTRY_FILE_NAME).read_bytes() == shared


def test_a_file_arranged_to_the_entry_page_gets_another_name(tmp_path: Path) -> None:
    """The user moves a posted page to the top of the channel folder under the entry page's
    name: the arrangement gives it another name, so the offline copy can still be made."""
    from tgdl.store.arrangement import apply_to_entries

    ch = _sample()
    posted = ch.add(msg(3, "a page", media=media(MediaKind.DOCUMENT, "page.html", 5)), ("Docs",), None)
    cdir = tmp_path / "export" / str(CHAT)
    index = ch.index(cdir)
    moved = apply_to_entries(index.entries, cdir, [{"op": "rename", "id": posted.id, "name": "CHANNEL.html"}])
    assert [e.path for e in moved] == [cdir / "Docs" / "CHANNEL.html"]
    apply_to_entries(index.entries, cdir, [{"op": "move", "ids": [posted.id], "to": []}])
    (entry,) = [e for e in index.entries if e.msg.id == posted.id]
    assert entry.path == cdir / "CHANNEL (2).html"
    export_html(index, cdir, ch.messages, ch.info, generated_at=WHEN)  # nothing in the way
    assert build.GENERATOR_NAME in (cdir / ENTRY_FILE_NAME).read_text(encoding="utf-8")


def test_a_downloaded_file_already_at_the_entry_page_still_stops_the_export(tmp_path: Path) -> None:
    """Downloaded to the top of the folder as CHANNEL.html before the name was tgdl's own:
    the arrangement now places it at "CHANNEL (2).html", but until it is moved there the
    file at CHANNEL.html is the user's, and the export still refuses to write over it."""
    ch = _sample()
    posted = ch.add(msg(3, "a page", media=media(MediaKind.DOCUMENT, ENTRY_FILE_NAME, 5)), (), None)
    cdir = tmp_path / "export" / str(CHAT)
    cdir.mkdir(parents=True)
    (cdir / ENTRY_FILE_NAME).write_bytes(b"x" * 5)  # downloaded there by an earlier version
    manifest = Manifest.load(cdir / ".tgdl")
    manifest._records[posted.id] = ManifestRecord(posted.id, ENTRY_FILE_NAME, size=5, status=EntryStatus.DONE)
    manifest.save()
    index = ch.index(cdir)
    from tgdl.store.arrangement import apply_to_entries

    apply_to_entries(index.entries, cdir, [{"op": "rename", "id": posted.id, "name": "x.html"}])
    apply_to_entries(index.entries, cdir, [{"op": "rename", "id": posted.id, "name": ENTRY_FILE_NAME}])
    (entry,) = [e for e in index.entries if e.msg.id == posted.id]
    assert entry.path.name == "CHANNEL (2).html"
    with pytest.raises(ArchiveError, match="where the offline copy would be written"):
        export_html(index, cdir, ch.messages, ch.info)
    assert (cdir / ENTRY_FILE_NAME).read_bytes() == b"x" * 5


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are folders linked on Windows")
def test_a_pages_folder_that_is_a_junction_is_refused(tmp_path: Path) -> None:
    import _winapi

    cdir = tmp_path / "export" / str(CHAT)
    (cdir / ".tgdl").mkdir(parents=True)
    elsewhere = tmp_path / "my site"
    elsewhere.mkdir()
    (elsewhere / "search.html").write_text("my own page")
    _winapi.CreateJunction(str(elsewhere), str(pages_dir(cdir)))
    ch = _sample()
    try:
        with pytest.raises(ArchiveError, match="is a link"):
            export_html(ch.index(cdir), cdir, ch.messages, ch.info)
    finally:
        os.rmdir(pages_dir(cdir))  # the junction, not the folder it leads to
    assert (elsewhere / "search.html").read_text() == "my own page"
    assert sorted(p.name for p in elsewhere.iterdir()) == ["search.html"]
    assert not (cdir / ENTRY_FILE_NAME).exists()


def test_registered_as_an_export_format(tmp_path: Path) -> None:
    assert "html" in catalog.FORMATS
    ch = _sample()
    cdir = tmp_path / "c"
    out = catalog.export_all(ch.index(cdir), cdir, ch.messages, ch.info, formats=("md", "html"))
    assert out == {"md": cdir / "INDEX.md", "html": cdir / ENTRY_FILE_NAME}
    parse_ok((cdir / ENTRY_FILE_NAME).read_text(encoding="utf-8"))


def test_without_channel_info(tmp_path: Path) -> None:
    ch = _sample()
    cdir = tmp_path / "-100555"
    export_html(ch.index(cdir), cdir)  # no history, no info: the entries' posts only
    entry, pages = read_pages(cdir)
    checked = check_archive(entry, pages, file_exists=lambda p: (cdir / p).is_file(), script=SCRIPT)
    assert page(checked, ENTRY_FILE_NAME).find("h1").text() == "-100555"
    assert len([p for p in checked.pages if p.endswith("2023-12.html")]) == 1


def test_the_history_message_wins_over_the_entry_copy(tmp_path: Path) -> None:
    ch = _sample()
    cdir = tmp_path / "c"
    index = ch.index(cdir)
    enriched = replace(index.entries[0].msg, text="caption copied from the album")
    index.entries[0].msg = enriched
    archive = build_archive(ch.info, ch.messages, index, {})
    assert "caption copied" not in archive.pages["2023-11.html"]  # the history's message wins
