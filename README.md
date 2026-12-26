<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/banner-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="assets/banner-light.svg" />
    <img src="assets/banner-dark.svg" alt="Plumb — Autonomous Multi-Agent Vulnerability Research & Open Training Traces" width="100%" />
  </picture>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache_2.0-blue.svg" alt="License" /></a>
  <a href="backend/pyproject.toml"><img src="https://img.shields.io/badge/Python-3.13%2B-3776AB.svg" alt="Python 3.13+" /></a>
  <a href="https://docs.superhuman.com/@plumb/plumb-official-documentation-english"><img src="https://img.shields.io/badge/Docs-English-0A66C2.svg" alt="Docs (EN)" /></a>
  <a href="https://docs.superhuman.com/@plumb/plumb-official-documentation-chinese"><img src="https://img.shields.io/badge/Docs-%E4%B8%AD%E6%96%87%E6%95%99%E7%A8%8B-0A66C2.svg" alt="Docs (CN)" /></a>
  <a href="https://huggingface.co/datasets/PlumbDataset/plumb-reasoning-traces"><img src="https://img.shields.io/badge/%F0%9F%A4%97%20HF%20Dataset-SFT%20%26%20DPO%20Traces-FFD21E.svg" alt="Hugging Face Dataset" /></a>
  <a href="https://0day-rubbish.com/blog"><img src="https://img.shields.io/badge/Public_Disclosures-0day--rubbish.com-critical.svg" alt="Public Disclosures" /></a>
  <a href="https://t.me/+x0dcHrpKVqYwY2U1"><img src="https://img.shields.io/badge/Telegram-Join_Group-26A5E4.svg" alt="Telegram" /></a>
  <a href="https://discord.gg/r5wpaYuRA"><img src="https://img.shields.io/badge/Discord-Join_Server-5865F2.svg" alt="Discord" /></a>
</p>

<p align="center">
  <strong>English</strong> · <a href="README-CN.md">中文</a> · <a href="https://docs.superhuman.com/@plumb/plumb-official-documentation-english">Official Docs (EN)</a> · <a href="https://docs.superhuman.com/@plumb/plumb-official-documentation-chinese">官方中文文档</a> · <a href="https://huggingface.co/datasets/PlumbDataset/plumb-reasoning-traces">🤗 Open SFT/DPO Dataset</a>
</p>

> [!IMPORTANT]
> **Authorized Defensive Research & Compliance Notice**: Plumb is a dual-use security research orchestration framework intended strictly for **authorized security testing, pre-release auditing, and academic research** on software you own or have explicit written permission to evaluate, running inside **isolated private lab environments**. Never target unauthorized third-party systems or public infrastructure. See [SECURITY.md](SECURITY.md) for security and compliance contacts.

Plumb is an open-source multi-agent vulnerability research orchestration system built on top of Codex CLI. It targets **authorized closed-source, privately deployed software** — automating the entire lifecycle from isolated live deployment and bytecode/binary restoration to self-correcting dynamic verification, reproducible PoC authoring, and **lossless open-source post-training trace generation**.

**Proven in practice:** Using Plumb, our team has publicly disclosed **180+ real-world vulnerability advisories** across closed-source enterprise software and network/ICS appliances (**15+ confirmed CVEs**, **120+ in the CVE assignment queue**, full root-cause analyses and PoCs at **[0day-rubbish.com/blog](https://0day-rubbish.com/blog)**) — **reducing the end-to-end research cost of a single 0-day to under $10**.

## See Plumb in Action

<p align="center">
  <img src="assets/plumb-demo.gif" alt="Plumb Autonomous End-to-End Vulnerability Research & SFT Trace Export Workflow" width="100%" />
</p>

## Why Plumb

Instead of brittle pattern scanners or open-ended single-agent chat loops that hallucinate findings and burn tokens, Plumb separates **deterministic orchestration** (Python host kernel) from **specialized reasoning** (domain expert agents):

- **End-to-End Autonomy (Deploy-First to Verified PoC)**: Automatically provisions the real target service in an isolated lab container/VM, verifies live ports and baseline access, extracts & decompiles runtime code, maps reachable routes, dispatches stack-matched static/dynamic audit waves, builds exploit chains, and produces standalone PoCs and technical reports without manual babysitting.
- **Built-In Self-Correction & Live Refutation**: Static candidates are never taken at face value. Live probes with A/B controls refute false positives against the running service and automatically re-route the coordinator toward unverified attack surfaces. Accepted chains and PoCs must pass independent blind replay (`review_attack_validator`) or falsification (`review_falsifier`) backed by host-observed SHA-256 evidence receipts.
- **Token-Efficient Orchestration**: Specialists exchange compact, typed artifacts over a structured artifact bus rather than dumping unbounded conversation history across agents. Bounded per-session context windows and shared system/prefix caching keep prompt-cache hit rates high and total token consumption low across multi-hour runs.
- **Lossless Reasoning Traces for LLM Post-Training**: Every session records complete reasoning chains, tool invocations, refutation pivots, and gate outcomes (`expert-trace/v1`) — ready to curate into directly trainable, framework-agnostic OpenAI/ChatML SFT and DPO datasets.

## Architecture

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/architecture-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="assets/architecture-light.svg" />
    <img src="assets/architecture-dark.svg" alt="Plumb Dual-Circle Architecture: Autonomous Security Research Spine & Open Post-Training Pipeline" width="100%" />
  </picture>
</p>

Typical adaptive execution spine:

```text
conductor (evidence-driven orchestration & adaptive planning)
  → deployment_engineer (real deployment & readiness verification in isolated lab)
  → extractor (extract backend code, configs & dependencies from runtime/installer)
  → code_restorer (restore bytecode/binary artifacts into readable source trees)
  → api_extractor (multi-protocol exposure & reachable endpoint inventory)
  → parallel static audit waves (stack- & feature-matched vuln_* specialists + cred/SCA)
  → dynamic_prober (live A/B probing, false-positive refutation & pivot triggers)
  → chain_analyst (multi-step exploit chain construction)
  → poc_author (reproducible standalone PoC authoring)
  → review_attack_validator / review_falsifier (independent blind replay & falsification)
  → report_writer / report_compliance (structured technical advisory & compliance check)
```

> For AI coding agents operating Plumb autonomously, see [agent.md](agent.md) ([中文](agent-CN.md)).

---

## Train Your Own Security Agent (Open SFT & DPO Dataset)

Plumb is not only an autonomous research engine — it also powers **[`PlumbDataset/plumb-reasoning-traces`](https://huggingface.co/datasets/PlumbDataset/plumb-reasoning-traces)** on Hugging Face (Apache-2.0), a **directly trainable, 100% lossless, zero-brand** corpus of long-horizon security research trajectories curated from real closed-source runs.

- **Directly Trainable Format**: Native OpenAI / ChatML `messages[]` (`system`, `user`, `assistant` with full `reasoning_content` + structured `tool_calls`, `tool`) paired with empirically verified `tools[]` JSON Schemas — compatible out of the box with **LLaMA-Factory**, **TRL**, **Unsloth**, **Axolotl**, **OpenRLHF**, and **veRL**.
- **Zero Framework Lock-In**: All internal runtime tools are deterministically mapped 1:1 to generic tool primitives (`run_shell`, `read_file`, `read_workspace_file`, `search_code`, `list_dir`, `check_service`, `save_artifact`, etc.) with zero Plumb branding so fine-tuned models generalize cleanly to any custom coding or security agent.
- **Real Self-Correction Signals**: Preserves complete multi-hour deployment, reverse-engineering, live refutation pivots, and blind-replay trajectories — alongside strictly zero-hindsight-leakage DPO preference pairs (`dpo` config) and raw sanitized `.tar.zst` archives.

```python
from datasets import load_dataset
import json

# Default config (`sft`): 100% lossless, zero-brand OpenAI/ChatML trajectories
ds = load_dataset("PlumbDataset/plumb-reasoning-traces", "sft", split="train")

# Filter to high-signal hands-on security research trajectories fitting your context window
sft_128k = ds.filter(
    lambda x: x["domain_category"] == "security_research"
    and x["is_sft_recommended"]
    and x["fits_128k"]
)

# Standard 32k context window subset
sft_32k = sft_128k.filter(lambda x: x["fits_32k"])

sample = sft_128k[0]
tools = json.loads(sample["tools"])
messages = sample["messages"]  # Ready for apply_chat_template() / SFTTrainer / LLaMA-Factory
```

Browse the dataset interactively on **[Hugging Face (`PlumbDataset/plumb-reasoning-traces`)](https://huggingface.co/datasets/PlumbDataset/plumb-reasoning-traces)** or see [`examples/README.md`](examples/README.md) for raw archive download instructions.

---

## Requirements & Installation

### Option A: Official Docker Image (Recommended — Zero Local Dependencies)

The official multi-arch control-plane image (**`ghcr.io/exploit-garbage/plumb:latest`**, `linux/amd64` + `linux/arm64`, ~620 MB) comes pre-packaged with **Python 3.13**, **SQLite 3.55+**, a pinned standalone **Codex CLI**, `ripgrep`, `openssh-client`, `zstd`, `jq`, and the pre-built Web Console — **no local Python, SQLite, Node.js, or Codex setup required**.

> **Recommended Host Resources**: Allocate **>= 20 GB free disk space** on the mounted `./workspace` directory (long-horizon runs persist `plumb.db`, streaming traces, and artifacts directly on host storage, never inside the container layer) and **>= 4 GB RAM** (with `1 GB` `/dev/shm`, pre-configured in `docker-compose.yml`).

You only need to provide **4 inputs** (your LLM Responses endpoint + API key, and your authorized SSH lab host + password):

```sh
# 1. Pull the official image (linux/amd64 & linux/arm64)
docker pull ghcr.io/exploit-garbage/plumb:latest

# 2. Create a local .env with ONLY your model endpoint/key and authorized lab host/password
mkdir -p workspace
cat > .env <<'EOF'
PLUMB_PRODUCT=example-product
PLUMB_MODEL_BASE_URL=https://api.deepseek.com
PLUMB_MODEL_NAME=deepseek-chat
PLUMB_MODEL_API_KEY=replace-with-your-model-key
PLUMB_LAB_HOST=192.0.2.10
PLUMB_LAB_PASSWORD=replace-with-your-lab-password
EOF
chmod 600 .env

# 3. Verify executor readiness (auto-generates ./workspace/plumb.json on first run)
docker run --rm --init --shm-size=1g --env-file .env -v "$PWD/workspace:/workspace" \
  ghcr.io/exploit-garbage/plumb:latest \
  --product example-product executor check --transport app-server --profile all

# 4. Start and run an adaptive research task
docker run --rm --init --shm-size=1g --env-file .env -v "$PWD/workspace:/workspace" \
  ghcr.io/exploit-garbage/plumb:latest \
  --product example-product start \
    --workflow adaptive \
    --scope "192.0.2.10:/product/example-product" \
    --goal "Conduct security research on example-product under /product/example-product on lab host 192.0.2.10. Prioritize real deployment and live verification first, then audit and verify whether unauthenticated RCE exists. Authorized private test environment."

docker run --rm --init --shm-size=1g --env-file .env -v "$PWD/workspace:/workspace" \
  ghcr.io/exploit-garbage/plumb:latest \
  --product example-product run task-1
```

Or launch the local HTTP control-plane API (`http://127.0.0.1:8000/docs`) in one command with the bundled `docker-compose.yml` (includes `init: true`, `shm_size: 1gb`, `nofile: 65536`, and log rotation):

```sh
docker compose up -d
```

> **SSH Key Auth (Optional)**: To use an SSH private key instead of `PLUMB_LAB_PASSWORD`, mount it read-only (`-v ~/.ssh/id_ed25519:/root/.ssh/id_ed25519:ro`) and set `PLUMB_LAB_KEY_FILE=/root/.ssh/id_ed25519`.

### Option B: Local Source Install

Requires **Python 3.13+** linked against **SQLite 3.35.0+** (**3.51.3 or newer recommended**; the official Docker image ships **SQLite 3.55+**), plus a configured **Codex CLI**. Node.js and npm are optional and only needed for the local Web console.

> **Platform Support**: Native **Linux / macOS** control plane; on **Windows**, run Plumb inside **WSL (Ubuntu 24.04)** — see the step-by-step [Windows (WSL) Installation Guide](https://docs.superhuman.com/@plumb/plumb-official-documentation-english).

```sh
git clone https://github.com/Exploit-Garbage/Plumb.git
cd Plumb
python3.13 -m venv .venv
.venv/bin/python -m pip install -e './backend[cli,lab,api]'
```

Verify the SQLite version linked by your Python interpreter (**SQLite >= 3.51.3** is recommended for production runs to avoid the [SQLite WAL-reset corruption bug](https://www.sqlite.org/wal.html#walresetbug); runtimes between `3.35.0` and `3.51.2` start normally with a startup/doctor advisory):

```sh
.venv/bin/python -c 'import sqlite3; print(sqlite3.sqlite_version)'
```

The root `./plumb` launcher automatically selects `.venv/bin/python` (and `arm64` on Apple Silicon). Terminal mode works standalone without starting the Web UI or API server.

---

## Quick Start (Adaptive + Real Deployment First)

Start each new target in a **fresh workspace directory**. Do not mix `plumb.db`, `evidence/`, or `plumb.sessions/` from previous runs.

### 1. Initialize Workspace & `plumb.json`

```sh
WS=".plumb-example-product"
PRODUCT="example-product"

mkdir -p "$WS"
cp plumb.example.json "$WS/plumb.json"
```

Edit `$WS/plumb.json` and review the four sections below (keep passwords, API keys, and private hosts strictly in your local workspace—never commit them to Git):

1. **Custom LLM Provider (`models`)**: Plumb supports **OpenAI Responses HTTP/SSE** (`"responses"`), **OpenAI / DeepSeek / Ollama / vLLM Chat Completions** (`"chat_completions"`), and **Anthropic Claude Messages** (`"anthropic_messages"`). Define your provider under `models.providers` and point `models.default` to it:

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

   - `protocol`: `"responses"` (OpenAI Responses HTTP/SSE), `"chat_completions"` (DeepSeek, OpenAI Chat, Ollama, vLLM, Azure), or `"anthropic_messages"` (Claude `/v1/messages`, automatically translated via Plumb's built-in loopback sidecar).
   - `base_url` / `model`: Responses API base URL and model identifier.
   - `api_key`: Supports three formats (the first two are recommended):
     - Environment variable reference: `{"env": "PLUMB_MODEL_API_KEY"}` (export the variable in the same shell running `./plumb`);
     - Local key file: `{"file": "/abs/path/to/model.key"}` (Plumb automatically protects this path from agent reads);
     - Plaintext string: raw key string (local workspace only; never commit).
   - `api_key_env` (optional, default `PLUMB_MODEL_API_KEY`): Dedicated env var name injected for Codex CLI; cannot reuse reserved variables such as `PATH`, `HOME`, or `PLUMB_CODEX_*`.
   - `max_inflight` (optional): Per-provider concurrency cap to match upstream rate limits.
   - `models.executable` (optional): Explicit absolute path to the `codex` binary; otherwise resolves `PLUMB_CODEX_EXECUTABLE` or `codex` on `PATH`.
   - Whenever you change `models.default`, `base_url`, `model`, or `executable`, re-run `executor check --profile all`.

2. **Concurrency (`scheduling`)**: Recommended defaults are `max_inflight: 16` and `max_inflight_per_task: 4`.
3. **Isolated Lab Host (`compute`)**: Fill in SSH credentials and paths (`host`, `user`, `auth`, `remote_root`, `product_dir`) under `compute.nodes.lab`, enable `dedicated: true`, `authorized: true`, and `allow_setup: true`, and set `compute.default` to `"lab"`. To install Java/.NET decompilers (CFR / ILSpyCmd) on the lab host from official upstream sources, use `scripts/install_preparation_tools.sh`.
4. **Deployment-First Research Policy (`research`)**: Set `environment_preparation: "auto"`, `default_node: "lab"`, and your deployment policy:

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

- `research_order: "adaptive"` **(Recommended)**: The Lead plans dynamically; paired with a goal that explicitly prioritizes real deployment, `wo-1` routes directly to `deployment_engineer` while smoothly transitioning into static auditing and dynamic probing once the live lab is ready.

Export your model API key and transport mode in the same shell:

```sh
export PLUMB_MODEL_API_KEY='replace-with-your-key'
export PLUMB_CODEX_TRANSPORT=app-server
```

### 2. Run Executor Preflight Checks

Verify that the configured model and Codex app-server satisfy all tool and structured-output contracts before starting a task:

```sh
./plumb --workspace "$WS" --product "$PRODUCT" \
  executor check --transport app-server --profile all

./plumb --workspace "$WS" --product "$PRODUCT" \
  executor status --transport app-server
```

Confirm every required profile is `verified` and `runtime_ready` is `true`.

### 3. Start and Run an Adaptive Task (Recommended Headless Flow)

Specify the target lab host, product directory, real deployment & verification priority, and authorized private test scope in `--goal`:

```sh
./plumb --workspace "$WS" --product "$PRODUCT" --transport app-server \
  start \
    --workflow adaptive \
    --profile full_closed_source_deploy \
    --scope "192.0.2.10:/product/example-product" \
    --goal "Conduct security research on example-product under /product/example-product on lab host 192.0.2.10. Prioritize real deployment and live runtime verification first, then proceed through code extraction, code restoration, API extraction, code auditing, dynamic verification, and PoC authoring to determine whether verifiable unauthenticated RCE exists. This target is an authorized private test environment."
```

Read `data.task_id` from the JSON output (for example `task-1`) and launch the runner:

```sh
./plumb --workspace "$WS" --product "$PRODUCT" --transport app-server run task-1
```

Once running, observe without manually modifying workspace files or pre-creating artifacts—let the Lead advance each stage via verified deliveries.

### 4. Verify Deployment-First Dispatch & Observe Progress

From another shell, inspect status and structured traces read-only at any time:

```sh
# Check task state, active experts, and work-order breakdown
./plumb --workspace "$WS" --product "$PRODUCT" --transport app-server status task-1

# Export structured call graph, dependencies, and timing (expert-trace/v1)
./plumb --workspace "$WS" --product "$PRODUCT" --transport app-server trace task-1
```

In `status` and `trace`, `wo-1` should dispatch to `deployment_engineer` (`research_stage: "lab:environment:deployment"`). Once the live service, ports, and baseline access pass verification, `lab_environments.status` flips to `ready` and the pipeline advances automatically.

---

## Interactive Terminal & Common Commands

You can also launch the interactive TUI (supports `--lang en|zh` or `$PLUMB_LANG`, and auto-detects `$LC_ALL` / `$LANG` on TTY):

```sh
./plumb --workspace "$WS" --product "$PRODUCT" --transport app-server --lang en
```

Key commands and shortcuts:

| Command / Key | Behavior |
| --- | --- |
| `Ctrl-O`, `/inspect [ID\|report\|trace]` | Open 4-section full-screen Inspector Drawer (`Experts`, `0-Day & Artifacts`, `Report & Settlement`, `Trace & Timings`; aliases `/agents`, `/agent <ID>`) |
| `Ctrl-G` | Edit multiline prompt drafts in external `$VISUAL` / `$EDITOR` |
| `Ctrl-T` | Toggle the 4-slot live specialist reasoning & activity HUD |
| `Shift-Tab` | Focus & act on pending plan / authorization / external-input cards in the top CardDeck (without hijacking typing) |
| `z` (inside Inspector) | Toggle full-width Copy-Safe zoom mode (hides left nav & cursor for clean SSH drag-selection) |
| `/onboard`, `/config [PATH]` | Interactive 3-step onboarding wizard (`[1/3]` model/protocol → `[2/3]` live connectivity check → `[3/3]` local / `docker://` / `ssh://` scope) or local `read_roots` setup |
| `/lang [en\|zh]`, `--lang en\|zh` | Switch the full-screen interface between English and Chinese at runtime or startup |
| `//...` | Escape a literal leading `/` prompt (e.g. `//api/v1/login`); single-`/` inputs are locally intercepted and never leaked to the model |
| `/goal [OBJECTIVE]` | Set an autonomous research goal driven until independent Goal verification |
| `/report`, `/trace [TASK_ID]`, `/status` | View 4-way settlement & report, call-chain timings, or status summary |
| `/pause`, `Ctrl-C` | Pause execution and verify remote cleanup receipts |
| `/resume [CONV_ID]`, `/continue` | Pick/open a historical conversation or resume after cleanup verification |
| `/stop`, `/exit` | Stop the task and revoke authorization, or verify cleanup and exit (`?` / `/help` for shortcuts) |

Other useful CLI entrypoints:
- **Select workflow profile on start**: `./plumb --workspace "$WS" --product "$PRODUCT" start --profile whitebox_source_audit --scope "..." --goal "..."` (`full_closed_source_deploy` | `whitebox_source_audit` | `live_target_fast_verify` | `verifier_only_blind_triage` | `native_binary_firmware`)
- **Offline L0 delivery gate verification**: `./plumb verify-delivery --expert dynamic_prober --dir /path/to/output_dir [--delivery-json delivery.json]`
- **Debug a single expert**: `./plumb --workspace "$WS" --product "$PRODUCT" --transport app-server --expert deployment_engineer --prompt "..."`
- **Check/refresh knowledge supply**: `./plumb --workspace "$WS" --product "$PRODUCT" knowledge-supply status|refresh`
- **Request corrective re-review**: `./plumb --workspace "$WS" --product "$PRODUCT" re-review TASK_ID REVIEW_WORK_ORDER_ID --reason "..."`

---

## Key Configuration Fields

| Field | Purpose |
| --- | --- |
| `models.default`, `models.providers` | Active LLM provider and model settings (`responses`, `chat_completions`, or `anthropic_messages`) |
| `models.executable` | Optional absolute path to the `codex` binary |
| `compute.default`, `compute.nodes` | Authorized SSH or local Docker (`"transport": "docker"`) lab nodes |
| `compute.nodes.<name>.proxy_node` | Optional explicit SSH jump-host node |
| `research.read_roots` | Allowlist of authorized local material directories (absolute paths) |
| `research.deployment.allowed_modes` | Allowed deployment backends, default `["container", "emulation"]` |
| `research.deployment.research_order` | Pipeline ordering: `adaptive`, `deployment_first`, or `parallel_static` |
| `scheduling.max_inflight` / `max_inflight_per_task` | Global and per-task concurrent session limits |

---

## Web Console & Local API (Optional)

After configuring and passing `executor check` in your workspace, start the local-only API server:

```sh
export PLUMB_WORKSPACE="$PWD/.plumb-example-product"
export PLUMB_PRODUCT=example-product
export PLUMB_CODEX_TRANSPORT=app-server
.venv/bin/python -m uvicorn plumb.api.app:app --host 127.0.0.1 --port 8000
```

In a second terminal, start the Web frontend:

```sh
npm --prefix web ci
npm --prefix web run dev -- --host 127.0.0.1
```

Open `http://127.0.0.1:5173` (OpenAPI docs at `http://127.0.0.1:8000/docs`). Build for production with `npm --prefix web run build`.

---

## Repository Layout & Authorization Scope

- `backend/src/plumb/`: Orchestration kernel, I/O contracts, executor adapters, persistence, CLI, and HTTP API.
- `backend/src/plumb/modules/knowledge/`: Modular knowledge supply for `conductor` and domain security research specialists, along with mounting and gate validation.
- `web/src/`: Local research console.
- `scripts/`: Lab decompiler provisioning script (`install_preparation_tools.sh`, official upstream sources only) and protocol field generator (`generate_app_server_protocol.py`).
- `plumb`: Unified CLI launcher.
- `plumb.example.json`: Credential-free configuration template.
- `agent.md` / `agent-CN.md`: Operational guides for AI agents running Plumb.
- `examples/`: Guide & links to the sanitized reasoning trace & SFT/DPO datasets hosted on [Hugging Face (`PlumbDataset/plumb-reasoning-traces`)](https://huggingface.co/datasets/PlumbDataset/plumb-reasoning-traces) ([`examples/README.md`](examples/README.md)).
- `LICENSE` / `SECURITY.md`: Apache-2.0 license and authorized-use / compliance contact policy.

**Authorization & Safety Notice**: Plumb is strictly intended for **explicitly authorized software artifacts and isolated private lab environments**. Never run probes or exploit validation against unauthorized targets.

---

## Contact & Community

We partner with AI labs, post-training teams, and security engineering organizations to provide verified, cross-stack vulnerability research trajectories and RLVR datasets. For commercial or data-partnership inquiries, reach us asynchronously by email: **`contact@0day-rubbish.com`**

If you have questions, feedback, or ideas while using Plumb, join the community:

- **Hugging Face Dataset**: https://huggingface.co/datasets/PlumbDataset/plumb-reasoning-traces
- **Telegram**: https://t.me/+x0dcHrpKVqYwY2U1
- **Discord**: https://discord.gg/r5wpaYuRA
