"""Sources: the corrections decided after the review of how sources are read — a source
after `--types`, a contradiction that concerns one source of several, `--from-file -` on a
terminal and files that are no list of sources, invisible characters in what is echoed.
With the fakes of `test_ui_sources`; nothing here connects."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from test_ui_sources import n, run_cli, squeezed

from tgdl import cli
from tgdl.app import EXIT_ERROR, EXIT_OK, EXIT_USAGE, App


def no_app(monkeypatch: pytest.MonkeyPatch) -> None:
    """The usage errors below end before any App (no session, no log, no connection)."""
    monkeypatch.setattr(App, "__init__", lambda *a, **k: pytest.fail("the app was started"))


# ─── a source after --types ───────────────────────────────────


@pytest.mark.parametrize(
    ("command", "word"),
    [
        (["download", "@a", "--types", "video"], "Jazz"),  # a title in another case than an extension
        (["download", "@a", "--types", "video"], "@b"),
        (["download", "@a", "--types", "video"], "https://t.me/b"),
        (["download", "@a", "--types", "video"], "t.me/b/15"),
        (["download", "@a", "--types", "video"], "My Channel"),
        (["download", "@a", "--types", "video"], "-1001234567890"),
        (["download", "@a", "--types", "pdf"], "Música"),
        (["download", "@a", "--types", "pdf"], "tar.gz"),  # a dot inside: no extension tgdl reads
        (["download", "@a", "--types", "pdf"], "averylongtitleword"),
        (["sync", "--types", "video"], "Jazz"),
        (["export", "x", "--types", "video"], "@b"),
    ],
)
def test_a_source_after_types_is_a_usage_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], command: list[str], word: str
) -> None:
    """`tgdl download @a --types video Jazz --yes` took "Jazz" for an extension and
    dropped the chat without a word."""
    no_app(monkeypatch)
    with pytest.raises(SystemExit) as stop:
        cli.main([*command, word, "--yes"] if command[0] == "download" else [*command, word])
    assert stop.value.code == EXIT_USAGE
    error = squeezed(capsys.readouterr().err)
    assert squeezed(f"argument --types: invalid file type {word!r}") in error
    assert squeezed("every word after --types is read as a file type: name the sources before it") in error


@pytest.mark.parametrize(
    "words",
    [
        ["video", "pdf", "epub"],
        ["video,pdf", ".srt", "ext:SRT"],
        ["MKV", "mp4", "7z", "001", "x264"],
        ["torrent", "safetensors"],  # longer than a media extension, still an extension
        ["ALL"],
    ],
)
def test_real_file_types_are_still_taken(words: list[str]) -> None:
    args = cli.build_parser().parse_args(["download", "@a", "--types", *words])
    assert args.types == words and args.sources == ["@a"]


def test_the_help_says_where_the_sources_go(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["download", "--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert "every word after --types is read as a file type: name the sources before it" in out


# ─── a contradiction that concerns one source of several ──────


def test_a_chat_named_whole_takes_its_links_before_messages_is_judged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`tgdl download @x https://t.me/x/15 --messages 10`: the chat is named whole, so the
    link adds nothing (the union rule) and nothing contradicts --messages."""
    code, out, _, manager, _ = run_cli(
        monkeypatch,
        tmp_path,
        "download",
        "https://t.me/photoclub/15?single",
        "@photoclub",
        "--messages",
        "10",
        "--yes",
    )
    assert code == EXIT_OK, out
    assert manager.runs == [[n(10)]]
    assert "Selection: message 10 — 1 of 5 pending files matches" in out


def test_with_several_sources_a_contradicted_link_is_one_unusable_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    code, out, _, manager, _ = run_cli(
        monkeypatch,
        tmp_path,
        "download",
        "https://t.me/photoclub/15?single",
        "Private Notes",
        "--messages",
        "5-6",
        "--yes",
    )
    assert code == EXIT_ERROR, out
    assert manager.runs == [[n(5), n(6)]]
    assert out.index("1 source cannot be used") < out.index("Going on with the 1 chat that can be used")
    summary = squeezed(out[out.index("Summary") :])
    assert squeezed("https://t.me/photoclub/15?single") in summary
    assert squeezed("--messages leaves out post 15: nothing could be downloaded from that link") in summary


def test_a_contradicted_link_does_not_take_the_other_links_of_its_chat_along(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    code, out, _, manager, _ = run_cli(
        monkeypatch,
        tmp_path,
        "download",
        "https://t.me/photoclub/15?single",
        "https://t.me/photoclub/10",
        "--messages",
        "10",
        "--yes",
    )
    assert code == EXIT_ERROR, out
    assert manager.runs == [[n(10)]]
    summary = squeezed(out[out.index("Summary") :])
    assert squeezed("https://t.me/photoclub/15?single") in summary
    assert squeezed("--messages leaves out post 15") in summary


def test_with_one_source_the_contradiction_is_still_a_usage_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    no_app(monkeypatch)
    with pytest.raises(SystemExit) as stop:
        cli.main(["download", "https://t.me/photoclub/15?single", "--messages", "10", "--yes"])
    assert stop.value.code == EXIT_USAGE
    assert squeezed("--messages leaves out post 15 of https://t.me/photoclub/15?single") in squeezed(
        capsys.readouterr().err
    )


# ─── --from-file: a terminal, and files that are no list of sources ──


class Terminal:
    """Standard input that is the terminal: reading it would wait for the user."""

    class buffer:  # the attribute of `sys.stdin`
        @staticmethod
        def read(size: int = -1) -> bytes:
            raise AssertionError("standard input was read")

    @staticmethod
    def isatty() -> bool:
        return True


@pytest.mark.parametrize("yes", [["--yes"], []])
def test_standard_input_that_is_the_terminal_is_a_usage_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], yes: list[str]
) -> None:
    """`tgdl download --from-file -` typed in a terminal waited for input without a word."""
    no_app(monkeypatch)
    monkeypatch.setattr("sys.stdin", Terminal())
    with pytest.raises(SystemExit) as stop:
        cli.main(["download", "--from-file", "-", *yes])
    assert stop.value.code == EXIT_USAGE
    error = squeezed(capsys.readouterr().err)
    assert squeezed("--from-file - reads the sources from standard input, which is this terminal") in error
    assert squeezed("cat sources.txt | tgdl download --from-file - --yes") in error


class Piped:
    def __init__(self, data: bytes) -> None:
        self.buffer = io.BytesIO(data)

    @staticmethod
    def isatty() -> bool:
        return False


def write(path: Path, data: bytes) -> str:
    path.write_bytes(data)
    return str(path)


@pytest.mark.parametrize(
    ("data", "problem"),
    [
        (b"\x00\x00\x00\x18ftypmp42" + bytes(range(256)) * 40, "is not UTF-8 text"),  # a video
        (b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00", "is not a text file"),  # valid UTF-8, with NULs
        (b"2026-12-14 10:00:01 INFO a line of a log\n" * 30_000, "is larger than 1 MB"),
        (
            b"".join(b"@channel%d\n" % i for i in range(1001)),
            "has 1001 sources: one command takes at most 1000",
        ),
    ],
)
def test_a_file_that_is_no_list_of_sources_is_refused_at_once(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    data: bytes,
    problem: str,
) -> None:
    no_app(monkeypatch)
    for source, label in ((write(tmp_path / "list.txt", data), "the file"), ("-", "standard input")):
        monkeypatch.setattr("sys.stdin", Piped(data))
        with pytest.raises(SystemExit) as stop:
            cli.main(["download", "--from-file", source, "--yes"])
        assert stop.value.code == EXIT_USAGE
        error = squeezed(capsys.readouterr().err)
        assert squeezed(problem) in error and squeezed(f"--from-file: {label}") in error


def test_a_long_list_within_the_limits_is_read(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from tgdl.sources import sources_from_args

    listing = b"# my channels\n" + b"".join(b"@channel%d\n" % i for i in range(1000))
    texts = sources_from_args([], write(tmp_path / "list.txt", listing), yes=True)
    assert len(texts) == 1000 and texts[0] == "@channel0"


# ─── invisible characters in what is echoed ───────────────────


def test_an_invisible_character_in_a_link_is_shown_in_the_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A zero-width space inside a pasted link made the error quote a link that looks fine."""
    code, out, _, manager, _ = run_cli(
        monkeypatch, tmp_path, "download", "https://t.me/photo\u200bclub/15", "--yes"
    )
    assert code == EXIT_USAGE and manager.runs == []
    assert "\u200b" not in out
    assert "Telegram does not read https://t.me/photo\ufffdclub/15 as one of its links" in out


def test_a_byte_order_mark_inside_a_list_is_shown_in_the_table(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Two lists joined into one: the second one's byte-order mark is inside the text."""
    listing = write(tmp_path / "list.txt", "\ufeffPrivate Notes\n\ufeff@nobody_here\n".encode())
    code, out, _, manager, _ = run_cli(monkeypatch, tmp_path, "download", "--from-file", listing, "--yes")
    assert code == EXIT_ERROR and manager.runs == [[n(5), n(6)]]
    assert "\ufeff" not in out and "\ufffd@nobody_here" in out


@pytest.mark.parametrize(
    ("text", "seen"),
    [
        ("@chan\u200bnel", "@chan\ufffdnel"),  # zero-width space
        ("chan\u2060nel\ufeff", "chan\ufffdnel\ufffd"),  # word joiner, byte-order mark
        ("t.me/a\u200db", "t.me/a\ufffdb"),  # a joiner between two plain letters joins nothing
        ("\u200c@name", "\ufffd@name"),
        ("x\u061cy\u180ez", "x\ufffdy\ufffdz"),  # Arabic letter mark, Mongolian vowel separator
    ],
)
def test_shown_makes_invisible_characters_visible(text: str, seen: str) -> None:
    from tgdl.sources import shown

    assert shown(text) == seen


@pytest.mark.parametrize(
    "name",
    [
        "Family \U0001f468\u200d\U0001f469\u200d\U0001f467 photos",  # an emoji made with joiners
        # a flag: tag characters
        "\U0001f3f4\U000e0067\U000e0062\U000e0065\U000e006e\U000e0067\U000e007f England",
        "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645",  # Persian: a non-joiner between letters
        "\u0915\u094d\u200d\u0937",  # Devanagari: a joiner in a conjunct
        "Caf\u00e9 \u2764\ufe0f Cr\u00e8me",  # a variation selector
        "Soft\u00adhyphen",
    ],
)
def test_ordinary_names_are_shown_as_they_are(name: str) -> None:
    from tgdl.app.sources import shown_title
    from tgdl.models import Chat
    from tgdl.sources import shown

    assert shown(name) == name and shown_title(Chat(-1001, name)) == name
