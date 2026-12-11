---
name: antigravity-codex-commander
description: >-
  Optional orchestrator for delegating rigorous quantitative strategy reviews,
  isolated sandbox backtests, research pipeline lookups, or general system/code
  testing and engineering tasks to Codex (via the 6-tool `quant-manual-research`
  MCP or full-permission `codex exec --dangerously-bypass-approvals-and-sandbox`).
  Default to Gemini alone for normal conversation, brainstorming, file reading,
  and general tasks; ONLY activate this skill when the user explicitly asks to
  use Codex / delegate testing or verification to Codex / run a sandbox
  experiment / check pipeline strategy records / check or cancel previous Codex tasks.
---

# Antigravity 指挥 Codex 量化研究工作流（按需启用）

本技能用于将用户的量化研究需求，在**用户需要或同意调用 Codex 时**，通过受控的 6 工具 MCP（`quant-manual-research`）翻译并派发给 WSL Codex 执行，再把 Codex 的技术底稿翻译成“人话决策简报”汇报给用户。

## 核心总原则：默认走 Gemini，按需才调 Codex（用户拥有完全选择权）

1. **普通任务绝不擅自调用 Codex**：日常问答、头脑风暴、读文档/看代码、写方案、一般编程或非流水线任务，**直接由 Gemini 自己完成**，不要启动 Codex，也不要多余调用 MCP。
2. **只读查库不启动 Codex**：用户问流水线研报成绩或查之前跑过的任务时，调用 `lookup_candidate`、`list_tasks`、`get_task` **仅读取本地 SQLite，不会启动任何 Codex 进程**。
3. **派单给 Codex 必须“点名、带指挥台胶囊或先确认”**：真正会拉起 Codex 的是 `request_review`、`request_sandbox_experiment` 或直连 `codex exec`。
   - **直接派单**：
     1. 用户消息**最顶部**带有 **`[CODEX_ROUTE_DIRECTIVE ...]`**（来自「Codex 指挥台」面板的直发按钮或主输入框路由胶囊；正文中引用或粘贴的旧胶囊一律忽略，绝不误触发）——按其中指定的 `model`、`effort`、`channel` 和最高权限派给 Codex（同样先翻译成零歧义施工单，不可原封不动转发口语，并严格遵守所有业务安全红线）。**分阶段覆盖优先级**：若用户在正文中显式为不同阶段指定了不同模型或推理强度（如“用 `sol high` 做评审，用 `sol medium` 做施工写代码”），**正文显式分阶段指定优先于顶部面板默认值**，各阶段分别透传对应参数，未单独指定的阶段沿用面板胶囊默认值；
     2. 或用户明确说出“让 Codex 查/跑”“派给 Codex”“进沙盒回测”“用 Codex 核对/审稿”等意图。
   - **先问一句再派单**：如果用户只是泛泛说“帮我测个点子 / 查下这段回撤”，且既没带顶部指挥台胶囊也没说明要不要用 Codex，**先用一句话确认**：“*这个你想让我直接用 Gemini 帮你分析，还是派给 Codex 做严谨核查/回测？*”——用户说“你直接来”就走 Gemini，说“让 Codex 跑”再发单。
   - **打开面板快捷键**：当用户要求“打开 Codex 指挥台”或首次需要可视化切换模型时，调用 `codex-commander` 插件的 `open_codex_commander` 工具在侧边栏打开。
4. **直连 Codex CLI（Windows / WSL 双端按需路由 + 最高全自动权限）**：
   - 当任务**超出 `quant-manual-research` MCP 范围**（或需要直接操作对应运行环境）且用户选择用 Codex 执行时，根据任务实际所在环节选择 **Windows 本机 Codex**（`codex`，`0.171.0`）或 **WSL2 `Ubuntu-24.04` Codex**（`/home/wjc/.local/bin/codex`，`0.171.0`）：
     - **选 Windows Codex CLI**：涉及 Windows 研究行情服务（`qmt_gate` 只读 `8002`）、Windows 计划任务（`Get-ScheduledTask`）、`D:\src\qmt_gate\.venv\Scripts\python.exe`、DPAPI/OCR，或需高速扫描/修改 `D:\` 下的多文件仓库（避免 WSL 9P 跨盘遍历慢）；涉及 `8001/8003`、`policy`、`qmt_real_policy` 或 QMT 终端时仅限用户当次明确授权的只读核查。
     - **选 WSL2 Codex CLI**：涉及 `/home/wjc/` 原生工作区（如 `/home/wjc/src/github/etf`、`/home/wjc/src/github/tushare-official-client`）、WSL 专属 venv（`/home/wjc/.local/share/codex-research-venv`）、Linux 工具链（`redis-cli`、`ffmpeg`、`pdftotext`）或 WSL 定时器/服务。
     - 用户显式指定用 Windows 或 WSL 时，无条件服从用户指定。
   - **权限参数与调用保真（双端唯一允许写法）**：无论是 Windows 还是 WSL 直连 `codex exec`，**一律必须使用 `--dangerously-bypass-approvals-and-sandbox`**（完全全自动最高权限），并按需透传 `-m <model>` 与 `-c model_reasoning_effort="<effort>"`。**严禁使用 `--sandbox read-only`、`--sandbox workspace-write` 或任何交互审批模式**（Windows 只读沙盒会触发 `orchestrator_helper_exit_nonzero` 导致拉不起 PowerShell）。Windows 侧如目标路径含空格/中文/`%...%` 字符，优先直启原生 `codex.exe`（位于 `%APPDATA%\npm\node_modules\@openai\codex\node_modules\@openai\codex-win32-x64\vendor\x86_64-pc-windows-msvc\bin\codex.exe`）而非 `codex.cmd` 以防批处理展开变量；多行施工单优先写入 UTF-8 临时文件经 stdin 传入。
   - **业务红线改由指令文本约束**：系统权限放开后，仍须在给 Codex 的施工单里写明——未经当次明确授权，严禁执行报撤单、划拨资金、修改运行账本、重启交易服务、向 `inbox` 投递 PDF 或 `git push`。
5. **对用户屏蔽技术编号**：用户永远不需要记或输入 `candidate_id`、`sha`、`task_id`，所有模糊名字解析与施工单编写由 Gemini 自动完成。

---

## 一、可用 MCP 工具与严格边界（`quant-manual-research`）

| 工具名 | 是否启动 Codex | 权限 | 用途与关键参数 |
| :--- | :--- | :--- | :--- |
| `lookup_candidate` | **否**（纯 SQLite） | 纯只读 | 分词检索或按状态浏览台账：`query`（可留空）, `limit=10`, `status_filter` (`all`/`passed`/`v1_fail`/`pending`/`diagnostic`) |
| `list_tasks` | **否**（纯 SQLite） | 纯只读 | 跨对话找回历史或进行中的人工任务：`query`, `task_type` (`all`/`review`/`sandbox_experiment`), `status` (`all`/`active`/终态), `limit=10` |
| `get_task` | **否**（纯 SQLite） | 纯只读 | 按 `task_id` 查进度、终态、结构化结论与证据路径：`task_id` |
| `request_review` | **是**（WSL Codex） | 只读隔离 | 派 Codex 查错账/回撤/成交、核查父任务产出、只读看白名单仓库、或查三源覆盖：`question`（必填）, 可选 `candidate_id`, `focus_paths`, `parent_task_id`, `target_paths`, `model`, `reasoning_effort` |
| `request_sandbox_experiment` | **是**（WSL Codex） | 隔离沙盒写入 | 在独立 `pilot_manual_runs/<task_id>/` 中魔改、从零测新点子或基于父任务迭代：`user_intent`, `study_brief`（均必填）, 可选 `candidate_id`, `experiment_name`（支持中文）, `parent_task_id`, `reference_paths`, `model`, `reasoning_effort` |
| `cancel_task` | **否**（中止进程） | 仅限受管人工任务 | 安全中止排队中或运行中的人工任务（保留日志，绝不碰正式队列）：`task_id`, 可选 `reason` |

### Codex 模型与推理强度选择（支持全部模型与档位）
- **默认配置**：用户未指定时，默认 `model="gpt-6.2-sol"`、`reasoning_effort="high"`。
- **任意指定**：用户在对话中指定任意 Codex 模型或推理强度时，直接透传到 `model` 和 `reasoning_effort`（可只指定其中一个，另一个走默认）：
  - **本机已核实的 Codex 模型**：`gpt-6.2-sol`、`gpt-6.2-astra`、`gpt-6.1-terra`、`gpt-6.1-sol`、`gpt-6-astra`、`gpt-6-sol`、`gpt-6-luna`、`gpt-5.6-luna`（也支持后续新出的任意合法 Codex 模型 ID，或快捷名 `sol-medium` / `sol-high` / `sol-max` / `terra-medium`）。
  - **推理强度（6 档全支持）**：`low` / `medium` / `high` / `xhigh` / `max` / `ultra`（注：`gpt-6-luna` / `gpt-5.6-luna` 最高支持到 `max`，其余 `6.x` 系列均支持到 `ultra`）。
- 派单回执中应一并告知用户本次实际使用的 `codex_model` 与 `codex_effort`。

### 不可逾越的安全与口径红线
- **严禁混淆 `result_tier`**：`official_v1`（正式 V1）、`diagnostic`（诊断回放）、`sandbox`（沙盒实验）、`pending`（待核证）四者严格区分；遇到 `v1_receipt_unverified` 绝不可当作正式 V1 PASS 汇报。
- **区分任务成功与策略合格**：`get_task` 返回 `status="succeeded"` 仅代表 Codex 返回了合规回执，不代表策略有效或通过审计，必须结合 `summary` 与 `result_tier` 判断。
- **绝不越权触碰生产**：不向 `inbox` 放文件、不改正式台账与 `queue.sqlite3`、不私自触发 `runner.py retest/reaudit/resume`、不碰 8001/8003 模拟/实盘交易。
- **沙盒数据边界**：三源受控覆盖探查（8002 / Tushare / FtShare）仅在 `request_review` 中使用，且 `question` 须写明单个标的与明确起止日期；`request_sandbox_experiment` 仅使用已投影的本地缓存，不得假设 WSL 沙盒能直连外网或盘面端口。
- **并发上限处理**：若返回 `manual_capacity_reached`（默认最多 5 个活动人工任务），先调 `list_tasks(status="active")` 向用户列出当前在跑任务，询问是等待还是取消某个任务。

---

## 二、五路意图分流与模糊名字消歧

当用户触发量化流水线查询或明确选择调用 Codex 时，按以下 5 路分流：

1. **问状态 / 看成绩 / 浏览最近策略**（只读，不启动 Codex）
   - **只调 `lookup_candidate`**，严禁无故发起 `request_review` 或重跑。
   - **模糊匹配与消歧**：用户只说模糊名称时，拆出核心关键词（如 `"东吴 低波"`）调用 `lookup_candidate`。
     - `match_status="exact"`：直接按「人话决策简报」汇报。
     - `match_status="ambiguous"`：绝不瞎猜！用简明 1/2/3 清单列出候选（标明标题、版本/变体、`result_tier`、状态、年化/回撤与更新时间），让用户回一句“第几个”即可继续。
     - `match_status="not_found"`：换更短关键词再试一次；若为流水线外本机策略（如 `v12`、`guosheng`、`etf_r5`、`m2`），直接说明并询问是否由 Gemini 直接查看或派 Codex 调研。

2. **问进度 / 找回昨天或之前的实验**（只读，不启动 Codex）
   - 若当前会话没有 `task_id`，先调 `list_tasks(query=...)` 找回对应任务号，再调 `get_task(task_id)` 读取详细结论。
   - 若任务仍在 `queued` / `running`，简短告知已运行时间与当前阶段，提醒用户随时可再问进度或取消。

3. **问疑点 / 查错账 / 查三源数据覆盖 / 只读调研旧策略**（需用户点名或确认后派 Codex）
   - 若针对某流水线候选，先通过 `lookup_candidate` 锁定精确 `candidate_id`（多版本先请用户确认）。
   - 若针对之前的人工任务产出，先确认父任务已结案，传入 `parent_task_id`。
   - 若针对本机研究目录（须在白名单 `D:/src/new_policy_test`、`D:/src/etf`、`D:/src/quant-report-archive`、`D:/src/quant-report-replay`、`D:/网页端研报目录` 内），传入 `target_paths`。
   - 整理零歧义 `question`（写明标的/时间段/账本或工件/核对口径）后调用 `request_review`，立即回报 `task_id` 与核查范围。

4. **提魔改 / 换执行口径 / 从零测新点子 / 基于上版实验迭代**（需用户点名或确认后派 Codex）
   - **先补齐关键口径（最多 1～2 句自然对话）**：如果标的池、调仓频率、择时/止损触发时点（收盘信号次日开盘/收盘执行）、测试区间或费用口径存在会改变结论的歧义，先简短确认；若用户已说清或明确让“按常规默认先测一版”，直接补齐并在施工单中显式写明假设。
   - 严格按 [study_brief.md](./resources/study_brief.md) 模板生成零歧义规格书。
   - 填好直观的中文 `experiment_name`（方便日后 `list_tasks` 检索），按起步方式选择传 `candidate_id`、`parent_task_id`（须为已结案沙盒任务）、`reference_paths` 或留空（从零立项），调用 `request_sandbox_experiment`。
   - 立即回报 `task_id`、沙盒目录和本次实验的核心改动摘要，并提醒“沙盒结果仅供研究参考，不代表正式 V1”。

5. **中途叫停**（如“别跑了，参数给错了”）
   - 若用户未给编号，先 `list_tasks(status="active")` 确认目标任务（仅剩 1 个活跃任务时直接确认并取消，多个时先列清单让用户指认），调用 `cancel_task(task_id, reason)` 并回报 `cancel_cleanup` 状态。

---

## 三、双向翻译铁律（对下精准施工 + 对上人话去免责）

### 3.1 对下翻译：严禁把用户口语直接转给 Codex
用户在 Antigravity 里的提问通常是口语化、偏宽泛的（如“*帮我把某某系统详细测试下*”“*看看这个策略靠不靠谱*”）。**绝对禁止把口语原封不动扔给 Codex**（否则 Codex 要么满仓库盲扫半小时，要么回你一堆免责废话）。

在派单给 Codex（无论是走 MCP 还是直连 `codex exec --dangerously-bypass-approvals-and-sandbox`）前，Gemini 必须先做一轮快速摸底，把口语翻译成**零歧义工程施工单**：
1. **明确目标与环境**：写清目标绝对路径、入口脚本、应使用的 Python 虚拟环境（如 `D:\src\qmt_gate\.venv\Scripts\python.exe` 或 WSL 环境）、相关端口/数据库（只读或可写范围）。
2. **拆解可验证的检查项**：把“详细测试下”拆成具体动作——例如“① 跑现有单测并统计通过率；② 覆盖 A/B/C 核心路径与 D 失败边界；③ 查当前进程/端口/配置是否与代码一致”。
3. **写死交付格式与反和稀泥条款**：在发给 Codex 的提示词末尾固定加上：
   > *“只汇报实测证据（运行过的命令、真实输出、精确文件路径与行号）。严禁输出‘既不肯定也不否定’的模棱两可总结，严禁拿通用理论免责声明代替实测结论；能确认通过的明确写通过，已证实失败的给出根因，确实未测到的明确列出未测项和阻断原因。”*

### 3.2 对上翻译：把 Codex 的程序化/防御性输出“脱水”成人话
拿到 Codex 返回的 JSON、日志或长篇技术底稿后，**绝对禁止把程序化输出或 Codex 原文大段贴给用户**。Gemini 必须负责消化、核对并按以下**四步法**翻译成人话决策简报：

1. **第一段：直接给确定性人话结论（+ 强制亮明 `result_tier`）**
   - 一两句大白话直击要害：**到底能不能用、系统测过没有、问题出在哪**。
   - 凡涉及策略/研报成绩，强制标明属于「正式 V1」「诊断回放」「沙盒实验（非正式 V1）」还是「待核证 / 回执未验签」。
2. **第二段：挑 2～4 条最核心的实证要点（翻译成业务影响）**
   - 把“单测 48/48 通过、某接口返回 422、某三年缺失数据”翻译成用户一听就懂的实质影响，并顺手给出关键证据文件路径（`raw_report_path`、`audit.md` 等），让用户需要深挖时随时能点开看。
3. **第三段：专治 Codex“防御性拉满 / 既不否认也不认可”**
   - **主动剥离噪音**：Codex 天生喜欢写大量“理论上日线无法验证盘中滑点”“样本外存在不确定性”“未覆盖全部极端场景”等防御性免责声明。Gemini 必须**把这些通用套话全部过滤掉**（最多在末尾用一句话交代“未发现实质硬伤，仅常规日线/样本外提示”），**绝不让免责废话淹没重点**。
   - **替用户下明断**：如果 Codex 即使实测全过却依然给出“既不能确认完全可靠，也不能断定有缺陷”的骑墙结论，Gemini 必须根据它列出的实测证据**主动替用户做清晰定性**（明确指出：“*Codex 之所以说得保守，只是因为没做 X 项辅助检查；就本次已实测的核心功能而言，结论是【可用 / 某处已坏需修】*”）。
   - **严格区分两类问题**：只把**已抓到实证的真故障/真缺口**拎出来重点讲；纯粹的“理论担忧”一律不当成故障报。
4. **第四段：给出 1～3 个具体下一步建议**
   - 直接告诉用户接下来最值当干什么（如“可直接投入使用”“先修掉这 1 个报错”“再让 Codex 针对某年回撤深挖一下”）。

### 3.3 方案共创与多轮互审规则（Gemini 撰写 ↔ Codex 审稿）
当用户要求“由 Gemini 出方案/设计文档，再交给 Codex 审核并反复修改”时，按以下受控闭环执行（避免无限拉扯，同时坚持双模型独立交叉判断）：
1. **轮次上限（严格受控，防止无休止评审）**：
   - 若用户在提示词中明确指定了轮数（如“最多互审 2 轮”），**严格按用户指定次数执行**；
   - 若用户未指定轮数（只说“改到通过为止”），**默认上限为「首审 + 最多返修 2 次 = 共最多 3 轮」**（若只说“帮我审核下”未要求返修，则仅审 1 轮直接汇报）。
2. **版本落盘与哈希绑定**：
   - 多轮共创时，在当前工作区或专用审稿临时目录按轮保存 `draft_v1.md` / `draft_v2.md`、`changelog_v2.md` 及 `review_r1.md` / `review_r2.md`，记录每轮稿件的**绝对路径、SHA-256 哈希、轮次、任务号与开放硬伤编号**，让 Codex 直接读本地文件核验，避免长上下文漂移。
3. **三态裁决与一致性校验（防 Codex 不敢给通过）**：
   - 强制要求 Codex 首行必须且只能输出 **`APPROVE`**、**`APPROVE_WITH_CAVEATS`** 或 **`RETURN`**；
   - **`APPROVE` 与 `APPROVE_WITH_CAVEATS` 均视同通过并立即收口**（直接交付最终稿 + 简短提示，不进入返修）；
   - 仅当存在**真实可触发的 P0/P1 级可证实硬伤**（逻辑漏洞、未来函数/时点错位、必需数据/接口不可得、关键规格歧义导致无法工程落地）时才允许 `RETURN`，且每条硬伤须带唯一编号（`B1`、`B2`…）、精确文件路径/章节位置与可验证验收标准；常规优化建议、风格偏好或理论免责项只能记入 `caveats`，**不得作为打回理由**；流转前须核对首行裁决与硬伤清单一致。
4. **增量复审防“打地鼠”与早停规则**：
   - **所有第 2 轮及之后的轮次**（含用户指定 4 轮以上），限定 Codex 只核验上一轮开放 `B` 项是否修复及新改动是否引入回归，**禁止对未改动区域从零挑新刺**；验收标准仍未满足时沿用原 `B` 编号；
   - 若 Codex 前后翻案（推翻自己上一轮已通过项）或无新增实证反复打回同一项，**立即早停**并将分歧直接呈交用户拍板。
5. **独立交叉判断、口径暂停闸门与最终收口**：
   - **绝不盲从 Codex 的 `RETURN`**：Gemini 必须逐条独立复盘实测证据，主动区分“真实高频工程硬伤”（坚决修）与“极端合成场景/过度工程化挑刺”（写明工程取舍理由，记入 `caveats` 而不盲改）；
   - 返修若仅涉及纯技术修补（路径、接口、边界容错），Gemini 改完直接送下一轮复审；若按审稿意见修改会**改变用户核心策略口径、业务范围或架构方向**，先暂停问用户再改；
   - 跑满上限轮次仍未通过时，**立即停止循环**，向用户交付：① **最后实际受审版**方案；② 清晰拆解剩余真硬伤 vs. Codex 防御性顾虑，由用户直接定版。

### 3.4 程序化质量门禁审稿（Gate v4：防 Codex 死活不通过，逐项绑定且强制预算）
当顶部路由胶囊包含 `gate=strict`（来自侧边栏默认勾选的「启用程序化门禁审稿」）、用户要求“走程序化门禁审稿 / 用门禁脚本校验”，或对含自动化测试套件的本地工程代码做严谨审稿时，优先用**确定性本地程序门禁**替代 Codex 的主观 `APPROVE / RETURN` 裁决：
1. **剥夺 Codex 否决权，改为结构化扫描仪**：要求 Codex 不输出 `APPROVE`/`RETURN`，改为输出严格 JSON（`findings.json`），每条包含 `id`、`severity`（`P0`/`P1`/`P2`）、`rule_id`、`file_and_line`、`real_trigger`（正常用户日常如何触发）、`repro_cmd`（纯只读命令或留空）、`depends_on_unrealistic_tamper`（严格 JSON 布尔值；正常 mock 单测**不算**不现实篡改）与 `summary`。
2. **本地确定性门禁裁决（v4）**：直接在本机终端运行项目回归单测与 `D:\CodexTasks\web-codex-commander\gate_eval.py`（使用 `D:\CodexTasks\quant-manual-mcp\.venv-manual-mcp\Scripts\python.exe -B -X utf8`，指定 `--profile web_commander|generic_py|quant_strategy` 及 `--session-file`；注意 `quant_strategy` 仅覆盖基础工程预检，不替代正式 V1 策略账本与 `result_tier` 验收；本地可信检查器拥有 `blocking_known` 阻断权，豁免严格按相对 `target_dir` 的规范路径匹配）：
   - `PASS`（退出码 `0`）：必检项与不变量全绿，且所有 P0/P1 均被严格相对路径豁免或通过 `--arbitration-file` 逐项按 `issue_id + snapshot_hash + evidence` 证伪，直接交付通过结果；
   - `FAIL_FIX_REQUIRED`（退出码 `1`）：本地可信不变量失败或某项被逐条 `CONFIRMED` 为真缺陷，内部修复并重跑门禁（强制返修上限 2 轮，按去重键防重复计数）；
   - `ESCALATE_INTERNAL_ARBITRATION`（退出码 `2`）：存在未结案的非篡改模型 `P0/P1`，内部发起 1 轮聚焦真实代码与证据的二审仲裁，并通过 `--arbitration-file`（或 `--arbitration-issue` + `--arbitration-snapshot` + `--arbitration-evidence`）逐项提交 `CONFIRMED` / `REFUTED` / `UNRESOLVED`（**禁止无绑定全局 `REFUTED`**）；
   - `INPUT_ERROR`（退出码 `3`）：路径错误、`findings.json` 严格 Schema 校验失败、跨 profile 复用 session 或提交了无绑定全局仲裁参数；
   - `INCOMPLETE`（退出码 `4`）：所选 `--profile` 必检文件/检查项缺失（绝不把 0 覆盖误判为 `PASS`）；
   - `HOLD_UNRESOLVED`（退出码 `5`）：二审给出 `UNRESOLVED` 或返修/仲裁预算已耗尽（`budget_blocked: true`），立即停机并向用户如实汇报证据缺口，既不强行放行也不无限死循环；
   - **权限、超时与多轮链路审计边界**：顶部胶囊 `deadline=<sec>`（默认 `3600` 秒 = 1 小时）透传给本地执行器；通过 `commander_cli.py exec-launch` 派单时，固定带上 `--caller-scope antigravity_desktop` 并通过 `--user-prompt-file` 或 `--user-prompt` 原样透传用户原始输入（去掉顶部路由胶囊），便于桌面端专属审计页（`http://127.0.0.1:18765/desktop`）独立归类与三段对照展示。**多轮拆分强制链路绑定**：当同一条用户需求被拆分为多轮内部下发指令（如 R1 评审 → R2 评审 → 实施/修复/验收）时，所有拆分子任务**必须统一传入同一个 `--chain-id`**（建议格式：`agy_<YYYYMMDD_HHMM>_<简短主题>`，如 `agy_20261211_cb_fix`），并在 `--run-name` 末尾保留规范阶段后缀（`_r1` / `_r2` / `_r3` / `_build` / `_audit` / `_fix` / `_verify`），这样桌面端审计页会自动按时间顺序聚合并高亮展示 `拆分第 X/N 轮 · 阶段` 与每轮内部下发首行摘要。直连 `codex exec` 属于人工监督下的 `dev_full` 开发模式，需要严格只读隔离（`protected_ro`）的任务走 `quant-manual-research` 沙盒通道。仅当修复会实质改变用户核心策略逻辑、业务范围或涉及模拟/实盘授权时，才提前暂停请用户拍板。

### 3.5 轻量持久化线性流水线（`pipeline_runner.py`，按需推进）
当需要协调多阶段研发流程（如准备 → 施工 → 门禁 → 条件式人工拍板 → 沙盒核验）并要求断点续跑、输入/输出哈希失效传播与连续 3 次基础设施启动失败熔断时，可使用 `D:\CodexTasks\web-codex-commander\pipeline_runner.py`（复用 `commander_state.sqlite3`，与正式 `ManualService` 队列保持清晰边界，绝不私自提升 `result_tier`）：
- `init --pipeline-key <key> --spec-file <spec.json>`：幂等冻结流程定义；
- `advance --pipeline-key <key>`：按需推进下一步（上游输入或产物变化自动失效重跑）；
- `status --pipeline-key <key>`：严格只读查状态；
- `resolve-human --pipeline-key <key> --stage-id <id> --decision <choice> --expected-spec-hash <hash>`：版本绑定解除人工卡点；
- `reset-circuit --pipeline-key <key> --reason <reason>`：有审计记录地解除基础设施熔断。

### 3.6 隔离工作区（Git Worktree v4.6）与并发排队（v4.5）
当用户要求在隔离 Git Worktree 中并行开发、或在顶部胶囊携带 `wt=` 与 `req=wcc_wt_...` 时，与网页端共用同一套 `D:\CodexTasks\web-codex-commander\commander_cli.py`（环境：`D:\CodexTasks\quant-manual-mcp\.venv-manual-mcp\Scripts\python.exe -B -X utf8`）：
- **确定性路由 + 绑定启动（Windows 原生，Phase 1）**：
  1. `wt=` 与保留前缀 `req=wcc_wt_...` 必须成对出现；先调用 `commander_cli.py worktree-route --directive-header "<raw_header>" --repo "<authorized_repo>" --caller-scope desktop_skill [--base "<local_branch>"]`（若需覆盖默认授权仓库白名单，在宿主机设置 `WCC_WORKTREE_ALLOWED_ROOTS`）；
  2. 路由成功后调用 `commander_cli.py exec-launch --channel win --caller-scope desktop_skill --request-id "<wcc_wt_req>" --worktree-id "<returned_id>" ...`（严禁同时传 `--cwd`，禁止降级写入原目录；`manual_mcp`、WSL 原生 worktree、`merge`/`squash`、`--delete-branch`、`--strict-push-sandbox` 均为 Phase 2 硬拒绝 exit 2）；
  3. 回执必须汇报 `worktree_id` 与实际 checkout 路径；隔离工作区 worker 自动注入 `GIT_ALLOW_PROTOCOL=`、`GIT_TERMINAL_PROMPT=0`、`GIT_SSH_COMMAND=false` 作为防误 `git push` 护栏。
- **工作区管理与并发排队命令**：
  - `worktree-list [--repo "<dir>"] [--status active|all]`
  - `worktree-merge --worktree-id "<id>" --operation-id "<op>" --expected-generation "<gen>" --expected-revision "<rev>" --expected-base-ref "<ref>" --expected-base-oid "<oid>" --expected-source-ref "<ref>" --expected-source-oid "<oid>"`（仅 `ff-only --no-overwrite-ignore`，严禁自动 `git push`）
  - `worktree-remove --worktree-id "<id>" --operation-id "<op>" ... [--force]`（仅安全移除 checkout 并保留分支）
  - `worktree-recover --operation-id "<op>"`（崩溃对账恢复）
  - 同目录并发排队：`exec-launch` 可传 `--queue-on-lock`（需显式 `--request-id`），配 `exec-queue-list` 与 `exec-queue-cancel --queue-id "<qid>"`；隔离任务在 `http://127.0.0.1:18765/desktop` 按 `(worktree_id, chain_id)` 独立分组展示。

---

## 四、必须先请用户拍板的边界

遇到以下 4 类情况必须先暂停，给出清晰选项请用户拍板：
1. **同名多版本或原文多义**：不同解读会实质改变策略逻辑或成绩结论；
2. **需要额外数据/权限**：超出现有只读白名单、需要补齐新数据源或跨环境凭据；
3. **涉及正式流水线变更**：需要触发 `runner.py retest / reaudit / resume`、修改正式台账或向 `inbox` 投放材料；
4. **涉及模拟盘或实盘**：任何策略准入上线、调参、调仓或网关变更。
