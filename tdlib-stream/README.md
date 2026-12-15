# tdlib-stream

Patched TDLib build for tgdl's drive mode and parallel downloads: a `readFileRemotePart` method that returns a
remote file range to the caller without writing it to TDLib's file cache, so files can be streamed
straight to cloud storage.

Kept outside `tgdl-py/` on purpose: tgdl stays 100% Python and simply points its `tdjson_path`
setting at the library built here. This folder can become its own repository.

## Contents

- `REVIEW.md` — security/code review of the community fork (`FalconEagleTest/td`) this work starts
  from, and how our patch resolves each finding.
- `patches/0001-readFileRemotePart.patch` — the patch (see `patches/README.md`).
- `build_tdjson.py` — builds `tdjson.dll` (Windows x64) from a pinned TDLib commit plus
  `patches/*.patch`, using Visual Studio 2022 (or Build Tools), CMake/Ninja and vcpkg.
- `smoke_test.py` — account-free check that a build knows the new method and shuts down cleanly.
- `verify_stream.py` — reads a real message's file through `readFileRemotePart` and through the
  regular `downloadFile`, and compares the bytes.

All scripts use only the Python standard library.

## Build

```
python build_tdjson.py --dry-run                              # check the toolchain, print the plan
python build_tdjson.py --expect-method readFileRemotePart     # build TDLib 1.8.72 + patches
```

Requirements: Visual Studio 2022 or Build Tools with the C++ x64 toolset and "C++ CMake tools",
Git, vcpkg (`C:\vcpkg`, `~/vcpkg` or `VCPKG_ROOT`). The first build compiles OpenSSL/zlib/gperf
through vcpkg and then TDLib itself: expect tens of minutes and several GB in `work/`. Later runs
are incremental: the source tree is left untouched while the ref and the patches don't change.

The result is `dist/tdjson.dll`. To use it in tgdl, set `"tdjson_path"` in `tgdl-py/config.json`
(or the environment variable `TGDL_TDJSON`) to that file.

## Smoke test (no account needed)

```
python smoke_test.py dist/tdjson.dll
```

Initializes a client in a temporary directory, checks that `readFileRemotePart` is a known request
(TDLib answers `401 Unauthorized` before login; an unpatched build answers `Unknown class`) and that
the client closes cleanly.

## Verify

`verify_stream.py` needs an authorized session; give it a copy of one, never a live database:

```
python verify_stream.py --tdjson dist/tdjson.dll --db-dir <copy>/db --files-dir <copy>/files ^
    --chat <chat id> --message <TDLib message id>
```

It prints both SHA-256 digests and exits 0 only if they match.

## Upgrading TDLib

Pass the new upstream commit with `--ref <sha>` and `--expect-version <x.y.z>` (TDLib marks
releases with "Update version to x.y.z." commits rather than tags). If a patch no longer applies,
`git apply --check` stops the build before anything is compiled.
