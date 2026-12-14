#!/usr/bin/env python3
"""TDnet の決算短信サマリー XBRL から、日別の決算一覧 JSON を作る。

標準ライブラリのみで動作する（外部パッケージ不要）。

使い方:
    python3 scripts/fetch_earnings.py                 # 今日（日本時間）
    python3 scripts/fetch_earnings.py --date 20261211 # 指定日
    python3 scripts/fetch_earnings.py --days 31       # 今日から遡って31日分（初回の取り込み用）
"""
from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from pathlib import Path

BASE_URL = "https://www.release.tdnet.info/inbs/"
JST = dt.timezone(dt.timedelta(hours=9))
DATA_DIR = Path(__file__).resolve().parent.parent / "docs" / "data"
USER_AGENT = "Mozilla/5.0 (personal earnings summary; low-frequency access)"
REQUEST_INTERVAL = 1.0          # 連続アクセスの間隔（秒）。TDnet に負荷をかけないため
MAX_ZIP_BYTES = 40 * 1024 * 1024
MAX_PAGES = 30
SAFE_FILE = re.compile(r"^[0-9A-Za-z_\-]+\.(pdf|zip)$")

_last_request = 0.0


# --------------------------------------------------------------------------- HTTP
def http_get(url: str) -> bytes | None:
    """GET。404 は None。それ以外のエラーは最大3回までリトライ。"""
    global _last_request
    if not url.startswith(BASE_URL):
        raise ValueError(f"unexpected host: {url}")
    for attempt in range(3):
        wait = REQUEST_INTERVAL - (time.monotonic() - _last_request)
        if wait > 0:
            time.sleep(wait)
        _last_request = time.monotonic()
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read(MAX_ZIP_BYTES + 1)
                if len(data) > MAX_ZIP_BYTES:
                    raise ValueError(f"response too large: {url}")
                return data
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            err = e
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            err = e
        time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"failed to fetch {url}: {err}")


def file_url(name: str | None) -> str | None:
    if name and SAFE_FILE.match(name):
        return BASE_URL + name
    return None


# --------------------------------------------------------------- TDnet 一覧ページ
class ListParser(HTMLParser):
    """開示一覧テーブル（#main-list-table）の各行を取り出す。"""

    COLS = {"kjTime": "time", "kjCode": "code", "kjName": "name",
            "kjTitle": "title", "kjXbrl": "xbrl", "kjPlace": "place"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.in_table = False
        self.depth = 0
        self.rows: list[dict] = []
        self.row: dict | None = None
        self.col: str | None = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "table" and a.get("id") == "main-list-table":
            self.in_table, self.depth = True, 0
        if not self.in_table:
            return
        if tag == "table":
            self.depth += 1
        elif tag == "tr":
            self.row = {}
        elif tag == "td" and self.row is not None:
            cls = (a.get("class") or "").split()
            self.col = next((self.COLS[c] for c in cls if c in self.COLS), None)
            if self.col:
                self.row.setdefault(self.col, "")
        elif tag == "a" and self.row is not None and self.col:
            href = a.get("href") or ""
            if self.col == "title":
                self.row["pdf"] = href
            elif self.col == "xbrl":
                self.row["xbrl_file"] = href

    def handle_endtag(self, tag):
        if not self.in_table:
            return
        if tag == "td":
            self.col = None
        elif tag == "tr" and self.row is not None:
            if self.row.get("code"):
                self.rows.append({k: (v.strip() if isinstance(v, str) else v)
                                  for k, v in self.row.items()})
            self.row = None
        elif tag == "table":
            self.depth -= 1
            if self.depth <= 0:
                self.in_table = False

    def handle_data(self, data):
        if self.row is not None and self.col and self.col != "xbrl":
            self.row[self.col] += data


def fetch_list(date: str) -> list[dict]:
    rows: list[dict] = []
    for page in range(1, MAX_PAGES + 1):
        html = http_get(f"{BASE_URL}I_list_{page:03d}_{date}.html")
        if html is None:
            break
        p = ListParser()
        p.feed(html.decode("utf-8", errors="replace"))
        if not p.rows:
            break
        rows.extend(p.rows)
        if len(p.rows) < 100:
            break
    return rows


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", s or "")).strip()


def is_kessan(title: str) -> bool:
    return "決算短信" in title and "訂正" not in title


MATERIAL_RE = re.compile(r"説明資料|決算補足|補足説明|プレゼンテーション|決算説明会資料")


def is_material(title: str) -> bool:
    return bool(MATERIAL_RE.search(title)) and not re.search(r"訂正|お知らせ|開催", title)


# --------------------------------------------------------- サマリー iXBRL の解析
XSI_NIL = "{http://www.w3.org/2001/XMLSchema-instance}nil"


def parse_facts(xml: bytes) -> tuple[dict, dict]:
    """ix:nonFraction を {(name, context): Decimal|None}、ix:nonNumeric を {name: text} で返す。"""
    if b"<!ENTITY" in xml[:5000]:
        raise ValueError("entity declarations are not allowed")
    root = ET.fromstring(xml)
    nums: dict = {}
    texts: dict = {}
    for el in root.iter():
        tag = el.tag if isinstance(el.tag, str) else ""
        if tag.endswith("}nonFraction"):
            name = (el.get("name") or "").split(":")[-1]
            ctx = el.get("contextRef") or ""
            raw = "".join(el.itertext()).strip()
            fmt = el.get("format") or ""
            val = None
            if el.get(XSI_NIL) != "true" and raw:
                if "zerodash" in fmt:
                    val = Decimal(0)
                else:
                    try:
                        val = Decimal(unicodedata.normalize("NFKC", raw).replace(",", "").replace(" ", ""))
                    except InvalidOperation:
                        val = None
                if val is not None:
                    val = val.scaleb(int(el.get("scale") or 0))
                    if el.get("sign") == "-":
                        val = -val
            nums[(name, ctx)] = val
        elif tag.endswith("}nonNumeric"):
            name = (el.get("name") or "").split(":")[-1]
            if name not in texts:
                texts[name] = norm("".join(el.itertext()))
    return nums, texts


# 優先順に並べた要素名候補。見つからない場合は正規表現で探す。
METRICS = {
    "sales": {
        "names": ["NetSales", "SalesIFRS", "NetSalesIFRS", "RevenueIFRS", "OperatingRevenuesIFRS",
                  "NetSalesUS", "OperatingRevenuesUS", "RevenuesUS", "TotalRevenuesUS",
                  "OperatingRevenues", "OperatingRevenuesSE", "GrossOperatingRevenues",
                  "OrdinaryRevenuesBK", "OrdinaryRevenuesIN", "OperatingRevenuesREIT"],
        "pattern": r"(Sales|Revenue)",
        "label": "売上高",
    },
    "operating": {
        "names": ["OperatingIncome", "OperatingIncomeIFRS", "OperatingIncomeUS", "OperatingIncomeREIT",
                  "OperatingProfitIFRS"],
        "pattern": r"^Operating(Income|Profit)",
        "label": "営業利益",
    },
    "ordinary": {
        "names": ["OrdinaryIncome", "OrdinaryIncomeREIT"],
        "pattern": r"^Ordinary(Income|Profit)",
        "label": "経常利益",
        # 経常利益の概念がない会計基準は税引前利益で代用（表示ラベルも変える）
        "fallback": (["ProfitBeforeTaxIFRS", "IncomeBeforeIncomeTaxesUS",
                      "IncomeBeforeIncomeTaxesAndEquityInEarningsOfAffiliatesUS"],
                     r"(ProfitBeforeTax|IncomeBeforeIncomeTaxes)", "税引前利益"),
    },
    "net": {
        "names": ["ProfitAttributableToOwnersOfParent", "ProfitAttributableToOwnersOfParentIFRS",
                  "NetIncomeAttributableToOwnersOfParentUS", "NetIncomeAttributableToOwnersOfParent",
                  "NetIncome", "NetIncomeUS", "ProfitIFRS", "NetIncomeREIT"],
        "pattern": r"(ProfitAttributableToOwnersOfParent|^NetIncome|^Profit(?!BeforeTax))",
        "label": "純利益",
    },
}
EXCLUDE = re.compile(r"^Change|PerShare|Ratio|Comprehensive|Forecast|Cost|Margin|Dividend|Minority|NonControlling")
CUR_CTX = re.compile(r"^Current(Year|Accumulated(Q[1-4])|Quarter)Duration(_[A-Za-z]+Member)*_ResultMember$")


def result_contexts(nums: dict) -> list[str]:
    ctxs = {c for (_, c) in nums if CUR_CTX.match(c)}
    # 連結を優先、次に非連結
    return sorted(ctxs, key=lambda c: (0 if "_ConsolidatedMember" in c else 1 if "NonConsolidated" in c else 2, c))


def find_metric(nums: dict, names: list[str], pattern: str, ctxs: list[str]):
    candidates = list(names)
    pat = re.compile(pattern)
    for (n, _c) in nums:
        if n not in candidates and pat.search(n) and not EXCLUDE.search(n):
            candidates.append(n)
    for ctx in ctxs:
        for n in candidates:
            if nums.get((n, ctx)) is not None:
                return n, ctx
    return None, None


def pct(d: Decimal | None) -> float | None:
    return None if d is None else float(round(d * 100, 1))


def judge(cur, prior, chg):
    """増減の状態を返す。chg は % の数値（会社記載 or 計算値）。"""
    if cur is None:
        return "na"
    if chg is not None:
        return "up" if chg > 0 else "down" if chg < 0 else "flat"
    if prior is None or prior == 0:
        return "na"
    if prior > 0:
        return "turn_loss" if cur <= 0 else "na"
    # prior < 0
    if cur > 0:
        return "turn_profit"
    return "loss_narrow" if cur > prior else "loss_widen" if cur < prior else "flat"


def extract_metrics(nums: dict) -> tuple[dict, str | None]:
    ctxs = result_contexts(nums)
    out: dict = {}
    period = None
    for key, spec in METRICS.items():
        name, ctx = find_metric(nums, spec["names"], spec["pattern"], ctxs)
        label = spec["label"]
        if name is None and "fallback" in spec:
            fb_names, fb_pat, fb_label = spec["fallback"]
            name, ctx = find_metric(nums, fb_names, fb_pat, ctxs)
            label = fb_label if name else label
        if name is None:
            out[key] = {"label": label, "cur": None, "prior": None, "chg": None, "src": None, "status": "na"}
            continue
        prior_ctx = "Prior" + ctx[len("Current"):]
        cur = nums.get((name, ctx))
        prior = nums.get((name, prior_ctx))
        chg_raw = nums.get(("ChangeIn" + name, ctx))
        if chg_raw is None:
            chg_raw = nums.get(("ChangesIn" + name, ctx))
        chg, src = pct(chg_raw), "reported" if chg_raw is not None else None
        if chg is None and cur is not None and prior is not None and prior > 0 and cur > 0:
            chg, src = float(round((cur / prior - 1) * 100, 1)), "calc"
        out[key] = {
            "label": label,
            "cur": float(cur) if cur is not None else None,
            "prior": float(prior) if prior is not None else None,
            "chg": chg,
            "src": src,
            "status": judge(cur, prior, chg),
        }
        if period is None:
            m = re.match(r"^Current(Year|AccumulatedQ([1-4])|Quarter)", ctx)
            if m:
                period = "通期" if m.group(1) == "Year" else (f"{m.group(2)}Q" if m.group(2) else "四半期")
    return out, period


def read_summary(zip_bytes: bytes) -> bytes | None:
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        for info in zf.infolist():
            n = info.filename
            if "/Summary/" in n and n.lower().endswith("ixbrl.htm"):
                if info.file_size > MAX_ZIP_BYTES:
                    return None
                return zf.read(info)
    return None


# ---------------------------------------------------------------------- 組み立て
def standard_of(title: str) -> str:
    for key, label in (("IFRS", "IFRS"), ("米国基準", "米国基準"), ("JMIS", "JMIS"), ("日本基準", "日本基準")):
        if key in title:
            return label
    return ""


def split_name(raw: str) -> tuple[str, str]:
    name = norm(raw)
    m = re.match(r"^([A-Z])-(.+)$", name)
    return (m.group(2), m.group(1)) if m else (name, "")


def build_day(date: str, cache: dict) -> dict:
    rows = fetch_list(date)
    materials: dict[str, list] = {}
    for r in rows:
        t = norm(r.get("title", ""))
        if is_material(t):
            url = file_url(r.get("pdf"))
            if url:
                materials.setdefault(r["code"], []).append({"title": t, "url": url})

    items = []
    for r in rows:
        title = norm(r.get("title", ""))
        if not is_kessan(title):
            continue
        xbrl = r.get("xbrl_file")
        key = xbrl or r.get("pdf") or (r["code"] + title)
        name, market = split_name(r.get("name", ""))
        item = cache.get(key)
        if item is None or item.get("metrics") is None:
            metrics, period, err = None, None, None
            url = file_url(xbrl)
            if url:
                try:
                    z = http_get(url)
                    xml = read_summary(z) if z else None
                    if xml:
                        nums, _texts = parse_facts(xml)
                        metrics, period = extract_metrics(nums)
                    else:
                        err = "サマリーXBRLなし"
                except Exception as e:  # 1社の失敗で全体を止めない
                    err = f"解析エラー: {type(e).__name__}"
                    print(f"[warn] {r['code']} {title}: {e}", file=sys.stderr)
            else:
                err = "XBRLなし"
            item = {"metrics": metrics, "period": period, "error": err}
        code = r["code"]
        items.append({
            "id": key,
            "time": r.get("time", ""),
            "code": code[:4] if len(code) == 5 and code.endswith("0") else code,
            "name": name,
            "market": market,
            "place": norm(r.get("place", "")),
            "title": title,
            "standard": standard_of(title),
            "period": item.get("period"),
            "pdf": file_url(r.get("pdf")),
            "materials": materials.get(code, []),
            "metrics": item.get("metrics"),
            "error": item.get("error"),
        })
    items.sort(key=lambda x: (x["time"], x["code"]), reverse=True)
    return {
        "date": date,
        "updated": dt.datetime.now(JST).strftime("%Y-%m-%d %H:%M"),
        "count": len(items),
        "items": items,
    }


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def update_date(date: str) -> int:
    path = DATA_DIR / f"{date}.json"
    old = load_json(path, {"items": []})
    cache = {it["id"]: it for it in old.get("items", [])}
    day = build_day(date, cache)
    if day["count"] == 0 and not old.get("items"):
        return 0
    if [i for i in old.get("items", [])] == day["items"]:
        return day["count"]  # 変化なし（更新時刻だけの書き換えはしない）
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(day, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return day["count"]


def rebuild_index():
    dates = []
    for p in sorted(DATA_DIR.glob("[0-9]" * 8 + ".json"), reverse=True):
        d = load_json(p, {})
        if d.get("count"):
            dates.append({"date": d["date"], "count": d["count"]})
    # 時刻を入れない（中身が変わらない限りファイルも変わらず、無駄なコミットが出ない）
    (DATA_DIR / "index.json").write_text(json.dumps({"dates": dates}, ensure_ascii=False), encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="YYYYMMDD（省略時は日本時間の今日）")
    ap.add_argument("--days", type=int, default=1, help="今日から遡る日数（TDnetは31日分まで）")
    args = ap.parse_args()
    if args.date:
        if not re.fullmatch(r"\d{8}", args.date):
            sys.exit("--date は YYYYMMDD 形式で指定してください")
        dates = [args.date]
    else:
        today = dt.datetime.now(JST).date()
        dates = [(today - dt.timedelta(days=i)).strftime("%Y%m%d") for i in range(min(args.days, 31))]
    for d in dates:
        n = update_date(d)
        print(f"{d}: {n}件")
    rebuild_index()


if __name__ == "__main__":
    main()
