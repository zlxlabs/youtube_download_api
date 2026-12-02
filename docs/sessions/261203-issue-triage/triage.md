# zlxlabs/youtube_download_api 2026-12-03 缺陷分诊报告

- **仓库**：`zlxlabs/youtube_download_api`（`internal`，`deploy.yml` 自动部署）
- **基线**：`origin/main`（`5cc089c`）

## Open 缺陷核查与分诊结论

| Issue | 标题 | 核查与分诊结论 |
| --- | --- | --- |
| #51 | `fix(tikhub): TikHub YouTube 旧接口已下线，兜底通道 100% 404，需迁移到 web_v2` | 已完成修复与 Codex 终审（PR #58），待用户批准合入后关闭 |

## 遗留 PR
- **#41**（`draft=true`, `docs(triage): 2026-12-01 缺陷 issue 分诊与分批计划`）：旧批次草稿分诊 PR。

## 待用户批准
- **PR #58**（`#51` `web_v2`，head `23390a272e81430e63ef5a8e143ed8d7fa014946`）：Codex PASS + `gate` 与 `test` 全绿；中低风险：TikHub YouTube 兜底下载接口迁移至 `web_v2`。
