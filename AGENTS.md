# Repository Guidelines
risk-tier: internal

## Project Structure & Module Organization
- 代码布局见 `src/`、`tests/`；文档入口：`docs/README.md`。
- `scripts/`：`dev.sh`（Linux/Mac）与 `dev.ps1`（Windows）开发启动脚本，两者需保持同步。

## Build, Test, and Development Commands
```bash
uv sync                                                    # 安装依赖
./scripts/dev.sh                                           # 本地开发启动（Linux/Mac）
.\scripts\dev.ps1                                          # 本地开发启动（Windows）
uv run mypy src/                                           # 类型检查
uv run pytest tests/ --tb=short -q                          # 运行测试
```

## Coding Style & Naming Conventions
- 包管理统一用 `uv`，不使用 pip。
- 代码中禁止使用 emoji。
- 类型检查用 mypy。
- 跨平台改动注意编码与路径分隔符。

## Testing Guidelines
- 出于性能考虑，优先运行单个测试文件而非整个套件。

## Commit & PR Guidelines
- 提交信息遵循 Conventional Commits 风格：`feat/fix/chore/build/ci(scope): 说明`（见 git log 历史，部分含 issue 号如 `(#6)`）。
- **Git 操作安全规则**（历史事故沉淀，务必遵守）：
  - 严禁使用 `rm -rf .git` 或类似命令删除 git 仓库目录。
  - 清理 git 历史必须用 `git filter-repo`，不要用删除重建的方式。
  - 以下高风险操作执行前必须向用户说明后果并等待明确确认：删除 `.git`、`git push --force`、重写历史（`filter-repo`/`rebase`/`reset --hard`）、删除远程分支。
  - 任何可能导致数据丢失的操作前，必须先备份或确认远程仓库状态。

## Security & Configuration Tips
- API Key 不要提交到仓库；`.env` 参考 `.env.example`。
- 默认单并发下载 + 随机任务间隔；调整前请评估 IP 熔断影响。
