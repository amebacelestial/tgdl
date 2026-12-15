"""Hand-built Entry / IndexResult objects for the store-ops tests (no indexer pipeline)."""

from __future__ import annotations

from pathlib import Path

from tgdl.models import (
    ChannelInfo,
    Context,
    Entry,
    EntryStatus,
    IndexResult,
    Layout,
    Message,
    StrategyResult,
    load_channel,
)

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "store_channel.json"

M1 = "Álbum 1 – Introdução"
M2 = "Álbum 2 – Ópera"


def load_fixture() -> tuple[ChannelInfo, list[Message]]:
    return load_channel(FIXTURE)


def write_file(path: Path, size: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


def strategy(
    sid: str = "toc_hierarchical",
    label: str = "Table of contents (hierarchical)",
    layout: Layout = Layout.STRUCTURED,
    score: float = 0.91,
) -> StrategyResult:
    return StrategyResult(
        strategy=sid,
        label=label,
        layout=layout,
        contexts={},
        score=score,
        stats={"sections": 2, "coverage": 0.75, "ids": frozenset({3, 1})},
        notes=["2 sections found"],
    )


def fixture_result(
    channel_dir: Path, *, write: bool = True
) -> tuple[ChannelInfo, list[Message], IndexResult]:
    """Entries for the fixture channel: one DONE video, one PARTIAL video, a PENDING pdf and a
    PENDING photo. With `write`, the DONE/PARTIAL files are created on disk."""
    info, messages = load_fixture()
    by_id = {m.id: m for m in messages}
    specs = [
        (
            2097152,
            (M1,),
            "Serenata em violões acústicos",
            1,
            f"{M1}/01. Serenata em violões acústicos.mp4",
            EntryStatus.DONE,
        ),
        (3145728, (M2,), "Músicas e cânticos", 1, f"{M2}/01. Músicas e cânticos.mp4", EntryStatus.PARTIAL),
        (4194304, (M2,), None, None, f"{M2}/material/letras_estudio.pdf", EntryStatus.PENDING),
        (6291456, (), None, None, "_extras/6291456.jpg", EntryStatus.PENDING),
    ]
    entries = []
    for msg_id, folders, caption, seq, rel, status in specs:
        path = channel_dir.joinpath(*rel.split("/"))
        entry = Entry(
            msg=by_id[msg_id],
            ctx=Context(folders=folders, caption=caption, seq=seq),
            path=path,
            status=status,
        )
        if write and status is EntryStatus.DONE:
            write_file(path, entry.size)
        elif write and status is EntryStatus.PARTIAL:
            write_file(path, entry.size // 2)
        entries.append(entry)
    sr = strategy()
    fallback = strategy("linear", "Linear", Layout.LINEAR, 0.1)
    result = IndexResult(entries=entries, strategy=sr, candidates=[sr, fallback], duplicates=1, collisions=0)
    return info, messages, result
