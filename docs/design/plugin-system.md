# 插件系统设计

内置 `/api/markdown-kb/mcp` 的 `initialize` 响应中，`serverInfo.version` 动态读取当前已加载 `markdown_kb` 插件的 `meta.version`，不使用 AKM 宿主版本或固定版本。插件未加载时握手返回 JSON-RPC 错误；插件更新后新握手使用新实例的版本。

> 版本：WIP | 状态：设计中

## 目标

为 akm 提供可扩展的插件机制，支持第三方在不修改核心代码的情况下：
- 注册自定义 API 路由
- 提供独立的前端界面（集成到管理台菜单）
- 拦截请求/响应做自定义处理（日志、审计、过滤等）
- 访问项目数据库、配置、日志等上下文

## 一、插件分类

根据在代理转发链路中的职责不同，插件分为以下类别：

```
请求到达 → [请求处理] → [Key匹配] → [格式转换] → 上游转发 → [错误处理] → [响应处理] → 返回
             category=      category=   category=                category=    category=
             filter         matcher     converter               handler      post
```

| `category` | 名称 | 职责 | 核心 Hook | 示例 |
|------------|------|------|-----------|------|
| `filter` | 请求处理 | 请求到达时对数据做预处理（加密、参数注入、内容屏蔽） | `on_request` | 请求体加密、敏感词过滤、单向脱敏 |
| `matcher` | 模型匹配 | 根据请求模型名选择/映射到实际的 key 或模型 | `on_key_selected` | 模型别名映射、权重路由 |
| `converter` | 格式转换 | 请求/响应在不同协议格式间转换 | `convert_request` / `convert_sse_stream` | Responses→Chat、JSON→YAML |
| `handler` | 错误处理 | 上游返回错误时的重试、切换、降级策略 | `on_upstream_error` | 5xx 重试、429 切换 key |
| `post` | 响应处理 | 响应返回后的日志、统计、缓存 | `on_response` | 审计增强、耗时统计 |
| `app` | 应用插件 | 有独立前端界面，注册 API 路由 | `self.router` + `views/` | 管理台、数据面板 |

一个插件可以注册多个 hook，跨多个 category。`category` 字段仅用于管理界面分类展示。

项目本地的 `frontend_static_server` 是不带管理台菜单的 `app` 插件。它在启用时从 `build_dir` 配置读取 Vue、React 等前端构建目录，并按 `route_prefix`（默认 `/web`）直接挂载静态站点。可选的 `static_dir` 可指定独立静态资源目录，目录内容挂载到 `<route_prefix>/static`，并优先于站点的 SPA 路由处理。为支持 Vue Router / React Router 的 History 模式，开启 `spa_fallback` 后仅当不存在的请求路径没有扩展名时回退到 `index.html`；缺失的 JS、CSS、图片等带扩展名资源仍返回 404。成功挂载且插件启用时，插件管理卡片展示一个在新标签页访问当前挂载路径的箭头；配置保存但服务尚未重启时，箭头继续指向旧的已挂载路径。该箭头为通用逻辑：任何启用的插件只要实例上设置了 `site_path`（`self.site_path = route_prefix`）就会显示跳转箭头（`agent_chat` 同样适用），不再按插件名写死。挂载路径不能是根路径，也不能占用 `/api`、`/v1`、`/admin`、`/health`、`/debug` 及其子路径。路由由 FastAPI 在启用时注册，因此修改构建目录、独立静态资源目录或挂载路径必须重启服务后生效。

`agent_chat` 是同一模式的**内置产物型** `app` 插件：它把构建好的 `/v1/agent` Web 聊天界面（AetherAI 对话窗口）产物直接打进插件目录 `dist/`，`on_load` 用 `self._static_dir.parent / "dist"` 定位产物并挂载到 `route_prefix`（默认 `/chat`），启用即用、无需配置绝对路径，属于不带菜单、默认关闭的免配置前端站点。其产物以 `base: './'` 相对路径构建，并以空 `VITE_AKM_API_URL` 走同源 `/v1/agent`，因此可在任意子路径下运行且不依赖代理前缀。该界面同时是 `/v1/agent` **客户端工具执行协议**的第一个接入方：它把会话历史留在浏览器 IndexedDB，用顶层 `client_tools` 声明 `ui_list_sessions` / `ui_load_session` 两个客户端工具并本地执行（服务端只下发 `client_tool_call` 事件）。服务端原先读磁盘快照的 `akm_list_sessions` / `akm_load_session` 与 Agent 自动落盘链路均已整体删除——两套会话工具并存时模型会挑名字更眼熟的旧工具、读到过时数据，让错误选项不存在才是修复。旧版遗留的 `~/.akm/agent_sessions/` 会在更新包缓存清理开启时随本地维护流程永久删除；新版本不再创建该目录。协议细节见 [`akm/agent_runtime/agent.md`](../../akm/agent_runtime/agent.md) 的「客户端工具执行」，插件侧的配置/重建步骤见 `plugins/agent_chat/README.md`。

`agent_chat` 对 `inner_name` 的消费约定（v0.1.57 起）：`/v1/agent` 的「工具按需加载」把长尾工具折叠到 `akm_list_tools` / `akm_call_tool` 后，`tool_call` / `tool_result` 事件会额外带 `inner_name`（内层真实执行的工具名；普通工具与旧服务端不带该字段）。前端过程时间线必须**优先用 `inner_name`** 生成动作标签与状态文案，否则用户看到的是 `call_tool` 这种网关名字而不是「检索知识库」「读取文件」；`src/lib/step-labels.ts` 另外收录 `akm_list_tools` / `akm_call_tool` 两条兜底（`akm_call_tool` 在没有内层名时才会显示）。缺 `inner_name` 时回落到事件的 `name`，因此对旧后端保持兼容。chat 主流程**不传 `tools`**（只传 `client_tools` 与 `tool_options`），走的是会被折叠的自动注入路径；定时任务页 `automation.tsx` 显式传 `tools` 白名单，按设计不折叠、不受影响。

`agent-tools` 是与 `agent_chat` 同构的**内置产物型** `app` 插件：把同级 `tools` 项目的构建产物打进插件目录 `dist/`，`on_load` 挂载到 `route_prefix`（默认 `/tools`），启用即用。它是纯前端离线工具箱（JSON/YAML 格式化、时间戳转换、哈希、二维码、颜色、正则、IP 查询、HTTP 请求调试等），除 IP 查询工具调用 ipapi.co / ipify / ipwho.is 等公共 API 外不依赖任何后端接口。产物同样以 `base: './'`（即 `VITE_BASE_PATH='./'`）相对路径构建，可在任意子路径下运行。

**两个产物型插件的重建与同步口径**（手工更新时按此走）：① 前端源码**不在本仓库**，分别在仓库同级的 `../chat` 与 `../tools`；② 两个插件的 `dist/` 都被 `.gitignore` 忽略（本仓库 `plugins/*/dist` 不存在时只能用已安装副本），因此「重打包插件」必须先拿到源码仓库、`npm ci` 后再构建；③ 构建命令——`agent_chat` 为 `VITE_BASE='./' VITE_AKM_API_URL='' npm run build`（缺任一个就会资源 404 或请求打到 `/akm-api`），`agent-tools` 为 `VITE_BASE='./' npm run build`（`basename` 仍取 `.env.production` 的 `VITE_BASE_PATH=/tools/`）；④ 产物需同步**两处**：仓库 `plugins/{name}/dist` 与运行时实际加载的 `~/.akm/plugins/{name}/dist`，用 `diff -rq` 校验；⑤ 只换 `dist` 内容时刷新页面即生效；但覆盖了 `plugin.json`（版本、description、settings）后，`/api/plugins` 返回的仍是进程内缓存的旧 `PluginMeta`，需要重启 AKM 或走 `POST /api/plugins/{name}/reload` 热重载；⑥ 重建后跑 `pytest tests/test_agent_chat_plugin.py tests/test_agent_tools.py`（会把真实 `dist` 复制到临时目录，断言 `index.html` 用 `./assets/...` 相对引用、产物内 `akm-api` 命中为 0）。

`dafeiyu`（大肥鱼桌宠）是项目本地 `app` 插件里**唯一带原生窗口子进程**的特例，它演示了两种此前没有的能力边界：

- **状态型 app 插件**：`category: app` 但主要职责是采集 hook 状态（`on_request` / `on_response` / `on_upstream_error`），前端只做只读展示。它把 AKM 的请求生命周期压成 `idle / thinking / working / waiting / success / error` 六个状态，通过 `GET /state` 暴露给外部消费者。`on_upstream_error` 只写展示状态、**不返回动作字符串**，因此不会与 `error_handler`、`fallback_router` 的策略决策打架。
- **插件自带静态目录挂载**：宿主的 `has_menu` 静态挂载固定指向插件目录下的 `views/`（`/plugins/<name>/static`），而 `dafeiyu` 的素材（16 组动作 / 3444 帧 WebP，约 59MB）放在与 `views/` 平级的 `assets/`，不适合塞进 views。因此它在 `on_load` 里自行 `app.mount("/api/dafeiyu/assets-static", StaticFiles(directory=assets))`，并用 `self._assets_mounted` 保证幂等（同一 app 不能重复 mount 同名路径）。这给后续「插件资源不在 views 下」的场景提供了范式：**宿主只负责 views 挂载，其余静态目录由插件自己按需 mount 到自己的路由前缀下**。
- **原生窗口走独立子进程**：macOS 的 AppKit 事件循环会独占主线程，塞进 FastAPI 事件循环会卡死服务。插件通过 `subprocess.Popen` 拉起 `pet/pet_app.py`（pyobjc），子进程反向轮询 `GET /api/dafeiyu/state`；插件在 `on_load` 拉起、`on_unload` 停止，并在窗口类配置变化时重启子进程。宿主只提供 `subprocess` 与状态接口，不感知 AppKit。仅 macOS；Windows / Linux 返回明确的「不支持」而不是静默失败。
- **解释器探测**：打包成 `.app` 后 `sys.executable` 指向 App 内二进制，子进程需要能 `import AppKit` 的 Python。插件按「项目 `.venv` → 当前解释器 → 系统 Python」顺序逐个探测 `import AppKit`，失败时在插件页给出明确错误，不静默降级。

## 二、来源与优先级

| 来源 | 路径 | 说明 |
|------|------|------|
| 内置 | `akm/plugins/` | 随项目分发，可禁用 |
| 项目本地 | `plugins/` | 跟随当前仓库加载，适合样例插件或开发中的实验插件 |
| 第三方 | `~/.akm/plugins/` | 用户上传安装，可禁用/删除 |

> **插件名全局唯一**。第三方安装时若与内置同名，拒绝安装并提示「与内置插件冲突，请先禁用或重命名」。内置插件之间不可重名。

## 三、插件结构

所有插件结构统一。`has_menu: true` 表示在管理台显示菜单入口：

| `has_menu` | 描述 | 必需文件 |
|----------|------|----------|
| `true` | 在管理台显示菜单入口，提供 `views/` 目录，自动注册前端路由。插件列表中的 `converts` 仅在「插件已启用」时可点击进入页面，未启用时仅灰显展示。 | `plugin.json` + `index.py` + `views/index.html` |
| `false` | 不显示菜单，可注册 API 路由、请求/响应 hook。插件列表不展示 `converts` 节点。 | `plugin.json` + `index.py` |

> `has_menu` 默认为 `false`，不填即视为无需菜单入口。`default_enabled` 默认为 `true`，仅在首次加载且没有保存过启停状态时生效；`error_handler`、`model_matcher` 显式设为默认开启，用户已保存的关闭状态仍然优先。`required: true` 的插件在 `toggle_plugin` 中禁止被禁用；`model_matcher`、`error_handler` 已调整为项目本地可选插件（`builtin: false`、`required: false`），选 Key 由内核 `key_pool` 完成，不受禁用影响。

 当前实现里，有菜单插件的访问路径建议区分两层：

- `/plugins/<name>`：AKM 后台宿主页，保留左侧菜单、顶部栏和统一外壳
- `/plugins/<name>/raw`：插件原始 `views/index.html`，由宿主页的完整视图 iframe 加载

这样做的目的是在不强迫每个插件都重写为 AKM 模板语法的前提下，仍然保留统一后台导航与页面结构。

宿主页 `/plugins/<name>` 的内容区由 iframe 加载插件自己的 `views/index.html`（完整功能界面，如 markdown_kb 的检索测试/记忆查看、prompt_booster 的配置），插件前端不必重写为 AKM 模板语法，即可在统一外壳内呈现。插件的 `settings` 配置项通过插件管理列表页（`/plugins`）的「配置」弹窗编辑，不在宿主页重复渲染。

除了 iframe 宿主页，管理台还提供两处**原生（无 iframe）注入点**，都建立在 `plugin.json` 既有 `menu` 元数据之上，由服务端在渲染模板时拼好 HTML 片段注入：

- **侧边栏动态菜单**：服务端调用 `PluginManager.get_menu()`，把所有「已启用 + runtime 就绪 + `has_menu`」的插件按 `menu.order` 排序，拼成 `<a>` 条目注入到 `_sidebar.html` 的「插件」与「关于」菜单项之间（`_build_sidebar_plugin_menu`，server.py）。`menu.icon` 字符串名经 `_plugin_svg_icon` 映射为内联 SVG，未知名称回退到默认 `plugin` 图标。宿主页传入 `active="plugin:<name>"`，只高亮当前插件的动态菜单项；静态「插件」入口仅在 `/plugins` 管理页高亮。这样有菜单插件会出现在统一的左侧边栏，而不再只藏于「插件」列表页。实现上 `_build_sidebar_plugin_menu` 依赖**模块级全局 `plugin_manager`**（server.py 顶部声明，`lifespan` 启动时用 `global plugin_manager` 赋值为已加载实例），因此菜单仅在应用启动后可用。
- **首页插件卡片插槽（通用）**：`dashboard.html` 预留 `plugin_cards_html` 占位，由 `_build_plugin_dashboard_cards_section`（server.py）遍历「已启用且实现 `dashboard_card() -> dict`」的插件，逐张渲染为 `akm-plugin-card`；`_render_plugin_dashboard_card` 按协议字段拼卡：`id`（去重）/ `icon`（`_plugin_svg_icon` 支持名）/ `title` / `metrics`（[{label,value}] 主指标网格）/ `recent_title` + `recent`（[{ts,text,detail}] 最近事件行）/ `empty_text`（无记录占位）/ `actions`（[{label,href}] 跳转）。无任何可用卡片时整区返回空串。插件返回 HTML 不做转义（插件本就以本地代码运行且持有请求改写权）。设计目的：插件增删改首页卡片**只发插件更新，无需升级宿主内核**；旧内核不识别该区、旧插件无 `dashboard_card` 均自动跳过，双向兼容。采用者：data_filter_guard v0.1.4（脱敏/还原/拦截统计卡，见其 README）与 markdown_kb（知识库记忆卡：`get_memory_stats()` 四项指标 → `dashboard_card()`，随 markdown_kb v0.1.6 起提供）。宿主早期曾为 markdown_kb 保留独立专用渲染（`_build_markdown_kb_memory_card` + `dashboard.html` 的 `mk-memory-section` 区），已在通用插槽就绪后删除，首页记忆卡统一走通用插槽渲染。

首页插件卡片由 `akm-plugin-card` Web Component（akm-ui.js，与 `akm-settings-card` 同范式）渲染，通过 `slot` 承载 `icon`（左侧图标）、`desc`（中部指标区）、`actions`（右侧跳转链接）。侧边栏菜单与该卡片区是**宿主统一外壳内**的原生渲染；`/plugins/<name>` 页面内容区仍走 iframe 加载插件自带 `views/`（插件前端不必重写为 AKM 模板语法）。

对于插件配置交互，当前实现也已经统一成一条默认规则：只要插件声明了 `settings`，插件列表页就默认通过“配置”按钮打开弹窗编辑，不再在列表卡片里额外展开内联表单。这样可以避免同一个插件同时出现“弹窗配置”和“展开配置”两套入口。各插件 `settings` 的配置项速查（类型、默认值、说明）见 `plugins/<插件名>/README.md`（索引见 `plugins/README.md`「各插件独立文档」章节）。部分插件在弹窗内使用结构化编辑器：`data_filter_guard`（关键词/正则行编辑 + 响应风险规则行；保存时从行控件同步到 `keyword_rules` / `regex_rules` / `response_block_patterns`，避免误清空）。

另外，setting schema 的 `type="select"` 会直接渲染 `options` 中声明的静态枚举值；也支持通过 `options_source="/v1/models"` 声明一个基于当前模型列表的动态下拉。`allow_empty_option` 与 `empty_option_label` 可控制是否允许空值和空值文案。这样像 `rate_limit_guard` 的限流维度，或 `markdown_kb` 的 embedding / rerank / chat 模型选择，都不需要在插件前端重复实现选项渲染。当前 `markdown_kb` 还额外使用了普通 number setting 来表达检索调优项：`top_k`（默认 `4`、最大 `10`）、`score_threshold`（`0~1`，默认 `0.7`）以及三路混合召回权重 `semantic_weight / keyword_weight / memory_weight`。其中 `keyword_weight` 对应归一化后的 BM25 字面分，`memory_weight` 对应 chunk 记忆系统输出的记忆分；三路权重自动归一化到总和为 1。另外 `category_bonus` 用于分类加权，`memory_enabled` / `memory_boost` / `organize_interval_hours` 用于调节记忆行为。`markdown_kb` 近期还新增了三组记忆管理配置：`dedup_similarity_threshold`（默认 0.92，新 chunk 与存量 chunk 相似时仍保留新文档内容以确保索引完整，同时 boost 存量 chunk 记忆值），`organize_cleanup_enabled`（默认 false，需手动开启后才会自动清理长时间未被检索的 `.learn.md` 文档），`organize_cleanup_memory_threshold`（默认 0.05，判定无价值记忆的阈值），`organize_cleanup_keep_days`（默认 7，未被检索的 learn 文档最低保活天数）。`markdown_kb` 现在使用内置标题树切片器，记录 `heading_path` 和 `categories`。当前 BM25 的中文 tokenization 也已经升级为"`jieba3` 的 `small` 模型优先、2~4 字滑窗回退"。`markdown_kb` 的测试页还会基于当前文件列表额外渲染一个去重后的 "Workspace 范围" 下拉：默认不选时继续按请求 `workspace` 过滤；如果显式选中某个 workspace，则会把该值写入 `workspace_root / working_directory`，让 query / ask 只在"公共文档 + 该 workspace 文档"范围内执行。当前 `markdown_kb` 的 `on_request` 也已接到三类文本入口，但自动注入默认关闭（插件配置 `auto_inject`，默认 `false`），开启后才对 chat / messages / responses 三类请求自动抽取最后用户问题检索并注入参考资料。除显式检索外，`markdown_kb` 还新增了 `POST /api/markdown-kb/learn`（Hook 学习入库）和 `POST /api/markdown-kb/scan-sessions`（会话扫描归纳）两条写回接口。

`markdown_kb` 自 v0.1.3 起还支持**项目级 context/memory 自动维护**：新增正交配置 `inject_project_context`（默认 `false`），开启后插件会在数据根 `~/.akm/markdown_kb/projects/<sha1>/` 下为每个绑定过工作区的项目维护 `context.md` / `memory.md` / `meta.json`（这些文件不进入 docs 清单、不切片建索引、不参与检索与记忆分，因此与既有 RAG 完全隔离）；维护事件只来自知识库内容变化（文档新增/覆盖/删除、learn/scan 落盘），不监听项目目录。命中工作区的请求在会话**首轮**注入全量项目上下文 + 最近修改记忆，后续轮次仅在记忆 `revision` 更新时做轻量“记忆更新”刷新；与 `auto_inject` 同时命中时合并为一段注入。老数据升级支持后台回填与 `POST /api/markdown-kb/projects/init` 手动补齐，另有 `GET /api/markdown-kb/projects`（列表）、`GET /api/markdown-kb/project-context`（详情）、`POST /api/markdown-kb/projects/maintain`（手动 digest）接口。`context.md` 的职责是“长期稳定项目说明书”：先建零成本骨架，再由本地模型做“首次生成”（只依据触发时刻一次性读取的两级目录树与 AGENTS/README/package.json 等固定文件原文，≤150 行、固定 7 章节，禁临期词与脑补）并随后按 1 天冷却做“最小化增量更新”（只改过时条目）；无模型/调用失败保留现状并标记 degraded，人工自建（无自动标记）内容绝不覆盖，context 变化不影响记忆 `revision`；手动接口为 `POST /api/markdown-kb/projects/context`（body：`workspace_root` / 可选 `force`）。MCP 工具集同步新增 `list_kb_projects` / `read_kb_project_context` / `init_kb_projects` / `maintain_kb_projects` / `refresh_kb_project_context`。详细设计见 `plugins/markdown_kb/README.md` 与 `docs/design/markdown-kb-memory.md` 第十二章。v0.1.4 起信号抽取严格化并加了目录防御：只认会话开头少量消息里的完整环境块 / system 级工作目录信号，对话正文里的 `Working directory:` 字样不再触发，抽取值强制路径清洗（只收绝对路径、拒夹带对话残片），目录不存在则跳过自动建项目，后台自动刷新对无 KB 材料的仓库直接跳过。

如果需要查看 `markdown_kb` 从“文档进入索引”到“query / ask / 自动注入主链路”的完整链路图，请优先参考 [docs/design/markdown-kb-plugin.md](/Users/nk/Desktop/ccs/docs/design/markdown-kb-plugin.md)；`README.md` 中也保留了一版面向使用者的高层总览图。

## 四、目录结构

```
akm/
├── plugins/                      # 内置插件（随项目分发，可禁用）
│   ├── __init__.py
│   ├── base.py                   # PluginBase 基类（提供上下文方法）
│   ├── plugin_manager.py         # 插件管理器
│   ├── responses_converter/      # Responses → Chat 协议转换
│   │   ├── plugin.json
│   │   └── index.py
│   ├── messages_converter/       # Messages → Chat 协议转换
│   │   ├── plugin.json
│   │   └── index.py
│   └── chat_converter/           # Chat → Messages 协议转换
│       ├── plugin.json
│       └── index.py

~/.akm/
├── config.json
├── akm.db
└── plugins/                      # 第三方插件（用户自行安装）
    └── model_mapper/
        ├── plugin.json
        ├── index.py
        └── views/
            ├── index.html
            ├── style.css
            └── app.js
```

**插件来源**：

| 来源 | 路径 | 特点 |
|------|------|------|
| 内置 | `akm/plugins/` | 随项目分发，`plugin.json` 中 `builtin: true`，可禁用但建议保留 |
| 项目本地 | `plugins/` | 与当前仓库一起开发和提交，适合作为样例、PoC 或尚未打包的本地插件 |
| 第三方 | `~/.akm/plugins/` | 用户自行安装，可安装/启用/禁用/删除 |

当前实现中，`PluginManager` 的实际加载顺序是：`akm/plugins/` 内置插件 -> 项目根目录 `plugins/` -> `~/.akm/plugins/` 第三方插件。三者仍共享同一套“插件名全局唯一”约束，后加载来源遇到重名时会被跳过。

**插件市场**：第三方插件还可从 GitHub 仓库的 `plugins/` 目录直接安装/更新。市场发布走「索引 + zip」方案：`scripts/publish_plugins.sh` 把每个插件打包为 `{name}-{version}.zip` 上传到 GitHub Release 固定 tag（默认 `plugin-market`），再生成并提交 `plugins/plugins.json` 索引（含 `version / description / category / has_menu / zip_url / sha256 / size`）。运行时拉取该索引（`raw.githubusercontent.com` 直连，不消耗 `api.github.com` 匿名配额，因此不再触发 60 次/小时的 API 限流 403），带约 5 分钟内存缓存。前端插件页「选择 .zip 文件」按钮旁的「插件市场」按钮弹出列表（弹窗分页展示且高度固定，宽度较宽便于显示插件描述），拉取中与安装中均以居中 spinner 提示；对已安装的第三方插件比对版本，低于市场版本时在列表卡片与已加载插件卡片上显示「更新」。点击安装/更新后后端从 `zip_url` 流式下载（`releases/download` 会 302 重定向到对象存储，下载需显式跟随重定向），校验 `sha256` 后安全解压并覆盖 `~/.akm/plugins/{name}/`（内置插件跟随 App 版本、项目本地插件开发源码均不通过市场更新）。下载过程中后端按字节记录进度（`GET /api/plugin-market/progress`），前端轮询该接口并通过右侧通知组件（`akm-ui` 的 `akm-notification`，全局 `akmNotify` API）以进度条实时展示，不再占用弹窗列表区域；点击安装/更新后按钮置灰并显示「安装中…/更新中…」防止重复提交。全新插件安装后即时加载生效；**已加载的第三方插件被覆盖后执行热重载**：先 `on_unload` 卸载旧实例并拆除其注册的 API 路由/静态挂载，再从磁盘新代码重新动态导入并 `on_load`，返回 `restart: false` 即时生效、无需重启；若热重载阶段（重新加载或 `on_load`）失败则回退返回 `restart: true` 提示重启兜底。项目本地插件与内置插件不通过市场热重载（前者需删除项目源码副本后重启，后者跟随 App 版本）。安装/更新成功后重新拉取市场刷新各插件 installed 状态，删除插件同样会失效后端市场缓存并刷新前端列表，避免「已删除仍显示已安装」。


## 五、plugin.json 定义

### 5.1 有菜单插件（`has_menu: true`）

```json
{
    "name": "model_mapper",
    "has_menu": true,
    "version": "1.0.0",
    "description": "模型名称映射配置插件，支持自定义模型别名",
    "menu": {
        "title": "模型映射",
        "icon": "swap",
        "order": 10
    },
    "routes_prefix": "/api/mapper"
}
```

### 5.2 无菜单插件（`has_menu: false`）

**请求日志插件示例**：
```json
{
    "name": "request_logger",
    "has_menu": false,
    "version": "1.0.0",
    "description": "增强请求日志",
    "routes_prefix": "/api/logger",
    "hooks": {
        "on_request": true,
        "on_response": true
    },
    "settings": [
        {
            "key": "max_retries",
            "label": "最大重试次数",
            "type": "number",
            "default": 3
        }
    ]
}
```

**协议转换插件示例**（`category: "converter"`）：
```json
{
    "name": "responses_converter",
    "category": "converter",
    "has_menu": false,
    "builtin": true,
    "version": "1.0.0",
    "description": "Responses → Chat 协议转换",
    "converts": { "from": "responses", "to": "chat" }
}
```

> `converts` 字段声明源格式和目标格式，PluginManager 通过 `get_converter(from, to)` 查找匹配的转换插件。

当前 `protocol_converter` 已合并 Responses / Messages / Chat 三类转换能力，而不是按旧设计拆成多个 converter 插件。它在 Responses → Chat 链路中还维护一层轻量内存会话缓存，用于 Codex 通过 `previous_response_id` 续接 Chat-only 上游时恢复上一轮 Chat 历史；缓存内容包含 `assistant` 文本、`reasoning_content`、`tool_calls` 与后续 `tool` 结果所需的 `tool_call_id`，默认最多保留 256 条、24 小时，进程重启后清空。

`protocol_converter` 针对 Codex + DeepSeek thinking/tool-call 场景做了以下兼容处理：

- `function_call_output.output` 会统一序列化为字符串，避免生成非法 Chat `role=tool` 消息。
- structured output 的 `response_format.json_schema.schema` 与 `text.format.json_schema.schema` 会复用 schema 清洗逻辑，移除 `strict` / `additionalProperties`。
- 流式工具调用同时发 legacy 事件（`response.output_item.*`、`response.function_call_arguments.*`）和现代事件（`response.output_tool_call.begin/delta/end`、`response.done`），兼容不同 Codex 版本。
- 现代 continuation 形态（`role="tool"`、`tool_call_id`、typed output content）会转换为 Chat `tool` 消息。
- 当转换结果以 `tool` 消息结尾（工具循环需继续触发模型）时，追加一条 `role="user"` 消息驱动续推；该消息内容使用非空占位文本而非空串，避免 OpenAI 兼容上游的 `must have content` 校验拒绝请求。其余会生成空 `content` 的边界（空 `input_text`、无任何有效内容块的 user 消息）同样回落为非空占位。

### 5.3 字段说明

| 字段 | 类型 | 必需 | 说明 |
|------|------|------|------|
| `name` | string | ✓ | 插件唯一标识，作为目录名 |
| `category` | string | | 插件分类：`filter`/`matcher`/`converter`/`handler`/`post`/`app` |
| `has_menu` | bool | | 是否在管理台显示菜单入口，默认 `false` |
| `version` | string | ✓ | 语义化版本号 |
| `description` | string | | 功能描述 |
| `menu` | object | has_menu 时必需 | 菜单配置 |
| `menu.title` | string | ✓ | 菜单显示名称 |
| `menu.icon` | string | | 菜单图标，默认 `"plugin"` |
| `menu.order` | int | | 菜单位置排序，默认 `100` |
| `routes_prefix` | string | | API 路由前缀，默认 `/{name}` |
| `settings_columns` | int | | 配置表单列数，当前支持 `1` 或 `2`，默认 `1` |
| `hooks.on_request` | bool | | 是否接收请求对象（可改写请求体） |
| `hooks.on_key_selected` | bool | | 是否接收 key 选择事件 |
| `hooks.on_upstream_error` | bool | | 是否接收上游错误事件 |
| `hooks.on_response` | bool | | 是否接收响应对象 |
| `builtin` | bool | | 是否为内置插件，默认 `false` |
| `required` | bool | | 是否不可禁用，默认 `false` |
| `priority` | int | | 同 hook 插件的执行优先级，0-999，越小越先，默认 `100` |
| `converts` | object | converter 时必需 | `{ "from": "responses", "to": "chat" }` |
| `fail_closed` | bool | | 安全策略类插件：hook 抛异常/超时时阻断请求而非跳过，默认 `false` |
| `permissions` | string[] | | 声明需要的宿主能力（如 `fs:read`）；当前仅声明与展示，运行期不拦截 |
| `settings` | object[] | | 配置项定义，见 5.4 节 |

### 5.4 插件配置

插件可声明 `settings` 字段，定义自己的配置项。配置统一存储在 `~/.akm/config.json` 的 `plugin_configs` 字段中，格式为 `{ "插件名": { "key": "value" } }`。另外可选声明 `settings_columns` 控制插件配置弹窗布局：默认单列，声明 `2` 时会按双列渲染，适合 `markdown_kb` 这类短数值项较多的插件。

#### 配置项定义

```json
{
    "settings": [
        {
            "key": "max_retries",
            "label": "最大重试次数",
            "type": "number",
            "default": 3,
            "min": 1,
            "max": 10,
            "description": "请求失败时最大重试次数"
        },
        {
            "key": "enable_cache",
            "label": "启用缓存",
            "type": "boolean",
            "default": true
        },
        {
            "key": "log_level",
            "label": "日志级别",
            "type": "select",
            "default": "info",
            "options": [
                { "label": "调试", "value": "debug" },
                { "label": "信息", "value": "info" },
                { "label": "警告", "value": "warn" }
            ]
        }
    ]
}
```

| 字段 | 说明 |
|------|------|
| `key` | 配置键名，存在 `config.json` 中 |
| `label` | 设置页显示名称 |
| `type` | `"string"` / `"number"` / `"boolean"` / `"select"` / `"text"` (多行) |
| `default` | 默认值 |
| `description` | 辅助说明文字 |
| `min` / `max` | 数值范围（type=number 时） |
| `options` | 下拉选项（type=select 时） |
| `required` | 是否必填，默认 `false` |

#### 配置的读写

插件通过 `self.config` 直接读取当前插件配置，无需手动查找：

```python
# index.py — Plugin 类中
async def on_request(self, ctx):
    if self.config.get("enable_cache"):
        ...

```

设置页通过 `settings` schema 自动渲染表单，保存后写入 `~/.akm/config.json`，并立即替换已加载实例的 `self.config`。如果插件把配置读取结果缓存到实例字段，应重写同步的 `on_config_changed(old_config, new_config)` 刷新缓存；需要重建异步资源的配置仍应通过重新启用插件或重启服务生效：

```json
{
    ...
    "plugin_configs": {
        "request_logger": {
            "max_retries": 5,
            "enable_cache": false,
            "log_level": "debug"
        }
    }
}
```

## 六、PluginBase 基类

### 6.1 设计

每个插件的 `index.py` 导出名为 `Plugin` 的类，继承自 `plugins.base.PluginBase`。PluginBase 封装了插件可访问的全部上下文和方法：

```python
# akm/plugins/base.py
import logging
from pathlib import Path
from fastapi import FastAPI, APIRouter
from akm.plugins.models import PluginMeta

class PluginBase:
    """插件基类，由 PluginManager 在加载时注入上下文"""

    # ——— 由 PluginManager 注入的实例属性 ———
    name: str              # 插件名称（来自 plugin.json）
    app: FastAPI | None    # FastAPI 应用实例；直接实例化时为 None
    router: APIRouter | None  # 子类可声明的 APIRouter
    meta: PluginMeta | None   # plugin.json 元数据
    logger: logging.Logger # 本插件专属 logger
    notify                 # 可选宿主系统通知：notify(title, subtitle="", message="")；菜单栏 App 经 set_notify 注入
    runtime_ready: bool    # 仅 on_load 成功后为 true，才可参与 Hook 管道

    # ——— 可重写的生命周期方法 ———
    async def on_load(self) -> bool | None:
        """插件加载完成时调用；返回 False 表示配置或依赖不满足"""
        pass

    async def on_unload(self):
        """插件卸载时调用，可做清理操作"""
        pass

    def on_config_changed(self, old_config: dict, new_config: dict):
        """配置保存后同步调用；用于刷新实例内缓存的配置值"""
        pass

    # ——— 可重写的 hook 方法（均接收请求级 RequestContext） ———
    async def on_request(self, ctx: "RequestContext"):
        """请求到达时调用（需在 plugin.json 中声明 hooks.on_request: true）

        - 直接改写 ctx.request（in-place）或返回新的 request dict；
        - 用 ctx.set_upstream_headers(...) 覆写上游请求头（如客户端模拟插件）；
          转发层在 build_headers 之后按「插件覆写 > 原生透传 > 默认头」的顺序叠加合并：
          开启原生透传时客户端业务头先透传保留，插件再增量覆写声明的头，
          Authorization 等认证头与 host/content-length/connection 等传输基础设施头始终被保护；
        - 跨阶段状态写入 ctx.bag（约定键 ``{plugin}.{field}``）；
        - 需要阻断时调用 ctx.set_block(...)
        """
        pass

    async def on_key_selected(self, ctx: "RequestContext"):
        """Key 被匹配后调用。

        - 读取 ctx.model / ctx.key / ctx.request；
        - 返回替代 key dict，或调用 ctx.set_skip_key(...) 跳过当前 Key
        """
        pass

    async def on_upstream_error(
        self,
        ctx: "RequestContext",
        status_code: int = 0,
        error_type: str = "http",
        attempt: int = 0,
        key: dict | None = None,
    ) -> str | None:
        """上游返回错误时调用，返回 "retry" / "switch" / "block" / "fallback" / None"""
        pass

    async def on_response(self, ctx: "RequestContext"):
        """响应返回后调用（需在 plugin.json 中声明 hooks.on_response: true）

        - 读取 ctx.request / ctx.response / ctx.bag；
        - 可返回改写后的 response dict
        """
        pass

```

### 6.2 上下文能力一览

| 属性/方法 | 类型 | 说明 |
|-----------|------|------|
| `self.name` | `str` | 插件名称 |
| `self.app` | `FastAPI \| None` | 应用实例；管理器加载后注入，可注册中间件、事件处理器等 |
| `self.router` | `APIRouter \| None` | 子类定义的插件路由，加载时自动挂载 |
| `self.config` | `dict` | 本插件配置（含默认值），运行时自动从 config.json 加载 |
| `self.db` | `Any` | 默认不注入长期连接；需要数据库时插件应自行获取并关闭短生命周期连接 |
| `self.logger` | `Logger` | 插件专用 logger，输出格式 `[plugin.xxx]` |
| `self.meta` | `PluginMeta \| None` | plugin.json 解析后的元数据（含 settings schema 等） |
| `self._static_dir` | `Path` | views/ 目录路径，用于读取静态资源 |
| `self.runtime_ready` | `bool` | `on_load` 返回非 `False` 且未抛异常后为 true；未就绪插件不会参加 Hook、转换器选择或侧边栏菜单 |

### 6.3 生命周期

```
PluginManager.load_all()
  └── 对每个插件目录：
        ├── 1. 读取 plugin.json
        ├── 2. 动态导入 index.py，获取 Plugin 类
        ├── 3. 实例化 plugin = Plugin()（每个实例拥有独立上下文与 config）
        ├── 4. 注入 name / app / meta / logger / notify / static_dir
        ├── 5. 注册 plugin.router 与静态资源（如有）
        ├── 6. 存入 self.plugins
        └── 7. 调用 plugin.on_load()；返回非 False 后设 runtime_ready=true

应用关闭时 lifecycle shutdown：
  └── 按加载逆序遍历已就绪插件：
        └── 调用 plugin.on_unload()                     # ← 清理钩子
```

动态导入和 `on_load` 均按插件隔离：某个插件导入失败不会阻止后续插件扫描；`on_load` 返回 `False` 或抛出异常时会保持 `runtime_ready=false`，因此该实例不会进入任何 Hook 候选列表、转换器选择或侧边栏菜单。应用关闭时仅对已就绪插件执行 `on_unload`，单个清理异常不会阻止其他插件清理。

## 七、PluginManager 设计

### 7.1 核心类

```python
class PluginManager:
    root: Path                              # 插件根目录
    plugins: Dict[str, PluginBase]           # 已加载的插件实例（name → PluginBase）

    load_all(app: FastAPI, db)              # 扫描并加载全部插件
    get_menu() -> list                      # 生成前端菜单结构（仅 has_menu 的插件）
    get_plugin_metas() -> list              # 获取所有插件元数据（含 settings schema）
    get_hook_plugins(hook: str)             # 获取注册了指定 hook 的插件实例列表
    run_hook(hook, **kwargs) -> Any          # 管道执行：按 priority 从小到大，前一个返回值传给下一个（带崩溃隔离）
    get_config(name: str) -> dict           # 读取插件配置（合并默认值）
    set_config(name: str, data: dict)       # 保存插件配置到 config.json
    install_plugin(file: UploadFile)        # 解压 .zip 到 ~/.akm/plugins/
    delete_plugin(name: str)                # 删除 ~/.akm/plugins/{name}/
    get_plugin_list() -> list               # 全部插件状态（含加载失败）
    get_converter(from, to) -> Plugin|None  # 查找启用的转换插件
```

### 7.2 加载流程

> **热启停（默认）**：管理台或 API 启用/禁用/安装/删除时，会立即调用 `on_load` / `on_unload`，hook 管道与侧边栏菜单即时生效，**无需重启**。  
> **手工更新源码后热重载**：手工替换/修改已加载插件的源码后，可调用通用热重载入口 `PluginManager.reload_plugin(name)`（API：`POST /api/plugins/{name}/reload`；CLI：`akm plugin reload <名称>`；管理台插件卡片「重载」按钮）即时生效，无需重启。流程与市场更新热重载一致：`on_unload` 旧实例 → 按来源拆除旧 API 路由/静态挂载（`remove_registered_routes`）→ 从磁盘重新动态导入并 `on_load`。三种来源（builtin / project / third_party）均支持；py2app 打包态的内置插件走 zip 重提取。重载失败（加载或 `on_load` 抛错）时插件保持未就绪并提示重启兜底。  
> **仍需重启的情况**：需要拆除已注册的 FastAPI 路由/静态挂载的配置类变更（如 `frontend_static_server` 的挂载路径、`routes_prefix` 调整——禁用后路由仍会保留，但会统一返回 503；Hook、转换器与宿主页则以 `enabled` 和 `runtime_ready` 为准停止调度）。  
> CLI `akm plugin enable/disable`：若本地服务在线则转发 API 热生效；服务未运行时只写 `config.json`，下次启动生效。`akm plugin reload`：服务在线时转发 API 热重载；服务未运行时无需热重载（下次启动自动加载最新代码）。

```
PluginManager.load_all(app)
  ├── 扫描 akm/plugins/ 下所有子目录（内置插件）
  │   ├── 同上：解析 meta、导入 index.py、注入上下文、on_load、注册路由
  │   └── 存入 self.plugins[name]
  └── 扫描 ~/.akm/plugins/ 下所有子目录（第三方插件）
      ├── 同上加载流程
      └── 存入 self.plugins[name]（若与已加载的内置插件重名，跳过并记录警告）
```

### 7.3 路由注册规则

- **API 路由**：插件的 `self.router`（在 `__init__` 中定义的 APIRouter）挂载到 `{routes_prefix}` 下；插件禁用或 `runtime_ready=false` 时返回 HTTP 503
- **前端路由**（仅 has_menu 插件）：`/plugins/{name}` 和 `/plugins/{name}/{rest:path}` → `views/index.html`（SPA 支持）
- **生命周期重建**：菜单栏从休眠唤醒后可能在同一个 FastAPI 实例内重新运行 `lifespan`。创建新 `PluginManager` 前必须调用旧管理器的 `remove_registered_routes`，按旧插件记录的 `routes_prefix` 清理 API 路由，并按 `plugin_static_{name}` 清理静态挂载；不得删除宿主的 `/plugins/{name}` 或 `/raw` 路由。否则旧路由依赖的插件实例在关闭时变为未就绪，可能导致新实例已就绪但请求仍返回 503。
- **生命周期诊断日志**：每次启用插件完成 `on_load` 后，PluginManager 会记录其 `runtime_ready` 状态，并将逐插件结果和启用/就绪汇总追加写入 `~/.akm/plugin.launch.log`（逐行 JSON）；菜单栏收到系统唤醒通知及去抖跳过原因则追加写入 `~/.akm/wake_recovery.log`，用于区分真实唤醒通知、重复通知和恢复流程中的探活/重启动作。
- **静态文件**（仅 has_menu 插件）：`/plugins/{name}/static` → `views/` 目录（CSS/JS/图片等）；插件禁用或未就绪时返回 HTTP 503

## 八、Hook 机制

### 8.1 触发时机

| Hook | 触发点 | 参数 | 用途 |
|------|--------|------|------|
| `on_request` | proxy 转发请求之前 | `ctx: RequestContext` | 请求日志、参数校验、请求改写（含模型名映射） |
| `on_key_selected` | 根据 model 匹配到 key 之后 | `ctx: RequestContext`（含 model/key/request） | 模型匹配插件修改 key 选择结果 |
| `on_upstream_error` | 上游返回错误（非 2xx） | `ctx` + `status_code/error_type/attempt/key` | 错误处理插件决定是否重试、切换模型 |
| `on_response` | proxy 每次上游尝试结束后（成功/失败） | `ctx: RequestContext`（含 request/response/bag） | 响应日志、并发回收、告警通知、脱敏还原 |

### 8.2 约定

插件在 `Plugin` 类中重写 `on_request` / `on_response` 等方法，同时在 `plugin.json` 的 `hooks` 中声明为 `true`。PluginManager 在对应时机自动调用，**同一请求生命周期内共享同一个 `RequestContext` 实例**（引用传递，非 clone）：

```python
# index.py
from akm.plugins import PluginBase

class Plugin(PluginBase):
    """请求日志插件"""

    def __init__(self):
        super().__init__()
        self._total = 0

    async def on_request(self, ctx):
        self._total += 1
        model = ctx.request.get("model", "")
        self.logger.info(f"[#{self._total}] model={model} path={ctx.api_path}")

    async def on_response(self, ctx):
        self.logger.info(f"[#{self._total}] done ok={ctx.response and ctx.response.get('ok')}")
```

### 8.3 RequestContext 与 bag

`RequestContext`（`akm/plugins/context.py`）是单次转发生命周期的共享状态容器：

| 字段 / 方法 | 说明 |
|-------------|------|
| `request` | 业务请求体 dict（引用，插件可 in-place 改写） |
| `response` | 结构化响应元信息 dict（见下表） |
| `api_path` | 客户端入口路径，如 `chat/completions` |
| `client_user_agent` | 原始 User-Agent，供策略插件匹配客户端 |
| `client_headers` | 客户端原始请求头快照 dict；**键统一转小写、值统一字符串化**（任意大小写可查）。仅真实客户端入口（server 公开端点）透传；agent 内部子请求 / flow 引擎不携带，保持空 dict |
| `get_client_header(name, default)` | 大小写不敏感地读取单个客户端原始请求头 |
| `model` / `key` | 当前模型与已选 Key |
| `bag` | 插件共享袋；约定键名 `{plugin_name}.{field}` |
| `action` | 管道控制结构：`block` / `skip_key` |
| `set_request(dict)` | 替换业务请求体引用 |
| `bag_get` / `bag_set` / `bag_pop` | 读写跨阶段状态 |
| `set_block(...)` | 标记 on_request 阻断，proxy 直接返回客户端 |
| `set_skip_key(...)` | 标记 on_key_selected 跳过当前 Key |
| `upstream_headers` | 插件对上游请求头的覆写集合（on_request 写入，转发层在 build_headers 后按「插件 > 原生透传 > 默认」叠加合并，插件写同名头会覆盖透传/默认值） |
| `set_upstream_header(name, value)` | 覆写单个上游请求头（None 值忽略） |
| `set_upstream_headers(dict)` | 批量覆写上游请求头（客户端模拟插件用） |
| `forwardable_request()` | 生成可发往上游的请求体：剥离所有 `__akm_*` 本地字段 |

**bag 约定键（示例）**：

| 键 | 插件 | 用途 |
|----|------|------|
| `data_filter_guard.reverse_map` | data_filter_guard | 可逆占位符 → 原文映射（响应/流式还原） |
| `cache_proxy.cache_key` / `cache_proxy.eligible` | cache_proxy | 缓存键与是否可写缓存 |
| `rate_limit_guard.slot` | rate_limit_guard | 并发槽位，on_response 释放 |
| `fallback_router.history` | fallback_router | 本请求已尝试的模型列表，防循环 |
| `budget_gate.scope_key` / `period_id` / `last_cost_usd` | budget_gate | 预算分桶键、周期与本次估算费用 |
| `mcp_tool_gateway.injected` / `stripped` | mcp_tool_gateway | 本请求注入或剥离的工具名列表 |

> **禁止**把跨阶段状态塞进 `request` 的 `__akm_*` 字段作为主路径（multipart 等传输字段可仍用 `__akm_*`，由 `forwardable_request()` 统一剥离）。网关元数据（`api_path` / `client_user_agent`）直接挂在 ctx 上，不再写入 body。`client_headers` 同理直接挂 ctx，键在构造时统一小写，插件**不要**依赖客户端头键的原始大小写（HTTP 头名大小写不敏感，Starlette 传入的键大小写可能变化）。

`key_source_guard` 是默认关闭的项目本地 matcher 插件。它在 `on_key_selected` 阶段读取当前 `ctx.key.alias` 和 `ctx.client_user_agent`，以 `bindings_json` 中的 `{ "key_alias": "...", "client_patterns": ["CodexCLI/*"] }` 规则做大小写不敏感的 glob 匹配。仅配置中明确列出的 Key 会受限制；来源不匹配时调用 `ctx.set_skip_key(...)`，由代理继续选择其它 Key。若全部候选都被跳过，代理以 429 结束请求。`User-Agent` 可以被调用方伪造，因此该插件适合作为客户端路由约束，不能替代网络层身份认证或 API 入站鉴权。

### 8.4 执行顺序与状态传递

同一 hook 的多个插件按 `priority` 从小到大依次执行（越小越优先），形成**管道链**，共享同一 `ctx`：

```
ctx → [plugin A (priority=10)] → [plugin B (priority=50)] → [plugin C (priority=100)] → 下一环节
         ↓ 可改写 ctx.request / bag        ↓ 基于 A 的 bag 继续处理       ↓ 最终处理
```

| Hook | 输入 | 返回值 / 控制 | 管道传递 |
|------|------|---------------|---------|
| `on_request` | `ctx` | 返回新 request dict 则 `ctx.set_request`；`ctx.set_upstream_headers(...)` 覆写上游请求头；或 `ctx.set_block(...)` | 同一 ctx 传给下一个；block 后立即停止管道 |
| `on_key_selected` | `ctx`（含 model/key） | 返回替代 key dict；或 `ctx.set_skip_key(...)` | skip_key 后立即停止本轮管道，proxy 重选 Key |
| `on_upstream_error` | `ctx` + 错误参数 | `"retry"` / `"switch"` / `"block"` / `"fallback"` / `None` | 第一个非 None 动作即为最终决策；`fallback` 可改写 `ctx.request.model` 后重选 Key |
| `on_response` | `ctx`（含 response） | 返回新 response dict 则写回 `ctx.response` | 同一 ctx 按优先级依次执行 |

兼容：`run_hook` 仍识别旧式返回 `{ "type": "block" }` / `{ "__akm_action__": "block" }` 与 `skip_key` 结构，并映射到 `ctx.set_block` / `ctx.set_skip_key`。

`on_response` 当前由 proxy 写入的 `ctx.response` 为结构化元信息（并非 FastAPI Response 对象），常用字段如下：

| 字段 | 类型 | 说明 |
|------|------|------|
| `ok` | bool | 本次上游尝试是否成功 |
| `phase` | string | 阶段：`select_key` / `request` / `upstream` / `read_stream` / `converter` / `exhausted` |
| `status_code` | int | 上游 HTTP 状态码，网络错误时为 `0` |
| `key_alias` | string | 本次尝试使用的 key 别名 |
| `provider` | string | key 对应 provider |
| `model` | string | 本次请求模型 |
| `latency_ms` | int | 本次尝试耗时毫秒 |
| `error` | string | 错误信息（成功时为空） |
| `error_type` | string | 错误类型（如 `timeout` / `connect` / `http` / `chunk`） |
| `attempt` | int | 当前 key 内部重试序号 |
| `action` | string | 错误策略决策（`retry` / `switch` / `block`） |
| `api_path` | string | 客户端请求路径（如 `chat/completions`） |
| `upstream_api_path` | string | 转换后的上游路径（如 `messages`） |
| `stream` | bool | 是否流式（仅成功场景提供） |
| `response_body` | string | 非流式成功响应正文（仅允许需要安全处理的插件读取/改写） |

对于 `on_response`，当前实现除“纯观察”外，也允许插件返回新的 `response` 元信息字典，用于最小范围内改写非流式响应结果。典型场景包括后处理标注、补充审计字段或做协议相关的二次整理；若插件需要附加安全/诊断信息，也可以通过 `x-akm-security` 与 `x-akm-flags` 写入审计头，供日志页展示和后续事件分析。

> 未注册对应 hook 的插件不参与该管道。同一个插件可注册多个 hook。

`on_request` 通过 `ctx.set_block(status_code=400, error="...", security_action=..., security_reason=...)` 直接拒绝请求。`tool_policy_guard` 使用该控制结构阻止不符合策略的工具声明或客户端工具调用续接；`budget_gate` 在估算费用已达预算时以 `security_action=budget_exceeded` 阻断（默认 HTTP 429）；`security_action` 与 `security_reason` 会继续进入响应生命周期，供 `webhook_notifier` 等 post 插件消费。

`webhook_notifier`（默认关闭）在 `on_response` 中按失败 / 安全 / 慢请求 / 审计队列丢弃分类告警，冷却去重键为 `event:subtype:key_alias:model`。通道：

| 通道 | 配置 | 行为 |
|------|------|------|
| HTTP Webhook | `webhook_url` + `payload_format` | 异步 `httpx` POST；受 `timeout_seconds` / `max_pending_notifications` 约束 |
| 原生 App 系统通知 | `app_notifications`（默认 true；兼容旧键 `browser_notifications`） | 经 `PluginBase.notify`（菜单栏 `rumps.notification`）弹出 macOS 通知；同时写入进程内最近事件缓冲；不占用 Webhook 待发送上限 |

宿主注入：`PluginManager.set_notify(fn)` 由 `akm.menubar` 在服务 ready 后调用，同步到所有已加载插件的 `plugin.notify` 与 `app.state.host_notify`。纯 `uvicorn` 无菜单栏时 `notify` 为 `None`，App 通道仅记缓冲不弹窗。

路由前缀 `routes_prefix=/api/webhook-notifier`：`GET /status`、`GET /recent`（无独立插件页 / 无 SSE）。未配置 `webhook_url` 时仍可只走 App 通道。

项目本地 `mcp_tool_gateway`（默认关闭）维护 HTTP 工具注册表：可选在 `on_request` 注入/剥离 `tools` 声明，并通过 `routes_prefix=/api/mcp-tools` 暴露 `GET /status`、`GET /list`、`POST /call`。默认仅允许本机 host，参数体积与超时受限；`/call` 的**回包也有上限**（2MB，流式读并在上限处截断，结果带 `truncated` 标记）——工具端点由用户自行配置、不受宿主控制，不设上限时一个超大响应就能吃满内存并灌满模型上下文。解析后的工具表按 `tools_json` + host 白名单 + 默认超时做缓存，配置不变时不重复解析。它不自动执行模型返回的 tool_calls，与 `tool_policy_guard` 互补。

**流式还原**：proxy 成功流式返回时附带 `request_context`（同一 `RequestContext`）与兼容字段 `local_request=ctx.request`。server 优先从 `request_context.bag_get("data_filter_guard.reverse_map")` 取映射，在 **yield 前** 调用 `reverse_stream_chunk` 做增量还原（`on_response` 只影响流结束后的审计 capture，不改已下发 chunk）。兼容旧路径上 request 内 `__akm_reverse_map__`。

同请求可靠性要点（`data_filter_guard`）：
- **SSE 主路径**：按行解析 `data: {json}`，在 `delta.content` / `reasoning_content` / `text` / `thinking` 等字段上跨帧截流换回（模型按 token 拆开占位符时仍可拼回）。短 content（低于占位符长度量级）仅当以 `<` **开头或结尾**（或半截前缀 / `\\u`）时截流；长 content 先换回再截可能未闭合的尾部，安全前缀立刻 yield。
- **纯文本兼容路径**：chunk 切在 `<AKM-SEC:` 中间时保留尾部重叠；完整前缀未闭合则缓冲至 `/>` / 宽松 `>` 或超限放行。
- 假阳性超限放行前仍尝试精确+宽松换回；流结束 `reverse_stream_flush` 冲 content 缓冲与 pending（SSE 模式可合成最小 delta 帧）。
- **流式响应安全扫描**：与上述字段级路径对齐——抽离 `_match_stream_rules` / `_stream_guard_ingest_*`，对 content 类字段按 `stream_guard_cache_chars` 做滑动窗口匹配，边 yield 边扫；规则命中即按 action 处理；流式 mask 统一退化为 block（无法回写已透传 chunk）。

**崩溃隔离**：每个 hook 都被 `asyncio.wait_for`（默认 30 秒，`plugin_manager._HOOK_TIMEOUT_SEC`）与 `try/except` 双重包裹。插件抛异常或超时都只影响它自己——保留 ctx 原样传给下一个，不中断管道也不影响主链路，异常与超时都记 error 日志。之所以要限时：插件跑在宿主事件循环里，一个同步阻塞的 hook 会卡住整条代理链路。

**fail-closed（安全策略插件）**：`plugin.json` 里声明 `"fail_closed": true` 的插件（当前为 `tool_policy_guard`）在 `on_request` 抛异常或超时时**不跳过，而是直接阻断请求**（HTTP 500，错误信息带上插件名）。安全策略的异常意味着「策略未知」，按放行处理等于策略失效。其余插件保持 fail-open（跳过自己）。

**`permissions` 声明**：`plugin.json` 可用 `"permissions": ["fs:read"]` 之类声明插件需要的宿主能力。当前**仅作声明与展示，运行期不做拦截**——第三方代码仍在宿主进程内 `exec_module`，真正隔离需要独立进程，属未做的边界。


### 8.5 matcher 并发/慢 key 旁路策略（model_matcher）

`model_matcher` 提供了一个默认关闭的保守策略，用于缓解单 key 拥塞：

- `enable_inflight_bypass=false`（默认）时，保持原有选 key 行为不变。
- 开启后，在 `on_key_selected` 阶段检查当前 key 的 in-flight 状态：
  - 当并发数 `>= max_inflight_per_key`（默认 `3`）时触发旁路；
  - 或最老 in-flight 请求时长 `>= slow_inflight_threshold_sec`（默认 `8` 秒）时触发旁路。
- 触发后尝试改选其他可用 key；若无可替代 key，则继续使用当前 key（不硬失败）。
- 旁路选候选时会排除 proxy 转发主循环中已尝试失败的 key（`proxy.tried_aliases`），
  避免反复选中已失败的 key 导致主循环空转、请求长时间挂起。
- in-flight 计数在 `on_key_selected` 增加，在 `on_response` 按 `response.key_alias` 回收，形成闭环。
- 旁路触发但无替代候选时，直接使用当前 key 且**不再递增**该 key 的 in-flight 计数（也不登记回收配对），
  避免慢请求把计数永久推高，导致该 key 被持续误判为拥塞、又无替代可切（表现为“没有可用的 API key”）。

该策略的设计目标是“只在明显拥塞时轻量旁路”，避免对现有流量分配造成激进扰动。

## 九、与 server.py 集成

### 9.1 改动点

```python
# server.py

from .plugins.plugin_manager import PluginManager

# lifespan 中：
plugin_manager = PluginManager()
await plugin_manager.load_all(app)
app.state.plugin_manager = plugin_manager

# 新增插件管理 API
@app.post("/api/plugins/upload")
async def upload_plugin(file: UploadFile, request: Request):
    """上传 .zip 插件包，服务端自动解压到 ~/.akm/plugins/"""
    pm = request.app.state.plugin_manager
    return await pm.install_plugin(file)

@app.get("/api/plugins")
async def list_plugins(request: Request):
    """返回已加载插件列表（含启用/禁用状态）"""
    return request.app.state.plugin_manager.get_plugin_list()

@app.post("/api/plugins/{name}/enable")
@app.post("/api/plugins/{name}/disable")
async def toggle_plugin(name: str, request: Request):
    """启用/禁用插件（required 插件不可禁用），热生效 on_load/on_unload"""
    return await request.app.state.plugin_manager.toggle_plugin(name, enable=..., hot=True)

@app.get("/api/plugin-menu")
async def plugin_menu(request: Request):
    return request.app.state.plugin_manager.get_menu()

# 插件市场（GitHub Release + 索引）
@app.get("/api/plugin-market")
async def plugin_market(request: Request):
    """返回插件市场列表：拉取仓库 main 分支 plugins/plugins.json 索引
    （raw.githubusercontent.com 直连，带约 5 分钟内存缓存），每项含本地安装
    状态 installed / installed_version / has_update（仅第三方来源可更新）。"""
    return await request.app.state.plugin_manager.fetch_market_plugins()

@app.post("/api/plugin-market/{name}/install")
async def plugin_market_install(name: str, request: Request):
    """从市场索引的 zip_url 下载插件 zip，校验 sha256 后解压覆盖
    ~/.akm/plugins/{name}/。已加载的第三方插件覆盖后提示重启生效；全新插件
    即时加载。下载过程中通过 /api/plugin-market/progress 暴露安装进度。"""
    return await request.app.state.plugin_manager.install_market_plugin(name)

@app.get("/api/plugin-market/progress")
async def plugin_market_progress(name: str, request: Request):
    """查询插件市场安装/更新进度：进行中返回 {active, total, done, message}，
    前端轮询用于展示进度条；无进行中任务时返回 {active: false}。"""
    return request.app.state.plugin_manager.get_market_install_progress(name)

# 新增插件配置 API
@app.get("/api/plugin-config/{name}")
async def plugin_get_config(name: str, request: Request):
    return request.app.state.plugin_manager.get_config(name)

@app.post("/api/plugin-config/{name}")
async def plugin_save_config(name: str, request: Request):
    body = await request.json()
    request.app.state.plugin_manager.set_config(name, body)
    return {"ok": True}

# 插件元数据（含 settings schema，供设置页渲染表单）
@app.get("/api/plugin-metas")
async def plugin_metas(request: Request):
    return request.app.state.plugin_manager.get_plugin_metas()

# proxy 入口：为每次转发创建 RequestContext，全生命周期共享
from akm.plugins.context import RequestContext

ctx = RequestContext(body, api_path=api_path, client_user_agent=ua)
ctx = await pm.run_hook("on_request", ctx=ctx)
if ctx.is_block:
    return block_response(ctx.action)

# 选 Key 后
ctx.key = selected_key
ctx = await pm.run_hook("on_key_selected", ctx=ctx)
if ctx.is_skip_key:
    ...  # 排除当前 key 后重选

# 上游错误
action = await pm.run_hook(
    "on_upstream_error", ctx=ctx,
    status_code=status, error_type=etype, attempt=n, key=ctx.key,
)

# 每次尝试结束
ctx.response = meta  # 结构化元信息（可含 response_body）
ctx = await pm.run_hook("on_response", ctx=ctx)

# 发往上游前剥离本地字段
forwardable = ctx.forwardable_request()

# 流式成功返回：回传 request_context 供 server 做 bag 还原
return {
    "stream": True,
    "request_context": ctx,
    "local_request": ctx.request,  # 兼容旧字段
    ...
}

# run_hook：共享同一 ctx；on_upstream_error 返回动作字符串，其余返回 ctx
async def run_hook(self, hook: str, ctx: RequestContext | None = None, **kwargs):
    """按 priority 从小到大依次执行，共享 RequestContext"""
    ...
    return upstream_action if hook == "on_upstream_error" else ctx
```

### 9.2 前端集成

**菜单**：sidebar 调用 `/api/plugin-menu`，动态插入插件入口：

```javascript
fetch('/api/plugin-menu')
    .then(res => res.json())
    .then(items => items.forEach(item => sidebar.add(item)));
```

**设置页**：全局设置页调用 `/api/plugin-metas`，遍历每个插件的 `settings` 数组，按 schema 自动渲染表单（number→数字输入、boolean→开关、select→下拉、text→多行文本）。修改后 POST 到 `/api/plugin-config/{name}` 保存。

```javascript
fetch('/api/plugin-metas')
    .then(res => res.json())
    .then(metas => {
        metas.forEach(meta => {
            if (meta.settings?.length) {
                renderPluginSettings(meta.name, meta.settings);
            }
        });
    });
```

### 9.3 插件页主题跟随（前端约定）

管理台支持主题切换（浅色 / 深色 / 跟随系统，见 `docs/design/web-components.md` 的「主题与配色 token」）。插件前端页面跑在 `/plugins/{name}` 的 iframe 里，**不继承**父页面的 CSS 变量，因此主题必须由插件页自己跟随。**这是 `app` 类插件的强制要求**：任何自带 `views/` 页面或独立站点的插件都要接，否则用户在浅色模式下会看到一块深色孤岛。

#### 9.3.1 三条同步通道（缺一不可）

插件页拿到「当前该用哪套配色」有三条来源，分别覆盖不同时机：

| 通道 | 时机 | 做法 |
|---|---|---|
| `localStorage['akm.theme']` | 页面首次加载、同源标签页切换 | 读键，取值 `dark` / `light` / `system`（缺失按 `dark`） |
| `postMessage({type:'akm:theme'})` | 管理台切主题、iframe 加载完成 | 宿主 `plugin_host.html` 在 `load` 与 `akm:theme` 事件时各推一次 |
| `storage` 事件 | 同源其它标签页改了主题 | 监听 `event.key === 'akm.theme'` 重新读键 |

`system` 还需监听 `matchMedia('(prefers-color-scheme: light)')` 的 `change`，在系统外观变化时重新解析。

#### 9.3.2 可复制的最小实现

把下面这段放进插件页 `<head>` 的**最前面**（在 `<style>` 与任何框架脚本之前），保证首帧就是正确配色、不会先闪深色再跳浅色：

```html
<script>
  /* 主题跟随管理台：与宿主同源，直接读同一个 localStorage 键（akm.theme），
     在首次绘制前把 data-theme 落到 <html>，避免闪色。 */
  (function () {
    var KEY = 'akm.theme';
    var stored = 'dark';
    try { stored = localStorage.getItem(KEY) || 'dark'; } catch (e) {}

    function resolved() {
      if (stored !== 'system') return stored;
      return (window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches)
        ? 'light' : 'dark';
    }
    function apply() {
      var v = resolved();
      document.documentElement.setAttribute('data-theme', v);
      document.documentElement.style.colorScheme = v;
    }
    window.__akmPluginTheme = {
      get: function () { return stored; },
      set: function (v) { stored = (v === 'light' || v === 'system') ? v : 'dark'; apply(); },
      apply: apply
    };
    apply();
    // 通道三：同源其它标签页改了主题
    window.addEventListener('storage', function (e) {
      if (e && e.key && e.key !== KEY) return;
      try { stored = localStorage.getItem(KEY) || 'dark'; } catch (err) {}
      apply();
    });
    // 通道二：宿主 postMessage
    window.addEventListener('message', function (e) {
      var d = e && e.data;
      if (d && d.type === 'akm:theme') window.__akmPluginTheme.set(d.theme);
    });
    // system 模式下跟随系统外观变化
    if (window.matchMedia) {
      var mq = window.matchMedia('(prefers-color-scheme: light)');
      var onChange = function () { if (stored === 'system') apply(); };
      if (mq.addEventListener) mq.addEventListener('change', onChange);
      else if (mq.addListener) mq.addListener(onChange);
    }
  })();
</script>
```

样式侧只用 CSS 变量，**页面里不写死颜色**：

```css
/* 深色为默认，浅色只覆盖变量，不改结构 */
:root {
  color-scheme: dark;
  --bg: #1e1e2e;
  --surface: #262637;
  --border: #33334d;
  --text: #e5e7eb;
  --muted: #9ca3af;
  --accent: #818cf8;
}
html[data-theme="light"] {
  color-scheme: light;
  --bg: #f4f5f8;
  --surface: #ffffff;
  --border: #e5e7eb;
  --text: #111827;
  --muted: #6b7280;
  --accent: #4f46e5;   /* 浅色下压到 600 档，保证对比度 */
}
```

#### 9.3.3 验收清单

接完后按这五条自查（全部通过才算兼容）：

1. 管理台切到浅色 → 插件页**不刷新**即变浅色（走 `postMessage`）。
2. 插件页被直接打开（不经过 iframe）→ 仍按 `localStorage` 正确显示。
3. 选择「跟随系统」后改 macOS 外观 → 插件页跟着变。
4. 浅色下刷新页面 → **不出现深色闪帧**（首帧脚本生效）。
5. 浅色下正文、辅助文字、边框、徽标都能看清（正文对比度 ≥ 4.5，参考管理台 `--c-gray-600` 的取值）。

#### 9.3.4 当前兼容状态（v0.1.57）

逐个核对仓库内全部插件的 `views/` 与 `dist/`：

| 插件 | 类型 | 主题接入 | 说明 |
|---|---|---|---|
| `markdown_kb` | 有菜单 app | 已兼容 | 三条通道齐全，含浅色 token 覆盖与首帧脚本 |
| `dafeiyu` | 有菜单 app | 已兼容 | 同上 |
| `prompt_booster` | 有菜单 app | 已兼容 | v0.1.57 补齐：首帧主题脚本 + 浅色 token 覆盖，原先写死的语义色抽成变量 |
| `agent_chat` | 无菜单 app（构建产物） | **部分接入** | `dist/index.html` 只按 `prefers-color-scheme` 判断，不读 `akm.theme`，管理台选浅色时聊天页仍按系统外观走 |
| 其余 20 个插件 | 纯 hook，无前端界面 | 不适用 | 无需处理 |

> `agent_chat` 是当前唯一已知未完全兼容项（其产物由独立前端仓库构建，需在该仓库接 `akm.theme` 后重新构建）。新插件提交前请对照 9.3.3 自查。

### 9.4 插件页使用管理台组件库（akm-ui.js）

插件页（`views/index.html`）可以通过宿主提供的 `/plugins/{name}/raw` 直接使用管理台的全部自定义组件，**不需要自己写 `<script src>`、也不需要构建步骤**。

#### 9.4.1 注入方式

宿主在返回 `/plugins/{name}/raw` 时，会在 `</head>` 之前插入一行（带当前内核版本号，自动跟随升级）：

```html
<!-- akm-plugin-host-assets --><script src="/static/akm-ui.js?v=0.1.57"></script>
```

为什么由宿主注入而不是插件自己引：插件页是纯静态 HTML，没有模板引擎可用，**没法带版本号做缓存击穿**；硬编码版本号又会随 AKM 升级而漂移，用户升级后可能一直命中旧缓存。

实现见 `akm/server.py` 的 `_inject_plugin_host_assets()`：按标记注释判重（幂等）、没有 `</head>` 时插到文档最前、读取失败时退回原始文件直传，保证注入出问题也不会让插件页打不开。

#### 9.4.2 可直接使用的组件

| 组件 | 用途 |
|---|---|
| `akm-modal` | 居中弹窗（自带 `role="dialog"`、焦点移入/归还、背景 `inert`） |
| `akm-drawer` | 右侧抽屉，无障碍行为同 `akm-modal` |
| `akm-combobox` | 可搜索下拉，替代原生 `<select>` |
| `akm-switch` | 开关 |
| `akm-range-tabs` | 分段按钮 |
| `akm-pagination` | 分页 |
| `akm-empty-state` | 空态 |
| `akm-tooltip` | 悬浮提示 |
| `window.akmNotify(cfg)` | 右上角通知（`update(id, patch)` / `close(id)`，支持进度条） |

#### 9.4.3 注意事项

1. **不要用原生 `alert` / `confirm` / `prompt`**：它们由系统绘制，样式不受页面控制，与深浅色主题割裂，而且会阻塞整个页面。确认操作用 `akm-modal`，提示用 `window.akmNotify`。
2. **优先用 `akm-combobox` 而不是 `<select>`**：原生下拉的弹出层同样由系统绘制，浅色主题下会出现截图里那种灰底高亮的系统样式。
3. **Tailwind utilities 在插件页不完整**：插件页通常只引入 `/static/tailwindcss.js` 的 preflight，没有生成 utilities（`px-3` / `text-sm` / `bg-surface-hover` 这类类名不存在）。`akm-ui.js` 内部已对关键组件（如 combobox 菜单）做了不依赖 Tailwind 的内联样式与注入样式兜底；但**自己的页面样式不要指望 Tailwind 类生效**，用自带 CSS。
4. **`<style>` 与 Tailwind preflight 的顺序**：preflight 会把 `textarea` / `input` 等的 `padding`、`margin` 归零，且它在本页 `<style>` 之后加载。表单控件样式请用「元素 + id」这类更高特异性选择器（例：`textarea#prompt-text`），否则 `padding` 会被静默覆盖成 0。

## 十、插件开发示例

### 10.1 有菜单插件：模型映射（操作数据库）

补充说明：当前 `model_matcher` 采用配置项 `aliases` 做轻量映射，格式为 `old=new` 的逗号分隔串，仅支持显式映射。实现时应仅在请求命中显式别名时改写 `model`，未命中时保留原始模型名继续参与后续 key 匹配。

**plugins/model_mapper/plugin.json**
```json
{
    "name": "model_mapper",
    "has_menu": true,
    "version": "1.0.0",
    "description": "模型名称映射",
    "menu": { "title": "模型映射", "icon": "swap", "order": 10 },
    "routes_prefix": "/api/mapper"
}
```

**plugins/model_mapper/index.py**
```python
from plugins.base import PluginBase

class Plugin(PluginBase):
    """模型映射插件"""

    def __init__(self):
        super().__init__()
        # 定义路由
        self.router.add_api_route("/list", self.list_mappings)
        self.router.add_api_route("/add", self.add_mapping, methods=["POST"])

    async def on_load(self):
        """插件加载时初始化数据库表"""
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS model_mappings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                original TEXT NOT NULL,
                mapped TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        self.db.commit()
        self.logger.info("映射表初始化完成")

    async def list_mappings(self):
        rows = self.db.execute("SELECT original, mapped FROM model_mappings").fetchall()
        return {"mappings": [{"original": r[0], "mapped": r[1]} for r in rows]}

    async def add_mapping(self, original: str, mapped: str):
        self.db.execute(
            "INSERT INTO model_mappings (original, mapped) VALUES (?, ?)",
            (original, mapped)
        )
        self.db.commit()
        return {"status": "ok", "original": original, "mapped": mapped}
```

**plugins/model_mapper/views/index.html**
```html
<!DOCTYPE html>
<html>
<head>
    <title>模型映射</title>
    <link rel="stylesheet" href="/plugins/model_mapper/static/style.css">
</head>
<body>
    <h1>模型映射配置</h1>
    <div id="app"></div>
    <script src="/plugins/model_mapper/static/app.js"></script>
</body>
</html>
```

### 10.2 无菜单插件：请求日志（hook + 配置）

**plugins/request_logger/plugin.json**
```json
{
    "name": "request_logger",
    "has_menu": false,
    "version": "1.0.0",
    "description": "增强请求日志",
    "routes_prefix": "/api/logger",
    "hooks": { "on_request": true, "on_response": true },
    "settings": [
        {
            "key": "max_retries",
            "label": "最大重试次数",
            "type": "number",
            "default": 3,
            "min": 1,
            "max": 10
        },
        {
            "key": "enable_stats",
            "label": "启用统计",
            "type": "boolean",
            "default": true
        }
    ]
}
```

**plugins/request_logger/index.py**
```python
from datetime import datetime
from akm.plugins import PluginBase

class Plugin(PluginBase):
    """请求日志插件 — 通过 hook 拦截请求/响应"""

    def __init__(self):
        super().__init__()
        self._start_times = {}  # id(ctx) → 开始时间

    async def on_request(self, ctx):
        if self.config.get("enable_stats"):
            self._start_times[id(ctx)] = datetime.now()
            self.logger.info(f"→ model={ctx.model} path={ctx.api_path}")

    async def on_response(self, ctx):
        if self.config.get("enable_stats"):
            start = self._start_times.pop(id(ctx), None)
            if start:
                elapsed = (datetime.now() - start).total_seconds()
                self.logger.info(f"← {ctx.api_path} ({elapsed:.2f}s)")
```

## 十一、安全考虑

- 插件代码在 akm 进程中运行，拥有完整权限（包括数据库），仅应由信任的开发者编写
- `plugin.json` 中不包含可执行代码
- 上传安装包的插件名只能包含字母、数字、下划线和连字符；归档最多 20MB、500 个成员、解压后总量最多 100MB，非法路径或超出预算会在写入插件目录前被拒绝
- 插件市场拉取同样受安全名称校验约束（`_is_valid_plugin_name`），插件 zip 总大小最多 30MB，且经 `sha256` 完整性校验后才解压；zip 成员路径先经 `_validate_plugin_archive` 校验（非法路径、过多成员、超大解压总量会被拒绝）。数据来源固定为 `nkHub/akm` 仓库 main 分支 `plugins/plugins.json` 索引指向的 GitHub Release zip，写入路径被限制在 `~/.akm/plugins/{name}/` 内
- `PluginBase` 中的数据库访问为共享连接，插件需自行管理事务和锁
- 插件加载失败时打印警告但不阻止 akm 启动
- hook 执行异常被捕获，不影响请求正常流程

## 十二、内置插件功能与配置说明

各插件（含内置与项目本地）按 `filter → converter → post → handler → app` 顺序参与请求处理，同类再按优先级/名称排列；任一类插件无实际匹配项时不占位。插件列表页按该顺序展示，宽屏下一行 2 个卡片。

### 12.1 通用行为

- 启用、禁用、安装与删除默认**热生效**（调用 `on_load` / `on_unload`，hook 与菜单即时切换）；第三方插件从市场更新时同样热重载即时生效（先卸载旧实例并拆除旧路由，再加载磁盘新代码并 `on_load`）；手工修改已加载插件的源码后，可通过通用热重载入口（管理台「重载」按钮、`POST /api/plugins/{name}/reload`、`akm plugin reload <名称>`）即时生效，无需重启，详见 7.2 节「手工更新源码后热重载」。
- 每个插件实例拥有独立的 `config`；`on_load` 返回 `False` 或抛出异常时，插件保持未就绪，不会进入 Hook 管道，单个插件导入或初始化失败只会跳过该插件。残留的 API、插件页面和静态资源会按未就绪状态返回 503。
- 管理台保存配置后会替换 `self.config` 并同步调用 `on_config_changed(old_config, new_config)`，缓存配置值的插件应在该回调中刷新自身状态。
- `error_handler`、`model_matcher` 首次加载默认开启；已保存的插件启停状态优先，显式关闭后不会因升级自动重新启用。两者已从内置改为项目本地插件（`builtin: false`），`required` 亦改为 `false`，用户可自由禁用，key 选择由内核 `key_pool` 完成不受影响。
- 当前版本不做“上游可逆加密”；如果上游没有对应解密协议，直接发送密文会让模型只能看到密文内容。

### 12.2 on_response 生命周期

`proxy` 已补充 `on_response` 生命周期事件：每次上游尝试结束（成功/失败）都会向插件发送结构化元信息（如 `phase`、`status_code`、`key_alias`、`latency_ms`、`action`），用于审计增强与并发状态回收。

### 12.3 model_matcher

`model_matcher` 新增可配置的并发/慢 key 旁路策略（默认关闭，保守模式）：

- `enable_inflight_bypass`：是否启用拥塞旁路（默认 `false`）
- `max_inflight_per_key`：单 key 并发阈值（默认 `3`）

`model_matcher` 的 `aliases` 配置仅支持显式映射（如 `gpt-4=gpt-4.1`），用于在请求进入转发链路前直接替换 `model`。未命中显式映射时，请求会保留原始模型名继续做 key 匹配。

Key 的 `对外名>上游名` 则在选定最终 Key 后才作用于出站请求，不改写路由上下文。两者叠加时，全局别名的目标和 `fallback_router` 的备用模型都应填写可路由的对外名，而不是仅存在于 `>` 右侧的上游名。按模型名匹配的请求插件同样使用其钩子当时看到的路由名；读取上游请求或响应内容的插件可能看到真实模型名。
- `slow_inflight_threshold_sec`：最老 in-flight 慢请求阈值秒数（默认 `8`）

可选开启“智能旁路”（同样默认关闭），在触发拥塞旁路后对多个候选 key 进行健康打分择优：

- `enable_smart_bypass`：启用健康分择优（默认 `false`）
- `smart_bypass_candidate_pool`：候选评估数量（默认 `4`）
- `smart_bypass_min_improve`：最小改善阈值（默认 `0.15`）
- `smart_bypass_error_cooldown_sec`：错误冷却惩罚窗口（默认 `15` 秒）

开启后，仅在当前 key 明显拥塞时尝试旁路到其他可用 key；若无替代 key 则自动回退当前 key，不会额外硬失败。回退时**不再递增**该 key 的 in-flight 计数，避免慢请求把计数永久推高、造成拥塞误判累积（表现为“没有可用的 API key”）。

### 12.4 usage_quota_guard / key_source_guard / fallback_router / data_filter_guard

`usage_quota_guard`、`key_source_guard` 与 `fallback_router` 均为默认关闭的项目本地插件。

- `usage_quota_guard` 只维护当前 AKM 进程内的固定窗口统计，服务重启后窗口重新开始；其 Token 计数仅使用上游响应中可解析的 usage，不能替代供应商侧账单额度。
- `key_source_guard` 通过 `bindings_json` 配置 `[{"key_alias":"my-key","client_patterns":["CodexCLI/*"]}]`：只有规则中列出的 Key 受限，`client_patterns` 按原始客户端 `User-Agent` 的 glob 匹配；不匹配时跳过该 Key 并继续选 Key，全部候选被跳过时返回 429。该来源标识适用于区分可信客户端，不可替代网络层身份认证。
- `fallback_router` 通过每行 `source_model=>fallback_model` 配置显式降级规则，命中配置的状态码或网络错误后重新匹配目标模型的 Key，并用单请求历史限制防止循环。
- `data_filter_guard` 也默认关闭；若旧配置已保存其内部“启用过滤”但缺少插件总开关，启动时会自动迁移为实际启用。settings 默认已并入原安全/代码敏感规则（配置页不再展示模板按钮与独立「代码敏感」配置）：`regex_rules` 含邮箱/手机号以及原代码敏感分组（LLM Key、VCS Token、云厂商密钥、ChatOps、JWT/Bearer、私钥头、数据库连接串、凭据赋值等），命中后统一可逆占位符；`response_block_patterns` 含命令执行 + 提示词注入话术（`response_rule_actions` 对注入类多为 warn、dump secrets 为 block）；敏感字段统一可逆占位符，已移除 `redact_replacement`。

插件配置弹窗使用结构化行编辑器维护 `keyword_rules` / `regex_rules`（每行一条，正则可选 `#@标签`）；请求侧默认扫描 `messages[].content`（含 content blocks）、`input`、`instructions`、`system` 与 `messages[].tool_calls[].function.arguments`；非流式响应安全扫描覆盖 Chat / Responses / Anthropic Messages 可见文本。

流式响应拦截启用后对齐换回截流的字段级滑动窗口：SSE 只扫 `content` / `text` / `delta` 等可见字段，边 yield 边扫，窗口长度由 `stream_guard_cache_chars`（默认 2048）约束；命中 block/mask 均中断输出（流式 mask 退化为 block，不再做整段完整缓冲）。可逆占位符格式为 `<AKM-SEC:tag@seq:hash/>`，仅在确有文本替换时把 reverse map 写入请求级 `RequestContext.bag['data_filter_guard.reverse_map']`（不再塞进 request body）；流式响应由 proxy 回传 `request_context`（及兼容字段 `local_request`）给 server，在 yield 前按 bag 做增量还原：SSE 路径在 `delta.content` 等字段上跨帧截流换回（短 content 仅以 `<` 开头或结尾时缓冲；长 content 先换回再截尾），纯文本路径保留半截前缀缓冲。响应还原同时兼容 JSON 转义斜杠（`\/>`）、中文标签规整为 `t`+指纹，以及模型轻微改写 tag 后按 6 位内容指纹的宽松匹配（流式闭合也支持省略 `/` 的 `>` 形态）。

### 12.5 webhook_notifier / prompt_profiles

`webhook_notifier` 默认关闭，支持两条互不阻塞的告警通道：① 可选 HTTP Webhook（generic / 飞书 / 企业微信 / Slack）；② 可选原生 App 系统通知（`app_notifications`，默认开，兼容旧键 `browser_notifications`）。App 通道经菜单栏注入的 `PluginBase.notify`（`rumps.notification`）弹出 macOS 系统通知，无需打开管理台页面；纯 `uvicorn` 启动时无宿主则仅写进程内最近事件缓冲。也可 `GET /api/webhook-notifier/status`、`GET /recent` 查看快照。Webhook 与 App 通知共用事件分类与冷却去重；Webhook 另限待发送任务数，超时或故障不会拖慢转发。未配置 `webhook_url` 时仍可只开 App 通知；无人值守跨机告警请配置 Webhook。它也会在健康监护的审计队列丢弃计数增长时发出一次告警。

`prompt_profiles` 默认关闭，使用 `profiles_json` 配置 JSON 数组；每项可通过 `models`（glob）、`api_paths` 和 `client_patterns` 过滤，并按数组顺序叠加 `prompt`。Responses 请求写入 `instructions`，Anthropic Messages 请求写入顶层 `system`，Chat 请求插入 system 消息。若仍启用旧的 `prompt_booster`，两者都会注入提示词，应只保留一套有意配置的规则。

### 12.6 frontend_static_server

`frontend_static_server` 是默认关闭的项目本地应用插件。启用后在插件配置中填写 Vue/React 打包后的 `dist` 或 `build` 目录，并将 `route_prefix` 设为站点访问路径（默认 `/web`，例如 `/console`）。插件会直接返回目录中的 JS、CSS、图片等真实文件；可选的 `static_dir` 可指定构建目录外的资源目录，并映射到 `<route_prefix>/static`，例如 `/web/static/logo.png`。开启 `spa_fallback`（默认）时，未知的无扩展名路径会返回 `index.html`，用于 Vue Router / React Router 的 History 模式。缺失的带扩展名资源仍返回 404。插件管理页会在成功挂载且启用时显示站点新标签页跳转箭头。为避免覆盖核心服务，不能使用 `/`、`/api`、`/v1`、`/admin`、`/health` 或 `/debug` 及其子路径。修改构建目录、独立静态资源目录或访问路径后需要重启服务；在重启前，跳转箭头仍指向当前已挂载的旧路径。若前端构建工具配置了绝对资源路径，还应将其 `base` / `homepage` 设置为同一挂载路径。

### 12.7 tool_policy_guard / mcp_tool_gateway / response_schema_guard / provider_health_probe

`tool_policy_guard` 默认关闭，覆盖 Chat/Responses 的工具声明和客户端续接中已存在的工具调用参数，可配置白名单、黑名单与危险参数正则。它保护进入模型代理的工具协议，不能替代客户端本机的工具执行沙箱。

`mcp_tool_gateway` 默认关闭，用 `tools_json` 注册本地 HTTP 工具（仅 http/https，默认可调用 host 为 `127.0.0.1`/`localhost`），可选把工具注入请求 `tools` 或剥离未注册声明，并提供 `GET /api/mcp-tools/status`、`GET /api/mcp-tools/list`、`POST /api/mcp-tools/call`；它不自动执行模型返回的 tool_calls 续接，与 `tool_policy_guard` 互补。

`response_schema_guard` 默认关闭，仅在请求显式声明 `json_object` 或 `json_schema` 时校验非流式响应，支持 JSON 合法性以及 `type`、`required`、`properties`、`items`、`enum` 等常用 Schema 子集。

`provider_health_probe` 默认关闭，提供 `GET /api/provider-health/status` 与 `POST /api/provider-health/probe`；后者可提交 `aliases`、`include_inactive`、`allow_protocol_fallback`，结果不会包含 API Key、上游 URL 或响应正文。

### 12.8 budget_gate（费用估算）

费用估算已并入核心（不再使用 `cost_tracker` 插件）：设置页可开关 `cost_stats_enabled` 并编辑 `cost_pricing_table`（仅 `model=输入/输入缓存/输出`，每 1M tokens，固定美元）。开启后 `GET /api/stats` 与首页在「总请求」左侧以 `$金额` 显示总费用，每日用量增加费用列；同时按 Key/按模型表格列切换为「名称/请求次数/Token 总用量/费用」，费用列图标悬停可查看输入未命中缓存（含缓存写入）、输入缓存命中、输出三者的 Token 数与价格明细（各 bucket 的 `cost_detail` 字段，三部分价格之和与总费用一致）；审计页会在状态前显示每条请求的估算费用。计费口径与 token 统计同源。估算值不能替代供应商账单。

项目本地 `budget_gate` 可基于同一单价口径做进程内日预算/滚动预算硬闸门（默认关闭）：`GET /api/budget-gate/status`、`POST /api/budget-gate/reset`；超预算在入口阻断，重启后计数清零。

### 12.9 header_toolkit（客户端请求头变换）

`header_toolkit` 是默认关闭的项目本地 filter 插件，作用在 `on_request`：读取 `ctx.client_headers` 快照，按 `rules_json` 规则（`rename` / `copy` / `set` / `add_if_missing` / `prefix` / `suffix`，可加 `match_client` UA 过滤）变换后写入上游请求头。`from_header` 支持逗号分隔多候选源（如 `x-opencode-session, session-id, x-session-id`），按顺序取第一个存在且非空的值，便于不同客户端统一映射。规则要求源存在与值非空，全部候选源缺失时单条 no-op；同一目标头多规则按声明顺序串行叠加。

- 客户端头**必须来自真实客户端入口**：只有 `server.py` 公开端点（`/v1/*`）才在 `forward_request(...)` 透传 `client_headers=dict(request.headers)`；agent_runtime 内部子请求 / flow 引擎不携带（空 dict），插件自动跳过。内核 `RequestContext` 构造时统一把键转小写、值字符串化，源匹配因此天然大小写不敏感，插件不要依赖头键原始大小写。
- **与原生透传叠加而非互斥**：转发层合并顺序为「插件覆写 > 原生透传 > 默认头」。开启 `use_native_user_agent` 时客户端业务头先整体透传保留（codex 的 `x-oai-attestation` / `chatgpt-account-id` 等身份头不丢），插件在其上增量补写/覆写声明的头（如把会话 id 合成 `x-opencode-session`）；未开原生透传时插件单独生效。插件覆写优先于透传：同一头插件声明值覆盖透传值。
- 合并写前先按小写删除同名头再写入：httpx 对仅大小写不同的同名头会同时上送两条（如 `User-Agent` 与 `user-agent`），先删后写保证 `User-Agent` / `Content-Type` / `accept` 可被插件小写键原子替换；`authorization`、`host`、`content-length`、`connection`、`accept-encoding`、`transfer-encoding`、`upgrade` 始终受保护不可覆写。
- 配置项：`enabled`（布尔）+ `rules_json`（text，textarea 编辑）。规则 JSON 非法时跳过本次变换并告警，不影响请求。示例与 action 语义见 `plugins/header_toolkit/README.md`。
