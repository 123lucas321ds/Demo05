from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4


PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIGS_DIR = Path("bots/configs")
DEFAULT_BASE_CONFIG = DEFAULT_CONFIGS_DIR / "base.json"


@dataclass(frozen=True)
class RunSpec:
    index: int
    config_id: str | None
    round_id: str | None
    experiment_id: str
    run_id: str
    run_dir: Path
    command: list[str]
    process_log: Path

    def to_dict(self) -> dict[str, object]:
        data = asdict(self)
        data["run_dir"] = self.run_dir.as_posix()
        data["process_log"] = self.process_log.as_posix()
        return data


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Research-style experiment launcher for Demo05 SC2 state-machine runs.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )

    experiment = parser.add_argument_group("experiment")
    experiment.add_argument(
        "--experiment-id",
        default=None,
        help="Legacy flat result id. With --config-id, this is used as the round id when --round-id is omitted.",
    )
    experiment.add_argument(
        "--round-id",
        default=None,
        help="Workflow round id under CONFIG_ID, for example round_001. Defaults to the next round_NNN.",
    )
    experiment.add_argument("--run-id", default=None, help="Single-run id, used when --runs is 1.")
    experiment.add_argument("--run-prefix", default=None, help="Prefix for generated run ids.")
    experiment.add_argument("--runs", type=int, default=1, help="Number of independent runs.")
    experiment.add_argument("--parallel", type=int, default=1, help="Number of runs to execute in parallel.")
    experiment.add_argument("--log-root", type=Path, default=Path("results/experiments"))
    experiment.add_argument("--dry-run", action="store_true", help="Only write launch plan, do not start SC2.")

    game = parser.add_argument_group("game")
    game.add_argument("--map", default="Simple64")
    game.add_argument("--difficulty", default="VeryEasy")
    game.add_argument(
        "--opponent-race",
        default="Terran",
        choices=["Terran", "Zerg", "Protoss", "Random"],
        help="Computer opponent race.",
    )
    game.add_argument("--games", type=int, default=1, help="Games per run.")
    game.add_argument("--need-consecutive-wins", type=int, default=1)
    game.add_argument("--realtime", action="store_true")

    config = parser.add_argument_group("config")
    config.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Explicit state-machine config path. If omitted, --config-id is resolved under --configs-dir.",
    )
    config.add_argument(
        "--config-id",
        default=None,
        help="Derived config id, for example tvt_veryeasy_simple64 or tvz_medium_simple64.",
    )
    config.add_argument(
        "--configs-dir",
        type=Path,
        default=DEFAULT_CONFIGS_DIR,
        help="Directory that stores base.json and derived experiment configs.",
    )
    config.add_argument(
        "--config-base",
        type=Path,
        default=DEFAULT_BASE_CONFIG,
        help="Base config copied when a derived --config-id does not exist yet.",
    )
    config.add_argument("--stress-addons", action="store_true")
    config.add_argument("--stress-addon-count", type=int, default=None)

    runtime = parser.add_argument_group("runtime")
    runtime.add_argument("--python", default=sys.executable, help="Python executable for worker runs.")
    runtime.add_argument(
        "--bot-entry",
        type=Path,
        default=Path("bots/simple_terran_state_machine.py"),
        help="Single-run bot entrypoint.",
    )
    runtime.add_argument(
        "--timeout-seconds",
        type=int,
        default=None,
        help="Optional timeout for each run process.",
    )

    return parser.parse_args()


def safe_id(value: str) -> str:
    safe = "".join(char if char.isalnum() or char in {"-", "_"} else "_" for char in value)
    return safe.strip("_") or "unnamed"


def default_experiment_id() -> str:
    return "exp_" + datetime.now().strftime("%Y%m%d_%H%M%S")


def default_run_prefix() -> str:
    return "run"


def default_round_id(experiment_root: Path) -> str:
    max_index = 0
    if experiment_root.exists():
        for child in experiment_root.iterdir():
            if not child.is_dir() or not child.name.startswith("round_"):
                continue
            suffix = child.name[len("round_") :]
            if suffix.isdigit():
                max_index = max(max_index, int(suffix))
    return f"round_{max_index + 1:03d}"


def default_config_id(args: argparse.Namespace) -> str:
    matchup_by_race = {
        "Terran": "tvt",
        "Zerg": "tvz",
        "Protoss": "tvp",
        "Random": "tvr",
    }
    matchup = matchup_by_race.get(args.opponent_race, "tvx")
    return safe_id(f"{matchup}_{args.difficulty}_{args.map}").lower()


def resolve_config(args: argparse.Namespace) -> dict[str, Any]:
    if args.config is not None and args.config_id:
        raise ValueError("Use either --config or --config-id, not both.")

    if args.config is not None:
        if not args.config.exists():
            raise FileNotFoundError(f"Config file does not exist: {args.config}")
        return {
            "config": args.config,
            "config_id": None,
            "config_base": None,
            "initialized_from_base": False,
            "mode": "explicit",
        }

    config_id = safe_id(args.config_id or default_config_id(args)).lower()
    config_path = args.configs_dir / f"{config_id}.json"
    initialized = False
    if not config_path.exists():
        if not args.config_base.exists():
            raise FileNotFoundError(f"Base config file does not exist: {args.config_base}")
        config_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(args.config_base, config_path)
        initialized = True

    return {
        "config": config_path,
        "config_id": config_id,
        "config_base": args.config_base,
        "initialized_from_base": initialized,
        "mode": "derived",
    }


def resolve_output_scope(
    args: argparse.Namespace, config_resolution: dict[str, Any]
) -> dict[str, Any]:
    config_id = config_resolution["config_id"]
    if config_id is not None:
        experiment_root = args.log_root / config_id
        round_id = safe_id(args.round_id or args.experiment_id or default_round_id(experiment_root))
        round_dir = experiment_root / round_id
        return {
            "mode": "config_round",
            "config_id": config_id,
            "round_id": round_id,
            "experiment_root": experiment_root,
            "round_dir": round_dir,
            "worker_log_root": experiment_root,
            "worker_experiment_id": round_id,
        }

    experiment_id = safe_id(args.experiment_id or default_experiment_id())
    round_dir = args.log_root / experiment_id
    return {
        "mode": "flat_explicit_config",
        "config_id": None,
        "round_id": None,
        "experiment_root": args.log_root,
        "round_dir": round_dir,
        "worker_log_root": args.log_root,
        "worker_experiment_id": experiment_id,
    }


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def build_run_specs(
    args: argparse.Namespace,
    *,
    scope: dict[str, Any],
) -> list[RunSpec]:
    if args.runs < 1:
        raise ValueError("--runs must be >= 1")
    if args.parallel < 1:
        raise ValueError("--parallel must be >= 1")

    run_prefix = safe_id(args.run_prefix or default_run_prefix())
    specs: list[RunSpec] = []
    for index in range(1, args.runs + 1):
        if args.runs == 1 and args.run_id:
            run_id = safe_id(args.run_id)
        else:
            run_id = f"{run_prefix}_{index:03d}"
        run_dir = scope["round_dir"] / run_id
        process_log = run_dir / "process.log"
        command = [
            args.python,
            args.bot_entry.as_posix(),
            "--map",
            args.map,
            "--difficulty",
            args.difficulty,
            "--opponent-race",
            args.opponent_race,
            "--games",
            str(args.games),
            "--need-consecutive-wins",
            str(args.need_consecutive_wins),
            "--config",
            args.config.as_posix(),
            "--log-root",
            scope["worker_log_root"].as_posix(),
            "--experiment-id",
            scope["worker_experiment_id"],
            "--run-id",
            run_id,
        ]
        if scope["config_id"] is not None:
            command.extend(["--config-id", scope["config_id"]])
        if scope["round_id"] is not None:
            command.extend(["--round-id", scope["round_id"]])
        if args.realtime:
            command.append("--realtime")
        if args.stress_addons:
            command.append("--stress-addons")
        if args.stress_addon_count is not None:
            command.extend(["--stress-addon-count", str(args.stress_addon_count)])
        specs.append(
            RunSpec(
                index,
                scope["config_id"],
                scope["round_id"],
                scope["worker_experiment_id"],
                run_id,
                run_dir,
                command,
                process_log,
            )
        )
    return specs


def run_spec(spec: RunSpec, timeout_seconds: int | None) -> dict[str, Any]:
    spec.run_dir.mkdir(parents=True, exist_ok=True)
    started_at = datetime.now().isoformat(timespec="seconds")
    with spec.process_log.open("w", encoding="utf-8") as handle:
        process = subprocess.run(
            spec.command,
            cwd=PROJECT_ROOT,
            stdout=handle,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=timeout_seconds,
        )
    finished_at = datetime.now().isoformat(timespec="seconds")
    run_summary_path = spec.run_dir / "run_summary.json"
    run_summary = None
    if run_summary_path.exists():
        run_summary = json.loads(run_summary_path.read_text(encoding="utf-8"))
    return {
        **spec.to_dict(),
        "started_at": started_at,
        "finished_at": finished_at,
        "exit_code": process.returncode,
        "success": process.returncode == 0,
        "run_summary_path": run_summary_path.as_posix(),
        "run_summary": run_summary,
    }


def launch(args: argparse.Namespace) -> int:
    config_resolution = resolve_config(args)
    args.config = config_resolution["config"]
    scope = resolve_output_scope(args, config_resolution)
    scope["experiment_root"].mkdir(parents=True, exist_ok=True)
    scope["round_dir"].mkdir(parents=True, exist_ok=True)
    specs = build_run_specs(args, scope=scope)

    if scope["config_id"] is not None:
        write_json(
            scope["experiment_root"] / "experiment_metadata.json",
            {
                "config_id": scope["config_id"],
                "config_path": args.config.as_posix(),
                "config_base": (
                    config_resolution["config_base"].as_posix()
                    if config_resolution["config_base"] is not None
                    else None
                ),
                "config_mode": config_resolution["mode"],
                "updated_at": datetime.now().isoformat(timespec="seconds"),
                "results_root": scope["experiment_root"].as_posix(),
                "current_round_id": scope["round_id"],
                "audit_path": (scope["round_dir"] / "audit.json").as_posix(),
                "strategy_update_plan_path": (
                    scope["round_dir"] / "strategy_update_plan.json"
                ).as_posix(),
            },
        )

    launch_plan = {
        "config_id": scope["config_id"],
        "round_id": scope["round_id"],
        "experiment_id": scope["worker_experiment_id"],
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "project_root": PROJECT_ROOT.as_posix(),
        "experiment_root": scope["experiment_root"].as_posix(),
        "round_dir": scope["round_dir"].as_posix(),
        "output_mode": scope["mode"],
        "runs": args.runs,
        "parallel": args.parallel,
        "map": args.map,
        "difficulty": args.difficulty,
        "opponent_race": args.opponent_race,
        "games_per_run": args.games,
        "need_consecutive_wins": args.need_consecutive_wins,
        "config": args.config.as_posix(),
        "config_id": config_resolution["config_id"],
        "config_base": (
            config_resolution["config_base"].as_posix()
            if config_resolution["config_base"] is not None
            else None
        ),
        "config_mode": config_resolution["mode"],
        "config_initialized_from_base": config_resolution["initialized_from_base"],
        "log_root": args.log_root.as_posix(),
        "dry_run": args.dry_run,
        "audit_path": (scope["round_dir"] / "audit.json").as_posix(),
        "strategy_update_plan_path": (
            scope["round_dir"] / "strategy_update_plan.json"
        ).as_posix(),
        "run_specs": [spec.to_dict() for spec in specs],
    }
    write_json(scope["round_dir"] / "launch_plan.json", launch_plan)

    if args.dry_run:
        summary = {
            "config_id": scope["config_id"],
            "round_id": scope["round_id"],
            "experiment_id": scope["worker_experiment_id"],
            "success": True,
            "dry_run": True,
            "runs": [spec.to_dict() for spec in specs],
        }
        write_json(scope["round_dir"] / "round_summary.json", summary)
        write_json(scope["round_dir"] / "experiment_summary.json", summary)
        print("EXPERIMENT_SUMMARY " + json.dumps(summary), flush=True)
        return 0

    results: list[dict[str, Any]] = []
    max_workers = min(args.parallel, len(specs))
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_to_spec = {
            executor.submit(run_spec, spec, args.timeout_seconds): spec
            for spec in specs
        }
        for future in as_completed(future_to_spec):
            spec = future_to_spec[future]
            try:
                result = future.result()
            except subprocess.TimeoutExpired as exc:
                result = {
                    **spec.to_dict(),
                    "exit_code": None,
                    "success": False,
                    "error": f"timeout after {exc.timeout} seconds",
                }
            except Exception as exc:  # pragma: no cover - defensive launcher boundary
                result = {
                    **spec.to_dict(),
                    "exit_code": None,
                    "success": False,
                    "error": repr(exc),
                }
            results.append(result)
            print(
                "RUN_FINISHED "
                + json.dumps(
                    {
                        "config_id": scope["config_id"],
                        "round_id": scope["round_id"],
                        "experiment_id": scope["worker_experiment_id"],
                        "run_id": spec.run_id,
                        "success": result.get("success", False),
                        "exit_code": result.get("exit_code"),
                        "run_dir": spec.run_dir.as_posix(),
                    }
                ),
                flush=True,
            )

    results.sort(key=lambda item: int(item["index"]))
    success = all(bool(item.get("success")) for item in results)
    summary = {
        "config_id": scope["config_id"],
        "round_id": scope["round_id"],
        "experiment_id": scope["worker_experiment_id"],
        "success": success,
        "runs": results,
        "parallel": args.parallel,
    }
    write_json(scope["round_dir"] / "round_summary.json", summary)
    write_json(scope["round_dir"] / "experiment_summary.json", summary)
    print("EXPERIMENT_SUMMARY " + json.dumps(summary), flush=True)
    return 0 if success else 1


def main() -> None:
    raise SystemExit(launch(parse_args()))


if __name__ == "__main__":
    main()
