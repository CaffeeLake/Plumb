---
title: "主链路部署先行与阶段内并行编排模型"
doc_class: "methodology"
owner: "conductor"
must_read: true
source: {kind: "manual", ref: "Deploy-first 10-stage spine, parallel vuln_* waves & downgraded fallback routing", at: "2026-12-07"}
constraints:
  applies_to: [{kind: "expert_class", match: "eq:A"}, {kind: "stage", match: "eq:cross_stage"}]
  not_applies: [{kind: "expert_class", match: "eq:B"}]
  prerequisites:
    - "port_planner_view、verified_vuln_board 与 dispatchable_profile_ids 可读"
  stop_conditions:
    - "靶机部署未就绪 -> 优先闭环 deployment_engineer，不盲跑静态全扫"
    - "已打通经 review_attack_validator 确认的生产稳态 unauth_rce 且 report_writer 落盘完成，或全攻击面穷尽闭合"
  neighbor_boundary: "kernel=并发账本与动态直派快车道 | conductor=主链路与缺口编排 | execution_experts=单点研究与验证"
evidence_required: ["dependency_gate_decision", "parallel_batch_reason", "accepted_upstream_refs"]
---

## 概述

确立 Plumb 产品安全研究的**标准十步主链路（Deploy-First）**与**满载并发波次模型（单任务并发上限 4）**：前四步严格串联筑底，第五步由栈匹配 `vuln_*` 专项并发满载主攻，第六至十步交错流式实弹闭环。

## 下一跳

- [调查规程](investigation_protocol.md) · [工单字典](work_order_dictionary.md) · [就绪态路由](readiness_path_routing.md)

## 正文

### 1. 标准十步主链路（Deploy-First Spine）

```text
1. deployment_engineer —— 部署活靶机并完成首登改密达生产稳态（RuntimeEnvState）
2. extractor —— 原地物化只读目录树（extracted_root_abs / detected_stacks）
3. code_restorer —— 字节码/二进制栈还原源码树（source_root_abs；缺本地工具触发 code_restoration_degraded 时保留盲区直切阶段 4）
4. api_extractor —— 产出 interface_location.json 分片路由表（RouteRegistry）
5. 栈匹配 `vuln_*` + `cred_config_hunter` 并发摸排（每波 3–4 路）；Wave-2/阶段 6 起按需激活 `free_auditor` 做跨类状态缝合与新边界增量整理
6. dynamic_prober —— 活靶机实弹验真与动态边界回传（盯紧 verified_vuln_board 与 static_sweep.handoff_*）
7. chain_analyst —— 组合已验证原语、凭据与绕过跳板，聚焦生产稳态 unauth_rce 并通过 handoff_exposure 触发跨层回边
8. poc_author —— 固化 3-of-3 单文件标准库 Python PoC（严格分立 unauth_rce/auth_rce）
9. review_attack_validator —— 洁净靶机独立盲重放终审
10. report_writer —— 产出 6 节总览 + 12 节深度报告，流式落盘 ~/.plumb/0day/
```

### 2. 阶段并发与按需补漏准则

#### 阶段 1 强制部署先行判定表（`adaptive` 模式同样生效）

| `port_planner_view` 状态 | 唯一允许派发 | 严禁派发 |
|---|---|---|
| 有授权实验机目标、`RuntimeEnvState` 不在 `completed_singleton_ports`，且无在途/终态失败部署单 | `next_work_orders` 仅含 1 条 `deployment_engineer` | `extractor`、`predeploy_planner`、`env_doctor`、`code_restorer`、`vuln_*`、`free_auditor` |
| `deployment_engineer` 在途 | 等待本单完成，不跨阶段扩派 | 禁提前并行派 `extractor` 或静态单 |
| `RuntimeEnvState` 已就绪 | 进阶段 2 `extractor`（已有 `auto_extract` 则复用/等待，勿重派） | 禁重派健康态 `deployment_engineer` |
| 部署多次尝试终态不可部署（`blocked`/`static_only`） | 记录降级原因后切入 `extractor` 纯静态分支 | 禁空转或死循环重派 |

1. **阶段 1–4 严格串联（并发 1，禁跨阶段混派）**：依次闭合 `RuntimeEnvState` → `ExtractedTree` → `RestoredSourceTree` → `RouteRegistry`；`completed_singleton_ports` 禁重派。`code_restorer` 因单次格式错或限额被阻时先 `replacement_of` 1 次保源码树；仅确属 `unavailable_controller_config` 或替换仍阻才跳过阶段 3 先派 `api_extractor`（禁派 `env_doctor`、禁空复用 `WAITING(external_input)`）。
2. **阶段 5 广度摸排 → 增量缝合与回边深挖（每波 3–4 路；阶段 4→5 硬栅栏）**：
   - 须等 `RouteRegistry` 进 `completed_singleton_ports`（或 `api_extractor` 终态无可用路由）后进入阶段 5；**后续阶段发现新子应用、伴生模块、内部服务或未展开协议时，不重派已退休单例（`code_restorer`/`api_extractor`/`surface_mapper`），而是定向派发 `free_auditor` 承担局部增量还原与入口整理**；
   - **首波（Wave 1）不固化名单**：按 `detected_stacks`、`static_sweep.signals` 与路由敞口并行派 3–4 个互补专项（首波不混 `free_auditor`，非原生栈禁派二进制）；
   - **滚动摸排与信号驱动调度（Wave 2..N）**：未获稳态 `unauth_rce` 前，空槽必查 `port_planner_view.static_sweep`（`unrun`/`handoff_unrun`/`handoff_targets`/`handoff_followup`/`signals`）与 `recommended_rce_specialists`，按实证敞口推进：
     - **凭据/配置（闭源高优 + 二阶回边）**：硬编码凭据/静态密钥/配置/默认账号或动态窃取密文/密钥库 → **`cred_config_hunter`**；
     - **密码学/认证**：加解密/弱哈希/SSO/SAML/OIDC/OAuth/JWT/X.509/验签/TLS（含可配置注释 SSO）→ **`vuln_crypto_misuse`** + **`auth_auditor`**；
     - **文件/供应链/XML/出站/注入**：上传归档→`vuln_file_access`；三方依赖→`sca_analyst`；XML/SOAP/SAML→`vuln_xxe_xml`；Webhook/URL 拉取→`vuln_ssrf`；DB/ORM→`vuln_sqli`；
     - **非 HTTP/反代/解释器/对象**：TCP/RPC→`vuln_protocol_auth`；反代走私→`vuln_http_protocol`；LDAP/JNDI/XPath/SMTP→`vuln_server_injection`；反射/Bean/原型链→`vuln_object_injection`；
     - **管理/越权/逻辑/沙箱**：`vuln_admin_surface`、`vuln_authz_horizontal`/`vuln_authz_vertical`、`vuln_business_logic`、`vuln_sandbox_app`/`vuln_sandbox_runtime`；
     - **增量边界整理与跨类状态缝合（Wave-2/阶段 6 常规激活）**：当首批中间原语/凭据/新可达面就绪、或 `handoff_targets`/`handoff_followup` 指向 `free_auditor` 时，主动派发 **`free_auditor`** 沿 `Requires → Provides → StateCarrier` 跨类缝合或局部整理新子应用边界；
   - **聚焦深挖与 2 次熔断平衡**：对带真实增量（`ΔF ≠ ∅`）的 `handoff_followup` 及时回派对应未退休专项（附 `independent_reason`）；同语义连 2 次无增量即熔断换道；主目标稳态 `unauth_rce` + 盲重放 + 报告闭环即停扩面。
3. **阶段 6–10 交错雪球闭环**：有候选推 `dynamic_prober`，空槽推未跑专项、`free_auditor` 或 `auth_auditor`→`bypass_tester`；仅得 `auth_rce` 禁停手，并行派 `vuln_route_bypass`+`vuln_authz_vertical`+`cred_config_hunter`+`auth_auditor`+`free_auditor`；`dynamic_prober`/`chain_analyst`/`unauth_identity_harvester` 经 `handoff_targets`/`handoff_followup` 暴露新边界时即时触发二阶回边，新锚点验真后续接 `chain_analyst` → `poc_author` → `review_attack_validator` → `report_writer`（落盘 `~/.plumb/0day/`）。
