"""
Fuel warning status system for Starfarer.

Provides a helper that evaluates the player's current fuel level
relative to the nearest trading station and returns a warning
level and supporting information.
"""

from backend.game.engine import _cheapest_reachable, jump_distance_ly, jump_fuel_cost
from backend.generation.universe import distance_between
from backend.models.game_state import GameState
from backend.models.system import StarSystem


def get_fuel_status(game_state: GameState, systems: dict[str, StarSystem]) -> dict:
    """Evaluate fuel status relative to the nearest reachable trading station.

    The nearest station is the nearest trading station that lies within the
    ship's jump range. Fuel figures use the canonical engine helpers
    (:func:`backend.game.engine.jump_distance_ly` and
    :func:`backend.game.engine.jump_fuel_cost`).

    :param game_state: The current GameState instance.
    :type game_state: GameState
    :param systems: Dictionary of system ID to StarSystem.
    :type systems: dict[str, StarSystem]
    :returns: A dict with level, message, current_fuel,
        fuel_for_round_trip, fuel_for_one_way, nearest_station_system,
        and nearest_station_distance.
    :rtype: dict
    """
    current_system = game_state.get_current_system()
    current_fuel = game_state.ship.fuel

    cheapest_system, cheapest_fuel = _cheapest_reachable(game_state)
    cheapest_reachable_jump_fuel = cheapest_fuel
    cheapest_reachable_name = cheapest_system.name if cheapest_system else None
    stranded = game_state.ship.fuel == 0 or cheapest_fuel is None or game_state.ship.fuel < cheapest_fuel

    # Early return: at a trading station, distances are zero but the level
    # still reflects whether the ship can afford any jump.
    if current_system and current_system.has_trading_station:
        if stranded:
            if current_fuel < 5:
                level = "critical"
                message = "CRITICAL: Fuel reserves nearly depleted"
            else:
                level = "red"
                message = "DANGER: Insufficient fuel to make any jump — refuel to depart"
        else:
            level = "green"
            message = ""
        return {
            "level": level,
            "message": message,
            "current_fuel": current_fuel,
            "fuel_for_round_trip": 0,
            "fuel_for_one_way": 0,
            "nearest_station_system": current_system.name,
            "nearest_station_distance": 0.0,
            "cheapest_reachable_jump_fuel": cheapest_reachable_jump_fuel,
            "cheapest_reachable_system": cheapest_reachable_name,
            "stranded": stranded,
        }

    nearest_system = None
    nearest_distance = float("inf")
    any_station = False

    if current_system:
        for sys_data in systems.values():
            if not sys_data.has_trading_station:
                continue
            any_station = True
            dist = distance_between(current_system, sys_data)
            if jump_distance_ly(dist) > game_state.ship.jump_range:
                continue
            if dist < nearest_distance:
                nearest_distance = dist
                nearest_system = sys_data

    if nearest_system is None:
        return {
            "level": "unknown",
            "message": (
                "No trading stations in known space"
                if not any_station
                else "No trading station within jump range"
            ),
            "current_fuel": current_fuel,
            "fuel_for_round_trip": 0,
            "fuel_for_one_way": 0,
            "nearest_station_system": None,
            "nearest_station_distance": 0.0,
            "cheapest_reachable_jump_fuel": cheapest_reachable_jump_fuel,
            "cheapest_reachable_system": cheapest_reachable_name,
            "stranded": stranded,
        }

    dist_ly = jump_distance_ly(nearest_distance)
    fuel_for_one_way = jump_fuel_cost(dist_ly)
    fuel_for_round_trip = jump_fuel_cost(dist_ly) * 2

    if current_fuel < 5:
        level = "critical"
        message = "CRITICAL: Fuel reserves nearly depleted"
    elif current_fuel < fuel_for_one_way:
        level = "red"
        message = "DANGER: Insufficient fuel to reach nearest station"
    elif current_fuel < fuel_for_round_trip:
        level = "yellow"
        message = "Warning: Insufficient fuel for round trip to nearest station"
    else:
        level = "green"
        message = ""

    return {
        "level": level,
        "message": message,
        "current_fuel": current_fuel,
        "fuel_for_round_trip": fuel_for_round_trip,
        "fuel_for_one_way": fuel_for_one_way,
        "nearest_station_system": nearest_system.name,
        "nearest_station_distance": dist_ly,
        "cheapest_reachable_jump_fuel": cheapest_reachable_jump_fuel,
        "cheapest_reachable_system": cheapest_reachable_name,
        "stranded": stranded,
    }
