---
name: manual-loop
description: Drive the loop by hand instead of via the scheduler, holding the scheduler lock. Use when the user says "主动执行" or asks to run loop_engine next step by step.
---

# Manual Loop Execution

When driving the loop manually (user says "主动执行" or asks to run next/commit step by step):

1. ALWAYS run `loop_engine manual-begin <path>` BEFORE the first `loop_engine next`
   - This acquires the same lock the scheduler uses, preventing concurrent access
   - If manual-begin fails (lock held), tell the user and do NOT proceed

2. SCORE 固定两次独立采样：第一次 `commit` 返回 `next_action=SCORE` /
   `result=sample_staged` 时，重新 `next` → 新 session 评分 → `commit`；
   第二次合并两次结果后才推进状态。不要把第一次暂存当作步骤完成。

3. After the loop finishes (machine reports IDLE/SYNCED) or user stops it:
   - Run `loop_engine manual-end <path>` IMMEDIATELY
   - Never leave without manual-end: it writes the run record and releases the lock