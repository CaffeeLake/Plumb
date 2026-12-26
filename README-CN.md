<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/banner-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="assets/banner-light.svg" />
    <img src="assets/banner-dark.svg" alt="Plumb — 自主多 Agent 漏洞研究编排与开源后训练轨迹" width="100%" />
  </picture>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache_2.0-blue.svg" alt="License" /></a>
  <a href="backend/pyproject.toml"><img src="https://img.shields.io/badge/Python-3.13%2B-3776AB.svg" alt="Python 3.13+" /></a>
  <a href="https://docs.superhuman.com/@plumb/plumb-official-documentation-chinese"><img src="https://img.shields.io/badge/Docs-%E4%B8%AD%E6%96%87%E6%95%99%E7%A8%8B-0A66C2.svg" alt="中文教程" /></a>
  <a href="https://docs.superhuman.com/@plumb/plumb-official-documentation-english"><img src="https://img.shields.io/badge/Docs-English-0A66C2.svg" alt="Docs (EN)" /></a>
  <a href="https://huggingface.co/datasets/PlumbDataset/plumb-reasoning-traces"><img src="https://img.shields.io/badge/%F0%9F%A4%97%20HF%20Dataset-SFT%20%26%20DPO%20Traces-FFD21E.svg" alt="Hugging Face Dataset" /></a>
  <a href="https://0day-rubbish.com/blog"><img src="https://img.shields.io/badge/Public_Disclosures-0day--rubbish.com-critical.svg" alt="Public Disclosures" /></a>
  <a href="https://t.me/+x0dcHrpKVqYwY2U1"><img src="https://img.shields.io/badge/Telegram-Join_Group-26A5E4.svg" alt="Telegram" /></a>
  <a href="https://discord.gg/r5wpaYuRA"><img src="https://img.shields.io/badge/Discord-Join_Server-5865F2.svg" alt="Discord" /></a>
</p>

<p align="center">
  <a href="README.md">English</a> · <strong>中文</strong> · <a href="https://docs.superhuman.com/@plumb/plumb-official-documentation-chinese">官方中文教程</a> · <a href="https://docs.superhuman.com/@plumb/plumb-official-documentation-english">Official Docs (EN)</a> · <a href="https://huggingface.co/datasets/PlumbDataset/plumb-reasoning-traces">🤗 开源 SFT/DPO 数据集</a>
</p>

> [!IMPORTANT]
> **授权防御研究与合规声明**：Plumb 是一款面向**授权安全测试、产品上线前自检与学术研究**的开源双用途安全研究编排框架，仅限对你拥有所有权或取得明确书面授权的软件制品，在**独立隔离私有实验环境**中使用。严禁针对未授权第三方资产或公网基础设施执行任何探测与利用操作。安全与合规联系通道见 [SECURITY.md](SECURITY.md)。

Plumb 是一个基于 Codex CLI 构建的多 Agent 开源漏洞研究编排系统，面向**授权范围内的闭源私有化部署软件**，全自动贯通独立环境真实部署、反编译还原、自纠错活体动态验证、可复现 PoC 固化以及**无损开源后训练轨迹导出**。

**真实产出成果**：基于 Plumb，我们已在闭源企业级软件与网络/工控设备上公开披露 **180+ 篇真实漏洞分析**（含 **15+ 已确认 CVE**、**120+ CVE 申请在途**，完整根因与复现 PoC 见 **[0day-rubbish.com/blog](https://0day-rubbish.com/blog)**），并**将单个 0-day 漏洞的端到端研究成本降低至 10 美元以内**。

## 全流程实战演示

<p align="center">
  <img src="assets/plumb-demo.gif" alt="Plumb 端到端自主漏洞研究与开源 SFT 轨迹导出全流程演示" width="100%" />
</p>

## 为什么选择 Plumb

与脆弱的静态规则扫描器或容易幻觉误报、狂烧 Token 的单 Agent 对话循环不同，Plumb 将**确定性宿主机编排内核（Python）**与**专业化安全推理专家**彻底解耦：

- **高自动化闭环（从自动部署直达可复现 PoC）**：在隔离实验机自动完成目标容器/虚拟机部署与端口健康校验，继而全自动推进代码提取、字节码/二进制反编译还原、多协议路由测绘、栈与特征匹配的并行审计、攻击链构造以及 PoC 与技术报告产出，无需人工逐步介入。
- **内建自我纠错与活体证伪机制**：静态候选绝不直接定性，必须经活体容器 A/B 对照实测；一旦假设被活体证伪，编排器自动回收算力并转向新的未验证攻击面。最终攻击链与 PoC 均需绑定宿主机观测与 SHA-256 证据回执，并经独立盲重放（`review_attack_validator`）或证伪复核（`review_falsifier`）验收，将误报压至最低。
- **低 Token 消耗的紧凑编排**：各阶段专家通过类型化产物总线交接精简结构化成果，而非在 Agent 之间无限堆积原始聊天上下文；受控会话窗口配合高命中率的前缀缓存复用，使数小时长程深度研究依然保持极低的 Token 成本。
- **全链路无损留痕与后训练数据导出**：完整持久化每一轮专家会话的思考过程、工具调用、证伪转向与门禁结果（`expert-trace/v1`），可直接清洗导出为去品牌化、开箱即训的 OpenAI/ChatML SFT 与 DPO 数据集。

## 核心架构

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/architecture-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="assets/architecture-light.svg" />
    <img src="assets/architecture-dark.svg" alt="Plumb 双圈架构图：自主安全研究主干与开源后训练数据流水线" width="100%" />
  </picture>
</p>

典型自适应研究主链路如下：

```text
conductor（基于证据与缺口的动态编排规划）
  → deployment_engineer（独立实验环境真实部署与健康验收）
  → extractor（运行态/安装包代码、配置与依赖提取）
  → code_restorer（字节码/二进制代码反编译还原）
  → api_extractor（多协议暴露面与可达路由基线测绘）
  → 并行静态审计波次（按栈与路由特征匹配的 vuln_* 专项 + 凭据/组件审计）
  → dynamic_prober（活体 A/B 对照验真、假说证伪与转向触发）
  → chain_analyst（多跳攻击链构造）
  → poc_author（稳定可复现单文件 PoC 固化）
  → review_attack_validator / review_falsifier（独立盲重放与证伪复核）
  → report_writer / report_compliance（深度技术报告与合规校验）
```

> 给 AI Agent 自主操作 Plumb 的说明见根目录的 [agent-CN.md](agent-CN.md)（[English](agent.md)）。

---

## 训练你自己的安全 Agent（开源 SFT & DPO 数据集）

Plumb 不仅是一套自主安全研究引擎，同时也在 Hugging Face 开源维护 **[`PlumbDataset/plumb-reasoning-traces`](https://huggingface.co/datasets/PlumbDataset/plumb-reasoning-traces)**（Apache-2.0）——源自真实闭源软件端到端研究过程的**100% 无损、零品牌化、可直接用于微调的长程推理轨迹数据集**。

- **开箱即训标准格式**：原生 OpenAI / ChatML `messages[]` 结构（`system`、`user`、`assistant` 含完整未截断 `reasoning_content` 与结构化 `tool_calls`、`tool`），配套经实证对齐的 `tools[]` JSON Schema，零改造直接适配 **LLaMA-Factory**、**TRL**、**Unsloth**、**Axolotl**、**OpenRLHF** 与 **veRL**。
- **零框架锁定，模型可泛化**：所有内部工具均 1:1 确定性映射为通用工具原语（`run_shell`、`read_file`、`read_workspace_file`、`search_code`、`list_dir`、`check_service`、`save_artifact` 等），彻底剥离 Plumb 专属品牌与内部术语，微调后的模型可直接接入任意自研 Coding / Security Agent。
- **稀缺的真实自我纠偏信号**：完整保留真实部署、反编译、活体证伪转向与盲重放闭环，并附带严格零事后泄露的 `dpo` 偏好对配置及原始脱敏 `.tar.zst` 归档。

```python
from datasets import load_dataset
import json

# 默认配置（sft）：100% 无损、零品牌化的标准 OpenAI/ChatML 多轮轨迹
ds = load_dataset("PlumbDataset/plumb-reasoning-traces", "sft", split="train")

# 筛选高纯度实战安全研究轨迹（适配 128k 上下文窗口）
sft_128k = ds.filter(
    lambda x: x["domain_category"] == "security_research"
    and x["is_sft_recommended"]
    and x["fits_128k"]
)

# 筛选 32k 上下文窗口子集
sft_32k = sft_128k.filter(lambda x: x["fits_32k"])

sample = sft_128k[0]
tools = json.loads(sample["tools"])
messages = sample["messages"]  # 可直接送入 apply_chat_template() / SFTTrainer / LLaMA-Factory
```

在线浏览与下载：**[Hugging Face (`PlumbDataset/plumb-reasoning-traces`)](https://huggingface.co/datasets/PlumbDataset/plumb-reasoning-traces)**，原始归档解压说明见 [`examples/README.md`](examples/README.md)。

---

## 环境要求与安装

### 方式 A：官方 Docker 镜像一键启动（推荐，零本地依赖）

官方多架构控制面镜像（**`ghcr.io/exploit-garbage/plumb:latest`**，原生支持 `linux/amd64` 与 `linux/arm64`，约 `620 MB`）已默认预装并锁死 **Python 3.13**、**SQLite 3.55+**、独立静态版 **Codex CLI**、`ripgrep`、`openssh-client`、`zstd`、`jq` 及预编译前端——**无需在宿主机手动安装 Python、SQLite、Node.js 或 Codex CLI**。

> **宿主机空间与资源建议**：挂载的 `./workspace` 宿主机目录建议预留 **≥ 20 GB 可用磁盘空间**（`plumb.db`、完整流式思考轨迹、证据包与报告均直接落盘到宿主机挂载卷，不占用容器可写层空间），并为 Docker 分配 **≥ 4 GB 内存**（`docker-compose.yml` 已默认配置 `shm_size: 1gb`、`nofile: 65536` 与日志轮转，避免长程多并发会话资源不足）。

用户只需填写 **4 项信息**（大模型 Responses Endpoint + API Key，以及已授权 Lab 实验机地址 + 密码），容器首次启动会自动生成 `./workspace/plumb.json`：

```sh
# 1. 拉取官方镜像（支持 linux/amd64 与 linux/arm64）
docker pull ghcr.io/exploit-garbage/plumb:latest

# 2. 创建本地 .env（仅需填写模型 Endpoint/Key 与已授权实验机地址/密码）
mkdir -p workspace
cat > .env <<'EOF'
PLUMB_PRODUCT=example-product
PLUMB_MODEL_BASE_URL=https://api.deepseek.com
PLUMB_MODEL_NAME=deepseek-chat
PLUMB_MODEL_API_KEY=替换为实际模型密钥
PLUMB_LAB_HOST=192.0.2.10
PLUMB_LAB_PASSWORD=替换为实际实验机密码
EOF
chmod 600 .env

# 3. 执行器全量自检（首次运行自动在 ./workspace 生成 plumb.json）
docker run --rm --init --shm-size=1g --env-file .env -v "$PWD/workspace:/workspace" \
  ghcr.io/exploit-garbage/plumb:latest \
  --product example-product executor check --transport app-server --profile all

# 4. 创建并启动 Adaptive 研究任务
docker run --rm --init --shm-size=1g --env-file .env -v "$PWD/workspace:/workspace" \
  ghcr.io/exploit-garbage/plumb:latest \
  --product example-product start \
    --workflow adaptive \
    --scope "192.0.2.10:/product/example-product" \
    --goal "针对 192.0.2.10 实验机 /product/example-product 目录下的 example-product 产品开展安全研究，优先完成真实部署与运行环境验证，然后推进代码提取、还原、审计、动态验证与 PoC 编写，最终确认是否存在可验证的未授权 RCE。该目标属于授权私有测试环境。"

docker run --rm --init --shm-size=1g --env-file .env -v "$PWD/workspace:/workspace" \
  ghcr.io/exploit-garbage/plumb:latest \
  --product example-product run task-1
```

也可以使用仓库自带的 `docker-compose.yml` 一键拉起本地 HTTP 控制面 API（`http://127.0.0.1:8000/docs`）：

```sh
docker compose up -d
```

> **SSH 私钥认证（可选）**：如实验机使用私钥登录而非密码，只读挂载私钥文件（`-v ~/.ssh/id_ed25519:/root/.ssh/id_ed25519:ro`）并设置 `PLUMB_LAB_KEY_FILE=/root/.ssh/id_ed25519` 即可。

### 方式 B：本地源码安装

需要 **Python 3.13+**（链接 **SQLite 3.35.0+**，**推荐 3.51.3 及以上**；官方 Docker 镜像内置 **SQLite 3.55+**）以及已安装配置好的 **Codex CLI**；如需使用 Web 控制台，另需 Node.js 和 npm。

> **系统平台说明**：原生支持 **Linux / macOS**；**Windows** 用户请通过 **WSL（Ubuntu 24.04）** 运行 Plumb，完整实测步骤见 [Windows（WSL）安装教程](https://docs.superhuman.com/@plumb/plumb-official-documentation-chinese)。

```sh
git clone https://github.com/Exploit-Garbage/Plumb.git
cd Plumb
python3.13 -m venv .venv
.venv/bin/python -m pip install -e './backend[cli,lab,api]'
```

核对 Python 实际链接的 SQLite 版本（生产长任务推荐使用 **SQLite >= 3.51.3** 以规避 [SQLite WAL-reset 损坏风险](https://www.sqlite.org/wal.html#walresetbug)；`3.35.0` 至 `3.51.2` 之间可正常启动，启动横幅与 `doctor` 会给出诚实风险提示）：

```sh
.venv/bin/python -c 'import sqlite3; print(sqlite3.sqlite_version)'
```

仓库根目录的 `./plumb` 会自动选用 `.venv/bin/python`（在 Apple Silicon 上自动选择 `arm64`），终端模式可独立运行，无需启动 Web 或 API。

---

## 快速启动（Adaptive + 真实部署优先）

每次新产品研究都建议使用**全新、干净的工作区目录**，不要复用历史任务的 `plumb.db`、`evidence/` 或 `plumb.sessions/`。

### 1. 初始化工作区与 `plumb.json`

```sh
WS=".plumb-example-product"
PRODUCT="example-product"

mkdir -p "$WS"
cp plumb.example.json "$WS/plumb.json"
```

编辑 `$WS/plumb.json`，核对以下 4 项核心配置（密码、密钥与真实 IP 仅保留在本地工作区，不要提交到 Git）：

1. **自定义大模型服务（`models`）**：Plumb 原生支持 **OpenAI Responses HTTP/SSE**（`"responses"`）、**OpenAI / DeepSeek / Ollama / vLLM Chat Completions**（`"chat_completions"`）以及 **Anthropic Claude Messages**（`"anthropic_messages"`）。在 `models.providers` 下定义自定义服务商名称（如 `custom`、`deepseek`、`ollama` 等），并将 `models.default` 指向该名称：

```json
{
  "models": {
    "default": "custom",
    "app_server": {
      "initialize_timeout_s": 180,
      "rpc_timeout_s": 30,
      "max_starting": 4
    },
    "providers": {
      "official": {},
      "custom": {
        "protocol": "responses",
        "base_url": "https://api.example.com/v1",
        "model": "YOUR_MODEL_NAME",
        "api_key_env": "PLUMB_MODEL_API_KEY",
        "api_key": { "env": "PLUMB_MODEL_API_KEY" },
        "max_inflight": 8
      }
    }
  }
}
```

   - `protocol`：支持 `"responses"`（Responses HTTP/SSE）、`"chat_completions"`（DeepSeek / OpenAI Chat / Ollama / vLLM / Azure）或 `"anthropic_messages"`（Claude `/v1/messages`，由内置本地 Loopback 流式侧车无损转换）。
   - `base_url` / `model`：填写服务商的 Responses 接口基地址与模型 ID。
   - `api_key` 支持三种写法（优先推荐前两种）：
     - 环境变量引用：`{"env": "PLUMB_MODEL_API_KEY"}`（在启动 `./plumb` 的同一终端 `export` 该变量）；
     - 本地密钥文件：`{"file": "/abs/path/to/model.key"}`（Plumb 会自动将该路径加入敏感路径保护）；
     - 明文字符串：直接填写密钥文本（仅限本地工作区，严禁提交到 Git）。
   - `api_key_env`（可选，默认 `PLUMB_MODEL_API_KEY`）：传递给底层 Codex CLI 的专用密钥环境变量名，不能与 `PATH`、`HOME`、`PLUMB_CODEX_*` 等保留变量重名。
   - `max_inflight`（可选）：针对该模型服务商的独立并发上限，用于匹配上游限流配额。
   - `models.executable`（可选）：显式指定 `codex` 二进制绝对路径；未填时依次读取 `PLUMB_CODEX_EXECUTABLE` 或 `PATH` 中的 `codex`。
   - 更换模型、切换 `base_url` 或升级 `codex` 二进制后，必须重新执行下方的 `executor check --profile all`。

2. **并发调度（`scheduling`）**：推荐 `max_inflight: 16`、`max_inflight_per_task: 4`。
3. **独立实验节点（`compute`）**：在 `compute.nodes.lab` 填写已获授权的专用实验机 SSH 信息（`host`、`user`、`auth`、`remote_root`、`product_dir`），确认授权后设置 `dedicated: true`、`authorized: true`、`allow_setup: true`，并将 `compute.default` 设为 `"lab"`。如需在实验机安装 Java/.NET 反编译工具（CFR / ILSpyCmd），可使用管理员侧脚本 `scripts/install_preparation_tools.sh`。
4. **部署优先策略（`research`）**：配置 `environment_preparation: "auto"`、`default_node: "lab"`，并设置部署策略：

```json
{
  "research": {
    "read_roots": ["/path/to/authorized/example-product"],
    "default_node": "lab",
    "environment_preparation": "auto",
    "deployment": {
      "allowed_modes": ["container", "emulation"],
      "research_order": "adaptive"
    }
  }
}
```

- `research_order: "adaptive"`**（推荐默认）**：由 Lead 按目标与上下文动态规划，配合下方明确要求“真实部署优先”的研究目标，会直接把第一张工单派发给 `deployment_engineer`，并在活体环境就绪后顺畅衔接静态审计与动态验证。

在当前终端导出模型密钥与传输模式：

```sh
export PLUMB_MODEL_API_KEY='替换为实际密钥'
export PLUMB_CODEX_TRANSPORT=app-server
```

### 2. 执行器全量能力自检

首次在某工作区启动任务前，先校验当前执行器与模型能满足所有工具与输出契约：

```sh
./plumb --workspace "$WS" --product "$PRODUCT" \
  executor check --transport app-server --profile all

./plumb --workspace "$WS" --product "$PRODUCT" \
  executor status --transport app-server
```

确认全部所需 profile 均为 `verified` 且 `runtime_ready` 为 `true` 后再创建研究任务。

### 3. 创建并运行 Adaptive 研究任务（推荐非交互方式）

在 `--goal` 中明确写出目标实验机、产品目录、优先完成真实部署与运行环境验证，以及授权私有测试环境边界：

```sh
./plumb --workspace "$WS" --product "$PRODUCT" --transport app-server \
  start \
    --workflow adaptive \
    --profile full_closed_source_deploy \
    --scope "192.0.2.10:/product/example-product" \
    --goal "针对 192.0.2.10 实验机 /product/example-product 目录下的 example-product 产品开展安全研究，优先完成真实部署与运行环境验证，然后推进代码提取、代码还原、接口提取、代码审计、动态验证与 PoC 编写，最终确认是否存在可验证的未授权 RCE。该目标属于授权私有测试环境。"
```

记下返回 JSON 中的 `data.task_id`（例如 `task-1`），随后启动驱动进程：

```sh
./plumb --workspace "$WS" --product "$PRODUCT" --transport app-server run task-1
```

任务启动后建议只观察，不要手动修改运行目录或替专家提前写产物，让 Lead 按依赖自然推进各阶段。

### 4. 确认部署优先与实时观测

可在另一个终端随时只读查看任务状态和调用链：

```sh
# 查看任务状态、活跃专家和工单分布
./plumb --workspace "$WS" --product "$PRODUCT" --transport app-server status task-1

# 查看结构化专家调用链、工单依赖与耗时统计（expert-trace/v1）
./plumb --workspace "$WS" --product "$PRODUCT" --transport app-server trace task-1
```

正常启动后，在 `status` 和 `trace` 中应能看到首张业务工单 `wo-1` 分配给 `deployment_engineer`（`research_stage: "lab:environment:deployment"`），待真实部署与端口/协议访问验收通过后，`lab_environments.status` 变为 `ready`，随后自动进入提取、还原、审计与验证。

---

## 交互终端与常用操作

除上面的非交互 `start + run` 流程外，也可以进入交互式终端开展对话与研究（支持 `--lang zh|en` 或 `$PLUMB_LANG`，TTY 终端自动识别 `$LC_ALL` / `$LANG`）：

```sh
./plumb --workspace "$WS" --product "$PRODUCT" --transport app-server --lang zh
```

常用终端命令：

| 命令 / 按键 | 作用 |
| --- | --- |
| `Ctrl-O`、`/inspect [ID\|report\|trace]` | 打开四栏全屏检视台（全部专家、0-Day 与产物证据、结算与报告、耗时与调用链；兼容别名 `/agents`、`/agent <ID>`） |
| `Ctrl-G` | 调用外部编辑器（`$VISUAL` / `$EDITOR`）编写多行长草稿 |
| `Ctrl-T` | 展开/折叠 4 槽位实时专家推理与活动动态 HUD |
| `Shift-Tab` | 聚焦并操作上方待确认卡片（方案审批、目录授权、补充外部信息，绝不抢占打字焦点） |
| `z`（检视台内） | 切换全宽纯净复制模式（隐藏左栏与行首游标，SSH 下多行拖拽框选零杂质） |
| `/onboard`、`/config [PATH]` | 打开三步首启配置向导（`[1/3]` 模型端点与协议 → `[2/3]` 端点连通性自检 → `[3/3]` 本地目录 / `docker://` / `ssh://` 目标范围）或授权读取目录配置 |
| `/lang [zh\|en]`、`--lang zh\|en` | 运行时或启动时在中英文全屏界面间无缝切换 |
| `//...` | 转义发送以 `/` 开头的普通消息（如 `//api/v1/login`）；单 `/` 命令拼写错误均在本地拦截，绝不泄露给模型 |
| `/goal [OBJECTIVE]` | 设定持续推进直至独立 Goal 验收的研究目标 |
| `/report`、`/trace [TASK_ID]`、`/status` | 查看四维结算与研究报告、专家调用链耗时或当前状态摘要 |
| `/pause`、`Ctrl-C` | 暂停研究并核对远端执行清理持久化回执 |
| `/resume [CONV_ID]`、`/continue` | 从列表选择并打开历史会话，或在清理复验后继续执行 |
| `/stop`、`/exit` | 彻底停止任务并撤销研究授权，或校验清理回执后安全退出（`?` / `/help` 查看帮助） |

其他常用 CLI 入口：
- **按场景选择工作流画像启动**：`./plumb --workspace "$WS" --product "$PRODUCT" start --profile whitebox_source_audit --scope "..." --goal "..."`（支持 `full_closed_source_deploy` | `whitebox_source_audit` | `live_target_fast_verify` | `verifier_only_blind_triage` | `native_binary_firmware`）
- **离线校验专家交付目录（零 SQLite 依赖）**：`./plumb verify-delivery --expert dynamic_prober --dir /path/to/output_dir [--delivery-json delivery.json]`
- **单独调试一名专家**：`./plumb --workspace "$WS" --product "$PRODUCT" --transport app-server --expert deployment_engineer --prompt "..."`
- **查看/刷新专家知识供给**：`./plumb --workspace "$WS" --product "$PRODUCT" knowledge-supply status|refresh`
- **对误判复核发起纠正复核**：`./plumb --workspace "$WS" --product "$PRODUCT" re-review TASK_ID REVIEW_WORK_ORDER_ID --reason "..."`

---

## 关键配置字段参考

| 字段 | 用途 |
| --- | --- |
| `models.default`、`models.providers` | 选择模型服务商和具体模型（支持 `responses`、`chat_completions`、`anthropic_messages`） |
| `models.executable` | 可选，指定 Codex 可执行文件绝对路径 |
| `compute.default`、`compute.nodes` | 配置专用 SSH 实验节点或本机 Docker 容器沙箱（`"transport": "docker"`） |
| `compute.nodes.<name>.proxy_node` | 可选，显式配置 SSH ProxyJump 跳板节点 |
| `research.read_roots` | 获准读取的本地产品材料绝对路径白名单 |
| `research.deployment.allowed_modes` | 允许的部署方式，默认 `["container", "emulation"]` |
| `research.deployment.research_order` | 研究推进策略：`adaptive`、`deployment_first` 或 `parallel_static` |
| `scheduling.max_inflight` / `max_inflight_per_task` | 全局与单任务并发会话上限 |

---

## Web 控制台与 API（可选）

在同一工作区完成配置与自检后，可启动本地 API 与 Web 界面：

```sh
export PLUMB_WORKSPACE="$PWD/.plumb-example-product"
export PLUMB_PRODUCT=example-product
export PLUMB_CODEX_TRANSPORT=app-server
.venv/bin/python -m uvicorn plumb.api.app:app --host 127.0.0.1 --port 8000
```

另开终端启动前端：

```sh
npm --prefix web ci
npm --prefix web run dev -- --host 127.0.0.1
```

访问 `http://127.0.0.1:5173`（API 文档见 `http://127.0.0.1:8000/docs`）。生产构建使用 `npm --prefix web run build`。

---

## 仓库结构与授权边界

- `backend/src/plumb/`：调度内核、契约注册表、执行器适配器、持久化存储、CLI 与 HTTP API。
- `backend/src/plumb/modules/knowledge/`：总控 `conductor` 与各专项安全研究专家知识供给及其校验与挂载模块。
- `web/src/`：本地研究控制台。
- `scripts/`：实验机反编译工具安装脚本（`install_preparation_tools.sh`，仅含官方上游源）与协议字段生成脚本（`generate_app_server_protocol.py`）。
- `plumb`：项目统一启动入口。
- `plumb.example.json`：不含任何凭据的配置模板。
- `agent.md` / `agent-CN.md`：面向 AI Agent 的 Plumb 操作规范（英/中双语）。
- `examples/`：托管于 [Hugging Face `PlumbDataset/plumb-reasoning-traces`](https://huggingface.co/datasets/PlumbDataset/plumb-reasoning-traces) 的脱敏思考轨迹与 SFT/DPO 数据集使用指南（见 [`examples/README.md`](examples/README.md)）。
- `LICENSE` / `SECURITY.md`：Apache-2.0 开源协议与授权边界 / 合规联系通道。

**授权与安全说明**：Plumb 仅用于**已获明确授权的产品材料与独立私有实验环境**。请勿对未授权目标运行任何探测或利用操作。

---

## 联系与社区交流

我们很愿意与大模型研发团队、后训练团队及安全工程团队开展合作，提供经过实测验证的跨技术栈漏洞研究轨迹与训练数据。商业或数据合作欢迎通过邮件异步联系：**`contact@0day-rubbish.com`**

如果在使用过程中有任何问题或建议，欢迎加入社区一起讨论：

- **Hugging Face 数据集**：https://huggingface.co/datasets/PlumbDataset/plumb-reasoning-traces
- **Telegram**：https://t.me/+x0dcHrpKVqYwY2U1
- **Discord**：https://discord.gg/r5wpaYuRA
