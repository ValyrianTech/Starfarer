"""
Crossroads trading post for the 'Ghosts in the Void' system.

Provides functions for donating and claiming items and lore fragments,
and posting messages visible to all players at the Crossroads — the
shared gathering point for travellers across all game sessions.
"""

import math
import uuid
from datetime import UTC, datetime, timedelta

from backend.models.discovery import Discovery
from backend.models.game_state import GameState
from backend.multiplayer.database import (
    claim_item_partial as db_claim_item_partial,
)
from backend.multiplayer.database import (
    claim_lore as db_claim_lore,
)
from backend.multiplayer.database import (
    get_available_items,
    get_available_lore,
    get_lore_donation,
    get_recent_messages_paginated,
    save_crossroads_item,
    save_crossroads_lore,
    save_crossroads_message,
)
from backend.multiplayer.models import (
    CrossroadsItem,
    CrossroadsLore,
    CrossroadsMessage,
)

MAX_MESSAGE_LENGTH = 500


def donate_item(
    game_state: GameState,
    item_name: str,
    quantity: int,
    message: str | None = None,
) -> dict:
    """Donate an item from the player's cargo to the Crossroads.

    The item must exist in the player's discoveries. It is removed
    from the player's inventory and made available for other players
    to claim. Lore-linked discoveries (those with a ``lore_fragment_id``)
    are excluded from donation and should be exchanged via ``donate_lore``
    instead; attempting to donate one yields a distinct lore-linked error
    rather than the generic "not found" message.

    :param game_state: The current game state.
    :type game_state: GameState
    :param item_name: The name of the item to donate (must match a discovery).
    :type item_name: str
    :param quantity: The quantity to donate.
    :type quantity: int
    :param message: An optional message to attach to the donation.
    :type message: str or None
    :returns: A dictionary with ``success`` flag and the donated item data.
    :rtype: dict
    """
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
        return {"success": False, "detail": "Quantity must be a positive integer."}

    matching = [d for d in game_state.discoveries if d.name == item_name and d.lore_fragment_id is None]
    if not matching:
        unfiltered = [d for d in game_state.discoveries if d.name == item_name]
        if unfiltered:
            return {
                "success": False,
                "detail": f"'{item_name}' is a lore-linked discovery and cannot be donated as an item — donate the lore fragment via /api/crossroads/donate-lore instead.",
            }
        return {"success": False, "detail": f"No discovery named '{item_name}' in cargo."}

    actual_quantity = min(quantity, len(matching))
    indices_to_remove: list[int] = []
    for i, d in enumerate(game_state.discoveries):
        if d.name == item_name and d.lore_fragment_id is None and len(indices_to_remove) < actual_quantity:
            indices_to_remove.append(i)
    item_value = sum(game_state.discoveries[i].value for i in indices_to_remove)
    for i in sorted(indices_to_remove, reverse=True):
        game_state.discoveries.pop(i)

    game_state.sync_cargo()

    item = CrossroadsItem(
        id=str(uuid.uuid4()),
        donor_game_id=game_state.id,
        donor_name=game_state.ship.name,
        item_name=item_name,
        quantity=actual_quantity,
        value=item_value,
        message=message,
        created_at=datetime.now(UTC).isoformat(),
    )
    save_crossroads_item(item)
    game_state.add_log(
        "multiplayer",
        f"Donated {actual_quantity}x {item_name} to the Crossroads.",
        category="multiplayer",
        title="Item Donated",
        cargo_change=-actual_quantity,
    )
    return {"success": True, "donation": item.to_dict()}


def claim_item(item_id: str, game_state: GameState) -> dict:
    """Claim an item that was donated by another player at the Crossroads.

    The claimed item is added to the player's discoveries as a new
    :class:`Discovery` record.

    Uses an atomic database claim operation to eliminate the TOCTOU
    race condition between checking availability and claiming.

    The claimed items are added to the player's discoveries. The total
    value handed out equals the prorated ``value`` returned by the atomic
    claim operation (see ``claim_item_partial``), distributed evenly across
    the ``claimed`` discoveries using integer math so no value is lost or
    created.

    :param item_id: The unique identifier of the item to claim.
    :type item_id: str
    :param game_state: The current game state.
    :type game_state: GameState
    :returns: A dictionary with ``success`` flag and item data or error detail.
    :rtype: dict
    """
    if not game_state.ship.current_system_id:
        return {"success": False, "detail": "Cannot claim item: ship has no current system."}

    free = max(0, game_state.ship.max_cargo - len(game_state.discoveries))
    if free == 0:
        return {"success": False, "detail": "Cannot claim item: cargo hold is full."}

    item_data = db_claim_item_partial(item_id, game_state.id, free)
    if not item_data:
        return {"success": False, "detail": "Item not found or already claimed."}

    claimed = item_data["quantity"]
    remaining = item_data["remaining_quantity"]
    item_name = item_data["item_name"]
    donor_name = item_data["donor_name"]

    total_claim_value = item_data.get("value", 0)
    n = claimed
    base = total_claim_value // n if n else 0
    remainder = total_claim_value - base * n

    for i in range(claimed):
        disc_value = base + (1 if i < remainder else 0)
        disc = Discovery(
            id=str(uuid.uuid4()),
            category="artifact",
            name=item_name,
            description=f"A gift from {donor_name} via the Crossroads.",
            value=disc_value,
            system_id=game_state.ship.current_system_id or "",
        )
        game_state.discoveries.append(disc)

    game_state.sync_cargo()

    if remaining > 0:
        message = f"Claimed {claimed} of {claimed + remaining}x {item_name} from the Crossroads (donated by {donor_name}) — cargo hold full; {remaining} left for others."
    else:
        message = f"Claimed {claimed}x {item_name} from the Crossroads (donated by {donor_name})."

    game_state.add_log(
        "multiplayer",
        message,
        category="multiplayer",
        title="Item Claimed",
        cargo_change=claimed,
    )
    item_data["stored"] = claimed
    return {"success": True, "item": item_data}


def get_available_items_list() -> list[dict]:
    """Retrieve all unclaimed items available at the Crossroads.

    :returns: A list of available item dictionaries.
    :rtype: list[dict]
    """
    items = get_available_items()
    return [i.to_dict() for i in items]


def donate_lore(
    game_state: GameState,
    fragment_id: str,
    message: str | None = None,
) -> dict:
    """Donate a discovered lore fragment to the Crossroads for other
    players to read.

    The player must have discovered the lore fragment before donating.
    Any lore-linked discoveries in the player's cargo whose
    ``lore_fragment_id`` matches the donated fragment are removed from
    cargo (they are the physical counterpart of the donated lore and
    would otherwise be stranded forever).

    :param game_state: The current game state.
    :type game_state: GameState
    :param fragment_id: The unique identifier of the lore fragment.
    :type fragment_id: str
    :param message: An optional message to attach to the donation.
    :type message: str or None
    :returns: A dictionary with ``success`` flag and lore donation data.
    :rtype: dict
    """
    fragment = None
    for lf in game_state.lore_fragments:
        if lf.id == fragment_id and lf.discovered and not lf.donated:
            fragment = lf
            break
    if not fragment:
        return {"success": False, "detail": f"Lore fragment '{fragment_id}' not found or not yet discovered."}

    lore = CrossroadsLore(
        id=str(uuid.uuid4()),
        donor_game_id=game_state.id,
        donor_name=game_state.ship.name,
        fragment_id=fragment_id,
        message=message,
        created_at=datetime.now(UTC).isoformat(),
    )
    save_crossroads_lore(lore)
    fragment.donated = True

    linked_discoveries = [d for d in game_state.discoveries if d.lore_fragment_id == fragment_id]
    removed_count = len(linked_discoveries)
    if removed_count:
        removed_ids = {d.id for d in linked_discoveries}
        game_state.discoveries = [d for d in game_state.discoveries if d.id not in removed_ids]
        game_state.sync_cargo()

    log_kwargs: dict = {"category": "multiplayer", "title": "Lore Donated"}
    if removed_count:
        log_kwargs["cargo_change"] = -removed_count
    game_state.add_log(
        "multiplayer",
        f"Donated lore fragment '{fragment.title}' to the Crossroads.",
        **log_kwargs,
    )
    return {"success": True, "donation": lore.to_dict()}


def claim_lore(donation_id: str, game_state: GameState) -> dict:
    """Claim a lore fragment donation from the Crossroads.

    The claimed lore fragment is marked as discovered in the player's
    game state, unlocking its narrative text.

    Uses an atomic database claim operation to eliminate the TOCTOU
    race condition between checking availability and claiming.

    :param donation_id: The unique identifier of the lore donation.
    :type donation_id: str
    :param game_state: The current game state.
    :type game_state: GameState
    :returns: A dictionary with ``success`` flag and lore data or error detail.
    :rtype: dict
    """
    # First, look up the donation to get the fragment_id without claiming
    lore_data = get_lore_donation(donation_id)
    if not lore_data:
        return {"success": False, "detail": "Lore donation not found or already claimed."}

    # Verify the fragment exists in the game state before claiming
    fragment_exists = any(lf.id == lore_data["fragment_id"] for lf in game_state.lore_fragments)
    if not fragment_exists:
        return {"success": False, "detail": "Cannot claim lore: lore fragment not present in game state."}

    # Now atomically claim it
    claimed_data = db_claim_lore(donation_id, game_state.id)
    if not claimed_data:
        return {"success": False, "detail": "Lore donation not found or already claimed."}

    for lf in game_state.lore_fragments:
        if lf.id == claimed_data["fragment_id"]:
            lf.discovered = True
            lf.donated = False
            lf.discovery_timestamp = datetime.now(UTC).isoformat()
            break

    game_state.add_log(
        "multiplayer",
        f"Claimed lore fragment '{claimed_data['fragment_id']}' from the Crossroads (donated by {claimed_data['donor_name']}).",
        category="multiplayer",
        title="Lore Claimed",
    )
    return {"success": True, "lore": claimed_data}


def get_available_lore_list() -> list[dict]:
    """Retrieve all unclaimed lore donations available at the Crossroads.

    :returns: A list of available lore donation dictionaries.
    :rtype: list[dict]
    """
    items = get_available_lore()
    return [item.to_dict() for item in items]


def post_message(game_state: GameState, text: str) -> dict:
    """Post a message visible to all players at the Crossroads.

    Messages expire automatically after 7 days.

    :param game_state: The current game state.
    :type game_state: GameState
    :param text: The text content of the message.
    :type text: str
    :returns: A dictionary representation of the posted message.
    :rtype: dict
    """
    if not text or not text.strip():
        return {"success": False, "detail": "Message text cannot be empty."}
    if len(text) > MAX_MESSAGE_LENGTH:
        return {"success": False, "detail": f"Message text exceeds {MAX_MESSAGE_LENGTH} characters."}
    msg = CrossroadsMessage(
        id=str(uuid.uuid4()),
        game_id=game_state.id,
        player_name=game_state.ship.name,
        text=text,
        created_at=datetime.now(UTC).isoformat(),
        expires_at=(datetime.now(UTC) + timedelta(days=7)).isoformat(),
    )
    save_crossroads_message(msg)
    game_state.add_log(
        "multiplayer",
        "Posted a message at the Crossroads.",
        category="multiplayer",
        title="Message Posted",
    )
    return {"success": True, "message": msg.to_dict()}


def get_messages(page: int = 1, per_page: int = 10) -> dict:
    """Retrieve recent Crossroads messages that have not yet expired.

    Supports pagination via ``page`` and ``per_page`` parameters.

    :param page: The page number to retrieve (1-indexed, minimum 1).
    :type page: int
    :param per_page: Number of messages per page (1-50, capped at 50).
    :type per_page: int
    :returns: A dictionary with ``messages`` list, ``page``, ``per_page``,
        ``total_messages``, and ``total_pages``.
    :rtype: dict
    """
    page_msgs, total, page, per_page = get_recent_messages_paginated(page=page, per_page=per_page)
    total_pages = math.ceil(total / per_page)
    return {
        "messages": [m.to_dict() for m in page_msgs],
        "page": page,
        "per_page": per_page,
        "total_messages": total,
        "total_pages": total_pages,
    }
