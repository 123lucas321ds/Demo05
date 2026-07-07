from __future__ import annotations

import math
from typing import Callable

from sc2.bot_ai import BotAI
from sc2.ids.ability_id import AbilityId
from sc2.ids.unit_typeid import UnitTypeId
from sc2.position import Point2

from macro.models import MacroGoal, MacroReport, PendingAction


ADDON_OFFSET = (2.5, -0.5)
ADDON_RESERVED_HALF_SIZE = 1.75
PRODUCTION_BUILDINGS = {UnitTypeId.BARRACKS, UnitTypeId.FACTORY, UnitTypeId.STARPORT}
DEPOT_TYPES = {UnitTypeId.SUPPLYDEPOT, UnitTypeId.SUPPLYDEPOTLOWERED}


class TerranMacroExecutor:
    """Converges a simple Terran base toward a desired macro goal.

    This executor has no Agent wakeup path. It keeps confirming pending
    actions and retries failed build/train/addon actions until the goal is
    actually represented in game state.
    """

    def __init__(
        self,
        bot: BotAI,
        *,
        build_anchor: Callable[[], Point2],
        depot_wall_positions: Callable[[], list[Point2]],
        rally_point: Callable[[], Point2],
        production_anchor: Callable[[UnitTypeId], Point2] | None = None,
        refinery_anchor: Callable[[], Point2] | None = None,
        reserved_worker_tags: Callable[[], set[int]] | None = None,
        tick_interval: int = 8,
    ) -> None:
        self.bot = bot
        self.build_anchor = build_anchor
        self.depot_wall_positions = depot_wall_positions
        self.rally_point = rally_point
        self.production_anchor = production_anchor
        self.refinery_anchor = refinery_anchor
        self.reserved_worker_tags = reserved_worker_tags
        self.tick_interval = tick_interval
        self.goal = MacroGoal()
        self.report = MacroReport()
        self._pending: list[PendingAction] = []
        self._last_tick_iteration = -10_000
        self._addon_land_attempts: dict[str, int] = {}
        self._addon_relocate_required: set[str] = set()
        self._addon_preferred_parent: dict[str, int] = {}
        self._landing_targets: dict[int, tuple[Point2, int, str]] = {}
        self._landing_attempts: dict[int, int] = {}
        self._addon_exhausted_parents: dict[str, set[int]] = {}
        self._domain_timeout_count: dict[str, int] = {}
        self._failed_landing_positions: list[tuple[Point2, int, str]] = []
        self._rallied_structures: set[int] = set()
        self._train_ordered_this_tick: set[int] = set()

    def set_goal(self, goal: MacroGoal) -> None:
        if goal == self.goal:
            return
        self.goal = goal
        self.report.status = "active"
        self.report.blocked_reason = None
        self._domain_timeout_count.clear()
        # P1-7: clear addon / landing state so stale records from the
        # previous goal don't contaminate addon placement decisions.
        self._addon_land_attempts.clear()
        self._addon_relocate_required.clear()
        self._addon_preferred_parent.clear()
        self._addon_exhausted_parents.clear()
        self._landing_targets.clear()
        self._landing_attempts.clear()
        self._prune_obsolete_pending()

    async def tick(self, iteration: int) -> MacroReport:
        self._keep_depots_passable()
        self._maintain_rally_points()
        self._refresh_landing_reservations(iteration)
        self._confirm_pending(iteration)
        if iteration - self._last_tick_iteration < self.tick_interval:
            return self._render_report()
        self._last_tick_iteration = iteration

        # P0-1: honour blocked state — skip macro actions when the executor
        # has signalled an unrecoverable condition (no placement, confirmation
        # timeout after retries, etc.).  Maintenance still runs.
        if self.report.status == "blocked":
            return self._render_report()

        self._train_ordered_this_tick.clear()
        build_actions = 0
        action = await self._ensure_supply(iteration)
        if action:
            self.report.last_action = action
            build_actions += 1

        scv_action = await self._ensure_scv(iteration)
        if scv_action:
            self.report.last_action = scv_action

        for ensure in (
            self._ensure_command_center,
            self._ensure_refinery,
            self._ensure_barracks,
            self._ensure_engineering_bay,
            self._ensure_factory,
            self._ensure_starport,
            self._ensure_armory,
            self._ensure_ghost_academy,
            self._ensure_fusion_core,
            self._ensure_bunker,
            self._ensure_missile_turret,
            self._ensure_sensor_tower,
            self._ensure_factory_tech_lab,
            self._ensure_barracks_tech_lab,
            self._ensure_starport_tech_lab,
            self._ensure_barracks_reactor,
            self._ensure_factory_reactor,
            self._ensure_starport_reactor,
        ):
            if build_actions >= self._max_build_actions_per_tick():
                break
            action = await ensure(iteration)
            if action:
                self.report.last_action = action
                build_actions += 1

        train_actions = 0
        for _ in range(max(1, self.goal.max_train_actions_per_tick)):
            action = await self._ensure_required_production(iteration)
            if action is None:
                action = await self._ensure_overflow_production(iteration)
            if action is None:
                break
            self.report.last_action = action
            train_actions += 1

        # Preserve a blocked status set during this tick's ensure calls;
        # otherwise reflect goal satisfaction normally.
        if self.report.status != "blocked":
            self.report.status = "completed" if self.is_goal_satisfied() else "active"
        return self._render_report()

    def is_goal_satisfied(self) -> bool:
        return (
            self.bot.workers.amount >= self.goal.scv_count
            and self.bot.townhalls.ready.amount >= self.goal.command_center_count
            and self._structure_count(UnitTypeId.REFINERY, ready=False) >= self.goal.refinery_count
            and self._structure_count(UnitTypeId.BARRACKS, ready=False) >= self.goal.barracks_count
            and self._structure_count(UnitTypeId.BARRACKSTECHLAB, ready=True) >= self.goal.barracks_tech_labs
            and self._structure_count(UnitTypeId.BARRACKSREACTOR, ready=True) >= self.goal.barracks_reactors
            and self._structure_count(UnitTypeId.FACTORY, ready=False) >= self.goal.factory_count
            and self._structure_count(UnitTypeId.FACTORYTECHLAB, ready=True) >= self.goal.factory_tech_labs
            and self._structure_count(UnitTypeId.FACTORYREACTOR, ready=True) >= self.goal.factory_reactors
            and self._structure_count(UnitTypeId.STARPORT, ready=False) >= self.goal.starport_count
            and self._structure_count(UnitTypeId.STARPORTTECHLAB, ready=True) >= self.goal.starport_tech_labs
            and self._structure_count(UnitTypeId.STARPORTREACTOR, ready=True) >= self.goal.starport_reactors
            and self._structure_count(UnitTypeId.ENGINEERINGBAY, ready=False) >= self.goal.engineering_bay_count
            and self._structure_count(UnitTypeId.ARMORY, ready=False) >= self.goal.armory_count
            and self._structure_count(UnitTypeId.GHOSTACADEMY, ready=False) >= self.goal.ghost_academy_count
            and self._structure_count(UnitTypeId.FUSIONCORE, ready=False) >= self.goal.fusion_core_count
            and self._structure_count(UnitTypeId.BUNKER, ready=False) >= self.goal.bunker_count
            and self._structure_count(UnitTypeId.MISSILETURRET, ready=False) >= self.goal.missile_turret_count
            and self._structure_count(UnitTypeId.SENSORTOWER, ready=False) >= self.goal.sensor_tower_count
            and self.bot.units(UnitTypeId.MARINE).amount >= self.goal.marine_count
            and self.bot.units(UnitTypeId.REAPER).amount >= self.goal.reaper_count
            and self.bot.units(UnitTypeId.MARAUDER).amount >= self.goal.marauder_count
            and self.bot.units(UnitTypeId.GHOST).amount >= self.goal.ghost_count
            and self._tank_count() >= self.goal.siege_tank_count
            and self.bot.units(UnitTypeId.HELLION).amount >= self.goal.hellion_count
            and self.bot.units(UnitTypeId.HELLIONTANK).amount >= self.goal.hellbat_count
            and self.bot.units(UnitTypeId.WIDOWMINE).amount >= self.goal.widow_mine_count
            and self.bot.units(UnitTypeId.CYCLONE).amount >= self.goal.cyclone_count
            and self.bot.units(UnitTypeId.THOR).amount >= self.goal.thor_count
            and self._viking_count() >= self.goal.viking_count
            and self.bot.units(UnitTypeId.MEDIVAC).amount >= self.goal.medivac_count
            and self.bot.units(UnitTypeId.LIBERATOR).amount >= self.goal.liberator_count
            and self.bot.units(UnitTypeId.RAVEN).amount >= self.goal.raven_count
            and self.bot.units(UnitTypeId.BANSHEE).amount >= self.goal.banshee_count
            and self.bot.units(UnitTypeId.BATTLECRUISER).amount >= self.goal.battlecruiser_count
        )

    def status(self) -> dict[str, object]:
        return self._render_report().to_dict()

    async def _ensure_supply(self, iteration: int) -> str | None:
        # P1-6: expand the depot cap when the configured max cannot
        # physically house the target army + workers.
        effective_max = self._effective_max_depots()
        if self._depot_count(include_pending=True) >= effective_max:
            return None
        if self.bot.supply_left > self.goal.supply_buffer and self._depot_count(include_pending=True) > 0:
            return None
        if self._has_pending("supply"):
            return None
        if not self.bot.can_afford(UnitTypeId.SUPPLYDEPOT):
            return None

        if self._depot_count(include_pending=False) < 3:
            for position in self.depot_wall_positions():
                if await self.bot.can_place_single(UnitTypeId.SUPPLYDEPOT, position):
                    return await self._issue_build_at(
                        UnitTypeId.SUPPLYDEPOT,
                        "supply",
                        position,
                        iteration,
                    )
        return await self._issue_build_near(
            UnitTypeId.SUPPLYDEPOT,
            "supply",
            self.build_anchor(),
            iteration,
        )

    async def _ensure_scv(self, iteration: int) -> str | None:
        if self.bot.workers.amount + self._pending_count("scv", UnitTypeId.SCV) >= self.goal.scv_count:
            return None
        # P1-5: when supply is tight and no depot is queued, yield so
        # _ensure_supply can build one before we consume the last headroom.
        if self._supply_critical() and not self._has_pending("supply"):
            return None
        if self.bot.supply_left <= 0 or not self.bot.can_afford(UnitTypeId.SCV):
            return None
        for command_center in self.bot.townhalls.ready.idle:
            before = self.bot.workers.amount
            command_center.train(UnitTypeId.SCV)
            self._pending.append(
                PendingAction("scv", "train", UnitTypeId.SCV, iteration, before, producer_tag=command_center.tag)
            )
            return "train SCV"
        return None

    async def _ensure_command_center(self, iteration: int) -> str | None:
        target = self.goal.command_center_count
        if target <= 0:
            return None
        total = self.bot.townhalls.amount + self._pending_count("command_center", UnitTypeId.COMMANDCENTER)
        if total >= target:
            return None
        if self._has_pending("command_center") or not self.bot.can_afford(UnitTypeId.COMMANDCENTER):
            return None
        position = await self.bot.get_next_expansion()
        if position is None:
            self._block("command_center: no expansion location found")
            return None
        worker = self._select_build_worker(position)
        if worker is None:
            return None
        before = self.bot.townhalls.amount
        worker.build(UnitTypeId.COMMANDCENTER, position)
        self._pending.append(
            PendingAction(
                "command_center",
                "build",
                UnitTypeId.COMMANDCENTER,
                iteration,
                before,
                worker_tag=worker.tag,
                target_x=position.x,
                target_y=position.y,
            )
        )
        return "build CommandCenter"

    async def _ensure_refinery(self, iteration: int) -> str | None:
        total = self._structure_count(UnitTypeId.REFINERY, ready=False) + self._pending_count(
            "refinery", UnitTypeId.REFINERY
        )
        if total >= self.goal.refinery_count:
            return None
        if self._has_pending("refinery") or not self.bot.can_afford(UnitTypeId.REFINERY):
            return None
        if not self.bot.townhalls.ready:
            return None

        pending_geysers = {
            action.target_tag
            for action in self._pending
            if action.domain == "refinery" and action.target_tag is not None
        }
        gas_anchor = self.refinery_anchor() if self.refinery_anchor is not None else self.build_anchor()
        townhalls = self.bot.townhalls.ready.sorted_by_distance_to(gas_anchor)
        for townhall in townhalls:
            geysers = self.bot.vespene_geyser.closer_than(12, townhall)
            for geyser in geysers.sorted_by_distance_to(townhall):
                if geyser.tag in pending_geysers:
                    continue
                if self.bot.structures(UnitTypeId.REFINERY).closer_than(1, geyser).exists:
                    continue
                worker = self._select_build_worker(geyser.position)
                if worker is None:
                    continue
                before = self._structure_count(UnitTypeId.REFINERY, ready=False)
                worker.build(UnitTypeId.REFINERY, geyser)
                self._pending.append(
                    PendingAction(
                        "refinery",
                        "build_gas",
                        UnitTypeId.REFINERY,
                        iteration,
                        before,
                        worker_tag=worker.tag,
                        target_tag=geyser.tag,
                        target_x=geyser.position.x,
                        target_y=geyser.position.y,
                    )
                )
                return "build Refinery"
        return None

    async def _ensure_barracks(self, iteration: int) -> str | None:
        target = (
            self.goal.barracks_count
            + self._extra_parent_target(
                UnitTypeId.BARRACKS,
                UnitTypeId.BARRACKSTECHLAB,
                self.goal.barracks_tech_labs,
            )
            + self._extra_parent_target(
                UnitTypeId.BARRACKS,
                UnitTypeId.BARRACKSREACTOR,
                self.goal.barracks_reactors,
            )
        )
        total = self._production_count_with_flying(UnitTypeId.BARRACKS) + self._pending_count(
            "barracks", UnitTypeId.BARRACKS
        )
        if total >= target:
            return None
        if self._has_pending("barracks") or not self.bot.can_afford(UnitTypeId.BARRACKS):
            return None
        if self._depot_count(include_pending=True) <= 0:
            return None
        return await self._issue_build_near(
            UnitTypeId.BARRACKS,
            "barracks",
            self._production_anchor(UnitTypeId.BARRACKS),
            iteration,
        )

    async def _ensure_factory(self, iteration: int) -> str | None:
        target = (
            self.goal.factory_count
            + self._extra_parent_target(
                UnitTypeId.FACTORY,
                UnitTypeId.FACTORYTECHLAB,
                self.goal.factory_tech_labs,
            )
            + self._extra_parent_target(
                UnitTypeId.FACTORY,
                UnitTypeId.FACTORYREACTOR,
                self.goal.factory_reactors,
            )
        )
        total = self._production_count_with_flying(UnitTypeId.FACTORY) + self._pending_count(
            "factory", UnitTypeId.FACTORY
        )
        if total >= target:
            return None
        if self._has_pending("factory") or not self.bot.can_afford(UnitTypeId.FACTORY):
            return None
        # P1-4: SC2 allows a Factory as soon as *any* Barracks exists
        # (including still-building or flying).  The old check required
        # `.ready`, adding an unnecessary ~65 s serialization delay.
        if (
            self._structure_count(UnitTypeId.BARRACKS, ready=False) == 0
            and not self.bot.structures(UnitTypeId.BARRACKSFLYING).exists
            and self._pending_count("barracks", UnitTypeId.BARRACKS) == 0
        ):
            return None
        return await self._issue_build_near(
            UnitTypeId.FACTORY,
            "factory",
            self._production_anchor(UnitTypeId.FACTORY),
            iteration,
        )

    async def _ensure_starport(self, iteration: int) -> str | None:
        target = (
            self.goal.starport_count
            + self._extra_parent_target(
                UnitTypeId.STARPORT,
                UnitTypeId.STARPORTTECHLAB,
                self.goal.starport_tech_labs,
            )
            + self._extra_parent_target(
                UnitTypeId.STARPORT,
                UnitTypeId.STARPORTREACTOR,
                self.goal.starport_reactors,
            )
        )
        total = self._production_count_with_flying(UnitTypeId.STARPORT) + self._pending_count(
            "starport", UnitTypeId.STARPORT
        )
        if total >= target:
            return None
        if self._has_pending("starport") or not self.bot.can_afford(UnitTypeId.STARPORT):
            return None
        if (
            self._structure_count(UnitTypeId.FACTORY, ready=True) == 0
            and not self.bot.structures(UnitTypeId.FACTORYFLYING).exists
        ):
            return None
        return await self._issue_build_near(
            UnitTypeId.STARPORT,
            "starport",
            self._production_anchor(UnitTypeId.STARPORT),
            iteration,
        )

    async def _ensure_engineering_bay(self, iteration: int) -> str | None:
        return await self._ensure_common_structure(
            iteration,
            domain="engineering_bay",
            building=UnitTypeId.ENGINEERINGBAY,
            target=self.goal.engineering_bay_count,
        )

    async def _ensure_armory(self, iteration: int) -> str | None:
        if self._structure_count(UnitTypeId.FACTORY, ready=True) == 0:
            return None
        return await self._ensure_common_structure(
            iteration,
            domain="armory",
            building=UnitTypeId.ARMORY,
            target=self.goal.armory_count,
        )

    async def _ensure_ghost_academy(self, iteration: int) -> str | None:
        if self._structure_count(UnitTypeId.BARRACKS, ready=True) == 0:
            return None
        return await self._ensure_common_structure(
            iteration,
            domain="ghost_academy",
            building=UnitTypeId.GHOSTACADEMY,
            target=self.goal.ghost_academy_count,
        )

    async def _ensure_fusion_core(self, iteration: int) -> str | None:
        if (
            self._structure_count(UnitTypeId.STARPORT, ready=True) == 0
            and not self.bot.structures(UnitTypeId.STARPORTFLYING).exists
        ):
            return None
        return await self._ensure_common_structure(
            iteration,
            domain="fusion_core",
            building=UnitTypeId.FUSIONCORE,
            target=self.goal.fusion_core_count,
        )

    async def _ensure_bunker(self, iteration: int) -> str | None:
        if self._structure_count(UnitTypeId.BARRACKS, ready=True) == 0:
            return None
        return await self._ensure_common_structure(
            iteration,
            domain="bunker",
            building=UnitTypeId.BUNKER,
            target=self.goal.bunker_count,
        )

    async def _ensure_missile_turret(self, iteration: int) -> str | None:
        if self._structure_count(UnitTypeId.ENGINEERINGBAY, ready=True) == 0:
            return None
        return await self._ensure_common_structure(
            iteration,
            domain="missile_turret",
            building=UnitTypeId.MISSILETURRET,
            target=self.goal.missile_turret_count,
        )

    async def _ensure_sensor_tower(self, iteration: int) -> str | None:
        if self._structure_count(UnitTypeId.ENGINEERINGBAY, ready=True) == 0:
            return None
        return await self._ensure_common_structure(
            iteration,
            domain="sensor_tower",
            building=UnitTypeId.SENSORTOWER,
            target=self.goal.sensor_tower_count,
        )

    async def _ensure_common_structure(
        self,
        iteration: int,
        *,
        domain: str,
        building: UnitTypeId,
        target: int,
    ) -> str | None:
        total = self._structure_count(building, ready=False) + self._pending_count(domain, building)
        if total >= target:
            return None
        if self._has_pending(domain) or not self.bot.can_afford(building):
            return None
        return await self._issue_build_near(
            building,
            domain,
            self._structure_anchor(building),
            iteration,
        )

    async def _ensure_factory_tech_lab(self, iteration: int) -> str | None:
        return await self._ensure_tech_lab(
            iteration,
            domain="factory_tech_lab",
            parent_type=UnitTypeId.FACTORY,
            addon_type=UnitTypeId.FACTORYTECHLAB,
            ability=AbilityId.BUILD_TECHLAB_FACTORY,
            target=self.goal.factory_tech_labs,
        )

    async def _ensure_starport_tech_lab(self, iteration: int) -> str | None:
        return await self._ensure_tech_lab(
            iteration,
            domain="starport_tech_lab",
            parent_type=UnitTypeId.STARPORT,
            addon_type=UnitTypeId.STARPORTTECHLAB,
            ability=AbilityId.BUILD_TECHLAB_STARPORT,
            target=self.goal.starport_tech_labs,
        )

    async def _ensure_barracks_tech_lab(self, iteration: int) -> str | None:
        return await self._ensure_tech_lab(
            iteration,
            domain="barracks_tech_lab",
            parent_type=UnitTypeId.BARRACKS,
            addon_type=UnitTypeId.BARRACKSTECHLAB,
            ability=AbilityId.BUILD_TECHLAB_BARRACKS,
            target=self.goal.barracks_tech_labs,
        )

    async def _ensure_barracks_reactor(self, iteration: int) -> str | None:
        return await self._ensure_tech_lab(
            iteration,
            domain="barracks_reactor",
            parent_type=UnitTypeId.BARRACKS,
            addon_type=UnitTypeId.BARRACKSREACTOR,
            ability=AbilityId.BUILD_REACTOR_BARRACKS,
            target=self.goal.barracks_reactors,
        )

    async def _ensure_factory_reactor(self, iteration: int) -> str | None:
        return await self._ensure_tech_lab(
            iteration,
            domain="factory_reactor",
            parent_type=UnitTypeId.FACTORY,
            addon_type=UnitTypeId.FACTORYREACTOR,
            ability=AbilityId.BUILD_REACTOR_FACTORY,
            target=self.goal.factory_reactors,
        )

    async def _ensure_starport_reactor(self, iteration: int) -> str | None:
        return await self._ensure_tech_lab(
            iteration,
            domain="starport_reactor",
            parent_type=UnitTypeId.STARPORT,
            addon_type=UnitTypeId.STARPORTREACTOR,
            ability=AbilityId.BUILD_REACTOR_STARPORT,
            target=self.goal.starport_reactors,
        )

    async def _ensure_tech_lab(
        self,
        iteration: int,
        *,
        domain: str,
        parent_type: UnitTypeId,
        addon_type: UnitTypeId,
        ability: AbilityId,
        target: int,
    ) -> str | None:
        total = self._structure_count(addon_type, ready=True) + self._pending_count(domain, addon_type)
        if total >= target:
            self._addon_land_attempts.pop(domain, None)
            self._addon_relocate_required.discard(domain)
            self._addon_preferred_parent.pop(domain, None)
            self._addon_exhausted_parents.pop(domain, None)
            return None
        if self._has_pending(domain) or not self.bot.can_afford(addon_type):
            return None

        if self.goal.force_addon_relocation and domain not in self._addon_preferred_parent:
            self._addon_relocate_required.add(domain)

        if domain in self._addon_relocate_required:
            action = await self._relocate_for_addon(
                iteration,
                domain=domain,
                parent_type=parent_type,
                addon_type=addon_type,
            )
            if action:
                self.report.addon_remediation_count += 1
            return action

        preferred = self._addon_preferred_parent.get(domain)
        candidates = []
        exhausted = self._addon_exhausted_parents.get(domain, set())
        if preferred is not None and preferred not in exhausted:
            parent = self._find_own_by_tag(preferred)
            if parent is not None and parent in self.bot.structures(parent_type).ready.idle:
                candidates = [parent]
        else:
            candidates = [
                parent
                for parent in self.bot.structures(parent_type).ready.idle
                if parent.tag not in exhausted
            ]

        for parent in candidates:
            if parent.add_on_tag:
                if preferred == parent.tag:
                    self._addon_preferred_parent.pop(domain, None)
                continue
            abilities = await self.bot.get_available_abilities([parent])
            available = abilities[0] if abilities else []
            if ability not in available:
                if preferred == parent.tag:
                    self._addon_preferred_parent.pop(domain, None)
                    self._addon_relocate_required.add(domain)
                    return await self._relocate_for_addon(
                        iteration,
                        domain=domain,
                        parent_type=parent_type,
                        addon_type=addon_type,
                    )
                continue
            before = self._structure_count(addon_type, ready=True)
            parent(ability)
            self._pending.append(
                PendingAction(domain, "build_addon", addon_type, iteration, before, producer_tag=parent.tag)
            )
            if preferred == parent.tag:
                self._addon_preferred_parent.pop(domain, None)
            return f"build {addon_type.name}"

        action = await self._relocate_for_addon(
            iteration,
            domain=domain,
            parent_type=parent_type,
            addon_type=addon_type,
        )
        if action:
            self.report.addon_remediation_count += 1
        return action

    async def _ensure_required_production(self, iteration: int) -> str | None:
        for ensure in (
            self._ensure_marine,
            self._ensure_reaper,
            self._ensure_marauder,
            self._ensure_ghost,
            self._ensure_siege_tank,
            self._ensure_hellion,
            self._ensure_hellbat,
            self._ensure_widow_mine,
            self._ensure_cyclone,
            self._ensure_thor,
            self._ensure_viking,
            self._ensure_medivac,
            self._ensure_liberator,
            self._ensure_raven,
            self._ensure_banshee,
            self._ensure_battlecruiser,
        ):
            action = await ensure(iteration)
            if action:
                return action
        return None

    async def _ensure_overflow_production(self, iteration: int) -> str | None:
        if (
            not self.goal.continuous_production
            or not self._overflow_active()
            or not self._can_spend_on_overflow_production()
        ):
            return None
        for ensure, target in (
            (self._ensure_marine, self.goal.max_marines),
            (self._ensure_reaper, self.goal.max_reapers),
            (self._ensure_marauder, self.goal.max_marauders),
            (self._ensure_ghost, self.goal.max_ghosts),
            (self._ensure_siege_tank, self.goal.max_siege_tanks),
            (self._ensure_hellion, self.goal.max_hellions),
            (self._ensure_hellbat, self.goal.max_hellbats),
            (self._ensure_widow_mine, self.goal.max_widow_mines),
            (self._ensure_cyclone, self.goal.max_cyclones),
            (self._ensure_thor, self.goal.max_thors),
            (self._ensure_viking, self.goal.max_vikings),
            (self._ensure_medivac, self.goal.max_medivacs),
            (self._ensure_liberator, self.goal.max_liberators),
            (self._ensure_raven, self.goal.max_ravens),
            (self._ensure_banshee, self.goal.max_banshees),
            (self._ensure_battlecruiser, self.goal.max_battlecruisers),
        ):
            action = await ensure(iteration, target_override=target)
            if action:
                return action
        return None

    async def _ensure_marine(
        self,
        iteration: int,
        *,
        target_override: int | None = None,
    ) -> str | None:
        return await self._ensure_unit(
            iteration,
            domain="marine",
            unit_type=UnitTypeId.MARINE,
            producer_type=UnitTypeId.BARRACKS,
            target=self.goal.marine_count,
            max_target=self.goal.max_marines,
            supply_required=1,
            target_override=target_override,
        )

    async def _ensure_reaper(self, iteration: int, *, target_override: int | None = None) -> str | None:
        return await self._ensure_unit(
            iteration,
            domain="reaper",
            unit_type=UnitTypeId.REAPER,
            producer_type=UnitTypeId.BARRACKS,
            target=self.goal.reaper_count,
            max_target=self.goal.max_reapers,
            supply_required=1,
            target_override=target_override,
        )

    async def _ensure_marauder(self, iteration: int, *, target_override: int | None = None) -> str | None:
        return await self._ensure_unit(
            iteration,
            domain="marauder",
            unit_type=UnitTypeId.MARAUDER,
            producer_type=UnitTypeId.BARRACKS,
            target=self.goal.marauder_count,
            max_target=self.goal.max_marauders,
            supply_required=2,
            required_addon=UnitTypeId.BARRACKSTECHLAB,
            target_override=target_override,
        )

    async def _ensure_ghost(self, iteration: int, *, target_override: int | None = None) -> str | None:
        return await self._ensure_unit(
            iteration,
            domain="ghost",
            unit_type=UnitTypeId.GHOST,
            producer_type=UnitTypeId.BARRACKS,
            target=self.goal.ghost_count,
            max_target=self.goal.max_ghosts,
            supply_required=2,
            required_addon=UnitTypeId.BARRACKSTECHLAB,
            required_structure=UnitTypeId.GHOSTACADEMY,
            target_override=target_override,
        )

    async def _ensure_siege_tank(
        self,
        iteration: int,
        *,
        target_override: int | None = None,
    ) -> str | None:
        return await self._ensure_unit(
            iteration,
            domain="siege_tank",
            unit_type=UnitTypeId.SIEGETANK,
            producer_type=UnitTypeId.FACTORY,
            target=self.goal.siege_tank_count,
            max_target=self.goal.max_siege_tanks,
            supply_required=3,
            required_addon=UnitTypeId.FACTORYTECHLAB,
            target_override=target_override,
        )

    async def _ensure_hellion(
        self,
        iteration: int,
        *,
        target_override: int | None = None,
    ) -> str | None:
        return await self._ensure_unit(
            iteration,
            domain="hellion",
            unit_type=UnitTypeId.HELLION,
            producer_type=UnitTypeId.FACTORY,
            target=self.goal.hellion_count,
            max_target=self.goal.max_hellions,
            supply_required=2,
            target_override=target_override,
        )

    async def _ensure_hellbat(self, iteration: int, *, target_override: int | None = None) -> str | None:
        return await self._ensure_unit(
            iteration,
            domain="hellbat",
            unit_type=UnitTypeId.HELLIONTANK,
            producer_type=UnitTypeId.FACTORY,
            target=self.goal.hellbat_count,
            max_target=self.goal.max_hellbats,
            supply_required=2,
            required_structure=UnitTypeId.ARMORY,
            target_override=target_override,
        )

    async def _ensure_widow_mine(self, iteration: int, *, target_override: int | None = None) -> str | None:
        return await self._ensure_unit(
            iteration,
            domain="widow_mine",
            unit_type=UnitTypeId.WIDOWMINE,
            producer_type=UnitTypeId.FACTORY,
            target=self.goal.widow_mine_count,
            max_target=self.goal.max_widow_mines,
            supply_required=2,
            target_override=target_override,
        )

    async def _ensure_cyclone(self, iteration: int, *, target_override: int | None = None) -> str | None:
        return await self._ensure_unit(
            iteration,
            domain="cyclone",
            unit_type=UnitTypeId.CYCLONE,
            producer_type=UnitTypeId.FACTORY,
            target=self.goal.cyclone_count,
            max_target=self.goal.max_cyclones,
            supply_required=3,
            required_addon=UnitTypeId.FACTORYTECHLAB,
            target_override=target_override,
        )

    async def _ensure_thor(self, iteration: int, *, target_override: int | None = None) -> str | None:
        return await self._ensure_unit(
            iteration,
            domain="thor",
            unit_type=UnitTypeId.THOR,
            producer_type=UnitTypeId.FACTORY,
            target=self.goal.thor_count,
            max_target=self.goal.max_thors,
            supply_required=6,
            required_addon=UnitTypeId.FACTORYTECHLAB,
            required_structure=UnitTypeId.ARMORY,
            target_override=target_override,
        )

    async def _ensure_viking(self, iteration: int, *, target_override: int | None = None) -> str | None:
        return await self._ensure_unit(
            iteration,
            domain="viking",
            unit_type=UnitTypeId.VIKINGFIGHTER,
            producer_type=UnitTypeId.STARPORT,
            target=self.goal.viking_count,
            max_target=self.goal.max_vikings,
            supply_required=2,
            target_override=target_override,
        )

    async def _ensure_medivac(self, iteration: int, *, target_override: int | None = None) -> str | None:
        return await self._ensure_unit(
            iteration,
            domain="medivac",
            unit_type=UnitTypeId.MEDIVAC,
            producer_type=UnitTypeId.STARPORT,
            target=self.goal.medivac_count,
            max_target=self.goal.max_medivacs,
            supply_required=2,
            target_override=target_override,
        )

    async def _ensure_liberator(self, iteration: int, *, target_override: int | None = None) -> str | None:
        return await self._ensure_unit(
            iteration,
            domain="liberator",
            unit_type=UnitTypeId.LIBERATOR,
            producer_type=UnitTypeId.STARPORT,
            target=self.goal.liberator_count,
            max_target=self.goal.max_liberators,
            supply_required=3,
            target_override=target_override,
        )

    async def _ensure_raven(self, iteration: int, *, target_override: int | None = None) -> str | None:
        return await self._ensure_unit(
            iteration,
            domain="raven",
            unit_type=UnitTypeId.RAVEN,
            producer_type=UnitTypeId.STARPORT,
            target=self.goal.raven_count,
            max_target=self.goal.max_ravens,
            supply_required=2,
            required_addon=UnitTypeId.STARPORTTECHLAB,
            target_override=target_override,
        )

    async def _ensure_banshee(self, iteration: int, *, target_override: int | None = None) -> str | None:
        return await self._ensure_unit(
            iteration,
            domain="banshee",
            unit_type=UnitTypeId.BANSHEE,
            producer_type=UnitTypeId.STARPORT,
            target=self.goal.banshee_count,
            max_target=self.goal.max_banshees,
            supply_required=3,
            required_addon=UnitTypeId.STARPORTTECHLAB,
            target_override=target_override,
        )

    async def _ensure_battlecruiser(self, iteration: int, *, target_override: int | None = None) -> str | None:
        return await self._ensure_unit(
            iteration,
            domain="battlecruiser",
            unit_type=UnitTypeId.BATTLECRUISER,
            producer_type=UnitTypeId.STARPORT,
            target=self.goal.battlecruiser_count,
            max_target=self.goal.max_battlecruisers,
            supply_required=6,
            required_addon=UnitTypeId.STARPORTTECHLAB,
            required_structure=UnitTypeId.FUSIONCORE,
            target_override=target_override,
        )

    async def _ensure_unit(
        self,
        iteration: int,
        *,
        domain: str,
        unit_type: UnitTypeId,
        producer_type: UnitTypeId,
        target: int,
        max_target: int,
        supply_required: int,
        target_override: int | None = None,
        required_addon: UnitTypeId | None = None,
        required_structure: UnitTypeId | None = None,
    ) -> str | None:
        desired = target_override if target_override is not None else target
        if max_target > 0:
            desired = min(desired, max_target)
        if desired <= 0:
            return None
        if required_structure is not None and self._structure_count(required_structure, ready=True) <= 0:
            return None

        total = self._unit_count(unit_type) + max(
            self.bot.already_pending(unit_type),
            self._pending_count(domain, unit_type),
        )
        if total >= desired:
            return None
        if self._supply_critical() and not self._has_pending("supply"):
            return None
        if self.bot.supply_left < supply_required or not self.bot.can_afford(unit_type):
            return None

        for producer in self.bot.structures(producer_type).ready.idle:
            if getattr(producer, "is_flying", False):
                continue
            if producer.tag in self._train_ordered_this_tick:
                continue
            if required_addon is not None:
                addon = self._find_own_by_tag(producer.add_on_tag)
                if addon is None or addon.type_id != required_addon:
                    continue
            before = self._unit_count(unit_type)
            producer.train(unit_type)
            self._train_ordered_this_tick.add(producer.tag)
            self._pending.append(
                PendingAction(domain, "train", unit_type, iteration, before, producer_tag=producer.tag)
            )
            return f"train {unit_type.name}"
        return None

    def _confirm_pending(self, iteration: int) -> None:
        remaining: list[PendingAction] = []
        for action in self._pending:
            current = self._actual_count(action.domain, action.expected_type, action)
            producer = self._find_own_by_tag(action.producer_tag) if action.producer_tag is not None else None
            command_visible = bool(getattr(producer, "orders", None)) if producer is not None else False

            if current > action.before_count:
                action.status = "confirmed"
                self._domain_timeout_count.pop(action.domain, None)
                continue

            # P0-2: count-based confirmation misses completions that are
            # offset by simultaneous combat deaths (net count unchanged).
            # For train actions an idle producer is proof the order finished.
            if action.kind == "train":
                if producer is not None and not getattr(producer, "orders", None):
                    action.status = "confirmed"
                    self._domain_timeout_count.pop(action.domain, None)
                    continue

            # P0-5: the old code cancelled a still-building addon at 112
            # frames (5 s) which is far shorter than the ~600 frame (25 s)
            # build time.  We now wait at least 336 frames (14 s) and only
            # escalate when the producer has *lost* its build order (idle).
            # A producer that still has orders is constructing normally and
            # is kept alive by the age < 672 check below.
            if action.kind == "build_addon" and action.age(iteration) >= 336:
                producer = self._find_own_by_tag(action.producer_tag)
                if producer is not None:
                    self._remember_failed_landing_position(producer.position, iteration, action.domain)
                if producer is not None and not getattr(producer, "orders", None):
                    action.status = "failed"
                    action.failure_reason = "addon_confirmation_timeout"
                    self._addon_relocate_required.add(action.domain)
                    self.report.addon_remediation_count += 1
                    continue
            if action.kind in {"train", "build_addon"} and command_visible and action.age(iteration) < 672:
                remaining.append(action)
                continue
            if action.kind in {"build", "build_gas"} and action.age(iteration) < 672:
                remaining.append(action)
                continue

            # P0-4: the old per-action `attempts` field never accumulated
            # because each timeout discarded the action and the next tick
            # created a brand-new one (attempts=1).  We now track consecutive
            # timeouts per domain on the executor so that three failures
            # genuinely trigger a block, regardless of action identity.
            action.status = "failed"
            action.failure_reason = "confirmation_timeout"
            if action.kind == "build_addon":
                self.report.addon_remediation_count += 1
            else:
                count = self._domain_timeout_count.get(action.domain, 0) + 1
                self._domain_timeout_count[action.domain] = count
                if count >= 3:
                    self._block(f"{action.domain}: confirmation timeout")
        self._pending = remaining

    def _actual_count(self, domain: str, unit_type: UnitTypeId, action: PendingAction) -> int:
        if domain == "scv":
            return self.bot.workers.amount
        if action.kind == "train":
            return self._unit_count(unit_type)
        if domain == "command_center":
            return self.bot.townhalls.amount
        if domain == "refinery":
            if action.target_tag is not None:
                return self._refinery_on_geyser(action.target_tag)
            return self._structure_count(unit_type, ready=False)
        if action.kind == "build_addon":
            return self._structure_count(unit_type, ready=True)
        return self._structure_count(unit_type, ready=False)

    async def _issue_build_at(
        self,
        building: UnitTypeId,
        domain: str,
        position: Point2,
        iteration: int,
    ) -> str | None:
        worker = self._select_build_worker(position)
        if worker is None:
            return None
        before = self._structure_count(building, ready=False)
        worker.build(building, position)
        self._pending.append(
            PendingAction(
                domain,
                "build",
                building,
                iteration,
                before,
                worker_tag=worker.tag,
                target_x=position.x,
                target_y=position.y,
            )
        )
        return f"build {building.name}"

    async def _issue_build_near(
        self,
        building: UnitTypeId,
        domain: str,
        anchor: Point2,
        iteration: int,
    ) -> str | None:
        position = await self._find_placement(
            building,
            anchor,
        )
        if position is None:
            self._block(f"{domain}: no placement found")
            return None
        return await self._issue_build_at(building, domain, position, iteration)

    async def _find_placement(
        self,
        building: UnitTypeId,
        anchor: Point2,
    ) -> Point2 | None:
        candidates = self._compact_yard_positions(anchor, radius=30)
        first = await self.bot.find_placement(
            building,
            near=anchor,
            placement_step=2,
            max_distance=30,
            random_alternative=False,
        )
        if first is not None:
            candidates.append(first)
        for staging_anchor in self._future_expansion_staging_anchors(limit=4):
            candidates.extend(self._compact_yard_positions(staging_anchor, radius=18))

        seen: set[tuple[int, int]] = set()
        for position in candidates:
            key = (round(position.x * 2), round(position.y * 2))
            if key in seen:
                continue
            seen.add(key)
            if self._reserved_future_expansion_area(position):
                continue
            if not self._resource_clear(position, minimum_distance=3.0):
                continue
            if self._reserved_by_pending_build(position):
                continue
            if self._overlaps_reserved_addon_slot(building, position):
                continue
            if not await self.bot.can_place_single(building, position):
                continue
            if building in PRODUCTION_BUILDINGS and not await self._own_addon_slot_available(building, position):
                continue
            return position
        return None

    def _compact_yard_positions(self, anchor: Point2, *, radius: int) -> list[Point2]:
        offsets: list[tuple[int, int]] = []
        x_step = 5
        y_step = 3
        for dy in range(-radius, radius + 1, y_step):
            for dx in range(-radius, radius + 1, x_step):
                if dx == 0 and dy == 0:
                    offsets.append((dx, dy))
                    continue
                if math.hypot(dx, dy) <= radius:
                    offsets.append((dx, dy))
        offsets.sort(key=lambda item: (abs(item[1]) // y_step, abs(item[0]) // x_step, abs(item[1]), abs(item[0])))
        return [Point2((anchor.x + dx, anchor.y + dy)) for dx, dy in offsets]

    def _candidate_positions(self, anchor: Point2, *, radius: int, step: int) -> list[Point2]:
        out: list[Point2] = []
        for r in range(step, radius + 1, step):
            for angle in range(0, 360, 30):
                radians = math.radians(angle)
                out.append(Point2((anchor.x + math.cos(radians) * r, anchor.y + math.sin(radians) * r)))
        return out

    def _extra_parent_target(self, parent_type: UnitTypeId, addon_type: UnitTypeId, addon_target: int) -> int:
        if addon_target <= 0:
            return 0
        current_addons = self._structure_count(addon_type, ready=True) + self._pending_count(
            self._addon_domain(addon_type), addon_type
        )
        if current_addons >= addon_target:
            return 0
        eligible = [
            parent
            for parent in self.bot.structures(parent_type).ready
            if not parent.add_on_tag and not getattr(parent, "is_flying", False)
        ]
        domain = self._addon_domain(addon_type)
        return 1 if self._addon_land_attempts.get(domain, 0) >= self.goal.addon_land_retries else 0

    def _prune_obsolete_pending(self) -> None:
        allowed = {
            "supply",
            "scv" if self.goal.scv_count else "",
            "command_center" if self.goal.command_center_count else "",
            "refinery" if self.goal.refinery_count else "",
            "barracks" if self.goal.barracks_count or self.goal.barracks_tech_labs or self.goal.barracks_reactors else "",
            "factory" if self.goal.factory_count or self.goal.factory_tech_labs or self.goal.factory_reactors else "",
            "starport" if self.goal.starport_count or self.goal.starport_tech_labs or self.goal.starport_reactors else "",
            "engineering_bay" if self.goal.engineering_bay_count else "",
            "armory" if self.goal.armory_count else "",
            "ghost_academy" if self.goal.ghost_academy_count else "",
            "fusion_core" if self.goal.fusion_core_count else "",
            "bunker" if self.goal.bunker_count else "",
            "missile_turret" if self.goal.missile_turret_count else "",
            "sensor_tower" if self.goal.sensor_tower_count else "",
            "barracks_tech_lab" if self.goal.barracks_tech_labs else "",
            "barracks_reactor" if self.goal.barracks_reactors else "",
            "factory_tech_lab" if self.goal.factory_tech_labs else "",
            "factory_reactor" if self.goal.factory_reactors else "",
            "starport_tech_lab" if self.goal.starport_tech_labs else "",
            "starport_reactor" if self.goal.starport_reactors else "",
            "marine" if self.goal.marine_count or self.goal.max_marines else "",
            "reaper" if self.goal.reaper_count or self.goal.max_reapers else "",
            "marauder" if self.goal.marauder_count or self.goal.max_marauders else "",
            "ghost" if self.goal.ghost_count or self.goal.max_ghosts else "",
            "siege_tank" if self.goal.siege_tank_count or self.goal.max_siege_tanks else "",
            "hellion" if self.goal.hellion_count or self.goal.max_hellions else "",
            "hellbat" if self.goal.hellbat_count or self.goal.max_hellbats else "",
            "widow_mine" if self.goal.widow_mine_count or self.goal.max_widow_mines else "",
            "cyclone" if self.goal.cyclone_count or self.goal.max_cyclones else "",
            "thor" if self.goal.thor_count or self.goal.max_thors else "",
            "viking" if self.goal.viking_count or self.goal.max_vikings else "",
            "medivac" if self.goal.medivac_count or self.goal.max_medivacs else "",
            "liberator" if self.goal.liberator_count or self.goal.max_liberators else "",
            "raven" if self.goal.raven_count or self.goal.max_ravens else "",
            "banshee" if self.goal.banshee_count or self.goal.max_banshees else "",
            "battlecruiser" if self.goal.battlecruiser_count or self.goal.max_battlecruisers else "",
        }
        self._pending = [action for action in self._pending if action.domain in allowed]

    def _render_report(self) -> MacroReport:
        self.report.pending = list(self._pending)
        self.report.landing_reservations = {
            tag: (target.x, target.y)
            for tag, (target, _issued, _domain) in self._landing_targets.items()
        }
        self.report.landing_attempts = dict(self._landing_attempts)
        self.report.production_watchdog = self._production_watchdog()
        return self.report

    def _block(self, reason: str) -> None:
        self.report.status = "blocked"
        self.report.blocked_reason = reason

    def _production_anchor(self, unit_type: UnitTypeId) -> Point2:
        if self.production_anchor is None:
            return self.build_anchor()
        return self.production_anchor(unit_type)

    def _structure_anchor(self, unit_type: UnitTypeId) -> Point2:
        if self.production_anchor is None:
            return self.build_anchor()
        return self.production_anchor(unit_type)

    def _keep_depots_passable(self) -> None:
        for depot in self.bot.structures(UnitTypeId.SUPPLYDEPOT).ready:
            depot(AbilityId.MORPH_SUPPLYDEPOT_LOWER)

    def _maintain_rally_points(self) -> None:
        rally = self.rally_point()
        for structure in self.bot.structures.of_type(PRODUCTION_BUILDINGS).ready:
            if getattr(structure, "is_flying", False):
                continue
            if structure.tag in self._rallied_structures:
                continue
            structure(AbilityId.RALLY_BUILDING, rally)
            self._rallied_structures.add(structure.tag)

    def _structure_count(self, unit_type: UnitTypeId, *, ready: bool) -> int:
        structures = self.bot.structures(unit_type)
        return structures.ready.amount if ready else structures.amount

    def _depot_count(self, *, include_pending: bool) -> int:
        count = self.bot.structures.of_type(DEPOT_TYPES).amount
        if include_pending:
            count += self.bot.already_pending(UnitTypeId.SUPPLYDEPOT)
            count += self._pending_count("supply", UnitTypeId.SUPPLYDEPOT)
        return count

    def _tank_count(self) -> int:
        return self.bot.units(UnitTypeId.SIEGETANK).amount + self.bot.units(UnitTypeId.SIEGETANKSIEGED).amount

    def _viking_count(self) -> int:
        return (
            self.bot.units(UnitTypeId.VIKINGFIGHTER).amount
            + self.bot.units(UnitTypeId.VIKINGASSAULT).amount
        )

    def _unit_count(self, unit_type: UnitTypeId) -> int:
        if unit_type == UnitTypeId.SIEGETANK:
            return self._tank_count()
        if unit_type == UnitTypeId.VIKINGFIGHTER:
            return self._viking_count()
        return self.bot.units(unit_type).amount

    def _production_count_with_flying(self, parent_type: UnitTypeId) -> int:
        count = self._structure_count(parent_type, ready=False)
        if parent_type == UnitTypeId.BARRACKS:
            count += self.bot.structures(UnitTypeId.BARRACKSFLYING).amount
        elif parent_type == UnitTypeId.FACTORY:
            count += self.bot.structures(UnitTypeId.FACTORYFLYING).amount
        elif parent_type == UnitTypeId.STARPORT:
            count += self.bot.structures(UnitTypeId.STARPORTFLYING).amount
        return count

    def _pending_count(self, domain: str, expected_type: UnitTypeId) -> int:
        return sum(1 for action in self._pending if action.domain == domain and action.expected_type == expected_type)

    def _has_pending(self, domain: str) -> bool:
        return any(action.domain == domain for action in self._pending)

    def _select_build_worker(self, position: Point2):
        reserved = self.reserved_worker_tags() if self.reserved_worker_tags is not None else set()
        worker = self.bot.select_build_worker(position)
        if worker is not None and worker.tag not in reserved:
            return worker
        candidates = self.bot.workers.filter(lambda item: item.tag not in reserved)
        if not candidates:
            return None
        return candidates.closest_to(position)

    def _max_build_actions_per_tick(self) -> int:
        return max(1, max(self.goal.max_build_actions_per_tick, self.goal.max_actions_per_tick))

    def _overflow_active(self) -> bool:
        return (
            self.bot.minerals >= self.goal.overflow_minerals
            or self.bot.vespene >= self.goal.overflow_vespene
        )

    def _can_spend_on_overflow_production(self) -> bool:
        if self._townhall_total_with_pending() < self.goal.command_center_count:
            return False
        if self._production_parent_total(UnitTypeId.BARRACKS) < self._barracks_target():
            return False
        if self._production_parent_total(UnitTypeId.FACTORY) < self._factory_target():
            return False
        if self._production_parent_total(UnitTypeId.STARPORT) < self._starport_target():
            return False
        if self._structure_count(UnitTypeId.REFINERY, ready=False) + self._pending_count(
            "refinery",
            UnitTypeId.REFINERY,
        ) < self.goal.refinery_count:
            return False
        return True

    def _townhall_total_with_pending(self) -> int:
        return self.bot.townhalls.amount + self._pending_count("command_center", UnitTypeId.COMMANDCENTER)

    def _production_parent_total(self, parent_type: UnitTypeId) -> int:
        domain = self._production_domain(parent_type)
        return self._production_count_with_flying(parent_type) + self._pending_count(domain, parent_type)

    def _production_domain(self, parent_type: UnitTypeId) -> str:
        if parent_type == UnitTypeId.BARRACKS:
            return "barracks"
        if parent_type == UnitTypeId.FACTORY:
            return "factory"
        if parent_type == UnitTypeId.STARPORT:
            return "starport"
        raise ValueError(f"Unsupported production parent: {parent_type}")

    def _barracks_target(self) -> int:
        return (
            self.goal.barracks_count
            + self._extra_parent_target(
                UnitTypeId.BARRACKS,
                UnitTypeId.BARRACKSTECHLAB,
                self.goal.barracks_tech_labs,
            )
            + self._extra_parent_target(
                UnitTypeId.BARRACKS,
                UnitTypeId.BARRACKSREACTOR,
                self.goal.barracks_reactors,
            )
        )

    def _factory_target(self) -> int:
        return (
            self.goal.factory_count
            + self._extra_parent_target(
                UnitTypeId.FACTORY,
                UnitTypeId.FACTORYTECHLAB,
                self.goal.factory_tech_labs,
            )
            + self._extra_parent_target(
                UnitTypeId.FACTORY,
                UnitTypeId.FACTORYREACTOR,
                self.goal.factory_reactors,
            )
        )

    def _starport_target(self) -> int:
        return (
            self.goal.starport_count
            + self._extra_parent_target(
                UnitTypeId.STARPORT,
                UnitTypeId.STARPORTTECHLAB,
                self.goal.starport_tech_labs,
            )
            + self._extra_parent_target(
                UnitTypeId.STARPORT,
                UnitTypeId.STARPORTREACTOR,
                self.goal.starport_reactors,
            )
        )

    def _supply_critical(self) -> bool:
        """True when supply headroom is tight but more depots can be built."""
        return (
            self.bot.supply_left <= self.goal.supply_buffer
            and self._depot_count(include_pending=True) < self._effective_max_depots()
        )

    def _effective_max_depots(self) -> int:
        """Floor the depot cap at the count needed to house target units."""
        total_supply = (
            self.goal.scv_count
            + self._effective_unit_target(self.goal.marine_count, self.goal.max_marines) * 1
            + self._effective_unit_target(self.goal.reaper_count, self.goal.max_reapers) * 1
            + self._effective_unit_target(self.goal.marauder_count, self.goal.max_marauders) * 2
            + self._effective_unit_target(self.goal.ghost_count, self.goal.max_ghosts) * 2
            + self._effective_unit_target(self.goal.siege_tank_count, self.goal.max_siege_tanks) * 3
            + self._effective_unit_target(self.goal.hellion_count, self.goal.max_hellions) * 2
            + self._effective_unit_target(self.goal.hellbat_count, self.goal.max_hellbats) * 2
            + self._effective_unit_target(self.goal.widow_mine_count, self.goal.max_widow_mines) * 2
            + self._effective_unit_target(self.goal.cyclone_count, self.goal.max_cyclones) * 3
            + self._effective_unit_target(self.goal.thor_count, self.goal.max_thors) * 6
            + self._effective_unit_target(self.goal.viking_count, self.goal.max_vikings) * 2
            + self._effective_unit_target(self.goal.medivac_count, self.goal.max_medivacs) * 2
            + self._effective_unit_target(self.goal.liberator_count, self.goal.max_liberators) * 3
            + self._effective_unit_target(self.goal.raven_count, self.goal.max_ravens) * 2
            + self._effective_unit_target(self.goal.banshee_count, self.goal.max_banshees) * 3
            + self._effective_unit_target(self.goal.battlecruiser_count, self.goal.max_battlecruisers) * 6
        )
        # Command Centre provides 15 supply; each depot adds 8.
        min_depots = max(0, (total_supply - 15 + 7) // 8)
        return max(self.goal.max_supply_depots, min_depots)

    def _effective_unit_target(self, target: int, max_target: int) -> int:
        return max(target, max_target) if max_target > 0 else target

    def _production_watchdog(self) -> dict[str, object]:
        reasons: dict[str, str] = {}
        idle_barracks = 0
        idle_factories = 0
        idle_starports = 0

        for barracks in self.bot.structures(UnitTypeId.BARRACKS).ready:
            if getattr(barracks, "is_flying", False) or getattr(barracks, "orders", None):
                continue
            idle_barracks += 1
            reasons[str(barracks.tag)] = self._barracks_idle_reason()

        for factory in self.bot.structures(UnitTypeId.FACTORY).ready:
            if getattr(factory, "is_flying", False) or getattr(factory, "orders", None):
                continue
            idle_factories += 1
            reasons[str(factory.tag)] = self._factory_idle_reason(factory)

        for starport in self.bot.structures(UnitTypeId.STARPORT).ready:
            if getattr(starport, "is_flying", False) or getattr(starport, "orders", None):
                continue
            idle_starports += 1
            reasons[str(starport.tag)] = self._starport_idle_reason(starport)

        return {
            "overflow_active": self._overflow_active(),
            "idle_barracks": idle_barracks,
            "idle_factories": idle_factories,
            "idle_starports": idle_starports,
            "reasons": reasons,
        }

    def _barracks_idle_reason(self) -> str:
        total = self.bot.units(UnitTypeId.MARINE).amount + max(
            self.bot.already_pending(UnitTypeId.MARINE),
            self._pending_count("marine", UnitTypeId.MARINE),
        )
        if (
            self._overflow_active()
            and total >= self.goal.marine_count
            and not self._can_spend_on_overflow_production()
        ):
            return "overflow reserved for macro goal"
        target = self.goal.max_marines if self._overflow_active() else self.goal.marine_count
        if total >= min(target, self.goal.max_marines):
            return "marine cap reached"
        if self.bot.supply_left <= 0:
            return "supply blocked"
        if not self.bot.can_afford(UnitTypeId.MARINE):
            return "cannot afford Marine"
        return "idle despite trainable Marine"

    def _factory_idle_reason(self, factory) -> str:
        addon = self._find_own_by_tag(factory.add_on_tag) if factory.add_on_tag else None
        if addon is not None and addon.type_id == UnitTypeId.FACTORYTECHLAB:
            total = self._tank_count() + max(
                self.bot.already_pending(UnitTypeId.SIEGETANK),
                self._pending_count("siege_tank", UnitTypeId.SIEGETANK),
            )
            if (
                self._overflow_active()
                and total >= self.goal.siege_tank_count
                and not self._can_spend_on_overflow_production()
            ):
                return "overflow reserved for macro goal"
            target = self.goal.max_siege_tanks if self._overflow_active() else self.goal.siege_tank_count
            if total >= min(target, self.goal.max_siege_tanks):
                return "siege tank cap reached"
            if self.bot.supply_left < 3:
                return "supply blocked"
            if not self.bot.can_afford(UnitTypeId.SIEGETANK):
                return "cannot afford SiegeTank"
            return "idle despite trainable SiegeTank"

        total = self.bot.units(UnitTypeId.HELLION).amount + max(
            self.bot.already_pending(UnitTypeId.HELLION),
            self._pending_count("hellion", UnitTypeId.HELLION),
        )
        if (
            self._overflow_active()
            and total >= self.goal.hellion_count
            and not self._can_spend_on_overflow_production()
        ):
            return "overflow reserved for macro goal"
        target = self.goal.max_hellions if self._overflow_active() else self.goal.hellion_count
        if total >= min(target, self.goal.max_hellions):
            return "hellion cap reached"
        if self.bot.supply_left < 2:
            return "supply blocked"
        if not self.bot.can_afford(UnitTypeId.HELLION):
            return "cannot afford Hellion"
        return "idle despite trainable Hellion"

    def _starport_idle_reason(self, starport) -> str:
        addon = self._find_own_by_tag(starport.add_on_tag) if starport.add_on_tag else None
        techlab_units = (
            (UnitTypeId.RAVEN, self.goal.raven_count, self.goal.max_ravens),
            (UnitTypeId.BANSHEE, self.goal.banshee_count, self.goal.max_banshees),
            (UnitTypeId.BATTLECRUISER, self.goal.battlecruiser_count, self.goal.max_battlecruisers),
        )
        reactor_units = (
            (UnitTypeId.VIKINGFIGHTER, self.goal.viking_count, self.goal.max_vikings),
            (UnitTypeId.MEDIVAC, self.goal.medivac_count, self.goal.max_medivacs),
            (UnitTypeId.LIBERATOR, self.goal.liberator_count, self.goal.max_liberators),
        )
        candidates = techlab_units if addon is not None and addon.type_id == UnitTypeId.STARPORTTECHLAB else reactor_units
        for unit_type, target, max_target in candidates:
            desired = target
            if max_target > 0 and self._overflow_active():
                desired = max_target
            if desired > 0 and self._unit_count(unit_type) < desired:
                if not self.bot.can_afford(unit_type):
                    return f"cannot afford {unit_type.name}"
                return f"idle despite trainable {unit_type.name}"
        return "starport unit cap reached"

    def _refinery_on_geyser(self, geyser_tag: int) -> int:
        geyser = next((item for item in self.bot.vespene_geyser if item.tag == geyser_tag), None)
        if geyser is None:
            return self._structure_count(UnitTypeId.REFINERY, ready=False)
        return self.bot.structures(UnitTypeId.REFINERY).closer_than(1, geyser).amount

    def _reserved_by_pending_build(self, position: Point2) -> bool:
        for action in self._pending:
            if action.target_x is None or action.target_y is None:
                continue
            if math.hypot(position.x - action.target_x, position.y - action.target_y) < 3:
                return True
        return False

    def _addon_position(self, parent_position: Point2) -> Point2:
        return Point2((parent_position.x + ADDON_OFFSET[0], parent_position.y + ADDON_OFFSET[1]))

    async def _own_addon_slot_available(self, parent_type: UnitTypeId, position: Point2) -> bool:
        addon_position = self._addon_position(position)
        if self._reserved_future_expansion_area(addon_position):
            return False
        if self._overlaps_reserved_addon_slot(UnitTypeId.SUPPLYDEPOT, addon_position):
            return False
        if not self._addon_space_clear(addon_position):
            return False
        return await self.bot.can_place_single(AbilityId.TERRANBUILD_SUPPLYDEPOT, addon_position)

    def _overlaps_reserved_addon_slot(
        self,
        building: UnitTypeId,
        position: Point2,
        *,
        ignore_flying_tag: int | None = None,
    ) -> bool:
        building_half = self._building_half_size(building)
        for addon_position in self._reserved_addon_slots(ignore_flying_tag=ignore_flying_tag):
            if self._rectangles_overlap(
                position,
                building_half,
                building_half,
                addon_position,
                ADDON_RESERVED_HALF_SIZE,
                ADDON_RESERVED_HALF_SIZE,
            ):
                return True
        return False

    def _reserved_addon_slots(self, *, ignore_flying_tag: int | None = None) -> list[Point2]:
        slots: list[Point2] = []
        for structure in self.bot.structures.of_type(PRODUCTION_BUILDINGS):
            if structure.add_on_tag or getattr(structure, "is_flying", False):
                continue
            slots.append(self._addon_position(structure.position))

        for action in self._pending:
            if action.expected_type not in PRODUCTION_BUILDINGS:
                continue
            if action.target_x is None or action.target_y is None:
                continue
            slots.append(self._addon_position(Point2((action.target_x, action.target_y))))

        for tag, (target, _issued, _domain) in self._landing_targets.items():
            if tag == ignore_flying_tag:
                continue
            slots.append(self._addon_position(target))
        return slots

    def _building_half_size(self, building: UnitTypeId) -> float:
        if building in PRODUCTION_BUILDINGS:
            return 1.5
        if building in DEPOT_TYPES:
            return 1.0
        return 1.5

    def _rectangles_overlap(
        self,
        a: Point2,
        a_half_x: float,
        a_half_y: float,
        b: Point2,
        b_half_x: float,
        b_half_y: float,
    ) -> bool:
        return abs(a.x - b.x) < a_half_x + b_half_x and abs(a.y - b.y) < a_half_y + b_half_y

    async def _relocate_for_addon(
        self,
        iteration: int,
        *,
        domain: str,
        parent_type: UnitTypeId,
        addon_type: UnitTypeId,
    ) -> str | None:
        flying_type = self._flying_type(parent_type)
        lift_ability = self._lift_ability(parent_type)
        land_ability = self._land_ability(parent_type)

        for flying in self.bot.structures(flying_type):
            reserved = self._landing_targets.get(flying.tag)
            if reserved is not None:
                position, issued, reserved_domain = reserved
                if getattr(flying, "orders", None) and iteration - issued < 112:
                    continue
                if iteration - issued < 32:
                    continue
                self._remember_failed_landing_position(position, iteration, reserved_domain)
                self._landing_targets.pop(flying.tag, None)

            attempts = self._landing_attempts.get(flying.tag, 0)
            if attempts >= self.goal.addon_land_retries:
                position = await self._find_plain_land_position(parent_type, domain=domain, flying_tag=flying.tag)
                # P0-3: emergency fallback — land at current position rather
                # than staying airborne forever when every candidate is blocked.
                if position is None:
                    if flying is not None and await self.bot.can_place_single(parent_type, flying.position):
                        self._landing_targets[flying.tag] = (flying.position, iteration, domain)
                        self._addon_exhausted_parents.setdefault(domain, set()).add(flying.tag)
                        self._addon_land_attempts[domain] = max(
                            self._addon_land_attempts.get(domain, 0),
                            self.goal.addon_land_retries,
                        )
                        flying(land_ability, flying.position)
                        return f"land {parent_type.name} at current position (emergency)"
                    continue
                self._landing_targets[flying.tag] = (position, iteration, domain)
                self._addon_exhausted_parents.setdefault(domain, set()).add(flying.tag)
                self._addon_land_attempts[domain] = max(
                    self._addon_land_attempts.get(domain, 0),
                    self.goal.addon_land_retries,
                )
                flying(land_ability, position)
                return f"land {parent_type.name} fallback"

            position = await self._find_addon_land_position(
                parent_type,
                addon_type,
                domain=domain,
                flying_tag=flying.tag,
            )
            # P0-3: when addon-compatible landing is unavailable, fall back
            # through plain-land → current-position rather than hovering indefinitely.
            if position is None:
                position = await self._find_plain_land_position(
                    parent_type, domain=domain, flying_tag=flying.tag
                )
            if position is None:
                if flying is not None and await self.bot.can_place_single(parent_type, flying.position):
                    position = flying.position
            if position is not None:
                self._landing_targets[flying.tag] = (position, iteration, domain)
                self._addon_exhausted_parents.setdefault(domain, set()).add(flying.tag)
                self._addon_land_attempts[domain] = max(
                    self._addon_land_attempts.get(domain, 0),
                    self.goal.addon_land_retries,
                )
                flying(land_ability, position)
                return f"land {parent_type.name} for {addon_type.name} (fallback)"
            continue

        exhausted = self._addon_exhausted_parents.get(domain, set())
        for parent in self.bot.structures(parent_type).ready.idle:
            if parent.add_on_tag or getattr(parent, "is_flying", False):
                continue
            if parent.tag in exhausted:
                continue
            abilities = await self.bot.get_available_abilities([parent])
            available = abilities[0] if abilities else []
            if lift_ability not in available:
                continue
            parent(lift_ability)
            self._addon_preferred_parent[domain] = parent.tag
            return f"lift {parent_type.name} for {addon_type.name}"
        return None

    async def _find_addon_land_position(
        self,
        parent_type: UnitTypeId,
        addon_type: UnitTypeId,
        *,
        domain: str,
        flying_tag: int,
    ) -> Point2 | None:
        candidates = self._addon_land_candidates(final_radius=90)
        flying = self._find_own_by_tag(flying_tag)
        for position in candidates:
            if flying is not None and position.distance_to(flying.position) < 5:
                continue
            if self._reserved_future_expansion_area(position):
                continue
            if self._recently_failed_landing(domain, position):
                continue
            if self._reserved_by_pending_build(position):
                continue
            if self._reserved_by_other_landing(flying_tag, position):
                continue
            if not await self.bot.can_place_single(parent_type, position):
                continue
            addon_position = self._addon_position(position)
            if self._reserved_future_expansion_area(addon_position):
                continue
            if self._recently_failed_landing(domain, addon_position):
                continue
            if self._overlaps_reserved_addon_slot(
                UnitTypeId.SUPPLYDEPOT,
                addon_position,
                ignore_flying_tag=flying_tag,
            ):
                continue
            if self._reserved_by_pending_build(addon_position):
                continue
            if self._reserved_by_other_landing(flying_tag, addon_position):
                continue
            if not self._resource_clear(position, minimum_distance=3.0):
                continue
            if self._overlaps_reserved_addon_slot(parent_type, position, ignore_flying_tag=flying_tag):
                continue
            if not self._addon_space_clear(addon_position):
                continue
            return position
        return None

    async def _find_plain_land_position(
        self,
        parent_type: UnitTypeId,
        *,
        domain: str,
        flying_tag: int,
    ) -> Point2 | None:
        candidates = self._addon_land_candidates(final_radius=100)
        flying = self._find_own_by_tag(flying_tag)
        for position in candidates:
            if flying is not None and position.distance_to(flying.position) < 5:
                continue
            if self._reserved_future_expansion_area(position):
                continue
            if self._recently_failed_landing(domain, position):
                continue
            if self._reserved_by_pending_build(position):
                continue
            if self._reserved_by_other_landing(flying_tag, position):
                continue
            if not self._resource_clear(position, minimum_distance=3.0):
                continue
            if self._overlaps_reserved_addon_slot(parent_type, position, ignore_flying_tag=flying_tag):
                continue
            if await self.bot.can_place_single(parent_type, position):
                return position
        return None

    def _addon_land_candidates(self, *, final_radius: int) -> list[Point2]:
        main_anchor = self.build_anchor()
        anchors: list[tuple[Point2, int]] = [(main_anchor, 30)]
        anchors.extend((position, 18) for position in self._future_expansion_staging_anchors(limit=4))
        anchors.append((main_anchor, final_radius))

        candidates: list[Point2] = []
        seen: set[tuple[int, int]] = set()
        for anchor, radius in anchors:
            for position in self._compact_yard_positions(anchor, radius=radius):
                key = (round(position.x * 2), round(position.y * 2))
                if key in seen:
                    continue
                seen.add(key)
                candidates.append(position)
        return candidates

    def _future_expansion_positions(self, *, limit: int) -> list[Point2]:
        expansions = list(getattr(self.bot, "expansion_locations_list", []) or [])
        if not expansions:
            return []

        start = self.bot.start_location
        enemy_start = self.bot.enemy_start_locations[0] if self.bot.enemy_start_locations else None
        own_townhalls = list(self.bot.townhalls)
        future: list[Point2] = []
        for position in expansions:
            if position.distance_to(start) < 8:
                continue
            if any(position.distance_to(townhall.position) < 8 for townhall in own_townhalls):
                continue
            if enemy_start is not None and position.distance_to(enemy_start) < position.distance_to(start):
                continue
            future.append(position)
        future.sort(key=lambda point: point.distance_to(start))
        return future[:limit]

    def _future_expansion_staging_anchors(self, *, limit: int) -> list[Point2]:
        main_anchor = self.build_anchor()
        anchors: list[Point2] = []
        for expansion in self._future_expansion_positions(limit=limit):
            anchors.append(expansion.towards(main_anchor, 12))
            anchors.append(expansion.towards(main_anchor, 16))
        return anchors

    def _reserved_future_expansion_area(self, position: Point2) -> bool:
        for expansion in self._future_expansion_positions(limit=8):
            if position.distance_to(expansion) < 11:
                return True
        return False

    def _resource_clear(self, position: Point2, *, minimum_distance: float) -> bool:
        # P1-3: depleted mineral nodes (mineral_contents == 0) no longer
        # block placement in SC2; skip them to avoid permanently shrinking
        # the buildable area in the mid-to-late game.
        for mineral in self.bot.mineral_field:
            if mineral.mineral_contents <= 0:
                continue
            if mineral.position.distance_to(position) < minimum_distance:
                return False
        for geyser in self.bot.vespene_geyser:
            if geyser.position.distance_to(position) < minimum_distance:
                return False
        return True

    def _remember_failed_landing_position(self, position: Point2, iteration: int, domain: str) -> None:
        self._failed_landing_positions.append((position, iteration, domain))
        self._prune_failed_landing_positions(iteration)

    def _recently_failed_landing(self, domain: str, position: Point2) -> bool:
        self._prune_failed_landing_positions(self.bot.state.game_loop)
        for failed, _issued, failed_domain in self._failed_landing_positions:
            if failed_domain != domain:
                continue
            if position.distance_to(failed) < 5:
                return True
            if position.distance_to(self._addon_position(failed)) < 5:
                return True
        return False

    def _prune_failed_landing_positions(self, iteration: int) -> None:
        self._failed_landing_positions = [
            item for item in self._failed_landing_positions if iteration - item[1] <= 1344
        ]

    def _refresh_landing_reservations(self, iteration: int) -> None:
        live_flying_tags = {
            structure.tag
            for structure in self.bot.structures.of_type(
                {UnitTypeId.BARRACKSFLYING, UnitTypeId.FACTORYFLYING, UnitTypeId.STARPORTFLYING}
            )
        }
        for tag, (_position, issued, domain) in list(self._landing_targets.items()):
            if tag not in live_flying_tags:
                self._landing_targets.pop(tag, None)
                self._landing_attempts.pop(tag, None)
                if tag not in self._addon_exhausted_parents.get(domain, set()):
                    self._addon_preferred_parent[domain] = tag
            elif iteration - issued > 224:
                self._remember_failed_landing_position(_position, iteration, domain)
                self._landing_targets.pop(tag, None)

    def _reserved_by_other_landing(self, flying_tag: int, position: Point2) -> bool:
        for tag, (target, _issued, _domain) in self._landing_targets.items():
            if tag == flying_tag:
                continue
            if position.distance_to(target) < 4:
                return True
            if position.distance_to(self._addon_position(target)) < 4:
                return True
        return False

    def _addon_space_clear(self, addon_position: Point2) -> bool:
        for structure in self.bot.structures:
            if getattr(structure, "is_flying", False):
                continue
            if structure.position.distance_to(addon_position) < 2.5:
                return False
        for mineral in self.bot.mineral_field:
            if mineral.position.distance_to(addon_position) < 2.5:
                return False
        for geyser in self.bot.vespene_geyser:
            if geyser.position.distance_to(addon_position) < 2.5:
                return False
        return True

    def _addon_domain(self, addon_type: UnitTypeId) -> str:
        if addon_type == UnitTypeId.BARRACKSTECHLAB:
            return "barracks_tech_lab"
        if addon_type == UnitTypeId.BARRACKSREACTOR:
            return "barracks_reactor"
        if addon_type == UnitTypeId.FACTORYTECHLAB:
            return "factory_tech_lab"
        if addon_type == UnitTypeId.FACTORYREACTOR:
            return "factory_reactor"
        if addon_type == UnitTypeId.STARPORTTECHLAB:
            return "starport_tech_lab"
        if addon_type == UnitTypeId.STARPORTREACTOR:
            return "starport_reactor"
        return "addon"

    def _flying_type(self, parent_type: UnitTypeId) -> UnitTypeId:
        if parent_type == UnitTypeId.BARRACKS:
            return UnitTypeId.BARRACKSFLYING
        if parent_type == UnitTypeId.FACTORY:
            return UnitTypeId.FACTORYFLYING
        if parent_type == UnitTypeId.STARPORT:
            return UnitTypeId.STARPORTFLYING
        raise ValueError(f"Unsupported add-on parent: {parent_type}")

    def _lift_ability(self, parent_type: UnitTypeId) -> AbilityId:
        if parent_type == UnitTypeId.BARRACKS:
            return AbilityId.LIFT_BARRACKS
        if parent_type == UnitTypeId.FACTORY:
            return AbilityId.LIFT_FACTORY
        if parent_type == UnitTypeId.STARPORT:
            return AbilityId.LIFT_STARPORT
        raise ValueError(f"Unsupported add-on parent: {parent_type}")

    def _land_ability(self, parent_type: UnitTypeId) -> AbilityId:
        if parent_type == UnitTypeId.BARRACKS:
            return AbilityId.LAND_BARRACKS
        if parent_type == UnitTypeId.FACTORY:
            return AbilityId.LAND_FACTORY
        if parent_type == UnitTypeId.STARPORT:
            return AbilityId.LAND_STARPORT
        raise ValueError(f"Unsupported add-on parent: {parent_type}")

    def _cancel_parent_addon_ability(self, parent_type: UnitTypeId) -> AbilityId:
        if parent_type == UnitTypeId.BARRACKS:
            return AbilityId.CANCEL_BARRACKSADDON
        if parent_type == UnitTypeId.FACTORY:
            return AbilityId.CANCEL_FACTORYADDON
        if parent_type == UnitTypeId.STARPORT:
            return AbilityId.CANCEL_STARPORTADDON
        return AbilityId.CANCEL_LAST

    def _cancel_addon_ability(self, addon_type: UnitTypeId) -> AbilityId | None:
        if addon_type in (UnitTypeId.BARRACKSTECHLAB, UnitTypeId.BARRACKSREACTOR):
            return AbilityId.CANCEL_BARRACKSADDON
        if addon_type in (UnitTypeId.FACTORYTECHLAB, UnitTypeId.FACTORYREACTOR):
            return AbilityId.CANCEL_FACTORYADDON
        if addon_type in (UnitTypeId.STARPORTTECHLAB, UnitTypeId.STARPORTREACTOR):
            return AbilityId.CANCEL_STARPORTADDON
        return None

    def _find_own_by_tag(self, tag: int | None):
        if tag is None:
            return None
        for group in (self.bot.structures, self.bot.units, self.bot.workers, self.bot.townhalls):
            unit = next((item for item in group if item.tag == tag), None)
            if unit is not None:
                return unit
        return None

    def _point_key(self, point: Point2) -> tuple[int, int]:
        return (round(point.x), round(point.y))
