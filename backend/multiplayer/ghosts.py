"""
Authored per-system note management for the 'Ghosts in the Void' system.

Provides functions for recording and retrieving authored per-system
notes — player-written messages left in star systems that other
travellers can discover. The storage model is still named
:class:`~backend.multiplayer.models.GhostSignature` for compatibility,
but this module concerns the authored-note channel. Automated traffic
telemetry is a separate layer handled by :func:`record_traffic_trace`.
"""

import math
import uuid
from datetime import UTC, datetime

from backend.config import MAX_EXPLORATION
from backend.models.game_state import GameState
from backend.multiplayer.database import (
    delete_ghost_signatures_for_game_system,
    get_ghost_signatures_paginated,
    get_latest_traffic_trace,
    get_traffic_traces_paginated,
    save_ghost_signature,
    save_traffic_trace,
)
from backend.multiplayer.models import GhostSignature, TrafficTrace

#: Minimum interval (seconds) between two traffic traces for the same game
#: and system before a new trace is recorded. Addresses the double-fire of
#: the on-jump auto-trace.
TRAFFIC_DEDUP_WINDOW_SECONDS = 5.0


def record_ghost(
    game_state: GameState,
    system_id: str,
    message: str | None = None,
    in_reply_to: str | None = None,
) -> dict:
    """Record an authored per-system note for the current player at a given system.

    This is the storage layer used by :func:`record_note`. It captures the
    player's current discoveries and body visit history so that other
    players visiting the same system can read the note.

    :param game_state: The current game state.
    :type game_state: GameState
    :param system_id: The unique identifier of the star system.
    :type system_id: str
    :param message: An optional message to include with the note.
    :type message: str or None
    :param in_reply_to: The id of another note this note replies to, if any.
    :type in_reply_to: str or None
    :returns: A dictionary representation of the recorded note.
    :rtype: dict
    """
    system_discoveries = [d for d in game_state.discoveries if d.system_id == system_id]
    ghost = GhostSignature(
        id=str(uuid.uuid4()),
        game_id=game_state.id,
        player_name=game_state.ship.name,
        system_id=system_id,
        timestamp=datetime.now(UTC).isoformat(),
        discoveries=[d.name for d in system_discoveries],
        message=message,
        body_visits=list({d.body_id for d in system_discoveries if d.body_id is not None}),
        in_reply_to=in_reply_to,
    )
    save_ghost_signature(ghost)
    game_state.add_log(
        "multiplayer",
        "Left a note in the system.",
        category="multiplayer",
        title="Note Recorded",
        system=system_id,
    )
    return ghost.to_dict()


def record_note(
    game_state: GameState,
    system_id: str,
    message: str | None = None,
    in_reply_to: str | None = None,
) -> dict:
    """Record an authored per-system note, replacing any prior note.

    Enforces the one-active-note-per-player-per-system rule: any existing
    note the same game has already left in this system is removed before
    the new note is recorded, so re-posting never stacks duplicates.

    :param game_state: The current game state.
    :type game_state: GameState
    :param system_id: The unique identifier of the star system.
    :type system_id: str
    :param message: An optional message to include with the note.
    :type message: str or None
    :param in_reply_to: The id of another note this note replies to, if any.
    :type in_reply_to: str or None
    :returns: A dictionary representation of the recorded note.
    :rtype: dict
    """
    delete_ghost_signatures_for_game_system(game_state.id, system_id)
    return record_ghost(game_state, system_id, message=message, in_reply_to=in_reply_to)


def record_traffic_trace(game_state: GameState, system_id: str) -> dict | None:
    """Record an automated traffic telemetry trace for a jump.

    Snapshots the source system's cleared-body count, the ship's scanner
    level, and its fuel level into a :class:`TrafficTrace`. A trace is
    skipped when the same game already left a trace in this system within
    :data:`TRAFFIC_DEDUP_WINDOW_SECONDS` of the most recent trace, which
    addresses the on-jump double-fire. A future-dated (clock-skewed)
    timestamp is treated as invalid and does not suppress the new trace.

    :param game_state: The current game state.
    :type game_state: GameState
    :param system_id: The source system id the ship is jumping away from.
    :type system_id: str
    :returns: A dictionary representation of the recorded trace, or
        ``None`` when the trace was de-duplicated.
    :rtype: dict or None
    """
    now = datetime.now(UTC)
    system = game_state.systems.get(system_id)
    bodies_cleared = (
        sum(1 for b in system.bodies if b.exploration_count >= MAX_EXPLORATION)
        if system is not None else 0
    )

    latest = get_latest_traffic_trace(game_state.id, system_id)
    if latest is not None:
        try:
            latest_dt = datetime.fromisoformat(latest.timestamp)
            delta = (now - latest_dt).total_seconds()
            if 0 <= delta < TRAFFIC_DEDUP_WINDOW_SECONDS:
                return None
        except ValueError:
            pass

    trace = TrafficTrace(
        id=str(uuid.uuid4()),
        game_id=game_state.id,
        player_name=game_state.ship.name,
        system_id=system_id,
        timestamp=now.isoformat(),
        bodies_cleared=bodies_cleared,
        scanner_level=game_state.ship.scanner,
        fuel=game_state.ship.fuel,
    )
    save_traffic_trace(trace)
    return trace.to_dict()


def get_system_ghosts(system_id: str, page: int = 1, per_page: int = 10) -> dict:
    """Retrieve paginated authored per-system notes for a given star system.

    :param system_id: The unique identifier of the star system.
    :type system_id: str
    :param page: The page number to retrieve (1-indexed, default 1).
    :type page: int
    :param per_page: Number of notes per page (max 50, default 10).
    :type per_page: int
    :returns: A dict with ``ghosts``, ``page``, ``per_page``,
        ``total_ghosts``, and ``total_pages``.
    :rtype: dict
    """
    ghosts, total, page, per_page = get_ghost_signatures_paginated(system_id, page=page, per_page=per_page)
    total_pages = math.ceil(total / per_page) if total > 0 else 0
    if total_pages > 0 and page > total_pages:
        page = total_pages
        ghosts, total, page, per_page = get_ghost_signatures_paginated(system_id, page=page, per_page=per_page)
    elif total_pages == 0:
        page = 1
    return {
        "ghosts": [g.to_dict() for g in ghosts],
        "page": page,
        "per_page": per_page,
        "total_ghosts": total,
        "total_pages": total_pages,
    }


def get_system_traffic(system_id: str, page: int = 1, per_page: int = 10) -> dict:
    """Retrieve paginated traffic telemetry traces for a given star system.

    :param system_id: The unique identifier of the star system.
    :type system_id: str
    :param page: The page number to retrieve (1-indexed, default 1).
    :type page: int
    :param per_page: Number of traces per page (max 50, default 10).
    :type per_page: int
    :returns: A dict with ``traffic``, ``page``, ``per_page``,
        ``total_traces``, and ``total_pages``.
    :rtype: dict
    """
    traces, total, page, per_page = get_traffic_traces_paginated(system_id, page=page, per_page=per_page)
    total_pages = math.ceil(total / per_page) if total > 0 else 0
    if total_pages > 0 and page > total_pages:
        page = total_pages
        traces, total, page, per_page = get_traffic_traces_paginated(system_id, page=page, per_page=per_page)
    elif total_pages == 0:
        page = 1
    return {
        "traffic": [t.to_dict() for t in traces],
        "page": page,
        "per_page": per_page,
        "total_traces": total,
        "total_pages": total_pages,
    }
