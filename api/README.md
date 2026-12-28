# Music API (`api/`)

本目录预留用于存放配套的 `music-api` 服务端代码（后续上传）。

## 客户端接口约定（API Contract）

`music-tui` 客户端通过以下 HTTP + JSON 接口与服务端通信，所有 `/api/*` 请求均携带请求头 `X-API-Key: <key>`：

| 方法 | 路径 | 说明 |
| :--- | :--- | :--- |
| `GET` | `/health` | 健康检查（无需鉴权），返回 `{"ok": true, ...}` |
| `GET` | `/api/search?q=<kw>&source=<src>&format=<fmt>` | 搜索曲目，返回 `{"tracks": [{"id", "name", "artist", "album", "duration", "ext", "size_text", "src"}]}` |
| `POST` | `/api/tracks/<track_id>/play-url` | 获取音频流地址（需支持 HTTP `206 Partial Content` Range 请求），返回 `{"url": "/api/stream/..."}` |
| `GET` | `/api/tracks/<track_id>/lyric` | 获取 LRC 歌词，返回 `{"lyric": "[00:00.00]..."}` |
| `POST` | `/api/download` | 请求体 `{"track_id": "..."}`，触发服务端下载入库，返回 `{"status": "done", "path": "..."}` 或 `{"job_id": "..."}` |
| `GET` | `/api/jobs/<job_id>` | 查询下载任务状态，返回 `{"status": "done"|"fail"|"running", "path": "...", "error": "..."}` |
| `GET` | `/api/library` | 获取服务端曲库列表，返回 `{"tracks": [{"name", "artist", "path"}]}` |
