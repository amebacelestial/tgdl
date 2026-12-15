from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from drive_fakes import REASON_MESSAGES, FakeDrive

from tgdl.remote.base import RemoteAuthError, RemoteError, RemoteQuotaError, RemoteRefusedError
from tgdl.remote.gdrive import CHUNK_UNIT, GoogleDrive

UNIT = CHUNK_UNIT


@pytest.fixture
def drive():
    with FakeDrive() as fake:
        yield fake


def payload(size: int, seed: int = 7) -> bytes:
    return bytes((i * seed + i // 251) % 256 for i in range(size))


async def parts(data: bytes, step: int = 100_000) -> AsyncIterator[bytes]:
    """Bytes in pieces that do not line up with the upload chunks."""
    for i in range(0, len(data), step):
        yield data[i : i + step]


async def test_account_reports_user_and_free_space(drive: FakeDrive, tmp_path: Path) -> None:
    account = await drive.client(tmp_path).account()
    assert (account.name, account.email) == ("Test User", "user@example.com")
    assert account.free == drive.quota_limit - drive.quota_usage


async def test_ensure_path_creates_once_and_reuses(drive: FakeDrive, tmp_path: Path) -> None:
    client = drive.client(tmp_path)
    leaf = await client.ensure_path(client.root_id, ["tgdl", "Series", "Season 1"])
    again = await client.ensure_path(client.root_id, ["tgdl", "Series", "Season 1"])
    sibling = await client.ensure_path(client.root_id, ["tgdl", "Series", "Season 2"])
    assert leaf == again != sibling
    assert sorted(drive.tree()) == ["tgdl", "tgdl/Series", "tgdl/Series/Season 1", "tgdl/Series/Season 2"]
    assert drive.count("POST", "/drive/v3/files") == 4  # one creation per folder
    # Only the pre-existing root is listed: folders created here are known to be empty.
    assert drive.count("GET", "/drive/v3/files") == 1


async def test_existing_folders_are_found_ignoring_case_and_trash(drive: FakeDrive, tmp_path: Path) -> None:
    drive.add("Old", trashed=True)
    kept = drive.add("Fotos")
    client = drive.client(tmp_path)
    assert await client.ensure_folder(client.root_id, "fotos") == kept
    recreated = await client.ensure_folder(client.root_id, "Old")
    assert recreated != kept
    assert sorted(drive.children()) == ["Fotos", "Old"]


async def test_concurrent_requests_do_not_duplicate_folders(drive: FakeDrive, tmp_path: Path) -> None:
    import asyncio

    client = drive.client(tmp_path)
    ids = await asyncio.gather(*(client.ensure_path(client.root_id, ["a", "b"]) for _ in range(8)))
    assert len(set(ids)) == 1
    assert sorted(drive.tree()) == ["a", "a/b"]


async def test_folder_creation_whose_answer_is_lost_is_not_repeated(drive: FakeDrive, tmp_path: Path) -> None:
    client = drive.client(tmp_path)
    drive.fail_next("POST", "/drive/v3/files", "drop_after")
    folder = await client.ensure_folder(client.root_id, "Series")
    assert list(drive.children()) == ["Series"]
    assert drive.children()["Series"]["id"] == folder


async def test_listing_is_paged_and_cached(drive: FakeDrive, tmp_path: Path) -> None:
    folder = drive.add("big")
    for i in range(7):
        drive.add(f"file {i}.bin", folder, content=bytes([i]) * (i + 1))
    drive.add("sub", folder)
    drive.page_size = 3
    client = drive.client(tmp_path)
    listing = await client.listing(folder)
    assert len(listing.files) == 7
    assert listing.folder_count == 1
    found = listing.file("FILE 3.BIN")
    assert found is not None
    assert (found.size, found.md5) == (4, hashlib.md5(bytes([3]) * 4).hexdigest())
    calls = drive.count("GET", "/drive/v3/files")
    assert calls == 3  # 8 children, 3 per page
    await client.listing(folder)
    assert drive.count("GET", "/drive/v3/files") == calls
    await client.listing(folder, refresh=True)
    assert drive.count("GET", "/drive/v3/files") == 2 * calls


async def test_upload_in_chunks(drive: FakeDrive, tmp_path: Path) -> None:
    client = drive.client(tmp_path, chunk_size=2 * UNIT)
    data = payload(5 * UNIT + 12345)
    seen: list[int] = []
    folder = await client.ensure_folder(client.root_id, "videos")
    remote = await client.upload(
        folder,
        "01. Intro.mp4",
        len(data),
        parts(data),
        mime_type="video/mp4",
        modified=1_700_000_000,
        on_progress=seen.append,
    )
    stored = drive.children(folder)["01. Intro.mp4"]
    assert stored["content"] == data
    assert stored["mimeType"] == "video/mp4"
    assert stored["modifiedTime"] == "2023-11-14T22:13:20Z"
    assert (remote.id, remote.size, remote.md5) == (stored["id"], len(data), hashlib.md5(data).hexdigest())
    assert seen == [2 * UNIT, 4 * UNIT, len(data)]
    total = len(data)
    assert drive.ranges == [
        f"bytes 0-{2 * UNIT - 1}/{total}",
        f"bytes {2 * UNIT}-{4 * UNIT - 1}/{total}",
        f"bytes {4 * UNIT}-{total - 1}/{total}",
    ]
    # The new file is known without listing the folder again.
    assert (await client.listing(folder)).file("01. intro.mp4") == remote


@pytest.mark.parametrize("size", [1, UNIT - 1, UNIT, 2 * UNIT, 4 * UNIT])
async def test_upload_sizes_around_chunk_boundaries(drive: FakeDrive, tmp_path: Path, size: int) -> None:
    client = drive.client(tmp_path, chunk_size=2 * UNIT)
    data = payload(size, seed=11)
    remote = await client.upload(client.root_id, "x.bin", size, parts(data, 70_001))
    assert drive.children()["x.bin"]["content"] == data
    assert remote.size == size


async def test_upload_of_an_empty_file(drive: FakeDrive, tmp_path: Path) -> None:
    client = drive.client(tmp_path)
    remote = await client.upload(client.root_id, "empty.txt", 0, parts(b""), mime_type="text/plain")
    assert drive.children()["empty.txt"]["content"] == b""
    assert remote.size == 0
    assert drive.sessions == {}


@pytest.mark.parametrize("mode", ["503", "429", "drop", "drop_after", "partial"])
async def test_a_failed_chunk_is_resumed_not_restarted(drive: FakeDrive, tmp_path: Path, mode: str) -> None:
    client = drive.client(tmp_path, chunk_size=2 * UNIT)
    data = payload(6 * UNIT + 99, seed=3)
    await client.listing(client.root_id)
    session_puts = "/upload/session/"
    drive.fail_next("PUT", session_puts, "none")  # first chunk goes through
    drive.fail_next("PUT", session_puts, mode)  # second chunk hits the failure
    remote = await client.upload(client.root_id, "movie.mkv", len(data), parts(data))
    assert drive.children()["movie.mkv"]["content"] == data
    assert remote.md5 == hashlib.md5(data).hexdigest()
    assert len(drive.sessions) == 1  # the same session was continued
    # Every byte was accepted exactly once: the fake rejects chunks that overlap or skip.
    if mode != "partial":
        assert f"bytes */{len(data)}" in drive.ranges  # the client asked where the session was


async def test_a_failed_last_chunk_is_resumed(drive: FakeDrive, tmp_path: Path) -> None:
    client = drive.client(tmp_path, chunk_size=2 * UNIT)
    data = payload(2 * UNIT + 5, seed=5)
    drive.fail_next("PUT", "/upload/session/", "none")
    drive.fail_next("PUT", "/upload/session/", "drop_after")  # stored, answer lost
    remote = await client.upload(client.root_id, "a.bin", len(data), parts(data))
    assert drive.children()["a.bin"]["content"] == data
    assert remote.size == len(data)
    assert len([i for i in drive.items.values() if i["name"] == "a.bin"]) == 1


async def test_expired_session_and_persistent_failures_raise(drive: FakeDrive, tmp_path: Path) -> None:
    client = drive.client(tmp_path, chunk_size=UNIT, retries=2)
    data = payload(3 * UNIT)
    drive.fail_next("PUT", "/upload/session/", "expired")
    with pytest.raises(RemoteError, match="session expired"):
        await client.upload(client.root_id, "a.bin", len(data), parts(data))
    drive.fail_next("PUT", "/upload/session/", "503", times=20)
    with pytest.raises(RemoteError, match="upload failed"):
        await client.upload(client.root_id, "b.bin", len(data), parts(data))
    assert drive.children() == {}


async def test_storage_full_is_not_retryable(drive: FakeDrive, tmp_path: Path) -> None:
    client = drive.client(tmp_path)
    drive.fail_next("POST", "/upload/drive/v3/files", "quota")
    with pytest.raises(RemoteQuotaError, match="quota") as info:
        await client.upload(client.root_id, "a.bin", 10, parts(b"0123456789"))
    assert info.value.retryable is False


#: 403 reasons the "Resolve errors" guide of the Drive API gives for a limit of the account, of a
#: shared drive or of the Google Cloud project: no other request can succeed either.
LIMITS = [
    "dailyLimitExceeded",
    "storageQuotaExceeded",
    "teamDriveFileLimitExceeded",
    "activeItemCreationLimitExceeded",
]
#: 403 reasons it gives for one file or folder: the other files are not concerned.
REFUSALS = [
    "insufficientFilePermissions",
    "appNotAuthorizedToFile",
    "numChildrenInNonRootLimitExceeded",
    "myDriveHierarchyDepthLimitExceeded",
    "teamDriveHierarchyTooDeep",
]


@pytest.mark.parametrize("reason", LIMITS)
async def test_a_limit_of_google_is_not_retried_and_says_so(
    drive: FakeDrive, tmp_path: Path, reason: str
) -> None:
    client = drive.client(tmp_path)
    drive.fail_next("POST", "/upload/drive/v3/files", f"403:{reason}")
    with pytest.raises(RemoteQuotaError) as info:
        await client.upload(client.root_id, "a.bin", 10, parts(b"0123456789"))
    assert info.value.retryable is False
    text = str(info.value)
    assert text.startswith("Google Drive could not start an upload: ")
    assert f"(a Google limit: {REASON_MESSAGES[reason]})" in text
    assert drive.count("POST", "/upload/drive/v3/files") == 1  # not asked again


def test_each_limit_is_named() -> None:
    from tgdl.remote.gdrive import _error
    from tgdl.remote.http import Response

    def message(reason: str) -> str:
        body = f'{{"error": {{"errors": [{{"reason": "{reason}"}}], "message": "x"}}}}'.encode()
        return str(_error(Response(403, {}, body), "start an upload"))

    assert message("storageQuotaExceeded").startswith(
        "Google Drive could not start an upload: the storage of the Google account is full"
    )
    assert "Queries per day" in message("dailyLimitExceeded")
    assert "shared drive" in message("teamDriveFileLimitExceeded")
    assert "500 million" in message("activeItemCreationLimitExceeded")


@pytest.mark.parametrize("reason", REFUSALS)
async def test_a_refusal_for_one_file_is_that_files_failure(
    drive: FakeDrive, tmp_path: Path, reason: str
) -> None:
    client = drive.client(tmp_path)
    drive.fail_next("POST", "/upload/drive/v3/files", f"403:{reason}")
    with pytest.raises(RemoteRefusedError) as info:
        await client.upload(client.root_id, "a.bin", 10, parts(b"0123456789"))
    # Not the login and not a limit of the account: the run goes on with the other files.
    assert not isinstance(info.value, RemoteAuthError | RemoteQuotaError) and info.value.retryable
    assert str(info.value) == f"Google Drive could not start an upload: {REASON_MESSAGES[reason]}"
    assert drive.count("POST", "/upload/drive/v3/files") == 1


async def test_a_folder_the_drive_refuses_to_create_is_not_asked_again(
    drive: FakeDrive, tmp_path: Path
) -> None:
    client = drive.client(tmp_path)
    drive.fail_next("POST", "/drive/v3/files", "403:numChildrenInNonRootLimitExceeded")
    with pytest.raises(RemoteRefusedError, match="number of children"):
        await client.ensure_folder(client.root_id, "Series")
    assert drive.count("POST", "/drive/v3/files") == 1 and drive.tree() == {}


@pytest.mark.parametrize(
    "mode", ["403:userRateLimitExceeded", "403:rateLimitExceeded", "429:rateLimitExceeded"]
)
async def test_rate_limits_back_off_and_go_on(drive: FakeDrive, tmp_path: Path, mode: str) -> None:
    client = drive.client(tmp_path)
    drive.fail_next("POST", "/upload/drive/v3/files", mode, times=2)
    remote = await client.upload(client.root_id, "a.bin", 10, parts(b"0123456789"))
    assert remote.size == 10 and drive.children()["a.bin"]["content"] == b"0123456789"
    assert drive.count("POST", "/upload/drive/v3/files") == 3


async def test_source_shorter_or_longer_than_announced(drive: FakeDrive, tmp_path: Path) -> None:
    client = drive.client(tmp_path, chunk_size=UNIT)
    data = payload(UNIT + 10)
    with pytest.raises(RemoteError, match="ended after"):
        await client.upload(client.root_id, "short.bin", len(data) + 5, parts(data))
    with pytest.raises(RemoteError, match="more than the announced"):
        await client.upload(client.root_id, "long.bin", len(data) - 5, parts(data))
    assert drive.children() == {}


async def test_checksum_mismatch_discards_the_upload(drive: FakeDrive, tmp_path: Path) -> None:
    client = drive.client(tmp_path)
    data = payload(1000)
    drive.corrupt_next = True
    with pytest.raises(RemoteError, match="different file"):
        await client.upload(client.root_id, "a.bin", len(data), parts(data))
    assert drive.children() == {}  # the bad copy went to the trash
    assert (await client.listing(client.root_id)).file("a.bin") is None


async def test_rejected_access_token_is_refreshed_once(drive: FakeDrive, tmp_path: Path) -> None:
    client = drive.client(tmp_path)
    drive.valid_tokens.clear()  # the saved access token stops working server-side
    account = await client.account()
    assert account.email == "user@example.com"
    assert [c["grant_type"] for c in drive.token_calls] == ["refresh_token"]


async def test_revoked_login_and_missing_login(drive: FakeDrive, tmp_path: Path) -> None:
    client = drive.client(tmp_path)
    drive.valid_tokens.clear()
    drive.refresh_token = ""
    with pytest.raises(RemoteAuthError, match="tgdl drive login"):
        await client.account()
    anonymous: GoogleDrive = drive.client(tmp_path / "other", logged_in=False)
    with pytest.raises(RemoteAuthError, match="Not logged in"):
        await anonymous.listing(anonymous.root_id)


async def test_transient_api_errors_are_retried(drive: FakeDrive, tmp_path: Path) -> None:
    client = drive.client(tmp_path)
    drive.add("x")
    drive.fail_next("GET", "/drive/v3/files", "503")
    drive.fail_next("GET", "/drive/v3/files", "429")
    drive.fail_next("GET", "/drive/v3/files", "drop")
    assert (await client.listing(client.root_id)).folder("x") is not None


async def test_trash_and_folder_exists(drive: FakeDrive, tmp_path: Path) -> None:
    client = drive.client(tmp_path)
    folder = await client.ensure_folder(client.root_id, "keep")
    remote = await client.upload(folder, "a.bin", 3, parts(b"abc"))
    assert await client.folder_exists(folder)
    assert not await client.folder_exists("missing-id")
    assert not await client.folder_exists(remote.id)  # a file is not a folder
    await client.trash(remote.id)
    assert drive.children(folder) == {}
    assert (await client.listing(folder)).file("a.bin") is None
    with pytest.raises(RemoteError, match="never moves a folder to the trash"):
        await client.trash(folder)  # tgdl itself never does
    assert await client.folder_exists(folder)
    drive.items[folder]["trashed"] = True  # the user did, on the website
    assert not await client.folder_exists(folder)
