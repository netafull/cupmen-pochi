"""定番(2026-12-29から。明星・サンヨー)の記録・掲載の確認・同名ルール・表示の振り分け。
公式のデータは使わず、synth.py の合成フィクスチャ(創作した名前・数値)で確かめる。"""
import json
import unittest
from unittest import mock

import helpers  # noqa: F401
import crawl
import generate_site as g
import synth as s
from helpers import FakeSite, TempData, prod, run_chain
from test_generate_site import item

D1, D2, D3, D4 = "2026-12-29", "2026-12-30", "2026-12-31", "2027-01-01"


def myojo_site(items, details=None):
    site = FakeSite({s.MYOJO_LIST_P1: s.myojo_list(items)})
    for it in items:
        site.set(s.myojo_detail_url(it["id"]), s.myojo_detail(it["id"]))
    return site


def old_cup(pid, name=None, sub="カップ麺", price="252円 (税別)"):
    return s.myojo_item(pid, name or f"明星 定番{pid}", "19900101", sub=sub, price=price)


def regulars(chain):
    return sorted((p for p in crawl.load_chain_products(chain) if crawl.is_regular_record(p)),
                  key=lambda p: int(p["product_id"]))


class TestMyojoCreate(unittest.TestCase):
    def test_cap_and_defer(self):
        with TempData():
            items = [old_cup(100 + i) for i in range(25)] + [s.myojo_item(1, "明星 新カップ", "20261201")]
            site = myojo_site(items)
            _, st = run_chain(crawl.crawl_myojo, site, D1)
            # 新商品1件のぶん上限が減る(20-1=19件)。残り6件は翌日
            self.assertEqual(st["myojo"]["new_products"], 1)
            self.assertEqual(st["myojo"]["regular_created"], 19)
            self.assertEqual(st["myojo"]["regular_deferred"], 6)
            self.assertEqual(site.count("detail?id="), 20)
            _, st = run_chain(crawl.crawl_myojo, myojo_site(items), D2)
            self.assertEqual(st["myojo"]["regular_created"], 6)
            self.assertEqual(len(regulars("myojo")), 25)
            self.assertEqual(st["myojo"]["new_products"], 0)  # 定番は通知の「新規」に数えない

    def test_record_fields(self):
        with TempData():
            run_chain(crawl.crawl_myojo, myojo_site([s.myojo_item(7, "明星 定番カップ", "19861001",
                                                                  renew="20260831")]), D1)
            p = prod("myojo", "7")
            self.assertEqual(p["limited_kind"], "定番")
            self.assertIsNone(p["launch_date"])
            self.assertIsNone(p["launch_month"])
            self.assertEqual(p["origin_launch_date"], "1986-10-01")
            self.assertEqual(p["renew_date"], "2026-08-31")
            self.assertEqual(p["category"], "カップ麺")
            self.assertTrue(p["on_list"])
            self.assertEqual(p["regular_since"], D1)
            self.assertEqual(p["price_history"], [{"date": D1, "price_excl_tax": 252, "price_label": None}])
            self.assertIsNotNone(p["nutrition"])
            for k in ("description", "image", "ingredients"):
                self.assertNotIn(k, p)

    def test_regulars_do_not_trip_burst_guard(self):
        with TempData():
            new = [s.myojo_item(1, "明星 新カップ", "20261201")]
            run_chain(crawl.crawl_myojo, myojo_site(new), D1)   # baseline を作る
            items = new + [old_cup(100 + i) for i in range(40)]
            _, st = run_chain(crawl.crawl_myojo, myojo_site(items), D2)
            self.assertNotIn("suspected_restructure", st["myojo"])
            self.assertEqual(st["myojo"]["regular_created"], 20)

    def test_bag_and_soup_not_regular(self):
        with TempData():
            run_chain(crawl.crawl_myojo, myojo_site([old_cup(1, sub="袋麺"), old_cup(2, sub="スープ")]), D1)
            self.assertEqual(crawl.load_chain_products("myojo"), [])

    def test_record_regular_false_stops_creation(self):
        with TempData(), mock.patch.dict(crawl.CONFIG, {"record_regular": False}):
            _, st = run_chain(crawl.crawl_myojo, myojo_site([old_cup(1)]), D1)
            self.assertEqual(regulars("myojo"), [])
            self.assertEqual(st["myojo"]["regular_disabled"], 1)

    def test_not_a_regular_chain(self):
        with TempData(), mock.patch.dict(crawl.CONFIG, {"regular_chains": ["sanyo"]}):
            run_chain(crawl.crawl_myojo, myojo_site([old_cup(1)]), D1)
            self.assertEqual(regulars("myojo"), [])

    def test_list_failure_does_nothing(self):
        with TempData():
            items = [s.myojo_item(i, f"日清 商品{i}", "20261012") for i in range(1, 6)] + [old_cup(50)]
            run_chain(crawl.crawl_myojo, myojo_site(items), D1)
            self.assertEqual(regulars("myojo"), [])


class TestMyojoTracking(unittest.TestCase):
    def setUp(self):
        self.tmp = TempData()
        self.tmp.__enter__()
        run_chain(crawl.crawl_myojo, myojo_site([old_cup(1), old_cup(2), old_cup(3, sub="焼そば")]), D1)

    def tearDown(self):
        self.tmp.__exit__(None, None, None)

    def test_price_change_is_recorded(self):
        _, st = run_chain(crawl.crawl_myojo, myojo_site([old_cup(1, price="262円 (税別)"), old_cup(2),
                                                         old_cup(3, sub="焼そば")]), D2)
        p = prod("myojo", "1")
        self.assertEqual(p["price_excl_tax"], 262)
        self.assertEqual([h["price_excl_tax"] for h in p["price_history"]], [252, 262])
        self.assertEqual(st["myojo"]["regular_price_changed"], 1)
        self.assertEqual(len(prod("myojo", "2")["price_history"]), 1)   # 変わらなければ足さない

    def test_off_list_after_two_days_not_same_day(self):
        rest = [old_cup(2), old_cup(3, sub="焼そば")]
        run_chain(crawl.crawl_myojo, myojo_site(rest), D2)
        run_chain(crawl.crawl_myojo, myojo_site(rest), D2)   # 同じ日の2回目は数えない
        self.assertTrue(prod("myojo", "1")["on_list"])
        self.assertEqual(prod("myojo", "1")["absent_runs"], 1)
        _, st = run_chain(crawl.crawl_myojo, myojo_site(rest), D3)
        p = prod("myojo", "1")
        self.assertFalse(p["on_list"])
        self.assertEqual(p["off_list_on"], D3)
        self.assertEqual(st["myojo"]["regular_offlist"], 1)
        # また載ったら掲載中に戻す(記録はそのまま)
        run_chain(crawl.crawl_myojo, myojo_site([old_cup(1)] + rest), D4)
        p = prod("myojo", "1")
        self.assertTrue(p["on_list"])
        self.assertNotIn("off_list_on", p)
        self.assertEqual(p["back_on_list_on"], D4)

    def test_whole_category_gone_holds(self):
        only_cup = [old_cup(1), old_cup(2)]
        for day in (D2, D3):
            _, st = run_chain(crawl.crawl_myojo, myojo_site(only_cup), day)
        self.assertEqual(st["myojo"]["regular_guard"], "category_gone")
        self.assertTrue(prod("myojo", "3")["on_list"])
        self.assertEqual(prod("myojo", "3").get("absent_runs"), 0)

    def test_none_of_the_regulars_read_holds(self):
        other = [s.myojo_item(900, "明星 別のカップ", "20261201"), s.myojo_item(901, "明星 別の焼そば", "20261201",
                                                                           sub="焼そば")]
        for day in (D2, D3):
            _, st = run_chain(crawl.crawl_myojo, myojo_site(other), day)
            self.assertEqual(st["myojo"]["regular_guard"], "none_read")
        self.assertTrue(all(p["on_list"] and not p["absent_runs"] for p in regulars("myojo")))

    def test_mass_off_list_is_held(self):
        many = [old_cup(100 + i) for i in range(15)] + [old_cup(3, sub="焼そば")]
        run_chain(crawl.crawl_myojo, myojo_site(many), D2)
        keep = [old_cup(3, sub="焼そば"), old_cup(1)]
        run_chain(crawl.crawl_myojo, myojo_site(keep), D3)
        _, st = run_chain(crawl.crawl_myojo, myojo_site(keep), D4)
        # 101〜114 と 100 の15件が同じ回に2回目の不在になる(2 は前日に1件だけなので掲載終了にした)
        self.assertEqual(st["myojo"]["regular_offlist_held"], 15)
        self.assertTrue(all(p["on_list"] for p in regulars("myojo") if int(p["product_id"]) >= 100))
        self.assertFalse(prod("myojo", "2")["on_list"])


class TestSameNameRule(unittest.TestCase):
    def test_regular_candidate_same_name_while_old_listed_is_held_without_fetch(self):
        with TempData():
            run_chain(crawl.crawl_myojo, myojo_site([s.myojo_item(1, "明星 同じ名前", "20261201")]), D1)
            items = [s.myojo_item(1, "明星 同じ名前", "20261201"), old_cup(2, name="明星 同じ名前")]
            site = myojo_site(items)
            pending, st = run_chain(crawl.crawl_myojo, site, D2)
            self.assertIsNone(prod("myojo", "2"))
            self.assertEqual(st["myojo"]["regular_held"], 1)
            self.assertIn("duplicate_name", pending["myojo"]["2"]["reason"])
            self.assertEqual(site.count("detail?id=2"), 0)

    def test_id_change_of_regular_is_linked_as_renewal(self):
        with TempData():
            run_chain(crawl.crawl_myojo, myojo_site([old_cup(1, name="明星 しょうゆ")]), D1)
            run_chain(crawl.crawl_myojo, myojo_site([old_cup(2, name="明星 しょうゆ")]), D2)
            new, old = prod("myojo", "2"), prod("myojo", "1")
            self.assertTrue(crawl.is_regular_record(new))
            self.assertEqual(new["renewal_of"], "1")
            self.assertEqual(old["renewed_to"], "2")
            self.assertEqual(old["name"], "明星 しょうゆ")   # 旧記録の値は書き換えない

    def test_new_product_with_regular_name_is_recorded_and_linked(self):
        with TempData():
            run_chain(crawl.crawl_myojo, myojo_site([old_cup(1, name="明星 みそ")]), D1)
            items = [old_cup(1, name="明星 みそ"), s.myojo_item(2, "明星 みそ", "20261228")]
            pending, st = run_chain(crawl.crawl_myojo, myojo_site(items), D2)
            self.assertIsNotNone(prod("myojo", "2"))
            self.assertFalse(crawl.is_regular_record(prod("myojo", "2")))
            self.assertEqual(prod("myojo", "2")["renewal_of"], "1")
            self.assertEqual(prod("myojo", "1")["renewed_to"], "2")
            self.assertNotIn("2", pending["myojo"])

    def test_new_vs_new_same_name_still_held(self):
        with TempData():
            run_chain(crawl.crawl_myojo, myojo_site([s.myojo_item(1, "明星 新しい", "20261201")]), D1)
            items = [s.myojo_item(1, "明星 新しい", "20261201"), s.myojo_item(2, "明星 新しい", "20261215")]
            pending, _ = run_chain(crawl.crawl_myojo, myojo_site(items), D2)
            self.assertIsNone(prod("myojo", "2"))
            self.assertIn("duplicate_name", pending["myojo"]["2"]["reason"])


class TestSwitchNewToRegular(unittest.TestCase):
    def test_switch_after_a_year_keeps_launch_date(self):
        with TempData():
            run_chain(crawl.crawl_myojo, myojo_site([s.myojo_item(1, "明星 新カップ", "20261201")]), D1)
            run_chain(crawl.crawl_myojo, myojo_site([s.myojo_item(1, "明星 新カップ", "20261201")]), "2027-11-30")
            self.assertFalse(crawl.is_regular_record(prod("myojo", "1")))
            _, st = run_chain(crawl.crawl_myojo, myojo_site([s.myojo_item(1, "明星 新カップ", "20261201")]),
                              "2027-12-01")
            p = prod("myojo", "1")
            self.assertTrue(crawl.is_regular_record(p))
            self.assertEqual(p["limited_kind_before_regular"], "新商品")
            self.assertEqual(p["launch_date"], "2026-12-01")
            self.assertEqual(st["myojo"]["switched_to_regular"], 1)
            self.assertTrue(g.in_new_lists(p))

    def test_too_many_switches_are_held(self):
        with TempData():
            items = [s.myojo_item(i, f"明星 新{i}", "20261201") for i in range(1, 13)]
            run_chain(crawl.crawl_myojo, myojo_site(items), D1)
            _, st = run_chain(crawl.crawl_myojo, myojo_site(items), "2027-12-05")
            self.assertEqual(st["myojo"]["regular_switch_held"], 12)
            self.assertFalse(any(crawl.is_regular_record(p) for p in crawl.load_chain_products("myojo")))


class TestSanyo(unittest.TestCase):
    def seed(self, skipped):
        crawl.save_json(crawl.SKIPPED_PATH, {"sanyo": skipped})

    def test_old_skipped_cups_become_regular(self):
        with TempData():
            self.seed({"10": {"reason": "before_record_from", "name": "テスト 塩 ５食パック", "date": "2026-11-05"},
                       "11": {"reason": "before_record_from", "name": None, "date": "2026-11-05"},
                       "12": {"reason": "before_record_from", "name": None, "date": "2026-11-05"},
                       "13": {"reason": "not_cup", "name": "テスト 袋", "date": "2026-11-05"}})
            site = FakeSite({
                s.SANYO_SITEMAP: s.sanyo_sitemap(["10", "11", "12", "13"]),
                s.sanyo_url("11"): s.sanyo_detail(name="テスト一番 しょうゆ どんぶり", month="2019年3月"),
                s.sanyo_url("12"): s.sanyo_detail(name="テスト一番 しょうゆ", month="2019年3月",
                                                  packing="1ケース 30食入り（5食パック×6）"),
            })
            _, st = run_chain(crawl.crawl_sanyo, site, D1)
            self.assertEqual(site.count("/products/10/"), 0)   # 名前で袋・パックと分かるものは取りに行かない
            p = prod("sanyo", "11")
            self.assertTrue(crawl.is_regular_record(p))
            self.assertEqual(p["origin_launch_month"], "2019-03")
            self.assertIsNone(p["launch_month"])
            self.assertIsNone(prod("sanyo", "12"))
            skipped = json.loads(crawl.SKIPPED_PATH.read_text(encoding="utf-8"))["sanyo"]
            self.assertNotIn("11", skipped)
            self.assertEqual(skipped["10"]["reason"], "before_record_from")   # 元の理由は残す
            self.assertEqual(skipped["10"]["regular_checked"], "not_cup")
            self.assertEqual(skipped["12"]["regular_checked"], "not_cup")
            self.assertEqual(skipped["12"]["name"], "テスト一番 しょうゆ")
            self.assertNotIn("regular_checked", skipped["13"])
            # 翌日は確認済みの候補を取り直さない
            site2 = FakeSite({s.SANYO_SITEMAP: s.sanyo_sitemap(["10", "11", "12", "13"])})
            run_chain(crawl.crawl_sanyo, site2, D2)
            self.assertEqual(site2.count("/products/1"), 0)   # 詳細は1件も取らない

    def test_topping_without_noodle_weight_is_not_regular(self):
        with TempData():
            self.seed({"20": {"reason": "before_record_from", "name": None, "date": "2026-11-05"}})
            html = s.sanyo_detail(name="テスト一番 のせる麺の具", month="2025年9月").replace("96g（70g）", "120g")
            run_chain(crawl.crawl_sanyo, FakeSite({s.SANYO_SITEMAP: s.sanyo_sitemap(["20"]), s.sanyo_url("20"): html}),
                      D1)
            self.assertIsNone(prod("sanyo", "20"))
            skipped = json.loads(crawl.SKIPPED_PATH.read_text(encoding="utf-8"))["sanyo"]
            self.assertEqual(skipped["20"]["regular_checked"], "no_noodle_weight")

    def test_price_recheck_after_30_days(self):
        with TempData():
            self.seed({"11": {"reason": "before_record_from", "name": None, "date": "2026-11-05"}})
            routes = {s.SANYO_SITEMAP: s.sanyo_sitemap(["11"]),
                      s.sanyo_url("11"): s.sanyo_detail(name="テスト一番 どんぶり", month="2019年3月")}
            run_chain(crawl.crawl_sanyo, FakeSite(routes), D1)
            routes[s.sanyo_url("11")] = s.sanyo_detail(name="テスト一番 どんぶり", month="2019年3月", price="281円")
            site = FakeSite(routes)
            run_chain(crawl.crawl_sanyo, site, "2027-01-10")
            self.assertEqual(site.count("/products/11/"), 0)   # 30日たつまでは取り直さない
            run_chain(crawl.crawl_sanyo, FakeSite(routes), "2027-01-28")
            p = prod("sanyo", "11")
            self.assertEqual([h["price_excl_tax"] for h in p["price_history"]], [271, 281])
            self.assertEqual(p["detail_checked_at"], "2027-01-28")


class TestDisplay(unittest.TestCase):
    def reg(self, **kw):
        base = dict(chain="myojo", product_id="r1", name="明星 定番カップ", launch_date=None, limited_kind="定番",
                    category="カップ麺", origin_launch_date="1986-10-01", regular_since="2026-12-29",
                    on_list=True, list_checked_at="2026-12-29",
                    price_history=[{"date": "2026-12-29", "price_excl_tax": 252, "price_label": None}],
                    first_seen_at="2026-12-29T07:20:00+09:00")
        base.update(kw)
        return item(**base)

    def test_regular_not_in_new_lists_or_archive(self):
        r = self.reg()
        self.assertFalse(g.in_new_lists(r))
        self.assertIsNone(g.start_month(r))
        self.assertTrue(g.in_new_lists(item()))

    def test_company_section(self):
        html = g.render_regular_section([self.reg(), self.reg(product_id="r2", name="明星 焼そば", category="焼そば")])
        self.assertIn("定番（2品）", html)
        self.assertIn("カップ麺（1品）", html)
        self.assertIn("焼そば（1品）", html)
        self.assertEqual(g.render_regular_section([]), "")

    def test_item_page(self):
        r = self.reg(price_history=[{"date": "2026-12-29", "price_excl_tax": 252, "price_label": None},
                                    {"date": "2027-03-01", "price_excl_tax": 262, "price_label": None}],
                     price_excl_tax=262)
        html = g.render_item_page(r, [r])
        body = body_of(html)
        self.assertIn("<span>定番</span>", body)
        self.assertIn("発売日（公式の表記）</th><td>1986年10月1日", body)
        self.assertIn("価格の記録", body)
        self.assertIn("2027年3月1日</th><td>262円（税別）", body)
        self.assertIn("記録を始めた日は発売日ではありません", body)
        self.assertNotIn("生産終了", body)
        self.assertNotIn("卵", body)   # アレルゲンの値は出さない
        self.assertIn("アレルゲンは公式サイトでご確認ください", body)

    def test_off_list_page(self):
        r = self.reg(on_list=False, off_list_on="2027-02-02")
        body = body_of(g.render_item_page(r, [r]))
        self.assertIn("2027年2月2日に掲載終了を確認", body)
        self.assertIn("定番・公式の掲載終了", body)
        self.assertNotIn("生産終了", body)

    def test_renewal_links(self):
        a = self.reg(product_id="r1", renewed_to="n2")
        b = item(chain="myojo", product_id="n2", name="明星 定番カップ", renewal_of="r1", launch_date="2027-03-01")
        self.assertIn('/items/myojo-n2.html', g.render_renewal_links(a, [a, b]))
        self.assertIn("リニューアル前の記録", g.render_renewal_links(b, [a, b]))

    def test_search_and_card(self):
        idx = g.build_search_index([self.reg()])
        self.assertEqual(idx[0]["d"], "定番")
        self.assertIn('<div class="meta">定番</div>', g.render_card(self.reg()))

    def test_company_seo_mentions_regulars_only_when_present(self):
        _, d0 = g.company_seo("明星食品", [item(chain="myojo")])
        _, d1 = g.company_seo("明星食品", [item(chain="myojo")], 3)
        self.assertTrue(d1.startswith(d0))
        self.assertTrue(d1.endswith("定番3品の価格の記録も掲載。"))


def body_of(html: str) -> str:
    return html[html.index("<main>"):html.index("</main>")]


if __name__ == "__main__":
    unittest.main()
