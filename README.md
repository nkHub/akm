# AI Key Manager

本地 AI API Key 管理代理服务。集中管理多个 AI 供应商的 API Key，自动根据优先级选择可用 Key，支持故障切换、请求代理转发及完整审计日志。

当前版本 **v0.1.57**：费用估算接入 models.dev 目录，Agent 补齐工具按需加载网关、Skill 与 MCP 代理工具，并按使用方要求移除 agent-chat 的鉴权、工具开关与沙箱限制。详细变更见 [docs/logs.md](docs/logs.md)。

版本变更历史见 [docs/logs.md](docs/logs.md)；版本号与打包规范见 [docs/release-guide.md](docs/release-guide.md)；已知待完善项与推进顺序见 [docs/audit/2026-06-30-backlog.md](docs/audit/2026-06-30-backlog.md)。

macOS 构建在资源后处理完成后使用稳定签名身份重新签名并校验，校验失败时阻止生成发布包；没有可用身份时回退 ad-hoc 并打印告警。该自签身份不等同于 Developer ID 签名或 Apple 公证。

## 安装

```bash
pip install -e .
```

如果希望 `markdown_kb` 插件真正启用 `sqlite-vec` 做向量召回，需确保 Python 内置 `sqlite3` 支持 `enable_load_extension()`。详细配置见 [plugins/markdown_kb/README.md](plugins/markdown_kb/README.md)。

## 开发与检查

```bash
# 一次性装好开发依赖（ruff + pytest）
pip install -e ".[dev]"

# 静态检查（规则集与忽略项写在 pyproject.toml 的 [tool.ruff]）
python -m ruff check .

# 全量测试（tests/ 与 plugins/protocol_converter 下的适配器测试都会收集）
python -m pytest -q
```

上述两项检查在提交前本地跑完（`ruff check .` + `pytest -q`）。GitHub Actions 已配置（`.github/workflows/ci.yml`），在 **ubuntu + macos 双平台**上跑同样的两项：ubuntu 覆盖纯逻辑（`rumps` / `AppKit` 相关用例自动 skip），macos 覆盖真实菜单栏与原生通知路径。打包、签名与 DMG 生成依赖 macOS 与本地证书，不在 CI 范围内。

> `.github/` 此前因推送凭据缺少 `workflow` scope 未入库，需要具备该 scope 的凭据推上去后 CI 才会真正触发。

## 打包为 macOS 应用

> 需要 Python 3.12+（推荐 3.12.13），打包过程中 `pyproject.toml` 与 py2app 冲突需临时移走。

```bash
# 开发模式运行（无需打包，直接测试）
python -m akm.menubar

# 安装打包工具
pip install py2app pillow setuptools

# 打包（生成 dist/AI Key Manager.app）
mv pyproject.toml pyproject.toml.bak
python setup.py py2app
mv pyproject.toml.bak pyproject.toml

# 推荐：先创建/复用一个稳定签名身份（幂等；已存在则只校验，不重建）
./scripts/make_signing_cert.sh

# 发布前必做：校验版本号（比对本地与 GitHub Releases latest，防止跳版本号/倒挂）
./scripts/check_version.py app
./scripts/check_version.py plugins

# 推荐：使用脚本打包（自动处理 pyproject 备份恢复；默认只提示版本号，
# 加 --release 或 AKM_RELEASE=1 则版本号不通过时中止打包）
./scripts/build_app.sh
./scripts/build_app.sh --release

# 发布 arm64 DMG 与自动更新 zip（会清理旧 build/dist，并复用 build_app.sh）
./scripts/build_m1_dmg.sh

# 发布插件市场（内置严格版本号校验；只重打包版本号确实提升或首次发布的插件）
bash scripts/publish_plugins.sh

# 可选：清理构建缓存后重新打包
rm -rf build dist
python setup.py py2app
```

应用图标由 `logo.icns` 提供，通过 `setup.py` 中的 `iconfile` 选项配置。当前 `py2app` 打包入口也已显式包含 `sqlite_vec`，避免菜单栏应用里因为动态导入丢包而让 `markdown_kb` 退回到非 vec 路径。

打包签名：`scripts/build_app.sh` 按 `AKM_SIGN_IDENTITY` 环境变量 → 本机自签证书「AKM Local Signing」→ ad-hoc 的顺序选取签名身份，回退 ad-hoc 时会打印告警。自签证书用 `scripts/make_signing_cert.sh` 创建（幂等：已存在且有效只做校验，同名但缺信任只补信任，都不重建），证书与私钥默认在 `~/Library/Application Support/AKM/signing`（目录 `0700`、私钥与 `.p12` 为 `0600`），**不在仓库内**，请随 `~/.akm` 一并备份。注意脚本里**生成证书用 PATH 中的 `openssl`，导出 `.p12` 固定用 `/usr/bin/openssl`（LibreSSL）**：Homebrew OpenSSL 3.x 默认导出 AES-256-CBC + PBKDF2 的 p12，macOS 的 `security import` 读不了，只会报一句误导性的 `MAC verification failed ... (wrong password?)`；LibreSSL 又不认 3.x 的 `-legacy`，所以不能合到一处。固定身份的原因：ad-hoc 签名的指定要求（designated requirement）是 cdhash，每次重建都被 macOS 当成「新 App」，于是「访问桌面/文稿/下载」这类授权会反复弹窗；同一张证书的指定要求只绑定 bundle id 与证书（可用 `codesign -d --requirements - <app>` 确认是 `identifier ... and certificate root = H"…"` 而不是 cdhash），重建与自动更新后身份不变，用户点过一次「允许」即长期有效。应用访问这些目录的原因是插件工作区可能位于其中（例如知识库绑定的项目就在桌面上），用途声明见 `setup.py` 里的 `NSDesktopFolderUsageDescription` 等字段。

打包与更新：`build_m1_dmg.sh` 会同时生成 `dist/AI Key Manager-${VERSION}-arm64.dmg` 与 `-arm64.zip`（zip 为自动更新下载源，根目录直接包含 `.app`）。应用支持 GitHub Release 自动更新（默认开启，设置页可关）：发现新版本后按**本机架构**（arm64/x86_64）匹配 zip 资产下载，解压后在替换旧 `.app` 前做架构校验——新包主可执行架构与本机不符时中止安装并原位保留旧版，不会出现「装错架构、启动即崩」；Release 未提供本机架构的 zip 时不做自动更新，由用户到 Release 页面手动下载对应架构的安装包。校验通过后替换并自动重启（静默更新会避让进行中的转发请求，检测到在途请求/流式响应时每隔 30 秒重试、替换前等待请求排空最长 300 秒再重启）；菜单栏「检查更新」可手动检查，有更新时在自定义弹窗内展示可滚动 Release Note，确认后同一弹窗实时显示下载/安装进度，下载期间右侧按钮变「取消更新」可中断并重试，无更新则弹窗提示已是最新；检查失败（如 GitHub 匿名限流 403）会如实提示「检查更新失败」，不会误报「已是最新」。详细打包规范、版本号管理及更新方案见 [docs/release-guide.md](docs/release-guide.md)。

## 快速开始

```bash
# 1. 添加 Key
akm key add my-key deepseek

# 2. 启动代理服务（自动打开管理台）
akm serve

# 3. 将客户端 base_url 指向代理
# http://127.0.0.1:8800/v1
```

## CLI 命令

```bash
akm --help                    # 查看帮助
akm status                    # 查看服务 / Key / 日志 / 插件总览

# 配置
akm config get                # 查看完整配置
akm config get server_port    # 查看单个配置项
akm config set server_port 8801 # 修改配置项

# Key 管理
akm key add <别名> <供应商>     # 添加 Key
akm key list                   # 列出所有 Key
akm key show <别名>             # 查看单个 Key 详情
akm key edit <别名> --priority 1 --models gpt-4o,gpt-4.1 # 统一编辑 Key
akm key health                 # 批量巡检 Key 可用性
akm key remove <别名>           # 删除 Key
akm key disable <别名>          # 禁用 Key
akm key enable <别名>           # 启用 Key
akm key set-key <别名>          # 修改 API Key
akm key set-priority <别名> <N> # 设置优先级
akm key set-base-url <别名> <URL> # 修改 API 地址
akm key test <别名>             # 测试连通性
akm key usage-query <别名>       # 查询 Key 用量/余额（使用已配脚本）
akm key set-usage-script <别名>  # 设置用量查询脚本（交互式 JSON 编辑）
akm key set-usage-interval <别名> <分钟> # 设置自动查询间隔（分钟，0=关闭）

# 服务
akm serve                      # 启动代理（默认 :8800）
akm serve --port 8080          # 指定端口
akm serve --no-open            # 不自动打开浏览器

# 图片
akm image generate "a cat astronaut"                  # 通过本地代理生成图片并输出 JSON
akm image generate "a cat astronaut" --model gpt-image-2 --size 1024x1024
akm image edit ./cat.png --prompt "remove background" # 通过本地代理编辑图片并输出 JSON
akm image edit ./cat.png --prompt "replace sky" --mask ./mask.png --model gpt-image-2

# 日志
akm log list                   # 查看最近日志
akm log stats                  # 查看日志聚合统计
akm log clean --before YYYY-MM-DD # 清理旧日志

# 插件
akm plugin list               # 查看插件列表
akm plugin enable <名称>      # 启用插件（服务在线时热生效）
akm plugin disable <名称>     # 禁用插件（服务在线时热生效）
akm plugin reload <名称>      # 热重载插件（手工更新源码后即时生效，无需重启）
akm plugin config get <名称> [键] # 读取插件配置
akm plugin config set <名称> <键> <值> # 修改插件配置

# 自检
akm doctor                    # 检查配置 / 数据库 / 插件 / 服务状态（含主密钥托管状态）

# 主密钥
akm secret status             # 查看主密钥来源、文件路径与权限（--json / --probe）
akm secret migrate --to keychain # 迁移到 macOS 钥匙串（默认保留明文文件，可 --purge-file）
akm secret rotate             # 轮换主密钥并用新密钥重新加密存量 api_key
akm secret purge-file         # 删除明文密钥文件（要求 secret_backend=keychain 且内容校验一致）
```

> `akm secret rotate` / `migrate` 在检测到本地服务正在运行时会提示先重启服务：运行中的进程仍持有旧主密钥，重启前不要丢弃历史密钥或删除明文文件。

## 自定义 MCP 脚本

项目内的自定义 MCP 统一放在 `scripts/` 目录中。仓库当前提供 `scripts/translate-mcp.py`，用于启动一个基于 `translators` 与 `langdetect` 的本地翻译 MCP Server。它暴露两个工具：`translate`（文本翻译）与 `detect_language`（语言检测），适合在本地智能体工作流中直接复用，且无需额外 API Key。

```bash
uv run scripts/translate-mcp.py
```

## 菜单栏应用

```bash
# 开发模式
python -m akm.menubar

# 安装后
akm-menubar
```

状态栏显示 logo 图标，下拉菜单：

| 菜单项 | 说明 |
|--------|------|
| 🟢/🟡/🔴 状态 | 运行中 / 启动中 / 失败 |
| 应用管理 | 浏览器打开 Web 管理台 |
| 检查更新 | 立即检查 GitHub Release，有更新弹窗展示 Release Note 确认安装，无更新提示已是最新 |
| 关于 AKM | 弹出原生关于框：logo + 软件名称 + 版本号，可一键复制版本号 |
| 重启服务 | 停止并重新启动代理（端口变更后生效） |
| 退出 | 退出应用 |

启动时从 `~/.akm/config.json` 读取配置（端口、是否自动打开管理台等）。

当前版本的菜单栏应用在 macOS 从休眠恢复后，会自动执行一次分级自愈检查：先等待约 8 秒让网络、VPN 和本地路由恢复，再检查本地服务端口与 `/health/ready`。如果发现本地服务线程未就绪或端口不可达，AKM 会自动重启本地代理服务；如果本地服务已经 ready，则会继续挑选一个已启用且带模型列表的 key，复用现有连通性测试链路发起一次真实上游最小探活。**只有“本地服务未 ready”才会触发自动重启**；上游探活失败只会记录 `wake.recovery.upstream_degraded` 告警并保持本地服务运行，因为上游不通属于网络或对端链路问题，重启本地代理无法修复，反而会打断进行中的请求并重跑插件生命周期。

## Web 管理台

`akm serve` 启动后访问 `http://127.0.0.1:8800/admin`

<table>
  <thead>
    <tr>
      <th style="width: 72px; white-space: nowrap;">页面</th>
      <th>功能</th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <td style="white-space: nowrap;">统计</td>
      <td>Token 用量仪表盘（骨架屏加载且骨架与真实内容逐块等高、含用量趋势占位，刷新不跳；缓存命中与缓存创建独立展示、输入 Token 不含缓存、按 Key/模型/来源/日期分组、K/M 格式、1d/7d/30d 自然日切换；按 Key / 按模型 / 按来源三张卡片支持「表 / 图」切换（默认图，切换按钮为柱状图 / 表格网格图标，悬浮提示「图表」/「表格」），图视图为环形图（Top 6 + 「其他」，指标可在 Token / 请求 / 费用 间切换，**每张卡片各记各的、互不联动**，悬浮扇区或图例显示数值与占比，费用开启时浮层含与表格 ⓘ 相同的费用拆解），卡片体固定 260px 高、表格每页 6 行分页（复用 `akm-pagination`，避免整页多个滚动条），三表等高且切换不跳高度；按来源与按 Key/按模型同结构，来源标签由后端统一推导（`x-akm-source` 优先，其次 User-Agent，无法识别归入「其他」）；趋势卡片（失败请求 = status 非 2xx，含无 key_alias 的选 Key/前置失败；1d 按今天每小时 24 点，7d/30d 按自然日）可在「报错次数 / 成功率 / P95 延迟」三个指标间切换，三者同桶同口径、切换只重绘图表不重新请求：报错次数悬浮显示该时段前 3 条高频报错（报错文本折叠成单行并截断、error 为空时回落为 `HTTP <状态码>`），成功率悬浮显示成功/总请求数，P95 延迟悬浮显示 P50 与平均值，且只统计成功请求的实测延迟；图表由通用组件 `akm-line-chart` 渲染，随容器宽度自适应重绘；趋势卡片体固定 260px、图表在盒内垂直拉伸填满（上限 260px），卡片头部锁单行（标题定宽 4rem 避免切换指标时 tab 位移抖动，右侧摘要超宽省略号截断）；可在设置开启费用估算后显示总费用与用量费用；「用量趋势」的粒度跟着时间范围走——1d 画今天 24 个小时桶（标题「每时用量」），7d/30d 画自然日（标题「每日用量」），三档都渲染整行折线图：总 Token（左轴）+ 成功率与缓存命中率（右轴量程按数据自适应，不再固定 0~100%，99.7% 与 100% 的差异可见），图表由 <code>akm-line-chart</code>（本地 ApexCharts 渲染，组件在 <code>akm/static/akm-chart.js</code>，库为 <code>akm/static/apexcharts.min.js</code> 仅统计页引入）绘制，带十字准星、图例点击显隐；没有请求的自然日按「成功率 100%（当日无失败）、缓存命中率 0（无缓存可命中）」连线绘制、折线始终连续（总 Token 的 0 是真实值照常落基线），悬浮一次给出该时段全部指标；开启费用时按 Key/按模型/按来源表格列切换为「名称/请求次数/Token 总用量/费用」，费用列带图标，悬停展示输入未命中缓存、输入缓存命中、输出三者的 Token 数、价格明细及缓存命中率）</td>
    </tr>
    <tr>
      <td style="white-space: nowrap;">审计</td>
      <td>请求日志（输入/缓存/输出 Token 列；开启费用估算后在状态前显示每条估算费用，费用列带图标，悬停展示输入/缓存/输出三者的 Token 数、价格明细及缓存命中率；表格列宽按百分比分配，窄窗口只省略号截断、不横向溢出，其中「费用/状态/延迟/详情」四列内容宽度固定（金额+图标/徽章/秒数/图标），改为固定列宽，费用列宽按「金额+末尾图标」实测需求给出，避免窄窗口下表头或金额与图标被压成两行；超长字段悬停显示全文，来源列改由后端 `source_label` 统一推导并对未识别客户端展示 UA 产品名（无法识别归入「其他」）；Key/状态筛选、成功/失败切换、筛选持久化、正倒序、每页 10 条、JSON/会话 WebComponent 渲染、超长内容阈值控制；日志头可查看 token 回填来源 flags；主内容区固定预留滚动条宽度（`main` 用 `overflow-y: scroll` + `scrollbar-gutter: stable`），翻页或切筛选导致行数变化时，滚动条出现/消失不再把整页内容横向推动 6px）</td>
    </tr>
    <tr>
      <td style="white-space: nowrap;">管理</td>
      <td>Key 增删改查、启用/禁用、优先级排序、最近 10 次成功请求平均延迟展示、连通性测试（点闪电图标打开「Key 测试」抽屉，分两段：先单选「请求类型」（按供应商能力只列支持的 Chat/Responses/Messages）与「请求模型」，「开始测试」后在同一抽屉内展开上一次的返回信息——不另开弹窗叠加）、删除确认走 akm-modal（替原生 confirm）、一键导出备份、一键刷新提供商模型列表、模型标签点击复制（卡片内最多展示 2 行，尾部「查看全部」按钮弹窗列出完整模型列表（弹窗最高 85vh，超出时模型区内部滚动、标题栏与底部操作区固定，不会冲出屏幕）；渲染后按量到的真实宽度分几轮收敛，样式未就绪/卡片不可见时保持现状并稍后重算，避免 Tailwind 异步注入样式期间量错宽度而误展开；收敛所需的尺寸（卡片网格列数、标签盒 flex 换行与 gap、标签 padding/边框/行高）同时写进页面自带的 `_styles.html` 兜底（Tailwind 注入后同值覆盖），同一宽度下不重复展开再收起，因此反复刷新时列表不再「先多留一行、再收回去」地抖动）、展示提供商模型列表、每页 12 条分页、用量查询配置弹窗（新建 Key 默认关闭自动查询；**开关与自动查询间隔是两个独立字段**——关掉开关只是停止定时查询，间隔数值保留且输入框置灰，重新打开即沿用上次的值，不会清零要用户重填；支持自定义 JS extractor 脚本、自动定时查询、查询结果展示）；只要该 Key 打开了用量查询开关，卡片上就显示「余额 / 用量」一行：行首是 sync 图标（与卡片内容左边线对齐、和余额文字中线齐平），点它立刻手动重查一次 —— 查询中图标旋转且按钮禁用，完成后只替换这一行、不整列表重渲染，行内文案与右下角提示给出结果；没查过的显示「未查询」，该行与下面模型标签之间留 10px 间距）</td>
    </tr>
    <tr>
      <td style="white-space: nowrap;">插件</td>
      <td>插件列表、启用/禁用开关、上传 .zip 安装、**插件市场**（plugins/plugins.json 索引 + GitHub Release zip 一键安装/更新第三方插件，弹窗分页展示，下载/更新以右上角通知进度条实时展示（安装/更新中按钮防重复），删除插件后市场状态自动刷新，版本落后时在插件卡片上显示「更新」）、插件配置读写；启停/安装/删除默认热生效（立即 on_load/on_unload，无需重启）；手工更新插件源码后可用插件卡片「重载」按钮（或 `POST /api/plugins/{name}/reload`、`akm plugin reload <名称>`）热重载，同样无需重启。初始化失败的插件不会进入请求 Hook 或侧边栏，已注册的插件 API 与静态资源会返回 503，避免半初始化状态对外服务。</td>
    </tr>
    <tr>
      <td style="white-space: nowrap;">设置</td>
      <td>分区布局（服务/日志/供应商代理/费用统计/代理设置）、端口配置、日志保留天数、日志体积控制、费用估算开关、取价来源（models.dev 目录，启动自动同步）与同步状态、出站 HTTP/SOCKS 代理、清空日志、JSON 渲染阈值、供应商代理管理（自定义可编辑/删除）</td>
    </tr>
    <tr>
      <td style="white-space: nowrap;">连接池</td>
      <td>上游连接池实时状态（`/pool`）：默认 transport 与显式出站代理 mounts 的连接都会纳入快照、排队统计与空闲连接清理；聚合指标卡片（路由池数量/上限与占用率、活跃 / 空闲 / 建连中 / 失败 / 过期连接、排队请求、累计路由请求、已回收/淘汰/手动关池计数）、当前配置与实例运行时长、聚合状态徽章（正常 / 繁忙 / 空闲 / 异常 / 拥塞，拥塞=有请求在排队或池数量已达上限），以及逐路由池明细表（`provider / key / model / path`、状态徽章、连接分类与逐条连接的源站/协议/状态/已发请求数悬浮、排队数、已路由请求数、空闲时长与「待回收」标记）；运维动作：刷新状态、清理空闲连接（只关空闲 keep-alive、保留路由池）、回收空闲池（按空闲 TTL 立刻回收）、重建连接池（强制换池，确认弹窗）、逐池「关闭」、3 秒自动刷新开关；操作结果同时以行内提示与右上角通知反馈，并展示最近运行时事件（连接池重建、审计队列丢弃、DB 探针失败、健康状态变化）</td>
    </tr>
    <tr>
      <td style="white-space: nowrap;">关于</td>
      <td>版本与功能简介（展示内置插件能力）</td>
    </tr>
  </tbody>
</table>

管理台支持**主题切换**：右上角三个图标按钮分别是「跟随系统 / 浅色 / 深色」，默认深色（也就是原来的配色，深色下所有色值未变），选择存在 `localStorage` 的 `akm.theme`，切换即时生效、刷新后保持；「跟随系统」会随系统的浅色/深色偏好实时切换。实现是两套 CSS 变量 token（`akm/templates/_styles.html` 里的 `html` 与 `html[data-theme="light"]`），再由 `akm/templates/_layout.html` 的 tailwind.config 把 `surface` / `border` / `gray-*` / 各强调色的文字档映射到这些 token，因此模板里不出现 `dark:` 变体，后续新增页面只要沿用同一套类名就自动跟随主题；首屏前会在 `<head>` 里先把 `data-theme` 落到 `<html>` 上，避免闪一下深色。注意：插件自带的前端页面不在管理台布局内，需要各自接入——插件页自带一套与管理台同档位的 CSS 变量（`:root` 深色 + `html[data-theme="light"]`），直接读同一个 `akm.theme` 键并在首屏前落到 `<html>` 上，管理台切换主题时通过 `postMessage` 与同源 `storage` 事件即时同步（三条通道的完整实现与验收清单见 `docs/design/plugin-system.md` 的 9.3 节）。当前 `markdown_kb`、`dafeiyu`、`prompt_booster` 三个有菜单插件已接入；`agent_chat` 的构建产物仍只按系统外观判断，是唯一已知未完全兼容项。

浅色主题的视觉细节（2026-11 修正）：① **字体**不再全局用等宽——`body` 走系统 UI 字体栈（`-apple-system` / `PingFang SC` / `Microsoft YaHei`），等宽只留给 `code` / `pre` / 模型名，数字对齐靠 `.token-number` 的 `tabular-nums`；② **卡片阴影**由 `.bg-surface-light.border.border-border` 统一注入 `--c-card-shadow`（浅色两段叠加、深色极弱），侧栏不浮起；③ **状态徽标**（`.status-2xx` 等 7 个类）浅色下覆盖成「浅底深字」淡色标签，不再沿用深色主题的深底浅字；④ 浅色最淡一档灰 `--c-gray-600` 压到 `111 118 131`，在白卡上从 2.54 提到 4.57（达标 WCAG AA）。

**侧边栏导航**：侧栏条目是普通链接（整页加载，无 SPA 路由）。点击当前已选中的菜单项时不会再触发整页刷新——`akm/templates/_toggle_sidebar.html` 在 document 捕获阶段拦截「同源且 pathname 与当前页一致」的 `#sidebar` 链接，只把焦点交回该项；带 `target` / `download` / 修饰键（Cmd、Ctrl、Shift、Alt）点击一律放行，保留用户另开标签页的意图。判断用 pathname 而非整条 href，因此插件宿主页带 `?tab=` 参数时点同一菜单也不会刷新。

**组件优先原则**：管理台交互统一优先用 `akm-ui.js` 里的自建组件（`akm-modal` / `akm-drawer` / `akm-combobox` / `akm-notify` / `akm-switch` / `akm-pagination` 等），少用原生 `alert` / `confirm` / `prompt` 与原生 `<select>`——原生控件的弹出层由系统绘制，深浅色、圆角、层级都不受页面控制，在浅色主题下尤其割裂。插件页（`/plugins/{name}/raw`）由宿主自动注入带版本号的 `akm-ui.js`，因此插件同样可以直接使用这些组件，接入说明见 `docs/design/plugin-system.md` 的 9.4 节。

**插件市场安装不再让弹窗重新 loading**：此前安装/更新成功后调 `loadMarket()`，整个弹窗会被换回「拉取插件市场…」骨架并重置到第 1 页。现在成功后只在本地把该插件标记为已安装、**只替换这一张卡片的状态区**（`data-market-state`）为「已安装 vX.Y.Z」，当前页码、其它卡片与滚动位置都不动；进度仍由右上角通知的进度条展示。安装确认也从原生 `confirm()` 换成 `akm-modal`（带 `role="dialog"` 与焦点管理）。

管理台内部的通用 Web Component 约定见 `docs/design/web-components.md`，当前统一沉淀了开关、分页、分段按钮、空态、弹窗、抽屉、设置卡片和折线图（`akm-line-chart`）、环形图（`akm-donut-chart`）等基础壳组件，供后续页面复用。

仓库当前还提供一个**默认关闭**的 `markdown_kb` 插件，提供 Markdown 知识库、RAG 检索增强生成能力。其「自动注入」也**默认关闭**：开启插件并开启插件配置里的 `auto_inject` 后，才会对 `chat / messages / responses` 三类文本请求自动抽取最后一个用户问题检索并注入参考资料；关闭时可使用管理台 query / ask 或 `/api/markdown-kb/query`、`ask` 手动使用知识库。v0.1.3 起插件还新增了独立开关 `inject_project_context`（同样默认关闭）：开启后为每个绑定过工作区的项目在插件数据目录下自动维护 `context.md` / `memory.md`（项目级上下文 + 最近修改记忆，不进知识库索引，与 `auto_inject` 互不影响），带工作区信号的请求会在会话首轮注入项目上下文、后续轮次仅在记忆版本更新时轻量刷新（若希望每个请求都带全量项目上下文，可再开启 `inject_project_context_each_turn`，默认关闭）；老项目可在插件加载时自动回填，也可调用 `POST /api/markdown-kb/projects/init` 手动补齐；`context.md` 的“首次生成 / 增量更新”由本地模型完成（只依据一次性读取的真实仓库材料，≤150 行固定章节，1 天冷却，无模型时保留现状）。v0.1.4 起信号抽取做了严格化与目录防御：只认会话开头少量消息里的完整环境块 / 系统级工作目录信号，对话正文里的 `Working directory:` 字样不再触发，且自动建项目只面向真实存在的目录，避免产生垃圾项目与无意义生成。该插件的检索接口还以 **MCP（HTTP）** 方式暴露，配置为 `{"type": "http", "url": "http://127.0.0.1:{port}/api/markdown-kb/mcp"}` 即可接入支持 HTTP 的 MCP 客户端（如 Claude Desktop / Cursor）。详见 [plugins/markdown_kb/README.md](plugins/markdown_kb/README.md)。

仓库还提供一个**默认关闭**的 `dafeiyu`（大肥鱼桌宠）插件，**仅 macOS**：把 AKM 转发链路状态映射成一只原生桌宠——无边框透明置顶窗口里的角色会随请求进入思考、成功或失败，气泡同时显示最近一次请求结果与 DeepSeek 余额（长回复按宽度换行、逐字打字机显示）。状态来源是 AKM 的请求生命周期（`on_request → thinking`、`on_response → success/error`），不是 DSH 的会话事件，因此没有「查找/修改/执行」这类工具语义；`on_upstream_error` 只做展示、不返回策略动作，重试与换 Key 仍由 `error_handler`、`fallback_router` 决定。桌宠跑在独立 pyobjc 子进程里（AppKit 事件循环独占主线程，不能塞进 FastAPI），反向轮询 `/api/dafeiyu/state`；关闭桌宠不影响代理转发。**素材来自上游 [`PC2005-cloud/dsh-pet`](https://github.com/PC2005-cloud/dsh-pet)**（16 组动作 / 3444 帧 / 59MB WebP，MIT 授权，随本仓库 git 提交但不进插件市场 zip），授权与代码分离，详见 [plugins/dafeiyu/README.md](plugins/dafeiyu/README.md#素材来源与授权)。

## 配置

所有配置保存在 `~/.akm/config.json`（首次启动自动创建），服务启动时读取，缺失项自动用默认值补全。命令行可用 `akm config get <项>` 查看、`akm config set <项> <值>` 修改单个配置项。

保存后多数配置项即时生效；连接池、出站代理相关项保存后会自动重建 HTTP 连接池，无需重启服务。

### 默认配置

```json
{
  "auto_open_admin": true,
  "log_retention_days": 30,
  "server_port": 8800,
  "log_request_body": false,
  "log_response_body": false,
  "stream_capture_max_bytes": 262144,
  "stats_include_estimated_usage": false,
  "cost_stats_enabled": false,
  "json_viewer_max_text_length": 600000,
  "image_supported_models": "gpt-image-2",
  "image_request_timeout_sec": 300,
  "wake_recover_delay_sec": 8,
  "use_native_user_agent": true,
  "launch_at_login": false,
  "menu_bar_show_usage": false,
  "auto_update": true,
  "update_cache_cleanup": true,
  "text_log_rotation": false,
  "log_file_max_mb": 5,
  "http_proxy_enabled": false,
  "http_proxy_url": "",
  "http_client_max_connections": 8,
  "http_client_max_keepalive": 2,
  "http_client_max_pools": 64,
  "http_client_idle_ttl_sec": 120.0,
  "http_client_connect_timeout_sec": 10.0,
  "proxy_max_key_tries": 20,
  "proxy_max_retries_per_key": 2,
  "proxy_retry_backoff_base_sec": 0.5,
  "proxy_default_timeout_sec": 120.0,
  "proxy_request_deadline_sec": 120.0,
  "rate_limit_cooldown_sec": 60,
  "audit_queue_maxsize": 512,
  "usage_query_check_interval_sec": 60,
  "stats_cache_ttl_sec": 60
}
```

### 服务、日志与存储

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `server_port` | `8800` | 服务端口 |
| `auto_open_admin` | `true` | 启动时自动打开管理台 |
| `log_retention_days` | `30` | 审计日志保留天数（超期日志在服务启动与系统唤醒恢复时自动清理并 VACUUM） |
| `log_request_body` | `false` | 是否记录客户端请求体、最终上游请求体与客户端/上游请求头快照（不依赖协议转换；含完整对话内容，占用空间大；轻量来源头始终记录） |
| `log_response_body` | `false` | 是否记录上游原始响应体和客户端响应体（不依赖协议转换；占用空间大，关闭不影响统计） |
| `update_cache_cleanup` | `true` | 自动清理 `~/.akm/updates/` 历史更新包与旧版本 `.app` 备份，只保留最新更新包与回滚备份（启动与唤醒时执行；仅显式设为 `false` 才关闭） |
| `text_log_rotation` | `false` | 自动轮转数据目录根下的 append-only 文本日志（`error.log`、`keys.log`、`wake_recovery.log`、`plugin.launch.log` 等），超过阈值转存为 `.1` 并保留一代；默认关闭，需显式设为 `true` 开启 |
| `log_file_max_mb` | `5` | 单个文本日志的轮转阈值（MB），仅在上一条开启时生效 |
| `secret_backend` | `file` | 主密钥存放后端：`file`（默认，`~/Library/Application Support/AKM/secret.key`，0600）/ `keychain`（macOS 钥匙串，入口是 `akm secret migrate --to keychain`）。默认保持文件后端，是因为钥匙串路线尚未在**签名打包后的 `.app`** 上做过端到端验证（v0.1.52 起构建改用稳定签名身份，身份不再随重建/自更新变化，「换签名导致钥匙串读取弹授权框」这一风险已基本消除，但实测仍是改默认值的前置条件）；完整取舍与恢复方式见 [docs/design/key-custody.md](docs/design/key-custody.md) |
| `stream_capture_max_bytes` | `262144` | 流式响应内存捕获上限（用于审计和 token 统计，默认 256KB） |
| `json_viewer_max_text_length` | `600000` | JSON 查看器超长文本阈值（超过后仅允许下载原文） |

### macOS 原生功能

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `launch_at_login` | `false` | 开机自启动（仅打包后的 `.app` 生效） |
| `menu_bar_show_usage` | `false` | 菜单栏显示今日用量（Token 数 / 费用交替展示） |
| `auto_update` | `true` | 自动更新：发现新版本后静默下载 zip 并替换重启（有在途请求时先等待其结束）；关闭后需手动「检查更新」确认 |
| `wake_recover_delay_sec` | `8` | 菜单栏应用收到系统唤醒事件后，执行本地 ready 检查与上游探活前的等待秒数；VPN/Wi-Fi/代理恢复偏慢的机器可调大 |

### 图片

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `image_supported_models` | `gpt-image-2` | 图片生成/编辑模型列表（逗号分隔，首项作为 `/v1/images/generations`、`/v1/images/edits` 未显式传 `model` 时的默认回填值；仅在存在 active key 支持该默认模型时自动补齐，否则接口直接报错） |
| `image_request_timeout_sec` | `300` | 图片请求超时（秒），比聊天接口更宽松；作用于图片生成/编辑接口与 CLI 本地图片调用链路，设置页不单独展示 |

### Agent

`/v1/agent` 多轮智能体（Agent Loop）的 `agent_*` 配置项（在 `~/.akm/config.json` 中归组于嵌套的 `agent_config` 对象下，内存加载与前端展示仍以扁平键名呈现）及完整文档见 [`akm/agent_runtime/agent.md`](akm/agent_runtime/agent.md)。`agent_config.agent_enabled` 与 `agent_config.flow_enabled` 是总开关（均默认 `true`）：设 `false` 后服务启动时不初始化 Agent Loop / WorkflowEngine、不注册对应路由（`/v1/agent`、`/v1/flow`）、不注入对应内置工具。工具按需加载（`agent_tool_gateway_enabled` / `agent_tool_gateway_threshold`，默认开启）在可下发工具数超过阈值时把长尾工具折叠为 `akm_list_tools` + `akm_call_tool`，详见 agent.md「工具按需加载」。

### 出站代理

仅作用于 AKM 访问上游供应商的请求（主转发连接池与连通性测试），不是系统 VPN，不影响本机其它软件；SOCKS 依赖运行环境中的 `socksio`。

AKM 的 HTTP client 固定关闭 `trust_env`：不读取系统环境变量中的 `HTTP(S)_PROXY` / `ALL_PROXY` 代理，出站代理只由上述配置控制。TLS 信任库不走 httpx 默认（certifi），而是由 `http_client_pool.build_upstream_ssl_context()` 显式解析：优先使用 `SSL_CERT_FILE`（打包后的 `.app` 启动时指向自带的 `Resources/openssl.ca/cert.pem`），其次 certifi 的 `cacert.pem`，都不可用时回退系统默认 CA。

这样可避免 certifi 首次使用时把 `cacert.pem` 解包到系统临时目录、临时文件被系统清理后再构造 client 时抛 `FileNotFoundError` 的历史缺陷（ENOENT）：该缺陷曾让主转发连接池在构造期失败，被降级成一次「无法创建到上游的 HTTP 客户端」并频繁切换 Key。连通性测试同样使用该稳定证书上下文。

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `http_proxy_enabled` | `false` | 是否启用出站代理 |
| `http_proxy_url` | `""` | 代理地址，如 `http://127.0.0.1:7890` 或 `socks5://127.0.0.1:1080`；也可写 `host:port`（自动补 `http://`） |

保存后自动重建 HTTP 连接池使配置立即生效。

### 上游连接池

控制 AKM 访问上游供应商时的并发连接数，通过 `config.json` / CLI 调整（设置页不单独展示）。

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `http_client_max_connections` | `8` | 每个上游路由（provider/key/model/path）的最大并发连接数，超出后阻塞等待 |
| `http_client_max_keepalive` | `2` | 每个路由的 keep-alive 连接数，应 ≤ `max_connections` |
| `http_client_max_pools` | `64` | 不同路由组合的池数量上限，超出时按 LRU 淘汰旧池 |
| `http_client_idle_ttl_sec` | `120` | 路由池空闲超过此秒数后自动关闭回收 |
| `http_client_connect_timeout_sec` | `10` | TCP 连接建立的超时秒数 |

修改保存后立即重建连接池；连接池的实时状态（池数量、单池连接上限、逐池连接与排队明细）可在管理台「连接池」页（`/pool`）查看，也可通过 `/api/pool/status` 或 `/debug/runtime` 读取。

### 转发与重试

控制请求转发时的 Key 选择与重试策略，通过 `config.json` / CLI 调整（设置页不单独展示）。

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `proxy_max_key_tries` | `20` | 选 Key 的最大尝试次数，防止无限循环；所有 Key 均不可用时返回 503 |
| `proxy_max_retries_per_key` | `2` | 单个 Key 在 5xx 或连接/超时错误时的最大重试次数 |
| `proxy_retry_backoff_base_sec` | `0.5` | 重试退避基础等待秒数，实际等待 = 基数 × 2^attempt |
| `proxy_default_timeout_sec` | `120` | 聊天等非图片请求的默认上游超时秒数；图片接口另有独立的 `image_request_timeout_sec` |
| `proxy_request_deadline_sec` | `120` | 单次上游连接的硬性总死限秒数：以 event-loop 级超时兜底 httpx 各阶段超时（read/write/connect/pool）管不到的卡点（主要是 DNS 解析——httpx 的 `getaddrinfo` 跑在线程池无超时保护，休眠唤醒/网络栈黑洞时单次解析可阻塞数十分钟到数小时，实测出现过单次 7301s）。死限触发后按网络超时失败处理并自动重试/切换 Key；`0` 关闭该保护 |
| `proxy_first_byte_timeout_sec` | `12` | 流式首字节超时秒数：上游返回 2xx 后迟迟不产出第一个响应体字节时视为“假成功”，关闭该 Key 并自动切换下一个重试；`0` 关闭该保护 |

流式转发时会额外做一层 SSE 兼容性保护：个别中转上游（如 agentrouter.org）会在正常的 `data: {…}` 分片之间插入一行裸 `data: null`（data 值为 JSON null），这不符合 OpenAI SSE 约定（data 应为对象或 `[DONE]`），会直接导致 opencode/@ai-sdk 等在解析时抛 `Type validation failed: Value: null` / `invalid_union expected object received null path=[]`。网关在纯字节透传路径上会按 SSE 事件维度识别并丢弃这类异常事件（含其事件分隔空行），其余内容原样透传，不影响正常流式返回。

### Key 管理、审计与用量

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `rate_limit_cooldown_sec` | `60` | 被 429 限流后的冷却秒数，冷却期满后 key 自动恢复 active |
| `audit_queue_maxsize` | `512` | 审计日志异步队列上限，满后丢弃新增日志 |
| `usage_query_check_interval_sec` | `60` | 用量查询后台扫描间隔（秒） |

### 统计与费用估算

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `stats_include_estimated_usage` | `false` | 首页统计是否计入估算 token（`usage_estimated_light`），默认关闭更保守；设置页不单独展示 |
| `cost_stats_enabled` | `false` | 首页费用估算开关（不能替代供应商账单） |
| `cost_pricing_source` | `snapshot` | 取价来源。**手写单价表已移除**，只有 `snapshot`（models.dev 目录）一种；老配置里的 `manual` / `hybrid` 会被自动归一化成 `snapshot` |
| `models_dev_official_fallback` | `true` | key 的供应商名下没有该模型时，是否按原厂价兜底；关闭后这类请求费用按 0 计 |
| `models_dev_prefer_providers` | `openai,anthropic,deepseek,google,xai,moonshotai,zai,minimax,alibaba` | 官方兜底的查找顺序 |
| `models_dev_sync_enabled` | `true` | 是否允许后台按间隔自动刷新目录数据 |
| `models_dev_sync_interval_hours` | `24` | 自动刷新间隔（小时，夹紧到 1~720） |
| `stats_cache_ttl_sec` | `60` | 首页统计缓存有效期（秒） |

### models.dev 目录数据（价格 / 上下文 / 能力元数据）

费用估算与 `/v1/models` 的供应商信息来自 [models.dev](https://models.dev) 的公开目录数据：运行时拉取并入库 `~/.akm/akm.db` 的三张表（`models_dev_providers` / `models_dev_models` / `models_dev_meta`），**不写 JSON 文件、也不写进 `config.json`**。

- **拉取**：`https://models.dev/api.json`（约 5.9 MB；注意 `/json` 会 302 跳首页）。带 `ETag` 条件请求，远端未变化时返回 304、不重写本地数据。
- **过滤**：`cost` 为 `null` 或缺失的模型跳过；`0/0/0/0` 这类全 0 价**保留**（代表免费或订阅渠道）；某供应商下所有模型都被跳过则整条供应商剔除。实测入库 221 个供应商 / 8457 条模型，约 900 KB。
- **取价三段式**：① key 的供应商存在且名下有该模型 → 用它在该供应商下的价；② 不匹配时按 `models_dev_prefer_providers` 的原厂顺序兜底（受 `models_dev_official_fallback` 控制）；③ 都失败按 0。不做跨供应商的盲目猜价。
- **同步方式**：**服务启动时自动同步一次**（新装即开箱有价），之后按 `models_dev_sync_interval_hours` 定期刷新；也可手动用 CLI `akm pricing`（`--force` 忽略 ETag 重下、`--status` 只看状态）或管理台设置页「费用统计 → 取价数据源」里的「立即同步」。
- **同名兜底**：官方改名导致第三方中转的旧名对不上时（如官方 `deepseek-flash` vs 中转 `deepseek-v4.1-flash`），按模型的 `family` 回退到官方同系列的价；完全没在目录出现过的名字仍按 0 计。
- **离线可用**：同步失败不影响启动与转发，旧数据继续生效，错误写入 `~/.akm/error.log`。

### 换模型 / 降智检测（审计标记）

审计日志新增两列：`response_model`（上游**原始响应**里的 model 名，取不到留空）与 `model_mismatch`（`NULL`=没取到、`0`=一致、`1`=被换）。用于发现三方中转站偷偷替换模型。

- 比较前会归一：小写、去 `vendor/` 前缀、去日期/版本后缀，避免把 `deepseek/deepseek-v4.1-flash` 与 `deepseek-v4.1-flash` 这类无害差异误判。
- 取的是**上游原始响应**，不是协议转换后给客户端的内容——转换器可能重写 `model`，从转换后内容取会误报。
- 日志页在模型名后显示 `⇄` 标记，悬浮给出「请求 X → 实际 Y」；顶部「**降智**」按钮只筛 `model_mismatch=1` 的记录。流式与非流式（Chat / Responses / Messages 三种协议）都会记录。
- 按钮文案叫「降智」是因为实测这类不一致几乎都是中转站把请求换成了更便宜、更弱的模型；但**判定依据只是「不一致」，不代表方向**（理论上也可能被换成更强的模型）。

### 协议能力不由 models.dev 决定

`Agent` 的 `supports_responses` / `supports_chat` / `supports_messages` / `messages_use_anthropic_path` 等仍以 `akm/agent.py` 的 `BUILTIN_AGENTS` 与用户自定义 agent 为准。models.dev 的 `npm` 字段只作为新建自定义供应商时的初始勾选建议（如 `@ai-sdk/openai` → Chat + Responses），`/anthropic` 默认永远关闭。

> 反例：内置 `deepseek` 实际支持 Responses、Messages 与 `/anthropic`，但 models.dev 给它的 `npm` 是 `@ai-sdk/openai-compatible`——按 npm 推导会丢掉这三个能力，所以绝不能用它覆盖已有配置。

### 原生透传（`use_native_user_agent`）

**默认值自 v0.1.57 起改为 `true`（无需手动配置即启用）**，置 `false` 可回退为固定 `akm/<version>`。启用**原生透传**后：User-Agent 透传客户端原始值（无则回退 `akm/<version>`），同时把客户端携带的请求头一并带给上游（排除 `Authorization`/`Content-Type`/`User-Agent` 及 `host`/`content-length`/`connection`/`accept-encoding` 等由本服务重建的认证与传输基础设施头），使依赖身份/会话头的上游网关（如 Codex 官方接口，要求 `originator`、`x-codex-turn-metadata`、`x-openai-internal-codex-responses-lite` 等原生标识）能识别为原生客户端。`Authorization` 始终替换为所选 Key 的密钥，不透传客户端认证头。未开启时，上游请求固定使用 `akm/<version>` 标识。

若需要比原生透传更精细的头变换（重命名/补缺/加前后缀，并同时改写 `User-Agent`/`Content-Type`/`accept`），可用 `header_toolkit` 插件：读取客户端原始请求头快照按规则写入上游；`from_header` 支持逗号分隔多候选源顺序优先匹配。两者**叠加而非互斥**：开启原生透传时，客户端业务头先整体透传保留，插件在其上增量补写/覆写声明的头（如把 codex 会话 id 合成 `x-opencode-session` 补给要求该头的上游）；未开原生透传时插件单独生效。认证与传输基础设施头始终由本服务重建，插件与透传均不能覆盖（详见 `plugins/header_toolkit/README.md`）。

## 数据与日志存储

Key 和日志数据存储在 `~/.akm/akm.db`（SQLite）。另外，Key 的增删改、启停和模型刷新会额外追加写入 `~/.akm/keys.log`，它的定位是“Key 配置/状态审计日志”，主要用于复盘谁在什么时间改了哪些 Key 元数据，不包含 `api_key` 明文；事件名统一采用 `key.config.*`、`key.status.*`、`key.models.*` 这种层级化审计风格。代理转发过程中因上游 401/403/402/429 触发的自动降级（禁用/限流）同样会追加写入 `key.status.changed`（含 before/after 状态与触发原因）到 `~/.akm/keys.log`，并同步写入 `~/.akm/error.log`（source 为 `proxy.auto_disable`），避免“无痕禁用”导致难以追溯。菜单栏应用的休眠恢复链路会单独把关键节点追加写入 `~/.akm/wake_recovery.log`，采用逐行 JSON 的形式记录收到唤醒、去抖跳过、等待、探针结果、重启动作和最终恢复结果；插件管理器会把每个启用插件的 `on_load` 结束状态及汇总追加写入 `~/.akm/plugin.launch.log`，用于判断插件是否真正进入 `runtime_ready`。系统内部错误（全局异常、代理转发失败、用量查询异常、插件加载失败等）会以逐行 JSON 写入 `~/.akm/error.log`，不再将 traceback 或内部报错详情返回给客户端；客户端仅收到通用错误提示，排障时请查看该文件。运行时卡顿、请求堆积、连接池重建等问题请优先查看 `/health/detail` 与 `/debug/runtime`。

`~/.akm` 会在服务启动和系统唤醒恢复时执行一次本地数据维护（`akm.cleanup.run_auto_maintenance`），各步骤互相独立、任一步失败不影响其余：① 按 `log_retention_days` 清理过期审计日志并回收 SQLite 空间（始终执行）；② 清理 `~/.akm/updates/` 下的历史更新包与旧版本 `.app` 备份，只留最新更新包与一个回滚备份（受 `update_cache_cleanup` 控制，默认开启，正在下载/替换的文件有 10 分钟宽限期），并在该开关开启时永久删除旧版遗留的 `~/.akm/agent_sessions/`；③ 轮转数据目录根下的 append-only 文本日志（受 `text_log_rotation` 控制，默认关闭，阈值 `log_file_max_mb`）。清理不会删除 `config.json`、`secret.key`、`akm.db`、`plugins/`、`markdown_kb/` 等用户数据与插件目录（仅会清除已废弃的 `agent_sessions/`）；设置页「日志与存储」提供更新包清理与文本日志轮转开关。

用于解密 `akm.db` 中 `api_key` 的主密钥默认存放在 `~/Library/Application Support/AKM/secret.key`（目录 0700、文件 0600，创建时即按该权限落盘，读取时发现权限过宽会自动收紧并告警）；老版本存放在 `~/.akm/secret.key` 的密钥会在首次读取时**复制**到新路径完成迁移，**原文件保留**以便回滚。密钥有历史密钥机制：`akm secret rotate` 后新密文用新密钥，旧密文由历史密钥解开，并把库里存量 `api_key` 重新加密（单事务提交，解不开的行单独列出而不会阻塞整次轮换）。**生成新主密钥是唯一不可逆的动作**（会让已存 `api_key` 永久不可解），因此明文文件缺失时会先用 macOS 钥匙串里的同一把密钥兜底，确实找不到任何来源才会生成新的；清理明文文件同样要求 `secret_backend` 已切到 `keychain`、且磁盘上每个密钥文件的内容都与当前密钥环逐一比对一致，否则直接拒绝。轮换与迁移在服务运行时会提示先重启服务（运行中的进程仍持有旧密钥）。可选的 macOS 钥匙串后端（`secret_backend=keychain`）与上述安全语义见 [docs/design/key-custody.md](docs/design/key-custody.md)。**它是已存 Key 的唯一解密凭据，且不参与日志与清理流程；文件丢失后已存 `api_key` 不可恢复**，需要迁移或换机时请先用 `GET /api/keys/export` 导出明文备份。

## 本地智能体接入指引

如果需要给本地智能体接入图片能力，优先使用仓库内置的 `skills/akm-image-local/SKILL.md`。这个 skill 的定位是让图片生成与编辑统一走本地 AKM 服务，而不是继续依赖单独的图片 MCP 网关；它已经约定了默认模型、尺寸、质量和提示词组织方式，适合直接复用到智能体工作流中。

如果需要给本地智能体接入 Markdown 知识库文档同步能力，仓库提供 `skills/markdown-kb-auto-sync/SKILL.md`，详见 [plugins/markdown_kb/README.md](plugins/markdown_kb/README.md)。

底层实际调用仍然是下面两个本地命令：

- `akm image generate <prompt>`
- `akm image edit <image_path> --prompt <prompt>`

这两个命令都会请求本地代理，成功时只输出原始 JSON，便于 skill 或其他外部程序直接解析 `data[].url` 或 `data[].b64_json`。其中 `image edit` 会自动把本地文件组装为 `multipart/form-data`，调用方无需自己处理上传细节。

## API 端点

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/v1/chat/completions` | OpenAI Chat Completions 接口（按 `model` 选 key；必要时会按目标 key 的 provider 能力做协议转换） |
| POST | `/v1/messages` | Anthropic Messages 接口（兼容 Claude Code，非 OpenAI 格式；按 `model` 选 key；必要时会按目标 key 的 provider 能力做协议转换） |
| POST | `/v1/responses` | OpenAI Responses API 接口（Codex 兼容；按 `model` 选 key；必要时会按目标 key 的 provider 能力做协议转换） |
| POST | `/v1/embeddings` | Embeddings 转发接口（按 `model` 选 key 后纯透传，不做协议转换） |
| POST | `/v1/rerank` | Rerank 转发接口（按 `model` 选 key 后纯透传，不做协议转换） |
| POST | `/v1/images/generations` | Images Generations 转发接口（仅透传，不做协议转换；未传 model 时仅在存在支持该模型的 active key 时默认补 `gpt-image-2`，否则直接报错） |
| POST | `/v1/images/edits` | Images Edits 转发接口（接收 `multipart/form-data` 纯透传；未传 model 时仅在存在支持该模型的 active key 时默认补 `gpt-image-2`，否则直接报错） |
| POST | `/v1/agent` | Agent 端点：接收多轮对话请求，编排 LLM 工具调用循环（详见 [`akm/agent_runtime/agent.md`](akm/agent_runtime/agent.md)）。受 `agent_config.agent_enabled` 总开关控制，关闭后路由不注册 |
| POST | `/v1/agent/compact` | 手动压缩 Agent 上下文：传入当前对话 `messages`，把早期历史归纳为摘要并替换（等价于 `akm_compact_context` 的 force 模式），响应含摘要文本与保留后的消息列表（详见 [`akm/agent_runtime/agent.md`](akm/agent_runtime/agent.md)「上下文压缩」）。同样受 `agent_config.agent_enabled` 控制 |
| GET/POST | `/v1/tasks` | 定时任务接口：列表 / 创建（`agent_call`、`usage_query` 类型）；配套 `GET/PUT/DELETE /v1/tasks/{id}` 与 `POST /v1/tasks/{id}/run` 立即执行 |
| GET/POST | `/v1/flow` | 工作流引擎（DAG）：工作流 CRUD、内置模板实例化、运行管理；配套 `GET/PUT/DELETE /v1/flow/workflows/{id}`、`POST /v1/flow/workflows/{id}/runs` 启动运行、`GET /v1/flow/runs` 分页、`GET /v1/flow/runs/{id}`、`POST /v1/flow/runs/{id}/cancel`、`GET /v1/flow/runs/{id}/events` SSE 事件流（详见 [`akm/flow/flow.md`](akm/flow/flow.md)）。全部路由受 `agent_config.flow_enabled` 总开关控制，关闭后不注册 |
| GET | `/v1/models` | 模型列表（OpenAI 兼容）。顶层保留 `id`/`object`/`owned_by`，并平铺扩展字段 `name`/`context_length`/`max_output_tokens`/`modalities`/`release_date`/`reasoning`/`tool_call`/`canonical_model_id`/`pricing`/`provider`。可选 `?capability=chat` 只返回可对话模型（排除图像生成 / embedding / 重排），不传则返回全量；`?detail=basic` 只回标准三字段 |
| POST | `/api/pricing/sync` | 同步 models.dev 目录数据（可选 `{"force":true}` 忽略 ETag 强制下载）；网络失败时保留旧数据并返回 `skipped` |
| GET | `/api/pricing/status` | 目录数据同步状态（最近同步时间 / 供应商数 / 模型数 / 被剔除供应商） |
| GET | `/api/pricing/providers` | 已入库的 models.dev 供应商列表（供 Key 管理页供应商下拉） |
| GET | `/health` | 健康检查 |
| GET | `/health/live` | 存活探针：仅表示服务进程仍在响应 HTTP |
| GET | `/health/ready` | 就绪探针：根据事件循环、审计积压、DB 探针等判断是否适合继续接流量 |
| GET | `/health/detail` | 详细健康状态：返回聚合状态、原因和关键运行时指标 |
| GET | `/debug/runtime` | 运行时诊断快照：返回进程 RSS、线程数、fd 数、审计队列和健康监护状态；审计队列会额外暴露 `stopped` / `worker_alive` 便于排查“服务存活但日志拒收” |
| GET | `/debug/runtime/history` | 最近运行时事件环形缓冲：返回连接池重建、审计队列丢弃、DB 探针失败、健康状态变化等事件 |
| GET | `/api/pool/status` | 连接池状态快照：聚合指标（池数量/上限、活跃/空闲/建连中/失败/过期连接、排队请求、累计路由请求、淘汰与失败计数）、配置、实例 id/运行时长、状态等级（`healthy`/`busy`/`idle`/`degraded`/`saturated`）与逐路由池明细（含每条连接与排队数），并附带最近运行时事件；连接池未就绪时返回 503 |
| POST | `/api/pool/action` | 连接池运维动作：`{"action":"close_idle_connections"}` 只关空闲 keep-alive 连接、`{"action":"evict_idle_pools"}` 按空闲 TTL 回收路由池、`{"action":"close_pool","pool_key":"..."}` 关闭单个路由池、`{"action":"rebuild"}` 强制重建连接池（复用最新配置）；返回 `message`、最新 `snapshot` 与 `events` |
| GET | `/api/keys` | Key 列表（脱敏，附带最近 10 次成功请求平均延迟、已同步的提供商模型列表、用量查询结果） |
| POST | `/api/keys` | 添加 Key |
| PUT | `/api/keys/{alias}` | 编辑 Key |
| PATCH | `/api/keys/{alias}/status` | 启用/禁用 Key |
| DELETE | `/api/keys/{alias}` | 删除 Key |
| POST | `/api/keys/{alias}/test` | 测试连通性（可选 body `{"api_path":"chat/completions\|responses\|messages","model":"…"}` 指定请求类型与模型；不传则按供应商能力选主接口、取模型列表首项） |
| POST | `/api/keys/refresh-models` | 批量刷新所有 Key 的提供商模型列表 |
| GET | `/api/keys/export` | 导出 Key 配置（含完整密钥） |
| GET | `/api/keys/{alias}/usage-config` | 获取用量查询配置（返回 `enabled` 开关与 `interval_m` 间隔两个独立字段） |
| PATCH | `/api/keys/{alias}/usage-config` | 设置用量查询配置（`enabled` / `script` / `interval_m` 各自独立，关闭开关不会清空间隔） |
| POST | `/api/keys/{alias}/usage-query` | 手动触发一次用量查询 |
| POST | `/api/keys/usage-query-all` | 批量触发所有已配置自动查询的 Key |
| GET | `/api/logs` | 审计日志（支持 status/days/key_alias 筛选；days 按自然日区间；可选 `hide_empty=true` 仅保留含请求体/响应体内容的可回放记录——判定任一请求体/响应体列有内容；可选 `hide_est=true` 隐藏 `usage_estimated_light` 且低延迟/低 completion 的元数据请求；费用估算开启时返回每条 `estimated_cost` 与 `cost_detail` 明细；每条附后端推导的 `source_label` 来源标签） |
| GET | `/api/logs/size` | 本地缓存占用（数据库 + WAL/SHM + `.log` 文件） |
| POST | `/api/logs/clean` | 清空日志 |
| POST | `/api/logs/clean-bodies` | 清空请求体/响应体及客户端、上游请求头快照，保留轻量来源头、元数据与统计列 |
| GET | `/api/stats` | Token 统计（支持 days 自然日范围：1=今天，7=近7天，30=近30天；返回 `by_key`/`by_model`/`by_provider`/`by_source`/`daily` 分桶，以及 `errors` 失败请求时序——days=1 为今天每小时 24 点，其余为自然日分桶，失败口径 status 非 2xx 且不排除无 key_alias 的记录；每个时间点带 `top_errors`（该时段前 3 条高频报错，文本折叠单行 / 截断 80 字符，error 为空回落 `HTTP <状态码>`）与同口径的 `requests`/`success`/`failed`/`success_rate`/`avg_ms`/`p50_ms`/`p95_ms`（延迟只统计成功请求的实测值，无样本为 null），并给出整段区间的 `errors.stats` 汇总） |
| GET/POST | `/api/config` | 配置读写 |
| GET | `/api/agents` | 供应商代理列表（内置 + 自定义） |
| POST | `/api/agents` | 添加自定义供应商代理 |
| PUT | `/api/agents/{name}` | 更新自定义供应商代理（不可改名） |
| DELETE | `/api/agents/{name}` | 删除自定义供应商代理 |
| GET | `/api/plugins` | 插件列表 |
| POST | `/api/plugins/{name}/toggle` | 启用/禁用插件 |
| POST | `/api/plugins/{name}/reload` | 热重载插件（手工更新源码后即时生效，无需重启） |
| DELETE | `/api/plugins/{name}` | 删除第三方插件 |
| POST | `/api/plugins/upload` | 上传 .zip 安装第三方插件 |
| GET/POST | `/api/plugin-config/{name}` | 插件配置读写 |
| GET | `/api/plugin-market` | 插件市场列表（plugins/plugins.json 索引，带 5 分钟缓存） |
| POST | `/api/plugin-market/{name}/install` | 从市场索引 zip_url 下载插件 zip（sha256 校验）并覆盖安装/更新 |
| GET | `/api/plugin-market/progress` | 查询插件市场安装/更新进度（前端进度条轮询） |

## Agent Loop

`POST /v1/agent` 提供多轮 LLM 工具调用编排能力：请求传入对话历史，以及可选的工具白名单或 `tool_options` 轻量开关，Agent Loop 内部循环调用 LLM → 解析 `tool_calls` → 执行工具 → 回传结果，直到 LLM 返回最终文本回复或达到最大轮次。Chat 可通过 `tool_options.search` 控制联网搜索、通过 `tool_options.image` 控制图片生成和编辑；`akm_read_image` 不受这两个 UI 开关控制，但只有 `agent_read_image_enabled=true` 时才会被服务端注册并自动注入。其余工具同样按当前注册状态及 `agent_*` 配置开关自动注入，新增或关闭普通工具不再需要更新前端 schema。每次 LLM 调用通过 `proxy.forward_request` 透传，自动复用 Key 选择、协议转换、重试等所有现有能力。内置 `akm_ask_user` 澄清工具支持**交互式提问**：AI 认为信息不足时可中断本轮、向用户反问确认（支持自由输入框 / 单选 / 多选三种模式，由 `options` / `multiple` 参数控制），用户回答后携带上下文续跑（非流式返回 `ask_user` 字段，流式下发 `ask_user` 事件）。流式模式下每个自然停顿点（当前轮输出完整收尾处）会下发 `turn_pause` 事件并携带工作消息快照，客户端可在回复中途插入引导（打断换方向或补充内容）后带着快照续跑，不会产生半截残话。「停止」与「立即发送」都会 abort 当前流：服务端**不保存会话**（`messages` 全由客户端传入），断连后只下发不带内容的 `cancelled` 事件，已生成正文靠 `model_delta` 实时推给前端、服务端不留副本；因此**被中断轮次的上下文由客户端负责回传**——流式正文只写 `segments`，`content` 要等 `final` 才回填，组装历史必须从 `segments` 汇总，否则半截回复会被当空消息丢掉（模型随后会声称看不到之前的对话）；工具调用结构同样从 `segments` 还原成「`assistant(tool_calls)` + 配对 `tool` 消息」（`tool_call` 事件带 `tool_call_id`，无 id 的旧数据跳过以免上游 400），「继续」也会把已输出的半截正文放进历史并提示模型从断点接着写。界面上的「已停止 · 继续」入口只在用户点「停止」时出现——「立即发送」与 `turn_pause` 中途引导同样 abort 当前轮，但那是程序自己换轮，只把这一轮就地收尾（清流式状态、把仍在 running 的工具段标为失败），不给续写入口。工具注入默认启用**按需加载**：可下发的服务端工具数超过 `agent_tool_gateway_threshold`（默认 10）时，长尾工具折叠为 `akm_list_tools`（查工具名与完整参数结构）+ `akm_call_tool`（按名字执行），只直连高频且单次用完即弃的工具（`akm_render` / `akm_render_schema` / 知识库 / skill / 读图与生图 / 联网搜索 / `akm_load_mcp`），文件与 shell 类刻意折叠；显式传 `tools` 的白名单路径不折叠，`agent_tool_gateway_enabled=false` 回到全量下发（详见 [`akm/agent_runtime/agent.md`](akm/agent_runtime/agent.md)「工具按需加载」）。

此外，`/v1/agent` 还支持**子 Agent 递归委托**：注入 `akm_subagent_spawn` / `akm_subagent_wait` / `akm_subagent_kill` / `akm_subagent_list` / `akm_subagent_status` 五个工具，主会话可以开启独立的子 Agent 子进程（子进程调用本机 `/v1/agent` 跑次级对话，进程级隔离、默认独立临时工作区），句柄式管理（spawn 返回 `task_id` → wait 等结果 / kill 终止；list 列出全部任务、status 查单任务详情与日志尾部）。嵌套层数由 `agent_subagent_max_depth` 控制（默认 `1`，即主会话能开子进程、子进程内不能再开下一级；调大可支持多级递归），并发上限 8，开关 `agent_subagent_enabled`（默认 `true`）。

完整文档见 [`akm/agent_runtime/agent.md`](akm/agent_runtime/agent.md)，涵盖请求格式、参数说明、配置、文件上传、联网搜索、图片生成/编辑、工作区文件工具、响应格式与 SSE 流式事件。

基于 `/v1/agent` 扩展为**独立桌面产品 akm-desktop**（Tauri + Python sidecar，一次性迁入后脱离 AKM）的设计文档在 `../desktop/docs/DESIGN.md`。该产品独立演进，AKM 代码不受影响。

## 工作流引擎（/v1/flow）

工作流引擎把「需求 → 方案 → 编码 → 审查 → 测试 → 交付」拆成 DAG 有向无环图：节点为步骤（LLM 节点执行提示词、`merge`/`router` 做流程控制），边上的 `condition` 决定分支走向、`loop` 边支持按预算重入（如审查不通过回到修复），多路并行节点会同时执行，全部前驱完成后才汇聚。节点输出以 `artifacts` 累积，供下游 `{{artifacts.xxx}}` 模板引用；LLM 调用复用 AKM 代理网关（自动选 Key / 协议转换 / 重试）。编码节点支持执行器（`data.executor`）：`pi-agent`（默认，本机 `pi` CLI）、`opencode-cli`（本机 Opencode CLI）；`codex-cli`（本机 Codex CLI）runner 已预留，暂回退到 `pi-agent`。支持内置模板（`standard_dev` / `hotfix` / `dual_model`）、人工审批、git worktree 沙箱、路径锁与工作区快照 diff。服务重启后引擎会自动清理 DB 中残留 `running` 状态的运行（进程内任务丢失的僵尸记录），统一标记为 `failed`。

完整文档见 [`akm/flow/flow.md`](akm/flow/flow.md)，涵盖 HTTP 接口、数据表、内置模板、运行变量、节点能力（LLM / 编码 / 审批 / worktree / retry）、执行器定位（pi / opencode / codex）、`agent_flow` 配置组与内置工具。

## 故障切换策略

> `error_handler` 插件接管错误处理策略，可在管理台「插件」页面配置最大重试次数、Key 切换上限，以及是否自动禁用/限流 Key（`auto_disable`，默认开启；关闭后遇到限流或认证失败仅切换 Key，不改变 Key 状态）。

| 状态码 | 行为 |
|--------|------|
| 2xx | 视为上游成功并直接透传 |
| 429 | 标记限流，60 秒冷却后恢复 |
| 401/403 | 禁用 Key |
| 402 | 禁用 Key（余额不足） |
| 5xx | 指数退避重试（同 Key 最多 3 次），失败后切换 Key |
| 连接/超时 | 指数退避重试后切换 Key |

Key 选择分两阶段：优先精确匹配当前 model 的 Key（按优先级依次尝试，已失败 Key 自动排除），精确匹配全部不可用时回退到 `models='*'` 的 Key。`*` 不再表示“无条件匹配全部模型”，而是表示“仅在保存为 `*` 时自动同步 `{base_url}/models`，并在这些提供商模型列表中参与匹配”；如果该 key 没有可用的 provider 模型列表，则不会参与 wildcard 匹配。

Key 的「模型」输入框支持 `对外名>上游名`。例如填写 `deepseek-test>deepseek-v4.1-flash` 后，`/v1/models` 只为这条规则列出 `deepseek-test`，客户端也用它请求；实际发往这把 Key 的请求使用 `deepseek-v4.1-flash`。多个条目用英文逗号分隔，不带 `>` 的名称原样转发。上游实际收到的模型名另存 `audit_logs.upstream_model`（`akm/db.py` 启动时自动加列，老库无需迁移）。换模型检测与该列比较，映射到不同上游名不会被误报；费用统计也优先用它取价，因此关闭请求体日志或日后修改 Key 映射都不影响历史估价。旧记录没有该列时按原 `model` 统计，口径不变。

请求未携带 `model`（或为空字符串）时直接返回「请求未指定 model，无法选择 API Key」（400），不进入选 Key 流程：空模型无法匹配任何模型的 provider 模型列表，历史上曾因通配兜底跳过包含检查而误选中 `models='*'` 的 Key，把空模型请求发往不支持空模型的上游（如 opencode.ai 对 `model=''` 返回 401），进而被故障切换误判为 Key 失效而自动禁用。定时任务（`agent_call`）未显式指定 `model` 时，会回填第一个 active Key 模型列表的首项作为默认模型。

> 应用重启后，数据库中残留的 `rate_limited` 状态会自动恢复为 `active`。
> Key 的 models 字段存储时自动规范化（去除逗号前后空格），防止匹配失败。
> Key 管理页仅在 `models='*'` 时会自动同步 `{base_url}/models`；`*` 不能和自定义模型同时使用。测试 wildcard Key 时也会直接使用这份已同步模型列表；如果列表为空，需要先保存或刷新模型。
> 含 `>` 的映射在 Key 卡片上只显示左侧公开名；CLI 传参时请给含 `>` 的模型名加引号，避免 shell 将其解释为重定向。

## 流式转发

请求转发跟随客户端的流式意图：`stream=true` 逐块透传 SSE，`stream=false` 直接请求上游普通 JSON 并原样或按协议转换后返回；流式结束后异步写入审计日志（完整响应体用于统计和对话回放）。流式响应的内存捕获有界（默认 `stream_capture_max_bytes` 256KB，超出保留头尾并记录 `stream_capture_truncated` flag）。

审计日志支持完整链路追溯（四段式）：`client_request_headers` / `client_request_body`（客户端原始内容，敏感头掩码，body 受 `log_request_body` 控制）/ `upstream_request_headers`（上游请求头）/ `upstream_response_body`（上游原始响应体，受 `log_response_body` 控制）；与既有 `request_body`（实际转发给上游的请求体）、`response_body`（发给客户端的响应）共同组成「客户端原始内容 → 上游实际内容」的完整链路。`request_body` / `response_body` 分别只受 `log_request_body` / `log_response_body` 控制，不依赖是否发生协议转换，原生透传也保存。JSON 请求快照在插件处理、协议适配和流式字段补齐后生成，包含最终的 `stream` 与 `stream_options.include_usage`；缺失上游快照时留空，不用客户端请求体兜底。multipart 仍只记录表单与文件元信息，不保存文件内容；全部 Key 失败时的最终结果暂不携带上游请求快照，也不汇集每次重试的请求体。`converted` 列仍独立记录代理请求是否发生协议转换，新数据为 `1` 或 `0`，旧数据为空时继续按转换后内容自动识别。轻量 `request_headers` 始终记录来源与徽章所需信息，较大的 `client_request_headers` / `upstream_request_headers` 快照仍受 `log_request_body` 控制。日志页详情抽屉提供「对话视图 / 客户端请求体 / 上游响应」三个常驻标签页，仅在成功请求且存在转换后内容时追加显示「转换请求体 / 转换响应体」标签页。

`request_headers` 会额外写入 `x-akm-source` 字段标记内部请求来源，便于在审计页区分三类自发调用：`chat`（`/v1/agent` 直接对话）、`task`（定时任务触发）、`flow`（工作流引擎 LLM 节点）；外部客户端发起的转发请求不含该字段。

对话视图渲染约定：markdown 标题收敛到 1.15em 以内，代码块/引用/表格有独立底色边框；纯工具调用轮次渲染为「🔧 调用工具 xxx」摘要，避免显示成空回复。

## 健康监护

当前版本已内置轻量监护：

- 后台心跳会周期性检测事件循环卡顿和 SQLite 探针状态
- AI 请求会登记 in-flight 请求数，流式请求会登记 active streams
- 审计日志写入已改为“有界队列 + 单 worker”模式：高峰期会优先保护主请求链路，队列满时丢弃新增审计日志，并把 backlog / dropped 信号暴露给健康探针
- 上游连续失败次数会被聚合进健康状态，便于区分“本地卡住”和“上游雪崩”
- 上游请求按 `provider/key_alias/model/upstream_api_path` 懒创建隔离 `http_client` 连接池，避免单个慢流式链路占满全局连接池后拖慢其他模型或 Key
- 当上游连续失败次数达到阈值时，服务会自动软重建隔离连接池管理器，尝试恢复异常连接池或脏连接状态

`/health/detail` 当前会暴露以下关键指标：

- `event_loop_lag_ms` / `max_event_loop_lag_ms`
- `inflight_requests`
- `active_streams`
- `pending_audit_tasks`
- `audit_queue_dropped`
- `db_consecutive_failures` / `db_last_latency_ms`
- `consecutive_upstream_failures`
- `http_client_recreate_count`
- `http_client_last_recreated_at`
- `http_client_last_recreate_reason`

`/debug/runtime` 面向排障使用，会额外补充：

- 进程 `pid`
- `rss_bytes`（当前进程 RSS）
- `thread_count`
- `gc_counts`
- `open_fds`（当前平台支持时）
- 审计队列状态与最近错误（含 `stopped`、`worker_alive`）
- `http_client.pool_count`、`max_pools` 与单池连接上限，以及实例 id、启动时间、累计计数（已路由请求 / 建池 / 空闲回收 / LRU 淘汰 / 手动关池 / 关连接 / 建池失败）

`/debug/runtime/history` 会保留最近一段运行时事件（环形缓冲），当前覆盖：

- 连接池软重建：`http_client.recreated`
- 审计队列丢弃：`audit.queue.dropped`
- DB 探针失败：`db.probe.failed`
- 健康状态变化：`health.status.changed`

## 供应商代理与插件系统

### 内置供应商

| 供应商 | Chat | Responses | Messages | 说明 |
|--------|------|-----------|----------|------|
| openai | ✓ | ✓ | - | 原生支持 Chat + Responses |
| deepseek | ✓ | ✓ | ✓ | 原生支持 Chat + Responses；Messages 走 DeepSeek 官方 Claude 兼容入口 |
| anthropic | - | - | ✓ | 不支持 Chat，自动转 Messages |

当 Key 的供应商不支持请求的 API 协议时，akm 自动进行格式转换，对客户端透明。例如 Codex CLI 通过 `/v1/responses` 调用 Anthropic Key 时内部自动转为 `/v1/messages`。

供应商代理管理新增了 `Messages -> /anthropic` 开关：

- `deepseek` 内置默认开启，请求 `/v1/messages` 时会自动转到 `/anthropic/v1/messages`
- 自定义供应商默认关闭；只有供应商的 Claude 兼容入口也挂在 `/anthropic/v1/messages` 时才需要开启

### 插件系统

akm 核心仅保留请求转发与审计日志，协议转换、模型匹配、错误处理等由插件接管：

| 插件 | 类型 | 必需 | 职责 |
|------|------|:---:|------|
| `protocol_converter` | converter | | Responses/Messages/Chat 三格式双向转换 |
| `model_matcher` | matcher | | 模型别名映射 + 拥塞/慢 Key 健康旁路（Key 匹配在内核 key_pool） |
| `error_handler` | handler | 默认开启 | 429 限流换 Key、5xx 指数退避重试 |
| `usage_quota_guard` | matcher | | 可选本地窗口配额：按 Key/模型限制请求次数和已观测 Token，超额时跳过 Key |
| `key_source_guard` | matcher | | 可选 Key 来源绑定：按客户端 `User-Agent` glob 限制指定上游 Key，未匹配时跳过该 Key |
| `header_toolkit` | filter | | 可选客户端请求头变换：读取客户端原始请求头，按规则重命名/补缺/加前后缀后写上游（`from_header` 支持逗号分隔候选源顺序优先；需内核 `client_headers` 透传） |
| `budget_gate` | filter | | 可选预算闸门：按全局/模型/用户累计估算费用，超预算阻断新请求 |
| `fallback_router` | handler | | 可选模型降级：指定错误后切到备用模型并重新选 Key |
| `data_filter_guard` | filter/post | | 可选请求脱敏（正则含原代码敏感规则）与响应安全拦截（流式字段级滑动窗口）；命中/换回逐条明细日志（`match_log`，默认只写掩码预览不落明文） |
| `webhook_notifier` | post | | 可选异步 Webhook / 原生 App 告警：上游失败、安全事件与慢请求去重通知 |
| `prompt_profiles` | filter | | 可选提示词配置集：按模型、接口和客户端叠加注入提示词 |
| `tool_policy_guard` | filter | | 可选工具策略：限制工具名称和客户端续接中的危险参数 |
| `mcp_tool_gateway` | app | | 可选 MCP/工具网关：注册本地 HTTP 工具、注入 tools 声明、受控调用 API |
| `response_schema_guard` | post | | 可选结构化响应校验：校验调用方声明的 JSON 格式与常用 Schema 字段 |
| `provider_health_probe` | app | | 可选供应商健康探测：提供 Key 连通性批量探测与脱敏状态快照 API |
| `frontend_static_server` | app | | 可选前端静态站点托管：访问 Vue/React 构建产物，支持自定义挂载路径与 SPA History 路由 |
| `agent_chat` | app | | 可选 `/v1/agent` Web 聊天界面：内置 AetherAI 对话窗口产物，启用后访问 `/chat` 即聊（思考/工具步骤聚合为可折叠的过程时间线，每步有人话标题与耗时） |
| `agent-tools` | app | | 可选离线工具箱：内置纯前端工具产物（JSON/YAML 格式化、时间戳、哈希、二维码、IP 查询、HTTP 请求调试等），启用后访问 `/tools` 即用 |

> `agent_chat` 与 `agent-tools` 的 `dist/` 由**仓库同级的前端项目**（`../chat` / `../tools`）构建，产物不进 git，重建与同步口径（构建命令、需同步的两处目录、`plugin.json` 改动后需重载）见 [docs/design/plugin-system.md](docs/design/plugin-system.md) 第二章。

插件位于 `akm/plugins/`（内置）、项目根目录 `plugins/`（项目本地）或 `~/.akm/plugins/`（第三方），通过管理台「插件」页面启用/禁用/上传，也可通过「插件市场」直接从 GitHub 仓库 `plugins/` 目录安装或更新（点击「选择 .zip 文件」旁的「插件市场」按钮，弹窗分页列出市场插件；已安装的第三方插件低于市场版本时，插件卡片上显示「更新」按钮，点击即从市场拉取最新 zip 覆盖 `~/.akm/plugins/{name}/`，下载过程以右侧通知组件进度条实时展示，已加载第三方插件覆盖后执行**热重载**即时生效、无需重启）。`error_handler`、`model_matcher` 为项目本地插件，首次加载默认开启，可随时禁用或从插件市场安装更新；model→key 的核心匹配在内核 `key_pool`，不受插件禁用影响。启用、禁用、安装、删除与第三方插件市场更新默认**热生效**；手工修改已加载插件源码后可通过插件卡片「重载」按钮（或 `POST /api/plugins/{name}/reload`、`akm plugin reload <名称>`）热重载即时生效，同样无需重启。单个插件导入或初始化失败只会跳过该插件。

每个插件实例拥有独立 `config`；`on_load` 返回 `False` 或抛异常时插件保持未就绪，残留的 API、插件页面和静态资源返回 503；管理台保存配置后调用 `on_config_changed` 刷新缓存状态。

各插件的完整功能、配置项、注意事项与更完整的 Hook/字段定义见 [docs/design/plugin-system.md](docs/design/plugin-system.md)（第十二章「内置插件功能与配置说明」）。每个插件的配置项速查（类型、默认值、说明）见 `plugins/<插件名>/README.md`（索引见 [plugins/README.md](plugins/README.md)「各插件独立文档」章节）。

#### 协议转换细节

`protocol_converter` 负责 Responses / Messages / Chat 三种格式的双向转换，按 `api_path` 自动选择适配方向。详细转换规则见 [plugins/protocol_converter/README.md](plugins/protocol_converter/README.md)。

### 自定义供应商

在设置页「供应商代理管理」可添加自定义供应商（如第三方中转站），定义其默认 base_url、认证头模板和协议能力，持久化到 `~/.akm/config.json`。添加后新建 Key 选择该供应商时可省略 base_url 和认证头。

自定义供应商做连通性测试时，会优先使用该供应商第一个启用的协议能力发起请求：优先级为 `Chat -> Responses -> Messages`。

若某供应商的 `/responses` 端点只接受 `type: "function"` 的工具，可关闭其 `supports_responses`（保留 `supports_chat`），让 Responses 请求改经协议转换为 Chat 通道发出；Codex 等客户端注入的 `web_search`、`file_search` 等内置工具会在转换时被过滤，避免上游返回 400（如 `tools.7.type`）。

Key 管理页「添加 Key」的供应商是**普通下拉**：默认固定列出 `openai` / `anthropic` / `deepseek` / `moonshotai`（Kimi）/ `zai`（Z.AI）/ `xiaomi` / `xai`（Grok）/ `alibaba`（Qwen）八项并排在最前，其后是 `/api/agents` 返回的自定义供应商。这八项同时注册在 `akm/agent.py` 的 `BUILTIN_AGENTS` 里，选中即可带出正确的默认 `base_url` 与协议能力（都是 OpenAI 兼容的 Chat 通道）。**显示名与存储值是两回事**：下拉里显示 Kimi / Z.AI / Qwen / xAI，而写进 `key.provider` 的是 models.dev 官方 id `moonshotai` / `zai` / `alibaba` / `xai`——这样才能与 models.dev 目录、费用估算取价对齐。下拉里没有的供应商，用设置页「供应商代理管理」先登记为自定义供应商。

`base_url` 是**自由输入框**，始终可编辑：选中供应商时若该输入框为空，会自动带入该供应商的默认地址一次，之后可以随意改成中转站地址，不会被锁定，也不需要先切到某个「自定义」状态。编辑存量 Key 时，若其供应商不在下拉候选里，回显会临时补一条同名选项，避免保存时把供应商写成空值。当保存的 `models='*'` 时，管理台会同步请求该提供商的 `{base_url}/models`，并把返回的模型列表缓存到当前 key，用于前端展示以及 wildcard 模式下的模型匹配；显式自定义模型时不会自动请求该列表。

```json
// ~/.akm/config.json 中 custom_agents 示例
{
  "custom_agents": {
    "dmxapi": {
      "default_base_url": "https://www.dmxapi.cn/v1",
      "default_auth_header": "{api_key}",
      "supports_chat": true,
      "supports_responses": false,
      "supports_messages": false,
      "messages_use_anthropic_path": false,
      "inject_max_completion_tokens": false,
      "inject_reasoning_effort": false,
      "map_metadata_user_id_to_user": true,
      "responses_force_thinking_enabled": false,
      "responses_default_reasoning_effort": null
    }
  }
}
```

## 认证头配置

Key 编辑表单支持自定义认证头模板，`{api_key}` 占位符会被替换为实际 Key：

| 场景 | auth_header |
|------|------------|
| OpenAI / DeepSeek 官方 | `Bearer {api_key}` |
| 第三方中转（如 dmxapi.cn） | `{api_key}` |
| 其他自定义 | `Api-Key {api_key}` 等 |

## 技术栈

- Python 3.12+ / FastAPI / uvicorn
- httpx 隔离连接池（按 provider/key/model/协议链路懒创建，lifespan 统一回收）
- SQLite（审计日志持久化，WAL 模式，token 列直读 + 内存缓存优化统计性能）
- Fernet 加密（Key 存储）
- rumps（macOS 菜单栏）
- Tailwind CSS / marked.js（Web UI）

## 仓库目录说明

除主代码 `akm/`、`plugins/`、`tests/`、`docs/` 外，以下目录也随仓库维护：

| 路径 | 内容 |
|---|---|
| `demo/agent-demo.html` | Agent 事件流的单页演示，纯静态、不参与打包，用来核对 SSE 事件渲染 |
| `skills/` | 随仓库分发的 Agent Skill（`akm-image-local`、`markdown-kb-auto-sync`），每目录一份 `SKILL.md`；由 `agent_skills_dir` 指向的目录另存用户自己的 skill |
| `docs/superpowers/{plans,specs}/` | 历史设计与实施计划快照（plugin system、models.dev 定价同步、markdown_kb 融合等），只作追溯用，不代表当前实现 |
| `.claude/hooks/`、`.codex/hooks/` | Claude Code / Codex 的 hook 脚本（`markdown_kb` 自动同步、`pre_compact`、`stop`、`user_prompt_submit`），由各自的 `settings.json` / `hooks.json` 调用，与 AKM 运行时无关 |
