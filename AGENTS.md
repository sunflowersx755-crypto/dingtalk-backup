# 本机部署 SOP

适用于代用户安装和试跑本仓库的 Agent。只在本机操作，严禁修改代码、向钉钉发消息、上传资料、展示聊天正文或输出 token、密钥及原始认证响应。

1. 建议目录名 `dingtalk-backup`。请用户手动创建一个空目录并提供完整路径，收到路径后检查目录为空。不得自行选择其他位置、删除已有文件或覆盖现有归档。
2. 在该目录执行 `git clone https://github.com/sunflowersx755-crypto/dingtalk-backup .`。后续始终以该目录为工作目录。核实 `DDB_ROOT` 等环境变量，避免继承其他项目的路径或身份。仓库、配置及 `data/archive.sqlite` 必须留在此目录内。
3. 检测 Git、uv、Python 3.11+（含 FTS5）、Node.js/npm 和 dws。按 README 对应平台命令自动安装缺失项，包括 `uv python install 3.12` 和 `npm install -g dingtalk-workspace-cli`。执行 `uv sync`，验证 `uv run ddb --help`。
4. 在本机解析 `dws auth status --format json`，只汇报是否登录。未登录时暂停，由用户自行执行 `dws auth login` 扫码授权，之后复查。多账号时提醒用户用 `dws profile list` 自行确认，按选择使用 `uv run ddb init --profile <profile>`。
5. 默认执行 `uv run ddb init`，再运行 `uv run ddb sync --days 7`。遇到身份不匹配立即停止，不重绑、不清库。
6. 用 `uv run ddb search "你好"` 和 `uv run ddb stats` 验收，搜索输出留在本机。仅汇报是否成功、消息数、会话数、命中数及缺口数。无命中时让用户本地换词核验。
7. 汇报后询问是否执行 `uv run ddb sync --full`，取得明确确认后才执行并复核统计。日常增量用 `uv run ddb sync`。按需用 `uv run ddb serve` 启动只读阅读器，仅访问 http://127.0.0.1:8765 。
