from __future__ import annotations

from dataclasses import dataclass, field, fields

from sc2.bot_ai import BotAI
from sc2.ids.unit_typeid import UnitTypeId

from scout.models import EnemyIntel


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
class WorldFacts:
    iteration: int
    minerals: int
    vespene: int
    supply_used: int
    supply_cap: int
    supply_left: int
    worker_count: int
    townhalls: int
    townhalls_ready: int
    army_count: int
    marine_count: int
    reaper_count: int
    marauder_count: int
    ghost_count: int
    tank_count: int
    hellion_count: int
    hellbat_count: int
    widow_mine_count: int
    cyclone_count: int
    thor_count: int
    viking_count: int
    medivac_count: int
    liberator_count: int
    raven_count: int
    banshee_count: int
    battlecruiser_count: int
    barracks_count: int
    factory_count: int
    barracks_reactors: int
    barracks_tech_labs: int
    factory_tech_labs: int
    factory_reactors: int
    starport_count: int
    starport_tech_labs: int
    starport_reactors: int
    engineering_bay_count: int
    armory_count: int
    ghost_academy_count: int
    fusion_core_count: int
    bunker_count: int
    missile_turret_count: int
    sensor_tower_count: int
    enemy_visible_army_count: int
    enemy_visible_worker_count: int
    enemy_has_natural: bool
    enemy_army_near_main: bool
    enemy_army_near_natural: bool
    enemy_rush_detected: bool
    enemy_main_freshness: int
    enemy_natural_freshness: int
    enemy_army_freshness: int
    known_enemy_tech: tuple[str, ...] = ()
    enemy_structure_counts: dict[str, int] = field(default_factory=dict)
    macro_phase: str = ""
    macro_phase_index: int = 0
    army_state: str = ""
    strategy_mode: str = "OPENING"

    def to_dict(self) -> dict[str, object]:
        return {item.name: getattr(self, item.name) for item in fields(self)}

    def value(self, path: str, default: object = None) -> object:
        aliases = {
            "self.minerals": "minerals",
            "self.vespene": "vespene",
            "self.supply_left": "supply_left",
            "self.worker_count": "worker_count",
            "self.townhalls": "townhalls",
            "self.townhalls_ready": "townhalls_ready",
            "self.army_count": "army_count",
            "self.marine_count": "marine_count",
            "self.reaper_count": "reaper_count",
            "self.marauder_count": "marauder_count",
            "self.ghost_count": "ghost_count",
            "self.tank_count": "tank_count",
            "self.hellion_count": "hellion_count",
            "self.hellbat_count": "hellbat_count",
            "self.widow_mine_count": "widow_mine_count",
            "self.cyclone_count": "cyclone_count",
            "self.thor_count": "thor_count",
            "self.viking_count": "viking_count",
            "self.medivac_count": "medivac_count",
            "self.liberator_count": "liberator_count",
            "self.raven_count": "raven_count",
            "self.banshee_count": "banshee_count",
            "self.battlecruiser_count": "battlecruiser_count",
            "army.count": "army_count",
            "army.marines": "marine_count",
            "army.tanks": "tank_count",
            "self.barracks_count": "barracks_count",
            "self.factory_count": "factory_count",
            "self.starport_count": "starport_count",
            "self.engineering_bay_count": "engineering_bay_count",
            "self.armory_count": "armory_count",
            "self.ghost_academy_count": "ghost_academy_count",
            "self.fusion_core_count": "fusion_core_count",
            "self.bunker_count": "bunker_count",
            "self.missile_turret_count": "missile_turret_count",
            "self.sensor_tower_count": "sensor_tower_count",
            "enemy.visible_army_count": "enemy_visible_army_count",
            "enemy.visible_worker_count": "enemy_visible_worker_count",
            "enemy.has_natural": "enemy_has_natural",
            "enemy.rush_detected": "enemy_rush_detected",
            "strategy.mode": "strategy_mode",
        }
        key = aliases.get(path, path.replace(".", "_"))
        return getattr(self, key, default)


def build_world_facts(
    bot: BotAI,
    *,
    iteration: int,
    intel: EnemyIntel,
    macro_phase: str,
    macro_phase_index: int,
    army_state: str,
    strategy_mode: str,
) -> WorldFacts:
    tank_count = bot.units(UnitTypeId.SIEGETANK).amount + bot.units(UnitTypeId.SIEGETANKSIEGED).amount
    viking_count = bot.units(UnitTypeId.VIKINGFIGHTER).amount + bot.units(UnitTypeId.VIKINGASSAULT).amount
    enemy_structure_counts = {
        unit_type.name: count
        for unit_type, count in intel.known_structure_counts.items()
    }
    return WorldFacts(
        iteration=iteration,
        minerals=bot.minerals,
        vespene=bot.vespene,
        supply_used=bot.supply_used,
        supply_cap=bot.supply_cap,
        supply_left=bot.supply_left,
        worker_count=bot.workers.amount,
        townhalls=bot.townhalls.amount,
        townhalls_ready=bot.townhalls.ready.amount,
        army_count=bot.units.of_type(ARMY_TYPES).amount,
        marine_count=bot.units(UnitTypeId.MARINE).amount,
        reaper_count=bot.units(UnitTypeId.REAPER).amount,
        marauder_count=bot.units(UnitTypeId.MARAUDER).amount,
        ghost_count=bot.units(UnitTypeId.GHOST).amount,
        tank_count=tank_count,
        hellion_count=bot.units(UnitTypeId.HELLION).amount,
        hellbat_count=bot.units(UnitTypeId.HELLIONTANK).amount,
        widow_mine_count=bot.units(UnitTypeId.WIDOWMINE).amount,
        cyclone_count=bot.units(UnitTypeId.CYCLONE).amount,
        thor_count=bot.units(UnitTypeId.THOR).amount,
        viking_count=viking_count,
        medivac_count=bot.units(UnitTypeId.MEDIVAC).amount,
        liberator_count=bot.units(UnitTypeId.LIBERATOR).amount,
        raven_count=bot.units(UnitTypeId.RAVEN).amount,
        banshee_count=bot.units(UnitTypeId.BANSHEE).amount,
        battlecruiser_count=bot.units(UnitTypeId.BATTLECRUISER).amount,
        barracks_count=bot.structures(UnitTypeId.BARRACKS).amount,
        factory_count=bot.structures(UnitTypeId.FACTORY).amount,
        barracks_reactors=bot.structures(UnitTypeId.BARRACKSREACTOR).amount,
        barracks_tech_labs=bot.structures(UnitTypeId.BARRACKSTECHLAB).amount,
        factory_tech_labs=bot.structures(UnitTypeId.FACTORYTECHLAB).amount,
        factory_reactors=bot.structures(UnitTypeId.FACTORYREACTOR).amount,
        starport_count=bot.structures(UnitTypeId.STARPORT).amount,
        starport_tech_labs=bot.structures(UnitTypeId.STARPORTTECHLAB).amount,
        starport_reactors=bot.structures(UnitTypeId.STARPORTREACTOR).amount,
        engineering_bay_count=bot.structures(UnitTypeId.ENGINEERINGBAY).amount,
        armory_count=bot.structures(UnitTypeId.ARMORY).amount,
        ghost_academy_count=bot.structures(UnitTypeId.GHOSTACADEMY).amount,
        fusion_core_count=bot.structures(UnitTypeId.FUSIONCORE).amount,
        bunker_count=bot.structures(UnitTypeId.BUNKER).amount,
        missile_turret_count=bot.structures(UnitTypeId.MISSILETURRET).amount,
        sensor_tower_count=bot.structures(UnitTypeId.SENSORTOWER).amount,
        enemy_visible_army_count=intel.visible_army_count,
        enemy_visible_worker_count=intel.visible_worker_count,
        enemy_has_natural=intel.enemy_has_natural,
        enemy_army_near_main=intel.enemy_army_near_main,
        enemy_army_near_natural=intel.enemy_army_near_natural,
        enemy_rush_detected=intel.rush_detected,
        enemy_main_freshness=iteration - intel.last_scouted_enemy_main_iteration,
        enemy_natural_freshness=iteration - max(
            intel.last_scouted_enemy_natural_iteration,
            intel.last_seen_enemy_natural_iteration,
        ),
        enemy_army_freshness=iteration - intel.last_seen_enemy_army_iteration,
        known_enemy_tech=tuple(sorted(intel.known_tech)),
        enemy_structure_counts=enemy_structure_counts,
        macro_phase=macro_phase,
        macro_phase_index=macro_phase_index,
        army_state=army_state,
        strategy_mode=strategy_mode,
    )
