---
title: "全量接口收集通用误判与踩坑自查"
doc_class: "pitfall"
owner: "api_extractor"
must_read: true
source: {kind: "manual", ref: "跨语言/跨框架真实执行 trace 复盘沉淀（2026-12-01）", at: "2026-12-01"}
annex: ["known_misjudgments__case_law.md"]
constraints:
  applies_to:
    - {kind: "expert_class", match: "eq:A"}
    - {kind: "stage", match: "eq:S9"}
  misjudge_signals:
    - "未落盘分片 CSV 与实跑 shard_and_verify_interfaces.py 即手写空气 interface_location.json"
    - "仅提 1 个小样本 HTTP 分片就以 coverage_state=partial 收口，未完成四源多协议广度提取"
    - "反复调用 plumb_lab_process 撞上限或滥发 prerequisite_request 致 stale，不用 plumb_lab_run 批抽"
    - "仍有未盘点活跃模块或上游未还原 P1 主载体未做 IR/元数据批抽时误标 coverage_state=complete"
    - "只枚举单一热点前缀，漏掉独立认证域/兄弟管理子应用或忽略具产品语义的 internal_trust_surface"
    - "只扫反编译树，遗漏运行环境生效配置、部署包契约与未还原载体"
    - "未核对已部署环境的进程、监听端口、反代路由与激活模块清单"
    - "发现 Handler/Action/RPC/SOAP 代码后因缺挂载配置就整块弃抽进 open_gaps"
    - "死磕个别接口的 TLS/网关/Auth 属性，放任大批业务组件未展开"
    - "把纯 bind/TLS/auth 未知当路由枚举 partial，诱发反复返工"
    - "高信号协议家族检索命中多但分片 CSV 对应为 0 行且未复核"
    - "对授权只读归档反复发单文件 prerequisite_request 致调度空转"
    - "因 coverage_state=partial 误将顶层 Delivery.status 写 partial，或复用旧 artifact_ref"
    - "把预扫描脚本命中当完整接口宇宙，未核查零命中一方组件与客户端差集"
    - "深挖无产品语义的本地支撑面，或把静态图片/帮助文件计入 API"
    - "Servlet/DI/OSGi 注册记录仅留带显式 servlet_ref 条目，静默丢弃其余未解析 handler"
    - "将 *.jsp/*.jspx/*.do/*.action/*.aspx/*.php 等动态服务端页面按静态文件整批排除"
    - "component_progress.json 缺逐组件扫描状态致校验空转"
  contrast_ref:
    - "experts/api_extractor/methodology/investigation_protocol"
    - "experts/api_extractor/methodology/framework_first_route_discovery"
---

## 概述

交付前只核五件事：**四源是否读全（运行态生效配置 ∪ 部署包契约 ∪ 还原源码 ∪ 未还原载体元数据）、高信号家族有无零产出、是否广度优先、分片 CSV 是否机器验过、交付状态与暂存引用是否零失误。**

## 正文

### 通用踩坑与修正表（跨语言 / 跨框架 / 跨产品）

| 踩坑类型 | 典型表现 | 根因与危害 | 通用修正动作 |
|---|---|---|---|
| **1. 单源盲区** | 只扫 `restored_code/src`，忽略部署包与运行环境 | 缺失配置/契约（XML/YAML/WSDL/Proto/网关）及未还原载体，误把局部当全产品 | 先对齐“运行环境 ∪ 部署包 ∪ 还原源码”；全扫配置/契约并在 `work/` 批抽未还原一方载体元数据 |
| **2. 脱离运行态真值** | 只看离线代码，不查运行容器进程、端口、生效配置与激活模块 | 动态渲染的网关 `location`、监听端口与激活插件在静态源码中不存在 | 开局 3 分钟只读查进程、监听端口、生效配置与激活模块（不发目标请求、不 dump 凭据） |
| **3. 缺挂载即整块弃抽** | 搜到成批 Handler/Action/RPC/SOAP 类，缺外层挂载配置即整体丢 `open_gaps` | 上百真实操作漏出接口分母，下游失去入口定位 | 先查运行态与部署包补齐前缀；仍未知则以 `unresolved_prefix:<handler_or_action>` 全量入表 |
| **4. 属性深挖代广度** | 耗 20–30 分钟深挖个别接口 TLS/Auth，放任大批组件未抽 | 投入产出倒挂，局部属性掩盖业务接口漏提 | **严格广度优先**：单点 TLS/Auth ≤2 分钟，未知填 `unknown`；纯属性未知不标枚举 `partial` |
| **5. 高信号家族零产出** | 检索大量命中 SOAP/WS/gRPC/GraphQL/RPC，但 CSV 为 0 行 | 被早期 REST 类锚定，遗漏整块协议族 | 交付前必做**四向反查**：端口/网关对照、零接口组件复查、高信号零产出复查、前端/SDK/契约差集 |
| **6. 滥发前置请求** | 对授权只读归档逐文件发 `plumb_prerequisite_request` | 触发 `stale`、工单替换与空转 | 授权材料在 `work/` 用脚本原地读取；仅材料不在授权范围或缺必备工具才发前置请求 |
| **7. 交付状态与暂存错** | `coverage_state=partial` 误写 `Delivery.status=partial`；重复 submit；复用旧 `staged-artifact-*`；拼未定义 `$PLUMB_SESSION_ROOT` | 机械门禁反复打回 | 顶层 `Delivery.status` 写 `complete`；定稿只提交**一次** `interface_location.json`（返工须新暂存）；脚本用 `plumb_lab_stage_capability` 的 `remote_path` |
| **8. 脚本锚定与噪声** | 把预扫描器当封闭分母，或深挖无语义本地支撑面/静态图片 | 漏约定路由/自研分发表，或耗费预算在噪声上 | 读核心分派器自写批抽脚本；无产品语义本地非 HTTP/WS 支撑面按 `local_support_transport_out_of_scope` 排除；静态只留一条规则 |
| **9. 忽略上下文与大包** | 整包 `tar -xOf \| grep -a`，把大 CSV 塞上下文或向 `interface_location.json` 塞明细 | 撑爆上下文或触发 O(1) 门禁拒收 | 先列成员按需只读提取；大文件留 `work/`；每 30 条一 CSV，控制面只交 ~400B `interface_location.json` |
| **10. 空气指针与小样本** | 0 次 lab 执行手写空气 `interface_location.json`，或交单 30 行样本敷衍 | 下游无真实 CSV 或丢 95%+ 攻击面 | 必实跑 `shard_and_verify_interfaces.py --component-progress work/component_progress.json` 并填回执 ID 进 `evidence_refs`；未覆盖活跃模块禁标 `complete` |
| **11. 受限搜索循环** | 反复 `plumb_lab_process` 撞上限或发 `prerequisite_request` 致 `stale` | 耗光时间零产出 | 只读探查与批抽一律直接用 `plumb_lab_run` 写 Python 脚本一次跑完 |
| **12. 过度筛选与动态页误排** | 仅留带 `servlet_ref` 注册；把 `*.jsp`/`*.do`/`*.aspx`/`*.php` 当静态排除；进度缺 `status` | 核心面大幅缩水且校验空转 | 缺 handler 留 `unresolved_handler:<registrar_or_path>`；动态页禁当静态排除；用 `components[].status` + `work/exclusion_summary.json` 过校验 |
| **13. 信任域遮蔽与忽视上游未还原主栈** | 只枚举单一热点前缀（如主应用 `/api`）便标 `complete`，漏独立登录域子应用/管理面，或忽视上游 `code_restorer` 大量 P1 `unresolved` 载体与 `src/_ir/` | 高危子系统与 N 阶内网跳板在入口阶段隐身 | `component_progress.json` 须按独立进程/应用前缀/认证域拆独立活跃项；CSV `notes` 标 `trust_domain` 与具控制语义的 `internal_trust_surface`；上游 P1 未还原载体未做 IR/元数据批抽前严禁标 `coverage_state=complete` |
