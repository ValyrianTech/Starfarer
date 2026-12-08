"""
Core game state data model.

Defines the :class:`GameState` dataclass which holds the complete state of
a game session including the ship, star systems, events, discoveries, lore,
and log entries.
"""

import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime

from backend.models.discovery import Discovery, LoreFragment
from backend.models.event import Event
from backend.models.faction import FactionRelation
from backend.models.ship import Ship
from backend.models.system import StarSystem

logger = logging.getLogger(__name__)


def rep_label(rep: int) -> str:
    """Map a reputation value to a 5-tier relationship label.

    :param rep: The reputation value with a faction.
    :type rep: int
    :returns: A label string: ``"Allied"``, ``"Friendly"``,
        ``"Neutral"``, ``"Unfriendly"``, or ``"Hostile"``.
    :rtype: str
    """
    if rep >= 50:
        return "Allied"
    elif rep >= 20:
        return "Friendly"
    elif rep >= 0:
        return "Neutral"
    elif rep >= -20:
        return "Unfriendly"
    else:
        return "Hostile"


_rep_label = rep_label


def is_lore_fragment_collected(lf: LoreFragment) -> bool:
    """Return whether a lore fragment counts as collected.

    A fragment counts as collected once it has been discovered, regardless
    of whether it has since been donated. Donating a fragment does not
    un-collect it; the ``donated`` flag is tracked separately for donation
    accounting.

    :param lf: The lore fragment to evaluate.
    :type lf: LoreFragment
    :returns: ``True`` if the fragment has been discovered.
    :rtype: bool
    """
    return lf.discovered


def count_collected_lore_fragments(fragments: list[LoreFragment]) -> int:
    """Count how many of the given lore fragments count as collected.

    This is the single canonical counting routine for "collected" lore
    fragments. It delegates the per-fragment decision to
    :func:`is_lore_fragment_collected` so that every caller shares exactly
    one definition of what it means for a fragment to be collected.

    :param fragments: The lore fragments to count.
    :type fragments: list[LoreFragment]
    :returns: The number of fragments that count as collected.
    :rtype: int
    """
    return sum(1 for lf in fragments if is_lore_fragment_collected(lf))


@dataclass
class GameState:
    """Holds the complete state of a single game session.

    This is the central data structure that ties together the ship,
    all star systems, pending events, discoveries, lore fragments,
    and the ship's log. It is persisted to SQLite on save and
    reconstructed on load.
    """

    id: str
    seed: int
    ship: Ship
    systems: dict[str, StarSystem] = field(default_factory=dict)
    events: list[Event] = field(default_factory=list)
    discoveries: list[Discovery] = field(default_factory=list)
    lore_fragments: list[LoreFragment] = field(default_factory=list)
    log_entries: list[dict] = field(default_factory=list)
    faction_relations: dict[str, FactionRelation] = field(default_factory=dict)
    systems_visited: int = 0
    game_started: str = ""
    last_event_title: str | None = None
    jumps_since_rep_decay: int = 0
    station_visits: dict[str, int] = field(default_factory=dict)
    event_cooldowns: dict[str, int] = field(default_factory=dict)
    crisis_cooldown: int = 0
    completed_missions: list[dict] = field(default_factory=list)
    daily_missions_used: dict[str, str] = field(default_factory=dict)
    accepted_missions: dict[str, dict] = field(default_factory=dict)
    dismissed_hints: set[str] = field(default_factory=set)
    hazard_event_counts: dict[str, int] = field(default_factory=dict)
    biomes_visited: set[str] = field(default_factory=set)
    shared_universe: bool = True
    _next_log_id: int = 1
    token: str = ""
    last_cargo_removal: list[Discovery] = field(default_factory=list)

    def __post_init__(self) -> None:
        """Initialize the ``game_started`` timestamp if not already set.

        Sets ``game_started`` to the current UTC ISO format timestamp
        when the game state is first created.
        """
        if not self.game_started:
            self.game_started = datetime.now(UTC).isoformat()

    @property
    def next_log_id(self) -> int:
        """Return the next sequential log-entry id (public accessor for ``_next_log_id``).

        :returns: The id that the next :meth:`add_log` call will assign.
        :rtype: int
        """
        return self._next_log_id

    def get_current_system(self) -> StarSystem | None:
        """Retrieve the star system the ship is currently in.

        :returns: The current :class:`StarSystem`, or ``None`` if the
            system ID is not found in the systems dictionary.
        :rtype: Optional[StarSystem]
        """
        return self.systems.get(self.ship.current_system_id)

    def add_log(self, entry_type: str, message: str, **kwargs: str | int) -> None:
        """Append a new entry to the ship's log.

        :param entry_type: The category of the log entry (e.g.
            ``"navigation"``, ``"exploration"``, ``"event"``).
        :type entry_type: str
        :param message: The human-readable log message.
        :type message: str
        :param kwargs: Optional metadata fields: ``category``,
            ``title``, ``description``, ``system``, ``body``,
            ``credits_change``, ``fuel_change``, ``hull_change``,
            ``morale_change``, ``cargo_change``.

            Note: If ``description`` is not provided in kwargs, it
            defaults to the ``message`` parameter for backward
            compatibility.
        """
        entry_id = self._next_log_id
        self._next_log_id += 1
        title = kwargs.get("title", "")
        if not title and entry_type:
            title = entry_type.replace("_", " ").title()
        entry = {
            "id": entry_id,
            "type": entry_type,
            "message": message,
            "timestamp": datetime.now(UTC).isoformat(),
            "category": kwargs.get("category", entry_type),
            "title": title,
            "description": kwargs.get("description", message),
        }
        for key in (
            "system",
            "body",
            "credits_change",
            "fuel_change",
            "hull_change",
            "morale_change",
            "cargo_change",
        ):
            value = kwargs.get(key)
            if value is not None:
                entry[key] = value
        self.log_entries.append(entry)

    def apply_choice_outcome(self, outcome: str) -> dict:
        """Parse an outcome string and apply its effects to the ship.

        The outcome string uses a semicolon-separated ``key:value`` format
        (e.g. ``"credits:50; fuel:-10; hull:-5"``). Stat values are clamped
        to their valid ranges after application.

        Parsing is defensive: each part is split on the first ``:`` only
        (``split(":", 1)``), and only the leading segment of the value (the
        substring before any additional colon) is converted to an integer
        inside a try/except. Values containing extra colons keep applying
        their leading integer segment for backward compatibility (e.g.
        ``"credits:50:bonus"`` still applies 50 credits). If a recognized
        stat carries a non-integer leading value (e.g. ``"fuel:5x"``,
        ``"fuel:2.5"``), a warning is logged and that part is skipped, leaving
        its effect at the default of 0 rather than raising
        :class:`ValueError`.

        A non-string ``outcome`` (e.g. ``None``, an int, or a list) is handled
        gracefully: a warning is logged and the zeroed effects dict is returned
        without modifying the ship, rather than raising
        :class:`AttributeError`.

        :param outcome: Semicolon-separated stat effects.
        :type outcome: str
        :returns: A dictionary mapping stat names to their applied deltas.
            For negative cargo deltas, ``effects["cargo"]`` reflects the
            number of non-lore discoveries actually removed (``0`` if none
            could be removed), not the requested delta. The discoveries
            removed this call are also recorded on
            ``self.last_cargo_removal``.
        :rtype: dict
        """
        effects = {"fuel": 0, "hull": 0, "morale": 0, "credits": 0, "cargo": 0, "crew": 0}
        self.last_cargo_removal = []
        if not isinstance(outcome, str):
            logger.warning("apply_choice_outcome received non-string outcome: %r", outcome)
            return effects
        parts = outcome.split(";")
        for part in parts:
            part = part.strip()
            for stat in effects:
                prefix = f"{stat}:"
                if part.startswith(prefix):
                    value = part.split(":", 1)[1].strip()
                    try:
                        effects[stat] = int(value.split(":", 1)[0].strip())
                    except ValueError:
                        logger.warning("Invalid outcome value for %s: %r", stat, part)
                    break
            else:
                # Narrative text or unrecognized stat - warn so typos aren't silently ignored
                logger.warning("Unrecognized outcome part: %s", part)
        self.ship.fuel = max(0, min(self.ship.max_fuel, self.ship.fuel + effects["fuel"]))
        self.ship.hull = max(0, min(self.ship.max_hull, self.ship.hull + effects["hull"]))
        self.ship.morale = max(0, min(100, self.ship.morale + effects["morale"]))
        self.ship.credits = max(0, self.ship.credits + effects["credits"])
        self.ship.crew = max(0, min(self.ship.max_crew, self.ship.crew + effects["crew"]))

        cargo_delta = effects["cargo"]
        if cargo_delta > 0:
            available = max(0, self.ship.max_cargo - len(self.discoveries))
            to_add = min(cargo_delta, available)
            for _ in range(to_add):
                self.discoveries.append(
                    Discovery(
                        id=str(uuid.uuid4()),
                        category="artifact",
                        name="Event Cargo",
                        description="Recovered during a random event.",
                        value=50,
                        system_id=self.ship.current_system_id or "",
                    )
                )
        elif cargo_delta < 0:
            to_remove = -cargo_delta
            removable = [d for d in self.discoveries if d.lore_fragment_id is None]
            overflow = to_remove - len(removable)
            if overflow > 0:
                # Do NOT delete lore-linked discoveries: they represent irreplaceable
                # collection progress. Log the shortfall instead of silently destroying them.
                logger.warning(
                    "Event requested removal of %d cargo but only %d non-lore items available; %d shortfall ignored",
                    to_remove, len(removable), overflow,
                )
            to_remove = min(to_remove, len(removable))
            removed = removable[:to_remove]
            removed_ids = {d.id for d in removed}
            self.discoveries = [d for d in self.discoveries if d.id not in removed_ids]
            self.last_cargo_removal = removed
            effects["cargo"] = -len(removed)

        self.sync_cargo()
        return effects

    def sync_cargo(self) -> None:
        """Synchronize the ship's cargo count with the discoveries list.

        Sets ``ship.cargo`` to the number of entries currently held in
        ``discoveries``, clamped to ``ship.max_cargo``. This should be
        called any time discoveries are added to or removed from the game
        state so that the cargo stat remains consistent with the actual
        inventory.
        """
        self.ship.cargo = min(len(self.discoveries), self.ship.max_cargo)

    @property
    def lore_fragments_collected(self) -> int:
        """Count of distinct lore fragments ever discovered.

        This is a monotonic counter: once a fragment is discovered it is
        counted forever, and donating it does not un-collect it.

        :returns: The number of discovered lore fragments.
        :rtype: int
        """
        return count_collected_lore_fragments(self.lore_fragments)

    @property
    def lore_fragments_donated(self) -> int:
        """Count of lore fragments currently flagged as donated to the Crossroads.

        This is the number of fragments with ``donated`` set (the
        currently-donated set), not a monotonic/lifetime count of donations.
        A fragment claimed back via ``claim_lore`` has its ``donated`` flag
        reset to ``False`` and is therefore no longer counted here. This
        contrasts with :meth:`lore_fragments_collected`, which is a monotonic
        count of ever-discovered fragments.

        :returns: The number of lore fragments with ``donated`` set.
        :rtype: int
        """
        return sum(1 for lf in self.lore_fragments if lf.donated is True)

    @property
    def lore_fragments_available(self) -> int:
        """Count of lore fragments that are discovered and not yet donated.

        This is the 'in hand' count: fragments with ``discovered`` set and
        ``donated`` unset. It is computed directly (counting discovered-and-
        not-donated fragments) rather than as ``collected - donated`` so that an
        undiscovered-but-donated fragment (a pathological save that sets
        ``donated`` without ``discovered``) is never wrongly subtracted from the
        in-hand total.

        :returns: The number of fragments that are discovered and not donated.
        :rtype: int
        """
        return sum(1 for lf in self.lore_fragments if lf.discovered and not lf.donated)

    def build_reputation_summary(self) -> dict:
        """Build a reputation summary dictionary for the three core factions.

        :returns: A dictionary mapping faction IDs to dicts with
            ``reputation`` and ``label`` keys.
        :rtype: dict
        """
        reputation_summary = {}
        for faction_id in ("stellar_cartographers", "void_traders", "free_pilots"):
            rep = self.get_faction_reputation(faction_id)
            reputation_summary[faction_id] = {
                "reputation": rep,
                "label": rep_label(rep),
            }
        return reputation_summary

    def state_summary(self) -> dict:
        """Generate a compact summary of the current game state.

        :returns: A dictionary with key fields including game_id, seed,
            ship stats, current system, pending events count, discovery
            count, and systems visited.
        :rtype: dict
        """
        system = self.get_current_system()
        return {
            "game_id": self.id,
            "seed": self.seed,
            "ship": self.ship.to_dict(),
            "current_system": system.to_dict() if system else None,
            "event_count": len([e for e in self.events if not e.resolved]),
            "discovery_count": len(self.discoveries),
            "systems_visited": self.systems_visited,
            "log_count": len(self.log_entries),
            "game_started": self.game_started,
            "lore_fragments_collected": self.lore_fragments_collected,
            "lore_fragments_donated": self.lore_fragments_donated,
            "lore_fragments_available": self.lore_fragments_available,
            "lore_fragments_total": len(self.lore_fragments),
            "faction_relations": self.get_known_factions(),
            "reputation_summary": self.build_reputation_summary(),
            "biomes_visited_count": len(self.biomes_visited),
            "biomes_visited": list(self.biomes_visited),
            "shared_universe": self.shared_universe,
        }

    def get_faction_reputation(self, faction_id: str) -> int:
        """Get the reputation value with a given faction.

        :param faction_id: The unique identifier of the faction.
        :type faction_id: str
        :returns: The reputation value, or 0 if the faction is not tracked.
        :rtype: int
        """
        if faction_id in self.faction_relations:
            return self.faction_relations[faction_id].reputation
        return 0

    def modify_faction_reputation(self, faction_id: str, delta: int) -> None:
        """Modify reputation with a faction by a given delta.

        Creates a new :class:`FactionRelation` if the faction is not yet
        tracked. Reputation is clamped to -1000 to 100.

        :param faction_id: The unique identifier of the faction.
        :type faction_id: str
        :param delta: The amount to adjust reputation by (positive or negative).
        :type delta: int
        """
        if faction_id not in self.faction_relations:
            self.faction_relations[faction_id] = FactionRelation(
                faction_id=faction_id, reputation=0, known=False
            )
        self.faction_relations[faction_id].reputation = max(
            -1000, min(100, self.faction_relations[faction_id].reputation + delta)
        )

    def get_known_factions(self) -> list[dict]:
        """Get a list of all known faction relations.

        :returns: A list of dictionaries with faction relation data.
        :rtype: list[dict]
        """
        from backend.models.faction import get_faction
        result = []
        for faction_id, relation in self.faction_relations.items():
            faction = get_faction(faction_id)
            result.append({
                "faction_id": faction_id,
                "name": faction.name if faction else faction_id,
                "description": faction.description if faction else "",
                "alignment": faction.alignment if faction else "",
                "home_system_id": faction.home_system_id if faction else None,
                "reputation": relation.reputation,
                "known": relation.known,
            })
        return result

    def update_stranded_state(self) -> int:
        """Update stranded state based on current fuel level.

        If the ship has no fuel, increments ``stranded_turns`` and applies
        a cumulative morale penalty of -5 per stranded turn. If the ship
        has fuel, resets the stranded state (``stranded_turns`` to 0,
        ``distress_cooldown`` to False).

        :returns: The updated stranded_turns count.
        :rtype: int
        """
        if self.ship.fuel == 0:
            self.ship.stranded_turns += 1
            self.ship.morale = max(0, min(100, self.ship.morale - 5))
            return self.ship.stranded_turns
        else:
            self.ship.stranded_turns = 0
            self.ship.distress_cooldown = False
            return 0

    def reset_stranded_state(self) -> None:
        """Reset stranded turns and distress cooldown to their defaults."""
        self.ship.stranded_turns = 0
        self.ship.distress_cooldown = False

    def record_station_visit(self, system_id: str) -> None:
        """Increment the visit count for a given system's trading station.

        :param system_id: The unique identifier of the star system.
        :type system_id: str
        """
        self.station_visits[system_id] = self.station_visits.get(system_id, 0) + 1

    def record_biome_visit(self, biome: str) -> None:
        """Record that the player has visited a biome.

        :param biome: The biome type string (e.g. "jungle", "desert").
        :type biome: str
        """
        self.biomes_visited.add(biome)
