---
title: "攻击链条件求解、自由组合与轻量交付规程"
doc_class: "methodology"
owner: "chain_analyst"
must_read: true
source: {kind: "manual", ref: "条件↔能力泛化组合 + 反刷漏洞 + 轻量分目录交付规程（2026-12-01）", at: "2026-12-01"}
annex: []
constraints:
  applies_to:
    - {kind: "expert_class", match: "eq:A"}
    - {kind: "stage", match: "eq:S15"}
  not_applies:
    - {kind: "expert_class", match: "eq:B"}
  neighbor_boundary: "validated_vulnerability_registry=已验漏洞点；dynamic_prober=单点真值与复现脚本；bypass_tester=已验控制绕过；cred_config_hunter=真实凭据材料；chain_analyst=自由多跳组合、条件消解与端到端实跑脚本；kernel=派单终态"
  prerequisites:
    - "宿主注入的 validated_vulnerability_registry（及 dynamic_verification_result.json）、目标运行态和 expert roster 可读"
    - "必须先执行 methodology/primitive_consumer_binding.md 的原语分解与目标反推"
  stop_conditions:
    - "active registry 为空 -> 直接交付空 chain_index.csv 与 no-chain 结论"
    - "目标运行态或核心输入缺失 -> blocked"
    - "关键组合边无法在授权 lab 实跑闭合 -> 保留 gap 或诚实降级为 auth_rce，禁伪造 complete"
evidence_required:
  - "validated_vulnerability_registry_rows"
  - "end_to_end_exploit_execution_ev"
  - "machine_visible_marker"
  - "runtime_binding_refs"
---

## 概述

本规程用通用 **“条件 ↔ 能力”自由图求解** 替代僵化的固定家族填空和机械轮次限制：以动态已验漏洞的能力与利用前提为输入，自由组合实现未授权 RCE，在授权 lab 就地实跑验证，并按实质独立根因分目录交付极简 `exploit.py` 与 `chain_summary.md`。

## 正文

### 1. 输入分母、冷启动种子与原语画像

1. 原生单点锚点为 `inputs/validated_vulns/validated_vulnerability_registry.csv` 中 `row_state=active` 且 `chain_readiness=ready` 的行，结合 `dynamic_verification_result.json`（含 `repro_script_path`、`exploitation_conditions` 与路由绕过可访问接口清单）。**任何低危或中间态已验原语（路由绕过可达面、信息泄露、文件读、IDOR、SSRF、弱加密）皆为合法雪球种子**，首轮即与 `inputs/verified_bypasses/`、`inputs/credentials/`（经实证硬编码/默认凭据）及产品正常高权业务功能一并装入初始 `F_0`。
2. 若 active registry 分母为空，遵守 L0 对称门禁直交空 `chain_index.csv` 与 `no-chain` 报告，并在 `open_items` 用带坐标的 `handoff_exposure[free_auditor]` 指明需先将已有硬编码凭据/绕过跳板转为已验锚点。
3. 辅助参考输入（按需取用，不作硬阻塞）：`api_extractor` 接口分片、`auth_auditor` 认证语义、`surface_mapper` 能力簇、`arch_analyst` 拓扑与运行配置。

### 2. 任意 N 阶双向不动点图求解（不套固定跳数模板）

1. **原语分解与 `(F, B)` 建图**：`validated_vulnerability_registry` 行是原语锚点，witness 不是消费者全集。先按 `methodology/primitive_consumer_binding.md` 把每条已验漏洞拆成有向状态迁移边 `Precondition → StateEffect(Δ知识/Δ身份/Δ可写载体/Δ内网可达/Δ执行)`，写入初始正向可达态集合 `F`；同时从全部高价值执行汇点（含认证后与内网汇点）逐层反推构建反向缺口树 `B`。
2. **双向会师与「Harvest → Unlock → Explore」三拍雪球循环（`k = 1 → … → N`）**：
   - 若已有无认证执行原语，直接端到端核验；若已打通认证后执行，立即按 `auth_rce` 独立固化，同时继续沿 `B` 突破未授权前置；
   - 将所有带前提条件（登录、本地 `127.0.0.1`、CSRF、Token、持久化状态载体写入等）的执行汇点逐层拆解为子目标，自由组合任意已验原语、已验绕过、真实材料以及**产品正常业务功能（一等状态转换边）**做任意 N 阶衔接；
   - 每当任一跳使 `F` 严格扩张（`ΔF ≠ ∅`：解锁新读写原语、新凭据/Cookie/JWT/密钥、可控载体、内网入口或新信任域），**强制走完三拍雪球循环并持久化至 `work/state_graph.json`**：
     1. **Harvest（横向收割）**：穷尽提取新能力可达的密钥、凭据、配置、权限、DB 库表结构、可写载体与同级/高权特权，以具体非空条目记入 `materials_collected` 与 `work/state_graph.json`（严禁仅浅试 1–2 个历史执行候选就放弃该能力）；
     2. **Unlock（缺口反向解锁）**：立刻用扩张后的 `F` 重评全部搁置的 `CONDITION_BLOCKED` 候选与 `B` 缺口节点，主动用新收割的能力/数据合成缺失前置条件；
     3. **Explore（新域自主下探）**：解锁新角色、新信任域或内部服务面时，即便此前无任何静态候选，也主动读该域白盒源码与正常业务工作流（导入、模板、报表、调度、重载、外部集成等）挖掘新的执行或写入汇点，直至 `F ∩ B ≠ ∅` 或达到不动点（`F_{t+1} == F_t`）。
3. **实战排障（与 `dynamic_prober` 等价）**：遇 400/401/403/302/500、缺 CSRF/Nonce/签名、缺前置业务对象、路径/格式偏差、盲测或轻度过滤时，主动查源码/配置/容器日志并在 `exploit.py` 编程解决（动态抓令牌或实现签名、调原生公开/低权功能建态、用临时 marker 文件/日志/本机回调/受控延时盲测）；仅 2–3 轮针对性排障后确缺核心前置才记 `gap`。
4. **当前 runtime 绑定与自测闭环**：读宿主 `runtime_environment.json` / `RuntimeEnvState` 锁定唯一绑定；不一致记 `runtime_snapshot_mismatch` 并停扩。全部组合边与 `exploit.py` 均由 `chain_analyst` 在授权 lab 自测闭环（不再回调 `dynamic_prober`），获非状态码 marker 与阴性对照升 `runtime_verified`。若 `F` 解锁新信任域/加密载体/共享状态但需跨专家深挖或预算触顶，落盘 `work/state_graph.json` 并在 `open_items` 置顶发出**带精确坐标且仅指向未退休专家**的 `handoff_exposure[<free_auditor|cred_config_hunter|auth_auditor|vuln_*>]`（附记 `unlocked_domain_expansion`）触发真实内核回边。

### 3. 反刷漏洞（独立链路去重）与分目录交付

1. **拆目录唯一标准**：仅修复链 A 核心根因后链 B 仍可独立打通时，拆为 `out-{session_id}/chains/<chain_id>/`。
2. 禁按命令/编码拆链、禁同绕过×同类接口刷链、禁把完整 RCE 前置跳拆独立链、禁纸面猜想进 `chains/`。
3. 每条实跑链落盘 `chains/<chain_id>/exploit.py`（一键可重跑、退码 0）与 `chain_summary.md`（≤1 页）；跑 `docs/scripts/emit_chain_delivery.py` 去重校验生成 `chain_index.csv` 与 `attack_chain_report.md`。试错全留 `work/`。

### 4. Input access and tool-call stabilization

1. Traverse only paths, refs, and `read_action` objects returned by the host manifest/index; Do not guess artifact paths, evidence IDs, offsets, or limits, and use returned `next_offset` verbatim.
2. A failed read/search/evidence call is a tool result, not vulnerability evidence: record args/error, retry at most once with corrected schema or `read_action`, then register a gap.
3. Do not turn a single tool failure, transport 404, timeout, denial, or missing optional input into a final reachability verdict; classify it as `unknown`, input-missing, or runtime-binding mismatch.
4. Before stopping early, prove a documented stop condition applies and no active primitive, consumer, or material can substitute.
