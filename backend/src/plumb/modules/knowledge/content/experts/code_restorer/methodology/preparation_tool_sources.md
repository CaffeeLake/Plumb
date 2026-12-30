---
title: "还原工具与下载源矩阵"
doc_class: "methodology"
owner: "code_restorer"
must_read: false
source: {kind: "manual", ref: "plumb/scripts/install_preparation_tools.sh#sources", at: "2026-12-21"}
annex: []
constraints:
  applies_to:
    - {kind: "expert_class", match: "eq:E"}
    - {kind: "stage", match: "eq:S4"}
    - {kind: "stage", match: "eq:S10"}
  not_applies:
    - {kind: "expert_class", match: "eq:A"}
  prerequisites:
    - "运行时/语言已初步判定"
  stop_conditions:
    - "按需官方源获取仍因离线/网络受限失败或尚无成熟开源工具 -> 落盘 Tier-2 确定性结构化 IR，并记录 capability_missing 与管理员离线分发建议"
  neighbor_boundary: "code_restorer=路线选择、按需隔离获取成熟开源还原工具与覆盖裁决 | deployment_engineer=环境部署 | runner/kernel=受信工具执行"
evidence_required: ["runtime", "tool_version", "capability_state"]
validity: {as_of: "2026-12-21", review_by: "2027-06-21"}
---

## 正文

- 无“全语言通用反编译器”；优先复用实验机预装与目标运行态工具。**遇到缺工具或版本不兼容时，允许 `code_restorer` 从官方源/包仓库按需下载或安装成熟开源还原工具至隔离目录 `$PLUMB_SESSION_WORK/tools/`**（记录工具名、版本与来源 URL，不污染全局系统与目标容器）。仅当处于离线/网络受限环境、或大型重型工具下载失败时，回退至**管理员离线分发**（按固定版本 + SHA-256 预置），并先用目标原生解析器/官方工具落盘 Tier-2 确定性结构化 IR；结果按 `restoration-coverage/v3` 交付。

| 运行时 / 语言 | 目标 / 动作 | 工具 / 版本 | 下载源 / 备源 | 边界说明 |
| --- | --- | --- | --- | --- |
| Java .class / JAR | 源代码级 Java 重建（`cfr`） | CFR 0.152 | `repo1.maven.org` / `repo.maven.apache.org` | 递归拆出嵌套 WAR/JAR 后并发反编译 |
| .NET .dll / .exe | 源代码级 C# 重建（`ilspy`） | ILSpy 9.1.0.7988（.NET 8） | `api.nuget.org` / `globalcdn.nuget.org` | 跳过标准框架运行库 |
| Python bytecode | `.pyc` 反编译 | uncompyle6 3.9.3 / pycdc / 对应版本开源反编译器 | `files.pythonhosted.org` / 官方仓库 | 缺适配版本时按需隔离获取；仍不支持则落盘 Tier-2 确定性 IR + `unresolved` |
| JavaScript / minified bundle | SourceMap + 反混淆 | webcrack 2.16.0 | `registry.npmjs.org` | 无 `sourcesContent` 禁臆造原名 |
| Electron ASAR | ASAR 解包 | `@electron/asar` 4.3.2 | `registry.npmjs.org` | 先解包再按子载体还原 |
| Native PE / ELF / Mach-O / Go / Rust / C / C++ | 符号 + 反汇编 + 伪代码 | Ghidra 12.2 / REA / exe-reverse | `https://github.com/NationalSecurityAgency/ghidra/releases/download/Ghidra_12.2_build/ghidra_12.2_PUBLIC_20261016.zip` | 离线/受限环境需**管理员离线分发**，**不承诺还原成原始源码** |
