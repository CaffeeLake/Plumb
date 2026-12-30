---
title: "vuln_* 逐点审计契约（每个点一套完整档案）"
owner: "common"
doc_class: "rule"
must_read: false
source: {kind: "manual", ref: "运营者裁定：按漏洞点拆分六件套、{session_id} 隔离、真实消费基线并交付 sink→source reverse_trace 与覆盖差集", at: "2026-11-10"}
evidence_required: ["dl:", "ev:", "ar:"]
validity: {as_of: "2026-11-10", review_by: "2027-04-28"}
constraints:
  applies_to:
    - {kind: "expert_id", match: "prefix:vuln_"}
  not_applies: []
  enforcement:
    - "kernel_gate:out-{session_id}/points 按点拆分，多接口合并即 fail"
    - "kernel_gate:每点六件齐备，缺件即 partial/fail"
    - "forbidden:self_replay_request"
---

## 概述

适用：全部 `vuln_*` 静态专家。每个候选点独立交付六件套并登记 `blocking_controls`，不发请求、不宣称 `confirmed`。权威基线来自宿主绑定 `materials/index.json`（accepted `interface_inventory` 为必需接口身份源，`attack_surface` 为可选语义补充）：`interface_identity` 专家按基线身份分母追踪；`semantic_unit`/`method_family` 专家以冻结目录为主体，可先对全量还原源码、`src/_ir/` 确定性 IR 子树及非接口/延迟触发面做 sink-first 批量清点，再反向追溯至真实入口并锚定 accepted `interface_inventory` provenance（与 `vuln_static_audit_gate.md` 一致）。所有点须交付穿透框架中介的 sink→source `reverse_trace`；访问控制与 loopback/same-host/Unix socket/无网关映射仅记为前置条件，不作否证或分母排除依据。

## 下一跳

- [../contract/delivery_schema_usage.md](../contract/delivery_schema_usage.md) —— Delivery 与 findings 字段归属
- [../contract/vuln_static_audit_gate.md](../contract/vuln_static_audit_gate.md) —— `vuln-static-audit/v1` 跨制品机器合同
- [../contract/product_final_output.md](../contract/product_final_output.md) —— `out-{session_id}/` 可写路径与结项纪律
- `dynamic_prober` / `review_attack_validator` —— 动态验证与盲重放；`poc_author` —— 已验链固化

## 正文

**1. 目录与结论块**：每点独立目录 `out-{session_id}/points/<point_id>/`（含 `audit_report.md`、`request.burp`、`trigger.md`、`chain.md`、`expected_response.md`、`point.json`；多步用 `request_01.burp`，禁合并多接口/多 sink）。`analysis_report.md` 顶部含结论块：`vulnerability_found`、`vulnerability_count`、`confirmed_vulnerability_count: 0`、`full_analysis_status`、`interface_analysis_status`、`interface_denominator`、`interface_closed_count`、`non_interface_surface_analysis_status`、`top_gaps`；`method_family|semantic_unit` 另增 `semantic_unit_*` 三键。非接口面须进分母；负结论须绑个体 handler，禁弱分组继承。

**2. audit_report.md 固定十节**（标题 `# <point_id> — <专家类> audit report`，无则写「无」+原因）：

```text
## 1. Point identity
## 2. Vulnerability mechanism
## 3. Source-to-sink trigger path and reverse trace
## 4. Auth and access preconditions with blocking controls
## 5. Complete trigger chain
## 6. Simulated Burp request
## 7. Expected response delta
## 8. Counterexample and negative control
## 9. Exploitation requirements when not directly request-triggerable
## 10. Follow-up and provisional status
```

§1 列 `interface_inventory_refs`（无映射写 `unmapped_baseline_gap` 且状态 ≤ `open`）；§4 给阻塞表；§6 说明动态字段；§10 写 `candidate|refuted|open`、下一专家与缺口，禁自封 `confirmed`。

**3. request.burp**：纯原始 Burp 请求（非代码块），含完整头体与 `Content-Length`；非 HTTP 写 `not_request_triggerable` 加符号/调用约定/字节参数。

**4. trigger.md**：必填 `trigger_style: request|stateful|race|native|binary|not_request_triggerable`、`trigger_preconditions:`、`request_sequence:`、`environment_requirements:`、`authorization_requirements:`、`side_effect_requirements:`、`state_setup:`。`state_setup` 与 `trigger_preconditions` 按 N 跳算子写清 `Requires` 与 `StateCarrier`（文件/DB/Session/配置/队列）。

**5. chain.md**：逐行写 `entry_point`、`source_input`、`sanitizer_or_bypass`、`controlled_data_path`、`sink`、`execution_context`、`observable_side_effect`、`downstream_impact_boundary`、`next_expert_or_verification`（`field: evidence | explanation`），补 `blocking_controls`，末写 `confirmed: false`、`machine_observed: absent`、`status: candidate|refuted|open`。`observable_side_effect` 与 `downstream_impact_boundary` 写清 **`Requires → Provides → StateCarrier`** 能力增量。末附反向链：`reverse_trace: {"stop_state":"entry|unreachable|blocked|static_unknown","hops":[{"location":"<file:line>","action":"<动作/控制>"}]}`。

**6. expected_response.md**：写 URL/方法、原始请求、正常对照、非恶意对照、预期响应差、噪声误报与候选性说明（仅静态逻辑）。

**7. point.json**（固定键）：

```json
{
  "point_id": "<id>", "expert_id": "<expert>", "kind": "vuln-<class>",
  "interface": {"id":"<id>","method":"<m>","path_or_symbol":"<p>","location":"<f:l>"},
  "baselines": {"interface_inventory_ref":{"key":"<k>","identifier":"<id>","evidence_refs":[]},"attack_surface_ref":{"key":"<k>","identifier":"<id>","evidence_refs":[]},"unmapped_reason":""},
  "baseline_coverage": "covered|partial|unclear", "unreached_baseline_entries": [],
  "source": {"location":"<f:l>","input_form":"<param|header|body|path|cookie|native_input>"},
  "sink": {"location":"<f:l>","type":"<sink_type>"},
  "reverse_trace": {"stop_state":"entry|unreachable|blocked|static_unknown","hops":[{"location":"<f:l>","action":"<sem>"}]},
  "trigger_style": "request|stateful|race|native|binary|not_request_triggerable",
  "auth_precondition": "anonymous|user|admin|internal|local",
  "blocking_controls": [{"control_id":"<exp>.<pid>.C001","layer":"uri_routing|authentication_login|session_token|crypto|business_code|framework_middleware|runtime|unknown","control_type":"<type>","location":"<f:l|key>","control_mechanism":"<mech>","blocks":"<what>","enforcement_scope":"<scope>","blocker_state":"enforced|conditional|not_enforced|unclear","evidence_refs":[],"runtime_facts_needed":[]}],
  "blocking_control_coverage": "covered|partial|unclear",
  "burp_request_file": ["request.burp"], "trigger_file": "trigger.md", "chain_file": "chain.md", "expected_response_file": "expected_response.md",
  "evidence_refs": [], "coverage_status": "candidate|refuted|open", "state": "included|gap|excluded"
}
```

`baselines`、`baseline_coverage`、`reverse_trace`、`blocking_controls` 必填；`unmapped_reason` 非空时状态 ≤ `open`；注释/未消费返回值不算 `enforced`；确无控制写 `[]` + `blocking_control_coverage=covered`；0 命中写覆盖声明与分母，禁伪造空点。

**8. 邻域接力（带坐标、只指向未退休专家）**：严守 `forbidden: ["cross_class_verdict"]`，发现确凿邻域敞口须在 `Delivery.open_items` 前 2 条置顶（≤140 字）写**带精确坐标**（`file:line` / `/path` / `A->B`，供内核识别 `handoff_followup`）且**仅指向未退休专家**的接力（垂直专项→对应 `vuln_*`/`cred_config_hunter`/`auth_auditor`；新子应用/伴生模块/跨类状态缝合→`free_auditor`，避开已退休单例测绘专家）：

```text
handoff_exposure[<target_expert_id>]: <file:line|/path|A->B> — <observed exposure & trigger condition>
```

**9. 定向二阶深挖（`handoff_followup` / `independent_reason` 回派）**：当本单围绕上游新解锁的**信任域、角色、可写载体或内部服务**定向回派时，不机械重扫已闭合全量旧路由，而是优先在目标增量域与 `src/_ir/` 内按 sink-first 深挖本类汇点，显式写清 `Requires → Provides → StateCarrier` 状态迁移语义与增量 `points/`，同时保持语义单元矩阵与 `coverage_reconciliation.json` 账实守恒。
