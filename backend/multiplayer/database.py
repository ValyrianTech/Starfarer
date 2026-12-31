"""
Multiplayer persistence layer for the 'Ghosts in the Void' system.

Provides SQLite tables and CRUD functions for ghost signatures,
crossroads donations and messages, and discovery ripple events.
Uses the same database file as the main application via
``backend.database.get_db_ctx()``.
"""

import json
import sqlite3
from datetime import UTC, datetime, timedelta

from backend.database import get_db_ctx
from backend.multiplayer.models import (
    CrossroadsItem,
    CrossroadsLore,
    CrossroadsMessage,
    GhostSignature,
    RippleEvent,
    TrafficTrace,
)

_MULTIPLAYER_MIGRATIONS = """
    CREATE TABLE IF NOT EXISTS ghost_signatures (
        id TEXT PRIMARY KEY,
        game_id TEXT NOT NULL,
        player_name TEXT NOT NULL,
        system_id TEXT NOT NULL,
        timestamp TEXT NOT NULL,
        discoveries TEXT NOT NULL DEFAULT '[]',
        message TEXT,
        body_visits TEXT NOT NULL DEFAULT '[]',
        in_reply_to TEXT
    );

    CREATE TABLE IF NOT EXISTS ghost_traffic (
        id TEXT PRIMARY KEY,
        game_id TEXT NOT NULL,
        player_name TEXT NOT NULL,
        system_id TEXT NOT NULL,
        timestamp TEXT NOT NULL,
        bodies_cleared INTEGER NOT NULL DEFAULT 0,
        scanner_level INTEGER NOT NULL DEFAULT 1,
        fuel INTEGER NOT NULL DEFAULT 0
    );

    CREATE TABLE IF NOT EXISTS crossroads_items (
        id TEXT PRIMARY KEY,
        donor_game_id TEXT NOT NULL,
        donor_name TEXT NOT NULL,
        item_name TEXT NOT NULL,
        quantity INTEGER NOT NULL DEFAULT 1,
        value INTEGER NOT NULL DEFAULT 0,
        message TEXT,
        claimed INTEGER NOT NULL DEFAULT 0,
        claimer_game_id TEXT,
        created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS crossroads_lore (
        id TEXT PRIMARY KEY,
        donor_game_id TEXT NOT NULL,
        donor_name TEXT NOT NULL,
        fragment_id TEXT NOT NULL,
        message TEXT,
        claimed INTEGER NOT NULL DEFAULT 0,
        claimer_game_id TEXT,
        created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS crossroads_messages (
        id TEXT PRIMARY KEY,
        game_id TEXT NOT NULL,
        player_name TEXT NOT NULL,
        text TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS ripple_events (
        id TEXT PRIMARY KEY,
        source_game_id TEXT NOT NULL,
        source_player_name TEXT NOT NULL,
        source_system_id TEXT NOT NULL,
        target_system_id TEXT NOT NULL,
        discovery_type TEXT NOT NULL,
        discovery_name TEXT NOT NULL,
        created_at TEXT NOT NULL,
        acknowledged_by TEXT NOT NULL DEFAULT '[]'
    );

    CREATE INDEX IF NOT EXISTS idx_ghost_signatures_system
        ON ghost_signatures(system_id);
    CREATE INDEX IF NOT EXISTS idx_ghost_signatures_game
        ON ghost_signatures(game_id);
    CREATE INDEX IF NOT EXISTS idx_ghost_traffic_system
        ON ghost_traffic(system_id);
    CREATE INDEX IF NOT EXISTS idx_ghost_traffic_game
        ON ghost_traffic(game_id);
    CREATE INDEX IF NOT EXISTS idx_crossroads_items_claimed
        ON crossroads_items(claimed);
    CREATE INDEX IF NOT EXISTS idx_crossroads_items_donor
        ON crossroads_items(donor_game_id);
    CREATE INDEX IF NOT EXISTS idx_crossroads_lore_claimed
        ON crossroads_lore(claimed);
    CREATE INDEX IF NOT EXISTS idx_crossroads_lore_donor
        ON crossroads_lore(donor_game_id);
    CREATE INDEX IF NOT EXISTS idx_crossroads_messages_expires
        ON crossroads_messages(expires_at);
    CREATE INDEX IF NOT EXISTS idx_ripple_events_target
        ON ripple_events(target_system_id);
"""


def init_multiplayer_db() -> None:
    """Create multiplayer database tables if they do not already exist.

    Should be called at application startup alongside the main
    ``init_db()`` in ``backend.database``.
    """
    with get_db_ctx() as conn:
        conn.executescript(_MULTIPLAYER_MIGRATIONS)
        _ensure_value_column(conn)
        _ensure_ghost_in_reply_to_column(conn)
        conn.commit()


def _ensure_ghost_in_reply_to_column(conn: sqlite3.Connection) -> None:
    """Add the ``in_reply_to`` column to ``ghost_signatures`` if it does not exist.

    Idempotent migration for databases created before the ``in_reply_to``
    column was introduced. Inspects the table schema via ``PRAGMA table_info``
    and issues an ``ALTER TABLE`` only when the column is absent.

    :param conn: An open SQLite connection.
    :type conn: sqlite3.Connection
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(ghost_signatures)").fetchall()}
    if "in_reply_to" not in columns:
        conn.execute("ALTER TABLE ghost_signatures ADD COLUMN in_reply_to TEXT")


def _ensure_value_column(conn: sqlite3.Connection) -> None:
    """Add the ``value`` column to ``crossroads_items`` if it does not exist.

    Idempotent migration for databases created before the ``value`` column
    was introduced. Inspects the table schema via ``PRAGMA table_info`` and
    issues an ``ALTER TABLE`` only when the column is absent.

    :param conn: An open SQLite connection.
    :type conn: sqlite3.Connection
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(crossroads_items)").fetchall()}
    if "value" not in columns:
        conn.execute("ALTER TABLE crossroads_items ADD COLUMN value INTEGER NOT NULL DEFAULT 0")


def _load_json_column(value: str) -> list:
    """Safely load a JSON column value into a list.

    :param value: The raw JSON string from the database.
    :type value: str
    :returns: The deserialized list, or an empty list on error.
    :rtype: list
    """
    try:
        return json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return []


# ---------------------------------------------------------------------------
# Ghost Signatures
# ---------------------------------------------------------------------------


def save_ghost_signature(ghost: GhostSignature) -> None:
    """Persist a ghost signature to the database.

    Uses INSERT OR REPLACE to handle both new and updated signatures.

    :param ghost: The ghost signature to save.
    :type ghost: GhostSignature
    """
    with get_db_ctx() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO ghost_signatures "
            "(id, game_id, player_name, system_id, timestamp, discoveries, message, body_visits, in_reply_to) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                ghost.id,
                ghost.game_id,
                ghost.player_name,
                ghost.system_id,
                ghost.timestamp,
                json.dumps(ghost.discoveries),
                ghost.message,
                json.dumps(ghost.body_visits),
                ghost.in_reply_to,
            ),
        )
        conn.commit()


def get_ghost_signatures(system_id: str) -> list[GhostSignature]:
    """Retrieve all ghost signatures recorded for a given star system.

    :param system_id: The unique identifier of the star system.
    :type system_id: str
    :returns: A list of :class:`GhostSignature` instances.
    :rtype: list[GhostSignature]
    """
    with get_db_ctx() as conn:
        rows = conn.execute(
            "SELECT * FROM ghost_signatures WHERE system_id = ? ORDER BY timestamp DESC",
            (system_id,),
        ).fetchall()
    result: list[GhostSignature] = []
    for row in rows:
        result.append(GhostSignature(
            id=row["id"],
            game_id=row["game_id"],
            player_name=row["player_name"],
            system_id=row["system_id"],
            timestamp=row["timestamp"],
            discoveries=_load_json_column(row["discoveries"]),
            message=row["message"],
            body_visits=_load_json_column(row["body_visits"]),
            in_reply_to=row["in_reply_to"],
        ))
    return result


def get_ghost_signature_by_id(ghost_id: str) -> GhostSignature | None:
    """Retrieve a single ghost signature by its unique id.

    :param ghost_id: The unique identifier of the ghost signature.
    :type ghost_id: str
    :returns: The matching :class:`GhostSignature`, or ``None`` if not found.
    :rtype: GhostSignature or None
    """
    with get_db_ctx() as conn:
        row = conn.execute(
            "SELECT * FROM ghost_signatures WHERE id = ?",
            (ghost_id,),
        ).fetchone()
    if not row:
        return None
    return GhostSignature(
        id=row["id"],
        game_id=row["game_id"],
        player_name=row["player_name"],
        system_id=row["system_id"],
        timestamp=row["timestamp"],
        discoveries=_load_json_column(row["discoveries"]),
        message=row["message"],
        body_visits=_load_json_column(row["body_visits"]),
        in_reply_to=row["in_reply_to"],
    )


def delete_ghost_signatures_for_game_system(game_id: str, system_id: str) -> int:
    """Delete every authored note a game has left in a given system.

    Implements the one-active-note-per-player-per-system rule at the
    storage layer: re-posting replaces the player's existing note rather
    than stacking duplicates.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param system_id: The unique identifier of the star system.
    :type system_id: str
    :returns: The number of rows deleted.
    :rtype: int
    """
    with get_db_ctx() as conn:
        cursor = conn.execute(
            "DELETE FROM ghost_signatures WHERE game_id = ? AND system_id = ?",
            (game_id, system_id),
        )
        conn.commit()
        return cursor.rowcount


def get_ghost_signatures_paginated(system_id: str, page: int = 1, per_page: int = 10) -> tuple[list[GhostSignature], int, int, int]:
    """Retrieve paginated ghost signatures for a given star system.

    Returns a tuple of (paginated ghosts list, total count, clamped page,
    clamped per_page). Results are ordered by timestamp descending (most
    recent first), using SQL LIMIT/OFFSET for pagination.

    :param system_id: The unique identifier of the star system.
    :type system_id: str
    :param page: The page number to retrieve (1-indexed, default 1).
    :type page: int
    :param per_page: Number of ghosts per page (max 50, default 10).
    :type per_page: int
    :returns: A tuple of (paginated ghosts, total_count, clamped_page, clamped_per_page).
    :rtype: tuple[list[GhostSignature], int, int, int]
    """
    per_page = min(max(1, per_page), 50)
    page = max(1, page)
    offset = (page - 1) * per_page
    with get_db_ctx() as conn:
        total = conn.execute(
            "SELECT COUNT(*) FROM ghost_signatures WHERE system_id = ?",
            (system_id,),
        ).fetchone()[0]
        rows = conn.execute(
            "SELECT * FROM ghost_signatures WHERE system_id = ? ORDER BY timestamp DESC LIMIT ? OFFSET ?",
            (system_id, per_page, offset),
        ).fetchall()
    result: list[GhostSignature] = []
    for row in rows:
        result.append(GhostSignature(
            id=row["id"],
            game_id=row["game_id"],
            player_name=row["player_name"],
            system_id=row["system_id"],
            timestamp=row["timestamp"],
            discoveries=_load_json_column(row["discoveries"]),
            message=row["message"],
            body_visits=_load_json_column(row["body_visits"]),
            in_reply_to=row["in_reply_to"],
        ))
    return result, total, page, per_page


# ---------------------------------------------------------------------------
# Traffic Telemetry
# ---------------------------------------------------------------------------


def save_traffic_trace(trace: TrafficTrace) -> None:
    """Persist an automated traffic telemetry trace to the database.

    :param trace: The traffic trace to save.
    :type trace: TrafficTrace
    """
    with get_db_ctx() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO ghost_traffic "
            "(id, game_id, player_name, system_id, timestamp, bodies_cleared, scanner_level, fuel) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                trace.id,
                trace.game_id,
                trace.player_name,
                trace.system_id,
                trace.timestamp,
                trace.bodies_cleared,
                trace.scanner_level,
                trace.fuel,
            ),
        )
        conn.commit()


def get_traffic_traces(system_id: str) -> list[TrafficTrace]:
    """Retrieve all traffic telemetry traces recorded for a star system.

    :param system_id: The unique identifier of the star system.
    :type system_id: str
    :returns: A list of :class:`TrafficTrace` instances.
    :rtype: list[TrafficTrace]
    """
    with get_db_ctx() as conn:
        rows = conn.execute(
            "SELECT * FROM ghost_traffic WHERE system_id = ? ORDER BY timestamp DESC",
            (system_id,),
        ).fetchall()
    result: list[TrafficTrace] = []
    for row in rows:
        result.append(TrafficTrace(
            id=row["id"],
            game_id=row["game_id"],
            player_name=row["player_name"],
            system_id=row["system_id"],
            timestamp=row["timestamp"],
            bodies_cleared=row["bodies_cleared"],
            scanner_level=row["scanner_level"],
            fuel=row["fuel"],
        ))
    return result


def get_traffic_traces_paginated(system_id: str, page: int = 1, per_page: int = 10) -> tuple[list[TrafficTrace], int, int, int]:
    """Retrieve paginated traffic telemetry traces for a star system.

    Returns a tuple of (paginated traces list, total count, clamped page,
    clamped per_page). Results are ordered by timestamp descending (most
    recent first), using SQL LIMIT/OFFSET for pagination.

    :param system_id: The unique identifier of the star system.
    :type system_id: str
    :param page: The page number to retrieve (1-indexed, default 1).
    :type page: int
    :param per_page: Number of traces per page (max 50, default 10).
    :type per_page: int
    :returns: A tuple of (paginated traces, total_count, clamped_page, clamped_per_page).
    :rtype: tuple[list[TrafficTrace], int, int, int]
    """
    per_page = min(max(1, per_page), 50)
    page = max(1, page)
    offset = (page - 1) * per_page
    with get_db_ctx() as conn:
        total = conn.execute(
            "SELECT COUNT(*) FROM ghost_traffic WHERE system_id = ?",
            (system_id,),
        ).fetchone()[0]
        rows = conn.execute(
            "SELECT * FROM ghost_traffic WHERE system_id = ? ORDER BY timestamp DESC LIMIT ? OFFSET ?",
            (system_id, per_page, offset),
        ).fetchall()
    result: list[TrafficTrace] = []
    for row in rows:
        result.append(TrafficTrace(
            id=row["id"],
            game_id=row["game_id"],
            player_name=row["player_name"],
            system_id=row["system_id"],
            timestamp=row["timestamp"],
            bodies_cleared=row["bodies_cleared"],
            scanner_level=row["scanner_level"],
            fuel=row["fuel"],
        ))
    return result, total, page, per_page


def get_latest_traffic_trace(game_id: str, system_id: str) -> TrafficTrace | None:
    """Retrieve the most recent traffic trace for a game in a system.

    Used for the short-window de-duplication of jump traffic traces.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param system_id: The unique identifier of the star system.
    :type system_id: str
    :returns: The most recent :class:`TrafficTrace`, or ``None`` if none exists.
    :rtype: TrafficTrace or None
    """
    with get_db_ctx() as conn:
        row = conn.execute(
            "SELECT * FROM ghost_traffic WHERE game_id = ? AND system_id = ? "
            "ORDER BY timestamp DESC LIMIT 1",
            (game_id, system_id),
        ).fetchone()
    if not row:
        return None
    return TrafficTrace(
        id=row["id"],
        game_id=row["game_id"],
        player_name=row["player_name"],
        system_id=row["system_id"],
        timestamp=row["timestamp"],
        bodies_cleared=row["bodies_cleared"],
        scanner_level=row["scanner_level"],
        fuel=row["fuel"],
    )


# ---------------------------------------------------------------------------
# Crossroads Items
# ---------------------------------------------------------------------------


def save_crossroads_item(item: CrossroadsItem) -> None:
    """Persist a crossroads item donation to the database.

    :param item: The crossroads item to save.
    :type item: CrossroadsItem
    """
    with get_db_ctx() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO crossroads_items "
            "(id, donor_game_id, donor_name, item_name, quantity, value, message, claimed, claimer_game_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                item.id,
                item.donor_game_id,
                item.donor_name,
                item.item_name,
                item.quantity,
                item.value,
                item.message,
                1 if item.claimed else 0,
                item.claimer_game_id,
                item.created_at,
            ),
        )
        conn.commit()


def get_available_items() -> list[CrossroadsItem]:
    """Retrieve all unclaimed crossroads items.

    :returns: A list of unclaimed :class:`CrossroadsItem` instances.
    :rtype: list[CrossroadsItem]
    """
    with get_db_ctx() as conn:
        rows = conn.execute(
            "SELECT * FROM crossroads_items WHERE claimed = 0 ORDER BY created_at DESC",
        ).fetchall()
    result: list[CrossroadsItem] = []
    for row in rows:
        result.append(CrossroadsItem(
            id=row["id"],
            donor_game_id=row["donor_game_id"],
            donor_name=row["donor_name"],
            item_name=row["item_name"],
            quantity=row["quantity"],
            message=row["message"],
            value=row["value"],
            claimed=bool(row["claimed"]),
            claimer_game_id=row["claimer_game_id"],
            created_at=row["created_at"],
        ))
    return result


def claim_item(item_id: str, claimer_game_id: str) -> dict | None:
    """Mark a crossroads item as claimed by a player (atomic).

    Uses a single atomic UPDATE ... WHERE claimed=0 to eliminate the
    TOCTOU race condition between checking and claiming the item.

    :param item_id: The unique identifier of the item to claim.
    :type item_id: str
    :param claimer_game_id: The game ID of the claiming player.
    :type claimer_game_id: str
    :returns: A dictionary of the claimed item data on success,
        ``None`` if the item does not exist or was already claimed.
    :rtype: dict or None
    """
    with get_db_ctx() as conn:
        cursor = conn.execute(
            "UPDATE crossroads_items SET claimed = 1, claimer_game_id = ? "
            "WHERE id = ? AND claimed = 0",
            (claimer_game_id, item_id),
        )
        if cursor.rowcount == 0:
            conn.commit()
            return None
        conn.commit()
        row = conn.execute(
            "SELECT * FROM crossroads_items WHERE id = ?",
            (item_id,),
        ).fetchone()
        if not row:
            return None
        return {
            "id": row["id"],
            "donor_game_id": row["donor_game_id"],
            "donor_name": row["donor_name"],
            "item_name": row["item_name"],
            "quantity": row["quantity"],
            "message": row["message"],
            "value": row["value"],
            "claimed": bool(row["claimed"]),
            "claimer_game_id": row["claimer_game_id"],
            "created_at": row["created_at"],
        }


def claim_item_partial(item_id: str, claimer_game_id: str, quantity: int) -> dict | None:
    """Claim up to ``quantity`` of a crossroads item, leaving the remainder available.

    Atomically claims only the requested amount of an item donation rather
    than marking the entire row as claimed. If the requested amount covers
    the whole remaining quantity, the row is fully claimed; otherwise the
    leftover quantity stays claimable by other players.

    The value handed out is prorated: the returned dict's ``value`` is the
    value allocated to THIS claim (proportional to the fraction of the stack
    being claimed), and a partial claim reduces the row's stored ``value`` by
    the same amount so the leftover stack retains exactly the value not yet
    handed out. The ``BEGIN IMMEDIATE`` lock serializes concurrent partial
    claims, so the proportional math is race-free.

    :param item_id: The unique identifier of the item to claim.
    :type item_id: str
    :param claimer_game_id: The game ID of the claiming player.
    :type claimer_game_id: str
    :param quantity: The maximum number of items to claim.
    :type quantity: int
    :returns: A dictionary describing the claim on success (with ``quantity``
        being the amount actually claimed now, ``remaining_quantity`` the
        amount left for others, and ``value`` the prorated value of this
        claim), or ``None`` if the item does not exist, was already claimed,
        ``quantity`` is not positive, or another claimer won the race.
    :rtype: dict or None
    """
    with get_db_ctx() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM crossroads_items WHERE id = ? AND claimed = 0",
            (item_id,),
        ).fetchone()
        if not row:
            conn.commit()
            return None
        if quantity <= 0:
            conn.commit()
            return None

        row_quantity = row["quantity"]
        claim_amount = min(quantity, row_quantity)
        remaining = row_quantity - claim_amount

        full_value = row["value"]
        if row_quantity > 0:
            allocated_value = round(full_value * claim_amount / row_quantity)
        else:
            allocated_value = 0

        if remaining <= 0:
            cursor = conn.execute(
                "UPDATE crossroads_items SET claimed = 1, claimer_game_id = ? "
                "WHERE id = ? AND claimed = 0",
                (claimer_game_id, item_id),
            )
            if cursor.rowcount == 0:
                conn.commit()
                return None
            claimed = True
            updated_claimer_game_id = claimer_game_id
            allocated_value = full_value
        else:
            cursor = conn.execute(
                "UPDATE crossroads_items SET quantity = quantity - ?, value = ? "
                "WHERE id = ? AND claimed = 0 AND quantity >= ?",
                (claim_amount, full_value - allocated_value, item_id, claim_amount),
            )
            if cursor.rowcount == 0:
                conn.commit()
                return None
            claimed = False
            updated_claimer_game_id = row["claimer_game_id"]

        conn.commit()
        return {
            "id": row["id"],
            "donor_game_id": row["donor_game_id"],
            "donor_name": row["donor_name"],
            "item_name": row["item_name"],
            "message": row["message"],
            "value": allocated_value,
            "claimed": claimed,
            "claimer_game_id": updated_claimer_game_id,
            "created_at": row["created_at"],
            "quantity": claim_amount,
            "remaining_quantity": remaining,
        }


# ---------------------------------------------------------------------------
# Crossroads Lore
# ---------------------------------------------------------------------------


def save_crossroads_lore(lore: CrossroadsLore) -> None:
    """Persist a crossroads lore donation to the database.

    :param lore: The lore donation to save.
    :type lore: CrossroadsLore
    """
    with get_db_ctx() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO crossroads_lore "
            "(id, donor_game_id, donor_name, fragment_id, message, claimed, claimer_game_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                lore.id,
                lore.donor_game_id,
                lore.donor_name,
                lore.fragment_id,
                lore.message,
                1 if lore.claimed else 0,
                lore.claimer_game_id,
                lore.created_at,
            ),
        )
        conn.commit()


def get_available_lore() -> list[CrossroadsLore]:
    """Retrieve all unclaimed lore donations from the Crossroads.

    :returns: A list of unclaimed :class:`CrossroadsLore` instances.
    :rtype: list[CrossroadsLore]
    """
    with get_db_ctx() as conn:
        rows = conn.execute(
            "SELECT * FROM crossroads_lore WHERE claimed = 0 ORDER BY created_at DESC",
        ).fetchall()
    result: list[CrossroadsLore] = []
    for row in rows:
        result.append(CrossroadsLore(
            id=row["id"],
            donor_game_id=row["donor_game_id"],
            donor_name=row["donor_name"],
            fragment_id=row["fragment_id"],
            message=row["message"],
            claimed=bool(row["claimed"]),
            claimer_game_id=row["claimer_game_id"],
            created_at=row["created_at"],
        ))
    return result


def get_lore_donation(donation_id: str) -> dict | None:
    """Look up an unclaimed lore donation without claiming it.

    :param donation_id: The unique identifier of the lore donation.
    :type donation_id: str
    :returns: A dictionary of the donation data on success, ``None`` if the
        donation does not exist or was already claimed.
    :rtype: dict or None
    """
    with get_db_ctx() as conn:
        row = conn.execute(
            "SELECT * FROM crossroads_lore WHERE id = ? AND claimed = 0",
            (donation_id,),
        ).fetchone()
        if not row:
            return None
        return {
            "id": row["id"],
            "donor_game_id": row["donor_game_id"],
            "donor_name": row["donor_name"],
            "fragment_id": row["fragment_id"],
            "message": row["message"],
            "claimed": bool(row["claimed"]),
            "claimer_game_id": row["claimer_game_id"],
            "created_at": row["created_at"],
        }


def claim_lore(donation_id: str, claimer_game_id: str) -> dict | None:
    """Mark a crossroads lore donation as claimed by a player (atomic).

    Uses a single atomic UPDATE ... WHERE claimed=0 to eliminate the
    TOCTOU race condition between checking and claiming the donation.

    :param donation_id: The unique identifier of the lore donation.
    :type donation_id: str
    :param claimer_game_id: The game ID of the claiming player.
    :type claimer_game_id: str
    :returns: A dictionary of the claimed lore data on success,
        ``None`` if the donation does not exist or was already claimed.
    :rtype: dict or None
    """
    with get_db_ctx() as conn:
        cursor = conn.execute(
            "UPDATE crossroads_lore SET claimed = 1, claimer_game_id = ? "
            "WHERE id = ? AND claimed = 0",
            (claimer_game_id, donation_id),
        )
        if cursor.rowcount == 0:
            conn.commit()
            return None
        conn.commit()
        row = conn.execute(
            "SELECT * FROM crossroads_lore WHERE id = ?",
            (donation_id,),
        ).fetchone()
        if not row:
            return None
        return {
            "id": row["id"],
            "donor_game_id": row["donor_game_id"],
            "donor_name": row["donor_name"],
            "fragment_id": row["fragment_id"],
            "message": row["message"],
            "claimed": bool(row["claimed"]),
            "claimer_game_id": row["claimer_game_id"],
            "created_at": row["created_at"],
        }


# ---------------------------------------------------------------------------
# Crossroads Messages
# ---------------------------------------------------------------------------


def save_crossroads_message(msg: CrossroadsMessage) -> None:
    """Persist a player-posted message to the Crossroads.

    :param msg: The message to save.
    :type msg: CrossroadsMessage
    """
    with get_db_ctx() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO crossroads_messages "
            "(id, game_id, player_name, text, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                msg.id,
                msg.game_id,
                msg.player_name,
                msg.text,
                msg.created_at,
                msg.expires_at,
            ),
        )
        conn.commit()


def get_recent_messages(limit: int = 50) -> list[CrossroadsMessage]:
    """Retrieve recent crossroads messages, excluding expired ones.

    :param limit: Maximum number of messages to return.
    :type limit: int
    :returns: A list of :class:`CrossroadsMessage` instances ordered
        by creation time descending.
    :rtype: list[CrossroadsMessage]
    """
    now = datetime.now(UTC).isoformat()
    with get_db_ctx() as conn:
        rows = conn.execute(
            "SELECT * FROM crossroads_messages WHERE expires_at > ? "
            "ORDER BY created_at DESC LIMIT ?",
            (now, limit),
        ).fetchall()
    result: list[CrossroadsMessage] = []
    for row in rows:
        result.append(CrossroadsMessage(
            id=row["id"],
            game_id=row["game_id"],
            player_name=row["player_name"],
            text=row["text"],
            created_at=row["created_at"],
            expires_at=row["expires_at"],
        ))
    return result


def get_recent_messages_paginated(page: int = 1, per_page: int = 10) -> tuple[list[CrossroadsMessage], int, int, int]:
    """Retrieve paginated recent crossroads messages, excluding expired ones.

    Returns a tuple of (paginated messages list, total count, clamped page,
    clamped per_page). Results are ordered by creation time descending
    (most recent first), using SQL LIMIT/OFFSET for pagination.

    :param page: The page number to retrieve (1-indexed, default 1).
    :type page: int
    :param per_page: Number of messages per page (max 50, default 10).
    :type per_page: int
    :returns: A tuple of (paginated messages, total_count, clamped_page, clamped_per_page).
    :rtype: tuple[list[CrossroadsMessage], int, int, int]
    """
    per_page = min(max(1, per_page), 50)
    page = max(1, page)
    offset = (page - 1) * per_page
    now = datetime.now(UTC).isoformat()
    with get_db_ctx() as conn:
        total = conn.execute(
            "SELECT COUNT(*) FROM crossroads_messages WHERE expires_at > ?",
            (now,),
        ).fetchone()[0]
        rows = conn.execute(
            "SELECT * FROM crossroads_messages WHERE expires_at > ? ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (now, per_page, offset),
        ).fetchall()
    result: list[CrossroadsMessage] = []
    for row in rows:
        result.append(CrossroadsMessage(
            id=row["id"],
            game_id=row["game_id"],
            player_name=row["player_name"],
            text=row["text"],
            created_at=row["created_at"],
            expires_at=row["expires_at"],
        ))
    return result, total, page, per_page


def cleanup_expired_messages() -> int:
    """Remove all crossroads messages that have passed their expiration time.

    :returns: The number of rows deleted.
    :rtype: int
    """
    now = datetime.now(UTC).isoformat()
    with get_db_ctx() as conn:
        cursor = conn.execute(
            "DELETE FROM crossroads_messages WHERE expires_at <= ?",
            (now,),
        )
        conn.commit()
        return cursor.rowcount


# ---------------------------------------------------------------------------
# Ripple Events
# ---------------------------------------------------------------------------


def save_ripple_events(ripples: list[RippleEvent]) -> None:
    """Persist multiple discovery ripple events to the database in one transaction.

    Opens a single database connection and uses ``executemany`` to batch
    all ripple inserts into a single commit, avoiding the N+1 write
    anti-pattern of committing once per ripple.

    :param ripples: The ripple events to save.
    :type ripples: list[RippleEvent]
    :returns: ``None``.
    :rtype: None
    """
    if not ripples:
        return
    with get_db_ctx() as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO ripple_events "
            "(id, source_game_id, source_player_name, source_system_id, "
            "target_system_id, discovery_type, discovery_name, created_at, "
            "acknowledged_by) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    ripple.id,
                    ripple.source_game_id,
                    ripple.source_player_name,
                    ripple.source_system_id,
                    ripple.target_system_id,
                    ripple.discovery_type,
                    ripple.discovery_name,
                    ripple.created_at,
                    json.dumps(ripple.acknowledged_by),
                )
                for ripple in ripples
            ],
        )
        conn.commit()


def save_ripple_event(ripple: RippleEvent) -> None:
    """Persist a discovery ripple event to the database.

    :param ripple: The ripple event to save.
    :type ripple: RippleEvent
    """
    save_ripple_events([ripple])


def get_pending_ripples(game_id: str) -> list[RippleEvent]:
    """Retrieve ripple events for a game that have not been acknowledged.

    A ripple is pending if the given ``game_id`` is not yet in its
    ``acknowledged_by`` list and the event was created within the
    last 7 days.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :returns: A list of pending :class:`RippleEvent` instances.
    :rtype: list[RippleEvent]
    """
    cutoff = (datetime.now(UTC) - timedelta(days=7)).isoformat()
    with get_db_ctx() as conn:
        rows = conn.execute(
            "SELECT * FROM ripple_events WHERE created_at > ? ORDER BY created_at DESC",
            (cutoff,),
        ).fetchall()
    result: list[RippleEvent] = []
    for row in rows:
        acked = _load_json_column(row["acknowledged_by"])
        if game_id not in acked:
            result.append(RippleEvent(
                id=row["id"],
                source_game_id=row["source_game_id"],
                source_player_name=row["source_player_name"],
                source_system_id=row["source_system_id"],
                target_system_id=row["target_system_id"],
                discovery_type=row["discovery_type"],
                discovery_name=row["discovery_name"],
                created_at=row["created_at"],
                acknowledged_by=acked,
            ))
    return result


def get_pending_ripples_for_system(game_id: str, system_id: str) -> list[RippleEvent]:
    """Retrieve ripple events for a specific target system that have not been acknowledged.

    A ripple is pending if the given ``game_id`` is not yet in its
    ``acknowledged_by`` list and the event was created within the
    last 7 days.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param system_id: The unique identifier of the target star system.
    :type system_id: str
    :returns: A list of pending :class:`RippleEvent` instances.
    :rtype: list[RippleEvent]
    """
    cutoff = (datetime.now(UTC) - timedelta(days=7)).isoformat()
    with get_db_ctx() as conn:
        rows = conn.execute(
            "SELECT * FROM ripple_events WHERE created_at > ? AND target_system_id = ? ORDER BY created_at DESC",
            (cutoff, system_id),
        ).fetchall()
    result: list[RippleEvent] = []
    for row in rows:
        acked = _load_json_column(row["acknowledged_by"])
        if game_id not in acked:
            result.append(RippleEvent(
                id=row["id"],
                source_game_id=row["source_game_id"],
                source_player_name=row["source_player_name"],
                source_system_id=row["source_system_id"],
                target_system_id=row["target_system_id"],
                discovery_type=row["discovery_type"],
                discovery_name=row["discovery_name"],
                created_at=row["created_at"],
                acknowledged_by=acked,
            ))
    return result


def acknowledge_ripple(ripple_id: str, game_id: str) -> bool:
    """Mark a ripple event as acknowledged by a game.

    Only succeeds if the ripple exists and the game has not already
    acknowledged it. The read-modify-write is performed atomically inside
    a ``BEGIN IMMEDIATE`` transaction so concurrent acknowledgments are
    never lost.

    :param ripple_id: The unique identifier of the ripple event.
    :type ripple_id: str
    :param game_id: The game ID to add to the acknowledged_by list.
    :type game_id: str
    :returns: ``True`` if the acknowledgment was successful, ``False`` otherwise.
    :rtype: bool
    """
    with get_db_ctx() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT id, acknowledged_by FROM ripple_events WHERE id = ?",
            (ripple_id,),
        ).fetchone()
        if not row:
            conn.rollback()
            return False
        acked = _load_json_column(row["acknowledged_by"])
        if game_id in acked:
            conn.rollback()
            return False
        acked.append(game_id)
        conn.execute(
            "UPDATE ripple_events SET acknowledged_by = ? WHERE id = ?",
            (json.dumps(acked), ripple_id),
        )
        conn.commit()
        return True
