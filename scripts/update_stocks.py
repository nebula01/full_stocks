import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup

ROOT_DIR = Path(__file__).resolve().parent.parent
OUTPUT_PATH = ROOT_DIR / "stocks.json"

# 1,500억 원 이상 필터링 전 누락 방지를 위한 기본 버퍼(1,200억 원)
DEFAULT_MIN_CAP = 120_000_000_000

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": "https://finance.naver.com/",
}

# ETF/ETN/펀드/리츠/스팩 등 일반 보통주가 아닌 항목을 걸러내기 위한 패턴
EXCLUDED_CONTAINS_KEYWORDS = (
    "스팩",
    "SPAC",
    "ETN",
    "ETF",
    "리츠",
    "REIT",
    "우선주",
    "전환우선주",
    "선박투자",
    "인프라",
    "맥쿼리인프라",
    "KODEX",
    "TIGER",
    "KBSTAR",
    "RISE",
    "ACE",
    "SOL",
    "HANARO",
    "PLUS",
    "KOSEF",
    "ARIRANG",
    "TIMEFOLIO",
    "WOORI",
    "TREX",
    "파워",
    "마이다스",
    "네비게이터",
    "KIWOOM",
)

# 끝자리 우선주 패턴: 예) 삼성전자우, 한화솔루션우, SK하이닉스우, 1우, 2우B, 우C 등
PREFERRED_TAIL_REGEX = re.compile(r"(?:우|[0-9]+우|[0-9]*우[A-Z0-9]+)$")


def parse_int(text: str) -> int:
    cleaned = re.sub(r"[^0-9-]", "", text or "")
    return int(cleaned) if cleaned else 0


def is_ordinary_stock(name: str) -> bool:
    """오직 일반 보통주(일반종목)만 True를 반환."""
    if not name:
        return False

    normalized = name.strip()
    upper_name = normalized.upper()

    for kw in EXCLUDED_CONTAINS_KEYWORDS:
        if kw.upper() in upper_name:
            return False

    if PREFERRED_TAIL_REGEX.search(normalized):
        return False

    paren_matches = re.findall(r"\(([^)]+)\)", normalized)
    for inner in paren_matches:
        inner_upper = inner.strip().upper()
        if any(
            tag in inner_upper
            for tag in ("우", "우선", "스팩", "SPAC", "ETF", "ETN", "리츠", "REIT", "펀드")
        ):
            return False

    return True


def fetch_market_page(session: requests.Session, sosok: int, page: int) -> list[dict]:
    url = "https://finance.naver.com/sise/sise_market_sum.naver"
    params = {"sosok": sosok, "page": page}
    resp = session.get(url, params=params, headers=HEADERS, timeout=15)
    resp.raise_for_status()
    resp.encoding = "euc-kr"

    soup = BeautifulSoup(resp.text, "html.parser")
    table = soup.select_one("table.type_2")
    if not table:
        print(f"[DEBUG] table.type_2 없음 (sosok={sosok}, page={page}, html_len={len(resp.text)})")
        return []

    rows = table.select("tr")
    items: list[dict] = []
    debug_printed = False

    for tr in rows:
        cols = [td.get_text(" ", strip=True) for td in tr.select("td")]
        link = tr.select_one("a.tltle")
        if not link or len(cols) < 7:
            continue

        href = link.get("href", "")
        match = re.search(r"code=(\d{6})", href)
        if not match:
            continue

        code = match.group(1)
        name = link.get_text(strip=True)

        if not debug_printed and page == 1:
            print(f"[DEBUG] sosok={sosok} sample cols(len={len(cols)}): {cols}")
            debug_printed = True

        if not is_ordinary_stock(name):
            continue

        current_price = parse_int(cols[2])
        # 네이버 금융 시가총액 열 위치 확인용(보통 cols[7]이 시가총액(억원))
        cap_raw = cols[7] if len(cols) > 7 else cols[6]
        cap_eok = parse_int(cap_raw)
        market_cap = cap_eok * 100_000_000

        items.append(
            {
                "code": code,
                "name": name,
                "market": "KOSPI" if sosok == 0 else "KOSDAQ",
                "price": current_price,
                "market_cap": market_cap,
            }
        )

    return items


def collect_universe(min_market_cap: int) -> list[dict]:
    session = requests.Session()
    collected: dict[str, dict] = {}

    for sosok in (0, 1):  # 0: 코스피, 1: 코스닥
        page = 1
        while True:
            page_items = fetch_market_page(session, sosok=sosok, page=page)
            print(f"[DEBUG] sosok={sosok} page={page} parsed_ordinary={len(page_items)}")
            if not page_items:
                break

            min_page_cap = min(item["market_cap"] for item in page_items)
            for item in page_items:
                if item["market_cap"] >= min_market_cap:
                    collected[item["code"]] = item

            if min_page_cap < min_market_cap:
                break

            page += 1
            time.sleep(0.2)

    return sorted(
        collected.values(),
        key=lambda x: x["market_cap"],
        reverse=True,
    )


def load_existing_stocks() -> list[dict]:
    if not OUTPUT_PATH.exists():
        return []
    try:
        data = json.loads(OUTPUT_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("stocks"), list):
            return [s for s in data["stocks"] if is_ordinary_stock(s.get("name", ""))]
        if isinstance(data, list):
            return [s for s in data if is_ordinary_stock(s.get("name", ""))]
    except Exception:
        pass
    return []


def main() -> None:
    min_cap = parse_int(os.getenv("MIN_MARKET_CAP", str(DEFAULT_MIN_CAP)))
    if min_cap <= 0:
        min_cap = DEFAULT_MIN_CAP

    kst = timezone(timedelta(hours=9))
    now_kst = datetime.now(kst).strftime("%Y-%m-%d %H:%M:%S KST")

    try:
        stocks = collect_universe(min_market_cap=min_cap)
    except Exception as exc:
        fallback_stocks = load_existing_stocks()
        if fallback_stocks:
            print(f"[WARN] 수집 실패({exc}). 기존 일반종목 stocks.json({len(fallback_stocks)}종목) 유지.")
            return
        raise

    if not stocks:
        fallback_stocks = load_existing_stocks()
        if fallback_stocks:
            print(f"[WARN] 수집 결과 0건. 기존 일반종목 stocks.json({len(fallback_stocks)}종목) 유지.")
            return
        raise RuntimeError("수집된 일반종목이 0개이고 기존 폴백 데이터도 없습니다.")

    payload = {
        "updated_at": now_kst,
        "min_market_cap_buffer": min_cap,
        "ordinary_only": True,
        "count": len(stocks),
        "stocks": stocks,
    }

    OUTPUT_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"[OK] 일반종목 {len(stocks)}개 저장 완료 -> {OUTPUT_PATH} ({now_kst})")


if __name__ == "__main__":
    main()
