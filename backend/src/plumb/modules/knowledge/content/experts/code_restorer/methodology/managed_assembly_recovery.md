---
title: ".NET 托管程序集还原要点"
doc_class: "methodology"
owner: "code_restorer"
must_read: false
source: {kind: "manual", ref: ".NET managed assembly restoration via ILSpy (restoration-coverage/v3)", at: "2026-12-21"}
annex: []
constraints:
  applies_to:
    - {kind: "expert_class", match: "eq:E"}
    - {kind: "stage", match: "eq:S4"}
    - {kind: "stage", match: "eq:S10"}
  not_applies:
    - {kind: "expert_class", match: "eq:A"}
  prerequisites:
    - "目标含 .NET 托管 .dll/.exe 或 .nupkg 制品"
  stop_conditions:
    - "缺失 ILSpy 且离线无法从官方源隔离获取 -> 落盘确定性 IL/元数据 IR 并报 unresolved + capability_missing，禁手写伪源码"
  neighbor_boundary: "code_restorer=.NET 托管程序集还原 | vuln_*=消费还原后的 C# 源码树"
evidence_required: ["source_root_abs", "carrier_closure"]
validity: {as_of: "2026-12-21", review_by: "2027-06-21"}
---

## 正文

- 先建立 planned-type/assembly inventory，按 SHA-256 去重并跳过未修改的 `.NET shared framework`（`standard_runtime_out_of_scope`），调用受信 `ILSpy 9.1.0.7988`（`ilspycmd -p -o <out>`）并发恢复多文件 C# 工程树。
- 覆盖与交付遵循 `restoration-coverage/v3`；若缺 `ilspycmd`，优先从官方 NuGet/GitHub Releases 按需隔离安装至 `$PLUMB_SESSION_WORK/tools/`；若网络受限或无可替代工具，用确定性元数据/IL 提取落盘 `src/_ir/` 并如实报 `unresolved` + `capability_missing`，严禁凭符号猜测手写伪源码。
