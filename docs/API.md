# 接口文档

后端在 `<应用目录>/app.sock`（Unix domain socket）上提供 HTTP 服务，由 fnOS 网关以 `/app/sacd2dsf` 前缀转发。所有接口默认 `Content-Type: application/json`，POST 请求体为 JSON。

## 概览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/status` | 服务状态、配置、任务列表、工具与磁盘信息 |
| GET | `/api/log?offset=0` | 增量读取运行日志 |
| GET | `/api/fs/list?path=/vol1/1000` | 浏览服务端目录（供 UI 目录选择器使用） |
| POST | `/api/config` | 更新配置（部分字段） |
| POST | `/api/scan` | 开始扫描 |
| POST | `/api/convert` | 开始转换 |
| POST | `/api/stop` | 请求停止当前任务 |
| POST | `/api/clear` | 清空任务列表 |
| POST | `/api/reset-failed` | 重置失败项以便重试 |
| GET | `/<静态路径>` | 返回 `app/www` 下的静态文件 |

冲突语义：`/api/scan`、`/api/convert` 在已有任务运行时返回 `409`；其余错误返回对应 4xx/5xx 与 `{"ok": false, "error": "..."}`。

## GET /api/status

```json
{
  "ok": true,
  "version": "1.0.2",
  "running": false,
  "phase": "idle",
  "config": {
    "scan_dirs": ["/vol1/1000/music"],
    "output_dir": "",
    "output_mode": "source",
    "output_layout": "folder",
    "delete_source": false,
    "skip_existing": true,
    "min_free_gb": 5
  },
  "items": [
    {
      "path": "/vol1/1000/music/album/disc.iso",
      "name": "disc.iso",
      "status": "done",
      "progress": 100,
      "tracks": 12,
      "message": ""
    }
  ],
  "tool_ok": true,
  "tool_version": "0.3.9.3-107-g01c90dd",
  "disk_free_gb": 8312.4
}
```

- `phase`：`idle` / `scanning` / `converting` / `stopping` 等运行阶段
- `items[].status`：`pending` / `running` / `done` / `failed` / `skipped`
- `tool_ok`：是否找到可执行的 `sacd_extract`

## GET /api/log?offset=N

返回从字节偏移 `N` 之后的新增日志行，便于前端增量轮询：

```json
{ "ok": true, "offset": 20481, "lines": ["[2026-12-15 00:20:11] ..."] }
```

下次请求传入本次返回的 `offset` 即可。日志文件限制 2000 行 / 5 MB，超出后滚动截断。

## GET /api/fs/list?path=<绝对路径>

列出目录内容，供 UI 选择扫描目录 / 输出目录：

```json
{
  "ok": true,
  "path": "/vol1/1000",
  "parent": "/vol1",
  "entries": [
    { "name": "music", "path": "/vol1/1000/music", "dir": true }
  ],
  "quick": [
    { "name": "/vol1/1000（用户主目录）", "path": "/vol1/1000" }
  ]
}
```

- 目录不存在 → `404`；无权限 → `403`
- `quick` 为常用快捷入口（用户主目录、已配置的扫描目录等）

## POST /api/config

仅更新请求体中出现的字段，未出现的字段保持不变：

```json
{ "scan_dirs": ["/vol1/1000/music"], "output_mode": "source", "delete_source": true }
```

返回更新后的完整配置。

## POST /api/scan

```json
{ "scan_dirs": ["/vol1/1000/music"] }
```

递归扫描 `scan_dirs` 下的 `*.iso`，构建任务队列。已有任务运行时返回 `409`。

## POST /api/convert

```json
{ "paths": ["/vol1/1000/music/album/disc.iso"] }
```

对指定项（缺省为当前队列中的 `pending` 项）开始转换。同一时刻只允许一个转换任务。

## POST /api/stop

请求停止当前任务：先尝试终止子进程，再置状态为 `stopped`。

## POST /api/clear

清空任务列表（不影响磁盘文件）。

## POST /api/reset-failed

将 `failed` 状态的项重置为 `pending`，便于重新转换。注意：若 `skip_existing` 为 `true` 且磁盘上存在校验通过的产物，需要先清理该专辑的残缺输出目录，否则会被跳过。
