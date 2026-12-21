---
name: multi-agent-review
description: >-
  仅在用户显式点名 "multi-agent-review" 或明确要求启动「多 Agent 交叉审稿（支持 spec / diff / resume）」流程时调用。
  严禁在常规写文档、普通代码评审或头脑风暴场景下自动触发（ONLY invoke when explicitly requested; NEVER auto-trigger）。
---

# 通用多 Agent 交叉审稿流程（`multi-agent-review`）

<EXPLICIT-INVOCATION-ONLY>
如果用户没有**显式要求**执行 `multi-agent-review` 或启动多 Agent 交叉审稿，请立即停止并退出本技能。严禁在常规任务中自动激活。
</EXPLICIT-INVOCATION-ONLY>

## 流程概览

本技能采用「**宿主编排 Agent（Orchestrator）+ 主审（Primary）+ 交叉复审（Secondary）**」三方结构，可平滑迁移至任意支持 Agent Skills 规范的宿主运行：
1. **宿主编排 Agent（当前宿主）**：准备待审对象、调用确定性脚本 [scripts/review_runner.py](./scripts/review_runner.py)、综合双份意见并在获批后修订。
2. **Primary（主审，默认 `doubao`）**：独立初审待审对象，跨轮复用同一会话。
3. **Secondary（交叉复审，默认 `codebuddy`）**：同时审阅待审对象与当轮 Primary 报告，逐条复核主审意见（`primary_findings_audit`: `AGREE` / `DISAGREE` / `PARTIAL`）并排查盲区，跨轮复用同一会话。

> 切换宿主（例如改由 Doubao 作为宿主编排者）时，请通过 `--primary` / `--secondary` 指定异构审稿 Agent，避免同源模型自审。

### 内置 Profile 与默认策略

| Profile | 适用对象 | 默认 `mode` | 人工确认硬门禁 | 默认只读工具 |
| :--- | :--- | :--- | :--- | :--- |
| `spec` | 技术方案 / Spec（[profiles/spec.md](./profiles/spec.md)） | `iterative` | 否 | `""` |
| `diff` | Git Diff / PR（[profiles/diff.md](./profiles/diff.md)） | `advisory`（只提意见，1 轮结束） | 否 | `Read,Grep,Glob` |
| `resume` | 求职简历（[profiles/resume.md](./profiles/resume.md)） | `iterative` | **是**（需 `--confirm-revision`） | `""` |

同时支持 `--rubric <file>` 覆盖内置 Rubric，以及可多次传入的 `--context <file>`（附带 JD、关联文档或网页问答记录）。

## 执行步骤

> 以下所有命令中的 `scripts/review_runner.py` 均指本技能目录下的相对路径。Windows 下默认自动走 WSL2 调用外部 CLI；Linux / macOS / WSL2 原生环境下自动直连（也可用 `--wsl` / `--no-wsl` 显式覆盖）。

### 第一步：初始化状态（`init`）

```bash
# 1) 审阅 Spec / 简历（存量项目 Spec 强烈建议附带 --repo 以穿透核对真实源码）
python3 scripts/review_runner.py init \
  --target "<待审文件路径>" \
  --profile spec \
  --repo "<可选关联仓库目录>" \
  --context "<可选参考文件1>"

# 2) 审阅 Git Diff（常规中小改动用内联模式；大型拆模块重构加 --workspace-review）
python3 scripts/review_runner.py init \
  --git-diff "--staged" \
  --repo "<仓库目录>" \
  [--workspace-review]

# 3) 接入 OpenAI 兼容端点（本地加固浏览器桥如 AI-Bridge / Ollama）或标准 ACP 代理
python3 scripts/review_runner.py init \
  --target "<待审文件路径>" \
  --primary openai-compat --primary-base-url "http://127.0.0.1:4317/v1" --primary-model bridge-chatgpt --primary-api-key-env BRIDGE_API_KEY \
  --secondary acp --secondary-acp-cmd "codebuddy --acp"

# 4) 同目录重开新 Review（--force 默认按 Agent 与后端配置自动继承旧会话；想清零重开加 --fresh-sessions）
python3 scripts/review_runner.py init \
  --target "<待审文件路径>" --force [--fresh-sessions]
```

- 已存在 `review-state.json` 时 `init` 默认拒绝覆盖，需显式传 `--force` 或改用新的 `--reviews-dir`。
- `--git-diff` 默认自动排除锁文件与构建产物（`package-lock.json`、`uv.lock`、`*.min.js`、`*.map` 等）；目标内容默认受 `--max-target-chars 60000` 体积硬门禁保护，超限时直接报错并列出 Top-5 大文件引导按目录拆审（严禁静默截断）。

### 第二步：执行审稿轮次（`run-round`）

```bash
# 第 1 轮（--state 为权威入口；单文件模式亦可用 --target 别名）
python3 scripts/review_runner.py run-round --state "<reviews-dir>/review-state.json"

# 第 2 / 3 轮（附带修订说明；resume 等需确认场景须带 --confirm-revision）
python3 scripts/review_runner.py run-round \
  --state "<reviews-dir>/review-state.json" \
  --changelog "<changelog.md 路径>" \
  --confirm-revision
```

根据输出 JSON 的 `status` 与 `next_action` 决策：
- `ADVISORY_DONE`：单轮只读意见已输出完毕，呈交双份审稿报告并**结束**。
- `FINALIZE`（`status == "APPROVED"`）：双方 `APPROVE`，正式定稿并**结束**。
- `REVISE`（`status == "IN_PROGRESS"`）：
  - 若 `pending_confirmation == true`（如 `resume` 场景）：**严禁直接修改原稿**，先向用户呈交双份审稿报告与拟修订清单，待用户明确同意后才修改原稿并携带 `--confirm-revision` 执行下一轮。
  - 若 `pending_confirmation == false`：综合双份意见（重点评估 `DISAGREE` / `PARTIAL` 分歧）独立判断后修订原稿，写明修订说明并进入下一轮。
- `ESCALATE`（`status == "ESCALATED_TO_HUMAN"`）：任一方返回 `NEEDS_HUMAN_CLARIFICATION`、满 3 轮未收敛、或触发完整性违规（`failed_step == "integrity"`），呈交 `escalation-summary.md` 由人工裁决并**结束**。

### 第三步：异常与断点恢复
- 若发生 `ABORTED_CLI_ERROR`，脚本已保留 `failed_step`（`refresh` / `primary` / `secondary`）与已获取的 `session_id`；恢复时直接重跑 `run-round` 即可跳过已完成阶段（Secondary 失败恢复不会重复调用 Primary）。
- 若命中 `failed_step == "integrity"`（目标文件或仓库工作区在审稿期间被意外改动），状态已锁定为终态 `ESCALATED_TO_HUMAN`，严禁自动续跑。

## 适用边界与大变更审稿指引
- **存量项目 Spec 核对真实代码**：对已有代码库写演进 Spec 时，务必传 `--repo <仓库目录>`，脚本会自动开启只读查阅工具（`Read,Grep,Glob`）并切入仓库根目录，让审稿方穿透核对真实代码契约，避免纸上谈兵。
- **大型拆模块重构（> 60 KB Diff 或含大量新增模块）**：直接加 **`--workspace-review`** 启用目录引用模式——Prompt 只传递 1~2 KB 的变更清单（`git status` 含未跟踪新文件 + `git diff --stat` + `target.diff` 快照路径），由 Agent 在同一会话内自主按需查阅文件，无需人工拆批或 `git add -N`；若使用内联模式则建议控制在 30~40 KB 内并先对新文件执行 `git add -N`。
- **同目录多次 Review 会话复用**：`init --force` 默认按 `(agent, 后端配置)` 复合键自动继承旧 `review-state.json` 的 `session_id`；当会话历史过长需要清零时，加 `--fresh-sessions` 即可。
- **外部端点与 ACP 前置条件**：`openai-compat` 无本地文件系统访问能力，禁止与 `--workspace-review` 同用（内联 `git diff`/Spec 模式下自动降级为纯文本评审），且连接本地浏览器桥时务必启用 `BRIDGE_API_KEY` 鉴权并关闭通配符 CORS（仅通过 `--*-api-key-env` 注入环境变量）；`acp` 适配器依赖目标 ACP Agent 未开启 auto-approve/YOLO 模式以使 `session/request_permission` 只读拦截生效，且由事后完整性校验兜底。

## 硬性红线
- **严禁超过 `max_rounds`（默认 3 轮）**，严禁绕过 `pending_confirmation` 硬门禁。
- **严禁使用 `-c/--continue`** 按目录猜会话，且续接失败严禁静默新开会话。
- **`--readonly-tools` 仅允许空串或 `Read,Grep,Glob` 子集**，禁止授予写/执行工具。
- **严禁自动 `git commit` 或 `git push`**。
