from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Literal

from sc2.ids.unit_typeid import UnitTypeId


MacroStatus = Literal["active", "completed", "blocked"]


@dataclass(frozen=True)
class MacroGoal:
    scv_count: int = 0
    command_center_count: int = 0
    refinery_count: int = 0
    barracks_count: int = 0
    barracks_tech_labs: int = 0
    barracks_reactors: int = 0
    factory_count: int = 0
    factory_tech_labs: int = 0
    factory_reactors: int = 0
    starport_count: int = 0
    starport_tech_labs: int = 0
    starport_reactors: int = 0
    engineering_bay_count: int = 0
    armory_count: int = 0
    ghost_academy_count: int = 0
    fusion_core_count: int = 0
    bunker_count: int = 0
    missile_turret_count: int = 0
    sensor_tower_count: int = 0
    marine_count: int = 0
    reaper_count: int = 0
    marauder_count: int = 0
    ghost_count: int = 0
    siege_tank_count: int = 0
    hellion_count: int = 0
    hellbat_count: int = 0
    widow_mine_count: int = 0
    cyclone_count: int = 0
    thor_count: int = 0
    viking_count: int = 0
    medivac_count: int = 0
    liberator_count: int = 0
    raven_count: int = 0
    banshee_count: int = 0
    battlecruiser_count: int = 0
    max_marines: int = 50
    max_reapers: int = 0
    max_marauders: int = 0
    max_ghosts: int = 0
    max_siege_tanks: int = 8
    max_hellions: int = 8
    max_hellbats: int = 0
    max_widow_mines: int = 0
    max_cyclones: int = 0
    max_thors: int = 0
    max_vikings: int = 0
    max_medivacs: int = 0
    max_liberators: int = 0
    max_ravens: int = 0
    max_banshees: int = 0
    max_battlecruisers: int = 0
    max_supply_depots: int = 14
    supply_buffer: int = 5
    max_actions_per_tick: int = 1
    max_build_actions_per_tick: int = 1
    max_train_actions_per_tick: int = 6
    overflow_minerals: int = 600
    overflow_vespene: int = 250
    continuous_production: bool = True
    idle_production_watchdog_frames: int = 224
    addon_land_retries: int = 5
    force_addon_relocation: bool = False

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass
class PendingAction:
    domain: str
    kind: str
    expected_type: UnitTypeId
    issued_iteration: int
    before_count: int
    producer_tag: int | None = None
    worker_tag: int | None = None
    target_tag: int | None = None
    target_x: float | None = None
    target_y: float | None = None
    attempts: int = 1
    status: str = "pending"
    failure_reason: str | None = None

    def age(self, iteration: int) -> int:
        return iteration - self.issued_iteration

    def to_dict(self) -> dict[str, object]:
        data = asdict(self)
        data["expected_type"] = self.expected_type.name
        return data


@dataclass
class MacroReport:
    status: MacroStatus = "active"
    last_action: str | None = None
    blocked_reason: str | None = None
    pending: list[PendingAction] = field(default_factory=list)
    addon_remediation_count: int = 0
    landing_reservations: dict[int, tuple[float, float]] = field(default_factory=dict)
    landing_attempts: dict[int, int] = field(default_factory=dict)
    production_watchdog: dict[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "last_action": self.last_action,
            "blocked_reason": self.blocked_reason,
            "pending": [item.to_dict() for item in self.pending],
            "addon_remediation_count": self.addon_remediation_count,
            "landing_reservations": {
                str(tag): [round(pos[0], 1), round(pos[1], 1)]
                for tag, pos in self.landing_reservations.items()
            },
            "landing_attempts": {str(tag): attempts for tag, attempts in self.landing_attempts.items()},
            "production_watchdog": self.production_watchdog,
        }
