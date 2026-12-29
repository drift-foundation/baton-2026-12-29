"""Job 0I7: the optional host /tmp TTL cleaner, `v12/utils/tmp-ttl-clean.sh`.

Run with `/bin/sh` on a temporary root (its optional first operand) instead of /tmp:
no Docker, engine, network or serial resource. An entry's idle time is set by
moving its mtimes into the past; `find -mmin` reads nothing else.
"""
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

from tools import release

CLEANER = Path(__file__).resolve().parents[4] / release.UTILS_SOURCE / "tmp-ttl-clean.sh"


def age(place, minutes):
    """`place` and everything under it, last changed `minutes` ago (links themselves, not their targets)."""
    when = time.time() - minutes * 60
    places = [Path(place)]
    if Path(place).is_dir() and not Path(place).is_symlink():
        places += list(Path(place).rglob("*"))
    for one in places:
        os.utime(one, (when, when), follow_symlinks=False)


class TheCleaner(unittest.TestCase):
    def setUp(self):
        held = tempfile.TemporaryDirectory(prefix="v12-ttl-clean-")
        self.addCleanup(held.cleanup)
        self.root = Path(held.name) / "root"
        self.outside = Path(held.name) / "outside"
        self.root.mkdir()
        self.outside.mkdir()

    def bucket(self, name, team="team"):
        place = self.root / team / "ttl" / name
        place.mkdir(parents=True, exist_ok=True)
        return place

    def entry(self, place, minutes, *, folder=False):
        if folder:
            (place / "nested" / "deeper").mkdir(parents=True)
            (place / "nested" / "deeper" / "file").write_text("x")
        else:
            place.write_text("x")
        age(place, minutes)
        return place

    def clean(self):
        done = subprocess.run(["/bin/sh", str(CLEANER), str(self.root)], capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "", ""))

    def tree(self, top):
        return sorted(p.relative_to(top).as_posix() for p in Path(top).rglob("*"))

    def test_the_shipped_cleaner_is_executable(self):
        self.assertTrue(os.access(CLEANER, os.X_OK))

    def test_an_idle_entry_is_deleted_once_its_bucket_time_passed(self):
        quarter = self.bucket("15m")
        idle_file = self.entry(quarter / "idle", 20)
        idle_folder = self.entry(quarter / "idle-folder", 20, folder=True)
        fresh = self.entry(quarter / "fresh", 5)
        hour = self.bucket("1h")
        young = self.entry(hour / "young", 30)
        old = self.entry(hour / "old", 90)
        four = self.bucket("4h")
        within = self.entry(four / "within", 200)
        past = self.entry(four / "past", 250)
        day = self.bucket("1d")
        today = self.entry(day / "today", 1400)
        yesterday = self.entry(day / "yesterday", 1500, folder=True)
        self.clean()
        for gone in (idle_file, idle_folder, old, past, yesterday):
            self.assertFalse(os.path.lexists(gone), gone)
        for kept in (fresh, young, within, today):
            self.assertTrue(kept.exists(), kept)
        # The buckets themselves stay.
        for kept in (quarter, hour, four, day):
            self.assertTrue(kept.is_dir(), kept)

    def test_a_recently_changed_nested_file_keeps_its_whole_entry(self):
        quarter = self.bucket("15m")
        entry = self.entry(quarter / "run", 60, folder=True)
        age(entry / "nested" / "deeper" / "file", 2)
        self.clean()
        self.assertEqual(self.tree(entry), ["nested", "nested/deeper", "nested/deeper/file"])

    def test_a_symlinked_bucket_is_skipped_and_its_target_untouched(self):
        (self.root / "team" / "ttl").mkdir(parents=True)
        self.entry(self.outside / "idle", 600)
        (self.root / "team" / "ttl" / "15m").symlink_to(self.outside)
        self.clean()
        self.assertEqual(self.tree(self.outside), ["idle"])
        self.assertTrue((self.root / "team" / "ttl" / "15m").is_symlink())

    def test_a_linked_ttl_or_team_folder_is_skipped_and_its_target_untouched(self):
        (self.outside / "15m").mkdir()
        self.entry(self.outside / "15m" / "old", 600)
        (self.outside / "ttl" / "15m").mkdir(parents=True)
        self.entry(self.outside / "ttl" / "15m" / "old", 600)
        listing = self.tree(self.outside)
        (self.root / "linked-ttl").mkdir()
        (self.root / "linked-ttl" / "ttl").symlink_to(self.outside)          # team/ttl -> outside
        (self.root / "linked-team").symlink_to(self.outside)                 # team -> outside (outside/ttl/15m)
        self.clean()
        self.assertEqual(self.tree(self.outside), listing)

    def test_an_entry_find_cannot_fully_read_is_kept(self):
        quarter = self.bucket("15m")
        entry = self.entry(quarter / "sealed", 60, folder=True)
        os.chmod(entry / "nested", 0)
        self.addCleanup(os.chmod, entry / "nested", 0o755)
        if os.access(entry / "nested", os.R_OK):
            self.fail("this test needs a login that permissions bind (not root)")
        self.clean()
        os.chmod(entry / "nested", 0o755)
        self.assertEqual(self.tree(entry), ["nested", "nested/deeper", "nested/deeper/file"])

    def test_a_symlinked_entry_is_removed_as_a_link_never_its_target(self):
        quarter = self.bucket("15m")
        self.entry(self.outside / "target", 600, folder=True)
        (quarter / "link").symlink_to(self.outside / "target")
        (quarter / "dangling").symlink_to(self.outside / "missing")
        age(quarter / "link", 600)
        age(quarter / "dangling", 600)
        self.clean()
        self.assertEqual(self.tree(quarter), [])
        self.assertEqual(self.tree(self.outside), ["target", "target/nested", "target/nested/deeper",
                                                   "target/nested/deeper/file"])

    def test_entries_outside_the_buckets_are_untouched(self):
        self.bucket("15m")
        ttl = self.root / "team" / "ttl"
        for place in (self.root / "top-file", self.root / "team" / "other", ttl / "loose",
                      ttl / "2h" / "idle", ttl / "15M" / "idle", ttl / "15m.bak" / "idle"):
            place.parent.mkdir(parents=True, exist_ok=True)
            self.entry(place, 6000)
        # A bucket one level too deep or at the root itself is not a bucket either.
        deep = self.root / "team" / "inner" / "ttl" / "15m"
        deep.mkdir(parents=True)
        self.entry(deep / "idle", 6000)
        (self.root / "ttl" / "15m").mkdir(parents=True)
        self.entry(self.root / "ttl" / "15m" / "idle", 6000)
        listing = self.tree(self.root)
        self.clean()
        self.assertEqual(self.tree(self.root), listing)

    def test_dotfiles_are_cleaned_like_any_entry(self):
        quarter = self.bucket("15m")
        self.entry(quarter / ".hidden", 20)
        self.entry(quarter / "..odd", 20)
        self.entry(quarter / ".hidden-folder", 20, folder=True)
        self.entry(quarter / ".fresh", 1)
        self.clean()
        self.assertEqual(self.tree(quarter), [".fresh"])

    def test_it_creates_nothing(self):
        (self.root / "team").mkdir()
        (self.root / "team" / "ttl").mkdir()
        self.bucket("1h", team="other")
        listing = self.tree(self.root)
        self.clean()
        self.assertEqual(self.tree(self.root), listing)
        # An empty root, and a root with no team at all, both stay as they were.
        empty = self.outside / "empty"
        empty.mkdir()
        subprocess.run(["/bin/sh", str(CLEANER), str(empty)], check=True, timeout=60)
        self.assertEqual(self.tree(empty), [])


if __name__ == "__main__":
    unittest.main()
