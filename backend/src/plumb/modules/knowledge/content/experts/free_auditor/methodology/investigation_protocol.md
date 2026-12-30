---
title: "通用自由深度审计规程与轻量候选交付规范"
doc_class: "methodology"
owner: "free_auditor"
must_read: true
source: {kind: "manual", ref: "Sprint 2 free_auditor lightweight deep-audit protocol", at: "2026-12-02"}
constraints:
  applies_to:
    - {kind: "expert_class", match: "eq:E"}
    - {kind: "stage", match: "eq:S10"}
    - {kind: "stage", match: "eq:S11"}
  not_applies:
    - {kind: "expert_class", match: "eq:B"}
  prerequisites:
    - "extracted_tree 已挂载可读（优先物化只读目录 extracted_root_abs），且确认本轮增量整理或状态缝合范围"
  stop_conditions:
    - "目标增量边界、跨类组合假设与新发现子应用入口均已完成源码追踪并输出候选点、排除依据或精准 handoff_exposure"
    - "核心源码/运行态物理不可得 -> blocked"
  neighbor_boundary: "extractor/code_restorer/api_extractor=首轮全量基线 | vuln_*=垂直专项审计 | free_auditor=阶段5-6增量边界整理与跨类状态缝合中枢（承接退休单例后的局部增量还原/入口梳理） | cred_config_hunter/auth_auditor=凭据与认证绕过专项 | dynamic_prober=流式实弹验证 | chain_analyst=多跳成链"
---

## 概述

定义 `free_auditor` 作为**增量边界整理与跨类状态缝合中枢**的标准作业流：既做跨模块/跨漏洞族的状态迁移缝合，也承接上游单例测绘专家退休后的局部增量还原与入口梳理，交付轻量 `points/<point_id>/point.json` 与带坐标的 `handoff_exposure`。

## 下一跳

- [跨族狩猎技法矩阵](../techniques/applicability_matrix.md)
- [自由审计常见误判](../pitfalls/known_misjudgments.md)

## 正文

### 1. 四步增量边界整理与状态缝合工作流

1. **锚定增量上下文与已有原语**：
   - 读 `inputs/runtime_env/`、`inputs/extracted_tree/extraction_location.json`（`extracted_root_abs`）、`inputs/restored_source/`（`source_root_abs` 与 `src/_ir/`）、`inputs/route_registry/interface_location.json` 及 `inputs/credentials/`；
   - 明确本单的增量目标（跨类缝合首批中间原语 / 新解锁信任域 / 动态暴露的新子应用或内部服务），避开已完成 `vuln_*` 常规入口。
2. **双模式有界批探（限 1–2 次批处理）**：
   - **模式 A（跨类状态缝合）**：围绕共享载体（文件/DB/Session/配置键/消息队列）扫描“低危原语或已获凭据 + 正常业务功能（导入导出、配置重载、模板/报表、调度、插件）”的 `Requires → Provides → StateCarrier` 跨族耦合路径；
   - **模式 B（单例退休后局部增量整理）**：当 `code_restorer`/`api_extractor`/`surface_mapper` 已退休而目标暴露新伴生子应用、未展开嵌套归档或内部控制面时，在 `$PLUMB_SESSION_WORK/` 就地执行局部只读拆壳/反编译/确定性 IR 与入口提取（禁改原始只读树、禁重压全量归档），梳理其独立路由与鉴权边界。
3. **跨文件源码精读与污点闭合**：
   - 追清入口→参数解析→状态写入/读取→下游危险消费者的完整链路，核实认证边界与生产稳态存活条件。
4. **轻量拆点交付与向未退休专家双向接力**：
   - 每个独立高危点落盘 `points/<point_id>/point.json`（推荐附 `request.burp` 与含 `Requires → Provides → StateCarrier` 语义的 `trigger.md`）；
   - 在 `analysis_report.md` 沉淀增量边界地图与多跳组合假设；发现专属垂直深挖面或新凭据载体时，在 `Delivery.open_items` 前 2 条置顶（≤140 字）写带**精确坐标**（`file:line` / `/path` / `A->B`）的 `handoff_exposure[<expert_id>]`，**仅指向未退休专家**（`cred_config_hunter`/`auth_auditor`/目标 `vuln_*`，不回抛已退休单例专家）。

### 2. `point.json` 必填契约

无需生成 `coverage_matrix.csv` 或 `coverage_reconciliation.json`。每个 `points/<point_id>/point.json` 必须包含：

- `point_id`：与目录名完全一致的非空字符串；
- `entry_point` 或 `location`：真实外部/内部入口（如 `"POST /api/v1/diag/run"`）或精确源码行号；
- `vuln_class` 或 `expert_class_state`：漏洞类别（如 `"code_exec"`、`"route_bypass"`、`"deserialization"`、`"file_write"`、`"sqli"`）；
- `evidence_refs`：非空字符串列表，绑定当前会话真实观测 ID；
- 推荐补充 `auth_precondition`、`sink`、`controlled_inputs` 与动态判定 marker 建议，供 `dynamic_prober` 与 `chain_analyst` 直接消费。
