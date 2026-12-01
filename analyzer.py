import re
import json
import time
import statistics
import httpx
from google import genai
from google.genai import types
from pydantic import BaseModel, Field
from db import get_historical_comps

client = genai.Client()
CACHED_WORKING_MODEL: str | None = None

FREE_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-4-hydrogen",
    "gemma-4-31b-it",
    "gemma-4-26b-a4b-it",
]

SKIP_KEYWORDS = (
    "მიწის ნაკვეთი", "უძრავი ქონება", "ბინა", "საცხოვრებელი სახლი",
    "კომერციული ფართი", "შენობა-ნაგებობა", "იჯარა", "იჯარით",
    "სარგებლობის უფლება", "სარგებლობაში", "წილი", "აქცია",
    "მოთხოვნის უფლება", "ავტობუსი", "სატვირთო", "მისაბმელი",
    "ტრაქტორი", "ექსკავატორი", "ბეტონის ტუმბო", "ამწე", "ჩარხი"
)


class LotForecast(BaseModel):
    product_name: str = Field(description="Clean product name, brand, model, and year.")
    search_keywords: list[str] = Field(description="2-4 Georgian/English keywords for DB history lookup.")
    is_resellable_category: bool = Field(description="False for land, real estate leases, scrap, or unsellable junk.")
    starting_price_gel: float = Field(description="Starting price in GEL.")
    bid_step_gel: float = Field(description="Bid step increment in GEL.")
    vat_included: bool = Field(description="True if VAT (დღგ) is included, False if 18% VAT is added on top.")
    median_asking_gel: float = Field(description="Median asking price on MyMarket/MyAuto in GEL.")
    quick_sale_gel: float = Field(description="Conservative fast-sale price in Tbilisi within 14 days in GEL.")
    estimated_repair_gel: float = Field(description="Estimated repair or missing-part cost in GEL.")
    competition_level: str = Field(description="'Low' (0-1 bidders), 'Medium' (2-4 bidders), or 'High' (5+ bidders).")
    competition_prob_pct: int = Field(ge=0, le=100, description="0-100% probability of 2+ bidders competing.")
    expected_bidders: int = Field(description="Most likely number of unique bidders by close.")
    predicted_final_gel: float = Field(description="Most likely winning hammer price in GEL.")
    competitive_ceiling_gel: float = Field(description="90th percentile winning price if a bidding war occurs in GEL.")
    liquidity_score: int = Field(ge=1, le=10, description="10 = sells in 1-3 days in Tbilisi, 1 = takes 3+ months.")
    risk_score: int = Field(ge=1, le=10, description="10 = severe legal/lien/missing-key/broken risk, 1 = clean.")
    estimated_days_to_sell: str = Field(description="Realistic selling timeframe in Tbilisi, e.g. '1-3 days', '4-10 days', '2-4 weeks', '1-3 months'.")
    best_selling_channels: list[str] = Field(description="Best 1-3 platforms in Georgia to sell this item, e.g. ['MyMarket.ge', 'Facebook Marketplace'] or ['MyAuto.ge'].")
    resale_ease_reason: str = Field(description="1-2 concise sentences explaining why it is easy or hard to sell in Tbilisi (buyer demand, condition, price bracket).")
    red_flags: list[str] = Field(description="Specific traps spotted in text, PDF, or photos.")
    reasoning: str = Field(description="2 sentences explaining market valuation, competition forecast, and winning price.")


def assess_resale_ease(f: LotForecast) -> dict:
    """Computes a 0-100% Resale Ease score & rating tailored to Tbilisi secondary markets."""
    liquidity_component = (f.liquidity_score / 10) * 60.0
    condition_component = ((10 - f.risk_score) / 10) * 25.0

    # Consumer sweet spot in Tbilisi (80 - 3,500 GEL) turns over fastest with cash buyers
    if 80 <= f.quick_sale_gel <= 3500:
        ticket_bonus = 15.0
    elif f.quick_sale_gel <= 10000:
        ticket_bonus = 9.0
    else:
        ticket_bonus = 4.0

    ease_pct = round(min(100.0, max(0.0, liquidity_component + condition_component + ticket_bonus)), 1)

    if ease_pct >= 82:
        rating = "Very Easy"
    elif ease_pct >= 68:
        rating = "Easy"
    elif ease_pct >= 50:
        rating = "Moderate"
    elif ease_pct >= 32:
        rating = "Hard"
    else:
        rating = "Very Hard"

    channels = ", ".join(f.best_selling_channels[:3]) if f.best_selling_channels else "MyMarket.ge, Facebook Marketplace"
    return {
        "resale_ease_rating": rating,
        "resale_ease_pct": ease_pct,
        "estimated_days_to_sell": f.estimated_days_to_sell or "1-2 weeks",
        "best_selling_channels": channels,
        "resale_ease_reason": f.resale_ease_reason,
    }


def _extract_json(text: str) -> dict:
    cleaned = text.strip()
    match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, re.DOTALL)
    if match:
        cleaned = match.group(1)
    else:
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start != -1 and end != -1:
            cleaned = cleaned[start : end + 1]
    return json.loads(cleaned)


def _call_ai(prompt_text: str, image_parts: list):
    global CACHED_WORKING_MODEL
    errors_by_model = {}

    ordered = (
        [CACHED_WORKING_MODEL] + [m for m in FREE_MODELS if m != CACHED_WORKING_MODEL]
        if CACHED_WORKING_MODEL
        else FREE_MODELS
    )

    for pass_num in range(2):
        for model_name in ordered:
            is_gemini = "gemini" in model_name.lower()
            contents = [prompt_text, *image_parts[:1]] if (is_gemini and pass_num == 0) else prompt_text
            config = (
                types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=LotForecast,
                )
                if is_gemini
                else None
            )

            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=config,
                )
                if resp and resp.text:
                    if CACHED_WORKING_MODEL != model_name:
                        CACHED_WORKING_MODEL = model_name
                        print(f"   Locked onto working model: {model_name}")
                    return resp
            except Exception as e:
                err = str(e)
                errors_by_model[model_name] = err.split("\n")[0][:140]

        if pass_num == 0:
            print("   Hit per-minute rate/token limit; waiting 20s and retrying text-only...")
            time.sleep(20)

    summary = "\n".join(f"  - {m}: {msg}" for m, msg in errors_by_model.items())
    raise RuntimeError(f"All free models failed:\n{summary}")


def analyze_lot(lot: dict, max_budget_gel: float = 3000.0) -> dict | None:
    title_lower = lot.get("title", "").lower()
    page_lower = lot.get("raw_page_text", "")[:1500].lower()

    if any(kw in title_lower or kw in page_lower for kw in SKIP_KEYWORDS):
        return None
    if lot.get("starting_price_gel", 0) > max_budget_gel:
        return None

    image_parts = []
    with httpx.Client(timeout=10) as http:
        for img_url in lot.get("images", [])[:1]:
            try:
                r = http.get(img_url)
                if r.status_code == 200 and len(r.content) < 1_500_000:
                    mime = r.headers.get("content-type", "image/jpeg").split(";")[0]
                    if mime.startswith("image/"):
                        image_parts.append(types.Part.from_bytes(data=r.content, mime_type=mime))
            except Exception:
                continue

    title_words = [w for w in lot["title"].split() if len(w) > 2][:3]
    comps = get_historical_comps(title_words, lot["starting_price_gel"] or 500.0)

    if comps:
        sold_comps = [c for c in comps if c["sold"]]
        avg_mult = round(statistics.mean([c["price_multiplier"] for c in sold_comps]), 2) if sold_comps else 1.0
        comp_summary = "\n".join(
            f"- {c['title']} | Start: {c['starting_price_gel']} GEL -> Final: {c['final_price_gel']} GEL "
            f"({c['price_multiplier']}x) | Bidders: {c['unique_bidders']} | Sold: {bool(c['sold'])}"
            for c in comps
        )
    else:
        avg_mult = 1.15
        comp_summary = "No exact historical comps in DB yet; estimate from start-to-market discount ratio."

    prompt = f"""
    You are a top resale investor and auction strategist in Tbilisi, Georgia evaluating a lot on eauction.ge.
    Estimate realistic Georgian secondary-market prices in GEL (MyMarket.ge / MyAuto.ge / Facebook Marketplace benchmarks).

    LOT URL: {lot['url']}
    TITLE: {lot['title']}
    PAGE TEXT:
    {lot['raw_page_text'][:2800]}

    ATTACHED REPORT:
    {lot['pdf_report_text'][:1500] or 'None attached.'}

    SIMILAR FINISHED LOTS ON EAUCTION.GE (Avg Sold Multiplier: {avg_mult}x):
    {comp_summary}

    Evaluate carefully:
    1. Exact product model/specs from text, PDF, and photo.
    2. Visible defects or missing parts and estimated repair cost in GEL.
    3. Legal/financial traps: is 18% VAT (დღგ) included or added on top? Are there liens (ყადაღა) or missing keys/docs?
    4. Georgian resale prices (median asking price vs conservative quick-sale price within 14 days in GEL).
    5. Competition & Final Price Forecast based on start-to-market discount ratio and past lots.
    6. Resale Ease in Tbilisi: how fast and easily can an individual reseller sell this item in Georgia, on which platforms (MyMarket.ge, MyAuto.ge, Facebook Marketplace, Instagram), and why?

    Return ONLY valid JSON matching this exact schema (no markdown or extra text):
    {{
      "product_name": "string",
      "search_keywords": ["string", "string"],
      "is_resellable_category": true,
      "starting_price_gel": 0.0,
      "bid_step_gel": 0.0,
      "vat_included": true,
      "median_asking_gel": 0.0,
      "quick_sale_gel": 0.0,
      "estimated_repair_gel": 0.0,
      "competition_level": "Low | Medium | High",
      "competition_prob_pct": 0,
      "expected_bidders": 0,
      "predicted_final_gel": 0.0,
      "competitive_ceiling_gel": 0.0,
      "liquidity_score": 5,
      "risk_score": 5,
      "estimated_days_to_sell": "4-10 days",
      "best_selling_channels": ["MyMarket.ge", "Facebook Marketplace"],
      "resale_ease_reason": "string",
      "red_flags": ["string"],
      "reasoning": "string"
    }}
    """

    resp = _call_ai(prompt, image_parts)
    time.sleep(5)

    f = resp.parsed if getattr(resp, "parsed", None) else LotForecast.model_validate(_extract_json(resp.text))
    if not f or not f.is_resellable_category or f.starting_price_gel > max_budget_gel:
        return None

    vat_mult = 1.0 if f.vat_included else 1.18
    predicted_all_in_cost = (f.predicted_final_gel * vat_mult) + f.estimated_repair_gel
    if predicted_all_in_cost <= 0 or f.quick_sale_gel <= 0:
        return None

    expected_profit_gel = f.quick_sale_gel - predicted_all_in_cost
    expected_roi_pct = (expected_profit_gel / predicted_all_in_cost) * 100

    target_roi = 0.25
    max_walkaway_bid_gel = ((f.quick_sale_gel / (1 + target_roi)) - f.estimated_repair_gel) / vat_mult

    ease = assess_resale_ease(f)

    # Weighted 0-100% Deal Score:
    # 40% Net Margin + 25% Resale Ease + 20% Safety + 15% Low Competition
    margin_pts = (min(max(expected_roi_pct, 0), 60) / 60) * 40
    ease_pts = (ease["resale_ease_pct"] / 100) * 25
    safety_pts = ((10 - f.risk_score) / 10) * 20
    low_comp_pts = ((100 - f.competition_prob_pct) / 100) * 15
    deal_score_pct = round(margin_pts + ease_pts + safety_pts + low_comp_pts, 1)

    return {
        "product_name": f.product_name,
        "url": lot["url"],
        "image_url": lot["images"][0] if lot.get("images") else None,
        "starting_price_gel": round(f.starting_price_gel),
        "predicted_final_gel": round(f.predicted_final_gel),
        "competitive_ceiling_gel": round(f.competitive_ceiling_gel),
        "max_walkaway_bid_gel": max(0, round(max_walkaway_bid_gel)),
        "quick_sale_gel": round(f.quick_sale_gel),
        "median_asking_gel": round(f.median_asking_gel),
        "expected_profit_gel": round(expected_profit_gel),
        "expected_roi_pct": round(expected_roi_pct, 1),
        "competition_level": f.competition_level,
        "competition_prob_pct": f.competition_prob_pct,
        "expected_bidders": f.expected_bidders,
        "deal_score_pct": deal_score_pct,
        "liquidity_score": f.liquidity_score,
        "risk_score": f.risk_score,
        "vat_included": f.vat_included,
        "resale_ease_rating": ease["resale_ease_rating"],
        "resale_ease_pct": ease["resale_ease_pct"],
        "estimated_days_to_sell": ease["estimated_days_to_sell"],
        "best_selling_channels": ease["best_selling_channels"],
        "resale_ease_reason": ease["resale_ease_reason"],
        "red_flags": f.red_flags,
        "reasoning": f.reasoning,
    }
