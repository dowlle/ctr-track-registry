#!/usr/bin/env python3
"""Standalone checker for a CTR track registry directory (standard library only).

    python tools/check_registry.py [REGISTRY_DIR] [--previous OLDER_DIR]

Exit status 0 when every check passes, 1 otherwise. This is the file the
registry repository's CI runs. The registry owns this checker.

Checks: file set and digest, mint_status (mint, reserved, builtin), schema version, unique keys and block indexes,
id ranges, name rules, named_tracks.json agreement, no private fields, optional
mode_pairs (a race revision, its Relic revision and Relic targets), and with
--previous the freeze rules: no track, block, shipped name or verified hash
that was in the older set may change or disappear.

consent.json, required (track author permission, read live by the
CTR Archipelago client): format 1, known keys only, one record per Saphi
author id and per name, one per track key, a track key that registry.json
lists, the status vocabulary (granted, declined, withdrawn), an author grant
scoped to all_saphi_tracks, a date, evidence that is a public link or the
fixed private-receipt wording, and no private fields. consent.json is not in
the digest and has no freeze rules: answers change, identity does not.

sources.json is optional. It lists patch files, their public publication
pages when known, and the LEV/VRM hash pair at each known BIGFILE slot.
Its patch metadata is outside the registry identity digest.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import unquote, urlsplit

SCHEMA_VERSION = 1
RELIC_TICKS_PER_SECOND = 960
MAX_RELIC_LAPS = 127  # Native stores the lap count in a signed char.
MAX_RELIC_TICKS = (2**31 - 1) // 100  # The HUD multiplies ticks by 100.
MAX_BLOCKS = 10_000
MAX_MODE_PAIRS = 8
MODE_PAIR_LABEL_BYTES = 64  # the client reads revision labels up to 64 bytes
MODE_PAIR_FILE_LIMITS = {"lev": 8 * 1024 * 1024, "vrm": 4 * 1024 * 1024}  # client registry and YAML limits
MODE_PAIR_MAX_REVISIONS = 64  # the client skips a track with more
MODE_PAIR_MAX_TICKS = RELIC_TICKS_PER_SECOND * 60 * 60  # one hour, the client and apworld cap
LOCATION_BASE, LOCATIONS_PER_TRACK = 35_200_000, 200
ITEM_BASE, ITEMS_PER_TRACK = 35_100_000, 5
NAME_MAX_BYTES = 105
MINT_STATUSES = {"mint", "reserved", "builtin"}
STATES = {"approved", "named", "withdrawn", "source-unavailable"}
# Native verifier mode slugs, plus the measured AP Wumpa goal capability.
MODES = {"time_trial", "arcade", "relic_race", "ctr_challenge", "crystal_challenge", "wumpa",
         "ring_rally"}  # Existing registry slug, outside the verifier's measured modes.
PATCH_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ -]*\.xdelta", re.IGNORECASE)
MAX_BIGFILE_INDEX = 4095
DIRECT_SOURCE_FILE = re.compile(
    r"\.(?:xdelta|bps|ips|zip|7z|rar|tar|gz|bz2|xz|zst|tgz|tbz2|txz|bin|iso|lev|vrm|sca)$",
    re.IGNORECASE,
)
SAPHI_DOWNLOAD = re.compile(r"/tracks/[0-9]+/download/[0-9]+")
PRIVATE_KEYS = {"submitter", "submitter_user_id", "discord_id", "discord_username", "email",
                "reviewed_by", "decided_by", "user_id"}
KEY_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
ORIGIN_CODE_RE = re.compile(r"[A-Z0-9]{3}")
CONTROL_CHAR = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
DNS_NAME = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
CONSENT_FORMAT = 1
CONSENT_STATUSES = {"granted", "declined", "withdrawn"}
CONSENT_REFUSALS = {"declined", "withdrawn"}
TRACK_KEY_MAX = 64  # Native registry and consent readers. Track keys are ASCII.
CONSENT_MAX_AUTHORS = 4096  # Native consent reader.
CONSENT_SCOPES = {"all_saphi_tracks"}
CONSENT_PRIVATE_EVIDENCE = "private receipt held by the maintainer"
CONSENT_PRIVATE_KEYS = PRIVATE_KEYS | {"handle", "discord", "dm", "message", "messages", "contact"}
DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
AUTHOR_ID_MAX = 100_000_000
SAPHI_TRACK_ID_MAX = 100_000_000  # Native registry and consent readers.
NAME_MAX = 80
TEXT_MAX_BYTES = 4096
MISSING = object()


def typed(value, kind, where, errors, *, default=MISSING, nullable=False):
    if value is MISSING:
        if default is not MISSING:
            return default
        errors.append(f"{where}: missing")
    elif value is None and nullable:
        return None
    elif type(value) is kind:  # bool is a subclass of int
        return value
    else:
        errors.append(f"{where}: expected {kind.__name__}, got {type(value).__name__}")
    return kind() if kind in (dict, list) else None


def text_value(value, where, errors, *, limit=TEXT_MAX_BYTES, pattern=None, **options):
    value = typed(value, str, where, errors, **options)
    if value is None:
        return None
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError:
        size = 0
    if not 0 < size <= limit or value != value.strip() or CONTROL_CHAR.search(value):
        errors.append(f"{where}: expected 1 to {limit} UTF-8 bytes without controls or surrounding whitespace")
        return None
    if pattern is not None and not pattern.fullmatch(value):
        errors.append(f"{where}: invalid format")
        return None
    return value


class Record:
    def __init__(self, value, where, errors):
        self.where = where
        self.errors = errors
        self.data = typed(value, dict, where, errors)

    def read(self, key, kind, **options):
        return typed(self.data.get(key, MISSING), kind, f"{self.where}.{key}", self.errors, **options)

    def text(self, key, **options):
        return text_value(self.data.get(key, MISSING), f"{self.where}.{key}", self.errors, **options)

    def choices(self, key, choices, **options):
        value = self.text(key, **options)
        if value is not None and value not in choices:
            self.error(f"{key} must be one of {sorted(choices)}")
            return None
        return value

    def day(self, key):
        value = self.text(key, pattern=DATE_RE)
        if value is not None:
            try:
                return date.fromisoformat(value)
            except ValueError:
                self.error(f"{key} must be a valid calendar date")
        return None

    def object(self, key):
        return self.child(key, self.data.get(key, MISSING))

    def child(self, key, value):
        where = f"{self.where}.{key}"
        if type(value) is dict:
            return Record(value, where, self.errors)
        typed(value, dict, where, self.errors)
        return None

    def rows(self, key, **options):
        for index, value in enumerate(self.read(key, list, **options)):
            row = self.child(f"{key}[{index}]", value)
            if row is not None:
                yield row

    def text_list(self, key, **options):
        return tuple(
            text_value(value, f"{self.where}.{key}[{index}]", self.errors, **options)
            for index, value in enumerate(self.read(key, list))
        )

    def exact(self, allowed):
        extra = self.data.keys() - allowed
        if extra:
            self.error(f"unknown keys {sorted(extra)!r}")

    def error(self, message):
        self.errors.append(f"{self.where}: {message}")


def reject_constant(value):
    raise ValueError(f"{value} is not a JSON constant")


def load_record(root, rel, errors, *, label=None, private_keys=PRIVATE_KEYS):
    where = label or rel

    def unique_object(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                errors.append(f"{where}: duplicate JSON field {key!r}")
            obj[key] = value
        return obj

    try:
        value = json.loads((root / rel).read_text(encoding="utf-8"),
                           parse_constant=reject_constant, object_pairs_hook=unique_object)
    except (OSError, ValueError, RecursionError) as exc:
        errors.append(f"{where}: cannot read JSON ({exc})")
        return Record({}, where, errors)
    # Bound nesting before any structural comparisons and check privacy even in
    # metadata whose schema is owned by the exporter.
    stack = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        if depth > 128:
            errors.append(f"{where}: JSON nesting exceeds 128 levels")
            return Record({}, where, errors)
        if isinstance(item, dict):
            for key, child in item.items():
                if key in private_keys:
                    errors.append(f"{where}: private field {key!r}")
                stack.append((child, depth + 1))
        elif isinstance(item, list):
            stack.extend((child, depth + 1) for child in item)
    return Record(value, where, errors)


def digest_of(root: Path) -> str:
    paths = ["registry.json"] + sorted(f"tracks/{p.name}" for p in (root / "tracks").glob("*.json"))
    h = hashlib.sha256()
    for rel in sorted(paths):
        h.update(rel.encode() + b"\0" + hashlib.sha256((root / rel).read_bytes()).hexdigest().encode() + b"\n")
    return h.hexdigest()


@dataclass
class Revision:
    revision: str | None
    hash_state: str | None
    content_id: str | None
    files: dict
    lev_hash: str | None
    modes: tuple

    @classmethod
    def read(cls, row):
        revision = row.text("revision")
        state = row.text("hash_state")
        content = row.text("content_id", pattern=HEX64, nullable=True)
        files = row.object("files")
        lev_hash = None
        has_hash = False
        if files is not None:
            for name, value in files.data.items():
                text_value(name, files.where, row.errors)
                item = files.child(name, value)
                if item is not None:
                    sha = item.text("sha256", pattern=HEX64)
                    has_hash = has_hash or sha is not None
                    item.read("size", int, default=None)
                    if name == "lev":
                        lev_hash = sha
        if state == "verified" and (content is None or not has_hash):
            row.error("verified revisions need a content_id and file hashes")
        modes = row.text_list("modes")
        if unknown := set(modes) - MODES - {None}:
            row.error(f"modes contains unknown values {sorted(unknown)!r}")
        valid_modes = [mode for mode in modes if mode is not None]
        if len(valid_modes) != len(set(valid_modes)):
            row.error("modes contains duplicates")
        if modes and (state != "verified" or lev_hash is None):
            row.error("nonempty modes require a verified LEV")
        if "custom_ap_boxes" in row.data:
            boxes = row.object("custom_ap_boxes")
            if boxes is not None:
                boxes.exact({"kind", "count"})
                boxes.choices("kind", {"layout", "partial"})
                check_integer_bounds(boxes, "count")
            if state != "verified" or lev_hash is None:
                row.error("custom_ap_boxes requires a verified LEV")
        return cls(revision, state, content, files.data if files is not None else {}, lev_hash, modes)


@dataclass
class Track:
    key: str | None
    block: int | None
    name: str | None
    mint: str | None
    mapping: str | None
    shipped: str | None
    revisions: list[Revision]
    # (role, LEV and VRM hashes) of every mode pair file, for the cross-track check
    pair_files: tuple = ()

    @classmethod
    def read(cls, row):
        key = row.text("track_key", pattern=KEY_RE, limit=TRACK_KEY_MAX)
        state = row.choices("state", STATES)
        row.text("display_title")
        block = row.read("block_index", int, nullable=True, default=None)
        name = row.text("ap_name", limit=NAME_MAX_BYTES, nullable=True, default=None)
        mint = row.choices("mint_status", MINT_STATUSES, default="mint")
        mapping = row.text("maps_to", nullable=True, default=None)
        shipped = row.text("shipped_in", nullable=True,
                           default=MISSING if block is not None and mint == "mint" else None)
        revision_rows = list(row.rows("revisions"))
        revisions = [Revision.read(rev) for rev in revision_rows]
        for revision_row, revision in zip(revision_rows, revisions):
            check_relic_race(row, revision_row, revision)
        if block is None:
            if state == "named":
                row.error("state named without a block_index")
            if shipped is not None:
                row.error("shipped_in without a block_index")
        else:
            if not 0 <= block < MAX_BLOCKS:
                row.error(f"block_index {block} out of range")
            if name is None:
                row.error("a block needs an ap_name")
            elif any(c in name for c in "[]{}"):
                row.error("ap_name breaks the name rules")
            if mint == "builtin" and mapping is None:
                row.error("a builtin entry needs maps_to")
            if mint == "mint" and mapping is not None:
                row.error("maps_to is only for builtin or reserved entries")
            if mint in ("builtin", "reserved") and shipped is not None:
                row.error(f"{mint} entries cannot be shipped")
        seen = set()
        for rev in revisions:
            if rev.content_id is not None:
                if rev.content_id in seen:
                    row.error(f"duplicate content_id {rev.content_id}")
                seen.add(rev.content_id)
        pair_files = check_mode_pairs(row, revisions)
        return cls(key, block, name, mint, mapping, shipped, revisions, tuple(pair_files))

    def named_row(self):
        return {"track_key": self.key, "block_index": self.block, "ap_name": self.name,
                "shipped_in": self.shipped,
                "revisions": [rev.content_id for rev in self.revisions if rev.content_id is not None]}

    def verified_ctr_revisions(self):
        return {
            (rev.revision, rev.lev_hash, rev.modes) for rev in self.revisions
            if rev.hash_state == "verified" and rev.revision is not None and rev.lev_hash is not None
            and "ctr_challenge" in rev.modes and None not in rev.modes
        }


def check_relic_race(track, row, revision):
    if "relic_race" not in row.data:
        return
    relic = row.object("relic_race")
    if relic is None:
        return
    fields = {"laps", "targets", "approved_by"}
    relic.exact(fields | ({"xdelta", "source_targets"} & relic.data.keys()))
    if revision.hash_state != "verified" or not client_indexed(revision) or "relic_race" not in revision.modes:
        relic.error("Relic Race metadata requires a verified Relic revision with both file pins")
    check_integer_bounds(relic, "laps", maximum=7)
    relic.text("approved_by", limit=80)
    for field in ("targets", "source_targets"):
        if field == "source_targets" and field not in relic.data:
            continue
        targets = relic.object(field)
        if targets is not None:
            targets.exact({"sapphire", "gold", "platinum"})
            times = [check_integer_bounds(targets, tier, maximum=MODE_PAIR_MAX_TICKS)
                     for tier in ("sapphire", "gold", "platinum")]
            if None not in times and not times[0] > times[1] > times[2]:
                targets.error("targets must be faster from sapphire to gold to platinum")
    if "xdelta" in relic.data:
        patch = relic.object("xdelta")
        if patch is not None:
            patch.exact({"patch_sha256", "bigfile_index"})
            patch.text("patch_sha256", pattern=HEX64)
            check_integer_bounds(patch, "bigfile_index", minimum=0, maximum=MAX_BIGFILE_INDEX)
        return
    track_provenance = track.object("provenance")
    saphi = track_provenance.object("saphi") if track_provenance is not None else None
    if saphi is not None:
        check_integer_bounds(saphi, "track_id", maximum=100000000)
    provenance = row.object("provenance")
    if provenance is None:
        return
    downloads = [item for item in provenance.rows("saphi_downloads")
                 if item.data.get("kind") in ("lev", "vrm")]
    if sorted(item.data["kind"] for item in downloads) != ["lev", "vrm"]:
        relic.error("Saphi Relic Race metadata needs one LEV and one VRM download ID")
    else:
        ids = [check_integer_bounds(item, "download_id", maximum=100000000) for item in downloads]
        if None not in ids and ids[0] == ids[1]:
            relic.error("Saphi LEV and VRM download IDs must be different")


def check_mode_pairs(row, revisions):
    """Optional `mode_pairs`: a track whose race modes are in one file pair and
    whose Relic Race is in another (merged mode builds, `relic_files`). The
    client merges the two into one track entry when it writes a YAML, so each
    pair names a race revision, its Relic revision and the Relic targets the
    entry carries (960 ticks per second). Returns (role, LEV and VRM hashes)
    of each resolved pair file for the check across tracks."""
    if "mode_pairs" not in row.data:
        return []
    by_label = {rev.revision: rev for rev in revisions if rev.revision is not None}
    if len(revisions) > MODE_PAIR_MAX_REVISIONS:
        row.error(f"a track with mode_pairs may list at most {MODE_PAIR_MAX_REVISIONS} revisions")
    races, relics = set(), set()
    race_files, relic_files = set(), set()
    found = []
    pairs = list(row.rows("mode_pairs"))
    if not 1 <= len(pairs) <= MAX_MODE_PAIRS:
        row.error(f"mode_pairs must list 1 to {MAX_MODE_PAIRS} pairs")
    for pair in pairs:
        pair.exact({"race", "relic", "relic_targets"})
        race = pair.text("race", limit=MODE_PAIR_LABEL_BYTES)
        relic = pair.text("relic", limit=MODE_PAIR_LABEL_BYTES)
        resolved = {}
        for role, label in (("race", race), ("relic", relic)):
            if label is None:
                continue
            rev = by_label.get(label)
            if rev is None:
                pair.error(f"{role} revision {label!r} is not a revision of this track")
                continue
            pins = [rev.files.get(kind) for kind in ("lev", "vrm")]
            if rev.hash_state != "verified" or not all(
                    type(pin) is dict and isinstance(pin.get("sha256"), str) and HEX64.fullmatch(pin["sha256"])
                    and type(pin.get("size")) is int and 0 < pin["size"] <= MODE_PAIR_FILE_LIMITS[kind]
                    for kind, pin in zip(("lev", "vrm"), pins)):
                pair.error(f"{role} revision {label!r} needs verified LEV and VRM hashes and sizes "
                           "(LEV at most 8 MiB, VRM at most 4 MiB)")
            else:
                resolved[role] = tuple(pin["sha256"] for pin in pins)
            prefix = label.encode("utf-8")[:MODE_PAIR_LABEL_BYTES]
            # Only revisions the client indexes (both pins) can share a label there.
            if any(other is not rev and other.revision is not None and client_indexed(other)
                   and other.revision.encode("utf-8")[:MODE_PAIR_LABEL_BYTES] == prefix for other in revisions):
                pair.error(f"{role} revision {label!r} shares its first {MODE_PAIR_LABEL_BYTES} bytes with another revision")
            if role == "race" and "relic_race" in rev.modes:
                pair.error(f"race revision {label!r} already has relic_race")
            if role == "race" and not {"arcade", "ctr_challenge"} & set(rev.modes):
                pair.error(f"race revision {label!r} has neither arcade nor ctr_challenge")
            if role == "relic" and "relic_race" not in rev.modes:
                pair.error(f"relic revision {label!r} has no relic_race")
        if race is not None and race == relic:
            pair.error("race and relic must be different revisions")
        elif len(resolved) == 2 and resolved["race"] == resolved["relic"]:
            pair.error("race and relic revisions pin the same LEV and VRM hashes")
        for role, mine, other in (("race", race_files, relic_files), ("relic", relic_files, race_files)):
            files = resolved.get(role)
            if files is None:
                continue
            if files in mine or files in other:
                pair.error(f"the {role} revision's files are already in another pair")
            mine.add(files)
            found.append((role, files))
        if race is not None:
            if race in races or race in relics:
                pair.error(f"revision {race!r} is already in another pair")
            races.add(race)
        if relic is not None:
            if relic in races or relic in relics:
                pair.error(f"revision {relic!r} is already in another pair")
            relics.add(relic)
        targets = pair.object("relic_targets")
        if targets is not None:
            targets.exact({"sapphire", "gold", "platinum"})
            times = [check_integer_bounds(targets, tier, maximum=MODE_PAIR_MAX_TICKS)
                     for tier in ("sapphire", "gold", "platinum")]
            if None not in times and not times[0] > times[1] > times[2]:
                targets.error("targets must be faster from sapphire to gold to platinum")
    return found


def client_indexed(rev):
    """True when the client's registry reader keeps this revision: a LEV and a
    VRM pin, each a 64-digit hex hash (any case) and a size of 1 to 8 MiB.
    Revisions without both pins are skipped before labels are counted."""
    def pin(kind):
        value = rev.files.get(kind)
        sha = value.get("sha256") if type(value) is dict else None
        size = value.get("size") if type(value) is dict else None
        return (isinstance(sha, str) and re.fullmatch(r"[0-9a-fA-F]{64}", sha) is not None
                and type(size) is int and 0 < size <= MODE_PAIR_FILE_LIMITS["lev"])
    return pin("lev") and pin("vrm")


def check_mode_pair_files_across_tracks(doc, tracks):
    """A file pair has one role in one track. The client classifies a Relic
    pair before a race pair across every track, so one track's race files
    listed as another track's Relic files would hide the first track."""
    owners = {}
    for key, track in tracks.items():
        for role, files in track.pair_files:
            earlier = owners.get(files)
            if earlier is not None and earlier[0] != key:
                doc.error(f"tracks.{key}: the {role} revision's files are already the {earlier[1]} files of "
                          f"mode_pairs in {earlier[0]}")
            else:
                owners.setdefault(files, (key, role))


def registry_tracks(root, errors):
    doc = load_record(root, "registry.json", errors)
    if doc.read("schema_version", int) != SCHEMA_VERSION:
        doc.error(f"schema_version must be {SCHEMA_VERSION}")
    tracks, rows, blocks, names = {}, {}, {}, {}
    for row in doc.rows("tracks"):
        track = Track.read(row)
        if track.key is not None:
            if track.key in tracks:
                row.error(f"duplicate track_key {track.key}")
            tracks[track.key] = track
            rows[track.key] = row.data
        if track.block is not None:
            if track.block in blocks:
                row.error(f"block_index {track.block} also used by {blocks[track.block]}")
            blocks[track.block] = row.where
            if track.name is not None:
                folded = track.name.casefold()
                if folded in names:
                    row.error(f"ap_name {track.name!r} also used by {names[folded]}")
                names[folded] = row.where
    check_mode_pair_files_across_tracks(doc, tracks)
    return tracks, rows


def same_json(left, right):
    # Python considers true, 1 and 1.0 equal. They are distinct in these files.
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


def check_descriptor(revision, descriptor):
    # AP-Pie preserves the original manager descriptor when a revision label
    # is supplied separately or the verifier replaces the submitted hashes.
    # Generated xdelta descriptors describe the verified files themselves.
    provenance = descriptor.data.get("provenance")
    generated = isinstance(provenance, dict) and "xdelta" in provenance
    version = descriptor.read("schema_version", int, default=None, nullable=True)
    declared = revision.read("descriptor_schema", int, default=None, nullable=True)
    if generated and (version != SCHEMA_VERSION or declared != SCHEMA_VERSION):
        descriptor.error(f"schema_version must agree with descriptor_schema and both must be {SCHEMA_VERSION}")
    elif version is not None and (version < 1 or (declared is not None and version != declared)):
        descriptor.error("schema_version must be positive and agree with descriptor_schema when declared")
    descriptor.text("content_id", pattern=HEX64, default=None, nullable=True)
    descriptor.read("revision", str, default=None, nullable=True)
    if generated:
        revision_files = revision.data.get("files")
        if (revision.data.get("hash_state") != "verified" or revision.data.get("content_id") is None
                or not isinstance(revision_files, dict) or not {"lev", "vrm"} <= revision_files.keys()):
            descriptor.error("xdelta requires a verified content ID and LEV/VRM files")
        for field in ("content_id", "revision", "files"):
            if field not in descriptor.data or not same_json(descriptor.data[field], revision.data.get(field)):
                descriptor.error(f"{field} must agree with the revision")
        pack = descriptor.object("pack")
        if pack is not None:
            pack.text_list("authors")
            pack.text("title")
        xdelta = descriptor.object("provenance").object("xdelta")
        if xdelta is not None:
            xdelta.text("base_disc_sha256", pattern=HEX64)
            xdelta.text("patch_sha256", pattern=HEX64)
            check_integer_bounds(xdelta, "bigfile_index", minimum=0)
            check_integer_bounds(xdelta, "cutter_version")
    if descriptor.data.get("files") is not None:
        files = descriptor.object("files")
        if files is not None:
            for name, value in files.data.items():
                claim = files.child(name, value)
                if claim is not None:
                    claim.text("sha256", pattern=HEX64)
                    if claim.data.get("size") is not None:
                        check_integer_bounds(claim, "size", minimum=0)
    if descriptor.data.get("relic_targets") is None:
        return
    relic = descriptor.object("relic_targets")
    if relic is not None:
        relic.exact({"schema_version", "lev_sha256", "vrm_sha256", "laps",
                     "platinum", "gold", "sapphire", "ticks_per_second"})
        if relic.read("schema_version", int) != SCHEMA_VERSION:
            relic.error(f"schema_version must be {SCHEMA_VERSION}")
        files = (revision if generated else descriptor).data.get("files")
        for name in ("lev", "vrm"):
            pin = relic.text(f"{name}_sha256", pattern=HEX64)
            entry = files.get(name) if isinstance(files, dict) else None
            if pin is not None and (generated or isinstance(entry, dict)):
                if not isinstance(entry, dict) or pin != entry.get("sha256"):
                    source = "revision" if generated else "submitted"
                    relic.error(f"{name}_sha256 must agree with the {source} files")
        check_integer_bounds(relic, "laps", maximum=MAX_RELIC_LAPS)
        tick_rate = relic.read("ticks_per_second", int)
        if tick_rate is not None and tick_rate != RELIC_TICKS_PER_SECOND:
            relic.error(f"ticks_per_second must be {RELIC_TICKS_PER_SECOND}")
        times = [check_integer_bounds(relic, tier, maximum=MAX_RELIC_TICKS)
                 for tier in ("platinum", "gold", "sapphire")]
        if None not in times and times != sorted(times):
            relic.error("targets must be in platinum, gold, sapphire order")


def check_integer_bounds(row, field, minimum=1, maximum=None):
    value = row.read(field, int)
    if value is not None and value < minimum:
        row.error(f"{field} must be at least {minimum}")
    if value is not None and maximum is not None and value > maximum:
        row.error(f"{field} must be at most {maximum}")
    return value


def per_track_records(root, registry, registry_rows, errors):
    paths = {path.stem: f"tracks/{path.name}" for path in (root / "tracks").glob("*.json")}
    for key in sorted(registry.keys() - paths.keys()):
        errors.append(f"{key}: tracks/{key}.json is missing")
    records, descriptors = {}, {}
    for key, path in sorted(paths.items()):
        row = load_record(root, path, errors)
        track = Track.read(row)
        if track.key != key:
            row.error("track_key must agree with the file name")
        elif key not in registry:
            row.error("track is not listed in registry.json")
        else:
            if verified_hashes(track) != verified_hashes(registry[key]):
                row.error("verified revisions must agree with registry.json")
            summary = dict(row.data)
            summary["revisions"] = []
            seen = set()
            for revision in row.rows("revisions"):
                fields = dict(revision.data)
                descriptor = fields.pop("descriptor", None)
                summary["revisions"].append(fields)
                version = fields.get("revision")
                if isinstance(version, str):
                    if version in seen:
                        revision.error("duplicate revision label")
                    seen.add(version)
                if descriptor is not None:
                    child = revision.child("descriptor", descriptor)
                    if child is not None:
                        check_descriptor(revision, child)
                        if isinstance(version, str):
                            descriptors[key, version] = descriptor
            if not same_json(summary, registry_rows[key]):
                row.error("entry must match registry.json apart from revision descriptors")
            records[key] = track
    return records, descriptors


def verified_hashes(track):
    return {rev.content_id: (rev.revision, rev.files) for rev in track.revisions
            if rev.hash_state == "verified"}


def check_identity(root, registry, errors):
    doc = load_record(root, "registry.json", errors)
    fields = (("track_key_aliases", KEY_RE), ("road_sha256", HEX64), ("patch_lev_keys", HEX64))
    present = [field for field, _ in fields if field in doc.data]
    if present and len(present) != len(fields):
        doc.error("track identity fields must be supplied together")
    pins = {rev.lev_hash for track in registry.values() for rev in track.revisions}
    identity = {}
    for field, pattern in fields:
        mapping = doc.read(field, dict, default={})
        identity[field] = mapping or {}
        for key, target in (mapping or {}).items():
            if len(key) > 64 or not pattern.fullmatch(key):
                doc.error(f"{field}: invalid key {key!r}")
            if type(target) is not str or target not in registry:
                doc.error(f"{field}: {key} must refer directly to a registered track")
            if field == "track_key_aliases" and key in registry:
                doc.error(f"{field}: {key} shadows a registered track")
            if field == "patch_lev_keys" and key in pins:
                doc.error(f"{field}: {key} is already a registry revision pin")
    return identity


def check_named(root, registry, digest, aliases, errors):
    doc = load_record(root, "named_tracks.json", errors)
    if doc.read("format", int) != 1:
        doc.error("format must be 1")
    source = doc.object("registry")
    if source is not None and source.text("digest", pattern=HEX64) != digest:
        doc.error("carries a different digest than DIGEST.json")
    for row in doc.rows("tracks"):
        row.text("track_key", pattern=KEY_RE, limit=250)
        row.read("block_index", int)
        row.text("ap_name", limit=NAME_MAX_BYTES)
        row.text("shipped_in", nullable=True)
        row.text_list("revisions", pattern=HEX64)
    expected = [track.named_row() for track in registry.values()
                if track.block is not None and track.mint == "mint"]
    if doc.read("tracks", list) != expected:
        doc.error("tracks do not match registry.json")
    keys = {row["track_key"] for row in expected}
    keys.update(track.key for track in registry.values() if track.mint == "builtin")
    if doc.read("track_key_aliases", dict, default={}) != {
            key: target for key, target in aliases.items() if isinstance(target, str) and target in keys}:
        doc.error("track_key_aliases do not match the mint and builtin entries in registry.json")


def origin_code(value, where, errors):
    code = text_value(value, where, errors, limit=3, pattern=ORIGIN_CODE_RE)
    if code is not None and len(set(code)) != 3:
        errors.append(f"{where}: code must have three distinct characters")
        return None
    return code


def public_origin_url(source):
    if any(c.isspace() for c in source):
        return False
    try:
        url = urlsplit(source)
        host = url.hostname or ""
        return (url.scheme == "https" and not url.username and not url.password
                and bool(DNS_NAME.fullmatch(host))
                and host != "home.arpa" and not host.endswith(".home.arpa")
                and host.rsplit(".", 1)[-1] not in ("local", "localhost", "internal", "test", "invalid")
                and (url.port is None or url.port > 0))
    except ValueError:
        return False


def public_patch_page(source):
    if not public_origin_url(source) or "\\" in source:
        return False
    url = urlsplit(source)
    host = url.hostname
    blocked = ("discord.com", "discordapp.com", "discord.gg", "discordapp.net", "discord.media")
    # Require a canonical path without browser-resolved dot segments.
    segments = unquote(url.path).split("/")
    if "." in segments or ".." in segments:
        return False
    path = "/" + "/".join(filter(None, segments))
    if any(host == domain or host.endswith("." + domain) for domain in blocked):
        return False
    if host in ("projectsaphi.com", "www.projectsaphi.com") and SAPHI_DOWNLOAD.fullmatch(path):
        return False
    if host == "github.com" and "/releases/download/" in path:
        return False
    return not DIRECT_SOURCE_FILE.search(path)


def check_sources(root, errors):
    slots = {}
    if not (root / "sources.json").exists():
        return slots
    doc = load_record(root, "sources.json", errors)
    doc.exact({"schema_version", "patches"})
    if doc.read("schema_version", int) != SCHEMA_VERSION:
        doc.error(f"schema_version must be {SCHEMA_VERSION}")
    seen_patches = set()
    for patch in doc.rows("patches"):
        patch.exact({"patch_sha256", "file_name", "source_url", "slots"})
        sha = patch.text("patch_sha256", pattern=HEX64)
        if sha is not None:
            if sha in seen_patches:
                patch.error("duplicate patch_sha256")
            seen_patches.add(sha)
        patch.text("file_name", pattern=PATCH_NAME, limit=255)
        source = patch.text("source_url", default=None)
        if source is not None and not public_patch_page(source):
            patch.error("source_url must be a public HTTPS publication page")
        seen_slots = set()
        for slot in patch.rows("slots"):
            slot.exact({"bigfile_index", "lev_sha256", "vrm_sha256"})
            index = check_integer_bounds(slot, "bigfile_index", minimum=0, maximum=MAX_BIGFILE_INDEX)
            if index is not None:
                if index in seen_slots:
                    slot.error("duplicate bigfile_index within this patch")
                seen_slots.add(index)
            lev = slot.text("lev_sha256", pattern=HEX64)
            vrm = slot.text("vrm_sha256", pattern=HEX64)
            if None not in (sha, index, lev, vrm):
                slots[sha.lower(), index] = (lev.lower(), vrm.lower())
        if not seen_slots:
            patch.error("patch needs at least one slot")
    return slots


def check_relic_sources(registry_rows, patch_slots, errors):
    lookup_keys, saphi_media, reviewed_saphi = set(), {}, []
    for key, track in registry_rows.items():
        row = Record(track, f"registry.json.tracks.{key}", errors)
        revisions = list(row.rows("revisions", default=[]))
        if len(revisions) > MODE_PAIR_MAX_REVISIONS and any("relic_race" in rev.data for rev in revisions):
            row.error(f"a track with relic_race may list at most {MODE_PAIR_MAX_REVISIONS} revisions")
        raw_provenance = track.get("provenance")
        saphi = raw_provenance.get("saphi") if isinstance(raw_provenance, dict) else None
        track_id = saphi.get("track_id") if isinstance(saphi, dict) else None
        for revision in revisions:
            files = revision.data.get("files")
            if not isinstance(files, dict):
                files = {}
            pins = {}
            for kind in ("lev", "vrm"):
                pin = files.get(kind)
                if isinstance(pin, dict) and isinstance(pin.get("sha256"), str) and type(pin.get("size")) is int:
                    pins[kind] = (pin["sha256"].lower(), pin["size"])
            provenance = revision.data.get("provenance")
            downloads = provenance.get("saphi_downloads") if isinstance(provenance, dict) else None
            ids = {}
            if type(track_id) is int and isinstance(downloads, list):
                for download in downloads:
                    if not isinstance(download, dict) or type(download.get("download_id")) is not int:
                        continue
                    kind = download.get("kind")
                    if kind not in ("lev", "vrm"):
                        continue
                    media_id = download["download_id"]
                    ids[kind] = media_id
                    saphi_media.setdefault(media_id, set()).add((track_id, kind, pins.get(kind)))
            reviewed = revision.data.get("relic_race")
            if not isinstance(reviewed, dict) or len(pins) != 2:
                continue
            patch = reviewed.get("xdelta")
            if isinstance(patch, dict):
                sha, slot = patch.get("patch_sha256"), patch.get("bigfile_index")
                if not isinstance(sha, str) or type(slot) is not int:
                    continue
                source = ("xdelta", sha.lower(), slot)
                if patch_slots.get(source[1:]) != (pins["lev"][0], pins["vrm"][0]):
                    revision.error("Relic Race patch slot does not match the file hashes in sources.json")
            elif ids.keys() == {"lev", "vrm"}:
                source = ("saphi", track_id, ids["lev"], ids["vrm"])
                reviewed_saphi.append((revision, ids))
            else:
                continue
            lookup = (source, pins["lev"], pins["vrm"])
            if lookup in lookup_keys:
                revision.error("duplicate Relic Race source and file pins")
            lookup_keys.add(lookup)
    for revision, ids in reviewed_saphi:
        for media_id in ids.values():
            assignments = saphi_media[media_id]
            owners = {(track_id, kind) for track_id, kind, _ in assignments}
            file_pins = {pin for _, _, pin in assignments if pin is not None}
            if len(owners) > 1 or len(file_pins) > 1:
                revision.error(f"Relic Race Saphi download ID {media_id} has conflicting file identities")


def check_origins(root, registry, per_track, errors):
    doc = load_record(root, "origins.json", errors)
    if doc.read("format", int) != 1:
        doc.error("format must be 1")
    games = {}
    game_rows = doc.object("games")
    if game_rows is not None:
        for key, value in game_rows.data.items():
            text_value(key, game_rows.where, errors, pattern=KEY_RE)
            game = game_rows.child(key, value)
            if game is not None:
                game.text("title")
                origin_code(game.data.get("code", MISSING), f"{game.where}.code", errors)
                games[key] = game.read("racing_game", bool)
    tracks = doc.object("tracks")
    if tracks is None:
        return
    relations = {"port", "remake", "reimagined", "mashup", "inspired", "level", "original"}
    for key, value in tracks.data.items():
        text_value(key, tracks.where, errors, pattern=KEY_RE, limit=250)
        row = tracks.child(key, value)
        if row is None:
            continue
        if key not in registry:
            row.error("track is missing from registry.json")
        origin = row.text("origin_game", pattern=KEY_RE)
        if origin is not None and origin not in games:
            row.error("origin_game is missing from games")
        relation = row.choices("relation", relations)
        review = row.choices("review", {"unverified", "disputed", "verified"})
        if "code_override" in row.data:
            origin_code(row.data["code_override"], f"{row.where}.code_override", errors)
            if relation != "mashup":
                row.error("code_override requires a mashup")
        row.choices("corrected_by", {"maintainer", "author"}, default=None)
        citations = list(row.rows("evidence"))
        if not citations:
            row.error("expected public evidence")
        for citation in citations:
            url = citation.text("url")
            citation.text("note")
            if url is not None and not public_origin_url(url):
                citation.error("expected a public https URL")
        models = row.read("own_letter_models", dict, default={})
        if not models:
            continue
        matched = set()
        if key in registry and key in per_track:
            matched = registry[key].verified_ctr_revisions() & per_track[key].verified_ctr_revisions()
        levs = {lev for _revision, lev, _modes in matched}
        for lev, glyphs in models.items():
            where = f"{row.where}.own_letter_models"
            if text_value(lev, where, errors, pattern=HEX64) is not None and lev not in levs:
                row.error("own_letter_models needs verified CTR Challenge LEV hashes")
            origin_code(glyphs, f"{where}.{lev!r}", errors)
        if not (review == "verified" and relation in ("port", "remake") and games.get(origin)):
            row.error("stage 1 models require a verified racing game port or remake")


def check_listing(record, *, author_level):
    listing = record.object("client_listing")
    if listing is None:
        return
    listing.exact({"status", "scope", "on", "evidence"})
    status = listing.choices("status", CONSENT_STATUSES)
    scope = listing.choices("scope", CONSENT_SCOPES, default=None, nullable=True)
    if author_level and status == "granted" and scope is None:
        listing.error(f"an author grant needs scope {sorted(CONSENT_SCOPES)}")
    listing.day("on")
    evidence = listing.text("evidence")
    if evidence is not None and evidence != CONSENT_PRIVATE_EVIDENCE and (
            len(evidence) > 300 or not evidence.startswith("https://") or any(c.isspace() for c in evidence)):
        listing.error(f"evidence must be a public https link or {CONSENT_PRIVATE_EVIDENCE!r}")
    return status


def consent_saphi_tracks(registry_rows, errors):
    tracks = {}
    for key, track in registry_rows.items():
        provenance = track.get("provenance")
        saphi = provenance.get("saphi") if isinstance(provenance, dict) else None
        if not isinstance(saphi, dict) or "track_id" not in saphi:
            continue
        track_id = saphi["track_id"]
        if type(track_id) is int and 0 < track_id <= SAPHI_TRACK_ID_MAX:
            tracks.setdefault(track_id, set()).add(key)
        else:
            errors.append(f"registry.json track {key!r}: provenance.saphi.track_id must be "
                          f"an integer from 1 to {SAPHI_TRACK_ID_MAX}")
    return tracks


def legacy_saphi_withdrawals(previous):
    registry = load_record(previous, "registry.json", [], private_keys=set())
    rows = {row.text("track_key", pattern=KEY_RE, limit=TRACK_KEY_MAX): row.data
            for row in registry.rows("tracks", default=[])}
    by_id = consent_saphi_tracks(rows, [])
    ids_by_key = {next(iter(keys)): track_id for track_id, keys in by_id.items() if len(keys) == 1}
    consent = load_record(previous, "consent.json", [], private_keys=CONSENT_PRIVATE_KEYS)
    legacy = set()
    for row in consent.rows("tracks", default=[]):
        key = row.text("track_key", pattern=KEY_RE, limit=TRACK_KEY_MAX)
        listing = row.object("client_listing")
        if (key in ids_by_key and listing is not None and listing.data.get("status") == "withdrawn"
                and "saphi_track_id" not in row.data):
            legacy.add((key, ids_by_key[key]))
    return legacy


def check_consent(root, registry_rows, errors, previous=None):
    doc = load_record(root, "consent.json", errors, private_keys=CONSENT_PRIVATE_KEYS)
    if doc.read("format", int) != CONSENT_FORMAT:
        doc.error(f"format must be {CONSENT_FORMAT}")
    doc.exact({"format", "about", "authors", "tracks"})
    doc.text("about", default=None)
    ids, names = set(), set()
    authors = list(doc.rows("authors"))
    if len(authors) > CONSENT_MAX_AUTHORS:
        doc.error(f"authors may contain at most {CONSENT_MAX_AUTHORS} entries")
    for row in authors:
        row.exact({"saphi_author_id", "name", "client_listing"})
        aid = row.read("saphi_author_id", int)
        if aid is not None:
            if not 0 < aid <= AUTHOR_ID_MAX:
                row.error("saphi_author_id must be a positive integer in range")
            elif aid in ids:
                row.error(f"saphi_author_id {aid} listed twice")
            ids.add(aid)
        name = row.text("name", limit=NAME_MAX)
        if name is not None:
            if name in names:
                row.error(f"name {name!r} listed twice")
            names.add(name)
        check_listing(row, author_level=True)
    seen = set()
    saphi_tracks = consent_saphi_tracks(registry_rows, errors)
    ambiguous_keys = {key for keys in saphi_tracks.values() if len(keys) > 1 for key in keys}
    ids_by_key = {next(iter(keys)): track_id for track_id, keys in saphi_tracks.items() if len(keys) == 1}
    legacy = legacy_saphi_withdrawals(previous) if previous is not None else set()
    for row in doc.rows("tracks", default=[]):
        row.exact({"track_key", "saphi_track_id", "client_listing"})
        key = row.text("track_key", pattern=KEY_RE, limit=250)
        if key is not None:
            if key not in registry_rows:
                row.error(f"track_key {key!r} is not in registry.json")
            elif key in seen:
                row.error(f"track_key {key} listed twice")
            seen.add(key)
        status = check_listing(row, author_level=False)
        refusal = status in CONSENT_REFUSALS
        if refusal and key is not None and len(key) > TRACK_KEY_MAX:
            row.error(f"a track refusal needs a track_key of at most {TRACK_KEY_MAX} bytes")
        track_id = row.read("saphi_track_id", int, default=None)
        if track_id is not None:
            if not refusal:
                row.error("saphi_track_id is only for a declined or withdrawn track")
            if saphi_tracks.get(track_id) != {key}:
                row.error("saphi_track_id must uniquely match this track in registry.json")
        elif refusal and key in ambiguous_keys:
            row.error("this track's Saphi ID matches more than one registry track")
        elif previous is not None and status == "withdrawn" and key in ids_by_key:
            if (key, ids_by_key[key]) not in legacy:
                row.error("a new Saphi withdrawal needs its saphi_track_id")


def check_freeze(previous, current, identity, descriptors, errors):
    # Older snapshots are inputs to the freeze comparison only. In particular,
    # titles and modes can be corrected without applying current rules to them.
    doc = load_record(previous, "registry.json", errors, label="previous registry.json", private_keys=set())
    for field, label in (("track_key_aliases", "track alias"), ("road_sha256", "road hash")):
        for key, target in (doc.read(field, dict, default={}) or {}).items():
            if identity[field].get(key) != target:
                errors.append(f"frozen: {label} {key} changed or disappeared")
    for key, target in (doc.read("patch_lev_keys", dict, default={}) or {}).items():
        if identity["patch_lev_keys"].get(key) == target:
            continue
        promoted = current.get(target) if isinstance(target, str) else None
        owners = {track.key for track in current.values() if any(rev.lev_hash == key for rev in track.revisions)}
        if not promoted or owners != {target} or not any(
                rev.hash_state == "verified" and rev.lev_hash == key for rev in promoted.revisions):
            errors.append(f"frozen: supplemental LEV {key} changed or disappeared without a verified revision on its track")
    for old in doc.rows("tracks"):
        key = old.read("track_key", str)
        if key is None:
            continue
        now = current.get(key)
        if now is None:
            errors.append(f"frozen: {key} disappeared")
            continue
        block = old.read("block_index", int, default=None, nullable=True)
        mint = old.read("mint_status", str, default="mint")
        if block is not None and now.block != block:
            errors.append(f"frozen: {key} block_index changed")
        if mint == "builtin":
            mapping = old.read("maps_to", str, default=None, nullable=True)
            if now.mint != "builtin" or now.mapping != mapping:
                errors.append(f"frozen: {key} builtin mapping changed")
        shipped = old.read("shipped_in", str, default=None, nullable=True)
        if shipped:
            name = old.read("ap_name", str, default=None, nullable=True)
            for field, before, after in (("mint_status", mint, now.mint),
                                         ("shipped_in", shipped, now.shipped),
                                         ("ap_name", name, now.name)):
                if before != after:
                    errors.append(f"frozen: {key} {field} changed after shipping")
        now_revs = {rev.revision: rev for rev in now.revisions if rev.revision is not None}
        old_descriptors = {}
        if KEY_RE.fullmatch(key) and (previous / "tracks" / f"{key}.json").is_file():
            path = f"tracks/{key}.json"
            detail = load_record(previous, path, errors, label=f"previous {path}", private_keys=set())
            for rev in detail.rows("revisions", default=[]):
                version = rev.data.get("revision")
                if isinstance(version, str):
                    old_descriptors[version] = rev.data.get("descriptor")
        for row in old.rows("revisions", default=[]):
            # Only an exact verified marker freezes an older revision. Allow
            # corrections to any historical value that never froze hashes.
            if row.data.get("hash_state") != "verified":
                continue
            revision = row.read("revision", str)
            content = row.read("content_id", str, default=None, nullable=True)
            files = row.read("files", dict, default=None, nullable=True)
            cur = now_revs.get(revision)
            if (cur is None or cur.hash_state != "verified"
                    or cur.content_id != content or cur.files != files):
                errors.append(f"frozen: {key} verified revision {revision} changed")
            descriptor = old_descriptors.get(revision)
            if descriptor is not None and not same_json(descriptor, descriptors.get((key, revision))):
                errors.append(f"frozen: tracks/{key}.json verified revision {revision} descriptor changed")


def check(root: Path, previous: Path | None = None) -> list[str]:
    errors: list[str] = []
    registry, registry_rows = registry_tracks(root, errors)
    identity = check_identity(root, registry, errors)
    per_track, descriptors = per_track_records(root, registry, registry_rows, errors)
    digest_doc = load_record(root, "DIGEST.json", errors)
    digest = digest_doc.text("digest", pattern=HEX64)
    try:
        actual_digest = digest_of(root)
    except (OSError, UnicodeError) as exc:
        digest_doc.error(f"cannot compute registry digest ({exc})")
    else:
        if digest != actual_digest:
            digest_doc.error("digest does not match registry.json and tracks/")
    check_named(root, registry, digest, identity["track_key_aliases"], errors)
    check_consent(root, registry_rows, errors, previous)
    check_origins(root, registry, per_track, errors)
    check_relic_sources(registry_rows, check_sources(root, errors), errors)
    if previous is not None:
        check_freeze(previous, registry, identity, descriptors, errors)
    return errors


AP_BOX_FIELD = "custom_ap_boxes"


def load(path):
    return json.loads(path.read_bytes())


def save(path, document, *, sort_keys=False):
    # Keep every JSON file readable if a refresh stops before all files are written.
    with TemporaryDirectory(dir=path.parent, prefix=".registry-refresh-") as directory:
        staged = Path(directory) / path.name
        staged.write_text(json.dumps(document, indent=2, sort_keys=sort_keys) + "\n",
                          encoding="utf-8")
        staged.chmod(path.stat().st_mode & 0o777)
        staged.replace(path)


def weapon_count(value):
    pin, _, count = value.partition("=")
    if not re.fullmatch(r"[a-f0-9]{64}", pin) or not re.fullmatch(r"[0-9]+", count):
        raise argparse.ArgumentTypeError("expected LEV_SHA256=MEASURED_WEAPON_CRATE_COUNT")
    return pin, int(count)


def checked_source(root, commit):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()

    if Path(git("rev-parse", "--show-toplevel")).resolve() != root:
        raise ValueError("use the APWorld repository root")
    if git("rev-parse", "HEAD") != commit or git("status", "--porcelain", "--untracked-files=no"):
        raise ValueError("use a clean APWorld checkout at the full requested commit")
    sys.path.insert(0, str(root))


def derive(registry, counts, source):
    # Use the same validated catalog, key aliases and generation paths as the source world.
    from worlds.ctr import box_spot_catalog, box_spots, content_item_boxes, destinations, track_rulings

    for module in (box_spot_catalog, box_spots, content_item_boxes, destinations, track_rulings):
        if Path(module.__file__).resolve().parent != source / "worlds" / "ctr":
            raise ValueError(f"{module.__name__} was loaded from outside the pinned APWorld")

    layout_pins = {(key, pin) for key, entry in box_spots.CUSTOM_FILES.items()
                   for pin in entry["doc"]["track"]["lev_sha256"]}
    seat_pins = set(box_spots.SEAT_SPOTS)
    matched_layouts, matched_seats, shadowed = set(), set(), set()
    rows = []
    aliases = registry.get("track_key_aliases", {})
    box_spots.check_rules()

    @track_rulings.generation
    def fallback_positions(track, package):
        positions = set()
        for count in range(1, box_spots.PICK + 1):
            settings = dict(shortcut_knowledge=2)
            if count != box_spots.PICK:
                settings["box_count"] = count
            track_id = track["id"]
            record = content_item_boxes.add_spot_sets(
                settings, [track], {track_id: package}, 0, 1, True, 2)
            for number in content_item_boxes.seat_spot_sets(record).get(track_id, ()):
                spot = content_item_boxes.spot_of(track, record, package, number)
                positions.add(tuple(spot["pos"]))
        return positions

    for track in registry["tracks"]:
        key = track["track_key"]
        canonical = destinations.canonical_track_key(aliases.get(key, key))
        block = destinations.named_track(canonical)
        room_track = dict(id=canonical, origin="custom", custom_slot=1, package_id=canonical)
        if block is not None and block.block_index == track["block_index"]:
            room_track["named_block"] = block.block_index
        elif any(owner == canonical for owner, _ in layout_pins):
            raise ValueError(f"{key}: registry and APWorld disagree on the named block")
        for rev in track["revisions"]:
            pin = (rev["files"].get("lev") or {}).get("sha256")
            coverage = None
            if rev["hash_state"] == "verified" and pin:
                package = dict(content_id=canonical, id=canonical, revision=rev["revision"],
                               files=[dict(role="lev", sha256=pin)], capabilities={})
                entry = box_spots.file_for(room_track, package)
                if entry is not None:
                    matched_layouts.add((canonical, pin))
                    if pin in seat_pins:
                        matched_seats.add(pin)
                        shadowed.add((key, rev["revision"]))
                    eligible = set().union(*(box_spots.eligible(entry, 2, True, difficulty, package)
                                             for difficulty in range(3)))
                    positions = {tuple(spot["pos"]) for spot in entry["doc"]["spots"]
                                 if spot["number"] in eligible and spot["source_family"] == "ap_box"}
                    if positions:
                        coverage = dict(kind="layout", count=len(positions))
                elif pin in seat_pins:
                    matched_seats.add(pin)
                    if pin not in counts:
                        raise ValueError(f"{key} {rev['revision']}: supply measured weapon count for {pin}")
                    package["capabilities"]["weapon_crates"] = counts[pin]
                    positions = fallback_positions(room_track, package)
                    if positions:
                        coverage = dict(kind="partial", count=len(positions))
            rows.append(dict(track_key=key, revision=rev["revision"], lev_sha256=pin,
                             custom_ap_boxes=coverage))
    return dict(revisions=rows, outside_registry_layouts=sorted(layout_pins - matched_layouts),
                outside_registry_seats=sorted(seat_pins - matched_seats),
                seats_shadowed_by_layout=sorted(shadowed))


def box_revision_identity(track):
    return (track["track_key"], track.get("block_index"),
            [(rev["revision"], rev["hash_state"], rev["content_id"], rev["files"].get("lev"))
             for rev in track["revisions"]])


def refresh(root, registry, rows, write):
    expected = {(row["track_key"], row["revision"]): row[AP_BOX_FIELD] for row in rows}
    differences = []
    details = {}
    index_changed = False

    def update(track):
        changed = False
        for rev in track["revisions"]:
            wanted = expected[track["track_key"], rev["revision"]]
            if same_json(rev.get(AP_BOX_FIELD), wanted) and (wanted is not None or AP_BOX_FIELD not in rev):
                continue
            changed = True
            if wanted is None:
                rev.pop(AP_BOX_FIELD)
            else:
                rev[AP_BOX_FIELD] = wanted
        return changed

    for track in registry["tracks"]:
        detail_path = root / "tracks" / f"{track['track_key']}.json"
        detail = load(detail_path)
        if not same_json(box_revision_identity(track), box_revision_identity(detail)):
            raise ValueError(f"{detail_path.name}: revision identities must agree with registry.json")
        track_changed, detail_changed = update(track), update(detail)
        index_changed |= track_changed
        if track_changed or detail_changed:
            differences.append(track["track_key"])
        if detail_changed:
            details[detail_path] = detail

    if write:
        digest_path, named_path = root / "DIGEST.json", root / "named_tracks.json"
        digest_doc, named_doc = load(digest_path), load(named_path)
        for path, detail in details.items():
            save(path, detail, sort_keys=True)
        if index_changed:
            save(root / "registry.json", registry)
        # A retry also repairs the digests if the revision writes already finished.
        digest = digest_of(root)
        if digest_doc["digest"] != digest:
            digest_doc["digest"] = digest
            save(digest_path, digest_doc)
        if named_doc["registry"]["digest"] != digest:
            named_doc["registry"]["digest"] = digest
            save(named_path, named_doc)
    return differences


def refresh_main(argv):
    parser = argparse.ArgumentParser(description="Audit and refresh custom AP box metadata")
    parser.add_argument("registry", type=Path)
    parser.add_argument("apworld", type=Path)
    parser.add_argument("commit", help="full APWorld source commit")
    parser.add_argument("--weapon-count", type=weapon_count, action="append", default=[],
                        help="native-measured crate count for a fallback LEV (repeatable)")
    parser.add_argument("--write", action="store_true", help="update registry and digest files")
    args = parser.parse_args(argv)
    try:
        source = args.apworld.resolve()
        checked_source(source, args.commit)
        registry = load(args.registry / "registry.json")
        report = derive(registry, dict(args.weapon_count), source)
        rows = report["revisions"]
        report["apworld_commit"] = args.commit
        report["counts"] = dict(Counter((row[AP_BOX_FIELD] or {}).get("kind", "absent") for row in rows))
        report["changed_tracks"] = refresh(args.registry, registry, rows, args.write)
        print(json.dumps(report, indent=2))
    except (KeyError, OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{error}\n")
    return 0


def main(argv: list[str]) -> int:
    if argv[:1] == ["refresh-custom-ap-boxes"]:
        return refresh_main(argv[1:])
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("root", type=Path, nargs="?", default=Path("."))
    parser.add_argument("--previous", type=Path)
    args = parser.parse_args(argv)
    errors = check(args.root, args.previous)
    for error in errors:
        # JSON permits escaped lone surrogates. Keep diagnostics printable even
        # when the process runs with a restrictive stdout encoding.
        encoding = sys.stdout.encoding or "utf-8"
        printable = CONTROL_CHAR.sub(lambda match: ascii(match[0])[1:-1], error)
        print("FAIL", printable.encode(encoding, "backslashreplace").decode(encoding))
    print("registry check:", "FAILED" if errors else "ok", f"({len(errors)} problems)")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
