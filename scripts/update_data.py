"""
อัปเดต data/dr-data.json สำหรับหน้าเว็บ DR in SET

ขั้นตอน
  1) SET  : เปิดหน้า DR Market Data ด้วย headless Chromium (Playwright) แล้วดึง
             - รายชื่อ DR ทั้งหมด (universe)
             - ข้อมูลซื้อขายย้อนหลังของแต่ละ DR -> ราคาล่าสุด, 1M Volume, 1M Value
  2) Yahoo: ราคาล่าสุด + เงินปันผล TTM ของ underlying (yfinance)
  3) รวมข้อมูล, จัดอันดับในกลุ่มตาม 1M Value, ตรวจความสมเหตุสมผล แล้วเขียนไฟล์

กฎความปลอดภัย: ถ้าข้อมูลส่วนไหนดึงไม่ได้ จะใช้ค่าจากไฟล์เดิมแทน (ไม่เขียนทับด้วยค่าว่าง)
และถ้าจำนวน DR ลดลงผิดปกติ (> 20%) จะไม่เขียนไฟล์เลย
ทุกครั้งจะเขียน debug/ ไว้ตรวจสอบ (GitHub Actions อัปโหลดเป็น artifact)
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import math
import re
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "dr-data.json"
MAP = ROOT / "data" / "underlying_map.csv"
DEBUG = ROOT / "debug"
BKK = dt.timezone(dt.timedelta(hours=7))

SET_BASE = "https://www.set.or.th"
SET_PAGE = SET_BASE + "/en/market/product/dr/marketdata"
# endpoint ที่หน้าเว็บ SET ใช้เอง (ลองตามลำดับ ตัวแรกที่ได้ข้อมูลจะถูกใช้)
UNIVERSE_ENDPOINTS = [
    "/api/set/dr/search?lang=en",
    "/api/set/dr/search?securityType=DR&lang=en",
]
HIST_ENDPOINTS = [
    "/api/set/stock/{sym}/historical-trading?lang=en",
    "/api/set/stock/{sym}/chart-quotation?period=1M&accumulated=false",
]

# index ของคอลัมน์ใน rows (ต้องตรงกับ index.html)
COLS = ["sym", "issuer", "ratio", "uname", "uticker", "yticker", "exch", "country",
        "price", "ccy", "dy", "vol", "val", "days", "rank", "sel", "atype", "drpx", "prem",
        "pe", "pebasis", "roic", "roicfy"]
I = {k: i for i, k in enumerate(COLS)}

log_lines: list[str] = []


def log(msg: str) -> None:
    line = f"[{dt.datetime.now(BKK):%H:%M:%S}] {msg}"
    print(line, flush=True)
    log_lines.append(line)


# ---------------------------------------------------------------- helpers
def gkey(d: dict, *names):
    """อ่านค่าจาก dict แบบไม่สนตัวพิมพ์เล็ก/ใหญ่ คืนค่าแรกที่ไม่ว่าง"""
    low = {str(k).lower(): v for k, v in d.items()}
    for n in names:
        v = low.get(n.lower())
        if v not in (None, "", "-"):
            return v
    return None


def num(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return None if (isinstance(v, float) and math.isnan(v)) else float(v)
    try:
        return float(str(v).replace(",", ""))
    except ValueError:
        return None


def iter_lists(obj):
    """หา list ของ dict ทุกชั้นใน JSON"""
    if isinstance(obj, list):
        if obj and all(isinstance(x, dict) for x in obj):
            yield obj
        for x in obj:
            yield from iter_lists(x)
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from iter_lists(v)


def best_list(obj, must_have: tuple[str, ...]):
    best = []
    for lst in iter_lists(obj):
        hits = sum(1 for d in lst if gkey(d, *must_have) is not None)
        if hits > len(best) * 0.5 and hits >= len(best):
            best = lst
    return best


# ---------------------------------------------------------------- SET
DR_SUFFIX = {"01", "03", "06", "11", "13", "19", "23", "24", "80"}  # รหัสผู้ออก DR ที่พบใน SET
DW_RE = re.compile(r"\d{2}[CP]\d{4}[A-Z]$")  # รูปแบบ DW เช่น AOT41C2705A
INFO_ENDPOINTS = [
    "/api/set/stock/{sym}/info?lang=en",
    "/api/set/dr/{sym}/info?lang=en",
    "/api/set/stock/{sym}/profile?lang=en",
]


def rec_type(rec: dict) -> str:
    return " ".join(str(v) for k, v in rec.items()
                    if re.search(r"type|instrument|product|category", str(k), re.I) and isinstance(v, (str, int))).upper()


def is_dr(sym: str, rec: dict, known: set[str]) -> bool:
    if sym in known:
        return True
    if "-" in sym or DW_RE.search(sym):
        return False
    t = rec_type(rec)
    if t and re.search(r"\bDRX?\b|DEPOSITARY", t):
        return True
    m = re.fullmatch(r"[A-Z][A-Z0-9&]+?(\d{2})", sym)
    return bool(m and m.group(1) in DR_SUFFIX and not re.search(r"\b(DW|WARRANT|STOCK|ETF|FUND)\b", t))


def fetch_set(symbols_hint: list[str]):
    """คืน (universe_records, hist_by_symbol, notes)"""
    from playwright.sync_api import sync_playwright

    DEBUG.mkdir(exist_ok=True)
    captured = []
    universe, hist, notes = [], {}, []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(
            locale="en-US",
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"),
        )
        page = ctx.new_page()

        def on_resp(r):
            if "/api/" in r.url and "json" in (r.headers.get("content-type") or ""):
                try:
                    captured.append({"url": r.url, "status": r.status, "body": r.json()})
                except Exception:
                    pass

        page.on("response", on_resp)
        try:
            resp = page.goto(SET_PAGE, wait_until="domcontentloaded", timeout=60_000)
            log(f"SET page HTTP {resp.status if resp else '?'}")
        except Exception as e:  # noqa: BLE001
            log(f"SET page.goto warning: {e!r}"[:300])
        page.wait_for_timeout(12_000)  # ให้ JS ของหน้า SET โหลดข้อมูลเอง
        title = page.title()
        log(f"SET page title: {title!r}, captured {len(captured)} API responses")
        (DEBUG / "set_page.html").write_text(page.content()[:500_000], encoding="utf-8")

        def jget(path):
            return page.evaluate(
                """async (u) => { try { const r = await fetch(u, {credentials:'include'});
                     const t = await r.text(); let j=null; try{ j=JSON.parse(t) }catch(e){}
                     return {status:r.status, json:j, text: j?null:t.slice(0,300)} }
                   catch(e){ return {status:0, error:String(e)} } }""", path)

        # 1) universe: จาก response ที่หน้าเว็บโหลดเอง หรือเรียก endpoint ตรง
        cands = []
        for c in captured:
            lst = best_list(c["body"], ("symbol",))
            if lst:
                cands.append((c["url"], lst))
        for ep in UNIVERSE_ENDPOINTS:
            r = jget(ep)
            log(f"universe {ep} -> HTTP {r.get('status')} {(r.get('text') or r.get('error') or '')[:120]!r}")
            if r.get("json") is not None:
                (DEBUG / "universe_raw.json").write_text(json.dumps(r["json"], ensure_ascii=False)[:2_000_000])
                lst = best_list(r["json"], ("symbol",))
                if lst:
                    cands.append((SET_BASE + ep, lst))
        for url, lst in cands:
            log(f"candidate list {url} size={len(lst)} keys={list(lst[0].keys())[:25]}")
        dr_c = [c for c in cands if "/dr" in c[0].lower() and len(c[1]) >= 100]
        url, raw = max(dr_c or cands, key=lambda c: len(c[1])) if cands else ("", [])
        notes.append(f"universe source {url} ({len(raw)})")
        known = set(symbols_hint)
        for rec in raw[:3]:
            log(f"sample record: {json.dumps(rec, ensure_ascii=False)[:400]}")
        types = {}
        for rec in raw:
            t = rec_type(rec)
            types[t] = types.get(t, 0) + 1
        log(f"type values in universe: {dict(sorted(types.items(), key=lambda x: -x[1])[:15])}")
        universe = [rec for rec in raw if gkey(rec, "symbol") and is_dr(str(gkey(rec, "symbol")).strip().upper(), rec, known)]
        log(f"universe size: {len(raw)} -> DR only: {len(universe)}")
        if universe:
            (DEBUG / "universe_sample.json").write_text(json.dumps(universe[:3], ensure_ascii=False, indent=1))

        # 2) ข้อมูลย้อนหลังรายตัว
        syms = sorted({str(gkey(u, "symbol")).strip().upper() for u in universe if gkey(u, "symbol")} or set(symbols_hint))
        ep_ok = None
        for ep in HIST_ENDPOINTS:  # หา endpoint ที่ใช้ได้ด้วยตัวอย่าง 1 ตัว
            r = jget(ep.format(sym=syms[0]))
            log(f"hist test {ep.format(sym=syms[0])} -> HTTP {r.get('status')} {(r.get('text') or r.get('error') or '')[:120]!r}")
            if r.get("json") is not None and parse_hist(r["json"]):
                (DEBUG / "hist_sample.json").write_text(json.dumps(r["json"], ensure_ascii=False)[:200_000])
                ep_ok = ep
                break
        if ep_ok:
            batch = 6
            for i in range(0, len(syms), batch):
                chunk = syms[i:i + batch]
                res = page.evaluate(
                    """async (urls) => Promise.all(urls.map(async u => { try { const r = await fetch(u,{credentials:'include'});
                         return r.ok ? await r.json() : null } catch(e){ return null } }))""",
                    [ep_ok.format(sym=s) for s in chunk])
                for s, j in zip(chunk, res):
                    if j is not None:
                        h = parse_hist(j)
                        if h:
                            hist[s] = h
                time.sleep(0.4)
            log(f"historical data: {len(hist)}/{len(syms)} symbols via {ep_ok}")
        else:
            notes.append("no working historical endpoint")
        # 3) ข้อมูลรายตัวจาก SET (ratio ล่าสุด + ข้อมูล underlying) — ดึงทุก DR
        info = {}
        if syms:
            test = next((x for x in syms if x not in known), syms[0])
            ep_info = None
            for ep in INFO_ENDPOINTS:
                r = jget(ep.format(sym=test))
                j = r.get("json")
                log(f"info test {ep.format(sym=test)} -> HTTP {r.get('status')}")
                if isinstance(j, dict) and j:
                    ep_info = ep
                    (DEBUG / "info_sample.json").write_text(json.dumps(j, ensure_ascii=False, indent=1))
                    rk = [k for k in flat(j) if re.search(r"ratio|underlying", k, re.I)]
                    log(f"info keys (ratio/underlying): {rk}")
                    break
            if ep_info:
                for i in range(0, len(syms), 6):
                    chunk = syms[i:i + 6]
                    res = page.evaluate(
                        """async (urls) => Promise.all(urls.map(async u => { try { const r = await fetch(u,{credentials:'include'});
                             return r.ok ? await r.json() : null } catch(e){ return null } }))""",
                        [ep_info.format(sym=x) for x in chunk])
                    for x, j in zip(chunk, res):
                        if isinstance(j, dict):
                            info[x] = j
                    time.sleep(0.3)
                log(f"info fetched for {len(info)}/{len(syms)} DRs via {ep_info}")
        (DEBUG / "api_captured_urls.txt").write_text("\n".join(f"{c['status']} {c['url']}" for c in captured))
        browser.close()
    return universe, hist, notes, info


def parse_hist(j):
    """คืน list[(date, close, volume, value)] เรียงจากเก่าไปใหม่"""
    lst = best_list(j, ("date", "datetime", "tradingDate"))
    out = []
    for d in lst:
        date = gkey(d, "date", "datetime", "tradingDate")
        if not date:
            continue
        out.append((str(date)[:10], num(gkey(d, "close", "last", "price")),
                    num(gkey(d, "totalVolume", "volume")), num(gkey(d, "totalValue", "value"))))
    out = [o for o in out if re.match(r"\d{4}-\d{2}-\d{2}", o[0])]
    out.sort()
    return out


def summarize_hist(h):
    last = h[-1]
    end = dt.date.fromisoformat(last[0])
    start = end - dt.timedelta(days=30)
    win = [x for x in h if dt.date.fromisoformat(x[0]) > start]
    vol = sum(x[2] or 0 for x in win)
    val = sum(x[3] or 0 for x in win)
    days = sum(1 for x in win if (x[2] or 0) > 0)
    close = next((x[1] for x in reversed(h) if x[1]), None)
    return {"date": last[0], "close": close, "vol": vol, "val": val, "days": days}


# ---------------------------------------------------------------- Yahoo
def ysym(t):
    """แปลง ticker ให้เป็นรูปแบบ Yahoo: หุ้นสหรัฐคลาส A/B ใช้ขีด เช่น BRK.B -> BRK-B"""
    if t and re.fullmatch(r"[A-Z]+\.[A-C]", t):
        return t.replace(".", "-")
    return t


def fetch_yahoo(tickers: list[str]):
    import pandas as pd
    import yfinance as yf

    out = {}
    tickers = sorted({t for t in tickers if t})
    for i in range(0, len(tickers), 80):
        chunk = tickers[i:i + 80]
        try:
            df = yf.download(chunk, period="1y", interval="1d", actions=True, group_by="ticker",
                             auto_adjust=False, progress=False, threads=True)
        except Exception as e:  # noqa: BLE001
            log(f"yahoo batch error: {e}")
            continue
        for t in chunk:
            try:
                sub = df[t] if isinstance(df.columns, pd.MultiIndex) else df
                close = sub["Close"].dropna()
                if close.empty:
                    continue
                price = float(close.iloc[-1])
                divs = sub.get("Dividends")
                ttm = 0.0
                if divs is not None:
                    cutoff = close.index[-1] - pd.Timedelta(days=365)
                    ttm = float(divs[(divs.index > cutoff)].fillna(0).sum())
                out[t] = {"price": price, "dy": (ttm / price) if price else None,
                          "date": str(close.index[-1])[:10]}
            except Exception:  # noqa: BLE001
                pass
        time.sleep(1)
    log(f"yahoo: {len(out)}/{len(tickers)} tickers")
    return out


FUND_MAX_PER_RUN = 400      # จำนวน ticker สูงสุดที่ดึงงบใหม่ต่อรอบ (กัน Yahoo จำกัดการเรียก)
FUND_REFRESH_DAYS = 7       # งบการเงิน/ประมาณการ ดึงใหม่ทุก 7 วัน
FUND_SCHEMA = 2             # เปลี่ยนเลขนี้เมื่อเพิ่มช่องข้อมูล เพื่อบังคับดึงใหม่


def _row(df, *names):
    """หาแถวใน DataFrame งบการเงินของ yfinance ตามชื่อ (ไม่สนตัวพิมพ์/ช่องว่าง)"""
    if df is None or getattr(df, "empty", True):
        return None
    idx = {re.sub(r"\s+", "", str(i)).lower(): i for i in df.index}
    for n in names:
        k = idx.get(re.sub(r"\s+", "", n).lower())
        if k is not None:
            return df.loc[k]
    return None


def _first(series, pos=0):
    try:
        v = series.dropna().iloc[pos]
        return float(v)
    except Exception:  # noqa: BLE001
        return None


def calc_roic(inc, bs):
    """ROIC ปีงบล่าสุด = EBIT x (1 - อัตราภาษี) / Invested Capital เฉลี่ย (ต้นปี+ปลายปี)
    คืน (roic, ปีงบ) หรือ (None, None) ถ้าข้อมูลไม่พอ เช่น ธนาคาร/ประกัน ที่ไม่มี EBIT"""
    ebit_s = _row(inc, "EBIT", "Operating Income")
    ic_s = _row(bs, "Invested Capital")
    if ebit_s is None or ic_s is None:
        return None, None
    ebit_s = ebit_s.dropna()
    if ebit_s.empty:
        return None, None
    col = ebit_s.index[0]
    ebit = float(ebit_s.iloc[0])
    tax = None
    tr = _row(inc, "Tax Rate For Calcs")
    if tr is not None and col in tr.index and tr[col] == tr[col]:
        tax = float(tr[col])
    if tax is None:
        tp, pt = _row(inc, "Tax Provision"), _row(inc, "Pretax Income")
        try:
            tax = float(tp[col]) / float(pt[col])
        except Exception:  # noqa: BLE001
            tax = 0.21
    tax = min(max(tax, 0.0), 0.40)
    ic_now = float(ic_s[col]) if col in ic_s.index and ic_s[col] == ic_s[col] else _first(ic_s, 0)
    later = [c for c in ic_s.dropna().index if c < col]
    ic_prev = float(ic_s[later[0]]) if later else None
    ic = (ic_now + ic_prev) / 2 if ic_now and ic_prev else ic_now
    if not ic or ic <= 0:
        return None, None
    return round(ebit * (1 - tax) / ic, 5), f"FY{str(col)[:4]}"


def fetch_fundamentals(tickers, cache):
    """ดึง P/E (forward ถ้ามี) และ ROIC จาก Yahoo ทีละ ticker — เก็บ cache และดึงใหม่เมื่อเก่ากว่า 7 วัน"""
    import yfinance as yf

    today = dt.date.today()
    def stale(t):
        c = cache.get(t)
        if not c or not c.get("fetched") or c.get("v") != FUND_SCHEMA:
            return True
        return (today - dt.date.fromisoformat(c["fetched"])).days >= FUND_REFRESH_DAYS
    todo = sorted((t for t in set(tickers) if t and stale(t)),
                  key=lambda t: cache.get(t, {}).get("fetched") or "")[:FUND_MAX_PER_RUN]
    ok = fail = 0
    for t in todo:
        try:
            tk = yf.Ticker(t)
            info = tk.info or {}
            rec = {"fetched": today.isoformat(),
                   "fwdEps": num(info.get("forwardEps")), "ttmEps": num(info.get("trailingEps")),
                   "fwdPE": num(info.get("forwardPE")), "ttmPE": num(info.get("trailingPE")),
                   "cur": info.get("currency"), "fcur": info.get("financialCurrency"),
                   "qtype": info.get("quoteType"), "v": FUND_SCHEMA, "lastSplit": None}
            try:
                sp = tk.splits
                if sp is not None and len(sp):
                    rec["lastSplit"] = str(sp.index[-1])[:10]
            except Exception:  # noqa: BLE001
                pass
            if rec["qtype"] != "ETF":
                try:
                    rec["roic"], rec["roicfy"] = calc_roic(tk.income_stmt, tk.balance_sheet)
                except Exception:  # noqa: BLE001
                    rec["roic"], rec["roicfy"] = None, None
            cache[t] = rec
            ok += 1
        except Exception as e:  # noqa: BLE001
            fail += 1
            if fail <= 3:
                log(f"fundamentals {t} error: {e!r}"[:200])
            if fail >= 15 and ok == 0:
                log("fundamentals: too many errors (rate limited?) — stop for this run")
                break
        time.sleep(0.6)
    log(f"fundamentals: refreshed {ok}/{len(todo)} (cache {len(cache)}; still stale "
        f"{sum(1 for t in set(tickers) if t and stale(t))})")
    return cache


def pe_for(rec, price, fx):
    """เลือก P/E: Forward ถ้ามีและน่าเชื่อถือ ไม่งั้น TTM
    - หุ้นแตกพาร์ใน 12 เดือน: ไม่ใช้ Fwd ถ้า EPS ปีหน้า > 3 เท่าของ EPS ย้อนหลัง (EPS ปีหน้าน่าจะยังไม่ปรับ)
    - ต่อท้าย * ถ้าหุ้นแตกพาร์/รวมพาร์ภายใน 12 เดือน (ข้อมูล EPS อาจยังไม่ปรับ ควรตรวจ)"""
    if not rec or not price:
        return None, None
    # EPS ของ Yahoo (trailingEps/forwardEps) อยู่ในสกุลเงินเดียวกับราคาซื้อขายแล้ว
    # (ตรวจกับ Tencent: EPS TTM ≈ HK$28–29 ตรงกับแหล่งอื่น ทั้งที่งบรายงานเป็น CNY) จึงไม่ต้องแปลงสกุลเงิน
    conv = 1.0
    star = ""
    ls = rec.get("lastSplit")
    if ls:
        try:
            if (dt.date.today() - dt.date.fromisoformat(ls)).days <= 365:
                star = "*"
        except ValueError:
            pass
    fwd, ttm = rec.get("fwdEps"), rec.get("ttmEps")
    use_fwd = fwd is not None and fwd > 0
    # หุ้นที่แตกพาร์ภายใน 12 เดือน และ EPS ปีหน้าสูงกว่า EPS ย้อนหลังเกิน 3 เท่า → EPS ปีหน้าน่าจะยังไม่ปรับตามการแตกพาร์
    # (ไม่ใช้กฎนี้กับหุ้นทั่วไป เพราะ Fwd EPS ของนักวิเคราะห์มักเป็นแบบ adjusted สูงกว่า GAAP EPS ย้อนหลังได้มากโดยปกติ)
    if use_fwd and star and ttm and ttm > 0 and fwd / ttm > 3:
        use_fwd = False
    if use_fwd:
        return round(price / (fwd * conv), 2), "Fwd" + star
    if ttm is not None and ttm > 0:
        return round(price / (ttm * conv), 2), "TTM" + star
    if ttm is not None and ttm <= 0:
        return None, "ขาดทุน"
    if rec.get("qtype") == "ETF" and rec.get("ttmPE"):
        return round(rec["ttmPE"], 2), "TTM"
    return None, None


def fetch_fx(ccys):
    """อัตราแลกเปลี่ยน (บาทต่อ 1 หน่วยสกุลเงิน) จาก Yahoo เช่น USDTHB=X"""
    import pandas as pd
    import yfinance as yf

    out = {"THB": 1.0}
    pairs = {c: f"{c}THB=X" for c in sorted({c for c in ccys if c and c != "THB"})}
    if not pairs:
        return out
    try:
        df = yf.download(list(pairs.values()), period="10d", interval="1d", group_by="ticker",
                         auto_adjust=False, progress=False, threads=True)
        for c, t in pairs.items():
            try:
                sub = df[t] if isinstance(df.columns, pd.MultiIndex) else df
                close = sub["Close"].dropna()
                if not close.empty:
                    out[c] = float(close.iloc[-1])
            except Exception:  # noqa: BLE001
                pass
    except Exception as e:  # noqa: BLE001
        log(f"FX error: {e!r}")
    log(f"FX (THB per unit): { {k: round(v, 5) for k, v in out.items()} }")
    return out


def fetch_yahoo_bk(symbols: list[str]):
    """สำรอง: ข้อมูล DR จาก Yahoo (SYMBOL.BK) — value = ผลรวม ราคาปิด x volume รายวัน (ค่าประมาณ)"""
    import pandas as pd
    import yfinance as yf

    out = {}
    for i in range(0, len(symbols), 80):
        chunk = [s + ".BK" for s in symbols[i:i + 80]]
        try:
            df = yf.download(chunk, period="2mo", interval="1d", group_by="ticker",
                             auto_adjust=False, progress=False, threads=True)
        except Exception as e:  # noqa: BLE001
            log(f"yahoo .BK batch error: {e}")
            continue
        for t in chunk:
            try:
                sub = (df[t] if isinstance(df.columns, pd.MultiIndex) else df)[["Close", "Volume"]].dropna()
                if sub.empty:
                    continue
                h = [(str(ix)[:10], float(r.Close), float(r.Volume), float(r.Close) * float(r.Volume))
                     for ix, r in sub.iterrows()]
                out[t[:-3]] = summarize_hist(h)
            except Exception:  # noqa: BLE001
                pass
        time.sleep(1)
    log(f"yahoo .BK fallback: {len(out)}/{len(symbols)} DRs")
    return out


# ข้อมูลตลาดของ underlying: (คำในชื่อตลาด, suffix ของ Yahoo, ประเทศ, สกุลเงิน)
EXCH_INFO = [
    ("hong kong", ".HK", "Hong Kong", "HKD"),
    ("tokyo", ".T", "Japan", "JPY"),
    ("shanghai", ".SS", "China", "CNY"),
    ("shenzhen", ".SZ", "China", "CNY"),
    ("hochiminh", ".VN", "Vietnam", "VND"),
    ("ho chi minh", ".VN", "Vietnam", "VND"),
    ("singapore", ".SI", "Singapore", "SGD"),
    ("taiwan", ".TW", "Taiwan", "TWD"),
    ("paris", ".PA", "France", "EUR"),
    ("amsterdam", ".AS", "Netherlands", "EUR"),
    ("milan", ".MI", "Italy", "EUR"),
    ("deutsche", ".DE", "Germany", "EUR"),
    ("xetra", ".DE", "Germany", "EUR"),
    ("copenhagen", ".CO", "Denmark", "DKK"),
    ("korea", ".KS", "South Korea", "KRW"),
    ("london", ".L", "United Kingdom", "GBP"),
    ("nasdaq", "", "United States", "USD"),
    ("new york", "", "United States", "USD"),
    ("nyse", "", "United States", "USD"),
    ("cboe", "", "United States", "USD"),
]


def derive_underlying(uname, uticker, exch):
    """สร้าง Yahoo ticker / ประเทศ / สกุลเงิน / ประเภท จากชื่อ underlying และชื่อตลาดที่ SET ให้มา
    ticker ใช้รหัสในวงเล็บท้ายชื่อ เช่น 'VISHAY INTERTECHNOLOGY, INC. (VSH)' -> VSH"""
    ex = str(exch or "").lower()
    info = next((e for e in EXCH_INFO if e[0] in ex), None)
    m = re.search(r"\(([A-Z0-9.\-]+)\)\s*$", str(uname or ""))
    code = m.group(1) if m else None
    yahoo = None
    if info and code:
        suffix = info[1]
        if suffix == ".HK" and code.isdigit():
            code = code.zfill(4)
        elif suffix == "":
            code = code.replace(".", "-")
        yahoo = code + suffix
    atype = "ETF" if re.search(r"\bETF\b|\bFUND\b", str(uname or ""), re.I) else "Stock"
    return yahoo, (info[2] if info else None), (info[3] if info else None), atype


def cleanup_repo_root():
    """ลบไฟล์ซ้ำที่อัปโหลดผิดที่ไว้ที่ชั้นนอกสุดของ repo (ทำครั้งเดียว — ถ้าไม่มีไฟล์ก็ไม่ทำอะไร)"""
    import subprocess
    stray = ["dr-data.json", "update_data.py", "update-data.yml", "underlying_map.csv",
             "requirements.txt", "download"]
    found = [f for f in stray if (ROOT / f).is_file()]
    if not found:
        return
    try:
        subprocess.run(["git", "rm", "-q", "--"] + found, cwd=ROOT, check=True)
        log(f"cleanup: removed stray root files {found}")
    except Exception as e:  # noqa: BLE001
        log(f"cleanup skipped: {e!r}")


def ratio_num(v):
    """'1,000 : 1' -> 1000.0"""
    m = re.match(r"\s*([\d,\.]+)\s*:\s*([\d,\.]+)", str(v or ""))
    if not m:
        return None
    a, b = float(m.group(1).replace(",", "")), float(m.group(2).replace(",", ""))
    return a / b if b else None


def norm_ratio(v):
    n = ratio_num(v)
    return round(n, 6) if n else str(v or "").strip()


def flat(d, out=None):
    """แบน dict ซ้อนชั้นให้เหลือชั้นเดียว (key ชั้นในสุดชนะ)"""
    out = {} if out is None else out
    if isinstance(d, dict):
        for k, v in d.items():
            if isinstance(v, dict):
                flat(v, out)
            elif not isinstance(v, list):
                out[k] = v
    return out


# ---------------------------------------------------------------- main
def load_map():
    with open(MAP, encoding="utf-8") as f:
        return {r["dr_symbol"].strip().upper(): r for r in csv.DictReader(f)}


def main():
    DEBUG.mkdir(exist_ok=True)
    cleanup_repo_root()
    prev = json.loads(DATA.read_text(encoding="utf-8"))
    prev_rows = {r[0]: r for r in prev["rows"]}
    mp = load_map()
    flags = []

    # ---- SET
    universe, hist, notes, info = [], {}, [], {}
    try:
        universe, hist, notes, info = fetch_set(sorted(mp))
    except Exception as e:  # noqa: BLE001
        log(f"SET fetch failed: {e!r}")
        notes.append(f"SET fetch failed: {e!r}")

    uni = {}
    for u in universe:
        s = gkey(u, "symbol")
        if s:
            uni[str(s).strip().upper()] = u
    if len(uni) < 100:
        log("universe too small/unavailable -> use previous DR list")
        flags.append("SET universe unavailable: used previous DR list")
        symbols = sorted(mp)
    else:
        symbols = sorted(uni)

    # หน่วยของ value: เทียบกับไฟล์เดิม ถ้า API ส่งมาเป็นพันบาทจะคูณ 1000
    summ = {s: summarize_hist(h) for s, h in hist.items() if h}
    ratios = [summ[s]["val"] / prev_rows[s][I["val"]] for s in summ
              if s in prev_rows and prev_rows[s][I["val"]] and summ[s]["val"]]
    mult = 1
    if ratios:
        med = statistics.median(ratios)
        log(f"value ratio new/prev median = {med:.4f} (n={len(ratios)})")
        if 0.0002 < med < 0.005:
            mult = 1000
            log("value looks like '000 THB -> multiply by 1000")

    # ---- สำรองจาก Yahoo .BK สำหรับ DR ที่ SET ไม่มีข้อมูล
    missing = [x for x in symbols if x not in summ]
    bk = {}
    if missing:
        try:
            bk = fetch_yahoo_bk(missing)
        except Exception as e:  # noqa: BLE001
            log(f"yahoo .BK failed: {e!r}")
        if bk:
            flags.append(f"{len(bk)} DR ใช้ข้อมูลสำรองจาก Yahoo (.BK): 1M Value เป็นค่าประมาณ ราคาปิด x volume")

    # ---- rows
    rows, new_syms, ratio_changes, ratio_samples = [], [], [], []
    for s in symbols:
        base = list(prev_rows.get(s) or [None] * len(COLS))
        base += [None] * (len(COLS) - len(base))
        base[I["sym"]] = s
        m = mp.get(s)
        if m:
            base[I["issuer"]] = m["issuer"]; base[I["ratio"]] = m["conversion_ratio"]
            base[I["uname"]] = m["underlying_name"]; base[I["uticker"]] = m["underlying_ticker"]
            base[I["yticker"]] = m["yahoo_ticker"]; base[I["exch"]] = m["exchange"]
            base[I["country"]] = m["country"]; base[I["atype"]] = m["asset_type"]; base[I["ccy"]] = m["currency"]
        else:
            u = dict(uni.get(s, {}))
            u.update({k: v for k, v in flat(info.get(s, {})).items() if v not in (None, "")})
            new_syms.append(s)
            got = {
                "issuer": gkey(u, "issuerName", "issuerNameEn", "issuer", "drIssuer"),
                "uname": gkey(u, "underlyingName", "underlyingNameEn", "underlyingSecurityName", "underlying"),
                "uticker": gkey(u, "underlyingSymbol", "underlyingTicker", "underlyingCode"),
                "exch": gkey(u, "underlyingExchange", "underlyingMarket", "foreignExchange"),
                "ratio": gkey(u, "conversionRatio", "ratio", "drRatio"),
            }
            for k, v in got.items():
                if v is not None:
                    base[I[k]] = v
            if not base[I["uname"]] or str(base[I["uname"]]).startswith("(NEW"):
                base[I["uname"]] = "(NEW – ต้องเพิ่มใน underlying_map.csv)"
            if not base[I["uticker"]]:
                base[I["uticker"]] = re.sub(r"\d+$", "", s)
            y, ctry, ccy, at = derive_underlying(base[I["uname"]], base[I["uticker"]], base[I["exch"]])
            base[I["yticker"]] = base[I["yticker"]] or y
            base[I["country"]] = base[I["country"]] or ctry
            base[I["ccy"]] = base[I["ccy"]] or ccy
            base[I["atype"]] = base[I["atype"]] or at
        fi = flat(info.get(s, {}))
        raw_ratio = gkey(fi, "exerciseRatio", "conversionRatio", "drRatio", "ratio")
        if raw_ratio is not None and len(ratio_samples) < 5:
            ratio_samples.append(f"{s}={raw_ratio!r}")
        set_ratio = raw_ratio if ratio_num(raw_ratio) else None  # ใช้เฉพาะรูปแบบ 'a : b' ที่ตีความได้แน่นอน
        if set_ratio and norm_ratio(set_ratio) != norm_ratio(base[I["ratio"]]):
            if m:
                ratio_changes.append(f"{s}: {base[I['ratio']]} -> {set_ratio}")
            base[I["ratio"]] = set_ratio
        h = summ.get(s)
        if h:
            base[I["drpx"]] = h["close"]
            base[I["vol"]] = h["vol"]
            base[I["val"]] = h["val"] * mult
            base[I["days"]] = h["days"]
        elif s in bk:
            h = bk[s]
            base[I["drpx"]] = h["close"]; base[I["vol"]] = h["vol"]
            base[I["val"]] = round(h["val"], 2); base[I["days"]] = h["days"]
        rows.append(base)
    log(f"SET exerciseRatio samples: {ratio_samples}")
    if ratio_changes:
        log(f"ratio updated from SET ({len(ratio_changes)}): {ratio_changes}")
    if new_syms:
        log(f"DRs not in underlying_map.csv (auto-mapped from SET info): {len(new_syms)}")
        unk = [r[0] for r in rows if r[0] in new_syms and (not r[I["yticker"]] or str(r[I["uname"]]).startswith("(NEW"))]
        if unk:
            flags.append(f"DR ใหม่ที่ยังจับคู่ underlying ไม่ได้: {', '.join(unk)}")

    # ---- Yahoo
    try:
        yq = fetch_yahoo([ysym(r[I["yticker"]]) for r in rows])
    except Exception as e:  # noqa: BLE001
        log(f"Yahoo failed: {e!r}"); yq = {}
        flags.append("Yahoo unavailable: kept previous underlying prices")
    miss_y = sorted({r[I["yticker"]] for r in rows if r[I["yticker"]] and ysym(r[I["yticker"]]) not in yq})
    if miss_y and yq:
        flags.append(f"Yahoo ไม่มีข้อมูล: {', '.join(miss_y)}")
    for r in rows:
        q = yq.get(ysym(r[I["yticker"]]))
        if q:
            r[I["price"]] = round(q["price"], 4)
            r[I["dy"]] = round(q["dy"], 6) if q["dy"] is not None else None
            if q["dy"] and q["dy"] > 0.15 and r[I["atype"]] != "ETF":
                flags.append(f"{r[0]}: dividend yield {q['dy']:.1%} > 15% – check")

    # ---- P/E และ ROIC (cache อยู่ใน dr-data.json ใต้ key "fund")
    fund = dict(prev.get("fund") or {})
    try:
        fund = fetch_fundamentals([ysym(r[I["yticker"]]) for r in rows], fund)
    except Exception as e:  # noqa: BLE001
        log(f"fundamentals failed: {e!r}")
    try:
        fx = fetch_fx([r[I["ccy"]] for r in rows] + [f.get("fcur") for f in fund.values()])
    except Exception as e:  # noqa: BLE001
        log(f"FX failed: {e!r}"); fx = {}
    for r in rows:
        rec = fund.get(ysym(r[I["yticker"]]))
        r[I["pe"]], r[I["pebasis"]] = pe_for(rec, r[I["price"]], fx)
        r[I["roic"]] = rec.get("roic") if rec else None
        r[I["roicfy"]] = rec.get("roicfy") if rec else None
    n_fwd = sum(1 for r in rows if str(r[I["pebasis"]]).startswith("Fwd"))
    n_ttm = sum(1 for r in rows if str(r[I["pebasis"]]).startswith("TTM"))
    split_t = sorted({r[I["yticker"]] for r in rows if str(r[I["pebasis"]]).endswith("*")})
    if split_t:
        log(f"P/E marked * (split within 12 months, check EPS): {split_t}")
    log(f"P/E basis: Fwd {n_fwd}, TTM {n_ttm}, none {len(rows) - n_fwd - n_ttm}; "
        f"ROIC available {sum(1 for r in rows if r[I['roic']] is not None)}/{len(rows)}")

    # ---- Premium / Discount ของ DR เทียบกับมูลค่าจริง
    #   มูลค่าจริงต่อ 1 DR (บาท) = ราคาหุ้นแม่ x อัตราแลกเปลี่ยน / ratio
    #   Premium (%) = ราคา DR / มูลค่าจริง - 1   (+ = DR แพงกว่ามูลค่าจริง, - = ถูกกว่า)
    alerts = []
    for r in rows:
        n, px, dpx, f = ratio_num(r[I["ratio"]]), r[I["price"]], r[I["drpx"]], fx.get(r[I["ccy"]])
        r[I["prem"]] = None
        if n and px and dpx and f:
            fair = px * f / n
            prem = dpx / fair - 1
            r[I["prem"]] = round(prem, 5)
            if abs(prem) > 0.25:
                alerts.append({"sym": r[0], "uname": r[I["uname"]], "uticker": r[I["yticker"]],
                               "prem": round(prem, 4), "drpx": dpx, "fair": round(fair, 4), "val": r[I["val"]]})
    alerts.sort(key=lambda a: -abs(a["prem"]))
    if alerts:
        log(f"DR trading >25% away from fair value ({len(alerts)}): "
            + ", ".join(f"{a['sym']} {a['prem']:+.1%}" for a in alerts))
        flags.append("DR ที่ราคาห่างจากมูลค่าจริงเกิน 25%: " + ", ".join(
            f"{a['sym']} ({a['uname']}) {a['prem']:+.1%}" for a in alerts))

    # ---- rank by 1M value inside each underlying group
    groups = {}
    for r in rows:
        groups.setdefault((r[I["uticker"]], r[I["exch"]]), []).append(r)
    for g in groups.values():
        g.sort(key=lambda r: -(r[I["val"]] or 0))
        for i, r in enumerate(g, 1):
            r[I["rank"]] = i
            r[I["sel"]] = "Y" if i == 1 else "N"

    # ---- safety
    if not summ and not yq and not bk:
        log("ABORT: both SET and Yahoo returned nothing; file not written")
        write_debug(notes, flags, {})
        sys.exit(1)
    if not (0.8 * len(mp) <= len(rows) <= 2 * len(mp)):
        log(f"ABORT: DR count {len(rows)} outside expected range vs map {len(mp)}; file not written")
        write_debug(notes, flags, {})
        sys.exit(1)

    dates = sorted(h["date"] for h in list(summ.values()) + list(bk.values()))
    as_of = dates[-1] if dates else prev.get("asOf")
    out = {
        "asOf": as_of,
        "generatedAt": dt.datetime.now(BKK).strftime("%Y-%m-%d %H:%M (เวลาไทย)"),
        "source": "set.or.th + Yahoo Finance",
        "stats": {"dr": len(rows), "underlying": len(groups), "setHist": len(summ), "yahooBK": len(bk), "yahoo": len(yq)},
        "flags": flags,
        "alerts": alerts,
        "fund": fund,
        "fx": fx,
        "rows": rows,
    }
    DATA.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    log(f"wrote {DATA.name}: {len(rows)} DR, {len(groups)} underlying, asOf {as_of}")
    write_debug(notes, flags, out["stats"])


def write_debug(notes, flags, stats):
    DEBUG.mkdir(exist_ok=True)
    (DEBUG / "summary.json").write_text(json.dumps({"notes": notes, "flags": flags, "stats": stats}, ensure_ascii=False, indent=1))
    (DEBUG / "log.txt").write_text("\n".join(log_lines), encoding="utf-8")


if __name__ == "__main__":
    main()
