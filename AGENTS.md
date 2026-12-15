# 本机部署 SOP

适用于代用户安装和试跑本仓库的 Agent。只在本机操作，严禁修改代码、向钉钉发消息、上传资料、展示聊天正文或输出 token、密钥及原始认证响应。

**所有终端命令全程由 Agent 执行，不要要求用户自行打开终端输入任何 `dws` 或脚本命令。** 用户只需建空目录并提供路径、在授权页扫码确认、回复选择或确认。

1. 建议目录名 `dingtalk-backup`。请用户手动创建一个空目录并提供完整路径，收到路径后检查目录为空。不得自行选择其他位置、删除已有文件或覆盖现有归档。
2. 在该目录执行 `git clone https://github.com/sunflowersx755-crypto/dingtalk-backup .`。后续始终以该目录为工作目录。核实 `DDB_ROOT` 等环境变量，避免继承其他项目的路径或身份。仓库、配置及 `data/archive.sqlite` 必须留在此目录内。
3. 检测 Git、uv、Python 3.11+（含 FTS5）、Node.js/npm 和 dws。按 README 对应平台命令自动安装缺失项，包括 `uv python install 3.12` 和 `npm install -g dingtalk-workspace-cli`。执行 `uv sync`，验证 `uv run ddb --help`。
4. 登录并绑定。若沙箱阻止读取本机登录态或启动浏览器，切换到可访问本机环境和浏览器的执行方式。严禁展示 token、密钥或原始 JSON。
   - 先执行 `dws profile list --format json`，按已保存的 `corpId:userId` 去重计数，包括登录已失效的身份。
   - 0 个身份时，执行 `dws auth login`，提示用户在自动弹出的系统浏览器钉钉授权页扫码确认。无法弹窗时改用 `dws auth login --device`，仅提供授权链接和验证码。授权成功后重新列出身份并计数。下文重新登录也按此方式授权。
   - 仅 1 个身份时，执行 `dws auth status --format json`。未登录或已失效时重新登录并复查，确认该身份已登录后执行 `uv run ddb init`。
   - 多个身份时，仅列出序号和脱敏后的组织名与用户名，确保同一组织的不同账号也能区分，仍无法区分则暂停。等用户回复序号后，执行 `dws auth status --profile <corpId:userId> --format json` 检查所选身份。未登录或已失效时重新登录并复查，确认所选身份已登录后执行 `uv run ddb init --profile <corpId:userId>`。
5. 绑定成功后运行 `uv run ddb sync --days 7`。遇到身份不匹配立即停止，不重绑、不清库。
6. 用 `uv run ddb search "你好"` 和 `uv run ddb stats` 验收，搜索输出留在本机。仅汇报是否成功、消息数、会话数、命中数及缺口数。无命中时由 Agent 在本机换词核验。
7. 汇报后询问用户是要按指定时间范围补齐（`--since YYYY-MM-DD` 或 `--days N`）还是执行全量历史备份（`--full`），未经确认不扩大范围、不跑全量；按用户明确回复的范围执行并复核统计（如需覆盖超过 50 个会话的引用/附件详情，可在非全量命令中按需提高 `--reconcile-limit`）。日常增量用 `uv run ddb sync`。按需用 `uv run ddb serve` 启动只读阅读器，仅访问 http://127.0.0.1:8765 。
