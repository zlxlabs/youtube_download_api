# 261201 缺陷 issue 分诊：youtube_download_api

- 日期：2026-12-01；主干基线 `2c99341fd5f57ca92b8b6528ad5f9f3f73e7c346`；风险档 internal（用户 12-01 裁决，首张 PR 补 `risk-tier: internal`）；合并即自动部署（每次合并前问用户）
- 核实：只读派发 dlg-20261201-071307-2ab327（glm-pi），除 #16 外全部仍成立。上一批 261127 分诊落地的 PR #31-#36 未覆盖本批条目（#39-D3 与 #36 同文件但仍成立）。
- 合集级顾问意见见 zlxlabs/live-recorder `docs/sessions/261201-issue-triage/triage.md`。

## 1. 范围与处置

| issue | 处置 |
|---|---|
| #39 深审 1/3 | D1、G1、G5 → YT1；D2、G2 → YT8；D3、G3、S2、S3 → YT7；G4 → YT7；S1 → YT1 |
| #38 深审 2/3 | D3、G3、G5、S1、S2、S4、S5 → YT2；D1、D2、G1、G2、S3 → YT3；D5 → YT4；D4、G4 → YT7 |
| #40 深审 3/3 | D1、G1、S5 → YT5；D2、G2 → YT6；D3、G3-G5 → YT10；S1、S2 → YT4；S3、S4 → YT11 |
| #37 轴4/5 审计 | 1、2、5、6 → YT9；3 → YT6；4 → YT4 |
| #16 gate-disposition caller | **已关**（PR #18 已同步模板） |

## 2. 根因组

| 组 | 条目 | 根因 | 根治层 |
|---|---|---|---|
| 子串承载终态 | #39-D1、G1、G5 | yt-dlp 文案子串决定「永久失败/跳过降级」；未知文案无默认 | 显式分类表；永久判定需正面证据；未知落可见 UNKNOWN 走既有有界策略（两家顾问） |
| 静默损坏 | #38-D3 | Range 请求收到 200 全量当分片，合并翻倍仍过下限 | 核对 206 + Content-Range + 字节上界 |
| 哨兵过载 / 失败折成事实 | #38-D2，#39-D2 | 字幕转换失败落 has_native_transcript=0；info 内容错误打成 503 | 「探测未完成」不得写确定结论；内容级错误传播 |
| 缓存键 / 边界 ID | #38-D1，#40-D1 | TikHub 缓存只按 video_id；`youtu.be/ID/` 提取出 `ID/` | 键含请求能力；ID 统一过 11 位白名单 |
| 健康聚合子串 + 假绿测试 | #38-D5，#37-4，#40-S1、S2 | 聚合只匹配 "unreachable"；测试自建假端点 | 结构化状态；测试走真实 main.py |
| 副作用挂在分支上 | #40-D2，#37-3 | callback 只在新建任务路径消费；文档与 payload 漂移 | 本请求履约或显式拒绝；payload 快照契约测试 |
| 参数契约 | #38-D4，#39-D3 | 熔断合法组合永久 HALF_OPEN；extend_ban 参数零消费 | 启动联合校验 + 半开成功归还名额；参数要么生效要么删除 |
| 装配多真源 | #37-1、2、5、6 | README/compose/.env.example/脚本各自为真源；占位 URL 被当真值 | 装配对账测试；占位符拒绝 |
| 视图查询 | #40-D3 | 前端 limit=100 再过滤 | 用已有 status 参数 |

## 3. 分批计划

| 批 | 卡 | 覆盖 | 主要文件 | 依赖 | 验收判据 |
|---|---|---|---|---|---|
| 2 | YT2 | #38-D3 + cdp 减法 | downloaders/cdp/audio_downloader.py、cdp_models.py、cdp/human_behavior.py | 无 | 200 全量响应被拒；合并字节=源字节 |
| 2 | YT1 | #39-D1、G1、G5、S1 | core/downloader.py、ytdlp_downloader.py、db/models.py | 无 | format unavailable 不判永久；真下架判永久；未知文案可见 |
| 2 | YT3 | #38-D1、D2、G1、G2、S3 | tikhub_downloader.py、tikhub_service.py、core/worker.py（写库门槛） | 无 | 元数据预热不挡资源请求；字幕转换失败不落 0 |
| 3 | YT4 | #38-D5，#37-4，#40-S1、S2 | main.py、tests/* | 无 | unhealthy(503) 汇总为不健康；假绿测试改真断言 |
| 3 | YT5 | #40-D1、G1、S5 | utils/helpers.py | 无 | 所有提取分支 11 位校验 |
| 3 | YT6 | #40-D2、G2，#37-3 | services/task_service.py、callback_service.py、api/schemas.py、docs/guides/webhook-integration.md | YT3（worker）无文件交集 | 命中/复用路径 callback 履约或显式拒绝；payload 快照 |
| 3 | YT7 | #38-D4、G4，#39-D3、G3、G4、S2、S3 | circuit_breaker.py、manager.py、ip_ban_breaker.py、ip_ban_models.py、config.py | YT3 合并（worker.py） | 1/2 组合启动失败或可恢复；extend 时长生效 |
| 3 | YT8 | #39-D2、G2 | api/video_info_routes.py | 无 | 内容级错误 404/403/451 |
| 3 | YT9 | #37-1、2、5、6 | README、docker-compose.prod.yml、.env.example、scripts/* | 无 | 装配对账测试 |
| 4 | YT10 | #40-D3、G3-G5 | static/admin/app.js | 无 | 队列不受近期完成数影响 |
| 4 | YT11 | 减法 | 分散 | 前序合并 | 删除前重验零引用 |

## 4. 打回明细

| 卡号 | PR | 第几轮 | 打回来源 | 问题类型 | 一句话原因 | 返修方式 |
|---|---|---|---|---|---|---|
