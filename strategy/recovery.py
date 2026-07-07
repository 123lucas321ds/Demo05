from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Sequence

from macro.models import MacroGoal
from strategy.facts import WorldFacts


GoalSatisfied = Callable[[MacroGoal], bool]
PhaseAvailable = Callable[[Any], bool]


@dataclass(frozen=True)
class CandidateScore:
    name: str
    index: int
    score: float
    reason: str

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass
class RecoveryReport:
    macro_changed: bool = False
    army_changed: bool = False
    macro_selected: str | None = None
    army_selected: str | None = None
    macro_reason: str = ""
    army_reason: str = ""
    macro_candidates: list[CandidateScore] = field(default_factory=list)
    army_candidates: list[CandidateScore] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {
            "macro_changed": self.macro_changed,
            "army_changed": self.army_changed,
            "macro_selected": self.macro_selected,
            "army_selected": self.army_selected,
            "macro_reason": self.macro_reason,
            "army_reason": self.army_reason,
            "macro_candidates": [item.to_dict() for item in self.macro_candidates],
            "army_candidates": [item.to_dict() for item in self.army_candidates],
        }


class RecoveryMatcher:
    """Fact-driven state reconciliation for the first recovery iteration."""

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.config = config or {}

    def match_macro_phase(
        self,
        phases: Sequence[Any],
        *,
        current_index: int,
        goal_satisfied: GoalSatisfied,
        phase_available: PhaseAvailable | None = None,
    ) -> tuple[int, RecoveryReport]:
        report = RecoveryReport()
        if not phases:
            return current_index, report

        is_available = phase_available or (lambda phase: True)
        candidates: list[CandidateScore] = []
        selected = len(phases)
        for index, phase in enumerate(phases):
            if not is_available(phase):
                candidates.append(CandidateScore(phase.name, index, -1.0, "phase requires condition is false"))
                continue
            satisfied = goal_satisfied(phase.goal)
            score = 1.0 if satisfied else 0.0
            reason = "goal satisfied" if satisfied else "first unsatisfied goal"
            candidates.append(CandidateScore(phase.name, index, score, reason))
            if not satisfied:
                selected = index
                break

        if selected >= len(phases):
            selected = len(phases)
            selected_name = "MACRO_COMPLETE"
            reason = "all macro goals currently satisfied"
        else:
            selected_name = phases[selected].name
            reason = "recover to first currently unsatisfied macro goal"

        report.macro_candidates = candidates
        report.macro_selected = selected_name
        report.macro_reason = reason
        report.macro_changed = selected != current_index
        return selected, report

    def match_army_state(
        self,
        phases: Sequence[Any],
        *,
        current_index: int,
        facts: WorldFacts,
        macro_phase_at_least: Callable[[str], bool],
        attack_count: int,
        retreat_count: int,
    ) -> tuple[int, RecoveryReport]:
        report = RecoveryReport()
        if not phases:
            return current_index, report

        by_name = {phase.name: index for index, phase in enumerate(phases)}
        selected = current_index
        reason = "keep current army state"

        if not macro_phase_at_least("EXPAND_NATURAL") and "HOLD_RAMP" in by_name:
            selected = by_name["HOLD_RAMP"]
            reason = "pre-expansion defensive posture"
        elif facts.army_count < retreat_count and "RETREAT" in by_name:
            selected = by_name["RETREAT"]
            reason = "army below retreat threshold"
        elif (
            facts.army_count >= attack_count
            and macro_phase_at_least("EXPAND_NATURAL")
            and "ATTACK" in by_name
        ):
            selected = by_name["ATTACK"]
            reason = "army has attack threshold after expansion"
        elif macro_phase_at_least("EXPAND_NATURAL") and "REGROUP_NATURAL" in by_name:
            selected = by_name["REGROUP_NATURAL"]
            reason = "expanded but not enough army to attack"
        elif "HOLD_RAMP" in by_name:
            selected = by_name["HOLD_RAMP"]
            reason = "fallback defensive posture"

        report.army_selected = phases[selected].name
        report.army_reason = reason
        report.army_changed = selected != current_index
        report.army_candidates = [
            CandidateScore(
                name=phase.name,
                index=index,
                score=1.0 if index == selected else 0.0,
                reason=reason if index == selected else "not selected",
            )
            for index, phase in enumerate(phases)
        ]
        return selected, report
