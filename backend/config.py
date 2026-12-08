"""
Game configuration constants for Starfarer: Echoes of the Void.

This module defines all configurable game parameters including initial ship
stats, galaxy dimensions, fuel costs, upgrade systems, star types, biome
definitions, and system phenomena.
"""

import os
from pathlib import Path

_DEFAULT_DATA_DIR = Path.home() / ".starfarer" / "data"
DATA_DIR = Path(os.environ.get("STARFARER_DATA_DIR", str(_DEFAULT_DATA_DIR)))

DATA_DIR.mkdir(parents=True, exist_ok=True)

DB_PATH = DATA_DIR / "starfarer.db"

DEFAULT_ALLOWED_ORIGINS = [
    "http://localhost:3000",
    "http://localhost:8080",
    "http://localhost:8001",
]


def get_allowed_origins() -> list[str]:
    """Return the CORS allowed origins from the STARFARER_ALLOWED_ORIGINS env var.

    The env var should be a comma-separated list of origins. If unset or empty,
    returns the default local development origins.
    """
    raw = os.environ.get("STARFARER_ALLOWED_ORIGINS", "")
    if raw.strip():
        return [origin.strip() for origin in raw.split(",") if origin.strip()]
    return list(DEFAULT_ALLOWED_ORIGINS)


ALLOWED_ORIGINS = get_allowed_origins()


def resolve_allow_credentials(origins: list[str]) -> bool:
    """Return whether credentials may be allowed for the given origins.

    A wildcard origin ('*') combined with allow_credentials=True is an
    invalid/unsafe combination (browsers reject it and proxies may not
    honor it). Returns False when '*' is present, True otherwise.
    """
    return "*" not in origins


ALLOW_CREDENTIALS = resolve_allow_credentials(ALLOWED_ORIGINS)


def get_allow_no_auth() -> bool:
    """Return whether the operator has explicitly opted out of per-game
    token enforcement for purely local play.

    Reads STARFARER_ALLOW_NO_AUTH. Truthy values ('1','true','yes','on',
    case-insensitive) disable enforcement. Default is False (enforcement on).
    """
    raw = os.environ.get("STARFARER_ALLOW_NO_AUTH", "")
    return raw.strip().lower() in ("1", "true", "yes", "on")


def get_require_game_token() -> bool:
    """Return whether per-game token enforcement is enabled. Enforcement is ON by default (secure baseline) so multi-user deployments are not vulnerable to IDOR. It can be disabled only by setting STARFARER_ALLOW_NO_AUTH to a truthy value (1/true/yes/on) for purely local, single-user play, or explicitly with STARFARER_REQUIRE_GAME_TOKEN set to a falsy value (0/no/false/off).
    """
    if get_allow_no_auth():
        return False
    raw = os.environ.get("STARFARER_REQUIRE_GAME_TOKEN")
    if raw is not None:
        return raw.strip().lower() in ("1", "true", "yes", "on")
    return True


def get_new_game_rate_limit() -> int:
    """Return the per-IP new-game rate limit from STARFARER_NEW_GAME_RATE_LIMIT.

    The value is the maximum number of ``POST /api/game/new`` requests
    allowed per client IP within a single rate-limit window. A value of
    ``0`` or negative disables rate limiting entirely. Falls back to the
    default of ``30`` when the environment variable is unset, empty, or not
    a valid integer.

    :returns: The configured per-IP new-game request limit.
    :rtype: int
    """
    raw = os.environ.get("STARFARER_NEW_GAME_RATE_LIMIT", "")
    raw = raw.strip()
    if not raw:
        return 30
    try:
        return int(raw)
    except ValueError:
        return 30


def get_new_game_rate_window() -> float:
    """Return the new-game rate-limit window from STARFARER_NEW_GAME_RATE_WINDOW.

    The value is the sliding-window duration in seconds. Falls back to the
    default of ``60.0`` when the environment variable is unset, empty, or
    not a valid float.

    :returns: The configured rate-limit window in seconds.
    :rtype: float
    """
    raw = os.environ.get("STARFARER_NEW_GAME_RATE_WINDOW", "")
    raw = raw.strip()
    if not raw:
        return 60.0
    try:
        return float(raw)
    except ValueError:
        return 60.0


def get_max_stored_games() -> int:
    """Return the maximum number of stored games from STARFARER_MAX_STORED_GAMES.

    The value caps the number of rows allowed in the ``games`` table. A
    value of ``0`` or negative disables the cap (unlimited). Falls back to
    the default of ``100000`` when the environment variable is unset, empty,
    or not a valid integer.

    :returns: The configured maximum number of stored games.
    :rtype: int
    """
    raw = os.environ.get("STARFARER_MAX_STORED_GAMES", "")
    raw = raw.strip()
    if not raw:
        return 100000
    try:
        return int(raw)
    except ValueError:
        return 100000


GAME_NAME = "Starfarer: Echoes of the Void"
GAME_VERSION = "0.1.0"

DEFAULT_SHIP_NAME = "Serendipity"
DEFAULT_SEED = 42

INITIAL_FUEL = 80
INITIAL_HULL = 100
INITIAL_CARGO = 0
INITIAL_CREW = 4
INITIAL_MORALE = 80
INITIAL_CREDITS = 1000
INITIAL_JUMP_RANGE = 6
INITIAL_SCANNER = 1
MAX_CARGO = 50
MAX_SAVES_PER_GAME = 10

MIN_ORBITALS = 1
MAX_ORBITALS = 8

GALAXY_SYSTEM_COUNT = 50
GALAXY_WIDTH = 1200
GALAXY_HEIGHT = 800

JUMP_FUEL_COST_PER_LY = 3
SCAN_FUEL_COST = 5
EXPLORE_FUEL_COST = 2

MAX_HULL = 100
MAX_FUEL = 100
MAX_MORALE = 100
MAX_CREW = 10

FUEL_BASE_PRICE = 25
# Cost per crew member hired at a trading station (capped at MAX_CREW).
CREW_HIRE_PRICE = 150

MORALE_LOW_THRESHOLD = 30
MORALE_DECAY_PER_JUMP = 2

STAR_SPECTRAL_TYPES = ["O", "B", "A", "F", "G", "K", "M"]
STAR_COLORS = {
    "O": "#9db4ff",
    "B": "#aabfff",
    "A": "#cad8ff",
    "F": "#f8f7ff",
    "G": "#fff4ea",
    "K": "#ffd2a1",
    "M": "#ffcc6f",
}

BIOME_TYPES = ["desert", "tundra", "jungle", "ocean", "volcanic", "barren", "gas_giant", "crystal"]
BIOME_COLORS = {
    "desert": "#d4a853",
    "tundra": "#c8e0f0",
    "jungle": "#3d8c40",
    "ocean": "#2969a8",
    "volcanic": "#8b3a1a",
    "barren": "#8a8a8a",
    "gas_giant": "#c4a882",
    "crystal": "#a8e6cf",
}

SYSTEM_PHENOMENA = ["none", "nebula", "asteroid_field", "binary_star", "pulsar", "black_hole", "ancient_gate"]
PHENOMENON_WEIGHTS = [60, 15, 10, 8, 3, 2, 2]

PLANET_NAMES = [
    "Aurelia", "Boreas", "Caelus", "Dorado", "Elysium", "Frost", "Gaia", "Hephaestus",
    "Icarus", "Juno", "Kepler", "Lyra", "Mira", "Nova", "Oberon", "Pandora",
    "Quorra", "Rhea", "Sylva", "Tartarus", "Umbriel", "Vesper", "Wraith", "Xenon",
]

MOON_NAMES = [
    "Charon", "Deimos", "Europa", "Ganymede", "Hyperion", "Io", "Janus", "Luna",
    "Mimas", "Nereid", "Oberon", "Phoebe", "Rhea", "Titan", "Umbriel",
]

UPGRADE_COSTS = {
    "hyperdrive": 250,
    "scanner": 220,
    "cargo_hold": 300,
    "hull_plating": 350,
    "fuel_tanks": 200,
    "life_support": 300,
}

# Optional per-level cost schedules (cost to go from the current level to
# the next). When an upgrade has a schedule, it overrides the default
# ``base_cost * (current_level + 1)`` formula. Upgrades without a schedule
# fall back to that linear formula using ``UPGRADE_COSTS``.
UPGRADE_COST_SCHEDULES = {
    "hyperdrive": [250, 400, 700, 1100, 1700],
}

UPGRADE_EFFECTS = {
    "hyperdrive": {"jump_range": 1},
    "scanner": {"scanner": 1},
    "cargo_hold": {"max_cargo": 10},
    "hull_plating": {"max_hull": 20},
    "fuel_tanks": {"max_fuel": 20},
    "life_support": {"morale_decay_reduction": 1},
}

UPGRADE_MAX_LEVELS = {
    "hyperdrive": 5,
    # scanner's max is a PURCHASE COUNT of 4 because the absolute stat starts
    # at INITIAL_SCANNER (1), so 4 purchases reach the ceiling stat of 5 (the
    # highest tier any code path tests). The invariant for every upgrade is
    # ``stat = initial + purchase_count``.
    "scanner": 4,
    "cargo_hold": 4,
    "hull_plating": 3,
    "fuel_tanks": 3,
    "life_support": 3,
}

# Maximum reachable jump in light-years (initial 6 + hyperdrive max level
# 5 = 11). Used to guarantee the whole galaxy is reachable from any
# starting system via a chain of jumps each within this range.
MAX_JUMP_RANGE = INITIAL_JUMP_RANGE + UPGRADE_MAX_LEVELS["hyperdrive"]

# Galaxy coordinate units for MAX_JUMP_RANGE (1 LY == 10 galaxy units).
MAX_JUMP_DISTANCE = MAX_JUMP_RANGE * 10

# Exploration depth and variety constants
ATMOSPHERIC_SCAN_FUEL_COST = 1
SUB_SURFACE_FUEL_COST = 3
SUB_SURFACE_CREW_COST = 1

# Maximum number of surface explore attempts per body. This is the exploration
# budget and the single source of truth for the 3-visit cap: once a body's
# exploration_count reaches this value it is no longer explorable and any
# remaining POIs are settled to zero so ``explorable`` and ``poi_count`` agree.
MAX_EXPLORATION = 3

MOTHERLODE_CHANCE = 0.08
MOTHERLODE_VALUE_MULTIPLIER = (3, 5)

# Exploration economy rebalance: exploration is the core activity, so the value
# of discoveries grows deterministically from persisted state as the player
# sees more of the galaxy.
ATMOSPHERIC_SCAN_MAX = 6  # Per-body atmospheric scan cap (raised from 3).
EXPLORATION_VALUE_MULTIPLIER_PER_SYSTEM = 0.05  # +5% value per system visited beyond the first.
EXPLORATION_VALUE_MULTIPLIER_PER_BIOME = 0.02  # +2% value per unique biome visited.
EXPLORATION_VALUE_MULTIPLIER_MAX = 2.0  # Hard cap so the value multiplier cannot run away.
FIRST_DISCOVERY_BONUS_MULTIPLIER = 1.25  # Bonus for the first body explored in a system.
