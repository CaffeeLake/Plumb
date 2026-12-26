---
title: "攻击链构造误判与防刷漏洞自查"
doc_class: "pitfall"
owner: "chain_analyst"
must_read: true
source: {kind: "manual", ref: "条件↔能力自由组合 + 反刷漏洞 + 轻量交付踩坑沉淀（2026-12-01）", at: "2026-12-01"}
annex: []
constraints:
  applies_to:
    - {kind: "expert_class", match: "eq:A"}
    - {kind: "stage", match: "eq:S15"}
  misjudge_signals:
    - "刷漏洞：把同一根因按不同命令载荷、同类端点或中间步骤拆成多条链"
    - "遇 CSRF/前置对象/格式偏差/无回显不查源码日志排障就直接放弃"
    - "死板套模板或强走空家族目录，忽略真实利用条件自由组合"
    - "未在授权 lab 端到端实跑就标 complete 或写入 chains/"
    - "把出厂初始密码、标准首登改密或默认关闭认证+原生部署管理功能（无代码缺陷）误判为 unauth_rce"
    - "目录穿越/任意文件写只写普通目录 marker 就止步，未探测 Web 根目录/脚本落点或未先建基准父目录"
    - "把 CSRF/anti-CSRF/请求伪造拦截当终点"
    - "把已验 witness 当作消费者全集或唯一入口"
    - "回调或把组合边/链路验证外发给 dynamic_prober，而非内部闭环"
    - "把历史 runtime 快照直接当现境绑定，或为迎合旧证重启/篡改环境"
    - "交付膨胀：在 out-{session_id}/ 塞入 rounds/、families/ 占位目录或冗长日志"
    - "猜测 tool path/ID/offset 参数，或把 tool call 失败误当链路阻断"
  contrast_ref:
    - "experts/chain_analyst/methodology/investigation_protocol"
    - "experts/chain_analyst/techniques/applicability_matrix"
---

## 概述

交付前只核五件事：**是否充分结合利用条件自由组合、是否端到端实跑拿到非状态码 marker、是否严守根因独立绝不刷漏洞、产出是否极简分目录（`exploit.py` + `chain_summary.md`）、是否通过 `emit_chain_delivery.py` 校验。**

## 正文

### 通用误判与修正表（跨语言 / 跨框架 / 跨产品）

| 误判 | 表现 | 处置 |
|---|---|---|
| 刷漏洞拆链 | 同一根因换命令（`id`/`whoami`）、同一绕过配多个同类端点、或把 RCE 链的前置读/登步骤拆成独立链 | 严守根因独立性：仅当修复链 A 核心根因后链 B 仍能独立打通时才拆独立目录；同类受影响入口在 `chain_summary.md` 附注一行 |
| 机械排列组合即放弃 | 遇 CSRF、缺前置对象、请求报错或无回显时不主动排查根因，机械标 gap 放弃 | 发挥与 `dynamic_prober` 等价的排障能力：主动查源码、运行配置与容器日志，动态抓取 token/调用正常功能建态/修正格式/切无害侧信道盲测，在 `exploit.py` 内实跑通关 |
| 僵化套固定模板 | 只按固定家族列表机械填空，忽略动态已验漏洞的 `exploitation_conditions` 与跨层自由搭配 | 从所有 `active/ready` 原语的能力与前提反推，任意跳数自由匹配消解条件，优先闭环未授权 RCE |
| 纸面链冒充完整链 | 未在授权 lab 端到端跑通 `exploit.py` 就标 `chain_status=complete` 或写入 `chains/` | 只有实跑退码 0 且取得非状态码 marker 才入 `chains/` 与 `complete`；未打通只记 gap 或诚实标 `auth_rce` |
| 首登改密/默认关认证冒充未授权 | 用文档化初始密码、标准首登改密，或利用官方明文默认关闭全局认证（`security="none"`/`security.enabled=false`、`control_absent`）+ 原生预期部署/管理功能（无代码缺陷）标 `unauth_rce` | 执行**生产稳态生存测试**：三类均必标 `auth_rce`（默认关认证+原生管理部署须在 `notes` 记 `by_design_default_unsecured`），禁标 `unauth_rce`；仅隐藏后门、不可轮换密钥或真实绕过可作 `unauth_rce` 链头 |
| 写文件原语止步普通 marker | 台账有路径穿越/任意文件写/上传类 `DYNAMIC_EXISTS` 原语，仅写普通目录 marker 或遇中间目录不存在报错即放弃 | 主动查运行态 Web 根目录（`webapp/`、`webapps/` 等）、服务配置或脚本目录，实测跨级穿越写入无害可执行探针（如 `.jsp`/脚本）并验证 HTTP 触发执行；若中间基准目录未创建导致 `../../` 报不存在，先发一次正常良性请求建出基准目录再发穿越请求 |
| 回调外发验证 | 在攻击链阶段把组合边、CSRF 消解或链路验证甩回 `dynamic_prober` | 全部链路验证均在 `chain_analyst` 内部直接在授权 lab 自测闭环，不再回调 `dynamic_prober`；确实无法闭环时如实登记 gap 收口 |
| CSRF 变终点 | 遇到 CSRF/anti-CSRF/Origin/Referer/nonce 拦截即停止 | 按 `csrf_control_resolution` 在端到端脚本内动态消解并取实跑证据；未验前保持 gap，禁假设已绕过 |
| witness 等于全境 | 把接口 A 上的成功自动外推到接口 B | 先建立 primitive binding；比较访问链、派发链、请求形态、目标绑定和后续控制 |
| 历史快照当现境 | registry 原语直接外推到当前实例，未比较 immutable binding fields | 先比较 expected/observed runtime binding；不一致记 `runtime_snapshot_mismatch`，保持候选或 gap 交验证 owner |
| 环境重建追旧证 | 重启、重建或篡改 runtime 只为复现旧 snapshot | 冻结当前 runtime binding；只做必要单次对照，记录精确 mismatch 后停止 |
| 交付膨胀混入过程 | `out-{session_id}/` 出现 `rounds/`、`families/` 占位目录或几十个中间文件 | 过程草稿留私有 `work/`；交付目录仅保留 `chain_index.csv`、`attack_chain_report.md` 与已跑通的 `chains/<chain_id>/{exploit.py,chain_summary.md}` |
| 工具参数凭猜测 | 未用 read_action 或返回分页而自造参数/路径，把 call 失败当不可达 | 使用宿主返回引用和 `next_offset`；最多一次 schema 确认后更正，否则登记 input/tool gap |
