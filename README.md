# Gemini Bridge

让 Gemini 网页与官方 Gemini 桌面客户端在你的 **Linux 或 Windows** 电脑上读项目、改文件和运行命令。你可以在对话中查看改动、批准一次，或停止正在运行的本机命令。

## 复制给本机 Agent 安装

> 请帮我安装 https://github.com/cyuni1996/Gemini-Bridge 的最新正式版。先看 Releases，确认我的操作系统和日常浏览器，再按对应版本的说明安装扩展和本机助手。让我选择一个测试目录，带我完成 Gemini 配对。把测试项目的读取设为允许、写入设为每次询问。最后用一个新文件验证：批准前文件不存在，点「允许一次」后才能读回预期内容。登录和授权确认由我自己完成。

首版支持 Linux 和 Windows。网页预览可选安装，Godot 试玩与录制在 Linux 上验证。网页截图可保存并返回诊断信息；实测中 Gemini 网页有时无法识别 MCP 返回的图片内容，此时可以把保存的图片直接附到对话。

## 核心特性

- **原生融入 Gemini 网页界面**：通过隔离的 Shadow DOM 提供轻盈灵动岛控制台与紧凑审批卡片，风格贴合 Gemini 深/浅色界面，不破坏网页原布局；首页/新对话自动停泊于页面顶部居中，进入对话后通过实时弹簧物理平滑落至输入框下方，不遮挡会话流与系统菜单。
- **逐次可控的本机安全边界**：
  - 所有权限策略变更与审批决定均**仅经由浏览器本机原生通信（Native Messaging）**执行，绝不暴露公网控制端口；
  - 审批卡片支持 **允许一次 / 允许全部 / 拒绝** 三直点决策，改动 Diff 默认收起、按需展开；
  - **内置可控命令行执行（`run_command` / `command_status` / `stop_command`）**：默认逐条弹窗审批，高亮显示命令与目录，中间分裂放行按钮可一键切换 **「允许同类（如 `npm`）」↔「允许所有命令」**（复合或高危命令自动禁用同类放行），支持超时转后台、日志追踪与中断清理整棵子进程树；
  - 高危操作（删除文件、Git 推送、电源控制）独立管控，待确认审批卡与 MCP 工具执行期间均带钴蓝（高危珊瑚红）旋转流光光晕实时反馈。
- **防误触的简洁权限模式**：
  - 每次打开权限设置默认仅显示摘要（**审批** / **自动放行（完全放开）** + 独立的「自动跳过网页自带确认卡」开关，跨标签页自动同步），细粒度三态控制收纳在默认折叠的「更多设置」中（已放行的同类命令前缀支持一键撤销）；
  - 若高危操作、命令行、预设任务或插件存在自定义例外，摘要区会显式标出（如 `自定义 · 删除自动放行`、`自定义 · npm 命令自动放行`），避免误判当前风险状态；
  - 开启网页云端小卡自动跳过或开启本机完全放开均需阅读精准风险提示并勾选确认。
- **一码双端浏览器扩展**：同一份前端源码零依赖构建出 **Firefox** 与 **Chrome / Edge / Brave** 双端 MV3 扩展包（附备用侧栏），权限最小化（仅限 `https://gemini.google.com/*`、`nativeMessaging` 与扩展私有 `storage`），**零遥测、零数据收集**。
- **插件化架构（通用核心 + 可选扩展）**：未安装领域插件时核心保持极简通用；安装如 `plugins/web`（本机无头 Chromium 网页截图与报错诊断）或 `plugins/godot` 等可选插件后，后端自动上报插件权限分组，前端「更多设置」动态呈现对应开关。
- **独立桌面审批伴侣（支持官方桌面客户端）**：可选运行 `gemini-bridge app` 启动原生窗口与系统托盘（通过同进程桥接复用本机控制面、不额外暴露 HTTP 控制端口），支持界面内静默启停 `tunnel` / `serve`、Cloudflare Named Tunnel 固定域名、以及可选的 256 位私密网址直连模式（免外部浏览器 OAuth 跳转，兼容官方 Windows Gemini 桌面客户端直接绑定）。

---

## 仓库结构

```text
.
├── extension/          # 一码双端浏览器扩展源码与零依赖构建器
│   ├── src/            # 扩展源码与本地交互预览页（preview.html）
│   ├── manifest.firefox.json
│   ├── manifest.chromium.json
│   └── build.mjs       # 构建 dist/firefox/、dist/chromium/ 及 zip 发布包
├── backend/            # 通用本机 MCP 服务、权限审批引擎、命令行运行器、CLI 与跨浏览器 Native Host
├── plugins/
│   ├── web/            # 可选插件包：本机回环 Web 预览、交互、截图与报错诊断（按需安装）
│   └── godot/          # 可选插件包：Godot 试玩、录屏与运行时诊断（按需安装）
├── scripts/            # Linux / Windows 安装脚本
├── skills/
│   └── gemini-bridge-local-code/
│       └── SKILL.md    # 可选轻量 Skill 模板：帮助手在新会话里更稳定触发本机代码 MCP
└── docs/
    └── PROTOCOL.md     # 前后端 Native Messaging v1 与插件扩展契约
```

---

## 手动安装

### 0. 获取本机助手

需要 Python 3.11 或更新版本。在 [Releases](https://github.com/cyuni1996/Gemini-Bridge/releases) 下载同一版本的源码包和浏览器附件，解压源码包后进入含有 `scripts` 的目录。参与开发也可克隆仓库：

```bash
git clone https://github.com/cyuni1996/Gemini-Bridge.git
cd Gemini-Bridge
```

### 1. 安装浏览器扩展

Chromium 用户把发布页的 `gemini-bridge-chromium.zip` 解压到固定目录，按下面的步骤加载它。用源码自行构建时才需要 Node.js：

```bash
node extension/build.mjs
```

构建产物会生成在 `dist/` 目录：

- **Chrome / Edge / Brave**：
  1. 打开 `chrome://extensions`（或 `edge://extensions`），开启右上角「开发者模式」；
  2. 点击「加载已解压的扩展程序」，选择刚解压的目录（自行构建时选 `dist/chromium/`）；
  3. 记下扩展卡片上的 **扩展 ID**，下一步注册本机通信时会用到。
- **Firefox**：
  - 日常安装：直接下载发布页的 Mozilla 签名开源版 `.xpi`，拖入 Firefox 并确认添加；普通扩展 ZIP 供构建和验证使用。
  - 开发体验：运行 `web-ext run --source-dir dist/firefox --start-url https://gemini.google.com/app`。

### 2. 安装本机服务并注册浏览器

Windows 请在日常登录的普通用户 PowerShell 中执行，确保 Edge 或 Firefox 能读取同一用户的配置。Firefox 可省略 `-ChromeId`，需要网页截图时追加 `-Web`。

```powershell
pwsh -ExecutionPolicy Bypass -File .\scripts\install.ps1 -ChromeId <扩展ID>

# 若配合官方 Windows Gemini 桌面客户端使用（无需浏览器扩展），推荐通过脚本（或 editable 方式 `pip install -e ./backend[desktop]`）安装独立桌面审批伴侣并创建桌面快捷方式：
pwsh -ExecutionPolicy Bypass -File .\scripts\install.ps1 -Desktop -Shortcut
```

安装结束后新开一个终端。Linux 使用以下命令：

```bash
# Firefox（或通用安装）
bash scripts/install.sh

# 若使用 Chrome / Edge / Brave，传入扩展详情页显示的扩展 ID（可重复传入多个）：
bash scripts/install.sh --chrome-id <你的扩展ID>

# 如需顺带安装可选的本机 Web 预览与截图插件，追加 --web：
bash scripts/install.sh --web

# 如需顺带安装可选的 Godot 游戏引擎插件，追加 --godot（可与 --web 组合使用）：
bash scripts/install.sh --godot
```

### 3. 添加项目并接入 Gemini 网页

```bash
# 登记允许 Gemini 访问的项目目录（可选 --tasks-file 配置预设任务）
gemini-bridge add /path/to/your-project

# 一键同时启动本机服务与免费 Cloudflare HTTPS 隧道（需本机安装 cloudflared）
gemini-bridge tunnel
```

Windows 登记项目时可用 `gemini-bridge add "D:\我的项目"`。临时隧道重启后地址可能变化，需要在 Gemini 重新连接。

将终端打印的 `/mcp` HTTPS 地址填入 Gemini 网页端的 MCP 连接配置，首次配对时按提示在终端执行一次 `gemini-bridge approve <配对码>` 完成本机确认；刷新 Gemini 页面后浮岛控制条自动亮绿灯即可使用。

> 如你有自己的 HTTPS 反向代理或仅需纯回环监听，可改用 `gemini-bridge serve --origin https://your-domain.example`；如需固定公网域名，可在 `tunnel` / `app` 传入 `--tunnel-token <TOKEN> --origin https://your-domain.example`。
> 使用官方桌面客户端时，可直接运行 `gemini-bridge app`（或双击桌面快捷方式）打开独立审批伴侣（目前主要面向 Windows，Linux 仍推荐浏览器扩展），在界面内静默启停 `tunnel` / `serve`、按需勾选「兼容客户端授权（私密网址，免浏览器跳转）」并一键复制 MCP 网址完成绑定。请注意不要将本机状态目录同步到网盘，Named Tunnel 令牌建议优先通过 `GEMINI_BRIDGE_TUNNEL_TOKEN` 环境变量传入；更多命令行与回归测试说明详见 [backend/README.md](backend/README.md)。

### 4. 在新对话中一键激活与验证

Gemini 网页端为了节省上下文，新开对话时默认不会自动挂载第三方自定义 MCP。装好并连上后，直接按下面两步即可开始用：

1. **点击灵动岛的「激活工具」按钮**（或在输入框输入 `@` 选中你配对的本机连接）：扩展会自动在当前输入框开头挂载官方 MCP 绑定芯片（若已输入文字会自动保留，不重复插入）。如果配对时起了自定义名字，扩展会在 `@` 菜单中自动识别或弹出一次选择并记住，也可随时在「设置 → 更多设置」中修改。
2. **发一句验证指令**：例如「查一下当前默认本机项目目录的状态」，确认能正常读取文件，再试一次写文件确认审批卡片正常弹出。

> **工具说明与可选规范**：MCP 服务端已内置中英文工具说明，会话挂载工具后会引导模型优先操作本机项目目录并按顺序使用只读探查、补丁编辑与审批查询；如果你还希望固定模型的代码协作习惯，可按需参考可选规范模板 [skills/gemini-bridge-local-code/SKILL.md](skills/gemini-bridge-local-code/SKILL.md)（用于规范调用顺序，不替代新会话的激活挂载）。

---

## 本地无后端预览（开发与设计验收）

无需安装本机服务即可在普通浏览器中体验全部界面状态（含无插件通用核心、已装 Godot 插件、首次未安装引导、高危审批、保存冲突等场景）：

```bash
python3 -m http.server 18765 --bind 127.0.0.1 --directory extension/src
# 浏览器打开 http://127.0.0.1:18765/preview.html
```

---

## 可选插件（Web 预览 / Godot 扩展）

核心不包含任何浏览器引擎或游戏引擎依赖，可按需通过安装脚本组合启用：

- **Web 预览与截图（`plugins/web`）**：运行 `bash scripts/install.sh --web`，提供 `web_screenshot` / `web_open` / `web_interact` / `web_close`。底层使用独立沙盒无头 Chromium，严格限定同源本机回环地址（拦截跨端口、外网与 `file://` 跳转），一次返回高清 WebP 截图与 Console/页面/网络报错；详见 [plugins/web/README.md](plugins/web/README.md)。
- **Godot 试玩与诊断（`plugins/godot`）**：运行 `bash scripts/install.sh --godot`，支持在隔离窗口中试玩、截屏、录动图与只读场景诊断；详见 [plugins/godot/README.md](plugins/godot/README.md)。

安装并重启 `gemini-bridge serve` / `tunnel` 后，权限设置的「更多设置」中会自动出现对应插件的三态开关。

---

## 协议与安全

- 前后端 Native Messaging v1 协议与插件扩展点详见 [docs/PROTOCOL.md](docs/PROTOCOL.md)。
- 开源协议：[MIT License](LICENSE)。

## 协作开发

本项目由多模型协同开发与交叉复测完成：

- **Gemini 4 Neon**：双端浏览器扩展、页内灵动岛与审批交互设计、文档编写
- **GPT 6.2 Sol**：本机 MCP 后端、权限审批引擎、跨浏览器 Native Host 与可选插件
- **GPT 6.2 Astra**：安全边界审计、架构评审与独立端到端回归测试
