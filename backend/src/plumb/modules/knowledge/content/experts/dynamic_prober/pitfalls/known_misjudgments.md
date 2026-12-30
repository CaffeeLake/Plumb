---
title: "dynamic_prober 轻量验证误判自查"
doc_class: "pitfall"
owner: "dynamic_prober"
must_read: true
source: {kind: "manual", ref: "dynamic-verifier/v2 + obstacle-solving pitfalls", at: "2026-12-01"}
constraints:
  applies_to: [{kind: "expert_class", match: "eq:A"}, {kind: "stage", match: "eq:S11"}]
  misjudge_signals:
    - "把 CSRF/anti-CSRF/request-forgery 控制拦截当作终点"
    - "首包 400/401/403/302 或缺少登录/前置对象就直接判漏洞不存在"
    - "仅凭 302/403/404/500 状态码差异就把候选写成 exists"
    - "未实测复现脚本或未核对 repro_script_path 存在性就直接交付"
    - "控制面交付附带 CSV、大报告、runlog 或脚本正文导致交付膨胀或格式打回"
    - "把 inconclusive 写成 exists，或把空数组外推为产品整体无漏洞"
    - "测 Web/HTTP 候选前先通读媒体解码/原生二进制/JS 引擎等异构栈文档，或分段翻读 emit_dynamic_result.py 源码"
    - "遇到有据证实 404/未挂载的候选死磕至 0 产物退出，不写 non_positive_outcomes.jsonl 也不跑 emit_dynamic_result.py"
    - "把登录、抓 CSRF、三态发包和日志回查拆成几十次零散单条 curl"
    - "在 authenticated_baseline 自身为 302/404 且候选已脱离未认证登录壳时，未展开验证已知接口清单就直接将 vuln_route_bypass 规则判为 refuted"
    - "认证对照组自身返回 401/403/auth=false/Unauthorized 连目标处理器都未到达，却因正常包与注入包响应一致直接将候选判为 not_reproduced 或 refuted"
    - "在 non_positive_outcomes.jsonl 中捎带写入本工单未分配或本会话未真实探测的历史 point_id，污染或洗空全局漏洞账本"
    - "未尝试产品原生工作流建态、也无 host-observation-* 硬边界回执，就将缺测试对象/低权账号/可获取令牌或配置的候选草率标为 condition_blocked"
  contrast_ref:
    - "experts/dynamic_prober/methodology/investigation_protocol"
    - "experts/dynamic_prober/methodology/csrf_control_verification"
---

## 概述

交付前只核五件事：**非卡点障碍是否真排查过、每个 `exists` 是否有非状态码 marker 与三对照、每条 `repro_script_path` 是否真实跑通、是否标清 `exploitation_conditions`、控制面是否只交唯一紧凑的 `dynamic_verification_result.json`。**

## 正文

### 通用误判与修正表（跨语言 / 跨框架 / 跨产品）

| 误判类型 | 典型表现 | 通用修正动作 |
|---|---|---|
| CSRF 变终点 | 把 CSRF/anti-CSRF 拦截当终点直接判 blocked 或 `not_exists` | 按 `csrf_control_verification` 动态提取 token 或测消解通道继续实测，成功后记 `exploitation_conditions` |
| 控制拍脑 | 不测三对照或只看 403/302/404/500 状态码差判 `exists` 或 `bypassed` | 完成 `baseline`/`candidate`/`negative` 三对照并取非状态码 marker；无 marker 不入 `verified_vulnerabilities[]`，禁声明 `bypassed` |
| 日志失真 | 缺原始证据或写入未跑通的假 `repro_script_path` | 留 `ev:` 回执，实跑 `out/repro/<point_id>.py` 退码 0，交付前跑 `emit_dynamic_result.py` 校验 |
| **首包即放弃** | 静态示例因缺登录/对象 ID/路径偏差或无回显失败即放弃 | 用 `work/session_helper.py` 建态、补对象、对齐端口路径或切无害侧信道盲测（文件/日志/回调），单点最多 3 轮 |
| **路由绕过遇 500/400 误判** | `baseline`/`negative` 被鉴权拦截，`candidate` 返 `500`/`400` 未查日志即判 `not_exists` | `500`/`400` 是已穿门触达受保护 handler 的高价值信号：查服务端日志堆栈，修合法只读参数或换同域只读端点拿非状态码证据再定论 |
| **示例靶标失效证伪规则（`vuln_route_bypass`）** | 示例路径依赖向导态或 404（`authenticated_baseline` 亦为 302/404），`candidate_transformed` 已脱离登录壳却直接判规则 `refuted` | 严禁以死示例否决整条规则：写受控脚本按 `route_bypass_method` 对 `RouteRegistry` 跨前缀分批只读验证并落盘可访问列表；证实打通 `>=1` 个受保护接口（非状态码证据）即判 `exists` |
| **忽略利用条件** | 需登录/仅本地 `127.0.0.1`/需 Token 的真洞被丢弃或漏标前提 | 合理前置下可复现真洞保留为 `exists`，在 `exploitation_conditions` 如实标注 |
| **交付膨胀或越界** | 控制面附带 CSV/报告/runlog/脚本正文；增删分母；空结果写成无漏洞 | 唯一交付 `dynamic_verification_result.json`；脚本留 `out/repro/`；缺输入记 limitation；空数组固定写 `no dynamically reproduced audited vulnerability` |
| **开局读异构栈或源码** | 测 Web 前通读媒体/原生/JS 引擎文档或翻 `emit_dynamic_result.py` 源码 | 开局仅读 `taskpack.json`、`_port_manifest.json`、`deployment_result.json` 与 `point.json`；异构栈按需加载，格式跑 `--print-schema` |
| **404 死磕 0 产物退出** | 有据证实 404/未挂载后空耗，不写 `non_positive_outcomes.jsonl` 也不跑 `emit_dynamic_result.py` | 排障 2–3 轮确认后即写 `non_positive_outcomes.jsonl`，必跑 `emit_dynamic_result.py` 正常结单（仅核心实例不可达才报 `runtime_prerequisite_gaps`） |
| **零散单条 `curl`** | 登录、抓 CSRF、三对照与查日志拆成几十条零散命令 | 封装进 `$PLUMB_SESSION_WORK/probe_<point_id>.py`（复用 `session_helper.py`），1–2 次 `plumb_lab_run` 完成 |
| **未过鉴权误杀真洞（到达性公理）** | 认证基线返 `401`/`403`/登录跳转/`auth=false`/`Unauthorized`，因良性与注入响应一致判 `not_reproduced`/`refuted` | 未过鉴权即未到达处理器，不可证伪！先查独立认证域凭据；仍缺合法会话时**强制判 `condition_blocked`** 并标缺失认证域，严禁判 `not_reproduced`/`refuted` |
| **越界污染账本（作用域隔离）** | `non_positive_outcomes.jsonl` 捎带写入未分配或历史已验 `point_id` | `--outcomes-jsonl` 仅允许写入**本工单 TaskPack 分配且本会话实测留存 `host-observation-*` 回执**的 `point_id` |
| **滥用 `condition_blocked` 规避建态** | 缺测试记录/文件/对象、重置或导出令牌、普通低权账号或当前可达配置/密钥，未试原生建态即标 `condition_blocked` | 严格区分**真实外部/打包缺失**（未装可选模块/确无凭据的独立域）与**可原生合成前置**：后者必先走原生合法工作流建态再测（禁改源码/配置或自建端点，对齐 `premise_legality.md`）；仅实测遇硬边界并留存 `host-observation-*` 回执后方可标 `condition_blocked` |
