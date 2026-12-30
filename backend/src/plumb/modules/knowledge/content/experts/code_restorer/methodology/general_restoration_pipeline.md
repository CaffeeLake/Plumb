---
title: "通用递归还原流水线"
doc_class: "methodology"
owner: "code_restorer"
must_read: false
source: {kind: "manual+retro", ref: "general recursive multi-core restoration pipeline (restoration-coverage/v3)", at: "2026-12-21"}
annex: []
constraints:
  applies_to:
    - {kind: "expert_class", match: "eq:E"}
    - {kind: "stage", match: "eq:S4"}
    - {kind: "stage", match: "eq:S10"}
  not_applies:
    - {kind: "expert_class", match: "eq:A"}
  prerequisites:
    - "ExtractedTree 只读可读，实验机可运行并发还原脚本"
  stop_conditions:
    - "工具缺失或嵌套载体超限 -> 记录 unresolved 与 open_items，不虚报 0 缺口"
  neighbor_boundary: "code_restorer=流水线执行与源码树交付 | kernel=按 restoration-coverage/v3 校验"
evidence_required: ["source_root_abs", "carrier_closure"]
validity: {as_of: "2026-12-21", review_by: "2027-06-21"}
---

## 正文

1. **五段并发流水线**：`inventory`（递归展开全 `ExtractedTree` 至不动点并按魔数分类）→ `select`（SHA-256 全局去重 + 排除 `standard_runtime_out_of_scope` + P1→P2→P3 分级）→ `restore`（多核并发反编译/解包/符号提取）→ `coverage`（按 `restoration-coverage/v3` 计算真分母闭合计数，**不为普通成功单元生成一行**大表）→ `handoff`（仅暂存 `location.json`）。
2. **脚本、按需取工具与保真阶梯**：`docs/scripts/parallel_restore.py` 是多核递归拆包与去重并发的参考基线；遇到新版本字节码、特殊嵌套格式或原生栈缺少适配工具时，专家应优先探测实验机与目标运行态可用解析器，并**允许从官方源按需下载成熟开源还原工具至 `$PLUMB_SESSION_WORK/tools/`**，基于参考脚本在 `$PLUMB_SESSION_WORK/` 自编增强脚本完成 Tier-1 源码还原；仅当联网受限或尚无成熟工具支持导致 P1 主栈坍塌时，降级落盘 `src/_ir/` 确定性结构化 IR（`# DETERMINISTIC_IR_NOT_SOURCE_TEXT`，严禁计入 `restored` 计数，亦禁 LLM 臆造伪源码）。
