# dingtalk-backup

个人钉钉聊天记录本地备份。用已授权的 `dws` 只读拉取消息，存进 SQLite，终端和本机网页都能搜索。同步默认只保存附件元信息，阅读时可点击拉取。无需前端构建、外部 CDN 或分词插件。

## 复制给 Agent 的启动 Prompt

适用于 Codex、Antigravity、WorkBuddy 等能操作本机终端的 Agent。

```text
请在本机部署个人钉钉备份工具，遵守仓库内 AGENTS.md。
仓库地址 https://github.com/sunflowersx755-crypto/dingtalk-backup
先探测本机可用盘符并直接给我推荐 2-3 个安装路径选项（优先非系统盘根目录如 D:\dingtalk-backup，避开云盘同步目录），我点选或回复确认后由你直接新建空目录。
把仓库和 data/archive.sqlite 都放在这个目录内，检查是否有环境变量重定向。
自动检测并安装缺失的 uv、Python 3.11+、Node.js/npm 和 dws。
全程由你执行所有命令，不要让我打开终端或输入任何 dws 或其他命令。
先检查已保存账号与登录态，未登录或已失效时由你运行 dws auth login 弹出浏览器让我扫码，无法弹窗时改用 --device 发我授权链接和验证码。
仅 1 个身份直接绑定，多个身份时列出编号和可区分的脱敏组织名与用户名，等我回复选择后校验登录并自动绑定。严禁输出 token、密钥或原始 JSON。
绑定成功后用 uv run ddb sync --days 7 试跑。
用 uv run ddb search 和 stats 验收，只汇报数量和缺口，询问我按指定范围（--since/--days）补齐还是全量（--full）。
验收完成后告诉我目录内 总控面板.cmd（Windows 双击）或 uv run ddb gui 的使用方式，方便我控制后台阅读器与手动增量同步。
未经确认不扩大范围或跑全量，严禁改代码、发消息、上传归档或展示聊天正文。
```

将上方 Prompt 发给 Agent，选好安装路径后由 Agent 自动检查并创建目录，**无需手动建目录、复制路径或输入命令**。验收后，Windows 用户日常可双击根目录的 `总控面板.cmd`，也可运行 `uv run ddb gui`。以下步骤供命令行用户参考。

## 手动安装

需要 Git、Node.js（含 npm）、uv、带 SQLite FTS5 的 Python 3.11 或更高版本。以下示例安装 Python 3.12，已有兼容版本可跳过。首次手动安装时，请避开桌面和云盘同步目录，在本地准备一个空目录并在其中打开终端。

**Windows PowerShell**

```powershell
winget install --id astral-sh.uv -e
winget install --id OpenJS.NodeJS.LTS -e
# 重新打开终端，回到该目录
uv python install 3.12
npm install -g dingtalk-workspace-cli
```

**macOS**（使用 Homebrew）

```sh
brew install uv node
uv python install 3.12
npm install -g dingtalk-workspace-cli
```

**Linux**（Debian / Ubuntu 示例）

```sh
sudo apt-get install nodejs npm
curl -LsSf https://astral.sh/uv/install.sh | sh
# 重新打开终端，回到该目录
uv python install 3.12
npm install -g dingtalk-workspace-cli
```

**所有平台**均在目标空目录执行以下命令。已有仓库时只需在项目根目录执行 `uv sync`。

```sh
git clone https://github.com/sunflowersx755-crypto/dingtalk-backup .
uv sync
```

## 五步使用

1. **登录并绑定**。自行运行 `dws auth login` 扫码。多账号先用 `dws profile list` 确认，可在 init 后加 `--profile` 指定。绑定成功后会生成 `config.toml` 和 `data/archive.sqlite`。

   ```sh
   dws auth login
   uv run ddb init
   ```

2. **先试最近 7 天**。首次必须提供 `--days`、`--since` 或 `--full` 之一。也可以用 `--since 2025-01-01` 或带时区的 ISO 时间。无时区按 UTC+8 解析。

   ```sh
   uv run ddb sync --days 7
   ```

3. **本机验收**。将关键词换成自己记得的词。中文按字匹配连续短语，英文支持前缀和下划线。也能搜发送者、引用、转发及文件名。检查消息数和 `sync_gaps`，无命中时换词或核实时间范围。

   ```sh
   uv run ddb search "你好"
   uv run ddb stats
   ```

4. **按需补历史**。确认试跑结果后再执行全量。起点为 2015 年 1 月 1 日，实际范围受账号权限、上游留存及可发现会话限制。全量可能耗时较长，中断后重跑同一命令续传。

   ```sh
   uv run ddb sync --full
   ```

   没有钉钉“消息搜索权益”时，跨会话扫描通常只能拉取近 90 天的消息，工具会自动识别边界、记录缺口，再通过已加入群列表（`+my-groups`）和会话目录逐会话补齐更早历史（仅在 90 天前有过交互且未出现在目录或群列表中的旧单聊可能遗漏）。之前未完成的全量备份可用 `uv run ddb sync --full` 续传。

5. **阅读**。推荐双击根目录的 `总控面板.cmd`（Windows）或运行 `uv run ddb gui`，在面板中点「启动并打开阅读器」。默认关闭面板时自动停止由它启动的阅读器，取消勾选可保持后台运行。

   也可用下方命令启动服务，再打开 [本机阅读器](http://127.0.0.1:8765)，用 Ctrl+C 停止服务。阅读时按 `/` 搜索，点击结果跳到上下文，右上方选日期。

   ```sh
   uv run ddb serve
   ```

阅读器支持改备注、置顶、降噪，按发送者、日期、会话、本人、附件或精确子串筛选。点击「从钉钉拉取到本地」才会下载对应附件到 `data/media/`。PNG、JPEG、GIF、WebP 可放大预览，其他格式只提供下载。也可用 `uv run ddb media --attachment-id 1` 拉取指定附件，或按 `--cid`、`--days` 选择范围，默认最多 50 个，表情包需加 `--include-stickers`。

**老库升级**。在原目录执行 `git pull && uv sync` 后，直接打开阅读器会自动升级表结构并保留消息和附件元信息。已有同步水位的归档再做一次增量同步，取得本人 `openDingTalkId` 后会自动修正历史气泡左右分布，无需重拉历史。若无通讯录权限，消息同步仍可继续。

日常用 `总控面板.cmd`（Windows）或 `uv run ddb gui` 管理阅读器后台服务，点「手动增量同步」更新归档，途中可点「停止同步」。也可在项目目录运行 `uv run ddb sync`。跨会话扫描会回看 5 分钟，逐会话对账补齐详情。全量默认对账所有已发现会话，其余每次最多 50 个，可用 `--reconcile-limit` 调整。仅跨会话扫描用 `--cross-only`，会跳过详情补齐。遇到缺口请用原范围重试。水位只表示对应接口已完成的时间片，不能证明上游保存了所有消息。

## 隐私和配置

- 仅处理自己有权限备份的内容。数据库含原始消息和标识，配置含本机账号绑定，两者均为明文。请使用受保护的本地目录，勿上传、共享或提交。本机其他进程也可能访问阅读器，请勿转发端口。
- 每个目录仅绑定一个账号。使用其他账号时另建空目录。可选配置见 `config.example.toml`。优先级为命令行、`DDB_*` 环境变量、`config.toml`、默认值。根目录默认当前目录，可用 `DDB_ROOT` 或 `ddb --root` 指定。其他变量对应大写配置键，例如 `DDB_PORT`、`DDB_DWS_BIN`、`DDB_SELF_SENDER_IDS`（逗号分隔）。
- 开发验证用 `uv run pytest -v`，测试只用临时归档和模拟响应。
