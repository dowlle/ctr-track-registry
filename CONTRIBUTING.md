# Contributing

## Adding or correcting a track

Changes to this list are made by hand. To ask for a new track, a new revision,
a correction to a title or credit, or a removal, post on the
[Discord server](https://discord.com/invite/HxXy4mKQ5E) or open an issue here.
Include a link to the page where the track is published.

A maintainer turns the request into a pull request. CI runs the checker, and
the pull request is merged by hand once the check is green.

If you made a track and want us to stop offering it for in-game download, ask
in either place. Record the request in `consent.json` under `tracks`, with the
permanent `track_key` and `client_listing.status: withdrawn`. For a Project
Saphi track, copy `provenance.saphi.track_id` from `registry.json` to
`saphi_track_id` on the consent entry. Set `client_listing.on` to the decision
date and `client_listing.evidence` to a public HTTPS link or
`private receipt held by the maintainer`. Clients that read the Saphi ID can
apply the withdrawal even while the track registry is loading. Older clients
match the withdrawal by track key. The README explains which values stay
listed after withdrawal. When checking against the base branch, the checker
requires the ID for new Saphi withdrawals and preserves existing key-only
records.

## What belongs in this repository

Names, credits, hashes, descriptors and links. **Never track files** (`.lev`,
`.vrm`, `.sca`, archives, textures, audio). CI rejects them.

## Pull requests

Pull requests that change the data are welcome when the checker passes, and so
are these:

- fixes to `tools/check_registry.py` and the workflow
- documentation improvements
- reviewed road hashes, supplemental LEV identities and historical aliases

## Running the checks locally

    python tools/check_registry.py .
    python tools/check_registry.py . --previous ../older-checkout

The second form is the freeze check: it fails if any track, block index,
shipped name, verified hash, road identity or historical alias from the older checkout
changed or is missing. CI also runs the base branch's freeze checker.

### Importing an AP-Pie export

Export into a separate directory. Older exporters write a checker and two
JSON indexes that predate the road hashes. Keep the registry repository's
checker. Carry `track_key_aliases`, `road_sha256` and `patch_lev_keys` from
the current `registry.json` into the new export, and each track's `mode_pairs`
into both its `registry.json` row and `tracks/<key>.json` (the exporter does
not write them, and the freeze check does not protect them). When a supplemental LEV
becomes a verified registry revision on the same track, remove its redundant
supplemental entry.
Carry each revision's reviewed `relic_race` into both files as well.
It records `laps`, the three `targets` in 960 Hz ticks and `approved_by`.
An `xdelta` record pins the patch SHA-256 and BIGFILE index. Saphi records
use the track and both download IDs already listed for the revision.
When approved times differ from the source, retain the original triple as
`source_targets`. The client checks both file hashes and sizes before use.
Keep the aliases targeting mint and built-in entries in `named_tracks.json`.
Update `DIGEST.json` and `named_tracks.json` from the new
`tools.check_registry.digest_of(Path("."))` value, then run the freeze check
against the previous checkout before opening the export PR.

Carry `custom_ap_boxes` into both records for each unchanged verified revision. Match the track key and exact LEV hash. Use the refresh tool when changing the APWorld source snapshot.

### Refreshing custom AP box metadata

1. Check out the full APWorld source commit in a clean clone and use a Python environment set up for that source. Review the [indexed spot files and their sources](https://github.com/dowlle/ctr-archipelago-apworld/tree/main/worlds/ctr/data/box_spots) and check changes to the generation paths before refreshing.
2. Run `python tools/check_registry.py refresh-custom-ap-boxes . APWORLD_CHECKOUT APWORLD_COMMIT` from the registry checkout. Supply `--weapon-count LEV_SHA256=COUNT` for each requested fallback pin, using the native LEV verifier's measured count on those exact bytes. The JSON report lists every revision, out-of-registry pins and sparse seats superseded by a layout.
3. Check newly covered and removed rows against the APWorld report. For merged mode pairs, the primary LEV selects the seed's layout in both modes. A relic revision receives its own metadata only when its LEV is independently covered.
4. Repeat with `--write` to update both registry views and their digest. Run the freeze check and update the audited source commit in the README. Keep the report with the change evidence.
