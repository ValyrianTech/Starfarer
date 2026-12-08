"""
Procedural universe generation system.

Provides functions for generating a deterministic galaxy of star
systems with planets, moons, and celestial phenomena using a seed-based
random number generator. Also includes distance calculations and
connectivity enforcement.
"""

import logging
import math
import random

from backend.config import (
    BIOME_TYPES,
    GALAXY_HEIGHT,
    GALAXY_SYSTEM_COUNT,
    GALAXY_WIDTH,
    INITIAL_JUMP_RANGE,
    MAX_JUMP_DISTANCE,
    MAX_ORBITALS,
    MIN_ORBITALS,
    MOON_NAMES,
    PHENOMENON_WEIGHTS,
    PLANET_NAMES,
    STAR_COLORS,
    STAR_SPECTRAL_TYPES,
    SYSTEM_PHENOMENA,
)
from backend.generation.lore import distribute_lore_fragments
from backend.models.system import Body, StarSystem
from backend.utils import seeded_random

logger = logging.getLogger(__name__)


def _pick_weighted(rng: random.Random, items: list[str], weights: list[int]) -> str:
    """Pick a random item from a list using weighted probabilities.

    Uses ``rng.choices`` to select one item from ``items`` according
    to the corresponding ``weights``.

    :param rng: The seeded random number generator.
    :type rng: random.Random
    :param items: The list of items to choose from.
    :type items: list[str]
    :param weights: The weight for each item, corresponding 1:1 with
        ``items``.
    :type weights: list[int]
    :returns: The selected item.
    :rtype: str
    """
    return rng.choices(items, weights=weights, k=1)[0]


def _system_name(rng: random.Random, idx: int, x: float, y: float) -> str:
    """Generate a pseudo-astronomical name for a star system.

    Combines a prefix or suffix with a random sector letter and
    number to produce names like "Proxima A342" or "Vega B7891".

    :param rng: The seeded random number generator.
    :type rng: random.Random
    :param idx: The index of this system in the generation sequence.
    :type idx: int
    :param x: The x-coordinate of the system in the galaxy.
    :type x: float
    :param y: The y-coordinate of the system in the galaxy.
    :type y: float
    :returns: A generated system name string.
    :rtype: str
    """
    prefixes = ["Proxima", "Alpha", "Beta", "Gamma", "Delta", "Epsilon", "Zeta", "Nova", "Kepler", "Gliese"]
    suffixes = ["Prime", "Majoris", "Minoris", "Centauri", "Draconis", "Lyrae", "Andromedae", "Cygni", "Rigel", "Vega"]
    sector = chr(65 + rng.randint(0, 25))
    num = rng.randint(100, 9999)
    if rng.random() < 0.4:
        return f"{rng.choice(prefixes)} {sector}{num}"
    else:
        return f"{rng.choice(suffixes)} {sector}{num}"


def _star_type(rng: random.Random) -> str:
    """Pick a random star spectral type using weighted probabilities.

    Uses the predefined ``STAR_SPECTRAL_TYPES`` with weights
    favouring cooler, more common stars (K, M) over rare hot stars
    (O, B).

    :param rng: The seeded random number generator.
    :type rng: random.Random
    :returns: A star spectral type letter (e.g. ``"G"``, ``"K"``).
    :rtype: str
    """
    weights = [1, 3, 5, 10, 20, 25, 36]
    return rng.choices(STAR_SPECTRAL_TYPES, weights=weights, k=1)[0]


def _generate_body_name(rng: random.Random, body_type: str, idx: int, parent_name: str) -> str:
    """Generate a name for a celestial body.

    Uses planet name pools for planets, moon name pools for moons,
    and a descriptive belt name for asteroid belts.

    :param rng: The seeded random number generator.
    :type rng: random.Random
    :param body_type: The type of body (``"planet"``, ``"moon"``, or
        ``"asteroid_belt"``).
    :type body_type: str
    :param idx: The index of this body in the orbital sequence.
    :type idx: int
    :param parent_name: The name of the parent star system.
    :type parent_name: str
    :returns: A generated body name string.
    :rtype: str
    """
    if body_type == "planet":
        name_pool = PLANET_NAMES.copy()
        rng.shuffle(name_pool)
        return f"{name_pool[0]} {idx + 1}"
    elif body_type == "moon":
        name_pool = MOON_NAMES.copy()
        rng.shuffle(name_pool)
        return f"{name_pool[0]}"
    elif body_type == "asteroid_belt":
        return f"{parent_name} Belt"
    return f"Body {idx}"


def _biome_for_body(rng: random.Random, star_type: str, distance: float, body_type: str) -> str:
    """Determine the biome type for a celestial body.

    Selects a biome based on the body type, its distance from the
    star, and the star's spectral type. Inner orbits tend toward
    volcanic or barren; outer orbits lean toward tundra or gas
    giants. Sun-like stars (G, K) in the habitable zone may produce
    jungle or ocean biomes.

    :param rng: The seeded random number generator.
    :type rng: random.Random
    :param star_type: The spectral type of the parent star.
    :type star_type: str
    :param distance: The body's distance from the star as a fraction
        of the system radius (0.0--1.0).
    :type distance: float
    :param body_type: The type of body (``"planet"``, ``"moon"``, or
        ``"asteroid_belt"``).
    :type body_type: str
    :returns: A biome type string (e.g. ``"desert"``, ``"jungle"``).
    :rtype: str
    """
    if body_type == "asteroid_belt":
        return "barren"
    if body_type == "moon":
        return rng.choice(BIOME_TYPES[:5])
    if distance < 0.3:
        return rng.choice(["volcanic", "barren", "crystal"])
    elif distance < 0.6:
        if star_type in ("G", "K"):
            return rng.choice(["jungle", "ocean", "desert", "tundra"])
        return rng.choice(["desert", "barren", "crystal"])
    elif distance < 1.0:
        return rng.choice(["tundra", "barren", "ocean", "desert"])
    else:
        if rng.random() < 0.15:
            return "gas_giant"
        return rng.choice(["tundra", "barren"])


def _body_description(rng: random.Random, body_type: str, biome: str, star_type: str) -> str:
    """Pick a flavour text description for a celestial body.

    Selects a random descriptive sentence from a biome-specific pool
    of flavour texts. Falls back to a generic description if the
    biome is unrecognised.

    :param rng: The seeded random number generator.
    :type rng: random.Random
    :param body_type: The type of body (``"planet"``, ``"moon"``,
        etc.).
    :type body_type: str
    :param biome: The biome of the body.
    :type biome: str
    :param star_type: The spectral type of the parent star.
    :type star_type: str
    :returns: A flavour text description string.
    :rtype: str
    """
    descs = {
        "desert": [
            "A vast expanse of rust-colored dunes stretches beneath twin suns.",
            "Windswept plateaus and deep canyons scar the arid surface.",
            "Ancient dry seabeds hint at a once-thriving ocean world.",
        ],
        "tundra": [
            "Endless ice plains glitter under the distant star.",
            "Frozen geysers erupt periodically, spraying crystalline mist.",
            "Subsurface oceans churn beneath kilometers of ice.",
        ],
        "jungle": [
            "Dense canopy teems with bioluminescent life.",
            "Thick vegetation covers every inch of the surface.",
            "The air is thick with spores and the sounds of alien wildlife.",
        ],
        "ocean": [
            "A deep blue world with no landmasses in sight.",
            "Endless storms churn the vast global ocean.",
            "Submerged mountain ranges create shallow archipelagos.",
        ],
        "volcanic": [
            "Rivers of molten rock flow across a perpetually dark surface.",
            "Towering volcanoes belch ash into the thick atmosphere.",
            "The ground trembles constantly with seismic activity.",
        ],
        "barren": [
            "A lifeless grey rock, cratered and silent.",
            "Nothing but dust and rock as far as sensors can detect.",
            "The remains of ancient structures protrude from the regolith.",
        ],
        "gas_giant": [
            "Swirling bands of colorful gas stretch across the horizon.",
            "Massive storms larger than entire planets rage below.",
            "Floating cities of a bygone era drift in the upper atmosphere.",
        ],
        "crystal": [
            "Massive crystalline formations refract light into prismatic displays.",
            "The entire surface seems to be made of translucent minerals.",
            "Strange energy patterns pulse through the crystal lattice.",
        ],
    }
    return rng.choice(descs.get(biome, ["An unremarkable celestial body."]))


def generate_system(rng: random.Random, idx: int, galaxy_rng: random.Random) -> StarSystem:
    """Generate a single star system with all its orbiting bodies.

    Produces a star system with a random position in the galaxy,
    a spectral type, an optional phenomenon, and a randomized set
    of planets, moons, and asteroid belts.

    :param rng: Seeded RNG for system details (names, biomes, etc.).
    :type rng: random.Random
    :param idx: The index of this system in the generation sequence.
    :type idx: int
    :param galaxy_rng: Seeded RNG for system positions.
    :type galaxy_rng: random.Random
    :returns: A fully generated :class:`StarSystem`.
    :rtype: StarSystem
    """
    x = galaxy_rng.uniform(50, GALAXY_WIDTH - 50)
    y = galaxy_rng.uniform(50, GALAXY_HEIGHT - 50)

    sys_id = f"sys_{idx:04d}"
    name = _system_name(rng, idx, x, y)
    star_type = _star_type(rng)
    star_color = STAR_COLORS[star_type]
    phenomenon = _pick_weighted(rng, SYSTEM_PHENOMENA, PHENOMENON_WEIGHTS)

    phenom_descs = {
        "none": "Standard stellar neighborhood.",
        "nebula": "A colourful nebula bathes the system in ethereal light.",
        "asteroid_field": "A dense asteroid field surrounds the system.",
        "binary_star": "Two stars orbit each other in an eternal dance.",
        "pulsar": "A rapidly rotating neutron star sweeps the system with radiation.",
        "black_hole": "A dark singularity lurks at the system's edge.",
        "ancient_gate": "A massive alien structure orbits silently.",
    }
    phenomenon_desc = phenom_descs.get(phenomenon, "A curious phenomenon.")

    system_type = "civilized"
    if phenomenon == "none":
        if star_type in ("G", "K", "F"):
            system_type = rng.choices(
                ["civilized", "agricultural", "frontier"], weights=[40, 30, 30], k=1
            )[0]
        else:
            system_type = rng.choices(
                ["frontier", "civilized"], weights=[60, 40], k=1
            )[0]
    elif phenomenon == "nebula":
        system_type = "nebula"
    elif phenomenon == "asteroid_field":
        system_type = "frontier"
    elif phenomenon == "binary_star":
        system_type = rng.choices(
            ["frontier", "civilized"], weights=[50, 50], k=1
        )[0]
    elif phenomenon in ("pulsar", "black_hole"):
        system_type = "uncharted"
    elif phenomenon == "ancient_gate":
        system_type = "ancient"

    num_bodies = rng.randint(MIN_ORBITALS, min(MAX_ORBITALS, 3 + idx % 5))
    bodies = []
    for b_idx in range(num_bodies):
        body_type = rng.choice(["planet", "planet", "planet", "asteroid_belt", "planet"])
        body_id = f"{sys_id}_b{b_idx}"
        distance = (b_idx + 1) / (num_bodies + 1)
        biome = _biome_for_body(rng, star_type, distance, body_type)
        size = rng.randint(2, 8)
        body_name = _generate_body_name(rng, body_type, b_idx, name)
        desc = _body_description(rng, body_type, biome, star_type)
        poi_count = rng.randint(1, 4) if body_type == "planet" else 1
        body = Body(
            id=body_id, name=body_name, body_type=body_type,
            biome=biome, size=size, distance_from_star=round(distance, 2),
            description=desc, poi_count=poi_count,
            initial_poi_count=poi_count,
        )
        bodies.append(body)

        if body_type == "planet" and size >= 4 and rng.random() < 0.4:
            moon_count = rng.randint(1, 3)
            for m_idx in range(moon_count):
                moon_id = f"{sys_id}_b{b_idx}_m{m_idx}"
                moon_name = _generate_body_name(rng, "moon", m_idx, body_name)
                moon_biome = _biome_for_body(rng, star_type, distance, "moon")
                moon = Body(
                    id=moon_id, name=moon_name, body_type="moon",
                    biome=moon_biome, size=rng.randint(1, 3),
                    distance_from_star=round(distance, 2),
                    description=_body_description(rng, "moon", moon_biome, star_type),
                    poi_count=rng.randint(1, 2),
                )
                bodies.append(moon)

    return StarSystem(
        id=sys_id, name=name, x=x, y=y,
        star_type=star_type, star_color=star_color,
        phenomenon=phenomenon, phenomenon_desc=phenomenon_desc,
        has_trading_station=(phenomenon == "none"),
        bodies=bodies,
        system_type=system_type,
    )


NEIGHBOR_DISTANCE_THRESHOLD = 60

MIN_START_COMPONENT = 3


def system_component_at_range(systems: dict[str, StarSystem], start_id: str, range_ly: int) -> set[str]:
    """Return the set of system ids reachable from ``start_id`` at a jump range.

    Performs a depth-first traversal of the graph formed by systems within
    ``range_ly * 10`` galaxy units of one another, using the same
    10-units-per-light-year convention as :data:`MAX_JUMP_DISTANCE`.

    :param systems: The dictionary of star systems keyed by system ID.
    :type systems: dict[str, StarSystem]
    :param start_id: The system id from which reachability is computed.
    :type start_id: str
    :param range_ly: The jump range in light-years.
    :type range_ly: int
    :returns: The set of system ids reachable from ``start_id``, or an empty
        set if ``start_id`` is not present in ``systems``.
    :rtype: set[str]
    """
    if start_id not in systems:
        return set()
    max_dist = range_ly * 10
    ids = list(systems.keys())
    visited = {start_id}
    stack = [start_id]
    while stack:
        cur = stack.pop()
        for cid in ids:
            if cid in visited:
                continue
            if distance_between(systems[cur], systems[cid]) <= max_dist:
                visited.add(cid)
                stack.append(cid)
    return visited


def select_start_system(systems: dict[str, StarSystem]) -> str:
    """Choose the system id with the largest initial jump-range component.

    Picks the system whose connected component at :data:`INITIAL_JUMP_RANGE`
    is the largest, breaking ties by the lexicographically smallest system id.
    This gives new games the best possible starting pocket without moving any
    system positions.

    :param systems: The dictionary of star systems keyed by system ID.
    :type systems: dict[str, StarSystem]
    :returns: The chosen system id, or ``""`` if ``systems`` is empty.
    :rtype: str
    """
    if not systems:
        return ""
    best_id = ""
    best_size = -1
    for sid in sorted(systems.keys()):
        size = len(system_component_at_range(systems, sid, INITIAL_JUMP_RANGE))
        if size > best_size:
            best_size = size
            best_id = sid
    return best_id


def generate_universe(seed: int, system_count: int = GALAXY_SYSTEM_COUNT) -> tuple[dict[str, StarSystem], list]:
    """Generate the complete galaxy of star systems with lore fragments.

    Creates the specified number of star systems using deterministic,
    seed-based RNGs for layout and details. Ensures every system has
    at least one neighbor within a reasonable distance. A subsequent
    global-connectivity pass guarantees every system is reachable from
    every other at the maximum jump range. Also distributes lore
    fragments across the galaxy.

    :param seed: The universe generation seed for deterministic
        reproducibility.
    :type seed: int
    :param system_count: The number of star systems to generate
        (defaults to ``GALAXY_SYSTEM_COUNT``).
    :type system_count: int
    :returns: A tuple of ``(systems, lore_fragments)`` where
        ``systems`` is a dict mapping system IDs to :class:`StarSystem`
        instances and ``lore_fragments`` is a list of placed
        :class:`LoreFragment` objects.
    :rtype: tuple[dict[str, StarSystem], list]
    """
    galaxy_rng = seeded_random(seed, "galaxy_layout")
    system_rng = seeded_random(seed, "system_detail")

    systems = {}
    for i in range(system_count):
        system = generate_system(system_rng, i, galaxy_rng)
        systems[system.id] = system

    _ensure_connectivity(systems, galaxy_rng)
    _ensure_global_connectivity(systems)
    if not galaxy_is_reachable(systems):
        logger.warning(
            "Galaxy (seed %s) is not globally reachable after connectivity "
            "contraction; generated positions may soft-lock navigation.",
            seed,
        )

    start_id = select_start_system(systems)
    start_component_size = len(system_component_at_range(systems, start_id, INITIAL_JUMP_RANGE))
    if start_component_size < MIN_START_COMPONENT:
        logger.warning(
            "Galaxy (seed %s) best starting pocket at initial jump range has "
            "only %d systems (below %d); navigation may feel constrained.",
            seed,
            start_component_size,
            MIN_START_COMPONENT,
        )

    placement = distribute_lore_fragments(seed, systems)

    lore_fragments = []
    for frags in placement.values():
        lore_fragments.extend(frags)

    return systems, lore_fragments


def _ensure_connectivity(systems: dict[str, StarSystem], rng: random.Random) -> None:
    """Ensure every star system has at least one neighbor nearby.

    Uses a multi-pass approach: each pass detects isolated systems and moves
    them toward their closest neighbor until every system has at least one
    neighbor within NEIGHBOR_DISTANCE_THRESHOLD. A maximum iteration limit
    prevents infinite loops.

    :param systems: The dictionary of star systems keyed by system ID.
    :type systems: dict[str, StarSystem]
    :param rng: The seeded random number generator.
    :type rng: random.Random
    """
    max_iters = 100

    def _find_and_fix_isolated(sys_list: list[StarSystem]) -> bool:
        """Run one pass: find isolated systems and fix them.

        :returns: ``True`` if any fixes were applied, ``False`` otherwise.
        :rtype: bool
        """
        fixed = False

        for i, system in enumerate(sys_list):
            has_neighbor = False
            for j, other in enumerate(sys_list):
                if i == j:
                    continue
                d = distance_between(system, other)
                if d <= NEIGHBOR_DISTANCE_THRESHOLD:
                    has_neighbor = True
                    break
            if not has_neighbor:
                closest_idx = None
                closest_dist = float("inf")
                for j, other in enumerate(sys_list):
                    if i == j:
                        continue
                    d = distance_between(system, other)
                    if d < closest_dist:
                        closest_dist = d
                        closest_idx = j
                if closest_idx is not None:
                    target = sys_list[closest_idx]
                    if closest_dist < 1e-9:  # pragma: no cover
                        # Systems are at the same coordinates; nudge in a random direction
                        angle = rng.uniform(0, 2 * math.pi)
                        system.x += math.cos(angle) * 10
                        system.y += math.sin(angle) * 10
                        system.x = max(50, min(GALAXY_WIDTH - 50, system.x))
                        system.y = max(50, min(GALAXY_HEIGHT - 50, system.y))
                        fixed = True
                        continue
                    # Move the isolated system toward its neighbor
                    ratio = (NEIGHBOR_DISTANCE_THRESHOLD - 5) / closest_dist
                    new_x = system.x + (target.x - system.x) * ratio
                    new_y = system.y + (target.y - system.y) * ratio
                    system.x = max(50, min(GALAXY_WIDTH - 50, new_x))
                    system.y = max(50, min(GALAXY_HEIGHT - 50, new_y))
                    fixed = True

        return fixed

    for _ in range(max_iters):
        sys_list = list(systems.values())
        if not _find_and_fix_isolated(sys_list):
            break
    else:
        # max_iters exhausted; check if any systems are still isolated
        for system in systems.values():
            has_neighbor = any(
                distance_between(system, other) <= NEIGHBOR_DISTANCE_THRESHOLD
                for other in systems.values()
                if other.id != system.id
            )
            if not has_neighbor:
                # Fallback: move directly to within threshold distance of closest neighbor
                closest_id = None
                closest_dist = float("inf")
                for other in systems.values():
                    if other.id == system.id:
                        continue
                    d = distance_between(system, other)
                    if d < closest_dist:
                        closest_dist = d
                        closest_id = other.id
                if closest_id is not None:
                    target = systems[closest_id]
                    # Move to exactly (NEIGHBOR_DISTANCE_THRESHOLD - 5) away from target
                    dx = system.x - target.x
                    dy = system.y - target.y
                    dist = math.sqrt(dx * dx + dy * dy)
                    if dist > 0:
                        target_dist = NEIGHBOR_DISTANCE_THRESHOLD - 5
                        system.x = target.x + (dx / dist) * target_dist
                        system.y = target.y + (dy / dist) * target_dist
                        system.x = max(50, min(GALAXY_WIDTH - 50, system.x))
                        system.y = max(50, min(GALAXY_HEIGHT - 50, system.y))
                    logger.warning(
                        f"System {system.id} ({system.name}) was isolated after "
                        f"{max_iters} iterations; fallback repositioning applied."
                    )


def _ensure_global_connectivity(systems: dict[str, StarSystem]) -> None:
    """Guarantee the galaxy is fully connected at the maximum jump range.

    :func:`_ensure_connectivity` only guarantees every system has a single
    neighbor within :data:`NEIGHBOR_DISTANCE_THRESHOLD` (6 LY), which is not
    enough to make the entire galaxy reachable from the starting system at the
    maximum jump range (``MAX_JUMP_RANGE`` LY == ``MAX_JUMP_DISTANCE`` galaxy
    units). This function contracts over-long edges in a minimum spanning tree
    so that every system is reachable from every other via a chain of jumps
    each within ``MAX_JUMP_DISTANCE`` units.

    :param systems: The dictionary of star systems keyed by system ID.
    :type systems: dict[str, StarSystem]
    """
    if len(systems) < 2:
        return

    margin = MAX_JUMP_DISTANCE - 5
    max_iters = 10000
    ids = list(systems.keys())

    def _prim_mst_edges() -> list[tuple[str, str, float]]:
        """Return the MST edges as ``(parent_id, child_id, distance)`` tuples."""
        n = len(ids)
        dist = [[0.0] * n for _ in range(n)]
        for i in range(n):
            si = systems[ids[i]]
            for j in range(i + 1, n):
                d = distance_between(si, systems[ids[j]])
                dist[i][j] = d
                dist[j][i] = d

        in_tree = [False] * n
        key = [float("inf")] * n
        parent = [-1] * n
        key[0] = 0.0
        edges: list[tuple[str, str, float]] = []
        for _ in range(n):
            u = -1
            best = float("inf")
            for i in range(n):
                if not in_tree[i] and key[i] < best:
                    best = key[i]
                    u = i
            if u == -1:
                break  # pragma: no cover
            in_tree[u] = True
            if parent[u] != -1:
                edges.append((ids[parent[u]], ids[u], key[u]))
            for v in range(n):
                if not in_tree[v] and dist[u][v] < key[v]:
                    key[v] = dist[u][v]
                    parent[v] = u
        return edges

    for _ in range(max_iters):
        edges = _prim_mst_edges()
        over = [e for e in edges if e[2] > MAX_JUMP_DISTANCE]
        if not over:
            _ensure_min_degree(systems)
            return
        u_id, v_id, _edge_len = max(over, key=lambda e: e[2])

        adj: dict[str, list[str]] = {sid: [] for sid in ids}
        for p, c, _d in edges:
            adj[p].append(c)
            adj[c].append(p)

        subtree: set[str] = {v_id}
        stack = [v_id]
        while stack:
            node = stack.pop()
            for nbr in adj[node]:
                if nbr == u_id or nbr in subtree:
                    continue
                subtree.add(nbr)
                stack.append(nbr)

        u = systems[u_id]
        v = systems[v_id]
        dx = v.x - u.x
        dy = v.y - u.y
        d = math.sqrt(dx * dx + dy * dy)
        if d < 1e-9:
            continue  # pragma: no cover
        target_x = u.x + (dx / d) * margin
        target_y = u.y + (dy / d) * margin
        delta_x = target_x - v.x
        delta_y = target_y - v.y
        for sid in subtree:
            s = systems[sid]
            s.x = max(50, min(GALAXY_WIDTH - 50, s.x + delta_x))
            s.y = max(50, min(GALAXY_HEIGHT - 50, s.y + delta_y))
    logger.warning(  # pragma: no cover
        "Galaxy connectivity contraction did not converge after %d iterations.",
        max_iters,
    )


def _ensure_min_degree(systems: dict[str, StarSystem]) -> None:
    """Attempt to repair contiguous dead-end pockets by pulling degree<2 systems toward a second in-range neighbour.

    ``_ensure_global_connectivity`` only guarantees global reachability, which can
    still leave individual systems as degree-1 "dead-ends" at ``MAX_JUMP_DISTANCE``
    (a system with exactly one in-range neighbour forms a pocket a player cannot
    backtrack out of). This pass iteratively pulls any system whose in-range degree
    is below 2 toward a second neighbour, moving only the leaf systems themselves so
    that global reachability is preserved. The repair is best-effort: it is bounded
    to a fixed number of iterations and may not fully converge, in which case a
    warning is logged. See github-222.

    :param systems: The dictionary of star systems keyed by system ID.
    :type systems: dict[str, StarSystem]
    """
    if len(systems) < 3:
        return
    ids = list(systems.keys())
    margin = MAX_JUMP_DISTANCE - 5
    max_iters = 50

    def _degree(sid: str) -> int:
        """Count how many other systems are within jump range of ``sid``.

        :param sid: The system ID whose in-range degree is being counted.
        :type sid: str
        :returns: The number of other systems within ``MAX_JUMP_DISTANCE`` of ``sid``.
        :rtype: int
        """
        s = systems[sid]
        return sum(
            1 for oid in ids if oid != sid and distance_between(s, systems[oid]) <= MAX_JUMP_DISTANCE
        )

    for _ in range(max_iters):
        low = [sid for sid in ids if _degree(sid) < 2]
        if not low:
            break
        for sid in low:
            s = systems[sid]
            neighbours = sorted(
                (distance_between(s, systems[oid]), oid)
                for oid in ids if oid != sid
            )
            if not neighbours:
                continue  # pragma: no cover
            primary_id = neighbours[0][1]
            primary = systems[primary_id]
            candidates = sorted(
                (distance_between(primary, systems[oid]), oid)
                for oid in ids if oid not in (sid, primary_id)
            )
            target_id = None
            for _d, oid in candidates:
                if distance_between(s, systems[oid]) > MAX_JUMP_DISTANCE:
                    target_id = oid
                    break
            if target_id is None:
                continue  # pragma: no cover
            target = systems[target_id]
            dx = target.x - s.x
            dy = target.y - s.y
            dist = math.hypot(dx, dy)
            if dist < 1e-9:
                continue  # pragma: no cover
            new_x = target.x - (dx / dist) * margin
            new_y = target.y - (dy / dist) * margin
            new_x = max(50, min(GALAXY_WIDTH - 50, new_x))
            new_y = max(50, min(GALAXY_HEIGHT - 50, new_y))
            probe = StarSystem(
                id=s.id,
                name=s.name,
                x=new_x,
                y=new_y,
                star_type=s.star_type,
                star_color=s.star_color,
                phenomenon=s.phenomenon,
                phenomenon_desc=s.phenomenon_desc,
            )
            if distance_between(probe, primary) <= MAX_JUMP_DISTANCE and distance_between(probe, target) <= MAX_JUMP_DISTANCE:
                s.x = new_x
                s.y = new_y

    remaining = sorted(sid for sid in ids if _degree(sid) < 2)
    if remaining:
        logger.warning(
            "Min-degree repair finished with %d system(s) still below in-range "
            "degree 2 at MAX_JUMP_DISTANCE: %s",
            len(remaining),
            remaining,
        )


def galaxy_is_reachable(systems: dict[str, StarSystem]) -> bool:
    """Return whether every system is reachable via jumps of at most ``MAX_JUMP_DISTANCE``.

    :param systems: The dictionary of star systems keyed by system ID.
    :type systems: dict[str, StarSystem]
    :returns: ``True`` if the galaxy is fully connected at the maximum jump
        range, ``False`` otherwise.
    :rtype: bool
    """
    if not systems:
        return True
    ids = list(systems.keys())
    visited = {ids[0]}
    stack = [ids[0]]
    while stack:
        cur = stack.pop()
        for cid in ids:
            if cid in visited:
                continue
            if distance_between(systems[cur], systems[cid]) <= MAX_JUMP_DISTANCE:
                visited.add(cid)
                stack.append(cid)
    return len(visited) == len(ids)


def distance_between(sys1: StarSystem, sys2: StarSystem) -> float:
    """Calculate the Euclidean distance between two star systems.

    :param sys1: The first star system.
    :type sys1: StarSystem
    :param sys2: The second star system.
    :type sys2: StarSystem
    :returns: The straight-line distance in galaxy coordinate units.
    :rtype: float
    """
    dx = sys1.x - sys2.x
    dy = sys1.y - sys2.y
    return math.sqrt(dx * dx + dy * dy)
