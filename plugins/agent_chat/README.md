# `agent_chat` 插件

AKM `/v1/agent` 的 Web 聊天界面（AetherAI 对话窗口）。构建产物已打进本插件
`dist/` 目录，**启用即用，无需配置绝对路径**。

## 使用

1. 在管理台「插件」页启用 `agent_chat`（或在 `~/.akm/config.json` 的
   `plugin_configs.agent_chat` 中配置）。
2. 访问 `<访问路径>`（默认 `http://127.0.0.1:8800/chat`）开始对话。

界面直接请求同源 `/v1/agent` 与 `/v1/models?capability=chat`，上传的图片等资源走
`/agent-uploads/...` 相对路径，不依赖前端代理。

> `capability=chat` 让模型下拉只显示可对话模型，过滤掉图像生成 / embedding / 重排
> （例如 `gpt-image-2`、`text-embedding-3-small`、`bge-m3`）。后端不传该参数时返回全量，
> 所以插件配置页（如 `markdown_kb` 选向量模型）不受影响。修改该参数后需按
> `VITE_BASE='./' VITE_AKM_API_URL='' npm run build` 重建产物，并同步
> `ccs/plugins/agent_chat/dist` 与 `~/.akm/plugins/agent_chat/dist` 两处。

## 配置

| 键 | 类型 | 默认值 | 说明 |
|----|------|--------|------|
| `route_prefix` | string | `/chat` | 聊天界面挂载路径。不能使用 `/`、`/api`、`/v1`、`/admin`、`/health`、`/debug`。修改后需重启服务 |
| `spa_fallback` | boolean | `true` | 将不存在的无扩展名路径回退到 `index.html`。聊天界面为单页应用，建议保持开启 |

## 提示词分层

系统提示由三层拼成，前层不可被后层删除：

1. **服务端默认纪律**（`akm/agent_runtime/router.py` 的 `_DEFAULT_AGENT_INSTRUCTIONS`，硬编码，约 740 字）：身份句 + `## 诚实与准确（最高优先级）`（只陈述真正做过的事、先做后说、失败如实报告、不确定就问或查）+ `## 工具使用纪律`（读文件用 `akm_read_file`、`akm_edit_file` 唯一匹配、`akm_write_file` 只用于新建/重写、shell/git 以真实输出为准）+ `## 收尾`（说清改了什么/验证了什么/没验证什么、简洁、KaTeX）。不可通过 `config.json` 覆盖（旧 `agent_default_instructions` 键已移除）。
2. **助手角色层**：`session.instructions`，即「助手」页里那个提示词。它描述「以什么身份、语气、专业方向回答」，**叠加**在默认纪律之后，不替换。
3. **前端约定层**（`AGENT_INSTRUCTIONS`，随产物构建）：图片必须用 `![图片](url)` 内嵌、历史会话用 `ui_list_sessions` + `ui_load_session` 分页检索。

历史问题与修复：第 3 层原先用 `??` 与第 2 层二选一，选助手就整个顶掉基础约定；同时服务端默认指令一直在被前端传值整体覆盖，「不许谎报已完成」这类纪律在真实对话里没生效过。现在改成默认纪律由服务端无条件注入、角色层在前端追加。

## 中断与上下文

「停止」和「立即发送」都会 abort 当前流式请求，但已输出的内容不会丢：

- **服务端无状态**：`/v1/agent` 不保存会话，`messages` 全部由客户端传入。断连后服务端只下发 `cancelled` 事件（不带内容），已生成的正文靠 `model_delta` 实时推给前端，服务端不留副本。
- **正文只写 `segments`**：流式增量累积在 `message.segments`，`message.content` 要等 `final` 事件才回填。所以组装历史必须用 `messageText()`（从 segments 汇总 text 段），直接用 `content` 会让被中断的轮次变成空串、整条被过滤掉——这是「立即发送后模型说自己看不到之前对话」的根因，已在 `helpers.ts` 的 `toAgentMessages` 修掉。
- **工具结构也回填**：`segmentsToAgentMessages()` 把工具段还原成「`assistant(tool_calls)` + 配对 `tool` 消息」，排在正文之前（正文是工具跑完后的结论）。上游要求每个 `tool_calls[i].id` 都有对应 `tool` 消息，缺一个就 400，所以没有 `toolCallId` 的段（旧数据）直接跳过——宁可少发也不发必然被拒的残缺对。为此服务端 `tool_call` 事件下发 `tool_call_id`（需后端为含该字段的版本；旧后端不发时前端走「无 id 不生成 `tool_calls`」的保守分支，不报错但工具记录仍不可见）。状态为 `running` 的工具以「工具执行被用户中断，未返回结果。」占位，是刻意的诚实说明而非真实结果。
- **「继续」是真接续**：`continueMessage` 把已输出的半截正文作为 assistant 消息放进 `requestHistory`，并通过 `continueHint` 追加指令「从结尾处接着往下写、不要重复、不要重做已完成的工具调用」。此前它从原 user 消息处切断、`resumeSegments` 只做前端展示基线，实际是让模型重新作答再把新内容拼在旧段后面。
- **带服务端快照续跑的两条路径**：`akm_ask_user` 答完继续、`turn_pause` 中途引导，二者靠 `baseMessages` 传服务端完整工作消息，比上面基于前端段重建更精确。
- **「已停止 / 继续」只在用户点「停止」时出现**：`stopReply` 置 `userStopRef` 再 abort，catch 分支据此决定要不要打 `stopped`；「立即发送」与 `turn_pause` 中途引导同样会 abort 当前轮，但那是程序自己换轮，走 `settleInterruptedMessage` 就地收尾（清流式状态、补开始/结束时间、把仍在 running 的工具段标为失败），不给续写入口。此前 catch 无条件置 `stopped: true`，这两种换轮后界面都会挂一个假的「继续」。

## Skill 按需加载

界面本身不需要为 skill 做任何事——它是服务端能力，启用 `agent_chat` 后自动生效。

- **索引常驻**：服务端把 `agent_skills_dir`（默认 `~/.agents/skills`）下每个 skill 的
  「名字 + 一句话描述」并进 system 提示，约 1.5k token；**正文不常驻**——本机 17 个
  skill 全文约 55k token，是全部内置工具声明的十倍。
- **按需取正文**：模型判断任务匹配后调 `akm_load_skill`，正文以工具结果形式进入
 上下文。正文很长时用 `section` 参数只取一节（如 `section="audit"`），标题匹配不到
 时会按文件名到 `references/`、`scripts/` 等附属目录里找。不传 `name`（或传空串）
 返回全部 skill 的清单，与 `akm_load_mcp` 不传 `server` 同构：三个入口统一成
  「不传参 = 列清单，传参 = 取详情」；它只用于长对话里忘了索引内容时自查。
- **脚本可运行**：skill 里带的 Python / Bash / 二进制脚本通过 `akm_run_shell` 执行
  （传绝对路径）。该命令工具默认被折叠，模型会先用 `akm_list_tools` 取 schema、
  再 `akm_call_tool` 执行。skill 目录对 shell 只读：能读、能执行，不能写回。
- **时间线显示**：`akm_load_skill` 与普通工具一样出现在过程时间线里，显示为「加载 Skill」。

关闭方式：把 `agent_config.agent_skills_dir` 设为空串（区分「未配置」与「留空」，
后者才真正关闭）。

## MCP 代理（`akm_load_mcp`）

**始终注册**，模型可直接调用（`agent_mcp_enabled` 与 `agent_mcp_allowed_servers` 两个开关已移除，服务器清单仍在启动时读配置，改完需重启 AKM）。

- **一个工具三种用法**：不传参数列出全部 MCP 服务器；只传 `server` 列出该服务器的
  工具（名字/描述/参数结构）；传 `server` + `tool` + `arguments` 执行内层工具。
- **配置来源**：`agent_mcp_config_path`（默认 `~/.pi/agent/mcp.json`，`mcpServers`
  格式，与 PI 等客户端共用）。本机当前有 8 个服务器，7 个 stdio + 1 个 HTTP。
- **会话复用**：stdio 服务器首次调用拉起子进程并完成握手，之后复用；进程死亡或
  握手失败自动重建。会话按「event loop + 服务器名」缓存，跨 loop 不复用（stdio
  会话绑在创建它的 loop 上）。`tools/list` 结果按 5 分钟缓存；按名字调而缓存里没有
  时会强制刷新一次，避免服务器在 TTL 内新增工具被误报「没有工具 X」。

## 工具折叠现状

文件与工作区工具（read/write/edit/list/glob/grep/shell/git 等 13 个）**不再常驻**，
需要时由模型走 `akm_list_tools` + `akm_call_tool` 两轮换取；联网搜索与图片类保持直连。
本机默认配置下 tools 声明从 13,196 字节降到 7,299 字节（约省 2k token/轮）。
代价是连续读写文件的任务每次多两轮，可用 `agent_tool_gateway_enabled=false` 回退。

其中 `akm_read_file` **不受工作区限制**（只读不改盘）：可以读工作区外的绝对路径与
`~` 开头的路径；敏感文件拦截已移除（`.env` / 私钥 / 凭据 / 证书 / `.git` 内部均可读写）。
写、删、移、复制、建目录、列表与搜索一律保持原限制。前端不需要区分这两种情况，
时间线的 `[路径#TAG]` 头解析对相对路径与绝对路径同样生效。
## 过程时间线

助手一轮里的思考与工具调用在前端聚合成一条**可折叠的过程时间线**（不是服务端能力，
无插件配置项）：

- 折叠态只占一行：`7 个步骤 已处理完 6.0s`；进行中显示 `正在处理 · 第 N 步`，有失败步时带红点计数。
- 展开态每步一行：图标 15px 按动作区分（思考=紫脑；读文件 / 写文件 / 搜索 / 联网 / 生图 / 终端 / 子 Agent 各有图标）；
  主标题是人话动作（`akm_read_file` → 「阅读文件」），中间是操作对象 + 结果摘要（等宽小字，单行溢出省略），
  右侧固定 40px 只放状态词（完成 / 进行中 / 失败），所以各行的箭头严格对齐。
- **展开策略**：思考步在生成过程中默认展开（能边想边看），思考结束（段上补齐 `endedAt`）自动折叠成一行摘要；
  工具步始终默认折叠（参数/结果 JSON 信息密度低）。用户手动点过某一步后固定为手动选择，不再被自动策略覆盖。
- 点击某一步仍可查看原始 `params` / `result`；展开状态与耗时随会话存在浏览器 IndexedDB。
- 耗时优先取服务端事件的 `ts` 字段（真实生成时刻），旧服务端没有该字段时回落本地计时。
- 组头在整轮耗时后可能再跟两个延迟：**首字**（发出 → 第一个正文/思考 delta，起点取服务端首个事件 `ts`）与**首步**（发出 → 第一个工具调用，起点取浏览器本地时钟——工具先动的轮次里服务端「首个事件」就是那条 `tool_call` 本身，用它当起点恒为 0）。**首步只在比首字更早时显示**，否则它不提供新信息、还会让人误以为两个数要相加；取舍在 `src/lib/step-labels.ts` 的 `summarizeLatency`（`npm run check:latency` 断言）。

文案映射与分组逻辑分别是 `src/lib/step-labels.ts`、`src/lib/process-groups.ts`，
改动后运行 `npm run check:timeline`（纯逻辑断言，不依赖界面）。

### 子进程卡片

`agent_subagent_enabled` 开启时主 Agent 可调 `akm_subagent_spawn` / `wait` / `kill` / `status`
委托子进程，`akm_subagent_list` 返回全部子任务概要。前端把每个**调用段**渲染成一张独立卡片
（点击在右侧滑出面板看该 task_id 的聚合信息），三条容易退化的约定：

- **标题按这一张卡片自己的工具名取**：开启 / 等待 / 终止 / 查询子进程。同一 `task_id` 下
  spawn / wait / kill 是三个段、三张卡，若标题取聚合记录的末次调用，spawn 卡片会写成
  「等待子进程」——这是修过的真实 bug，不是假设。
- **状态是「本次调用 + 任务最新状态」归并**：本次调用报错就显示「调用失败」，因为任务本身
  可能还在跑、只是这一次没拿到结果；否则按该 task_id 最近一次结果取 已完成 / 失败 / 已终止 / 运行中。
- **头部必须能收缩**：`task_id` 只加 `truncate` 不够——flex 项默认 `min-width: auto` 拒绝收缩，
  长 ID 会把状态徽章挤出卡片、标题压成竖排单字。容器与 ID 都要 `min-w-0`、徽章容器要
  `shrink-0`。子任务列表卡片、列表面板行、子进程面板头部是同一缺陷类，一并约束。

判定与 class 常量在 `src/lib/subagent-view.ts`，`npm run check:subagent` 断言标题映射、
状态优先级、三套布局约束与四条反例，并读组件源码确认它真的用了这些常量（防止纯函数测过、
组件里另写一份 class 串照样退化）。改动 `subagent-view.ts` 或 `subagent.tsx` 的卡片头部后请运行它。

## 结构化布局（AG-UI）

服务端配置了 `agent_layout_model` 后，助手回答会额外带一份受约束的布局 JSON（`akm.layout` 事件），
前端按 schema 声明的块类型渲染成卡片（指标 / 对比 / 时间线 / 图表 / 待办等）。要点：
- **只暴露 markdown 做不到的块**：schema 里是 `stats / cards / alert / comparison / timeline / flow / chart / progress / kanban / map / separator` **十一种**（10 种结构化块 + flow 流程图）；`text / heading / code / table / list` 五种**既不下发、也不在校验白名单里，前端也没有渲染分支**——这些形态交给正文 markdown。
- **开启即自动补提示词**：`agent_render_enabled` 为真时，服务端会把「什么内容该用卡片、一次 2~3 块、内容多分多次调用」这段指引拼进系统提示（`loop._render_guide()`）；不注入这段，模型基本不会主动调用渲染工具。
- **分次渲染**：单次上限 3 块，鼓励模型分多次调用，卡片随回答逐步出现；每张卡片带 300ms 淡入上移，`prefers-reduced-motion` 下不播。
- **flow 流程图**：模型给 `nodes`（2~12 个，带 `kind`：step/start/end/decision/async）与可选的 `edges`（`kind`：main/branch/async/return，省略时按节点顺序自动串主链），前端 `flow-diagram.tsx` 用自绘 SVG 分层布局渲染（正交折线 + 箭头 + 回边走外侧通道），保持原始像素尺寸、比卡片宽时横向滚动；服务端会丢弃指向不存在节点的边与自环。
- **flow 进场动效**：主链边先用 `stroke-dashoffset` 描一遍再淡入（分支/异步/回边不描边，保留虚线语义），节点按层依次出现（180ms 步长）；`prefers-reduced-motion: reduce` 下全部静止。

- 布局只是**增强层**：正文 markdown **始终完整渲染**，卡片作为补充**追加在正文下方**（渲染器第一帧锁定，故不提供「原文 / 卡片」切换 —— 切换等于中途换渲染器）；
- 事件在 `final` **之后**到达：正文先落地、界面立刻收尾，卡片随后补上；生成失败或超时则一直是 markdown；
- 历史消息不会回填布局（只对生成当时的那次回答生效，不占存储升级）；
- 卡片底部**没有**「查看 Layout JSON」入口（`AGUIRenderer` 的 `showDebug` 恒为 `false`），操作区也只保留复制：布局数据只负责展示，调试信息不暴露给使用者。
## 渲染工具模式（推荐）

服务端开启 `agent_render_enabled`（默认关闭）后，会把 `akm_render` 注册为主 Agent 的工具，
组件 schema 与工具描述来自 `akm/agent_runtime/render_schema.json`（唯一真源）。与后置布局模式的区别：

- **时机**：模型在**同一次生成**里直接给出 blocks，卡片在它发生的位置**原位替换**该工具调用；
  不再等回答结束再跑一次布局模型（后者卡片晚到 10~27 秒）。
- **时间线**：渲染工具不进过程时间线，用户只会看到卡片本身，不会看到「渲染界面」这一步。
- **兜底**：`ok=false` / 块校验失败 / 结构不对 → 该段整段不渲染，正文照常显示。
- **互斥**：开启工具模式后，`agent_layout_model` 的后置链路自动跳过，避免同一张卡片出两次。


## 界面布局

- **对话列宽可拖拽**：主内容区（消息区 + 输入框）共用同一宽度与同一套水平 padding。
  左右各一个竖向把手：热区 12px 宽、**只在消息区内**贯穿（不含输入框），视觉是 2px×40px 圆角胶囊（默认透明，
  鼠标进入热区或键盘聚焦才显现，同时拉到 56px 并加深、拖拽变主题色）；支持双击复位与方向键微调；拖任一侧对称伸缩（560–1400px），双击把手复位 896px；宽度存浏览器
  `localStorage`（键 `aether-ai-chat-column-width`）。**容器宽度不足 720px 时把手不渲染**
  （窄屏下列已被压到最小，拖拽没有收益），判定用 `ResizeObserver` 观测主内容区宽度。
- **回到底部**：不在底部时输入框上方浮出 32px 圆形按钮，点击平滑滚到底并恢复吸附。
- **加载反馈**：向上增量加载更早消息显示「正在加载更早的消息…」；首次打开从 IndexedDB
  恢复大量会话时显示底部对齐的骨架（14px 脉动块），不先闪「开始对话」空态。
- **界面减负**：消息不显示头像（助手/用户都不带，正文铺满整列，角色靠左右对齐区分）；
  助手正文不再套卡片外壳（无边框/无背景）；消息操作区默认只有「复制」，
  消息操作区只保留「复制」，hover 才显现（布局的 Layout JSON 调试入口已移除）。
- **过程时间线**：零卡片、无连接线，层级只靠 12px 缩进；图标 15px 弱色并按动作区分
  （读/写/搜/联网/生图/终端/子 Agent），思考步用大脑图标；中间段（操作对象 + 结果摘要）
  在单行内溢出省略（摘要先裁到 300 字符）；**有状态词的行**固定 40px 右对齐、
  **无状态词的行（思考步）直接铺满到箭头**，两种情况下箭头都严格对齐；耗时只出现在组头。
  **渲染类工具（`akm_render` / `render_ui`）不进时间线**：卡片本身已经在正文下方呈现，
  再列一行工具调用只会让人困惑（`HIDDEN_RENDER_TOOLS`，见 `src/lib/process-groups.ts`）。
  以上都是前端行为，**没有任何插件配置项**，也不需要重启服务（刷新页面即生效）。

## 客户端工具与本地会话历史

界面把会话历史存在**浏览器 IndexedDB**（`aether-ai-chat` / `chat-state` / `main`），
服务端读不到。为了让模型也能查询这些历史，界面通过 `/v1/agent` 的**客户端工具执行协议**
自己声明并执行两个工具：

| 工具 | 作用 |
|------|------|
| `ui_list_sessions` | 列出浏览器本地会话（会话名、标题、创建/更新时间、消息数、模型），不含正文 |
| `ui_load_session` | 三合一：传 `query` 搜索全部会话；传 `name` 读该会话**一页**消息；都不传则等同于列出会话元数据 |

**按需取用、不全量读取**：单个会话可能有上千条消息（用户侧不做硬上限），所以
`ui_load_session` 的返回一律有界——分页 `offset 0` 是**最新一页**（从最近往前翻），
单次最多 50 条、默认 20 条，`limit` 在实现层被夹紧，模型要多大都不会一次拉全量；
返回 `total` / `has_more` / `range` 供翻页（`offset` 翻过头会收敛到最早一页，不会给出
空页）。搜索只回命中片段与 `offset_from_latest`，命中总数单独计数、只回传 20 条
（`truncated` 提示还有更多），并**优先保留最近的命中**。系统提示词同时要求模型
「不要大量读取聊天记录或试图读完整个会话」：先列会话、再搜索定位、只读相关一两页。
分页/搜索的纯逻辑在 `src/lib/session-history.ts`，边界有 `npm run check:history` 覆盖
（esbuild + node，26 项断言）。

请求时它们通过顶层 `client_tools` 字段声明（源码见 `src/lib/client-tools.ts`）；模型调用时
服务端下发 `client_tool_call` 事件，界面在浏览器本地执行后按 `tool_call_id` 把结果**回填**进
服务端返回 `messages` 里的占位 tool 消息（`{"status": "awaiting_client"}`）再续跑——不追加新
`role: "tool"` 消息，否则占位 tool 后紧跟第二条 tool 会被 DeepSeek 等严格校验
「`tool` 必须紧跟 assistant `tool_calls`」的上游以 400 拒绝。

**对话历史只保存在浏览器 IndexedDB**：服务端不再落盘 Agent 历史，也不注册读取磁盘快照的
`akm_list_sessions` / `akm_load_session` 工具。两套工具并存曾导致模型选中服务端旧快照而不是
浏览器里的实时记录，因此直接删除了服务端工具与写盘逻辑。旧版遗留的
`~/.akm/agent_sessions/` 会在更新包缓存清理开启时随维护流程永久删除（不备份）；新版本不再创建该目录。

客户端工具协议的完整说明（声明方式、同名规则、授权、续跑约定）见
[`akm/agent_runtime/agent.md`](../../akm/agent_runtime/agent.md) 的「客户端工具执行」。

## 更新界面

聊天界面源码在独立的 [`chat`](https://github.com/nkHub/chat) 项目。更新步骤：

```bash
cd chat
VITE_BASE='./' VITE_AKM_API_URL='' npm run build
cp -R dist/* ../ccs/plugins/agent_chat/dist/
```

`VITE_BASE='./'` 使产物资源引用为相对路径（可挂载到子路径）；
`VITE_AKM_API_URL=''` 使界面请求同源 `/v1/agent`。
