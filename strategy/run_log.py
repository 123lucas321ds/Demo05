from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sc2.ids.unit_typeid import UnitTypeId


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


@dataclass
class PhaseStats:
    domain: str
    name: str
    start_iteration: int
    entry_reason: str = "initial"
    entry_army_count: int = 0
    entry_minerals: int = 0
    entry_vespene: int = 0
    samples: int = 0
    max_minerals: int = 0
    max_vespene: int = 0
    max_army_count: int = 0
    min_army_count: int | None = None
    supply_block_frames: int = 0
    production_idle_frames: int = 0
    order_count: int = 0
    skipped_orders: int = 0
    blocked_reasons: Counter[str] = field(default_factory=Counter)
    last_goal_progress: dict[str, dict[str, int]] = field(default_factory=dict)
    last_groups: dict[str, int] = field(default_factory=dict)

    def update_common(self, bot: Any, delta: int) -> None:
        army_count = bot.units.of_type(ARMY_TYPES).amount
        self.samples += 1
        self.max_minerals = max(self.max_minerals, bot.minerals)
        self.max_vespene = max(self.max_vespene, bot.vespene)
        self.max_army_count = max(self.max_army_count, army_count)
        self.min_army_count = (
            army_count if self.min_army_count is None else min(self.min_army_count, army_count)
        )
        if bot.supply_left <= 0:
            self.supply_block_frames += max(0, delta)

    def to_summary(
        self,
        end_iteration: int,
        exit_reason: str,
        exit_snapshot: dict[str, int],
    ) -> dict[str, object]:
        return {
            "event": "PHASE_SUMMARY",
            "level": "L1",
            "domain": self.domain,
            "name": self.name,
            "start_iteration": self.start_iteration,
            "end_iteration": end_iteration,
            "duration": max(0, end_iteration - self.start_iteration),
            "entry_reason": self.entry_reason,
            "exit_reason": exit_reason,
            "entry_army_count": self.entry_army_count,
            "exit_army_count": exit_snapshot["army_count"],
            "entry_minerals": self.entry_minerals,
            "exit_minerals": exit_snapshot["minerals"],
            "entry_vespene": self.entry_vespene,
            "exit_vespene": exit_snapshot["vespene"],
            "samples": self.samples,
            "max_minerals": self.max_minerals,
            "max_vespene": self.max_vespene,
            "max_army_count": self.max_army_count,
            "min_army_count": self.min_army_count or 0,
            "supply_block_frames": self.supply_block_frames,
            "production_idle_frames": self.production_idle_frames,
            "order_count": self.order_count,
            "skipped_orders": self.skipped_orders,
            "blocked_reasons": dict(self.blocked_reasons),
            "goal_progress": self.last_goal_progress,
            "groups": self.last_groups,
        }


class RunLogAggregator:
    """Low-noise run logging for Run Analyst.

    Default output:
    - L1 PHASE_SUMMARY when macro/army/scout phases end.
    - L2 LOG_EVENT for transitions and major warnings.
    - L0 RUN_ANALYSIS_SUMMARY at game end.

    L3 BOT_STATUS snapshots are opt-in through debug.emit_bot_status.
    """

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        config = config or {}
        self.snapshot_interval = int(config.get("status_interval", 224))
        self.emit_bot_status = bool(config.get("emit_bot_status", False))
        self.emit_l2_events = bool(config.get("emit_l2_events", True))
        self.emit_scout_phase_summaries = bool(config.get("emit_scout_phase_summaries", False))
        self.min_phase_summary_duration = int(config.get("min_phase_summary_duration", 56))
        self.recovery_event_cooldown = int(config.get("recovery_event_cooldown", 224))
        self.context = {
            key: config[key]
            for key in ("config_id", "round_id", "experiment_id", "run_id", "game_index")
            if key in config
        }
        self.log_dir = Path(str(config["log_dir"])) if config.get("log_dir") else None
        self.events_path = self.log_dir / "events.jsonl" if self.log_dir is not None else None
        self.summary_path = self.log_dir / "summary.json" if self.log_dir is not None else None
        if self.log_dir is not None:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            if self.events_path is not None:
                self.events_path.write_text("", encoding="utf-8")
        self.last_snapshot_iteration = -10_000
        self.last_iteration = 0
        self.last_recovery_event_iteration = -10_000

        self.macro_stats: PhaseStats | None = None
        self.army_stats: PhaseStats | None = None
        self.scout_stats: PhaseStats | None = None

        self.macro_path: list[str] = []
        self.army_path: list[str] = []
        self.scout_path: list[str] = []
        self.events: list[dict[str, object]] = []

        self.max_army_count = 0
        self.max_minerals = 0
        self.max_vespene = 0
        self.supply_block_frames = 0
        self.production_idle_frames = 0
        self.recovery_changed_count = 0
        self.addon_relocation_count = 0
        self.first_expand_iteration: int | None = None
        self.first_attack_iteration: int | None = None
        self.top_risks: Counter[str] = Counter()

    def start(self, bot: Any, iteration: int = 0) -> None:
        self.last_iteration = iteration
        snapshot = self._phase_snapshot(bot)
        self.macro_stats = PhaseStats("macro", bot.strategy_state, iteration, **snapshot)
        self.army_stats = PhaseStats("army", bot.army_state, iteration, **snapshot)
        self.scout_stats = PhaseStats(
            "scout",
            bot.scout.status().get("state", "idle"),
            iteration,
            **snapshot,
        )
        self.macro_path = [bot.strategy_state]
        self.army_path = [bot.army_state]
        self.scout_path = [str(bot.scout.status().get("state", "idle"))]

    def observe(self, bot: Any, iteration: int) -> None:
        if self.macro_stats is None:
            self.start(bot, iteration)
        assert self.macro_stats is not None
        assert self.army_stats is not None
        assert self.scout_stats is not None

        delta = max(0, iteration - self.last_iteration)
        self.last_iteration = iteration
        self._update_global(bot, delta)

        macro_reason = getattr(bot, "_last_macro_transition_reason", None)
        army_reason = getattr(bot, "_last_army_transition_reason", None)
        if macro_reason is None and bot.recovery_report.macro_changed:
            macro_reason = {
                "type": "recovery",
                "reason": bot.recovery_report.macro_reason,
                "selected": bot.recovery_report.macro_selected,
            }
        if army_reason is None and bot.recovery_report.army_changed:
            army_reason = {
                "type": "recovery",
                "reason": bot.recovery_report.army_reason,
                "selected": bot.recovery_report.army_selected,
            }
        self._maybe_transition(bot, iteration, "macro", bot.strategy_state, macro_reason)
        self._maybe_transition(bot, iteration, "army", bot.army_state, army_reason)
        scout_state = str(bot.scout.status().get("state", "idle"))
        self._maybe_transition(bot, iteration, "scout", scout_state, None)

    def sample(self, bot: Any, iteration: int, snapshot: dict[str, object] | None = None) -> None:
        if iteration - self.last_snapshot_iteration < self.snapshot_interval:
            return
        previous_snapshot = self.last_snapshot_iteration
        self.last_snapshot_iteration = iteration

        delta = 0 if previous_snapshot < 0 else max(0, iteration - previous_snapshot)
        for stats in (self.macro_stats, self.army_stats, self.scout_stats):
            if stats is not None:
                stats.update_common(bot, delta)

        if self.macro_stats is not None:
            macro_status = bot.macro.status()
            watchdog = macro_status.get("production_watchdog", {})
            idle = (
                int(watchdog.get("idle_barracks", 0))
                + int(watchdog.get("idle_factories", 0))
                + int(watchdog.get("idle_starports", 0))
            )
            if idle > 0:
                self.macro_stats.production_idle_frames += delta
            blocked_reason = macro_status.get("blocked_reason")
            if blocked_reason:
                self.macro_stats.blocked_reasons[str(blocked_reason)] += 1
            self.macro_stats.last_goal_progress = self._goal_progress(bot)

        if self.army_stats is not None:
            army_status = bot.army.status()
            self.army_stats.last_groups = dict(army_status.get("groups", {}))
            self.army_stats.order_count += int(army_status.get("order_count", 0))
            self.army_stats.skipped_orders += int(army_status.get("skipped_orders", 0))

        if self.emit_bot_status and snapshot is not None:
            self._emit("BOT_STATUS", {"level": "L3", **snapshot})

    def finalize(self, bot: Any, result: str, iteration: int | None = None) -> dict[str, object]:
        final_iteration = iteration if iteration is not None else self.last_iteration
        self._close_phase(bot, "macro", final_iteration, f"game_end:{result}")
        self._close_phase(bot, "army", final_iteration, f"game_end:{result}")
        self._close_phase(bot, "scout", final_iteration, f"game_end:{result}")

        summary = {
            "event": "RUN_ANALYSIS_SUMMARY",
            "level": "L0",
            "result": result,
            "duration_iteration": final_iteration,
            "macro_path": self._dedupe_path(self.macro_path),
            "army_path": self._dedupe_path(self.army_path),
            "scout_path": self._dedupe_path(self.scout_path),
            "first_expand_iteration": self.first_expand_iteration,
            "first_attack_iteration": self.first_attack_iteration,
            "max_army_count": self.max_army_count,
            "max_minerals": self.max_minerals,
            "max_vespene": self.max_vespene,
            "supply_block_frames": self.supply_block_frames,
            "production_idle_frames": self.production_idle_frames,
            "recovery_changed_count": self.recovery_changed_count,
            "addon_relocation_count": self.addon_relocation_count,
            "top_risks": [item for item, _count in self.top_risks.most_common(5)],
            "final_macro_state": bot.strategy_state,
            "final_army_state": bot.army_state,
            "final_scout_state": bot.scout.status().get("state", "idle"),
        }
        self._emit("RUN_ANALYSIS_SUMMARY", summary)
        if self.summary_path is not None:
            self.summary_path.parent.mkdir(parents=True, exist_ok=True)
            self.summary_path.write_text(
                json.dumps({**self.context, **summary}, indent=2),
                encoding="utf-8",
            )
        return summary

    def _maybe_transition(
        self,
        bot: Any,
        iteration: int,
        domain: str,
        current: str,
        reason: dict[str, object] | None,
    ) -> None:
        stats = self._stats_for(domain)
        if stats is None or stats.name == current:
            return

        exit_reason = self._reason_text(reason)
        if domain == "scout" and not self.emit_scout_phase_summaries:
            self._open_phase(bot, domain, current, iteration, exit_reason)
            self.scout_path.append(current)
            return
        self._close_phase(bot, domain, iteration, exit_reason)
        self._open_phase(bot, domain, current, iteration, exit_reason)

        event = {
            "event": "STATE_TRANSITION",
            "level": "L2",
            "domain": domain,
            "iteration": iteration,
            "from": stats.name,
            "to": current,
            "reason": exit_reason,
            "snapshot": self._transition_snapshot(bot),
        }
        if reason:
            event["detail"] = reason
            if "condition_trace" in reason:
                event["condition_trace"] = reason["condition_trace"]
        self._record_event(event)

        if domain == "macro":
            self.macro_path.append(current)
            if current in {"EXPAND_NATURAL", "BASE2_OPENING"} and self.first_expand_iteration is None:
                self.first_expand_iteration = iteration
        elif domain == "army":
            self.army_path.append(current)
            if current == "ATTACK" and self.first_attack_iteration is None:
                self.first_attack_iteration = iteration
        else:
            self.scout_path.append(current)

    def _open_phase(
        self,
        bot: Any,
        domain: str,
        name: str,
        iteration: int,
        entry_reason: str,
    ) -> None:
        stats = PhaseStats(
            domain,
            name,
            iteration,
            entry_reason=entry_reason,
            **self._phase_snapshot(bot),
        )
        if domain == "macro":
            self.macro_stats = stats
        elif domain == "army":
            self.army_stats = stats
        else:
            self.scout_stats = stats

    def _close_phase(self, bot: Any, domain: str, iteration: int, exit_reason: str) -> None:
        stats = self._stats_for(domain)
        if stats is None:
            return
        duration = max(0, iteration - stats.start_iteration)
        if domain != "macro" and duration < self.min_phase_summary_duration:
            if domain == "army":
                self.top_risks["rapid army state oscillation"] += 1
            return
        if domain == "scout" and not self.emit_scout_phase_summaries:
            return
        self._emit(
            "PHASE_SUMMARY",
            stats.to_summary(iteration, exit_reason, self._current_counts(bot)),
        )

    def _stats_for(self, domain: str) -> PhaseStats | None:
        if domain == "macro":
            return self.macro_stats
        if domain == "army":
            return self.army_stats
        return self.scout_stats

    def _update_global(self, bot: Any, delta: int) -> None:
        army_count = bot.units.of_type(ARMY_TYPES).amount
        self.max_army_count = max(self.max_army_count, army_count)
        self.max_minerals = max(self.max_minerals, bot.minerals)
        self.max_vespene = max(self.max_vespene, bot.vespene)
        if bot.supply_left <= 0:
            self.supply_block_frames += delta

        macro_status = bot.macro.status()
        watchdog = macro_status.get("production_watchdog", {})
        idle = (
            int(watchdog.get("idle_barracks", 0))
            + int(watchdog.get("idle_factories", 0))
            + int(watchdog.get("idle_starports", 0))
        )
        if idle > 0:
            self.production_idle_frames += delta
            self.top_risks["production idle detected"] += 1
        if bot.minerals >= 1000 or bot.vespene >= 1000:
            self.top_risks["large resource float"] += 1
        if macro_status.get("blocked_reason"):
            self.top_risks[f"macro blocked: {macro_status['blocked_reason']}"] += 1

        recovery = bot.recovery_report
        if recovery.macro_changed or recovery.army_changed:
            self.recovery_changed_count += 1
            since_last_event = (
                None
                if self.last_recovery_event_iteration < 0
                else self.last_iteration - self.last_recovery_event_iteration
            )
            if self.last_iteration - self.last_recovery_event_iteration >= self.recovery_event_cooldown:
                self.last_recovery_event_iteration = self.last_iteration
                self._record_event(
                    {
                        "event": "RECOVERY_MATCH",
                        "level": "L2",
                        "iteration": self.last_iteration,
                        "macro_changed": recovery.macro_changed,
                        "army_changed": recovery.army_changed,
                        "macro_selected": recovery.macro_selected,
                        "army_selected": recovery.army_selected,
                        "macro_reason": recovery.macro_reason,
                        "army_reason": recovery.army_reason,
                        "recovery_changed_count": self.recovery_changed_count,
                        "since_last_recovery_event": since_last_event,
                        "snapshot": self._transition_snapshot(bot),
                    }
                )
        self.addon_relocation_count = max(
            self.addon_relocation_count,
            int(macro_status.get("addon_remediation_count", 0)),
        )

    def _goal_progress(self, bot: Any) -> dict[str, dict[str, int]]:
        goal = bot._macro_goal()
        current = {
            "scv_count": bot.workers.amount,
            "command_center_count": bot.townhalls.ready.amount,
            "refinery_count": bot.structures(UnitTypeId.REFINERY).amount,
            "barracks_count": bot.structures(UnitTypeId.BARRACKS).amount,
            "barracks_tech_labs": bot.structures(UnitTypeId.BARRACKSTECHLAB).amount,
            "barracks_reactors": bot.structures(UnitTypeId.BARRACKSREACTOR).amount,
            "factory_count": bot.structures(UnitTypeId.FACTORY).amount,
            "factory_tech_labs": bot.structures(UnitTypeId.FACTORYTECHLAB).amount,
            "factory_reactors": bot.structures(UnitTypeId.FACTORYREACTOR).amount,
            "starport_count": bot.structures(UnitTypeId.STARPORT).amount,
            "starport_tech_labs": bot.structures(UnitTypeId.STARPORTTECHLAB).amount,
            "starport_reactors": bot.structures(UnitTypeId.STARPORTREACTOR).amount,
            "engineering_bay_count": bot.structures(UnitTypeId.ENGINEERINGBAY).amount,
            "armory_count": bot.structures(UnitTypeId.ARMORY).amount,
            "ghost_academy_count": bot.structures(UnitTypeId.GHOSTACADEMY).amount,
            "fusion_core_count": bot.structures(UnitTypeId.FUSIONCORE).amount,
            "bunker_count": bot.structures(UnitTypeId.BUNKER).amount,
            "missile_turret_count": bot.structures(UnitTypeId.MISSILETURRET).amount,
            "sensor_tower_count": bot.structures(UnitTypeId.SENSORTOWER).amount,
            "marine_count": bot.units(UnitTypeId.MARINE).amount,
            "reaper_count": bot.units(UnitTypeId.REAPER).amount,
            "marauder_count": bot.units(UnitTypeId.MARAUDER).amount,
            "ghost_count": bot.units(UnitTypeId.GHOST).amount,
            "siege_tank_count": (
                bot.units(UnitTypeId.SIEGETANK).amount
                + bot.units(UnitTypeId.SIEGETANKSIEGED).amount
            ),
            "hellion_count": bot.units(UnitTypeId.HELLION).amount,
            "hellbat_count": bot.units(UnitTypeId.HELLIONTANK).amount,
            "widow_mine_count": bot.units(UnitTypeId.WIDOWMINE).amount,
            "cyclone_count": bot.units(UnitTypeId.CYCLONE).amount,
            "thor_count": bot.units(UnitTypeId.THOR).amount,
            "viking_count": (
                bot.units(UnitTypeId.VIKINGFIGHTER).amount
                + bot.units(UnitTypeId.VIKINGASSAULT).amount
            ),
            "medivac_count": bot.units(UnitTypeId.MEDIVAC).amount,
            "liberator_count": bot.units(UnitTypeId.LIBERATOR).amount,
            "raven_count": bot.units(UnitTypeId.RAVEN).amount,
            "banshee_count": bot.units(UnitTypeId.BANSHEE).amount,
            "battlecruiser_count": bot.units(UnitTypeId.BATTLECRUISER).amount,
        }
        progress: dict[str, dict[str, int]] = {}
        for field_name, actual in current.items():
            target = int(getattr(goal, field_name))
            if target <= 0:
                continue
            progress[field_name] = {
                "current": actual,
                "target": target,
                "missing": max(0, target - actual),
            }
        return progress

    def _record_event(self, event: dict[str, object]) -> None:
        self.events.append(event)
        if self.emit_l2_events:
            self._emit("LOG_EVENT", event)

    def _phase_snapshot(self, bot: Any) -> dict[str, int]:
        return {
            "entry_army_count": bot.units.of_type(ARMY_TYPES).amount,
            "entry_minerals": bot.minerals,
            "entry_vespene": bot.vespene,
        }

    def _current_counts(self, bot: Any) -> dict[str, int]:
        return {
            "army_count": bot.units.of_type(ARMY_TYPES).amount,
            "minerals": bot.minerals,
            "vespene": bot.vespene,
        }

    def _transition_snapshot(self, bot: Any) -> dict[str, object]:
        return {
            "army_count": bot.units.of_type(ARMY_TYPES).amount,
            "minerals": bot.minerals,
            "vespene": bot.vespene,
            "supply_left": bot.supply_left,
            "macro_state": bot.strategy_state,
            "army_state": bot.army_state,
            "scout_state": bot.scout.status().get("state", "idle"),
        }

    def _reason_text(self, reason: dict[str, object] | None) -> str:
        if not reason:
            return "state changed"
        return str(reason.get("reason", reason.get("type", "state changed")))

    def _emit(self, prefix: str, payload: dict[str, object]) -> None:
        enriched = {**self.context, **payload}
        print(prefix + " " + json.dumps(enriched), flush=True)
        if self.events_path is not None:
            self.events_path.parent.mkdir(parents=True, exist_ok=True)
            with self.events_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"prefix": prefix, **enriched}) + "\n")

    def _dedupe_path(self, path: list[str]) -> list[str]:
        result: list[str] = []
        for item in path:
            if not result or result[-1] != item:
                result.append(item)
        return result
