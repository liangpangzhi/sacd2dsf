# sacd2dsf

飞牛 fnOS 第三方应用：批量扫描指定目录下的 **SACD ISO** 镜像，调用 `sacd_extract` 转换为 **DSF** 分轨文件，可选在转换成功后自动删除源 ISO。

> **非官方发布声明**
> 本项目为个人开发的第三方应用，**与飞牛（fnOS / 飞牛私有云）官方无任何关联**，未获得官方认可、授权或背书。安装与使用风险自负。
>
> 本项目**不包含任何 SACD 镜像、音乐内容或版权素材**，仅提供格式转换的工具能力。请确保你对所转换的镜像拥有合法使用权。本应用不提供任何绕过版权保护的功能。

---

## 功能特性

| 特性 | 说明 |
| --- | --- |
| 批量转换 | 递归扫描目录下所有 `.iso`，逐个转换为 DSF 分轨 |
| 无外部依赖 | 仅使用 fnOS 自带的 Python 3.11 标准库 + 内置 `sacd_extract` |
| DST 解码 | 调用 `sacd_extract -c` 将 DST 压缩的 SACD 转为 DSD |
| 自动删除源 ISO | 可开关，默认**关闭**；仅在转换结果校验通过后删除 |
| 断点续跑 | `skip_existing` 开启时跳过已完成的专辑，中断后可继续 |
| 空间保护 | 转换前校验目标盘剩余空间（`min_free_gb`），空间不足直接跳过 |
| 目录选择器 | 内置服务端目录浏览接口（`/api/fs/list`），无需手输路径 |
| 实时进度 | 任务队列、逐轨进度、滚动日志，可随时停止 |
| 失败重试 | 非 SACD 镜像在预检阶段直接标记「不支持」且不重试；其他失败最多重试 3 次，失败原因转为中文可读文案 |
| 定位源文件 | 点击任务表任意一行，弹出全屏文件管理窗口并高亮定位该 ISO 所在文件夹，可逐级浏览、刷新、复制路径 |
| 本地化界面 | 纯前端单文件，无第三方 CDN，无外链资源 |

## 环境要求

- 设备：飞牛 fnOS，**x86_64** 架构（`manifest` 中 `platform = x86`）
- 运行时：系统自带 `python3`（3.11），无需额外安装 Python 包
- 权限：应用以 `root` 运行并加入 `disk` 组（见 `config/privilege`），以便读取挂载盘

## 安装

### 方式一：应用中心手动安装（推荐）

1. 在 [Releases](../../releases) 下载 `sacd2dsf-<version>.fpk`
2. fnOS 桌面 → 应用中心 → 右上角「手动安装」→ 选择该 fpk
3. 安装完成后从桌面图标打开

### 方式二：命令行安装

```bash
appcenter-cli install-fpk sacd2dsf-<version>.fpk
```

## 使用流程

1. 打开应用 → 进入「设置」面板
2. 填写**扫描目录**（可点击「浏览」使用目录选择器，支持多目录）
3. 选择输出方式：
   - `source`：输出到源 ISO 所在目录旁的子目录（默认）
   - `custom`：输出到指定目录
4. 点击「扫描 ISO」，等待扫描完成
5. 勾选目标项（或全选）→ 点击「开始转换」
6. 观察进度与日志；转换结束可对失败项执行「重置失败项」后重试
7. 需要核对源文件位置时，直接点击任务表中任意一行，即可打开「文件定位」窗口并自动高亮该 ISO

> ⚠️ **危险操作提示**：开启「转换后删除源 ISO」后，转换成功的 ISO 将被**永久删除**，不可恢复。首次使用建议保持关闭，确认产物完整后再开启。

## 配置项

配置持久化在数据目录（`TRIM_PKGVAR`，默认 `/vol1/@appdata/sacd2dsf`）下的 `config.json`。

| 键 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `scan_dirs` | string[] | `[]` | 待扫描目录列表，支持多路径 |
| `output_dir` | string | `""` | `output_mode=custom` 时的输出根目录 |
| `output_mode` | string | `source` | `source` 跟随源目录 / `custom` 指定目录 |
| `output_layout` | string | `folder` | 输出布局，当前固定为「每专辑一个文件夹」 |
| `delete_source` | bool | `false` | 转换成功后删除源 ISO |
| `skip_existing` | bool | `true` | 跳过已完成的专辑（产物校验通过） |
| `min_free_gb` | int | `5` | 目标盘最低剩余空间（GB），不足则跳过 |

## 工作原理

```
启动 (cmd/main)
  └─ python3 app/bin/sacd2dsf.py -data <数据目录> -socket <应用目录>/app.sock
       ├─ 定位 sacd_extract（应用内 bin → PATH 兜底）
       ├─ Unix domain socket 上跑 HTTP 服务，由 fnOS 网关转发 /app/sacd2dsf
       └─ 扫描 → 逐项调用 sacd_extract -2 -s -c -i <ISO> -y <输出目录>
             └─ 校验产物轨数/大小 → 可选删除源 ISO → 更新任务状态
```

- 前端：`app/www/index.html`（单文件，内联 CSS/JS）
- 后端：`app/bin/sacd2dsf.py`（标准库 `http.server` + `socketserver`，Unix socket）
- 接口协议见 [docs/API.md](docs/API.md)

## 目录结构

```
sacd2dsf/
├── manifest                 # 应用元信息（版本、显示名、平台）
├── ICON.PNG                 # 应用图标（小）
├── ICON_256.PNG             # 应用图标（大）
├── app/
│   ├── bin/
│   │   ├── sacd2dsf.py      # 后端服务
│   │   └── sacd_extract     # 第三方二进制，不随仓库分发（见下）
│   ├── ui/
│   │   ├── config           # 桌面入口定义
│   │   └── images/          # 图标 16~256
│   └── www/
│       └── index.html       # Web UI
├── cmd/                     # 生命周期脚本：main / install_* / upgrade_* / ...
├── config/
│   ├── privilege            # 运行身份与用户组
│   └── resource
├── wizard/
│   └── install              # 安装向导文案
├── docs/
│   ├── API.md               # 后端接口说明
│   └── DESIGN.md            # 原始设计规格
├── tools/
│   └── selfcheck.py         # 开发期自检脚本
├── README.md
├── LICENSE
└── THIRD-PARTY-NOTICES.md
```

## 从源码构建

需要 `fnpack`（飞牛打包工具，可在装有 fnOS 开发环境的机器上使用）：

```bash
# 1. 克隆仓库
git clone https://github.com/liangpangzhi/sacd2dsf.git
cd sacd2dsf

# 2. 放置第三方二进制（仓库不含此文件，原因见「第三方组件」）
cp /path/to/sacd_extract app/bin/sacd_extract
chmod +x app/bin/sacd_extract

# 3. 打包
fnpack build          # 产出 sacd2dsf-<version>.fpk

# 4. 安装
appcenter-cli install-fpk sacd2dsf-<version>.fpk
```

## 开发与自检

仓库附带一个开发期自检脚本，覆盖语法编译、应用结构与配置文件校验、后端辅助函数断言、静态资源安全检查：

```bash
python3 tools/selfcheck.py                 # 默认以脚本上一级为工程根
SACD2DSF_ROOT=/path/to/sacd2dsf python3 tools/selfcheck.py
```

该脚本仅用于开发验证，不参与 fpk 打包。

## 第三方组件

| 组件 | 版本 | 来源 | 许可 |
| --- | --- | --- | --- |
| `sacd_extract` | 0.3.9.3-107-g01c90dd | SACD Ripper 及 EuFlo 增强分支的社区构建 | GPL v2 |

`sacd_extract` 的版权归其原作者所有，本项目**不主张其任何权利**。因 GPL v2 合规与体积考虑，仓库源码中**不包含**该二进制：

- 需要自行构建时：从上游项目获取或用官方 Release 中的 `sacd2dsf-*.fpk`（已内置）解包后放入 `app/bin/`
- 分发自打包 fpk 时：请同时遵守 GPL v2 的源码提供义务

详见 [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md)。

## 版本记录

| 版本 | 主要变更 |
| --- | --- |
| 1.0.4 | 失败重试上限 3 次（间隔 4 秒）、逐项转换间隙 2 秒，降低对源盘与 `sacd_extract` 的压力；新增中文失败原因解释与残留分轨清理；前端重写「打开镜像所在文件夹」为文件管理器样式弹窗，任务行整行可点击 |
| 1.0.3 | 新增非 SACD 镜像预检（DVD/视频镜像直接标记「不支持」，不再产生无效转换）；新增 `/api/fs/entries` 目录与文件列表接口 |
| 1.0.2 | 首个公开发布版本：批量扫描转换、断点续跑、空间保护、目录选择器、实时进度 |

## 已知限制

- 只处理真正的 SACD ISO（ScarletBook）。DVD-Video、DVD-Audio 等镜像会在预检阶段被拒绝（日志提示 `Not a ScarletBook disc!`）
- 个别镜像可能因镜像本身损坏或轨道数据异常出现产物不完整，需人工核对后重试
- 目标盘剩余空间按转换前快照判断，超大镜像建议预留双倍空间

## 许可

本项目自有代码以 [MIT License](LICENSE) 发布。
第三方组件遵循其各自许可（见上）。

## 致谢

- SACD Ripper 项目及其社区维护者：`sacd_extract` 的原始实现
- EuFlo：`sacd_extract` 的持续增强与维护
- 飞牛 fnOS 提供的第三方应用打包与运行框架
