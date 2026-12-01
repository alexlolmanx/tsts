import base64
import io
import json
import re
import httpx
from bs4 import BeautifulSoup
from pypdf import PdfReader

BASE_URL = "https://www.eauction.ge"
BIDDING_API_URL = "https://bidding.eauction.ge/service2.svc/GetAuctionInfo"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ka,en;q=0.9",
}

FEED_SKIP_KEYWORDS = (
    "მიწის ნაკვეთი", "უძრავი ქონება", "ბინა", "საცხოვრებელი სახლი",
    "კომერციული ფართი", "შენობა-ნაგებობა", "იჯარა", "იჯარით",
    "სარგებლობის უფლება", "სარგებლობაში", "წილი", "აქცია",
    "მოთხოვნის უფლება", "ავტობუსი", "სატვირთო", "მისაბმელი",
    "ტრაქტორი", "ექსკავატორი", "ბეტონის ტუმბო", "ამწე", "ჩარხი"
)


def _encode_search_url(payload: list[dict], page: int = 1) -> str:
    raw = json.dumps(payload, separators=(",", ":"))
    b64 = (
        base64.b64encode(raw.encode("utf-8"))
        .decode("ascii")
        .replace("+", "-")
        .replace("/", "@")
        .replace("=", "%3D")
    )
    chunks = [b64[i : i + 250] for i in range(0, len(b64), 250)]
    return f"{BASE_URL}/Home/Search/{'/'.join(chunks)}/{page}"


def _fetch_auction_info(client: httpx.Client, lot_ids: list[str]) -> dict[str, dict]:
    if not lot_ids:
        return {}
    result: dict[str, dict] = {}
    for i in range(0, len(lot_ids), 50):
        batch = lot_ids[i : i + 50]
        resp = client.post(
            BIDDING_API_URL,
            json={
                "model": {
                    "SessionKey": "0",
                    "Platform": "WEB",
                    "EntID": ",".join(batch),
                    "LangId": 1,
                }
            },
            headers={"Origin": BASE_URL, "Referer": f"{BASE_URL}/"},
            timeout=12.0,
        )
        resp.raise_for_status()
        data = json.loads(resp.text.lstrip("\ufeff"))
        for item in data.get("AuctionInfoList", []):
            if "EntityID" in item:
                result[str(item["EntityID"])] = item
    return result


def fetch_lot_ids(finished: bool = False, limit: int = 20) -> list[str]:
    lot_ids: list[str] = []
    with httpx.Client(
        transport=httpx.HTTPTransport(retries=1),
        headers=HEADERS,
        timeout=12.0,
        follow_redirects=True,
    ) as client:
        if finished:
            payload = [
                {"key": "DtlSrchLotStatus", "value": "11"},
                {"key": "CategoryID", "value": "0"},
                {"key": "ViewInResult", "value": False},
                {"key": "DeepSearch", "value": True},
            ]
            page = 1
            while len(lot_ids) < limit and page <= 3:
                resp = client.get(_encode_search_url(payload, page=page))
                resp.raise_for_status()
                found = re.findall(r"EntityView/(\d+)", resp.text)
                if not found:
                    break
                for match in found:
                    if match not in lot_ids:
                        lot_ids.append(match)
                page += 1
            return lot_ids[:limit]

        payload = [
            {"key": "CategoryID", "value": "0"},
            {"key": "SimpleSearchType", "value": "1006"},
            {"key": "SearchAll", "value": "false"},
            {"key": "SortFild", "value": "3"},
            {"key": "cbxPageCount", "value": str(max(limit, 50))},
        ]
        resp = client.get(_encode_search_url(payload, page=1))
        resp.raise_for_status()
        candidates = list(dict.fromkeys(re.findall(r"EntityView/(\d+)", resp.text)))
        info_map = _fetch_auction_info(client, candidates[:100])
        for lot_id in candidates:
            info = info_map.get(lot_id)
            if info and info.get("AuctionStatus") == "Live":
                lot_ids.append(lot_id)
            if len(lot_ids) >= limit:
                break
    return lot_ids[:limit]


def fetch_unseen_live_lots(
    seen_check,
    max_budget_gel: float = 3000.0,
    max_pages: int = 3,
    include_seen: bool = False,
) -> tuple[list[str], int]:
    """Crawls multiple search pages to catch bulk drops, pre-filtering seen/over-budget/real-estate lots."""
    unseen_candidates: dict[str, str] = {}
    total_scanned_cards = 0

    with httpx.Client(
        transport=httpx.HTTPTransport(retries=1),
        headers=HEADERS,
        timeout=12.0,
        follow_redirects=True,
    ) as client:
        # SortFild: "0" = default/newest bulk drops, "1" = lowest price, "3" = closing soonest
        for sort_field in ("0", "1", "3"):
            for page in range(1, max_pages + 1):
                payload = [
                    {"key": "CategoryID", "value": "0"},
                    {"key": "SimpleSearchType", "value": "1006"},
                    {"key": "SearchAll", "value": "false"},
                    {"key": "SortFild", "value": sort_field},
                    {"key": "cbxPageCount", "value": "100"},
                ]
                resp = client.get(_encode_search_url(payload, page=page))
                resp.raise_for_status()

                soup = BeautifulSoup(resp.text, "html.parser")
                page_ids: list[str] = []
                new_on_page = 0

                for a in soup.select("a[href*='EntityView/']"):
                    m = re.search(r"EntityView/(\d+)", a.get("href", ""))
                    if not m:
                        continue
                    lot_id = m.group(1)
                    if lot_id not in page_ids:
                        page_ids.append(lot_id)
                        total_scanned_cards += 1

                    title_snippet = a.get_text(" ", strip=True).lower()
                    if any(kw in title_snippet for kw in FEED_SKIP_KEYWORDS):
                        continue
                    if not include_seen and seen_check(lot_id):
                        continue
                    if lot_id not in unseen_candidates:
                        unseen_candidates[lot_id] = title_snippet
                        new_on_page += 1

                # Stop paging this sort order if page was empty or reached already-seen bulk history
                if not page_ids or (not include_seen and new_on_page == 0):
                    break

        candidate_ids = list(unseen_candidates.keys())
        info_map = _fetch_auction_info(client, candidate_ids)

        filtered_live_ids: list[str] = []
        for lot_id in candidate_ids:
            info = info_map.get(lot_id)
            if not info or info.get("AuctionStatus") != "Live":
                continue
            start_price = float(info.get("PriceStart", 0.0))
            if 0 < start_price <= max_budget_gel:
                filtered_live_ids.append(lot_id)

    return filtered_live_ids, total_scanned_cards


def _extract_pdf_text(client: httpx.Client, pdf_url: str, max_pages: int = 5) -> str:
    try:
        resp = client.get(pdf_url, timeout=12.0)
        resp.raise_for_status()
        if not resp.content.startswith(b"%PDF"):
            return ""
        reader = PdfReader(io.BytesIO(resp.content))
        text = "\n".join(page.extract_text() or "" for page in reader.pages[:max_pages])
        return text.strip()[:6000]
    except Exception:
        return ""


def _parse_gel(pattern: str, text: str) -> float:
    match = re.search(pattern, text)
    if not match:
        return 0.0
    cleaned = match.group(1).replace(" ", "").replace(",", ".")
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def fetch_lot_details(lot_id: str) -> dict:
    url = f"{BASE_URL}/Home/EntityView/{lot_id}"
    with httpx.Client(
        transport=httpx.HTTPTransport(retries=1),
        headers=HEADERS,
        timeout=12.0,
        follow_redirects=True,
    ) as client:
        resp = client.get(url)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        info = _fetch_auction_info(client, [lot_id]).get(str(lot_id), {})

        title = ""
        for h4 in soup.select("#EntityHtmlBlock h4, h4"):
            text = h4.get_text(" ", strip=True)
            if "დასახელება:" in text:
                title = text.split("დასახელება:", 1)[1].strip()
                break
        if not title:
            title_el = soup.select_one("#EntityHtmlBlock h4, h1, title")
            title = title_el.get_text(strip=True) if title_el else f"Lot {lot_id}"

        block = soup.select_one("#EntityHtmlBlock") or soup
        lot_text = block.get_text("\n", strip=True)
        pay_idx = lot_text.find("ელექტრონული გადახდა")
        if pay_idx != -1:
            lot_text = lot_text[:pay_idx].strip()

        start_price = float(info["PriceStart"]) if "PriceStart" in info else _parse_gel(
            r"საწყისი ფასი[:\s]+([\d\s.,]+)", lot_text
        )
        bid_step = float(info["PriceStep"]) if "PriceStep" in info else _parse_gel(
            r"ვაჭრობის ბიჯი[:\s]+([\d\s.,]+)", lot_text
        )

        status_code = str(info.get("AuctionStatus", "")).strip()
        if not status_code:
            status_input = soup.select_one("#EntityStatus")
            status_code = str(status_input.get("value", "")).strip() if status_input else ""

        dv_status_el = soup.select_one("#dvStatus")
        dv_status = dv_status_el.get_text(strip=True) if dv_status_el else ""

        if status_code == "SoldByBuyItNow" and float(info.get("PriceBuyItnow", 0)) > 0:
            final_price = float(info["PriceBuyItnow"])
        elif "PriceStart" in info and "PriceHighestBid" in info:
            final_price = round(float(info["PriceStart"]) + float(info["PriceHighestBid"]), 2)
        else:
            final_price = _parse_gel(r"(?:საბოლოო|მიმდინარე) ფასი[:\s]+([\d\s.,]+)", lot_text)

        is_finished = (
            status_code not in ("", "Live")
            or any(word in dv_status for word in ("გაყიდული", "დასრულებული", "არ შემდგარი", "შეწყვეტილი"))
        )
        sold = int(
            status_code in ("Sold", "SoldByBuyItNow")
            or ("გაყიდული" in dv_status and "არ" not in dv_status)
        )

        high_bid = float(info.get("PriceHighestBid", 0.0))
        if bid_step > 0 and high_bid > 0:
            bid_count = max(1, round(high_bid / bid_step))
        elif sold:
            bid_count = 1
        else:
            bid_count = 0

        images: list[str] = []
        for a in block.select("#TopImage a.lightbox"):
            href = a.get("href", "")
            if href:
                full_img = href if href.startswith("http") else f"{BASE_URL}{href if href.startswith('/') else '/' + href}"
                if full_img not in images:
                    images.append(full_img)
        if not images:
            for img in block.select("ul.gallery img, img[src*='/Home/Display']"):
                src = img.get("src", "")
                if src:
                    full_img = src if src.startswith("http") else f"{BASE_URL}{src if src.startswith('/') else '/' + src}"
                    if full_img not in images:
                        images.append(full_img)

        pdf_texts: list[str] = []
        for doc in block.select("a[href*='DownloadFile'], a[href$='.pdf']"):
            href = doc.get("href", "")
            if not href or "SaleTariff.pdf" in href:
                continue
            doc_url = href if href.startswith("http") else f"{BASE_URL}{href if href.startswith('/') else '/' + href}"
            extracted = _extract_pdf_text(client, doc_url)
            if extracted:
                pdf_texts.append(extracted)

    return {
        "lot_id": lot_id,
        "url": url,
        "title": title,
        "starting_price_gel": start_price,
        "bid_step_gel": bid_step,
        "final_price_gel": final_price,
        "unique_bidders": bid_count,
        "is_finished": is_finished,
        "sold": sold,
        "is_repeat_auction": int("განმეორებითი" in lot_text),
        "raw_page_text": lot_text[:8000],
        "pdf_report_text": "\n---\n".join(pdf_texts),
        "images": images[:4],
    }
