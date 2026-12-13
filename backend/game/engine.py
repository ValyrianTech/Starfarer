"""
Core game engine module for navigation and exploration.

Provides functions for hyperspace jumps, system scanning, surface
landing, surface exploration, and nearby system discovery.
"""

import logging
import random
import uuid
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, NamedTuple

from backend.config import (
    ATMOSPHERIC_SCAN_FUEL_COST,
    ATMOSPHERIC_SCAN_MAX,
    EXPLORATION_VALUE_MULTIPLIER_MAX,
    EXPLORATION_VALUE_MULTIPLIER_PER_BIOME,
    EXPLORATION_VALUE_MULTIPLIER_PER_SYSTEM,
    EXPLORE_FUEL_COST,
    FIRST_DISCOVERY_BONUS_MULTIPLIER,
    JUMP_FUEL_COST_PER_LY,
    MAX_EXPLORATION,
    MORALE_DECAY_PER_JUMP,
    MOTHERLODE_CHANCE,
    MOTHERLODE_VALUE_MULTIPLIER,
    SCAN_FUEL_COST,
    SUB_SURFACE_CREW_COST,
    SUB_SURFACE_FUEL_COST,
)
from backend.generation.lore import get_fragment_for_body
from backend.generation.universe import distance_between
from backend.models.discovery import Discovery
from backend.models.game_state import GameState
from backend.models.ship import Ship
from backend.models.system import Body, StarSystem
from backend.utils import deterministic_hash, seeded_random

logger = logging.getLogger(__name__)


def jump_distance_ly(dist: float) -> float:
    """Convert a raw galaxy distance (10 units per LY) to rounded light-years.

    This is the single source of truth for the jump distance model used by
    ``can_jump``, ``_cheapest_reachable``, ``get_nearby_systems`` and
    ``get_galaxy``: it rounds a raw ``distance_between`` result to one
    decimal place in light-years so the ``MAX_JUMP_DISTANCE`` reachability
    guarantee cannot silently diverge between call sites.

    :param dist: The raw galaxy-space distance between two systems.
    :type dist: float
    :returns: The distance in light-years, rounded to one decimal place.
    :rtype: float
    """
    return round(dist / 10.0, 1)


def format_distance_ly(value: float) -> str:
    """Format a light-year distance for display, trimming trailing .0."""
    return f"{value:g}"


def jump_fuel_cost(dist_ly: float) -> int:
    """Compute the fuel cost for a jump of ``dist_ly`` light-years.

    Applies the shared fuel model (``JUMP_FUEL_COST_PER_LY`` fuel per LY,
    with a minimum cost of 1) used by ``can_jump``, ``_cheapest_reachable``,
    ``get_nearby_systems`` and ``get_galaxy``.

    :param dist_ly: The jump distance in light-years.
    :type dist_ly: float
    :returns: The integer fuel cost for the jump (always at least 1).
    :rtype: int
    """
    return max(1, int(dist_ly * JUMP_FUEL_COST_PER_LY))


def can_jump(ship: Ship, target: StarSystem, current: StarSystem | None) -> tuple[bool, int, str]:
    """Check whether a jump to a target system is possible.

    Validates that the ship has sufficient fuel and jump range to
    reach the target system from the current system.

    :param ship: The player's ship.
    :type ship: Ship
    :param target: The target star system to jump to.
    :type target: StarSystem
    :param current: The ship's current star system.
    :type current: StarSystem
    :returns: A tuple of ``(can_jump, fuel_cost, message)`` where
        ``can_jump`` indicates whether the jump is allowed,
        ``fuel_cost`` is the estimated fuel required, and ``message``
        is an empty string on success or an error description.
    :rtype: tuple[bool, int, str]
    """
    if ship.current_system_id == target.id:
        return False, 0, "Already in this system."
    if not current:
        return False, 0, "No current system."
    dist = distance_between(current, target)
    dist_ly = jump_distance_ly(dist)
    fuel_cost = jump_fuel_cost(dist_ly)
    if fuel_cost > ship.fuel:
        return False, fuel_cost, f"Not enough fuel. Need {fuel_cost}, have {ship.fuel}."
    if dist_ly > ship.jump_range:
        return False, fuel_cost, (
            f"Distance {format_distance_ly(dist_ly)} LY exceeds jump range "
            f"{format_distance_ly(ship.jump_range)}."
        )
    return True, fuel_cost, ""


def _cheapest_reachable(state: GameState) -> tuple[StarSystem | None, int | None]:
    """Return the cheapest reachable system and its jump fuel cost.

    Computes the fuel cost to every other system in the galaxy using the
    same distance/fuel model as :func:`can_jump` and
    :func:`get_nearby_systems`, and returns the system with the minimum
    cost among those within the ship's jump range (independent of current
    fuel).

    :param state: The current game state.
    :type state: GameState
    :returns: A tuple of ``(system, fuel_cost)`` for the cheapest reachable
        jump, or ``(None, None)`` if there is no current system or no other
        system within jump range.
    :rtype: tuple[Optional[StarSystem], Optional[int]]
    """
    current = state.get_current_system()
    if current is None:
        return None, None
    cheapest_system: StarSystem | None = None
    cheapest: int | None = None
    for sys_id, sys_data in state.systems.items():
        if sys_id == state.ship.current_system_id:
            continue
        dist = distance_between(current, sys_data)
        dist_ly = jump_distance_ly(dist)
        if dist_ly > state.ship.jump_range:
            continue
        fuel_cost = jump_fuel_cost(dist_ly)
        if cheapest is None or fuel_cost < cheapest:
            cheapest = fuel_cost
            cheapest_system = sys_data
    return cheapest_system, cheapest


def cheapest_reachable_fuel_cost(state: GameState) -> int | None:
    """Return the minimum fuel cost to jump to any reachable system.

    Computes the fuel cost to every other system in the galaxy using the
    same distance/fuel model as :func:`can_jump` and
    :func:`get_nearby_systems`, and returns the minimum cost among those
    within the ship's jump range (independent of current fuel).

    :param state: The current game state.
    :type state: GameState
    :returns: The cheapest reachable jump cost, or ``None`` if there is no
        current system or no other system within jump range.
    :rtype: Optional[int]
    """
    _, cheapest = _cheapest_reachable(state)
    return cheapest


def cheapest_reachable_system(state: GameState) -> StarSystem | None:
    """Return the system reached by the cheapest in-range jump.

    Computes the same distance/fuel model as
    :func:`cheapest_reachable_fuel_cost` and returns the :class:`StarSystem`
    whose jump fuel cost equals that minimum (among systems within the ship's
    jump range, independent of current fuel), or ``None`` if there is no
    current system or no other system within jump range.

    :param state: The current game state.
    :type state: GameState
    :returns: The :class:`StarSystem` reached by the cheapest jump, or
        ``None`` when none is reachable.
    :rtype: Optional[StarSystem]
    """
    cheapest_system, _ = _cheapest_reachable(state)
    return cheapest_system


def is_effectively_stranded(state: GameState) -> bool:
    """Whether the ship cannot afford any jump from its current position.

    A ship is effectively stranded when it has zero fuel, when there is no
    system within jump range, or when it cannot afford the cheapest jump.

    :param state: The current game state.
    :type state: GameState
    :returns: ``True`` if the ship is effectively stranded.
    :rtype: bool
    """
    if state.ship.fuel == 0:
        return True
    cheapest = cheapest_reachable_fuel_cost(state)
    if cheapest is None:
        return True
    return state.ship.fuel < cheapest


def perform_jump(state: GameState, target_system: StarSystem, fuel_cost: int) -> str:
    """Execute a hyperspace jump to the target star system.

    Deducts fuel, applies morale decay (modified by life support
    upgrades), updates the ship's location, marks the target system
    as visited, and logs the jump.

    :param state: The current game state.
    :type state: GameState
    :param target_system: The destination star system.
    :type target_system: StarSystem
    :param fuel_cost: The amount of fuel to deduct.
    :type fuel_cost: int
    :returns: A status message describing the jump result.
    :rtype: str
    """
    current = state.get_current_system() or state.systems.get(state.ship.current_system_id)
    state.ship.fuel -= fuel_cost

    life_support_level = state.ship.morale_decay_reduction
    morale_decay = max(1, MORALE_DECAY_PER_JUMP - life_support_level)
    state.ship.morale = max(0, state.ship.morale - morale_decay)
    state.ship.current_system_id = target_system.id
    state.ship.current_body_id = None
    target_system.visited = True
    state.systems_visited = sum(1 for s in state.systems.values() if s.visited)

    if current:
        dist = distance_between(current, target_system)
        state.add_log("navigation", f"Jumped from {current.name} to {target_system.name} ({round(dist/10, 1)} LY). Fuel cost: {fuel_cost}.", category="jump", title="Hyperspace Jump", system=target_system.name, fuel_change=-fuel_cost)
    else:
        state.add_log("navigation", f"Arrived at {target_system.name}.", category="jump", title="System Arrival", system=target_system.name)

    if target_system.phenomenon != "none":
        state.add_log("discovery", f"Detected phenomenon: {target_system.phenomenon_desc}", category="discovery", title="Phenomenon Detected", system=target_system.name)

    state.update_stranded_state()

    state.jumps_since_rep_decay += 1
    if state.jumps_since_rep_decay >= 10:
        state.jumps_since_rep_decay = 0
        # Short-circuit: skip decay if no faction has non-zero reputation
        if any(rel.reputation != 0 for rel in state.faction_relations.values()):
            for faction_id in list(state.faction_relations.keys()):
                rep = state.faction_relations[faction_id].reputation
                if rep > 0:
                    state.modify_faction_reputation(faction_id, -1)
                elif rep < 0:
                    state.modify_faction_reputation(faction_id, 1)

    return f"Jumped to {target_system.name}."


#: Discovery value range per discovery, from ``_generate_discovery``.
DISCOVERY_VALUE_MIN = 10
DISCOVERY_VALUE_MAX = 200

#: Discovery categories available per biome, used for scanner L5 resource mapping.
BIOME_DISCOVERY_CATEGORIES = {
    "jungle": ["artifact", "lifeform", "ruin", "biological_specimen"],
    "ocean": ["artifact", "ruin", "lifeform", "biological_specimen", "atmospheric_phenomena"],
    "desert": ["artifact", "ruin", "mineral", "geological_formation"],
    "tundra": ["artifact", "mineral", "lifeform", "geological_formation"],
    "volcanic": ["mineral", "artifact", "lifeform", "geological_formation", "atmospheric_phenomena"],
    "crystal": ["mineral", "artifact", "lifeform", "biological_specimen"],
    "barren": ["mineral"],
    "gas_giant": ["lifeform", "signal", "atmospheric_phenomena"],
}

#: Default categories when a biome is unknown or unmapped.
DEFAULT_DISCOVERY_CATEGORIES = ["mineral", "artifact", "lifeform", "signal", "ruin"]

#: All discovery categories.
ALL_DISCOVERY_CATEGORIES = ["mineral", "artifact", "lifeform", "signal", "ruin", "atmospheric_phenomena", "geological_formation", "biological_specimen"]

_RESOURCE_LABELS = {
    "mineral": "Minerals",
    "artifact": "Artifacts",
    "lifeform": "Lifeforms",
    "signal": "Signals",
    "ruin": "Ruins",
    "atmospheric_phenomena": "Atmospheric Phenomena",
    "geological_formation": "Geological Formations",
    "biological_specimen": "Biological Specimens",
}


def _categories_for_biome(biome: str | None) -> list[str]:
    """Return the discovery categories available for a given biome."""
    return BIOME_DISCOVERY_CATEGORIES.get(biome or "", DEFAULT_DISCOVERY_CATEGORIES)


def _add_discoveries(state: GameState, discs: list[Discovery]) -> list[Discovery]:
    """Append discoveries up to ``max_cargo``; return those actually added.

    Enforces the ship's cargo capacity at the point of addition so that
    ``len(state.discoveries)`` never exceeds ``state.ship.max_cargo``.
    Discoveries beyond the available capacity are silently dropped.

    :param state: The current game state.
    :type state: GameState
    :param discs: The candidate discoveries to append, in order.
    :type discs: list[Discovery]
    :returns: The subset of ``discs`` that was actually stored.
    :rtype: list[Discovery]
    """
    free = max(0, state.ship.max_cargo - len(state.discoveries))
    accepted = discs[:free]
    state.discoveries.extend(accepted)
    state.sync_cargo()
    return accepted


def _body_has_anomaly(state: GameState, system: StarSystem, body: Body) -> bool:
    """Determine whether a body contains a rare/unique anomaly (scanner L4)."""
    lore_frag = get_fragment_for_body(system.id, body.id, state.lore_fragments)
    if lore_frag is not None:
        return True
    return body.poi_count >= 3


def settle_body_exploration(body: Body) -> None:
    """Zero out stranded POIs once a body's exploration budget is exhausted.

    This is the finalisation step that keeps the exploration budget
    (``MAX_EXPLORATION``) as the single source of truth: once
    ``exploration_count`` reaches ``MAX_EXPLORATION`` the body can never be
    explored again, so any remaining ``poi_count`` is zeroed to guarantee the
    invariant ``explorable == (poi_count > 0 and exploration_count <
    MAX_EXPLORATION)`` and, for any body with ``explorable == False``,
    ``poi_count == 0``.

    Idempotent and safe to call on any :class:`Body`; it only mutates
    ``poi_count`` when the budget is exhausted and POIs remain.
    """
    if body.exploration_count >= MAX_EXPLORATION and body.poi_count > 0:
        body.poi_count = 0


def get_scanner_tier_data(state: GameState, system: StarSystem) -> dict:
    """Build scanner-tier-gated structured data for a scanned system.

    Returns tier-specific information based on the ship's effective
    scanner level:

    - L3 (``value_estimation``): estimated discovery value ranges per body.
    - L4 (``anomaly_detection``): bodies detected to contain anomalies.
    - L5 (``resource_mapping``): discovery categories available per body.

    :param state: The current game state.
    :type state: GameState
    :param system: The star system to build tier data for.
    :type system: StarSystem
    :returns: A dict with ``value_estimation``, ``anomaly_detection``,
        and ``resource_mapping`` keys.
    :rtype: dict
    """
    scanner = state.ship.scanner
    value_estimation: list[dict] = []
    anomaly_detection: list[str] = []
    resource_mapping: list[dict] = []

    if scanner >= 3:
        for body in system.bodies:
            value_estimation.append({
                "name": body.name,
                "biome": body.biome,
                "poi_count": body.poi_count,
                "value_range_min": DISCOVERY_VALUE_MIN,
                "value_range_max": DISCOVERY_VALUE_MAX,
            })

    if scanner >= 4:
        for body in system.bodies:
            if scanner >= 5 and body.poi_count == 0:
                continue  # L5 block handles this case
            if _body_has_anomaly(state, system, body):
                anomaly_detection.append(body.name)

    if scanner >= 5:
        for body in system.bodies:
            resource_mapping.append({
                "name": body.name,
                "categories": _categories_for_biome(body.biome),
            })

    return {
        "value_estimation": value_estimation,
        "anomaly_detection": anomaly_detection,
        "resource_mapping": resource_mapping,
    }


def perform_scan(state: GameState) -> str:
    """Scan the current star system for orbital bodies.

    Deducts scan fuel cost, marks the current system as scanned,
    and logs the number of bodies detected. Higher scanner tiers
    append additional tier-specific information to the result:

    - L3: estimated discovery value ranges per body.
    - L4: anomaly detection for bodies with rare/unique POIs.
    - L5: resource mapping of discovery categories per body.

    :param state: The current game state.
    :type state: GameState
    :returns: A status message describing the scan result.
    :rtype: str
    """
    ship = state.ship
    if ship.fuel < SCAN_FUEL_COST:
        return "Not enough fuel to scan."
    system = state.get_current_system()
    if not system:
        return "No current system to scan."
    ship.fuel -= SCAN_FUEL_COST
    system.scanned = True
    state.add_log("exploration", f"Scanned {system.name}. {len(system.bodies)} orbital bodies detected.", category="scan", title="System Scan", system=system.name, fuel_change=-SCAN_FUEL_COST)

    lines = [f"Scan complete. {len(system.bodies)} bodies found."]
    scanner = ship.scanner

    if scanner >= 3:
        for body in system.bodies:
            lines.append(
                f"{body.name} ({body.biome or 'unknown'}): {body.poi_count} POIs — "
                f"estimated value range: {DISCOVERY_VALUE_MIN}-{DISCOVERY_VALUE_MAX}cr per discovery"
            )

    if scanner >= 4:
        for body in system.bodies:
            if scanner >= 5 and body.poi_count == 0:
                continue  # L5 block handles this case
            if _body_has_anomaly(state, system, body):
                lines.append(
                    f"{body.name} ({body.biome or 'unknown'}): {body.poi_count} POIs — "
                    f"ANOMALY DETECTED: possible lore fragment or unique artifact"
                )

    if scanner >= 5:
        for body in system.bodies:
            if body.poi_count == 0:
                if _body_has_anomaly(state, system, body):
                    lines.append(
                        f"{body.name} ({body.biome or 'unknown'}): "
                        f"No surface POIs remain, but anomaly signatures detected"
                    )
                else:
                    lines.append(
                        f"{body.name} ({body.biome or 'unknown'}): "
                        f"No remaining POIs of interest — fully looted"
                    )
                continue
            categories = _categories_for_biome(body.biome)
            available = ", ".join(_RESOURCE_LABELS[c] for c in categories)
            if "mineral" in categories:
                lines.append(f"{body.name} ({body.biome or 'unknown'}): {available}")
            else:
                lines.append(
                    f"{body.name} ({body.biome or 'unknown'}): {available} — no mineral deposits detected"
                )

    return "\n".join(lines)


def get_nearby_systems(state: GameState, from_system_id: str | None = None) -> list[dict]:
    """Find all systems within jump range of the current system.

    Calculates distance and fuel cost to every other system in the
    galaxy and returns those within the ship's jump range, sorted
    by distance.

    When ``from_system_id`` names a system in the state, distances are
    measured from that system instead of the ship's current system.

    :param state: The current game state.
    :type state: GameState
    :param from_system_id: Optional system ID to use as the origin for
        distance measurement; defaults to the ship's current system.
    :type from_system_id: str | None
    :returns: A list of dictionaries with system info including
        id, name, distance_ly, fuel_cost, star_type, star_color,
        phenomenon, visited, scanned, and reachable flags.
    :rtype: list[dict]
    """
    ship = state.ship
    if from_system_id is not None and from_system_id in state.systems:
        origin: StarSystem | None = state.systems[from_system_id]
    else:
        origin = state.get_current_system()
    if not origin:
        return []
    origin_id = origin.id
    nearby: list[dict[str, Any]] = []
    for sys_id, sys_data in state.systems.items():
        if sys_id == origin_id:
            continue
        dist = distance_between(origin, sys_data)
        dist_ly = jump_distance_ly(dist)
        fuel_cost = jump_fuel_cost(dist_ly)
        reachable = dist_ly <= ship.jump_range and fuel_cost <= ship.fuel
        nearby.append({
            "id": sys_data.id,
            "name": sys_data.name,
            "distance_ly": dist_ly,
            "fuel_cost": fuel_cost,
            "star_type": sys_data.star_type,
            "star_color": sys_data.star_color,
            "phenomenon": sys_data.phenomenon,
            "visited": sys_data.visited,
            "scanned": sys_data.scanned,
            "reachable": reachable,
        })
    nearby.sort(key=lambda s: s["distance_ly"])
    return nearby


def compute_multihop_reachability(state: GameState, from_system_id: str | None = None) -> dict:
    """Compute multi-hop reachability of unvisited systems from an origin.

    Builds an unweighted jump graph over all systems in ``state.systems``
    where an edge connects two distinct systems when their rounded
    light-year distance is within the ship's jump range (fuel is ignored —
    a multi-hop route may refuel along the way), then performs a breadth-
    first search from the origin system. Returns the nearest unvisited
    system by hop count, its id, and the total count of unvisited systems
    in the reachable component.

    :param state: The current game state.
    :type state: GameState
    :param from_system_id: Optional system ID to use as the origin; defaults
        to the ship's current system (falling back to the current system when
        the given id is unknown).
    :type from_system_id: str | None
    :returns: A dict with ``nearest_unvisited_hops``,
        ``nearest_unvisited_system_id``, and ``reachable_unvisited_count``.
    :rtype: dict
    """
    ship = state.ship
    if from_system_id is not None and from_system_id in state.systems:
        origin: StarSystem | None = state.systems[from_system_id]
    else:
        origin = state.get_current_system()
    if origin is None:
        return {
            "nearest_unvisited_hops": None,
            "nearest_unvisited_system_id": None,
            "reachable_unvisited_count": 0,
        }

    distances: dict[str, int] = {origin.id: 0}
    queue: deque[str] = deque([origin.id])
    while queue:
        current_id = queue.popleft()
        current_sys = state.systems[current_id]
        for other_id, other_sys in state.systems.items():
            if other_id == current_id:
                continue
            if other_id in distances:
                continue
            dist_ly = jump_distance_ly(distance_between(current_sys, other_sys))
            if dist_ly <= ship.jump_range:
                distances[other_id] = distances[current_id] + 1
                queue.append(other_id)

    nearest_unvisited_hops: int | None = None
    nearest_unvisited_system_id: str | None = None
    reachable_unvisited_count = 0
    for sys_id, hop in distances.items():
        if sys_id == origin.id:
            continue
        if state.systems[sys_id].visited:
            continue
        reachable_unvisited_count += 1
        if nearest_unvisited_hops is None or hop < nearest_unvisited_hops:
            nearest_unvisited_hops = hop
            nearest_unvisited_system_id = sys_id

    return {
        "nearest_unvisited_hops": nearest_unvisited_hops,
        "nearest_unvisited_system_id": nearest_unvisited_system_id,
        "reachable_unvisited_count": reachable_unvisited_count,
    }


def land_on_body(state: GameState, body_id: str) -> tuple[bool, str]:
    """Land the ship on a specified celestial body.

    Searches the current system's bodies for the given body ID,
    updates the ship's location, marks the body as explored, and
    logs the landing.

    :param state: The current game state.
    :type state: GameState
    :param body_id: The unique identifier of the body to land on.
    :type body_id: str
    :returns: A tuple of ``(success, message)``.
    :rtype: tuple[bool, str]
    """
    system = state.get_current_system()
    if not system:
        return False, "No current system."
    target = None
    for body in system.bodies:
        if body.id == body_id:
            target = body
            break
    if not target:
        return False, f"Body {body_id} not found in this system."
    state.ship.current_body_id = body_id
    target.explored = True
    if target.biome:
        state.record_biome_visit(target.biome)
    state.add_log("exploration", f"Landed on {target.name}, a {target.biome or 'unknown'} {target.body_type}.", category="exploration", title="Surface Landing", system=system.name, body=target.name)
    return True, f"Landed on {target.name}."



def exploration_value_multiplier(state: GameState) -> float:
    """Compute the discovery value multiplier from persisted exploration state.

    Exploration is the core activity, so the credit value of every discovery
    scales deterministically with how much of the galaxy the player has already
    seen:

    * each system visited beyond the first adds
      ``EXPLORATION_VALUE_MULTIPLIER_PER_SYSTEM`` (5%);
    * each unique biome visited adds ``EXPLORATION_VALUE_MULTIPLIER_PER_BIOME``
      (2%).

    The result is computed only from persisted fields (``systems_visited`` and
    ``biomes_visited``), so the same save always yields the same multiplier. It
    is clamped to the range ``[1.0, EXPLORATION_VALUE_MULTIPLIER_MAX]``. A
    brand-new game (``systems_visited == 1`` and an empty ``biomes_visited``)
    therefore returns exactly ``1.0``.

    :param state: The current game state.
    :type state: GameState
    :returns: The discovery value multiplier.
    :rtype: float
    """
    systems_term = max(0, state.systems_visited - 1) * EXPLORATION_VALUE_MULTIPLIER_PER_SYSTEM
    biome_term = len(state.biomes_visited) * EXPLORATION_VALUE_MULTIPLIER_PER_BIOME
    return min(EXPLORATION_VALUE_MULTIPLIER_MAX, max(1.0, 1.0 + systems_term + biome_term))


def explore_surface(state: GameState) -> tuple[bool, str, list[Discovery]]:
    """Explore the surface of the currently landed-on body.

    Deducts explore fuel cost and generates a random number of
    discoveries based on the body's points of interest count.
    Discoveries are appended to the game state and returned.
    If a lore fragment is attached to the current body, it is
    linked to one of the generated discoveries.

    :param state: The current game state.
    :type state: GameState
    :returns: A tuple of ``(success, message, discoveries)`` where
        ``success`` indicates whether the exploration was possible,
        ``message`` is a human-readable status or error description,
        and ``discoveries`` is the list of newly generated
        :class:`Discovery` objects (empty on failure).
    :rtype: tuple[bool, str, list[Discovery]]
    """
    system = state.get_current_system()
    if not system:
        return False, "No current system.", []
    ship = state.ship
    if ship.fuel < EXPLORE_FUEL_COST:
        return False, "Not enough fuel to explore.", []

    body = None
    for b in system.bodies:
        if b.id == ship.current_body_id:
            body = b
            break
    if not body:
        return False, "Not landed on any body.", []

    if body.poi_count == 0:
        return False, "No points of interest remain on this body.", []

    discoveries = []

    # Diminishing returns based on exploration count
    if body.exploration_count >= MAX_EXPLORATION:
        return False, "This body has been fully explored.", []

    pre_increment_count = body.exploration_count

    # Charge the exploration cost and count the attempt up front so a full
    # cargo hold cannot grant free, repeated exploration (mirrors perform_scan).
    ship.fuel -= EXPLORE_FUEL_COST
    body.exploration_count += 1

    value_multiplier = exploration_value_multiplier(state)
    # First discovery of the first body explored in a system is worth more.
    # ``system.visited`` is always True by the time we get here (the starting
    # system is marked visited at creation and every jump marks its target
    # visited on arrival), so we key the bonus off a signal that actually
    # occurs in the jump->land->explore flow: this is the first body explored
    # in the current system when no other body has been explored yet.
    other_bodies_explored = any(
        b.exploration_count > 0 for b in system.bodies if b.id != body.id
    )
    is_first_discovery = (pre_increment_count == 0) and (not other_bodies_explored)
    if is_first_discovery:
        value_multiplier = value_multiplier * FIRST_DISCOVERY_BONUS_MULTIPLIER

    # Include len(state.discoveries) and body.exploration_count in the seed so
    # repeated calls produce different results. The attempt counter advances
    # even when the cargo hold is full, so a full hold cannot trap the player
    # in a deterministically-repeating "found nothing" livelock.
    item_rng = random.Random(state.seed + len(state.discoveries) + deterministic_hash(body.id) + body.exploration_count)  # nosec B311 - game RNG, not crypto

    num_finds = min(body.poi_count, item_rng.randint(1, 3))
    if pre_increment_count == 1:
        num_finds = num_finds // 2
    elif pre_increment_count == 2:
        num_finds = num_finds // 4

    if num_finds == 0:
        state.add_log("exploration", f"Explored {body.name}. Found nothing of interest.", category="exploration", title="Surface Exploration", system=system.name, body=body.name, fuel_change=-EXPLORE_FUEL_COST)
        settle_body_exploration(body)
        return True, f"Explored {body.name}. Found nothing of interest.", []

    lore_frag = get_fragment_for_body(system.id, body.id, state.lore_fragments)

    for _ in range(num_finds):
        cat = item_rng.choice(["mineral", "artifact", "lifeform", "signal", "ruin"])
        disc = _generate_discovery(item_rng, cat, body, system, value_multiplier=value_multiplier)
        discoveries.append(disc)

    accepted = _add_discoveries(state, discoveries)

    if lore_frag is not None:
        if lore_frag.discovered:
            logger.debug(f"Lore fragment {lore_frag.id} ({lore_frag.title}) already discovered but found on body {body.id}.")
        elif accepted:
            # Only link and flag the fragment for a discovery that was actually
            # stored, so a dropped discovery cannot orphan the lore fragment.
            accepted[0].lore_fragment_id = lore_frag.id
            lore_frag.discovered = True
            lore_frag.discovery_timestamp = datetime.now(UTC).isoformat()
            state.add_log("lore", f"Discovered lore fragment: {lore_frag.title} ({lore_frag.id}).", category="discovery", title="Lore Fragment Discovered", system=system.name, body=body.name)

    state.add_log("exploration", f"Explored {body.name}. Found {len(accepted)} points of interest.", category="exploration", title="Surface Exploration", system=system.name, body=body.name, fuel_change=-EXPLORE_FUEL_COST)
    body.poi_count = max(0, body.poi_count - len(accepted))
    if body.biome:
        state.record_biome_visit(body.biome)

    settle_body_exploration(body)
    return True, f"Explored {body.name}. Found {len(accepted)} points of interest.", accepted


def perform_atmospheric_scan(state: GameState) -> tuple[bool, list[Discovery]]:
    """Perform an atmospheric scan of the current body.

    Only works on gas_giant, volcanic, and ocean biomes.
    Costs 1 fuel, no landing required. Yields 1-2 atmospheric_phenomena discoveries.
    Lower credit value (20-60cr) but very common.

    The fuel cost and scan attempt are charged even when the cargo hold is
    full (i.e. when nothing can be stored), so a full hold cannot be used to
    re-roll a scan for free.

    :param state: The current game state.
    :type state: GameState
    :returns: A tuple of ``(ok, discoveries)`` where ``ok`` is ``True`` when
        the scan was actually performed (fuel charged and scan count
        incremented up front) and ``False`` when the scan was not possible
        (no current system, not enough fuel, no eligible body, wrong biome,
        or the body is already fully scanned). ``discoveries`` is the list of
        newly stored :class:`Discovery` objects and may be empty when the
        cargo hold is full (or nothing was stored).
    :rtype: tuple[bool, list[Discovery]]
    """
    system = state.get_current_system()
    if not system:
        return False, []
    ship = state.ship
    if ship.fuel < ATMOSPHERIC_SCAN_FUEL_COST:
        return False, []

    body = None
    if ship.current_body_id:
        for b in system.bodies:
            if b.id == ship.current_body_id:
                body = b
                break
    if not body:
        for b in system.bodies:
            if b.biome in ("gas_giant", "volcanic", "ocean") and b.atmospheric_scan_count < ATMOSPHERIC_SCAN_MAX:
                body = b
                break
    if not body:
        return False, []

    if body.biome not in ("gas_giant", "volcanic", "ocean"):
        return False, []

    if body.atmospheric_scan_count >= ATMOSPHERIC_SCAN_MAX:
        state.add_log("exploration", f"Atmospheric scan not possible on {body.name} — this body has already been fully scanned ({body.atmospheric_scan_count}/{ATMOSPHERIC_SCAN_MAX} scans completed).", category="exploration", title="Atmospheric Scan Exhausted", system=system.name, body=body.name)
        return False, []

    # Charge the fuel cost and count the attempt up front so a full cargo
    # hold cannot grant free, repeated scans (mirrors perform_scan and
    # explore_surface).
    ship.fuel -= ATMOSPHERIC_SCAN_FUEL_COST
    body.atmospheric_scan_count += 1

    discoveries = []
    # Include len(state.discoveries) and body.atmospheric_scan_count in the seed
    # so repeated calls produce different results. The attempt counter advances
    # even when the cargo hold is full, so a full hold cannot trap the player in
    # a deterministically-repeating "found nothing" livelock.
    item_rng = random.Random(state.seed + len(state.discoveries) + deterministic_hash(body.id) + 999 + body.atmospheric_scan_count)  # nosec B311 - game RNG, not crypto
    num_finds = item_rng.randint(1, 2)
    value_multiplier = exploration_value_multiplier(state)

    for i in range(num_finds):
        disc = _generate_discovery(item_rng, "atmospheric_phenomena", body, system, value_multiplier=value_multiplier)
        discoveries.append(disc)

    discoveries = _add_discoveries(state, discoveries)

    if discoveries:
        state.add_log("exploration", f"Atmospheric scan of {body.name} complete. Found {len(discoveries)} atmospheric phenomena.", category="exploration", title="Atmospheric Scan", system=system.name, body=body.name, fuel_change=-ATMOSPHERIC_SCAN_FUEL_COST)
    else:
        state.add_log("exploration", f"Atmospheric scan of {body.name} complete. Found nothing of interest — cargo hold is full.", category="exploration", title="Atmospheric Scan", system=system.name, body=body.name, fuel_change=-ATMOSPHERIC_SCAN_FUEL_COST)

    return True, discoveries


#: Biomes that support sub-surface exploration via cave systems (yielding
#: ``geological_formation`` discoveries). Single source of truth shared by
#: :func:`sub_surface_blocker` and :func:`perform_sub_surface_exploration`.
SUB_SURFACE_CAVE_BIOMES: frozenset[str] = frozenset({"volcanic", "desert", "tundra"})

#: Biomes that support sub-surface exploration via ocean depths (yielding
#: ``biological_specimen`` discoveries). Single source of truth shared by
#: :func:`sub_surface_blocker` and :func:`perform_sub_surface_exploration`.
SUB_SURFACE_OCEAN_BIOMES: frozenset[str] = frozenset({"ocean"})

#: All biomes that support sub-surface exploration.
SUB_SURFACE_SUPPORTED_BIOMES: frozenset[str] = SUB_SURFACE_CAVE_BIOMES | SUB_SURFACE_OCEAN_BIOMES


def _sub_surface_discovery_category(biome: str | None) -> str | None:
    """Return the discovery category for a body's sub-surface exploration.

    Maps a body biome to the discovery category produced by sub-surface
    exploration: ``"geological_formation"`` for cave biomes and
    ``"biological_specimen"`` for ocean biomes. Returns ``None`` when the
    biome does not support sub-surface exploration.

    :param biome: The body's biome.
    :type biome: str | None
    :returns: The discovery category, or ``None`` for unsupported biomes.
    :rtype: str | None
    """
    if biome in SUB_SURFACE_CAVE_BIOMES:
        return "geological_formation"
    if biome in SUB_SURFACE_OCEAN_BIOMES:
        return "biological_specimen"
    return None


def sub_surface_blocker(state: GameState) -> str | None:
    """Return the reason sub-surface exploration is currently blocked, if any.

    Performs the same preflight checks as
    :func:`perform_sub_surface_exploration` WITHOUT mutating state, and
    returns a human-readable reason string for the FIRST blocker
    encountered, or ``None`` when sub-surface exploration would be allowed.

    The checks are performed in the same order as the exploration function:
    current system, fuel, crew, landed body, supported biome, and
    not-already-explored.

    :param state: The current game state.
    :type state: GameState
    :returns: A blocker reason string, or ``None`` if exploration is allowed.
    :rtype: str | None
    """
    system = state.get_current_system()
    if not system:
        return "no current system"
    ship = state.ship
    if ship.fuel < SUB_SURFACE_FUEL_COST:
        return f"requires {SUB_SURFACE_FUEL_COST} fuel (have {ship.fuel})"
    if ship.crew < SUB_SURFACE_CREW_COST:
        return f"requires {SUB_SURFACE_CREW_COST} crew (have {ship.crew})"

    body = None
    for b in system.bodies:
        if b.id == ship.current_body_id:
            body = b
            break
    if not body:
        return "must be landed on a body"

    if body.biome not in SUB_SURFACE_SUPPORTED_BIOMES:
        return "unsupported biome"

    if body.sub_surface_explored:
        return "this body has already been explored"

    return None


def perform_sub_surface_exploration(state: GameState) -> tuple[bool, list[Discovery]]:
    """Perform a sub-surface exploration of the current body.

    Only works on volcanic, desert, tundra (cave systems -> geological_formation)
    and ocean (ocean depths -> biological_specimen) biomes.
    Costs 3 fuel + 1 crew. Yields 1-2 unique discoveries.
    Cannot be repeated on the same body.

    The fuel and crew costs and the one-time ``sub_surface_explored`` flag
    are charged even when the cargo hold is full (i.e. when nothing can be
    stored), so a full hold cannot be used to re-roll an exploration for
    free.

    :param state: The current game state.
    :type state: GameState
    :returns: A tuple of ``(ok, discoveries)`` where ``ok`` is ``True`` when
        the exploration was actually performed (fuel and crew charged and the
        body's ``sub_surface_explored`` flag set up front) and ``False`` when
        the exploration was not possible (no current system, not enough fuel,
        not enough crew, no eligible body, unsupported biome, or the body has
        already been explored). ``discoveries`` is the list of newly stored
        :class:`Discovery` objects and may be empty when the cargo hold is
        full (or nothing was stored).
    :rtype: tuple[bool, list[Discovery]]
    """
    system = state.get_current_system()
    if not system:
        return False, []
    ship = state.ship
    if ship.fuel < SUB_SURFACE_FUEL_COST:
        return False, []
    if ship.crew < SUB_SURFACE_CREW_COST:
        return False, []

    body = None
    for b in system.bodies:
        if b.id == ship.current_body_id:
            body = b
            break
    if not body:
        return False, []

    # Determine which biomes support sub-surface exploration
    category = _sub_surface_discovery_category(body.biome)

    if category is None:
        return False, []

    if body.sub_surface_explored:
        return False, []

    # Charge the fuel and crew costs and mark the body explored up front so a
    # full cargo hold cannot grant free, repeated exploration (mirrors
    # perform_atmospheric_scan).
    ship.fuel -= SUB_SURFACE_FUEL_COST
    ship.crew -= SUB_SURFACE_CREW_COST
    body.sub_surface_explored = True

    discoveries = []
    # Sub-surface exploration is one-time-per-body: ``sub_surface_explored``
    # is set to True before this RNG is built, so the action can never be
    # retried on the same body and there is no full-hold livelock to guard
    # against. The fixed ``+ 777`` offset simply keeps this seed decorrelated
    # from the other exploration actions.
    item_rng = random.Random(state.seed + len(state.discoveries) + deterministic_hash(body.id) + 777)  # nosec B311 - game RNG, not crypto
    num_finds = item_rng.randint(1, 2)
    value_multiplier = exploration_value_multiplier(state)

    for i in range(num_finds):
        disc = _generate_discovery(item_rng, category, body, system, value_multiplier=value_multiplier)
        discoveries.append(disc)

    discoveries = _add_discoveries(state, discoveries)

    if discoveries:
        biome_label = "cave systems" if body.biome in SUB_SURFACE_CAVE_BIOMES else "ocean depths"
        state.add_log("exploration", f"Sub-surface exploration of {body.name} complete. Explored {biome_label} and found {len(discoveries)} discoveries.", category="exploration", title="Sub-Surface Exploration", system=system.name, body=body.name, fuel_change=-SUB_SURFACE_FUEL_COST)
    else:
        state.add_log("exploration", f"Sub-surface exploration of {body.name} complete. Found nothing of interest — cargo hold is full.", category="exploration", title="Sub-Surface Exploration", system=system.name, body=body.name, fuel_change=-SUB_SURFACE_FUEL_COST)

    return True, discoveries


def _generate_discovery(rng: random.Random, category: str, body: Body, system: StarSystem, value_multiplier: float = 1.0) -> Discovery:
    """Generate a single discovery for a surface exploration.

    Creates a randomised discovery (mineral, artifact, lifeform,
    signal, or ruin) with a name, description, and credit value
    tied to the current system and body.

    :param rng: The seeded random number generator for discovery
        details.
    :type rng: random.Random
    :param category: The category of discovery (``"mineral"``,
        ``"artifact"``, ``"lifeform"``, ``"signal"``, or
        ``"ruin"``).
    :type category: str
    :param body: The celestial body being explored.
    :type body: Body
    :param system: The star system containing the body.
    :type system: StarSystem
    :param value_multiplier: Optional multiplier applied to the final
        credit value (after any motherlode bonus). Defaults to ``1.0``,
        which leaves the computed value unchanged.
    :type value_multiplier: float
    :returns: A newly generated :class:`Discovery`.
    :rtype: Discovery
    """
    names = {
        "mineral": ["Plasmic Crystal", "Void Ore", "Stellar Fragment", "Obsidian Shard", "Nebula Dust"],
        "artifact": ["Ancient Relic", "Alien Device", "Glyph Tablet", "Memory Core", "Void Key"],
        "lifeform": ["Glowvine", "Crystal Mite", "Void Spore", "Plasma Jelly", "Singing Stone"],
        "signal": ["Distress Beacon", "Encrypted Transmission", "Nav Echo", "Subspace Ripple", "Ghost Signal"],
        "ruin": ["Weathered Pillar", "Sunken Chamber", "Broken Obelisk", "Overgrown Temple", "Fallen Tower"],
        "atmospheric_phenomena": ["Storm Cell", "Gas Vent", "Aurora Display", "Cloud Vortex", "Plasma Sheath"],
        "geological_formation": ["Crystal Cave", "Lava Tube", "Ice Geyser", "Impact Crater", "Obsidian Arch"],
        "biological_specimen": ["Glowfrond", "Crystal Mite Swarm", "Void Blossom", "Plasma Eel", "Singing Lichen"],
    }
    descs = {
        "mineral": [
            "Rare mineral deposits glitter in the light.",
            "Crystalline structures pulse with latent energy.",
            "Valuable ore veins run deep into the crust.",
        ],
        "artifact": [
            "An object of unknown origin, clearly not natural.",
            "Strange markings cover its perfectly smooth surface.",
            "It hums faintly with an ancient power source.",
        ],
        "lifeform": [
            "A species unlike any in the database.",
            "Bioluminescent organisms thrive in this environment.",
            "Strange flora adapted to extreme conditions.",
        ],
        "signal": [
            "A repeating pattern suggests intelligent origin.",
            "The signal fades in and out, barely detectable.",
            "Coordinates are encoded within the transmission.",
        ],
        "ruin": [
            "Ancient architecture, weathered by millennia.",
            "Crumbling walls hint at a once-great civilization.",
            "Strange symbols cover every surface.",
        ],
        "atmospheric_phenomena": [
            "A swirling atmospheric disturbance visible from orbit.",
            "Pressurized gas vents release plumes of exotic particles.",
            "Bioluminescent auroras dance across the upper atmosphere.",
            "A massive vortex of charged plasma churns endlessly.",
            "A sheath of superheated plasma envelops the upper atmosphere.",
        ],
        "geological_formation": [
            "A vast cavern lined with rare crystalline formations.",
            "An empty lava tube containing unique mineral deposits.",
            "Pressurized water erupts through cracks in the ice sheet.",
            "A massive impact crater with exposed strata.",
            "A natural arch of volcanic glass spans a canyon.",
        ],
        "biological_specimen": [
            "A bioluminescent plant that pulses with soft light.",
            "A swarm of tiny crystalline organisms scuttling across the surface.",
            "A rare flower that blooms only in vacuum-exposed environments.",
            "An eel-like creature that swims through plasma currents.",
            "A lichen that emits a harmonic resonance when touched.",
        ],
    }
    d_id = uuid.uuid4().hex[:12]
    name = rng.choice(names[category])
    desc = rng.choice(descs[category])
    # Value ranges by category
    if category == "atmospheric_phenomena":
        value = rng.randint(20, 60)
    elif category == "geological_formation":
        value = rng.randint(50, 120)
    elif category == "biological_specimen":
        value = rng.randint(80, 200)
    else:
        value = rng.randint(10, 200)
    # Motherlode chance on high-POI bodies
    is_motherlode = body.initial_poi_count >= 4 and rng.random() < MOTHERLODE_CHANCE
    if is_motherlode:
        multiplier = rng.randint(MOTHERLODE_VALUE_MULTIPLIER[0], MOTHERLODE_VALUE_MULTIPLIER[1])
        value = value * multiplier
    # Apply the exploration value multiplier (default 1.0 leaves value unchanged).
    value = max(1, round(value * value_multiplier))
    if is_motherlode:
        # Format the name with the FINAL value so the displayed number matches
        # the actual stored value (the multiplier is applied above).
        name = f"*** MOTHERLODE: {name} ({value}cr) ***"
    return Discovery(
        id=d_id, category=category, name=name, description=desc,
        value=value, system_id=system.id, body_id=body.id,
    )


CRAFT_CONVERSIONS = {
    "artifact": ("fuel", 5),
    "mineral": ("repair", 10),
    "lifeform": ("morale", 15),
    "signal": ("credits", 50),
}


class _SubEntry(NamedTuple):
    """Entry in a distress sub-outcome table."""
    weight: float
    strategy: Callable[..., dict]


class _BucketEntry(NamedTuple):
    """Entry in the distress bucket table."""
    threshold: float
    precondition: Callable[[GameState], bool]
    strategy: Callable[..., dict] | None
    sub_table: list[_SubEntry] | None


def _distress_pilots_guild(state: GameState, rng: Any, turns: int) -> dict:
    """Pilots Guild rescue outcome: deliver 20 fuel for 100 credits.

    The 100-credit charge is clamped to the player's available credits, so a
    player with fewer than 100 credits pays only what they can afford.
    """
    ship = state.ship
    system = state.get_current_system()
    if system is None:
        return {"error": "Cannot execute Pilots Guild rescue: no current system."}
    paid = min(ship.credits, 100)
    ship.credits -= paid
    ship.fuel = min(ship.max_fuel, ship.fuel + 20)
    state.modify_faction_reputation("free_pilots", 5)
    paid_note = "" if paid == 100 else " (balance exhausted)"
    state.add_log("emergency", f"Pilots Guild answered your distress call in {system.name}. They delivered 20 fuel for {paid} credits{paid_note}.", category="crisis", title="Pilots Guild Rescue", system=system.name, credits_change=-paid, fuel_change=20)
    return {
        "result": f"Pilots Guild rescue! 20 fuel delivered for {paid} credits{paid_note}. Arrived in {turns} turns.",
        "outcome": "pilots_guild",
        "effects": {"fuel": 20, "credits": -paid},
    }


def _distress_passerby_help(state: GameState, rng: Any, turns: int) -> dict:
    """Friendly passerby shares fuel."""
    ship = state.ship
    fuel_given = rng.randint(10, 25)
    ship.fuel = min(ship.max_fuel, ship.fuel + fuel_given)
    state.add_log("emergency", f"A friendly passerby answered your distress call and shared {fuel_given} fuel.", category="crisis", title="Friendly Passerby", fuel_change=fuel_given)
    return {
        "result": f"Friendly passerby shared {fuel_given} fuel! Arrived in {turns} turns.",
        "outcome": "passerby_help",
        "effects": {"fuel": fuel_given},
    }


def _distress_piracy(state: GameState, rng: Any, turns: int) -> dict:
    """Pirates steal credits."""
    ship = state.ship
    credits_stolen = min(ship.credits, rng.randint(20, 80))
    ship.credits = max(0, ship.credits - credits_stolen)
    state.add_log("emergency", f"Pirates responded to your distress call and stole {credits_stolen} credits!", category="crisis", title="Pirate Attack", credits_change=-credits_stolen)
    return {
        "result": f"Pirates answered your call and stole {credits_stolen} credits!",
        "outcome": "piracy",
        "effects": {"credits": -credits_stolen},
    }


def _distress_passerby_ignore(state: GameState, rng: Any, turns: int) -> dict:
    """Ship passes by without responding."""
    state.add_log("emergency", "A ship passed nearby but did not respond to your distress call.", category="crisis", title="Passerby Ignores")
    return {
        "result": "A ship passed nearby but did not respond.",
        "outcome": "passerby_ignore",
        "effects": {},
    }


def _distress_signal_friendly(state: GameState, rng: Any, turns: int) -> dict:
    """Friendly emergency responder delivers fuel."""
    ship = state.ship
    fuel_given = rng.randint(5, 15)
    ship.fuel = min(ship.max_fuel, ship.fuel + fuel_given)
    state.add_log("emergency", f"An emergency signal brought a friendly responder who delivered {fuel_given} fuel.", category="crisis", title="Friendly Responder", fuel_change=fuel_given)
    return {
        "result": f"Friendly emergency responder delivered {fuel_given} fuel! Arrived in {turns} turns.",
        "outcome": "signal_friendly",
        "effects": {"fuel": fuel_given},
    }


def _distress_signal_hostile(state: GameState, rng: Any, turns: int) -> dict:
    """Hostile ship attacks, causing hull damage."""
    ship = state.ship
    hull_damage = rng.randint(5, 15)
    ship.hull = max(0, ship.hull - hull_damage)
    state.add_log("emergency", f"A hostile ship intercepted your emergency signal and attacked, causing {hull_damage} hull damage.", category="crisis", title="Hostile Intercept", hull_change=-hull_damage)
    return {
        "result": f"Hostile ship intercepted your signal! Took {hull_damage} hull damage.",
        "outcome": "signal_hostile",
        "effects": {"hull": -hull_damage},
    }


def _has_station_precondition(state: GameState) -> bool:
    """Precondition: the current system has a trading station."""
    system = state.get_current_system()
    return system is not None and system.has_trading_station


def _always_true_precondition(state: GameState) -> bool:
    """Precondition that is always satisfied."""
    return True


#: Sub-outcome table for passerby branch.
_PASSERBY_TABLE: list[_SubEntry] = [
    _SubEntry(weight=0.5, strategy=_distress_passerby_help),
    _SubEntry(weight=0.3, strategy=_distress_piracy),
    _SubEntry(weight=0.2, strategy=_distress_passerby_ignore),
]

#: Sub-outcome table for signal branch.
_SIGNAL_TABLE: list[_SubEntry] = [
    _SubEntry(weight=0.5, strategy=_distress_signal_friendly),
    _SubEntry(weight=0.5, strategy=_distress_signal_hostile),
]

#: Top-level distress outcome bucket table.
_DISTRESS_TABLE: list[_BucketEntry] = [
    _BucketEntry(
        threshold=0.3,
        precondition=_has_station_precondition,
        strategy=_distress_pilots_guild,
        sub_table=None,
    ),
    _BucketEntry(
        threshold=0.7,
        precondition=_always_true_precondition,
        strategy=None,
        sub_table=_PASSERBY_TABLE,
    ),
    _BucketEntry(
        threshold=1.0,
        precondition=_always_true_precondition,
        strategy=None,
        sub_table=_SIGNAL_TABLE,
    ),
]


def _resolve_distress_outcome(state: GameState, rng: Any, rescue_roll: float, turns: int) -> dict:
    """Resolve the rescue outcome for the distress beacon without charging.

    Performs no credits/cooldown mutation on the ship; it only selects the
    outcome bucket and delegates to its strategy (which may mutate state as
    before). Returns the outcome dict, or an ``error`` dict when nothing
    matches.
    """
    for bucket in _DISTRESS_TABLE:
        if not bucket.precondition(state):
            continue
        if rescue_roll >= bucket.threshold:
            continue
        if bucket.strategy is not None:
            return bucket.strategy(state, rng, turns)
        if bucket.sub_table is not None:
            sub_roll = rng.random()
            cumulative = 0.0
            for entry in bucket.sub_table:
                cumulative += entry.weight
                if sub_roll < cumulative:
                    return entry.strategy(state, rng, turns)
        break

    return {"error": "No distress outcome matched."}


def activate_distress_beacon(state: GameState) -> dict:
    """Activate the distress beacon to call for help when in trouble.

    Activation is gated solely on the ship's condition: it is allowed when
    the ship is effectively stranded (fuel at 0 or unable to afford the
    cheapest reachable jump) OR when hull is critically low (below 20% of
    max). Any other ship is rejected regardless of cooldown. The
    ``distress_cooldown`` flag is never consulted as a gate — it is set to
    ``True`` on a successful activation and rolled back to ``False`` on an
    error, but it does not block activation in any case. The beacon is FREE
    (no credit cost). Has a 60% chance of attracting a rescue within 1-3
    turns.

    :param state: The current game state.
    :type state: GameState
    :returns: A dictionary with ``error`` on failure, or ``result``,
        ``outcome``, and ``effects`` on success.
    :rtype: dict
    """
    ship = state.ship
    system = state.get_current_system()

    if not system:
        return {"error": "No current system."}

    stranded = is_effectively_stranded(state)
    hull_threshold = int(ship.max_hull * 0.2)
    if not stranded and ship.hull >= hull_threshold:
        return {"error": "Distress beacon can only be activated when stranded (cannot afford any jump) or hull is critically low (below 20%)."}

    ship.distress_cooldown = True

    rng = seeded_random(state.seed, "distress", system.id, str(state._next_log_id))

    rescued = rng.random() < 0.6
    outcome: dict[str, Any]
    if not rescued:
        turns = rng.randint(2, 4)
        outcome = {
            "result": f"Distress beacon activated. No response yet — try again in {turns} turns.",
            "outcome": "no_response",
            "effects": {},
        }
    else:
        turns = rng.randint(1, 3)
        rescue_roll = rng.random()
        outcome = _resolve_distress_outcome(state, rng, rescue_roll, turns)

    if "error" in outcome:
        ship.distress_cooldown = False
        return outcome

    if outcome["outcome"] == "no_response":
        state.add_log("emergency", f"Distress beacon activated in {system.name}. No response yet — try again in {turns} turns.", category="crisis", title="Distress Beacon Activated", system=system.name)

    return outcome


def perform_salvage(state: GameState) -> dict:
    """Salvage the surrounding area for resources when stranded.

    Only available when the ship is effectively stranded (fuel at 0 or
    unable to afford the cheapest reachable jump) and landed on a body.
    Each body can be salvaged up to 3 times. Morale cost increases
    with each attempt.

    The ``salvage_nonce[body_id]`` counter advances on every attempt
    (including the full-hold rollback) precisely so a full cargo hold cannot
    trap the player in a deterministically-repeating spare-parts livelock.
    The attempts counter and morale are still refunded on the full-hold path
    (so a rejected attempt costs nothing), but the nonce is never refunded.

    :param state: The current game state.
    :type state: GameState
    :returns: A dictionary with ``error`` on failure, or ``result``,
        ``find``, and ``effects`` on success.
    :rtype: dict
    """
    ship = state.ship
    morale_before = ship.morale

    if not is_effectively_stranded(state):
        return {"error": "Salvage is only possible when stranded."}

    if not ship.current_body_id:
        return {"error": "Must be landed on a body to salvage."}

    system = state.get_current_system()
    if not system:
        return {"error": "No current system."}

    body_id = ship.current_body_id
    current_attempts = ship.salvage_attempts.get(body_id, 0)

    if current_attempts >= 3:
        return {"error": "This area has been fully salvaged (max 3 attempts)."}

    morale_cost = 1 + 2 * current_attempts
    ship.morale = max(0, ship.morale - morale_cost)
    ship.salvage_attempts[body_id] = current_attempts + 1

    nonce = ship.salvage_nonce.get(body_id, 0)
    ship.salvage_nonce[body_id] = nonce + 1

    body = None
    for b in system.bodies:
        if b.id == body_id:
            body = b
            break

    rng = seeded_random(state.seed, "salvage", body_id, str(current_attempts), str(nonce), str(state._next_log_id))
    roll = rng.random()

    if roll < 0.4:
        fuel_found = rng.randint(2, 8)
        ship.fuel = min(ship.max_fuel, ship.fuel + fuel_found)
        state.update_stranded_state()
        state.add_log("emergency", f"Salvaged a fuel cache on {body.name if body else body_id}: +{fuel_found} fuel.", category="crisis", title="Salvage: Fuel Cache", fuel_change=fuel_found)
        return {
            "result": f"Found a fuel cache! +{fuel_found} fuel.",
            "find": "fuel_cache",
            "effects": {"fuel": fuel_found},
        }
    elif roll < 0.7:
        repair_amount = rng.randint(5, 15)
        ship.hull = min(ship.max_hull, ship.hull + repair_amount)
        state.add_log("emergency", f"Salvaged repair materials on {body.name if body else body_id}: +{repair_amount} hull repaired.", category="crisis", title="Salvage: Repair Materials", hull_change=repair_amount)
        return {
            "result": f"Found repair materials! +{repair_amount} hull.",
            "find": "repair_materials",
            "effects": {"hull": repair_amount},
        }
    elif roll < 0.9:
        spare_value = rng.randint(10, 50)
        d_id = uuid.uuid4().hex[:12]
        disc = Discovery(
            id=d_id, category="artifact", name="Salvaged Spare Parts",
            description="Recovered spare parts from a wreckage in the area.",
            value=spare_value, system_id=system.id if system else "",
            body_id=body_id,
        )
        accepted = _add_discoveries(state, [disc])
        if not accepted:
            ship.morale = morale_before
            if current_attempts == 0:
                ship.salvage_attempts.pop(body_id, None)
            else:
                ship.salvage_attempts[body_id] = current_attempts
            return {
                "error": "Cargo hold is full — no room to store salvaged parts.",
            }
        state.add_log("emergency", f"Salvaged spare parts on {body.name if body else body_id} (value: {spare_value} credits).", category="crisis", title="Salvage: Spare Parts", cargo_change=1)
        return {
            "result": f"Found salvageable spare parts! Value: {spare_value} credits.",
            "find": "spare_parts",
            "effects": {"cargo": 1},
        }
    else:
        state.add_log("emergency", f"Salvage attempt on {body.name if body else body_id} turned up nothing useful.", category="crisis", title="Salvage: Nothing Found")
        return {
            "result": "Nothing useful found.",
            "find": "nothing",
            "effects": {},
        }


def emergency_craft(state: GameState, discovery_id: str, output: str) -> dict:
    """Convert a discovery into emergency resources via crafting.

    Each discovery category can be converted to a specific resource type
    at a set conversion rate.

    :param state: The current game state.
    :type state: GameState
    :param discovery_id: The unique ID of the discovery to convert.
    :type discovery_id: str
    :param output: The desired output type (fuel, repair, morale, credits).
    :type output: str
    :returns: A dictionary with ``error`` on failure, or ``result``,
        ``crafted``, and ``effects`` on success.
    :rtype: dict
    """
    matching_disc: Discovery | None = None
    matching_idx: int | None = None
    for idx, disc in enumerate(state.discoveries):
        if disc.id == discovery_id:
            matching_disc = disc
            matching_idx = idx
            break

    if matching_disc is None or matching_idx is None:
        return {"error": f"Discovery {discovery_id} not found."}

    category = matching_disc.category

    if category not in CRAFT_CONVERSIONS:
        return {"error": f"Discovery type '{category}' cannot be crafted."}

    expected_output, rate = CRAFT_CONVERSIONS[category]

    if output != expected_output:
        return {"error": f"Discovery type '{category}' can only be crafted into '{expected_output}', not '{output}'."}

    state.discoveries.pop(matching_idx)
    state.sync_cargo()

    ship = state.ship
    if output == "fuel":
        ship.fuel = min(ship.max_fuel, ship.fuel + rate)
        state.update_stranded_state()
        state.add_log("emergency", f"Emergency crafted {matching_disc.name} into +{rate} fuel.", category="crisis", title="Emergency Craft: Fuel", fuel_change=rate)
        return {
            "result": f"Crafted {matching_disc.name} into +{rate} fuel.",
            "crafted": "fuel",
            "effects": {"fuel": rate},
        }
    elif output == "repair":
        ship.hull = min(ship.max_hull, ship.hull + rate)
        state.add_log("emergency", f"Emergency crafted {matching_disc.name} into +{rate} hull repair.", category="crisis", title="Emergency Craft: Repair", hull_change=rate)
        return {
            "result": f"Crafted {matching_disc.name} into +{rate} hull repair.",
            "crafted": "repair",
            "effects": {"hull": rate},
        }
    elif output == "morale":
        ship.morale = min(100, ship.morale + rate)
        state.add_log("emergency", f"Emergency crafted {matching_disc.name} into +{rate} morale.", category="crisis", title="Emergency Craft: Morale", morale_change=rate)
        return {
            "result": f"Crafted {matching_disc.name} into +{rate} morale boost.",
            "crafted": "morale",
            "effects": {"morale": rate},
        }
    elif output == "credits":
        ship.credits += rate
        state.add_log("emergency", f"Emergency crafted {matching_disc.name} and sold for +{rate} credits.", category="crisis", title="Emergency Craft: Credits", credits_change=rate)
        return {
            "result": f"Crafted {matching_disc.name} and sold for +{rate} credits.",
            "crafted": "credits",
            "effects": {"credits": rate},
        }
    # Fallback — should never be reached with current CRAFT_CONVERSIONS
    raise ValueError(f"Unhandled output type: {output} — CRAFT_CONVERSIONS is out of sync with the branch logic")


def get_recovery_options(state: GameState) -> dict:
    """Report which recovery actions are currently available and why.

    Surfaces the availability of the three recovery actions (distress
    beacon, salvage, and emergency crafting) without mutating state. Each
    action reports ``available`` plus a ``reason`` naming the first missing
    precondition (including ``no current system`` for distress), mirroring
    the preflight checks of the corresponding action functions. The distress
    cooldown does not gate availability: a stranded OR critically-low-hull
    ship can always signal, and a healthy, non-stranded ship is rejected by
    the availability gate regardless of the cooldown.

    A fourth sub-object, ``sub_surface``, reports the up-front cost of the
    one-time sub-surface exploration action (``crew_cost``/``fuel_cost``) and
    its availability. When the action is available, it also reports how much
    crew would remain after an attempt (``crew_after``, a hypothetical
    projection equal to ``max(0, crew - SUB_SURFACE_CREW_COST)``) together with
    a ``crew_threshold_warning`` when the attempt would leave the ship at zero
    crew (stating that each lost crew member must be re-hired at a station for
    150 credits). Both ``crew_after`` and ``crew_threshold_warning`` are present
    ONLY when the action is available; when the action is blocked they are
    omitted (``crew_threshold_warning`` is also omitted when available but the
    attempt would not leave zero crew).

    :param state: The current game state.
    :type state: GameState
    :returns: A dict with ``distress``, ``salvage``, ``craft``, and
        ``sub_surface`` sub-objects.
    :rtype: dict
    """
    ship = state.ship
    system = state.get_current_system()
    stranded = is_effectively_stranded(state)

    distress: dict[str, Any]
    salvage: dict[str, Any]
    craft: dict[str, Any]
    sub_surface: dict[str, Any]

    hull_threshold = int(ship.max_hull * 0.2)
    if not system:
        distress = {"available": False, "reason": "no current system"}
    elif not stranded and ship.hull >= hull_threshold:
        distress = {"available": False, "reason": "requires being stranded or hull below 20%"}
    else:
        distress = {"available": True, "reason": None}

    used = ship.salvage_attempts.get(ship.current_body_id, 0) if ship.current_body_id else 0
    attempts_remaining = max(0, 3 - used)
    if not stranded:
        salvage = {"available": False, "reason": "requires being stranded", "attempts_remaining": attempts_remaining}
    elif not ship.current_body_id:
        salvage = {"available": False, "reason": "must be landed on a body", "attempts_remaining": attempts_remaining}
    elif used >= 3:
        salvage = {"available": False, "reason": "this body is fully salvaged (3 attempts used)", "attempts_remaining": attempts_remaining}
    else:
        salvage = {"available": True, "reason": None, "attempts_remaining": attempts_remaining}

    craftable = sorted({CRAFT_CONVERSIONS[d.category][0] for d in state.discoveries if d.category in CRAFT_CONVERSIONS})
    if craftable:
        craft = {"available": True, "reason": None, "craftable": craftable}
    else:
        craft = {"available": False, "reason": "no craftable discoveries in cargo", "craftable": []}

    sub_surface_blocker_reason = sub_surface_blocker(state)
    if sub_surface_blocker_reason is None:
        crew_after = max(0, ship.crew - SUB_SURFACE_CREW_COST)
        crew_threshold_warning = (
            "This will leave 0 crew — each lost crew member must be re-hired at a station for 150 credits."
            if crew_after == 0
            else None
        )
        sub_surface = {
            "available": True,
            "reason": None,
            "crew_cost": SUB_SURFACE_CREW_COST,
            "fuel_cost": SUB_SURFACE_FUEL_COST,
            "crew_after": crew_after,
            "crew_threshold_warning": crew_threshold_warning,
        }
    else:
        sub_surface = {
            "available": False,
            "reason": sub_surface_blocker_reason,
            "crew_cost": SUB_SURFACE_CREW_COST,
            "fuel_cost": SUB_SURFACE_FUEL_COST,
            "crew_threshold_warning": None,
        }

    return {"distress": distress, "salvage": salvage, "craft": craft, "sub_surface": sub_surface}
