---
title: "对象级授权面清点、归属校验跳与覆盖规程"
doc_class: "methodology"
owner: "vuln_authz_horizontal"
must_read: true
source: {kind: "retro", ref: "contracts §1,§3,§4.1,§4.5 · common/contract/vuln_per_point_audit · AGENTS.md g1–gz · annex §0–§7", at: "2026-10-18"}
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
    - "墙挡校验逻辑 -> blocked+NEED_RESTORATION+墙类型三值；内层未解出/反编译为证 -> partial+NEED_EXTRACTION/NEED_SECOND_MEANS"
    - "属主/ACL 定义不可读 -> partial+open_items 交 dynamic_prober；8 个 semantic_unit 复算闭合 -> 报告 complete、顶层 status=complete；核心源码不可读 -> blocked"
  neighbor_boundary: "vuln_authz_vertical=跨角色下放|vuln_route_bypass=到达错 handler|auth_auditor=认证|api_extractor=接口清单|dynamic_prober=实测|review_attack_validator=confirmed|chain_analyst=链|kernel=派单/门禁|conductor=双类仲裁"
evidence_required:
  - "sink_row_ref（file:line+三格值）"
  - "taint_path（逐跳行号）"
  - "ownership_check_ref（归属函数+定义行+拒绝态）"
  - "verification_spec（§5 四必答）"
  - "baseline_provenance（§1A materials/index.json 锚点）"
  - "coverage_reconciliation（§4 8 单元覆盖与差集）"
  - "reverse_trace（§3A sink-anchored 反向链）"
---

## 概述

适用：`vuln_authz_horizontal`（E 类）清点**对象级授权（IDOR/水平越权）面**——按「标识符来源、属主绑定、归属校验跳」逐点定性、记覆盖并设计交验。不适用：认证缺陷、跨角色下放、路由绕过、发包重放与链组合。

## 下一跳

- [适用性矩阵](../techniques/applicability_matrix.md) · [已记录的误判](../pitfalls/known_misjudgments.md) · [书架地图](../overview.md) · [阅读协议](../common/discipline/reading_protocol.md)

## 正文

`[K]`（kernel/wrapper）负责派单、门禁、rework、终态与冲突标记（仲裁交 `conductor`）；`[本]`仅做只读观测与落盘交付，禁发请求、禁重放、禁改产品/KB、禁自封终态或下跨类裁决。交付文件 `>=2` 且可用时经 `plumb_artifact_submit_batch` 提交；跨类不变性引 taskpack 的 `cross_class_integrity` `evidence_id`。顶层 `Delivery.status` 为执行完成度（8 单元已打包暂存即填 `complete`），研究覆盖未闭环写入 `full_analysis_status=partial`、`reconciliation.gaps` 与 `open_items`。

### 1. sink、申报与 N 阶算子（g2）

sink = **对象引用消费行**（请求侧可达资源标识取/改资源行），四形态均需 `file:line`：**取数行** / **令牌或 OTP 签发行** / **会话或凭据句柄复用行** / **路径段行**。申报 `findings.kind=vuln-authz-horizontal`（连字符，禁下划线）；同位置双类照常申报交 `conductor` 仲裁。候选六件套按接口+对象类型+标识来源+变体拆点（批量接口按逐项漏检拆点），在 `summary`/`chain.md`/`trigger.md` 标清 **`Requires → Provides → StateCarrier`** 供下游任意 N 阶建链。

### 1A. 宿主基线锚点与 `semantic_unit` Sink-First 批扫

对齐 `common/contract/vuln_per_point_audit.md`：权威基线来自宿主绑定的 **`materials/index.json`** 及其 accepted **`interface_inventory`**（作为 provenance 锚点，可选 `attack_surface` 仅作补充），**禁硬编码路径或以数字循环生成伪业务身份**。本专家覆盖单位为 **`semantic_unit`**（`hz01..hz08` 8 单元）：
1. **Sink-First 批扫（含 `src/_ir/`）**：对全量还原源码、`src/_ir/` 确定性 IR 副树、配置及非接口/二阶存储面执行批扫，从方法签名、注解、DTO/body、query/header/cookie/tenant claim 与批量集合提取对象消费点（禁仅以 URL 路径参数判断），再从命中 sink 反向追溯至真实入口并锚定 accepted `interface_inventory`。
2. **状态严谨区分**：尚未读实现记 `unresolved`/`not_analyzed`（禁伪装 `static_unknown`）；实读后因外部/不可读载体受阻记 `static_unknown`（不可读载体**禁判 `refuted`**）；确无同权属主边界写 `class_state="no_object_boundary"` + `result="not_applicable"`（禁把有效归属控制写成不适用）。
3. **返工与可复用索引**：返工优先复用宿主指派前序制品与 retry feedback，保留既有有效点；按源文件/实现类分组，必要时在 `work-{session_id}/` 建一次源索引复用，多行分析脚本落盘执行。

### 2. 三轴值域（本档自造码，禁跨档裸引）

每点落 3 格+1 结论（带 `file:line`/`config_key`，缺格即待定）：
- `SRC`：**6**——`SRC1` 查询/body | `SRC2` 路径段 | `SRC3` header/cookie | `SRC4` 会话派生 | `SRC5` 二阶存储值 | `SRC6` 能力令牌/句柄。
- `BND`：**5**——`BND1` 用户/账户列 | `BND2` 租户/域 | `BND3` 组/项目成员 | `BND4` 无同权属主维度（`not_applicable`） | `BND5` 属主服务端派生。
- `HOP`：**5**——`HOP1` handler 内联 | `HOP2` 具名策略函数 | `HOP3` 声明式/Filter | `HOP4` 查询作用域化（键取会话） | `HOP5` 全路径无归属校验。
- 结论：`candidate` | `refuted`（必带 `falsify_by`+行号） | `unresolved`（写缺哪格与 `makeup_owner`）。

### 3. 归属校验合格线（g1）与 Sink-Anchored `reverse_trace`（§3A）

找到权限检查 ≠ 找到归属校验。合格四件：① 校验函数名+定义行+调用行；② 属主键取自 `SRC4`（会话）而非 `SRC1–SRC3`；③ 校验键与消费键为**同一对象标识**；④ 否定分支的拒绝态证据。判 `refuted` 前必过**安全包装三问**（类型/批量参数逃逸、二阶存储回读、内部高权落差）。
每个 `candidate`/`refuted` 点须让机器复算 `reverse_trace`：首跳必锚定 `point.json` 声明的真实 `sink.location`（禁通用 filter/annotation 起跳）；`candidate` 设 `stop_state="entry"` 追回 accepted baseline 入口；`refuted` 设 `stop_state="blocked"` 经 `refuted_points` 给出归属校验+拒绝分支两跳证据。

### 4. 覆盖矩阵与对账（g3）

统一使用 `common/scripts/package_static_audit.py` 生成 `coverage_matrix.csv`、`coverage_reconciliation.json` 与 `analysis_report.md`（禁手拼 CSV）。`coverage_reconciliation.json` 记清 `baseline_key`/锚点、8 个 `semantic_unit` 闭合计数、共享分组等价条件与 `gaps`；0 命中须给作用域与阳性对照，禁把未覆盖写成否证。

### 5. `verification_spec` 四必答（g4）、定档与停止

四必答：① **同权级、不同属主**双对照身份（禁匿名）；② 对方对象 ID 获取路径（静态不可定写「待运行实例证据」交 `dynamic_prober`）；③ 预期响应差；④ 留待实测项（含批量逐项校验）。纯静态置信 `<= med`，`confirmed` 归 `review_attack_validator`。
定档：到达错 handler 归 `vuln_route_bypass`；跨角色下放归 `vuln_authz_vertical`；未认证端点归 `auth_auditor`。`open_items` 三枚：`NEED_RESTORATION`（`packing|encryption|obfuscation`）、`NEED_EXTRACTION`、`NEED_SECOND_MEANS`；`Delivery.status` 取 `complete|partial|blocked`（禁 `achieved`）；`stop_reason` 六值：`budget_exhausted|frontier_stalled|evidence_unavailable|out_of_task_scope|operator_halt|rework_superseded`。
