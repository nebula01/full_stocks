import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

ROOT_DIR = Path(__file__).resolve().parent.parent
OUTPUT_PATH = ROOT_DIR / "stocks.json"

# 1,500억 원 이상 필터링 전 누락 방지를 위한 기본 버퍼(1,200억 원)
DEFAULT_MIN_CAP = 120_000_000_000

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
    ),
    "Referer": "https://m.stock.naver.com/",
    "Accept": "application/json, text/plain, */*",
}

# ETF/ETN/펀드/리츠/스팩 등 일반 보통주가 아닌 항목을 걸러내기 위한 키워드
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
    "맥쿼리",
    "펀드",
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

# KRX 6자리 단축코드 끝자리 우선주 식별자
PREFERRED_CODE_SUFFIXES = ("5", "7", "9", "K", "L", "M")


def parse_int(text: str) -> int:
    cleaned = re.sub(r"[^0-9-]", "", str(text or ""))
    return int(cleaned) if cleaned else 0


def is_ordinary_stock(code: str, name: str, stock_end_type: str = "stock") -> bool:
    """오직 일반 보통주(일반종목)만 True를 반환."""
    if not code or not name:
        return False

    code_clean = code.strip().upper()
    if len(code_clean) != 6:
        return False

    # 1. API 종목 타입이 일반 주식(stock)이 아니면 제외
    if stock_end_type and stock_end_type.lower() != "stock":
        return False

    # 2. 우선주 종목코드 끝자리 제외
    if code_clean[-1] in PREFERRED_CODE_SUFFIXES:
        return False

    normalized = name.strip()
    upper_name = normalized.upper()

    # 3. 스팩, ETF, ETN, 리츠, 우선주, 인프라/펀드 등 키워드 제외
    for kw in EXCLUDED_CONTAINS_KEYWORDS:
        if kw.upper() in upper_name:
            return False

    # 4. 종목명 끝자리 우선주('우', '1우', '2우B', '우C' 등) 제외
    if PREFERRED_TAIL_REGEX.search(normalized):
        return False

    # 5. 괄호 안 특수 구분 표기 제외
    paren_matches = re.findall(r"\(([^)]+)\)", normalized)
    for inner in paren_matches:
        inner_upper = inner.strip().upper()
        if any(
            tag in inner_upper
            for tag in ("우", "우선", "스팩", "SPAC", "ETF", "ETN", "리츠", "REIT", "펀드")
        ):
            return False

    return True


def fetch_market_page(
    session: requests.Session,
    market: str,
    page: int,
    page_size: int = 100,
) -> tuple[list[dict], int, int]:
    """
    반환값: (일반종목 리스트, 원본 응답 건수, 해당 페이지 최소 시가총액)
    """
    url = f"https://m.stock.naver.com/api/stocks/marketValue/{market}"
    params = {"page": page, "pageSize": page_size}
    resp = session.get(url, params=params, headers=HEADERS, timeout=15)
    resp.raise_for_status()

    data = resp.json()
    raw_stocks = data.get("stocks") or []
    if not raw_stocks:
        return [], 0, 0

    if page == 1:
        sample = raw_stocks[0]
        print(
            f"[DEBUG] {market} page=1 sample: "
            f"code={sample.get('itemCode')}, name={sample.get('stockName')}, "
            f"price={sample.get('closePrice')}, marketValue={sample.get('marketValue')}, "
            f"type={sample.get('stockEndType')}"
        )

    items: list[dict] = []
    raw_caps: list[int] = []

    for row in raw_stocks:
        code = str(row.get("itemCode") or row.get("code") or "").strip()
        name = str(row.get("stockName") or row.get("name") or "").strip()
        stock_end_type = str(row.get("stockEndType") or "stock").strip()
        current_price = parse_int(row.get("closePrice") or row.get("price") or 0)

        # 네이버 모바일 API marketValue 단위는 '억원'
        cap_eok = parse_int(row.get("marketValue") or 0)
        market_cap = cap_eok * 100_000_000
        if market_cap > 0:
            raw_caps.append(market_cap)

        if not is_ordinary_stock(code=code, name=name, stock_end_type=stock_end_type):
            continue

        items.append(
            {
                "code": code,
                "name": name,
                "market": market,
                "price": current_price,
                "market_cap": market_cap,
            }
        )

    min_raw_cap = min(raw_caps) if raw_caps else 0
    return items, len(raw_stocks), min_raw_cap


def collect_universe(min_market_cap: int) -> list[dict]:
    session = requests.Session()
    collected: dict[str, dict] = {}

    for market in ("KOSPI", "KOSDAQ"):
        page = 1
        while True:
            page_items, raw_count, min_raw_cap = fetch_market_page(
                session=session,
                market=market,
                page=page,
                page_size=100,
            )
            print(
                f"[DEBUG] {market} page={page} raw={raw_count} "
                f"ordinary={len(page_items)} min_cap={min_raw_cap}"
            )
            if raw_count == 0:
                break

            for item in page_items:
                if item["market_cap"] >= min_market_cap:
                    collected[item["code"]] = item

            # 시가총액 내림차순 정렬이므로 해당 페이지 최저 시총이 기준 미만이면 중단
            if min_raw_cap > 0 and min_raw_cap < min_market_cap:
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
        raw_list = data.get("stocks", []) if isinstance(data, dict) else data
        if isinstance(raw_list, list):
            return [
                s
                for s in raw_list
                if is_ordinary_stock(code=s.get("code", ""), name=s.get("name", ""))
            ]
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
