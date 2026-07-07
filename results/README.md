# Results Directory

This directory stores SC2 experiment outputs.

## Structure

```text
results/
  experiments/
    {config_id}/
      experiment_metadata.json
      round_001/
        launch_plan.json
        round_summary.json
        experiment_summary.json
        audit.json
        strategy_update_plan.json
        {run_id}/
          run_metadata.json
          run_summary.json
          match_results.json
          game_001/
            config_snapshot.json
            events.jsonl
            summary.json
          game_002/
            ...
      round_002/
        ...
```

## Levels

- `config_id`: a long-running strategy branch, such as `tvt_veryeasy_simple64` or `tvz_medium_simple64`. It owns one derived config under `bots/configs/{config_id}.json`.
- `round_id`: one four-agent workflow loop under a config branch. Each round usually runs `main.py --runs N --parallel M` once for validation.
- `run_id`: one execution batch inside a round. Parallel batches use different run ids.
- `game_XXX`: one SC2 game inside a run.

## Files

- `experiment_metadata.json`: config branch metadata and paths for the latest round.
- `launch_plan.json`: parameters and commands produced by `main.py` before launching one round.
- `round_summary.json`: aggregate result across all parallel or serial runs in this round.
- `experiment_summary.json`: compatibility alias for `round_summary.json`.
- `audit.json`: Run Analyst output for this round.
- `strategy_update_plan.json`: Tree Curator output for the next round.
- `run_metadata.json`: run parameters, config path, map, difficulty, pid, and base config.
- `run_summary.json`: batch result summary and paths to each game log folder.
- `match_results.json`: legacy-compatible per-game result list for this run.
- `config_snapshot.json`: exact config used for this game.
- `events.jsonl`: structured L0/L1/L2/L3 log events for this game.
- `summary.json`: final Run Analyst entry-point summary for this game.

Run Analyst should start from `{config_id}/{round_id}/round_summary.json` for multi-run validation. For one run, inspect `run_summary.json`, then each `game_XXX/summary.json`, and only read `events.jsonl` when deeper diagnosis is needed.

## Launcher

The research-style launcher is `main.py`.

Example:

```bash
python main.py --config-id tvz_medium_simple64 --round-id round_001 --runs 5 --parallel 5 --games 1 --difficulty Medium --opponent-race Zerg
```

Use `--dry-run` to create the launch plan without starting SC2.
