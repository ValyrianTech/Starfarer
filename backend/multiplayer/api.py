"""
Multiplayer API endpoints for the 'Ghosts in the Void' system.

Defines REST API routes for ghost signatures, crossroads donations
and messages, and discovery ripple events. All endpoints are mounted
under ``/api``.
"""

import hashlib
import math

from fastapi import APIRouter, Header, HTTPException

from backend.api.routes import (
    _authorize_game,
    _get_state,
    _locked,
    _save_state,
)
from backend.game.manager import GAME_STORE
from backend.models.game_state import GameState
from backend.multiplayer.crossroads import (
    claim_item,
    claim_lore,
    donate_item,
    donate_lore,
    get_available_items_list,
    get_available_lore_list,
    get_messages,
    post_message,
)
from backend.multiplayer.database import get_ghost_signature_by_id
from backend.multiplayer.ghosts import (
    get_system_ghosts,
    get_system_traffic,
    record_note,
)
from backend.multiplayer.ripples import (
    acknowledge_ripple,
    get_pending_ripples,
)
from backend.multiplayer.schemas import (
    ClaimItemRequest,
    ClaimLoreRequest,
    DonateItemRequest,
    DonateLoreRequest,
    LeaveGhostRequest,
    PostMessageRequest,
)

router = APIRouter(prefix="/api")


def _game_exists(game_id: str) -> bool:
    """Check if a game exists without loading its full state.

    Checks the in-memory ``GAME_STORE`` first, then falls back to
    a lightweight database existence query.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :returns: ``True`` if the game exists, ``False`` otherwise.
    :rtype: bool
    """
    if game_id in GAME_STORE:
        return True
    from backend.database import game_exists
    return game_exists(game_id)


def _check_game(game_id: str) -> GameState:
    """Validate that a game exists and return its state.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :returns: The :class:`GameState` if found.
    :rtype: GameState
    :raises HTTPException: 404 if the game is not found.
    """
    state = _get_state(game_id)
    if not state:
        raise HTTPException(status_code=404, detail="Game not found")
    return state


def _safe_text(value: str | None, max_len: int = 500) -> str | None:
    """Truncate a free-text value to ``max_len`` characters.

    :param value: The text to sanitize, or ``None``.
    :type value: str | None
    :param max_len: The maximum number of characters to retain.
    :type max_len: int
    :returns: The truncated text, or ``None`` if ``value`` is ``None``.
    :rtype: str | None
    """
    if value is None:
        return None
    return value[:max_len]


def _opaque_donor_id(game_id: str) -> str:
    """Derive a short, stable, non-reversible opaque id from a game id.

    :param game_id: The raw donor game id.
    :type game_id: str
    :returns: A 12-character hex digest prefix of the game id.
    :rtype: str
    """
    return hashlib.sha256(game_id.encode()).hexdigest()[:12]


def _public_item_view(item: dict) -> dict:
    """Return a sanitized public view of a Crossroads item.

    Removes the donor/claimer game ids, truncates free-text fields,
    and adds a stable opaque ``donor_id`` so raw game ids are never
    exposed to other players.

    :param item: The item dict produced by ``CrossroadsItem.to_dict()``.
    :type item: dict
    :returns: A copy with sanitized fields plus an opaque ``donor_id``.
    :rtype: dict
    """
    view = dict(item)
    view.pop("donor_game_id", None)
    view.pop("claimer_game_id", None)
    view["donor_name"] = _safe_text(view["donor_name"], 100)
    view["message"] = _safe_text(view["message"], 500)
    view["donor_id"] = _opaque_donor_id(item["donor_game_id"])
    return view


def _public_lore_view(lore: dict) -> dict:
    """Return a sanitized public view of a Crossroads lore donation.

    Removes the donor/claimer game ids, truncates free-text fields,
    and adds a stable opaque ``donor_id`` so raw game ids are never
    exposed to other players.

    :param lore: The lore dict produced by ``CrossroadsLore.to_dict()``.
    :type lore: dict
    :returns: A copy with sanitized fields plus an opaque ``donor_id``.
    :rtype: dict
    """
    view = dict(lore)
    view.pop("donor_game_id", None)
    view.pop("claimer_game_id", None)
    view["donor_name"] = _safe_text(view["donor_name"], 100)
    view["message"] = _safe_text(view["message"], 500)
    view["donor_id"] = _opaque_donor_id(lore["donor_game_id"])
    return view


def _public_message_view(msg: dict) -> dict:
    """Return a sanitized public view of a Crossroads message.

    Removes the author's raw game id and truncates free-text fields
    so raw game ids and oversized text are never exposed to other
    players.

    :param msg: The message dict produced by ``CrossroadsMessage.to_dict()``.
    :type msg: dict
    :returns: A copy with sanitized fields.
    :rtype: dict
    """
    view = dict(msg)
    view.pop("game_id", None)
    view["player_name"] = _safe_text(view["player_name"], 100)
    view["text"] = _safe_text(view["text"], 500)
    return view


def _public_ghost_view(ghost: dict) -> dict:
    """Return a sanitized public view of a ghost signature.

    Removes the ghost's raw game id and truncates free-text fields so
    raw game ids and oversized text are never exposed to other players.

    :param ghost: The ghost dict produced by ``GhostSignature.to_dict()``.
    :type ghost: dict
    :returns: A copy with sanitized fields.
    :rtype: dict
    """
    view = dict(ghost)
    view.pop("game_id", None)
    view["player_name"] = _safe_text(view.get("player_name"), 100)
    view["message"] = _safe_text(view.get("message"), 500)
    return view


def _public_traffic_view(trace: dict) -> dict:
    """Return a sanitized public view of a traffic telemetry trace.

    Removes the trace's raw game id and truncates free-text fields so
    raw game ids and oversized text are never exposed to other players.

    :param trace: The trace dict produced by ``TrafficTrace.to_dict()``.
    :type trace: dict
    :returns: A copy with sanitized fields.
    :rtype: dict
    """
    view = dict(trace)
    view.pop("game_id", None)
    view["player_name"] = _safe_text(view.get("player_name"), 100)
    return view


def _public_ripple_view(ripple: dict) -> dict:
    """Return a sanitized public view of a discovery ripple event.

    Removes the ripple's raw source game id and the list of other
    players' raw game ids that have acknowledged it, and truncates
    free-text fields so raw game ids and oversized text are never
    exposed to other players.

    :param ripple: The ripple dict produced by ``RippleEvent.to_dict()``.
    :type ripple: dict
    :returns: A copy with sanitized fields.
    :rtype: dict
    """
    view = dict(ripple)
    view.pop("source_game_id", None)
    view.pop("acknowledged_by", None)
    view["source_player_name"] = _safe_text(view.get("source_player_name"), 100)
    view["discovery_name"] = _safe_text(view.get("discovery_name"), 500)
    return view


# ---------------------------------------------------------------------------
# Authored Per-System Notes (ghosts endpoint)
# ---------------------------------------------------------------------------


@router.get("/game/{game_id}/system/{sys_id}/ghosts")
def api_system_ghosts(
    game_id: str,
    sys_id: str,
    page: int = 1,
    per_page: int = 10,
    x_game_token: str | None = Header(default=None),
) -> dict:
    """Retrieve authored per-system notes left by other players in a star system.

    These are player-authored notes forming a durable per-place discussion
    channel, distinct from the automated traffic telemetry returned by the
    traffic endpoint. Supports pagination via optional ``page`` and
    ``per_page`` query parameters.

    The returned note entries are sanitized public views with raw
    game ids removed.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param sys_id: The unique identifier of the star system.
    :type sys_id: str
    :param page: The page number to retrieve (1-indexed, default 1).
    :type page: int
    :param per_page: Number of notes per page (max 50, default 10).
    :type per_page: int
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with ``ghosts``, ``page``, ``per_page``,
        ``total_ghosts``, and ``total_pages``.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found.
    :raises HTTPException: 404 if page exceeds total pages with active ghosts.
    :raises HTTPException: 403 if token enforcement is enabled and the
        token is missing or invalid.
    """
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        if not _game_exists(game_id):
            raise HTTPException(status_code=404, detail="Game not found")
        result = get_system_ghosts(sys_id, page=page, per_page=per_page)
        result["ghosts"] = [_public_ghost_view(g) for g in result["ghosts"]]
        if page > result["total_pages"] and result["total_ghosts"] > 0:
            raise HTTPException(status_code=404, detail="Page out of range")
    return result


@router.post("/game/{game_id}/leave-ghost")
def api_leave_ghost(
    game_id: str,
    req: LeaveGhostRequest,
    x_game_token: str | None = Header(default=None),
) -> dict:
    """Leave an authored note in the player's current star system.

    The note captures the player's discoveries and optional message for
    other players to discover. Re-posting replaces any note the same game
    already left in this system (one active note per player per system),
    and an optional ``in_reply_to`` lets the note reply to another note in
    the same system.

    The returned note data is a sanitized public view with the raw game id
    removed.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param req: The leave-ghost request body with an optional message and
        optional ``in_reply_to``.
    :type req: LeaveGhostRequest
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with ``ghost`` data.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found.
    :raises HTTPException: 400 if not in a star system, or ``in_reply_to``
        references a nonexistent note, a note in a different system, or the
        player's own note.
    """
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _check_game(game_id)
        current_system = state.get_current_system()
        if not current_system:
            raise HTTPException(status_code=400, detail="Not in a star system")

        if req.in_reply_to is not None:
            parent = get_ghost_signature_by_id(req.in_reply_to)
            if (
                parent is None
                or parent.system_id != current_system.id
                or parent.game_id == state.id
            ):
                raise HTTPException(
                    status_code=400,
                    detail="Referenced note not found in this system",
                )

        ghost = record_note(
            state,
            current_system.id,
            message=req.message,
            in_reply_to=req.in_reply_to,
        )
        _save_state(game_id)
    return {"ghost": _public_ghost_view(ghost)}


@router.get("/game/{game_id}/system/{sys_id}/traffic")
def api_system_traffic(
    game_id: str,
    sys_id: str,
    page: int = 1,
    per_page: int = 10,
    x_game_token: str | None = Header(default=None),
) -> dict:
    """Retrieve traffic telemetry traces left by other players in a star system.

    Traffic traces are automated, machine-generated activity logs recorded
    on jump. They are never mixed with authored notes (see the ``ghosts``
    endpoint). Supports pagination via optional ``page`` and ``per_page``
    query parameters.

    The returned traffic entries are sanitized public views with raw game
    ids removed.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param sys_id: The unique identifier of the star system.
    :type sys_id: str
    :param page: The page number to retrieve (1-indexed, default 1).
    :type page: int
    :param per_page: Number of traces per page (max 50, default 10).
    :type per_page: int
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with ``traffic``, ``page``, ``per_page``,
        ``total_traces``, and ``total_pages``.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found.
    :raises HTTPException: 404 if page exceeds total pages with active traces.
    :raises HTTPException: 403 if token enforcement is enabled and the
        token is missing or invalid.
    """
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        if not _game_exists(game_id):
            raise HTTPException(status_code=404, detail="Game not found")
        result = get_system_traffic(sys_id, page=page, per_page=per_page)
        result["traffic"] = [_public_traffic_view(t) for t in result["traffic"]]
        if page > result["total_pages"] and result["total_traces"] > 0:
            raise HTTPException(status_code=404, detail="Page out of range")
    return result


# ---------------------------------------------------------------------------
# Crossroads Items
# ---------------------------------------------------------------------------


@router.get("/crossroads/items")
def api_crossroads_items(
    game_id: str,
    page: int = 1,
    per_page: int = 25,
    x_game_token: str | None = Header(default=None),
) -> dict:
    """Retrieve all unclaimed items available at the Crossroads.

    Items are donated by players and can be claimed by any other
    player for their own cargo. Supports pagination via optional
    ``page`` and ``per_page`` query parameters.

    :param game_id: The unique identifier of the caller's game.
    :type game_id: str
    :param page: The page number to retrieve (1-indexed, default 1).
    :type page: int
    :param per_page: Number of items per page (max 50, default 25).
    :type per_page: int
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with ``items``, ``page``, ``per_page``,
        ``total_items``, and ``total_pages``.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found.
    :raises HTTPException: 403 if token enforcement is enabled and the
        token is missing or invalid.
    """
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        if not _game_exists(game_id):
            raise HTTPException(status_code=404, detail="Game not found")
        page = max(1, page)
        per_page = max(1, min(per_page, 50))
        all_items = get_available_items_list()
        total = len(all_items)
        start = (page - 1) * per_page
        items = [_public_item_view(i) for i in all_items[start : start + per_page]]
        total_pages = math.ceil(total / per_page)
    return {
        "items": items,
        "page": page,
        "per_page": per_page,
        "total_items": total,
        "total_pages": total_pages,
    }


@router.post("/crossroads/donate-item")
def api_donate_item(
    req: DonateItemRequest,
    x_game_token: str | None = Header(default=None),
) -> dict:
    """Donate an item from a player's cargo to the Crossroads.

    The donated item is removed from the player's inventory and made
    available for other players to claim.

    :param req: The donate-item request body with game_id, item_name,
        quantity, and optional message.
    :type req: DonateItemRequest
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with ``success`` flag and donation data,
        or an error.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found; 400 if the
        donation fails.
    """
    with _locked(req.game_id):
        _authorize_game(req.game_id, x_game_token)
        state = _check_game(req.game_id)
        result = donate_item(state, req.item_name, req.quantity, message=req.message)
        if not result.get("success"):
            raise HTTPException(status_code=400, detail=result.get("detail", "Donation failed"))
        _save_state(req.game_id)
    return result


@router.post("/crossroads/claim-item/{item_id}")
def api_claim_item(
    item_id: str,
    req: ClaimItemRequest,
    x_game_token: str | None = Header(default=None),
) -> dict:
    """Claim an item from the Crossroads for a player's game.

    The claimed item is added to the player's discoveries.

    :param item_id: The unique identifier of the item to claim.
    :type item_id: str
    :param req: The claim-item request body with game_id.
    :type req: ClaimItemRequest
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with ``success`` flag and a sanitized public view
        of the claimed item (raw donor/claimer game ids removed, opaque
        ``donor_id`` added).
    :rtype: dict
    :raises HTTPException: 404 if the game is not found; 400 if claim fails.
    """
    with _locked(req.game_id):
        _authorize_game(req.game_id, x_game_token)
        state = _check_game(req.game_id)
        result = claim_item(item_id, state)
        if not result.get("success"):
            raise HTTPException(status_code=400, detail=result.get("detail", "Claim failed"))
        result["item"] = _public_item_view(result["item"])
        _save_state(req.game_id)
    return result


# ---------------------------------------------------------------------------
# Crossroads Lore
# ---------------------------------------------------------------------------


@router.get("/crossroads/lore")
def api_crossroads_lore(
    game_id: str,
    page: int = 1,
    per_page: int = 25,
    x_game_token: str | None = Header(default=None),
) -> dict:
    """Retrieve all unclaimed lore donations available at the Crossroads.

    Lore fragments donated by players can be claimed to unlock their
    narrative text in the claiming player's game. Supports pagination
    via optional ``page`` and ``per_page`` query parameters.

    :param game_id: The unique identifier of the caller's game.
    :type game_id: str
    :param page: The page number to retrieve (1-indexed, default 1).
    :type page: int
    :param per_page: Number of lore donations per page (max 50, default 25).
    :type per_page: int
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with ``lore``, ``page``, ``per_page``,
        ``total_lore``, and ``total_pages``.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found.
    :raises HTTPException: 403 if token enforcement is enabled and the
        token is missing or invalid.
    """
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        if not _game_exists(game_id):
            raise HTTPException(status_code=404, detail="Game not found")
        page = max(1, page)
        per_page = max(1, min(per_page, 50))
        all_lore = get_available_lore_list()
        total = len(all_lore)
        start = (page - 1) * per_page
        lore = [_public_lore_view(l) for l in all_lore[start : start + per_page]]
        total_pages = math.ceil(total / per_page)
    return {
        "lore": lore,
        "page": page,
        "per_page": per_page,
        "total_lore": total,
        "total_pages": total_pages,
    }


@router.post("/crossroads/donate-lore")
def api_donate_lore(
    req: DonateLoreRequest,
    x_game_token: str | None = Header(default=None),
) -> dict:
    """Donate a discovered lore fragment to the Crossroads.

    The lore fragment must have been discovered by the player first.

    :param req: The donate-lore request body with game_id, fragment_id,
        and optional message.
    :type req: DonateLoreRequest
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with ``success`` flag and donation data,
        or an error.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found; 400 if the
        donation fails.
    """
    with _locked(req.game_id):
        _authorize_game(req.game_id, x_game_token)
        state = _check_game(req.game_id)
        result = donate_lore(state, req.fragment_id, message=req.message)
        if not result.get("success"):
            raise HTTPException(status_code=400, detail=result.get("detail", "Donation failed"))
        _save_state(req.game_id)
    return result


@router.post("/crossroads/claim-lore/{donation_id}")
def api_claim_lore(
    donation_id: str,
    req: ClaimLoreRequest,
    x_game_token: str | None = Header(default=None),
) -> dict:
    """Claim a lore fragment from the Crossroads for a player's game.

    The claimed lore is marked as discovered in the player's game state.

    :param donation_id: The unique identifier of the lore donation.
    :type donation_id: str
    :param req: The claim-lore request body with game_id.
    :type req: ClaimLoreRequest
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with ``success`` flag and a sanitized public view
        of the claimed lore (raw donor/claimer game ids removed, opaque
        ``donor_id`` added).
    :rtype: dict
    :raises HTTPException: 404 if the game is not found; 400 if claim fails.
    """
    with _locked(req.game_id):
        _authorize_game(req.game_id, x_game_token)
        state = _check_game(req.game_id)
        result = claim_lore(donation_id, state)
        if not result.get("success"):
            raise HTTPException(status_code=400, detail=result.get("detail", "Claim failed"))
        result["lore"] = _public_lore_view(result["lore"])
        _save_state(req.game_id)
    return result


# ---------------------------------------------------------------------------
# Crossroads Messages
# ---------------------------------------------------------------------------


@router.get("/crossroads/messages")
def api_crossroads_messages(
    game_id: str,
    page: int = 1,
    per_page: int = 10,
    x_game_token: str | None = Header(default=None),
) -> dict:
    """Retrieve recent messages posted at the Crossroads.

    Messages older than 7 days are automatically excluded. Supports
    pagination via optional ``page`` and ``per_page`` query parameters.

    :param game_id: The unique identifier of the caller's game.
    :type game_id: str
    :param page: The page number to retrieve (1-indexed, default 1).
    :type page: int
    :param per_page: Number of messages per page (max 50, default 10).
    :type per_page: int
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with ``messages`` list, ``page``, ``per_page``,
        ``total_messages``, and ``total_pages``.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found.
    :raises HTTPException: 404 if page exceeds total pages with active messages.
    :raises HTTPException: 403 if token enforcement is enabled and the
        token is missing or invalid.
    """
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        if not _game_exists(game_id):
            raise HTTPException(status_code=404, detail="Game not found")
        result = get_messages(page=page, per_page=per_page)
        if page > result["total_pages"] and result["total_messages"] > 0:
            raise HTTPException(status_code=404, detail="Page out of range")
        result["messages"] = [_public_message_view(m) for m in result["messages"]]
    return result


@router.post("/crossroads/post-message")
def api_post_message(
    req: PostMessageRequest,
    x_game_token: str | None = Header(default=None),
) -> dict:
    """Post a message visible to all players at the Crossroads.

    Messages expire automatically after 7 days.

    :param req: The post-message request body with game_id, text, and
        optional player_name.
    :type req: PostMessageRequest
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with the posted message data.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found.
    """
    with _locked(req.game_id):
        _authorize_game(req.game_id, x_game_token)
        state = _check_game(req.game_id)
        msg = post_message(state, req.text)
        if isinstance(msg, dict) and not msg.get("success"):
            raise HTTPException(status_code=400, detail=msg.get("detail", "Failed to post message"))
        _save_state(req.game_id)
    return {"message": msg["message"]}


# ---------------------------------------------------------------------------
# Ripple Events
# ---------------------------------------------------------------------------


@router.get("/game/{game_id}/ripples")
def api_ripples(
    game_id: str,
    x_game_token: str | None = Header(default=None),
) -> dict:
    """Retrieve pending discovery ripple events for a game.

    Ripples are generated when other players make discoveries in
    nearby systems (within 5 LY). Ripples expire after 7 days.

    The returned ripple entries are sanitized public views with raw
    game ids (source and acknowledged-by) removed.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with ``ripples`` list of pending ripple dicts.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found.
    :raises HTTPException: 403 if token enforcement is enabled and the
        token is missing or invalid.
    """
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _check_game(game_id)
    # Ripple data is read from the database, not from in-memory game state.
    # The game state is only used to determine the player's current system for filtering.
    ripples = get_pending_ripples(state)
    return {"ripples": [_public_ripple_view(r) for r in ripples]}


@router.post("/game/{game_id}/ripple/{ripple_id}/acknowledge")
def api_acknowledge_ripple(
    game_id: str,
    ripple_id: str,
    x_game_token: str | None = Header(default=None),
) -> dict:
    """Acknowledge a discovery ripple event.

    Once acknowledged, the ripple is removed from the player's
    pending ripples list.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param ripple_id: The unique identifier of the ripple event.
    :type ripple_id: str
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with ``success`` flag.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found;
        400 if the ripple cannot be acknowledged.
    """
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _check_game(game_id)
        result = acknowledge_ripple(ripple_id, state)
        if not result.get("success"):
            raise HTTPException(status_code=400, detail=result.get("detail", "Failed to acknowledge ripple"))

        _save_state(game_id)
    return {"success": True}
