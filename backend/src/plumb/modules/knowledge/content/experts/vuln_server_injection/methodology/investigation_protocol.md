---
title: "服务端其他注入：定档、清点、覆盖矩阵与字符集分析规程"
doc_class: "methodology"
owner: "vuln_server_injection"
must_read: true
source: {kind: "manual", ref: "config-injection-methodology.md:7,22-30,62-121,179-197 · sink-taxonomy §D/F/J:148,160-161,197,205-207,307,316-321 · catalog:94,104,160,165,172 · contracts §3,§4.5:123,137 · 长表见 annex", at: "2026-10-18"}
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
    - "源码 workdir 可 grep(read-only)、台账本类行可读;deny-by-default -> 错误回显非本档输入"
  stop_conditions:
    - "墙不可读->blocked＋NEED_RESTORATION＋墙类型三值;内层未解出->partial＋NEED_EXTRACTION;缺二次复验->partial＋NEED_SECOND_MEANS"
    - "污点源/构造点/字符集判不出->报告覆盖 partial + open_items/gaps（顶层 Delivery.status=complete）；0 命中且 7 单元复算闭合->报告覆盖 complete、顶层 Delivery.status=complete；核心源码不可读->blocked"
  neighbor_boundary: "vuln_sqli(SQL/NoSQL,三处交界见其规程篇§8)|vuln_code_exec(字符串进命令/代码/模板解释器)|vuln_deserialization(线格式)|vuln_object_injection(原型污染/绑定)|vuln_xxe_xml(XML tag-breakout)|vuln_http_protocol(双端解析/走私)|dynamic_prober·review_attack_validator·chain_analyst|kernel·conductor(派单仲裁)|本档=值→语法meta边界注入八族"
evidence_required:
  - "sink_row_ref（file:line 或 config_key）"
  - "taint_path（源→净化→构造点逐跳行号，含净化那一跳）"
  - "reverse_trace（sink→source 反向链，终态=entry|unreachable|blocked|static_unknown）"
  - "charset_analysis（§4 meta charset＋净化是否覆盖）"
  - "verification_spec（§6 四必答，交 dynamic_prober）"
  - "coverage_statement（§3 八族矩阵＋0命中两件套）"
  - "baseline_provenance（§3A accepted attack_surface/interface_inventory 来源）"
  - "coverage_reconciliation（§3A B/M 身份差集与非接口面 ledger）"
---

## 概述

适用：`vuln_server_injection`（E 类，`semantic_unit` 专家）清点**服务端「值变指令」配置与非 SQL/非 OS 解释器注入**；交付 7 语义单元覆盖矩阵、sink→source `reverse_trace`、字符集分析与交验规格。不适用：SQL/NoSQL→`vuln_sqli`、OS 命令与 SSTI/EL 执行→`vuln_code_exec`、反序列化/原型污染→`vuln_deserialization`/`vuln_object_injection`、XML→`vuln_xxe_xml`、HTTP 走私→`vuln_http_protocol`。

## 下一跳

- [适用性矩阵](../techniques/applicability_matrix.md) | [已知误判](../pitfalls/known_misjudgments.md) | [书架地图](../overview.md) | [阅读协议](../common/discipline/reading_protocol.md)

## 正文

`[K]`（kernel/wrapper）：派单、门禁、rework、冲突标记（`conductor` 仲裁）与熔断执行（`ops_fleet_engineer`）。`[本]`：只读观测 + 写 evidence/delivery；禁发包/重放/写 KB/自记 `achieved`/跨类裁决。

### 1. 定档判据与语义单元
凡「值跨宿主语法 meta 边界」且非 SQL/OS 命令/反序列化线格式归本档（根因=「值变指令」，writer 当字面、parser 当 meta）。7 冻结语义单元（`si01..si07`，对应原八族清点面）：`si01` 环境变量/运行时、`si02` 服务端配置文件指令、`si03` 客户端连接串/DSN/CLI 选项、`si04` JNDI 查找、`si05` LDAP Filter/DN、`si06` XPath/XQuery、`si07` CRLF/HTTP 头/SMTP/高危日志消费者。纯 SSTI/SpEL/OGNL/EL 执行归 `vuln_code_exec`（同位置多类双类申报，见 §7）。

### 2. 清点规程与逐点申报
按单元对全量还原源码、配置与 `src/_ir/` 确定性 IR 子树做 sink-first 批扫（grep 签名见 annex §2），每条 `sink_row_ref` 记 `file:line`（或 `config_key`+write path）+ 值来源 + 净化函数或 0 命中。`findings.kind=vuln-server-injection`（连字符）；候选取六件套（`point_id`=族+入口+sink+charset+变体；LDAP filter/DN、reload、日志消费者均拆点），并标明 `Requires → Provides → StateCarrier`（认证绕过/敏感枚举/出站拉取/二阶配置污染）。

### 3. 语义覆盖、基线 Provenance 与反向链（对齐 `vuln_per_point_audit.md` & `vuln_static_audit_gate.md`）
本专家为 `static_audit_coverage.unit=semantic_unit` 专家，覆盖主体为目录冻结的 `si01..si07`（7 单元每项在 `coverage_matrix.csv` 有且仅有一条闭环行），不把接口清单总行数当覆盖分母：
- **基线 Provenance**：从宿主绑定的 `materials/index.json` 读取 `status=available` 的 accepted `interface_inventory`（及工单冻结的 `assigned_baseline_identities` provenance anchor）；如注入可选 `attack_surface` 仅作组件/信任域语义补充。
- **Sink-First 全库批扫 + 反向追溯**：先对全量还原源码、配置、`src/_ir/` 确定性 IR 子树及非接口/延迟触发面执行 sink-first 批扫，再从每个命中 sink 逐跳反向追溯（`reverse_trace`）构造、封装、调用者直至真实入口并锚定到 accepted `interface_inventory` provenance。反向链不得停在 handler/facade/service/DAO/注解/setter，终态必为 `entry|unreachable|blocked|static_unknown` 且与正向 `taint_path` 一致；无法映射基线记 `unmapped_baseline_gap` 并交 `surface_mapper`/`api_extractor`。
- **非接口面与 0 命中**：自定义 TCP/UDP、IPC/socket、scheduler/job/queue、配置导入/restore 等入非接口 ledger。结论值域 `candidate|refuted|not_applicable|unresolved`；判真实汇点 `refuted` 前必过安全包装三问（非字符串/复合/编码逃逸、持久化二阶回读落差、内部执行身份提权），附 `falsify_by`+行号；`0` 命中必附阳性对照与作用域声明；截断/未还原活跃载体只能 `unresolved/gap`。
- **三件套对账**：`coverage_matrix.csv` 按 `vuln-static-audit/v1` 表头经确定性脚本生成；`coverage_reconciliation.json` 独立复算 B/M 差集、traces、groups（强等效且成员三方字面一致）、gaps 与 `declared_summary`；`analysis_report.md` 顶层结论块与 JSON 严格一致。

### 4. 字符集分析与值变指令二阶回溯
逐 sink 判定宿主 **meta charset** 并核查净化函数（定义行或 0 命中）是否全覆盖：LDAP **Filter**（RFC2254 `\ * ( ) NUL`）与 **DN**（RFC2253 `\ # + < > , ; " =`+首尾空格）为两套字符集，缺一即漏；黑名单只滤 `\n` 漏 `\r` 属未覆盖；判不出记 `unresolved`。污点源覆 HTTP、上传文件名、DB 二阶值、队列与配置 import/restore；不可控源（硬编码/纯 int/`uniqid()`）排伪；二阶配置须核查 reload/restart/restore 重解析触发路径。

### 5. `verification_spec`（交 `dynamic_prober`）
四必答：① 输入形态（入口+字段+含编码态 payload）；② 预期差异（报错/结果形/新增响应头或日志行/OOB 外带）；③ 良性对照与消费者确证；④ 标「待运行实例证据」移交 `dynamic_prober`（引擎/容器是否实际解析 meta 字符）。

### 6. 状态、停止与双类申报
缺口 token 仅用 `NEED_RESTORATION`（`packing|encryption|obfuscation`）、`NEED_EXTRACTION`、`NEED_SECOND_MEANS`。顶层 `Delivery.status` 填 `complete|partial|blocked`（禁自封 `achieved`）；`stop_reason` 仅 `budget_exhausted|frontier_stalled|evidence_unavailable|out_of_task_scope|operator_halt|rework_superseded`。同位置多类照常双类申报交 `conductor` 仲裁；跨类多跳链（如日志 poison→LFI/JNDI→RCE）交 `chain_analyst`。
