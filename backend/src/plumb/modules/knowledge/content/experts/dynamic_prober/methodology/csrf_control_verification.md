---
title: "CSRF 等请求伪造控制的真实验证方法"
doc_class: "methodology"
owner: "dynamic_prober"
must_read: true
source: {kind: "manual", ref: "运营者 2026-11-15 指示：请求伪造控制拦截不能终止动态验证，必须作为 control_resolution 验证单元继续实测", at: "2026-11-15"}
annex: []
constraints:
  applies_to:
    - {kind: "expert_class", match: "eq:A"}
    - {kind: "stage", match: "eq:S11"}
    - {kind: "stage", match: "eq:S12"}
    - {kind: "stage", match: "eq:S15"}
  not_applies:
    - {kind: "expert_class", match: "eq:B"}
  neighbor_boundary: "vuln_* 专家=候选定义 | auth_auditor=身份与授权语义 | bypass_tester=已验控制绕过 | chain_analyst=最终链路组合 | deployment_engineer=环境供给 | dynamic_prober=在授权 lab 中验证控制消解后的真实请求真值"
  prerequisites:
    - "TaskPack 已给出 assigned 候选、方法族 probe 或 control_resolution 验证单元"
    - "授权 lab、target_ref、网络白名单、入口和访问契约可用"
    - "能够构造 baseline/candidate/negative 三对照"
  stop_conditions:
    - "环境不合法或缺入口 -> inconclusive 与可行动 gap，不得改成 bypassed"
    - "能力或授权不足 -> inconclusive 与下一跳 owner"
    - "三对照、marker 或证据缺失 -> inconclusive/gap"
    - "禁止仅因 CSRF/anti-CSRF/请求伪造拦截而宣布 point 级终局 blocked"
evidence_required:
  - "control_kind"
  - "resolution_channel"
  - "candidate_request_shape"
  - "baseline_control"
  - "negative_control"
  - "machine_visible_marker"
  - "evidence_refs"
  - "next_owner_when_gap"
---

## 概述

CSRF、anti-CSRF、per-request token、nonce、challenge-token、hidden field、custom request header、Origin/Referer 校验、SameSite 或其他请求伪造控制，都不能成为 dynamic_prober 的 terminal blocker 或普通终局 blocked。它们是 `control_resolution` 的一部分：动态验证专家需要把拦截本身或上游消解假设转成一个或多个点级验证单元，继续在授权 lab 中实测请求形状、控制边界和 marker。

本档只验证控制消解结果，不组装最终利用链，不把 dynamic_prober 改成 chain_analyst。若消解未验证成功，结论保持 `inconclusive` 并登记 gap；不得把“控制存在”重写为 `not_exists`，也不得把候选点定义改掉。

## 正文

### 1. 控制识别与验证单元

遇到或预期请求伪造控制时，先记录：

1. `control_kind`：请求伪造控制的具体语义，不硬编码字段或 header 名。
2. 触发层：入口、路由、代理、过滤器、中间件、传输层或 handler 内部。
3. 覆盖范围：全局、路径族、方法族、内容类型、身份族或特定入口。
4. 令牌或挑战来源：响应、模板、session、错误页、日志、可读状态或外部持有人。
5. 依赖状态：初始化、身份、SameSite、Origin/Referer、nonce 生命周期、一次性状态或服务端序列。

若原候选点被拦截，不要停止在该响应；把消解尝试登记为当前 point/method-family 的验证步骤，保持同一 `point_id`、候选效应和分母归属。

### 2. 通用消解验证通道

按目标证据独立验证以下通道，禁直接继承他产品结论，一次只验证一个 channel 的一个 representative shape：

| `resolution_channel` | 验证问题 |
|---|---|
| `token_acquisition_reuse` | 响应/初始化/错误页/可读状态能否取得可配对 token 并保持原身份与候选效应？ |
| `token_leak` | token/nonce/challenge 是否泄露到响应、模板、日志、重定向、错误页或配置中？ |
| `request_shape_variance` | method、Content-Type、multipart、编码或协议变体是否落于控制覆盖之外？ |
| `route_method_family` | 路径规范化或方法分发差异能否进入同一 handler 而不改候选定义？ |
| `identity_session_bridge` | 已授权契约、低权会话或 API key 能否建立后续验证所需状态（不伪造权限）？ |
| `origin_referer_resolution` | 可控 Origin/Referer、代理或重定向能否满足来源校验并保持三对照？ |
| `state_prerequisite` | 无副作用初始化或预检能否建立有效控制态使 candidate 产生可见差异？ |
| `exemption_boundary_gap` | 豁免列表、路由族、健康检查、管理面或错误路径是否漏覆盖该请求族？ |
| `engine_protocol_side_effect` | 协议解析、序列化、模板或脚本引擎副作用是否令控制态失效？ |

### 3. 三对照与机器可见 marker

每个消解单元保持点级三对照：`baseline`（基础控制语义）、`candidate`（应用当前 `resolution_channel` 指向原入口与效应）、`negative`（同范围内不应命中 marker 的对照）。`exists` 仅来自机器可见、可归因、可复现 marker 与三对照闭合；拦截页、普通 200、错误文案或模型自述都不是 marker；无 marker 写 `inconclusive`，不得把“控制存在”重写为 `not_exists`，也不得因控制生效就改写原定义或声明 `bypassed`；单点消解成立不自动证明最终漏洞或完整链路。

### 4. 过程记录与 `dynamic-verifier/v2` 交付契约

私有过程记录（留存 `$PLUMB_SESSION_WORK/`，不交控制面）包含：`control_resolution`（`control_kind` 语义名禁硬编码框架/字段、`resolution_channel` 或 `observed_unclassified_channel`、`candidate_shape`/`negative_shape` 脱敏且原文落 `ev:`、`marker`、`evidence_refs`、`verified_resolution` 仅三对照闭合为 `true`）、`controls.{baseline,candidate,negative}`、`notes` 与 `conclusion`。未验证时记 `condition_kind=control_resolution_unverified`、最小补证与 `next_owner`。

控制面唯一交付为 `out-{session_id}/dynamic_verification_result.json`（`schema: "dynamic-verifier/v2"`）：复现脚本路径写入 `verified_vulnerabilities[].repro_script_path`，控制消解前置写入 `exploitation_conditions`（`summary`/`notes` 简述通道与三对照）；未闭合候选记入 `--outcomes-jsonl work/non_positive_outcomes.jsonl`，不再交付历史多文件产物。

### 5. 缺口与下一跳 owner

未验证或无法补证时写可行动 gap（禁转外部输入等待）：缺请求真值/三对照→`next_owner=dynamic_prober`；缺身份/session 语义→`next_owner=auth_auditor`；缺接口契约→`next_owner=api_extractor`；缺控制层归属→`next_owner=arch_analyst`；缺提取/配置材料→`next_owner=extractor`；缺源码→`next_owner=code_restorer`；运行环境不可用→`next_owner=deployment_engineer`。上游已有 route bypass/session 原语时可实测其能否充当消解通道，无证据前禁当已绕过。
