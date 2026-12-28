# Music API (`api/`)

`music-tui` 的配套服务端 `music-api`：多音源搜歌、签名流式播放、歌词、下载入库。纯 Python 标准库 HTTP 服务（`app.py`）+ 音源引擎（`lenomusic_cli.py`，酷我 / 网易云 / 酷狗 / QQ音乐 / 音乐库五源），依赖只有 `requests`、`pycryptodome`、`mutagen`。

## 部署（Docker）

```sh
cd api
cp .env.example .env   # 编辑 .env，把 MUSIC_API_KEY 改成长随机串
./run.sh               # docker build + docker run，端口 8331
curl http://127.0.0.1:8331/health
```

- 不用 compose，`run.sh` 就是 build + run；默认 bridge 网络，端口绑 `0.0.0.0:8331`。绑死某个宿主机 IP（如 Tailscale 地址）的容器，在 Docker 先于组网服务启动时会 bind 失败起不来，所以靠 API Key + 不做路由器端口映射控制暴露面。
- 数据在 `./data`（sqlite，曲目注册表/歌词缓存），下载的歌在 `./library`（带标签、封面、`.lrc`），容器重建不丢。内存限 512m。
- 也可以不用 Docker 直接跑：`pip install requests pycryptodome mutagen && MUSIC_API_KEY=xxx python3 app.py`（数据目录用 `MUSIC_DATA_DIR` / `MUSIC_LIBRARY_DIR` 指定）。

环境变量：`MUSIC_API_KEY`（必填，没设服务直接退出）、`PORT`（默认 8331）、`HOST`（默认 0.0.0.0）、`MUSIC_DATA_DIR`（默认 `/data`）、`MUSIC_LIBRARY_DIR`（默认 `/library`）。

## 接口契约（API Contract）

`music-tui` 客户端通过以下 HTTP + JSON 接口与服务端通信，所有 `/api/*` 请求均携带请求头 `X-API-Key: <key>`（常量时间比较，错 key 返回 401）。

| 方法 | 路径 | 说明 |
| :--- | :--- | :--- |
| `GET` | `/health` | 健康检查（无需鉴权），返回 `{"ok": true, "version": ..., "sources": [...]}` |
| `GET` | `/api/search?q=<kw>&source=<src>&format=<fmt>&limit=5&probe=8` | 搜索曲目，返回 `{"tracks": [{"id", "name", "artist", "album", "duration", "ext", "size_bytes", "size_text", "src", "cover_url"}]}`。`source` 逗号分隔多源，`probe` 是直链探测预算秒数 |
| `POST` | `/api/tracks/<track_id>/play-url` | 返回 `{"url": "/stream/<id>?exp=...&sig=...", "expires_in": 7200}`，HMAC 签名流地址，客户端拼服务地址后播放 |
| `GET` | `/stream/<track_id>?exp=&sig=` | 签名代理音频流（无需 API Key，靠签名 + 2 小时过期），支持 HTTP `206 Partial Content` Range 拖动；上游直链不外泄、不入日志 |
| `GET` | `/api/tracks/<track_id>/lyric` | 获取 LRC 歌词（缓存），返回 `{"lyric": "[00:00.00]..."}` |
| `POST` | `/api/download` | 请求体 `{"track_id": "..."}`，异步下载入库（去重、写标签/嵌封面/同名 `.lrc`），返回 `{"job_id": "...", "status": ...}`；已下载则直接返回已有路径 |
| `GET` | `/api/jobs/<job_id>` | 查询下载任务状态，返回 `{"status": "done"\|"fail"\|"running"\|"queued", "path": "...", "error": "..."}` |
| `GET` | `/api/library` | 获取服务端曲库列表，返回 `{"tracks": [{"id", "name", "artist", "album", "ext", "path", ...}]}` |

## 行为说明

- 搜索会并发探测各音源直链并过滤试听片段/无大小结果；全部音源约 20 秒（单源 20 秒封顶，超时的源自动跳过），指定 `source=kuwo,netease` 这类子集明显更快。当前实际可用主力是酷我 + 网易云，QQ/酷狗经常无结果。
- 酷我官方接口对版权歌只返回 16KB 提示片段（元数据却写着几十 MB），服务会探测实际大小并自动切第三方解析兜底；实在只有片段时播放/下载明确报错，不会把垃圾文件存进曲库。
- 上游直链会过期：服务缓存 30 分钟，播放时遇到 401/403/410 自动重新解析一次。网易/QQ/酷狗的直链解析经第三方接口，挂了就换源，单源失败不影响整个服务。
- 下载入库的标签/封面嵌入覆盖 mp3/flac/m4a/ogg，ape/wav 只落文件 + 歌词。

## 安全与边界

- 只在局域网 / Tailscale 等组网内使用，**不要**做路由器端口映射、不要把服务暴露公网。
- 个人自用，遵守各平台条款与版权法规，不再分发下载的歌曲。
