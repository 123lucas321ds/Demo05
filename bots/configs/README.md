# State Machine Configs

This directory separates the shared strategy baseline from experiment-specific
strategy evolution.

- `base.json`: shared baseline condition tree. Treat it as read-mostly.
- `{config_id}.json`: derived config for one experiment family, such as
  `tvt_veryeasy_simple64.json` or `tvz_medium_simple64.json`.

The same `config_id` owns its result branch under
`results/experiments/{config_id}/`, where each workflow loop writes one
`round_XXX/` directory.

Launcher behavior:

1. `python main.py --config-id tvt_veryeasy_simple64 ...`
2. If `bots/configs/tvt_veryeasy_simple64.json` does not exist, it is copied
   from `bots/configs/base.json`.
3. Tree Architect, Code Auditor, Run Analyst, and Tree Curator should operate on
   the current derived config path recorded in `launch_plan.json`, not on a
   hard-coded global config.
4. Improvements should be merged back into `base.json` only after Tree Curator
   proposes the merge and it is confirmed by human review or cross-config
   validation.

Use `--config path/to/file.json` only for explicit one-off tests.

When `--config` and `--config-id` are both omitted, `main.py` derives a config id
from matchup, difficulty, and map:

```text
python main.py --opponent-race Zerg --difficulty Medium --map Simple64
```

resolves to:

```text
bots/configs/tvz_medium_simple64.json
```
