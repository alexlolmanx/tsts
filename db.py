import sqlite3
from datetime import datetime, timezone

DB_PATH = "auction_data.db"


def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS active_lots (
                lot_id TEXT PRIMARY KEY,
                title TEXT,
                start_price_gel REAL,
                predicted_final_gel REAL,
                quick_sale_gel REAL,
                expected_roi_pct REAL,
                deal_score_pct REAL,
                resale_ease_rating TEXT,
                resale_ease_pct REAL,
                estimated_days_to_sell TEXT,
                alerted INTEGER DEFAULT 0,
                outcome_recorded INTEGER DEFAULT 0,
                created_at TEXT
            )
        """)
        # Safe migration if upgrading an existing database
        for col_def in (
            "resale_ease_rating TEXT",
            "resale_ease_pct REAL",
            "estimated_days_to_sell TEXT",
        ):
            try:
                conn.execute(f"ALTER TABLE active_lots ADD COLUMN {col_def}")
            except sqlite3.OperationalError:
                pass

        conn.execute("""
            CREATE TABLE IF NOT EXISTS historical_lots (
                lot_id TEXT PRIMARY KEY,
                title TEXT,
                is_repeat_auction INTEGER,
                starting_price_gel REAL,
                bid_step_gel REAL,
                final_price_gel REAL,
                unique_bidders INTEGER,
                sold INTEGER,
                price_multiplier REAL
            )
        """)


def is_lot_seen(lot_id: str) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT 1 FROM active_lots WHERE lot_id = ?", (lot_id,)
        ).fetchone()
        return row is not None


def save_active_lot(lot_id: str, deal: dict, alerted: bool):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO active_lots
            (lot_id, title, start_price_gel, predicted_final_gel, quick_sale_gel,
             expected_roi_pct, deal_score_pct, resale_ease_rating, resale_ease_pct,
             estimated_days_to_sell, alerted, outcome_recorded, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (
                lot_id,
                deal["product_name"],
                deal["starting_price_gel"],
                deal["predicted_final_gel"],
                deal["quick_sale_gel"],
                deal["expected_roi_pct"],
                deal["deal_score_pct"],
                deal["resale_ease_rating"],
                deal["resale_ease_pct"],
                deal["estimated_days_to_sell"],
                int(alerted),
                datetime.now(timezone.utc).isoformat(),
            ),
        )


def save_historical_lot(row: dict):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO historical_lots VALUES
            (:lot_id, :title, :is_repeat_auction, :starting_price_gel,
             :bid_step_gel, :final_price_gel, :unique_bidders, :sold, :price_multiplier)
            """,
            row,
        )


def count_historical_lots() -> int:
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute("SELECT COUNT(*) FROM historical_lots").fetchone()[0]


def get_historical_comps(keywords: list[str], start_price_gel: float, limit: int = 6) -> list[dict]:
    low = max(1.0, start_price_gel * 0.35)
    high = max(50.0, start_price_gel * 2.5)
    clean_kws = [k.strip() for k in keywords if len(k.strip()) >= 3][:4]

    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        if clean_kws:
            like_sql = " OR ".join(["title LIKE ?" for _ in clean_kws])
            params = [f"%{k}%" for k in clean_kws] + [low, high, limit]
            rows = conn.execute(
                f"""
                SELECT * FROM historical_lots
                WHERE ({like_sql}) AND starting_price_gel BETWEEN ? AND ?
                ORDER BY rowid DESC LIMIT ?
                """,
                params,
            ).fetchall()
        else:
            rows = []

        if not rows:
            rows = conn.execute(
                """
                SELECT * FROM historical_lots
                WHERE starting_price_gel BETWEEN ? AND ?
                ORDER BY rowid DESC LIMIT ?
                """,
                (low, high, limit),
            ).fetchall()

    return [dict(r) for r in rows]


def get_unsettled_active_lots(limit: int = 15) -> list[str]:
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT lot_id FROM active_lots WHERE outcome_recorded = 0 LIMIT ?",
            (limit,),
        ).fetchall()
        return [r[0] for r in rows]


def mark_outcome_recorded(lot_id: str):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE active_lots SET outcome_recorded = 1 WHERE lot_id = ?", (lot_id,)
        )
