from __future__ import annotations

from typing import Any

from strategy.conditions import ConditionEvaluator
from strategy.facts import build_world_facts
from strategy.recovery import RecoveryMatcher, RecoveryReport


class StrategyCoordinator:
    """Coordinates facts and state recovery across macro, army, and scout."""

    def __init__(
        self,
        bot: Any,
        *,
        named_conditions: dict[str, Any] | None = None,
        recovery_config: dict[str, Any] | None = None,
    ) -> None:
        self.bot = bot
        self.condition_evaluator = ConditionEvaluator(named_conditions)
        self.recovery_matcher = RecoveryMatcher(recovery_config)
        self.recovery_report = RecoveryReport()

    def refresh_facts(self, iteration: int) -> None:
        bot = self.bot
        bot.strategy_mode = bot._derive_strategy_mode()
        bot.facts = build_world_facts(
            bot,
            iteration=iteration,
            intel=bot.scout.intel,
            macro_phase=bot.strategy_state,
            macro_phase_index=bot.phase_index,
            army_state=bot.army_state,
            strategy_mode=bot.strategy_mode,
        )

    def reconcile_macro_state(self) -> None:
        bot = self.bot
        selected, report = self.recovery_matcher.match_macro_phase(
            bot.macro_phases,
            current_index=bot.phase_index,
            goal_satisfied=bot._goal_satisfied_for,
            phase_available=bot._macro_phase_available,
        )
        self.recovery_report.macro_changed = report.macro_changed
        self.recovery_report.macro_selected = report.macro_selected
        self.recovery_report.macro_reason = report.macro_reason
        self.recovery_report.macro_candidates = report.macro_candidates

        if selected != bot.phase_index:
            bot.phase_index = selected
            bot.strategy_state = (
                bot.macro_phases[selected].name
                if selected < len(bot.macro_phases)
                else "MACRO_COMPLETE"
            )

    def reconcile_army_state(self) -> None:
        bot = self.bot
        if bot.facts is None:
            return
        selected, report = self.recovery_matcher.match_army_state(
            bot.army_phases,
            current_index=bot.army_phase_index,
            facts=bot.facts,
            macro_phase_at_least=lambda name: (
                (index := bot._optional_macro_phase_index(name)) is not None
                and bot.phase_index >= index
            ),
            attack_count=bot.config.attack_army_count,
            retreat_count=bot.config.retreat_army_count,
        )
        self.recovery_report.army_changed = report.army_changed
        self.recovery_report.army_selected = report.army_selected
        self.recovery_report.army_reason = report.army_reason
        self.recovery_report.army_candidates = report.army_candidates

        if selected != bot.army_phase_index:
            bot.army_phase_index = selected
            bot.army_state = bot.army_phases[selected].name
