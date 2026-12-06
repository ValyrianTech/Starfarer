"""
Data models for star systems and celestial bodies.

Defines the :class:`Body` and :class:`StarSystem` dataclasses used to
represent planets, moons, asteroid belts, and their parent star systems
within the procedurally generated galaxy.
"""

from dataclasses import dataclass, field

from backend.config import MAX_EXPLORATION

VALID_SYSTEM_TYPES = frozenset({
    "civilized",
    "agricultural",
    "frontier",
    "nebula",
    "uncharted",
    "ancient",
})


def validate_system_type(system_type: str) -> None:
    """Validate that a system_type is one of the recognized values.

    :param system_type: The system type string to validate.
    :type system_type: str
    :raises ValueError: If the system_type is not in VALID_SYSTEM_TYPES.
    """
    if system_type not in VALID_SYSTEM_TYPES:
        raise ValueError(
            f"Unknown system_type: '{system_type}'. "
            f"Valid types: {', '.join(sorted(VALID_SYSTEM_TYPES))}"
        )


@dataclass
class Body:
    """Represents a celestial body (planet, moon, or asteroid belt).

    Each body has a type, biome, size, distance from its star, a
    descriptive text, a count of points of interest, and an exploration
    flag.
    """

    id: str
    name: str
    body_type: str
    size: int
    distance_from_star: float
    biome: str | None = None
    description: str = ""
    poi_count: int = 0
    initial_poi_count: int = 0
    explored: bool = False
    exploration_count: int = 0
    sub_surface_explored: bool = False
    atmospheric_scan_count: int = 0

    def to_dict(self) -> dict:
        """Serialize the body to a dictionary.

        :returns: A dictionary representation of the body.
        :rtype: dict
        """
        return {
            "id": self.id,
            "name": self.name,
            "body_type": self.body_type,
            "biome": self.biome,
            "size": self.size,
            "distance_from_star": self.distance_from_star,
            "description": self.description,
            "poi_count": 0 if self.exploration_count >= MAX_EXPLORATION else self.poi_count,
            "initial_poi_count": self.initial_poi_count,
            "explored": self.explored,
            "exploration_count": self.exploration_count,
            "sub_surface_explored": self.sub_surface_explored,
            "atmospheric_scan_count": self.atmospheric_scan_count,
            "explorable": self.poi_count > 0 and self.exploration_count < MAX_EXPLORATION,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Body":
        """Deserialize a body from a dictionary.

        Legacy saves may carry a stale ``poi_count`` alongside an
        exhausted exploration budget, so the exploration budget invariant
        (``poi_count == 0`` once ``exploration_count >= MAX_EXPLORATION``)
        is re-applied on load by zeroing ``poi_count`` in that case.

        :param d: The dictionary containing body data.
        :type d: dict
        :returns: A new Body instance.
        :rtype: Body
        """
        body = cls(
            id=d["id"],
            name=d["name"],
            body_type=d["body_type"],
            biome=d.get("biome"),
            size=d["size"],
            distance_from_star=d["distance_from_star"],
            description=d.get("description", ""),
            poi_count=d.get("poi_count", 0),
            initial_poi_count=d.get("initial_poi_count", 0),
            explored=d.get("explored", False),
            exploration_count=d.get("exploration_count", 0),
            sub_surface_explored=d.get("sub_surface_explored", False),
            atmospheric_scan_count=d.get("atmospheric_scan_count", 0),
        )
        if body.exploration_count >= MAX_EXPLORATION and body.poi_count > 0:
            body.poi_count = 0
        return body


@dataclass
class StarSystem:
    """Represents a star system in the procedurally generated galaxy.

    Each system has a position in galaxy space, a spectral type with
    associated color, an optional phenomenon (nebula, pulsar, etc.),
    and a list of orbiting celestial bodies.
    """

    id: str
    name: str
    x: float
    y: float
    star_type: str
    star_color: str
    phenomenon: str
    phenomenon_desc: str
    has_trading_station: bool = False
    bodies: list[Body] = field(default_factory=list)
    visited: bool = False
    scanned: bool = False
    system_type: str = "civilized"

    def to_dict(self) -> dict:
        """Serialize the star system to a dictionary.

        :returns: A dictionary representation of the star system.
        :rtype: dict
        """
        return {
            "id": self.id,
            "name": self.name,
            "x": self.x,
            "y": self.y,
            "star_type": self.star_type,
            "star_color": self.star_color,
            "phenomenon": self.phenomenon,
            "phenomenon_desc": self.phenomenon_desc,
            "has_trading_station": self.has_trading_station,
            "bodies": [b.to_dict() for b in self.bodies],
            "visited": self.visited,
            "scanned": self.scanned,
            "system_type": self.system_type,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "StarSystem":
        """Deserialize a star system from a dictionary.

        :param d: The dictionary containing star system data.
        :type d: dict
        :returns: A new StarSystem instance.
        :rtype: StarSystem
        """
        return cls(
            id=d["id"],
            name=d["name"],
            x=d["x"],
            y=d["y"],
            star_type=d["star_type"],
            star_color=d["star_color"],
            phenomenon=d["phenomenon"],
            phenomenon_desc=d["phenomenon_desc"],
            has_trading_station=d.get("has_trading_station", False),
            bodies=[Body.from_dict(b) for b in d.get("bodies", [])],
            visited=d.get("visited", False),
            scanned=d.get("scanned", False),
            system_type=d.get("system_type", "civilized"),
        )
