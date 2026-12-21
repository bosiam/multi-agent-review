# multi-agent-review

一个零外部依赖、宿主中性的多 Agent 交叉审稿编排工具与 Agent Skill，支持对 **技术 Spec（`spec`）**、**Git Diff（`diff`）** 与 **求职简历（`resume`）** 执行「主审（Primary）→ 交叉复审（Secondary）→ 确定性门禁」审稿闭环。

## 设计动机

单模型自写自审容易出现视角盲区与幻觉放大；而单纯靠 Prompt 驱动多轮审稿，又容易出现无限循环、跨轮丢失上下文、重复开会话或误改目标文件的问题。

`multi-agent-review` 将易错的流程控制下沉为纯 Python 标准库状态机：
- **正交抽象（`Profile × Mode × Agents`）**：内核与具体审稿对象、具体 CLI 实现解耦，通过 `ADAPTER_REGISTRY` 可插拔扩展新 Agent（内置 `doubao`、`codebuddy`、`openai-compat`、`acp` 四个零依赖适配器）。
- **交叉复核防盲从**：Secondary 同时审阅目标内容与 Primary 审稿报告，逐条给出 `AGREE` / `DISAGREE` / `PARTIAL` 复核结论（`primary_findings_audit`）并排查盲区。
- **跨轮会话连续性**：通过 `review-state.json` 持久化显式 `session_id`（`--resume` / `-r`），禁止 `-c/--continue` 猜会话；续接失败严禁静默新开会话；Doubao 首轮新建会话超时禁重试，防止远端双会话。
- **只读与完整性护栏**：`--readonly-tools` 仅允许 `Read,Grep,Glob` 白名单；每轮调用前后对目标文件与 Git 工作区做完整性快照比对，一旦发现未授权修改立即锁定终态 `ESCALATED_TO_HUMAN`。
- **大变更与存量代码支持**：支持 `--repo` 切入项目目录只读穿透查代码，以及 `--workspace-review` 目录引用模式应对大型拆模块重构。

## 状态机

```mermaid
flowchart TD
    Init(["init 创建 review-state.json"]) --> InProg["IN_PROGRESS (round=1)"]
    InProg --> ConfirmGate{"pending_confirmation == true ?"}
    ConfirmGate -->|"是且未传 --confirm-revision"| Reject["拒绝执行 (非零退出)"]
    ConfirmGate -->|"否，或已传 --confirm-revision"| Run["run-round: Primary -> 落盘 -> Secondary -> 落盘"]
    Run -->|"CLI 超时/异常"| Aborted["ABORTED_CLI_ERROR<br/>(保留 failed_step 与 session_id)"]
    Aborted -->|"run-round 断点恢复"| InProg
    Run -->|"完整性违规"| IntegrityEsc(["ESCALATED_TO_HUMAN<br/>(failed_step=integrity)"])
    Run --> ModeCheck{"mode == advisory ?"}
    ModeCheck -->|"是"| AdvDone(["ADVISORY_DONE"])
    ModeCheck -->|"否 (iterative)"| Gate{"双裁决门禁"}
    Gate -->|"双 APPROVE"| Approved(["APPROVED"])
    Gate -->|"NEEDS_HUMAN_CLARIFICATION<br/>或 round >= max_rounds"| Escalated(["ESCALATED_TO_HUMAN"])
    Gate -->|"CHANGES_REQUESTED 且 round < max_rounds"| Revise["round += 1 -> 返回 REVISE"]
    Revise --> InProg
```

## 内置 Profile 与默认策略

| Profile | 适用对象 | 默认 `mode` | 修订前人工确认门禁 | 默认只读工具 / 轮数 |
| :--- | :--- | :--- | :--- | :--- |
| `spec` | 技术方案 / 架构 Spec | `iterative`（最多 3 轮） | 否 | `""` / `1`（传入 `--repo` 时自动开启 `Read,Grep,Glob` / `10`） |
| `diff` | Git Diff / PR 变更 | `advisory`（单轮只读） | 否 | `Read,Grep,Glob` / `5`（`--workspace-review` 时为 `15`） |
| `resume` | 求职简历（可配 `--context jd.md`） | `iterative` | **是**（需 `--confirm-revision`） | `""` / `1` |

同时支持 `--rubric <file>` 覆盖内置评审标准，以及可多次传入的 `--context <file>`。

## 环境要求

- Python 3.12+（零第三方依赖）
- 已安装并登录至少两个支持的 CLI Agent（内置适配器：`doubao`、`codebuddy`；Windows 下自动通过 WSL2 调用，Linux / macOS / WSL 原生环境直连）

## 快速开始

### 1. 审阅 Spec（存量项目建议传 `--repo` 穿透核对真实源码）
```bash
python3 scripts/review_runner.py init \
  --target docs/spec.md \
  --profile spec \
  --repo .

python3 scripts/review_runner.py run-round --state docs/reviews/review-state.json
```

### 2. 审阅 Git Diff
```bash
# 常规中小变更（内联模式，默认自动排除 lockfile/构建产物，超 60 KB 时 Fail-Fast 列出 Top-5 文件）
python3 scripts/review_runner.py init --git-diff "--staged" --repo .
python3 scripts/review_runner.py run-round --state .reviews/review-state.json

# 大型拆模块重构（目录引用模式：Prompt 仅含变更清单与 target.diff 路径，由 Agent 自主只读查阅）
python3 scripts/review_runner.py init --git-diff "HEAD~1..HEAD" --repo . --workspace-review
python3 scripts/review_runner.py run-round --state .reviews/review-state.json
```

### 3. 审阅求职简历（结合 JD，强制人工确认后再改稿）
```bash
python3 scripts/review_runner.py init \
  --target resume.md \
  --profile resume \
  --context target-jd.md

python3 scripts/review_runner.py run-round --state reviews/review-state.json
# 经人工确认修订后进入第 2 轮：
python3 scripts/review_runner.py run-round \
  --state reviews/review-state.json \
  --changelog changelog-r2.md \
  --confirm-revision
```

### 4. 同目录复用会话 & 互换主辅 Agent
```bash
# 同目录重开新 Review：--force 默认按 Agent 名自动继承上次 session_id（加 --fresh-sessions 可清零）
python3 scripts/review_runner.py init --target docs/spec.md --force

# 互换主辅顺序
python3 scripts/review_runner.py init --target docs/spec.md --primary codebuddy --secondary doubao
```

### 5. 接入本地浏览器桥（`openai-compat`）与标准 ACP Agent（`acp`）
```bash
# 零 OpenAI API Key：Primary 通过本地加固后的浏览器桥（如 AI-Bridge）调用已登录的 ChatGPT 网页版，
# Secondary 通过标准 ACP 调用 CodeBuddy
export BRIDGE_API_KEY="$(cat /path/to/AI-Bridge/.ai-bridge-api.token)"

python3 scripts/review_runner.py init \
  --target docs/spec.md \
  --primary openai-compat \
  --primary-base-url http://127.0.0.1:4317/v1 \
  --primary-model bridge-chatgpt \
  --primary-api-key-env BRIDGE_API_KEY \
  --secondary acp \
  --secondary-acp-cmd "codebuddy --acp"

python3 scripts/review_runner.py run-round --state docs/reviews/review-state.json
```
> - `openai-compat` 通过本地 `reviews/sessions/<sid>.json` 自动维护多轮历史；密钥仅通过 `--primary-api-key-env <ENV_NAME>`（或 `--secondary-api-key-env`）从运行时环境变量读取，严禁明文写入状态文件或仓库。
> - **本地浏览器桥安全提示**：启动本地桥接服务（如 `AI-Bridge`）时，务必启用 `BRIDGE_API_KEY` 鉴权并关闭 `Access-Control-Allow-Origin: *`，避免任意网页通过浏览器向 `127.0.0.1` 发起跨域调用。
> - `acp` 通过标准 JSON-RPC 2.0 over stdio 对接任意 ACP v1 代理（如 `doubao acp serve`、`codebuddy --acp`、`codex-acp`、`claude-agent-acp`），并在 `session/request_permission` 中按 `readonly_tools` 动态放行/拒绝工具请求（前提：目标 ACP Agent 未开启 auto-approve）。

## 作为 Agent Skill 安装

本仓库根目录即遵循标准 Agent Skills 目录布局（`SKILL.md` + `scripts/` + `profiles/` + `references/`），且限定为**仅显式触发**。直接克隆至对应宿主的 skills 目录即可（无需复制多份文件）：

```bash
git clone https://github.com/bosiam/multi-agent-review.git ~/.gemini/config/skills/multi-agent-review
```

## 扩展自定义 Agent Adapter

在 `scripts/cli_adapters.py` 中继承 `AgentAdapter` 并调用 `register_adapter(...)` 即可接入新 CLI（或未来的 ACP 通用客户端），CLI 参数 `--primary` / `--secondary` 会自动从 `ADAPTER_REGISTRY` 读取，状态机零改动：

```python
from cli_adapters import AgentAdapter, register_adapter

class MyAgentAdapter(AgentAdapter):
    name = "my-agent"
    supports_readonly_tools = True

    def invoke_raw(self, prompt, *, workdir, session_id, is_resume, schema_json, options, use_wsl, runner):
        # 调用外部 CLI 或 ACP 客户端，返回 (session_id, reply_text)
        ...

register_adapter(MyAgentAdapter())
```

## 运行测试

```bash
python3 -m unittest discover -s tests -v
```

## Roadmap

- 支持多源外部意见（如网页问答）的标准化导入与跨源溯源汇总。
- 面向独立浏览器桥接场景的原生 `web-acp-bridge` 探索。

## License

MIT
