from __future__ import annotations

import pytest
from drive_fakes import StreamApi

from tgdl.downloader import stream as stream_module
from tgdl.downloader.stream import PART_SIZE, read_file
from tgdl.tdlib.client import TdError

MSG = 7
FILE = StreamApi.file_id(MSG)


def content(size: int) -> bytes:
    return bytes((i // 7 + i) % 256 for i in range(size))


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        recorded.append(seconds)

    monkeypatch.setattr(stream_module, "_sleep", fake_sleep)
    return recorded


async def collect(api: StreamApi, size: int, window: int = 4) -> bytes:
    out = bytearray()
    async for part in read_file(api, FILE, size, window=window):
        out += part
    return bytes(out)


async def test_parts_come_out_in_file_order_whatever_arrives_first() -> None:
    data = content(5 * PART_SIZE + 4321)
    api = StreamApi({MSG: data})
    api.delay = lambda offset: 0.03 if offset == 0 else 0.0  # the first part is the slowest
    assert await collect(api, len(data), window=6) == data
    assert [offset for _, offset in api.reads] == [i * PART_SIZE for i in range(6)]


async def test_at_most_window_requests_in_flight() -> None:
    data = content(9 * PART_SIZE)
    api = StreamApi({MSG: data})
    api.delay = lambda offset: 0.005
    assert await collect(api, len(data), window=3) == data
    assert api.max_in_flight == 3


@pytest.mark.parametrize("size", [1, PART_SIZE - 1, PART_SIZE, PART_SIZE + 1, 2 * PART_SIZE])
async def test_sizes_around_part_boundaries(size: int) -> None:
    data = content(size)
    assert await collect(StreamApi({MSG: data}), size) == data


async def test_flood_wait_is_waited_out(sleeps: list[float]) -> None:
    data = content(2 * PART_SIZE)
    api = StreamApi({MSG: data})
    api.errors[(MSG, PART_SIZE)] = [TdError(429, "Too Many Requests: retry after 17")]
    assert await collect(api, len(data)) == data
    assert sleeps == [17]


async def test_transient_errors_are_retried_then_raised(sleeps: list[float]) -> None:
    data = content(PART_SIZE + 10)
    api = StreamApi({MSG: data})
    api.errors[(MSG, 0)] = [TdError(408, "no response within 120s"), TdError(500, "Internal")]
    assert await collect(api, len(data)) == data
    assert sleeps == [1.0, 2.0]

    api.errors[(MSG, 0)] = [TdError(503, "down")] * 10
    with pytest.raises(TdError, match="down"):
        await collect(api, len(data))


async def test_permanent_error_is_not_retried(sleeps: list[float]) -> None:
    api = StreamApi({MSG: content(PART_SIZE)})
    api.errors[(MSG, 0)] = [TdError(400, "File reference can't be repaired")]
    with pytest.raises(TdError, match="repaired"):
        await collect(api, PART_SIZE)
    assert sleeps == []
    assert len(api.reads) == 1


async def test_wrong_part_length_is_an_error() -> None:
    data = content(PART_SIZE + 100)
    api = StreamApi({MSG: data})
    with pytest.raises(TdError, match=r"got 100 bytes at offset 1048576, expected 5000"):
        await collect(api, PART_SIZE + 5000)  # the announced size was wrong


async def test_unknown_size_cannot_be_streamed() -> None:
    with pytest.raises(TdError, match="no known size"):
        await collect(StreamApi({MSG: b""}), 0)


async def test_closing_the_stream_cancels_reads_in_flight() -> None:
    data = content(8 * PART_SIZE)
    api = StreamApi({MSG: data})
    api.delay = lambda offset: 0.0 if offset == 0 else 30.0
    stream = read_file(api, FILE, len(data), window=4)
    first = await stream.__anext__()
    assert first == data[:PART_SIZE]
    await stream.aclose()
    assert api.in_flight == 0
    assert api.cancelled_reads >= 1
