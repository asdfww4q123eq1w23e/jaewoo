#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
자산관리 허브 3대 지표 다중 출처 자동 업데이터 (표준 라이브러리 전용, pip 설치 불필요)

출처 이중화·독립화 구조 (특정 사이트가 사라져도 계속 자동 갱신됨):
  1. 버블지수 (M0/S&P 500 괴리율)
     - 1차: FRED 공식 본원통화(BOGMBASE) + Yahoo Finance(^GSPC) 직접 계산
            공식: (S&P 500 ÷ M0(십억$) - 1) × 100
     - 2차: BUSTUDY (/fair-value)
  2. 나스닥 100 TTM PER (+ 역사적 중위값)
     - 1차: BUSTUDY (/fair-value)  [기존 중위값 25.91x 기준과 동일]
     - 2차: Siblis Research (nasdaq-100-pe-ratio, TTM trailing P/E)
     - 3차: worldperatio.com (nasdaq-100)
  3. SCHD TTM 배당률 (주가 · 최근 12개월 배당합)
     - 1차: Yahoo Finance 공개 차트 API 직접 계산
     - 2차: BUSTUDY (/fair-value)

결과는 data.json (GitHub Pages/HTTP용) 과 data.js (로컬 file:// 즉시 로드용) 둘 다 저장됩니다.

사용 예:
  python update_data.py                # 3개 지표 자동 수집 (다중 출처 + 자동 백업)
  python update_data.py --auto         # 비대화형 자동 모드 (스케줄러 / GitHub Actions)
  python update_data.py --bubble 30.0 --per 26.5   # 특정 값만 수동 덮어쓰기
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import html as html_lib
import io
import json
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_JSON = BASE_DIR / "data.json"
DATA_JS = BASE_DIR / "data.js"

KST = dt.timezone(dt.timedelta(hours=9))

# 공식/독립 출처 URL
YAHOO_SCHD_URL = "https://query1.finance.yahoo.com/v8/finance/chart/SCHD?range=2y&interval=1d&events=div"
YAHOO_SP500_URL = "https://query1.finance.yahoo.com/v8/finance/chart/%5EGSPC?range=5d&interval=1d"
FRED_M0_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=BOGMBASE&cosd=2024-01-01"

# 보조/교차검증 출처 URL
BUSTUDY_FV_URL = "https://bustudy.kr/fair-value"
SIBLIS_NDX_URL = "https://siblisresearch.com/data/nasdaq-100-pe-ratio/"
WORLDPERATIO_NDX_URL = "https://worldperatio.com/index/nasdaq-100/"

DEFAULT_DATA = {
    "schemaVersion": 2,
    "updatedAt": "2026-12-22 21:10",
    "updatedAtIso": "2026-12-22T21:10:00+09:00",
    "asOfDate": None,
    "sourceLabel": "초기 스냅샷",
    "bubble": 33.72,
    "per": 27.6,
    "perMedian": 25.91,
    "schdDiv": 1.0557,
    "schdPrice": 34.19,
    "schdOverride": None,
    "sources": {
        "bubble": {"status": "snapshot", "label": "초기 스냅샷", "note": "FRED M0 + Yahoo S&P500"},
        "per": {"status": "snapshot", "label": "초기 스냅샷", "note": "BUSTUDY / Siblis Research"},
        "schd": {"status": "snapshot", "label": "초기 스냅샷", "note": "Yahoo Finance / BUSTUDY"},
    },
}

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def load_existing() -> dict:
    if DATA_JSON.exists():
        try:
            loaded = json.loads(DATA_JSON.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                merged = dict(DEFAULT_DATA)
                merged.update(loaded)
                merged["sources"] = {
                    **DEFAULT_DATA["sources"],
                    **(loaded.get("sources") or {}),
                }
                return merged
        except Exception as exc:
            print(f"[경고] 기존 data.json 읽기 실패, 기본값 사용: {exc}")
    return json.loads(json.dumps(DEFAULT_DATA))


def http_get_text(url: str, timeout: int = 12, accept: str = "text/html,application/json,text/csv") -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": accept,
            "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="ignore")


def http_get_with_curl_fallback(url: str, timeout: int = 12) -> str:
    """FRED처럼 Python urllib TLS에서 느릴 때 시스템 curl(curl.exe/curl)을 우선 사용."""
    curl_bin = shutil.which("curl") or shutil.which("curl.exe")
    if curl_bin:
        try:
            proc = subprocess.run(
                [curl_bin, "-fsSL", "-m", str(timeout), "-A", USER_AGENT, url],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="ignore",
                timeout=timeout + 3,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout
        except Exception:
            pass
    return http_get_text(url, timeout=timeout)


def strip_tags(fragment: str) -> str:
    text = re.sub(r"<script[\s\S]*?</script>", " ", fragment, flags=re.I)
    text = re.sub(r"<style[\s\S]*?</style>", " ", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", html_lib.unescape(text)).strip()


def extract_row_and_detail(page_html: str, asset_id: str) -> tuple[str, str]:
    row_match = re.search(rf'<tr[^>]*data-id="{re.escape(asset_id)}"[\s\S]*?</tr>', page_html, flags=re.I)
    detail_match = re.search(rf'<tr[^>]*id="detail-{re.escape(asset_id)}"[\s\S]*?</tr>', page_html, flags=re.I)
    return (row_match.group(0) if row_match else ""), (detail_match.group(0) if detail_match else "")


# ---------------------------------------------------------------------------
# 1) 독립/공식 출처 수집 함수들
# ---------------------------------------------------------------------------

def fetch_schd_yahoo() -> dict:
    """Yahoo Finance v8 차트 API: SCHD 최신가 + 최근 365일 배당 합산."""
    payload = json.loads(http_get_text(YAHOO_SCHD_URL, timeout=12, accept="application/json"))
    results = (payload.get("chart") or {}).get("result") or []
    if not results:
        raise ValueError("Yahoo Finance SCHD 응답 없음")

    res = results[0]
    meta = res.get("meta") or {}
    price = meta.get("regularMarketPrice")
    if price is None or float(price) <= 0:
        closes = ((res.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
        closes = [c for c in closes if c is not None and c > 0]
        if not closes:
            raise ValueError("SCHD 종가 없음")
        price = closes[-1]

    market_ts = int(meta.get("regularMarketTime") or dt.datetime.now(dt.timezone.utc).timestamp())
    market_date = dt.datetime.fromtimestamp(market_ts, KST).strftime("%Y-%m-%d")
    cutoff_ts = market_ts - 365 * 86400
    dividends = (res.get("events") or {}).get("dividends") or {}

    ttm_sum = 0.0
    div_count = 0
    for item in dividends.values():
        ts = int(item.get("date") or 0)
        amt = float(item.get("amount") or 0.0)
        if cutoff_ts <= ts <= market_ts + 86400 and amt > 0:
            ttm_sum += amt
            div_count += 1

    if ttm_sum <= 0:
        raise ValueError("최근 12개월 배당 내역 없음")

    price = round(float(price), 2)
    div_sum = round(ttm_sum, 4)
    return {
        "price": price,
        "divSum": div_sum,
        "yieldPct": round((div_sum / price) * 100.0, 2),
        "divCount": div_count,
        "asOfDate": market_date,
    }


def fetch_bubble_fred_yahoo() -> dict:
    """FRED 공식 본원통화(BOGMBASE, 십억$) + Yahoo Finance S&P 500(^GSPC) 직접 계산."""
    # (a) FRED BOGMBASE 최근 값
    raw_csv = http_get_with_curl_fallback(FRED_M0_URL, timeout=12)
    rows = []
    reader = csv.reader(io.StringIO(raw_csv))
    next(reader, None)
    for row in reader:
        if len(row) >= 2 and row[1].strip() not in ("", "."):
            rows.append((row[0].strip(), float(row[1].strip())))
    if not rows:
        raise ValueError("FRED BOGMBASE 데이터 없음")
    m0_date, m0_val = rows[-1]
    if m0_val <= 0:
        raise ValueError("FRED BOGMBASE 값이 올바르지 않음")

    # (b) Yahoo Finance S&P 500 최신가
    sp_payload = json.loads(http_get_text(YAHOO_SP500_URL, timeout=12, accept="application/json"))
    sp_res = ((sp_payload.get("chart") or {}).get("result") or [None])[0]
    if not sp_res:
        raise ValueError("Yahoo Finance ^GSPC 응답 없음")
    sp_meta = sp_res.get("meta") or {}
    sp_price = float(sp_meta.get("regularMarketPrice") or 0.0)
    if sp_price <= 0:
        raise ValueError("S&P 500 종가 없음")
    sp_ts = int(sp_meta.get("regularMarketTime") or dt.datetime.now(dt.timezone.utc).timestamp())
    sp_date = dt.datetime.fromtimestamp(sp_ts, KST).strftime("%Y-%m-%d")

    # (c) 괴리율 계산: (S&P 500 ÷ M0(십억$) - 1) × 100
    gap = round(((sp_price / m0_val) - 1.0) * 100.0, 2)
    return {
        "value": gap,
        "spPrice": round(sp_price, 2),
        "spDate": sp_date,
        "m0Value": round(m0_val, 1),
        "m0Date": m0_date,
        "asOfDate": sp_date,
    }


def fetch_nasdaq_per_siblis() -> dict:
    """독립 백업: Siblis Research Nasdaq-100 trailing P/E."""
    text = strip_tags(http_get_text(SIBLIS_NDX_URL, timeout=12))
    m = re.search(r"NASDAQ\s*100\s+trades\s+at\s+(\d{1,3}\.\d{1,2})\s+times\s+trailing\s+earnings", text, flags=re.I)
    if not m:
        raise ValueError("Siblis Research trailing P/E 패턴 미감지")
    return {"value": round(float(m.group(1)), 2), "median": None, "asOfDate": None}


def fetch_nasdaq_per_worldperatio() -> dict:
    """최후 백업: worldperatio.com Nasdaq-100 P/E."""
    text = strip_tags(http_get_text(WORLDPERATIO_NDX_URL, timeout=12))
    m = re.search(r"Nasdaq\s*100\s+Index\s+P/E\s+Ratio\s+(\d{1,3}\.\d{1,2})", text, flags=re.I)
    if not m:
        raise ValueError("worldperatio.com P/E 패턴 미감지")
    return {"value": round(float(m.group(1)), 2), "median": None, "asOfDate": None}


def fetch_bustudy_fair_value() -> dict:
    """교차/보조 출처: BUSTUDY /fair-value (버블지수 · 나스닥100 PER · SCHD)."""
    raw = http_get_text(BUSTUDY_FV_URL, timeout=12)
    result: dict = {"asOfDate": None, "bubble": None, "per": None, "schd": None}

    _, sp_detail = extract_row_and_detail(raw, "sp500")
    if sp_detail:
        sp_text = strip_tags(sp_detail)
        m_gap = re.search(r"현재 괴리율\s*([+-]?\d+(?:\.\d+)?)%", sp_text) or re.search(
            r"괴리율\s*\(([+-]?\d+(?:\.\d+)?)%\)", sp_text
        )
        m_date = re.search(r"데이터 기준일:\s*(\d{4}-\d{2}-\d{2})", sp_text)
        m_pct = re.search(r"역사적\s*(\d+(?:\.\d+)?)%\s*분위", sp_text)
        if m_gap:
            result["bubble"] = {
                "value": round(float(m_gap.group(1)), 2),
                "percentile": float(m_pct.group(1)) if m_pct else None,
                "asOfDate": m_date.group(1) if m_date else None,
            }
            if m_date:
                result["asOfDate"] = m_date.group(1)

    _, nq_detail = extract_row_and_detail(raw, "nasdaq")
    if nq_detail:
        nq_text = strip_tags(nq_detail)
        m_per = re.search(r"현재 PER\s*\((\d+(?:\.\d+)?)x?\)", nq_text)
        m_med = re.search(r"역사적 중위값\s*\((\d+(?:\.\d+)?)x?\)", nq_text) or re.search(
            r"역사적 중위 PER\s*(\d+(?:\.\d+)?)x", nq_text
        )
        m_date = re.search(r"데이터 기준일:\s*(\d{4}-\d{2}-\d{2})", nq_text)
        if m_per:
            result["per"] = {
                "value": round(float(m_per.group(1)), 2),
                "median": round(float(m_med.group(1)), 2) if m_med else None,
                "asOfDate": m_date.group(1) if m_date else None,
            }
            if m_date and not result["asOfDate"]:
                result["asOfDate"] = m_date.group(1)

    schd_row, schd_detail = extract_row_and_detail(raw, "schd")
    if schd_row or schd_detail:
        row_text = strip_tags(schd_row)
        det_text = strip_tags(schd_detail)
        m_price = re.search(r'fv-price-main[^>]*>\s*\$(\d+(?:\.\d+)?)', schd_row) or re.search(
            r"\$(\d+(?:\.\d+)?)", row_text
        )
        m_div = re.search(r"최근 4분기 배당합\s*\$(\d+(?:\.\d+)?)", det_text) or re.search(
            r"TTM 배당\s*\$(\d+(?:\.\d+)?)", row_text
        )
        m_yield = re.search(r"TTM 배당률은\s*(\d+(?:\.\d+)?)%", det_text) or re.search(
            r"TTM 배당률\s*(\d+(?:\.\d+)?)%", row_text
        )
        m_date = re.search(r"데이터 기준일:\s*(\d{4}-\d{2}-\d{2})", det_text)
        if m_price and (m_div or m_yield):
            price = float(m_price.group(1))
            div_sum = float(m_div.group(1)) if m_div else (price * float(m_yield.group(1)) / 100.0)
            yield_pct = float(m_yield.group(1)) if m_yield else (div_sum / price) * 100.0
            result["schd"] = {
                "price": round(price, 2),
                "divSum": round(div_sum, 4),
                "yieldPct": round(yield_pct, 2),
                "asOfDate": m_date.group(1) if m_date else None,
            }
    return result


def save_outputs(data: dict) -> None:
    json_text = json.dumps(data, ensure_ascii=False, indent=2)
    DATA_JSON.write_text(json_text + "\n", encoding="utf-8")
    js_text = (
        "// Auto-generated by update_data.py (for file:// local loading without CORS)\n"
        f"window.AM_LIVE_DATA = {json_text};\n"
    )
    DATA_JS.write_text(js_text, encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="자산관리 허브 3대 지표 다중 출처 자동 업데이터")
    parser.add_argument("--auto", action="store_true", help="비대화형 자동 모드 (기본값과 동일)")
    parser.add_argument("--bubble", type=float, default=None, help="버블지수 괴리율(%%) 수동 지정")
    parser.add_argument("--per", type=float, default=None, help="나스닥 100 TTM PER 수동 지정")
    parser.add_argument("--per-median", type=float, default=None, help="나스닥 100 PER 중위값 수동 지정")
    parser.add_argument("--skip-fetch", action="store_true", help="외부 조회 건너뛰기")
    args = parser.parse_args()

    data = load_existing()
    data["schemaVersion"] = 2
    now_kst = dt.datetime.now(KST)

    print("=" * 64)
    print(f"자산관리 허브 다중 출처 자동 업데이트 ({now_kst.strftime('%Y-%m-%d %H:%M KST')})")
    print("=" * 64)

    # BUSTUDY는 필요할 때만 1회 호출(캐시)
    bustudy_cache: dict | None = None
    def get_bustudy() -> dict:
        nonlocal bustudy_cache
        if bustudy_cache is None:
            try:
                bustudy_cache = fetch_bustudy_fair_value()
            except Exception as exc:
                print(f"  [참고] BUSTUDY 조회 실패 (독립 출처로 계속 진행): {exc}")
                bustudy_cache = {}
        return bustudy_cache

    as_of_dates: list[str] = []

    # ------------------------------------------------------------------
    # [1/3] 버블지수: 1차 FRED(BOGMBASE) + Yahoo(^GSPC) 직접 계산 → 2차 BUSTUDY
    # ------------------------------------------------------------------
    print("[1/3] 버블지수 (M0/S&P 500 괴리율)...")
    if args.bubble is not None:
        data["bubble"] = round(args.bubble, 2)
        data["sources"]["bubble"] = {"status": "manual", "label": "직접 지정", "note": "CLI --bubble"}
        print(f"  -> {data['bubble']:+.2f}% (직접 지정)")
    elif not args.skip_fetch:
        try:
            bf = fetch_bubble_fred_yahoo()
            data["bubble"] = bf["value"]
            note = f"S&P {bf['spPrice']:.2f} ({bf['spDate']}) ÷ M0 {bf['m0Value']:.1f} ({bf['m0Date']})"
            data["sources"]["bubble"] = {"status": "auto", "label": "FRED+Yahoo 직접계산", "note": note}
            as_of_dates.append(bf["spDate"])
            print(f"  -> {data['bubble']:+.2f}% [1차 FRED+Yahoo] {note}")
        except Exception as exc:
            print(f"  -> [1차 실패] FRED+Yahoo 오류({exc}) -> 2차 BUSTUDY 시도")
            bv = get_bustudy().get("bubble")
            if bv:
                data["bubble"] = bv["value"]
                note = f"기준일 {bv['asOfDate']}" if bv.get("asOfDate") else "BUSTUDY 백업"
                data["sources"]["bubble"] = {"status": "auto", "label": "BUSTUDY 백업", "note": note}
                if bv.get("asOfDate"):
                    as_of_dates.append(bv["asOfDate"])
                print(f"  -> {data['bubble']:+.2f}% [2차 BUSTUDY 백업] {note}")
            else:
                data["sources"]["bubble"] = {"status": "cached", "label": "이전값 유지", "note": "모든 출처 실패"}
                print(f"  -> {data['bubble']:+.2f}% (이전값 유지)")

    # ------------------------------------------------------------------
    # [2/3] 나스닥 100 TTM PER: 1차 BUSTUDY → 2차 Siblis → 3차 worldperatio
    # ------------------------------------------------------------------
    print("[2/3] 나스닥 100 TTM PER...")
    if args.per is not None:
        data["per"] = round(max(0.0, args.per), 2)
        if args.per_median is not None:
            data["perMedian"] = round(max(0.0, args.per_median), 2)
        data["sources"]["per"] = {"status": "manual", "label": "직접 지정", "note": "CLI --per"}
        print(f"  -> {data['per']:.1f}x / 중위 {data['perMedian']:.2f}x (직접 지정)")
    elif not args.skip_fetch:
        bv_per = get_bustudy().get("per")
        if bv_per:
            data["per"] = bv_per["value"]
            if bv_per.get("median") is not None:
                data["perMedian"] = bv_per["median"]
            note = f"기준일 {bv_per['asOfDate']}" if bv_per.get("asOfDate") else ""
            data["sources"]["per"] = {"status": "auto", "label": "BUSTUDY 자동", "note": note}
            if bv_per.get("asOfDate"):
                as_of_dates.append(bv_per["asOfDate"])
            print(f"  -> {data['per']:.1f}x / 중위 {data['perMedian']:.2f}x [1차 BUSTUDY] {note}")
        else:
            print("  -> [1차 실패] BUSTUDY 없음 -> 2차 Siblis Research 시도")
            try:
                sp_pe = fetch_nasdaq_per_siblis()
                data["per"] = sp_pe["value"]
                data["sources"]["per"] = {
                    "status": "auto",
                    "label": "Siblis Research 백업",
                    "note": f"TTM trailing P/E (중위값 {data['perMedian']:.2f}x 유지)",
                }
                print(f"  -> {data['per']:.2f}x [2차 Siblis Research]")
            except Exception as exc1:
                print(f"  -> [2차 실패] Siblis 오류({exc1}) -> 3차 worldperatio 시도")
                try:
                    wp_pe = fetch_nasdaq_per_worldperatio()
                    data["per"] = wp_pe["value"]
                    data["sources"]["per"] = {
                        "status": "auto",
                        "label": "worldperatio 백업",
                        "note": f"추정 P/E (중위값 {data['perMedian']:.2f}x 유지)",
                    }
                    print(f"  -> {data['per']:.2f}x [3차 worldperatio]")
                except Exception as exc2:
                    data["sources"]["per"] = {"status": "cached", "label": "이전값 유지", "note": "모든 출처 실패"}
                    print(f"  -> {data['per']:.1f}x (이전값 유지: {exc2})")

    # ------------------------------------------------------------------
    # [3/3] SCHD TTM 배당률: 1차 Yahoo Finance 직접 계산 → 2차 BUSTUDY
    # ------------------------------------------------------------------
    print("[3/3] SCHD TTM 배당률...")
    if not args.skip_fetch:
        try:
            ys = fetch_schd_yahoo()
            data["schdDiv"] = ys["divSum"]
            data["schdPrice"] = ys["price"]
            data["schdOverride"] = None
            note = f"TTM 배당 {ys['divCount']}회 (${ys['divSum']:.4f} ÷ ${ys['price']:.2f})"
            data["sources"]["schd"] = {"status": "auto", "label": "Yahoo Finance 직접계산", "note": note}
            as_of_dates.append(ys["asOfDate"])
            print(f"  -> {ys['yieldPct']:.2f}% [1차 Yahoo Finance] {note}")
        except Exception as exc:
            print(f"  -> [1차 실패] Yahoo 오류({exc}) -> 2차 BUSTUDY 시도")
            bv_s = get_bustudy().get("schd")
            if bv_s:
                data["schdDiv"] = bv_s["divSum"]
                data["schdPrice"] = bv_s["price"]
                data["schdOverride"] = None
                note = f"${bv_s['divSum']:.4f} ÷ ${bv_s['price']:.2f}"
                data["sources"]["schd"] = {"status": "auto", "label": "BUSTUDY 백업", "note": note}
                print(f"  -> {bv_s['yieldPct']:.2f}% [2차 BUSTUDY 백업] {note}")
            else:
                data["sources"]["schd"] = {"status": "cached", "label": "이전값 유지", "note": "모든 출처 실패"}
                print("  -> 이전값 유지")

    # 메타데이터 저장
    if as_of_dates:
        data["asOfDate"] = max(as_of_dates)
    data["updatedAt"] = now_kst.strftime("%Y-%m-%d %H:%M")
    data["updatedAtIso"] = now_kst.isoformat(timespec="seconds")

    statuses = [v.get("status") for v in data["sources"].values()]
    if all(st == "auto" for st in statuses):
        data["sourceLabel"] = "3종 다중출처 자동"
    elif "auto" in statuses:
        data["sourceLabel"] = "부분 자동 연동"
    elif "manual" in statuses:
        data["sourceLabel"] = "수동 지정 포함"
    else:
        data["sourceLabel"] = "이전값 유지"

    save_outputs(data)
    print("-" * 64)
    print(f"저장 완료: {DATA_JSON.name}, {DATA_JS.name}")
    print(f"상태: {data['sourceLabel']} | 기준일: {data.get('asOfDate') or '-'} | 갱신: {data['updatedAt']} KST")
    print("=" * 64)
    return 0


if __name__ == "__main__":
    sys.exit(main())
