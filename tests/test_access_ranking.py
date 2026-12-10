#!/usr/bin/env python3
"""アクセスランキングの取得・検証・突き合わせ・表示のテスト。ネットワークには一切行かない。"""

import datetime
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import access_ranking as ar  # noqa: E402
import generate_site as gs  # noqa: E402

JST = datetime.timezone(datetime.timedelta(hours=9))
NOW = datetime.datetime(2026, 12, 10, 8, 0, tzinfo=JST)


def payload(paths, site="cupmen", generated_at="2026-12-10T06:00:00+09:00", extra=None):
    items = [{"rank": i, "path": p, **(extra or {})} for i, p in enumerate(paths, 1)]
    return {"version": 1, "site": site, "generated_at": generated_at,
            "period": {"start": "2026-12-03", "end": "2026-12-09"}, "items": items}


def product(n, chain="nissin", name=None):
    return {"chain": chain, "product_id": str(n), "name": name or f"テスト商品{n}",
            "launch_date": "2026-12-01", "price_excl_tax": 200}


class TestValidate(unittest.TestCase):
    def test_ok_and_drops_extra_fields(self):
        r = ar.validate(payload(["/items/nissin-1.html"], extra={"views": 999}), NOW)
        self.assertEqual(r["items"], [{"rank": 1, "path": "/items/nissin-1.html"}])
        self.assertNotIn("views", json.dumps(r))

    def test_other_site_rejected(self):
        self.assertIsNone(ar.validate(payload(["/items/a.html"], site="conbini"), NOW))

    def test_bad_shapes_rejected(self):
        for bad in (None, [], {}, {"version": 2}, {**payload([]), "items": "x"},
                    {**payload([]), "period": {"start": "x", "end": "y"}},
                    {**payload([]), "generated_at": "yesterday"}):
            self.assertIsNone(ar.validate(bad, NOW), bad)

    def test_old_data_rejected(self):
        old = payload(["/items/a.html"], generated_at="2026-11-25T06:00:00+09:00")
        self.assertIsNone(ar.validate(old, NOW))
        fresh = payload(["/items/a.html"], generated_at="2026-11-27T06:00:00+09:00")
        self.assertIsNotNone(ar.validate(fresh, NOW))

    def test_normalizes_paths_dedups_and_caps(self):
        r = ar.validate(payload(["/items/a.html?x=1", "/items/a.html", "/items/b/"] +
                                [f"/items/p{i}.html" for i in range(30)]), NOW)
        self.assertEqual(r["items"][0]["path"], "/items/a.html")
        self.assertEqual(r["items"][1]["path"], "/items/b")
        self.assertEqual(len(r["items"]), 20)
        self.assertEqual(len({i["path"] for i in r["items"]}), 20)


class TestUpdate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "data" / "access_ranking.json"

    def tearDown(self):
        self.tmp.cleanup()

    def cfg(self, url="https://example.invalid/r"):
        return {"ranking_url": url}

    def test_empty_url_does_not_fetch(self):
        def boom(*a, **k):
            raise AssertionError("fetched")
        msg = ar.update(self.cfg(""), self.path, NOW, fetcher=boom)
        self.assertIn("機能オフ", msg)
        self.assertFalse(self.path.exists())

    def test_success_saves(self):
        ar.update(self.cfg(), self.path, NOW, fetcher=lambda u, ua: payload(["/items/nissin-1.html"]))
        self.assertEqual(ar.load_saved(self.path, NOW)["items"][0]["path"], "/items/nissin-1.html")

    def test_failure_keeps_saved_file(self):
        ar.update(self.cfg(), self.path, NOW, fetcher=lambda u, ua: payload(["/items/nissin-1.html"]))
        before = self.path.read_text(encoding="utf-8")

        def fail(u, ua):
            raise OSError("down")
        msg = ar.update(self.cfg(), self.path, NOW, fetcher=fail)
        self.assertIn("失敗", msg)
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)

    def test_wrong_site_not_saved(self):
        ar.update(self.cfg(), self.path, NOW, fetcher=lambda u, ua: payload(["/x"], site="other"))
        self.assertFalse(self.path.exists())

    def test_old_data_not_saved(self):
        old = payload(["/items/a.html"], generated_at="2026-11-01T06:00:00+09:00")
        ar.update(self.cfg(), self.path, NOW, fetcher=lambda u, ua: old)
        self.assertFalse(self.path.exists())

    def test_load_saved_missing_broken_old(self):
        self.assertIsNone(ar.load_saved(self.path, NOW))
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{broken", encoding="utf-8")
        self.assertIsNone(ar.load_saved(self.path, NOW))
        self.path.write_text(json.dumps(payload(["/items/a.html"], generated_at="2026-11-01T06:00:00+09:00")),
                             encoding="utf-8")
        self.assertIsNone(ar.load_saved(self.path, NOW))

    def test_main_never_raises_even_with_bad_config(self):
        # 本物の config.json は ranking_url を持つので、ネットワークに行かないよう
        # config.json の無い一時ディレクトリを ROOT にして、読み込み失敗でも 0 を返すことを確かめる
        saved_root = ar.ROOT
        try:
            ar.ROOT = Path(self.tmp.name)
            self.assertEqual(ar.main(), 0)
        finally:
            ar.ROOT = saved_root

    def test_main_returns_zero_when_update_raises(self):
        saved_update = ar.update

        def boom(*a, **k):
            raise RuntimeError("x")
        ar.update = boom
        try:
            self.assertEqual(ar.main(), 0)
        finally:
            ar.update = saved_update


class TestMatchAndRender(unittest.TestCase):
    def setUp(self):
        self.items = [product(n) for n in range(1, 30)]
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "r.json"

    def tearDown(self):
        gs.set_ranking([])
        self.tmp.cleanup()

    def save(self, paths):
        self.path.write_text(json.dumps(payload(paths)), encoding="utf-8")

    def test_missing_paths_dropped_and_ranks_renumbered(self):
        self.save(["/items/nissin-1.html", "/companies/nissin/", "/items/nissin-999.html", "/items/nissin-2.html", "/"])
        entries, period = gs.build_ranking(self.items, NOW, self.path)
        self.assertEqual([(r, it["product_id"]) for r, it in entries], [(1, "1"), (2, "2")])
        self.assertEqual(period, "12月3日〜12月9日")

    def test_discontinued_items_kept_no_end_filter(self):
        # このサイトは販売終了を追わない。discontinued でも個別ページがあれば順位に残す
        items = [product(1), {**product(2), "discontinued": True}, product(3)]
        self.save(["/items/nissin-1.html", "/items/nissin-2.html", "/items/nissin-3.html"])
        entries, _ = gs.build_ranking(items, NOW, self.path)
        self.assertEqual([(r, it["product_id"]) for r, it in entries], [(1, "1"), (2, "2"), (3, "3")])

    def test_top5_and_page20(self):
        self.save([f"/items/nissin-{n}.html" for n in range(1, 26)])
        entries, period = gs.build_ranking(self.items, NOW, self.path)
        self.assertEqual(len(entries), 20)
        gs.set_ranking(entries, period)
        top = gs.render_ranking_top()
        self.assertEqual(top.count('class="item'), 5)
        self.assertIn("よく見られている商品（直近7日）", top)
        self.assertIn('href="/ranking/"', top)
        page = gs.render_ranking_page()
        self.assertEqual(page.count('class="item'), 20)
        self.assertIn("1位", page)
        self.assertIn("12月3日〜12月9日", page)
        self.assertIn("毎日更新", page)

    def test_no_view_counts_in_output(self):
        self.path.write_text(json.dumps(payload(["/items/nissin-1.html"], extra={"views": 98765, "pv": 4321})),
                             encoding="utf-8")
        entries, period = gs.build_ranking(self.items, NOW, self.path)
        gs.set_ranking(entries, period)
        out = gs.render_ranking_top() + gs.render_ranking_page()
        self.assertNotIn("98765", out)
        self.assertNotIn("4321", out)
        self.assertNotIn("回表示", out)

    def test_empty_ranking_shows_nothing(self):
        gs.set_ranking([])
        self.assertEqual(gs.render_ranking_top(), "")
        shell = gs.page_shell("t", "d", "<p>x</p>", "https://cupmen.netaful.jp/")
        self.assertNotIn("/ranking/", shell)
        self.assertNotIn("/ranking/", gs.generate_sitemap(self.items, []))

    def test_no_saved_file_gives_empty(self):
        entries, period = gs.build_ranking(self.items, NOW, self.path)
        self.assertEqual((entries, period), ([], ""))

    def test_all_paths_missing_gives_empty(self):
        self.save(["/items/nope-1.html", "/companies/nissin/"])
        self.assertEqual(gs.build_ranking(self.items, NOW, self.path), ([], ""))

    def test_footer_and_sitemap_when_enabled(self):
        self.save(["/items/nissin-1.html"])
        entries, period = gs.build_ranking(self.items, NOW, self.path)
        gs.set_ranking(entries, period)
        self.assertIn('href="/ranking/">アクセスランキング</a>',
                      gs.page_shell("t", "d", "<p>x</p>", "https://cupmen.netaful.jp/"))
        self.assertIn("<loc>https://cupmen.netaful.jp/ranking/</loc>", gs.generate_sitemap(self.items, []))

    def test_card_without_rank_unchanged(self):
        self.assertNotIn("rank-no", gs.render_card(self.items[0]))
        self.assertIn('<div class="rank-no">3位</div>', gs.render_card(self.items[0], 3))


if __name__ == "__main__":
    unittest.main()
