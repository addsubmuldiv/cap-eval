# FSDPTraining: historical real evaluation

This is a reference from the actual Ascend A2 runs, not a runnable V2 NPU suite. The original [FSDPTraining evaluation sources](https://github.com/addsubmuldiv/cap-eval/tree/fb16c014bed01a3d8b8370b9d492563218910309/benchmarks/fsdp-onboarding) are preserved by commit, including prompt, fixed recipes, candidate launcher, independent verifier and preparation scripts. The historical launcher imports the old engine modules; porting it to V2 and rerunning NPU validation are required before claiming a runnable V2 example.

## Design to reuse

- 8 tasks: MiniCPM5, LFM3, MiniCPM-V and LFM MoE, each full and LoRA.
- 3 candidates: raw Codex, FSDPTraining integration Skill and MindSpeed-Agent Workflow.
- Fixed source versions, weights, training data, held-out examples and recipes. Candidate delivery is followed by independent native short-training replay on a clean workspace. Internal workflow reviews are not final verdicts.
- V2 equivalent components: `tasks/<id>/prompt.md`, `workspace/`, one `candidates` list (kind: skill, workflow, agent), a deterministic verifier emitting `CAP_EVAL_VERDICT_FILE`, and per-task budgets in `tasks.entries.<id>` or `task.yaml`. Consult [configuration](../../docs/configuration.md), [runtime](../../docs/runtime-and-scheduling.md) and [verification](../../docs/verification.md). Keep private acceptance data separate from candidate inputs.

## Recorded result (2026-12-03)

MiniCPM5-2B-Base full-parameter task, two A2 cards; independent replay of the three previously submitted patches after fixing the verification environment:

| Candidate | Completed steps per rank | Held-out loss before → after | Verdict |
| --- | --- | --- | --- |
| Skill | 20 / 20 | 2.6165 → 2.4779 | pass |
| Raw Agent | 20 / 20 | 2.6165 → 2.4779 | pass |
| Workflow 1.23 | 20 / 20 | 2.6165 → 2.4779 | pass |

Source: historical local archive `runs/fsdp-onboarding-a2/v2-framework-20261203/framework-report.md`. This excerpt is a single-task replay, not a new V2 template run or a comparison of overall token efficiency. The archive and hardware assets are not distributed here.
