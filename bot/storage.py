"""SQLite state shared by the supervised worker and read-only web processes."""
from contextlib import contextmanager
import json
import sqlite3
import time
import uuid

from bot.config import get_settings

OPEN_STATUSES = ("reserved", "submitted", "active", "sell_submitted", "unknown")


@contextmanager
def _connection(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=10000")
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def _schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS positions (
        mode TEXT NOT NULL, mint TEXT NOT NULL, status TEXT NOT NULL,
        payload TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
        PRIMARY KEY (mode, mint))""")


def _decode(row):
    data = json.loads(row["payload"])
    data.update(mode=row["mode"], mint=row["mint"], status=row["status"],
                created_at=row["created_at"], updated_at=row["updated_at"])
    return data


def list_positions(mode=None):
    with _connection(get_settings().state_path) as conn:
        _schema(conn)
        if mode is None:
            rows = conn.execute("SELECT * FROM positions ORDER BY created_at DESC").fetchall()
        else:
            rows = conn.execute("SELECT * FROM positions WHERE mode=? ORDER BY created_at DESC", (mode,)).fetchall()
        return [_decode(row) for row in rows]


def get_position(mint, mode=None):
    mode = mode or get_settings().mode
    with _connection(get_settings().state_path) as conn:
        _schema(conn)
        row = conn.execute("SELECT * FROM positions WHERE mode=? AND mint=?", (mode, mint)).fetchone()
        return _decode(row) if row else None


def reserve_position(token, wallet):
    """Atomically prevent duplicate buys and enforce capacity/exposure limits."""
    settings = get_settings()
    mint = token["mint"]
    now = time.time()
    with _connection(settings.state_path) as conn:
        _schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM positions WHERE mode=? AND mint=?", (settings.mode, mint)).fetchone():
            return None
        rows = [_decode(row) for row in conn.execute("SELECT * FROM positions WHERE mode=?", (settings.mode,))]
        open_rows = [row for row in rows if row["status"] in OPEN_STATUSES]
        if any(row["status"] in {"submitted", "sell_submitted", "unknown"} for row in open_rows):
            return None  # Resolve uncertain executions before adding exposure.
        if len(open_rows) >= settings.max_open_positions:
            return None
        if any(row.get("wallet") != wallet for row in open_rows):
            raise ValueError("Open positions belong to a different wallet; reconcile before trading")
        reserve = settings.buy_amount_sol + settings.max_fee_sol
        exposure = sum(float(row.get("cost_sol") or row.get("reserved_sol", 0)) for row in open_rows)
        if exposure + reserve > settings.max_total_exposure_sol:
            return None
        midnight = now - now % 86400
        realized = sum(float(row.get("pnl_sol", 0)) for row in rows
                       if row["status"] == "closed" and row["updated_at"] >= midnight)
        if realized <= -settings.max_daily_loss_sol:
            return None
        payload = {"symbol": str(token.get("symbol", mint[:8]))[:20], "token": token,
                   "wallet": wallet, "reserved_sol": reserve, "buy_time": now,
                   "quantity": 0, "buy_price": 0, "current_price": 0, "pnl": 0,
                   "signature": None, "buy_signature": None, "sell_signature": None,
                   "pending_side": "buy", "error": None}
        conn.execute("INSERT INTO positions VALUES (?,?,?,?,?,?)",
                     (settings.mode, mint, "reserved", json.dumps(payload, allow_nan=False), now, now))
    return get_position(mint, settings.mode)


def update_position(mint, *, mode=None, status=None, **changes):
    mode = mode or get_settings().mode
    with _connection(get_settings().state_path) as conn:
        _schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM positions WHERE mode=? AND mint=?", (mode, mint)).fetchone()
        if row is None:
            raise KeyError(f"No reserved position for {mint}")
        payload = json.loads(row["payload"])
        payload.update(changes)
        conn.execute("UPDATE positions SET status=?,payload=?,updated_at=? WHERE mode=? AND mint=?",
                     (status or row["status"], json.dumps(payload, allow_nan=False), time.time(), mode, mint))
    return get_position(mint, mode)


def _queue_schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS events (
        id TEXT PRIMARY KEY, payload TEXT NOT NULL, status TEXT NOT NULL,
        created_at REAL NOT NULL, lease_until REAL NOT NULL DEFAULT 0,
        attempts INTEGER NOT NULL DEFAULT 0, error TEXT)""")


def enqueue_event(token):
    event_id = uuid.uuid4().hex
    now = time.time()
    payload = dict(token)
    # Receipt time is server controlled, not a caller assertion of freshness.
    payload["received_at"] = now
    with _connection(get_settings().webhook_queue_path) as conn:
        _queue_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        pending = conn.execute("SELECT count(*) FROM events WHERE status IN ('pending','claimed')").fetchone()[0]
        if pending >= 1000:
            raise OverflowError("Webhook queue is full")
        conn.execute("INSERT INTO events(id,payload,status,created_at) VALUES (?,?,?,?)",
                     (event_id, json.dumps(payload, allow_nan=False), "pending", now))
    return event_id


def claim_events(limit=10, lease_seconds=60):
    now = time.time()
    with _connection(get_settings().webhook_queue_path) as conn:
        _queue_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE events SET status='failed',error='Lease recovery exhausted' "
                     "WHERE status='claimed' AND lease_until<? AND attempts>=3", (now,))
        rows = conn.execute("""SELECT * FROM events WHERE
            (status='pending' OR (status='claimed' AND lease_until<?)) AND attempts<3
            ORDER BY created_at LIMIT ?""", (now, int(limit))).fetchall()
        results = []
        for row in rows:
            conn.execute("UPDATE events SET status='claimed',lease_until=?,attempts=attempts+1 WHERE id=?",
                         (now + lease_seconds, row["id"]))
            results.append({"id": row["id"], "token": json.loads(row["payload"]), "created_at": row["created_at"]})
        return results


def finish_event(event_id, error=None):
    with _connection(get_settings().webhook_queue_path) as conn:
        _queue_schema(conn)
        conn.execute("UPDATE events SET status=?,error=?,lease_until=0 WHERE id=?",
                     ("failed" if error else "done", str(error)[:300] if error else None, event_id))
        # Retain a bounded recent audit window, not an indefinitely growing log.
        conn.execute("DELETE FROM events WHERE status IN ('done','failed') AND created_at<?", (time.time() - 86400 * 7,))
