from __future__ import annotations

from typing import Any

from sc2.bot_ai import BotAI
from sc2.ids.unit_typeid import UnitTypeId
from sc2.position import Point2

from scout.models import EnemyIntel, ScoutReport, TECH_STRUCTURES


ENEMY_ARMY_TYPES = {
    UnitTypeId.MARINE,
    UnitTypeId.MARAUDER,
    UnitTypeId.REAPER,
    UnitTypeId.GHOST,
    UnitTypeId.HELLION,
    UnitTypeId.HELLIONTANK,
    UnitTypeId.SIEGETANK,
    UnitTypeId.SIEGETANKSIEGED,
    UnitTypeId.CYCLONE,
    UnitTypeId.THOR,
    UnitTypeId.VIKINGFIGHTER,
    UnitTypeId.VIKINGASSAULT,
    UnitTypeId.MEDIVAC,
    UnitTypeId.LIBERATOR,
    UnitTypeId.BANSHEE,
    UnitTypeId.BATTLECRUISER,
}
ENEMY_WORKER_TYPES = {UnitTypeId.SCV, UnitTypeId.MULE}
ENEMY_TOWNHALL_TYPES = {
    UnitTypeId.COMMANDCENTER,
    UnitTypeId.ORBITALCOMMAND,
    UnitTypeId.PLANETARYFORTRESS,
}
FRIENDLY_ARMY_SCOUT_TYPES = {UnitTypeId.HELLION, UnitTypeId.REAPER, UnitTypeId.MARINE}
SCOUT_ORDER_COOLDOWN = 112
SCOUT_DANGER_RADIUS = 8
SCOUT_INFO_STALE_FRAMES = 2500
ARMY_SCOUT_START_ITERATION = 1800
ARMY_SCOUT_MIN_ARMY = 12


class TerranScoutController:
    """Maintains enemy intel with sparse early-SCV and later army scouting."""

    def __init__(self, bot: BotAI, config: dict[str, Any] | None = None) -> None:
        self.bot = bot
        self.config = config or {}
        self.intel = EnemyIntel()
        self.report = ScoutReport(intel=self.intel)
        self.scout_tag: int | None = None
        self._route: list[Point2] = []
        self._route_index = 0
        self._last_order_iteration = -10_000
        self._scout_assignments = 0
        self._max_scv_scouts = int(self.config.get("max_scv_scouts", 1))
        self._order_cooldown = int(self.config.get("order_cooldown", SCOUT_ORDER_COOLDOWN))
        self._danger_radius = float(self.config.get("danger_radius", SCOUT_DANGER_RADIUS))
        self._info_stale_frames = int(self.config.get("info_stale_frames", SCOUT_INFO_STALE_FRAMES))
        self._army_scout_start_iteration = int(
            self.config.get("army_scout_start_iteration", ARMY_SCOUT_START_ITERATION)
        )
        self._army_scout_min_army = int(
            self.config.get("army_scout_min_army", ARMY_SCOUT_MIN_ARMY)
        )

    @property
    def reserved_worker_tags(self) -> set[int]:
        scout = self._current_scout()
        if scout is None or scout.type_id != UnitTypeId.SCV:
            return set()
        return {scout.tag}

    @property
    def reserved_unit_tags(self) -> set[int]:
        scout = self._current_scout()
        if scout is None or scout.type_id == UnitTypeId.SCV:
            return set()
        return {scout.tag}

    def set_targets(self, enemy_main: Point2, enemy_natural: Point2) -> None:
        self.intel.enemy_main = enemy_main
        self.intel.enemy_natural = enemy_natural
        self._route = [enemy_main, enemy_natural, self.bot.game_info.map_center, enemy_natural]
        self._route_index = 0

    async def tick(self, iteration: int) -> ScoutReport:
        self._refresh_intel(iteration)
        scout = self._current_scout()
        if scout is None:
            self._assign_scout(iteration)
            scout = self._current_scout()

        self.report.scout_tag = self.scout_tag
        self.report.scout_unit_type = scout.type_id.name if scout is not None else None
        if scout is None or not self._route:
            self.report.state = "idle"
            self.report.scout_unit_type = None
            self.report.target = None
            return self.report

        if not self._needs_scout(iteration):
            retreat = self._retreat_point()
            self._issue_move(iteration, scout, retreat, "release")
            self.scout_tag = None
            self.report.scout_tag = None
            self.report.scout_unit_type = None
            self.report.state = "complete"
            self.report.target = (retreat.x, retreat.y)
            return self.report

        target = self._current_target()
        if target is None:
            self.report.state = "idle"
            self.report.target = None
            return self.report

        if self._enemy_near(scout.position, self._danger_radius):
            retreat = self._retreat_point()
            self._issue_move(iteration, scout, retreat, "retreat")
            self.report.state = "retreat"
            self.report.target = (retreat.x, retreat.y)
            return self.report

        if scout.distance_to(target) < 5:
            self._mark_scouted(iteration, target)
            self._route_index = (self._route_index + 1) % len(self._route)
            target = self._current_target()

        if target is not None:
            self._issue_move(iteration, scout, target, "scout")
            self.report.state = "scout"
            self.report.target = (target.x, target.y)
        return self.report

    def status(self) -> dict[str, object]:
        return self.report.to_dict()

    def _refresh_intel(self, iteration: int) -> None:
        enemy_units = self.bot.enemy_units
        enemy_structures = self.bot.enemy_structures

        enemy_army = enemy_units.of_type(ENEMY_ARMY_TYPES)
        enemy_workers = enemy_units.of_type(ENEMY_WORKER_TYPES)
        self.intel.visible_army_count = enemy_army.amount
        self.intel.visible_worker_count = enemy_workers.amount

        if enemy_army:
            self.intel.last_seen_enemy_army_position = enemy_army.center
            self.intel.last_seen_enemy_army_iteration = iteration

        visible_counts: dict[UnitTypeId, int] = {}
        for structure in enemy_structures:
            visible_counts[structure.type_id] = visible_counts.get(structure.type_id, 0) + 1
        self.intel.visible_structure_counts = visible_counts

        for unit_type, count in visible_counts.items():
            self.intel.known_structure_counts[unit_type] = max(
                self.intel.known_structure_counts.get(unit_type, 0),
                count,
            )
            if unit_type in TECH_STRUCTURES:
                self.intel.known_tech.add(unit_type.name)

        if self.intel.enemy_natural is not None:
            natural_townhalls = enemy_structures.of_type(ENEMY_TOWNHALL_TYPES).closer_than(
                8,
                self.intel.enemy_natural,
            )
            if natural_townhalls:
                self.intel.enemy_has_natural = True
                self.intel.last_seen_enemy_natural_iteration = iteration

        main = self.bot.start_location
        natural = self._own_natural_reference()
        self.intel.enemy_army_near_main = bool(enemy_army.closer_than(20, main))
        self.intel.enemy_army_near_natural = bool(enemy_army.closer_than(20, natural))
        self.intel.rush_detected = (
            self.intel.enemy_army_near_main
            or self.intel.enemy_army_near_natural
            or (iteration < 3000 and enemy_army.amount >= 6 and enemy_army.closer_than(35, main))
        )

    def _assign_scout(self, iteration: int) -> None:
        if not self._needs_scout(iteration):
            return
        scout = self._select_army_scout(iteration)
        if scout is None:
            scout = self._select_worker_scout(iteration)
        if scout is None:
            return
        self.scout_tag = scout.tag
        if scout.type_id == UnitTypeId.SCV:
            self._scout_assignments += 1
        self.report.last_action = f"assign {scout.type_id.name} scout"

    def _select_worker_scout(self, iteration: int):
        if self._scout_assignments >= self._max_scv_scouts:
            return None
        if iteration < 160 or self.bot.workers.amount < 12:
            return None
        reserved = self.reserved_worker_tags
        candidates = self.bot.workers.filter(lambda worker: worker.tag not in reserved)
        if not candidates:
            return None
        return candidates.sorted_by_distance_to(self.bot.start_location).first

    def _select_army_scout(self, iteration: int):
        if iteration < self._army_scout_start_iteration:
            return None
        army = self.bot.units.of_type(FRIENDLY_ARMY_SCOUT_TYPES)
        if army.amount < self._army_scout_min_army:
            return None
        reserved = self.reserved_unit_tags
        candidates = army.filter(lambda unit: unit.tag not in reserved)
        if not candidates:
            return None
        hellions = candidates(UnitTypeId.HELLION)
        if hellions:
            return hellions.sorted_by_distance_to(self._retreat_point()).first
        reapers = candidates(UnitTypeId.REAPER)
        if reapers:
            return reapers.sorted_by_distance_to(self._retreat_point()).first
        return candidates(UnitTypeId.MARINE).sorted_by_distance_to(self._retreat_point()).first

    def _needs_scout(self, iteration: int) -> bool:
        main_stale = (
            iteration - self.intel.last_scouted_enemy_main_iteration
            >= self._info_stale_frames
        )
        natural_stale = (
            iteration - self.intel.last_scouted_enemy_natural_iteration
            >= self._info_stale_frames
        )
        if self.intel.last_scouted_enemy_main_iteration < 0:
            return True
        if self.intel.last_scouted_enemy_natural_iteration < 0:
            return True
        return main_stale or natural_stale

    def _current_scout(self):
        if self.scout_tag is None:
            return None
        scout = self.bot.workers.find_by_tag(self.scout_tag)
        if scout is None:
            scout = self.bot.units.find_by_tag(self.scout_tag)
        if scout is None:
            self.scout_tag = None
        return scout

    def _current_target(self) -> Point2 | None:
        if not self._route:
            return None
        return self._route[self._route_index % len(self._route)]

    def _issue_move(self, iteration: int, scout, target: Point2, action: str) -> None:
        if iteration - self._last_order_iteration < self._order_cooldown and not scout.is_idle:
            return
        scout.move(target)
        self._last_order_iteration = iteration
        self.report.last_order_iteration = iteration
        self.report.last_action = f"{action} {scout.type_id.name}"

    def _enemy_near(self, point: Point2, distance: float) -> bool:
        return bool(self.bot.enemy_units.of_type(ENEMY_ARMY_TYPES).closer_than(distance, point))

    def _retreat_point(self) -> Point2:
        ramp = getattr(self.bot.main_base_ramp, "top_center", self.bot.start_location)
        return ramp

    def _own_natural_reference(self) -> Point2:
        if self.intel.enemy_natural is None or self.intel.enemy_main is None:
            return self.bot.start_location
        return self._mirror_point(self.intel.enemy_natural)

    def _mirror_point(self, point: Point2) -> Point2:
        area = self.bot.game_info.playable_area
        center_x = area.x + area.width / 2
        center_y = area.y + area.height / 2
        return Point2((2 * center_x - point.x, 2 * center_y - point.y))

    def _mark_scouted(self, iteration: int, target: Point2) -> None:
        if self.intel.enemy_main is not None and target.distance_to(self.intel.enemy_main) < 8:
            self.intel.last_scouted_enemy_main_iteration = iteration
        if self.intel.enemy_natural is not None and target.distance_to(self.intel.enemy_natural) < 8:
            self.intel.last_scouted_enemy_natural_iteration = iteration
