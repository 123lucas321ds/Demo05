from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Callable

from strategy.facts import WorldFacts


@dataclass(frozen=True)
class ConditionTrace:
    label: str
    result: bool
    detail: str = ""

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


ConditionCallback = Callable[[dict[str, Any]], bool]


class ConditionEvaluator:
    """Pure condition evaluator over WorldFacts plus explicit callbacks.

    The evaluator intentionally has no side effects. Higher-level policy
    decisions should live in the orchestrator / matcher, not here.
    """

    def __init__(self, named_conditions: dict[str, Any] | None = None) -> None:
        self.named_conditions = named_conditions or {}
        self.last_trace: list[ConditionTrace] = []

    def evaluate(
        self,
        node: dict[str, Any] | list[Any] | str | None,
        facts: WorldFacts,
        *,
        callbacks: dict[str, ConditionCallback] | None = None,
    ) -> bool:
        self.last_trace = []
        return self._eval(node, facts, callbacks or {})

    def _eval(
        self,
        node: dict[str, Any] | list[Any] | str | None,
        facts: WorldFacts,
        callbacks: dict[str, ConditionCallback],
    ) -> bool:
        if node is None:
            return True
        if isinstance(node, str):
            return self._eval_named(node, facts, callbacks)
        if isinstance(node, list):
            return all(self._eval(item, facts, callbacks) for item in node)
        if "all" in node:
            result = all(self._eval(item, facts, callbacks) for item in node["all"])
            self.last_trace.append(ConditionTrace("all", result))
            return result
        if "any" in node:
            result = any(self._eval(item, facts, callbacks) for item in node["any"])
            self.last_trace.append(ConditionTrace("any", result))
            return result
        if "not" in node:
            result = not self._eval(node["not"], facts, callbacks)
            self.last_trace.append(ConditionTrace("not", result))
            return result
        if "condition" in node or "ref" in node:
            return self._eval_named(str(node.get("condition", node.get("ref"))), facts, callbacks)
        if "fact" in node:
            return self._eval_fact(node, facts)
        return self._eval_legacy_type(node, facts, callbacks)

    def _eval_named(
        self,
        name: str,
        facts: WorldFacts,
        callbacks: dict[str, ConditionCallback],
    ) -> bool:
        if name in callbacks:
            result = callbacks[name]({"type": name})
            self.last_trace.append(ConditionTrace(name, result, "callback"))
            return result
        condition = self.named_conditions.get(name)
        if condition is None:
            raise ValueError(f"Unknown named condition: {name}")
        expr = condition.get("expr", condition) if isinstance(condition, dict) else condition
        result = self._eval(expr, facts, callbacks)
        self.last_trace.append(ConditionTrace(name, result, "named"))
        return result

    def _eval_fact(self, node: dict[str, Any], facts: WorldFacts) -> bool:
        path = str(node["fact"])
        op = str(node.get("op", "=="))
        expected = node.get("value", True)
        actual = facts.value(path)
        result = self._compare(actual, op, expected)
        self.last_trace.append(ConditionTrace(path, result, f"{actual!r} {op} {expected!r}"))
        return result

    def _eval_legacy_type(
        self,
        condition: dict[str, Any],
        facts: WorldFacts,
        callbacks: dict[str, ConditionCallback],
    ) -> bool:
        kind = str(condition.get("type", ""))
        if kind in callbacks:
            result = callbacks[kind](condition)
            self.last_trace.append(ConditionTrace(kind, result, "callback"))
            return result

        value = int(condition.get("value", condition.get("amount", 0)))
        mapping: dict[str, tuple[str, str, object]] = {
            "minerals_gte": ("minerals", ">=", value),
            "minerals_gt": ("minerals", ">", value),
            "vespene_gte": ("vespene", ">=", value),
            "gas_gte": ("vespene", ">=", value),
            "vespene_gt": ("vespene", ">", value),
            "gas_gt": ("vespene", ">", value),
            "army_count_gte": ("army_count", ">=", value),
            "army_count_gt": ("army_count", ">", value),
            "army_count_lte": ("army_count", "<=", value),
            "army_count_lt": ("army_count", "<", value),
            "marine_count_gte": ("marine_count", ">=", value),
            "marine_count_lt": ("marine_count", "<", value),
            "reaper_count_gte": ("reaper_count", ">=", value),
            "reaper_count_lt": ("reaper_count", "<", value),
            "marauder_count_gte": ("marauder_count", ">=", value),
            "marauder_count_lt": ("marauder_count", "<", value),
            "ghost_count_gte": ("ghost_count", ">=", value),
            "ghost_count_lt": ("ghost_count", "<", value),
            "tank_count_gte": ("tank_count", ">=", value),
            "tank_count_lt": ("tank_count", "<", value),
            "hellion_count_gte": ("hellion_count", ">=", value),
            "hellion_count_lt": ("hellion_count", "<", value),
            "hellbat_count_gte": ("hellbat_count", ">=", value),
            "hellbat_count_lt": ("hellbat_count", "<", value),
            "widow_mine_count_gte": ("widow_mine_count", ">=", value),
            "widow_mine_count_lt": ("widow_mine_count", "<", value),
            "cyclone_count_gte": ("cyclone_count", ">=", value),
            "cyclone_count_lt": ("cyclone_count", "<", value),
            "thor_count_gte": ("thor_count", ">=", value),
            "thor_count_lt": ("thor_count", "<", value),
            "viking_count_gte": ("viking_count", ">=", value),
            "viking_count_lt": ("viking_count", "<", value),
            "medivac_count_gte": ("medivac_count", ">=", value),
            "medivac_count_lt": ("medivac_count", "<", value),
            "liberator_count_gte": ("liberator_count", ">=", value),
            "liberator_count_lt": ("liberator_count", "<", value),
            "raven_count_gte": ("raven_count", ">=", value),
            "raven_count_lt": ("raven_count", "<", value),
            "banshee_count_gte": ("banshee_count", ">=", value),
            "banshee_count_lt": ("banshee_count", "<", value),
            "battlecruiser_count_gte": ("battlecruiser_count", ">=", value),
            "battlecruiser_count_lt": ("battlecruiser_count", "<", value),
            "townhalls_ready_gte": ("townhalls_ready", ">=", value),
            "supply_used_gte": ("supply_used", ">=", value),
            "enemy_army_count_gte": ("enemy_visible_army_count", ">=", value),
            "visible_enemy_army_gte": ("enemy_visible_army_count", ">=", value),
            "enemy_army_count_lt": ("enemy_visible_army_count", "<", value),
            "visible_enemy_army_lt": ("enemy_visible_army_count", "<", value),
            "enemy_worker_count_gte": ("enemy_visible_worker_count", ">=", value),
            "enemy_worker_count_lt": ("enemy_visible_worker_count", "<", value),
        }
        if kind in mapping:
            field_name, op, expected = mapping[kind]
            actual = facts.value(field_name)
            result = self._compare(actual, op, expected)
            self.last_trace.append(ConditionTrace(kind, result, f"{actual!r} {op} {expected!r}"))
            return result
        if kind == "enemy_has_natural":
            expected = bool(condition.get("value", True))
            result = facts.enemy_has_natural is expected
            self.last_trace.append(ConditionTrace(kind, result, f"{facts.enemy_has_natural!r} is {expected!r}"))
            return result
        if kind in {"enemy_has_no_natural", "enemy_no_natural"}:
            result = not facts.enemy_has_natural
            self.last_trace.append(ConditionTrace(kind, result))
            return result
        if kind == "enemy_army_near_base":
            base_name = str(condition.get("base", "natural")).lower()
            result = facts.enemy_army_near_main if base_name == "main" else facts.enemy_army_near_natural
            self.last_trace.append(ConditionTrace(kind, result, base_name))
            return result
        if kind == "enemy_rush_detected":
            result = facts.enemy_rush_detected
            self.last_trace.append(ConditionTrace(kind, result))
            return result
        if kind == "enemy_info_stale":
            target = str(condition.get("target", "enemy_natural")).lower()
            freshness = {
                "enemy_main": facts.enemy_main_freshness,
                "main": facts.enemy_main_freshness,
                "enemy_army": facts.enemy_army_freshness,
                "army": facts.enemy_army_freshness,
            }.get(target, facts.enemy_natural_freshness)
            result = freshness >= value
            self.last_trace.append(ConditionTrace(kind, result, f"{target} freshness {freshness} >= {value}"))
            return result
        raise ValueError(f"Unknown transition condition type: {kind}")

    def _compare(self, actual: object, op: str, expected: object) -> bool:
        if op in {"==", "eq"}:
            return actual == expected
        if op in {"!=", "ne"}:
            return actual != expected
        if op in {">=", "gte"}:
            return float(actual) >= float(expected)  # type: ignore[arg-type]
        if op in {">", "gt"}:
            return float(actual) > float(expected)  # type: ignore[arg-type]
        if op in {"<=", "lte"}:
            return float(actual) <= float(expected)  # type: ignore[arg-type]
        if op in {"<", "lt"}:
            return float(actual) < float(expected)  # type: ignore[arg-type]
        if op == "contains":
            return expected in actual  # type: ignore[operator]
        raise ValueError(f"Unknown condition operator: {op}")
