#!/usr/bin/env python3
"""data/products/*/*.json から docs/ 一式を生成する静的サイトジェネレータ。

回転寿司ポチ・コンビニポチ等の骨格を踏襲した、カップ麺ポチ(cupmen.netaful.jp)のジェネレータ。
軸は**発売日**。トップは発売日の新しい順に並べた1本の一覧(見出しで分けない)で、
会社別ページ・発売月別アーカイブ・検索・sitemapがある。終了は追わないので「販売中/終了」の区分は無い。

日清・明星・サンヨー・エースコックの4社が対象。表示するのは事実(商品名・価格(税別)・内容量・発売日・
発売地域・JAN・栄養成分)と公式ページへのリンクだけ。アレルゲン情報は転記せず、公式サイトへの案内で扱う。
画像・商品説明文・原材料名は載せない(保存もしていない)。
識別子の `chain` / `CHAINS` は会社(メーカー)のこと(回転寿司ポチのエンジンの名前を引き継いでいる)。
"""

from __future__ import annotations

import datetime
import html
import json
import re
import shutil
import sys
import unicodedata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from jsonio import atomic_write_json, load_json_file  # noqa: E402
import access_ranking  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))

# ポチシリーズ全体の一覧ページ(ポチフル)へのリンク。関連サイトの直後に1行で出す
SERIES_INDEX_HTML = (
    '<nav class="sites"><span class="lbl">ポチシリーズ一覧：</span>\n'
    '<a href="https://pochi.netaful.jp/">ポチフル</a>\n</nav>'
)
DATA = ROOT / "data"
PRODUCTS = DATA / "products"
DOCS = ROOT / "docs"
JST = datetime.timezone(datetime.timedelta(hours=9))

CHAINS = CONFIG["chains"]
CHAIN_NAME = {c["slug"]: c["name"] for c in CHAINS}
CHAIN_OFFICIAL = CONFIG.get("chain_official") or {}
# 出典の表記(出典：○○公式サイト)
CHAIN_SOURCE = {slug: v.get("source") or CHAIN_NAME.get(slug, slug) + "公式サイト" for slug, v in CHAIN_OFFICIAL.items()}
# 全社名の並び(ページの説明文用)
CHAIN_LIST_TEXT = "・".join(c["name"] for c in CHAINS)

REVIEWS_PATH = DATA / "netaful_reviews.json"


def load_reviews() -> dict:
    try:
        return json.loads(REVIEWS_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {"articles": {}, "matches": {}}


REVIEWS = load_reviews()
ARTICLES_BY_ID: dict[int, dict] = {}
_chain = _arts = None  # 記事キャッシュが空のとき del で NameError にならないように
for _chain, _arts in REVIEWS.get("articles", {}).items():
    for _a in _arts:
        _a = dict(_a)
        _a["chain"] = _chain
        ARTICLES_BY_ID[_a["id"]] = _a
del _chain, _arts


def item_reviews(item: dict) -> list[dict]:
    """商品にひも付いたネタフルのレビュー記事(新しい順)。"""
    key = f"{item['chain']}-{item['product_id']}"
    ids = REVIEWS.get("matches", {}).get(key, [])
    arts = [ARTICLES_BY_ID[i] for i in ids if i in ARTICLES_BY_ID]
    return sorted(arts, key=lambda a: a.get("date") or "", reverse=True)


def latest_reviews(chain: str | None, limit: int) -> list[dict]:
    arts = list(ARTICLES_BY_ID.values())
    if chain:
        arts = [a for a in arts if a["chain"] == chain]
    return sorted(arts, key=lambda a: a.get("date") or "", reverse=True)[:limit]


def render_review_card(a: dict) -> str:
    thumb = a.get("thumb") or {}
    img_html = ""
    if thumb.get("url"):
        w, h = thumb.get("width"), thumb.get("height")
        wh_attr = f' width="{int(w)}" height="{int(h)}"' if w and h else ""
        img_html = (
            f'<img src="{esc(thumb["url"])}" alt="{esc(a.get("title") or "")}" '
            f'loading="lazy"{wh_attr}>'
        )
    return f"""<a class="review-card" href="{esc(a.get('link') or '')}" target="_blank" rel="noopener">
{img_html}
<div class="rc-body">
<div class="rc-t">{esc(a.get('title') or '')}</div>
<div class="rc-date">{esc((a.get('date') or '')[:10])}</div>
</div>
</a>"""


def render_review_cards(title: str, articles: list[dict]) -> str:
    """ネタフルのレビュー記事を画像付きカードのグリッドで表示する。"""
    if not articles:
        return ""
    cards = "\n".join(render_review_card(a) for a in articles)
    return f"""<h2>{esc(title)}</h2>
<div class="review-grid">
{cards}
</div>"""


def nfkc(s: str | None) -> str:
    return unicodedata.normalize("NFKC", s or "")


RELATED_KEYWORDS: list[dict] = CONFIG.get("related_keywords") or []


def match_keyword_for_name(name: str, keywords: list[dict] | None = None) -> dict | None:
    """商品名にマッチする関連キーワードのうち、一致した語が最も長い(具体的な)
    ものを返す。excludeに指定された語を含む場合、その語による一致は無視する。
    複数のキーワードが同じ長さで一致した場合はkeywordsに書かれた順を優先する。"""
    keywords = RELATED_KEYWORDS if keywords is None else keywords
    name_n = nfkc(name)
    best_kw = None
    best_len = -1
    for kw in keywords:
        excludes = kw.get("exclude") or []
        for w in kw.get("words") or []:
            if w not in name_n:
                continue
            if any(ex in name_n for ex in excludes):
                continue
            if len(w) > best_len:
                best_len = len(w)
                best_kw = kw
            break  # このキーワード内では最初にマッチした語で十分(長さはword単位)
    return best_kw


def articles_for_keyword(keyword: dict, articles: list[dict]) -> list[dict]:
    """記事タイトルにキーワードのいずれかの語を含む記事(除外語を含むものは除く)。"""
    words = keyword.get("words") or []
    excludes = keyword.get("exclude") or []
    result = []
    for a in articles:
        title_n = nfkc(a.get("title"))
        if any(ex in title_n for ex in excludes):
            continue
        if any(w in title_n for w in words):
            result.append(a)
    return result


def select_related_articles(
    item: dict, articles_by_id: dict[int, dict], keywords: list[dict] | None = None,
    limit: int = 4,
) -> tuple[str, list[dict]] | None:
    """商品名から関連キーワードを判定し、そのキーワードに該当する記事(直接ひも
    付いたレビュー記事を除く)を、同じチェーン優先・新しい順に最大limit件返す。
    該当キーワードが無い、または記事が1件も無ければNoneを返す。"""
    kw = match_keyword_for_name(item.get("name", ""), keywords)
    if not kw:
        return None
    candidates = articles_for_keyword(kw, list(articles_by_id.values()))
    linked_ids = {a["id"] for a in item_reviews(item)}
    candidates = [a for a in candidates if a["id"] not in linked_ids]
    if not candidates:
        return None
    # 日付の新しい順に並べた後、同じチェーンのものを優先する安定ソート
    candidates.sort(key=lambda a: a.get("date") or "", reverse=True)
    candidates.sort(key=lambda a: a.get("chain") != item.get("chain"))
    return kw["label"], candidates[:limit]


def esc(s) -> str:
    return html.escape(s or "", quote=True)


def safe_http_url(url) -> str:
    """外部URLを href に入れてよいか検証する。http(s):// で始まる文字列だけ返し、それ以外（javascript: / data: / 相対 / 空）は空文字。"""
    if not isinstance(url, str):
        return ""
    u = url.strip()
    return u if re.match(r"https?://", u, re.I) and not re.search(r"[\x00-\x20]", u) else ""


def has_asset(name: str) -> bool:
    return (DOCS / "assets" / name).is_file()


def load_all_products() -> list[dict]:
    items = []
    for chain in CHAIN_NAME:
        d = PRODUCTS / chain
        if not d.is_dir():
            continue
        for f in sorted(d.glob("*.json")):
            # 壊れた商品JSONは黙って飛ばさず止める(飛ばすとそのページが掃除で消え、sitemapからも消える)
            items.append(load_json_file(f, None))
    return items


def sort_date(item: dict) -> str:
    """並び順に使う日付(YYYY-MM-DD)。発売月だけの商品(サンヨー食品)はその月の1日として扱う。"""
    if item.get("launch_date"):
        return item["launch_date"]
    if item.get("launch_month"):
        return item["launch_month"] + "-01"
    return (item.get("first_seen_at") or "")[:10]


def is_regular(item: dict) -> bool:
    """定番として記録した商品か(2026-12-29から)。新商品の記録には limited_kind が無い。"""
    return item.get("limited_kind") == "定番"


def in_new_lists(item: dict) -> bool:
    """トップ・発売月アーカイブ・会社別の新商品の一覧に載せるか。定番は載せない。ただし新商品として記録したあと
    定番に切り替わった品(発売日を持っている)は、新商品だった事実として載せ続ける。"""
    return not is_regular(item) or item.get("limited_kind_before_regular") == "新商品"


def fmt_date(iso: str | None) -> str:
    """2026-11-09 → 2026年11月9日"""
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", iso or "")
    return f"{int(m.group(1))}年{int(m.group(2))}月{int(m.group(3))}日" if m else ""


def launch_text(item: dict) -> str:
    """発売日の表示。日付があれば「2026年11月9日」、月だけなら「2026年11月」。"""
    if item.get("launch_date"):
        return fmt_date(item["launch_date"])
    lm = item.get("launch_month")
    m = re.match(r"^(\d{4})-(\d{2})$", lm or "")
    return f"{int(m.group(1))}年{int(m.group(2))}月" if m else ""


def month_text(ym: str | None) -> str:
    m = re.match(r"^(\d{4})-(\d{2})$", ym or "")
    return f"{int(m.group(1))}年{int(m.group(2))}月" if m else ""


def start_month(item: dict) -> str | None:
    if not in_new_lists(item):
        return None   # 定番は発売月アーカイブに入れない
    d = sort_date(item)
    return d[:7] if re.match(r"^\d{4}-\d{2}", d or "") else None


# 注意: item_url はサイトルートからの相対パス(先頭に / が無い)。**カードのhrefに使うときは先頭に "/" を付ける**。
# 付け忘れると、/companies/xxx/ や /archive/xxx/ のような階層のあるページで相対パスになって404になる。
def item_url(item: dict) -> str:
    return f"items/{item['chain']}-{item['product_id']}.html"


def fmt_price(item: dict) -> str:
    """希望小売価格の税別表示「259円（税別）」。税込には換算しない。数字が無ければ「オープンプライス」等の表記。"""
    p = item.get("price_excl_tax")
    if p is None:
        return item.get("price_label") or ""
    return f"{int(p):,}円（税別）"


def fmt_net(item: dict) -> str:
    """内容量「76g（麺量 60g）」。"""
    net = item.get("net_amount") or ""
    label = item.get("net_label")
    if net and label and "（" in net:
        a, b = net.split("（", 1)
        return f"{a}（{label} {b}"
    return net


# カテゴリアイコン(ドット絵SVG, docs/assets/icons/cat/<slug>.svg)。このサイトは全商品がカップ麺なので、
# 元データにカテゴリーが無くても全カードに同じ「cupnoodle」を付ける(商品名からの推定は使わない)。
# 他のポチ(新発売ポチ等)とカードの見た目をそろえるための印で、カテゴリー名としては表示しない。
CATEGORY_ICON = ("cupnoodle", "カップ麺")


def category_icon_html() -> str:
    slug, label = CATEGORY_ICON
    return (f'<img class="cat-icon" src="/assets/icons/cat/{slug}.svg" width="32" height="32" '
            f'alt="{esc(label)}" loading="lazy" decoding="async">')


def render_card(item: dict, rank: int | None = None) -> str:
    chain_name = CHAIN_NAME.get(item["chain"], item["chain"])
    kcal = (item.get("nutrition") or {}).get("kcal")
    kcal_html = f'<span class="kcal">{kcal:g}kcal</span>' if kcal is not None else ""
    review_html = '<div class="review-badge">レビューあり</div>' if item_reviews(item) else ""
    launch = launch_text(item)
    meta = (launch + "発売") if launch else ("定番" if is_regular(item) else "")
    if is_regular(item) and item.get("on_list") is False:
        meta += "・公式の掲載終了"
    rank_html = f'<div class="rank-no">{rank}位</div>\n  ' if rank else ""
    return f"""<a class="item" href="/{esc(item_url(item))}" data-kcal="{kcal if kcal is not None else ''}"
   data-date="{esc(sort_date(item))}" data-chain="{esc(item['chain'])}">
  {category_icon_html()}
  {rank_html}<div class="badge">{esc(chain_name)}</div>
  <div class="t">{esc(item['name'])}</div>
  <div class="price">{esc(fmt_price(item))}{kcal_html}</div>
  <div class="meta">{esc(meta)}</div>
  {review_html}
</a>"""


CSS = """
:root {
  --bg: #f4f7fb; --card: #ffffff; --text: #16202c; --muted: #5a6877;
  --accent: __ACCENT__; --line: #dde5ee;
__CHAIN_VARS_LIGHT__
}
@media (prefers-color-scheme: dark) {
  :root { --bg: #0e1520; --card: #172130; --text: #e6edf5; --muted: #9aa8b8;
    --line: #29364a; --accent: __ACCENT_DARK__;
__CHAIN_VARS_DARK__ }
}
* { box-sizing: border-box; margin: 0; padding: 0; }
body { background: var(--bg); color: var(--text);
  font-family: "Hiragino Sans", "Noto Sans JP", sans-serif; line-height: 1.6; }
a { color: inherit; }
header { padding: 24px 16px 12px; max-width: 980px; margin: 0 auto; }
header h1 a, header .site-name a { text-decoration: none; font-size: 22px;
  display: inline-flex; align-items: center; gap: 8px; }
/* ロゴは文字とほぼ同じ高さに揃える(96px画像を縮小して表示。姉妹サイトと同じ) */
header h1 img, header .site-name img { width: 44px; height: 44px; }
/* トップ以外ではサイト名を h1 にしない(h1 はページの主題に1つだけ)。見た目は h1 と同じ */
header .site-name { font-size: 2em; font-weight: bold; }
header p { color: var(--muted); font-size: 13px; margin-top: 4px; }
nav.crumbs { font-size: 12px; color: var(--muted); margin-top: 8px; }
nav.crumbs a { text-decoration: none; color: var(--accent); }
.sites { margin-top: 10px; display: flex; gap: 8px; flex-wrap: wrap; align-items: baseline; }
.sites .lbl { font-size: 12px; color: var(--muted); }
.sites a { font-size: 12px; padding: 3px 10px; border-radius: 999px;
  border: 1px solid var(--line); background: var(--card); text-decoration: none; }
main { max-width: 980px; margin: 0 auto; padding: 8px 16px 48px; }
h2, h1.page-title { font-size: 18px; padding-left: 10px; border-left: 4px solid var(--accent); margin: 24px 0 12px; }
.sort-bar { display: flex; gap: 8px; margin: 8px 0 16px; flex-wrap: wrap; align-items: center; }
.sort-bar select, .sort-bar input { font-size: 13px; padding: 5px 8px; border-radius: 6px;
  border: 1px solid var(--line); background: var(--card); color: var(--text); font-family: inherit; }
.chain-group h3 { font-size: 15px; margin: 18px 0 8px; padding-left: 8px; border-left: 4px solid var(--line); }
.grid { display: grid; gap: 10px; grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); }
.item { display: block; background: var(--card); border: 1px solid var(--line);
  border-radius: 10px; padding: 12px; text-decoration: none; }
.item:hover { border-color: var(--accent); }
.item .badge { display: inline-block; font-size: 10px; font-weight: 700; color: #fff;
  border-radius: 4px; padding: 1px 6px; margin-bottom: 6px; }
.item .t { font-size: 14px; font-weight: 600; display: -webkit-box;
  -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; min-height: 2.6em; }
.item .price { margin-top: 6px; font-size: 13px; }
.item .price .kcal { margin-left: 8px; color: var(--muted); }
.item .meta { font-size: 11px; color: var(--muted); margin-top: 4px; }
.monthlist { display: flex; flex-direction: column; gap: 6px; margin-top: 12px; }
.monthlist a { text-decoration: none; padding: 10px 14px; background: var(--card);
  border: 1px solid var(--line); border-radius: 8px; font-size: 14px; }
.monthlist a:hover { border-color: var(--accent); }
.monthlist .n { color: var(--muted); font-size: 12px; margin-left: 8px; }
.chainlist { display: flex; gap: 10px; flex-wrap: wrap; margin-top: 8px; }
.chainlist a { text-decoration: none; padding: 8px 16px; border-radius: 999px;
  border: 1px solid var(--line); background: var(--card); font-size: 13px; }
.detail { background: var(--card); border: 1px solid var(--line); border-radius: 12px;
  padding: 20px; margin-top: 12px; }
.detail h1 { font-size: 20px; margin-bottom: 8px; }
.item-head { display: flex; align-items: center; gap: 10px; margin-bottom: 8px; }
.item-head h1 { margin: 0; min-width: 0; }
.item-head .cat-icon { flex-shrink: 0; width: 48px; height: 48px; image-rendering: pixelated; }
@media (min-width: 700px) { .item-head .cat-icon { width: 64px; height: 64px; } }
.chain-badge { display: inline-block; font-size: 11px; font-weight: 700; color: #fff;
  border-radius: 4px; padding: 2px 8px; }
.detail .price { font-size: 18px; font-weight: 700; margin: 8px 0; }
.detail .price small { font-size: 12px; font-weight: 400; color: var(--muted); }
.detail table { width: 100%; border-collapse: collapse; margin-top: 8px; font-size: 13px; }
.detail table th, .detail table td { border-bottom: 1px solid var(--line); text-align: left;
  padding: 6px 4px; }
.detail table th { color: var(--muted); font-weight: 500; width: 40%; }
.detail .tablewrap { overflow-x: auto; }
.detail table.multi th, .detail table.multi td { width: auto; text-align: right; white-space: nowrap; }
.detail table.multi th:first-child { text-align: left; }
.detail table.pv { max-width: 320px; }
.detail table.facts { max-width: 420px; margin-bottom: 4px; }
.detail h2, .detail h3 { margin: 16px 0 0; font-size: 14px; padding: 0; border: 0; }
.detail h1 .h1-sub { display: block; margin-top: 2px; font-size: 13px; font-weight: 400; color: var(--muted); }
/* 同名商品・発売日が近い商品へのリンク一覧 */
.rel-list { list-style: none; margin-top: 6px; font-size: 13px; }
.rel-list li { padding: 6px 0; border-bottom: 1px solid var(--line); }
.rel-list a { color: var(--accent); }
.rel-list .rel-meta { display: block; font-size: 11px; color: var(--muted); }
.detail details { margin-top: 10px; font-size: 13px; }
.detail details summary { cursor: pointer; color: var(--accent); }
.detail blockquote { border-left: 3px solid var(--accent); margin: 12px 0; padding: 8px 14px;
  color: var(--text); background: var(--bg); border-radius: 4px; font-size: 14px; }
.detail .source { font-size: 12px; color: var(--muted); margin-top: 4px; }
.detail .warn { font-size: 12px; color: var(--muted); margin-top: 2px; }
.detail .note { font-size: 12px; color: var(--muted); margin-top: 6px; }
.tags { display: flex; gap: 6px; flex-wrap: wrap; margin: 8px 0; }
.tags span { font-size: 11px; border: 1px solid var(--line); border-radius: 4px; padding: 1px 6px; }
.searchbox { margin: 16px 0; }
.searchbox input { width: 100%; font-size: 14px; padding: 10px 12px; border-radius: 8px;
  border: 1px solid var(--line); background: var(--card); color: var(--text); font-family: inherit; }
footer { max-width: 980px; margin: 0 auto; padding: 16px; color: var(--muted); font-size: 12px;
  border-top: 1px solid var(--line); }
.about { max-width: 980px; margin: 40px auto 0; padding: 20px 16px 0; border-top: 1px solid var(--line);
  color: var(--muted); font-size: 13px; line-height: 1.9; }
.about h2 { font-size: 14px; border-left-width: 3px; margin-bottom: 8px; color: var(--text); }
.about p { margin-top: 8px; }
.about a { color: var(--accent); }
.empty { color: var(--muted); font-size: 14px; padding: 12px 0; }
/* 2026-11-18 カードのカテゴリアイコン(ドット絵32px)。左にアイコン、右に今までの中身。32マスの倍数で出すと点がそろう */
.item:has(> .cat-icon) { display: grid; grid-template-columns: auto minmax(0, 1fr); column-gap: 10px; align-items: start; }
.item > .cat-icon { grid-column: 1; grid-row: 1 / span 5; width: 48px; height: 48px; image-rendering: pixelated; }
.item:has(> .cat-icon) > :not(.cat-icon) { grid-column: 2; min-width: 0; }
.item:has(> .cat-icon) .badge { justify-self: start; }
.item:has(> .cat-icon) .review-badge { justify-self: start; }
@media (min-width: 700px) { .item > .cat-icon { width: 64px; height: 64px; } }
.item .review-badge { display: inline-block; margin-top: 4px; font-size: 10px; color: var(--accent);
  border: 1px solid var(--accent); border-radius: 4px; padding: 0 5px; }
.review-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(160px, 1fr));
  gap: 10px; margin-top: 8px; }
.review-card { display: block; background: var(--card); border: 1px solid var(--line);
  border-radius: 10px; overflow: hidden; text-decoration: none; color: inherit; }
.review-card:hover { border-color: var(--accent); }
.review-card img { width: 100%; height: 110px; object-fit: cover; display: block; background: var(--line); }
.review-card .rc-body { padding: 8px 10px; }
.review-card .rc-t { font-size: 12.5px; font-weight: 600; display: -webkit-box;
  -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden; line-height: 1.4; }
.review-card .rc-date { color: var(--muted); font-size: 11px; margin-top: 4px; }
.detail .review-grid { margin-top: 4px; }
@media (max-width: 480px) {
  .review-grid { grid-template-columns: repeat(2, 1fr); }
}
/* 手動のAdSense広告枠(Auto adsは使わない)。設定が空の間は何も出力しない。
   width:100%指定必須: グリッドやflexの中で幅が0に潰れるとAdSenseが配信に失敗する。
   overflow:hiddenは付けない。未充填だけ畳む */
.ad-slot { width: 100%; max-width: 960px; margin: 16px auto; background: var(--card);
  border: 1px solid var(--line); border-radius: 10px; padding: 12px; text-align: center; }
.ad-slot:has(ins[data-ad-status="unfilled"]) { display: none; }
/* カード一覧(.grid)の中に差し込まれる枠は、カード1枚ぶんのマス(列幅)を使う */
.grid > .ad-slot { max-width: none; margin: 0; }
/* 定番(2026-12-29から。会社別ページの末尾の節・商品ページの価格の記録) */
.regular-menu { margin-top: 28px; }
.regular-menu h2 { font-size: 17px; margin: 0 0 6px; }
.regular-menu .lead { color: var(--muted); font-size: 13px; margin-bottom: 4px; }
.regular-menu h3 { font-size: 15px; margin: 18px 0 8px; padding-left: 8px; border-left: 4px solid var(--line); }
.detail table.price-history { max-width: 420px; margin-bottom: 4px; }
"""


def build_css() -> str:
    accent = CONFIG.get("site_accent") or "#6A3FA0"
    accent_dark = CONFIG.get("site_accent_dark") or "#C7A6EE"
    light = "\n".join(f"  --{c['slug']}: {c['color']};" for c in CHAINS)
    dark = "\n".join(f"    --{c['slug']}: {c.get('color_dark') or c['color']};" for c in CHAINS)
    per_chain = "".join(
        f'.chain-group[data-chain="{c["slug"]}"] h3 {{ border-color: var(--{c["slug"]}); }}\n'
        f'.item[data-chain="{c["slug"]}"] .badge {{ background: var(--{c["slug"]}); }}\n'
        for c in CHAINS)
    # ダークモードではチェーン色を明るくしているので、バッジの文字は白ではなく暗い色にして読めるようにする
    badge_dark = "@media (prefers-color-scheme: dark) { .item .badge, .chain-badge { color: #0e1520; } }\n"
    return (CSS.replace("__ACCENT__", accent).replace("__ACCENT_DARK__", accent_dark).replace("__CHAIN_VARS_LIGHT__", light)
            .replace("__CHAIN_VARS_DARK__", dark) + per_chain + badge_dark)


# カード一覧の中に差し込む広告枠の間隔と、1ページ全体での上限(ヘッダー下の1枠は別)。
# SORT_JSがこの値を使うので、変えるとJSも変わる(コンビニポチと同じ仕組み)
ADS_EVERY = 12
ADS_MAX_PER_GRID = 3


def render_ad_slot() -> str:
    """手動設置のディスプレイ広告ユニット。

    adsense_client_id / adsense_ad_slot のどちらかが未設定なら何も出さない。
    サーバー側でHTMLに置くのはヘッダー下と商品ページの枠だけ。カード一覧(.grid)の
    中の枠は、並び替え・絞り込みのたびに位置が変わるのでSORT_JSが差し込む
    (render_ad_template参照)。push(読み込み)は枠ごとのインラインscriptではなく、
    ページ下部のAD_JS(syncAds)がまとめて行う。
    data-ad-formatはrectangle(autoだと縦長の広告が来る)
    """
    ad_slot = CONFIG.get("adsense_ad_slot", "")
    adsense_id = CONFIG.get("adsense_client_id", "")
    if not ad_slot or not adsense_id:
        return ""
    return f"""<div class="ad-slot">
<ins class="adsbygoogle"
     style="display:block"
     data-ad-client="{esc(adsense_id)}"
     data-ad-slot="{esc(ad_slot)}"
     data-ad-format="rectangle"
     data-full-width-responsive="true"></ins>
</div>"""


def render_ad_template() -> str:
    """SORT_JSがカード一覧に差し込む広告枠の雛形。広告未設定なら空(=JSは何も差し込まない)。

    <template>の中身はDOMに入らないので、これ自体はpushされない。
    JS無効・検索エンジンにはカードだけが全件見える"""
    ad = render_ad_slot()
    return f'<template id="ad-template">{ad}</template>' if ad else ""


# 広告のpush(AdSenseへ読み込みを依頼する)をまとめて行う。広告が設定されているページだけに入る。
# 一度pushした<ins>は再利用できないので、印(dataset.pushed)を付けて二重pushを防ぐ。
# 隠れている枠は幅0で失敗し、あとで表示しても二度と入らないので、adsbygoogleクラスを
# 外してAdSenseの対象から除外しておく(次のsyncAdsで表示中なら戻してpushする)
AD_JS = """
<script>
function syncAds() {
  document.querySelectorAll("ins[data-ad-slot]").forEach(function (ins) {
    if (ins.dataset.pushed) return;
    if (ins.offsetParent === null) {
      ins.classList.remove("adsbygoogle");
      return;
    }
    ins.classList.add("adsbygoogle");
    ins.dataset.pushed = "1";
    (window.adsbygoogle = window.adsbygoogle || []).push({});
  });
}
syncAds();
</script>
"""


def updated_label(now: datetime.datetime | None = None) -> str:
    """トップの「最終更新: 2026年10月14日 07:37」。電書・家電・林檎ポチと同じ書式(日本時間)。
    トップページだけに出す(全ページに入れると、毎日すべてのページのファイルが変わってしまう)。"""
    now = now or datetime.datetime.now(JST)
    return f"最終更新: {now.strftime('%Y年%m月%d日 %H:%M')}"


def page_shell(title: str, description: str, body: str, canonical: str, extra_head: str = "",
               header_ad: bool = False, header_note: str = "", is_top: bool = False) -> str:
    ranking_footer_link = ' ｜ <a href="/ranking/">アクセスランキング</a>' if RANKING else ""
    site_url = CONFIG.get("site_url", "")
    # トップページのtitleは、サイト名のあとに説明を添える(姉妹サイトと同じ「名前｜説明」の形)
    page_title = (f'{esc(title)}｜{esc(CONFIG["site_title"])}' if title != CONFIG["site_title"]
                  else esc(CONFIG.get("top_title") or title))

    ga_id = CONFIG.get("ga_measurement_id")
    ga_tag = ""
    if ga_id:
        ga_tag = (
            f'<script async src="https://www.googletagmanager.com/gtag/js?id={esc(ga_id)}"></script>\n'
            "<script>window.dataLayer=window.dataLayer||[];function gtag(){dataLayer.push(arguments);}"
            f"gtag('js',new Date());gtag('config','{esc(ga_id)}');</script>"
        )

    adsense_id = CONFIG.get("adsense_client_id", "")
    adsense_tag = (
        '<script async src="https://pagead2.googlesyndication.com/pagead/js/'
        f'adsbygoogle.js?client={esc(adsense_id)}" crossorigin="anonymous"></script>'
        if adsense_id else ""
    )
    header_ad_html = render_ad_slot() if header_ad else ""
    ad_js = AD_JS if adsense_id and CONFIG.get("adsense_ad_slot") else ""

    # 見出しの左に置くポチシリーズ共通のアイコン。画像が置かれていなければ何も出さない
    logo_img = (
        '<img src="/assets/logo.png" alt="" width="44" height="44">'
        if has_asset("logo.png") else ""
    )
    icon_tags = []
    if has_asset("favicon.png"):
        # Googleの検索結果に出るファビコンは48pxの倍数が必要(32pxだと地球儀になる。
        # コンビニポチで2026-10-07に判明)。favicon.png は96px。sizes を明示する
        icon_tags.append('<link rel="icon" type="image/png" sizes="96x96" href="/assets/favicon.png">')
    if has_asset("apple-touch-icon.png"):
        icon_tags.append('<link rel="apple-touch-icon" href="/assets/apple-touch-icon.png">')
    ogp_tags = []
    if has_asset("ogp.jpg"):
        ogp_tags = [
            f'<meta property="og:image" content="{esc(site_url)}assets/ogp.jpg">',
            '<meta property="og:image:width" content="1200">',
            '<meta property="og:image:height" content="630">',
            '<meta name="twitter:card" content="summary_large_image">',
        ]

    related = CONFIG.get("related_sites") or []
    links = "\n".join(
        f'<a href="{esc(s["url"])}">{esc(s["name"])}'
        + (f'<span class="lbl"> {esc(s["desc"])}</span>' if s.get("desc") else "")
        + "</a>"
        for s in related
    )
    related_html = f'<nav class="sites"><span class="lbl">関連サイト</span>\n{links}\n</nav>' if related else ""

    # 広告・解析の開示文(実際に使っているものだけ書く)
    if adsense_id and ga_id:
        disclosure = "当サイトはGoogle AdSenseを掲載し、Googleアナリティクスを使っています。いずれもCookieを使うことがあります。"
    elif ga_id:
        disclosure = "当サイトはアクセス解析（Googleアナリティクス）を使っています。Cookieを使うことがあります。"
    else:
        disclosure = ""
    disclosure_line = disclosure + "\n" if disclosure else ""

    site_name_link = f'<a href="/">{logo_img}{esc(CONFIG["site_title"])}</a>'
    site_name_html = f"<h1>{site_name_link}</h1>" if is_top else f'<div class="site-name">{site_name_link}</div>'

    out = f"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{page_title}</title>
<meta name="description" content="{esc(description)}">
<link rel="canonical" href="{esc(canonical)}">
{ga_tag}
{adsense_tag}
{chr(10).join(icon_tags)}
<meta property="og:type" content="website">
<meta property="og:title" content="{page_title}">
<meta property="og:description" content="{esc(description)}">
<meta property="og:url" content="{esc(canonical)}">
<meta property="og:site_name" content="{esc(CONFIG['site_title'])}">
<meta property="og:locale" content="ja_JP">
{chr(10).join(ogp_tags)}
<style>{build_css()}{RANKING_CSS if RANKING else ''}</style>
{extra_head}
</head>
<body>
<header>
{site_name_html}
<p>{esc(CONFIG["site_description"])}{(" ｜ " + esc(header_note)) if header_note else ""}</p>
</header>
{header_ad_html}
<main>
{body}
</main>
<footer>
価格は各社の希望小売価格（税別）です。最新の情報は各社公式サイトでご確認ください。
当サイトは{esc(CHAIN_LIST_TEXT)}各社とは関係のない非公式サイトです。
{disclosure_line}｜ <a href="/archive/">発売月別アーカイブ</a>{ranking_footer_link}
{related_html}
{SERIES_INDEX_HTML}
</footer>
{ad_js}
</body>
</html>
"""
    if adsense_id:
        # AdSenseダッシュボードではvignette(全画面)広告をサブドメイン単位で無効化
        # できないため、リンクごとにdata-google-vignette="false"を付ける
        out = re.sub(r'<a (?![^>]*data-google-vignette)', '<a data-google-vignette="false" ', out)
    return out


# 広告の配置計算。DOMに触れない純粋関数(テストからnodeで単体実行する)。
# counts: グリッドごとの「見えているカード数」(見えていないグリッドは0)
# 返り値: グリッドごとの、広告を差し込む位置(その位置のカードの直前)の配列
AD_PLAN_JS = """
function computeAdPlan(counts, every, max) {
  var eligible = [];
  counts.forEach(function (n, i) { if (n > every) eligible.push(i); });
  var chosen = eligible;
  if (eligible.length > max) {
    chosen = [];
    for (var k = 0; k < max; k++) chosen.push(eligible[Math.floor(k * eligible.length / max)]);
  }
  var perGrid = Math.max(1, Math.floor(max / (chosen.length || 1)));
  var left = max;
  var plan = counts.map(function () { return []; });
  chosen.forEach(function (gi) {
    var placed = 0;
    for (var i = every; i < counts[gi] && left > 0 && placed < perGrid; i += every) {
      plan[gi].push(i);
      left--;
      placed++;
    }
  });
  return plan;
}
"""



SORT_JS = """
<script>
__AD_PLAN__(function () {
  // チェーンごとのグループ(.chain-group)内でだけ並び替える。絞り込みはカード単位・グループ単位で隠す
  var grids = Array.prototype.slice.call(document.querySelectorAll('[data-sortable]'));
  if (!grids.length) return;
  var select = document.getElementById('sort-select');
  var chainSel = document.getElementById('chain-filter');
  // 広告枠。サーバー側はグリッドに枠を置かず、並び替え・絞り込みのたびにここで差し込み直す。
  // 雛形(#ad-template)が無ければ(広告未設定・非対応ブラウザ)何もしない
  var AD_EVERY = __ADS_EVERY__;
  var AD_MAX = __ADS_MAX__;
  var adTpl = document.getElementById('ad-template');
  function placeAds() {
    var proto = adTpl && adTpl.content && adTpl.content.firstElementChild;
    if (!proto) return;
    // 広告枠(.ad-slot)は、表示済みの広告を読み込み直さないよう、DOMから外さない。
    // 並べ替えで動かすのはカード(.item)だけ。枠をDOMから外すのは、下の「余った枠を捨てる」1か所だけ。
    // 必要な枠数が今の枠数と同じなら枠はそのまま、足りない分だけ新規に作る(pushは新しい枠だけ)。
    // 見えていないグリッドの枠は触らず残しておき、再表示されたら再利用する
    var allItems = function (g) { return Array.prototype.slice.call(g.querySelectorAll('.item')); };
    // 販売状況の絞り込みで隠れたカードは数えない
    var visibleItems = function (g) {
      return allItems(g).filter(function (el) { return el.style.display !== 'none'; });
    };
    var shown = grids.map(function (g) { return g.offsetParent !== null; });
    var counts = grids.map(function (g, i) { return shown[i] ? visibleItems(g).length : 0; });
    var plan = computeAdPlan(counts, AD_EVERY, AD_MAX);
    grids.forEach(function (grid, gi) {
      if (!shown[gi]) return;
      var pos = plan[gi];
      var slots = Array.prototype.filter.call(grid.children, function (el) {
        return el.classList.contains('ad-slot');
      });
      while (slots.length > pos.length) {
        var extra = slots.pop();
        extra.parentNode.removeChild(extra);
      }
      while (slots.length < pos.length) {
        var fresh = proto.cloneNode(true);
        grid.appendChild(fresh);
        slots.push(fresh);
      }
      if (!slots.length) return;
      var put = function (el, ref) {
        if (el.classList.contains('ad-slot')) return;
        if (ref) grid.insertBefore(el, ref); else grid.appendChild(el);
      };
      var vis = visibleItems(grid);
      var hidden = allItems(grid).filter(function (el) { return vis.indexOf(el) < 0; });
      var from = 0;
      pos.forEach(function (p, j) {
        for (var k = from; k < p; k++) put(vis[k], slots[j]);
        from = p;
      });
      for (var k = from; k < vis.length; k++) put(vis[k], null);
      hidden.forEach(function (el) { put(el, null); });
    });
  }
  function apply() {
    var mode = select ? select.value : 'date';
    var chain = chainSel ? chainSel.value : 'all';
    grids.forEach(function (grid) {
      var items = Array.prototype.slice.call(grid.querySelectorAll('.item'));
      items.sort(function (a, b) {
        if (mode === 'kcal') {
          return parseFloat(b.dataset.kcal || '-1') - parseFloat(a.dataset.kcal || '-1');
        }
        return (b.dataset.date || '').localeCompare(a.dataset.date || '');
      });
      var visible = 0;
      items.forEach(function (el) {
        grid.appendChild(el);
        var show = chain === 'all' || el.dataset.chain === chain;
        el.style.display = show ? '' : 'none';
        if (show) visible++;
      });
      var cnt = document.getElementById('item-count');
      if (cnt) cnt.textContent = visible;
    });
    placeAds();
    // 初回はページ末尾のAD_JSがpushするので、まだ無ければ何もしない
    if (window.syncAds) window.syncAds();
  }
  if (select) select.addEventListener('change', apply);
  if (chainSel) chainSel.addEventListener('change', apply);
  apply();
})();
</script>
""".replace("__AD_PLAN__", AD_PLAN_JS).replace("__ADS_EVERY__", str(ADS_EVERY)).replace("__ADS_MAX__", str(ADS_MAX_PER_GRID))




def render_flat(items: list[dict], sortable: bool = True) -> str:
    """商品を発売日の新しい順に並べた1本の一覧(見出しで分けない)。広告枠はSORT_JSが差し込む。"""
    attr = " data-sortable" if sortable else ""
    ordered = sorted(items, key=lambda it: (sort_date(it), it.get("name") or ""), reverse=True)
    cards = "\n".join(render_card(it) for it in ordered)
    return f'<div class="grid"{attr}>\n{cards}\n</div>'


SEARCH_JS = """
<script>
(function () {
  var box = document.getElementById('search-input');
  var results = document.getElementById('search-results');
  if (!box || !results) return;
  var index = null;
  function esc(v) {
    return String(v == null ? '' : v).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  function safeUrl(u) {
    u = String(u == null ? '' : u);
    return (/^(https?:\\/\\/|\\/)/.test(u) && u.indexOf('//') !== 0) ? u : '#';
  }
  box.addEventListener('input', function () {
    var q = box.value.trim();
    if (!q) { results.innerHTML = ''; return; }
    function render() {
      var lower = q.toLowerCase();
      var hits = index.filter(function (it) {
        return it.n.toLowerCase().indexOf(lower) !== -1;
      }).slice(0, 50);
      results.innerHTML = hits.map(function (it) {
        return '<a class="item" data-chain="' + esc(it.c) + '" href="' + esc(safeUrl(it.u)) + '">' +
          '<div class="badge">' + esc(it.cn) + '</div><div class="t">' + esc(it.n) +
          '</div><div class="meta">' + esc(it.d || '') + '</div></a>';
      }).join('');
    }
    if (index) { render(); return; }
    fetch('/search-index.json').then(function (r) { return r.json(); }).then(function (data) {
      index = data; render();
    });
  });
})();
</script>
"""


def build_search_index(items: list[dict]) -> list[dict]:
    ordered = sorted(items, key=lambda it: sort_date(it), reverse=True)
    return [
        {
            "n": it["name"],
            "u": "/" + item_url(it),
            "c": it["chain"],
            "cn": CHAIN_NAME.get(it["chain"], it["chain"]),
            "d": (launch_text(it) + "発売") if launch_text(it) else ("定番" if is_regular(it) else ""),
        }
        for it in ordered
    ]


def filter_bar() -> str:
    """並び替えと会社の絞り込み。[data-sortable]の外に置く。"""
    chain_opts = "".join(f'<option value="{esc(c["slug"])}">{esc(c["name"])}</option>' for c in CHAINS)
    return f"""<div class="sort-bar">
<label>並び替え: <select id="sort-select"><option value="date">発売日順</option>
<option value="kcal">カロリー順</option></select></label>
<label>絞り込み: <select id="chain-filter"><option value="all">すべて</option>{chain_opts}</select></label>
</div>"""


def render_grid_page(title: str, description: str, items: list[dict], canonical: str,
                     review_chain: str | None = None, empty_text: str = "商品がありません。",
                     seo_title: str | None = None, extra_head: str = "",
                     crumbs: list[tuple[str, str]] | None = None, after_body: str = "") -> str:
    """title は見出し(h2)に使う。seo_title を渡すと <title> だけをそちらにする。
    after_body: 一覧の後ろに足す節(会社別ページの定番。並び替え・絞り込みの対象にしない)。"""
    after = (after_body + "\n") if after_body else ""   # 無いときは従来の出力と完全に一致させる
    head_title = seo_title or title
    # crumbs: パンくずの trail（JSON-LD と同じもの）。渡すと見えるパンくずをタイトルの下に出す
    nav = breadcrumb_nav(crumbs) if crumbs else ""
    navline = (nav + "\n") if nav else ""   # パンくずが無いページでは空白行も出さない（従来の出力と完全一致させる）
    reviews_section = render_review_cards("ネタフルの最新レビュー", latest_reviews(review_chain, 5))
    if not items:
        body = f"<h1 class=\"page-title\">{esc(title)}</h1>{nav}<p class='empty'>{esc(empty_text)}</p>\n{after}{reviews_section}"
        return page_shell(head_title, description, body, canonical, extra_head=extra_head)
    body = f"""<h1 class="page-title">{esc(title)} (<span id="item-count">{len(items)}</span>件)</h1>
{navline}{filter_bar()}
{render_flat(items)}
{render_ad_template()}
{SORT_JS}
{after}{reviews_section}"""
    return page_shell(head_title, description, body, canonical, extra_head=extra_head, header_ad=True)


def render_regular_section(items: list[dict]) -> str:
    """会社別ページの末尾の「定番（N品）」。カテゴリ(明星の公式の分類。無い会社は「カップ麺」)ごとに名前順。
    公式の一覧から消えた定番は各カテゴリの後ろに並べる。"""
    if not items:
        return ""
    groups: dict[str, list[dict]] = {}
    for it in items:
        groups.setdefault(it.get("category") or "カップ麺", []).append(it)
    parts = []
    for name in sorted(groups):
        group = sorted(groups[name], key=lambda it: (it.get("on_list") is False, nfkc(it.get("name")),
                                                      str(it["product_id"])))
        parts.append(f'<h3>{esc(name)}（{len(group)}品）</h3>\n<div class="grid">\n'
                     + "\n".join(render_card(it) for it in group) + "\n</div>")
    return (f'<section class="regular-menu" id="regular">\n<h2>定番（{len(items)}品）</h2>\n'
            '<p class="lead">新商品として記録していない、公式サイトの商品一覧にあるカップ麺です。'
            '記録を始めた日から、価格の変わった日と公式サイトへの掲載を残しています。</p>\n'
            + "\n".join(parts) + "\n</section>")


def render_about() -> str:
    about = CONFIG.get("about") or []
    if not about:
        return ""
    link = '<a href="https://netaful.jp/">ネタフル</a>'
    paras = "\n".join(f"<p>{esc(x).replace('{{ネタフル}}', link)}</p>" for x in about)
    return f'<section class="about"><h2>{esc(CONFIG["site_title"])}について</h2>\n{paras}\n</section>'


# --- アクセスランキング(直近7日) ---------------------------------------------
# 集計は別サービス。ここでは data/access_ranking.json(scripts/access_ranking.py が保存)を読むだけで、
# ネットワークには行かない。表示回数は画面に出さない。ranking_url が空・データ無し・古い・
# 突き合わせて0件のときは、トップの欄もランキングページもフッターのリンクも出さない。
RANKING_TOP_LIMIT = 5
RANKING_PAGE_LIMIT = 20
# 順位表示のCSS。ランキングが有効なときだけ出す(無効時は全ページの出力を従来と完全に一致させる)
RANKING_CSS = ".item .rank-no { font-size: 12px; font-weight: 700; color: var(--accent); margin-bottom: 2px; }\n"
# トップのランキング枠で、5件目のカードと「もっと見る」の間を空ける（オーナー要望 2026-12-10）
RANKING_CSS += ".ranking-more { margin-top: 20px; }\n"
RANKING: list[tuple[int, dict]] = []   # main() が set_ranking() で設定する [(順位, 商品), ...]
RANKING_PERIOD = ""


def set_ranking(entries: list[tuple[int, dict]], period: str = "") -> None:
    global RANKING, RANKING_PERIOD
    RANKING, RANKING_PERIOD = list(entries), period


def build_ranking(items: list[dict], now: datetime.datetime | None = None, path: Path | None = None):
    """保存済みランキングを、実在する個別商品ページだけに絞って [(順位, 商品), ...] と期間表記を返す。
    実在しないパスは落とし、順位は詰め直す。"""
    saved = access_ranking.load_saved(path or access_ranking.RANKING_PATH, now)
    valid = {"/" + item_url(it): it for it in items}
    entries = access_ranking.match_items(saved, valid, RANKING_PAGE_LIMIT)
    return entries, (access_ranking.period_label(saved) if saved and entries else "")


def render_ranking_top() -> str:
    if not RANKING:
        return ""
    cards = "\n".join(render_card(it, rank) for rank, it in RANKING[:RANKING_TOP_LIMIT])
    return f"""<h2>よく見られている商品（直近7日）</h2>
<div class="grid">
{cards}
</div>
<p class="ranking-more"><a href="/ranking/">ランキングをもっと見る →</a></p>"""


def render_ranking_page() -> str:
    cards = "\n".join(render_card(it, rank) for rank, it in RANKING[:RANKING_PAGE_LIMIT])
    site_url = CONFIG.get("site_url", "")
    body = f"""<h1 class="page-title">よく見られている商品ランキング（直近7日）</h1>
<p class="empty">{esc(RANKING_PERIOD)}に、このサイトでよく見られたページです。毎日更新しています。</p>
<div class="grid">
{cards}
</div>"""
    return page_shell("アクセスランキング（直近7日）",
                       f"{RANKING_PERIOD}に、カップ麺ポチでよく見られた商品のランキングです。毎日更新しています。",
                       body, site_url + "ranking/",
                       extra_head=breadcrumb_ld([(CONFIG["site_title"], site_url), ("アクセスランキング", site_url + "ranking/")]),
                       header_ad=True)


def render_top(items: list[dict]) -> str:
    """トップ: 発売日の新しい順に並べた1本の一覧。見出しで分けず、未来の発売日の商品も同じ一覧の先頭に並ぶ。"""
    site_url = CONFIG.get("site_url", "")
    search_html = """<div class="searchbox"><input id="search-input" type="search"
placeholder="商品名で検索（例: カップヌードル、どん兵衛、焼そば）"></div>
<div class="grid" id="search-results"></div>"""
    company_links = "\n".join(
        f'<a href="/companies/{c["slug"]}/">{esc(c["name"])}</a>' for c in CHAINS
    )
    if items:
        list_section = f"""<h2>カップ麺の新商品 (<span id="item-count">{len(items)}</span>件)</h2>
{filter_bar()}
{render_flat(items)}
{render_ad_template()}
{SORT_JS}"""
    else:
        list_section = "<h2>カップ麺の新商品</h2><p class='empty'>まだ記録がありません。</p>"
    ranking_html = render_ranking_top()
    ranking_block = (ranking_html + "\n") if ranking_html else ""   # 無いときは出力を従来と完全に一致させる

    body = f"""<div class="chainlist">
{company_links}
</div>
<h2>商品名で検索</h2>
{search_html}
{SEARCH_JS}
{ranking_block}{list_section}
{render_review_cards("ネタフルの最新レビュー", latest_reviews(None, 6))}
<p><a href="/archive/">発売月ごとのアーカイブを見る →</a></p>
{render_about()}"""
    # 検索結果のサイト名。サブドメインは何も指定しないと親ドメインの「ネタフル」と表示されるので、
    # WebSite 構造化データでサイト名を伝える(コンビニポチで2026-10-07に判明した対処)
    site_name_ld = json.dumps({
        "@context": "https://schema.org",
        "@type": "WebSite",
        "name": CONFIG["site_title"],
        "alternateName": ["Cupmen Pochi", "カップ麺ポチ"],
        "url": site_url,
    }, ensure_ascii=False)
    return page_shell(
        CONFIG["site_title"], CONFIG["site_description"], body, site_url,
        extra_head=f'<script type="application/ld+json">{site_name_ld}</script>',
        header_ad=True,
        header_note=updated_label(),
        is_top=True,
    )


def month_label(m: str) -> str:
    return f"{m[:4]}年{int(m[5:7])}月"


def render_archive_index(items: list[dict]) -> str:
    by_month: dict[str, int] = {}
    for it in items:
        m = start_month(it)
        if m:
            by_month[m] = by_month.get(m, 0) + 1
    if not by_month:
        body = "<h1 class=\"page-title\">発売月別アーカイブ</h1><p class='empty'>まだ記録がありません。</p>"
    else:
        rows = "\n".join(
            f'<a href="/archive/{m}/">{month_label(m)}に発売<span class="n">{n}件</span></a>'
            for m, n in sorted(by_month.items(), reverse=True)
        )
        body = f"""<h1 class="page-title">発売月別アーカイブ ({len(items)}件)</h1>
<div class="monthlist">
{rows}
</div>"""
    site_url = CONFIG.get("site_url", "")
    return page_shell("発売月別アーカイブ", f"{CHAIN_LIST_TEXT}のカップ麺の新商品を、発売月ごとにまとめたアーカイブ",
                      body, site_url + "archive/",
                      extra_head=breadcrumb_ld([(CONFIG["site_title"], site_url), ("発売月別アーカイブ", site_url + "archive/")]))


def archive_month_breadcrumb_ld(month: str) -> str:
    """月別アーカイブ(/archive/YYYY-MM/)の BreadcrumbList。サイト名 > 発売月別アーカイブ > 月。"""
    site_url = CONFIG.get("site_url", "")
    return breadcrumb_ld([(CONFIG["site_title"], site_url), ("発売月別アーカイブ", site_url + "archive/"),
                          (f"{month_label(month)}に発売", site_url + f"archive/{month}/")])


def company_seo(chain_name: str, items: list[dict], n_regular: int = 0) -> tuple[str, str]:
    """会社別ページの <title>(サイト名の前の部分)と description。件数と新しい商品名は実データから組み立てる。
    n_regular: 定番の件数。1件以上なら description の末尾に足す(0なら従来と同じ文)。"""
    title, desc = _company_seo(chain_name, items)
    if n_regular:
        desc += f"定番{n_regular}品の価格の記録も掲載。"
    return title, desc


def _company_seo(chain_name: str, items: list[dict]) -> tuple[str, str]:
    title = f"{chain_name}のカップ麺の新商品一覧（発売日順）"
    if not items:
        return title, f"{chain_name}のカップ麺の新商品の一覧。発売日・価格・カロリーの記録"
    newest = sorted(items, key=lambda it: (sort_date(it), it.get("name") or ""), reverse=True)
    facts = ["発売日"]
    if any(it.get("price_excl_tax") is not None for it in items):
        facts.append("価格")
    if any((it.get("nutrition") or {}).get("kcal") is not None for it in items):
        facts.append("カロリー")
    if any(set((it.get("nutrition") or {}).keys()) - {"kcal", "other"} for it in items):
        facts.append("栄養成分")
    tail = "・".join(facts) + "を掲載。"
    desc = ""
    for n in (3, 2, 1):  # 120字程度に収まるまで、載せる商品名を減らす
        names = "".join(f"「{it['name']}」" for it in newest[:n])
        desc = f"{chain_name}のカップ麺の新商品{len(items)}件を発売日順に記録。新しい順に{names}など。{tail}"
        if len(desc) <= 120:
            break
    return title, desc


def render_companies_top() -> str:
    links = "\n".join(f'<a href="/companies/{c["slug"]}/">{esc(c["name"])}</a>' for c in CHAINS)
    body = f'<h1 class="page-title">メーカー一覧</h1><div class="chainlist">{links}</div>'
    site_url = CONFIG.get("site_url", "")
    return page_shell("メーカー一覧", f"{CHAIN_LIST_TEXT}のカップ麺の新商品一覧", body,
                      site_url + "companies/",
                      extra_head=breadcrumb_ld([(CONFIG["site_title"], site_url), ("メーカー一覧", site_url + "companies/")]))


NUTRITION_LABELS = [
    ("kcal", "熱量", "kcal"), ("protein_g", "たんぱく質", "g"),
    ("fat_g", "脂質", "g"), ("carbs_g", "炭水化物", "g"),
    ("sugar_g", "　糖類", "g"), ("fiber_g", "　食物繊維", "g"),
    ("salt_g", "食塩相当量", "g"),
]
# 「ほか」の項目がこの数以下ならそのまま表に並べ、超えたら折りたたむ
OTHER_INLINE_MAX = 5


def _nutrition_rows(nut: dict) -> list[tuple[str, str]]:
    rows = []
    for key, label, unit in NUTRITION_LABELS:
        v = nut.get(key)
        if v is not None:
            s = f"{v:g}"
            if unit == "g" and "." not in s:
                s += ".0"  # 公式の表記(8.0g)に合わせる
            rows.append((label, f"{s}{unit}"))
    return rows


def link_html(label: str, url: str | None) -> str:
    url = safe_http_url(url)
    if not url:
        return esc(label)
    return f'<a href="{esc(url)}" target="_blank" rel="noopener">{esc(label)}</a>'


def nutrition_note_html(item: dict) -> str:
    """kcalしか公表されていないという断り書きは表を見れば分かるので出さない。"""
    note = item.get("nutrition_note") or ""
    if not note or ("kcal" in note and "のみ" in note):
        return ""
    return f"<p class='note'>{esc(note.rstrip('。'))}。</p>"


def render_nutrition(item: dict) -> str:
    nut = item.get("nutrition")
    if not nut:
        src = item.get("nutrition_source") or {}
        link = f"公式サイトでご確認ください：{link_html(src.get('label') or '公式サイト', src.get('url'))}" if src.get("url") else ""
        return f"<h2>栄養成分</h2><p class='note'>栄養成分は未取得です。{link}</p>"
    variants = item.get("nutrition_variants") or []
    note = nutrition_note_html(item)
    if len(variants) > 1:
        only_kcal = all({k for k, v in (x["nutrition"] or {}).items() if v is not None and k != "other"} <= {"kcal"}
                        for x in variants)
        if only_kcal:
            rows = "".join(f"<tr><th>{esc(x.get('label') or '標準')}</th><td>{x['nutrition']['kcal']:g}kcal</td></tr>"
                           for x in variants)
            return (f"<h2>栄養成分</h2><table>{rows}</table>{note}")
        parsed = [(v.get("label") or "標準", _nutrition_rows(v["nutrition"])) for v in variants]
        row_labels: list[str] = []
        for _, rows in parsed:
            for lb, _v in rows:
                if lb not in row_labels:
                    row_labels.append(lb)
        head = "<tr><th></th>" + "".join(f"<th>{esc(lb)}</th>" for lb, _ in parsed) + "</tr>"
        body_rows = ""
        for rl in row_labels:
            cells = "".join(f"<td>{esc(dict(rows).get(rl, '－'))}</td>" for _, rows in parsed)
            body_rows += f"<tr><th>{esc(rl)}</th>{cells}</tr>"
        return (f"<h2>栄養成分</h2><div class='tablewrap'><table class='multi'>{head}{body_rows}</table></div>"
                f"{note}")
    trs = "".join(f"<tr><th>{esc(label)}</th><td>{esc(val)}</td></tr>" for label, val in _nutrition_rows(nut))
    other = nut.get("other") or {}
    inline_rows, details = "", ""
    if other:
        rows = "".join(f"<tr><th>{esc(k)}</th><td>{esc(v)}</td></tr>" for k, v in other.items())
        if len(other) <= OTHER_INLINE_MAX:
            inline_rows = rows
        else:
            details = (f"<details><summary>そのほかの栄養成分（{len(other)}項目）を見る</summary>"
                       f"<table>{rows}</table></details>")
    label = item.get("nutrition_label") or (variants[0].get("label") if variants else None) or ""
    head = f"<h2>栄養成分{('（' + esc(label) + '）') if label else ''}</h2>"
    return (f"{head}<table>{trs}{inline_rows}</table>{details}{note}")



def render_allergen_guidance(item: dict) -> str:
    """アレルゲン情報は転記して表示しない(2026-12-04 オーナー決定)。公式への案内だけを出す。

    誤りが食べた人の体に直結する情報なので、値は公式サイトで確認してもらう。
    データの収集自体は続けている(表示だけの変更)。
    """
    url = (CHAIN_OFFICIAL.get(item["chain"]) or {}).get("url")
    src = item.get("official_url") or url
    if src:
        return ("<h2>アレルゲン</h2><p class='note'>アレルゲンは公式サイトでご確認ください："
                f"{link_html('公式の商品ページ', src)}</p>")
    return "<h2>アレルゲン</h2><p class='note'>アレルゲンは公式サイトでご確認ください。</p>"


def seo_title(item: dict, note: str = "") -> str:
    """note は同じ名前の商品と区別する補足(同名がなければ空)。「」の直後に全角かっこで入れる。"""
    chain_name = CHAIN_NAME.get(item["chain"], item["chain"])
    nut = item.get("nutrition") or {}
    if is_regular(item) and not item.get("launch_date"):
        facts = "価格・カロリー" if nut.get("kcal") is not None else "価格・内容量"
    else:
        facts = "発売日・カロリー・価格" if nut.get("kcal") is not None else "発売日・価格・内容量"
    suffix = f"（{note}）" if note else ""
    return f"{chain_name}「{item['name']}」{suffix}の{facts}"


def seo_description(item: dict, note: str = "") -> str:
    chain_name = CHAIN_NAME.get(item["chain"], item["chain"])
    nut = item.get("nutrition") or {}
    suffix = f"（{note}）" if note else ""
    bits = [f"{chain_name}のカップ麺「{item['name']}」{suffix}"]
    if launch_text(item):
        bits.append(f"{launch_text(item)}発売")
    elif is_regular(item):
        bits.append("定番")
    if nut.get("kcal") is not None:
        bits.append(f"{nut['kcal']:g}kcal")
    price = fmt_price(item)
    if price:
        bits.append(price)
    return ("、".join(bits) + "。")[:200]


def render_notes(item: dict) -> str:
    """商品ごとに読む意味がある補足だけ。サイト全体の説明はフッターとaboutにある。"""
    notes = []
    if item.get("launch_month") and not item.get("launch_date"):
        notes.append("発売日は月までしか公表されていないため、月で表示しています。")
    if item.get("ec_only"):
        notes.append("公式オンラインショップ限定の商品です。")
    if is_regular(item):
        since = fmt_date(item.get("regular_since"))
        notes.append(f"定番として記録しています。記録を始めた日（{since}）から、毎日の巡回で公式サイトの商品一覧への"
                     "掲載と価格を確認しています。記録を始めた日は発売日ではありません。")
        if item.get("on_list") is False:
            notes.append("掲載終了は、公式サイトの商品一覧から消えたことを2回続けて確認した日です。"
                         "店頭ではまだ販売していることもあります。")
    return "".join(f"<p class='note'>{n}</p>" for n in notes)


def render_sources(item: dict) -> str:
    """出典の1行。基本情報の表の直後に出す。「出典：○○公式サイト（2026年11月5日時点） ・ 公式ページを見る」"""
    chain = item["chain"]
    chain_name = CHAIN_NAME.get(chain, chain)
    off = CHAIN_OFFICIAL.get(chain, {})
    url = item.get("official_url") or off.get("url")
    fetched = (item.get("first_seen_at") or "")[:10]
    when = f"（{esc(fmt_date(fetched))}時点）" if fmt_date(fetched) else ""
    line = f"出典：{esc(CHAIN_SOURCE.get(chain, chain_name + '公式サイト'))}{when}"
    if url:
        line += f" ・ {link_html('公式ページを見る', url)}"
    return f"<p class='source'>{line}</p>"


def render_facts(item: dict) -> str:
    rows = []
    if launch_text(item):
        rows.append(("発売日" if item.get("launch_date") else "発売月", launch_text(item)))
    if is_regular(item):
        # 公式の一覧・詳細に出ている発売日(明星)・発売月(サンヨー)は事実として出す(リニューアル日も)
        if fmt_date(item.get("origin_launch_date")) and not item.get("launch_date"):
            rows.append(("発売日（公式の表記）", fmt_date(item["origin_launch_date"])))
        elif month_text(item.get("origin_launch_month")) and not item.get("launch_month"):
            rows.append(("発売月（公式の表記）", month_text(item["origin_launch_month"])))
        if fmt_date(item.get("renew_date")):
            rows.append(("リニューアル日（公式の表記）", fmt_date(item["renew_date"])))
        if fmt_date(item.get("regular_since")):
            rows.append(("定番として記録", fmt_date(item["regular_since"]) + "から"))
        if item.get("on_list") is False and fmt_date(item.get("off_list_on")):
            rows.append(("公式サイトの掲載", fmt_date(item["off_list_on"]) + "に掲載終了を確認"))
        elif fmt_date(item.get("list_checked_at")):
            rows.append(("公式サイトの掲載", "掲載中（" + fmt_date(item["list_checked_at"]) + "確認）"))
    if item.get("sales_area"):
        rows.append(("発売地域", item["sales_area"]))
    if fmt_net(item):
        rows.append(("内容量", fmt_net(item)))
    if item.get("jan"):
        rows.append(("JANコード", item["jan"]))
    if not rows:
        return ""
    trs = "".join(f"<tr><th>{esc(k)}</th><td>{esc(v)}</td></tr>" for k, v in rows)
    return f"<table class='facts'>{trs}</table>"


def render_price_history(item: dict) -> str:
    """定番の価格の記録。値が2つ以上あるときだけ表にする(1つなら上の価格と同じなので出さない)。"""
    hist = item.get("price_history") or []
    if len(hist) < 2:
        return ""
    trs = "".join(f"<tr><th>{esc(fmt_date(h.get('date')))}</th><td>{esc(fmt_price(h))}</td></tr>"
                  for h in reversed(hist) if fmt_date(h.get("date")))
    return ("<h2>価格の記録</h2>\n<p class='note'>確認した日と、その日の希望小売価格（税別）です。</p>\n"
            f"<table class='price-history'>{trs}</table>")


def render_renewal_links(item: dict, all_items: list[dict]) -> str:
    """同じ名前でIDが変わった商品(リニューアル)へのリンク。相手の記録があるときだけ。"""
    by_id = {(o["chain"], str(o.get("product_id"))): o for o in all_items}
    lines = []
    for key, label in (("renewal_of", "リニューアル前の記録"), ("renewed_to", "リニューアル後の記録")):
        o = by_id.get((item["chain"], str(item.get(key) or "")))
        if o is not None:
            meta = "・".join(x for x in (_disambig_launch(o), "定番" if is_regular(o) else "", fmt_price(o)) if x)
            lines.append(f'<li>{esc(label)}：<a href="/{esc(item_url(o))}">{esc(o["name"])}</a>'
                         + (f'<span class="rel-meta">{esc(meta)}</span>' if meta else "") + "</li>")
    if not lines:
        return ""
    return "<h2>リニューアル</h2>\n<ul class=\"rel-list\">\n" + "\n".join(lines) + "\n</ul>"


def name_key(item: dict) -> str:
    """同じ名前かどうかの判定用キー。NFKC にして空白を除く。"""
    return re.sub(r"\s+", "", nfkc(item.get("name")))


def same_name_items(item: dict, all_items: list[dict]) -> list[dict]:
    """同じ会社で商品名が同じ(自分以外の)商品。発売日順(同じなら商品ID順)。"""
    key = name_key(item)
    found = [o for o in all_items
             if o["chain"] == item["chain"] and o.get("product_id") != item.get("product_id")
             and name_key(o) == key]
    return sorted(found, key=lambda o: (sort_date(o), str(o.get("product_id"))))


# 同名商品を書き分ける補足の材料(優先順: 発売日 → 内容量 → 価格)。公表されている値だけを使う
def _disambig_launch(item: dict) -> str:
    return (launch_text(item) + "発売") if launch_text(item) else ""


DISAMBIG_PARTS = [_disambig_launch, fmt_net, fmt_price]


def disambiguation_note(item: dict, group: list[dict]) -> str:
    """同名商品 group(自分を含む)の中で item を区別できる短い補足。区別できなければ空文字。
    発売日・内容量・価格の順に、グループ全員で値が食い違う最初の項目を使う。
    1項目ずつで足りないときは、項目を組み合わせる(2項目 → 3項目)。"""
    if len(group) < 2:
        return ""
    for use in ([0], [1], [2], [0, 1], [0, 2], [1, 2], [0, 1, 2]):
        vals = [tuple(DISAMBIG_PARTS[i](o) for i in use) for o in group]
        if all(all(v) for v in vals) and len(set(vals)) == len(vals):
            return "・".join(DISAMBIG_PARTS[i](item) for i in use)
    return ""


def render_same_name(item: dict, others: list[dict], note_of) -> str:
    """同じ名前の商品へのリンク。補足(あれば)と、発売日・内容量・価格を添える。"""
    if not others:
        return ""
    lis = []
    for o in others:
        note = note_of(o)
        label = o["name"] + (f"（{note}）" if note else "")
        meta = "・".join(x for x in (_disambig_launch(o), fmt_net(o), fmt_price(o)) if x)
        lis.append(f'<li><a href="/{esc(item_url(o))}">{esc(label)}</a>'
                   + (f'<span class="rel-meta">{esc(meta)}</span>' if meta else "") + "</li>")
    return f"<h2>同じ名前の商品</h2>\n<ul class=\"rel-list\">\n{chr(10).join(lis)}\n</ul>"


RELATED_ITEMS_MAX = 6


def _ordinal(item: dict) -> int | None:
    try:
        return datetime.date.fromisoformat(sort_date(item)[:10]).toordinal()
    except ValueError:
        return None


def related_items(item: dict, all_items: list[dict], limit: int = RELATED_ITEMS_MAX) -> list[dict]:
    """同じ会社の、発売日が近い商品(自分と同名商品は除く)。日付の差が小さい順に limit 件選び、
    表示は発売日の新しい順。乱数・現在時刻は使わないので、同じデータなら毎回同じ結果になる。
    日付が離れた商品の選び方は、新商品が増えても変わらない。"""
    own = _ordinal(item)
    key = name_key(item)
    # 新商品のページは新商品の中から選ぶ(定番を入れても従来と同じ結果)。定番のページは同じ会社の定番から、
    # 同じカテゴリ→名前の順に選ぶ(定番には発売日が無く「同じ時期」が意味を持たないため)
    if not in_new_lists(item):
        pool = [o for o in all_items if is_regular(o) and o["chain"] == item["chain"]
                and o.get("product_id") != item.get("product_id") and name_key(o) != key]
        pool.sort(key=lambda o: (o.get("category") != item.get("category"), o.get("on_list") is False,
                                 nfkc(o.get("name")), str(o.get("product_id"))))
        return pool[:limit]
    pool = [o for o in all_items
            if in_new_lists(o) and o["chain"] == item["chain"] and o.get("product_id") != item.get("product_id")
            and name_key(o) != key]

    def rank(o: dict):
        d = _ordinal(o)
        far = own is None or d is None
        return (far, 0 if far else abs(d - own), sort_date(o), str(o.get("product_id")))

    picked = sorted(pool, key=rank)[:limit]
    return sorted(picked, key=lambda o: (sort_date(o), str(o.get("product_id"))), reverse=True)


def render_related_items(item: dict, all_items: list[dict]) -> str:
    rel = related_items(item, all_items)
    if not rel:
        return ""
    chain_name = CHAIN_NAME.get(item["chain"], item["chain"])
    lis = []
    for o in rel:
        kcal = (o.get("nutrition") or {}).get("kcal")
        meta = "・".join(x for x in (_disambig_launch(o), fmt_price(o),
                                     f"{kcal:g}kcal" if kcal is not None else "") if x)
        lis.append(f'<li><a href="/{esc(item_url(o))}">{esc(o["name"])}</a>'
                   + (f'<span class="rel-meta">{esc(meta)}</span>' if meta else "") + "</li>")
    if not in_new_lists(item):
        return f"<h2>{esc(chain_name)}の定番</h2>\n<ul class=\"rel-list\">\n{chr(10).join(lis)}\n</ul>"
    return f"<h2>同じ時期の{esc(chain_name)}のカップ麺</h2>\n<ul class=\"rel-list\">\n{chr(10).join(lis)}\n</ul>"


def breadcrumb_ld(trail: list[tuple[str, str]]) -> str:
    """パンくずの BreadcrumbList(JSON-LD)の <script>。trail は (名前, 絶対URL) をトップから順に。"""
    data = {
        "@context": "https://schema.org",
        "@type": "BreadcrumbList",
        "itemListElement": [
            {"@type": "ListItem", "position": i, "name": name, "item": url}
            for i, (name, url) in enumerate(trail, 1)
        ],
    }
    return ('<script type="application/ld+json">'
            + json.dumps(data, ensure_ascii=False).replace("<", "\\u003c") + "</script>")


def breadcrumb_nav(trail: list[tuple[str, str]]) -> str:
    """見えるパンくず（タイトルの下）。JSON-LD と同じ trail を渡し、末尾（現在のページ）はリンクにしない。
    href はサイト内パスにする（商品ページの既存の nav.crumbs と同じ書き方）。"""
    site_url = CONFIG.get("site_url", "")
    parts = []
    for name, url in trail[:-1]:
        href = url[len(site_url):] if site_url and url.startswith(site_url) else url
        parts.append(f'<a href="/{esc(href.lstrip("/"))}">{esc(name)}</a>')
    if trail:
        parts.append(f'<span aria-current="page">{esc(trail[-1][0])}</span>')
    return '<nav class="crumbs" aria-label="パンくずリスト">' + " &gt; ".join(parts) + "</nav>"


def _line(html: str) -> str:
    """空でなければ改行を付けて返す(空の節で空行を出さない=定番でない商品ページの出力を従来と一致させる)。"""
    return (html + "\n") if html else ""


def render_item_page(item: dict, all_items: list[dict] | None = None) -> str:
    all_items = all_items or []
    chain_name = CHAIN_NAME.get(item["chain"], item["chain"])
    others = same_name_items(item, all_items)
    group = [item] + others

    def note_of(o: dict) -> str:
        return disambiguation_note(o, group)

    note = note_of(item) if others else ""

    reviews_html = ""
    reviews = item_reviews(item)
    if reviews:
        reviews_html = f"""<h2>ネタフルのレビュー</h2>
<div class="review-grid">
{chr(10).join(render_review_card(a) for a in reviews)}
</div>"""

    related_html = ""
    related = select_related_articles(item, ARTICLES_BY_ID)
    if related:
        label, related_articles_list = related
        related_html = f"""<h2>関連するネタフルの記事（{esc(label)}）</h2>
<div class="review-grid">
{chr(10).join(render_review_card(a) for a in related_articles_list)}
</div>"""

    # 直接のレビューもキーワードの関連記事も無い商品には、その会社の最新レビューを出す
    if not reviews and not related:
        recent = latest_reviews(item["chain"], 4)
        if recent:
            related_html = f"""<h2>{esc(chain_name)}のネタフル最新レビュー</h2>
<div class="review-grid">
{chr(10).join(render_review_card(a) for a in recent)}
</div>"""

    nutrition_html = render_nutrition(item)
    allergen_html = render_allergen_guidance(item)
    has_extras = bool(item.get("nutrition") or item.get("allergens"))
    mid_ad = render_ad_slot() if has_extras else ""
    bottom_ad = "" if has_extras else render_ad_slot()

    price = fmt_price(item)
    price_html = esc(price) if price else "価格は公式サイトでご確認ください"
    notes = render_notes(item)
    notes_html = f"<h2>補足</h2>\n{notes}" if notes else ""
    tags = "<div class='tags'><span>生産終了</span></div>" if item.get("discontinued") else ""
    if is_regular(item):
        tag_text = "定番" + ("・公式の掲載終了" if item.get("on_list") is False else "")
        tags = tags.replace("</div>", f"<span>{tag_text}</span></div>") if tags else \
            f"<div class='tags'><span>{esc(tag_text)}</span></div>"
    body = f"""<nav class="crumbs"><a href="/">トップ</a> &gt; <a href="/companies/{esc(item['chain'])}/">{esc(chain_name)}</a></nav>
<div class="detail">
<div class="chain-badge" style="background:var(--{esc(item['chain'])})">{esc(chain_name)}</div>
<div class="item-head">{category_icon_html()}<h1>{esc(item['name'])}{(' <span class="h1-sub">（' + esc(note) + '）</span>') if note else ''}</h1></div>
{tags}
<p class="price">{price_html}</p>
{render_facts(item)}
{render_sources(item)}
{_line(render_price_history(item))}{nutrition_html}
{allergen_html}
{mid_ad}
{reviews_html}
{related_html}
{_line(render_renewal_links(item, all_items))}{render_same_name(item, others, note_of)}
{render_related_items(item, all_items)}
{notes_html}
{bottom_ad}
</div>"""
    canonical = CONFIG.get("site_url", "") + item_url(item)
    site_url = CONFIG.get("site_url", "")
    crumbs = breadcrumb_ld([(CONFIG["site_title"], site_url),
                            (chain_name, f"{site_url}companies/{item['chain']}/"),
                            (item["name"], canonical)])
    # ヘッダー下の広告枠はトップページと共通(2026-12-04 オーナー決定で商品ページにも追加)。
    # 既存の本文中/末尾の1枠(mid_ad/bottom_ad)と合わせて商品ページは2枠になる
    return page_shell(seo_title(item, note), seo_description(item, note), body, canonical,
                      extra_head=crumbs, header_ad=True)


# AIの学習データ集め専用のクローラーは断る。商品説明は各社公式サイトからの引用なので、
# 引用元への配慮として学習用にまとめて持っていかれるのは避ける。
# 検索やAI検索の表示に使うクローラー(Googlebot, Bingbot, OAI-SearchBot, ChatGPT-User,
# PerplexityBot 等)は集客の入口なので止めない。
AI_TRAINING_BOTS = [
    "GPTBot", "CCBot", "Google-Extended", "Applebot-Extended", "anthropic-ai",
    "ClaudeBot", "Bytespider", "meta-externalagent", "cohere-training-data-crawler",
    "Diffbot", "Omgilibot",
]


def generate_robots() -> str:
    lines = [f"User-agent: {bot}" for bot in AI_TRAINING_BOTS]
    lines += ["Disallow: /", "", "User-agent: *", "Allow: /", "",
              f"Sitemap: {CONFIG.get('site_url', '')}sitemap.xml", ""]
    return "\n".join(lines)



def item_lastmod(item: dict) -> str | None:
    """商品ページの lastmod(YYYY-MM-DD)。初検出日を使う。
    detail_checked_at は再確認のたびに更新される(内容が変わらなくても動く)ので使わない。
    状態が変わった日はデータに持っていない(終了を追わない)ため、初検出日が「データが実際に変わった日」の代わり。"""
    d = (item.get("first_seen_at") or "")[:10]
    return d if re.match(r"^\d{4}-\d{2}-\d{2}$", d) else None


def max_lastmod(items: list[dict]) -> str | None:
    """一覧ページの lastmod: そのページに載る商品の lastmod の最大値。"""
    dates = [d for d in (item_lastmod(it) for it in items) if d]
    return max(dates) if dates else None


def generate_sitemap(items: list[dict], months: list[str]) -> str:
    site_url = CONFIG.get("site_url", "")
    all_mod = max_lastmod(items)
    urls: list[tuple[str, str | None]] = [(site_url, all_mod), (site_url + "archive/", all_mod),
                                          (site_url + "companies/", all_mod)]
    if RANKING:
        urls.append((site_url + "ranking/", ""))
    for c in CHAINS:
        urls.append((f"{site_url}companies/{c['slug']}/", max_lastmod([it for it in items if it["chain"] == c["slug"]])))
    for m in months:
        urls.append((f"{site_url}archive/{m}/", max_lastmod([it for it in items if start_month(it) == m])))
    for it in items:
        urls.append((site_url + item_url(it), item_lastmod(it)))
    body = "\n".join(
        f"<url><loc>{esc(u)}</loc>" + (f"<lastmod>{d}</lastmod>" if d else "") + "</url>" for u, d in urls
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
{body}
</urlset>
"""


def main() -> int:
    # 定番(2026-12-29から)は、トップ・発売月アーカイブ・会社別の新商品の一覧には混ぜない。
    # 会社別ページの末尾の「定番」の節・商品ページ・検索・サイトマップ・ランキングに出す
    all_items = load_all_products()
    items = [it for it in all_items if in_new_lists(it)]
    regular_items = [it for it in all_items if is_regular(it)]
    DOCS.mkdir(parents=True, exist_ok=True)

    # アクセスランキング。0件なら欄もページもリンクも出さない(前回のページが残っていれば消す)。
    # 対象は商品ページが実在する商品
    ranking_entries, ranking_period = build_ranking(all_items)
    set_ranking(ranking_entries, ranking_period)
    if RANKING:
        (DOCS / "ranking").mkdir(parents=True, exist_ok=True)
        (DOCS / "ranking" / "index.html").write_text(render_ranking_page(), encoding="utf-8")
    elif (DOCS / "ranking").is_dir():
        shutil.rmtree(DOCS / "ranking")

    (DOCS / "index.html").write_text(render_top(items), encoding="utf-8")

    # 発売月別アーカイブ。0件の月のページは作らない
    months = sorted({m for it in items if (m := start_month(it))})
    (DOCS / "archive").mkdir(parents=True, exist_ok=True)
    (DOCS / "archive" / "index.html").write_text(render_archive_index(items), encoding="utf-8")
    for m in months:
        month_items = [it for it in items if start_month(it) == m]
        mdir = DOCS / "archive" / m
        mdir.mkdir(parents=True, exist_ok=True)
        page = render_grid_page(
            f"{month_label(m)}に発売", f"{month_label(m)}に発売された{CHAIN_LIST_TEXT}のカップ麺の新商品一覧",
            month_items, CONFIG.get("site_url", "") + f"archive/{m}/",
            extra_head=archive_month_breadcrumb_ld(m),
        )
        (mdir / "index.html").write_text(page, encoding="utf-8")
    stale_months = 0
    for mdir in (DOCS / "archive").iterdir():
        if mdir.is_dir() and mdir.name not in set(months):
            shutil.rmtree(mdir)
            stale_months += 1

    (DOCS / "companies").mkdir(parents=True, exist_ok=True)
    (DOCS / "companies" / "index.html").write_text(render_companies_top(), encoding="utf-8")
    for c in CHAINS:
        cdir = DOCS / "companies" / c["slug"]
        cdir.mkdir(parents=True, exist_ok=True)
        company_items = [it for it in items if it["chain"] == c["slug"]]
        company_regular = [it for it in regular_items if it["chain"] == c["slug"]]
        seo_t, seo_d = company_seo(c["name"], company_items, len(company_regular))
        site_url = CONFIG.get("site_url", "")
        page = render_grid_page(
            f"{c['name']}のカップ麺の新商品", seo_d, company_items,
            site_url + f"companies/{c['slug']}/",
            review_chain=c["slug"], empty_text="まだ記録がありません。",
            seo_title=seo_t,
            extra_head=breadcrumb_ld([(CONFIG["site_title"], site_url), (c["name"], site_url + f"companies/{c['slug']}/")]),
            crumbs=[(CONFIG["site_title"], site_url), (c["name"], site_url + f"companies/{c['slug']}/")],
            after_body=render_regular_section(company_regular),
        )
        (cdir / "index.html").write_text(page, encoding="utf-8")

    (DOCS / "items").mkdir(parents=True, exist_ok=True)
    for it in all_items:
        (DOCS / item_url(it)).write_text(render_item_page(it, all_items), encoding="utf-8")

    # 不要になった旧itemページ(オーファン)を掃除する
    valid_item_files = {(DOCS / item_url(it)).name for it in all_items}
    stale_items = 0
    for f in (DOCS / "items").glob("*.html"):
        if f.name not in valid_item_files:
            f.unlink()
            stale_items += 1

    atomic_write_json(DOCS / "search-index.json", build_search_index(all_items))
    (DOCS / "sitemap.xml").write_text(generate_sitemap(all_items, months), encoding="utf-8")
    (DOCS / "robots.txt").write_text(generate_robots(), encoding="utf-8")
    (DOCS / "CNAME").write_text(
        CONFIG.get("site_url", "").replace("https://", "").strip("/") + "\n", encoding="utf-8"
    )
    (DOCS / ".nojekyll").write_text("", encoding="utf-8")

    print(
        f"generated: index.html, {len(months)} archive months, {len(CHAINS)} company pages, "
        f"{len(all_items)} item pages (定番{len(regular_items)}), sitemap.xml, search-index.json"
        + (f" / removed {stale_items} stale item pages" if stale_items else "")
        + (f" / removed {stale_months} stale archive dirs" if stale_months else "")
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
