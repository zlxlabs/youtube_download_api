# Webhook 集成指南

本文档介绍如何使用 Webhook 回调功能，在任务完成或失败时自动接收通知。

## 目录

- [功能概述](#功能概述)
- [配置 Webhook](#配置-webhook)
- [回调数据格式](#回调数据格式)
- [签名验证](#签名验证)
- [最佳实践](#最佳实践)
- [常见问题](#常见问题)

---

## 功能概述

### Webhook 工作原理

```
创建任务（提供 callback_url）
  ↓
任务执行（下载中）
  ↓
任务完成/失败
  ↓
系统 POST 请求到 callback_url
  ↓
您的服务器接收并处理回调
```

### 回调触发时机

- 任务完成（成功或部分成功）
- 任务失败（已重试）
- 完整缓存命中且请求带 `callback_url`：无需下载，仍生成任务 ID 并异步推送 `completed`

主动取消不发送 Webhook。

### 通知方式

系统提供两种通知方式：
1. **Webhook 回调**：主动推送通知到您的服务器（推荐）
2. **轮询查询**：客户端定期查询任务状态

---

## 配置 Webhook

### 在创建任务时指定回调 URL

**接口**：`POST /api/v1/tasks`

**请求参数**：

| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `callback_url` | string | 否 | Webhook 回调 URL |
| `callback_secret` | string | 否 | HMAC 签名密钥（8-256字符） |

**请求示例**：
```bash
curl -X POST http://localhost:8000/api/v1/tasks \
  -H "Content-Type: application/json" \
  -H "X-API-Key: your-api-key" \
  -d '{
    "video_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "include_audio": true,
    "include_transcript": true,
    "callback_url": "https://your-server.com/webhook",
    "callback_secret": "your-hmac-secret"
  }'
```

活跃任务被复用时，若尚未配置回调，系统会为该任务登记本次回调；若 URL 和签名密钥已相同，则共用该任务的一条通知。若配置不同或任务已经离开活跃状态，接口返回 HTTP 409，不会覆盖原回调或接受本次请求。

### callback_url 要求

- 必须是有效的 HTTPS URL（生产环境）
- 必须接受 POST 请求
- 建议在 10 秒超时内返回 2xx 状态码
- 建议使用公网可访问的地址

### callback_secret 要求

- 长度：8-256 字符
- 用途：HMAC 签名密钥，验证回调真实性
- 建议使用强随机字符串

**生成密钥**：
```bash
# 使用 openssl 生成
openssl rand -hex 32

# 使用 python 生成
python -c "import secrets; print(secrets.token_hex(32))"
```

---

## 回调数据格式

### HTTP 请求头

```http
POST {callback_url}
Content-Type: application/json
X-Signature: sha256=xxxxxxxx
X-Task-Id: 550e8400-e29b-41d4-a716-446655440000
X-Timestamp: 1702357425
```

**请求头说明**：

| 请求头 | 说明 |
|--------|------|
| `Content-Type` | 固定为 `application/json` |
| `X-Signature` | HMAC-SHA256 签名（如果配置了 callback_secret） |
| `X-Task-Id` | 任务 ID |
| `X-Timestamp` | 回调时间戳（Unix 时间戳） |

### 回调数据结构

以下两个示例展示服务实际发送的 JSON。顶层七个键始终存在；可选值缺失时发送 `null`，不会省略键。

#### 任务完成

```json
{
  "task_id": "test-task-001",
  "status": "completed",
  "video_id": "dQw4w9WgXcQ",
  "video_info": {
    "title": "Test Video",
    "author": "Test Author",
    "channel_id": null,
    "duration": 120,
    "description": null,
    "upload_date": null,
    "view_count": null,
    "thumbnail": null
  },
  "files": {
    "audio": {
      "url": "https://api.example.com/api/v1/files/file-audio-001",
      "size": 1024,
      "format": "m4a",
      "bitrate": 128,
      "language": null
    },
    "transcript": {
      "url": "https://api.example.com/api/v1/files/file-transcript-001",
      "size": 1024,
      "format": "json",
      "bitrate": null,
      "language": "en"
    }
  },
  "error": null,
  "expires_at": "2025-12-31T00:00:00Z"
}
```

缓存命中与部分成功也使用 `completed`。如果只有一种文件，另一种文件的键是 `null`；两种文件都没有时，整个 `files` 是 `null`。需要进一步区分结果时，可根据 `task_id` 查询任务。

音频和字幕 URL 的格式相同：`{BASE_URL}/api/v1/files/{file_id}`，不会附加文件名或查询参数。`BASE_URL` 为空时，发送相对于下载服务的 `/api/v1/files/{file_id}`。`size` 的单位为字节；`bitrate` 为音频码率（kbps，未知时为 `null`），`language` 为字幕的语言代码（如 `en`，未知时为 `null`）。

#### 任务失败

```json
{
  "task_id": "test-task-001",
  "status": "failed",
  "video_id": "dQw4w9WgXcQ",
  "video_info": null,
  "files": null,
  "error": {
    "code": "DOWNLOAD_FAILED",
    "message": "Network timeout",
    "retry_count": 2
  },
  "expires_at": null
}
```

### 回调数据字段说明

| 字段 | 类型 | 说明 |
|------|------|------|
| `task_id` | string | 任务 ID，与 `X-Task-Id` 一致 |
| `status` | string | `completed` 或 `failed` |
| `video_id` | string | 视频 ID |
| `video_info` | object / null | 仅在任务完成且有视频元数据时为对象；缺失的元数据字段为 `null` |
| `files` | object / null | 仅在任务完成且有可用文件记录时为对象，包含 `audio`、`transcript` |
| `error` | object / null | 仅在任务失败且有错误码时为对象，包含 `code`、`message`、`retry_count`；无错误消息时为 `Unknown error` |
| `expires_at` | string / null | ISO 8601 文件过期时间；优先取音频文件记录的过期时间，再取字幕，没有则为 `null` |

---

## 签名验证

### 为什么需要签名验证？

签名验证用于确保：
1. 回调确实来自 YouTube Audio API
2. 回调数据未被篡改
3. 防止伪造回调攻击

### 签名算法

系统使用 HMAC-SHA256 算法生成签名：

```python
import hmac
import hashlib

signature = hmac.new(
    secret.encode(),
    body.encode(),
    hashlib.sha256
).hexdigest()
```

签名格式：`sha256=<hexdigest>`

### 验证签名

#### Python 示例

```python
import hmac
import hashlib
from fastapi import FastAPI, Request, HTTPException

app = FastAPI()

def verify_signature(body: bytes, signature: str, secret: str) -> bool:
    """验证 HMAC 签名"""
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(f"sha256={expected}", signature)

@app.post("/webhook")
async def webhook_handler(request: Request):
    # 获取签名
    signature = request.headers.get("X-Signature")

    # 如果没有配置 callback_secret，则跳过签名验证
    if signature:
        secret = "your-hmac-secret"
        body = await request.body()

        # 验证签名
        if not verify_signature(body, signature, secret):
            raise HTTPException(401, "Invalid signature")

    # 处理回调数据
    data = await request.json()

    task_id = data["task_id"]
    status = data["status"]

    print(f"Received webhook for task {task_id}, status: {status}")

    if status == "completed":
        files = data.get("files") or {}
        if files.get("audio"):
            audio_url = files["audio"]["url"]
            print(f"Audio file ready: {audio_url}")

    elif status == "failed":
        # 处理失败事件
        error = data.get("error")
        print(f"Task failed: {error}")

    # 返回 200 状态码
    return {"status": "received"}
```

#### Node.js 示例

```javascript
const crypto = require('crypto');
const express = require('express');

const app = express();
app.use(express.json({
    verify: (req, _res, body) => { req.rawBody = body; },
}));

function verifySignature(body, signature, secret) {
    const expected = crypto
        .createHmac('sha256', secret)
        .update(body)
        .digest('hex');
    return `sha256=${expected}` === signature;
}

app.post('/webhook', (req, res) => {
    const signature = req.headers['x-signature'];

    // 如果没有配置 callback_secret，则跳过签名验证
    if (signature) {
        const secret = 'your-hmac-secret';
        // 签名必须验证收到的原始字节，而不是重新序列化 JSON
        if (!verifySignature(req.rawBody, signature, secret)) {
            return res.status(401).json({ error: 'Invalid signature' });
        }
    }

    // 处理回调数据
    const { task_id, status, files, error } = req.body;

    console.log(`Received webhook for task ${task_id}, status: ${status}`);

    if (status === 'completed') {
        if (files && files.audio) {
            console.log(`Audio file ready: ${files.audio.url}`);
        }
    } else if (status === 'failed') {
        console.log(`Task failed: ${error?.message}`);
    }

    // 返回 200 状态码
    res.json({ status: 'received' });
});

app.listen(3000, () => {
    console.log('Webhook server listening on port 3000');
});
```

#### Go 示例

```go
package main

import (
    "crypto/hmac"
    "crypto/sha256"
    "encoding/hex"
    "encoding/json"
    "fmt"
    "io"
    "net/http"
)

func verifySignature(body []byte, signature, secret string) bool {
    expected := hmac.New(sha256.New, []byte(secret))
    expected.Write(body)
    expectedHex := hex.EncodeToString(expected.Sum(nil))
    return "sha256=" + expectedHex == signature
}

func webhookHandler(w http.ResponseWriter, r *http.Request) {
    signature := r.Header.Get("X-Signature")

    // 读取请求体
    body, err := io.ReadAll(r.Body)
    if err != nil {
        http.Error(w, "Failed to read body", 400)
        return
    }

    // 如果有签名，验证签名
    if signature != "" {
        secret := "your-hmac-secret"
        if !verifySignature(body, signature, secret) {
            http.Error(w, "Invalid signature", 401)
            return
        }
    }

    // 解析 JSON
    var data map[string]interface{}
    if err := json.Unmarshal(body, &data); err != nil {
        http.Error(w, "Invalid JSON", 400)
        return
    }

    // 处理回调数据
    taskID := data["task_id"].(string)
    status := data["status"].(string)

    fmt.Printf("Received webhook for task %s, status: %s\n", taskID, status)

    // 返回 200 状态码
    w.Header().Set("Content-Type", "application/json")
    w.WriteHeader(200)
    json.NewEncoder(w).Encode(map[string]string{"status": "received"})
}

func main() {
    http.HandleFunc("/webhook", webhookHandler)
    fmt.Println("Webhook server listening on port 3000")
    http.ListenAndServe(":3000", nil)
}
```

---

## 最佳实践

### 1. 快速响应

- Webhook 处理应尽可能快速（< 10 秒）
- 建议将耗时操作放入后台任务队列

```python
@app.post("/webhook")
async def webhook_handler(request: Request):
    data = await request.json()

    # 快速验证并接收回调
    task_id = data.get("task_id")

    # 将耗时操作放入后台任务
    process_task_async.delay(task_id)

    # 立即返回
    return {"status": "received"}
```

### 2. 幂等性处理

Webhook 可能重复发送，确保处理逻辑是幂等的。

```python
@app.post("/webhook")
async def webhook_handler(request: Request):
    data = await request.json()
    task_id = data.get("task_id")

    # 检查是否已处理
    if is_task_processed(task_id):
        return {"status": "already_processed"}

    # 处理任务
    process_task(task_id)

    # 标记为已处理
    mark_task_processed(task_id)

    return {"status": "received"}
```

### 3. 重试机制

- 网络超时、连接失败或收到 3xx/5xx 会重试；4xx 不重试，2xx 即成功。
- 每轮最多发送 3 次（含首次）；两次重试分别等待 5 秒和 10 秒。
- 如果进程中断，仍待发送的终态回调可在重启后或定期恢复；接收方应按 `task_id` 去重。

### 4. 安全建议

- **生产环境必须使用 HTTPS**
- **强烈建议配置 callback_secret**
- 验证签名后再处理回调数据
- 定期轮换 callback_secret

---

## 常见问题

### 1. 没有收到 Webhook 回调

**可能原因**：
- callback_url 配置错误
- 服务器未公网可访问
- 服务器未返回 2xx 状态码
- 防火墙拦截

**排查步骤**：
```bash
# 1. 测试 callback_url 是否可访问
curl -X POST https://your-server.com/webhook \
  -H "Content-Type: application/json" \
  -d '{"test": true}'

# 2. 检查服务器日志
# 查看是否有请求记录

# 3. 检查防火墙
# 确保端口 443 或 80 开放
```

### 2. 签名验证失败

**可能原因**：
- callback_secret 配置错误
- 回调数据被篡改
- 时间戳验证失败

**排查步骤**：
```python
# 打印调试信息
print(f"Received signature: {signature}")
print(f"Expected signature: sha256={expected}")

# 确保 callback_secret 一致
secret = "your-hmac-secret"  # 确认与创建任务时一致
```

### 3. 重复收到回调

**原因**：
- 系统重试机制
- 网络延迟导致重复

**解决方案**：
- 实现幂等性处理
- 使用 task_id 去重

---

## 相关文档

- [API 参考文档](../api-reference.md)
- [快速开始指南](../quick-start.md)
