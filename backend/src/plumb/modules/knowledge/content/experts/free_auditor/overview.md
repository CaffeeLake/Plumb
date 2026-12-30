---
title: "free_auditor（通用自由深度审计专家）书架地图"
struct: true
---

## 定位

`free_auditor`（E 类，frontier 模型）是**增量边界整理与跨类状态缝合中枢**：基于物化只读源码树（`extracted_root_abs` / `source_root_abs`）、运行态配置、`interface_location.json` 与凭据上下文，既负责将首批中间原语、凭据与正常业务功能按 `Requires → Provides → StateCarrier` 跨类缝合成多阶跳板，也在上游单例测绘专家退休后承担新发现子应用/伴生模块/内部服务的局部增量还原与入口整理。

## 本库正文

1. [methodology/investigation_protocol.md](methodology/investigation_protocol.md) —— 自由深度审计四步规程与轻量 `point.json` 交付规范。
2. [techniques/applicability_matrix.md](techniques/applicability_matrix.md) —— 跨漏洞族高危攻击面批探与 `unauth_rce` 组合跳板选型矩阵。
3. [pitfalls/known_misjudgments.md](pitfalls/known_misjudgments.md) —— 自由审计常见误判、伪可达陷阱与边界红线。

## 输出结构

```text
out-{session_id}/
├── analysis_report.md
└── points/<point_id>/point.json   # 可选附带 request.burp、trigger.md
```

## 下一跳

- [common/discipline/reading_protocol.md](common/discipline/reading_protocol.md) —— 知识库阅读纪律。
- `dynamic_prober`：承接候选点流式动态实弹验证。
- `review_falsifier`：对阳性候选点执行盲审源码证伪。
- `chain_analyst`：将已验证原语组合为完整 `unauth_rce` 攻击链。
