# WeChat Auto Reply (macOS 微信 4.x 防封控纯后台自动回复系统)

面向 **macOS 微信 4.x** 的本地防封控自动读取与纯后台静默回复系统。

核心设计目标只有四个：**零注入读写分离、六道防封控护栏、零打扰后台投递、零弹窗系统常驻**。你在电脑上剪视频、写代码、看网页，它在后台把白名单好友的消息读进来、学你平时的真实口吻拟一句短话，按拟人节奏静默发出去——不抢鼠标、不切窗口、不乱回陌生人，也不在系统里疯狂弹权限框。

---

## 核心特性

- **读写分离，零 Hook 零注入**：读消息只走本地 SQLCipher 只读数据库轮询，不注入、不改写微信进程或数据库文件；发消息走独立的纯后台通道。
- **真·纯后台静默投递与窗口自愈**：基于 [`BiboyQG/WeChat-MCP`](https://github.com/BiboyQG/WeChat-MCP) 锁死 `background` 模式（`CGEventPostToPid` 定向投递到微信主窗口），不移动你的鼠标，不把微信拉到前台。你在其他软件里正常干活时完全零感知；同时内置三项窗口边界自愈——主窗口被拖矮/拖窄时（`>=320x220`）通过 AX 后台静默调高尺寸，误切到非聊天标签或侧栏滚出视野时后台点击「聊天」图标并滚回顶部重试，微信主窗口在另一个 macOS 桌面 Space 时等你键鼠连续空闲满 30 秒才短暂切过去静默发完再切回原桌面。
- **六道代码级防封控闸门**：从白名单、连发合并、拟人延迟、频率限流自动顺延、键鼠与输入框草稿保护，到连续失败自动熔断，每发一条消息都必须通过完整六关。
- **多模态消息理解**：
  - **文字**：结合你和这位好友的历史真实聊天样本，模仿你平时的口语习惯简短回复（自动剔除历史 AI 回复，避免越学越像机器人）。
  - **语音（零点击优先）**：直接从本地 `media_*.db` 只读提取音频，用 `pilk` / `ffmpeg` 解码后送多模态 ASR 转写；本地未就绪时才在键鼠空闲状态下走微信纯后台转文字兜底；转不出来绝不瞎猜，直接进草稿箱等你人工看。
  - **分享卡片 / 图片 / 表情包**：自动解析公众号、小红书等分享卡片的标题与摘要，图片和表情包结合上下文自然接话。
- **macOS Sequoia / Tahoe 零弹窗常驻方案**：所有守护与子进程统一绑定同一个 Homebrew `Python.app`，启动和轮询前先走 `TCC.db` 无感只读预检，未开完全磁盘访问权限时绝不触碰微信容器目录，物理杜绝「“Python”想要访问其他 App 的数据」反复弹窗。
- **本地中文控制看板**：仅监听 `127.0.0.1:18660`，自带一键急停、白名单管理、延迟档位切换、配额监控、倒计时队列、草稿箱、演练测试（不真发）和实时动态流。

---

## 系统架构与工作流

```mermaid
flowchart TD
    WX[(macOS 微信 4.x 本地库<br/>只读 SQLCipher)] -->|每 7 秒只读轮询<br/>先过 TCC.db 无感门禁| R[reader.py<br/>消息解析与水位线同步]
    R -->|文字 / 卡片 / 图片| M[连发合并批次<br/>PendingBatch]
    R -->|语音消息| V[voice.py<br/>本地 SILK 解码 + ASR<br/>失败转纯后台兜底]
    V -->|转写成功| M
    V -->|无法转写| D[(草稿箱<br/>等待人工处理)]

    M -->|读取真人历史样本<br/>剔除历史 AI 回复| L[llm.py<br/>按本人日常口吻拟稿]
    L --> G{guard.py<br/>六道防封控闸门}

    G -->|非白名单 / 急停| X[拦截取消]
    G -->|本人已手动回复| X
    G -->|草稿模式 / 输入框有草稿| D
    G -->|限流 / 夜间静默 / 微信前台活跃| Q[自动顺延排队<br/>不丢消息不卡草稿]
    Q --> G

    G -->|全部放行| S[sender_worker.py<br/>锁死 background 模式<br/>CGEventPostToPid 投递]
    S -->|主窗口在另一 Space| SP{spaces.py<br/>键鼠空闲 ≥ 30s?}
    SP -->|否| Q
    SP -->|是：短暂切桌面发完切回| OK[发送成功<br/>写入 send_log 与状态库]
    S -->|同桌面静默投递成功| OK
    S -->|连续失败 2 次| STOP[自动全局熔断急停]

    UI[本地中文看板<br/>http://127.0.0.1:18660] <-->|急停 / 白名单 / 演练 / 草稿审批| G
```

---

## 六道防封控护栏详解

| 闸门 | 机制 | 触发后的处理方式 |
| --- | --- | --- |
| **1. 严格白名单与全局模式** | 新库默认白名单为空，支持对单个联系人设置「自动回复 / 仅拟稿 / 暂停监听」，也可全局切「仅拟稿人工点发」 | 不在白名单内直接拦截；`draft_only` 自动落草稿箱 |
| **2. 拟人延迟、连发合并与真人优先** | 最低硬下限 6 秒（快档 8~15 秒 / 日常档 15~45 秒 + 字数打字耗时）；等待期内对方连发自动合并成一条回复；发送前再次读库检查你是否已在手机/电脑手动回过 | 检测到你已手动回复，立刻取消本次 AI 发送 |
| **3. 频率配额与 300 秒去重** | 单会话最小间隔 25 秒；全局每分钟 ≤ 2 条、每小时 ≤ 15 条、每日 ≤ 60 条；300 秒内禁止发重复内容 | 命中去重直接取消；命中频率配额自动顺延排队，满足间隔后自动发出 |
| **4. 夜间静默时段** | 默认关闭（可在看板一键开关，默认 `01:00~08:30`） | 开启后在静默时段自动顺延至结束时间发送 |
| **5. 键鼠避让与草稿保护** | 前台不是微信时直接静默放行；只有当前台就是微信且你刚操作过键鼠（空闲 < 3 秒）时顺延防串字；发送前双层检查侧栏和输入框草稿 | 检测到输入框有未发完草稿，立即放弃发送并转入草稿箱 |
| **6. 防死循环、熔断与一键急停** | 单会话连续 AI 回复上限 100 轮（你手动发一句即归零）；真实发送连续失败 2 次自动触发全局急停 | 熔断或急停后立即清空待发队列，需手动点击「恢复运行」 |

---

## 为什么这套方案在 macOS 上能「零弹窗」常驻？

在 macOS Sequoia / Tahoe 上，很多人跑微信自动化脚本会遇到两个头疼的问题：

1. **反复弹出「“Python”想要访问其他 App 的数据」**：只要你混用了系统 Python、`uv` 管理的 Python、Homebrew Python 等不同二进制，或者在没有「完全磁盘访问权限（FDA）」时直接去读 `~/Library/Containers/com.tencent.xinWeChat`，系统就会每次弹确认框。
2. **终端一关服务就掉线，或者切 LaunchAgent 后权限失效**：终端里跑的服务继承的是终端 App 的权限，切到 `launchd` 后进程身份变成了 `Python.app` 本身。

本项目的解法：
- **单一可执行文件**：`config.py` 自动定位同一个 Homebrew `Python.app/Contents/MacOS/Python`，无论是 `server.py`、`sender_worker.py`、`voice_extract_worker.py` 还是 `spaces.py`，全部用这同一个二进制加独立依赖目录运行。
- **`TCC.db` 无感预检门禁**：任何读微信库的操作前，先用 `os.access("/Library/Application Support/com.apple.TCC/TCC.db", os.R_OK)` 做毫秒级只读预检。没开 FDA 就直接进入静默待命（每 5 秒纯只读复检），**绝对不碰微信容器目录**，从根源消灭系统弹窗。
- **全链路禁用 `osascript` / `System Events`**：前台探测走 `lsappinfo`，跨桌面切换走纯 Quartz `CGEvent`，不触发 AppleEvents 自动化弹窗。

---

## 环境要求

- **操作系统**：macOS（已在 Apple Silicon + macOS 15+ 验证）
- **微信客户端**：macOS 微信 4.x（登录状态，主窗口保持打开即可，无需放前台）
- **Python**：Homebrew Python 3.12+（推荐 3.13 / 3.14），用于提供固定的 `Python.app` 授权主体
- **本地微信只读读取器**：本机需已配置好 `rion-wechat-cli`（即能通过 `rion_wechat_reader.py` 只读解密查询本地微信库，默认路径 `~/.local/share/rion-wechat-cli`，可在 `.env` 里通过 `RION_READER_DIR` 自定义）
- **可选**：`brew install ffmpeg`（用于非 SILK 格式语音解码）

---

## 三步快速上手

### 第一步：安装依赖

建议把依赖安装到项目本地目录 `.py314-deps`（默认 `.gitignore` 已忽略），让统一的 Homebrew `Python.app` 直接加载：

```bash
git clone https://github.com/huangbai-AI/wechat-auto-reply.git
cd wechat-auto-reply

# 安装 Python 依赖到项目本地依赖目录（也可安装到你正在使用的 Homebrew Python 环境）
python3 -m pip install --target .py314-deps -r requirements.txt
```

### 第二步：配置 `.env`

```bash
cp .env.example .env
chmod 600 .env
```

编辑 `.env`，至少填入大模型 API Key（如 `DEEPSEEK_API_KEY`）和你的 `RION_READER_DIR`：

```dotenv
DEEPSEEK_API_KEY=sk-你的密钥
OWNER_DISPLAY_NAME=你的称呼
RION_READER_DIR=/你的路径/rion-wechat-cli

# 如需零点击语音识别（可选）
DASHSCOPE_PAYG_API_KEY=sk-你的百炼密钥
DASHSCOPE_PAYG_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
```

### 第三步：一次性授予三项 macOS 隐私权限并启动

为了让系统级常驻服务（LaunchAgent）永久零弹窗工作，只需把你本机的 `Python.app` 拖入系统设置的三个隐私页面一次：

```bash
# 在访达中高亮显示你本机的 Python.app，并自动打开系统隐私设置页
./doctor.py --open
```

把访达中选中的 `Python.app` 依次拖入并开启开关：
1. **隐私与安全性 → 完全磁盘访问权限**（用于只读微信本地数据库）
2. **隐私与安全性 → 辅助功能**（用于纯后台向微信主窗口投递按键与消息）
3. **隐私与安全性 → 屏幕录制**（用于识别微信窗口位置与桌面 Space）

勾选完成后，一条命令生成 LaunchAgent 并启动常驻服务：

```bash
./start.sh --launchd
```

打开本地控制看板即可添加白名单联系人、演练回复语气或随时一键急停：

- 控制看板地址：`http://127.0.0.1:18660`

---

## 常用命令

```bash
# 系统级常驻启动（首次自动生成 LaunchAgent plist 并验收 3 项权限）
./start.sh --launchd

# 强制重启系统常驻服务（修改代码或 .env 后使用）
./start.sh --launchd --restart

# 重新生成 LaunchAgent plist 并重载（更换 Python 版本或迁移目录时使用）
./start.sh --install-launchd

# 临时在当前终端会话下后台守护运行（不走 LaunchAgent）
./start.sh

# 查看运行状态、白名单、水位线与三项权限验收结果
./status.sh

# 单独检查 macOS 三项隐私权限
./doctor.py

# 彻底停止服务（会卸载 LaunchAgent，不会自动重启）
./stop.sh

# 测试纯后台发送单条消息（可选调试工具）
python3 send_notice.py --chat "好友备注" --text "测试一下后台发送"

# 运行全套单元测试（纯本地 Mock，不触碰真实微信）
python3 -m unittest discover -s tests -v
```

---

## 目录说明

| 文件 | 作用 |
| --- | --- |
| `server.py` | 本地 HTTP 控制看板服务（严格绑定 `127.0.0.1`，带 `flock` 单实例锁） |
| `engine.py` | 自动回复主引擎（只读轮询、水位线对齐、24 小时未回补发、连发合并、排队调度） |
| `guard.py` | 代码级六道防封控护栏 |
| `reader.py` | 微信本地库只读封装（XML 富媒体/分享卡片/语音解析、风格样本提取） |
| `sender.py` / `sender_worker.py` | 锁死 `background` 模式的纯后台微信发送器 |
| `voice.py` / `voice_extract_worker.py` | 零点击本地语音提取解码 + 多模态 ASR + 纯后台转文字兜底 |
| `spaces.py` | macOS 多桌面 Space 检测与空闲 30 秒自动短暂切桌面闭环 |
| `permissions.py` / `doctor.py` | 零弹窗三项隐私权限预检与一键验收工具 |
| `llm.py` | 拟人短口语回复生成（支持 DeepSeek / OpenAI / 自定义兼容接口） |
| `db.py` | 本地 SQLite 状态库（自动 `0600` 权限，保存白名单、游标、草稿、语音缓存与日志） |
| `static/index.html` | 单页中文控制看板前端 |
| `tests/test_guards_and_engine.py` | 全套 28 项单元测试（含零弹窗静态审计、窗口自愈重试与六道护栏回归测试） |

---

## 安全与免责声明

- 本项目**仅供个人学习、技术研究及经好友明确知情同意后的辅助测试使用**。
- 请严格遵守微信软件许可及服务协议与相关法律法规，**请勿用于群发营销、骚扰他人、批量养号或任何违反平台规范的用途**。
- 所有聊天记录、状态数据库（`data/state.db`）和 API 密钥（`.env`）均仅保存在你的本机并设置 `0600` 权限，本项目不包含任何遥测或第三方数据上报。大模型接口调用将按你的配置把当次对话上下文发送至你自选的模型服务商，请自行评估隐私边界并仅对信任的联系人开启白名单。
- 因使用本项目造成的任何账号限制、数据异常或其他后果，由使用者自行承担。

## License

[MIT](./LICENSE)
