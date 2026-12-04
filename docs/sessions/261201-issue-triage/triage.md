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
| #42 `[子单 #38 · YT2]` CDP 分片 Range 与合并字节校验 | YT2（PR #44 已全绿过终审，待用户批准合并） |
| #46 `[子单 #40 · YT5]` extract_video_id 全分支统一 11 位 ID 校验 | YT5（PR #47 已全绿过终审，待用户批准合并） |
| #48 `[子单 #39 · YT8]` video_info_routes 内容错误透传 404/403/451 | YT8（PR #49 已全绿过终审，待用户批准合并） |
| #51 TikHub YouTube 旧接口下线迁移 web_v2 | 261201 分诊后新开单（2026-12-02），纳入下批待办 |
| #52 CDP 字幕下载失败报错信息为空 | 261201 分诊后新开单（2026-12-02），纳入下批待办 |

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
| YT1 | #45 | r1/r2 | codex 终审 | 分类与边界测试 | 已合并 `e2c9306e`（CI `46681007034` + deploy `46681007646` 全绿，已封账关单 `#43`；`#39-S1` 移出至减法卡 YT11） | 接续卡返修 |
| YT2 | #44 | r1/r2 | codex 终审 | Range 校验；r2 终审降级 | 原生 `codex` 在 r2 触发 OpenAI `cybersecurity` 误拒，按规降级 `--class big --allow-duplicate`（`minimax-pi`）终审 PASS | 接续卡返修 |
| YT5 | #47 | r1 | codex 终审 | P2 `/watch;source` 绕过 | 修复 `/watch` 分号路径参数绕过 `v` 校验串缓存 | 接续卡返修 |
| YT8 | #49 | r1 | codex 终审 | 两项真实 P2 | 修通真实 `YtdlpDownloader` 451 透传并收窄详情路由立即终态（直播/年龄限制可换出口 200） | 接续卡返修 |

## 5. 待用户决定

（internal + 自动部署仓；下列 PR 均已通过终审与 CI/Gate 全绿，保持 ready 不合并，待用户醒后批量拍板）

| 卡号 | PR | Head SHA | 证据（终审 + 门禁） | 推荐选项 |
|---|---|---|---|---|
| YT2 | #44 | `e0dd19bdd16f225a29cab3030a49961ef001d07a` | r2 终审 PASS（`minimax-pi` 降级原因见 §4），`test` + `gate` `46659906879` 全绿，`CLEAN` | **推荐批准合并**（修复 #38-D3 CDP 分片范围与字节上界静默损坏） |
| YT5 | #47 | `d2aae08b47717acb28f344879283940984b9a1e6` | `CI` `46751442473` + `gate` `46751443495` 全绿；`review-YT5r1` 确认 `/watch;source` 串缓存闭环（合成 `;source` 短链 422 属 fail-closed，主脑裁决放行） | **推荐批准合并**（修复 #46 ← #40-D1/G1 统一 11 位 ID 校验） |
| YT8 | #49 | `f801d0b3d4139bc23e62f7278ef83f7eb0e3d756` | `CI` `46757013773` + `gate` `46757014569` 全绿；`review-YT8r1` 确认上轮两项 P2 全闭环（Data API 空 `items` 存量分类与 OpenAPI 403/451 记入后续 P2 汇总单） | **推荐批准合并**（修复 #48 ← #39-D2/G2 `/api/v1/video/info` 内容错误 404/403/451） |
| YT10 | #50 | `fc5750008c468e6822479fed106beacc9cc887d8` | `review-YT10` PASS（`dlg-20261201-225937`，0 阻断），`CI` `46764839627` + `gate` `46764840151` 全绿 | **推荐批准合并**（修复 #40-D3 Admin 队列服务端 `status` 过滤） |
### 2026-12-02 12:15 批量合并记录（用户批准后合入）
- PR #47（YT5）→ `bf9f57db609cd0957787d984c3161564470debaa`，已关闭 #46。
- PR #49（YT8）→ `323bf67c993594e6ebd438de153f8352a9db8468`，已关闭 #48。
- PR #50（YT10）→ `8b1380fab0d05d3060b5c62b41a8778b25719cea`。
- PR #44（YT2）→ `d05b0aa2f2677fbaab428249344ca0ad26559215`，已关闭 #42。
- 合后最新主干 `CI`（`46806414960`）与 `deploy`（`46806414980`）均已绿；已评论 #38/#40。
