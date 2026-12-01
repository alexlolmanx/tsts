import os
import sys
import time
import httpx
from dotenv import load_dotenv

load_dotenv()

from db import (
    DB_PATH,
    init_db,
    is_lot_seen,
    save_active_lot,
    save_historical_lot,
    count_historical_lots,
    get_unsettled_active_lots,
    mark_outcome_recorded,
)
from scraper import fetch_lot_ids, fetch_unseen_live_lots, fetch_lot_details
from analyzer import analyze_lot

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

MIN_ROI_PCT = 25.0
MIN_DEAL_SCORE = 70.0
MAX_BUDGET_GEL = 3000.0


def send_telegram_text(text: str):
    with httpx.Client(timeout=15) as client:
        return client.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            data={"chat_id": CHAT_ID, "text": text, "parse_mode": "HTML"},
        )


def send_telegram_alert(deal: dict, prefix: str = "🔥"):
    flags = "\n".join(f"• {flag}" for flag in deal["red_flags"]) or "• None detected"
    vat_note = "Included" if deal["vat_included"] else "+18% VAT added!"

    caption = (
        f"{prefix} <b>DEAL SCORE: {deal['deal_score_pct']}% | ROI: +{deal['expected_roi_pct']}%</b>\n\n"
        f"📦 <b>{deal['product_name']}</b>\n"
        f"💰 Start: <b>{deal['starting_price_gel']} GEL</b> | "
        f"🎯 Predicted Close: <b>{deal['predicted_final_gel']} GEL</b> (Ceiling: {deal['competitive_ceiling_gel']} GEL)\n"
        f"🛑 Max Walk-Away Bid (25% ROI): <b>{deal['max_walkaway_bid_gel']} GEL</b>\n"
        f"🏷 Quick-Sale Value: <b>{deal['quick_sale_gel']} GEL</b> (Median: {deal['median_asking_gel']} GEL)\n"
        f"💵 Est. Net Profit: <b>+{deal['expected_profit_gel']} GEL</b>\n\n"
        f"⚡ <b>Resale Ease:</b> {deal['resale_ease_rating'].upper()} "
        f"({deal['resale_ease_pct']}% | ~{deal['estimated_days_to_sell']})\n"
        f"📲 <b>Where to Sell:</b> {deal['best_selling_channels']}\n"
        f"💡 <i>{deal['resale_ease_reason']}</i>\n\n"
        f"👥 <b>Competition:</b> {deal['competition_level'].upper()} "
        f"({deal['competition_prob_pct']}% war chance | ~{deal['expected_bidders']} bidders)\n"
        f"🧾 VAT: {vat_note} | Risk: {deal['risk_score']}/10\n\n"
        f"📊 <b>AI Analysis:</b> {deal['reasoning']}\n\n"
        f"⚠️ <b>Red Flags:</b>\n{flags}\n\n"
        f"🔗 <a href=\"{deal['url']}\">Open Lot on eauction.ge</a>"
    )

    with httpx.Client(timeout=15) as client:
        if deal.get("image_url"):
            resp = client.post(
                f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto",
                data={
                    "chat_id": CHAT_ID,
                    "photo": deal["image_url"],
                    "caption": caption[:1024],
                    "parse_mode": "HTML",
                },
            )
            if resp.status_code != 200:
                send_telegram_text(caption)
        else:
            send_telegram_text(caption)


def update_historical_database():
    timeouts = 0
    if count_historical_lots() < 15:
        print("Seeding initial historical auction outcomes...")
        for lot_id in fetch_lot_ids(finished=True, limit=15):
            try:
                lot = fetch_lot_details(lot_id)
                timeouts = 0
            except Exception as e:
                timeouts += 1
                print(f"Skipping {lot_id} due to network timeout: {e}")
                if timeouts >= 2:
                    return
                continue
            if lot["starting_price_gel"] > 0:
                mult = (
                    round(lot["final_price_gel"] / lot["starting_price_gel"], 2)
                    if lot["sold"]
                    else 0.0
                )
                save_historical_lot({
                    "lot_id": lot_id,
                    "title": lot["title"],
                    "is_repeat_auction": lot["is_repeat_auction"],
                    "starting_price_gel": lot["starting_price_gel"],
                    "bid_step_gel": lot["bid_step_gel"],
                    "final_price_gel": lot["final_price_gel"],
                    "unique_bidders": lot["unique_bidders"],
                    "sold": lot["sold"],
                    "price_multiplier": mult,
                })
            time.sleep(1.0)

    for lot_id in get_unsettled_active_lots(limit=10):
        try:
            lot = fetch_lot_details(lot_id)
            timeouts = 0
        except Exception as e:
            timeouts += 1
            print(f"Skipping {lot_id} due to network timeout: {e}")
            if timeouts >= 2:
                return
            continue
        if lot["is_finished"]:
            mult = (
                round(lot["final_price_gel"] / lot["starting_price_gel"], 2)
                if (lot["sold"] and lot["starting_price_gel"] > 0)
                else 0.0
            )
            save_historical_lot({
                "lot_id": lot_id,
                "title": lot["title"],
                "is_repeat_auction": lot["is_repeat_auction"],
                "starting_price_gel": lot["starting_price_gel"],
                "bid_step_gel": lot["bid_step_gel"],
                "final_price_gel": lot["final_price_gel"],
                "unique_bidders": lot["unique_bidders"],
                "sold": lot["sold"],
                "price_multiplier": mult,
            })
            mark_outcome_recorded(lot_id)
        time.sleep(1.0)


def run(test_mode: bool = False):
    init_db()
    update_historical_database()

    active_ids, scanned_cards = fetch_unseen_live_lots(
        seen_check=is_lot_seen,
        max_budget_gel=MAX_BUDGET_GEL,
        max_pages=3,
        include_seen=test_mode,
    )
    print(
        f"Crawled {scanned_cards} search listings -> "
        f"{len(active_ids)} new live lots within {MAX_BUDGET_GEL} GEL to inspect."
    )

    evaluated_deals = []
    consecutive_timeouts = 0

    for lot_id in active_ids:
        print(f"\nInspecting lot {lot_id}...")
        try:
            lot = fetch_lot_details(lot_id)
            consecutive_timeouts = 0
        except Exception as e:
            consecutive_timeouts += 1
            print(f"-> Skipping {lot_id} (network timeout: {e})")
            if consecutive_timeouts >= 3:
                print("Aborting scan: eauction.ge is blocking/timing out this IP.")
                break
            continue

        deal = analyze_lot(lot, max_budget_gel=MAX_BUDGET_GEL)

        if deal:
            evaluated_deals.append(deal)
            should_alert = (
                deal["expected_roi_pct"] >= MIN_ROI_PCT
                and deal["deal_score_pct"] >= MIN_DEAL_SCORE
            )
            save_active_lot(lot_id, deal, alerted=should_alert)
            print(
                f"-> {deal['product_name']} | Start: {deal['starting_price_gel']} -> Pred: {deal['predicted_final_gel']} | "
                f"Resale: {deal['quick_sale_gel']} GEL | ROI: {deal['expected_roi_pct']}% | "
                f"Sell Ease: {deal['resale_ease_rating']} ({deal['resale_ease_pct']}%, ~{deal['estimated_days_to_sell']}) | "
                f"Score: {deal['deal_score_pct']}%"
            )
            if should_alert and not test_mode:
                send_telegram_alert(deal)
                print("   [SENT TO TELEGRAM]")
        else:
            print(f"-> Skipped lot {lot_id} (non-resellable category or over {MAX_BUDGET_GEL} GEL)")

        if test_mode and len(evaluated_deals) >= 4:
            break

        time.sleep(1.5)

    if test_mode and evaluated_deals:
        best = max(evaluated_deals, key=lambda d: d["deal_score_pct"])
        print(f"\nSending top test deal to Telegram: {best['product_name']} (Score: {best['deal_score_pct']}%)")
        send_telegram_alert(best, prefix="🧪 [TEST CARD]")


if __name__ == "__main__":
    is_test = "--test" in sys.argv
    run(test_mode=is_test)
