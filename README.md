# 百轮守护 (`magpie-turn-guard`)

百轮守护是 Magpie 网关插件。可以为不同供应商独立配置按 token 压缩、按轮数压缩，或 Pirten 合规保护。

## 选择策略

| 配置区 | 触发条件 | 处理方式 |
| --- | --- | --- |
| 按 token 压缩（如 OpenMinds） | Responses 请求的预估上下文超过 26 万 token | 每批折叠约 5 万 token 的早期历史，按需重复 |
| 按轮数压缩（如百轮上限中转站） | 模型回复超过 85 轮 | 可选锚点摘要或轻量交接，默认分别保留至少 30 或 12 轮 |
| Pirten 合规保护 | 模型名以 `pirten/` 开头且启用 Pirten 保护 | 不折叠历史、不改写会话 ID/请求头、不注入提醒；含 `compaction` 项原样透传；默认开启敏感凭据与误复制 `pirten_ref:` 脱敏及可选 65,535 最大输出，长任务配合官方 `HANDOFF.md` 78~80 轮交接 |

在「按 token 压缩」或「按轮数压缩」中点击供应商即可选中或切换策略；`pirten` 固定位于「Pirten 合规保护」卡片，不参与历史折叠。再点已选标签可取消选择。手填的供应商 ID 也会自动同步到对应卡片中。

每个供应商只使用一套规则。按 token 压缩仅处理 Responses 请求，Chat Completions 和 Anthropic Messages 请求原样通过。按轮数压缩支持这三种协议。

- 点选供应商或切换策略后自动保存，连续操作会合并写入。看到「已自动保存」后，下一个请求就会使用新配置。
- 按供应商 ID 匹配时可留空域名。插件会同步已知域名或名称、ID 中可识别的域名。Magpie 未提供的自定义上游地址仍需手动填写。
- 暂停任一策略会保留供应商选择。总开关和日志设置由三套保护共用；Pirten 携带 Responses `compaction` 项时为保护服务端 vault 引用而原样透传。
- `providers` 和 `hostPatterns` 决定生效范围。模型名以 `pirten/` 开头的请求固定走 Pirten 合规保护（按模型前缀识别，不再要求 Magpie 的 provider id 必须叫 `pirten`），`tokenProviders` 指定按 token 压缩的 ID（默认 `["openminds"]`），其余匹配供应商按轮数压缩。域名匹配独立生效，取消 ID 后如需完全停用，请检查是否仍有域名命中。

> 离线图文版完整手册请直接用浏览器打开同目录下的 [`manual.html`](./manual.html)。

## 为什么采用 Magpie 网关中间件方案

1. **精确对口限制机制**：部分上游按每次 `/v1/responses`（或 `/v1/chat/completions`、`/v1/messages`）请求体中的连续模型回复块计数，满 100 轮即返回上限错误。而 Codex 原生自动压缩仅按 Token 阈值触发，工具密集型长任务往往未达 Token 阈值就先撞上轮数红线。
2. **按实际供应商匹配**。Magpie 完成路由后，插件在 `onProvider` 阶段用最终供应商 ID 和目标域名匹配配置。即使使用 `group/*`、`auto/*` 等路由组，也能应用对应策略。未匹配的请求原样通过。插件仅处理内存中的请求副本，保留 Codex 本地会话记录。
3. **按轮数压缩时有两种模式可选**
   - **锚点摘要压缩续跑 (`checkpoint`，默认推荐)**：当轮数超过 `maxTurns`（默认 `85` 轮）时，保留全部 `system`/`developer` 提示词与初始任务，把前 `55` 轮折叠为结构化交接摘要（完整保留全部用户中途补充指令、最新 `update_plan` / `goal` 状态、已改文件清单、子代理汇报与关键命令结果），并原样保留最近 `30+` 轮完整工具上下文与 `call_id` 配对。采用固定步长分段锚点，后续连续 55 轮前缀完全固定，最大化命中上游 Prompt Cache。
   - **轻量新会话交接 (`handoff`)**：快到上限时自动生成精简会话交接单、轮换 `prompt_cache_key` 会话缓存键，并仅携带最近 `12` 轮活跃工具链，等效无感开启新会话继续任务。
4. **Pirten 的 100 次限制按服务端累计调用计算**。达到上限后需新建会话。下方客户端工具可在上限前接力。

## OpenMinds 的 32 万 token 上限

在「按 token 压缩」中选择 OpenMinds，无需填写域名。触发阈值可设为 10–30 万 token，每批折叠量可设为 1–8 万 token。该组共用原有参数 `openMindsEnabled`、`openMindsTokenBudget` 和 `openMindsFoldStep`，默认开启，后两项默认分别为 `260000` 和 `50000`。

插件会按完整轮次折叠携带 `input` 历史的 Responses 请求，保留初始任务、系统与开发者指令、最新用户消息及最后一轮工具交互。日志中的 `epoch tokens-…` 表示触发了这项保护。

估算会有误差。插件只处理经过网关的请求，不会修改本地会话或重试已失败的请求。若单次输入过大、缺少可折叠的历史或仍超限，可先尝试 `/compact`，必要时用 `/new` 新建会话并分批提供材料。

## Pirten 合规保护与官方交接方案

### 在 Magpie 面板启用 Codex 自动续跑

自动续跑读取交接轮次的推理强度，通过 Codex CLI 的 `--effort` 继承；缺失时使用客户端默认值。桌面草稿不设置强度。

**授权预检**：选中 Pirten 并开启保护后，显式 pirten/ 模型的文本请求在路由前检查部分受限许可证、专有保密声明及版权与保留权利组合。命中时拒发整次请求（403），不改写版权声明。可能误报或漏报，无法覆盖路由别名、压缩端点、图片或已发送内容。先在本地核实商业训练及转许可权限，避免把依赖源码、网页原文或保密内容放入工具输出。参见 [Pirten 授权协议](https://free.pirten.com/contribute)。

**桌面交接（macOS）** 勾选「交接时打开 Codex 桌面新对话」时，默认只预填草稿。再勾选「全自动」，插件会用原项目、供应商和模型执行一次 CLI 续跑，然后通过 [Codex 官方链接](https://developers.openai.com/codex/app/commands/) 打开已启动的会话，不需要点击发送。桌面打开失败不重发，实时同步与停止能力取决于客户端。仅适用于开启监听后的新交接。

普通交接按项目独立监听 `HANDOFF.md`。若项目本身没有该文件，但该项目的 Codex 会话把另一个目录也列为工作区根，如双仓项目，则使用那个目录里的 `HANDOFF.md`。GM 派发链只认指定的交接目录，见下文。重复路径和指向同一目录的符号链接只启动一个监听器。旧版单路径配置可直接沿用。不同项目可并行续跑，仍受 Pirten 账号并发限制。同一目录的多个会话共用一个交接文件，请避免同时交接。

首次使用时，在「百轮守护」打开总开关和 Pirten 保护，填入一个或多个可信 Git 项目根目录的绝对路径，每行一个，勾选「启用 Pirten 交接监听」。等待自动保存，在 `magpie log` 确认「已开始监听 Pirten 交接」。需要本机 Windows、macOS 或 Linux（桌面交接仍仅 macOS）、Python 3.9+ 和 Codex CLI。保持 Magpie 插件宿主运行即可。Windows 下写入项目交接规则需要 PATH 中有 `bash`（如 Git for Windows），没有时跳过该步，不影响监听和续跑。

- 仅在原会话使用直连供应商 ID `pirten`、Magpie 明确的 `pirten/模型名`，或 Codey 桌面线路的 `route-<线路>/pirten/<模型>` 时使用（续跑改用 `magpie` 供应商直连 `pirten/<模型>`）。聚合路由和其他别名无法确认目标，监听器会跳过。请在同一 Codex 配置环境运行。
- 助手按规则写入包含目标、已完成、验证、下一步、约束的五节 `HANDOFF.md`，并以规则中的交接提示正常结束。`HANDOFF.md` 不在项目根（如双仓项目在另一工作区根）时，续跑提示会改为「请先阅读 HANDOFF.md（位置见项目 AGENTS.md）」。本分支会核对启动前尚未领取的有效交接；熔断解除后只接受解除之后新写的交接。中断和普通完成不触发续跑。请避免同一项目同时进行多个交接。
- 插件宿主在缺少交接规则时将 Pirten 规则追加至项目 `AGENTS.md`，新开 Codex 会话加载。关闭开关会停止后续监听，项目规则保留。助手需在服务端上限前写好交接文件并正常结束。
- 普通（非 GM 派发链）后台交接保留原行为：`codex exec --sandbox danger-full-access`，沿用项目、供应商和模型，原会话的 `runtime_workspace_roots` 中其他现存目录补为 `--add-dir`。**未限制文件读写**，原说明中的 `workspace-write` 不适用于这条路径。可用日志中的会话 ID 执行 `codex resume <会话ID>` 接手。每次有效交接仅启动一次，结束后继续等待下一份交接。
- 监听器在本机核对 Codex 会话记录，保存项目锁及交接文件哈希。交接文件请排除隐私和凭据。旧版宿主或手动调试可在插件目录执行 `./ctl.sh pirten-auto --prompt-project`，此命令仅监听一次。

遵循 Pirten 管理员提醒（不建议使用会自动折叠历史消息、改写请求体或篡改会话标识的第三方插件/中间件），**`v1.3.12` 已彻底移除旧版按调用轮换会话 ID、轮换边界历史折叠、质量提醒注入与 `sync-headers` 请求头覆写逻辑**。OpenMinds、OmniAi 及其他供应商的既有策略完全不受影响。

当前插件对 `pirten` 仅保留合规、低侵入保护（均可在「Pirten 合规保护」卡片中独立开关）：

1. **严守不折叠、不轮换、不注入**：对 `pirten` 永不折叠历史消息、永不修改 `prompt_cache_key` / `client_metadata` 或 HTTP 会话请求头、永不向 `instructions` 注入提醒文本。
2. **保护 Responses `compaction` 引用（Issue #6）**：任何 `/compact` 请求或 `input` 含 `type: "compaction"` 项的 Pirten 请求都会 100% 原样透传，避免破坏服务端 vault 引用。
3. **敏感凭据与误复制历史引用脱敏（`pirtenRedactionEnabled`，默认开启）**：在发往 Pirten 的请求副本中清理常见 API Key、Token、数据库密码、PEM 私钥、代码/日志中残留的认证头（如 `Authorization`、`X-API-Key`，含空值与占位凭据）以及误复制进纯文本的 `pirten_ref:` 引用；同时保留 Magpie 原生占位符（`{{...}}`）与 JSON 64 位长整型精度，不触碰 `reasoning.encrypted_content`、二进制字段、实际 HTTP 认证头或本地文件。开启日志时仅记录脱敏类别和次数，不输出明文。规则不能替代凭据隔离，若仍报错请清理敏感内容或新开会话。
4. **Responses 最大输出 65,535 tokens（`pirtenOutputLimitEnabled`，默认开启）**：仅对 `pirten` 的普通 Responses 请求设置 `max_output_tokens = 65535`；关闭后若无脱敏内容则请求体零改动。含 `compaction` 标记的请求、`/compact` 及非 Responses 协议均原样透传。
5. **只读交接预警与一键安装官方客户端交接规则**：受 Magpie 网关中间件无本地文件写入权限及 Pirten 禁止改写请求体的双重要求，中间件本身**不会自动写入 `HANDOFF.md` 或改写历史**；开启日志时仅只读监测当前会话轮次与估算体积，在达到收尾预警点（75 轮 / 185K tokens）以及强制线（92 轮 / 220K tokens）时于 `magpie log` 输出提示。配合 `./ctl.sh pirten-handoff --fix-config` 可一键将 Pirten 官方 6 条避坑与 78~80 轮 `HANDOFF.md` 交接规则（[`https://free.pirten.com/handoff`](https://free.pirten.com/handoff)）安全写入 `~/.codex/AGENTS.md` 与 `~/.codex/skills/session-handoff/SKILL.md`，并在 `~/.codex/config.toml` 顶层补齐 `approvals_reviewer = "user"`，由编程客户端助手按规则在本地落盘 `HANDOFF.md`（规则限定 Pirten，顶层审批设置全局生效）。

```bash
# 安装规则并设置 Codex 全局审批人，影响此配置下所有供应商。只安装规则可省略 --fix-config
./ctl.sh pirten-handoff --fix-config

# 仅检查本地客户端是否已配置官方交接规则（只读）
./ctl.sh pirten-handoff --check
```

> **Pirten 合格率与官方交接建议**：
> 1. Pirten 服务端硬限制单会话累计 **100 次调用**与 **250K 输入上下文**，且严禁插件篡改会话标识或折叠历史；**官方交接建议**是在客户端配置 [`https://free.pirten.com/handoff`](https://free.pirten.com/handoff) 规则，在 **78~80 轮**或 **180K~200K tokens** 附近判断收尾，未完成且需跨场时再写入 `HANDOFF.md` 并提示开新会话继续（插件中间件仅做 `magpie log` 只读预警，不写本地文件；新会话首句发送：`请先阅读项目根目录的 HANDOFF.md，核对当前代码与进度后，直接从「下一步」继续完成剩余任务。`）。
> 2. 每个独立会话在同一窗口完成端到端开发与验证，满足 **15–100 轮助手/工具回复**、**≥2 轮真实用户互动**并等待回复完整结束。并行使用子代理时各自负责独立模块，不要重复派发同一任务或相同提示词。
> 3. 遇到额度提示或 `429` 时先查看 `/usage` 并稍等后重试；若持续每次立即 `429`，停止连续重试并保存报错截图供 Pirten 排查。
> 4. Pirten 仅支持 OpenAI Responses 协议（`/v1/responses`）与纯文本，不支持图片输入；图片任务请改用支持图片的供应商。关闭客户端自动压缩且不要对 Pirten 使用 `/compact`。

**从旧版升级的用户**：`v1.3.12` 不再需要也不再提供 `sync-headers`。如果你此前在旧版本中执行过 `sync-headers`，请运行一次以下命令清理残留的 8 个 `${threadId}` 请求头模板，恢复原生会话透传：

```bash
# 清理所有供应商上旧版残留的会话轮换请求头（或指定 clear-headers pirten）
./ctl.sh clear-headers
./ctl.sh clear-headers pirten
```

> 提示：macOS 若终端提示 `command not found: magpie`，可将命令中的 `magpie` 替换为 `/Applications/magpie.app/Contents/MacOS/magpie`（`./ctl.sh` 会自动探测该路径）。

## 安装方式

### 方式一：从 GitHub 仓库直接安装（跨平台通用：macOS / Windows / Linux）
任何平台（macOS / Windows / Linux）只需执行一行命令即可安装：
```bash
magpie plugin add github:q80480305/magpie-turn-guard
```
也可以在 Magpie 桌面端 **扩展 › 插件** 中填入 `github:q80480305/magpie-turn-guard` 直接安装。

### 方式二：从离线压缩包 / 本地目录安装
从 [GitHub Releases](https://github.com/q80480305/magpie-turn-guard/releases/latest) 下载离线包并解压，在包含 `magpie-turn-guard` 文件夹的目录执行以下命令。
```bash
# macOS / Linux 一键安装并热加载启用
./magpie-turn-guard/ctl.sh install

# 或使用 Magpie 原生命令（macOS / Windows / Linux 通用）
magpie plugin add ./magpie-turn-guard
```

## 自维护分支（Codey / Windows 版）

本仓库的 `codey` 分支是本地自维护版本（fork 自 `q80480305/magpie-turn-guard`），不再等待上游合并；上游有更新时再 `git fetch upstream` 按需借鉴。

- 安装 spec：`github:LDmoxeii/magpie-turn-guard#codey`（`magpie plugin update` 会跟这个分支）。
### 预算与交付是两条独立的判定

| 阶段（先到者生效） | 默认行为 |
| --- | --- |
| 正常 | 按原任务推进，完成后交付。 |
| 160K / 70 | 提前整理，安排必要验证，不要求交接。 |
| 185K / 75 | 不开新工作，保留交接余量。可完成当前有限校验并直接交付；仍有实质工作且余量不足才写真实交接。 |
| 220K / 92 | 禁止普通工具，限交接文件补丁与必要收尾。平台明确要求切换时更早停止。 |

- `pirten-budget-hook.mjs` 用最近的真实输入 Token（`token_usage_record` / `token_count`）判断预算；轮次预警取有效用量事件与已提交助手组的较大值，**仅作上限预警**。保留 `PIRTEN_BUDGET_{WARN,FORCE,REPEAT}_{TOKENS,TURNS}` 六个覆盖项。状态默认在 `%LOCALAPPDATA%/Pirten/codex-auto-budget`，可用 `PIRTEN_BUDGET_STATE_DIR` 指定。旧项目自定义规则不会被强制替换。
- Magpie 包的 `magpie.hooks` 单独加载 `pirten-history.hooks.js`，只观察本机来源（`local` / `magpie-key`）、有 UUID 的 Pirten 主会话 Responses 请求。按已提交的 `input` 统计连续助手/工具组；一组多个工具只计一轮，本轮尚未提交的最终答复不算。`role=user` 按条记录，不自动生成互动。不会因模型重试重复累加，既不使用工具数、`token_count`，也不以请求数减一判定最低轮次。
- 在 Magpie 配置目录 `turn-guard-input/<会话 UUID>.json` 原子覆盖计数、模型和观测时间，不保存请求或回复内容。须完整安装插件包并共享同一配置目录，单独替换 Python 或中间件不足以产生该证据。仅有增量输入、压缩、未配对工具、会话或模型不匹配、缺快照均不能据此放行。该接口不提供上游响应头；不将本地计数当成 Pirten 审核结果。
- 最低 **15 轮**只约束 GM 派发和接续的 Worker 正常完成。`Stop` 在不足或未知时用 `continue:false` 暂停，不用 `decision:block` 请求模型补轮；后台即使未收到 Hook 也独立校验。真实交接、暂停、异常和强制收尾优先。普通桌面和非 GM 用户保留原交接方式。

### GM 首次派发独立 Pirten Worker

在插件目录调用 `python -I pirten-auto.py --dispatch`，标准输入为一个 UTF-8 JSON 对象，写完关闭 stdin。GM 可以是非 Pirten 会话。该命令只发一次真实任务，启动前不要求有 `HANDOFF.md`，不生成交接、不补用户互动、不改项目规则。预算和计数由插件 Hook 处理。使用和 Magpie 监听器相同的 `CODEX_HOME`、网关日志目录、可用的 `magpie` 供应商及已信任项目；需要 Python 3.9+、Node、支持本分支参数的 Codex CLI 和已有的 `usage.jsonl`。

```python
import json, subprocess, sys

request = {
    'request_id': 'example-a-001',
    'project': 'D:/work/worker-a',
    'model': 'pirten/gpt-6.3-astra',
    'effort': 'high',
    'prompt': '按项目规则完成模块 A，完成后报告结果。',
}
result = subprocess.run([sys.executable, '-I', 'pirten-auto.py', '--dispatch'],
                        input=json.dumps(request), encoding='utf-8', capture_output=True)
receipt = json.loads(result.stdout)
print(result.returncode, receipt)
```

- 必填 `project`（已有 Git 根的绝对路径）、`model`、`prompt`。`model` 只接受 `pirten/<模型>` 或 `route-<线路>/pirten/<模型>`；与交接相同，后者去掉 Codey 路由前缀，实际使用本机 `magpie` → `pirten/<模型>`，不锁定 Codey 路由实例。`effort` 省略时使用 CLI 默认值，后续继承交接轮强度。
- 额外根只来自可选的 `extra_dirs` 绝对路径数组。交接默认在 `project/HANDOFF.md`；双仓可加 `"extra_dirs":["D:/work/impl-a"],"handoff_dir":"D:/work/impl-a"`，`handoff_dir` 必须是某个显式根，并在项目规则或任务中明确该位置。不同 Worker 使用独立主目录与交接文件。不要把 GM 或同级项目填入根列表。
- 推荐传稳定的 `request_id`（1–96 位 ASCII 字母、数字、`_` 或 `-`）。同项目执行中拒绝并发派发；当前回执及最近 128 场内相同 ID 拒绝重发，待交接也不能另起首场。不是永久请求历史。**不确定是否启动时先查状态，不要换 ID 重试。**

| 返回 | 含义 |
| --- | --- |
| `0`，`status=started`、`thread_id` | 收到 CLI 的 `thread.started`，返回真实会话 ID、实际模型和目录等。仅确认启动，不代表首个请求成功或任务完成。后台进程继续检查网关和 CLI 直到本场结束。 |
| `2`，`status=error`、`reason`、`message` | 参数错误、忙碌、重复、待交接或后台通信异常，如 `invalid_request`、`busy`、`duplicate`、`handoff_pending`、`supervisor_exit`。通信异常时核对现场。 |
| `3`，`status=failed`、`reason`、`message` | 已暂停或本场失败，例如 `paused`、`codex_missing`、`node_missing`、`hook_missing`、`missing_thread_id`、`start_timeout`、`turn_failed`。按下节检查暂停状态。 |

### GM / Orca 状态协议

```sh
python -I pirten-auto.py --worker-status D:/work/worker-a --request-id example-a-001
python -I pirten-auto.py --worker-history D:/work/worker-a --request-id example-a-001
```

`--worker-status` 读取该任务最近一场（省略 ID 则为项目最近一场）；`--worker-history` 返回 `status=history`、`workers` 和 `claims`，按时间排列，各保留最近 128 条，再按请求 ID 过滤。两者均只读，不消费交接、不启动监听。历史记录表示当时状态；当前状态查询会复核已结束会话的文件版本，人工接管后需另行核对，不能把旧回执视作复审结论。

| 状态 / 退出码 | GM 的下一步 |
| --- | --- |
| `unknown` / 2 | 本地无该记录。核对环境和执行现场后，只有未派发的任务才可首派。 |
| `starting`、`started` / 0 | 等待，不代表存活或成功。 |
| `handoff` / 0 | 非正常交付。`handoff_pending=true` 等待监听器领取；请勿再次首派。 |
| `finished` / 0 | 新版须同时有 `normal_completion_allowed=true` 且无待接续，再由 GM 独立验收。旧版回执无此判定，不追溯认证。 |
| `blocked` / 4 | `minimum_turns_not_met`、`turn_count_unavailable`、`worker_paused`、`source_changed` 等。成果保留，核对原会话和真实剩余工作，不自动重派或补轮；这不是解除熔断的理由。 |
| `failed` / 3、`interrupted` 或 `error` / 2 | 核对错误和熔断，不能当作正常结束。 |

结束判定中 `assistant_turns`、`user_messages`、`tool_calls` 来自 `turn_count_source=magpie_responses_input`；`request_attempts`、`successful_requests`、`input_tokens` 来自相应会话及模型的 Magpie 流式日志（`request_count_source=magpie_usage`，输入为最近成功行的 `in`）。缺少观察时为 `null` 或不提供，不能当成 0。状态、归属标记、领取历史及项目锁位于 `$CODEX_HOME/magpie-turn-guard`。领取前检查来源未变化、同轮成功结束、工具返回完整、交接摘要未变；重启后 `starting`、`uncertain`、失败等已领取记录都不自动再派。

**Orca 接入方式：** 让本机 Coordinator 通过上面的插件 CLI 管理一个外部任务，把稳定的任务 ID 映射为 `request_id`（例如 `orca-run42-task7`），在所有接续中沿用。将 Worker checkout、其他明确授权的目录、任务书位置及验收边界填入首次请求。不要同时对该任务调用 Orca `worker-start` 或 `dispatch --inject`，也不要让 GM 读日志自行计数。Orca 所在终端与 Magpie 监听器需指向同一 Worker `CODEX_HOME`、Magpie 配置和可用的 Codex CLI，不能把 Orca 默认工作区自动加入 `extra_dirs`。这是 CLI 协作，不会将外部 exec 注册为 Orca 原生 Agent、发送 `worker_done` 或自动唤醒 GM；需由 GM 主动查询。参考 [Orca 编排协议](https://orca.dev/docs/cli/orchestration) 和 [Magpie 请求 Hook](https://github.com/yetone/magpie/blob/main/docs/subsystems/gateway-request-hooks.md)。

**监听要另开。** 需要自动接续时，在派发前给 `project` 单独开启 Magpie 交接监听并确认已运行，不用再监听 `extra_dirs`。派发不启动监听；没有监听也可单独跑首场。真实交接仍核对来源会话 ID、来源类型、模型、工作目录、同轮完成事件、文件时间、五节内容、交接措辞和领取摘要。普通完成不接续。GM 链始终使用后台 CLI，即使面板选择桌面草稿模式；关闭监听不终止独立首场。不要让 GM 再为同一交接派发。

**权限边界。** GM 首场及每次接续使用 `--sandbox workspace-write`，子进程 cwd 和 `--cd` 均为 `project`，清空配置中的 `sandbox_workspace_write.writable_roots` 后只传显式 `--add-dir`，不继承历史 rollout、GM 或同级 Worker 的根。Codex 仍可允许临时目录写入、限制 `.git` 等元数据写入。**这不是读取隔离**：主目录、其他仓库等非工作区文件仍可能可读；Hook、MCP 和外部服务也有各自权限。与普通续跑一样，后台 CLI 使用 `--dangerously-bypass-hook-trust`，本次调用的其他已启用 Hook 也受影响。仅用于已审查的可信项目和配置；需要读取隔离须另用 OS 账号或容器等边界。

### 首派在产生任何输出前遇到临时网络故障

普通 `--dispatch` 即使解除暂停也不会重发同一 `request_id`。只在人工核对过这次网关故障、原会话、工作区和进程状态后，使用下面的专用入口。它不是自动重试，不会自行解除熔断。

```sh
# 只读，无需解除暂停；三个参数取自同一条 --worker-status 回执
python -I pirten-auto.py --check-retry D:/work/worker-a example-a-001 11111111-1111-4111-8111-111111111111
# 确认故障、关闭监听、按下文 --risk-reset 解除对应暂停，再重新开启并确认项目监听后，只执行一次：
python -I pirten-auto.py --retry-failed D:/work/worker-a example-a-001 11111111-1111-4111-8111-111111111111
```

`eligible`（0）只表示本地证据符合恢复条件，`paused` 表示是否仍暂停，不能证明上游已恢复。要求最近一次失败回执、项目、请求 ID、插件管理的会话、对应网关暂停和原始记录一致。只接受下文列出的零用量临时故障（包括旧版单次 `502 Post …: EOF`，末尾可跟一次无上游响应的 `499 agent_canceled`）且原首场未产生模型输出、工具操作或完成事件。证据缺失、出现进展或指定旧会话时拒绝（`retry_refused`，2）；仍暂停时实际恢复返回 `paused`（3）。

执行时在项目执行锁内重查证据，从原会话读取唯一的真实开场任务，沿用请求 ID、工作区、交接位置、模型和推理配置启动**新会话**。不读取环境注入消息作为任务，不接受替换任务或追加目录，不改旧会话；新回执以 `retry_of` 关联失败会话。启动成功同样只返回 `started` 与新 `thread_id`，后续查 `--worker-status`。再次失败仍熔断，不循环补发。若已有工作进展，请人工核对实际产出，不能靠此入口重放。

### 手动桌面首场的项目预算 Hook

仅开启监听不会给手动首场注入 Hook。在插件的稳定安装目录按项目显式配置一次（不必启用交接监听）：

```sh
python -I pirten-auto.py --desktop-budget install D:/work/worker-a
python -I pirten-auto.py --desktop-budget check D:/work/worker-a
# 要撤销时，在同一插件目录执行：
python -I pirten-auto.py --desktop-budget remove D:/work/worker-a
```

`install` 幂等合并本插件的 `PreToolUse`、`Stop`、`PreCompact` 至该项目 `.codex/hooks.json`，保留其他 Hook；`remove` 只移除本插件同路径配置。不会写全局配置或自动授信。`check` 只检查三项配置是否齐全，不代表客户端实际执行。确保桌面客户端可以运行 `node`，项目已信任、Hooks 已启用，在同一配置环境的 `/hooks` 中逐项审阅并信任后新开桌面会话。不会追溯给已运行会话补装。可在首次有用量的工具调用后核对上文状态目录中的 `<session_id>.json`。

项目 Hook 仅对可识别的交互式 Pirten 会话生效（包括 Codey `route-…/pirten/…`）；跳过非 Pirten GM、子代理和仍由启动器注入的 `exec`。桌面接管历史 `exec` 时，根据同线程后续 `task_started` 和当前 `turn_id` 恢复保护，原始 `source=exec` 不再永久排除此会话。与自动首场共用阈值及处理逻辑，不靠 `AGENTS.md` 自估。检测依赖客户端 Hook 事件和 transcript 的真实用量，不能保证在跨阈值的那次请求中途停止；没有可读用量时不会触发。桌面 Hook 不改原会话权限，也不负责启动 Worker。

### 网关级熔断与人工恢复

首次派发的后台进程和自动交接监听器分别只增量读取启动后的 Magpie `usage.jsonl`、桌面 `app.log` 中的固定风险标记及自己启动的 CLI 事件。默认读取 `~/.config/magpie/usage.jsonl`（支持 `XDG_CONFIG_HOME` 和插件的 `MAGPIE_CONFIG_DIR`）；Windows 桌面日志为 `%LOCALAPPDATA%\magpie\logs\app.log`。应用日志是补充信号，不依赖「压缩日志」开关。首次经 Magpie 自动续跑前须已有可读的用量日志；直接使用 `pirten` 供应商、不经 Magpie 的请求只靠 CLI 事件，无法得到网关保护。

- 本地授权预检拒绝、明确的 Pirten 内容安全/账号拒绝、认证失败或额度耗尽会暂停共享同一 `CODEX_HOME` 的所有项目。无法区分同一环境中不同 Pirten 账号。没有改写供应商响应，也不会关闭脱敏、预检或普通手动请求。
- 首派和接续遇到临时网络故障时，仅让**同一个正在运行的 CLI** 按自身退避策略重试 HTTP 请求。插件不发请求、不启动替代会话、不重做已执行的工具。只适用于同一受管会话与模型的 Pirten `/v1/responses` 流式请求，且输入、输出及缓存均无用量、无拒绝或异常结束标记：网关 502 且未收到上游状态的 POST EOF、连接超时或重置等已识别传输错误，或上游也返回对应 502/503/504 的普通服务错误。
- 首次临时失败后最多容许 **3 次原生重试**；连续第 4 条失败、首条失败起 240 秒仍无恢复或 CLI 已失败退出即暂停。次数按网关日志观察，实际重试可能更少，不能撤回已发出的请求。只有同一会话和模型的 `200`、`stop=completed` 且有输出的流式响应才清零；`turn.completed` 后若仍待确认，最多再等 2 秒收齐网关记录，否则仍暂停。
- 其他匹配本会话的失败（包括 429、取消、已有用量、已撞限或无法确认的错误）、CLI 启动失败、`turn.failed`、缺失 `turn.completed` 仍暂停。正常预算提醒和正常交接不是失败。监听器只结束自己启动的后台 CLI，不结束桌面或其他手动会话。
- 暂停原因见 `magpie log`；`$CODEX_HOME/magpie-turn-guard/pirten-paused.json`（默认 `~/.codex` 下）只保存首个原因类别、时间和可核对的会话 ID（如有）。插件或宿主重启、修改选项、切换项目均不会解除。网关日志是异步信号，不能撤回已经发出的请求，也不能读取平台事后质量审核。

在插件目录使用与监听器相同的 `CODEX_HOME`，先查看状态，核对原会话与未提交改动。**先关交接监听，确认问题已处理后再手动解除**：

```sh
python -I pirten-auto.py --risk-status
python -I pirten-auto.py --risk-reset
```

也可用 `./ctl.sh pirten-auto --risk-status` 和 `./ctl.sh pirten-auto --risk-reset`。解除只归档暂停记录，不启动会话、不清理项目领取记录。重新勾选交接监听，等下一份新交接。不要删除锁文件或重发已领取任务。

## 如何更新

- **从 GitHub 默认分支安装**时，Magpie 检测到新提交后会在「插件 › 已安装」显示更新。可在该页更新，或用 `magpie plugin update` 更新所有可更新的插件。此插件默认手动更新，按需在插件页面开启自动更新。
- **从旧仓库名迁移**：仓库已从 `q80480305/xingchi-turn-guard` 更名为 `q80480305/magpie-turn-guard`。GitHub 会自动重定向旧地址；如需彻底切换为新标识，可在 Magpie 移除旧条目后执行 `magpie plugin add github:q80480305/magpie-turn-guard`。
- **从 ZIP 或本地目录安装**时，请下载新包并替换原目录中的插件文件。固定到特定提交的安装也不会跟随默认分支更新。
- **自动审查与短后台请求**：插件只能改写送往供应商的单次请求，不能把 Codex 自动审查/回顾或其他后台请求合并为用户会话，也不能让服务端把它们重新分类。群里有人提到自动回顾出现「用户 2 轮、助手 0 轮」记录，但我们未看到管理员对这一具体来源的答复，不能断定一定由自动回顾造成。若 Magpie/Codex 将这类独立请求路由至 Pirten，它们仍可能成为独立短会话；请检查相应的审查/子代理模型路由，必要时改走其他供应商。不要让插件伪造轮次或静默丢弃请求。
- **桌面端界面刷新说明**：Magpie 后端会立即热加载修改后的中间件代码，但桌面端对已打开过的插件页会保留 `<iframe>` 缓存（离开页面 10 分钟后才会自动卸载）。本地更新文件后若左侧「百轮守护」页仍显示旧界面，在 **扩展 › 插件** 把「百轮守护」先关再开（约 2 秒，不断网关），即可立刻看到标题旁的新版本号（如 `v1.5.0-codey.1`）与最新界面。

详见 [Magpie 插件更新说明](https://usemagpie.ai/docs/zh/plugins)。

## 快速管理（图形界面 & 命令行双支持）

### 1. Magpie 图形界面操作
- **可视化配置面板**：打开 Magpie 主窗口 → 左侧边栏点击 **「百轮守护」**，可直接切换启用/暂停、压缩或交接模式、触发轮数阈值及生效供应商。
- **一键启用 / 关闭 / 卸载**：打开 Magpie → **扩展 › 插件**（或 **设置 › 插件 › 已安装**）→ 在 `magpie-turn-guard`（旧版安装显示为原路径/仓库名）行直接拨动开关启停，或点击移除卸载。

### 2. 命令行一键操作
```bash
# 安装并启用
./ctl.sh install

# 查看状态与微秒级耗时统计
./ctl.sh status

# 临时关闭 / 重新启用
./ctl.sh disable
./ctl.sh enable

# 切换为「轻量新会话交接」模式（85 轮触发，保留最近 12 轮）
./ctl.sh mode handoff 85 12

# 切换回「锚点摘要压缩」模式（85 轮触发，保留最近 30 轮）
./ctl.sh mode checkpoint 85 30

# 清理旧版残留的会话轮换请求头（仅从旧版升级时按需执行一次）
./ctl.sh clear-headers

# 安装或检查 Pirten 官方 78~80 轮 HANDOFF.md 自动交接规则（合规避开 100 次上限）
./ctl.sh pirten-handoff --fix-config
./ctl.sh pirten-handoff --check

# 生成干净的可分享离线分发包（自动排除 .DS_Store / .git 等无关文件）
./ctl.sh pack

# 干净卸载（清除 Magpie 内全部注册项、选项与备份引用，不留任何残留）
./ctl.sh uninstall

# 彻底卸载并连同本插件文件夹自身一并删除
./ctl.sh uninstall --purge
```

## 开源协议

MIT License，不含任何私有密钥、账号凭据或本地绝对路径，可直接公开上传至 GitHub 或打包分享。
