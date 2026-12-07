# Local skill trigger evals

These cases check **whether a skill is selected**, not whether it completes the task well. Run from the repository root with Python 3.8+ (no Python packages required).

## Check the cases offline

```sh
python3 evals/run_trigger_eval.py --dry-run
python3 evals/run_trigger_eval.py --dry-run --cases evals/cases/skill_creator_tdd_trigger.json
```

This validates the case files and tests the scoring on simulated outcomes. It does not look up a key or call a model. Use only the offline checks in CI.

## Run on your own machine

Use a recent Claude Code CLI on `PATH` and local authentication. Run each skill separately. The temporary project isolates it from the source checkout; the CLI still loads user settings so an `apiKeyHelper` can authenticate. User-level skills can therefore affect routing. For a single-skill baseline, use a clean Claude Code profile configured with your approved authentication.

If your profile already has a same-named directory under `~/.claude/skills/` (or `$CLAUDE_CONFIG_DIR/skills/` when set in the environment), the runner stops before starting the CLI. Move the personal skill aside so the temporary copy can be tested, then restore it after the eval. Other personal or managed customizations can still affect routing.

```sh
python3 evals/run_trigger_eval.py --backend cli --runs 3 --out /tmp/blindspot-trigger.json

python3 evals/run_trigger_eval.py --backend cli --runs 3 \
  --cases evals/cases/skill_creator_tdd_trigger.json \
  --skill-dir /path/to/local/skill-creator-tdd \
  --out /tmp/skill-creator-tdd-trigger.json
```

The `skill-creator-tdd` prompts are original scenarios for a test-first skill-authoring workflow. Its implementation is not bundled; provide your own local checkout with `SKILL.md`. The default blindspot suite uses this repository's `skills/blindspot/`. The CLI backend stages only the selected skill in a temporary project's `.claude/skills/` directory, starts a fresh non-persistent Claude Code session for each trial, and counts only an assistant `Skill` tool call whose `input.skill` equals the target name. A text mention is not a trigger.

If you don't have the CLI, or want to compare descriptions, use the **API description proxy**. Set `ANTHROPIC_API_KEY` in your local environment using your usual secret manager before running:

```sh
python3 evals/run_trigger_eval.py --backend api --model claude-sonnet-4-6 --runs 3
```

The same `--cases` and `--skill-dir` options work in API mode. It sends the synthetic query and the skill name and front matter description to Anthropic's Messages API as one optional `Skill` tool. It does **not** load or execute the skill body and doesn't measure Claude Code routing. Use a plain, quoted or block description in `SKILL.md` front matter. Don't compare API scores and CLI scores as if they measured the same thing.

If `--backend` is omitted, the CLI is used when installed, otherwise the description proxy is used. `--runs` defaults to 1; `--timeout` defaults to 120 seconds (process timeout for CLI, HTTP timeout for API). `--model` overrides the CLI's configured default or the API default (`claude-sonnet-4-6`). JSON is printed to stdout; `--out` also saves it to the specified file.

The online modes make model requests from your machine. Only use prompts and skills you're allowed to send to the model provider. Keep credentials on your machine: never paste a key into a prompt, a PR, an issue or CI. The runner does not record raw model output, process diagnostics or credentials.

## Expected outcomes and scoring

Each file has a target `skill` and two groups (`should_trigger` and `should_not_trigger`). Every case has a unique `id`, a `query`, a boolean `expected` and a `rationale`.

- Each trial is `trigger`, `no_trigger`, or `error`. Authentication errors, timeouts, and malformed or failed responses are errors, not misses.
- Trigger rate is triggers divided by non-error trials for a case. A should-trigger case passes above 50%; a should-not-trigger case passes below 50%. Ties fail. A case with no non-error trials has no rate and is marked `error`.
- Precision = TP / (TP + FP), recall = TP / (TP + FN), and accuracy = (TP + TN) / (TP + FP + TN + FN). These pool non-error trials across cases; undefined rates are JSON `null`. Error counts are shown separately by case and in the summary.
- Exit status: `0` all cases pass (or the offline check succeeds); `1` a case fails; `2` any trial errors or the runner cannot start or complete. Scores for non-error trials are still printed when trial errors occur.

After running locally, post the backend, model, repetitions, summary and any failed case IDs or errors to the repository issue. Review the results before posting; don't include credentials or private skill content.

## 中文速览

上面的 `--dry-run` 命令完全离线，只验证用例和评分。正式评估请在本机运行：blindspot 可直接用仓库内的 Skill；测试 `skill-creator-tdd` 时用 `--skill-dir` 指向你自己的本地副本。CLI 结果看是否真的调用了目标 Skill；API 只测名称和描述能否被选中，不代表 Claude Code 的实际触发。认证错误及超时不当作漏触发。跑完可以把后端、模型、汇总和未通过的用例编号贴到仓库 Issue，不要贴 key 或私有 Skill 内容。
