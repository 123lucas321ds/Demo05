from __future__ import annotations

from typing import Callable

from sc2.bot_ai import BotAI
from sc2.ids.ability_id import AbilityId
from sc2.ids.unit_typeid import UnitTypeId
from sc2.position import Point2

from army.models import ArmyGroupIntent, ArmyIntent, ArmyReport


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
MOBILE_ARMY_TYPES = {
    UnitTypeId.MARINE,
    UnitTypeId.REAPER,
    UnitTypeId.MARAUDER,
    UnitTypeId.GHOST,
    UnitTypeId.SIEGETANK,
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
TANK_TYPES = {UnitTypeId.SIEGETANK, UnitTypeId.SIEGETANKSIEGED}
SIEGE_RANGE = 13
STAGING_RADIUS = 4


class TerranArmyController:
    """Controls army assignment, staging, attack, and retreat.

    This executor intentionally does not train units or manage buildings. The
    strategic state machine supplies intent; this class turns existing army
    units into sparse, non-spammy orders.
    """

    def __init__(
        self,
        bot: BotAI,
        *,
        reserved_unit_tags: Callable[[], set[int]] | None = None,
    ) -> None:
        self.bot = bot
        self.reserved_unit_tags = reserved_unit_tags
        self.report = ArmyReport()
        self._attack_target_index = 0
        self._last_group_orders: dict[str, tuple[str, tuple[int, int], int]] = {}
        self._last_unit_order_iteration: dict[int, int] = {}

    def tick(self, iteration: int, intent: ArmyIntent) -> ArmyReport:
        army = self.bot.units.of_type(ARMY_TYPES)
        reserved = self.reserved_unit_tags() if self.reserved_unit_tags is not None else set()
        if reserved:
            army = army.filter(lambda unit: unit.tag not in reserved)
        self.report.mode = intent.mode
        self.report.army_count = army.amount
        self.report.home_guard_count = 0
        self.report.main_force_count = army.amount
        self.report.groups = {}
        self.report.order_count = 0
        self.report.skipped_orders = 0
        self.report.last_skip_reason = None
        target = self._target_for_intent(intent, army.center if army else intent.staging_point)
        self.report.target = self._target_tuple(target)

        if not army:
            return self.report

        if intent.groups:
            self._execute_group_intents(iteration, army, intent)
            return self.report

        home_guard, main_force = self._split_forces(intent, army)
        self.report.home_guard_count = home_guard.amount
        self.report.main_force_count = main_force.amount

        if home_guard:
            self._stage_force(iteration, home_guard, intent.staging_point, intent, "HOME_GUARD")

        self._execute_mode(iteration, main_force, intent.mode, target, intent, "MAIN")

        return self.report

    def status(self) -> dict[str, object]:
        return self.report.to_dict()

    def _split_forces(self, intent: ArmyIntent, army):
        if intent.home_guard_size <= 0 or intent.mode != "attack":
            return army.take(0), army
        home_guard = army.sorted_by_distance_to(intent.staging_point).take(intent.home_guard_size)
        home_tags = {unit.tag for unit in home_guard}
        main_force = army.filter(lambda unit: unit.tag not in home_tags)
        return home_guard, main_force

    def _execute_group_intents(
        self,
        iteration: int,
        army,
        intent: ArmyIntent,
    ) -> None:
        unassigned = army
        main_count = 0
        home_guard_count = 0

        for group in intent.groups:
            candidates = self._candidates_for_group(unassigned, group)
            force = self._select_group_force(candidates, group)
            self.report.groups[group.name] = force.amount
            if not force:
                continue

            tags = {unit.tag for unit in force}
            unassigned = unassigned.filter(lambda unit: unit.tag not in tags)
            if self._is_guard_group(group):
                home_guard_count += force.amount
            else:
                main_count += force.amount

            target = self._target_for_intent(group, force.center)
            self._execute_mode(iteration, force, group.mode, target, group, group.name)

        if unassigned and intent.control_unassigned:
            target = self._target_for_intent(intent, unassigned.center)
            self.report.groups["UNASSIGNED"] = unassigned.amount
            main_count += unassigned.amount
            self._execute_mode(iteration, unassigned, intent.mode, target, intent, "UNASSIGNED")
        elif unassigned:
            self.report.groups["UNASSIGNED"] = unassigned.amount

        self.report.home_guard_count = home_guard_count
        self.report.main_force_count = main_count

    def _execute_mode(
        self,
        iteration: int,
        force,
        mode: str,
        target: Point2 | None,
        intent: ArmyIntent | ArmyGroupIntent,
        group_name: str,
    ) -> None:
        if not force:
            return
        if mode == "attack" and target is not None:
            self._attack_force(iteration, force, target, intent, group_name)
        elif mode == "retreat":
            self._retreat_force(iteration, force, intent.retreat_point, intent, group_name)
        elif mode == "patrol":
            self._patrol_force(iteration, force, intent, group_name)
        elif mode == "hold_position":
            self._hold_position_force(iteration, force, intent.staging_point, intent, group_name)
        elif mode == "stop":
            self._stop_force(iteration, force, intent.staging_point, intent, group_name)
        else:
            self._stage_force(iteration, force, intent.staging_point, intent, group_name)

    def _candidates_for_group(self, unassigned, group: ArmyGroupIntent):
        if not group.unit_types:
            return unassigned
        return unassigned.filter(lambda unit: unit.type_id in group.unit_types)

    def _select_group_force(self, candidates, group: ArmyGroupIntent):
        if not candidates or group.size is None:
            return candidates
        return candidates.sorted_by_distance_to(group.staging_point).take(group.size)

    def _is_guard_group(self, group: ArmyGroupIntent) -> bool:
        return (
            "guard" in group.name.lower()
            or group.mode in {"hold", "hold_position", "patrol"}
        )

    def _target_for_intent(
        self,
        intent: ArmyIntent | ArmyGroupIntent,
        force_center: Point2,
    ) -> Point2 | None:
        if intent.mode != "attack":
            return intent.retreat_point if intent.mode == "retreat" else intent.staging_point
        if self.bot.enemy_structures:
            return self.bot.enemy_structures.closest_to(force_center).position
        if self.bot.enemy_units:
            return self.bot.enemy_units.closest_to(force_center).position
        if not intent.attack_targets:
            return self.bot.game_info.map_center

        self._attack_target_index = min(self._attack_target_index, len(intent.attack_targets) - 1)
        current = intent.attack_targets[self._attack_target_index]
        if (
            force_center.distance_to(current) < 8
            and self._attack_target_index < len(intent.attack_targets) - 1
        ):
            self._attack_target_index += 1
            current = intent.attack_targets[self._attack_target_index]
        return current

    def _attack_force(
        self,
        iteration: int,
        force,
        target: Point2,
        intent: ArmyIntent | ArmyGroupIntent,
        group_name: str,
    ) -> None:
        if not force:
            return

        unsieged_tanks = force(UnitTypeId.SIEGETANK)
        sieged_tanks = force(UnitTypeId.SIEGETANKSIEGED)
        mobile_units = force.of_type(MOBILE_ARMY_TYPES)
        enemies_nearby = self._enemy_near(force.center, SIEGE_RANGE)

        if enemies_nearby or force.center.distance_to(target) <= SIEGE_RANGE:
            self._siege_tanks(iteration, unsieged_tanks)
            mobile_units = mobile_units.not_structure.filter(lambda unit: unit.type_id != UnitTypeId.SIEGETANK)
        else:
            self._unsiege_tanks(iteration, sieged_tanks)

        self._issue_group_order(
            iteration,
            mobile_units,
            "attack",
            target,
            intent,
            lambda unit: unit.attack(target),
            group_name=group_name,
            include_idle_during_cooldown=True,
        )

    def _retreat_force(
        self,
        iteration: int,
        force,
        retreat_point: Point2,
        intent: ArmyIntent | ArmyGroupIntent,
        group_name: str,
    ) -> None:
        if not force:
            return
        self._unsiege_tanks(iteration, force(UnitTypeId.SIEGETANKSIEGED))
        mobile_units = force.of_type(MOBILE_ARMY_TYPES)
        self._issue_group_order(
            iteration,
            mobile_units,
            "retreat",
            retreat_point,
            intent,
            lambda unit: unit.move(retreat_point),
            group_name=group_name,
            include_idle_during_cooldown=True,
        )

    def _stage_force(
        self,
        iteration: int,
        force,
        point: Point2,
        intent: ArmyIntent | ArmyGroupIntent,
        group_name: str,
    ) -> None:
        if not force:
            return

        unsieged_tanks = force(UnitTypeId.SIEGETANK)
        sieged_tanks = force(UnitTypeId.SIEGETANKSIEGED)
        mobile_units = force.of_type(MOBILE_ARMY_TYPES)

        if force.center.distance_to(point) <= STAGING_RADIUS or self._enemy_near(force.center, SIEGE_RANGE):
            self._siege_tanks(iteration, unsieged_tanks)
            mobile_units = mobile_units.filter(lambda unit: unit.type_id != UnitTypeId.SIEGETANK)
        else:
            self._unsiege_tanks(iteration, sieged_tanks)

        movers = mobile_units.filter(lambda unit: unit.distance_to(point) > STAGING_RADIUS)
        self._issue_group_order(
            iteration,
            movers,
            intent.mode,
            point,
            intent,
            lambda unit: unit.move(point),
            group_name=group_name,
            include_idle_during_cooldown=True,
        )

    def _patrol_force(
        self,
        iteration: int,
        force,
        intent: ArmyIntent | ArmyGroupIntent,
        group_name: str,
    ) -> None:
        if not force:
            return

        tank_force = force.filter(lambda unit: unit.type_id in TANK_TYPES)
        mobile_units = force.of_type(MOBILE_ARMY_TYPES).filter(lambda unit: unit.type_id not in TANK_TYPES)
        if tank_force:
            self._stage_force(iteration, tank_force, intent.staging_point, intent, group_name)

        patrol_target = self._patrol_target(force.center, intent)
        self.report.target = self._target_tuple(patrol_target)
        self._issue_group_order(
            iteration,
            mobile_units,
            "patrol",
            patrol_target,
            intent,
            lambda unit: unit.patrol(patrol_target),
            group_name=group_name,
            include_idle_during_cooldown=True,
        )

    def _hold_position_force(
        self,
        iteration: int,
        force,
        point: Point2,
        intent: ArmyIntent | ArmyGroupIntent,
        group_name: str,
    ) -> None:
        if not force:
            return

        self._siege_tanks(iteration, force(UnitTypeId.SIEGETANK))
        mobile_units = force.of_type(MOBILE_ARMY_TYPES).filter(lambda unit: unit.type_id not in TANK_TYPES)
        movers = mobile_units.filter(lambda unit: unit.distance_to(point) > STAGING_RADIUS)
        holders = mobile_units.filter(lambda unit: unit.distance_to(point) <= STAGING_RADIUS)

        self._issue_group_order(
            iteration,
            movers,
            "hold_move",
            point,
            intent,
            lambda unit: unit.move(point),
            group_name=group_name,
            include_idle_during_cooldown=True,
        )
        self._issue_group_order(
            iteration,
            holders,
            "hold_position",
            point,
            intent,
            lambda unit: unit.hold_position(),
            group_name=group_name,
            include_idle_during_cooldown=False,
        )

    def _stop_force(
        self,
        iteration: int,
        force,
        point: Point2,
        intent: ArmyIntent | ArmyGroupIntent,
        group_name: str,
    ) -> None:
        self._issue_group_order(
            iteration,
            force,
            "stop",
            point,
            intent,
            lambda unit: unit.stop(),
            group_name=group_name,
            include_idle_during_cooldown=False,
        )

    def _siege_tanks(self, iteration: int, tanks) -> None:
        for tank in tanks.idle:
            if not self._can_order_unit(tank.tag, iteration, 56):
                continue
            tank(AbilityId.SIEGEMODE_SIEGEMODE)
            self._mark_unit_order(tank.tag, iteration, "siege Tank")

    def _unsiege_tanks(self, iteration: int, tanks) -> None:
        for tank in tanks:
            if not self._can_order_unit(tank.tag, iteration, 56):
                continue
            tank(AbilityId.UNSIEGE_UNSIEGE)
            self._mark_unit_order(tank.tag, iteration, "unsiege Tank")

    def _issue_group_order(
        self,
        iteration: int,
        units,
        mode: str,
        target: Point2,
        intent: ArmyIntent | ArmyGroupIntent,
        command,
        *,
        group_name: str,
        include_idle_during_cooldown: bool,
    ) -> None:
        if not units:
            return

        target_key = self._point_key(target)
        last_order = self._last_group_orders.get(group_name)
        same_group_order = (
            last_order is not None
            and last_order[0] == mode
            and last_order[1] == target_key
            and iteration - last_order[2] < intent.order_cooldown
        )
        if same_group_order:
            if not include_idle_during_cooldown:
                self.report.skipped_orders += units.amount
                self.report.last_skip_reason = f"{group_name}:{mode} group cooldown"
                return
            units = units.idle
            if not units:
                self.report.last_skip_reason = f"{group_name}:{mode} no idle units during cooldown"
                return

        issued = 0
        for unit in units:
            if same_group_order and not unit.is_idle:
                self.report.skipped_orders += 1
                continue
            if not self._can_order_unit(unit.tag, iteration, 24):
                self.report.skipped_orders += 1
                self.report.last_skip_reason = f"{group_name}:{mode} unit cooldown"
                continue
            command(unit)
            self._last_unit_order_iteration[unit.tag] = iteration
            issued += 1

        if issued:
            self._last_group_orders[group_name] = (mode, target_key, iteration)
            self.report.last_order_iteration = iteration
            self.report.last_action = f"{group_name}:{mode} {issued} units"
            self.report.order_count += issued

    def _patrol_target(
        self,
        force_center: Point2,
        intent: ArmyIntent | ArmyGroupIntent,
    ) -> Point2:
        if not intent.patrol_points:
            return intent.staging_point
        return max(intent.patrol_points, key=lambda point: point.distance_to(force_center))

    def _enemy_near(self, point: Point2, distance: float) -> bool:
        return bool(self.bot.enemy_units.closer_than(distance, point))

    def _can_order_unit(self, tag: int, iteration: int, cooldown: int) -> bool:
        return iteration - self._last_unit_order_iteration.get(tag, -10_000) >= cooldown

    def _mark_unit_order(self, tag: int, iteration: int, action: str) -> None:
        self._last_unit_order_iteration[tag] = iteration
        self.report.last_order_iteration = iteration
        self.report.last_action = action

    def _target_tuple(self, target: Point2 | None) -> tuple[float, float] | None:
        if target is None:
            return None
        return (target.x, target.y)

    def _point_key(self, point: Point2) -> tuple[int, int]:
        return (round(point.x), round(point.y))
