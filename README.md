# AI Native — Loop Engine 完全使用指南

## 概述

AI Native 是一套 spec 驱动的开发编排系统，由三层组成：

| 层 | 名称 | 职责 |
|----|------|------|
| Phase 0 | Setup | 初始化需求、Git worktree、注册 |
| Layer 1 | Spec Session | AI 管理 spec 的 SCORE 往返（Dashboard + 评分 + 精炼） |
| Layer 2 | Scheduler | 定时轮询 + 自动派发（纯 Python，不依赖 AI） |

核心概念：

- **需求 (requirement)**：一个业务目标，如"战略备货系统升级"
- **项目 (project)**：一个 Git 仓库，需求可能涉及多个项目
- **模块 (module)**：一个 spec 文件 + 对应代码，最小编排单元
- **状态机**：DRAFT / PARTIAL / READY / NEEDS_REFINEMENT / BLOCKED / SYNCED，动作链 SCORE → MAKER_STEP0 → STEP1_RED → STEP2_GREEN → CHECKER → CODE_REVIEW → SYNCED

---

## 一、从零搭建

### 前置条件

- Python ≥ 3.9
- Git
- **一个 agent 后端**：引擎每一步都要拉起一个非交互 agent 会话，这是唯一的运行时依赖。用哪个由
  `LOOP_ENGINE_AGENT_CLI` 选择（默认 `qodercli`），两个都已实现：
  - `qodercli`：需要 Node.js（CLI 本身按 qodercli 的安装方式装，引擎不代装它）
  - `pi`：需要 pi CLI 可用**且已完成鉴权**，另需 `pi-mcp-adapter` 扩展包——`--mcp-config` 不是 pi 核心的
    flag，而是这个包注册的。装法与全部可选 env 见「换到 pi 后端安装」

### 平台支持

- **macOS / Linux**：原生支持（锁机制依赖 `fcntl.flock`，Unix-only）
- **Windows**：未验证。核心逻辑是纯 Python，但 flock 锁、audit hook 与命令行 shim 是 shell/Unix 机制、定时轮询依赖 crontab——需在 WSL 或 Git Bash 下运行，并用任务计划程序替代 crontab。

### 安装

```bash
# 1. 克隆代码到 ~/loop_engine（位置可自选，self-install 会自适应）
git clone <repo-url> ~/loop_engine
cd ~/loop_engine

# 2. 安装：生成 shim（~/.local/bin/loop_engine，指向当前代码目录）
#    + 5 个 skill + 数据目录（~/.qoder/loop_engine）
#    数据目录与后端无关；skill 落在哪个目录由 agent 后端决定。
#    这条命令装的是默认的 qodercli 后端，pi 见下一节
python3 __main__.py self-install

# 3. 验证
loop_engine self-check
```

预期输出：

```
Check               Status   Detail
------------------------------------------------------------
CLI                 OK       available
Skill-spec-session  OK       /Users/.../spec-session/SKILL.md
Skill-prd-to-spec   OK       /Users/.../prd-to-spec/SKILL.md
Skill-grill-me      OK       /Users/.../grill-me/SKILL.md
Skill-requirement-register OK  /Users/.../requirement-register/SKILL.md
Skill-manual-loop   OK       /Users/.../manual-loop/SKILL.md（手动调试：先 manual-begin 持锁）
Data dir            OK       /Users/.../.qoder/loop_engine
Registry            OK       0 requirement(s) registered
Tests               OK       640 passed, 1 skipped in 54.35s

System ready.
```

> 上面是**默认 qodercli 后端**下的样子。pi 后端下所有 `Skill-*` 行会指向 `~/.pi/agent/...`
> （路径不对就是 env 没带在命令前面），`Data dir` 那行不变——它不跟着后端走。`Tests` 那行随测试增删浮动。

### 运行时 venv：解释器由 uv 托管

`~/.local/bin/loop_engine` 指向 `~/.local/share/loop_engine/venv/bin/python`。venv 只隔离包、不隔离
解释器——它的 `python` 是指向 Homebrew Cellar 的符号链接，所以 `brew upgrade` + `brew cleanup` 可能把
解释器删掉（python3.14 就是这么丢的），连带 aibot daemon 和 crontab 一起停摆。因此 venv 建在 **uv 托管的
解释器**上（`~/.local/share/uv`，brew 碰不到）。

重建（同时把 shim 重写到新的 venv python）：

```bash
loop_engine self-install --rebuild-venv
```

等价于：

```bash
uv venv --python 3.14 ~/.local/share/loop_engine/venv          # 目录已存在时加 --clear
uv pip install --python ~/.local/share/loop_engine/venv/bin/python -e ".[dev]"
```

注意：

- venv 由 uv 创建，**里面没有 pip**。加包用 `uv pip install --python ~/.local/share/loop_engine/venv/bin/python <pkg>`。
- PyPI 直连慢时用镜像，不改任何配置：`UV_DEFAULT_INDEX=https://mirrors.aliyun.com/pypi/simple uv pip install ...`
- `cryptography` 上限是 `<49`：49+ 在 macOS x86_64 上只发 arm64 wheel，缺 Rust 工具链时会退化成源码构建并失败。
- 重建后要重启 aibot 才生效：`launchctl kickstart -k gui/$(id -u)/com.loopengine.aibot`
  （必须走 launchd，不要用 `aibot stop` + `nohup aibot start`，见「aibot 重启与防睡眠」）

### 换到 pi 后端安装

`LOOP_ENGINE_AGENT_CLI` **每个进程启动时各读一次**（`agent_cli.backend()`），没有任何「写进配置文件」
的形态。所以换后端不是装一次就完事，而是**凡是拉起 agent 的入口都要带上它**——漏一个，那个入口就
静默跑在 qodercli 上：同一份代码两种结果，排查时最不容易想到这一层。

```bash
# 1. pi 就绪判据（引擎不代管凭证，列不出型号就别往下走）
pi --list-models

# 2. MCP 适配包。`--mcp-config` 不是 pi 核心的 flag，是 pi-mcp-adapter 注册的；
#    没有它，循环步骤带的 minimal_mcp.json 没人解析，codegraph 进不了会话。
pi install npm:pi-mcp-adapter        # 效果 = 往 ~/.pi/agent/settings.json 的 packages 数组加一行

# 3. 带 env 安装：5 个 skill → ~/.pi/agent/skills/
#    （qodercli 下是 ~/.qoder/skills；pi 也扫共享的 ~/.agents/skills，我们刻意不往那里装）
LOOP_ENGINE_AGENT_CLI=pi python3 __main__.py self-install
LOOP_ENGINE_AGENT_CLI=pi loop_engine self-check
#    self-check 的 Skill-* 行应指向 ~/.pi/agent/...；指向 ~/.qoder/... 就是 env 没带上

# 4. 数据目录不随后端变：仍是 ~/.qoder/loop_engine（registry / runs / pending / audit.log /
#    sessions / 本机 agent_models.json）。换后端不需要搬状态。
```

`pi-subagents` **不需要**：循环的 MAKER/CHECKER 步骤从不派发子代理（就是「普通会话 + 引擎拼的
system prompt」），仓库也不再附带子代理定义。

**必须带 env 的四个入口**（缺一个就是「半台机器在跑 pi」）：

| 入口 | 写法 | 为什么单独列 |
|---|---|---|
| crontab 轮询 / 会话清理 | `*/10 * * * * LOOP_ENGINE_AGENT_CLI=pi ~/.local/bin/loop_engine poll` | cron **不读 `~/.bashrc`**，在 profile 里 `export` 对它无效，env 必须写在命令前面 |
| 飞书守护进程 | `LOOP_ENGINE_AGENT_CLI=pi loop_engine feishu start` | G 问答是它的子进程，env 从它继承 |
| aibot 守护进程 | `LOOP_ENGINE_AGENT_CLI=pi loop_engine aibot start` | 同上 |
| 手动 `run` / `next` | 同一 shell 里 `export`，或逐条前缀 | 手跑一次很容易忘了带 |

**换后端要重启守护进程**：常驻的 feishu / aibot 进程带的是它启动那一刻的 env，改 env 不重启就是旧后端。
`next` / `run` 由 cron 和 `dispatch` 每次 fork 新进程，改完即生效。重启守护进程是生产动作——先确认没有
在飞步骤（`ps` 查 `loop_engine run`），并知道飞书那条 WS 长连接断开的几秒内**用户消息不补推**。
macOS 的 aibot 由 launchd 托管并用 `caffeinate -i` 防止空闲睡眠；重启必须用
`launchctl kickstart -k gui/$(id -u)/com.loopengine.aibot`，不要用 `aibot stop` + `nohup aibot start`（见「aibot 重启与防睡眠」）。

| 可选 env | 作用 | 默认值 |
|---|---|---|
| `LOOP_ENGINE_PI_BIN` | pi 可执行文件 | `which pi`，再退到 `~/.nvm/versions/node/v22.22.0/bin/pi` —— 兜底路径**写死了 node 版本**，换版本且没进 PATH 时靠这个 env 救 |
| `LOOP_ENGINE_PI_TOOLS` | 循环步骤的 `--tools` 白名单 | `read,grep,find,ls,bash,edit,write,mcp` |
| `LOOP_ENGINE_PI_CHAT_TOOLS` | G 问答的白名单（少一个 `mcp`：G 从 `state.json` 取答案，MCP 只会拖慢人在等的这条回复） | `read,grep,find,ls,bash,edit,write` |
| `LOOP_ENGINE_PI_CHAT_EXTENSION` | 审计桥 `.ts` 的路径 | 仓库内 `wecom_server/hooks/pi_audit_bridge.ts` |

**G 问答的审计链在 pi 下是一个扩展文件**。qodercli 每次调用可以收 `--settings` JSON，pi 的对应物
（扩展侧事件 `tool_call`）只能来自**已加载的扩展**，所以 chat argv 上会多一个 `-e <pi_audit_bridge.ts>`：
它把 pi 的工具事件映射成 `audit_hook.sh` 的 stdin 契约，再 `spawnSync` 同一个 shell 钩子——**守卫逻辑
只有一份**，改 `audit_hook.sh` 两个后端同时生效。安装面有两个坑：

- **非 editable 安装要确认 `.ts` 真的进了包**：`pyproject.toml` 的 `package-data` 里 `wecom_server = ["hooks/*.sh", "hooks/*.ts"]`，老 wheel 没有 `.ts`。
- **文件缺失时不挂 `-e`**：pi 对加载失败的扩展是 rc=1 **硬失败**，一个打包缺漏不该让整个微信问答瘫痪。`agent_cli.chat_audit_mode()` 因此是三态——`"settings"` / `"extension"` / `""`，`.ts` 不在时报 `""` 并由 router 首轮打一条 warning：问答照常可用，只是**没有守卫**（漏登记纠正链也随之失效）。这条 warning 值得看一眼再开跑。

**装完验一次（真实 pi + 真实 Maven，不碰生产）**：

```bash
LOOP_ENGINE_PI_E2E=1 python3 -m pytest -s tests/test_pi_e2e.py
```

显式 opt-in，默认不跑（普通 CI 里真假执行不混）。其中进程所有权相关用例依赖 BSD `ps`，只在 macOS 运行（Linux CI 会 skip）。harness 自己建隔离树：`HOME` / XDG /
`PI_CODING_AGENT_DIR` / `LOOP_ENGINE_DATA_DIR` / `MAVEN_*` / `GIT_CONFIG_*` 全部指进临时目录，
`skills/` 从仓库拷进去；凭证只把 `auth.json` **符号链接**过去、型号目录按文件复制，
全程不读不打印内容。找不到 pi 可执行文件或 MCP 适配包时判 **blocked 并说明原因**，不算通过也不算失败。
可选覆盖：`LOOP_ENGINE_PI_E2E_NATIVE_BIN`、`LOOP_ENGINE_PI_E2E_ADAPTER`。整体预算约 59 分钟。

**普通 CI**：`.github/workflows/ci.yml` 在每次 push / PR 跑全量 pytest（Python 3.12，安装 `pytest requests cryptography`）。

**真实长连接冒烟**（默认不跑，也不在 CI 跑）：

```bash
loop_engine aibot stop   # 同一 Bot ID 只允许一条活跃连接
LOOP_ENGINE_LIVE_SMOKE=1 python3 -m pytest -s tests/test_live_smoke.py
# 冒烟后恢复：launchctl kickstart -k gui/$(id -u)/com.loopengine.aibot
```

探针读取 `~/.qoder/loop_engine/aibot.json` 的凭证真实订阅，要求 `errcode=0`；daemon 的控制端口仍有响应时直接 fail，避免把正在服务的连接踢掉。

> **临时目录不是沙箱**：pi 没有逐工具确认、也没有沙箱，`--tools` 白名单就是全部的收敛手段。
> 同理，需求 root 路径必须 `realpath(root) == root`——macOS 的 `/tmp`、`mktemp -d` 都在符号链接后面，
> qodercli 按解析后的真实路径存会话目录，未解析的 root 会让第二步对着已存在的 sid 传 `--session-id`
> 而 **rc=42 硬失败**。

### 定时轮询（crontab，每台机器手动配置）

```bash
crontab -e
*/10 * * * * ~/.local/bin/loop_engine poll
0 3 * * 1 ~/.local/bin/loop_engine session-clean
```

> 用 pi 后端时这两行都要把 env 写在命令前面（`*/10 * * * * LOOP_ENGINE_AGENT_CLI=pi ~/.local/bin/loop_engine poll`），
> cron 不读 `~/.bashrc`。见「换到 pi 后端安装」。

---

## 二、注册一个需求

需求根目录是一个**中立目录**，不隶属于任何项目。每个项目通过 Git worktree 挂载到根目录下。

### 简单注册（已有现成目录结构，不创建 worktree）

```bash
loop_engine requirement-add <requirement-name> /path/to/root \
  --description "需求描述，用于语义匹配"
```

### 从 PRD 文档一键初始化（推荐）

一条命令完成：解析 PRD → 创建 worktree → 写 PRD 摘要 → 注册。

```bash
loop_engine requirement-add <name> <root-path> \
  --prd doc.md \
  --change <change-id> \
  --projects name=path,name=path \
  --modules "模块A,模块B"    # 可选：只注册指定模块，默认从 ## 标题推断
```

`--projects` 的 `name=path` 中：
- `name` — 项目在根目录下的目录名（也是 worktree 名）
- `path` — 源 Git 仓库路径（**不需要 cd 进去**，loop engine 自动创建 worktree）

**单项目示例：**

```bash
# 根目录 ~/loop-work/stockup 自动创建，下面挂载一个 worktree
loop_engine requirement-add strategic-stockup-system-upgrade \
  ~/loop-work/stockup \
  --prd ~/docs/prd-strategic-stockup.md \
  --change ssu-001 \
  --projects backend=~/IdeaProjects/zkh-opc-sna
```

结果目录结构：
```
~/loop-work/stockup/
├── backend/              ← Git worktree (feature/ssu-001), 源 = ~/IdeaProjects/zkh-opc-sna
├── .loop/
│   ├── state.json        ← 模块状态
│   └── prd_summary.json  ← PRD 摘要（/prd-to-spec 的输入）
└── openspec/             ← /prd-to-spec 运行后生成 artifacts
```

**多项目示例：**

```bash
# 一个需求涉及后端 + 前端两个仓库
loop_engine requirement-add cross-dock-system \
  ~/loop-work/cross-dock \
  --prd ~/docs/prd-cross-dock.md \
  --change cd-001 \
  --projects backend=~/repos/backend-service,frontend=~/repos/web-portal
```

结果目录结构：
```
~/loop-work/cross-dock/
├── backend/              ← worktree from ~/repos/backend-service, branch feature/cd-001
├── frontend/             ← worktree from ~/repos/web-portal, branch feature/cd-001
├── plans/                ← MAKER_STEP0 写的执行计划，按 <change_id>/<module>-plan.md 分目录
├── LOOP_REPORT.md        ← 整个需求的模块状态表（一份，不按 change 复制）
├── .loop/
│   ├── state.json
│   └── prd_summary.json  ← PRD 摘要（/prd-to-spec 的输入）
└── openspec/             ← /prd-to-spec 运行后生成 artifacts（proposal/design/specs/tasks）
```

> `plans/` 与 `LOOP_REPORT.md` 是引擎产物，**不放进 openspec 变更包**：`openspec archive` 会把整个
> 变更目录搬进 `changes/archive/<date>-<name>/`，包内的 plan 会连带离开 `state.json` 记录的路径，
> 而 plan_hash/gap audit/`ever_synced` 回填这些按路径找文件的读者不会报错，只会静默失配。

`--prd` 自动完成：

1. 解析 PRD 中 `##` 标题作为模块（或用 `--modules` 指定）
2. 为每个项目创建 Git worktree + feature branch
3. 初始化 `.loop/state.json`，所有模块状态为 DRAFT
4. 写入 `.loop/prd_summary.json`（PRD 摘要：模块名 + 各节内容 + 项目信息）
5. 注册到 registry

> 注意：`--prd` 不再直接生成 spec 文件。spec 由 qodercli 侧的 `/prd-to-spec` skill 根据 PRD 摘要生成（见下）。

**下一步（两条路径，任选其一）：**

- **终端**：在 qodercli 中运行 `/prd-to-spec`，它会读取 PRD 摘要并驱动 openspec 生成 artifacts（proposal → design → specs → tasks）；然后唤起 `@spec-session`，它将展示 Dashboard、对 DRAFT 模块自动调用 grill-me 澄清需求，然后驱动 SCORE 往返直至 READY。
- **微信（推荐，全程微信闭环）**：注册本身也可以在微信里完成——直接发 PRD 路径 + 需求名/根目录/change-id/项目仓库（缺的参数 G 会逐个问），G 自动执行 `requirement-add --prd` 并汇报结果。之后说"按 PRD 生成 spec"生成 artifacts，G 自动进入 grill-me 澄清，定稿后 G 以 `__JSON_ACTION__` 动作块登记 spec，微信"批准执行"即进入调度器。全程无需打开终端/qodercli。

### 查看所有已注册需求

```bash
loop_engine requirement-list
```

---

## 三、初始化状态（每个需求只需一次）

如果注册时没有使用 `--prd`，需要手动初始化状态：

```bash
loop_engine init --root /path/to/your-project
```

这会在项目根目录创建 `.loop/state.json` 和 `openspec/` 目录。

> 使用 `--prd` 注册时，初始化已自动完成，无需再执行此步骤。

### 环境上下文（数据库 / Nacos / 网关）

需求涉及的运行时环境（数据库 UAT/PROD、Nacos namespace/dataID、API 网关等）存放在 `.loop/context.json`（机器本地，不入库）。敏感值只写环境变量引用（`password_env`），不存明文：

```json
{
  "databases": {
    "uat": {"host": "10.x.x.x", "port": 3306, "name": "wms_uat", "password_env": "DB_UAT_PASSWORD"}
  },
  "nacos": {"namespace": "cross-dock-v2", "data_ids": ["wms-inbound.yml"]}
}
```

**写入**：注册时用 `--context <json文件>`（`setup` / `requirement-add --prd` 均支持）；已注册的需求用：

```bash
loop_engine context --root <req_root> set --file /path/context.json
loop_engine context --root <req_root> show
```

**消费**：`loop_engine next` 会把 context 合并进 directives 的 `context.environment`，MAKER/Checker 据此配置 dgate CLI、Nacos MCP 等访问；loop engine 自身不连接任何服务，只透传。

---

## 四、手动运行（"手动试点"模式）

在需求根目录上操作，**不需要 cd 进任何项目目录**。切换不同需求只需换 `--root`：

```bash
# 1. 查看状态
loop_engine status --root ~/loop-work/stockup

# 2. 路由下一步 → directives
loop_engine next --root ~/loop-work/stockup

# 3. 查看 directives 的输出，按指示干活
#    - SCORE：给 spec 打分，写 result.md
#    - MAKER：实现代码
#    - CHECKER：验证一致性
#    - CODE_REVIEW：审查代码
cat ~/loop-work/stockup/.loop/result.md

# 4. 提交结果，状态机推进
loop_engine commit --root ~/loop-work/stockup

# 5. 重复 1-4 直到 SYNCED

# 切换到另一个需求（状态隔离，切换无损）
loop_engine status --root ~/loop-work/cross-dock
```

### SCORE 往返详细流程

`next` 路由到 SCORE 时：

1. `next` → 输出 directives，包含 `spec_path` 和评分标准
2. 默认先跑确定性口径预检（`spec_consistency.py`）：开关场景前置、KLS 入站/出站公共头、同一动作前/后时序、并列条件报错文案的 Scenario 覆盖、校验项数与被引用定义是否一致。
   有 finding 时不调用模型、不写 `score_history`、不改状态，直接推送带行号的清单；`--skip-precheck` 可跳过
3. 打开 spec 文件，对照评分标准打分，将结果写入 `.loop/result.md`（格式按 directives 要求）
4. 第一次 `commit` 只校验并暂存第 1 次采样（返回 `next_action=SCORE`）；
   在全新 session 再跑一次 SCORE，第二次 `commit` 合并两次结果后才落状态与 `score_history`
5. 合并规则：逐维取最严 verdict、缺口/跨模块矛盾取并集去重、按合并结果确定性重算分数；
   两次都全 strong 且无矛盾才 PASS，≥90 转 READY，否则转 NEEDS_REFINEMENT
6. NEEDS_REFINEMENT：精炼 spec.md，重新打分直到 READY

### 完整链路预览

```
SPEC_CHANGED → CLASSIFY_CHANGE ─→ 轻量 → CHECKER
                                └→ 重量 → SCORE ─→ MAKER_STEP0

READY → SCORE → MAKER_STEP0 → MAKER_STEP1_RED → MAKER_STEP2_GREEN → CHECKER

MAKER_STEP1_RED ← 编辑 plan 后 plan_hash 变更（PLAN_CHANGED，重跑实现）

CHECKER ─→ 硬错误 → MAKER_FIX ─→ CHECKER（最多 3 次，用尽转 BLOCKED）
        │
        ├→ 软警告 → GRAY_LIST（微信裁决，带 spec↔代码证据对照）
        │             ├─ 全部接受 → MAKER_FIX → CHECKER
        │             ├─ 全部拒绝 → ALIGN_DOCS → CHECKER（拒绝项不再重复检出）
        │             └─ 混合     → MAKER_FIX + ALIGN_DOCS → CHECKER
        │
        └→ 一致 → CODE_REVIEW → CODE_REVIEW_FIX(可选, 1 次) → SYNCED

BLOCKED（hard_errors 用尽 / 审查修复用尽 / 最终门禁失败）：需人工介入。
  质量类阻塞改 spec 后恢复；门禁类阻塞可 regate 只重跑门禁（见「BLOCKED 的恢复」）
```

> **ALIGN_DOCS 文档分工**：spec.md 只承载**契约**（字段表、API 签名、状态机、业务规则、Scenarios）；**实现细节**（事务边界、IO 位置、算法参数、技术决策）写入 `openspec/changes/<change_id>/design.md`；plan.md 更新任务描述、文件归属、数据流。Checker 拒绝的每条警告按归属写入对应文档——契约分歧改 spec.md，实现层分歧改 design.md。

---

## 五、Layer 2 调度器（自动轮询）

调度器自动检测需求状态变化并派发任务。

### 一次轮询

```bash
loop_engine poll
```

检测所有注册需求的状态变化，输出：

```
Poll results:
  strategic-stockup-system-upgrade: SPEC_CHANGED (module: stock-creation)
  strategic-stockup-system-upgrade: READY_PENDING (module: ai-recommend)
  No pending work.
```

### 查看待办

```bash
loop_engine pending
```

### 批准自动执行

```bash
# 批准单个需求
loop_engine approve strategic-stockup-system-upgrade

# 批准所有可执行的待办
loop_engine approve --all
```

### 运行一个需求（从当前状态到完成或阻塞）

```bash
loop_engine run strategic-stockup-system-upgrade
```

### 只跑 SCORE（不批准、不进实现）

```bash
loop_engine score strategic-stockup-system-upgrade            # 自动选唯一的可评分模块
loop_engine score strategic-stockup-system-upgrade --module ai-recommend
```

只执行 SCORE 一步（内部固定两次独立采样并合并）：第二次采样合并 commit 后立即停止，状态落在
READY（≥90）或 NEEDS_REFINEMENT（<90），不进入 MAKER。用于「先看评分再决定是否批准执行」，也是 spec 精炼后重评的唯一入口
（NEEDS_REFINEMENT 本来就不能被 approve 驱动）。

- 可评分状态：PARTIAL / READY / NEEDS_REFINEMENT；DRAFT（未登记）、BLOCKED、SYNCED 会被拒绝
- 同一需求有多个可评分模块时必须用 `--module` 指定（key 或裸模块名均可）
- 不消耗、也不清除已有的「批准执行」授权；灰名单草稿未裁决时同样拒绝
- **同 hash 复用**：spec 字节未变（`last_score_hash` == 磁盘 md5）时直接沿用上次评分、不再调用 LLM；
  `--force`（聊天里「强制评分」）才重打。这保证同一份 spec 不会出现两个不同的分数
- **评分前口径预检**：默认先跑确定性一致性检查，发现机械口径冲突时不调用模型、直接推送行号清单；
  `--skip-precheck` 仅用于确认预检误报时临时放行
- 每次评分把 `{hash, 分数, cross, 维度, 缺口数, 矛盾数, 双采样分数, 矛盾摘要}` 追加到模块的
  `score_history`（保留 10 条，`查看评分` 显示趋势）；结项/阻塞时向
  `~/.qoder/loop_engine/score_calibration.jsonl` 追加一行实现期指标，供评分等级校准
- 评分机制后续改进（确定性事实 / 等级门禁）见 `docs/SPEC_SCORE.md`（内部文档、不随仓库分发）

> 有未裁决的灰名单草稿时 `run` 直接拒绝执行（与 `approve`/自动派发同一道闸）：
> `machine.next()` 在草稿未裁决前拿不到 `_gray_resume`，硬跑会退回 SCORE 把整链
> 重付一遍。先 `resolve-draft` 裁决，再 run。

### run 的通知流

| 时机 | 内容 |
|---|---|
| 每步 commit 成功 | `第 N 步 <ACTION> 完成（M 分钟 · 模块 <name>）→ <下一动作>` |
| 模块转入 BLOCKED | **立即**一条：模块 key、`block_reason`、最多 3 条未清零问题（每条截断 160 字）、建议 |
| run 结束 | 成功 / 暂停（灰名单、无推进）/ 失败，附步数与耗时 |

阻塞通知的判定看**模块真实 status**，不看 `next_action`：最终测试红灯时
`_execute_synced` 会阻塞模块，但 `commit()` 丢弃了它的返回值，`next_action`
仍是 `_SYNCED_`——只看 `next_action` 会推一条假的「→ SYNCED」并把 run 报成
「执行完成（成功）」。同理 `next_action` 为 `None` 也不等于阻塞（SCORE 评分
不足同样返回 `None`，那是 NEEDS_REFINEMENT）。

run 结束消息里 **BLOCKED 优先于 NEEDS_REFINEMENT**：只要有一个模块被阻塞，
就展开阻塞明细，其余待完善 spec 的模块压成一行计数——否则评分不足的模块会
把阻塞信息整个盖掉（曾经 13 步 70 分钟的 run 结束后完全没提被阻塞的模块）。

> **BLOCKED 不能靠「批准执行」重新驱动**：`machine.next()` 的重扫只捞
> SYNCED / NEEDS_REFINEMENT，BLOCKED 的可接受前缀只有 `SPEC_RESULT`。出口按
> `block_kind` 分两类，见下面「BLOCKED 的恢复」。
>
> `block_reason` 字段自本轮起写入 state.json；此前被阻塞的存量模块没有该
> 字段，通知里显示「未记录原因（旧版本阻塞，详见 LOOP_REPORT/trace）」。

**评分明细是两层**（与灰名单同一套设计）：

| 层 | 内容 | 出处 |
|---|---|---|
| 推送 | 分数 + 一致性门禁 + **最多 3 个**未达标维度，每维 **≤100 字**，自动剥掉「…达标 / 本维度 ok」这类不需要动手的句子 | `_score_gap_text()` |
| 全量 | 全部维度、不截断 | 回复 `查看评分 <模块名>` |

硬预算：整条 run 结束消息必须 **< 1800 字节**（`wecom_api._MAX_BYTES`），
否则 `split_segments` 会把它拦腰切成两条——本机用生产载荷实测改前 1875 字节 /
2 段（测试快照 1984 字节），断点落在半句话中间；改后 791 字节 / 1 段。

每维 **100 字**这个上限首先是为了对齐 SCORE 指令里的「每条缺口 ≤100 字」：
合规输出永远不会被截断，上限只咬不合规的长文。其次才是字节余量——实测当前
载荷 100 字比 120 字省 135 字节（827 vs 962）；按全中文最坏情况估算，120 字
会落到约 1680 字节，离 1800 只剩一百多字节余量。

`cross_consistency: FAIL` 会把分数封顶到 85（`machine._commit_score`），这是
最硬的一道闸，所以 SCORE 输出新增可选字段 `cross_consistency_detail`——一句话
点名矛盾双方并带 spec.md 行号。只在 FAIL 时渲染；存量 state.json 没有该字段，
通知里就只显示「封顶 85」不带明细，下一次评分自动补上。

> **生效方式分两种**：`_score_gap_text` / `_no_advance_reason` 的改动随下一次
> `loop_engine poll` 或 `run`（都 fork 新进程跑工作树源码）**立即生效**；
> `score_view` 动作与 LLM 提示词改动在**常驻守护进程**里，需要重启才生效：
> `launchctl kickstart -k gui/$(id -u)/com.loopengine.aibot`（飞书同理，见对应守护进程命令）。
> 飞书与 aibot 复用同一个 `wecom_server.router.dispatch`，改一处两边同时生效。

### 最终门禁的超时预算

SYNCED 之前引擎会**自己**再跑一遍仓库的测试命令（`machine._execute_synced`），
逐个绑定仓库串行执行——基石是不信任 agent 自报的测试数字。三个预算都定义在
`constants.py` / `scheduler.py`：

| 预算 | 值 | 作用域 |
|------|-----|--------|
| `FINAL_TEST_TIMEOUT_SECONDS` | 1800（30min） | 门禁里**每个仓库**的那一次 mvn |
| `MAX_GATE_REPOS` | 3 | 单模块绑定仓库数的天花板（数据事实，非强制约束） |
| `COMMIT_TIMEOUT_SECONDS` | `MAX_GATE_REPOS × 1800 + 300` = 5700（95min） | 包住整个 commit 子进程 |

**耦合不变式：内层必须先触发。** 只有内层（逐仓）超时会留下诊断；外层 kill
更糟——它会孤儿化 mvn（`subprocess.run` 只回收直接子进程）、什么都不落盘
（`sm.save` 在门禁之后），且重试路径会删掉 agent 刚写的 `result-<ACTION>.md`
归档。`tests/test_scheduler.py::TestTimeoutBudgets` 钉住这条不等式：两个常量之间
除它以外没有任何东西绑在一起，把 `FINAL_TEST_TIMEOUT_SECONDS` 调大而忘了外层
就会静默重现「外层杀内层」。

1800 是**留余量**的字面量，不是从失败里反推的：2026-09-28
`zkh-opc-sna-stock-strategy` 的门禁被当时硬编码的 600s SIGKILL，**一份 surefire 报告
都没写**；2026-09-29 对逐字节相同的代码重跑同一条命令，端到端只用 **116s**
（`clean` + 编译 ~100s，23 个报告 / 299 个测试集中在最后 ~14s）。所以那次事故是资源
争用或挂死，不是测试量长上来——1800 相对健康一次约 15x 余量。**不提供环境变量覆盖**：
cron 环境是裸的，在 shell 里设的覆盖对定时的 run 静默失效。

超时与真失败在 `block_reason` 里分开写，因为「test failed」会让人去追一个不存在的
红测——被 SIGKILL 的 mvn 一份 surefire 报告都没写：

- 真失败：`final mvn test failed in 1/2 repo(s): <路径>`
- 超时：`final mvn test TIMED OUT after 1800s in 1/2 repo(s): <路径>`
- 混合（3 仓模块真实存在，不能把真红测藏进超时措辞里）：超时那句后追加
  `；另有 N repo 测试失败`

mvn 输出尾**不进** `block_reason`（它在 `scheduler.py:959` 原样不截断渲染，还要挤进
< 1800 字节的企微消息），只进 `module["sync_test_report"][repo]`：
`{ok, rc, timed_out, timeout, tail}`，`tail` 首行是 `str(TimeoutExpired)`
（带确切 argv 与预算），后接 stdout/stderr 各 500 字节。解码用
`errors="replace"` 而非 `os.fsdecode`：后者的 surrogateescape 会让
`state.py` 的 `json.dump(ensure_ascii=False)` 抛 `UnicodeEncodeError`，
mvn 打一行 GBK 就够触发。门禁转绿时整个 `sync_test_report` 会被 pop 掉。

同时修掉了 trace 的谎报：门禁拒绝合并时 `next_action` 仍是 `_SYNCED_` 路由令牌，
于是 `_block` 打过 `CHECKER ❌ … -> BLOCKED` 之后，`commit()` 又打一行
`CODE_REVIEW ✅ committed -> SYNCED`——正是它把这次事故读成「CODE_REVIEW 阶段阻塞」。
现在这一行按 `module["status"]` 渲染成 `committed -> BLOCKED ❌`
（`next_action` 本身不动，它是路由契约）。

### BLOCKED 的恢复

`_block` 把阻塞机制写进 `block_kind`，恢复方式由它决定：

| `block_kind` | 含义 | 恢复 |
|---|---|---|
| `gate_error` / `gate_timeout` / `gate_no_tests` / `gate_failed` | 各步骤都已通过，只卡在最终门禁 | 回复「重跑门禁」（`loop_engine regate`），或改 spec |
| `checker_exhausted` / `review_exhausted` | spec 与代码在预算内没收敛 | **真实修改 spec** 后回复「完善spec」 |
| `guard` | 基石守卫拒绝未复验的合并 | 同上 |

**改 spec**：`router._execute_spec_result` 校验 hash 变化 → 置 PARTIAL 并把
`maker_attempt` / `review_fix_attempt` 归零，重走完整流程。

**重跑门禁**（`regate`）：只重跑最终测试命令，不跑任何 agent 步骤，绿了直接
SYNCED。它跳过了 CHECKER 与 CODE_REVIEW，所以只有在「门禁要测的东西和它们
审过的东西逐字节相同」时才成立，`spec_utils.regate_refusal` 逐条核对，任一
不满足即拒绝并说明原因：

- 模块是 BLOCKED 且 `block_kind` 属于门禁类；
- spec 的 hash 与阻塞时一致（worktree 模式下 spec 在所有绑定仓库之外，指纹看不到它）；
- 每个绑定仓库的**工作区指纹**与阻塞时一致。指纹 = `HEAD` + `git status`
  报告的每个已改/未跟踪文件的内容（`spec_utils.worktree_fingerprint`），阻塞
  当下由门禁写入 `block_fingerprint`。暂存与否不算改动；`.loop/`、`.codegraph/`、
  `.qoder/`、`LOOP_REPORT.md` 不计入——`.qoder/AGENTS.md` 存的正是测试命令，
  修它是重跑门禁最常见的理由。git 答不上来、或改动里有嵌套仓库/子模块
  （git 只列目录、不看里面）时指纹为空，按「未知」拒绝。

所以典型用法是：排除环境问题（补 PATH、修 `.qoder/AGENTS.md` 的测试过滤、
等资源争用过去）→「重跑门禁」。一旦动了业务代码，regate 会拒绝，只能走改
spec 的完整流程。重跑仍然红灯则保持 BLOCKED 并记录新指纹，可再次重跑。

`set-status` 把模块手动移出 BLOCKED 时同样会把两个重试计数归零，否则第一次
失败就会再次触发「次数用尽」。

### 调度器配置

```bash
# 查看当前配置
loop_engine schedule status

# 设置最大并行数（跨需求并行上限；同一需求内部始终串行）
loop_engine schedule max-concurrency 2
```

> 轮询间隔由 crontab 唯一决定（见下），schedule.json 不存间隔配置，
> 避免两套配置漂移。
>
> **并发模型**：同需求内部按顺序串行执行（避免同一需求的多个 run 交错写
> state.json），不同需求可并行，总并行数受 max_concurrency 上限约束。
> 每个需求由 `.loop/lock`（fcntl.flock 内核独占锁）跨进程互斥，进程死亡
> 锁自动释放，无需人工清理。

### 定时自动轮询（crontab）

```bash
# 每 10 分钟轮询一次 + 每周一 3 点清理各后端旧会话（qodercli 与 pi 都扫，shim 路径，不依赖 cd）
crontab -e
*/10 * * * * ~/.local/bin/loop_engine poll
0 3 * * 1 ~/.local/bin/loop_engine session-clean
```

> pi 后端下两条命令前面都要写 `LOOP_ENGINE_AGENT_CLI=pi`（见「换到 pi 后端安装」）。
> `session-clean` 本身就扫两个后端的会话目录，不需要 env 也不会漏清；**poll 需要**。

---

## 六、Layer 1 Spec Session（AI 管理会话）

### 终端路径（agent CLI 内）

在 qodercli 中唤起 spec-session skill：

```
@spec-session 查看所有需求状态
```

pi 后端下同样的 5 个 skill 在 pi 自己的 TUI 里用——`self-install` 把它们装进 `~/.pi/agent/skills/`
而不是 `~/.qoder/skills/`，落在哪边由**安装时那个进程的 env** 决定（`LOOP_ENGINE_AGENT_CLI=pi`）。

> 从 PRD 注册的新需求（`requirement-add --prd`）没有 spec 文件，先运行 `/prd-to-spec` 生成 OpenSpec artifacts，再进入本会话。

Skill 会自动：

1. 读取所有已注册需求
2. 展示 Dashboard（需求 → 模块 → 状态）
3. 高亮需要关注的项目（NEEDS_REFINEMENT / BLOCKED / DRAFT）
4. 对 DRAFT 模块自动调用 grill-me 逐个追问澄清需求，确认后编辑 spec.md
5. 执行 SCORE 往返（next → 打分 → commit）、跨模块一致性检查

### 微信路径（推荐，spec 全程在微信完成）

微信侧 G（agent 后端子进程，默认 qodercli，见「换到 pi 后端安装」）已内置同样的 spec 管理规则，无需手动唤起 skill：

1. **注册**：发 PRD 路径 + 需求参数（缺啥 G 问啥）→ G 执行 `requirement-add --prd`
2. **生成 artifacts**：说"按 PRD 生成 spec"→ G 按 prd-to-spec 流程生成 proposal/design/specs/tasks
3. **澄清**：G 自动进入 grill-me 逐个追问，确认后编辑 spec.md
4. **登记**：编辑完 G 在回复末尾追加 `__JSON_ACTION__` 动作块（spec_result）→ 服务器校验/备份/置 PARTIAL
5. **评分（可选）**：说「评分 <需求/模块>」只跑 SCORE 一步——不需要批准执行、不改代码，
   回复里给分数与缺口；≥90 再批准进入实现，<90 说「完善spec」精炼
6. **批准**：微信"批准执行"→ 调度器自动跑 SCORE → MAKER → SYNCED
7. **后续修改**：微信里直接说改需求 → 同样走澄清 → 编辑 → 登记 → 批准
8. **结项**：全部模块 SYNCED 后，说「结项 xx」→ G 执行 `loop_engine close` 并汇报（门禁、主 spec 落位、归档）；结项后的消息进入主 spec 会话继续讨论，approve/run_spec 等变更动作仍被拦截（见「九、需求结项」）

### 可用命令（在 skill 内，使用绝对路径）

- `loop_engine requirement-list` — 所有注册需求
- `loop_engine status --root ~/loop-work/stockup` — 模块状态
- `loop_engine next --root ~/loop-work/stockup` / `commit` — SCORE 往返
- `loop_engine poll` / `pending` / `approve` — 调度器可见性

---

## 七、管理命令

```bash
# 重命名需求
loop_engine requirement-rename old-name new-name

# 删除需求
loop_engine requirement-remove <name>

# 结项需求：主 spec 沉淀到域级目录 + 变更归档 + 注册表 CLOSED（详见「九、需求结项」）
loop_engine close <name>

# 主 spec 已存在时，按 delta 增量合并（ADDED 追加 / MODIFIED 替换 / REMOVED 删除）
loop_engine close <name> --merge-existing

# 清理已结项需求的 worktree（仅删干净且已合入远程主干的 checkout，本地分支保留）
loop_engine prune-worktrees <name>

# 只跑 SCORE 一步（不需要"批准执行"；commit 后即停，不进 MAKER）
loop_engine score <name> [--module <change_id>/<module_name>] [--force] [--skip-precheck]

# 只重跑最终门禁（仅限被门禁阻塞、且阻塞后代码与 spec 未变的模块；绿了直接 SYNCED）
loop_engine regate <name> [--module <change_id>/<module_name>]

# 重置模块到 DRAFT
loop_engine reset --root <path> <change_id/module_name>

# 手动设置模块状态
loop_engine set-status --root <path> <module> <status>

# 添加阻塞项
loop_engine add-blocker --root <path> <module> <description>

# 解决 DRAFT 决议（同时向 .loop/decisions.jsonl 追加人工决策）
loop_engine resolve-draft --root <path> <id> accept|reject

# 查看结构化决策日志与统计
loop_engine decisions --root <path> [--json] [--limit N]

# 追加决策/假设（供 grill-me / prd-to-spec 使用）
loop_engine decision-add --root <path> --json '<json>' | --file <file> | --stdin [--via cli|wecom]

# 审计未申报改动：比对模块声明的 files_created/files_modified 与实际 git 工作区改动
loop_engine scope-audit --root <path>

# 手动接管锁（手动调试；next/commit 必须有锁，日常用 approve 走调度器）
loop_engine manual-begin --root <path>

# 手动结束循环（手动调试用）
loop_engine manual-end --root <path>
```

> scope-audit 是**只读审计**：发现未申报改动时打印完整报告并自动推聊天通知；工作区干净时静默无输出。检测基线是 git 未提交改动（含未跟踪文件），不含已提交历史。

> `files_created` / `files_modified` 是**按轮累计**的并集：RED 写的测试、GREEN 的实现、MAKER_FIX 与 CODE_REVIEW_FIX 的改动（含计划之外的文件）都并进去，轮起点（spec/plan hash 变更）清零。它同时是 CHECKER/CODE_REVIEW 的读取清单和 SYNCED 闸 `-pl` 的范围来源——所以修复步漏报 = 那道闸漏测，不是单纯的记录不全。

---

## 八、完整示例：从零到 SYNCED

### 方式一：从 PRD 文档开始（推荐，单项目）

```bash
# 1. 一条命令：注册 + worktree + PRD 摘要
#    根目录 ~/loop-work/stockup 自动创建，不依赖 cd
loop_engine requirement-add strategic-stockup-system-upgrade \
  ~/loop-work/stockup \
  --prd ~/docs/prd-strategic-stockup.md \
  --change ssu-001 \
  --projects backend=~/IdeaProjects/zkh-opc-sna

# 2. 在 qodercli 中运行 /prd-to-spec，从 PRD 摘要生成 OpenSpec artifacts
#    （proposal / design / specs / tasks）

# 3. 用 @spec-session 管理 spec：grill-me 澄清 → SCORE 往返 → READY

# 4. 手动运行第一轮 SCORE
loop_engine status --root ~/loop-work/stockup
loop_engine next --root ~/loop-work/stockup
# → 编辑 .loop/result.md（评分）
loop_engine commit --root ~/loop-work/stockup

# 5. 重复直到 SYNCED
loop_engine status --root ~/loop-work/stockup

# 6. 或者让调度器自动跑
loop_engine poll
loop_engine approve --all
loop_engine run strategic-stockup-system-upgrade

# 7. 全部模块 SYNCED 后结项（主 spec 沉淀 + 变更归档 + 注册表 CLOSED，见「九、需求结项」）
loop_engine close strategic-stockup-system-upgrade
```

> **微信替代**：第 1-5 步全部可在微信完成——发 PRD 路径 + 参数注册，说"按 PRD 生成 spec"，G 澄清后编辑 spec 并以 `__JSON_ACTION__` 动作块登记，回复"批准执行"即进入第 6 步。参见「六、Layer 1 Spec Session — 微信路径」。

### 方式二：从 PRD 文档开始（多项目）

```bash
# 1. 一条命令：两个仓库同时创建 worktree
loop_engine requirement-add cross-dock-system \
  ~/loop-work/cross-dock \
  --prd ~/docs/prd-cross-dock.md \
  --change cd-001 \
  --projects backend=~/repos/backend-service,frontend=~/repos/web-portal

# 结果结构：
#   ~/loop-work/cross-dock/
#     backend/    ← worktree, feature/cd-001
#     frontend/   ← worktree, feature/cd-001
#     .loop/state.json + prd_summary.json
#     openspec/...

# 2-6. 后续步骤同方式一（/prd-to-spec → @spec-session → status → next → commit → SYNCED）
```

### 方式三：手动注册 + 初始化

```bash
# 1. 注册需求
loop_engine requirement-add strategic-stockup-system-upgrade \
  ~/loop-work/stockup \
  --description "战略备货系统升级"

# 2. 初始化
loop_engine init --root ~/loop-work/stockup

# 3. 手动创建 spec 文件到 openspec/changes/.../specs/ 下
# 4. 手动创建 worktree: git worktree add -b feature/ssu-001 ...

# 5. 手动试点：第一轮 SCORE
loop_engine status --root ~/loop-work/stockup
loop_engine next --root ~/loop-work/stockup
# → 编辑 .loop/result.md（评分）
loop_engine commit --root ~/loop-work/stockup

# 6. 重复直到 SYNCED
loop_engine status --root ~/loop-work/stockup

# 7. 或者让调度器自动跑
loop_engine poll
loop_engine approve --all
loop_engine run strategic-stockup-system-upgrade
```

---

## 九、需求结项（close）

需求全部模块 SYNCED、用户确认完结后，用结项命令把生命周期收口：

```bash
loop_engine close <name>
```

一条命令做四件事：

1. **门禁校验**（任一不过则整体拒绝并打印原因）：注册名不存在 / 需求正在执行（持有 `.loop/lock`）/ 存在非 SYNCED 模块（逐个列出）/ 有未裁决的灰名单草稿 / 每个模块当前 spec 文件的 md5 与 `state.json` 记录的 `spec_hash` 不一致
2. **delta → 域级主 spec**：模块 spec 落位到**需求根父目录**的 `openspec/specs/<module>/spec.md`（如 `~/loop-work/boss/openspec/specs/…`）。目标不存在时新建：`## ADDED/MODIFIED Requirements` 段头剥掉归并为一个 `## Requirements`，Requirement 正文逐字保留。目标已存在时**默认整体 abort**（防止误覆盖）；确认是同一能力的增量演进后加 `--merge-existing` 按 Requirement 名合并：ADDED 追加、MODIFIED 整块替换、REMOVED 删除，其余 Requirement 和 `## Purpose` 原样保留，`## External Dependencies` 等同名附加段替换（缺失则追加）。任何冲突（MODIFIED/REMOVED 在主 spec 找不到、ADDED 重名、delta 内重名、`## Requirements`/RENAMED 等无法判定的段）都在写盘前整体拒绝。合并前把原主 spec 备份到 `~/.qoder/loop_engine/spec-backups/<module>/<时间>.md`；所有输出先写临时文件，全部成功后再改名落位
3. **归档**：`openspec/changes/` 下所有活跃变更目录移入 `archive/<date>-<change_id>/`
4. **注册表标 CLOSED**：`requirements.json` 写入 `status: "CLOSED"` + `closed_at`

`close` 不修改 `state.json`（冻结审计链）、不自动 git 提交——域级目录是用户的 specs git 仓库（如 `kunhe/specs`），主 spec 的 commit/push 由人确认。

### 结项后的行为

- **主 spec 会话**：点名或经「最近会话」回退到已结项需求时，不再返回固定罐头；自动进入 `closed_<name>` 会话，以主 spec 和主代码为事实来源，worktree / `.loop` 状态不再注入。主 spec 缺失时退回原需求 worktree 并提示归档状态
- **变更动作服务端硬门禁**：`approve` / `run_spec` / `score` / `regate` / `spec_result` / `adjudicate` / `module_remove` 对已结项需求一律拦截（无论消息经由哪条路由抵达）——这是冻结的基石，不依赖路由巧合
- **讨论照常**：回答结项问题、历史/评分/灰名单只读查询、明确要求的 git commit/push 主 spec 或 worktree 清理仍可进行；引导基于主 spec 开新需求
- **scheduler.poll 跳过**：CLOSED 需求不再参与轮询（spec hash 变化也不会触发 SPEC_CHANGED）
- **恢复**：确需重开时手动把 `requirements.json` 里该需求的 `status` 改回后重试（v1 无 reopen 命令）

### worktree 清理

`close` **不碰**各项目的 worktree（代码检出仍留在需求根下），结项输出会提示剩余项。确认 MR 已合并后运行：

```bash
loop_engine prune-worktrees <name>
```

逐个项目判定，只删除同时满足「工作区干净（`git status --porcelain` 为空）」和「HEAD 已合入远程主干（`origin/HEAD`，退到 `origin/master|main|develop`）」的 checkout；脏的、未合的、源仓库缺失的一律跳过并打印原因，**从不 `--force`**。删除只丢第二份检出，**本地分支保留**——要复查随时 `git worktree add` 重建。命令要求需求已是 CLOSED（未结项说明 worktree 还在用）。

审计需要的仍是需求根里的 `openspec/`、`plans/`、`.loop/state.json`（冻结）和 `LOOP_REPORT.md`，与代码检出无关。

企微/飞书里可以直接点名：「**清理 <需求名> 的 worktree**」。已结项需求默认进入主 spec 会话，明确的 worktree 清理意图仍可让 G 执行 `prune-worktrees`（approve/spec_result 等服务端动作门禁仍然生效；群聊还受只读门禁限制，需在单聊操作）。

### 主 spec 与基线继承

- 域级主 spec 是需求的**沉淀产物**，放在需求根的父目录（`<域>/openspec/specs/`），随该目录的 git 仓库共享
- 下一个需求注册模块时（requirement-register skill 会在 spec 撰写前检查）：若 `<需求根父目录>/openspec/specs/<module>/spec.md` 存在，以它为编辑基线复制进本变更再按 PRD 演化——系统的能力规范跨需求连续累积，不再每次从零写

### 企微/飞书路径

全部模块 SYNCED 后，直接发「**结项 <需求名或别名>**」：G 核对注册名（`requirement-list`）→ 执行 `loop_engine close` → 转述输出（门禁拒绝原因如实转达，不会绕过；仅限用户明确要求结项时执行）。若主 spec 已存在且拒绝原因提示 `--merge-existing`，G 确认是同一能力的增量演进后才带该参数重试。成功后 G 会提醒 commit/push 主 spec。

---

## 十、飞书接入

`feishu_server/` 与 `aibot_server/` 复用同一套核心流程（`wecom_server.router.dispatch`：LLM 分类 → `__JSON_ACTION__` 动作块 → 后端执行）。传输层使用官方 SDK 的 **WebSocket 长连接**：无需公网地址、反向隧道、安全组放行，也不需要签名校验/challenge 握手。

### 飞书开放平台配置

1. [飞书开放平台](https://open.feishu.cn) 创建企业自建应用，开启**机器人**能力
2. 记录 `App ID` / `App Secret`
3. 「权限管理」开通：`im:message`（收消息）、`im:message:send_as_bot`（发消息）
4. 「事件与回调」→ 订阅方式选择「**使用长连接接收事件**」
5. 「事件与回调」→ 添加事件：`接收消息 im.message.receive_v1`
6. 「版本管理与发布」→ 创建版本并发布（权限发版后生效）

### 本地配置与启动

```bash
# 配置
loop_engine feishu config

# 启动 / 状态 / 停止（改过 agent_models.json 后必须重启，见「模型」）
nohup loop_engine feishu start >> ~/.qoder/loop_engine/feishu.log 2>&1 &
loop_engine feishu status
loop_engine feishu stop
```

`~/.qoder/loop_engine/feishu.json` 字段：

| 字段 | 说明 |
|------|------|
| `app_id` | 应用 App ID（必填） |
| `app_secret` | 应用 App Secret（必填） |
| `receipt_enabled` | 收到消息即推「已收到，正在处理…」回执（缺省开；置 `false` 关闭） |
| `allowed_users` | 全权限用户 open_id 列表；其他用户只读。为空/缺失时所有用户只读 |

依赖：`lark-oapi`（官方 SDK，`pip install lark-oapi`）。企业代理网络下默认 OpenSSL 路径不含劫持根证书时，`start()` 会自动把 `SSL_CERT_FILE` 指向 certifi 证书包。

发送者身份在事件入口按 `open_id` 校验：非白名单用户进入只读模式（仅 `history` / `gray_list` / `score_view` + 只读工具钩子），不写 `last_user.json`；只有白名单本人的消息会更新调度通知目标。

### 与企微的差异

- 长连接纯出站连接，进程停止即收不到事件（SDK 自动重连）
- 消息处理全程在后台线程，结果通过 IM API 主动推送
- 事件按 `event_id` 去重（SDK 重连后可能重投）
- 推送分通道：含 markdown（`**`/链接/`<font>`）走交互卡片渲染（`<font>` 压平，其余保留），纯文本仍走 text 消息
- 支持接收**文件消息**与**富文本（post）消息**：文件下载到 `~/.qoder/loop_engine/files/`（文件名按 UTF-8 还原），post 中的文字说明与附件路径合并注入 prompt——发文件时附一句说明即可告知用途
- 调度器通知（`scheduler.notify_text`）按 `last_user.json` 中的 `platform` 字段路由到最近活跃用户所在平台（`feishu` / `aibot`；无 `platform` 的旧记录不投递）

---

## 十点五、企微智能机器人长连接（aibot）

`aibot_server/` 是企微**智能机器人 API 模式 + 长连接**传输，与飞书同构（本机主动出站 WSS），不需要公网地址、反向隧道或可信 IP。

### 创建机器人

企业微信客户端 → 工作台 → 智能机器人 → 创建 → **API 模式** → 连接方式选「**长连接**」，记录 `Bot ID` 和 `Secret`。

### 配置与启动

```bash
loop_engine aibot config          # 交互写入 bot_id / secret / port
loop_engine aibot config --show

# macOS：重启走 launchd（plist 内用 caffeinate -i 防止锁屏后空闲睡眠）
launchctl kickstart -k gui/$(id -u)/com.loopengine.aibot
loop_engine aibot status
loop_engine aibot stop
```

### aibot 重启与防睡眠（macOS）

aibot 由 `~/Library/LaunchAgents/com.loopengine.aibot.plist` 托管，启动命令包了一层
`/usr/bin/caffeinate -i`，防止机器空闲睡眠导致长连接断开（锁屏后显示器可休眠，系统不睡）。

日常重启/生效必须走 launchd：

```bash
launchctl kickstart -k gui/$(id -u)/com.loopengine.aibot
```

**禁止**用 `loop_engine aibot stop` + `nohup loop_engine aibot start &` 来「重启」：`stop` 是正常退出
（exit 0），`KeepAlive.SuccessfulExit=false` 不会自动拉起；手动 `nohup` 进程没有 `caffeinate`，
锁屏后系统按 `sleep` 定时器进入空闲睡眠，aibot 长连接随之断掉（日志表现为 `no inbound for 90s`）。
验证方式：`loop_engine aibot status` 为 `connected=True`，且
`pmset -g assertions | grep PreventUserIdleSystemSleep` 显示 `1`（由 `caffeinate` 为 aibot 持有）。
`loop_engine aibot stop` 会故意停掉服务且不自动复活；需要恢复时用上面的 `launchctl kickstart`。

`~/.qoder/loop_engine/aibot.json`（写入后自动 `chmod 600`）：

| 字段 | 说明 |
|------|------|
| `bot_id` | 机器人 Bot ID（必填） |
| `secret` | 机器人 Secret（必填，明文仅靠 0600 保护，切勿入库） |
| `port` | 本机回环控制端口，默认 `5099`（启停/通知走这里，必须单实例） |
| `receipt_enabled` | 收到消息即回「已收到，正在处理…」，缺省开 |
| `allowed_users` | 全权限单聊 userid 列表（owner）；其他人单聊只读。为空/缺失时所有单聊只读 |

依赖：`websockets` + `cryptography`（`pip install websockets cryptography`，本机已随环境安装）。

### 单聊与群聊

| 场景 | 触发 | 会话上下文 | 动作权限 |
|------|------|------------|----------|
| 单聊 | 直接发消息 | 按用户独立 | `allowed_users` 内用户全权限；其他人**只读**（仅 `history` / `gray_list` / `score_view`） |
| 群聊 | **@机器人** | 按群共享 | **只读**：仅 `history` / `gray_list` / `score_view` |

单聊分级在进入 LLM 前判定：只有 `allowed_users` 内用户能执行变更动作，并会更新 `last_user.json`；其他单聊和所有群聊都是只读，且**不写** `last_user.json`，调度通知始终回到本人。只读会话额外注入 `readonly_guard.sh`：阻止 Edit/Write、变更类 Bash，以及读取 `~/.qoder/loop_engine/{aibot,feishu}.json`、`~/.dgate/`、`~/.ssh/`、`.env` 等凭证文件（best-effort，不是沙箱）。群聊只读是双层硬门禁：router 拒绝有副作用的 `__JSON_ACTION__`；`readonly_guard.sh` 在工具层阻止 `loop_engine close/prune-worktrees/approve/run`、`git push`、Edit/Write 等。

会话按「群/用户 + 需求」拆分，但不做群→需求静态绑定：需求焦点由当前文本决定，未命中时沿用该会话最近 30 分钟的需求（`recent.json`，重启不丢）；全局意图（总览/所有需求状态）直接走通用会话。引用内容和附件路径不参与路由，只作为 G 的上下文。

v1 支持文本、图文混排中的文字与图片、独立图片、文件；语音/视频仍回复「暂不支持」。

### 图片与文件

附件 URL 五分钟有效且加密。守护进程下载后按 SDK 同款算法解密（AES-256-CBC，`IV = aeskey 前 16 字节`，PKCS#7 按 32 字节去填充），保存到 `~/.qoder/loop_engine/files/aibot/`，再把路径注入 G 的输入：

| 类型 | 处理 |
|------|------|
| 图片 | 保存原图，提示 G 用 `Read` 查看 |
| txt / log / md / json / yaml / csv / xml / 代码等文本 | 保存原文件，提示 G 用 `Read` 读取 |
| PDF | 保存原文件，提示 G 用 `Read` 读取 |
| docx | 抽取 `word/document.xml` 文本后注入 |
| xlsx | 优先 `openpyxl`，否则 stdlib 解析 `sharedStrings.xml` + sheet XML |
| doc | 调用 macOS `textutil` 转文本 |
| 其他二进制 | 保存原文件，提示 G 用 `Bash` 查看，禁止臆测 |

限制：单个附件 ≤20MB、抽取文本 ≤5 万字符、附件保留 24 小时后自动清理。引用消息里的附件暂不下载（只保留占位符）。群聊仍为只读，图片/文件只是输入。

### 通知

调度器通知按 `last_user.json` 的 `platform=aibot` 路由到**最后交互的会话**：群里触发回群（`chatid`），单聊触发回单聊（`chatid=userid`）。守护进程未运行或控制端口不可达时通知静默失败并记日志。

### 传输细节

- 凭证只有 Bot ID + Secret，不需要 CorpID/AgentID/Token/EncodingAESKey
- 无公网回调，无 XML/AES 解密；消息是 JSON 帧
- 回复必须带原回调 `req_id`：ack 与最终结果共用同一个 stream id（先 `finish=false`，再 `finish=true`），企微原地刷新同一个气泡，最终结果因此保持引用原消息；单条 stream 上限 20480 字节，超出部分才用 `aibot_send_msg` 主动推送；调度器主动通知没有原消息可引用
- stream 气泡在消息发出 **10 分钟后失效**（企微 846608）：回复耗时超过 9 分钟时直接改用
  `aibot_send_msg` 主动推送；已被企微拒收的 stream 更新也走同一兜底，不再静默丢回复
- 同一 Bot ID 只能一条活跃连接：在另一台机器启动会踢掉本机，因此控制端口兼作单实例锁
- 订阅有频率保护：短时间断连会退避 60s，避免反复 `aibot_subscribe`

---

## 十一、架构说明

### 进程调用关系

```
┌────────────────────────────────────────────────────────────────────┐
│  crontab  (*/10 * * * * loop_engine poll)  ← 周期轮询触发器         │
│  → scheduler.poll() = 读 state.json → 合并 pending.json → 聊天通知  │
│  → dispatch 兜底（仅捡起已 approved 但未启动的）                    │
└──────────────────────────┬─────────────────────────────────────────┘
                           │
                           ▼
┌────────────────────────────────────────────────────────────────────┐
│  A: loop_engine CLI 主进程（argparse 分发）                         │
│     cmd_poll = scheduler.poll() + dispatch(已 approved 项) 兜底     │
│     poll / pending / approve / run / schedule / session-clean /    │
│     manual-begin|end (manual) / feishu / aibot ...                 │
│     approve 不含 dispatch → dispatch 由各触发者各自负责              │
└──────┬──────────────────────────────────────┬──────────────────────┘
       │ dispatch 兜底                         │ manual-begin/end（手动调试）
       ▼（仅捡 approved 项）                   ▼（需先持锁）
┌────────────────────────────────────────────────────────────────────┐
│  B: run_requirement 子进程（G 或 A fork，start_new_session）        │
│     循环: next → qodercli → commit → next → ... → IDLE             │
│     持有 .loop/lock（fcntl.flock 独占锁）；三层超时预算：           │
│     LLM 步骤 6h（STEP_TIMEOUT）、本地命令 30s（QUICK_TIMEOUT）、    │
│     最终门禁 mvn 30min/仓（FINAL_TEST_TIMEOUT=1800s，串行）、       │
│     commit 兜底 95min（= MAX_GATE_REPOS × 门禁 + 300）；            │
│     重试 1 次；步数/重复上限；同需求串行                            │
└──────┬──────────────────────────────────────┬──────────────────────┘
       │ 每步 fork 一次性子进程                 │
       ▼                                       │
┌──────────────────────────────────────────────┐
│  C: next 子进程    读 state.json → 输出 directives
│  D: qodercli 子进程  --print (--resume|--session-id)
│                     <uuid5(root:module_key) 或 :retryN 后缀>
│                     --strict-mcp-config --mcp-config minimal_mcp.json
│                     --cwd <root> --append-system-prompt LOOP_AGENT_PROMPT
│                     输入 = directives + context.previous_result
│                     输出 → .loop/result.md
│                     同模块 run 内跨步复用 session 历史（spec Read 等
│                     一次性成本 amortize）；重试换新 sid 保持隔离
│  E: commit 子进程  解析 result.md → 状态机推进 → 清空 result.md
└──────────────────────────────────────────────

┌────────────────────────────────────────────────────────────────────┐
│  F: chat 守护进程（飞书 / aibot 长连接，A fork 常驻）                │
│     长连接收消息 → 立即 ack → 后台 LLM 处理 → 主动推送结果           │
│     LLM 回复含 __JSON_ACTION__ 动作块 → 进程内执行对应 handler      │
└──────┬─────────────────────────────────────────────────────────────┘
       │ 每个消息派生一个 G
       ▼
┌────────────────────────────────────────────────────────────────────┐
│  G: qodercli 子进程（每条聊天消息一次，超时 30 分钟兜底）             │
│     --session-id/--resume <按用户+需求稳定的会话>（对话记忆）        │
│     --settings <audit hook>（敏感 Bash 命令审计，只挂在 G 上）       │
│     spec 管理（内置规则）：注册 PRD 需求 / 按 PRD 生成 artifacts /   │
│     grill-me 澄清 / 编辑 spec.md / 结项（loop_engine close） │
│                                                                     │
│     __JSON_ACTION__ 动作（服务器按动作分发，不经过二次 LLM）：        │
│     approve     → 批准 + dispatch → fork B                         │
│     score       → 只跑 SCORE 单步（不需批准，不进 MAKER）           │
│     spec_result → 校验 spec 变更（备份/置 PARTIAL）→ 等批准          │
│     history     → 读取执行历史（runs.json）                         │
│     gray_list   → 列出待裁决灰名单草稿（带证据）                    │
│     adjudicate  → 裁决草稿；全部裁决完毕自动 approve + dispatch     │
└────────────────────────────────────────────────────────────────────┘
```

| 进程 | 身份 | 触发者 | 关键特征 |
|------|------|--------|----------|
| A | loop_engine CLI | crontab / 手动 / F | 命令分发；manual-begin/end（手动调试）；scheduler.poll() 只检测不启动 |
| B | run_requirement | G (聊天通道即时) / A (poll 兜底) | 循环驱动；flock 锁 + 三层超时（步骤/命令/门禁）；并发上限 max_concurrency |
| C/D/E | 每步一次性 | B | C 路由、D 干活、E 推进；D 无会话记忆，靠 previous_result 传续 |
| F | chat 守护进程 | A (feishu / aibot start) | 长连接 + 会话队列；LLM 分类 → JSON 动作块 → handler 进程内执行 |
| G | agent CLI 子进程（qodercli / pi） | F（每消息） | 按用户+需求共用会话；audit hook 审计；spec 管理（注册/生成/澄清/编辑）；5 种动作触发不同 handler |

> 上图里 D/G 写的是 qodercli，那是**默认后端**下的形状。pi 后端下同一批槽位是 pi 子进程：argv 少
> `--cwd`/`--strict-mcp-config`、多 `--tools`，stdout 没有启动噪声要剥——差异清单在「Agent 后端与资产目录」。

```
~/loop_engine/                  # 代码目录（git 主仓库，开发在此进行）
├── cli.py                      # CLI 入口 + 命令处理
├── machine.py                  # 状态机路由（状态推进 + 灰名单裁决）
├── state.py                    # StateManager（原子写 + 滚动备份 + 损坏恢复）
├── directives.py               # 指令生成
├── parser.py                   # result.md 解析
├── report.py                   # 报告生成
├── spec_utils.py               # spec 工具函数 + PRD 解析 + 双层哈希
├── scheduler.py                # Layer 2 调度器（poll/dispatch/run/flock 锁）
├── agent_cli.py                # Agent 后端收口（argv 构造 / 会话探测 / 每步模型与窗口解析）
├── agent_models.json           # 每步模型+上下文配置**模板**（值全空，本机填数据目录那份，见「模型」）
├── minimal_mcp.json            # 循环步骤的 MCP 白名单（只有 codegraph）
├── scope_audit.py              # 未申报改动审计（声明 vs git 实际，可推微信）
├── phase0.py                   # Phase 0 初始化
├── registry.py                 # 需求注册表
├── constants.py                # 常量（含 STATUS_TABLE 状态真值表）
├── __main__.py                 # Python -m 入口
├── pyproject.toml              # 构建配置
├── README.md                   # 使用指南
├── wecom_server/               # 共享聊天核心（飞书 / aibot 共用）
│   ├── router.py               # 意图分类 + JSON 动作分发 + spec 管理（平台无关）
│   ├── wecom_api.py            # WeCom 风格 markdown 清洗 / 分段 / 颜色辅助
│   ├── hooks/audit_hook.sh     # 敏感 Bash 命令审计钩子（守卫逻辑唯一的一份，两后端共用）
│   ├── hooks/readonly_guard.sh # 群聊只读工具门禁（阻止变更命令与 Edit/Write）
│   └── hooks/pi_audit_bridge.ts # pi 侧适配器：tool_call → 上面这个钩子的 stdin 契约（-e 加载）
├── feishu_server/              # 飞书机器人（与 aibot 平行，复用 router.dispatch）
│   ├── server.py               # WebSocket 长连接（官方 SDK）+ 去重 + 串行队列
│   └── feishu_api.py           # 飞书 API（app_access_token/推送）
├── aibot_server/               # 企微智能机器人长连接（复用 router.dispatch）
│   ├── server.py               # WSS 订阅/心跳/重连 + 会话队列 + 回环控制端口
│   ├── aibot_api.py            # 协议帧、文本/附件提取、@mention 清洗、分段
│   └── media.py                # 附件下载/AES 解密/落盘/docx/xlsx/doc 文本抽取
└── tests/
    ├── test_machine.py         ├── test_state.py
    ├── test_parser.py          ├── test_directives.py
    ├── test_spec_utils.py      ├── test_setup.py
    ├── test_scheduler.py       ├── test_session_clean.py
    ├── test_audit_hook.py      ├── test_context.py
    ├── test_registry.py        ├── test_constants.py
    ├── test_router_async.py    ├── test_feishu_server.py
    ├── test_feishu_api.py      ├── test_wecom_api.py
    ├── test_scope_audit.py     ├── test_report.py
    ├── test_agent_cli.py       ├── test_pi_audit_bridge.py
    ├── test_hermeticity.py     ├── conftest.py
    ├── test_close.py           # 需求结项（close 门禁 / 主spec 同步 / 归档）
    ├── test_prune_worktrees.py # 结项后 worktree 清理（干净+已合入门禁）
    ├── test_aibot_api.py       # aibot 协议帧/文本与附件提取/分段
    ├── test_aibot_server.py    # aibot 去重/队列/ack/推送/图片文件/控制端口
    ├── test_aibot_media.py     # 附件解密、文件名、docx/xlsx 抽取、清理
    ├── test_router_aibot.py    # 会话隔离 + 群聊只读动作
    ├── test_scheduler_aibot.py # 通知走 aibot 回环端口
    └── test_pi_e2e.py          # 真实 pi + Maven，默认不跑（opt-in）

~/.qoder/loop_engine/           # 数据目录（仅数据，无代码）；LOOP_ENGINE_DATA_DIR 可整体搬到别处
├── requirements.json           # 需求注册表
├── pending.json                # poll 待执行清单
├── schedule.json               # 调度器配置（max_concurrency）
├── runs.json                   # 执行历史（requirement → 起止/轮次/结局）
├── agent_models.json           # 本机每步模型与上下文配置（放这里就不需要任何 env）
├── feishu.json                 # 飞书应用配置（密钥）
├── aibot.json                  # 企微智能机器人配置（Bot ID / Secret，0600）
├── audit.log                   # 敏感命令审计日志
├── sessions/                   # 聊天用户会话状态
├── spec-snapshots/             # G 改 spec.md 前的快照（漏登记纠正链读它）
├── files/                      # 飞书 / aibot 附件落盘
└── .loop/                      # 本地循环状态

~/.qoder/skills/                # 5 个协作 Skill
├── spec-session/               # Layer 1：spec 管理会话（Dashboard/SCORE 往返）
├── prd-to-spec/                # PRD 摘要 → OpenSpec artifacts
├── grill-me/                   # 需求澄清追问
├── requirement-register/       # 注册需求 + PRD 引导（微信 G 使用）
└── manual-loop/                # 手动循环执行（手动调试，需先持锁）

~/.local/bin/loop_engine        # 命令行 shim

# skills 目录跟着后端走：pi 下同一批文件落在 ~/.pi/agent/skills/。数据目录不跟着走。
```

### Agent 后端与资产目录

循环每一步由 `agent_cli` 拉起一个非交互 agent 会话。不同后端的**启动参数**和**资产目录**记在同一张档案表 `agent_cli._BACKENDS` 里，由环境变量 `LOOP_ENGINE_AGENT_CLI` 选择（默认 `qodercli`）；`self-install` / `self-check` 只查这张表，不再各自拼 `~/.qoder/...`。

| 后端 | skills 目录 | 会话目录 | argv 构造 |
|---|---|---|---|
| `qodercli`（默认） | `~/.qoder/skills/` | `~/.qoder/projects/` | 已实现 |
| `pi` | `~/.pi/agent/skills/` | `~/.pi/agent/sessions/` | 已实现（flag 集为本机实测） |

- **会话清理不按当前后端过滤**：`agent_cli.session_dirs()` 返回**所有**后端的会话存储，
  `loop_engine session-clean` 逐个扫（pi 的文件名是 `<cwd-slug>/<ISO>_<sid>.jsonl`，与 qodercli 的
  `<cwd-slug>/<sid>.jsonl` 不同）。换过后端的机器如果只清当前后端，另一边的 jsonl 会无界增长——
  实测一条模块链就 400KB。这条是 crontab 里那行周清理不依赖 env 也能覆盖两后端的原因。

- **数据目录不随后端变，且可整体搬迁**：`~/.qoder/loop_engine/` 是引擎自己的账本（state / registry / runs /
  sessions / spec-snapshots / audit.log / 本机 `agent_models.json`），与用哪个 agent CLI 无关；换后端不需要
  搬状态。这个路径全仓库只写在 `constants.DATA_DIR` 一处（`tests/test_constants.py` 钉住），启动前设
  `LOOP_ENGINE_DATA_DIR` 就能整体换到别处——`audit_hook.sh` 读的是同一个 env，钩子写的快照与 router 的纠正
  循环不会分家。在 WSL / 那台跑 pi 的 Linux 机器上，`~` 是 Linux 家目录（`/home/<user>/.qoder/loop_engine`），
  与 Windows 侧的 `C:\Users\<name>\.qoder` 是两份互不可见的状态；想共用就把 env 指到同一个可访问路径
- **pi 的启动参数与 qodercli 有四处结构性差异**（`_pi_cmd` 逐条实测）：① 没有 `--cwd`，工作目录就是子进程的 OS cwd（`scheduler` 已经 `cwd=root`）；② 没有逐工具确认，`-p` 下 bash/edit 直接执行，所以也不需要 `--dangerously-skip-permissions` 的对应物——代价是**没有沙箱**，唯一收敛手段是 `--tools` 白名单（默认放行 `read,grep,find,ls,bash,edit,write,mcp`，把 `subagent`/`web_search` 这类扩展工具挡在外面；MCP 走适配器的单个 `mcp` 元工具，白名单里必须写 `mcp` 而不是 `codegraph_*`）；③ `--session-id` 是「没有就创建」，因此不需要 qodercli 那套磁盘探测 + `--resume` 二段式；④ 没有 `--strict-mcp-config` 的对应物，`--mcp-config` 只替换 pi-global 那一层，`~/.config/mcp/mcp.json`、`~/.agents/mcp.json`、`<cwd>/.mcp.json`、`<cwd>/.pi/mcp.json` 仍会合并进来；`PI_MCP_CONFIG_MODE=exclusive` 看着像答案但实测会让 `--mcp-config` 一起失效（0 servers），故**不使用**
- **模型来源不同**：qodercli 读 `~/.qoder/settings.json` 的 `model.name`；pi 的默认模型在 `~/.pi/agent/settings.json` 的 `defaultProvider`/`defaultModel`，本机两者都没设 → pi 自行落到「首个配好鉴权的模型」（deepseek-v4-pro，非 flash）。`_pi_model()` 取不到就**不传** `--model`，不猜默认值。这一层是**后端默认**，在它之前还有一层按步骤的 `agent_models.json`（见「模型」小节）；实测续跑时显式带 `--model` 有效，所以「一个模块共用一段会话」与「每步不同模型」可以叠加。**上下文窗口则是 qodercli 专属维度**：pi 没有 `--context-window` 对应物（它的 `--no-context-files` 只是禁用 AGENTS.md/CLAUDE.md 发现，名字撞车），`pi` 段里填 context 会被忽略并 warn 一次，pi 的 argv 保持原样
- **pi skills 目录是本机实测**（pi 0.85.1），不是抄文档：pi 同时扫 `~/.pi/agent/skills/` 与共享的 `~/.agents/skills/`，我们只往前者装，避免把 5 个 skill 混进用户自己的 skill 集
- **后端名填错一律报错**：不在档案表里的值，spawn / self-install / self-check 三处都直接失败，不静默回落到 qodercli

### 关键设计决策

- **调度器不 import 引擎核心模块**：只通过文件（`.loop/state.json`）和 CLI 子进程通信（`agent_cli.py` 是纯 argv 拼装的无状态叶子，不构成核心耦合）
- **Agent 后端单点收口**：qodercli 专有知识——二进制定位、MCP 白名单 flag、从 `~/.qoder/settings.json` 取模型、会话 jsonl 落盘探测与 `--session-id`/`--resume` 二段式、启动噪声长什么样、skills 装到哪——全部收敛在 `agent_cli` 一处（loop 步骤走 `build_cmd()`，企业微信问答走 `build_chat_cmd()` + `clean_reply()`，目录走 `skills_dir()`）。`qodercli` 与 `pi` 两行都已有 builder；档案表里出现 `cmd: None` 的后端会在 spawn 时报错，**不静默回落**成 qodercli，以免误以为在测新后端。会话身份（`uuid5(root, module_key)`）、`cwd=root`（codegraph MCP 子进程继承 OS cwd）、步骤超时留在 `scheduler.py`——它们是循环策略而非 CLI 细节；`.loop/result.md` 与 `__JSON_ACTION__` 属 prompt 级契约，跨后端通用（pi 实测：result.md 单 JSON 对象一次通过，`__JSON_ACTION__` 能被现有正则解析，text/json 两种模式的 stdout 都没有 qodercli 那类启动噪声）。新增后端 = 档案表加一行 + 两个 builder 函数（pi 路线与调研见 `docs/AGENT_BACKEND.md`，内部文档、不随仓库分发）
- **G 路径（聊天通道直接回复）同样在收口里**：`wecom_server/router.py` 的三处 spawn（需求归属分类、每轮问答、漏登记纠正）原先自己拼 qodercli argv、自己读 `~/.qoder/settings.json` 的模型、自己剥启动噪声，现已全部改走 `agent_cli`——router 里不再出现任何二进制名或模型来源。两条路径的契约差异记在 `agent_cli` 顶部：G 的 prompt 从 **stdin** 进、回复从 **stdout** 出，所以 chat argv 不带任何提示词参数。pi 的 chat `--tools` 比 loop 更窄（去掉 `mcp`：G 从 `state.json` 取答案，MCP 只会拖慢人在等的这条回复）。**审计钩子的投放**：qodercli 能按次收 `--settings` JSON，pi 的对应物（扩展侧事件 `tool_call`）只能来自**加载的扩展**，所以本仓库带了一个 ~47 行的适配器 `wecom_server/hooks/pi_audit_bridge.ts`——它把 pi 的工具事件映射成 `audit_hook.sh` 的 stdin 契约（`bash{command}` / `edit|write{path}` → `file_path`，按 `ctx.cwd` 绝对化并镜像 pi 的 `~` 展开，否则相对 `pending.json` 会漏过要求前导斜杠的 Guard 1），再 `spawnSync` 同一个 shell 钩子，rc==1 就把 stdout 当 block reason 回喂模型。**守卫逻辑只有一份**：改 `audit_hook.sh` 两个后端同时生效。`agent_cli.chat_audit_mode()` 报告投放方式——`"settings"` / `"extension"` / `""`，其中 `""`（后端不支持按值注入**或** `.ts` 没被打进包）才是审计链真的断了，router 首轮显式打一条 warning；扩展路径缺失时**不加** `-e`，因为 pi 对加载失败的扩展是 rc=1 硬失败，打包问题不该变成整个聊天问答不可用。**两个后端共有的孔洞**：Guard 2 只认 `tool=Edit`，G 若用 Write 整体覆盖 spec.md 就不会留快照（新建 spec.md 也因 `[ -f ]` 跳过），此时 `spec_result` 报不出变更规模、纠正循环也读不到东西。另：G 的模型回落值（原硬编码 `DeepSeek-V4-Flash`）一并去掉了——取不到就不传 `--model`，与 loop 同一口径
- **MR 目标分支守卫（本机可选，随 --settings 注入）**：`router._audit_settings()` 在 G 会话的 `--settings` 里追加 `~/.qoder/hooks/mr-target-branch.sh` 的注册——Bash 两条条件（`glab mr create` / `git push -o merge_request.create` 必须显式带 target 且禁止 master/main）+ MCP 工具名 matcher（`mcp__gitlab__create/update_merge_request` 读 `tool_input.target_branch`，MCP 调用不经 Bash，Bash-only matcher 拦不到）。钩子文件不存在时静默跳过（非本机环境不阻断）；改维护规则只改那一个脚本，用户级 `~/.qoder/settings.json` 与 G 注入两处注册共用
- **跨进程锁 = fcntl.flock 内核独占锁**：`.loop/lock` 文件永久保留（绝不 unlink），进程死亡内核自动释放锁，无需死 pid 回收；锁内容只作展示/审计
- **状态持久化**：state.json 原子写（mkstemp + fsync + replace）+ 滚动 `.bak` 备份；丢失自动从备份恢复，损坏先隔离（`state.json.corrupt-<ts>`）再恢复，无备份才重建并告警
- **安全阀**：同 action 重复 3 次自动中断、200 步上限、LLM 步骤 6h / 本地命令 30s / 最终门禁 mvn 30min·仓（commit 兜底 95min）三层超时、hard_errors 用尽 3 次转 BLOCKED
- **双层哈希**：spec_hash（内容）+ spec_norm_hash（忽略注释/格式），纯注释变更跳过 loop
- **plan_hash 变更检测**：编辑 plan 后自动从 MAKER_STEP1_RED 重跑，实现始终对齐最新方案
- **状态真值表**：状态语义收敛在 constants.py 的 STATUS_TABLE 单点定义，调度/路由/微信三处共用，消除语义漂移
- **状态隔离**：每个需求独立 `.loop/state.json`，切换 `--root` 无损
- **macOS 兼容**：pip 安装因 externally-managed-environment 被屏蔽，改用 shim 方式
