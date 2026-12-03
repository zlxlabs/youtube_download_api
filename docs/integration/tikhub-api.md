# TikHub YouTube Web V2 接口

所有请求使用 `https://api.tikhub.io/api/v1/youtube/web_v2`，通过 `Authorization: Bearer $TIKHUB_API_KEY` 鉴权。请求使用 `GET`，检查 HTTP 状态和 JSON 外层的 `code == 200`，以下响应字段均位于 `data` 内。完整契约见 [TikHub OpenAPI](https://api.tikhub.io/openapi.json)。

| 能力 | 端点 | 查询参数 | 读取字段 |
| --- | --- | --- | --- |
| 元数据 | `get_video_info_v2` | `video_id`, `need_format=true` | `title`, `author` / `channel_name`, `length_seconds` 等；本仓仍将直播状态保留为未知 |
| 音频 | `get_video_streams_v2` | `video_id` | `adaptive_formats` / `formats` 中 `itag=140` 或 `mime_type` 为 `audio/mp4` 的 URL |
| 字幕目录 | `get_video_captions` | 仅 `video_id` | `captions: [{language_code, language_name}]` |
| 字幕下载 | `get_video_captions` | `video_id`, `language_code`, `format=srt` | 同步时为 SRT 文本；异步时为 `status: "processing"` 和 `job_id` |
| 字幕结果 | `get_video_captions_result` | `job_id`, `format=srt` | `queued` / `active` 继续等待，`completed` 时读取 `content` |

```bash
curl --get 'https://api.tikhub.io/api/v1/youtube/web_v2/get_video_captions' \
  --header "Authorization: Bearer $TIKHUB_API_KEY" \
  --data-urlencode 'video_id=dQw4w9WgXcQ' \
  --data-urlencode 'language_code=en' \
  --data-urlencode 'format=srt'
```

字幕目录只有明确返回 `captions: []` 才确认无字幕；HTTP 错误、无效响应或处理中的目录均为未确认，不缓存。异步字幕内容每 2 秒查一次结果，最多查询 10 次。yt-dlp 已能提供原轨语言时，直接请求该语言的 SRT，不额外请求 TikHub 目录。

下载器独立缓存元数据、音频链接、字幕目录和各语言的 SRT 内容。四个能力分别计费，空字幕目录也计费，异步结果查询免费。流接口返回的链接约 6 小时过期，跨公网出口下载可能收到 403；本仓保持 `streams_v2`，不切换到需要固定出口代理的 `streams_v3`。
