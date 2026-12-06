"""Batched Trash moves in clean() and the "grows back after every clean" demotion in scan.
Every test runs in a fake home under /tmp with a fake /usr/bin/trash — never the real home or Trash."""
import json
import os
import shutil
import stat
import sys
import tempfile
import _tmproot  # noqa: F401  -- pins temp fixtures to /tmp, see tests/_tmproot.py
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import maccleaner as mc  # noqa: E402

S = mc.safety

FAKE_TRASH = """#!/bin/sh
# fake /usr/bin/trash: one line per call in calls.log, moves every existing path into ./bin-trash, rc 5 if one is missing
d=$(dirname "$0"); echo "$#" >> "$d/calls.log"; rc=0
for p in "$@"; do
  if [ -e "$p" ] || [ -L "$p" ]; then mv "$p" "$d/bin-trash/$(basename "$p").$$.$RANDOM"; else rc=5; fi
done
exit $rc
"""


class Batch(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="mc-batch-", dir="/tmp")
        self.bin = os.path.join(self.home, "bin")
        os.makedirs(os.path.join(self.bin, "bin-trash"))
        tb = os.path.join(self.bin, "trash")
        with open(tb, "w") as f:
            f.write(FAKE_TRASH)
        os.chmod(tb, os.stat(tb).st_mode | stat.S_IEXEC)
        self.old = S.HOME, S.ALLOWED_ROOTS, S.DATA, S.TRASH_BIN
        S.HOME, S.ALLOWED_ROOTS, S.DATA, S.TRASH_BIN = self.home, [self.home], os.path.join(self.home, "data"), tb
        self.patches = [mock.patch.object(S, "running_bundle_ids", return_value=set()),
                        mock.patch.object(S, "running_names", return_value=set())]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        S.HOME, S.ALLOWED_ROOTS, S.DATA, S.TRASH_BIN = self.old
        shutil.rmtree(self.home, ignore_errors=True)

    def mk(self, rel):
        p = os.path.join(self.home, "Library", "Caches", rel)
        os.makedirs(p, exist_ok=True)
        with open(os.path.join(p, "f"), "w") as f:
            f.write("x")
        return S.item("caches", "user-cache", rel, p, safety="safe", action="trash", size=10)

    def calls(self):
        try:
            return [int(x) for x in open(os.path.join(self.bin, "calls.log")).read().split()]
        except FileNotFoundError:
            return []

    def test_many_items_go_in_one_trash_call_and_each_is_logged(self):
        items = [self.mk(f"com.example.c{i}") for i in range(5)]
        res = S.clean({}, items, yes=True, log=lambda *_: None)
        self.assertEqual(self.calls(), [5])
        self.assertEqual([r["status"] for r in res["results"]], ["ok"] * 5)
        self.assertEqual([r["path"] for r in res["results"]], [i["path"] for i in items])
        self.assertEqual(res["freed"], 50)
        self.assertFalse(any(os.path.exists(i["path"]) for i in items))
        lines = open(res["log"]).read().splitlines()
        self.assertEqual([json.loads(x)["status"] for x in lines], ["ok"] * 5)

    def test_batches_are_bounded(self):
        items = [self.mk(f"com.example.c{i}") for i in range(7)]
        with mock.patch.object(S, "TRASH_BATCH", 3):
            res = S.clean({}, items, yes=True, log=lambda *_: None)
        self.assertEqual(self.calls(), [3, 3, 1])
        self.assertEqual(len(open(res["log"]).read().splitlines()), 7)

    def test_a_path_the_batch_could_not_move_keeps_its_own_error(self):
        items = [self.mk(f"com.example.c{i}") for i in range(3)]
        stuck = items[1]["path"]
        retried = []

        def retry(p):
            retried.append(p)
            return "permission denied"

        with mock.patch.object(S, "subprocess") as sp, mock.patch.object(S, "to_trash", side_effect=retry):
            sp.run.side_effect = lambda argv, **kw: [shutil.rmtree(p) for p in argv[1:] if p != stuck]  # rc ignored
            res = S.clean({}, items, yes=True, log=lambda *_: None)
        self.assertEqual(sp.run.call_count, 1)
        self.assertEqual(retried, [stuck])
        self.assertEqual([r["status"] for r in res["results"]], ["ok", "error", "ok"])
        self.assertEqual(res["results"][1]["reason"], "permission denied")
        self.assertEqual(res["freed"], 20)

    def test_child_of_an_item_trashed_in_the_same_run_is_skipped_not_counted(self):
        parent = self.mk("com.example.parent")
        child = S.item("caches", "user-cache", "child", os.path.join(parent["path"], "sub"), safety="safe", action="trash", size=4)
        os.makedirs(child["path"])
        res = S.clean({}, [parent, child], yes=True, log=lambda *_: None)
        self.assertEqual([r["status"] for r in res["results"]], ["ok", "skip"])
        self.assertEqual(res["freed"], 10)
        self.assertEqual(self.calls(), [1])  # only the parent goes to the Trash

    def test_without_the_trash_binary_each_item_is_moved_alone(self):
        S.TRASH_BIN = os.path.join(self.home, "no-trash-bin")
        os.makedirs(os.path.join(self.home, ".Trash"))
        items = [self.mk(f"com.example.c{i}") for i in range(3)]
        res = S.clean({}, items, yes=True, log=lambda *_: None)
        self.assertEqual([r["status"] for r in res["results"]], ["ok"] * 3)
        self.assertEqual(len(os.listdir(os.path.join(self.home, ".Trash"))), 3)

    def test_preview_touches_nothing(self):
        items = [self.mk(f"com.example.c{i}") for i in range(3)]
        res = S.clean({}, items, yes=False, log=lambda *_: None)
        self.assertEqual([r["status"] for r in res["results"]], ["dry-run"] * 3)
        self.assertEqual(self.calls(), [])
        self.assertTrue(all(os.path.exists(i["path"]) for i in items))


class FeatureBatch(unittest.TestCase):
    """featclean.clean (feature items, e.g. junk:<kind>) batches its plain Trash moves the same way."""
    setUp, tearDown, calls = Batch.setUp, Batch.tearDown, Batch.calls

    def fe(self, path, kind="app-cache", size=10):
        os.makedirs(path, exist_ok=True)
        with open(os.path.join(path, "f"), "w") as f:
            f.write("x")
        return mc.registry.entry("junk", path, safety="safe", delete_mode="trash", kind=kind, size=size)

    def caches(self, n):
        return [self.fe(os.path.join(self.home, "Library", "Caches", f"com.example.f{i}")) for i in range(n)]

    def run_clean(self, entries, **kw):
        return mc.featclean.clean(entries, yes=True, log=lambda *_: None, running=set(),
                                  log_path=os.path.join(self.home, "data", "clean.jsonl"), **kw)

    def test_feature_items_go_in_one_trash_call_and_each_is_logged(self):
        entries = self.caches(5)
        res = self.run_clean(entries)
        self.assertEqual(self.calls(), [5])
        self.assertEqual([r["status"] for r in res["results"]], ["ok"] * 5)
        self.assertEqual([r["path"] for r in res["results"]], [e["path"] for e in entries])
        self.assertEqual(res["freed"], 50)
        self.assertFalse(any(os.path.exists(e["path"]) for e in entries))
        self.assertEqual(len(open(res["log"]).read().splitlines()), 5)

    def test_feature_batches_are_bounded(self):
        with mock.patch.object(S, "TRASH_BATCH", 2):
            res = self.run_clean(self.caches(5))
        self.assertEqual(self.calls(), [2, 2, 1])
        self.assertEqual(len(open(res["log"]).read().splitlines()), 5)

    def test_launch_agent_and_permanent_items_are_not_batched(self):
        entries = self.caches(2)
        agent = os.path.join(self.home, "Library", "LaunchAgents", "com.example.agent.plist")
        os.makedirs(os.path.dirname(agent))
        open(agent, "w").close()
        entries.insert(1, mc.registry.entry("junk", agent, safety="review", delete_mode="trash", kind="agent-leftover", size=1))
        perm = self.fe(os.path.join(self.home, "Library", "Caches", "com.example.perm"))
        entries.append(dict(perm, safety="review", delete_mode="permanent"))
        with mock.patch.object(S, "run_action", return_value=None) as ra:  # no real launchctl bootout
            res = self.run_clean(entries, force=True, permanent=True)
        self.assertEqual([c.args[0]["path"] for c in ra.call_args_list], [agent])
        self.assertEqual(self.calls(), [2])  # only the two plain caches
        self.assertEqual([r["status"] for r in res["results"]], ["ok"] * 4)
        self.assertFalse(os.path.exists(perm["path"]))  # removed for good, not via the Trash binary

    def test_feature_child_of_an_item_trashed_in_the_same_run_is_skipped_not_counted(self):
        parent = self.caches(1)[0]
        child = self.fe(os.path.join(parent["path"], "sub"), size=4)
        res = self.run_clean([parent, child])
        self.assertEqual([r["status"] for r in res["results"]], ["ok", "skip"])
        self.assertEqual(res["freed"], 10)
        self.assertEqual(self.calls(), [1])

    def test_feature_preview_touches_nothing(self):
        entries = self.caches(3)
        res = mc.featclean.clean(entries, yes=False, log=lambda *_: None, running=set())
        self.assertEqual([r["status"] for r in res["results"]], ["dry-run"] * 3)
        self.assertEqual(self.calls(), [])
        self.assertTrue(all(os.path.exists(e["path"]) for e in entries))

class Regrow(unittest.TestCase):
    GB = 1 << 30

    def setUp(self):
        self.logs = tempfile.mkdtemp(prefix="mc-regrow-", dir="/tmp")
        self.now = time.time()

    def tearDown(self):
        shutil.rmtree(self.logs, ignore_errors=True)

    def log(self, days_ago, path, size, status="ok"):
        name = "clean-" + time.strftime("%Y%m%d-%H%M%S", time.localtime(self.now - days_ago * 86400)) + ".jsonl"
        with open(os.path.join(self.logs, name), "a") as f:
            f.write(json.dumps(dict(id="x", path=path, size=size, status=status, reason="", mode="trash")) + "\n")

    def cache(self, path, size, safety="safe"):
        return dict(category="caches", kind="container-cache", path=path, size=size, safety=safety, note="")

    def test_cache_cleaned_twice_and_back_is_demoted_with_the_reason(self):
        p = "/h/Library/Containers/com.example.media/Data/Library/Caches"
        self.log(5, p, 7 * self.GB)
        self.log(2, p, 6 * self.GB)
        it = self.cache(p, 5 * self.GB)
        mc.mark_regrowing([it], mc.regrow_history(self.logs, now=self.now))
        self.assertEqual(it["safety"], "review")
        self.assertEqual(it["regrows"], 2)
        self.assertIn("mọc lại sau mỗi lần dọn (2 lần", it["note"])

    def test_not_demoted_once_small_old_failed_or_not_back(self):
        p = "/h/Library/Caches/com.example.a"
        cases = {
            "cleaned once": [(3, 2 * self.GB, "ok")],
            "below 100 MB each time": [(3, 50 << 20, "ok"), (1, 50 << 20, "ok")],
            "older than the window": [(20, 2 * self.GB, "ok"), (16, 2 * self.GB, "ok")],
            "skipped, not cleaned": [(3, 2 * self.GB, "skip"), (1, 2 * self.GB, "skip")],
        }
        for name, rows in cases.items():
            with self.subTest(name):
                shutil.rmtree(self.logs)
                os.makedirs(self.logs)
                for d, size, st in rows:
                    self.log(d, p, size, st)
                it = self.cache(p, 2 * self.GB)
                mc.mark_regrowing([it], mc.regrow_history(self.logs, now=self.now))
                self.assertEqual(it["safety"], "safe")
        self.log(4, p, 4 * self.GB)
        self.log(1, p, 4 * self.GB)
        small = self.cache(p, 1 * self.GB)  # under half the last clean: not grown back yet
        mc.mark_regrowing([small], mc.regrow_history(self.logs, now=self.now))
        self.assertEqual(small["safety"], "safe")

    def test_only_safe_caches_are_touched(self):
        p = "/h/Library/Caches/com.example.b"
        self.log(3, p, 2 * self.GB)
        self.log(1, p, 2 * self.GB)
        hist = mc.regrow_history(self.logs, now=self.now)
        info = self.cache(p, 2 * self.GB, safety="info")
        other = dict(self.cache(p, 2 * self.GB), category="junk")
        mc.mark_regrowing([info, other], hist)
        self.assertEqual((info["safety"], other["safety"]), ("info", "safe"))

    def test_bad_log_names_and_lines_are_ignored(self):
        with open(os.path.join(self.logs, "clean-notadate.jsonl"), "w") as f:
            f.write("{}\n")
        self.log(1, "/h/x", 2 * self.GB)
        with open(next(os.path.join(self.logs, n) for n in os.listdir(self.logs) if n != "clean-notadate.jsonl"), "a") as f:
            f.write("not json\n[1]\n")
        self.assertEqual(list(mc.regrow_history(self.logs, now=self.now)), ["/h/x"])


if __name__ == "__main__":
    unittest.main()
