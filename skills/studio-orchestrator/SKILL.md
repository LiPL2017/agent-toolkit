---
name: studio-orchestrator
description: Use when orchestrating a multi-stage AI production workflow (such as commercial films, campaigns, or structured briefs) through studio_cli.py — handling zero-jargon intake, pending-intake braking, scoped specialist handoffs, round budget authorization, auto-critic retries, passive Web Gate reviews, and precision single-unit rework across any host Agent (Antigravity, Codex, Claude Code, or Gemini CLI).
---

# Studio Orchestrator (Universal Host-Agent Protocol)

## Overview

Drive any domain pack through the zero-dependency micro-kernel CLI (`scripts/studio_cli.py`) and local passive Web preview panel (`viewer/`). The user speaks plain language; the host Agent owns all CLI calls, contract invariants, budget checks, and scoped specialist handoffs.

**Core invariants:**
- `unit.status` in `project.json` is the single source of truth (SSOT). Never write a redundant `locked` boolean.
- `project.json` and `assets_bible.json` are mutated **only** through `studio_cli.py` (`init`, `commit`, `mark-stale`, `sync`, `critic`, `apply-review`).
- All runtime execution runs through immutable batch snapshots under `work/runs/<run_id>/manifest.json`.
- Passive Web panel (`studio_cli.py serve`) displays state and writes only controlled `refs/`, `work/intake.json`, and `reviews/<rev_id>.json` + `review.json`. It never executes CLI or adapters.

Resolve `<skill-dir>` as the directory containing this `SKILL.md`. On Windows and POSIX, pass UTF-8 paths and quote paths with spaces.

## 1. Zero-Jargon Dual-Entry Intake

Start from the user's plain-language goal — never ask them to memorize CLI flags, JSON schemas, or stage IDs:

1. **Initialize the project:** Choose a lowercase ASCII slug (`^[a-z0-9][a-z0-9_-]*$`) and domain ID (e.g. `film-commercial`), then run:
   ```bash
   python <skill-dir>/scripts/studio_cli.py init \
     --name <slug> \
     --domain <domain_id> \
     --brief "<user's plain-language goal>"
   ```
   Omitting `--project-dir` places the project at `$STUDIO_PROJECTS_DIR/<slug>` when set, or `<cwd>/projects/<slug>` by default. Pass `--project-dir <path>` only when the user explicitly requests a custom folder.
2. **Start the local passive Web panel:** Check existing state first, then start `serve` in the background (or detached daemon) with default 60-minute idle timeout:
   ```bash
   python <skill-dir>/scripts/studio_cli.py serve --project-dir <project-dir> --status
   python <skill-dir>/scripts/studio_cli.py serve --project-dir <project-dir> --idle-timeout 3600
   ```
   Read the active port from `--status` (or `work/server.json`) and give the user `http://127.0.0.1:<port>/` — the HTML embeds the per-project token automatically, so **do not print raw tokens or secrets in chat**.
3. **Guide dual-entry uploads:** Invite the user to drag-and-drop reference images/documents with short plain-language notes in the browser (writing `refs/` + `work/intake.json`), **or** attach files directly in chat (copy into `refs/` and register via a Scoped Change Proposal).

Use `serve --stop` when shutting down an unused panel.

## 2. Pending-Intake Brake (Mandatory Before Gates & Execution)

Before entering **any** Gate review or running `compile` / `run` (including auto-critic retries):

1. Check `<project-dir>/work/intake.json`.
2. If it exists and has non-empty `items`, **stop advancing immediately** (do not kill already running paid cloud tasks, but do not launch the next batch or ask the user to approve an outdated view).
3. Atomically hand off the pending queue:
   ```bash
   python <skill-dir>/scripts/studio_cli.py handoff-intake --project-dir <project-dir>
   ```
   This moves `work/intake.json` atomically to `work/intake_snapshots/intake_XXXX.json` so concurrent browser uploads land safely in a fresh `work/intake.json` without data loss.
4. Decode the snapshot items (via the relevant specialist role), commit updates with `studio_cli.py commit`, evaluate whether any existing units turned `stale`, and **re-check** `work/intake.json` before resuming.

The CLI also enforces this brake directly and rejects `compile` / `run` while `work/intake.json` is non-empty.

### 参考图定风格

风格参考从对话或面板进入时，先调用 visual-art-analyst 查看原图，再交领域美术岗位决定取舍。编排器提交方案后，向制作岗位传递对应方案和原图。仅绑定实际使用的单元。没有视觉输入时跳过。原有素材登记和审批保持不变。

## 3. Multi-Role Specialist Execution & Scoped Change Proposals

影视与游戏美术方案先用 [制作规划](../production-planning/SKILL.md) 比较方向、可用技术与代表性小样。将选择写入既有方案卡。批量制作先在当前阶段用下节 --units 验证代表单元，避免一次编译全量。并行专家只读同一快照，汇总冲突后按最新版本逐项提交，过期提案先复核再提交。

Keep the orchestrator context clean when executing domain specialist Skills (e.g., art direction, planning, cinematography):

- **Preferred (host supports subagents):** Spawn an isolated subagent per specialist Skill, passing only the intake snapshot or target unit slice and the current `project_revision`.
- **Fallback (host lacks subagents):** Switch roles sequentially — read one specialist Skill at a time, finish its Scoped Change Proposal JSON, commit it, and move to the next role.

Both modes strictly hand off through **Scoped Change Proposals** committed via CLI:

```bash
python <skill-dir>/scripts/studio_cli.py commit \
  --project-dir <project-dir> \
  --proposal-file <proposal.json>
```

Proposal contract:
```json
{
  "scope": "bible",
  "target_id": "subjects.hero_watch",
  "base_project_revision": 2,
  "changes": {
    "material": "brushed titanium",
    "color": "matte silver"
  }
}
```
- Allowed `scope` values: `unit`, `group`, `bible`, `project`.
- Always pass the current integer `base_project_revision`; on conflict, reload and reconcile instead of forcing.
- Forbidden writes: `unit.id`, `unit.locked`, `bible.audit_hash`, or arbitrary fields outside allowed `project` containers.
- If out-of-band edits were made to `assets_bible.json` or `refs/` files, run `studio_cli.py mark-stale --project-dir <project-dir>` so fingerprints and `stale` flags stay exact.

## 4. Round Budget Authorization & Run Lifecycle
影视多机位和风格迁移按[场景定帧流程](references/scene-frames.md)分批编译。先锁定 GPT 原帧，再按图像顺序交给 Google。衍生镜头须另外提交 scene_checks。


Follow the strict immutable batch lifecycle for every production or rework pass:

1. **Compile snapshot:**
   ```bash
   python <skill-dir>/scripts/studio_cli.py compile \
     --project-dir <project-dir> \
     [--stage <stage_id>] \
     [--units shot_01,shot_02] \
     [--inherit-auth <auth_id>]
   ```
   Units still held by an active or unsynced run cannot be recompiled; run `sync` or `cancel-run` first.
2. **Dry-run preview (zero side effects):**
   ```bash
   python <skill-dir>/scripts/studio_cli.py run \
     --project-dir <project-dir> \
     --run-id <run_id> \
     --dry-run
   ```
3. **Plain-language budget confirmation & authorization (paid backends):**
   Present one concise summary to the user: unit count, backend/adapter & model, worst-case dispatch count including retries (`units × (1 + max_auto_retries)`), and estimated cost cap. Skip this prompt only for free local adapters (`is_paid: false`).
   Once the user explicitly approves, freeze the round quota:
   ```bash
   python <skill-dir>/scripts/studio_cli.py authorize \
     --project-dir <project-dir> \
     --run-id <run_id> \
     --max-dispatches <N> \
     --note "<user approval summary>"
   ```
4. **Execute the batch:**
   ```bash
   python <skill-dir>/scripts/studio_cli.py run \
     --project-dir <project-dir> \
     --run-id <run_id>
   ```
   - For `host_native` execution mode, `run` transitions the batch to `awaiting_host`. Invoke the host Agent's native media/text tool, then register each real non-empty output file:
     ```bash
     python <skill-dir>/scripts/studio_cli.py register-output \
       --project-dir <project-dir> \
       --run-id <run_id> \
       --unit-id <unit_id> \
       --artifact-id primary \
       --file <output_path> \
       [--seed <int>] [--model <model_id>] [--provider host]
     ```
     Omit `--seed` or `--model` when the tool does not report them (`null` is valid — **never fabricate values**).
   - If a paid or `host_native` execution fails mid-flight or enters `unknown`, **STOP and escalate to the user** — do **not** blindly re-issue the request and do **not** refund quota.
   - To discard an unexecuted `prepared` batch and release unit locks, run `cancel-run --project-dir <project-dir> --run-id <run_id>`.
5. **Sync outputs idempotently:**
   ```bash
   python <skill-dir>/scripts/studio_cli.py sync \
     --project-dir <project-dir> \
     --run-id <run_id>
   ```
   - Sync promotes valid raw outputs to `outputs/<unit_id>/vNNN/` with standardized `meta.json`.
   - Re-running `sync` on the same `run_id` is idempotent (no duplicate version bump).
   - Failed items never adopt older versions; late outdated runs (`base_revision != current_revision`) archive under `archived_<run_id>` without overwriting newer output.
   - If upstream dependencies drifted while the run was in flight, `sync` records real `dependency_hash_used` and moves the unit `generated -> stale` (`pre_stale_status: "generated"`).
   - On stages where `critic.enabled` is `false`, `sync` auto-advances clean units to `awaiting_human`.

## 5. Auto-Critic Loop

For stages with `critic.enabled: true`:

审核前从同一次 project.json 读取单元 id、lineage.last_run_id、current_revision，分别保存为报告的 unit_id、run_id、artifact_revision。即便转人工也须携带三项。版本冲突时丢弃旧结论并重看新产物，禁止只换编号。重新生成会清除上版报告。

图片和视频按[媒体复核](../media-quality-review/SKILL.md)实际检查。阶段 critic.require_evidence 为真时，按项目该阶段 critic.rules 逐项提交 checks。检查能力不足时直接按下方 --critic-disabled 转人工，不写通过结论。视频和成片默认零自动重试。

对绑定 visual_profile_ 节的单元，调用 visual-art-analyst 的视觉复核流程，传入原图、选定规则和产物，将 visual_checks 合并进下述报告。无看图能力时按人工审核路径处理。

1. Evaluate each synced `generated` unit against universal rules (artifact-free, integrity) and domain-specific rules declared in `domain.json` (e.g., `commercial_product_fidelity`, `commercial_no_rendered_small_text`, `commercial_overlay_safe_space`).
2. Write a structured Critic report JSON (`passed`, `retryable`, `score`, `summary_plain`, `issues`) and submit it:
   ```bash
   python <skill-dir>/scripts/studio_cli.py critic \
     --project-dir <project-dir> \
     --unit-id <unit_id> \
     --report-file <critic_report.json>
   ```
   (Pass `--critic-disabled` alongside `--report-file` only when explicitly skipping Critic so the unit goes directly to `awaiting_human`.)
3. **Branch on resulting unit status:**
   - `critic_passed`: ready for human Gate review.
   - `critic_retry` (`retryable=true` and `auto_retry_count < max_auto_retries`, default `max_auto_retries = 2`): verify the Pending-Intake Brake is clear, adjust prompt/seed via `commit`, then re-run **only that unit** while inheriting the round's authorization:
     ```bash
     python <skill-dir>/scripts/studio_cli.py compile \
       --project-dir <project-dir> \
       --units <unit_id> \
       --inherit-auth <auth_id>
     ```
     Followed by `run` -> `sync` -> `critic`. Each manual round allows at most `1 initial + 2 auto retries = 3` attempts per unit.
   - `needs_human` (`retryable=false`, retries exhausted, quota exhausted): stop retrying immediately and surface the unit clearly on the Web panel for human review.

If a `critic_retry` unit turns `stale` due to upstream changes, stop auto-retrying and ask the user whether to rework or keep.

## 6. Passive Web Gate Review & Precision Rework

1. Verify the Pending-Intake Brake is clear, then notify the user in plain language to refresh `http://127.0.0.1:<port>/` and review the current Gate:
   - Gate 1 (`plan_approval`): approve plan cards (`approve_plan` moves `plan_draft` -> `pending`).
   - Gate 2+ (`artifact_lock` / `delivery_accept`): inspect previews and choose **Lock** (`lock`), **Rework** (`rework` with plain tags/notes), or **Keep Old Version** (`accept_stale`) for yellow `stale` items.
2. When the user submits in the Web panel, the panel archives an immutable `reviews/rev_XXXX.json` and displays a canonical wake-up instruction:
   `已提交 <gate_id> 审核，请读取审批记录 rev_XXXX 并继续处理`
3. Treat `reviews/rev_XXXX.json` as the sole authoritative review record (if the user adds extra requests in chat, convert those into a **new** Scoped Change Proposal — never overwrite historical review archives). Apply it via:
   ```bash
   python <skill-dir>/scripts/studio_cli.py apply-review \
     --project-dir <project-dir> \
     --review-file <project-dir>/reviews/rev_XXXX.json
   ```
   `apply-review` checks idempotency (`review_id` in `applied_review_ids`) **before** `base_project_revision`, so safely replaying the same instruction never double-applies.
4. **Handle outcomes precisely:**
   - **Single-unit rework:** When only 1 unit enters `rework` (even after a stage was previously `approved`), the stage reopens automatically and downstream dependents turn `stale` without auto-running. Compile and re-run **only** the `rework` unit(s) via `--units`.
   - **Explicit `stale` confirmation:** Never auto-rerun or silently clear `stale` units. Explain in plain language what upstream asset changed and let the user choose:
     - `rework`: regenerate using the updated dependency.
     - `accept_stale`: restore `pre_stale_status` and record `exempted_dependency_hash` while preserving authentic historical `dependency_hash_used`.
5. **Final health check:** Before closing a stage or reporting completion, run:
   ```bash
   python <skill-dir>/scripts/studio_cli.py validate --project-dir <project-dir>
   ```
   Confirm `{"valid": true, "errors": []}` before announcing done.

## CLI Quick Reference

| Subcommand | Purpose |
| :--- | :--- |
| `init` | Create project directories, `assets_bible.json`, and `project.json` |
| `validate` | Verify dual contracts, SSOT status, domain pack, and path boundaries |
| `handoff-intake` | Atomically move pending `work/intake.json` to `work/intake_snapshots/` |
| `commit` | Apply a Scoped Change Proposal under project lock and trigger `mark-stale` |
| `mark-stale` | Reconcile bible drift and run precision `dependency_hash` staleness |
| `compile` | Build immutable `work/runs/<run_id>/manifest.json` snapshot |
| `authorize` | Issue and freeze round-level `authorization_id` dispatch quota |
| `run` | Execute a `prepared` batch (supports `--dry-run`) |
| `cancel-run` | Cancel a `prepared` batch and release unit exclusivity locks |
| `register-output` | Attach verified `host_native` output files with optional real `seed`/`model` |
| `sync` | Idempotently publish raw outputs to `outputs/<unit>/vNNN/` + `meta.json` |
| `critic` | Record Critic report and advance `generated` unit status |
| `apply-review` | Idempotently apply `reviews/rev_XXXX.json` and reconcile stages |
| `serve` | Run, inspect (`--status`), or stop (`--stop`) the local passive Web panel |

All subcommands return structured UTF-8 JSON on stdout (errors as JSON on stderr with non-zero exit code).

## Red Flags — STOP and Fix

- Editing `project.json`, `assets_bible.json`, or `work/runs/*/manifest.json` directly instead of calling `studio_cli.py`.
- Skipping the **Pending-Intake Brake** before Gate review, `compile`, `run`, or auto-retries.
- Running a paid backend without showing the plain-language summary and calling `authorize`.
- Blindly re-issuing a paid or `host_native` request whose status is `unknown`.
- Fabricating `seed`, `model`, or lineage hashes instead of passing `null` when unavailable.
- Overwriting or deleting historical `reviews/rev_XXXX.json` snapshots or writing a redundant `unit.locked` field.
- Printing API keys, tokens (`X-Studio-Token`, `HF_TOKEN`), or credentials in manifests, logs, chat, or Web state.
- Re-running downstream `stale` units or `locked` units without explicit human confirmation.
