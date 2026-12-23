# 审查指南

## 风险等级
权威锚点：`AGENTS.md` 的 `risk-tier: internal`；通用档位 P1 阻断红线以 Gate 平台权威定义为准。

## 领域不变式与外部契约
- 创建任务走 `/api/v1/tasks`，需 API Key；活动任务复用及 webhook 冲突、不可下载视频和请求校验的错误语义不得破坏（`src/api/routes.py`）。
- 默认单并发下载并设置随机任务间隔；调整须评估 IP 熔断（`AGENTS.md`）。熔断状态变更需持久化，重启恢复路径不可脱节（`src/core/worker.py`）。
- 回调为后台操作，失败不应改变下载任务状态；缓存命中也需安排回调（`src/core/worker.py`、`src/api/routes.py`）。

## 真实静默失败
- TikHub 同步字幕响应的 `data` 可为对象，正文在 `data.content`；同时核对历史字符串及异步轮询，防止成功响应被误判为无字幕（修复 #92）。
- 未探测字幕的纯音频任务不得覆盖字幕可用性三态；对照已探测与未探测路径检查数据库写入（`src/core/worker.py`）。
- ffmpeg 超时或取消时须终止并回收子进程，失败时清理部分输出；核对失败后文件与进程，避免残留被当作有效产物（`src/services/transcode_service.py`）。

## 高风险 PR：Diff 外业务假设变更单范例
- 假设：字幕接口同步响应由裸字符串扩展为 `data.content` 对象，影响字幕任务调用方。
- 上线前置/不可逆副作用：确认上游响应结构；错误写入无字幕状态会污染缓存，须修复后重新探测。
- 确定性断言：使用 `tests/fixtures/tikhub_web_v2_captions_sync.json`，断言解析出的字幕等于 `data.content`；旧解析失败、新解析通过。
