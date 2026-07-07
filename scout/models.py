from __future__ import annotations

from dataclasses import dataclass, field

from sc2.ids.unit_typeid import UnitTypeId
from sc2.position import Point2


TECH_STRUCTURES = {
    UnitTypeId.BARRACKS,
    UnitTypeId.BARRACKSTECHLAB,
    UnitTypeId.BARRACKSREACTOR,
    UnitTypeId.FACTORY,
    UnitTypeId.FACTORYTECHLAB,
    UnitTypeId.FACTORYREACTOR,
    UnitTypeId.STARPORT,
    UnitTypeId.STARPORTTECHLAB,
    UnitTypeId.STARPORTREACTOR,
    UnitTypeId.ENGINEERINGBAY,
    UnitTypeId.ARMORY,
    UnitTypeId.GHOSTACADEMY,
}


@dataclass
class EnemyIntel:
    enemy_main: Point2 | None = None
    enemy_natural: Point2 | None = None
    visible_army_count: int = 0
    visible_worker_count: int = 0
    visible_structure_counts: dict[UnitTypeId, int] = field(default_factory=dict)
    known_structure_counts: dict[UnitTypeId, int] = field(default_factory=dict)
    known_tech: set[str] = field(default_factory=set)
    enemy_has_natural: bool = False
    enemy_army_near_main: bool = False
    enemy_army_near_natural: bool = False
    rush_detected: bool = False
    last_seen_enemy_army_position: Point2 | None = None
    last_seen_enemy_army_iteration: int = -10_000
    last_seen_enemy_natural_iteration: int = -10_000
    last_scouted_enemy_main_iteration: int = -10_000
    last_scouted_enemy_natural_iteration: int = -10_000

    def structure_count(self, unit_type: UnitTypeId, *, known: bool = True) -> int:
        counts = self.known_structure_counts if known else self.visible_structure_counts
        return counts.get(unit_type, 0)

    def tech_seen(self, tech_name: str) -> bool:
        return tech_name.upper() in self.known_tech

    def to_dict(self) -> dict[str, object]:
        return {
            "visible_army_count": self.visible_army_count,
            "visible_worker_count": self.visible_worker_count,
            "known_structures": {
                unit_type.name: count
                for unit_type, count in sorted(
                    self.known_structure_counts.items(),
                    key=lambda item: item[0].name,
                )
            },
            "known_tech": sorted(self.known_tech),
            "enemy_has_natural": self.enemy_has_natural,
            "enemy_army_near_main": self.enemy_army_near_main,
            "enemy_army_near_natural": self.enemy_army_near_natural,
            "rush_detected": self.rush_detected,
            "last_seen_enemy_army_position": (
                [
                    round(self.last_seen_enemy_army_position.x, 1),
                    round(self.last_seen_enemy_army_position.y, 1),
                ]
                if self.last_seen_enemy_army_position is not None
                else None
            ),
            "last_seen_enemy_army_iteration": self.last_seen_enemy_army_iteration,
            "last_seen_enemy_natural_iteration": self.last_seen_enemy_natural_iteration,
            "last_scouted_enemy_main_iteration": self.last_scouted_enemy_main_iteration,
            "last_scouted_enemy_natural_iteration": self.last_scouted_enemy_natural_iteration,
        }


@dataclass
class ScoutReport:
    state: str = "idle"
    scout_tag: int | None = None
    scout_unit_type: str | None = None
    target: tuple[float, float] | None = None
    last_action: str | None = None
    last_order_iteration: int = -10_000
    intel: EnemyIntel = field(default_factory=EnemyIntel)

    def to_dict(self) -> dict[str, object]:
        return {
            "state": self.state,
            "scout_tag": self.scout_tag,
            "scout_unit_type": self.scout_unit_type,
            "target": (
                [round(self.target[0], 1), round(self.target[1], 1)]
                if self.target is not None
                else None
            ),
            "last_action": self.last_action,
            "last_order_iteration": self.last_order_iteration,
            "intel": self.intel.to_dict(),
        }
