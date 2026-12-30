---
title: "对象绑定 sink 清点、覆盖与三证交验"
doc_class: "methodology"
owner: "vuln_object_injection"
must_read: true
source: {kind: "external", ref: "CVE-2022-22965 · CWE-915/1321 · common/contract/vuln_per_point_audit · contracts §1,§3,§4.5", at: "2026-10-17"}
annex: ["investigation_protocol__case_law.md"]
constraints:
  applies_to:
    - {kind: "expert_class", match: "eq:E"}
    - {kind: "stage", match: "eq:S10"}
    - {kind: "stage", match: "eq:S11"}
  not_applies:
    - {kind: "expert_class", match: "eq:A"}
    - {kind: "expert_class", match: "eq:B"}
  prerequisites:
    - "workdir 只读源码树（含 src/_ir/）可读；宿主 materials/index.json 与 accepted interface_inventory 锚点可用"
  stop_conditions:
    - "墙不可读 -> blocked+NEED_RESTORATION+墙类型三值；封装未解/反编译为证 -> partial+NEED_EXTRACTION/NEED_SECOND_MEANS"
    - "属性集或副作用不可定 -> 报告 partial+open_items（顶层 Delivery.status=complete）；6 个 semantic_unit 复算闭合 -> 报告 complete、顶层 status=complete；核心源码不可读 -> blocked"
  neighbor_boundary: "vuln_deserialization=载荷类型标记|vuln_code_exec=表达式/SSTI|vuln_xxe_xml=XML parser|auth_auditor=认证断言|vuln_business_logic=状态机|vuln_http_protocol=HPP|dynamic_prober=交验|review_attack_validator=confirmed|chain_analyst=链|kernel=派单/门禁|conductor=双类仲裁"
evidence_required:
  - "sink_row_ref（file:line+格号）"
  - "taint_path（逐跳行号）"
  - "attributed_prop（属性名+声明行）"
  - "side_effect_ref（读取行+sink 行）"
  - "verification_spec（四项+盲验方案）"
  - "baseline_provenance（§3A materials/index.json 锚点）"
  - "coverage_reconciliation（§3A 6 单元覆盖与差集）"
---

## 概述

适用：`vuln_object_injection`（E 类）在源码中执行**对象图绑定/合并/动态派发类 sink 普查、覆盖记账、三证定性、盲态交验设计与停止判定**。不适用：发请求重放、绕过裁决、链组合、脚本固化与解包还原。

## 下一跳

- [适用性矩阵](../techniques/applicability_matrix.md) · [已记录的误判](../pitfalls/known_misjudgments.md) · [阅读协议](../common/discipline/reading_protocol.md)

## 正文

### 1. 执行方与定档

`[K]`（kernel/wrapper）负责派单、门禁、rework、终态与冲突标记（仲裁交 `conductor`）；`[本]`仅只读观测并写交付字段，禁发请求/重放/解包/写 KB/自记终态/下跨类裁决。申报 `findings.kind=vuln-object-injection`（连字符，禁下划线）；每点落六件套，`point_id`=通道+入口+属性+副作用+变体，不同属性或副作用必拆点；前置态未闭合时 `trigger_style` 至少写 `stateful`。
**定档判据**：问「被写对象类型由谁定」——**载荷类型标记**（`O:`/`@type`/pickle）归 `vuln_deserialization`；**代码定死类型、外部只控键值路径**归本档；两可时双类申报交 `conductor` 仲裁。

### 2. 五通道清点（g2）

五通道：① **框架模型绑定/autobinding**（Struts/Spring DataBinder/BeanUtils/.NET ModelBinder）；② **对象深合并与键路径递归写**；③ **变量作用域注入**；④ **属性名字面可控写/反射派发**；⑤ **JSON/结构化字段→setter 或 dict 键绑定**（仅取类型由代码定形态）。每行证据含：`file:line`+通道格号+绑定原文+被写类型与属性集来源行+净化声明+认证前/后；区分 `@ModelAttribute` 绑定形参 vs 方法供给，缺项记未覆盖禁判 `refuted`。

### 3. 覆盖矩阵与宿主基线锚点（g3 · §3A）

先对齐 `common/contract/vuln_per_point_audit.md` 确立基线与覆盖单位，再用 `common/scripts/package_static_audit.py` 一键生成 `coverage_matrix.csv`、`coverage_reconciliation.json` 与 `analysis_report.md`（禁手拼 CSV）：
- **宿主基线锚点 + `semantic_unit` Sink-First 批扫**：权威基线来自宿主绑定的 **`materials/index.json`** 及其 accepted **`interface_inventory`** provenance 锚点（可选 `attack_surface` 仅补充非接口/组件语义），禁止由摘要或数字区间伪造身份。本专家覆盖主体为 **`oi01..oi06` 6 个 `semantic_unit`**（对应 6 运行时 JVM/.NET/PHP/Python/Ruby/Node × 5 通道 = 30 格）：先对全量还原源码、**`src/_ir/` 确定性 IR 副树**、框架配置与非接口可达面执行 sink-first 批扫，再从命中 sink 反向追溯至真实入口并锚定 accepted `interface_inventory`；`unreachable|blocked|static_unknown` 须附反链证据，无反链不得报完整覆盖。
- **状态与否证纪律**：`result` 取 `candidate|refuted|not_applicable|unresolved`。`refuted` 须带技法名、`falsify_by`、机制 `file:line` 并通过**安全包装三问**（非字符串/嵌套类型逃逸、持久化二次读出轮回、内部执行身份落差）；`not_applicable` 配 `class_state="other"` 且附入口非对象图绑定证据；扫描截断或不可读载体只能记 `unresolved`/`gap`，**禁判 `refuted`**；0 命中须附阳性对照与作用域声明。

### 4. 三证、键路径四形态与 N 阶算子（g1）

三证 = **注入点**（绑定 `file:line`+调用原文+被写类型）+ **属性**（属性名+声明行+未受白名单阻断）+ **副作用**（读取行+sink 行），缺一不得立 `candidate`。**本步不要求证明 RCE**：只要可写框架/容器/原型链/全局敏感属性即立项，并在 `summary`/`chain.md`/`trigger.md` 标清 **`Requires → Provides → StateCarrier`** 供 `chain_analyst` 做任意 N 阶组合。
键路径四形态（各算独立面）：① 平坦键 ② 嵌套路径（`class.module.…`）③ 索引/映射键 ④ 原型/元键（`__proto__`/`constructor.prototype`/`__class__`/`__globals__`）。原型污染（PP）须齐**污染源+sink+gadget**（被读行）。二阶写读只申报写侧可控性与状态载体。

### 5. 交验、盲态验证与停止（g4）

`verification_spec` 四项：① 注入点（方法/路径/Content-Type）；② 属性与形态（①–④ 逐字字段名）；③ 预期观测位与配置/角色前置；④ 对照（CONTROL 无该字段 / GATE 未认证）。因对象注入常无回显，须在 `trigger.md`/`expected_response.md` 写明盲验方案（强类型错配差分 / 良性外显属性改写 / 跨请求持久化对照 / 实验机只读侧观测兜底）。整类否证须齐三件（入口无反射绑定、依赖树无框架件、残留类为死代码）。
`open_items` 三枚：`NEED_RESTORATION`（`packing|encryption|obfuscation`）、`NEED_EXTRACTION`、`NEED_SECOND_MEANS`；`Delivery.status` 取 `complete|partial|blocked`（禁 `achieved`）；`stop_reason` 六值：`budget_exhausted|frontier_stalled|evidence_unavailable|out_of_task_scope|operator_halt|rework_superseded`；纯静态 `confidence <= med`，`confirmed` 归 `review_attack_validator`。
