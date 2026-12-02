# 打包与更新控制指南

## 一、版本号统一

各版本“改了什么”的说明统一归档在 [logs.md](logs.md)（新版本追加在最上方）；本节只规定版本号本身如何统一与同步。当前版本 **v0.1.57**。

### 发布前版本号校验（v0.1.57 起）

**每次发布前必须先跑校验，不能凭本地版本号直接发**：

```bash
./scripts/check_version.py app       # 应用
./scripts/check_version.py plugins   # 插件
```

它解决三类真实事故：**跳版本号**（线上 0.1.56、本地写成 0.1.70，用户端版本序列断层）、**版本倒挂**（本地低于等于线上，`version_greater(latest, current)` 恒为假，已安装用户收不到更新）、**插件重复发布**（同名 zip 被 `--clobber` 覆盖，`sha256` 变了但版本号没动）。判定规则与用法见「二、打包流程」的「1.5 校验版本号」。

**bump 级别按功能更新大小决定（人判断，脚本只建议）**：

| 改动性质 | 级别 | 示例 |
|---|---|---|
| 修 bug、小改动、文案 | patch（最后一段 +1） | 0.1.57 → 0.1.60 |
| 新增功能、行为/字段变化 | minor（中间段 +1，末段归零） | 0.1.57 → 0.2.0 |
| 不兼容改动 | major（第一段 +1） | 0.1.57 → 1.0.0 |

插件同理，但按单个插件的改动范围独立判断——**只有改动过的插件才需要 bump**，脚本用「插件目录是否在插件市场索引最后一次提交之后有改动」来区分「本次无需发布」与「改过但漏 bump」（后者判错）。

发版时需更新 `akm/__init__.py` 的 `__version__`（唯一版本源；`pyproject.toml` 已改为 `dynamic` 自动跟随，无需手改）、`uv.lock` 与 `README.md` 的版本号，并确认「二、打包流程」中「新增模板 / 静态文件必须登记」的清单自查通过（v0.1.50 起新增了 `akm/templates/pool.html`，需保留在 `setup.py` 的 `DATA_FILES` 中；v0.1.51 起新增运行时模块 `akm/secret_store.py`，已登记在 `setup.py` 的 `includes` 中；v0.1.52 起 `setup.py` 的 plist 增加桌面/文稿/下载目录用途声明、新增构建脚本 `scripts/make_signing_cert.sh`——脚本不是运行时资源、不进 `DATA_FILES`，两项改动均无新增模板 / 静态文件；v0.1.53 改动 `akm/agent_runtime/{loop,router,tools}.py`、`akm/config.py`、`akm/cleanup.py` 与文档（Agent 会话服务端落盘已移除，旧目录由更新维护流程清理），无新增模板 / 静态文件；`agent_chat` 插件包版本为 **0.1.19**，包含已重建的相对路径资源产物，续跑改为按 `tool_call_id` 回填占位 tool 消息；该序列随后续版本累积推进到 0.1.19，涵盖过程时间线、AG-UI 卡片与暗色适配、markdown 代码块语法高亮、挂起引导「立即发送 / 撤回输入框」等 chat 侧改动）；v0.1.54 修复连接池代理探测与 Key 连通性测试的代理路径，只改现有 Python 模块、测试与说明，无新增模板 / 静态文件；v0.1.55 修正 `logo.icns` 按 Apple 规范补足透明边距（仅替换图标文件）并统一侧边栏动态菜单 hover 样式（只改 `akm/server.py` 一处 class），无新增模板 / 静态文件；v0.1.56 统计页折线图迁移 ApexCharts，`setup.py` 的 `DATA_FILES` 新增 `akm/static/akm-chart.js` 与 `akm/static/apexcharts.min.js` 两个静态文件（无新增模板）；同一版本新增运行时数据文件 `akm/agent_runtime/render_schema.json`（`akm_render` 的组件 schema 真源），已登记在 `DATA_FILES` 的 `lib/python3.12/akm/agent_runtime` 目标下——这类非 Python 资源 py2app 不会按 import 关系收集，漏登记时打包后读不到文件，工具描述会退化成一句「渲染结构化卡片」，模型不知道该填哪些块；同一版本另含过程时间线改动：`akm/agent_runtime/loop.py` 的 `_sse_event` 统一注入 `ts` 毫秒时间戳（只增字段），chat 前端新增分组/文案/时间线三处模块并重建 `plugins/agent_chat/dist/`，无新增模板 / 静态文件；v0.1.56 起 `scripts/build_app.sh` 增加**打包环境守卫**：强制使用项目 `.venv` 解释器（断言 `sys.prefix` 指向 `.venv`），并在 py2app 之后断言包内 `fastapi` 版本与 venv 一致，不一致立即中止——起因是一次用 pyenv 全局解释器（fastapi 0.136.3）打包，而 `akm/plugins/plugin_manager.py` 需要 0.142+ 的 `routing._IncludedRouter`，打出「启动即 ImportError」的包；是否触及更新管理流程，按改动内容在本节或 [logs.md](logs.md) 中说明。v0.1.57 新增运行时模块 `akm/models_dev.py`，已登记在 `setup.py` 的 `includes`；同版本 `audit_logs` 增加 `response_model` / `model_mismatch` 两列、新增 `models_dev_providers` / `models_dev_models` / `models_dev_meta` 三张表，全部由 `akm/db.py` 的 `init_db` 在启动时 `CREATE TABLE IF NOT EXISTS` / `ALTER TABLE` 自动补齐，**老库无需手工迁移**；`akm-ui.js` 增加 `akm-combobox` 组件（已登记文件，无新增静态文件）；`plugins/agent_chat/dist` 按 `VITE_BASE='./' VITE_AKM_API_URL='' npm run build` 重建（前端改为请求 `/v1/models?capability=chat`），产物需同步 `ccs/plugins/agent_chat/dist` 与 `~/.akm/plugins/agent_chat/dist` 两处，自检 `grep -c 'akm-api' dist/assets/*.js` 为 0。

同一 v0.1.57 序列内另含两项改动，均**无新增模板 / 静态文件**：① Agent 审计覆盖面补齐——`akm/agent_runtime/tools.py` 为 `akm_render` 补一条工具调用级审计（`provider=akm`、`model=工具名`、token 为 0），`akm/agent_runtime/layout_agent.py` 增加可选 `on_attempt` 回调、`akm/agent_runtime/loop.py` 用它把后置布局小模型与上下文摘要写进审计，`akm/request_source.py` 新增 `layout` / `summary` / `tool` 三个来源映射（`audit_logs` 表结构不变，老库无需迁移）；② `akm_render` 新增 `flow` 流程图块，块白名单从 15 种收敛到 11 种（`render_schema.json` / `layout_schema.py` / `loop.py` 的 `_AGUI_SPEC` / 前端 `AGUIRenderer` 四处同步），并新增前端渲染组件 `chat/src/components/agui/flow-diagram.tsx`（自绘 SVG，无新增 npm 依赖）；`plugins/agent_chat/dist` 已按上述同一条构建命令重建并同步两处 `dist`，插件包版本仍为 **0.1.19**（本次未单独发插件包）。发布本版本前请按「二、打包流程」照常走一遍资源登记自查：这两项都只改已登记的 Python 模块与已存在的 `dist` 产物。

**Agent 工作区读写工具改造**只改 `akm/agent_runtime/{tools,loop,service}.py`、测试与文档，**无新增模板 / 静态文件**，`setup.py` 的 `DATA_FILES` 与 `includes` 均无需变更（本次没有新增运行时模块或非 Python 资源，`render_schema.json` 早已登记）。新增三个运行时配置项——`agent_write_requires_read`（默认 `true`）、`agent_sensitive_path_guard`（默认 `true`）、`agent_tool_audit_enabled`（默认 `true`），缺省即生效，不需要写进 config.json。**注意这次有对外行为变化**：① `akm_read_file` 成功返回从 JSON 改为「`[路径#TAG]` 头 + 行号纯文本 + footer」；② 其 `offset` 由 0-based 改为 1-based（与 `akm_edit_file` 的 `start_line` 统一）；③ 覆盖/编辑已存在文件默认要求先 `akm_read_file`；④ `akm_edit_file` 内容模式要求 `old_string` 唯一匹配（多处命中需补上下文或 `replace_all=true`）；⑤ 新增 `akm_move_file` / `akm_copy_file` 两个写工具。服务端自带的 Agent Loop 与 chat 前端不解析工具结果原文，无需改动；仅当有外部客户端自行 `json.loads` 这些工具结果时才需要同步调整。`uv.lock` 需随 `pyproject.toml` 的版本号刷新（依赖清单未变）。另**同版本重建了 `plugins/agent_chat/dist`**（前端协同改动：`resolveDeclaredTools` 声明 `akm_move_file`/`akm_copy_file` 并移除已下线的 `akm_xlsx`、内联 schema 对齐 1-based 行号与新参数、`TOOL_LABELS` 补两条文案、时间线摘要跳过 read 的 `[路径#TAG]` 头），产物需同步 `ccs/plugins/agent_chat/dist` 与 `~/.akm/plugins/agent_chat/dist` 两处；**插件市场版本仍为 0.1.19**，本次未 bump 也未跑 `scripts/publish_plugins.sh`（正式发版时再统一推进）。

**Agent 读写工具的回归修复**（同一版本内）只改 `akm/agent_runtime/tools.py`、`tests/test_agent_workspace_tools.py` 与文档，**无新增模板 / 静态文件**，`setup.py` 的 `DATA_FILES` 与 `includes` 均无需变更，无新增运行时配置项。对外行为变化仅三处、且都是修正：① `akm_read_file` 的 4 位 tag 改为**按磁盘原始字节**计算（此前 read 与 edit/write 校验用了两条不同口径，GB18030/GBK/Latin-1 文件永远校验不过），纯 UTF-8 文件的 tag **值会变**，但「读到的 tag 能用于下一次写」这个契约不变——如有外部客户端把旧 tag 缓存下来复用，需要重新读一次；② `akm_write_file` / `akm_edit_file` 结果新增 `encoding`（以及编码回退时的 `encoding_changed` / `notice`），按原文件编码写回，`write`/`edit` 不再把 GBK 文件转成 UTF-8；③ 含无法解码字节的文件 `edit` 会被拒绝（提示改用 `akm_write_file`），`write` 仍可整体覆盖。`akm_run_shell` 的 seatbelt profile 里工作区/家目录/`TMPDIR` 路径改为 `os.path.realpath`，并新增工作区内 `.env` / 私钥 / 证书的 `file-read-data` deny——若工作区就在 `TMPDIR` 或 `/tmp` 下，此前沙箱其实是「写不进 + 敏感文件读得到」，这个包是变严格了，行为变化属修复。`uv.lock` 需随 `pyproject.toml` 的版本号刷新（依赖清单未变）。**插件市场版本仍为 0.1.19**，本次未 bump、未跑 `scripts/publish_plugins.sh`，`plugins/agent_chat/dist` 无需重建（本轮无前端改动）。
同一 v0.1.57 内另含一处审计口径修复（**无新增模板 / 静态文件**，`setup.py` 的 `DATA_FILES` 与 `includes` 均无需变更，无新增运行时配置项）：`akm/proxy.py` 的**流式成功**返回字典补上 `latency_ms`（与 `attempts` 内该次尝试同一变量，口径为「发起上游请求 → 首字节到达」），`akm/templates/logs.html` 的延迟列与抽屉顶部在 `latency_ms <= 0` 时改显示 `-`。此前 agent 聊天与定时任务的审计记录 `latency_ms` 恒为 0（`akm/agent_runtime/loop.py` 取缺省值落库），导致日志页「延迟」列全部显示 0ms、且这些记录被延迟分位数与 Key 平均延迟的 `latency_ms > 0` 条件整段排除。`akm/templates/logs.html` 属**既有模板**、已在 `DATA_FILES` 中，无需登记新文件；`uv.lock` 未变动（版本号未 bump，仍为 v0.1.57）。**插件市场版本仍为 0.1.19**，本轮无前端插件改动。**已知边界**：历史记录已按 0 落库、重启后新请求才正确；如需回填可自行按 `attempts` 里的首条成功耗时更新（本次未自动执行）。
同一 v0.1.57 内另含 **chat 前端改动**（`flow-diagram.tsx` 的流程图布局修复），因此本轮**需要重建并同步 `plugins/agent_chat/dist`**：tag label 避让改为「上下候选 + 夹在画布内」（此前只向上挪、无上界，回向边标签会被推到 `y<0` 直接被 viewBox 裁掉），以及 LR 布局的跨列边改走行间通道绕行（不再横穿中间节点）；同版本第二轮又修了**分组图的坐标系错位**——原 `shiftForGroups` 在布局算完之后才统一下移节点，导致分组框包围盒、跨列绕行通道、总高度全都停在旧坐标系里差 16px（分组框底边被顶出画布裁掉、绕行通道连同标签一起落到画布下方），现改为把偏移并入布局起点，并为最后一行下方的绕行通道预留底部空间。构建命令与以往一致——在 chat 仓库执行 `VITE_BASE='./' VITE_AKM_API_URL='' npm run build`，产物 `index-Cx7glVKs.js` / `index-pL4kcZI7.css`，需同步 `ccs/plugins/agent_chat/dist` 与 `~/.akm/plugins/agent_chat/dist` 两处（`diff -rq` 校验一致），自检 `grep -c 'akm-api' dist/assets/*.js` 为 0。本次**无新增模板 / 静态文件**，`setup.py` 的 `DATA_FILES` 与 `includes` 均无需变更（只是替换既有 dist 产物），无新增运行时配置项。**插件市场版本仍为 0.1.19**：本轮未 bump `plugins/agent_chat/plugin.json`、未跑 `scripts/publish_plugins.sh`，正式发版时再统一推进。

同一 v0.1.57 内另含**工具按需加载**（`akm/agent_runtime/{loop,tools}.py` + `akm/config.py` + 测试 + 文档）：新增 `agent_tool_gateway_enabled`（默认 `true`）与 `agent_tool_gateway_threshold`（默认 `10`，夹紧 `[1,100]`）两个运行时配置项，缺省即生效、不写进 `config.json` 也可用；**无新增模板 / 静态文件**，`setup.py` 的 `DATA_FILES` 与 `includes` 均无需变更。**这是默认开启的对外行为变化**：可下发的服务端工具数超过阈值时，长尾工具不再逐轮下发，而是折叠成 `akm_list_tools` + `akm_call_tool` 两个网关工具，因此 SSE 的 `tool_call` / `tool_result` 事件多一个 `inner_name` 字段、`data.name` 会变成 `akm_call_tool`。服务端自带的 Agent Loop 与 chat 前端不解析工具名做业务判断，**无需重建 `plugins/agent_chat/dist`**；但外部客户端若按 `tool_call.name` 做白名单或展示映射，需要改读 `inner_name`，或直接把 `agent_tool_gateway_enabled` 设为 `false`。`uv.lock` 未变动（版本号未 bump，仍为 v0.1.57）。**插件市场版本仍为 0.1.19**：本轮未 bump 插件包、未跑 `scripts/publish_plugins.sh`。

同一 v0.1.57 内另有一次**纯构建轮（本地重打包 + 两个前端插件产物重建）**：`akm/` 下无代码改动、`akm/__init__.py` / `pyproject.toml` / 各 `plugin.json` 版本号均未变，`setup.py` 的 `DATA_FILES` 与 `includes` 均无需变更、无新增运行时配置项。① `./scripts/build_app.sh` 重打 `dist/AI Key Manager.app`（0.1.57，venv 与 `fastapi 0.139.2` 断言通过、`codesign --verify --deep --strict` OK、`tinyaes` 已补入），本机由 **0.1.54** 替换为 0.1.57 并重启。② 前端源码在**仓库同级** `../chat` 与 `../tools`（不在本仓库内，`plugins/*/dist` 被 `.gitignore` 忽略）：`agent_chat` 用 `VITE_BASE='./' VITE_AKM_API_URL='' npm run build` 产出 `index-BLvX8DPn.js` / `index-pL4kcZI7.css`（自检 `grep -c 'akm-api'` 为 0、含 `inner_name` 与 `capability`，旧产物 `index-o3e1tKxb.js` 不具备这些改动）；`agent-tools` 用 `VITE_BASE='./' npm run build` 产出 `index-kdIieJgn.js` / `index-BYjX34-f.css`（旧 `index-Dr-fqaBx.js`）。两份产物各同步「仓库 `plugins/*/dist`」与「`~/.akm/plugins/*/dist`」两处并 `diff -rq` 校验一致。③ 本轮**未 bump 版本号、未发插件市场、未生成 DMG**（`dist/` 内旧 zip 已随之清理）；`agent-tools` 的重建会带出 `../tools` 已有的 HTTP 请求调试工具等源码改动，正式发市场前仍需按上表 bump 后跑 `scripts/publish_plugins.sh`。④ 同一轮把签名身份固化了：跑了 `scripts/make_signing_cert.sh`（因 p12 算法兼容问题修了脚本，详见下方专门段落），最终 `security find-identity -v -p codesigning` 为 **1 valid identities found**，重打包日志由「回退 ad-hoc」变为 `签名身份: AKM Local Signing`，`codesign -d --requirements` 的指定要求从 cdhash 变为 `identifier "com.akm.app" and certificate root = H"f34fb5ee…"`——这才是「重建不再被当成新 App」的判据。验证：`pytest tests/test_agent_chat_plugin.py tests/test_agent_tools.py` **70 passed**，重启后 `/chat/`、`/tools/`、`/admin`、`/plugins` 均 200、两插件 `runtime_ready=true`、页面引用的已是新产物。

同一 v0.1.57 序列内另含一次 **chat 前端产物重建**（`markdown-blocks.ts` 的嵌套列表切分修复，详见 [logs.md](logs.md) 未发布段）：在 chat 仓库执行 `VITE_BASE='./' VITE_AKM_API_URL='' npm run build` 产出 `index-Rr6r3DnR.js` / `index-C2EHzBld.css`，自检 `grep -c 'akm-api' dist/assets/*.js` 为 0，产物已同步 `ccs/plugins/agent_chat/dist` 与 `~/.akm/plugins/agent_chat/dist` 两处并 `diff -rq` 校验一致。本轮**无新增模板 / 静态文件**，`setup.py` 的 `DATA_FILES` 与 `includes` 均无需变更（只是替换既有 dist 产物），无新增运行时配置项。**插件市场版本仍为 0.1.19**：本轮未 bump `plugins/agent_chat/plugin.json`、未跑 `scripts/publish_plugins.sh`，正式发版时再统一推进。

`scripts/build_app.sh` 在资源精简和扩展补入后重新签名并执行 `codesign --verify --deep --strict`；校验失败时终止构建，避免发布资源封印失效的应用。签名身份按 `AKM_SIGN_IDENTITY` → 本机自签证书「AKM Local Signing」→ ad-hoc 的顺序选取（证书用 `scripts/make_signing_cert.sh` 幂等创建/复用，材料在 `~/Library/Application Support/AKM/signing`，目录 `0700`、私钥与 `.p12` 均为 `0600`，**不进仓库**），回退 ad-hoc 时会打印告警。固定身份的意义：ad-hoc 的指定要求是 cdhash，每次重建都被 macOS 当成新 App，桌面/文稿/下载等目录授权会反复弹窗；同一张证书的指定要求只绑定 bundle id 与证书，重建与自动更新后身份不变，用户授权一次即长期有效。该自签身份不等同于 Developer ID 签名或 Apple 公证。

**`make_signing_cert.sh` 的 p12 算法坑（本轮修复）**：脚本原先直接用 PATH 里的 `openssl` 导出 p12。本机 PATH 首位是 Homebrew **OpenSSL 3.6.2**，而 3.x 导出的 p12 默认用 AES-256-CBC + PBKDF2 + SHA-256，macOS `security import` 的 PKCS#12 解析器**读不了**，报错是极具误导性的
```
security: SecKeychainItemImport: MAC verification failed during PKCS12 import (wrong password?)
```
——密码是对的、证书也已生成，只是算法不被接受；OpenSSL 3.x 需额外加 `-legacy` 才回溯或传统 RC2/3DES，而 LibreSSL 本身就只能输出传统算法且**不认** `-legacy`。现在脚本把两件事分开：生成证书/私钥继续用 PATH 里的 `openssl`（3.x 的 `-addext` 更好用），**导出 p12 固定用 `/usr/bin/openssl`（LibreSSL）**，并在 `security import` 之前先跑一次 `pkcs12 -info ... | grep "MAC verified OK"` 自检——不通过就直接报「openssl 版本问题」，不再把错推到密码上。实测对照：Homebrew 3.x 默认导出 → 导入失败；同一个 key/crt 用 `/usr/bin/openssl` 导出 → `1 identity imported.`。**幂等性未变**：已存在有效身份时脚本只校验不重建（重建等于换身份、目录授权要再点一次）。

### 当前问题

版本号以 `akm/__init__.py` 的 `__version__` 为**唯一来源**。`pyproject.toml` 不再手写版本号，而是用 setuptools 的 `dynamic` 直接读取同一份值，因此发版时**只需改一处**：

| 文件 | 位置 | 作用 |
|------|------|------|
| `akm/__init__.py` | `__version__` | 唯一运行时版本源 |
| `pyproject.toml` | `dynamic = ["version"]` + `[tool.setuptools.dynamic] version = {attr = "akm.__version__"}` | pip 包版本，自动跟随运行时版本源，**无需手改** |
| `setup.py` | 读取 `akm/__init__.py` | macOS `.app` 版本 |
| `akm/cli.py` | 导入 `__version__` | CLI 版本号显示 |
| `akm/server.py` | 导入 `__version__` | API 服务版本 |

### 解决方案

在 `akm/__init__.py` 中定义唯一运行时版本源，其余各处（含 `pyproject.toml` 的构建元数据）全部引用它。**发版时只改这一个文件**：

```python
# akm/__init__.py —— 全仓唯一手写的版本号
__version__ = "0.1.0"
```

```toml
# pyproject.toml —— 不写 version，改为从模块属性读取
[project]
dynamic = ["version"]

[tool.setuptools.dynamic]
version = {attr = "akm.__version__"}
```

`scripts/check_version.py app` 会校验这条链路仍然成立：一旦有人重新写死 `project.version`、从 `dynamic` 里删掉 `version`、或把 `attr` 指向别的模块，都会**直接判失败**（不再只是警告）。

```python
# setup.py
from akm import __version__
# ...
"CFBundleVersion": __version__,
```

```python
# cli.py
from akm import __version__
@click.version_option(version=__version__, prog_name="akm")
```

服务器端可以新增一个 `/api/version` 端点供前端和外部检查使用，关于页面通过 API 动态获取。

**agent-chat 权限限制移除（同一 v0.1.57 序列）**：只改 `akm/agent_runtime/{router,tools,loop,mcp_client}.py`、`akm/{config,server}.py`、`akm/tasks/router.py`、`akm/flow/router.py`、`akm/agent_runtime/agent.md`、`plugins/agent_chat/README.md`、测试与文档，**无新增模板 / 静态文件**，`setup.py` 的 `DATA_FILES` 与 `includes` 均无需变更，**无版本 bump**（仍 v0.1.57，`uv.lock` 未动）、**插件包版本仍 0.1.19**、`plugins/agent_chat/dist` 无需重建（前端无改动）。**删除的配置项**：`agent_api_token`、`agent_write_tools_enabled`、`agent_run_shell_enabled`、`agent_run_shell_sandbox`、`agent_git_enabled`、`agent_mcp_enabled`、`agent_mcp_allowed_servers`、`agent_sensitive_path_guard`；老 `config.json` 里残留的这些键在下次写配置时会被丢弃，不影响启动。**对外行为变化（无开关可回退）**：`/v1/agent`、`/v1/agent/config`、`/v1/agent/compact`、`/v1/tasks`、`/v1/flow` 不再校验 token；写 / shell / git / MCP 工具始终注册；shell 无 seatbelt 沙箱、敏感文件与整目录不再拦截。发版说明必须写明这一点，并确认服务只监听可信网络。另：`/v1/agent` 的 multipart 单 part 上限由 Starlette 默认 1MB 抬到 20MB（`server.py` 的 `images/edits` 同样处理），>1MB 图片上传不再报 `Part exceeded maximum size of 1024KB`。
---

## 二、打包流程

### 环境要求

- Python 3.12.13
- macOS（py2app 仅支持 macOS）
- 推荐先跑一次 `./scripts/make_signing_cert.sh`，让构建使用稳定签名身份；不跑则回退 ad-hoc（仍可构建，但每次重建都会被系统当成新 App，桌面/文稿/下载等目录授权会反复弹窗）
- `git-lfs`（`brew install git-lfs && git lfs install`）：`plugins/dafeiyu/assets/**/*.webp` 由 Git LFS 托管，共 3444 个文件。**未装 git-lfs 时克隆下来的 webp 只有 130 字节的指针文本**，打包进插件后表现为资源全部损坏，且不会报错，只会看到静态资源空白。

如果本次打包需要保留 `markdown_kb` 的 `sqlite-vec` 能力，建议先确认打包所用 Python 的 `sqlite3` 支持 `enable_load_extension()`，并且 `_sqlite3` 实际链接到了 Homebrew SQLite。当前仓库已经把 `sqlite_vec` 加进 `setup.py` 的 `packages/includes`，但运行时是否真的能加载扩展，仍取决于打包前那份 Python 本身的 SQLite 绑定方式。

### 新增模板 / 静态文件必须登记

`setup.py` 的 `DATA_FILES` 是**显式清单**，py2app 不会自动收集：新增（或改名）`akm/templates/*.html`、`akm/static/*` 后，必须把文件加进对应列表，否则打包产物里 `Contents/Resources/templates`（或 `static`）会缺该文件，页面在运行时才报模板缺失。发布前可用下面的命令自查清单与实际目录的差集（输出里如果只剩 `.DS_Store`，说明登记是完整的）：

```bash
python - <<'SELFCHECK'
import re, os
src = open("setup.py", encoding="utf-8").read()
declared = set(re.findall(r'"(akm/(?:templates|static)/[^"]+)"', src))
real = {f"{d}/{f}" for d in ("akm/templates", "akm/static") for f in os.listdir(d) if os.path.isfile(f"{d}/{f}")}
print("存在但未登记:", sorted(real - declared))
SELFCHECK
```

### 标准打包命令

```bash
# 1. 安装打包依赖
pip install py2app pillow setuptools

# 2. 临时移走 pyproject.toml（与 py2app 冲突）
mv pyproject.toml pyproject.toml.bak

# 3. 打包生成 dist/AI Key Manager.app
python setup.py py2app

# 4. 恢复 pyproject.toml
mv pyproject.toml.bak pyproject.toml

# 5. 如需清理旧构建缓存
rm -rf build dist && python setup.py py2app
```

### 构建产物结构

```
dist/AI Key Manager.app/
└── Contents/
    ├── Info.plist              # 应用元数据（版本号、LSUIElement 等）
    ├── MacOS/
    │   └── AI Key Manager      # 可执行入口
    ├── Resources/
    │   ├── logo.icns            # 应用图标
    │   ├── logo.png
    │   ├── templates/           # HTML 模板
    │   └── static/              # JS 静态资源
    └── Frameworks/
        └── libpython3.12.dylib  # 嵌入 Python 运行时
```

### 分发

打包完成后 `.app` 可以直接分发。如需分发，推荐 DMG 或 zip 压缩：

```bash
# 创建 zip 分发包
cd dist && zip -r "AI Key Manager-$(python -c 'from akm import __version__; print(__version__)').zip" "AI Key Manager.app"

# 或使用发布脚本创建 arm64 DMG（需要 create-dmg 工具；脚本会重建 .app）
brew install create-dmg
./scripts/build_m1_dmg.sh
```

---

## 三、更新控制方案（选型）

### 方案 A：无需自动更新（过渡方案）

**适用场景**：开发测试阶段，手动分发

**工作流**：
1. 修改 `akm/__init__.py` 中的版本号
2. 打包新版本
3. 手动传给用户替换

---

### 方案 B：Sparkle 框架（macOS 标准方案）

**适用场景**：正式发布，用户体验最好

**原理**：Sparkle 是 macOS 应用标准自动更新框架，`.app` 启动后定期检查 appcast XML，发现新版本弹窗提示下载安装。

**改造步骤**：

1. 集成 sparkle2 Python 绑定：
```bash
pip install sparkle2
```

2. `akm/menubar.py` 中添加更新检查：
```python
from sparkle2 import SparkleUpdater

updater = SparkleUpdater(
    appcast_url="https://your-server.com/appcast.xml",
    auto_check_interval=86400  # 每天检查一次（秒）
)
```

3. 托管 appcast.xml 和更新包。appcast 格式：
```xml
<rss version="2.0" xmlns:sparkle="http://www.andymatuschak.org/xml-namespaces/sparkle">
<channel>
  <title>AI Key Manager 更新</title>
  <item>
    <title>0.2.0</title>
    <sparkle:version>0.2.0</sparkle:version>
    <sparkle:shortVersionString>0.2.0</sparkle:shortVersionString>
    <description>新增功能 X，修复问题 Y</description>
    <enclosure url="https://your-server.com/AI%20Key%20Manager-0.2.0.zip"
               sparkle:version="0.2.0"
               length="12345678"
               type="application/octet-stream"/>
  </item>
</channel>
</rss>
```

4. 如果需要签名（macOS 要求），还需为 `.app` 进行代码签名和公证。

---

### 方案 C：GitHub Release 检查（轻量方案）

**适用场景**：托管在 GitHub，用户群体偏技术

**原理**：启动时请求 GitHub Releases API 获取最新版本号，与本地比对，有更新则按 `auto_update` 配置决定静默下载安装或弹窗确认。

**当前选型**：✅ 采用方案 C（当前项目更新管理基线）

**落地步骤**：

1. 统一版本号来源（`akm/__init__.py`）并确保发布时先升级版本号。
2. 启动时调用 `releases/latest` 检查最新 tag，并匹配 Release 资产中的 `.zip` 更新包（架构优先，`_pick_zip_download_url`）。
   - **架构匹配是硬性条件**：`_pick_zip_download_url` 只选文件名含当前机器架构（arm64/x86_64，`aarch64`/`amd64` 归一化）的 zip，**匹配不到就返回空串并放弃自动更新**，绝不退回任意架构的 zip——发布产物是架构绑定的（py2app 只产出构建机的原生架构，当前发布链路只产 arm64 包），装错架构的包会「替换成功、启动即崩」。Intel（x86_64）机器在只有 arm64 资产的 Release 上会走「未提供更新包」提示，需手动处理。
   - **替换前架构守卫**：下载解压后、替换旧 `.app` 前，`_validate_new_app_arch` 用 `/usr/bin/file` 探测新包主可执行文件的架构；与本机不匹配即中止安装（旧 `.app` 未被移动，原位保留，回滚零成本），通用二进制（universal binary）放行，`file` 探测失败时放行以保持既有行为。该守卫是 2026-09 修复「Intel 设备自动更新 arm64 包后启动失败」的兜底防线，与选包严格化共同生效。
   - **本地更新包缓存保留策略**：下载落在 `~/.akm/updates/`，替换前的旧 `.app` 备份落在 `~/.akm/updates/backups/`。服务启动与系统唤醒恢复时由 `akm.cleanup.cleanup_update_cache` 维护：两层合起来只保留修改时间最新的一个 `.zip`，`backups/` 只保留最新一份 `.app` 备份与当前运行版本对应的备份（回滚点），其余删除；10 分钟内修改过的文件视为进行中的更新而跳过。该行为由 `update_cache_cleanup` 控制，默认开启，用户可在设置页「日志与存储」关闭。
3. 有更新时（`_handle_update_info`）：
   - `auto_update` 开启（默认开启）：启动 60 秒后静默下载 zip → 解压 → 备份旧 `.app` → 替换 → 自动重启，全程系统通知。**静默更新会避让进行中的转发请求**：启动前若检测到在途请求/流式响应（`app.state.health_monitor` 的 `inflight_requests` / `active_streams`），每 30 秒（`AUTO_UPDATE_BUSY_RETRY_SEC`）重试直至服务空闲再开始下载；替换 `.app` 前再次等待请求排空（最长 300 秒，`AUTO_UPDATE_DRAIN_WAIT_SEC`），避免重启掐断请求。手动「立即更新」由用户主动触发，不做等待。
   - `auto_update` 关闭：在菜单栏插入「更新到 vX.Y.Z」菜单项，点击后弹窗确认再下载安装。
4. 菜单栏「检查更新」：立即检查并弹窗展示 Release Note（`releases/latest` 返回的 `body`），用户点击「立即更新」才下载安装；无更新时弹窗提示已是最新；检查失败（如 GitHub 匿名 API 限流 403、网络异常）会如实弹出「检查更新失败」并附原因，不会误报「已是最新」。点击「立即更新」后在**同一个自定义弹窗**（NSWindow + NSScrollView 可滚动 Release Note + NSProgressIndicator，主线程创建/刷新，后台线程只写进度数值）内于内容区底部实时显示下载百分比，下载完成转为安装动画；弹窗为现代卡片式外观（透明标题栏 + 内容延伸到标题栏、粗体标题配 accent 色版本号、圆角浅底 Release Note 卡片、分隔线，全部使用系统语义色自动适配深色/浅色模式）；底部按钮并排（左侧「取消」、右侧「立即更新」），确认后右侧按钮变「取消更新」并禁用左侧「取消」，点击「取消更新」中断下载并清理临时更新包，弹窗保留并恢复「立即更新」供重试；安装成功后自动关闭弹窗并重启；失败时弹窗关闭并弹窗提示原因。
5. 为避免触发 GitHub API 限流，结果建议本地缓存 24 小时（已有 `CHECK_INTERVAL = 86400`）。

**实现示例** (`akm/menubar.py`)：

```python
import httpx
from akm import __version__

GITHUB_REPO = "nkHub/akm"
CHECK_INTERVAL = 86400  # 每天检查一次

def check_update():
    """检查 GitHub Release 是否有新版本"""
    try:
        resp = httpx.get(
            f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest",
            timeout=10
        )
        if resp.status_code == 200:
            latest = resp.json()["tag_name"].lstrip("v")
            if latest != __version__:
                return {
                    "has_update": True,
                    "latest": latest,
                    "current": __version__,
                    "url": resp.json()["html_url"]
                }
    except Exception:
        pass
    return {"has_update": False}
```

然后在菜单栏动态添加「更新到 vX.X.X」菜单项，点击打开浏览器到 Release 页面。

菜单栏另提供「关于 AKM」菜单项：点击弹出 macOS 原生关于框（NSAlert），顶部展示应用 logo 图标与软件名称，正文居中显示当前版本号，底部并排「取消」与「复制」按钮，点「复制」会把 `vX.Y.Z` 写入系统剪贴板并弹出系统通知确认。

**GitHub 发布版本设置（一次性配置 + 每次发布流程）**：

1. **仓库准备**
   - 确认代码托管在 GitHub 仓库（例如 `nkHub/akm`）。
   - 确认本地 `GITHUB_REPO` 与真实仓库一致。

2. **首次约定版本标签规则**
   - 建议统一使用 `v` 前缀标签：`v0.1.0`、`v0.2.0`。
   - 代码中已用 `lstrip("v")` 兼容本地版本号比较。

3. **每次发布操作（Web UI）**
   - 进入 GitHub 仓库 → `Releases` → `Draft a new release`。
   - `Choose a tag`：新建或选择标签（如 `v0.2.0`）。
   - `Release title`：建议填写 `v0.2.0`。
   - 描述本次更新内容（新增 / 修复 / 兼容性说明）。
   - 在 `Attach binaries` 上传分发包（zip / DMG）。
   - 点击 `Publish release`。

4. **预发布与正式发布**
   - 测试版勾选 `Set as a pre-release`（如 `v0.2.0-beta.1`）。
   - 正式版不勾选 pre-release，必要时勾选 `Set as the latest release`。

5. **发布后自检**
   - 打开 `https://api.github.com/repos/<owner>/<repo>/releases/latest`。
   - 确认返回的 `tag_name`、`html_url`、`assets`（含 arm64 `.zip`）与刚发布版本一致。
   - 本地启动应用验证菜单栏是否出现更新提示 / 弹窗，以及 zip 更新包能否被正确下载替换。
   - **架构核对**：上传前确认 zip 内 `.app` 的主可执行架构与文件名后缀一致（`lipo -archs` 或 `file` 核对）；当前发布链路只构建 arm64 包，如未来增加 x86_64 包，两种架构的资产必须成对上传，否则另一架构的设备会提示「未提供更新包」（不会误装）。

6. **插件市场发布（`scripts/publish_plugins.sh`）**
   - 插件市场与 App 更新独立：每个插件打包为 `{name}-{version}.zip` 上传到固定 tag（默认 `plugin-market`），并生成/提交 `plugins/plugins.json` 索引。
   - 每次修改插件（含 `agent_chat/dist` 构建产物）后执行：`./scripts/publish_plugins.sh`（自动打包、上传、生成索引、提交），再 `git push origin main` 使索引生效。
   - 仅验证不发布：`./scripts/publish_plugins.sh --no-upload`（只打包 + 生成索引）；指定 tag：`--tag vX`。
   - 索引走 `raw.githubusercontent.com`、插件 zip 走 `github.com/releases/download`，均不消耗 `api.github.com` 匿名配额，从根上避免市场接口被 403 限流。

> 若本次发布涉及 `config.json` 的隐藏配置项（例如 `stats_include_estimated_usage`、`image_request_timeout_sec`），发布说明里应明确写出默认值、适用链路和“不会在设置页展示”，避免用户误以为功能未生效或界面漏项。

**命令行发布流程（git tag + push + gh release）**：

> 首次使用需安装并登录 GitHub CLI：`brew install gh && gh auth login`

1. **确认版本号与工作区**

```bash
# 确认当前版本号
python -c 'from akm import __version__; print(__version__)'

# 确认工作区干净（避免把未完成改动带入发布）
git status
```

> 发布时以 `akm/__init__.py` 中的 `__version__` 为唯一版本源（`pyproject.toml` 通过 `dynamic` 自动跟随，无需手改）。例如本次发布若版本号为 `0.1.14`，则 Git tag、Release 标题、zip / DMG 文件名都应与 `0.1.14` 保持一致。

1.5 **校验版本号（必做，防止跳版本号 / 版本倒挂）**

```bash
# 应用：比对本地 akm/__init__.py 与线上 GitHub Releases latest 的 tag
./scripts/check_version.py app

# 插件：逐个比对 plugins/*/plugin.json 与 Release plugin-market 上的 zip 资产
./scripts/check_version.py plugins
```

判定规则（应用与插件共用一套）：

| 本地 vs 线上 | 结果 | 说明 |
|---|---|---|
| 本地 **低于** 线上 | ✗ 错误 | 版本倒挂，必须先修 |
| 本地 **等于** 线上 | ✗ 错误 | 未 bump；重复发布会让 zip 覆盖同名资产，`sha256` 变了但版本号没变，已安装用户永远收不到更新 |
| 本地 **高于** 线上 | ✓ 通过 | 输出差异定位与 bump 级别建议，由人决定实际级别 |

**「按功能更新大小增加版本号」由人决定，脚本只校验 + 建议，不自动改版本号。** 建议口径：只动最后一段 → patch（修 bug / 小改动）；动了中间段 → minor（新增功能 / 行为变化）；动了第一段 → major（不兼容改动）。

插件还多一层「是否需要重发」判断：版本号与线上相同、但该插件目录在插件市场索引最后一次提交之后**没有任何改动**时，视为「本次无需发布」，跳过而不报错——避免每次全量发布都把没变的插件重新打包、白白改掉 `sha256`。反之「代码改过但版本号没动」会被判成错误，这正是最容易漏的一类。

其他参数：`--warn-only` 只提示不失败（本地开发用，发布不要加）；`--offline` 跳过网络、只用本地 git tag 兜底；`--emit-pending FILE` 把需要发布的插件名逐行输出（`publish_plugins.sh` 用它决定打包范围）。

**两个发布脚本已内置校验**：`./scripts/build_app.sh` 默认只警告（日常迭代要能自由打包），加 `--release` 或 `AKM_RELEASE=1` 改为硬失败；`bash scripts/publish_plugins.sh` 始终严格校验，不通过直接退出、不打包不上传。
2. **构建分发包（Apple Silicon DMG + zip）**

```bash
# 清理旧产物、构建 .app，并生成版本化 arm64 DMG 与 zip 更新包
# 需要预先安装：brew install create-dmg
./scripts/build_m1_dmg.sh

# 产物：dist/AI Key Manager-${VERSION}-arm64.dmg
#      dist/AI Key Manager-${VERSION}-arm64.zip（自动更新专用，zip 根目录直接包含 .app）
```

> zip 更新包是自动更新的下载源（`_pick_zip_download_url` 匹配 `.zip` 资产），发布时必须一并上传；缺失 zip 时自动更新会失败并提示到 Release 页面手动下载。

3. **创建并推送版本标签**

```bash
# 以 v 前缀创建标签（示例：v0.2.0）
git tag -a v0.2.0 -m "release: v0.2.0"

# 推送代码与标签
git push origin main
git push origin v0.2.0
```

4. **通过 gh 创建 Release 并上传附件**

```bash
gh release create v0.2.0 \
  "dist/AI Key Manager-0.2.0-arm64.dmg" \
  "dist/AI Key Manager-0.2.0-arm64.zip" \
  --title "v0.2.0" \
  --notes "- 新增功能 X\n- 修复问题 Y"
```

5. **发布后快速核验**

```bash
# 查看 latest 是否已切换到新版本
curl -s https://api.github.com/repos/nkHub/akm/releases/latest

# 查看 Release 列表
gh release list
```

**可复用模板（自动读取 `__version__`）**：

```bash
VER=$(python -c 'from akm import __version__; print(__version__)')
TAG="v${VER}"
DMG="dist/AI Key Manager-${VER}-arm64.dmg"
ZIP="dist/AI Key Manager-${VER}-arm64.zip"

git tag -a "$TAG" -m "release: $TAG"
git push origin main && git push origin "$TAG"

gh release create "$TAG" "$DMG" "$ZIP" --title "$TAG" --generate-notes
```

**优点**：无需托管额外文件，完全免费，支持自动/手动下载安装并重启  
**缺点**：依赖 GitHub Releases API，zip 更新包需随每次发布上传

---

### 方案 D：自建服务器检查

**适用场景**：自有分发渠道，需要控制推送节奏

**原理**：定期请求自定义 `/api/update?version=xxx` 端点，服务器返回最新版本信息和下载链接。

**实现**：
1. 在 AKM 服务端新增 `/api/update` 端点（或使用独立服务）
2. `menubar.py` 启动时检查，返回 `{latest_version, download_url, changelog}`

**优点**：完全自主控制，支持灰度发布  
**缺点**：需要维护额外服务端逻辑

---

## 四、版本号规范

推荐 **[语义化版本 SemVer](https://semver.org/lang/zh-CN/)**：

| 类型 | 格式 | 示例 |
|------|------|------|
| 主版本号 | MAJOR.MINOR.PATCH | `0.1.0` → `0.2.0` |
| 预发布 | MAJOR.MINOR.PATCH-beta.N | `0.2.0-beta.1` |

更新策略：
- **PATCH** (`0.1.1` → `0.1.2`)：Bug 修复，向后兼容
- **MINOR** (`0.1.0` → `0.2.0`)：新功能，向后兼容
- **MAJOR** (`0.1.0` → `1.0.0`)：重大变更，不兼容旧版本

---

## 五、发布清单（每版发布前检查）

- [ ] `akm/__init__.py` 的 `__version__` 已更新（`pyproject.toml` 走 `dynamic` 自动跟随，无需手改）
- [ ] 检查全绿：GitHub Actions（`.github/workflows/ci.yml`，ubuntu + macos 双平台）与本地 `python -m ruff check .` / `python -m pytest -q` 均无失败；依赖有增减时 `uv.lock` 已刷新
- [ ] 功能开发完成，本地测试通过
- [ ] 已检查并同步文档：`README.md`；版本变更追加到 `docs/logs.md`；如涉及更新管理同步 `docs/release-guide.md`；如涉及插件同步 `docs/design/plugin-system.md`；如涉及组件同步 `docs/design/web-components.md`
- [ ] 新增的模板 / 静态文件已登记进 `setup.py` 的 `DATA_FILES`（用「二、打包流程」里的差集脚本自查，脚本会顺带列出 `.DS_Store`，那是无害噪音）；新增的核心运行时模块已登记进 `setup.py` 的 `includes`
- [ ] 清理构建缓存：`rm -rf build dist`
- [ ] 已确认签名身份：`./scripts/make_signing_cert.sh` 提示复用既有证书（或显式设置 `AKM_SIGN_IDENTITY`），打包日志里没有 ad-hoc 回退告警
- [ ] 执行打包命令
- [ ] 验证 `.app` 可正常启动
- [ ] 创建分发包（zip / DMG）
- [ ] 上传到分发渠道
- [ ] 如需推送更新提示，更新 appcast.xml 或 GitHub Release
