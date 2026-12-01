"""Exercise the checker CLI against malformed registry documents."""

import copy
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from check_change import snapshot, verify_change
from check_registry import check_consent, digest_of, main, refresh

A = "a" * 64
B = "b" * 64
TRACK_FILE = "tracks/sample.json"
REVISION = ("tracks", 0, "revisions", 0)
AUTHOR_LISTING = ("authors", 0, "client_listing")
TRACK_LISTING = ("tracks", 0, "client_listing")
ORIGIN = ("tracks", "sample")
CITATION = (*ORIGIN, "evidence", 0)
DELETE = object()


def fixture():
    track = {
        "track_key": "sample", "display_title": "Circuit Étoile", "block_index": 0,
        "ap_name": "Circuit Étoile", "state": "named", "mint_status": "mint",
        "maps_to": None, "shipped_in": None,
        "revisions": [{
            "revision": "1.0", "hash_state": "verified", "content_id": A,
            "modes": ["arcade", "ctr_challenge"], "files": {"lev": {"sha256": B, "size": 256}},
        }],
    }
    listing = {"status": "granted", "on": "2024-02-29", "evidence": "https://example.org/%C2%9F"}
    return {
        "registry.json": {"schema_version": 1, "tracks": [track]},
        TRACK_FILE: copy.deepcopy(track),
        "DIGEST.json": {"digest": A},
        "named_tracks.json": {
            "format": 1, "registry": {"digest": ""},
            "tracks": [{
                "track_key": "sample", "block_index": 0, "ap_name": "Circuit Étoile",
                "shipped_in": None, "revisions": [A],
            }],
        },
        "origins.json": {
            "format": 1,
            "games": {"sample-game": {"title": "Étoile Racing", "racing_game": True, "code": "ETR"}},
            "tracks": {"sample": {
                "origin_game": "sample-game", "relation": "remake", "review": "verified",
                "corrected_by": "author", "own_letter_models": {B: "ETR"},
                "evidence": [{"url": "https://example.org/race", "note": "Course citation"}],
            }},
        },
        "consent.json": {
            "format": 1, "about": "Author permissions",
            "authors": [{"saphi_author_id": 2, "name": "Renée",
                         "client_listing": {**listing, "scope": "all_saphi_tracks"}}],
            "tracks": [{"track_key": "sample", "client_listing": dict(listing)}],
        },
    }


def add_descriptor(documents):
    track_revision = documents[TRACK_FILE]["revisions"][0]
    summary_revision = documents["registry.json"]["tracks"][0]["revisions"][0]
    for rev in (track_revision, summary_revision):
        rev["descriptor_schema"] = 1
        rev["files"].setdefault("vrm", {"sha256": A, "size": 256})
    rev = track_revision
    rev["descriptor"] = {
        "schema_version": 1, "revision": rev["revision"], "content_id": rev["content_id"],
        "files": copy.deepcopy(rev["files"]), "relic_targets": None,
        "pack": {"authors": ["Renée"], "title": "Sample pack"},
        "provenance": {"xdelta": {"base_disc_sha256": A, "patch_sha256": B,
                                  "bigfile_index": 0, "cutter_version": 1}},
    }
    return rev["descriptor"]


def resolve(data, path):
    for key in path:
        data = data[key]
    return data


def mutate(documents, file, path, value):
    parent = resolve(documents, (file, *path[:-1])) if path else documents
    key = path[-1] if path else file
    if value is DELETE:
        del parent[key]
    else:
        parent[key] = value


def write_fixture(root, documents, *, keep_digest=False):
    (root / "tracks").mkdir(exist_ok=True)
    for file, value in documents.items():
        (root / file).write_text(json.dumps(value), encoding="utf-8")
    if not keep_digest:
        digest = digest_of(root)
        (root / "DIGEST.json").write_text(json.dumps({"digest": digest}), encoding="utf-8")
        named = documents["named_tracks.json"]
        if isinstance(named, dict) and isinstance(named.get("registry"), dict):
            named["registry"]["digest"] = digest
            (root / "named_tracks.json").write_text(json.dumps(named), encoding="utf-8")


def run(root, previous=None):
    argv = [str(root)]
    if previous is not None:
        argv += ["--previous", str(previous)]
    output = io.StringIO()
    with redirect_stdout(output):
        status = main(argv)
    return status, output.getvalue()


class CheckerTests(unittest.TestCase):
    def test_saphi_track_withdrawal_keeps_its_named_block(self):
        docs = fixture()
        provenance = {"saphi": {"track_id": 123}}
        for track in (docs["registry.json"]["tracks"][0], docs[TRACK_FILE]):
            track["provenance"] = provenance
        write_fixture(self.previous, docs)
        for track in (docs["registry.json"]["tracks"][0], docs[TRACK_FILE]):
            track["state"] = "withdrawn"
        listing = docs["consent.json"]["tracks"][0]
        listing["client_listing"]["status"] = "withdrawn"

        for candidate, error in (
            (None, "a new Saphi withdrawal needs its saphi_track_id"),
            (456, "saphi_track_id must uniquely match"),
            (True, "saphi_track_id"),
            (123, None),
        ):
            with self.subTest(saphi_track_id=candidate):
                listing.pop("saphi_track_id", None)
                if candidate is not None:
                    listing["saphi_track_id"] = candidate
                write_fixture(self.root, docs)
                status, output = run(self.root, self.previous)
                if error is None:
                    self.assertEqual(status, 0, output)
                else:
                    self.assertEqual(status, 1, output)
                    self.assertIn(error, output)

        listing["client_listing"]["status"] = "granted"
        write_fixture(self.root, docs)
        self.assert_invalid("saphi_track_id is only for a declined or withdrawn track", fragment=True)

    def test_only_an_existing_key_only_withdrawal_can_keep_omitting_the_id(self):
        docs = fixture()
        summary = docs["registry.json"]["tracks"][0]
        detail = docs[TRACK_FILE]
        for track in (summary, detail):
            track["provenance"] = {"saphi": {"track_id": 123}}
        listing = docs["consent.json"]["tracks"][0]
        listing["client_listing"]["status"] = "withdrawn"
        write_fixture(self.previous, docs)
        write_fixture(self.root, docs)
        self.assertEqual(run(self.root)[0], 0)
        self.assertEqual(run(self.root, self.previous)[0], 0)

        for track in (summary, detail):
            track["provenance"]["saphi"]["track_id"] = 456
        write_fixture(self.root, docs)
        self.assert_invalid("a new Saphi withdrawal needs its saphi_track_id", fragment=True)
        for track in (summary, detail):
            track["provenance"]["saphi"]["track_id"] = 123

        listing["saphi_track_id"] = 123
        write_fixture(self.previous, docs)
        del listing["saphi_track_id"]
        write_fixture(self.root, docs)
        self.assert_invalid("a new Saphi withdrawal needs its saphi_track_id", fragment=True)

    def test_withdrawal_can_change_consent_alone(self):
        docs = fixture()
        for track in (docs["registry.json"]["tracks"][0], docs[TRACK_FILE]):
            track["provenance"] = {"saphi": {"track_id": 123}}
        write_fixture(self.previous, docs)
        listing = docs["consent.json"]["tracks"][0]
        listing["client_listing"]["status"] = "withdrawn"
        listing["saphi_track_id"] = 123
        write_fixture(self.root, docs)
        for name in set(docs) - {"consent.json"}:
            self.assertEqual((self.root / name).read_bytes(), (self.previous / name).read_bytes())
        self.assertEqual(run(self.root, self.previous)[0], 0)

        other = copy.deepcopy(docs[TRACK_FILE])
        other.update(track_key="other", block_index=None, ap_name=None, state="approved")
        docs["registry.json"]["tracks"].append(other)
        docs["tracks/other.json"] = other
        write_fixture(self.root, docs)
        self.assert_invalid("saphi_track_id must uniquely match", fragment=True)
        del listing["saphi_track_id"]
        write_fixture(self.root, docs)
        self.assert_invalid("this track's Saphi ID matches more than one registry track", fragment=True)

    def test_withdrawal_keys_fit_in_the_client(self):
        for size in (64, 65):
            with self.subTest(size=size):
                key = "a" * size
                consent = fixture()["consent.json"]
                row = consent["tracks"][0]
                row.update(track_key=key, saphi_track_id=123)
                row["client_listing"]["status"] = "withdrawn"
                (self.root / "consent.json").write_text(json.dumps(consent), encoding="utf-8")
                errors = []
                check_consent(self.root, {key: {"provenance": {"saphi": {"track_id": 123}}}}, errors)
                if size == 64:
                    self.assertEqual(errors, [])
                else:
                    self.assertEqual(len(errors), 1)
                    self.assertIn("a track refusal needs a track_key of at most 64 bytes", errors[0])

    def test_registration_rejects_a_long_key_sharing_a_short_keys_prefix(self):
        docs = fixture()
        for size in (64, 65):
            key = "a" * size
            track = copy.deepcopy(docs[TRACK_FILE])
            track.update(track_key=key, block_index=None, ap_name=None, state="approved",
                         provenance={"saphi": {"track_id": size}})
            docs["registry.json"]["tracks"].append(track)
            docs[f"tracks/{key}.json"] = track
        write_fixture(self.root, docs)
        self.assert_invalid("registry.json.tracks[2].track_key: expected 1 to 64", fragment=True)

    def test_author_count_matches_the_native_reader(self):
        consent = fixture()["consent.json"]
        consent["tracks"] = []
        authors = [
            {"saphi_author_id": aid, "name": f"Fixture Author {aid}",
             "client_listing": {"status": "granted", "scope": "all_saphi_tracks", "on": "2024-02-29",
                                "evidence": "https://example.org/decision"}}
            for aid in range(1, 4098)
        ]
        for count in (4096, 4097):
            with self.subTest(count=count):
                consent["authors"] = authors[:count]
                (self.root / "consent.json").write_text(json.dumps(consent), encoding="utf-8")
                errors = []
                check_consent(self.root, {}, errors)
                self.assertEqual(errors, [] if count == 4096 else
                                 ["consent.json: authors may contain at most 4096 entries"])

    def test_saphi_track_ids_match_the_native_reader_range(self):
        docs = fixture()
        for track in (docs["registry.json"]["tracks"][0], docs[TRACK_FILE]):
            track["provenance"] = {"saphi": {"track_id": 100_000_001}}
        write_fixture(self.root, docs)
        self.assert_invalid("provenance.saphi.track_id must be an integer from 1 to 100000000", fragment=True)

    def test_partial_track_identity_fails(self):
        docs = fixture()
        docs["registry.json"]["road_sha256"] = {}
        write_fixture(self.root, docs)
        status, output = run(self.root)
        self.assertEqual(status, 1)
        self.assertIn("track identity fields must be supplied together", output)

    def test_historical_alias_cannot_disappear(self):
        docs = fixture()
        docs["registry.json"].update(track_key_aliases={"former-name": "sample"},
                                     road_sha256={}, patch_lev_keys={})
        docs["named_tracks.json"]["track_key_aliases"] = {"former-name": "sample"}
        write_fixture(self.previous, docs)
        status, output = run(self.root, self.previous)
        self.assertEqual(status, 1)
        self.assertIn("frozen: track alias former-name changed or disappeared", output)

    def test_hashes_survive_export_and_exact_lev_can_be_promoted(self):
        docs = fixture()
        registry = docs["registry.json"]
        road, lev = "c" * 64, "d" * 64
        registry.update(track_key_aliases={}, road_sha256={road: "sample"}, patch_lev_keys={lev: "sample"})
        write_fixture(self.previous, docs)

        registry["road_sha256"].clear()
        registry["patch_lev_keys"].clear()
        write_fixture(self.root, docs)
        status, output = run(self.root, self.previous)
        self.assertEqual(status, 1)
        self.assertIn(f"road hash {road} changed or disappeared", output)
        self.assertIn(f"supplemental LEV {lev} changed or disappeared", output)

        registry["road_sha256"][road] = "sample"
        revision = {"revision": "1.1", "hash_state": "verified", "content_id": "e" * 64,
                    "files": {"lev": {"sha256": lev, "size": 256}}, "modes": ["arcade"]}
        registry["tracks"][0]["revisions"].append(revision)
        docs[TRACK_FILE]["revisions"].append(copy.deepcopy(revision))
        docs["named_tracks.json"]["tracks"][0]["revisions"].append(revision["content_id"])
        write_fixture(self.root, docs)
        self.assertEqual(run(self.root, self.previous)[0], 0)

    def test_track_identity_uses_canonical_keys(self):
        docs = fixture()
        registry = docs["registry.json"]
        registry["track_key_aliases"] = {"former-name": "sample"}
        registry["road_sha256"] = {"c" * 64: "sample"}
        registry["patch_lev_keys"] = {"d" * 64: "sample"}
        docs["named_tracks.json"]["track_key_aliases"] = registry["track_key_aliases"].copy()
        write_fixture(self.root, docs)
        self.assertEqual(run(self.root)[0], 0)
        registry["track_key_aliases"]["sample"] = "former-name"
        registry["road_sha256"]["uppercase"] = "sample"
        registry["patch_lev_keys"][B] = "sample"
        write_fixture(self.root, docs)
        status, output = run(self.root)
        self.assertEqual(status, 1)
        self.assertIn("shadows a registered track", output)
        self.assertIn("must refer directly to a registered track", output)
        self.assertIn("invalid key 'uppercase'", output)
        self.assertIn("is already a registry revision pin", output)

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "current"
        self.previous = Path(temp.name) / "base"
        self.root.mkdir()
        self.previous.mkdir()
        write_fixture(self.root, fixture())
        write_fixture(self.previous, fixture())

    def assert_invalid(self, expected, *, fragment=False):
        status, output = run(self.root, self.previous)
        self.assertEqual(status, 1, output)
        self.assertIn(expected if fragment else f"FAIL {expected}", output)
        self.assertIn("registry check: FAILED", output)
        self.assertNotIn("Traceback", output)

    def test_valid_registry_and_freeze(self):
        self.assertEqual(run(self.root, self.previous), (0, "registry check: ok (0 problems)\n"))

    def test_custom_ap_boxes_is_optional_and_must_match_detail(self):
        for kind, count in (("layout", 48), ("partial", 1)):
            with self.subTest(kind=kind):
                docs = fixture()
                boxes = {"kind": kind, "count": count}
                docs["registry.json"]["tracks"][0]["revisions"][0]["custom_ap_boxes"] = boxes
                docs[TRACK_FILE]["revisions"][0]["custom_ap_boxes"] = dict(boxes)
                write_fixture(self.root, docs)
                self.assertEqual(run(self.root, self.previous), (0, "registry check: ok (0 problems)\n"))
                docs[TRACK_FILE]["revisions"][0]["custom_ap_boxes"]["count"] += 1
                write_fixture(self.root, docs)
                self.assert_invalid("entry must match registry.json", fragment=True)

    def test_custom_ap_boxes_rejects_malformed_values(self):
        valid = {"kind": "layout", "count": 1}
        cases = [None, [], {}, {"kind": "layout"}, {"count": 1},
                 dict(valid, kind="weapon"), dict(valid, kind=[]), dict(valid, extra=1)]
        cases += [dict(valid, count=count) for count in (0, -1, True, 1.5, "1", None)]
        for boxes in cases:
            with self.subTest(boxes=boxes):
                docs = fixture()
                docs["registry.json"]["tracks"][0]["revisions"][0]["custom_ap_boxes"] = boxes
                docs[TRACK_FILE]["revisions"][0]["custom_ap_boxes"] = boxes
                write_fixture(self.root, docs)
                self.assert_invalid("registry.json.tracks[0].revisions[0].custom_ap_boxes", fragment=True)

    def test_custom_ap_boxes_requires_verified_lev(self):
        docs = fixture()
        for track in (docs["registry.json"]["tracks"][0], docs[TRACK_FILE]):
            track["revisions"][0].update(hash_state="claimed", modes=[],
                                         custom_ap_boxes={"kind": "partial", "count": 1})
        write_fixture(self.root, docs)
        self.assert_invalid("custom_ap_boxes requires a verified LEV", fragment=True)

    def test_custom_ap_box_refresh_repairs_interrupted_digest_update(self):
        docs = fixture()
        boxes = {"kind": "partial", "count": 1}
        for track in (docs["registry.json"]["tracks"][0], docs[TRACK_FILE]):
            track["revisions"][0]["custom_ap_boxes"] = boxes
        write_fixture(self.root, docs, keep_digest=True)
        rows = [{"track_key": "sample", "revision": "1.0", "custom_ap_boxes": boxes}]
        self.assertEqual(refresh(self.root, docs["registry.json"], rows, True), [])
        self.assertEqual(run(self.root, self.previous), (0, "registry check: ok (0 problems)\n"))

    def test_custom_ap_box_refresh_keeps_digest_readable_on_write_failure(self):
        docs = fixture()
        write_fixture(self.root, docs, keep_digest=True)
        digest_path = self.root / "DIGEST.json"
        original = digest_path.read_bytes()
        rows = [{"track_key": "sample", "revision": "1.0", "custom_ap_boxes": None}]

        def interrupted_write(path, _value, **_kwargs):
            path.write_bytes(b'{"digest":')
            raise OSError("interrupted write")

        with patch.object(Path, "write_text", autospec=True, side_effect=interrupted_write):
            with self.assertRaisesRegex(OSError, "interrupted write"):
                refresh(self.root, docs["registry.json"], rows, True)
        self.assertEqual(digest_path.read_bytes(), original)
        self.assertEqual(refresh(self.root, docs["registry.json"], rows, True), [])
        self.assertEqual(run(self.root, self.previous), (0, "registry check: ok (0 problems)\n"))

    def test_custom_ap_box_refresh_rejects_stale_revision_identity(self):
        rows = [{"track_key": "sample", "revision": "1.0", "custom_ap_boxes": {"kind": "layout", "count": 1}}]
        for path, value in ((("block_index",), 1), (("revisions", 0, "files", "lev", "sha256"), A)):
            with self.subTest(path=path):
                docs = fixture()
                mutate(docs, TRACK_FILE, path, value)
                write_fixture(self.root, docs)
                before = (self.root / TRACK_FILE).read_bytes()
                with self.assertRaisesRegex(ValueError, "revision identities must agree"):
                    refresh(self.root, docs["registry.json"], rows, True)
                self.assertEqual((self.root / TRACK_FILE).read_bytes(), before)

    def test_claimed_revision_without_size_is_valid(self):
        documents = fixture()
        claimed = {"revision": "2.0", "hash_state": "claimed", "content_id": B,
                   "modes": [], "files": {"lev": {"sha256": A}}}
        documents["registry.json"]["tracks"][0]["revisions"].append(claimed)
        documents[TRACK_FILE]["revisions"].append(claimed)
        documents["named_tracks.json"]["tracks"][0]["revisions"].append(B)
        write_fixture(self.root, documents)
        self.assertEqual(run(self.root, self.previous), (0, "registry check: ok (0 problems)\n"))

    def test_wrong_types_nulls_and_missing_fields(self):
        cases = [
            ("registry.json", ("schema_version",), True, "registry.json.schema_version"),
            ("registry.json", ("tracks",), {}, "registry.json.tracks"),
            ("registry.json", ("tracks", 0), [], "registry.json.tracks[0]"),
            ("registry.json", ("tracks", 0, "track_key"), [], "registry.json.tracks[0].track_key"),
            ("registry.json", ("tracks", 0, "state"), [], "registry.json.tracks[0].state"),
            ("registry.json", ("tracks", 0, "display_title"), 42, "registry.json.tracks[0].display_title"),
            ("registry.json", ("tracks", 0, "revisions"), {}, "registry.json.tracks[0].revisions"),
            ("registry.json", REVISION, [], "registry.json.tracks[0].revisions[0]"),
            ("registry.json", (*REVISION, "revision"), [], "registry.json.tracks[0].revisions[0].revision"),
            (TRACK_FILE, ("revisions", 0, "files"), [], f"{TRACK_FILE}.revisions[0].files"),
            (TRACK_FILE, ("revisions", 0, "files", "lev"), [], f"{TRACK_FILE}.revisions[0].files.lev"),
            (TRACK_FILE, ("revisions", 0, "files", "lev", "sha256"), [], f"{TRACK_FILE}.revisions[0].files.lev.sha256"),
            (TRACK_FILE, ("revisions", 0, "modes"), {}, f"{TRACK_FILE}.revisions[0].modes"),
            (TRACK_FILE, ("revisions", 0, "modes", 0), {}, f"{TRACK_FILE}.revisions[0].modes[0]"),
            ("named_tracks.json", ("format",), True, "named_tracks.json.format"),
            ("named_tracks.json", ("registry",), [], "named_tracks.json.registry"),
            ("named_tracks.json", ("tracks", 0), [], "named_tracks.json.tracks[0]"),
            ("named_tracks.json", ("tracks", 0, "block_index"), False, "named_tracks.json.tracks[0].block_index"),
            ("named_tracks.json", ("tracks", 0, "revisions", 0), [], "named_tracks.json.tracks[0].revisions"),
            ("DIGEST.json", ("digest",), [], "DIGEST.json.digest"),
            ("origins.json", ("games",), [], "origins.json.games"),
            ("origins.json", ("games", "sample-game"), [], "origins.json.games.sample-game"),
            ("origins.json", ("games", "sample-game", "racing_game"), 1, "origins.json.games.sample-game.racing_game"),
            ("origins.json", ORIGIN, [], "origins.json.tracks.sample"),
            ("origins.json", (*ORIGIN, "origin_game"), [], "origins.json.tracks.sample.origin_game"),
            ("origins.json", (*ORIGIN, "relation"), [], "origins.json.tracks.sample.relation"),
            ("origins.json", CITATION, [], "origins.json.tracks.sample.evidence"),
            ("origins.json", (*CITATION, "note"), [], "origins.json.tracks.sample.evidence[0].note"),
            ("consent.json", ("authors", 0), [], "consent.json.authors"),
            ("consent.json", ("authors", 0, "saphi_author_id"), True, "consent.json.authors[0].saphi_author_id"),
            ("consent.json", AUTHOR_LISTING, [], "consent.json.authors[0].client_listing"),
            ("consent.json", (*AUTHOR_LISTING, "status"), [], "consent.json.authors[0].client_listing"),
            ("consent.json", ("tracks", 0), [], "consent.json.tracks"),
            ("consent.json", ("tracks", 0, "track_key"), [], "consent.json.tracks[0]"),
            ("consent.json", TRACK_LISTING, [], "consent.json.tracks[0].client_listing"),
            ("consent.json", (*TRACK_LISTING, "on"), [], "consent.json.tracks[0].client_listing"),
        ]
        # Deleting an entry from a collection changes its membership. Only
        # missing fields of required records are type/schema errors.
        map_entries = {("games", "sample-game"), ORIGIN, ("revisions", 0, "files", "lev")}
        for file, path, wrong_type, diagnostic in cases:
            values = (wrong_type, None)
            if isinstance(path[-1], str) and path not in map_entries:
                values += (DELETE,)
            for value in values:
                with self.subTest(file=file, path=path, value=value):
                    documents = fixture()
                    mutate(documents, file, path, value)
                    write_fixture(self.root, documents, keep_digest=file == "DIGEST.json")
                    self.assert_invalid(diagnostic)

    def test_every_document_rejects_a_non_object_root(self):
        for file in fixture():
            for value in (None, [], 1, "text"):
                with self.subTest(file=file, value=value):
                    documents = fixture()
                    documents[file] = value
                    write_fixture(self.root, documents, keep_digest=file == "DIGEST.json")
                    self.assert_invalid(f"{file}: expected dict")

    def test_text_rules(self):
        fields = [
            ("registry.json", ("tracks", 0, "display_title"), "registry.json.tracks[0].display_title"),
            ("registry.json", ("tracks", 0, "ap_name"), "registry.json.tracks[0].ap_name"),
            (TRACK_FILE, ("revisions", 0, "revision"), f"{TRACK_FILE}.revisions[0].revision"),
            ("named_tracks.json", ("tracks", 0, "ap_name"), "named_tracks.json.tracks[0].ap_name"),
            ("origins.json", ("games", "sample-game", "title"), "origins.json.games.sample-game.title"),
            ("origins.json", (*CITATION, "note"), "origins.json.tracks.sample.evidence[0].note"),
            ("origins.json", (*CITATION, "url"), "origins.json.tracks.sample.evidence[0].url"),
            ("consent.json", ("authors", 0, "name"), "consent.json.authors[0].name"),
            ("consent.json", (*TRACK_LISTING, "evidence"), "consent.json.tracks[0].client_listing.evidence"),
        ]
        for file, path, diagnostic in fields:
            for bad in ("x\x00y", "x\x1fy", "x\x7fy", "x\x9fy", "x\u2028y", "x\u2029y",
                        " leading", "trailing ", "trailing\n", "\ud800", "x" * 4097):
                with self.subTest(file=file, path=path, value=bad[:20]):
                    documents = fixture()
                    mutate(documents, file, path, bad)
                    write_fixture(self.root, documents)
                    self.assert_invalid(diagnostic)

    def test_strict_consent_dates(self):
        for value in ("2024-02-29\n", "2024-02-29\x9f", "2025-02-29", "2024-13-01",
                      "0000-02-29", "２０２４-０２-２９", "2024-2-29", "20240229"):
            with self.subTest(date=value):
                documents = fixture()
                mutate(documents, "consent.json", (*AUTHOR_LISTING, "on"), value)
                write_fixture(self.root, documents)
                self.assert_invalid("consent.json.authors[0].client_listing")

    def test_malformed_data_keeps_checking_other_records(self):
        documents = fixture()
        documents["registry.json"]["tracks"][0]["revisions"] = [None]
        documents["consent.json"]["authors"][0]["name"] = "x\x9fy"
        documents["origins.json"]["games"]["sample-game"]["title"] = "title\n"
        write_fixture(self.root, documents)
        for expected in ("registry.json.tracks[0].revisions[0]", "consent.json.authors[0].name",
                         "origins.json.games.sample-game.title"):
            self.assert_invalid(expected)

    def test_invalid_or_deep_json_in_previous_snapshot(self):
        path = self.previous / "registry.json"
        for bad in ("{", "NaN", "[" * 160 + "0" + "]" * 160, "[" * 1500 + "0" + "]" * 1500):
            with self.subTest(data=bad[:20]):
                path.write_text(bad, encoding="utf-8")
                self.assert_invalid("previous registry.json")

    def test_freeze_still_checks_verified_files(self):
        documents = fixture()
        mutate(documents, "registry.json", (*REVISION, "files", "lev", "size"), 512)
        write_fixture(self.root, documents)
        self.assert_invalid("frozen: sample verified revision 1.0 changed")

    def test_freeze_allows_corrections_to_unfrozen_fields(self):
        documents = fixture()
        mutate(documents, "registry.json", ("tracks", 0, "display_title"), "Old title ")
        mutate(documents, "registry.json", (*REVISION, "modes"), DELETE)
        write_fixture(self.previous, documents)
        self.assertEqual(run(self.root, self.previous), (0, "registry check: ok (0 problems)\n"))

    def test_freeze_allows_corrections_to_old_unverified_revisions(self):
        for old_state in (None, [], DELETE):
            with self.subTest(old_state=old_state):
                current = fixture()
                pending = {"revision": "2.0", "hash_state": "pending", "content_id": None,
                           "modes": [], "files": {}}
                current["registry.json"]["tracks"][0]["revisions"].append(pending)
                current[TRACK_FILE]["revisions"].append(pending)
                previous = copy.deepcopy(current)
                mutate(previous, "registry.json", ("tracks", 0, "revisions", 1, "hash_state"), old_state)
                write_fixture(self.root, current)
                write_fixture(self.previous, previous)
                self.assertEqual(run(self.root, self.previous), (0, "registry check: ok (0 problems)\n"))

    def test_verified_hashes_must_be_present(self):
        documents = fixture()
        for rev in (resolve(documents["registry.json"], REVISION), documents[TRACK_FILE]["revisions"][0]):
            rev.update(content_id=None, files={})
        documents["named_tracks.json"]["tracks"][0]["revisions"] = []
        write_fixture(self.root, documents)
        status, output = run(self.root)
        self.assertEqual(status, 1, output)
        self.assertIn("verified revisions need a content_id and file hashes", output)

    def test_per_track_identity_matches_registry(self):
        for path, value, diagnostic in (
            (("track_key",), "other", "track_key must agree with the file name"),
            (("revisions", 0, "content_id"), B, "verified revisions must agree with registry.json"),
        ):
            with self.subTest(path=path):
                documents = fixture()
                mutate(documents, TRACK_FILE, path, value)
                write_fixture(self.root, documents)
                self.assert_invalid(f"{TRACK_FILE}: {diagnostic}")

    def test_per_track_summary_matches_registry(self):
        for path, value in (
            (("display_title",), "Different title"),
            (("revisions", 0, "modes"), ["race"]),
            (("review",), {"value": True}),
        ):
            with self.subTest(path=path):
                docs = fixture()
                mutate(docs, TRACK_FILE, path, value)
                write_fixture(self.root, docs)
                self.assert_invalid(f"{TRACK_FILE}: entry must match registry.json")

    def test_descriptor_schema_and_pins(self):
        for key, value, diagnostic in (
            ("schema_version", True, ".schema_version: expected int"),
            ("content_id", B, ": content_id must agree with the revision"),
            ("files", {"lev": {"sha256": A}}, ": files must agree with the revision"),
            ("relic_targets", {}, ".relic_targets.schema_version: missing"),
        ):
            with self.subTest(key=key):
                docs = fixture()
                add_descriptor(docs)[key] = value
                write_fixture(self.root, docs)
                self.assert_invalid(f"{TRACK_FILE}.revisions[0].descriptor{diagnostic}")

    def test_manager_descriptor_keeps_pre_verification_metadata(self):
        docs = fixture()
        docs[TRACK_FILE]["revisions"][0]["descriptor"] = {
            "revision": " Submitted label ", "content_id": B, "title": "Manager export",
            "files": {"lev": {"sha256": A, "size": None}, "vrm": {"sha256": B}},
            "relic_targets": {
                "schema_version": 1, "laps": 3, "ticks_per_second": 960,
                "lev_sha256": A, "vrm_sha256": B, "platinum": 105, "gold": 120, "sapphire": 136,
            },
        }
        write_fixture(self.root, docs)
        self.assertEqual(run(self.root, self.previous)[0], 0)

    def test_descriptor_schema_matches_revision(self):
        for embedded, declared in ((2, 1), (None, 1), (1, None)):
            with self.subTest(embedded=embedded, declared=declared):
                docs = fixture()
                add_descriptor(docs)["schema_version"] = embedded
                docs[TRACK_FILE]["revisions"][0]["descriptor_schema"] = declared
                resolve(docs["registry.json"], REVISION)["descriptor_schema"] = declared
                write_fixture(self.root, docs)
                self.assert_invalid(f"{TRACK_FILE}.revisions[0].descriptor: schema_version must agree")

    def test_xdelta_requires_verified_geometry(self):
        for field, value in (("hash_state", "claimed"), ("files", {"lev": {"sha256": B, "size": 256}})):
            with self.subTest(field=field):
                docs = fixture()
                descriptor = add_descriptor(docs)
                for rev in (docs[TRACK_FILE]["revisions"][0], resolve(docs["registry.json"], REVISION)):
                    rev[field] = value
                if field == "files":
                    descriptor[field] = value
                write_fixture(self.root, docs)
                self.assert_invalid(f"{TRACK_FILE}.revisions[0].descriptor: xdelta requires")

    def test_verified_descriptor_can_be_added_but_then_freezes(self):
        docs = fixture()
        descriptor = add_descriptor(docs)
        previous = copy.deepcopy(docs)
        del previous[TRACK_FILE]["revisions"][0]["descriptor"]
        write_fixture(self.previous, previous)
        write_fixture(self.root, docs)
        self.assertEqual(run(self.root, self.previous)[0], 0)
        write_fixture(self.previous, docs)
        descriptor["pack"]["title"] = "Different pack"
        write_fixture(self.root, docs)
        self.assert_invalid(f"frozen: {TRACK_FILE} verified revision 1.0 descriptor changed")
        docs[TRACK_FILE]["revisions"][0]["descriptor"] = None
        write_fixture(self.root, docs)
        self.assert_invalid(f"frozen: {TRACK_FILE} verified revision 1.0 descriptor changed")

    def test_relic_targets_must_match_revision_files(self):
        docs = fixture()
        for rev in (docs[TRACK_FILE]["revisions"][0], resolve(docs["registry.json"], REVISION)):
            rev["files"]["vrm"] = {"sha256": A, "size": 256}
        add_descriptor(docs)["relic_targets"] = {
            "schema_version": 1, "laps": 3, "ticks_per_second": 960,
            "lev_sha256": A, "vrm_sha256": A, "platinum": 105, "gold": 120, "sapphire": 136,
        }
        write_fixture(self.root, docs)
        self.assert_invalid(f"{TRACK_FILE}.revisions[0].descriptor.relic_targets: lev_sha256")

    def test_relic_targets_use_native_bounds(self):
        for field, value in (("ticks_per_second", 1000), ("laps", 128), ("sapphire", 21474837)):
            with self.subTest(field=field):
                docs = fixture()
                for rev in (docs[TRACK_FILE]["revisions"][0], resolve(docs["registry.json"], REVISION)):
                    rev["files"]["vrm"] = {"sha256": A, "size": 256}
                targets = {
                    "schema_version": 1, "laps": 3, "ticks_per_second": 960,
                    "lev_sha256": B, "vrm_sha256": A, "platinum": 105, "gold": 120, "sapphire": 136,
                }
                targets[field] = value
                add_descriptor(docs)["relic_targets"] = targets
                write_fixture(self.root, docs)
                self.assert_invalid(f"{TRACK_FILE}.revisions[0].descriptor.relic_targets: {field}")

    def test_policy_changes_are_separate_from_registry_exports(self):
        with patch("check_change.git") as git:
            git.return_value = b"registry.json\0tracks/sample.json\0"
            verify_change("base", "candidate")
            git.return_value = b"tools/check_registry.py\0"
            verify_change("base", "candidate")
            git.return_value = b"registry.json\0tools/check_registry.py\0"
            with self.assertRaisesRegex(ValueError, "separate pull requests"):
                verify_change("base", "candidate")
            git.return_value = b"sources.json\0"
            verify_change("base", "candidate")
            git.return_value = b"sources.json\0tools/check_registry.py\0"
            with self.assertRaisesRegex(ValueError, "separate pull requests"):
                verify_change("base", "candidate")

    def test_revision_mode_vocabulary(self):
        cases = [
            (["saphi_only"], "modes contains unknown"),
            (["arcade", "arcade"], "modes contains duplicates"),
            ([[]], "modes[0]: expected str"),
        ]
        for modes, message in cases:
            with self.subTest(modes=modes):
                documents = fixture()
                mutate(documents, "registry.json", (*REVISION, "modes"), modes)
                mutate(documents, TRACK_FILE, ("revisions", 0, "modes"), modes)
                write_fixture(self.root, documents)
                self.assert_invalid(message, fragment=True)

    def test_modes_require_verified_lev(self):
        cases = [("hash_state", "pending"), ("files", {"vrm": {"sha256": B}})]
        for field, value in cases:
            with self.subTest(field=field):
                documents = fixture()
                mutate(documents, "registry.json", (*REVISION, field), value)
                mutate(documents, TRACK_FILE, ("revisions", 0, field), value)
                write_fixture(self.root, documents)
                self.assert_invalid("registry.json.tracks[0].revisions[0]: nonempty modes require a verified LEV")

    def test_patch_sources_schema(self):
        source = "https://example.org/patch-release"
        slot = {"bigfile_index": 0, "lev_sha256": A, "vrm_sha256": B}
        patch_record = {"file_name": "Track Pack.xdelta", "patch_sha256": A,
                        "slots": [slot.copy()], "source_url": source}
        documents = fixture()
        documents["sources.json"] = {"schema_version": 1, "patches": [patch_record]}
        without_page = {k: v for k, v in patch_record.items() if k != "source_url"}
        without_page["slots"] = [{**slot, "bigfile_index": 4095}]
        for fields in (patch_record, without_page):
            documents["sources.json"]["patches"] = [fields]
            write_fixture(self.root, documents)
            self.assertEqual(run(self.root, self.previous), (0, "registry check: ok (0 problems)\n"))
        cases = [
            (("schema_version",), 2, "schema_version must be 1"),
            (("patches",), {}, "patches: expected list"),
            (("patches",), [patch_record, patch_record], "duplicate patch_sha256"),
            (("patches", 0, "patch_sha256"), "bad", "patch_sha256: invalid format"),
            (("patches", 0, "file_name"), "../pack.xdelta", "file_name: invalid format"),
            (("patches", 0, "source_url"), None, "source_url: expected str"),
            (("patches", 0, "sources"), b"payload".hex(), "unknown keys"),
            (("patches", 0, "slots"), [], "patch needs at least one slot"),
            (("patches", 0, "slots"), [slot, slot], "duplicate bigfile_index"),
            (("patches", 0, "slots", 0, "bigfile_index"), -1, "bigfile_index must be at least 0"),
            (("patches", 0, "slots", 0, "bigfile_index"), 4096, "bigfile_index must be at most 4095"),
            (("patches", 0, "slots", 0, "bigfile_index"), False, "bigfile_index: expected int"),
            (("patches", 0, "slots", 0, "lev_sha256"), "bad", "lev_sha256: invalid format"),
            (("patches", 0, "slots", 0, "vrm_sha256"), "bad", "vrm_sha256: invalid format"),
            (("patches", 0, "slots", 0, "name"), "Extra field", "unknown keys"),
        ]
        for path, value, message in cases:
            with self.subTest(path=path, value=value):
                invalid = copy.deepcopy(documents)
                invalid["sources.json"]["patches"] = [copy.deepcopy(patch_record)]
                mutate(invalid, "sources.json", path, value)
                write_fixture(self.root, invalid)
                self.assert_invalid(message, fragment=True)
        for url in ("http://example.org/release", "https://localhost/release",
                    "https://discord.com/channels/1/2/3", "https://discord.gg/invite",
                    "https://cdn.discordapp.com/attachments/1/2/pack",
                    "https://example.org/pack%2exdelta?download=true", "https://example.org/pack.zip",
                    "https://example.org/pack.tar.gz",
                    "https://example.org/pack.tar.gz/.",
                    "https://www.projectsaphi.com/tracks/121/download/872",
                    "https://www.projectsaphi.com/tracks/121/%2e/download/872",
                    "https://www.projectsaphi.com/tracks/121//../download/872",
                    "https://github.com/example/patch/releases/download/v1/pack",
                    "https://github.com/example/patch/releases/./download/v1/pack",
                    "https://github.com/example/patch/releases//%2e%2e/download/v1/pack"):
            with self.subTest(url=url):
                invalid = copy.deepcopy(documents)
                invalid["sources.json"]["patches"] = [{**patch_record, "source_url": url}]
                write_fixture(self.root, invalid)
                self.assert_invalid("sources.json.patches[0]: source_url must be a public HTTPS publication page")

    def test_candidate_snapshot_requires_policy_files(self):
        with patch("check_change.git", return_value=b""):
            with self.assertRaisesRegex(ValueError, "required policy files missing:.*registry-policy.yml"):
                snapshot("candidate", self.root)

    def test_consent_evidence_preserves_character_limit(self):
        documents = fixture()
        prefix = "https://example.org/"
        valid = prefix + "é" * (300 - len(prefix))
        mutate(documents, "consent.json", (*TRACK_LISTING, "evidence"), valid)
        write_fixture(self.root, documents)
        self.assertEqual(run(self.root, self.previous), (0, "registry check: ok (0 problems)\n"))
        mutate(documents, "consent.json", (*TRACK_LISTING, "evidence"), valid + "é")
        write_fixture(self.root, documents)
        self.assert_invalid("consent.json.tracks[0].client_listing")

    def test_duplicate_json_members_are_reported(self):
        consent = self.root / "consent.json"
        source = consent.read_text(encoding="utf-8")
        consent.write_text(source.replace('"on":', '"on": null, "on":', 1), encoding="utf-8")
        self.assert_invalid("consent.json: duplicate JSON field 'on'")

    def test_origin_models_require_both_verified_records(self):
        documents = fixture()
        mutate(documents, TRACK_FILE, ("revisions", 0, "modes"), ["race"])
        write_fixture(self.root, documents)
        self.assert_invalid("origins.json.tracks.sample: own_letter_models needs verified CTR Challenge LEV hashes")

    def mode_pair_documents(self, pair=None, relic_modes=("relic_race",)):
        documents = fixture()
        relic = {"revision": "1.0-relic", "hash_state": "verified", "content_id": "c" * 64,
                 "modes": list(relic_modes), "files": {"lev": {"sha256": "d" * 64, "size": 300},
                                                        "vrm": {"sha256": "e" * 64, "size": 400}}}
        pair = pair if pair is not None else {"race": "1.0", "relic": "1.0-relic",
                                              "relic_targets": {"sapphire": 86400, "gold": 67200, "platinum": 62400}}
        for track in (documents["registry.json"]["tracks"][0], documents[TRACK_FILE]):
            track["revisions"][0]["files"]["vrm"] = {"sha256": "f" * 64, "size": 200}
            track["revisions"].append(copy.deepcopy(relic))
            track["mode_pairs"] = [copy.deepcopy(pair)]
        documents["named_tracks.json"]["tracks"][0]["revisions"].append("c" * 64)
        base = fixture()  # the race revision's VRM is part of its frozen pins
        for track in (base["registry.json"]["tracks"][0], base[TRACK_FILE]):
            track["revisions"][0]["files"]["vrm"] = {"sha256": "f" * 64, "size": 200}
        write_fixture(self.previous, base)
        return documents

    def test_mode_pairs_accept_a_race_and_relic_revision(self):
        write_fixture(self.root, self.mode_pair_documents())
        self.assertEqual(run(self.root, self.previous), (0, "registry check: ok (0 problems)\n"))

    def test_reviewed_relic_race_checks_laps_targets_and_source(self):
        targets = {"sapphire": 86400, "gold": 48000, "platinum": 36480}
        record = {"laps": 3, "targets": targets, "approved_by": "dowlle",
                  "xdelta": {"patch_sha256": "a" * 64, "bigfile_index": 17}}
        cases = [
            (record, None),
            ({**record, "laps": 0}, "laps must be at least 1"),
            ({**record, "targets": {**targets, "gold": 90000}}, "targets must be faster"),
            ({**record, "xdelta": {"patch_sha256": A, "bigfile_index": 9}}, "patch slot does not match the file hashes"),
            ({**record, "xdelta": {"patch_sha256": "a" * 64, "bigfile_index": -1}}, "bigfile_index must be at least 0"),
        ]
        for value, error in cases:
            with self.subTest(error=error):
                documents = self.mode_pair_documents()
                documents["sources.json"] = {
                    "schema_version": 1, "patches": [{
                        "file_name": "sample.xdelta", "patch_sha256": A,
                        "slots": [{"bigfile_index": 17, "lev_sha256": "d" * 64, "vrm_sha256": "e" * 64}],
                    }],
                }
                for track in (documents["registry.json"]["tracks"][0], documents[TRACK_FILE]):
                    track["revisions"][1]["relic_race"] = value
                write_fixture(self.root, documents)
                if error is None:
                    self.assertEqual(run(self.root, self.previous), (0, "registry check: ok (0 problems)\n"))
                else:
                    self.assert_invalid(error, fragment=True)

    def test_reviewed_saphi_relic_race_requires_unique_source_and_pins(self):
        cases = {
            "valid": None,
            "conflicting_media": "Saphi download ID 1208 has conflicting file identities",
            "conflicting_pending_media": "Saphi download ID 1208 has conflicting file identities",
            "duplicate_lookup": "duplicate Relic Race source and file pins",
            "too_many_revisions": "a track with relic_race may list at most 64 revisions",
        }
        for case, error in cases.items():
            with self.subTest(case=case):
                documents = self.mode_pair_documents()
                for track in (documents["registry.json"]["tracks"][0], documents[TRACK_FILE]):
                    track["provenance"] = {"saphi": {"track_id": 59}}
                    race, relic = track["revisions"]
                    relic["relic_race"] = {"laps": 3, "approved_by": "dowlle",
                        "targets": {"sapphire": 86400, "gold": 48000, "platinum": 36480}}
                    relic["provenance"] = {"saphi_downloads": [
                        {"kind": "lev", "download_id": 1208}, {"kind": "vrm", "download_id": 1209}]}
                    if case == "conflicting_media":
                        race["provenance"] = {"saphi_downloads": [{"kind": "lev", "download_id": 1208}]}
                    elif case == "conflicting_pending_media":
                        track["revisions"].append({"revision": "pending", "hash_state": "unverified",
                            "content_id": None, "files": {}, "modes": [],
                            "provenance": {"saphi_downloads": [{"kind": "vrm", "download_id": 1208}]}})
                    elif case == "duplicate_lookup":
                        duplicate = copy.deepcopy(relic)
                        duplicate.update(revision="1.0-alias", content_id="1" * 64)
                        track["revisions"].append(duplicate)
                    elif case == "too_many_revisions":
                        for index in range(63):
                            track["revisions"].append({"revision": f"legacy-{index}", "hash_state": "unverified",
                                                       "content_id": None, "files": {}, "modes": []})
                if case == "duplicate_lookup":
                    documents["named_tracks.json"]["tracks"][0]["revisions"].append("1" * 64)
                write_fixture(self.root, documents)
                if error is None:
                    self.assertEqual(run(self.root, self.previous), (0, "registry check: ok (0 problems)\n"))
                else:
                    self.assert_invalid(error, fragment=True)

    def test_mode_pairs_refuse_bad_pairs(self):
        targets = {"sapphire": 86400, "gold": 67200, "platinum": 62400}
        cases = [
            ({"race": "1.0", "relic": "9.9", "relic_targets": targets}, "relic revision '9.9' is not a revision of this track"),
            ({"race": "1.0", "relic": "1.0", "relic_targets": targets}, "race and relic must be different revisions"),
            ({"race": "1.0-relic", "relic": "1.0", "relic_targets": targets}, "race revision '1.0-relic' already has relic_race"),
            ({"race": "1.0", "relic": "1.0-relic"}, "relic_targets: missing"),
            ({"race": "1.0", "relic": "1.0-relic", "relic_targets": {**targets, "gold": 90000}},
             "targets must be faster from sapphire to gold to platinum"),
            ({"race": "1.0", "relic": "1.0-relic", "relic_targets": {**targets, "bronze": 1}}, "unknown keys ['bronze']"),
            ({"race": "1.0", "relic": "1.0-relic", "relic_targets": targets, "laps": 3}, "unknown keys ['laps']"),
            ({"race": "1.0", "relic": "1.0-relic", "relic_targets": {**targets, "platinum": 0}}, "platinum must be at least 1"),
            ({"race": "1.0", "relic": "1.0-relic", "relic_targets": {**targets, "sapphire": 3456001}},
             "sapphire must be at most 3456000"),
            ({"race": "1.0", "relic": "1" * 65, "relic_targets": targets}, "expected 1 to 64 UTF-8 bytes"),
        ]
        for pair, expected in cases:
            with self.subTest(expected=expected):
                write_fixture(self.root, self.mode_pair_documents(pair))
                self.assert_invalid(expected, fragment=True)

    def test_mode_pairs_need_a_relic_mode_and_a_vrm(self):
        write_fixture(self.root, self.mode_pair_documents(relic_modes=("time_trial",)))
        self.assert_invalid("relic revision '1.0-relic' has no relic_race", fragment=True)
        documents = self.mode_pair_documents()
        for track in (documents["registry.json"]["tracks"][0], documents[TRACK_FILE]):
            del track["revisions"][1]["files"]["vrm"]
        write_fixture(self.root, documents)
        self.assert_invalid("relic revision '1.0-relic' needs verified LEV and VRM hashes and sizes", fragment=True)

    def test_mode_pairs_refuse_identical_files_and_oversize_pins(self):
        documents = self.mode_pair_documents()
        for track in (documents["registry.json"]["tracks"][0], documents[TRACK_FILE]):
            track["revisions"][1]["files"] = copy.deepcopy(track["revisions"][0]["files"])
        write_fixture(self.root, documents)
        self.assert_invalid("race and relic revisions pin the same LEV and VRM hashes", fragment=True)
        documents = self.mode_pair_documents()
        for track in (documents["registry.json"]["tracks"][0], documents[TRACK_FILE]):
            track["revisions"][1]["files"] = copy.deepcopy(track["revisions"][0]["files"])
            track["revisions"][1]["files"]["lev"]["size"] += 1
        write_fixture(self.root, documents)
        self.assert_invalid("race and relic revisions pin the same LEV and VRM hashes", fragment=True)
        for kind, size in (("lev", 8 * 1024 * 1024 + 1), ("vrm", 4 * 1024 * 1024 + 1)):
            with self.subTest(kind=kind):
                documents = self.mode_pair_documents()
                for track in (documents["registry.json"]["tracks"][0], documents[TRACK_FILE]):
                    track["revisions"][1]["files"][kind]["size"] = size
                write_fixture(self.root, documents)
                self.assert_invalid("relic revision '1.0-relic' needs verified LEV and VRM hashes and sizes", fragment=True)

    def test_mode_pairs_refuse_reused_files_long_label_prefixes_and_many_revisions(self):
        documents = self.mode_pair_documents()
        for track in (documents["registry.json"]["tracks"][0], documents[TRACK_FILE]):
            twin = copy.deepcopy(track["revisions"][0])
            twin.update(revision="2.0", content_id="9" * 64, modes=["relic_race"])
            third = copy.deepcopy(track["revisions"][1])
            third.update(revision="3.0", content_id="8" * 64, modes=["arcade"])
            track["revisions"] += [twin, third]
            track["mode_pairs"].append({"race": "3.0", "relic": "2.0",
                                        "relic_targets": {"sapphire": 3, "gold": 2, "platinum": 1}})
        write_fixture(self.root, documents)
        self.assert_invalid("files are already in another pair", fragment=True)
        long = "1." + "0" * 62

        def prefix_documents(files):
            documents = self.mode_pair_documents()
            for track in (documents["registry.json"]["tracks"][0], documents[TRACK_FILE]):
                other = copy.deepcopy(track["revisions"][1])
                other.update(revision=long + "x", content_id="7" * 64, modes=[], files=copy.deepcopy(files))
                other["hash_state"] = "unverified"
                track["revisions"][1]["revision"] = long
                track["revisions"].append(other)
                track["mode_pairs"][0]["relic"] = long
            documents["named_tracks.json"]["tracks"][0]["revisions"].append("7" * 64)
            return documents
        # A colliding revision with both pins is indexed by the client: refused.
        write_fixture(self.root, prefix_documents({"lev": {"sha256": "6" * 64, "size": 10},
                                                   "vrm": {"sha256": "5" * 64, "size": 10}}))
        self.assert_invalid("shares its first 64 bytes with another revision", fragment=True)
        # Review round 3, finding 2: without a VRM pin (or with a pin the client
        # cannot read) the client skips it before counting labels, so the pair
        # still resolves there and the checker accepts it.
        for files in ({"lev": {"sha256": "6" * 64, "size": 10}},
                      {"lev": {"sha256": "6" * 64, "size": 10}, "vrm": {"sha256": "5" * 64, "size": 0}}):
            with self.subTest(files=files):
                documents = prefix_documents(files)
                write_fixture(self.root, documents)
                status, output = run(self.root, self.previous)
                self.assertNotIn("shares its first 64 bytes", output)
        documents = self.mode_pair_documents()
        for track in (documents["registry.json"]["tracks"][0], documents[TRACK_FILE]):
            for i in range(63):
                track["revisions"].append({"revision": f"0.{i}", "hash_state": "unverified", "content_id": None,
                                           "modes": [], "files": {}})
        write_fixture(self.root, documents)
        self.assert_invalid("may list at most 64 revisions", fragment=True)

    def test_mode_pairs_use_each_revision_once_and_match_the_summary(self):
        documents = self.mode_pair_documents()
        for track in (documents["registry.json"]["tracks"][0], documents[TRACK_FILE]):
            track["mode_pairs"].append(copy.deepcopy(track["mode_pairs"][0]))
        write_fixture(self.root, documents)
        self.assert_invalid("revision '1.0' is already in another pair", fragment=True)
        documents = self.mode_pair_documents()
        del documents["registry.json"]["tracks"][0]["mode_pairs"]
        write_fixture(self.root, documents)
        self.assert_invalid("entry must match registry.json apart from revision descriptors", fragment=True)
        documents = self.mode_pair_documents()
        for track in (documents["registry.json"]["tracks"][0], documents[TRACK_FILE]):
            track["mode_pairs"] = []
        write_fixture(self.root, documents)
        self.assert_invalid("mode_pairs must list 1 to 8 pairs", fragment=True)

    def test_mode_pair_files_have_one_role_across_tracks(self):
        # Review round 3, finding 1: one track's race files listed as another
        # track's Relic files. The client classifies Relic pairs first across
        # every track, so the first track's race files would be left out.
        documents = self.mode_pair_documents()
        summary = documents["registry.json"]["tracks"][0]
        other = copy.deepcopy(summary)
        other.update(track_key="other", display_title="Other Circuit", block_index=None, ap_name=None,
                     state="approved", shipped_in=None)
        race, relic = copy.deepcopy(other["revisions"][0]), copy.deepcopy(other["revisions"][1])
        race.update(content_id="1" * 64, files={"lev": {"sha256": "2" * 64, "size": 500},
                                                "vrm": {"sha256": "3" * 64, "size": 600}})
        relic.update(content_id="4" * 64, files=copy.deepcopy(summary["revisions"][0]["files"]))
        other["revisions"] = [race, relic]
        documents["registry.json"]["tracks"].append(other)
        documents["tracks/other.json"] = copy.deepcopy(other)
        documents["consent.json"]["tracks"].append({"track_key": "other",
                                                    "client_listing": dict(documents["consent.json"]["tracks"][0]["client_listing"])})
        write_fixture(self.root, documents)
        self.assert_invalid("tracks.other: the relic revision's files are already the race files of mode_pairs in sample",
                            fragment=True)
        # The same second track with files of its own passes the cross-track check.
        relic["files"] = {"lev": {"sha256": "5" * 64, "size": 700}, "vrm": {"sha256": "6" * 64, "size": 800}}
        for track in (other, documents["tracks/other.json"]):
            track["revisions"][1]["files"] = copy.deepcopy(relic["files"])
        write_fixture(self.root, documents)
        status, output = run(self.root, self.previous)
        self.assertNotIn("mode_pairs in sample", output)


if __name__ == "__main__":
    unittest.main()
