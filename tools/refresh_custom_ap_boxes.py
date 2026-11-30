"""Audit an exact APWorld checkout and optionally refresh AP box metadata."""

import argparse
from collections import Counter
import json
from pathlib import Path
import re
import subprocess
import sys

from check_registry import digest_of


FIELD = "custom_ap_boxes"


def load(path):
    return json.loads(path.read_bytes())


def save(path, document, *, sort_keys=False):
    path.write_text(json.dumps(document, indent=2, sort_keys=sort_keys) + "\n",
                    encoding="utf-8")


def weapon_count(value):
    pin, _, count = value.partition("=")
    if not re.fullmatch(r"[a-f0-9]{64}", pin) or not re.fullmatch(r"[0-9]+", count):
        raise argparse.ArgumentTypeError("expected LEV_SHA256=MEASURED_WEAPON_CRATE_COUNT")
    return pin, int(count)


def checked_source(root, commit):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()

    if git("rev-parse", "HEAD") != commit or git("status", "--porcelain", "--untracked-files=no"):
        raise ValueError("use a clean APWorld checkout at the full requested commit")
    sys.path.insert(0, str(root))


def derive(registry, counts):
    # Use the same validated catalog, key aliases and generation paths as the source world.
    from worlds.ctr import box_spots, content_item_boxes, destinations, track_rulings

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


def refresh(root, registry, rows, write):
    expected = {(row["track_key"], row["revision"]): row[FIELD] for row in rows}
    differences = []

    def update(track):
        changed = False
        for rev in track["revisions"]:
            wanted = expected[track["track_key"], rev["revision"]]
            if rev.get(FIELD) == wanted and (wanted is not None or FIELD not in rev):
                continue
            changed = True
            if wanted is None:
                rev.pop(FIELD)
            else:
                rev[FIELD] = wanted
        return changed

    for track in registry["tracks"]:
        detail_path = root / "tracks" / f"{track['track_key']}.json"
        detail = load(detail_path)
        index_changed, detail_changed = update(track), update(detail)
        if index_changed or detail_changed:
            differences.append(track["track_key"])
        if write and detail_changed:
            save(detail_path, detail, sort_keys=True)

    if write and differences:
        save(root / "registry.json", registry)
        digest = digest_of(root)
        digest_path, named_path = root / "DIGEST.json", root / "named_tracks.json"
        digest_doc, named_doc = load(digest_path), load(named_path)
        digest_doc["digest"] = named_doc["registry"]["digest"] = digest
        save(digest_path, digest_doc)
        save(named_path, named_doc)
    return differences


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("registry", type=Path)
    parser.add_argument("apworld", type=Path)
    parser.add_argument("commit", help="full APWorld source commit")
    parser.add_argument("--weapon-count", type=weapon_count, action="append", default=[],
                        help="native-measured crate count for a fallback LEV (repeatable)")
    parser.add_argument("--write", action="store_true", help="update registry and digest files")
    args = parser.parse_args()
    try:
        checked_source(args.apworld.resolve(), args.commit)
        registry = load(args.registry / "registry.json")
        report = derive(registry, dict(args.weapon_count))
        rows = report["revisions"]
        report["apworld_commit"] = args.commit
        report["counts"] = dict(Counter((row[FIELD] or {}).get("kind", "absent") for row in rows))
        report["changed_tracks"] = refresh(args.registry, registry, rows, args.write)
        print(json.dumps(report, indent=2))
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
