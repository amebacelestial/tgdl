# Patches

Applied in name order by `../build_tdjson.py` (`git apply`) on top of the pinned TDLib commit.

## 0001-readFileRemotePart.patch

Adds `readFileRemotePart file_id:int32 offset:int53 count:int32 = Data`: reads a part of a file
directly from the Telegram servers and returns the bytes without storing them in the file cache.

- `offset`: non-negative, divisible by 4096.
- `count`: a power of two from 4096 to 1048576; the part must lie inside one 1 MiB chunk of the file.
- Returns fewer bytes at the end of the file, and empty data at or past a known end.
- Errors: `400` for invalid parameters, encrypted or web files, files without a remote location or
  with an unrepairable file reference; `429` flood waits and other server errors are passed through.
- Never contacts CDN servers; see `../REVIEW.md` for the security rationale.

Files: `td/generate/scheme/td_api.tl`, `td/telegram/Requests.{h,cpp}`,
`td/telegram/files/FileManager.{h,cpp}`, new `td/telegram/files/FileRemotePartReader.{h,cpp}`,
`CMakeLists.txt`. Target: TDLib 1.8.72 (`13dc0eb1222c037858df722cb0141ec436bb23b2`).

To change the patch: edit the files in `work/td`, then regenerate it from there with
`git add -N td/telegram/files/FileRemotePartReader.*` and
`git diff > ../../patches/0001-readFileRemotePart.patch`.
