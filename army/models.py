from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from sc2.ids.unit_typeid import UnitTypeId
from sc2.position import Point2


ArmyMode = Literal["hold", "regroup", "patrol", "hold_position", "stop", "attack", "retreat"]


@dataclass(frozen=True)
class ArmyGroupIntent:
    name: str
    mode: ArmyMode
    staging_point: Point2
    retreat_point: Point2
    attack_targets: list[Point2]
    size: int | None = None
    unit_types: tuple[UnitTypeId, ...] = ()
    order_cooldown: int = 224
    patrol_points: list[Point2] = field(default_factory=list)


@dataclass(frozen=True)
class ArmyIntent:
    mode: ArmyMode
    staging_point: Point2
    retreat_point: Point2
    attack_targets: list[Point2]
    min_attack_size: int = 30
    retreat_size: int = 10
    home_guard_size: int = 0
    order_cooldown: int = 224
    patrol_points: list[Point2] = field(default_factory=list)
    groups: list[ArmyGroupIntent] = field(default_factory=list)
    control_unassigned: bool = True


@dataclass
class ArmyReport:
    mode: ArmyMode = "regroup"
    army_count: int = 0
    main_force_count: int = 0
    home_guard_count: int = 0
    target: tuple[float, float] | None = None
    last_action: str | None = None
    last_order_iteration: int = -10_000
    groups: dict[str, int] = field(default_factory=dict)
    order_count: int = 0
    skipped_orders: int = 0
    last_skip_reason: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "mode": self.mode,
            "army_count": self.army_count,
            "main_force_count": self.main_force_count,
            "home_guard_count": self.home_guard_count,
            "target": (
                [round(self.target[0], 1), round(self.target[1], 1)]
                if self.target is not None
                else None
            ),
            "last_action": self.last_action,
            "last_order_iteration": self.last_order_iteration,
            "groups": self.groups,
            "order_count": self.order_count,
            "skipped_orders": self.skipped_orders,
            "last_skip_reason": self.last_skip_reason,
        }
