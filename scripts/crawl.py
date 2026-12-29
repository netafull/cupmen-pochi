#!/usr/bin/env python3
"""日清食品・明星食品・サンヨー食品・エースコックのカップ麺の新商品を巡回し、
data/products/{nissin|myojo|sanyo|acecook}/{id}.json に1商品1ファイルで蓄積する。

このサイトの軸は「発売日」。**終了は追わない**(運営者の方針: 終了があれば載せる、なければ開始だけでよい。
メーカーのサイトには終了の表示が無い)。一覧から消えた商品には何もせず、記録はそのまま残す。
例外は日清の詳細ページの「この商品の生産は終了しています」だけ。新規取得時と、30日以上たった記録の
再確認時(1回3件まで)に見つけたら `discontinued: true` を保存する。

・保存するのは事実(商品名・価格(税別)・内容量・発売日・発売地域・JAN・栄養成分・アレルゲン)だけ。
  画像・商品説明文・原材料名は読み取りも保存もしない。
・発売日が config の record_from(2026-08-01)より前の商品は記録しない(明星のリニューアル品=発売日が古く
  renew_date だけ新しいものも、これで除かれる)。
・カップ麺だけを記録する(判定は parsers.py。袋麺・5食パック・カップめし・スープ・菓子は除く)。
  判定で除いた商品はIDを data/skipped.json に覚えて、毎日取り直さない。
・取得失敗は会社単位で隔離し(data/pending.json)、他の会社へ波及させない。
・ブロック(403・チャレンジ)されたらUA偽装などに切り替えず、止まって報告する。
"""

from __future__ import annotations

import datetime
import json
import re
import sys
import time
import urllib.robotparser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import parsers  # noqa: E402
from jsonio import BrokenJSONError, atomic_write_json, load_json_file  # noqa: E402,F401
from fetch import BlockedError, NotFoundError, fetch  # noqa: E402

CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
DATA = ROOT / "data"
PRODUCTS = DATA / "products"
PENDING_PATH = DATA / "pending.json"
BASELINE_PATH = DATA / "baseline_ids.json"
SKIPPED_PATH = DATA / "skipped.json"  # 判定で除いた商品のID(毎日取り直さないため)
RUN_SUMMARY = DATA / "run_summary.json"
LIST_STATE_PATH = DATA / "list_state.json"  # 会社ごとの前回の一覧の件数(急減の検知用)
JST = datetime.timezone(datetime.timedelta(hours=9))

UA = CONFIG.get("user_agent", "CupmenPochi/1.0 (+https://cupmen.netaful.jp/)")
INTERVALS = CONFIG.get("request_interval_seconds", {})
MAX_REQUESTS = CONFIG.get("max_requests_per_run", {})
MIN_INTERVAL = 1.0
RECORD_FROM = CONFIG.get("record_from", "2026-08-01")
RECHECK_DAYS = int(CONFIG.get("recheck_days", 30))
RECHECK_MAX = int(CONFIG.get("recheck_max_per_run", 3))
LIST_DROP_MIN_PREV = CONFIG.get("list_drop_min_prev") or {}
RATIO_MIN = 0.5
RATIO_ACCEPT_DAYS = 3


def now_iso() -> str:
    return datetime.datetime.now(JST).isoformat(timespec="seconds")


def today_jst() -> str:
    return datetime.datetime.now(JST).date().isoformat()


# ---------------------------------------------------------------------------
# 保存まわり
# ---------------------------------------------------------------------------

def load_json(path: Path, default):
    """ファイルが無ければ default。あるのに壊れていれば BrokenJSONError で止める(既定値で続けない)。"""
    return load_json_file(path, default)


def save_json(path: Path, obj, **kw) -> None:
    atomic_write_json(path, obj, indent=1, **kw)


def product_path(chain: str, product_id: str) -> Path:
    return PRODUCTS / chain / f"{product_id}.json"


def save_product(chain: str, product: dict) -> None:
    save_json(product_path(chain, product["product_id"]), product)


def load_product(chain: str, product_id: str) -> dict | None:
    return load_json(product_path(chain, product_id), None)


def load_chain_products(chain: str) -> list[dict]:
    out = []
    d = PRODUCTS / chain
    if d.is_dir():
        for f in sorted(d.glob("*.json")):
            p = load_json(f, None)
            if p:
                out.append(p)
    return out


class RequestLimitReached(RuntimeError):
    """1回の実行あたりのリクエスト上限。残りは翌日以降に回す(失敗ではない)。"""


class Throttle:
    def __init__(self):
        self.last: dict[str, float] = {}

    def wait(self, chain: str) -> None:
        interval = max(INTERVALS.get(chain, 2), MIN_INTERVAL)
        last = self.last.get(chain)
        if last is not None:
            elapsed = time.monotonic() - last
            if elapsed < interval:
                time.sleep(interval - elapsed)
        self.last[chain] = time.monotonic()


class Getter:
    """リクエスト数の上限つきの取得器。テストでは差し替える。素のUA(config の user_agent)で取る。"""

    def __init__(self):
        self.throttle = Throttle()
        self.counts: dict[str, int] = {}

    def __call__(self, chain: str, url: str) -> str:
        limit = MAX_REQUESTS.get(chain)
        if limit is not None and self.counts.get(chain, 0) >= limit:
            raise RequestLimitReached(f"{chain}: 1回の実行あたりのリクエスト上限({limit})に達しました")
        self.throttle.wait(chain)
        self.counts[chain] = self.counts.get(chain, 0) + 1
        return fetch(url, UA)


# ---------------------------------------------------------------------------
# 一覧の急減の検知・歯止め
# ---------------------------------------------------------------------------

def new_stats() -> dict:
    return {"list_requests": 0, "detail_requests": 0, "new_products": 0, "skipped": 0,
            "failed": 0, "blocked": False, "list_ok": False, "seen": 0, "deferred": 0}


def baseline_for(chain: str) -> set[str] | None:
    ids = load_json(BASELINE_PATH, {}).get(chain)
    return set(ids) if ids is not None else None


def save_baseline(chain: str, ids: set[str]) -> None:
    data = load_json(BASELINE_PATH, {})
    data[chain] = sorted(ids)
    save_json(BASELINE_PATH, data)


def ratio_ok(chain: str, n: int, today: str) -> bool:
    """一覧の件数が前回の半分未満に急減したら、3日続くまで新規を記録しない(取得・解析の不具合の疑い)。
    本当に減ったなら、3日目に受け入れて基準を更新する。会社ごとの最小件数(list_drop_min_prev)未満、
    または 0 のときは見ない。"""
    min_prev = int(LIST_DROP_MIN_PREV.get(chain, 10))
    state = load_json(LIST_STATE_PATH, {})
    cur = state.get(chain) or {}
    prev = int(cur.get("count") or 0)
    if min_prev and prev >= min_prev and n < prev * RATIO_MIN:
        low = dict(cur.get("low") or {})
        if low.get("date") != today:
            low = {"date": today, "days": int(low.get("days") or 0) + 1, "count": n}
        state[chain] = {**cur, "low": low}
        if low["days"] < RATIO_ACCEPT_DAYS:
            save_json(LIST_STATE_PATH, state, sort_keys=True)
            print(f"[WARNING] {chain}: 一覧が{n}件(前回{prev}件)に急減。{low['days']}日目なので新規は記録しない",
                  file=sys.stderr)
            return False
    state[chain] = {"count": n, "checked_at": today}
    save_json(LIST_STATE_PATH, state, sort_keys=True)
    return True


# 歯止め: 1回で「新規候補」が極端に多いときは、公式のページ構造・ID体系の変更とみなして記録しない。
# 新規候補 = 一覧にあるが、baseline(初回に見えたID)にも、記録済みにも、除外済みにも無いもの。
# 閾値は max(new_burst_min_by_chain, 一覧の件数×new_burst_ratio) を new_burst_abs_by_chain で頭打ち。
# ただし一覧が小さい会社(日清11件・エースコック10件など)では、下限が一覧件数以上だと「全件が新規」でも
# 候補数が閾値を超えられず歯止めが働かない。そこで下限が一覧の new_burst_small_list_ratio(既定0.7)倍を
# 超えるときは、閾値を「一覧の7割(最低 new_burst_small_list_floor=3件)」にする(一覧の大半が新規なら止まる)。
# 実績(2026-11-05〜12-05)の通常の回は日清・エースコックとも新規1〜3件。
# 初回(baselineがまだ無い)は対象外。保留は翌日以降に候補が閾値以下に戻れば自然に再開する。
# 3日連続で保留なら通知が「要判断」に変わる。
BURST_KEY = "_suspected_restructure"
BURST_ESCALATE_DAYS = 3


def burst_threshold(chain: str, list_size: int) -> int:
    lo = int((CONFIG.get("new_burst_min_by_chain") or {}).get(chain, CONFIG.get("new_burst_min", 10)))
    ratio = float(CONFIG.get("new_burst_ratio", 0.95))
    small = int(list_size * float(CONFIG.get("new_burst_small_list_ratio", 0.7)))
    if small < lo:
        # 小さい一覧: 下限(lo)をそのまま使うと一覧件数以上になり無意味。一覧の7割(最低floor件)にする
        limit = max(int(CONFIG.get("new_burst_small_list_floor", 3)), small)
    else:
        limit = max(lo, int(list_size * ratio))
    cap = (CONFIG.get("new_burst_abs_by_chain") or {}).get(chain)
    return min(limit, int(cap)) if cap else limit


def burst_blocked(chain: str, todo: dict, list_size: int, baseline: set[str] | None, pending: dict,
                  stats: dict, today: str) -> bool:
    """歯止めが働いたら True(この回は新規を記録しない)。"""
    st = stats[chain]
    chain_pending = pending.setdefault(chain, {})
    if baseline is None:
        chain_pending.pop(BURST_KEY, None)
        return False
    candidates = [pid for pid in todo if pid not in baseline]
    limit = burst_threshold(chain, list_size)
    if len(candidates) <= limit:
        chain_pending.pop(BURST_KEY, None)
        return False
    prev = chain_pending.get(BURST_KEY) or {}
    if prev.get("date") == today:
        days = int(prev.get("consecutive_days") or 1)
    else:
        days = int(prev.get("consecutive_days") or 0) + 1
    chain_pending[BURST_KEY] = {
        "reason": "suspected_restructure", "count": len(candidates), "threshold": limit,
        "list_size": list_size, "date": today, "consecutive_days": days,
        "first_date": prev.get("first_date") or today, "sample": sorted(candidates)[:5],
    }
    st["suspected_restructure"] = {"count": len(candidates), "threshold": limit, "consecutive_days": days}
    st["list_ok"] = False
    msg = (f"[WARNING] {chain}: 新規候補が一度に{len(candidates)}件(閾値{limit}件・一覧{list_size}件)。"
           "公式のサイト構造変更の疑い。この回は新規を記録しない")
    if days >= BURST_ESCALATE_DAYS:
        msg += f" [{days}日連続で保留中。運営者の判断が必要]"
    print(msg, file=sys.stderr)
    return True


# ---------------------------------------------------------------------------
# robots.txt
# ---------------------------------------------------------------------------

class Robots:
    """ホストごとに robots.txt を1回だけ取る。404・HTMLを返すサイトは全許可。取得失敗も全許可(警告のみ)。
    403等のブロックは BlockedError。"""

    def __init__(self, getter, chain: str, stats_st: dict):
        self.getter = getter
        self.chain = chain
        self.st = stats_st
        self.parsers: dict[str, urllib.robotparser.RobotFileParser] = {}

    def allowed(self, base: str, path: str) -> bool:
        rp = self.parsers.get(base)
        if rp is None:
            text = None
            try:
                text = self.getter(self.chain, base + "/robots.txt")
                self.st["list_requests"] += 1
            except NotFoundError:
                self.st["list_requests"] += 1
            except (BlockedError, RequestLimitReached):
                raise
            except Exception as e:  # noqa: BLE001
                print(f"[warn] {self.chain} {base}/robots.txt 取得失敗(全許可として続行): {e}", file=sys.stderr)
            if text and re.search(r"<\s*html", text[:500], re.I):
                text = None
            rp = urllib.robotparser.RobotFileParser()
            rp.parse((text or "User-agent: *\nAllow: /").splitlines())
            self.parsers[base] = rp
        return rp.can_fetch(UA, base + path)


# ---------------------------------------------------------------------------
# 共通の巡回の流れ
# ---------------------------------------------------------------------------

class Skip(Exception):
    """判定で記録しない商品(理由つき)。IDを覚えて、毎日取り直さない。"""

    def __init__(self, reason: str, name: str | None = None):
        super().__init__(reason)
        self.reason = reason
        self.name = name


class Run:
    """1社の1回の巡回の状態と、共通の後処理(記録・除外の記憶・歯止め)。"""

    def __init__(self, getter, chain: str, pending: dict, stats: dict, today: str | None):
        self.getter = getter
        self.chain = chain
        self.now = now_iso() if today is None else f"{today}T07:00:00+09:00"
        self.today = today or today_jst()
        self.pending = pending
        self.pending.setdefault(chain, {})
        stats.setdefault(chain, new_stats())
        self.stats = stats
        self.st = stats[chain]

    def get_list(self, url: str) -> str:
        text = self.getter(self.chain, url)
        self.st["list_requests"] += 1
        return text

    def get_detail(self, url: str) -> str:
        text = self.getter(self.chain, url)
        self.st["detail_requests"] += 1
        return text

    def block(self, where: str, e: Exception) -> None:
        self.st["blocked"] = True
        print(f"[blocked] {self.chain} {where}: {e}", file=sys.stderr)

    def fail_detail(self, pid: str, url: str, reason: str) -> None:
        self.st["failed"] += 1
        prev = self.pending[self.chain].get(pid) or {}
        self.pending[self.chain][pid] = {
            "url": url, "reason": reason, "checked_at": self.now,
            "first_failed_at": prev.get("first_failed_at") or self.now,
            "attempts": int(prev.get("attempts") or 0) + 1,
        }

    def new_product(self, pid: str, name: str, **fields) -> dict:
        """記録の骨格。**説明文・画像・原材料名は持たない**。"""
        p = {
            "chain": self.chain, "product_id": pid, "name": name,
            "price_excl_tax": None, "price_label": None,
            "launch_date": None, "launch_month": None,
            "net_amount": None, "net_label": None, "sales_area": None, "ec_only": False, "jan": None,
            "nutrition": None, "nutrition_label": None, "allergens": None,
            "discontinued": False, "official_url": None,
            "first_seen_at": self.now, "detail_checked_at": self.today,
        }
        p.update(fields)
        al = p.get("allergens")
        if isinstance(al, list):
            p["allergens"] = {"contains": al}
        return p

    def process(self, entries: dict[str, dict], raw_count: int, list_ok: bool, decide) -> None:
        """entries({商品ID: 一覧の項目})のうち、記録済み・除外済みでないものを decide(entry)->商品dict で処理する。
        decide は Skip を投げて除外できる。上限に達したら残りは翌日に回す。"""
        chain, st, today = self.chain, self.st, self.today
        st["list_ok"] = bool(list_ok and raw_count > 0)
        st["seen"] = len(entries)
        if st["list_ok"] and not ratio_ok(chain, raw_count, today):
            st["list_ok"] = False
            return
        if not st["list_ok"]:
            return
        baseline = baseline_for(chain)
        skip_all = load_json(SKIPPED_PATH, {})
        skipped = skip_all.setdefault(chain, {})
        todo = {pid: e for pid, e in entries.items() if pid not in skipped and load_product(chain, pid) is None}
        if burst_blocked(chain, todo, len(entries), baseline, self.pending, self.stats, today):
            return
        order = sorted(todo, key=lambda pid: ((todo[pid].get("launch_date") or ""), _idkey(pid)), reverse=True)
        skips_changed = False
        # 同じ会社の既存商品と名前が完全一致する新規候補は、重複ページを作らないよう記録せず pending に回す。
        # 例外(2026-12-29から): 相手が定番の記録なら、新商品の一覧に載ったリニューアル品として記録し、
        # 両方に renewal_of / renewed_to でつなぐ(定番を入れたことで新商品が永久に保留されないように)
        chain_records = load_chain_products(chain) if order else []
        names = {_norm_name(p.get("name")): p["product_id"] for p in chain_records}
        regular_names = {_norm_name(p.get("name")): p["product_id"] for p in chain_records if is_regular_record(p)}
        for i, pid in enumerate(order):
            e = todo[pid]
            try:
                product = decide(e)
            except Skip as s:
                skipped[pid] = {"reason": s.reason, "name": s.name or e.get("name"), "date": today}
                skips_changed = True
                st["skipped"] += 1
                self.pending[chain].pop(pid, None)
                continue
            except RequestLimitReached as ex:
                st["deferred"] = len(order) - i
                print(f"[info] {chain}: {ex}。残り{st['deferred']}件は次回に回す", file=sys.stderr)
                break
            except BlockedError as ex:
                self.block(f"detail {pid}", ex)
                break
            except NotFoundError:
                skipped[pid] = {"reason": "404", "name": e.get("name"), "date": today}
                skips_changed = True
                st["skipped"] += 1
                continue
            except Exception as ex:  # noqa: BLE001
                self.fail_detail(pid, e.get("url") or "", f"fetch_error: {type(ex).__name__}: {ex}")
                continue
            nm = _norm_name(product.get("name"))
            dup = names.get(nm)
            if nm and dup is not None and dup != pid:
                old_regular = regular_names.get(nm)
                if old_regular is not None and old_regular == dup:
                    link_renewal(chain, old_regular, product)
                    st["renewal_of_regular"] = st.get("renewal_of_regular", 0) + 1
                else:
                    self.fail_detail(pid, e.get("url") or "", f"duplicate_name: 既存の {dup} と商品名が同じ({nm})")
                    print(f"[WARNING] {chain}: 新規候補 {pid} は既存の {dup} と商品名が完全一致({nm})。"
                          "重複ページを避けるため記録せず保留する", file=sys.stderr)
                    continue
            save_product(chain, product)
            names[nm] = pid
            st["new_products"] += 1
            self.pending[chain].pop(pid, None)
        if skips_changed:
            save_json(SKIPPED_PATH, skip_all, sort_keys=True)
        if baseline is None and not st["blocked"]:
            save_baseline(chain, set(entries))


def _norm_name(name) -> str:
    """商品名の重複判定用の正規化(前後の空白を除くだけ)。"""
    return (name or "").strip()


def _idkey(pid: str) -> int:
    m = re.search(r"\d+", pid)
    return int(m.group()) if m else 0


# ---------------------------------------------------------------------------
# 定番(2026-12-29から。回転寿司・カフェ・ファミレスポチと同じ型。対象は config の regular_chains)
# ---------------------------------------------------------------------------
# 新商品の記録とは別に、公式の全商品一覧に載っている「新商品として記録していないカップ麺」を定番として記録する。
#  ・区別は limited_kind="定番"。新商品の記録には limited_kind が無い(=新商品)。
#  ・定番には launch_date / launch_month を付けない(トップ・発売月アーカイブに混ざらないように)。
#    公式に出ている発売日は origin_launch_date(明星)・origin_launch_month(サンヨー)に事実として残す。
#  ・1回に新しく作る定番は regular_max_new_per_run(20)から、その回の新商品の件数を引いた分まで。残りは翌日以降。
#    定番は歯止め(burst_blocked)の新規候補にも、急減の検知(list_state)にも、通知の「新規」にも数えない。
#  ・新商品の「終了は追わない」方針は変えない。定番だけ、公式の一覧に載っているかを毎回見る(on_list)。
#    2回(別の日)続けて一覧に無ければ on_list=false・off_list_on(掲載終了を確認した日)。生産終了とは書かない。
#    守り: 一覧の取得が失敗・保留の回は何もしない / 定番が1件も読めない回は見ない /
#    記録済みの定番があるカテゴリ(明星の subcategory)が丸ごと読めない回は見ない /
#    1回で regular_offlist_max_per_run(10)件を超えて消えたら構造変更を疑って掲載終了にしない。
#  ・価格は price_history に「確認した日と値」を残す(変わった日だけ足す)。明星は一覧の値、サンヨーは
#    詳細の再確認(30日ごと・1回 regular_recheck_max_per_run 件まで)で見る。
#  ・新商品→定番の切り替え: 新商品として記録した品が、発売日から regular_switch_after_days(365)日たっても
#    一覧に載っていれば、同じ記録のまま種別を定番にする(regular_since・limited_kind_before_regular="新商品")。
#    発売日は残すので、トップ・アーカイブには新商品として残り、会社別ページの定番の節にも並ぶ。
#    1回で regular_switch_max_per_run(10)件を超えたら判定の崩れを疑ってその回は切り替えない。
#  ・同名ルール: 定番の候補が既存の記録と同じ名前のとき、相手のIDが一覧から消えていればIDの付け替え
#    (リニューアル)とみなして記録し renewal_of / renewed_to でつなぐ。相手がまだ一覧にあれば従来どおり保留。
#  ・config の record_regular を false にすると新しい定番の記録は止まる(記録済みの定番の確認は続く)。
REGULAR_KIND = "定番"
NEW_KIND = "新商品"
REGULAR_ABSENT_RUNS = 2


def is_regular_record(product: dict) -> bool:
    return product.get("limited_kind") == REGULAR_KIND


def regular_chain(chain: str) -> bool:
    return chain in (CONFIG.get("regular_chains") or [])


def regular_enabled() -> bool:
    return bool(CONFIG.get("record_regular", True))


def regular_cap(chain: str, new_products: int) -> int:
    per = (CONFIG.get("regular_max_new_per_run_by_chain") or {}).get(chain, CONFIG.get("regular_max_new_per_run", 20))
    return max(0, int(per) - int(new_products))


def _cfg_int(key: str, default: int) -> int:
    return int(CONFIG.get(key, default))


def note_price(product: dict, price: int | None, label: str | None, today: str) -> bool:
    """価格の記録(price_history)を更新する。変わったら True。値が読めない(None かつ表記なし)ときは触らない。"""
    if price is None and not label:
        return False
    hist = product.setdefault("price_history", [])
    last = hist[-1] if hist else None
    if last and last.get("price_excl_tax") == price and last.get("price_label") == label:
        return False
    hist.append({"date": today, "price_excl_tax": price, "price_label": label})
    changed = last is not None
    product["price_excl_tax"], product["price_label"] = price, label
    return changed


def start_regular(product: dict, today: str, category: str | None) -> None:
    """定番の記録として必要な項目を付ける(新規作成・新商品からの切り替えで共通)。"""
    product["limited_kind"] = REGULAR_KIND
    product["regular_since"] = today
    product["category"] = category or product.get("category")
    product["on_list"] = True
    product["absent_runs"] = 0
    product["list_checked_at"] = today
    if not product.get("price_history"):
        note_price(product, product.get("price_excl_tax"), product.get("price_label"), today)


def link_renewal(chain: str, old_pid: str, new_product: dict) -> None:
    """同じ名前の旧記録(old_pid)と新しい記録をつなぐ。旧記録の値は書き換えない(renewed_to を足すだけ)。"""
    new_product["renewal_of"] = old_pid
    old = load_product(chain, old_pid)
    if old is not None and old.get("renewed_to") != new_product["product_id"]:
        old["renewed_to"] = new_product["product_id"]
        save_product(chain, old)


def track_regulars(run: "Run", present: dict[str, dict], categories: set[str] | None) -> None:
    """記録済みの定番が公式の一覧に載っているかを見る。present = {一覧に今あるID: 一覧の項目}。
    categories = 今回読めたカテゴリ(カテゴリの無い会社は None)。項目に price_excl_tax があれば価格も見る。"""
    chain, st, today = run.chain, run.st, run.today
    recs = [p for p in load_chain_products(chain) if is_regular_record(p)]
    if not recs:
        return
    if not present:
        print(f"[warn] {chain}: 一覧が空(この回は定番の掲載を確認しない)", file=sys.stderr)
        st["regular_guard"] = "empty"
        return
    read_any = any(p["product_id"] in present for p in recs)
    if not read_any:
        print(f"[warn] {chain}: 記録済みの定番が1件も一覧に無い(構造変更の疑い。この回は掲載終了にしない)",
              file=sys.stderr)
        st["regular_guard"] = "none_read"
    gone_cats = set()
    if categories is not None:
        gone_cats = {p.get("category") for p in recs if p.get("on_list") and p.get("category")} - categories
        if gone_cats:
            print(f"[warn] {chain}: 記録済みの定番があるカテゴリが読めない({'・'.join(sorted(gone_cats))})"
                  "(構造変更の疑い。この回は掲載終了にしない)", file=sys.stderr)
            st["regular_guard"] = "category_gone"
    may_drop = read_any and not gone_cats
    drops = []
    for p in recs:
        pid = p["product_id"]
        e = present.get(pid)
        if e is not None:
            changed = False
            if not p.get("on_list"):
                p["on_list"] = True
                p["back_on_list_on"] = today
                p.pop("off_list_on", None)
                changed = True
            if p.get("absent_runs"):
                p["absent_runs"] = 0
                changed = True
            if "price_excl_tax" in e and note_price(p, e.get("price_excl_tax"), e.get("price_label"), today):
                st["regular_price_changed"] = st.get("regular_price_changed", 0) + 1
                changed = True
            if p.get("list_checked_at") != today:
                p["list_checked_at"] = today
                changed = True
            if changed:
                save_product(chain, p)
            continue
        if not p.get("on_list") or not may_drop:
            continue
        if p.get("absent_checked_at") != today:
            p["absent_runs"] = int(p.get("absent_runs") or 0) + 1
            p["absent_checked_at"] = today
        if p["absent_runs"] >= REGULAR_ABSENT_RUNS:
            drops.append(p)
        else:
            save_product(chain, p)
    limit = _cfg_int("regular_offlist_max_per_run", 10)
    if len(drops) > limit:
        st["regular_offlist_held"] = len(drops)
        print(f"[WARNING] {chain}: 定番が一度に{len(drops)}件一覧から消えた(上限{limit}件)。"
              "構造変更を疑って掲載終了にしない", file=sys.stderr)
        for p in drops:
            save_product(chain, p)
        return
    for p in drops:
        p["on_list"] = False
        p["off_list_on"] = today
        save_product(chain, p)
        st["regular_offlist"] = st.get("regular_offlist", 0) + 1


def switch_new_to_regular(run: "Run", present: dict[str, dict], category_of) -> None:
    """新商品として記録した品のうち、発売日から regular_switch_after_days 日たっても一覧にあるものを定番に切り替える。"""
    chain, st, today = run.chain, run.st, run.today
    after = _cfg_int("regular_switch_after_days", 365)
    t = datetime.date.fromisoformat(today)
    due = []
    for p in load_chain_products(chain):
        if is_regular_record(p) or p["product_id"] not in present:
            continue
        start = p.get("launch_date") or ((p.get("launch_month") + "-01") if p.get("launch_month") else None)
        try:
            if start and (t - datetime.date.fromisoformat(start)).days >= after:
                due.append(p)
        except ValueError:
            continue
    if not due:
        return
    limit = _cfg_int("regular_switch_max_per_run", 10)
    if len(due) > limit:
        st["regular_switch_held"] = len(due)
        print(f"[WARNING] {chain}: 新商品から定番への切り替えが一度に{len(due)}件(上限{limit}件)。"
              "判定の崩れを疑ってこの回は切り替えない", file=sys.stderr)
        return
    for p in due:
        p["limited_kind_before_regular"] = NEW_KIND
        start_regular(p, today, category_of(present[p["product_id"]]))
        save_product(chain, p)
        st["switched_to_regular"] = st.get("switched_to_regular", 0) + 1


def create_regulars(run: "Run", cands: dict[str, dict], present: dict[str, dict], decide) -> None:
    """定番の候補 cands({ID: 一覧の項目})のうち未記録のものを、上限まで decide(entry)->商品dict で記録する。
    decide は Skip(定番にしない。skipped の regular_checked に理由を残す)を投げられる。"""
    chain, st, today = run.chain, run.st, run.today
    skip_all = load_json(SKIPPED_PATH, {})
    skipped = skip_all.setdefault(chain, {})
    todo = [pid for pid in cands
            if load_product(chain, pid) is None and not (skipped.get(pid) or {}).get("regular_checked")]
    st["regular_candidates"] = len(todo)
    if not todo:
        return
    if not regular_enabled():
        st["regular_disabled"] = len(todo)
        return
    cap = regular_cap(chain, st.get("new_products", 0))
    todo.sort(key=_idkey, reverse=True)
    records = load_chain_products(chain)
    by_name = {_norm_name(p.get("name")): p for p in records}
    skips_changed = False
    made = 0

    def name_conflict(name: str | None, pid: str):
        """(保留すべきか, リニューアル元のID)。"""
        old = by_name.get(_norm_name(name)) if name else None
        if old is None or old["product_id"] == pid:
            return False, None
        if old["product_id"] in present:
            return True, None
        return False, old["product_id"]

    for i, pid in enumerate(todo):
        if made >= cap:
            st["regular_deferred"] = len(todo) - i
            print(f"[info] {chain}: 新しい定番の上限({cap}件)に達した。残り{len(todo) - i}件は翌日以降に回す",
                  file=sys.stderr)
            break
        e = cands[pid]
        hold, _ = name_conflict(e.get("name"), pid)
        if hold:   # 一覧の名前だけで保留が決まるなら、詳細を取りに行かない
            run.fail_detail(pid, e.get("url") or "", "duplicate_name: 一覧にある既存の記録と商品名が同じ(定番の候補)")
            st["regular_held"] = st.get("regular_held", 0) + 1
            continue
        try:
            product = decide(e)
        except Skip as s:
            ent = dict(skipped.get(pid) or {"name": s.name or e.get("name"), "date": today, "reason": s.reason})
            ent["regular_checked"] = s.reason
            if not ent.get("name") and s.name:
                ent["name"] = s.name
            skipped[pid] = ent
            skips_changed = True
            st["regular_skipped"] = st.get("regular_skipped", 0) + 1
            run.pending[chain].pop(pid, None)
            continue
        except RequestLimitReached as ex:
            st["regular_deferred"] = len(todo) - i
            print(f"[info] {chain}: {ex}。定番の残り{st['regular_deferred']}件は次回に回す", file=sys.stderr)
            break
        except BlockedError as ex:
            run.block(f"regular {pid}", ex)
            break
        except NotFoundError:
            ent = dict(skipped.get(pid) or {"name": e.get("name"), "date": today, "reason": "404"})
            ent["regular_checked"] = "404"
            skipped[pid] = ent
            skips_changed = True
            continue
        except Exception as ex:  # noqa: BLE001
            run.fail_detail(pid, e.get("url") or "", f"fetch_error: {type(ex).__name__}: {ex}")
            continue
        hold, renewal_of = name_conflict(product.get("name"), pid)
        if hold:
            run.fail_detail(pid, e.get("url") or "", "duplicate_name: 一覧にある既存の記録と商品名が同じ(定番の候補)")
            st["regular_held"] = st.get("regular_held", 0) + 1
            continue
        start_regular(product, today, product.get("category"))
        if renewal_of:
            link_renewal(chain, renewal_of, product)
        save_product(chain, product)
        by_name[_norm_name(product.get("name"))] = product
        made += 1
        st["regular_created"] = st.get("regular_created", 0) + 1
        run.pending[chain].pop(pid, None)
        if pid in skipped:   # サンヨーの「記録対象の月より前」の除外は、定番として記録したので外す
            del skipped[pid]
            skips_changed = True
    if skips_changed:
        save_json(SKIPPED_PATH, skip_all, sort_keys=True)


def process_regulars(run: "Run", cands: dict[str, dict], present: dict[str, dict],
                     categories: set[str] | None, decide, category_of) -> None:
    """定番の1回分(切り替え→掲載の確認→新規作成)。一覧が取れなかった・保留の回は何もしない。"""
    if not regular_chain(run.chain) or not run.st.get("list_ok") or run.st.get("blocked"):
        return
    switch_new_to_regular(run, present, category_of)
    track_regulars(run, present, categories)
    create_regulars(run, cands, present, decide)


# ---------------------------------------------------------------------------
# 日清食品
# ---------------------------------------------------------------------------

NISSIN_LIST_PATH = "/jp/product/new/"


def crawl_nissin(getter, pending: dict, stats: dict, today: str | None = None) -> None:
    chain = "nissin"
    run = Run(getter, chain, pending, stats, today)
    st = run.st
    robots = Robots(getter, chain, st)
    try:
        if not robots.allowed(parsers.NISSIN_BASE, NISSIN_LIST_PATH):
            print("[skip] nissin: robots.txtでDisallow", file=sys.stderr)
            return
        html = run.get_list(parsers.NISSIN_BASE + NISSIN_LIST_PATH)
    except BlockedError as e:
        run.block("list", e)
        return
    except Exception as e:  # noqa: BLE001
        print(f"[warn] nissin 一覧の取得失敗: {e}", file=sys.stderr)
        return
    items = parsers.parse_nissin_list(html, datetime.date.fromisoformat(run.today))
    entries = {e["id"]: e for e in items if e["launch_date"] >= RECORD_FROM}

    def decide(e):
        d = parsers.parse_nissin_detail(run.get_detail(e["url"]))
        if not d.get("name"):
            raise ValueError("商品名が読めない(構造変更の疑い)")
        if not parsers.nissin_table_readable(d):
            # 判定材料(お湯の目安量・麺量・荷姿)が全部読めない=表の構造変更の疑い。除外を永続させず pending で再試行
            raise ValueError("詳細の表が読めない(構造変更の疑い)")
        if not parsers.nissin_is_cup(d):
            raise Skip("not_cup")
        return run.new_product(
            e["id"], e["name"], launch_date=e["launch_date"], price_excl_tax=d["price_excl_tax"],
            price_label=d["price_label"], net_amount=d["net_amount"], net_label=d["net_label"],
            sales_area=d["sales_area"], jan=d["jan"], nutrition=d["nutrition"],
            nutrition_label=d["nutrition_label"], allergens=d["allergens"],
            discontinued=bool(d["discontinued"]), official_url=e["url"])

    run.process(entries, len(items), bool(items), decide)
    if not st["blocked"]:
        recheck_nissin(run)


def due_for_recheck(product: dict, today: str) -> bool:
    last = product.get("detail_checked_at")
    if not last:
        return True
    try:
        return (datetime.date.fromisoformat(today) - datetime.date.fromisoformat(last)).days >= RECHECK_DAYS
    except ValueError:
        return True


def recheck_nissin(run: Run) -> None:
    """日清の記録のうち、詳細を取ってから RECHECK_DAYS 日以上たったものを(古い順に最大 RECHECK_MAX 件)
    取り直し、「生産は終了しています」の表示を確認する。値は discontinued と、空だった栄養・アレルゲンだけ更新する。"""
    due = [p for p in load_chain_products(run.chain) if due_for_recheck(p, run.today)]
    due.sort(key=lambda p: p.get("detail_checked_at") or "")
    for p in due[:RECHECK_MAX]:
        try:
            d = parsers.parse_nissin_detail(run.get_detail(p["official_url"]))
        except RequestLimitReached:
            return
        except BlockedError as ex:
            run.block(f"recheck {p['product_id']}", ex)
            return
        except Exception as ex:  # noqa: BLE001
            print(f"[warn] nissin 再確認の失敗 {p['product_id']}: {ex}", file=sys.stderr)
            continue
        if not d.get("name"):
            continue
        p["discontinued"] = bool(d["discontinued"])
        if p.get("nutrition") is None and d.get("nutrition"):
            p["nutrition"], p["nutrition_label"] = d["nutrition"], d["nutrition_label"]
        if p.get("allergens") is None and d.get("allergens"):
            p["allergens"] = {"contains": d["allergens"]}
        p["detail_checked_at"] = run.today
        save_product(run.chain, p)


# ---------------------------------------------------------------------------
# 明星食品
# ---------------------------------------------------------------------------

MYOJO_MAX_PAGES = 5


def crawl_myojo(getter, pending: dict, stats: dict, today: str | None = None) -> None:
    chain = "myojo"
    run = Run(getter, chain, pending, stats, today)
    st = run.st
    robots = Robots(getter, chain, st)
    items: dict[str, dict] = {}
    try:
        if not robots.allowed(parsers.MYOJO_BASE, "/api/v1.1/ja_jp/products/list"):
            print("[skip] myojo: robots.txtでDisallow", file=sys.stderr)
            return
        for page in range(1, MYOJO_MAX_PAGES + 1):
            url = parsers.MYOJO_LIST_URL + ("" if page == 1 else f"&page={page}")
            got = parsers.parse_myojo_list(run.get_list(url))
            for e in got:
                items[e["id"]] = e
            if len(got) < parsers.MYOJO_PAGE_SIZE:
                break
    except BlockedError as e:
        run.block("list", e)
        return
    except (ValueError, json.JSONDecodeError) as e:
        print(f"[warn] myojo 一覧の構造が想定と違う(構造変更の疑い): {e}", file=sys.stderr)
        return
    except Exception as e:  # noqa: BLE001
        print(f"[warn] myojo 一覧の取得失敗: {e}", file=sys.stderr)
        return
    # company=myojofoods が効いていないと日清の商品が返る。名前の「日清」で検知する
    nissin_like = sum(1 for e in items.values() if e["name"].startswith("日清"))
    if items and nissin_like * 3 > len(items):
        print("[warn] myojo 一覧に日清の商品が多い(company指定が効いていない疑い)。記録しない", file=sys.stderr)
        return
    # 発売日が record_from 以降のカップ麺・焼そばだけ(リニューアル品は date が古いので除かれる)
    entries = {pid: e for pid, e in items.items()
               if parsers.myojo_is_cup(e) and e["launch_date"] and e["launch_date"] >= RECORD_FROM}

    def decide(e):
        detail_url = f"{parsers.MYOJO_BASE}/api/v1/ja_jp/products/detail?id={e['id']}"
        d = parsers.parse_myojo_detail(run.get_detail(detail_url))
        if d.get("company_slug") not in (None, "myojofoods"):
            raise ValueError(f"明星の商品ではない応答: {d.get('company_slug')}")
        return run.new_product(
            e["id"], e["name"], launch_date=e["launch_date"], price_excl_tax=e["price_excl_tax"],
            price_label=e["price_label"], net_amount=d["net_amount"] or e["net_amount"],
            net_label=d["net_label"], sales_area=d["sales_area"], ec_only=d["ec_only"], jan=e["jan"],
            nutrition=d["nutrition"], nutrition_label=d["nutrition_label"], allergens=d["allergens"],
            official_url=e["url"])

    run.process(entries, len(items), bool(items), decide)

    # 定番: 一覧(全商品)にあるカップ麺・焼そばのうち、新商品の対象(発売日が record_from 以降)でないもの。
    # 一覧に価格・内容量・JANがあるので、記録済みの定番の価格は一覧だけで確認する(詳細は作成時の1回だけ)
    cands = {pid: e for pid, e in items.items() if parsers.myojo_is_cup(e) and pid not in entries}

    def decide_regular(e):
        detail_url = f"{parsers.MYOJO_BASE}/api/v1/ja_jp/products/detail?id={e['id']}"
        d = parsers.parse_myojo_detail(run.get_detail(detail_url))
        if d.get("company_slug") not in (None, "myojofoods"):
            raise ValueError(f"明星の商品ではない応答: {d.get('company_slug')}")
        return run.new_product(
            e["id"], e["name"], price_excl_tax=e["price_excl_tax"], price_label=e["price_label"],
            net_amount=d["net_amount"] or e["net_amount"], net_label=d["net_label"], sales_area=d["sales_area"],
            ec_only=d["ec_only"], jan=e["jan"], nutrition=d["nutrition"], nutrition_label=d["nutrition_label"],
            allergens=d["allergens"], official_url=e["url"], category=e.get("subcategory"),
            origin_launch_date=e.get("launch_date"), renew_date=e.get("renew_date"))

    process_regulars(run, cands, items, {e.get("subcategory") for e in items.values()}, decide_regular,
                     lambda e: e.get("subcategory"))


# ---------------------------------------------------------------------------
# サンヨー食品
# ---------------------------------------------------------------------------

SANYO_SITEMAP_PATH = "/wp-sitemap-posts-products-1.xml"


def crawl_sanyo(getter, pending: dict, stats: dict, today: str | None = None) -> None:
    chain = "sanyo"
    run = Run(getter, chain, pending, stats, today)
    st = run.st
    robots = Robots(getter, chain, st)
    try:
        if not robots.allowed(parsers.SANYO_BASE, SANYO_SITEMAP_PATH):
            print("[skip] sanyo: robots.txtでDisallow", file=sys.stderr)
            return
        xml = run.get_list(parsers.SANYO_BASE + SANYO_SITEMAP_PATH)
    except BlockedError as e:
        run.block("list", e)
        return
    except Exception as e:  # noqa: BLE001
        print(f"[warn] sanyo サイトマップの取得失敗: {e}", file=sys.stderr)
        return
    items = parsers.parse_sanyo_sitemap(xml)
    # サイトマップに日付は無い(lastmodなし)。未取得のURLだけ、IDの大きい(新しい)順に詳細を取る
    entries = {e["id"]: e for e in items}
    floor_month = RECORD_FROM[:7]

    def decide(e):
        d = parsers.parse_sanyo_detail(run.get_detail(e["url"]))
        if not d.get("name"):
            raise ValueError("商品名が読めない(構造変更の疑い)")
        name = d["name"]
        if not d.get("launch_month"):
            # 発売月が空は「まだ情報が無い」可能性がある。除外を永続させず pending で毎日再試行する
            raise ValueError("発売月が未掲載(情報が出たら記録する)")
        if d["launch_month"] < floor_month:
            raise Skip("before_record_from", name)
        if not parsers.sanyo_is_cup(name, d.get("packing")):
            raise Skip("not_cup", name)
        # 発売日は月までしか無い。launch_date は持たず launch_month で保存する
        return run.new_product(
            e["id"], name, launch_month=d["launch_month"], price_excl_tax=d["price_excl_tax"],
            price_label=d["price_label"], net_amount=d["net_amount"], net_label=d["net_label"],
            sales_area=d["sales_area"], jan=d["jan"], nutrition=d["nutrition"],
            nutrition_label=d["nutrition_label"], allergens=d["allergens"], official_url=e["url"])

    run.process(entries, len(items), bool(items), decide)

    # 定番: サイトマップ(全商品)のうち、詳細を見て「記録対象の月より前」として除外した商品。
    # 除外の記録に名前があり、明らかに袋・パックなら詳細を取りに行かない
    skipped = load_json(SKIPPED_PATH, {}).get(chain, {})
    cands = {pid: {**e, "name": (skipped[pid] or {}).get("name")} for pid, e in entries.items()
             if (skipped.get(pid) or {}).get("reason") == "before_record_from"}

    def decide_regular(e):
        if e.get("name") and any(w in parsers.nfkc(e["name"]) for w in parsers._SANYO_NOT_CUP_WORDS):
            raise Skip("not_cup", e["name"])
        d = parsers.parse_sanyo_detail(run.get_detail(e["url"]))
        if not d.get("name"):
            raise ValueError("商品名が読めない(構造変更の疑い)")
        if d.get("launch_month") and d["launch_month"] >= floor_month:
            raise Skip("not_before_record_from", d["name"])
        if not parsers.sanyo_is_cup(d["name"], d.get("packing")):
            raise Skip("not_cup", d["name"])
        if "（" not in (d.get("net_amount") or ""):
            # 内容量に麺の重さ(「71g（60g）」の括弧)が無いものは麺ではない(「のせよう！…麺の具」など、
            # 荷姿だけでカップと判定されてしまう具材。2026-12-29 の初回取り込みで2件あった)
            raise Skip("no_noodle_weight", d["name"])
        return run.new_product(
            e["id"], d["name"], price_excl_tax=d["price_excl_tax"], price_label=d["price_label"],
            net_amount=d["net_amount"], net_label=d["net_label"], sales_area=d["sales_area"], jan=d["jan"],
            nutrition=d["nutrition"], nutrition_label=d["nutrition_label"], allergens=d["allergens"],
            official_url=e["url"], origin_launch_month=d.get("launch_month"))

    process_regulars(run, cands, entries, None, decide_regular, lambda e: None)
    if regular_chain(chain) and st.get("list_ok") and not st["blocked"]:
        recheck_regular_prices_sanyo(run)


def recheck_regular_prices_sanyo(run: Run) -> None:
    """サンヨーのサイトマップには価格が無いので、掲載中の定番の詳細を RECHECK_DAYS 日ごとに取り直して価格を見る
    (古い順に1回 regular_recheck_max_per_run 件まで)。上限・ブロックで止まったら残りは次回。"""
    due = [p for p in load_chain_products(run.chain)
           if is_regular_record(p) and p.get("on_list") and due_for_recheck(p, run.today)]
    due.sort(key=lambda p: p.get("detail_checked_at") or "")
    for p in due[:_cfg_int("regular_recheck_max_per_run", 3)]:
        try:
            d = parsers.parse_sanyo_detail(run.get_detail(p["official_url"]))
        except RequestLimitReached:
            return
        except BlockedError as ex:
            run.block(f"regular recheck {p['product_id']}", ex)
            return
        except Exception as ex:  # noqa: BLE001
            print(f"[warn] sanyo 定番の再確認の失敗 {p['product_id']}: {ex}", file=sys.stderr)
            continue
        if not d.get("name"):
            continue
        if note_price(p, d.get("price_excl_tax"), d.get("price_label"), run.today):
            run.st["regular_price_changed"] = run.st.get("regular_price_changed", 0) + 1
        p["detail_checked_at"] = run.today
        save_product(run.chain, p)


# ---------------------------------------------------------------------------
# エースコック
# ---------------------------------------------------------------------------

ACECOOK_LIST_PATH = "/products/arrival/"


def crawl_acecook(getter, pending: dict, stats: dict, today: str | None = None) -> None:
    chain = "acecook"
    run = Run(getter, chain, pending, stats, today)
    st = run.st
    robots = Robots(getter, chain, st)
    try:
        if not robots.allowed(parsers.ACECOOK_BASE, ACECOOK_LIST_PATH):
            print("[skip] acecook: robots.txtでDisallow", file=sys.stderr)
            return
        html = run.get_list(parsers.ACECOOK_BASE + ACECOOK_LIST_PATH)
    except BlockedError as e:
        run.block("list", e)
        return
    except Exception as e:  # noqa: BLE001
        print(f"[warn] acecook 一覧の取得失敗: {e}", file=sys.stderr)
        return
    items = parsers.parse_acecook_list(html)
    entries = {e["id"]: e for e in items if not e["launch_date"] or e["launch_date"] >= RECORD_FROM}

    def decide(e):
        d = parsers.parse_acecook_detail(run.get_detail(e["url"]))
        if not d.get("name"):
            raise ValueError("商品名が読めない(構造変更の疑い)")
        launch = d.get("launch_date") or e.get("launch_date")
        if launch and launch < RECORD_FROM:
            raise Skip("before_record_from")
        if not parsers.acecook_is_cup(d["name"], d.get("water")):
            raise Skip("not_cup")
        return run.new_product(
            e["id"], d["name"], launch_date=launch, price_excl_tax=d["price_excl_tax"] or e.get("price_excl_tax"),
            price_label=d["price_label"], net_amount=d["net_amount"], sales_area=d["sales_area"], jan=d["jan"],
            nutrition=d["nutrition"], nutrition_label=d["nutrition_label"], allergens=d["allergens"],
            official_url=e["url"])

    run.process(entries, len(items), bool(items), decide)


# ---------------------------------------------------------------------------
# 実行
# ---------------------------------------------------------------------------

def collect_problems(stats: dict[str, dict]) -> dict[str, list[str]]:
    """この実行で問題があった会社を種別ごとに集める(通知用)。ブロック・例外・歯止め(別の保留通知がある)
    と重複しないよう、list_failed はそれらを除く。詳細ページ単発の失敗は翌日に自動で再試行されるので数えない。"""
    return {
        "blocked": [c for c, s in stats.items() if s.get("blocked")],
        "list_failed": [c for c, s in stats.items()
                        if not s.get("list_ok") and not s.get("blocked") and not s.get("error")
                        and not s.get("suspected_restructure")],
        "errors": [c for c, s in stats.items() if s.get("error")],
    }


def update_health(pending: dict, stats: dict[str, dict], today: str) -> dict[str, int]:
    """会社ごとの「連続で問題が出ている日数」を pending["_health"] に持ち、今回問題があった会社の日数を返す。"""
    health = pending.setdefault("_health", {})
    bad = {c for names in collect_problems(stats).values() for c in names}
    yesterday = (datetime.date.fromisoformat(today) - datetime.timedelta(days=1)).isoformat()
    streaks: dict[str, int] = {}
    for chain in stats:
        if chain not in bad:
            health.pop(chain, None)
            continue
        prev = health.get(chain) or {}
        n = int(prev.get("days", 0))
        if prev.get("last_date") != today:
            n = n + 1 if prev.get("last_date") == yesterday else 1
        health[chain] = {"days": n, "last_date": today}
        streaks[chain] = n
    if not health:
        pending.pop("_health", None)
    return streaks


def save_run_summary(stats: dict[str, dict], streaks: dict[str, int] | None = None) -> None:
    """notify.py が読む、この実行の結果。実行ごとに上書きする一時ファイル(gitには入れない)。
    形式: {"new": {...}, "suspected": {...}, "blocked": [...], "list_failed": [...], "errors": [...],
           "streaks": {...}, "detail_failed": {...}}"""
    out = {
        "new": {chain: s.get("new_products", 0) for chain, s in stats.items()},
        "suspected": {chain: s["suspected_restructure"] for chain, s in stats.items()
                      if s.get("suspected_restructure")},
    }
    problems = collect_problems(stats)
    out.update(problems)
    out["streaks"] = streaks or {}
    listed = set(problems["list_failed"]) | set(problems["blocked"]) | set(problems["errors"])
    out["detail_failed"] = {c: s["failed"] for c, s in stats.items() if s.get("failed") and c not in listed}
    atomic_write_json(RUN_SUMMARY, out)


CRAWLERS = {"nissin": crawl_nissin, "myojo": crawl_myojo, "sanyo": crawl_sanyo, "acecook": crawl_acecook}


def main(argv: list[str] | None = None) -> int:
    # 引数で会社を指定すると、その会社だけ巡回する(例: crawl.py nissin)。引数なしは全社
    argv = sys.argv[1:] if argv is None else argv
    unknown = [a for a in argv if a not in CRAWLERS]
    if unknown:
        print(f"不明な会社: {unknown} (指定できるのは {list(CRAWLERS)})", file=sys.stderr)
        return 2
    targets = [CRAWLERS[a] for a in argv] if argv else list(CRAWLERS.values())
    pending = load_json(PENDING_PATH, {})
    stats: dict[str, dict] = {}
    getter = Getter()
    started = time.monotonic()
    names = {v: k for k, v in CRAWLERS.items()}

    for fn in targets:
        try:
            fn(getter, pending, stats)
        except Exception as e:  # noqa: BLE001
            print(f"[error] {fn.__name__} で例外: {e}", file=sys.stderr)
            err_chain = names.get(fn)
            if err_chain:
                stats.setdefault(err_chain, new_stats())["error"] = f"{type(e).__name__}: {e}"

    streaks = update_health(pending, stats, today_jst())
    save_json(PENDING_PATH, pending, sort_keys=True)
    save_run_summary(stats, streaks)

    print("=== クロール結果 ===")
    for chain, s in stats.items():
        print(
            f"{chain}: 一覧等{s.get('list_requests', 0)}件 / 詳細{s.get('detail_requests', 0)}件 "
            f"(リクエスト計{getter.counts.get(chain, 0)}) / 一覧の対象{s.get('seen', 0)}件 "
            f"/ 新規{s.get('new_products', 0)}件 / 除外{s.get('skipped', 0)}件 / 持ち越し{s.get('deferred', 0)}件 "
            f"/ 失敗{s.get('failed', 0)}件 / 一覧取得={'成功' if s.get('list_ok') else '失敗・保留'} "
            f"/ ブロック={'あり' if s.get('blocked') else 'なし'}"
            + (f" / 例外={s['error']}" if s.get("error") else "")
        )
        if regular_chain(chain):
            print(f"  {chain} 定番: 新規{s.get('regular_created', 0)}件 / 翌日以降{s.get('regular_deferred', 0)}件 "
                  f"/ 定番にしない{s.get('regular_skipped', 0)}件 / 同名で保留{s.get('regular_held', 0)}件 "
                  f"/ 価格の変更{s.get('regular_price_changed', 0)}件 / 掲載終了{s.get('regular_offlist', 0)}件 "
                  f"/ 新商品から切り替え{s.get('switched_to_regular', 0)}件"
                  + (f" / 守り={s['regular_guard']}" if s.get("regular_guard") else "")
                  + (f" / 掲載終了の保留={s['regular_offlist_held']}件" if s.get("regular_offlist_held") else "")
                  + (f" / 切り替えの保留={s['regular_switch_held']}件" if s.get("regular_switch_held") else ""))
    print(f"所要時間: {time.monotonic() - started:.0f}秒")
    return 0


if __name__ == "__main__":
    sys.exit(main())
