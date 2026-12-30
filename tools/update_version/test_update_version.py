# Copyright (c) 2026, MariaDB plc.
#
# Tests of the sandbox server series selection, with MariaDB's release API
# answer recorded on 2026-12-29 (trimmed to the fields it reads). No network.
#
#   python3 -m unittest tools/update_version/test_update_version.py

import contextlib
import io
import unittest
from datetime import date
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import update_version  # noqa: E402

MAJOR_RELEASES = [
    {"release_id": "13.3", "release_status": "Preview", "release_support_type": None, "release_eol_date": None},
    {"release_id": "13.2", "release_status": "RC", "release_support_type": "Rolling", "release_eol_date": None},
    {"release_id": "13.1", "release_status": "Stable", "release_support_type": "Rolling", "release_eol_date": None},
    {"release_id": "13.0", "release_status": "Stable", "release_support_type": "Rolling", "release_eol_date": None},
    {"release_id": "12.3", "release_status": "Stable", "release_support_type": "Long Term Support",
     "release_eol_date": "2029-06-12"},
    {"release_id": "12.2", "release_status": "Stable", "release_support_type": "Rolling", "release_eol_date": None},
    {"release_id": "11.8", "release_status": "Stable", "release_support_type": "Long Term Support",
     "release_eol_date": "2028-06-04"},
    {"release_id": "11.4", "release_status": "Stable", "release_support_type": "Long Term Support",
     "release_eol_date": "2029-05-29"},
    {"release_id": "10.11", "release_status": "Stable", "release_support_type": "Long Term Support",
     "release_eol_date": "2028-02-16"},
]


def name(version, maturity=""):
    return {"release_name": f"MariaDB Server {version}" + (f" {maturity}" if maturity else "")}


RELEASES = {
    "13.3": {"13.3.0": name("13.3.0", "Preview")},
    "13.2": {"13.2.0": name("13.2.0", "Preview"), "13.2.1": name("13.2.1", "RC")},
    "13.1": {"13.1.0": name("13.1.0", "Preview"), "13.1.1": name("13.1.1", "RC"), "13.1.2": name("13.1.2")},
    "13.0": {"13.0.2": name("13.0.2")},
    "12.3": {"12.3.3": name("12.3.3"), "12.3.4": name("12.3.4")},
    "12.2": {"12.2.2": name("12.2.2")},
    "11.8": {"11.8.9": name("11.8.9"), "11.8.10": name("11.8.10")},
    "11.4": {"11.4.13": name("11.4.13"), "11.4.14": name("11.4.14")},
    "10.11": {"10.11.16": name("10.11.16")},
}

# MariaDB/server tags: no 13.3.0 and no 13.2.0 tag, as on 2026-12-29.
TAGGED = {(13, 2, 1), (13, 1, 1), (13, 1, 2), (13, 0, 2), (12, 3, 3), (12, 3, 4), (12, 2, 2),
          (11, 8, 9), (11, 8, 10), (11, 4, 13), (11, 4, 14), (10, 11, 16)}


def choose(major_releases=MAJOR_RELEASES, releases=RELEASES, tagged=TAGGED, today=date(2026, 12, 29)):
    return update_version.choose_series(major_releases, lambda series: releases[series], tagged, today)


class ChooseSeries(unittest.TestCase):
    def test_the_series_of_2026_12_29(self):
        self.assertEqual(choose(), [
            {"series": "11.4", "tag": "mariadb-11.4.14", "maturity": None},
            {"series": "11.8", "tag": "mariadb-11.8.10", "maturity": None},
            {"series": "12.3", "tag": "mariadb-12.3.4", "maturity": None},
            {"series": "13.1", "tag": "mariadb-13.1.2", "maturity": None},
            {"series": "13.2", "tag": "mariadb-13.2.1", "maturity": "RC"},
        ])

    def test_an_lts_past_its_end_of_life_drops_out(self):
        series = [item["series"] for item in choose(today=date(2028, 6, 5))]
        self.assertNotIn("11.8", series)
        self.assertIn("11.4", series)

    def test_nothing_older_than_11_4(self):
        self.assertNotIn("10.11", [item["series"] for item in choose()])

    def test_a_preview_with_a_tag_becomes_the_preview_or_rc_series(self):
        tagged = TAGGED | {(13, 3, 0)}
        not_ga = [item for item in choose(tagged=tagged) if item["maturity"]]
        self.assertEqual(not_ga, [{"series": "13.3", "tag": "mariadb-13.3.0", "maturity": "Preview"}])

    def test_a_series_reaching_ga_takes_the_rolling_slot(self):
        major = [dict(r, release_status="Stable") if r["release_id"] == "13.2" else r for r in MAJOR_RELEASES]
        releases = dict(RELEASES, **{"13.2": dict(RELEASES["13.2"], **{"13.2.2": name("13.2.2")})})
        chosen = choose(major_releases=major, releases=releases, tagged=TAGGED | {(13, 2, 2)})
        self.assertIn({"series": "13.2", "tag": "mariadb-13.2.2", "maturity": None}, chosen)
        self.assertNotIn("13.1", [item["series"] for item in chosen])
        self.assertEqual([item for item in chosen if item["maturity"]], [])

    def test_a_ga_series_ignores_its_rc_and_preview_releases(self):
        releases = dict(RELEASES, **{"12.3": dict(RELEASES["12.3"], **{"12.3.5": name("12.3.5", "RC")})})
        chosen = choose(releases=releases, tagged=TAGGED | {(12, 3, 5)})
        self.assertIn({"series": "12.3", "tag": "mariadb-12.3.4", "maturity": None}, chosen)


class IndexSeries(unittest.TestCase):
    def test_keyed_by_major_and_minor(self):
        package = {"os": "linux-x64", "url": "u", "sha256sum": "s"}
        index = {"serverVersions": [
            {"major": 11, "minor": 4, "latestPatch": 14, "patches": [{"14": [package]}]},
            {"major": 11, "minor": 8, "latestPatch": 10, "patches": [{"10": [package]}]},
        ]}
        self.assertEqual(sorted(update_version.index_series(index)), ["11.4", "11.8"])


class CollectServerPackages(unittest.TestCase):
    """What a release publishes: the tags, filed under their series."""

    PACKAGE_NAMES = (
        "mariadb-{v}-macos15-arm-64bit-sandbox.tar.gz",
        "mariadb-{v}-macos15-x86-64bit-sandbox.tar.gz",
        "mariadb-{v}-linux-glibc2.34-arm-64bit-sandbox.tar.gz",
        "mariadb-{v}-linux-glibc2.34-x86-64bit-sandbox.tar.gz",
        "mariadb-{v}-windows-arm-64bit-sandbox.tar.gz",
        "mariadb-{v}-windows-x86-64bit-sandbox.tar.gz",
    )

    def setUp(self):
        saved = {name: getattr(update_version, name)
                 for name in ("select_series", "classify_series", "gh_json", "find_publishable_run",
                              "hash_run_packages")}
        self.addCleanup(lambda: [setattr(update_version, n, f) for n, f in saved.items()])

        def item(series, tag, maturity=None):
            return {"series": series, "tag": tag, "maturity": maturity}

        update_version.select_series = lambda: [item("11.4", "mariadb-11.4.14"), item("11.8", "mariadb-11.8.10")]
        update_version.classify_series = lambda version, indexed: (
            ("unchanged", "in the index") if indexed else ("new", "not in the index yet"))
        update_version.gh_json = lambda *args: []
        update_version.find_publishable_run = lambda tag, runs: {
            "databaseId": 1, "displayTitle": f"Sandbox Server {tag}", "headBranch": "main", "createdAt": "now"}
        update_version.hash_run_packages = lambda run, problems: (
            {pattern.format(v=run["displayTitle"].split("-")[-1]): "0" * 64 for pattern in self.PACKAGE_NAMES},
            "2027-03-29T00:00:00Z",
        )

    def test_a_new_series_is_published_under_its_own_name(self):
        package = {"os": "linux-x64", "sha256sum": "s",
                   "url": "https://github.com/x/y/releases/download/v26.12.2/"
                          "mariadb-11.8.10-linux-glibc2.34-x86-64bit-sandbox.tar.gz"}
        old_index = {"serverVersions": [
            {"major": 11, "minor": 8, "latestPatch": 10,
             "patches": [{"10": [dict(package, os=key) for key in update_version.EXPECTED_PLATFORMS]}]},
        ]}
        with contextlib.redirect_stdout(io.StringIO()):
            index, to_publish, expiry = update_version.collect_server_packages("v26.12.3", old_index, set())
        self.assertEqual(to_publish, {"11.4": "mariadb-11.4.14", "11.8": None})
        self.assertEqual([(v["major"], v["minor"]) for v in index["serverVersions"]], [(11, 4), (11, 8)])
        self.assertEqual(expiry, "2027-03-29T00:00:00Z")

    def test_the_preview_or_rc_series_carries_its_maturity(self):
        update_version.select_series = lambda: [
            {"series": "13.1", "tag": "mariadb-13.1.2", "maturity": None},
            {"series": "13.2", "tag": "mariadb-13.2.1", "maturity": "RC"},
        ]
        with contextlib.redirect_stdout(io.StringIO()):
            index, _to_publish, _expiry = update_version.collect_server_packages("v26.12.3", {}, set())
        self.assertEqual([(v["major"], v["minor"], v.get("maturity")) for v in index["serverVersions"]],
                         [(13, 1, None), (13, 2, "RC")])


if __name__ == "__main__":
    unittest.main()
