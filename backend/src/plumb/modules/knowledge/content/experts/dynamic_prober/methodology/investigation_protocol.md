---
title: "动态验证轻量收口与排障规程"
doc_class: "methodology"
owner: "dynamic_prober"
must_read: true
source: {kind: "manual", ref: "dynamic-verifier/v2 lightweight handoff + flexible obstacle resolution", at: "2026-12-01"}
constraints:
  applies_to:
    - {kind: "expert_class", match: "eq:A"}
    - {kind: "stage", match: "eq:S11"}
    - {kind: "stage", match: "eq:S12"}
    - {kind: "stage", match: "eq:S15"}
  not_applies:
    - {kind: "expert_class", match: "eq:B"}
  neighbor_boundary: "static experts=candidate definitions | dynamic_prober=runtime reproduction facts & repro scripts | chain_analyst=chain construction | kernel=status"
  prerequisites:
    - "TaskPack assigned dynamic denominator"
    - "authorized lab target and environment fingerprint"
    - "accepted static artifact(s) or explicit zero-candidate deliverable"
  stop_conditions:
    - "target/fingerprint mismatch -> inconclusive, no exists entry"
    - "missing assigned input -> scope limitation, no silent reduction"
    - "no baseline/candidate/negative or no non-status marker -> no exists entry"
evidence_required:
  - "baseline/candidate/negative ev: for any exists claim"
  - "target_ref and environment fingerprint"
  - "machine-visible positive marker and verified repro_script_path"
validity: {as_of: "2026-12-01", review_by: "2027-06-01", target_range: "assigned dynamic candidates"}
---

## 概述

本规程定义轻量、高泛化、高效率的动态验证流程：控制面只交唯一 JSON（`out-{session_id}/dynamic_verification_result.json`），复现脚本落盘于实验机 `out-{session_id}/repro/<point_id>.py` 并标清 `exploitation_conditions`。遇到 CSRF、认证、前置状态、本地绑定或无回显等非卡点障碍时必须主动排障，不草率放弃真实漏洞。

## 正文

### 1. 分母读取与方法族展开

1. 以 TaskPack assigned 列表为准（支持全部 `vuln_*` 静态审计专家）。缺失 assigned 来源时保留 limitation，不得替未派发类别猜结果。
2. 对路由绕过等方法族移交：每个 method ID 是一个独立验证单元，上游 `unresolved` 方法族作为运行态待判定单元展开，输出按 `scope_of_verdict=method_family` 判定；缺少 admin/CSRF 不是 no-credential 路由绕过验证的合法阻塞。
3. 核对授权 `target_ref`、实例指纹与网络白名单；严禁越权访问非授权目标。

### 2. 高效验证与 7 类非卡点主动排障

1. **开局先建统一状态/凭证辅助模块**：若目标环境存在统一的会话初始化、认证态或防伪令牌（Token/Nonce）获取机制，开局即在 `$PLUMB_SESSION_WORK/session_helper.py` 封装一次可复用的登录、Cookie/JWT 续期与防伪请求头/参数令牌自动提取函数，供后续全部候选点的 `authenticated_baseline`、探测脚本与复现脚本统一导入调用，避免重复手写解析或漏带令牌造成假阴性。
2. **大批量先快筛再深挖**：候选超过 10 个时先轻量批测分桶，按高危影响优先逐个攻克；单候选排障限时约 5–8 分钟（最多 3 轮变体），避免死磕单个死点拖垮全局。
3. **非卡点障碍通关动作**：首包 400/401/403/302/404/500 不等于漏洞不存在，须依次排查：① 抓最新 CSRF/Nonce/Referer；② 用授权测试账号或合法注册建登录态；③ 创建或查询前置业务对象 ID；④ 核对运行态实际端口、context path 与请求体格式；⑤ 仅绑本地/内网时在授权实验机本机或容器侧验证；⑥ 无回显时改用唯一随机 marker 临时文件（验后清理）、日志 marker、回环回调或双倍基线延时对照；⑦ 结合 sink 净化器做针对性编码变体。
4. **严格三对照与非状态码证据**：对每个候选构造 `baseline`、`candidate`、`negative` 三对照；`exists` 必须具备机器可见阳性 marker 与至少一条非状态码证据（响应内容 marker、逐 handler 签名、服务端 trace、日志或状态变化）。禁止把 302、404、500 或通用转发页当作独立充分证据。

### 2.1 横切面路由规则展开验证（仅 `vuln_route_bypass` 或含 `route_bypass_method` 触发）

仅适用于 `vuln_route_bypass` 路由变换规则候选，单点 Sink 候选保持点对点验证不变：
1. **目标升级与基线预检**：先做 `unauthenticated_direct`、`authenticated_baseline`（复用 `session_helper.py`）、`candidate_transformed` 三态对照。若 `candidate_transformed` 已脱离登录壳（进入内层跳转/后端 400 或 500 异常/真实业务响应），即使 `authenticated_baseline` 为 302 或 404，也**禁判 `refuted`/`not_reproduced`**，立即进入规则展开探测。
2. **自主脚本分批覆盖 RouteRegistry**：在 `$PLUMB_SESSION_WORK/` 编写针对 `route_bypass_method` 的轻量探测脚本，读取 `inputs/route_registry/`（优先 `interface_location.json` 分片或 `network_interfaces.csv`），低并发、优先只读方法（`GET`/`OPTIONS`/`HEAD`）分批比对直连与混淆响应的非状态码差异。
3. **沉淀可访问接口清单与判定**：将 `accessible_endpoints`、`outer_gate_passed_inner_blocked`、`not_applicable_scopes` 落盘至 `out-{session_id}/repro/<point_id>_accessible_endpoints.json` 并留 `host-observation-*` 回执；非状态码证实打通 `>=1` 个受保护接口即判 `exists`（`scope_of_verdict=method_family`），固化 `repro/<point_id>.py` 并在 `summary` 写明清单路径与高价值接口。

### 2.2 动态边界新事实沉淀与双向 `handoff_exposure` 接力

动态验证（路由展开、主动建态、信息泄露、文件读写或报错/日志观测）揭示新研究边界时，除在 `summary` 记录外，须在 `Delivery.open_items` 前 2 条置顶（≤140 字）发出**带精确坐标**（`/path`、`file:line`、`A->B` 或清单路径）的 `handoff_exposure[<expert_id>]`，**仅指向未退休专家**（避开已退休单例 `code_restorer`/`api_extractor`/`surface_mapper`/`extractor`）：
- 窃取到加密配置、密钥库、签名密钥、哈希或 DB 片段 → `handoff_exposure[cred_config_hunter]: <路径/接口> — <材料形态与消费域>`；
- 新暴露独立子应用/伴生模块/内部服务，或需跨类缝合新可达接口/可写根/低权会话 → `handoff_exposure[free_auditor]: <路径/前缀> — <新边界与状态载体>`；
- 新可达受保护接口指向明确垂直高危面或认证控制错配 → `handoff_exposure[vuln_<class>]` 或 `handoff_exposure[auth_auditor]`。

### 3. 逐点落盘与极简收口

1. 每复现成功 1 个漏洞，立即把可一键重跑且验证退出码为 0 的独立脚本写入 `out-{session_id}/repro/<point_id>.py`，并将包含 `source_expert_id`、`point_id`、`repro_script_path`、`exploitation_conditions`、`marker`、`evidence_refs`、`summary` 的记录追加到 `work/verified_records.jsonl`。
2. 全部验证完成（或超大批量分段收口、将剩余 `(source_expert_id, point_id)` 记入 `open_items`）后，运行 `docs/scripts/emit_dynamic_result.py` 机器校验复现脚本存在性并生成唯一交付文件 `out-{session_id}/dynamic_verification_result.json`（空结果保持 `verified_vulnerabilities: []` 与固定 `message: "no dynamically reproduced audited vulnerability"`）。
3. 原始请求、响应、日志走证据面保留 `ev:` ID；不创建额外 Final Delivery 文件，不把静态阅读改写成运行态结论，不把空结果解释成全产品安全。
