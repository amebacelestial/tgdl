# Parity goldens (indexer core)

Each `core_*.json` here is a **frozen snapshot** of the destination paths that the legacy
Node indexer (`../indexer/*.js` of the original project, `indexChannel`) produced for the
fixture with the same name in `tests/fixtures/` (channel dumps in the `tgdl.models.dump_channel`
format). They were captured once by a throwaway script outside this project and committed
as plain JSON. The test suite only reads these files and never needs Node.

## Format

```json
{"auto": [{"id": 6291456, "path": "01 Intro/01. Welcome.mp4"}, ...], "linear": [...], "mirror": [...]}
```

`path` is relative to the output folder, POSIX separators, in the legacy entry order
(message order after filtering and de-duplication).

Capture settings:

- every media type selected (`downloadableFiles: {all: true}`), messages passed pre-fetched
  (oldest first), no Telegram client;
- messages converted to the legacy normalized shape: `message` = text, `media._tdlibFileId`
  = `file_id`, `_ext` = `ext`, the `document`/`photo`/`video`/`audio` flags from the media
  kind, and `originalFileName` = `media.file_name` for **every** kind (the legacy normalizer
  only kept it for documents; Python uses it for all kinds).

## Modes

| mode | legacy option | Python equivalent (`tests/indexer_core/test_core_parity.py`) |
|---|---|---|
| `auto` | default (hierarchical TOC → contextual tags → linear) | `pipeline.legacy_auto` over `toc_hierarchical`, `toc_tags_contextual`, `linear` |
| `linear` | `forceLinear: true` | `fallback.linear` |
| `mirror` | `mirrorMode: true` | `fallback.mirror` |

Paths are built with `pipeline.build_entries(..., MediaFilter.all(), naming=Naming.LEGACY)`,
enrichment disabled. (The default `Naming.LESSON` adds the names from the channel on top of the
legacy names and is covered by `tests/indexer_core/test_core_lesson_names.py`.)

## Documented deviations

- In contextual mode the legacy indexer started in a section named `SemModulo`; Python leaves
  media before the first section without folders, so they land in `_extras`. The test maps a
  leading `SemModulo/` to `_extras/` before comparing. Nothing else is mapped.
- Python resolves path clashes (`name [<msg_id>].ext`) and applies Windows safety rules
  (reserved names, trailing dots/spaces, length caps). The legacy indexer did neither, so the
  fixtures are designed to produce no clashes and no affected names; those rules are covered
  by unit tests.

## Regenerating

Fixtures come from `tests/indexer_core/make_fixtures.py`. If a fixture changes, its golden
must be re-captured from the legacy indexer the same way; never edit a golden by hand to make
a test pass.

The example names in the fixtures (titles, captions, file names) were later replaced by other
invented names, with the structure left as it was. Each golden was then written again from the
new fixtures and checked against the captured one with the same replacements applied: same
modes, entries, ids, order and folder depth; only the names differ.
