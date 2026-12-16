# 本机部署 SOP

适用于代用户安装和试跑本仓库的 Agent。只在本机操作，严禁修改代码、向钉钉发消息、上传资料、展示聊天正文或输出 token、密钥及原始认证响应。

**所有终端命令全程由 Agent 执行，不要要求用户自行打开终端输入任何 `dws` 或脚本命令。** 用户只需确认安装目录选项、在授权页扫码确认、回复选择或确认。

1. 先只读探测本机可用盘符与常见目录，直接推荐 2–3 个安装路径。支持交互选项时弹出单选卡片，否则展示编号列表。
   - Windows 优先推荐非系统盘根目录下的 `D:\dingtalk-backup`、`E:\dingtalk-backup` 等路径。没有额外数据盘时，推荐用户个人目录下的 `dingtalk-backup` 或 `C:\dingtalk-backup`。
   - macOS/Linux 推荐 `~/dingtalk-backup`、`~/Projects/dingtalk-backup` 等个人目录。所有平台均避开桌面及 OneDrive、iCloud 等云盘同步目录，防止 SQLite WAL 冲突。
   - 等用户点选、回复编号、授权盘符或提供自定义路径后，由 Agent 自动检查目标路径。仅指定盘符时，使用该盘根目录下的 `dingtalk-backup`。路径不存在则新建，确认目录为空后继续。若目录非空（含隐藏文件）或路径已被文件占用，立即停止并请用户另选路径。严禁擅自更换位置、删除已有文件或覆盖现有归档。
2. 在该目录执行 `git clone https://github.com/sunflowersx755-crypto/dingtalk-backup .`。后续始终以该目录为工作目录。核实 `DDB_ROOT` 等环境变量，避免继承其他项目的路径或身份。仓库、配置及 `data/archive.sqlite` 必须留在此目录内。
3. 检测 Git、uv、Python 3.11+（含 FTS5）、Node.js/npm 和 dws。按 README 对应平台命令自动安装缺失项，包括 `uv python install 3.12` 和 `npm install -g dingtalk-workspace-cli`。执行 `uv sync`，验证 `uv run ddb --help`。
4. 登录并绑定。若沙箱阻止读取本机登录态或启动浏览器，切换到可访问本机环境和浏览器的执行方式。严禁展示 token、密钥或原始 JSON。
   - 先执行 `dws profile list --format json`，按已保存的 `corpId:userId` 去重计数，包括登录已失效的身份。
   - 0 个身份时，执行 `dws auth login`，提示用户在自动弹出的系统浏览器钉钉授权页扫码确认。无法弹窗时改用 `dws auth login --device`，仅提供授权链接和验证码。授权成功后重新列出身份并计数。下文重新登录也按此方式授权。
   - 仅 1 个身份时，执行 `dws auth status --format json`。未登录或已失效时重新登录并复查，确认该身份已登录后执行 `uv run ddb init`。
   - 多个身份时，仅列出序号和脱敏后的组织名与用户名，确保同一组织的不同账号也能区分，仍无法区分则暂停。等用户回复序号后，执行 `dws auth status --profile <corpId:userId> --format json` 检查所选身份。未登录或已失效时重新登录并复查，确认所选身份已登录后执行 `uv run ddb init --profile <corpId:userId>`。
5. 绑定成功后运行 `uv run ddb sync --days 7`。遇到身份不匹配立即停止，不重绑、不清库。
6. 用 `uv run ddb search "你好"` 和 `uv run ddb stats` 验收，搜索输出留在本机。仅汇报是否成功、消息数、会话数、命中数及缺口数。无命中时由 Agent 在本机换词核验。
7. 汇报后询问用户是要按指定时间范围补齐（`--since YYYY-MM-DD` 或 `--days N`）还是执行全量历史备份（`--full`），未经确认不扩大范围、不跑全量；按用户明确回复的范围执行并复核统计（如需覆盖超过 50 个会话的引用/附件详情，可在非全量命令中按需提高 `--reconcile-limit`）。部署验收完成后提醒用户，日常可直接双击根目录的 `总控面板.cmd`（Windows）或运行 `uv run ddb gui` 控制后台阅读器服务与手动增量同步。日常增量用 `uv run ddb sync`。按需用 `uv run ddb serve` 启动本地阅读器，仅访问 http://127.0.0.1:8765 。

若 `sync` 遇到跨会话消息搜索权益缺口，无需停工或建议用户立即付费，工具会自动转为逐会话补齐历史，如实汇报已落库消息数、最早日期与剩余缺口即可。

阅读器支持本地备注、置顶、降噪和高级筛选搜索。同步只保存附件元信息，用户可点击拉取附件并预览安全图片。未经用户指定不批量下载。老库在原目录 `git pull && uv sync` 后，首次阅读或同步自动升级表结构。按授权增量同步取得本人标识后，会自动修复历史消息左右分布，无需重建归档或扩大同步范围。
