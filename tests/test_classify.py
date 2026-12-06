import json
import os
import stat
import sys
import tempfile
import _tmproot  # noqa: F401  -- pins temp fixtures to /tmp, see tests/_tmproot.py
import unittest
from importlib.machinery import SourceFileLoader

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
cl = SourceFileLoader("classify", os.path.join(HERE, "..", "scripts", "classify.py")).load_module()
import maccleaner as mc  # noqa: E402


def mk(path, size=4096):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(b"x" * size)


class Rules(unittest.TestCase):
    def test_build_artifacts_inside_user_data_are_deletable(self):
        r = cl.match_rule(os.path.join(cl.HOME, "Documents", "proj", "node_modules"), [])
        self.assertEqual(r[0], cl.XOA)
        self.assertEqual(cl.match_rule(os.path.join(cl.HOME, "Documents", "proj", "src"), [])[0], cl.GIU)

    def test_containers_descend_and_specific_rules_do_not(self):
        self.assertTrue(cl.match_rule(cl.HOME + "/Documents", [])[3])
        self.assertFalse(cl.match_rule(cl.HOME + "/Library/Caches", [])[3])

    def test_keep_wins_and_system_is_kept(self):
        p = cl.HOME + "/Library/Caches/x"
        self.assertEqual(cl.match_rule(p, [cl.HOME + "/Library/Caches"])[0], cl.GIU)
        self.assertEqual(cl.match_rule("/System/Library", [])[0], cl.GIU)
        self.assertEqual(cl.match_rule("/opt/homebrew/Cellar", [])[0], cl.GIU)

    def test_trash_is_consider_with_permanent_warning(self):
        r = cl.match_rule(cl.HOME + "/.Trash", [])
        self.assertEqual(r[0], cl.CAN)
        self.assertIn("VĨNH VIỄN", r[2])


class Summary(unittest.TestCase):
    META = dict(generated="t", sources=["r.json"], disk=dict(total=100 * 2 ** 30, free=5 * 2 ** 30))

    def row(self, path, size_mb, cls, kind="user-cache", **kw):
        d = dict(path=path, size=size_mb * 2 ** 20, files=None, cls=cls, why="w", effect="e", source="report", id=path[-4:],
                 category=kw.pop("category", "caches"), kind=kind)
        d.update(kw)
        return d

    def test_safe_items_get_specific_reasons(self):
        why, eff = cl.safe_text(dict(path=cl.HOME + "/Library/Caches/Microsoft Edge", kind="user-cache"))
        self.assertEqual(why, "cache trình duyệt")
        self.assertIn("đăng nhập", eff)
        self.assertIn("macOS", cl.safe_text(dict(path=cl.HOME + "/Library/Caches/com.apple.x", kind="user-cache"))[0])
        self.assertNotIn("xếp an toàn", cl.safe_text(dict(path="/x", kind="weird"))[0])

    def test_reclaim_line_totals_and_warns_when_small(self):
        rows = [self.row("/a/aaaa", 2048, cl.XOA), self.row("/a/bbbb", 512, cl.CAN), self.row("/a/cccc", 9000, cl.GIU)]
        line = cl.reclaim_line(rows, self.META)
        self.assertIn("2.0 GB an toàn", line)
        self.assertIn("512.0 MB", line)
        self.assertIn("~7.0 GB", line)
        self.assertIn("Ổ đang 95% đầy", line)  # free 5% < 10% and safe 2% < 5%

    def test_reclaim_ignores_fs_rows_when_report_present(self):
        rows = [self.row("/a/aaaa", 100, cl.XOA), self.row("/a", 5000, cl.XOA, source="fs")]
        self.assertIn("100.0 MB an toàn", cl.reclaim_line(rows, self.META))

    def test_small_rows_group_by_reason(self):
        rows = [self.row(f"/c/app{i}", 1, cl.CAN) for i in range(6)] + [self.row("/c/big", 50, cl.CAN)]
        out = cl.group_rows(rows, 5)
        self.assertEqual(len(out), 2)
        g = [r for r in out if r.get("grouped")][0]
        self.assertEqual(g["grouped"], 6)
        self.assertEqual(g["size"], 6 * 2 ** 20)

    def test_render_has_eaters_and_reclaim(self):
        rows = [self.row("/a/aaaa", 1024, cl.XOA), self.row("/Applications/X.app", 3000, cl.GIU, category="applications", kind="app")]
        meta = dict(self.META, junk_kinds={"ai-model": dict(size=3 * 2 ** 30, cleanable=0)}, space_top=[dict(path="/Users/q/Library", size=2 ** 31)])
        md = cl.render(rows, meta, 5)
        self.assertIn("Giải phóng được", md)
        self.assertIn("Ổ đang bị chiếm bởi", md)
        self.assertIn("junk:ai-model", md)
        self.assertIn("Ứng dụng", md)


class Scan(unittest.TestCase):
    def test_boundary_scan_classifies_tree(self):
        root = tempfile.mkdtemp()
        mk(os.path.join(root, "app", "node_modules", "a.js"), 3 * 2 ** 20)
        mk(os.path.join(root, "app", "src", "main.js"), 2 * 2 ** 20)
        rows, st = cl.scan_fs([root], [], min_mb=1, depth=4)
        by = {os.path.relpath(r["path"], root): r["cls"] for r in rows}
        self.assertEqual(by.get("app/node_modules"), cl.XOA)
        self.assertNotIn("app/node_modules/a.js", by)
        self.assertGreaterEqual(st["bytes"], 5 * 2 ** 20)

    def test_keep_inside_deletable_dir_is_split_out(self):
        root = tempfile.mkdtemp()
        cache = os.path.join(root, "node_modules")
        mk(os.path.join(cache, "keepme", "m.bin"), 3 * 2 ** 20)
        mk(os.path.join(cache, "junk", "j.bin"), 2 * 2 ** 20)
        rows, _ = cl.scan_fs([root], [os.path.join(cache, "keepme")], min_mb=1, depth=6)
        by = {os.path.relpath(r["path"], root): r["cls"] for r in rows}
        self.assertEqual(by.get("node_modules/keepme"), cl.GIU)
        self.assertNotIn("node_modules", by)

    def test_du_skips_firmlinked_volumes(self):
        root = tempfile.mkdtemp()
        mk(os.path.join(root, "a", "f"), 2 ** 20)
        mk(os.path.join(root, "vol", "big"), 8 * 2 ** 20)
        old = cl.SKIP_FS
        cl.SKIP_FS = (os.path.join(root, "vol"),)
        try:
            self.assertLess(cl.du(root)[0], 4 * 2 ** 20)
        finally:
            cl.SKIP_FS = old

    def test_report_mapping(self):
        rep = {"items": [dict(id="1", path="/a", size=1, safety="safe", kind="user-cache", note=""),
                         dict(id="2", path="/b", size=1, safety="review", kind="build-artifact", note=""),
                         dict(id="3", path="/c", size=1, safety="info", kind="app", note="")]}
        f = os.path.join(tempfile.mkdtemp(), "r.json")
        json.dump(rep, open(f, "w"))
        rows, _ = cl.classify_report(f, [])
        self.assertEqual([r["cls"] for r in rows], [cl.XOA, cl.CAN, cl.GIU])
        self.assertIn("build", rows[1]["why"])


class PostScanHook(unittest.TestCase):
    def test_runs_executables_in_order_and_survives_failure(self):
        d = tempfile.mkdtemp()
        for name, body in (("20-b", "echo second $1"), ("10-a", "echo first $1"), ("30-bad", "exit 3"), ("README", "x")):
            p = os.path.join(d, name)
            open(p, "w").write("#!/bin/bash\n" + body + "\n")
            if name != "README":
                os.chmod(p, os.stat(p).st_mode | stat.S_IXUSR)
        out = tempfile.TemporaryFile("w+")
        mc.run_post_scan_hooks("/r.json", out=out, hook_dir=d)
        out.seek(0)
        text = out.read()
        self.assertLess(text.index("first /r.json"), text.index("second /r.json"))
        self.assertIn("30-bad] thoát mã 3", text)


if __name__ == "__main__":
    unittest.main()
