# Review: `FalconEagleTest/td` — `readFileRemotePart` (zero-disk streaming)

Reviewed: 2026-12-12 · Fork branch `production` @ `e11d3f5fd5` (pushed 2026-12-07) ·
Upstream reference: `tdlib/td` master and TDLib 1.8.72 (`13dc0eb1222c`, 2026-12-08).

## Verdict

**Do not build or ship the fork as-is.** The design is sound and small, but the code has a
security vulnerability the upstream maintainer explicitly flagged (unverified CDN data) and two
correctness/robustness problems. Use it as the basis for our own patch, applying the fixes below.

## What the fork changes

The functional patch is one commit touching 5 files (~360 added lines):

| File | Change |
|---|---|
| `td/generate/scheme/td_api.tl` | new method `readFileRemotePart file_id:int32 offset:int53 count:int32 = Data` |
| `td/telegram/Requests.{h,cpp}` | request handler forwarding to `FileManager::download_stream_part` |
| `td/telegram/files/FileManager.{h,cpp}` | `StreamGetFileActor` (one-shot actor), `download_stream_part`, file-reference repair helpers |

The rest of the branch is the author's tooling (GitHub Actions build + weekly force-push rebase,
MinGW/Android build scripts for a Kodi add-on, a Python test harness) — not needed by us.

How it works: validates the MTProto `upload.getFile` constraints (offset % 4096 == 0, count a
power-of-two multiple of 4 KiB ≤ 1 MiB, range inside one 1 MiB block), then a one-shot actor sends
`upload.getFile(cdn_supported=true)` to the file's DC. On `upload.fileCdnRedirect` it switches to
`upload.getCdnFile` on the CDN DC and AES-CTR-decrypts the bytes (IV counter = offset/16,
big-endian, as in TDLib's `FileDownloader`); on `upload.cdnFileReuploadNeeded` it calls
`upload.reuploadCdnFile`; on `FILE_REFERENCE_EXPIRED` it repairs the reference and restarts. The
bytes go back to the client as `data` (base64 in JSON). Nothing is written to the file cache.

Upstream context: the same change was proposed as tdlib/td#3680 (June 2026) and rejected by levlam:
it "will not be added to the upstream TDLib" (files are meant to be cached by Telegram apps), and
"absence of `file_hashes` verification for CDN responses is a security vulnerability".

## Findings

### Critical

**C1 — CDN responses are not verified.** `on_cdn_result` decrypts and returns CDN bytes without
checking them; `on_reupload_result` says outright "We don't verify hashes in this first cut". CDN
servers are untrusted by design, and AES-CTR is malleable: a malicious or compromised CDN can alter
plaintext bits or serve other data, and the client cannot tell. The author stated in #3680 that
hash verification had been added to the fork — it is **not** in the published `production` branch.
*Fix:* mirror `FileDownloader`: obtain the part hashes from the main DC (`upload.getCdnFileHashes`
for the range, plus the hashes returned by `upload.reuploadCdnFile`), cache them per file token,
verify SHA-256 of every 128 KiB part of the decrypted range before fulfilling the promise, and fail
hard on mismatch (no silent retry against the same CDN).

### High

**H1 — Encrypted files are returned still encrypted.** Secret-chat files (encrypted input location)
and other files that carry a `FileEncryptionKey` are fetched and returned as ciphertext, with no
error, contradicting the method's contract ("returns raw bytes"). *Fix:* reject them up front
(`400 Encrypted files are not supported`), or decrypt as `FileDownloader` does. Rejecting is enough
for channel downloads.

**H2 — Streaming traffic uses the main API session.** Queries are created with the default
`NetQuery::Type::Common`, so every 1 MiB chunk travels through the same session as all other API
calls (history, search, auth). That causes head-of-line blocking and raises flood-wait risk under
parallel streaming. TDLib's own downloads use dedicated download sessions. *Fix:* create the
queries with `NetQuery::Type::Download` (or `DownloadSmall` for small counts), like `FileDownloader`.

### Medium

**M1 — Patch placement maximizes rebase conflicts.** The whole actor class is inserted in the middle
of `FileManager.cpp`'s include block, with an extra `#include` placed *above the license header*.
`FileManager.cpp` is one of upstream's most edited files. *Fix:* move the actor to its own files
(e.g. `td/telegram/files/FileStreamer.{h,cpp}`, added to the source list in `CMakeLists.txt`) and
keep `FileManager` changes to the two small entry points.

**M2 — Dead code.** `FileManager::StreamingDownloadFileCallback` is declared and defined but never
used; one of its `on_download_error` overloads is missing `override`. *Fix:* delete it.

**M3 — No back-pressure.** Every call spawns a new actor and query; a client can issue hundreds at
once. *Fix:* document a sensible in-flight limit for clients (tgdl will use 4–8 per file), or cap
in-flight stream queries per file inside TDLib.

### Low

**L1 — Host-endianness assumption.** The counter is byte-swapped by hand and written with
`as<uint32>`, which is only big-endian on little-endian hosts. Use TDLib's byte-order helpers.

**L2 — No length check on CDN replies.** Replies longer than requested are not rejected (covered
once C1 verifies hashes).

**L3 — `-ffile-prefix-map` only for GCC/Clang.** Harmless for us; MSVC builds still embed absolute
`__FILE__` paths (`/pathmap:` or `/d1trimfile:` would be the MSVC equivalent). Optional.

## Supply-chain notes

- Single maintainer, 0 stars, and a weekly `--force-with-lease` rebase of `production`: history is
  rewritten every week. Never track the branch; pin a reviewed commit SHA.
- Do not use the fork's CI-built binaries. Build from reviewed source with `build_tdjson.py`.
- `production` is based on upstream master of 2026-12-01 and is 191 commits behind; our patch should
  target the exact commit of the `tdjson` wheel we use (1.8.72 = `13dc0eb1222c`).

## Our patch (`patches/0001-readFileRemotePart.patch`)

Written from scratch against TDLib 1.8.72 (`13dc0eb1222c`), keeping the fork's public API
(`readFileRemotePart file_id:int32 offset:int53 count:int32 = Data`) so clients written for the fork
work unchanged. 8 files, ~400 added lines, no upstream line modified or removed.

| Finding | Resolution |
|---|---|
| C1 unverified CDN data | **Removed the attack surface instead of adding verification.** Parts are requested with `cdn_supported = false`, exactly as TDLib's own `FileDownloader` does for downloads that don't start at offset 0, so the home datacenter serves the bytes over authenticated MTProto and no CDN server is ever contacted. If the server answers with a CDN redirect anyway, the request fails (`500 Receive unsupported CDN redirect`) — fail closed. No AES-CTR or hash code to get wrong. |
| H1 encrypted files returned as ciphertext | Rejected up front with `400` (secret-chat, secure/passport and any file with an encryption key); web files too. |
| H2 main API session | Queries use `NetQuery::Type::Download`, the dedicated download sessions, and set `file_type_` for network statistics. |
| M1 code inside `FileManager.cpp` | New `td/telegram/files/FileRemotePartReader.{h,cpp}`. `FileManager` only gains two small entry points, one member and two lines in `init_actor`/`hangup`. |
| M2 dead code | None. |
| M3 no back-pressure | One long-lived actor with at most 16 queries in flight; further requests wait in a FIFO queue. |
| L1 endianness, L2 reply length | No CDN decryption exists; replies longer than requested are rejected. |

Also handled: expired file references are repaired through `FileReferenceManager` (at most twice per
request; concurrent requests for one file share the repair), reads at or past a known end of file
return empty data without a network round trip, and pending requests are aborted cleanly when TDLib
closes.

Trade-off: files Telegram would rather serve from a CDN are served by their home datacenter
instead. That is the path every TDLib client already uses when seeking inside a file; it can be
slower far from the datacenter, never less safe. Verified CDN support can be added later if
throughput requires it.

## Remaining plan

1. ~~Write our own patch~~ — done, see above.
2. Build `tdjson.dll` from TDLib 1.8.72 + the patch with `build_tdjson.py`.
3. Run `verify_stream.py` against real channel files (small, large, and one whose file reference
   has expired): byte-for-byte comparison with a regular `downloadFile`.
4. tgdl drive mode: read 1 MiB parts with a few requests in flight, stream each part to the drive's
   resumable upload, verify the total size, never touch the local disk.
