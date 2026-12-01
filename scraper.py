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
    resp = client.post(
        BIDDING_API_URL,
        json={
            "model": {
                "SessionKey": "0",
                "Platform": "WEB",
                "EntID": ",".join(lot_ids),
                "LangId": 1,
            }
        },
        headers={"Origin": BASE_URL, "Referer": f"{BASE_URL}/"},
        timeout=30.0,
    )
    resp.raise_for_status()
    data = json.loads(resp.text.lstrip("\ufeff"))
    return {
        str(item["EntityID"]): item
        for item in data.get("AuctionInfoList", [])
        if "EntityID" in item
    }


def fetch_lot_ids(finished: bool = False, limit: int = 20) -> list[str]:
    lot_ids: list[str] = []

    with httpx.Client(transport=httpx.HTTPTransport(retries=3), headers=HEADERS, timeout=30, follow_redirects=True) as client:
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

        # Active lots: combine closing-soonest (SortFild=3) and lowest-price (SortFild=1)
        candidates: list[str] = []
        for sort_field in ("3", "1"):
            payload = [
                {"key": "CategoryID", "value": "0"},
                {"key": "SimpleSearchType", "value": "1006"},
                {"key": "SearchAll", "value": "false"},
                {"key": "SortFild", "value": sort_field},
                {"key": "cbxPageCount", "value": str(max(limit, 20))},
            ]
            resp = client.get(_encode_search_url(payload, page=1))
            resp.raise_for_status()
            for match in re.findall(r"EntityView/(\d+)", resp.text):
                if match not in candidates:
                    candidates.append(match)

        info_map = _fetch_auction_info(client, candidates[:40])
        for lot_id in candidates:
            info = info_map.get(lot_id)
            if info and info.get("AuctionStatus") == "Live":
                lot_ids.append(lot_id)
            if len(lot_ids) >= limit:
                break

    return lot_ids[:limit]


def _extract_pdf_text(client: httpx.Client, pdf_url: str, max_pages: int = 5) -> str:
    try:
        resp = client.get(pdf_url, timeout=30.0)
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
    with httpx.Client(transport=httpx.HTTPTransport(retries=3), headers=HEADERS, timeout=30, follow_redirects=True) as client:
        resp = client.get(url)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        info = _fetch_auction_info(client, [lot_id]).get(str(lot_id), {})

        # Title is inside <h4>დასახელება: ...</h4>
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

        # Unauthenticated BidingList omits bidder names; PriceHighestBid / PriceStep gives bid steps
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
