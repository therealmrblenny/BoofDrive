"""Runs real rclone against throwaway folders. Never touches a real remote."""
import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path

from boofdrive.engine import DOWN, SYNC, UP, Engine, RcloneError
from boofdrive.store import Store


class EngineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="boofdrive-test-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        os.environ["XDG_CONFIG_HOME"] = str(self.tmp / "config")
        os.environ["XDG_DATA_HOME"] = str(self.tmp / "data")
        self.pc, self.cloud = self.tmp / "pc", self.tmp / "cloud/Docs"
        self.pc.mkdir()
        self.cloud.mkdir(parents=True)
        conf = self.tmp / "rclone.conf"
        conf.write_text(f"[Fake]\ntype = alias\nremote = {self.tmp}/cloud\n")
        self.store = Store()
        self.engine = Engine(self.store, extra=["--config", str(conf)])
        self.pair = self.store.add_pair("Docs", str(self.pc), "Fake:Docs")

    def put(self, root, name, text, age=0):
        f = root / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
        t = time.time() - age
        os.utime(f, (t, t))

    def go(self, action):
        return self.engine.execute(self.engine.plan(self.pair, action))

    def tree(self, root):
        return {str(f.relative_to(root)): f.read_text() for f in root.rglob("*") if f.is_file()}

    def synced(self, n=12):
        for i in range(n):
            self.put(self.pc, f"f{i}.txt", f"file {i}", age=1000)
        self.assertEqual(self.go(SYNC)["status"], "ok")

    def test_check_directions(self):
        self.put(self.pc, "new here.txt", "a")
        self.put(self.cloud, "sub/new there.txt", "b")
        self.put(self.pc, "edited.txt", "newer text")
        self.put(self.cloud, "edited.txt", "older", age=500)
        self.put(self.pc, "touched.txt", "same")
        self.put(self.cloud, "touched.txt", "same", age=500)
        self.put(self.pc, "sneaky.txt", "AAAA")
        self.put(self.cloud, "sneaky.txt", "BBBB", age=500)
        for _ in range(2):  # second pass uses the hash cache
            r = self.engine.check(self.pair)
            self.assertEqual([c.path for c in r["up"]], ["edited.txt", "new here.txt", "sneaky.txt"])
            self.assertEqual([c.path for c in r["down"]], ["sub/new there.txt"])

    def test_arrows_never_delete_or_clobber_newer(self):
        self.put(self.pc, "a.txt", "a")
        self.put(self.cloud, "b.txt", "b")
        self.put(self.pc, "c.txt", "old", age=500)
        self.put(self.cloud, "c.txt", "newer one")
        self.assertEqual(self.go(UP)["done"], {"copied_remote": 1})
        self.assertEqual(self.tree(self.cloud), {"a.txt": "a", "b.txt": "b", "c.txt": "newer one"})
        run = self.go(DOWN)
        self.assertEqual(self.tree(self.pc), self.tree(self.cloud))
        self.assertEqual(run["undo"]["local"]["count"], 1)
        self.engine.undo(run)
        self.assertEqual(self.tree(self.pc)["c.txt"], "old")

    def test_first_sync_merges(self):
        self.put(self.pc, "a.txt", "a")
        self.put(self.cloud, "b.txt", "b")
        plan = self.engine.plan(self.pair, SYNC)
        self.assertTrue(plan.first_sync)
        self.assertEqual((plan.count("copy", "local"), plan.count("copy", "remote")), (1, 1))
        self.assertEqual(self.tree(self.pc), {"a.txt": "a"})  # planning changes nothing
        self.engine.execute(plan)
        self.assertEqual(self.tree(self.pc), {"a.txt": "a", "b.txt": "b"})
        self.assertEqual(self.tree(self.pc), self.tree(self.cloud))

    def test_sync_plan_matches_result_and_undo_restores_both_sides(self):
        self.synced()
        (self.pc / "f0.txt").unlink()
        (self.cloud / "f1.txt").unlink()
        self.put(self.pc, "f2.txt", "edited on pc")
        self.put(self.cloud, "f3.txt", "edited on cloud!")
        self.put(self.cloud, "new.txt", "new")
        plan = self.engine.plan(self.pair, SYNC)
        got = {(c.kind, c.side, c.path) for c in plan.changes}
        self.assertEqual(got, {("delete", "remote", "f0.txt"), ("delete", "local", "f1.txt"),
                               ("replace", "remote", "f2.txt"), ("replace", "local", "f3.txt"),
                               ("copy", "local", "new.txt")})
        run = self.engine.execute(plan)
        self.assertEqual(run["status"], "ok")
        self.assertEqual(run["done"], {"copied_local": 2, "copied_remote": 1,
                                       "deleted_local": 1, "deleted_remote": 1})
        self.assertEqual(self.tree(self.pc), self.tree(self.cloud))
        self.assertEqual(self.engine.undo(run)["status"], "ok")
        self.assertEqual(self.tree(self.cloud)["f0.txt"], "file 0")
        self.assertEqual(self.tree(self.pc)["f1.txt"], "file 1")
        self.assertEqual(self.tree(self.cloud)["f2.txt"], "file 2")
        self.assertEqual(self.tree(self.pc)["f3.txt"], "file 3")
        # The next sync must spread the restored files, not delete them again.
        self.go(SYNC)
        self.assertEqual(self.tree(self.pc), self.tree(self.cloud))
        for i in range(4):
            self.assertEqual(self.tree(self.pc)[f"f{i}.txt"], f"file {i}")

    def test_remembered_cloud_listing(self):
        def quick():
            r = self.engine.check(self.pair, max_age=600)
            return [c.path for c in r["up"]], [c.path for c in r["down"]]
        self.synced()
        self.assertEqual(quick(), ([], []))            # known from the sync itself
        self.put(self.pc, "x.txt", "x")
        self.put(self.cloud, "y.txt", "y")
        self.assertEqual(quick(), (["x.txt"], []))     # PC is live, cloud remembered
        self.assertEqual([c.path for c in self.engine.check(self.pair)["down"]], ["y.txt"])
        self.engine.execute(self.engine.plan(self.pair, UP, 600))
        self.assertEqual(quick(), ([], ["y.txt"]))     # upload carried over
        run = self.engine.execute(self.engine.plan(self.pair, DOWN, 600))
        self.assertEqual(quick(), ([], []))
        self.put(self.pc, "x.txt", "older", age=900)   # stale memory can't clobber newer
        self.put(self.cloud, "f1.txt", "newer on cloud")
        self.put(self.pc, "f1.txt", "edited on pc", age=60)
        self.engine.execute(self.engine.plan(self.pair, UP, 600))
        self.assertEqual(self.tree(self.cloud)["f1.txt"], "newer on cloud")
        self.assertEqual(self.tree(self.cloud)["x.txt"], "x")

    def test_case_clashes(self):
        self.synced()
        self.engine._ignores_case = lambda remote: True
        self.put(self.pc, "cad/tank.stl", "small")
        self.put(self.pc, "cad/tank.STL", "bigger one")
        self.put(self.pc, "fine.txt", "ok")
        r = self.engine.check(self.pair)
        self.assertEqual(r["clashes"], [["cad/tank.STL", "cad/tank.stl"]])
        self.assertEqual([c.path for c in r["up"]], ["fine.txt"])  # clash left alone
        with self.assertRaisesRegex(RcloneError, "tank.STL.*rename"):
            self.engine.plan(self.pair, SYNC)
        (self.pc / "cad/tank.STL").rename(self.pc / "cad/tank big.stl")
        self.assertEqual(self.go(SYNC)["status"], "ok")
        self.assertEqual(self.tree(self.pc), self.tree(self.cloud))
        # Same file spelled differently on each side
        (self.pc / "fine.txt").rename(self.pc / "Fine.txt")
        for forget in (False, True):  # with and without a remembered cloud listing
            if forget:
                self.engine._cloud_file(self.pair).unlink()
            with self.assertRaisesRegex(RcloneError, "“Fine.txt” on this PC is “fine.txt” in"):
                self.engine.plan(self.pair, SYNC)
        self.assertEqual(self.engine._case_clashes(["A/x", "a/y", "b/z"]), [["A", "a"]])

    def test_empty_lookalike_folder_stops_sync(self):
        # rclone would take the books for deleted, and delete them from the cloud
        self.engine._ignores_case = lambda remote: True
        self.put(self.pc, "Books/le Carre/spy.txt", "spy")
        self.synced()
        (self.pc / "Books/Le Carre").mkdir()
        self.put(self.pc, "Books/le Carre/new.txt", "new")
        r = self.engine.check(self.pair)
        self.assertEqual(r["clashes"], [["Books/Le Carre", "Books/le Carre"]])
        self.assertEqual([c.path for c in r["up"]], ["Books/le Carre/new.txt"])  # arrows fine
        with self.assertRaisesRegex(RcloneError, "empty folder"):
            self.engine.plan(self.pair, SYNC)
        (self.pc / "Books/Le Carre").rmdir()
        self.assertEqual(self.go(SYNC)["status"], "ok")
        self.assertEqual(self.tree(self.pc), self.tree(self.cloud))

    def test_check_predicts_sync_deletions(self):
        self.put(self.pc, "caf\u00e9 \"q\".txt", "odd name", age=1000)
        self.synced()
        (self.pc / "caf\u00e9 \"q\".txt").unlink()
        (self.cloud / "f1.txt").unlink()
        (self.pc / "f2.txt").unlink()
        self.put(self.cloud, "f2.txt", "changed since, so sync restores it")
        self.put(self.cloud, "new.txt", "never synced")
        want = {("remote", "caf\u00e9 \"q\".txt"), ("local", "f1.txt")}
        found = self.engine.check(self.pair)["deleted"]
        self.assertEqual({(c.side, c.path) for c in found}, want)
        plan = self.engine.plan(self.pair, SYNC)
        self.assertEqual({(c.side, c.path) for c in plan.changes if c.kind == "delete"}, want)

    def test_conflict_keeps_both(self):
        self.synced()
        self.put(self.pc, "f0.txt", "pc version", age=50)
        self.put(self.cloud, "f0.txt", "cloud version!")
        plan = self.engine.plan(self.pair, SYNC)
        self.assertEqual(plan.count("conflict"), 1)
        self.engine.execute(plan)
        files = self.tree(self.pc)
        self.assertEqual(files, self.tree(self.cloud))
        self.assertEqual(files["f0.txt"], "cloud version!")
        self.assertIn("pc version", files.values())

    def test_arrow_then_sync_is_quiet(self):
        self.synced()
        self.put(self.pc, "x.txt", "x")
        self.go(UP)
        plan = self.engine.plan(self.pair, SYNC)
        self.assertEqual(plan.changes, [])

    def test_mass_delete_is_flagged_then_allowed(self):
        self.synced()
        for i in range(6):
            (self.pc / f"f{i}.txt").unlink()
        plan = self.engine.plan(self.pair, SYNC)
        self.assertTrue(plan.big_change)
        self.assertEqual(plan.count("delete", "remote"), 6)
        self.assertEqual(self.engine.execute(plan)["status"], "ok")
        self.assertEqual(len(self.tree(self.cloud)), 6)

    def test_missing_or_empty_folder_stops(self):
        self.synced()
        for f in self.pc.iterdir():
            f.unlink()
        with self.assertRaises(RcloneError):
            self.engine.plan(self.pair, SYNC)
        self.pc.rmdir()
        for action in (UP, DOWN, SYNC):
            with self.assertRaises(RcloneError):
                self.engine.plan(self.pair, action)
        self.assertEqual(len(self.tree(self.cloud)), 12)

    def test_unreachable_remote_is_an_error(self):
        with self.assertRaises(RcloneError):
            self.engine.check({**self.pair, "remote": "Fake:Nope"})

    def test_undo_limits(self):
        for n in range(3):
            self.put(self.pc, "a.txt", "x" * (100 + n), age=100 - n * 10)
            self.go(UP)
            time.sleep(1.1)
        kept = lambda: [r["id"] for r in self.store.runs() if r["undo"]]
        ids = kept()
        self.assertEqual(len(ids), 2)
        self.store.config["undo_max_gb"] = 1 / 1024 ** 3  # one byte
        self.engine.housekeeping()
        self.assertEqual(kept(), ids[:1])  # newest survives the cap
        left = [d.name for d in (self.tmp / "cloud/.boofdrive-undo").iterdir()]
        self.assertEqual(left, ids[:1])
        self.store.config["undo_days"] = self.store.config["history_days"] = -1
        self.engine.housekeeping()
        self.assertEqual(self.store.runs(), [])

    def test_interrupted_runs_are_noticed(self):
        self.put(self.pc, "a.txt", "a")
        run = self.go(UP)
        run["status"] = "running"
        self.store.save_run(run)
        self.assertEqual(len(self.store.mark_interrupted()), 1)
        self.assertEqual(self.store.runs()[0]["status"], "interrupted")

    def test_cancel_then_sync_recovers(self):
        self.synced()
        self.put(self.pc, "big.bin", "x" * 3_000_000)
        plan = self.engine.plan(self.pair, SYNC)
        base = self.engine.base
        self.engine.base = [*base, "--bwlimit", "200k"]
        threading.Timer(1.5, self.engine.cancel).start()
        run = self.engine.execute(plan)
        self.assertEqual(run["status"], "cancelled")
        self.engine.base = base
        self.engine.reset_cancel()
        try:
            self.go(SYNC)
        except RcloneError:  # rclone may ask for a fresh merge instead
            self.go(SYNC)
        self.assertEqual(self.tree(self.pc), self.tree(self.cloud))
        self.assertEqual(len(self.tree(self.pc)), 13)

    def test_start_at_login(self):
        s = self.store
        self.assertFalse(s.starts_at_login())
        s.set_start_at_login(True)
        self.assertTrue(s.starts_at_login())
        self.assertTrue(str(s.autostart_file).startswith(str(self.tmp)))
        with open(s.autostart_file, "a") as f:  # switched off in Mint's own tool
            f.write("X-GNOME-Autostart-enabled=false\n")
        self.assertFalse(s.starts_at_login())
        s.set_start_at_login(True)
        self.assertTrue(s.starts_at_login())
        s.set_start_at_login(False)
        self.assertFalse(s.autostart_file.exists())

    def test_bad_mappings_rejected(self):
        bad = self.store.pair_problem
        self.assertTrue(bad(str(self.pc), "Fake:")[0])
        self.assertTrue(bad(str(self.pc), "Fake:Docs")[0])
        self.assertTrue(bad(str(self.tmp), "Fake:Other")[0])
        self.assertTrue(bad(str(self.pc / "sub"), "Fake:Other")[1])


if __name__ == "__main__":
    unittest.main()
