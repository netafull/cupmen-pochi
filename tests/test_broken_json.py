"""壊れたJSONの扱いと原子的な書き込みのテスト。"""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import helpers
import crawl
import generate_site as g
import jsonio


class TestLoadJson(unittest.TestCase):
    def test_missing_file_returns_default(self):
        with helpers.TempData() as base:
            self.assertEqual(crawl.load_json(base / "nope.json", {"x": 1}), {"x": 1})
            self.assertIsNone(crawl.baseline_for("nissin"))
            self.assertIsNone(crawl.load_product("nissin", "zzz"))

    def test_broken_baseline_stops_with_path(self):
        with helpers.TempData():
            crawl.BASELINE_PATH.write_text('{"nissin": [', encoding="utf-8")
            with self.assertRaises(jsonio.BrokenJSONError) as cm:
                crawl.baseline_for("nissin")
            self.assertIn(str(crawl.BASELINE_PATH), str(cm.exception))
            with self.assertRaises(jsonio.BrokenJSONError):
                crawl.save_baseline("nissin", {"1"})
            # 壊れたファイルを上書きしていない
            self.assertEqual(crawl.BASELINE_PATH.read_text(encoding="utf-8"), '{"nissin": [')

    def test_broken_list_state_stops_ratio_check(self):
        with helpers.TempData():
            crawl.LIST_STATE_PATH.write_text("not json", encoding="utf-8")
            with self.assertRaises(jsonio.BrokenJSONError) as cm:
                crawl.ratio_ok("nissin", 5, "2026-12-05")
            self.assertIn(str(crawl.LIST_STATE_PATH), str(cm.exception))

    def test_empty_file_is_broken(self):
        with helpers.TempData() as base:
            p = base / "empty.json"
            p.write_text("", encoding="utf-8")
            with self.assertRaises(jsonio.BrokenJSONError):
                crawl.load_json(p, {})

    def test_broken_product_json_stops_chain_listing(self):
        with helpers.TempData():
            d = crawl.PRODUCTS / "nissin"
            d.mkdir(parents=True)
            (d / "bad.json").write_text("{", encoding="utf-8")
            with self.assertRaises(jsonio.BrokenJSONError):
                crawl.load_chain_products("nissin")


class TestGenerateStopsOnBrokenProduct(unittest.TestCase):
    def test_load_all_products_raises(self):
        with tempfile.TemporaryDirectory() as t:
            prods = Path(t) / "products"
            (prods / "nissin").mkdir(parents=True)
            (prods / "nissin" / "ok.json").write_text(json.dumps({"product_id": "ok"}), encoding="utf-8")
            (prods / "nissin" / "bad.json").write_text("{broken", encoding="utf-8")
            with mock.patch.object(g, "PRODUCTS", prods):
                with self.assertRaises(jsonio.BrokenJSONError) as cm:
                    g.load_all_products()
            self.assertIn("bad.json", str(cm.exception))

    def test_load_all_products_ok(self):
        with tempfile.TemporaryDirectory() as t:
            prods = Path(t) / "products"
            (prods / "nissin").mkdir(parents=True)
            (prods / "nissin" / "ok.json").write_text(json.dumps({"product_id": "ok"}), encoding="utf-8")
            with mock.patch.object(g, "PRODUCTS", prods):
                self.assertEqual(g.load_all_products(), [{"product_id": "ok"}])


class TestAtomicWrite(unittest.TestCase):
    def test_writes_and_leaves_no_temp(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "sub" / "a.json"
            jsonio.atomic_write_json(p, {"名前": 1}, indent=1)
            self.assertEqual(json.loads(p.read_text(encoding="utf-8")), {"名前": 1})
            self.assertIn("名前", p.read_text(encoding="utf-8"))  # ensure_ascii=False
            self.assertEqual([f.name for f in p.parent.iterdir()], ["a.json"])

    def test_failure_keeps_old_file_and_cleans_temp(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "a.json"
            p.write_text('{"old": true}', encoding="utf-8")
            with mock.patch("jsonio.os.replace", side_effect=OSError("boom")):
                with self.assertRaises(OSError):
                    jsonio.atomic_write_json(p, {"new": True})
            self.assertEqual(json.loads(p.read_text(encoding="utf-8")), {"old": True})
            self.assertEqual([f.name for f in Path(t).iterdir()], ["a.json"])

    def test_serialization_error_keeps_old_file(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "a.json"
            p.write_text('{"old": true}', encoding="utf-8")
            with self.assertRaises(TypeError):
                jsonio.atomic_write_json(p, {"x": object()})
            self.assertEqual(json.loads(p.read_text(encoding="utf-8")), {"old": True})

    def test_replace_is_used_in_same_directory(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "a.json"
            with mock.patch("jsonio.os.replace", wraps=os.replace) as rep:
                crawl.save_json(p, {"a": 1}, sort_keys=True)
            src, dst = rep.call_args[0]
            self.assertEqual(Path(src).parent, p.parent)
            self.assertEqual(Path(dst), p)


if __name__ == "__main__":
    unittest.main()
