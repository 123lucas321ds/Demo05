from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from sc2 import maps
from sc2.bot_ai import BotAI
from sc2.data import Difficulty, Race, Result
from sc2.ids.unit_typeid import UnitTypeId
from sc2.main import run_game
from sc2.player import Bot, Computer
from sc2.position import Point2

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from army import ArmyGroupIntent, ArmyIntent, TerranArmyController
from macro import MacroGoal, TerranMacroExecutor
from scout import TerranScoutController
from strategy import (
    RunLogAggregator,
    StrategyCoordinator,
    WorldFacts,
)


ARMY_TYPES = {
    UnitTypeId.MARINE,
    UnitTypeId.REAPER,
    UnitTypeId.MARAUDER,
    UnitTypeId.GHOST,
    UnitTypeId.SIEGETANK,
    UnitTypeId.SIEGETANKSIEGED,
    UnitTypeId.HELLION,
    UnitTypeId.HELLIONTANK,
    UnitTypeId.WIDOWMINE,
    UnitTypeId.CYCLONE,
    UnitTypeId.THOR,
    UnitTypeId.VIKINGFIGHTER,
    UnitTypeId.VIKINGASSAULT,
    UnitTypeId.MEDIVAC,
    UnitTypeId.LIBERATOR,
    UnitTypeId.RAVEN,
    UnitTypeId.BANSHEE,
    UnitTypeId.BATTLECRUISER,
}


@dataclass(frozen=True)
class StateMachineConfig:
    version: str = "state_machine_config.v1"
    metadata: dict[str, Any] | None = None
    constants: dict[str, Any] | None = None
    max_workers: int = 50
    max_marines: int = 50
    attack_army_count: int = 30
    retreat_army_count: int = 10
    max_supply_depots: int = 14
    stress_addons: bool = False
    stress_addon_count: int = 3
    macro_plan: list[dict[str, Any]] | None = None
    army_plan: list[dict[str, Any]] | None = None
    scout_plan: dict[str, Any] | None = None
    conditions: dict[str, Any] | None = None
    recovery: dict[str, Any] | None = None
    debug: dict[str, Any] | None = None
    logging: dict[str, Any] | None = None


@dataclass(frozen=True)
class MacroPhase:
    name: str
    goal: MacroGoal
    army_mode: str = "regroup"
    rally: str = "natural"
    transition: dict[str, Any] | None = None
    transitions: list[dict[str, Any]] | None = None
    requires: dict[str, Any] | None = None
    base_goals: dict[str, MacroGoal] | None = None


@dataclass(frozen=True)
class ArmyPhase:
    name: str
    mode: str
    rally: str = "natural"
    transitions: list[dict[str, Any]] | None = None
    home_guard_size: int = 0
    order_cooldown: int = 224
    patrol_points: list[str] | None = None
    groups: list[dict[str, Any]] | None = None
    control_unassigned: bool = True


class SimpleTerranStateMachine(BotAI):
    """Two-base Terran state machine: build base-1 infra → expand →
    mass army → attack at 30 / retreat at 10."""

    def __init__(self, config: StateMachineConfig | None = None) -> None:
        super().__init__()
        self.config = config or StateMachineConfig()
        self.macro_phases = self._load_macro_phases(self.config.macro_plan)
        self.army_phases = self._load_army_phases(self.config.army_plan)
        self.army_phase_index = 0
        self.army_state = self.army_phases[0].name
        self.phase_index = 0
        self.strategy_state = self.macro_phases[0].name
        self._natural_position: Point2 | None = None
        self.attack_targets: list[Point2] = []
        self.current_iteration = 0
        self.last_status_iteration = -10_000
        self.strategy_mode = "OPENING"
        self.facts: WorldFacts | None = None
        self._last_macro_transition_reason: dict[str, object] | None = None
        self._last_army_transition_reason: dict[str, object] | None = None
        self.strategy = StrategyCoordinator(
            self,
            named_conditions=self.config.conditions,
            recovery_config=self.config.recovery,
        )
        self.condition_evaluator = self.strategy.condition_evaluator
        self.recovery_report = self.strategy.recovery_report
        self.scout = TerranScoutController(self, config=self.config.scout_plan)
        self.macro = TerranMacroExecutor(
            self,
            build_anchor=self._main_base_build_anchor,
            depot_wall_positions=self._supply_depot_wall_positions,
            # rally point changes after expansion
            rally_point=lambda: self._current_rally_point(),
            production_anchor=self._production_build_anchor,
            refinery_anchor=self._refinery_build_anchor,
            reserved_worker_tags=lambda: self.scout.reserved_worker_tags,
        )
        self.army = TerranArmyController(
            self,
            reserved_unit_tags=lambda: self.scout.reserved_unit_tags,
        )
        log_config = {**(self.config.debug or {}), **(self.config.logging or {})}
        self.run_log = RunLogAggregator(log_config)

    # ------------------------------------------------------------------
    # Bot lifecycle
    # ------------------------------------------------------------------

    async def on_start(self) -> None:
        self.phase_index = 0
        self.strategy_state = self.macro_phases[0].name
        self.army_phase_index = 0
        self.army_state = self.army_phases[0].name
        enemy_main = self._mirror_point(self.start_location)
        own_natural = await self.get_next_expansion()
        self._natural_position = own_natural
        enemy_natural = self._mirror_point(own_natural) if own_natural else enemy_main
        self.attack_targets = [enemy_main, enemy_natural]
        self.scout.set_targets(enemy_main, enemy_natural)
        self._refresh_facts(0)
        self.macro.set_goal(self._macro_goal())
        self.run_log.start(self, 0)

    async def on_step(self, iteration: int) -> None:
        if not self.townhalls:
            return

        self.current_iteration = iteration
        self._last_macro_transition_reason = None
        self._last_army_transition_reason = None
        await self.distribute_workers()

        await self.scout.tick(iteration)
        self._refresh_facts(iteration)
        self._reconcile_macro_state()
        self.macro.set_goal(self._macro_goal())
        await self.macro.tick(iteration)
        self._advance_macro_state()
        self._refresh_facts(iteration)
        self._reconcile_army_state()
        self._advance_army_state()
        self.army.tick(iteration, self._army_intent())
        self.run_log.observe(self, iteration)
        self._log_status(iteration)

    async def on_end(self, game_result: Result) -> None:
        self.run_log.finalize(self, game_result.name, self.current_iteration)

    # ------------------------------------------------------------------
    # State transitions
    # ------------------------------------------------------------------

    def _refresh_facts(self, iteration: int) -> None:
        self.strategy.refresh_facts(iteration)

    def _derive_strategy_mode(self) -> str:
        if self.scout.intel.rush_detected:
            return "DEFENSIVE"
        if self.phase_index >= len(self.macro_phases):
            return "MACRO_COMPLETE"
        expand_index = self._optional_macro_phase_index("EXPAND_NATURAL")
        if expand_index is not None and self.phase_index >= expand_index:
            return "MACRO"
        return "OPENING"

    def _reconcile_macro_state(self) -> None:
        self.strategy.reconcile_macro_state()

    def _reconcile_army_state(self) -> None:
        self.strategy.reconcile_army_state()

    def _advance_macro_state(self) -> None:
        if self._in_macro_phase():
            next_index = self._matched_macro_transition(self._current_phase())
            if next_index is not None:
                old_state = self.strategy_state
                self.phase_index = next_index
                self.strategy_state = (
                    self._current_phase().name
                    if self._in_macro_phase()
                    else "MACRO_COMPLETE"
                )
                if self._last_macro_transition_reason is not None:
                    self._last_macro_transition_reason["from"] = old_state
                    self._last_macro_transition_reason["to"] = self.strategy_state

    def _advance_army_state(self) -> None:
        for _ in range(max(1, len(self.army_phases))):
            phase = self._current_army_phase()
            transition = self._matched_army_transition(phase)
            if transition is None:
                return
            old_state = self.army_state
            self.army_phase_index = self._army_phase_index_for(transition["next"])
            self.army_state = self._current_army_phase().name
            self._last_army_transition_reason = {
                "type": "transition",
                "from": old_state,
                "to": self.army_state,
                "reason": f"matched army transition to {self.army_state}",
                "condition_trace": [
                    item.to_dict()
                    for item in self.condition_evaluator.last_trace[-12:]
                ],
            }

    # ------------------------------------------------------------------
    # Macro phases
    # ------------------------------------------------------------------

    def _macro_goal(self) -> MacroGoal:
        if self._in_macro_phase():
            return self._current_phase().goal
        return self._sustain_goal()

    def _current_phase(self) -> MacroPhase:
        return self.macro_phases[self.phase_index]

    def _in_macro_phase(self) -> bool:
        return self.phase_index < len(self.macro_phases)

    def _load_macro_phases(self, plan: list[dict[str, Any]] | None) -> list[MacroPhase]:
        if not plan:
            return self._default_macro_phases()

        phases: list[MacroPhase] = []
        for item in plan:
            base_goals = self._load_base_goals(item.get("bases"))
            goal = self._aggregate_base_goals(base_goals) if base_goals else MacroGoal(**item.get("goal", {}))
            phases.append(
                MacroPhase(
                    name=item["name"],
                    goal=goal,
                    army_mode=item.get("army_mode", "regroup"),
                    rally=item.get("rally", "natural"),
                    transition=item.get("transition"),
                    transitions=item.get("transitions"),
                    requires=item.get("requires"),
                    base_goals=base_goals,
                )
            )
        if not phases:
            raise ValueError("macro_plan must contain at least one phase")
        names = {phase.name for phase in phases}
        for phase in phases:
            for transition in phase.transitions or []:
                target = transition.get("next")
                if target == "MACRO_COMPLETE":
                    continue
                if target not in names:
                    raise ValueError(f"macro transition from {phase.name} has unknown next state: {target}")
        return phases

    def _load_base_goals(self, raw_bases: list[dict[str, Any]] | None) -> dict[str, MacroGoal] | None:
        if not raw_bases:
            return None
        base_goals: dict[str, MacroGoal] = {}
        for item in raw_bases:
            base_name = item.get("base")
            if not base_name:
                raise ValueError("Each macro base goal must include a base name")
            base_goals[str(base_name)] = MacroGoal(**item.get("goal", {}))
        return base_goals

    def _aggregate_base_goals(self, base_goals: dict[str, MacroGoal]) -> MacroGoal:
        summed_fields = {
            "scv_count",
            "command_center_count",
            "refinery_count",
            "barracks_count",
            "barracks_tech_labs",
            "barracks_reactors",
            "factory_count",
            "factory_tech_labs",
            "factory_reactors",
            "starport_count",
            "starport_tech_labs",
            "starport_reactors",
            "engineering_bay_count",
            "armory_count",
            "ghost_academy_count",
            "fusion_core_count",
            "bunker_count",
            "missile_turret_count",
            "sensor_tower_count",
            "marine_count",
            "reaper_count",
            "marauder_count",
            "ghost_count",
            "siege_tank_count",
            "hellion_count",
            "hellbat_count",
            "widow_mine_count",
            "cyclone_count",
            "thor_count",
            "viking_count",
            "medivac_count",
            "liberator_count",
            "raven_count",
            "banshee_count",
            "battlecruiser_count",
            "max_supply_depots",
        }
        max_fields = {
            "max_marines",
            "max_reapers",
            "max_marauders",
            "max_ghosts",
            "max_siege_tanks",
            "max_hellions",
            "max_hellbats",
            "max_widow_mines",
            "max_cyclones",
            "max_thors",
            "max_vikings",
            "max_medivacs",
            "max_liberators",
            "max_ravens",
            "max_banshees",
            "max_battlecruisers",
            "supply_buffer",
            "max_actions_per_tick",
            "max_build_actions_per_tick",
            "max_train_actions_per_tick",
            "addon_land_retries",
            "idle_production_watchdog_frames",
        }
        min_fields = {
            "overflow_minerals",
            "overflow_vespene",
        }
        data: dict[str, Any] = {}
        for field_name in MacroGoal.__dataclass_fields__:
            values = [getattr(goal, field_name) for goal in base_goals.values()]
            if field_name in summed_fields:
                data[field_name] = sum(values)
            elif field_name in max_fields:
                data[field_name] = max(values)
            elif field_name in min_fields:
                data[field_name] = min(values)
            elif field_name == "force_addon_relocation":
                data[field_name] = any(values)
            elif field_name == "continuous_production":
                data[field_name] = any(values)
        return MacroGoal(**data)

    def _load_army_phases(self, plan: list[dict[str, Any]] | None) -> list[ArmyPhase]:
        if not plan:
            return self._default_army_phases()

        phases: list[ArmyPhase] = []
        for item in plan:
            transitions = item.get("transitions")
            if transitions is None and item.get("transition") is not None:
                transitions = [item["transition"]]
            phases.append(
                ArmyPhase(
                    name=item["name"],
                    mode=item.get("mode", "regroup"),
                    rally=item.get("rally", "natural"),
                    transitions=transitions,
                    home_guard_size=item.get("home_guard_size", 0),
                    order_cooldown=item.get("order_cooldown", 224),
                    patrol_points=item.get("patrol_points"),
                    groups=item.get("groups"),
                    control_unassigned=item.get("control_unassigned", True),
                )
            )
        if not phases:
            raise ValueError("army_plan must contain at least one phase")
        names = {phase.name for phase in phases}
        for phase in phases:
            for transition in phase.transitions or []:
                target = transition.get("next")
                if target not in names:
                    raise ValueError(f"army transition from {phase.name} has unknown next state: {target}")
        return phases

    def _default_army_phases(self) -> list[ArmyPhase]:
        return [
            ArmyPhase(
                name="HOLD_RAMP",
                mode="hold",
                rally="ramp",
                transitions=[
                    {
                        "next": "REGROUP_NATURAL",
                        "when": {
                            "any": [
                                {"type": "macro_phase_at_least", "name": "EXPAND_NATURAL"},
                                {"type": "macro_complete"},
                            ]
                        },
                    }
                ],
            ),
            ArmyPhase(
                name="REGROUP_NATURAL",
                mode="regroup",
                rally="natural",
                transitions=[
                    {
                        "next": "ATTACK",
                        "when": {
                            "all": [
                                {"type": "army_count_gte", "value": self.config.attack_army_count},
                            ]
                        },
                    }
                ],
            ),
            ArmyPhase(
                name="ATTACK",
                mode="attack",
                rally="natural",
                transitions=[
                    {
                        "next": "RETREAT",
                        "when": {"all": [{"type": "army_count_lt", "value": self.config.retreat_army_count}]},
                    }
                ],
            ),
            ArmyPhase(
                name="RETREAT",
                mode="retreat",
                rally="natural",
                transitions=[
                    {
                        "next": "ATTACK",
                        "when": {"all": [{"type": "army_count_gte", "value": self.config.attack_army_count}]},
                    }
                ],
            ),
        ]

    def _current_army_phase(self) -> ArmyPhase:
        return self.army_phases[self.army_phase_index]

    def _matched_army_transition(self, phase: ArmyPhase) -> dict[str, Any] | None:
        for transition in phase.transitions or []:
            condition = transition.get("when", transition.get("condition", {}))
            if self._evaluate_transition_node(condition, self._macro_goal()):
                return transition
        return None

    def _army_phase_index_for(self, name: str) -> int:
        for index, phase in enumerate(self.army_phases):
            if phase.name == name:
                return index
        raise ValueError(f"Unknown army phase: {name}")

    def _default_macro_phases(self) -> list[MacroPhase]:
        return [
            MacroPhase(
                name="BASE1_OPENING",
                army_mode="hold",
                rally="ramp",
                transition={
                    "any": [
                        {"type": "buildings_ready"},
                        {"type": "minerals_gte", "value": 1000},
                    ]
                },
                goal=MacroGoal(
                    scv_count=18,
                    command_center_count=1,
                    refinery_count=1,
                    barracks_count=1,
                    barracks_reactors=1,
                    factory_count=1,
                    marine_count=3,
                    max_marines=self.config.max_marines,
                    max_supply_depots=8,
                ),
            ),
            MacroPhase(
                name="BASE1_SHAPED",
                army_mode="hold",
                rally="ramp",
                transition={"all": [{"type": "goal_satisfied"}]},
                goal=MacroGoal(
                    scv_count=24,
                    command_center_count=1,
                    refinery_count=2,
                    barracks_count=2,
                    barracks_reactors=2,
                    factory_count=1,
                    factory_tech_labs=1,
                    marine_count=15,
                    max_marines=self.config.max_marines,
                    max_supply_depots=12,
                ),
            ),
            MacroPhase(
                name="EXPAND_NATURAL",
                army_mode="regroup",
                rally="natural",
                transition={"all": [{"type": "goal_satisfied"}]},
                goal=MacroGoal(
                    scv_count=30,
                    command_center_count=2,
                    refinery_count=2,
                    barracks_count=2,
                    barracks_reactors=2,
                    factory_count=1,
                    factory_tech_labs=1,
                    marine_count=15,
                    max_marines=self.config.max_marines,
                    max_supply_depots=14,
                ),
            ),
            MacroPhase(
                name="BASE2_OPENING",
                army_mode="regroup",
                rally="natural",
                transition={"all": [{"type": "goal_satisfied"}]},
                goal=MacroGoal(
                    scv_count=38,
                    command_center_count=2,
                    refinery_count=3,
                    barracks_count=3,
                    barracks_reactors=3,
                    factory_count=2,
                    factory_tech_labs=1,
                    marine_count=18,
                    max_marines=self.config.max_marines,
                    max_supply_depots=18,
                ),
            ),
            MacroPhase(
                name="BASE2_SHAPED",
                army_mode="regroup",
                rally="natural",
                transition={"all": [{"type": "goal_satisfied"}]},
                goal=MacroGoal(
                    scv_count=44,
                    command_center_count=2,
                    refinery_count=4,
                    barracks_count=4,
                    barracks_reactors=4,
                    factory_count=2,
                    factory_tech_labs=2,
                    marine_count=30,
                    max_marines=self.config.max_marines,
                    max_supply_depots=22,
                ),
            ),
        ]

    def _sustain_goal(self) -> MacroGoal:
        return MacroGoal(
            scv_count=self.config.max_workers,
            command_center_count=2,
            refinery_count=4,
            barracks_count=4,
            barracks_reactors=4,
            factory_count=2,
            factory_tech_labs=2,
            marine_count=self.config.max_marines,
            siege_tank_count=8,
            max_marines=self.config.max_marines,
            max_supply_depots=26,
        )

    def _phase_transition_satisfied(self, phase: MacroPhase) -> bool:
        transition = phase.transition or {"all": [{"type": "goal_satisfied"}]}
        return self._evaluate_transition_node(transition, phase.goal, phase)

    def _matched_macro_transition(self, phase: MacroPhase) -> int | None:
        if phase.transitions:
            for transition in phase.transitions:
                condition = transition.get("when", transition.get("condition", {}))
                if self._evaluate_transition_node(condition, phase.goal, phase):
                    self._last_macro_transition_reason = {
                        "type": "transition",
                        "next": transition["next"],
                        "reason": f"matched macro transition to {transition['next']}",
                        "condition_trace": [
                            item.to_dict()
                            for item in self.condition_evaluator.last_trace[-12:]
                        ],
                    }
                    return self._macro_phase_index_for(str(transition["next"]))
            return None
        if self._phase_transition_satisfied(phase):
            next_index = min(self.phase_index + 1, len(self.macro_phases))
            next_name = (
                self.macro_phases[next_index].name
                if next_index < len(self.macro_phases)
                else "MACRO_COMPLETE"
            )
            self._last_macro_transition_reason = {
                "type": "legacy_transition",
                "next": next_name,
                "reason": f"matched legacy macro transition to {next_name}",
                "condition_trace": [
                    item.to_dict()
                    for item in self.condition_evaluator.last_trace[-12:]
                ],
            }
            return min(self.phase_index + 1, len(self.macro_phases))
        return None

    def _macro_phase_available(self, phase: MacroPhase) -> bool:
        if phase.requires is None:
            return True
        return self._evaluate_transition_node(phase.requires, phase.goal, phase)

    def _evaluate_transition_node(
        self,
        node: dict[str, Any],
        goal: MacroGoal,
        phase: MacroPhase | None = None,
    ) -> bool:
        if self.facts is None:
            self._refresh_facts(self.current_iteration)
        assert self.facts is not None
        return self.condition_evaluator.evaluate(
            node,
            self.facts,
            callbacks=self._condition_callbacks(goal, phase),
        )

    def _evaluate_condition(
        self,
        condition: dict[str, Any],
        goal: MacroGoal,
        phase: MacroPhase | None = None,
    ) -> bool:
        if self.facts is None:
            self._refresh_facts(self.current_iteration)
        assert self.facts is not None
        return self.condition_evaluator.evaluate(
            condition,
            self.facts,
            callbacks=self._condition_callbacks(goal, phase),
        )

    def _condition_callbacks(
        self,
        goal: MacroGoal,
        phase: MacroPhase | None = None,
    ) -> dict[str, Any]:
        return {
            "macro_complete": lambda condition: not self._in_macro_phase(),
            "macro_phase": lambda condition: self.strategy_state == condition.get("name"),
            "macro_phase_at_least": lambda condition: self.phase_index
            >= self._macro_phase_index_for(str(condition.get("name"))),
            "army_state": lambda condition: self.army_state == condition.get("name"),
            "goal_satisfied": lambda condition: self.macro.is_goal_satisfied(),
            "macro_goal_satisfied": lambda condition: self.macro.is_goal_satisfied(),
            "buildings_ready": lambda condition: self._phase_buildings_ready(phase, goal),
            "all_buildings_ready": lambda condition: self._phase_buildings_ready(phase, goal),
            "enemy_tech_seen": lambda condition: self._enemy_tech_seen(
                str(condition.get("tech", condition.get("name", "")))
            ),
            "enemy_structure_seen": lambda condition: self._enemy_tech_seen(
                str(condition.get("tech", condition.get("name", "")))
            ),
            "enemy_structure_count_gte": lambda condition: self._enemy_structure_count(condition)
            >= int(condition.get("value", condition.get("amount", 0))),
            "enemy_structure_count_lt": lambda condition: self._enemy_structure_count(condition)
            < int(condition.get("value", condition.get("amount", 0))),
        }

    def _phase_buildings_ready(self, phase: MacroPhase | None, goal: MacroGoal) -> bool:
        if phase is not None and phase.base_goals:
            return self._base_buildings_ready_for_phase(phase)
        return self._buildings_ready_for_goal(goal)

    def _enemy_tech_seen(self, tech_name: str) -> bool:
        if not tech_name:
            return False
        name = tech_name.upper()
        if name in self.scout.intel.known_tech:
            return True
        try:
            unit_type = UnitTypeId[name]
        except KeyError:
            return False
        return self.scout.intel.structure_count(unit_type) > 0

    def _enemy_structure_count(self, condition: dict[str, Any]) -> int:
        raw_name = condition.get("unit_type", condition.get("structure", condition.get("name")))
        if raw_name is None:
            return 0
        try:
            unit_type = UnitTypeId[str(raw_name).upper()]
        except KeyError:
            return 0
        return self.scout.intel.structure_count(unit_type)

    def _enemy_info_iteration(self, target: str) -> int:
        if target in {"enemy_main", "main"}:
            return self.scout.intel.last_scouted_enemy_main_iteration
        if target in {"enemy_army", "army"}:
            return self.scout.intel.last_seen_enemy_army_iteration
        return max(
            self.scout.intel.last_scouted_enemy_natural_iteration,
            self.scout.intel.last_seen_enemy_natural_iteration,
        )

    def _macro_phase_index_for(self, name: str) -> int:
        for index, phase in enumerate(self.macro_phases):
            if phase.name == name:
                return index
        if name == "MACRO_COMPLETE":
            return len(self.macro_phases)
        raise ValueError(f"Unknown macro phase: {name}")

    def _optional_macro_phase_index(self, name: str) -> int | None:
        for index, phase in enumerate(self.macro_phases):
            if phase.name == name:
                return index
        return None

    def _buildings_ready_for_goal(self, goal: MacroGoal) -> bool:
        return (
            self.townhalls.ready.amount >= goal.command_center_count
            and self.structures(UnitTypeId.REFINERY).ready.amount >= goal.refinery_count
            and self.structures(UnitTypeId.BARRACKS).ready.amount >= goal.barracks_count
            and self.structures(UnitTypeId.BARRACKSTECHLAB).ready.amount >= goal.barracks_tech_labs
            and self.structures(UnitTypeId.BARRACKSREACTOR).ready.amount >= goal.barracks_reactors
            and self.structures(UnitTypeId.FACTORY).ready.amount >= goal.factory_count
            and self.structures(UnitTypeId.FACTORYTECHLAB).ready.amount >= goal.factory_tech_labs
            and self.structures(UnitTypeId.FACTORYREACTOR).ready.amount >= goal.factory_reactors
            and self.structures(UnitTypeId.STARPORT).ready.amount >= goal.starport_count
            and self.structures(UnitTypeId.STARPORTTECHLAB).ready.amount >= goal.starport_tech_labs
            and self.structures(UnitTypeId.STARPORTREACTOR).ready.amount >= goal.starport_reactors
            and self.structures(UnitTypeId.ENGINEERINGBAY).ready.amount >= goal.engineering_bay_count
            and self.structures(UnitTypeId.ARMORY).ready.amount >= goal.armory_count
            and self.structures(UnitTypeId.GHOSTACADEMY).ready.amount >= goal.ghost_academy_count
            and self.structures(UnitTypeId.FUSIONCORE).ready.amount >= goal.fusion_core_count
            and self.structures(UnitTypeId.BUNKER).ready.amount >= goal.bunker_count
            and self.structures(UnitTypeId.MISSILETURRET).ready.amount >= goal.missile_turret_count
            and self.structures(UnitTypeId.SENSORTOWER).ready.amount >= goal.sensor_tower_count
        )

    def _goal_satisfied_for(self, goal: MacroGoal) -> bool:
        return (
            self.workers.amount >= goal.scv_count
            and self.townhalls.ready.amount >= goal.command_center_count
            and self._buildings_ready_for_goal(goal)
            and self.units(UnitTypeId.MARINE).amount >= goal.marine_count
            and self.units(UnitTypeId.REAPER).amount >= goal.reaper_count
            and self.units(UnitTypeId.MARAUDER).amount >= goal.marauder_count
            and self.units(UnitTypeId.GHOST).amount >= goal.ghost_count
            and (
                self.units(UnitTypeId.SIEGETANK).amount
                + self.units(UnitTypeId.SIEGETANKSIEGED).amount
            )
            >= goal.siege_tank_count
            and self.units(UnitTypeId.HELLION).amount >= goal.hellion_count
            and self.units(UnitTypeId.HELLIONTANK).amount >= goal.hellbat_count
            and self.units(UnitTypeId.WIDOWMINE).amount >= goal.widow_mine_count
            and self.units(UnitTypeId.CYCLONE).amount >= goal.cyclone_count
            and self.units(UnitTypeId.THOR).amount >= goal.thor_count
            and (
                self.units(UnitTypeId.VIKINGFIGHTER).amount
                + self.units(UnitTypeId.VIKINGASSAULT).amount
            )
            >= goal.viking_count
            and self.units(UnitTypeId.MEDIVAC).amount >= goal.medivac_count
            and self.units(UnitTypeId.LIBERATOR).amount >= goal.liberator_count
            and self.units(UnitTypeId.RAVEN).amount >= goal.raven_count
            and self.units(UnitTypeId.BANSHEE).amount >= goal.banshee_count
            and self.units(UnitTypeId.BATTLECRUISER).amount >= goal.battlecruiser_count
        )

    def _base_buildings_ready_for_phase(self, phase: MacroPhase) -> bool:
        if not phase.base_goals:
            return self._buildings_ready_for_goal(phase.goal)
        return all(
            self._base_buildings_ready(base_name, goal)
            for base_name, goal in phase.base_goals.items()
        )

    def _base_buildings_ready(self, base_name: str, goal: MacroGoal) -> bool:
        return (
            self._base_ready_townhall_count(base_name) >= goal.command_center_count
            and self._base_ready_structure_count(base_name, UnitTypeId.REFINERY) >= goal.refinery_count
            and self._base_ready_structure_count(base_name, UnitTypeId.BARRACKS) >= goal.barracks_count
            and self._base_ready_structure_count(base_name, UnitTypeId.BARRACKSREACTOR) >= goal.barracks_reactors
            and self._base_ready_structure_count(base_name, UnitTypeId.BARRACKSTECHLAB) >= goal.barracks_tech_labs
            and self._base_ready_structure_count(base_name, UnitTypeId.FACTORY) >= goal.factory_count
            and self._base_ready_structure_count(base_name, UnitTypeId.FACTORYTECHLAB) >= goal.factory_tech_labs
            and self._base_ready_structure_count(base_name, UnitTypeId.FACTORYREACTOR) >= goal.factory_reactors
            and self._base_ready_structure_count(base_name, UnitTypeId.STARPORT) >= goal.starport_count
            and self._base_ready_structure_count(base_name, UnitTypeId.STARPORTTECHLAB) >= goal.starport_tech_labs
            and self._base_ready_structure_count(base_name, UnitTypeId.STARPORTREACTOR) >= goal.starport_reactors
            and self._base_ready_structure_count(base_name, UnitTypeId.ENGINEERINGBAY) >= goal.engineering_bay_count
            and self._base_ready_structure_count(base_name, UnitTypeId.ARMORY) >= goal.armory_count
            and self._base_ready_structure_count(base_name, UnitTypeId.GHOSTACADEMY) >= goal.ghost_academy_count
            and self._base_ready_structure_count(base_name, UnitTypeId.FUSIONCORE) >= goal.fusion_core_count
            and self._base_ready_structure_count(base_name, UnitTypeId.BUNKER) >= goal.bunker_count
            and self._base_ready_structure_count(base_name, UnitTypeId.MISSILETURRET) >= goal.missile_turret_count
            and self._base_ready_structure_count(base_name, UnitTypeId.SENSORTOWER) >= goal.sensor_tower_count
        )

    def _current_base_goals(self) -> dict[str, MacroGoal] | None:
        if self._in_macro_phase():
            return self._current_phase().base_goals
        for phase in reversed(self.macro_phases):
            if phase.base_goals:
                return phase.base_goals
        return None

    def _production_build_anchor(self, unit_type: UnitTypeId) -> Point2:
        base_name = self._base_with_structure_deficit(unit_type)
        return self._base_build_anchor(base_name) if base_name else self._main_base_build_anchor()

    def _refinery_build_anchor(self) -> Point2:
        base_name = self._base_with_refinery_deficit()
        return self._base_center(base_name) if base_name else self._main_base_build_anchor()

    def _base_with_structure_deficit(self, unit_type: UnitTypeId) -> str | None:
        base_goals = self._current_base_goals()
        if not base_goals:
            return None
        domain = self._structure_domain(unit_type)
        for base_name, goal in base_goals.items():
            target = self._base_structure_target(goal, unit_type)
            if target <= 0:
                continue
            current = self._base_structure_count(base_name, unit_type)
            pending = self._base_pending_count(base_name, domain, unit_type)
            if current + pending < target:
                return base_name
        return None

    def _base_with_refinery_deficit(self) -> str | None:
        base_goals = self._current_base_goals()
        if not base_goals:
            return None
        for base_name, goal in base_goals.items():
            if goal.refinery_count <= 0:
                continue
            current = self._base_structure_count(base_name, UnitTypeId.REFINERY)
            pending = self._base_pending_count(base_name, "refinery", UnitTypeId.REFINERY)
            if current + pending < goal.refinery_count:
                return base_name
        return None

    def _base_structure_target(self, goal: MacroGoal, unit_type: UnitTypeId) -> int:
        if unit_type == UnitTypeId.BARRACKS:
            return max(goal.barracks_count, goal.barracks_reactors + goal.barracks_tech_labs)
        if unit_type == UnitTypeId.FACTORY:
            return max(goal.factory_count, goal.factory_reactors + goal.factory_tech_labs)
        if unit_type == UnitTypeId.STARPORT:
            return max(goal.starport_count, goal.starport_reactors + goal.starport_tech_labs)
        if unit_type == UnitTypeId.ENGINEERINGBAY:
            return goal.engineering_bay_count
        if unit_type == UnitTypeId.ARMORY:
            return goal.armory_count
        if unit_type == UnitTypeId.GHOSTACADEMY:
            return goal.ghost_academy_count
        if unit_type == UnitTypeId.FUSIONCORE:
            return goal.fusion_core_count
        if unit_type == UnitTypeId.BUNKER:
            return goal.bunker_count
        if unit_type == UnitTypeId.MISSILETURRET:
            return goal.missile_turret_count
        if unit_type == UnitTypeId.SENSORTOWER:
            return goal.sensor_tower_count
        return 0

    def _structure_domain(self, unit_type: UnitTypeId) -> str:
        mapping = {
            UnitTypeId.BARRACKS: "barracks",
            UnitTypeId.FACTORY: "factory",
            UnitTypeId.STARPORT: "starport",
            UnitTypeId.ENGINEERINGBAY: "engineering_bay",
            UnitTypeId.ARMORY: "armory",
            UnitTypeId.GHOSTACADEMY: "ghost_academy",
            UnitTypeId.FUSIONCORE: "fusion_core",
            UnitTypeId.BUNKER: "bunker",
            UnitTypeId.MISSILETURRET: "missile_turret",
            UnitTypeId.SENSORTOWER: "sensor_tower",
        }
        return mapping.get(unit_type, unit_type.name.lower())

    def _base_ready_townhall_count(self, base_name: str) -> int:
        center = self._base_center(base_name)
        return self.townhalls.ready.closer_than(8, center).amount

    def _base_ready_structure_count(self, base_name: str, unit_type: UnitTypeId) -> int:
        center = self._base_center(base_name)
        return self.structures(unit_type).ready.closer_than(16, center).amount

    def _base_structure_count(self, base_name: str, unit_type: UnitTypeId) -> int:
        center = self._base_center(base_name)
        return self.structures(unit_type).closer_than(16, center).amount

    def _base_pending_count(self, base_name: str, domain: str, expected_type: UnitTypeId) -> int:
        center = self._base_center(base_name)
        count = 0
        for action in self.macro.status().get("pending", []):
            if action.get("domain") != domain or action.get("expected_type") != expected_type.name:
                continue
            target_x = action.get("target_x")
            target_y = action.get("target_y")
            if target_x is None or target_y is None:
                continue
            if Point2((target_x, target_y)).distance_to(center) < 16:
                count += 1
        return count

    def _base_center(self, base_name: str | None) -> Point2:
        if base_name == "natural" and self._natural_position is not None:
            return self._natural_position
        if base_name == "main":
            return self.start_location
        if self._natural_position is not None and base_name in {"base2", "second"}:
            return self._natural_position
        return self.start_location

    def _base_build_anchor(self, base_name: str | None) -> Point2:
        if base_name in {"natural", "base2", "second"} and self._natural_position is not None:
            return self._natural_position.towards(self.start_location, 8)
        return self._main_base_build_anchor()

    # ------------------------------------------------------------------
    # Army intent
    # ------------------------------------------------------------------

    def _army_intent(self) -> ArmyIntent:
        phase = self._current_army_phase()

        return ArmyIntent(
            mode=phase.mode,
            staging_point=self._army_point(phase.rally),
            retreat_point=self._retreat_point(),
            attack_targets=self.attack_targets,
            min_attack_size=self.config.attack_army_count,
            retreat_size=self.config.retreat_army_count,
            home_guard_size=phase.home_guard_size,
            order_cooldown=phase.order_cooldown,
            patrol_points=[
                self._army_point(point_name)
                for point_name in phase.patrol_points or []
            ],
            groups=[
                self._army_group_intent(raw_group, phase)
                for raw_group in phase.groups or []
            ],
            control_unassigned=phase.control_unassigned,
        )

    def _army_group_intent(
        self,
        raw_group: dict[str, Any],
        phase: ArmyPhase,
    ) -> ArmyGroupIntent:
        rally = raw_group.get("rally", raw_group.get("point", phase.rally))
        return ArmyGroupIntent(
            name=str(raw_group["name"]),
            mode=raw_group.get("mode", phase.mode),
            staging_point=self._army_point(rally),
            retreat_point=self._retreat_point(),
            attack_targets=self.attack_targets,
            size=raw_group.get("size"),
            unit_types=self._army_unit_types(raw_group.get("unit_types")),
            order_cooldown=raw_group.get("order_cooldown", phase.order_cooldown),
            patrol_points=[
                self._army_point(point_name)
                for point_name in raw_group.get("patrol_points", [])
            ],
        )

    def _army_unit_types(self, raw_unit_types: list[str] | None) -> tuple[UnitTypeId, ...]:
        if not raw_unit_types:
            return ()
        unit_types: list[UnitTypeId] = []
        for raw_name in raw_unit_types:
            name = str(raw_name).upper()
            if name == "TANK":
                unit_types.extend([UnitTypeId.SIEGETANK, UnitTypeId.SIEGETANKSIEGED])
            else:
                unit_types.append(UnitTypeId[name])
        return tuple(unit_types)

    # ------------------------------------------------------------------
    # Rally / retreat points
    # ------------------------------------------------------------------

    def _current_rally_point(self) -> Point2:
        """Rally at ramp during base-1 phase; in front of natural after expansion."""
        return self._army_point(self._current_army_phase().rally)

    def _should_rally_natural(self) -> bool:
        return self._current_army_phase().rally == "natural"

    def _retreat_point(self) -> Point2:
        """Retreat to natural if expanded, otherwise main ramp."""
        if self._natural_position is not None and self.townhalls.ready.amount >= 2:
            return self._natural_front_point()
        return self._ramp_point()

    def _natural_front_point(self) -> Point2:
        if self._natural_position is None:
            return self._ramp_point()
        enemy_reference = self.attack_targets[0] if self.attack_targets else self.game_info.map_center
        return self._natural_position.towards(enemy_reference, 6)

    def _army_point(self, name: str | None) -> Point2:
        point_name = (name or "natural").lower()
        if point_name in {"ramp", "main_ramp"}:
            return self._ramp_point()
        if point_name in {"natural", "natural_front", "base2_front"}:
            return self._natural_front_point()
        if point_name in {"main", "main_base"}:
            return self.start_location
        if point_name in {"enemy_main", "enemy"} and self.attack_targets:
            return self.attack_targets[0]
        if point_name == "enemy_natural" and len(self.attack_targets) > 1:
            return self.attack_targets[1]
        if point_name in {"center", "map_center"}:
            return self.game_info.map_center
        return self._natural_front_point()

    def _ramp_point(self) -> Point2:
        return getattr(self.main_base_ramp, "top_center", self.start_location)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _army_count(self) -> int:
        return self.units.of_type(ARMY_TYPES).amount

    def _log_status(self, iteration: int) -> None:
        if iteration - self.last_status_iteration < 224:
            return
        self.last_status_iteration = iteration
        payload = {
            "iteration": iteration,
            "state": self.strategy_state,
            "army_state": self.army_state,
            "scv": self.workers.amount,
            "marine": self.units(UnitTypeId.MARINE).amount,
            "reaper": self.units(UnitTypeId.REAPER).amount,
            "marauder": self.units(UnitTypeId.MARAUDER).amount,
            "ghost": self.units(UnitTypeId.GHOST).amount,
            "tank": (
                self.units(UnitTypeId.SIEGETANK).amount
                + self.units(UnitTypeId.SIEGETANKSIEGED).amount
            ),
            "hellion": self.units(UnitTypeId.HELLION).amount,
            "hellbat": self.units(UnitTypeId.HELLIONTANK).amount,
            "widow_mine": self.units(UnitTypeId.WIDOWMINE).amount,
            "cyclone": self.units(UnitTypeId.CYCLONE).amount,
            "thor": self.units(UnitTypeId.THOR).amount,
            "viking": (
                self.units(UnitTypeId.VIKINGFIGHTER).amount
                + self.units(UnitTypeId.VIKINGASSAULT).amount
            ),
            "medivac": self.units(UnitTypeId.MEDIVAC).amount,
            "liberator": self.units(UnitTypeId.LIBERATOR).amount,
            "raven": self.units(UnitTypeId.RAVEN).amount,
            "banshee": self.units(UnitTypeId.BANSHEE).amount,
            "battlecruiser": self.units(UnitTypeId.BATTLECRUISER).amount,
            "barracks": self.structures(UnitTypeId.BARRACKS).amount,
            "factory": self.structures(UnitTypeId.FACTORY).amount,
            "starport": self.structures(UnitTypeId.STARPORT).amount,
            "engineering_bay": self.structures(UnitTypeId.ENGINEERINGBAY).amount,
            "armory": self.structures(UnitTypeId.ARMORY).amount,
            "ghost_academy": self.structures(UnitTypeId.GHOSTACADEMY).amount,
            "fusion_core": self.structures(UnitTypeId.FUSIONCORE).amount,
            "bunker": self.structures(UnitTypeId.BUNKER).amount,
            "missile_turret": self.structures(UnitTypeId.MISSILETURRET).amount,
            "sensor_tower": self.structures(UnitTypeId.SENSORTOWER).amount,
            "barracks_techlab": self.structures(UnitTypeId.BARRACKSTECHLAB).amount,
            "barracks_reactor": self.structures(UnitTypeId.BARRACKSREACTOR).amount,
            "factory_techlab": self.structures(UnitTypeId.FACTORYTECHLAB).amount,
            "factory_reactor": self.structures(UnitTypeId.FACTORYREACTOR).amount,
            "starport_techlab": self.structures(UnitTypeId.STARPORTTECHLAB).amount,
            "starport_reactor": self.structures(UnitTypeId.STARPORTREACTOR).amount,
            "townhalls": self.townhalls.amount,
            "macro": self.macro.status(),
            "army": self.army.status(),
            "scout": self.scout.status(),
            "strategy_mode": self.strategy_mode,
            "facts": self.facts.to_dict() if self.facts is not None else None,
            "recovery": self.recovery_report.to_dict(),
            "condition_trace": [
                item.to_dict()
                for item in self.condition_evaluator.last_trace[-12:]
            ],
        }
        self.run_log.sample(self, iteration, payload)

    def _supply_depot_wall_positions(self) -> list[Point2]:
        ramp = self.main_base_ramp
        positions: list[Point2] = []
        if getattr(ramp, "depot_in_middle", None) is not None:
            positions.append(ramp.depot_in_middle)
        positions.extend(
            sorted(ramp.corner_depots, key=lambda p: p.distance_to(self.start_location))
        )
        return positions

    def _main_base_build_anchor(self) -> Point2:
        base = self.townhalls.ready.first.position
        ramp_reference = getattr(self.main_base_ramp, "top_center", None)
        if ramp_reference is None:
            return self.start_location
        return base.towards(ramp_reference, 6)

    def _mirror_point(self, point: Point2) -> Point2:
        area = self.game_info.playable_area
        center_x = area.x + area.width / 2
        center_y = area.y + area.height / 2
        return Point2((2 * center_x - point.x, 2 * center_y - point.y))


# ------------------------------------------------------------------
# CLI
# ------------------------------------------------------------------


def _enum_by_name(enum_type: Any, name: str) -> Any:
    try:
        return enum_type[name]
    except KeyError as exc:
        valid = ", ".join(member.name for member in enum_type)
        raise ValueError(
            f"Unknown {enum_type.__name__} '{name}'. Valid values: {valid}"
        ) from exc


def _load_config(path: Path | None) -> StateMachineConfig:
    if path is None or not path.exists():
        return StateMachineConfig()
    data = json.loads(path.read_text(encoding="utf-8"))
    # Merge constants block into top-level for backward compat
    if "constants" in data and isinstance(data["constants"], dict):
        for key in (
            "max_workers", "max_marines", "attack_army_count",
            "retreat_army_count", "max_supply_depots",
            "stress_addons", "stress_addon_count", "logging",
        ):
            if key in data["constants"] and key not in data:
                data[key] = data["constants"][key]
    return StateMachineConfig(**data)


def _save_result(result_path: Path, payload: dict[str, Any]) -> None:
    result_path.parent.mkdir(parents=True, exist_ok=True)
    if result_path.exists():
        history = json.loads(result_path.read_text(encoding="utf-8"))
    else:
        history = []
    history.append(payload)
    result_path.write_text(json.dumps(history, indent=2), encoding="utf-8")


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _safe_id(value: str) -> str:
    allowed = []
    for char in value:
        allowed.append(char if char.isalnum() or char in {"-", "_"} else "_")
    safe = "".join(allowed).strip("_")
    return safe or "unnamed"


def _default_experiment_id() -> str:
    return "exp_" + datetime.now().strftime("%Y%m%d_%H%M%S")


def _default_run_id() -> str:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"run_{stamp}_{os.getpid()}_{uuid4().hex[:8]}"


def _config_with_logging(
    config: StateMachineConfig,
    *,
    game_dir: Path,
    experiment_id: str,
    config_id: str | None,
    round_id: str | None,
    run_id: str,
    game_index: int,
) -> StateMachineConfig:
    logging_config = {
        **(config.logging or {}),
        "log_dir": game_dir.as_posix(),
        "experiment_id": experiment_id,
        "run_id": run_id,
        "game_index": game_index,
    }
    if config_id is not None:
        logging_config["config_id"] = config_id
    if round_id is not None:
        logging_config["round_id"] = round_id
    return StateMachineConfig(**{**config.__dict__, "logging": logging_config})


def play_one(args: argparse.Namespace, config: StateMachineConfig) -> Result:
    return run_game(
        maps.get(args.map),
        [
            Bot(Race.Terran, SimpleTerranStateMachine(config)),
            Computer(
                _enum_by_name(Race, args.opponent_race),
                _enum_by_name(Difficulty, args.difficulty),
            ),
        ],
        realtime=args.realtime,
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Two-base Terran state-machine bot: 30-attack / 10-retreat."
    )
    parser.add_argument("--map", default="Simple64")
    parser.add_argument("--difficulty", default="VeryEasy")
    parser.add_argument(
        "--opponent-race",
        default="Terran",
        choices=["Terran", "Zerg", "Protoss", "Random"],
    )
    parser.add_argument("--games", type=int, default=2)
    parser.add_argument("--need-consecutive-wins", type=int, default=2)
    parser.add_argument(
        "--config", type=Path, default=Path("bots/configs/base.json")
    )
    parser.add_argument(
        "--results",
        type=Path,
        default=None,
        help="Optional legacy aggregate result path. Defaults to the current run directory.",
    )
    parser.add_argument("--realtime", action="store_true")
    parser.add_argument("--stress-addons", action="store_true")
    parser.add_argument("--stress-addon-count", type=int, default=None)
    parser.add_argument(
        "--log-root",
        type=Path,
        default=Path("results/experiments"),
        help="Root directory for structured per-experiment logs.",
    )
    parser.add_argument(
        "--experiment-id",
        default=None,
        help="Worker experiment id. In config-id workflows this is the round id.",
    )
    parser.add_argument(
        "--config-id",
        default=None,
        help="Long-running experiment/config branch id.",
    )
    parser.add_argument(
        "--round-id",
        default=None,
        help="Workflow round id under config-id.",
    )
    parser.add_argument(
        "--run-id",
        default=None,
        help="Unique run id inside an experiment. Defaults to timestamp/pid/uuid.",
    )
    args = parser.parse_args()

    config = _load_config(args.config)
    if args.stress_addons:
        updates = {"stress_addons": True}
        if args.stress_addon_count is not None:
            updates["stress_addon_count"] = args.stress_addon_count
        config = StateMachineConfig(**{**config.__dict__, **updates})
    experiment_id = _safe_id(args.experiment_id or _default_experiment_id())
    config_id = _safe_id(args.config_id) if args.config_id else None
    round_id = _safe_id(args.round_id) if args.round_id else None
    run_id = _safe_id(args.run_id or _default_run_id())
    run_dir = args.log_root / experiment_id / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    results_path = args.results or (run_dir / "match_results.json")
    _write_json(
        run_dir / "run_metadata.json",
        {
            "experiment_id": experiment_id,
            "config_id": config_id,
            "round_id": round_id,
            "run_id": run_id,
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "pid": os.getpid(),
            "map": args.map,
            "difficulty": args.difficulty,
            "opponent_race": args.opponent_race,
            "games": args.games,
            "need_consecutive_wins": args.need_consecutive_wins,
            "config_path": args.config.as_posix(),
            "results_path": results_path.as_posix(),
            "log_root": args.log_root.as_posix(),
            "base_config": config.__dict__,
        },
    )
    consecutive_wins = 0
    all_results = []

    for game_index in range(1, args.games + 1):
        game_dir = run_dir / f"game_{game_index:03d}"
        game_dir.mkdir(parents=True, exist_ok=True)
        game_config = _config_with_logging(
            config,
            game_dir=game_dir,
            experiment_id=experiment_id,
            config_id=config_id,
            round_id=round_id,
            run_id=run_id,
            game_index=game_index,
        )
        _write_json(game_dir / "config_snapshot.json", game_config.__dict__)
        result = play_one(args, game_config)
        won = result == Result.Victory
        consecutive_wins = consecutive_wins + 1 if won else 0
        payload = {
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "game": game_index,
            "map": args.map,
            "player_race": "Terran",
            "opponent_race": args.opponent_race,
            "difficulty": args.difficulty,
            "experiment_id": experiment_id,
            "config_id": config_id,
            "round_id": round_id,
            "run_id": run_id,
            "log_dir": game_dir.as_posix(),
            "events_path": (game_dir / "events.jsonl").as_posix(),
            "analysis_summary_path": (game_dir / "summary.json").as_posix(),
            "state_machine_config": game_config.__dict__,
            "result": result.name,
            "consecutive_wins": consecutive_wins,
        }
        all_results.append(payload)
        _save_result(results_path, payload)
        print(
            f"MATCH_RESULT game={game_index} result={result.name}"
            f" consecutive_wins={consecutive_wins}",
            flush=True,
        )

        if consecutive_wins >= args.need_consecutive_wins:
            break

    success = consecutive_wins >= args.need_consecutive_wins
    run_summary = {
        "experiment_id": experiment_id,
        "config_id": config_id,
        "round_id": round_id,
        "run_id": run_id,
        "success": success,
        "results": all_results,
    }
    _write_json(run_dir / "run_summary.json", run_summary)
    print(
        "RUN_SUMMARY " + json.dumps(run_summary),
        flush=True,
    )
    raise SystemExit(0 if success else 1)


if __name__ == "__main__":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    main()
