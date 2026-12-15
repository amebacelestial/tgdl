"""`GoogleDrive.move`, through the fake Drive's HTTP server, and the guarantee that no folder
is ever put in the trash."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pytest
from drive_fakes import FakeDrive

from tgdl.remote.base import RemoteAuthError, RemoteError, RemoteNotFoundError, RemoteUnavailableError
from tgdl.remote.gdrive import MOVE_FIELDS

DATA = b"0123456789"


@pytest.fixture
def drive():
    with FakeDrive() as fake:
        yield fake


def layout(drive: FakeDrive) -> tuple[str, str, str]:
    """`Channel/Old/clip.mp4` and an empty `Channel/New`: (Old's id, New's id, the file's id)."""
    channel = drive.add("Channel")
    old, new = drive.add("Old", channel), drive.add("New", channel)
    return old, new, drive.add("clip.mp4", old, content=DATA)


def updates(drive: FakeDrive, file_id: str) -> list[dict[str, Any]]:
    return drive.calls("PATCH", f"/drive/v3/files/{file_id}")


def lookups(drive: FakeDrive, file_id: str) -> list[dict[str, Any]]:
    return drive.calls("GET", f"/drive/v3/files/{file_id}")


def listings(drive: FakeDrive) -> int:
    return sum(1 for call in drive.calls("GET", "/drive/v3/files") if call["path"] == "/drive/v3/files")


async def test_a_move_is_one_request_that_swaps_the_parent(drive: FakeDrive, tmp_path: Path) -> None:
    old, new, file_id = layout(drive)
    client = drive.client(tmp_path)
    moved = await client.move(file_id, new, parent_id=old)

    assert drive.tree(drive.find("Channel")["id"]) == {"New": None, "New/clip.mp4": DATA, "Old": None}
    assert (moved.id, moved.name, moved.size) == (file_id, "clip.mp4", len(DATA))
    assert moved.md5 == hashlib.md5(DATA).hexdigest()
    [call] = updates(drive, file_id)
    assert call["query"] == {
        "addParents": new,
        "removeParents": old,
        "fields": MOVE_FIELDS,
        "supportsAllDrives": "true",
    }
    assert call["body"] == {}  # the name is not touched
    assert lookups(drive, file_id) == []  # the caller said where the file was
    assert drive.count("POST", "/upload/") == 0 and drive.sessions == {}  # no content is sent


async def test_a_rename_in_place_sends_only_the_name(drive: FakeDrive, tmp_path: Path) -> None:
    old, _, file_id = layout(drive)
    client = drive.client(tmp_path)
    moved = await client.move(file_id, old, name="01. [HD] clip.mp4", parent_id=old)

    assert moved.name == "01. [HD] clip.mp4"
    assert drive.items[file_id]["parents"] == [old]
    [call] = updates(drive, file_id)
    assert call["query"] == {"fields": MOVE_FIELDS, "supportsAllDrives": "true"}
    assert call["body"] == {"name": "01. [HD] clip.mp4"}


async def test_move_and_rename_in_the_same_request(drive: FakeDrive, tmp_path: Path) -> None:
    old, new, file_id = layout(drive)
    client = drive.client(tmp_path)
    await client.move(file_id, new, name="02. clip.mp4", parent_id=old)

    assert drive.tree(drive.find("Channel")["id"]) == {"New": None, "New/02. clip.mp4": DATA, "Old": None}
    [call] = updates(drive, file_id)
    assert (call["query"]["addParents"], call["query"]["removeParents"]) == (new, old)
    assert call["body"] == {"name": "02. clip.mp4"}


async def test_without_a_hint_the_parent_is_read_from_the_file(drive: FakeDrive, tmp_path: Path) -> None:
    old, new, file_id = layout(drive)
    client = drive.client(tmp_path)
    await client.move(file_id, new)

    [lookup] = lookups(drive, file_id)
    assert lookup["query"] == {"fields": MOVE_FIELDS, "supportsAllDrives": "true"}
    [call] = updates(drive, file_id)
    assert (call["query"]["addParents"], call["query"]["removeParents"]) == (new, old)
    assert drive.items[file_id]["parents"] == [new]


async def test_a_wrong_hint_is_corrected_from_the_file(drive: FakeDrive, tmp_path: Path) -> None:
    old, new, file_id = layout(drive)
    elsewhere = drive.add("Elsewhere")
    client = drive.client(tmp_path)
    await client.move(file_id, new, name="clip.mp4", parent_id=elsewhere)

    first, second = updates(drive, file_id)
    assert first["query"]["removeParents"] == elsewhere  # refused: the file would have two parents
    assert second["query"]["removeParents"] == old
    assert len(lookups(drive, file_id)) == 1
    assert drive.items[file_id]["parents"] == [new]


async def test_a_rename_with_a_wrong_hint_still_ends_in_the_right_folder(
    drive: FakeDrive, tmp_path: Path
) -> None:
    old, new, file_id = layout(drive)
    client = drive.client(tmp_path)
    moved = await client.move(file_id, new, name="renamed.mp4", parent_id=new)  # it is in Old

    first, second = updates(drive, file_id)
    assert "addParents" not in first["query"]  # it looked like a rename in place, and was accepted
    assert (second["query"]["addParents"], second["query"]["removeParents"]) == (new, old)
    assert lookups(drive, file_id) == []  # the answer said where the file was
    assert drive.items[file_id]["parents"] == [new] and moved.name == "renamed.mp4"


async def test_an_accepted_move_that_kept_the_old_parent_is_finished(
    drive: FakeDrive, tmp_path: Path
) -> None:
    old, new, file_id = layout(drive)
    elsewhere = drive.add("Elsewhere")
    drive.strict_parents = False  # a server that accepts the request and leaves the file in both
    client = drive.client(tmp_path)
    await client.move(file_id, new, parent_id=elsewhere)

    first, second = updates(drive, file_id)
    assert first["query"]["removeParents"] == elsewhere
    assert second["query"]["removeParents"] == old and "addParents" not in second["query"]
    assert drive.items[file_id]["parents"] == [new]


async def test_a_file_that_is_already_there_is_left_alone(drive: FakeDrive, tmp_path: Path) -> None:
    old, _, file_id = layout(drive)
    client = drive.client(tmp_path)
    moved = await client.move(file_id, old, name="clip.mp4")

    assert moved.name == "clip.mp4" and updates(drive, file_id) == []


async def test_a_move_whose_answer_is_lost_is_not_repeated(drive: FakeDrive, tmp_path: Path) -> None:
    old, new, file_id = layout(drive)
    client = drive.client(tmp_path)
    drive.fail_next("PATCH", "/drive/v3/files/", "drop_after")
    moved = await client.move(file_id, new, name="renamed.mp4", parent_id=old)

    assert (moved.id, moved.name, moved.size) == (file_id, "renamed.mp4", len(DATA))
    assert len(updates(drive, file_id)) == 1  # the file was looked at instead of moved again
    assert drive.items[file_id]["parents"] == [new]


async def test_rate_limits_and_network_errors_are_retried(drive: FakeDrive, tmp_path: Path) -> None:
    old, new, file_id = layout(drive)
    client = drive.client(tmp_path)
    for mode in ("503", "429", "drop"):
        drive.fail_next("PATCH", "/drive/v3/files/", mode)
    await client.move(file_id, new, parent_id=old)

    assert len(updates(drive, file_id)) == 4
    assert drive.items[file_id]["parents"] == [new]


async def test_an_outage_ends_as_unavailable_and_changes_nothing(drive: FakeDrive, tmp_path: Path) -> None:
    old, new, file_id = layout(drive)
    client = drive.client(tmp_path, retries=2)
    drive.fail_next("PATCH", "/drive/v3/files/", "503", times=10)
    with pytest.raises(RemoteUnavailableError, match="Backend Error") as info:
        await client.move(file_id, new, parent_id=old)

    assert info.value.retryable
    assert len(updates(drive, file_id)) == 3  # the first try and two retries
    assert drive.items[file_id]["parents"] == [old]


@pytest.mark.parametrize("hint", [True, False])
async def test_a_deleted_file_is_reported_as_gone(drive: FakeDrive, tmp_path: Path, hint: bool) -> None:
    old, new, file_id = layout(drive)
    client = drive.client(tmp_path)
    del drive.items[file_id]
    with pytest.raises(RemoteNotFoundError, match="not found"):
        await client.move(file_id, new, parent_id=old if hint else None)


@pytest.mark.parametrize("hint", [True, False])
async def test_a_file_in_the_trash_is_reported_as_gone(drive: FakeDrive, tmp_path: Path, hint: bool) -> None:
    old, new, file_id = layout(drive)
    client = drive.client(tmp_path)
    drive.items[file_id]["trashed"] = True
    with pytest.raises(RemoteNotFoundError, match="in the trash"):
        await client.move(file_id, new, parent_id=old if hint else None)
    assert drive.items[file_id]["trashed"] is True  # it is not taken out of the trash


async def test_a_missing_destination_is_not_mistaken_for_a_missing_file(
    drive: FakeDrive, tmp_path: Path
) -> None:
    old, _, file_id = layout(drive)
    client = drive.client(tmp_path)
    with pytest.raises(RemoteError, match="destination folder is gone") as info:
        await client.move(file_id, "no-such-folder", parent_id=old)

    assert not isinstance(info.value, RemoteNotFoundError)
    assert drive.items[file_id]["parents"] == [old]


async def test_a_refusal_is_not_retried(drive: FakeDrive, tmp_path: Path) -> None:
    old, new, file_id = layout(drive)
    client = drive.client(tmp_path)
    drive.fail_next("PATCH", "/drive/v3/files/", "400")
    with pytest.raises(RemoteError, match="Invalid Value") as info:
        await client.move(file_id, new)

    assert not isinstance(info.value, RemoteUnavailableError)
    assert len(updates(drive, file_id)) == 1
    assert drive.items[file_id]["parents"] == [old]


async def test_a_revoked_login_is_an_auth_error(drive: FakeDrive, tmp_path: Path) -> None:
    old, new, file_id = layout(drive)
    client = drive.client(tmp_path)
    drive.valid_tokens.clear()
    drive.refresh_token = ""
    with pytest.raises(RemoteAuthError, match="tgdl drive login") as info:
        await client.move(file_id, new, parent_id=old)
    assert not info.value.retryable


async def test_cached_listings_follow_the_move(drive: FakeDrive, tmp_path: Path) -> None:
    old, new, file_id = layout(drive)
    client = drive.client(tmp_path)
    assert (await client.listing(old)).file("clip.mp4") is not None
    assert (await client.listing(new)).empty
    before = listings(drive)
    await client.move(file_id, new, name="Clip 1.mp4", parent_id=old)

    assert (await client.listing(old)).empty
    found = (await client.listing(new)).file("clip 1.MP4")  # names are matched ignoring case
    assert found is not None and (found.id, found.name) == (file_id, "Clip 1.mp4")
    assert listings(drive) == before  # nothing was listed again


async def test_a_listing_keeps_every_file_of_a_name(drive: FakeDrive, tmp_path: Path) -> None:
    old, new, first = layout(drive)
    second = drive.add("Clip.MP4", old, content=b"another file of the same name")
    client = drive.client(tmp_path)
    listing = await client.listing(old)

    def found(name: str, prefer: str = "") -> str | None:
        file = listing.file(name, prefer)
        return file.id if file is not None else None

    assert found("clip.mp4") == first  # the oldest, as Drive lists them
    assert found("clip.mp4", "unknown id") == first
    assert found("CLIP.mp4", second) == second  # the one asked for, when it is there
    assert found("other.mp4", second) is None

    await client.move(first, new, parent_id=old)
    listing = await client.listing(old)
    assert found("clip.mp4") == second  # the other one comes forward
    assert listings(drive) == 1


def test_no_store_has_a_way_to_remove_a_folder() -> None:
    from tgdl.remote.base import RemoteStore
    from tgdl.remote.gdrive import GoogleDrive

    assert not hasattr(RemoteStore, "remove_empty_folder") and not hasattr(GoogleDrive, "remove_empty_folder")


async def test_a_folder_is_never_put_in_the_trash(drive: FakeDrive, tmp_path: Path) -> None:
    _, new, _ = layout(drive)
    client = drive.client(tmp_path)
    assert (await client.listing(new)).empty  # empty as far as tgdl can see
    with pytest.raises(RemoteError, match="never moves a folder to the trash"):
        await client.trash(new)
    assert drive.items[new]["trashed"] is False and updates(drive, new) == []


def test_the_fake_drive_fails_any_test_that_puts_a_folder_in_the_trash() -> None:
    # The guard every test of the drive suite runs under (`FakeDrive.__exit__`).
    from tgdl.remote.http import Http

    fake = FakeDrive()
    with pytest.raises(AssertionError, match="a request put folders in the trash"), fake:
        folder = fake.add("Channel")
        headers = {"Authorization": f"Bearer {fake.issue_token()}", "Content-Type": "application/json"}
        url = f"{fake.url}/drive/v3/files/{folder}?fields=id"
        assert Http(timeout=10).request("PATCH", url, headers=headers, body=b'{"trashed": true}').ok
    assert fake.folders_trashed == [folder]
