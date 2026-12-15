# 接口文档

后端在 `<应用目录>/app.sock`（Unix domain socket）上提供 HTTP 服务，由 fnOS 网关以 `/app/sacd2dsf` 前缀转发。所有接口默认 `Content-Type: application/json`，POST 请求体为 JSON。

## 概览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/status` | 服务状态、配置、任务列表、工具与磁盘信息 |
| GET | `/api/log?offset=0` | 增量读取运行日志 |
| GET | `/api/fs/list?path=/vol1/1000` | 浏览服务端目录（供 UI 目录选择器使用） |
| GET | `/api/fs/entries?path=/vol1/1000&focus=a.iso` | 列出目录下的子目录与文件，并标记需定位的文件（供「打开镜像所在文件夹」使用） |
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
  "disk_free_gb": 8312.4,
  "scanned": true,
  "pending_count": 3,
  "can_convert": true,
  "convert_hint": ""
}
```

- `phase`：`idle` / `scanning` / `converting` / `stopping` 等运行阶段
- `items[].status`：`pending` / `running` / `done` / `failed` / `skipped` / `unsupported`
- `tool_ok`：是否找到可执行的 `sacd_extract`
- `scanned`：是否已扫描且扫描结果与当前配置一致（配置改动后自动置 `false`，需重新扫描）
- `pending_count`：当前待转换条目数
- `can_convert`：转换前置条件是否满足（未运行、已扫描、有 `pending` 条目、工具就绪）
- `convert_hint`：不可转换时的中文原因，供 UI 显示在按钮旁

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

## GET /api/fs/entries?path=<绝对路径>&focus=<文件名>

列出目录下的子目录与文件，供界面「打开失败镜像所在文件夹」使用。`focus` 为可选参数，传入文件名（不含路径）后，同名文件会被标记 `focus: true`，前端据此高亮并滚动定位。

```json
{
  "ok": true,
  "path": "/vol1/1000/music/album",
  "parent": "/vol1/1000/music",
  "dirs": [
    { "name": "cd2", "path": "/vol1/1000/music/album/cd2", "dir": true }
  ],
  "files": [
    {
      "name": "disc.iso",
      "path": "/vol1/1000/music/album/disc.iso",
      "dir": false,
      "size": 7459213312,
      "mtime": 1765750800.0,
      "iso": true,
      "focus": true
    }
  ],
  "focus": "disc.iso",
  "focus_found": true,
  "truncated": false,
  "writable": true
}
```

- `files[].iso`：文件名是否以 `.iso` 结尾；`files[].focus`：是否为 `focus` 指定文件
- `files[].size` / `mtime`：文件字节数与修改时间（秒级浮点）
- `focus_found`：`focus` 指定的文件是否存在于该目录
- `truncated`：文件数超过单次上限（2000）时为 `true`，此时仍会保证 `focus` 目标文件出现在 `files` 中
- `writable`：当前用户对该目录是否有写权限
- 目录不存在 → `404`；无权限 → `403`；其他读取失败 → `500`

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
