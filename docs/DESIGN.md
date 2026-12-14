# 设计规格（开发用）

> 本文为 sacd2dsf 的原始实现规格，保留作设计参考。实际行为以代码为准。

# fnOS fpk 工程规格：sacd2dsf（SACD ISO 批量转 DSF）

## 1. 交付目标
在指定目录下产出完整、可直接 `fnpack build` 的 fnOS 应用工程，零外部依赖（仅使用 NAS 系统自带 Python 3.11 标准库 + 工程内自带的 sacd_extract 二进制）。

## 2. 目标目录结构
```
sacd2dsf/
├── manifest
├── ICON.PNG
├── ICON_256.PNG
├── app/
│   ├── bin/
│   │   ├── sacd2dsf.py        # Python 后端（本次要写的核心）
│   │   └── sacd_extract       # 二进制，由主 Agent 放入，你不要生成
│   └── ui/
│       └── index.html         # 单文件前端（内联 CSS/JS，禁用任何 CDN）
├── cmd/
│   ├── main                   # 启停脚本（本次要写）
│   ├── config_init
│   ├── install_init
│   ├── uninstall_init
│   ├── upgrade_init
│   ├── install_callback
│   ├── uninstall_callback
│   ├── upgrade_callback
│   └── config_callback
├── config/
│   ├── resource
│   └── privilege
└── wizard/
    └── install
```
说明：
- `ICON.PNG` / `ICON_256.PNG` 不需要你生成图片，写一个占位说明即可（主 Agent 会放入真实图标）。
- 所有 `cmd/*` 脚本必须 755 权限语义（内容层面写好 shebang 即可）。
- 除 `main` 外其余 cmd 脚本只需 `#!/bin/bash` + `exit 0`（`*_init` 系列保持最小可用）。

## 3. manifest
```
appname               = sacd2dsf
version               = 1.0.0
display_name          = SACD 批量转换
desc                  = 批量扫描指定目录下的 SACD ISO 镜像并转换为 DSF 分轨文件，支持转换成功后自动删除原 ISO；内置 sacd_extract，无需额外安装任何依赖。
platform              = x86
source                = thirdparty
maintainer            = liangpangzhi
distributor           = liangpangzhi
desktop_uidir         = ui
desktop_applaunchname = sacd2dsf.Application
checkport             = false
ctl_stop              = true
disable_authorization_path = false
```
注意：manifest 为 key = value 形式，`desc` 必须单行，不得含换行。

## 4. cmd/main 规格
环境变量（由 fnOS 注入）：`TRIM_APPDEST`（安装目录，如 /vol1/@appcenter/sacd2dsf）、`TRIM_PKGVAR`（数据目录，如 /vol1/@appdata/sacd2dsf）、`TRIM_TEMP_LOGFILE`（可选，错误信息输出文件）。

行为：
- `main start`：若未运行，用 `nohup python3 "${TRIM_APPDEST}/bin/sacd2dsf.py" -data "${TRIM_PKGVAR}" -socket "${TRIM_APPDEST}/app.sock" >>"${TRIM_PKGVAR}/service.log" 2>&1 &` 启动，写 PID 文件 `${TRIM_PKGVAR}/app.pid`，等待 socket 出现（最多 10 秒）；失败时把错误写入 `${TRIM_TEMP_LOGFILE}`（回退到 `${TRIM_PKGVAR}/last-error.log`）并 exit 1。
- `main stop`：读取 PID，先 TERM，最多等 15 秒，超时 KILL；清理 socket 文件与 PID 文件，exit 0。
- `main status`：运行中 exit 0，否则 exit 3。
- 其他参数 exit 1。
- 用 `set -eu`，PID 复用前用 `kill -0` 校验，防止误杀。

## 5. 后端 sacd2dsf.py 规格

### 5.1 启动参数
`-data <数据目录>`（必填）、`-socket <socket 路径>`（必填，缺失时回退 `<data>/app.sock`）。

### 5.2 HTTP 服务（unix socket，标准库实现）
- 用 `socketserver.ThreadingUnixStreamServer` + `http.server.BaseHTTPRequestHandler` 组合；需重写 `get_request` 给无 client_address 的连接补 `('localhost', 0)`，否则 handler 会报错。
- 线程化，`daemon_threads = True`。
- 启动前若 socket 文件存在先删除；退出时删除。
- 所有请求路径先剥离可能的网关前缀 `/app/sacd2dsf`，剥离后按路由分发（保证 `GET /`、`GET /app/sacd2dsf/` 都能访问首页）。
- 静态文件从 `${TRIM_APPDEST 同级}/ui` 提供——实际取脚本所在目录的上一级 `ui` 目录，即 `<脚本目录>/../ui/`；正确设置 Content-Type，支持 `index.html` 默认文档；禁止路径穿越。

### 5.3 配置文件 `<data>/config.json`
```json
{
  "scan_dirs": ["/vol8/1000/无损音乐"],
  "output_dir": "/vol8/1000/无损音乐/DSF",
  "output_layout": "folder",      // folder = 每张 ISO 一个同名子目录（默认）
  "delete_source": false,          // 转换成功后删除原 ISO
  "skip_existing": true,           // 输出目录已存在且非空则跳过
  "min_free_gb": 5                 // 转换前要求的最小剩余空间，不足则暂停并提示
}
```
默认值：scan_dirs 为空数组、output_dir 为空、delete_source=false、skip_existing=true、min_free_gb=5。

### 5.4 状态与队列 `<data>/state.json`
```json
{
  "items": [
    {"path": "...", "name": "...", "size": 123, "status": "pending|running|done|failed|skipped|unsupported",
     "tracks": 0, "produced": 0, "produced_bytes": 0, "message": "", "updated_at": "ISO时间"}
  ],
  "running": false,
  "phase": "idle|scanning|converting"
}
```
- state.json 原子写（写临时文件 + os.replace）。
- 启动时若上次处于 running 状态，把 running 重置为 false，把 running 项改回 pending 并记录"上次中断"。

### 5.5 扫描（POST /api/scan）
- 递归遍历 `scan_dirs`，大小写不敏感匹配 `*.iso`。
- 对每个 ISO 运行 `sacd_extract -P -i "<iso>"`（超时 120 秒），解析输出中的 `Track Count`：
  - 解析到 Track Count ≥ 1 → `pending`，记录 tracks
  - 无 Track Count（DVD-Video 等）→ `unsupported`，message 记"非 SACD 镜像"
  - 命令失败/超时 → `failed`，message 记错误摘要（取 stderr 前 200 字符）
- 扫描在后台线程执行，`phase=scanning`，结束时回 `idle`；进程内加锁保护 state。
- 已存在同路径且信息未变的条目可复用（按 path + size + mtime 判断），避免重复预检。

### 5.6 转换（POST /api/convert）
- 串行处理所有 `pending` 项（机械盘阵列，禁止并发）。
- 每项：
  1. 目标目录 `outdir = <output_dir>/<ISO 基名>`（去掉 .iso/.ISO 扩展名）；`os.makedirs(outdir, exist_ok=True)`
  2. `skip_existing` 为真且 outdir 内已有 `.dsf` 文件 → 标记 `skipped`
  3. 检查 output_dir 所在分区剩余空间 ≥ `min_free_gb`，不足则停止队列，message 提示空间不足
  4. 执行 `sacd_extract -2 -s -c -i "<iso>" -y "<outdir>"`（不设超时上限，但记录耗时；输出重定向到日志）
  5. 校验：outdir 内 `.dsf` 数量 ≥ tracks 且全部文件 > 1MB；通过 → `done`，produced=实际数量、produced_bytes=总字节
  6. 校验不通过 → `failed`，message 记"产物不完整（N/M 轨）"
  7. 若 `delete_source` 为真且状态为 `done` → `os.remove(iso)`，message 追加"已删除原 ISO"
  8. 若转换过程中用户点停止 → 当前项完成校验后退出队列，剩余保持 pending
- `phase=converting`，结束后回 `idle`。

### 5.7 接口清单
| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 返回 ui/index.html |
| GET | `/api/status` | 返回 `{config, items, running, phase, version, tool_ok, tool_version, disk_free_gb}` |
| POST | `/api/config` | body 为 JSON 配置，合并保存并返回新配置 |
| POST | `/api/scan` | 启动扫描，立即返回 `{"ok":true}` |
| POST | `/api/convert` | 启动转换，立即返回 `{"ok":true}`；已在运行时返回 409 |
| POST | `/api/stop` | 请求停止（置停止标志） |
| POST | `/api/clear` | 清空非 running 的任务项 |
| POST | `/api/reset-failed` | 把 failed 重置为 pending |
| GET | `/api/log?offset=N` | 返回 `{offset, lines:[...]}` 增量日志（内存保留最近 2000 行，同时落盘 `<data>/sacd2dsf.log`） |
- 所有 JSON 响应 `Content-Type: application/json; charset=utf-8`，`ensure_ascii=False`。
- 异常统一捕获，返回 500 + `{"ok":false,"error":"..."}`，不得让服务崩溃。

### 5.8 sacd_extract 定位
- 优先 `<脚本目录>/sacd_extract`，其次 `<脚本目录>/../bin/sacd_extract`，再查 PATH。
- 启动时 `os.chmod` 确保 755（忽略失败）。
- `tool_ok` / `tool_version`：运行 `sacd_extract -v` 取首行版本串。

### 5.9 日志
格式 `[YYYY-MM-DD HH:MM:SS] 内容`；同时 append 到 `<data>/sacd2dsf.log`（超过 5MB 轮转为 .1）。

## 6. 前端 index.html 规格
- 纯静态单文件，无外部依赖、无 CDN、离线可用；中文界面；深色/浅色不强制，但要清晰专业。
- 分区块：
  1. 头部：应用名 + 工具状态（sacd_extract 版本、是否可用）+ 磁盘剩余
  2. 设置卡：扫描目录（多行 textarea，一行一个）、输出目录（input）、转换后删除原 ISO（checkbox，带醒目风险说明）、跳过已存在产物（checkbox）、最小剩余空间（number，GB）→ 保存按钮
  3. 操作栏：扫描 ISO / 开始转换 / 停止 / 清空列表 / 重置失败项
  4. 进度：总体进度条 + 统计（总数、待处理、已完成、失败、跳过、不支持）
  5. 任务表格：序号、文件名、大小、音轨、状态（带颜色标签）、产物、信息；限高滚动
  6. 日志面板：等宽字体，自动滚动，限高
- 每 2 秒轮询 `/api/status` 和 `/api/log?offset=`，页面隐藏时（document.hidden）暂停轮询。
- 接口基址用相对路径（`api/status` 形式，不要以 `/` 开头），保证在 `http://nas:5666/app/sacd2dsf/` 下正常工作。
- 「转换后删除原 ISO」勾选时，点击开始转换需二次确认弹窗，文案明确"将永久删除转换成功的原 ISO 文件"。
- 所有 fetch 加错误处理，失败时在页面顶部显示提示条。

## 7. 约束
- 只使用 Python 3.11 标准库，禁止 pip 安装任何第三方包。
- 不要生成 `sacd_extract` 二进制内容。
- 代码注释用中文，命名清晰。
- 前端与后端均需可读、可维护，不要压缩混淆。
- 完成后自检：`python3 -m py_compile app/bin/sacd2dsf.py` 通过；`bash -n cmd/main` 通过。
