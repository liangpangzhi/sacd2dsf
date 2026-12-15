#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sacd2dsf 后端服务。

职责：
  1. 在 unix domain socket 上提供 HTTP 服务（socketserver + BaseHTTPRequestHandler）
  2. 提供扫描 / 预检 / 转换 / 停止 / 状态 / 日志等 REST 接口
  3. 调用内置 sacd_extract 完成 SACD ISO 到 DSF 分轨的转换

仅依赖 Python 3.11 标准库。
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import re
import shutil
import signal
import socketserver
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

APP_NAME = "sacd2dsf"
APP_VERSION = "1.0.4"
APP_PREFIX = "/app/sacd2dsf"

# 脚本位于 <应用目录>/bin/sacd2dsf.py
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
# 前端资源目录：优先 <应用目录>/www（fnpack 约定的网页资源目录），回退 <应用目录>/ui
UI_DIR = os.path.normpath(os.path.join(SCRIPT_DIR, os.pardir, "www"))
if not os.path.isdir(UI_DIR):
    UI_DIR = os.path.normpath(os.path.join(SCRIPT_DIR, os.pardir, "ui"))

PROBE_TIMEOUT = 120                    # 预检单文件超时（秒）
WAIT_STOP_SECONDS = 3                  # 退出时等待工作线程的秒数
LOG_MAX_LINES = 2000                   # 内存日志保留行数
LOG_MAX_BYTES = 5 * 1024 * 1024        # 日志文件轮转阈值
MIN_TRACK_FILE_BYTES = 1024 * 1024     # 单轨 DSF 视为有效的最小字节数
FILE_LIST_LIMIT = 2000                 # 「打开所在文件夹」单次最多返回的文件条数
CONVERT_MAX_ATTEMPTS = 3               # 单个 ISO 最多尝试次数（首次 + 2 次重试）
CONVERT_RETRY_DELAY = 4                # 每次重试前的等待秒数
CONVERT_GAP_SECONDS = 2.0              # 相邻两个 ISO 之间的间隔，避免进程启动竞争
PARTIAL_FILE_BYTES = 64 * 1024         # 小于该字节的 DSF 视为本次转换的残缺产物

# sacd_extract 判定「不是 SACD 光盘」的固定输出（DVD/视频镜像常见）
NON_SACD_MARKERS = (
    "not a scarletbook disc",
    "can't read master toc",
    "cannot read master toc",
)
# sacd_extract 启动即中止的特征输出
ABORT_MARKERS = (
    "stop processing",
    "program terminates",
)

STATUS_TEXT = {
    "pending": "待处理",
    "running": "转换中",
    "done": "已完成",
    "failed": "失败",
    "skipped": "已跳过",
    "unsupported": "不支持",
}

CONFIG_DEFAULTS = {
    "scan_dirs": [],
    "output_dir": "",
    "output_mode": "source",
    "output_layout": "folder",
    "delete_source": False,
    "skip_existing": True,
    "min_free_gb": 5,
}

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".txt": "text/plain; charset=utf-8",
}

TRACK_COUNT_RE = re.compile(r"track\s*count\s*[:=]\s*(\d+)", re.IGNORECASE)


# --------------------------------------------------------------------------
# 通用小工具
# --------------------------------------------------------------------------

def make_executable(path):
    """尽量给可执行文件补上 0755 权限，失败不影响主流程。"""
    try:
        mode = os.stat(path).st_mode
        if mode & 0o111 != 0o111:
            os.chmod(path, 0o755)
    except OSError:
        pass


def atomic_write_json(path, payload):
    """原子写 JSON：先写临时文件再 rename，避免进程被杀导致文件半截。"""
    tmp = "%s.tmp" % path
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(payload, fp, ensure_ascii=False, indent=2)
        fp.flush()
        os.fsync(fp.fileno())
    os.replace(tmp, path)


def read_json_file(path, default):
    """读 JSON，文件不存在或损坏时返回默认值。"""
    try:
        with open(path, "r", encoding="utf-8") as fp:
            data = json.load(fp)
    except (OSError, ValueError):
        return default
    if not isinstance(data, dict):
        return default
    return data


def normalize_path(value):
    """规整目录字符串：去首尾空白，统一去掉尾部斜杠（根目录除外）。"""
    if value is None:
        return ""
    text = str(value).strip().replace("\\", "/")
    while len(text) > 1 and text.endswith("/"):
        text = text[:-1]
    return text


def normalize_dirs(value):
    """把扫描目录规整为去重后的路径列表，兼容数组与换行文本两种入参。"""
    if value is None:
        return []
    if isinstance(value, str):
        raw = value.replace(",", "\n").replace(";", "\n").splitlines()
    elif isinstance(value, (list, tuple)):
        raw = []
        for item in value:
            if isinstance(item, str):
                raw.extend(item.replace(",", "\n").replace(";", "\n").splitlines())
    else:
        return []
    result = []
    for item in raw:
        text = normalize_path(item)
        if text and text not in result:
            result.append(text)
    return result


OUTPUT_MODE_SOURCE = "source"
OUTPUT_MODE_CUSTOM = "custom"


def normalize_output_mode(value):
    """输出位置模式：source=与 ISO 同目录（默认），custom=指定的固定目录。"""
    text = str(value or "").strip().lower()
    if text in ("custom", "fixed", "manual", OUTPUT_MODE_CUSTOM):
        return OUTPUT_MODE_CUSTOM
    return OUTPUT_MODE_SOURCE


def resolve_output_dir(iso_path, config):
    """按输出模式解析单个 ISO 的产物目录，返回 (产物目录, 根目录)。"""
    base = os.path.splitext(os.path.basename(iso_path))[0]
    if normalize_output_mode(config.get("output_mode")) == OUTPUT_MODE_CUSTOM:
        root = normalize_path(config.get("output_dir")) or ""
    else:
        root = normalize_path(os.path.dirname(iso_path)) or "/"
    return os.path.join(root, base), root


def quick_dirs(config=None):
    """目录选择器的快捷入口：根目录、数据盘、用户主目录、当前扫描目录。"""
    items = [{"name": "根目录 /", "path": "/"}]
    try:
        with os.scandir("/") as it:
            names = sorted((entry.name for entry in it if entry.is_dir(follow_symlinks=False)), key=str.lower)
    except OSError:
        names = []
    for name in names:
        if not re.match(r"^(vol|volume)\d+$", name):
            continue
        # 只列出含用户空间（/volN/1000）的数据盘，避免大量空挂载点干扰选择
        if os.path.isdir(os.path.join("/", name, "1000")):
            items.append({"name": "/" + name, "path": "/" + name})
    if os.path.isdir("/vol1/1000"):
        items.append({"name": "/vol1/1000（用户主目录）", "path": "/vol1/1000"})
    for path in (config or {}).get("scan_dirs", [])[:5]:
        if path and os.path.isdir(path):
            items.append({"name": "扫描目录 " + path, "path": path})
    result = []
    seen = set()
    for item in items:
        if item["path"] in seen:
            continue
        seen.add(item["path"])
        result.append(item)
    return result


def list_directories(path):
    """列出指定目录下的子目录，供前端目录选择器使用。"""
    base = normalize_path(path) or "/"
    if not os.path.isdir(base):
        raise FileNotFoundError("目录不存在：%s" % base)
    dirs = []
    iso_count = 0
    with os.scandir(base) as it:
        for entry in it:
            try:
                if entry.is_dir(follow_symlinks=True):
                    if entry.name.startswith("."):
                        continue
                    dirs.append({"name": entry.name, "path": entry.path})
                elif entry.name.lower().endswith(".iso"):
                    iso_count += 1
            except OSError:
                continue
    dirs.sort(key=lambda item: item["name"].lower())
    parent = "" if base == "/" else (os.path.dirname(base) or "/")
    return {
        "ok": True,
        "path": base,
        "parent": parent,
        "dirs": dirs,
        "iso_count": iso_count,
        "writable": os.access(base, os.W_OK),
    }


def config_signature(config):
    """计算与扫描结果相关的配置指纹。

    扫描目录、输出模式与输出目录会直接影响扫描范围与产物位置，
    这些项一旦变化，旧的扫描结论就不再可信，必须重新扫描。
    """
    payload = {
        "scan_dirs": normalize_dirs((config or {}).get("scan_dirs")),
        "output_mode": normalize_output_mode((config or {}).get("output_mode")),
        "output_dir": normalize_path((config or {}).get("output_dir")),
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def list_directory_entries(path, focus=""):
    """列出目录下的子目录与文件，并标记需要定位的文件。

    供界面「打开镜像所在文件夹」使用：除子目录外还返回文件清单，
    并把 focus 指定的文件名标记为 focus=True，便于前端高亮与滚动定位。
    """
    base = normalize_path(path) or "/"
    if not os.path.isdir(base):
        raise FileNotFoundError("目录不存在：%s" % base)
    focus_name = os.path.basename(str(focus or "").replace("\\", "/").strip())
    dirs = []
    files = []
    focus_row = None
    truncated = False
    with os.scandir(base) as it:
        for entry in it:
            try:
                if entry.is_dir(follow_symlinks=True):
                    if entry.name.startswith("."):
                        continue
                    dirs.append({"name": entry.name, "path": entry.path, "dir": True})
                    continue
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            is_focus = bool(focus_name) and entry.name == focus_name
            row = {
                "name": entry.name,
                "path": entry.path,
                "dir": False,
                "size": int(info.st_size),
                "mtime": float(info.st_mtime),
                "iso": entry.name.lower().endswith(".iso"),
                "focus": is_focus,
            }
            if is_focus and focus_row is None:
                focus_row = row
            if len(files) >= FILE_LIST_LIMIT:
                truncated = True
                continue
            files.append(row)
    if focus_row is not None and focus_row not in files:
        # 目标文件落在截断范围外时仍要返回，否则前端无法定位
        files.append(focus_row)
    dirs.sort(key=lambda item: item["name"].lower())
    files.sort(key=lambda item: item["name"].lower())
    parent = "" if base == "/" else (os.path.dirname(base) or "/")
    return {
        "ok": True,
        "path": base,
        "parent": parent,
        "dirs": dirs,
        "files": files,
        "focus": focus_name,
        "focus_found": focus_row is not None,
        "truncated": truncated,
        "writable": os.access(base, os.W_OK),
    }


def to_bool(value, default=False):
    """宽松布尔解析，兼容表单提交的字符串。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on", "y")
    return default


def to_int(value, default=0, minimum=0, maximum=None):
    """宽松整数解析并按区间裁剪。"""
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        number = default
    if number < minimum:
        number = minimum
    if maximum is not None and number > maximum:
        number = maximum
    return number


def format_duration(seconds):
    """把秒数格式化为便于阅读的中文时长。"""
    seconds = int(max(0, seconds))
    if seconds < 60:
        return "%d 秒" % seconds
    minutes, sec = divmod(seconds, 60)
    if minutes < 60:
        return "%d 分 %d 秒" % (minutes, sec)
    hours, minutes = divmod(minutes, 60)
    return "%d 小时 %d 分" % (hours, minutes)


def existing_ancestor(path):
    """向上找到第一个真实存在的祖先目录，用于查询可用空间。"""
    current = os.path.abspath(path)
    while current and not os.path.exists(current):
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return current


def disk_free_gb(path):
    """返回指定路径所在分区的可用空间（GB）；无法确定时返回 None。"""
    if not path:
        return None
    try:
        usage = shutil.disk_usage(existing_ancestor(path))
    except OSError:
        return None
    return usage.free / float(1024 ** 3)


def decode_output(data):
    """稳妥地把子进程输出解码为文本。"""
    if not data:
        return ""
    if isinstance(data, str):
        return data
    return data.decode("utf-8", "replace")


def tail_lines(stdout, stderr, limit=5):
    """取子进程输出尾部若干行，用于写入日志。"""
    text = decode_output(stdout) + "\n" + decode_output(stderr)
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    return [line[:200] for line in lines[-limit:]]


def first_error_line(text, limit=200):
    """从工具输出中提取一句错误摘要。"""
    for line in (text or "").splitlines():
        line = line.strip()
        if line:
            return line[:limit]
    return ""


def contains_marker(text, markers):
    """判断工具输出中是否包含任一关键字（大小写不敏感）。"""
    low = (text or "").lower()
    return any(marker in low for marker in markers)


def is_non_sacd(text):
    """判定工具输出是否表示「该镜像不是 SACD 光盘」。"""
    return contains_marker(text, NON_SACD_MARKERS)


def describe_failure(text, returncode):
    """把 sacd_extract 的英文输出翻译成一句可读的中文失败原因。"""
    if is_non_sacd(text):
        return "非 SACD 光盘（DVD 或视频镜像），不支持转换"
    low = (text or "").lower()
    if "no such file or directory" in low:
        return "ISO 文件不存在或已被移动"
    if "permission denied" in low:
        return "没有权限读取该 ISO，或无法写入输出目录"
    if "no space left on device" in low:
        return "磁盘空间不足"
    if contains_marker(text, ABORT_MARKERS):
        return "sacd_extract 启动后立即中止"
    detail = first_error_line(text)
    if detail:
        return detail
    return "内置转换工具未给出明确原因（返回码 %d），请查看应用日志" % returncode


def cleanup_partial(outdir, since):
    """删除本次转换产生的残缺 DSF（极小文件），避免污染下一次尝试与最终统计。"""
    removed = 0
    if not os.path.isdir(outdir):
        return 0
    for current, _dirs, files in os.walk(outdir):
        for name in files:
            if not name.lower().endswith(".dsf"):
                continue
            full = os.path.join(current, name)
            try:
                info = os.stat(full)
            except OSError:
                continue
            if since is not None and info.st_mtime < since:
                continue
            if info.st_size > PARTIAL_FILE_BYTES:
                continue
            try:
                os.remove(full)
                removed += 1
            except OSError:
                pass
    return removed


def parse_track_count(text):
    """解析 sacd_extract -P 输出中的 Track Count。"""
    match = TRACK_COUNT_RE.search(text or "")
    if not match:
        return 0
    try:
        return int(match.group(1))
    except ValueError:
        return 0


def inspect_outdir(outdir, since=None):
    """递归统计输出目录中的 dsf 文件：数量、总字节、明显偏小的文件数。

    sacd_extract 会在 -y 指定的目录下再建一层「专辑名」子目录，
    因此必须递归统计，否则会把成功产出误判为 0 轨。
    since 不为 None 时只统计修改时间不早于该时间戳的文件，
    用于区分“本次转换新产出”的分轨，避免历史残留文件掩盖转换失败。
    """
    count = 0
    total = 0
    small = 0
    if not os.path.isdir(outdir):
        return 0, 0, 0
    for current, _dirs, files in os.walk(outdir):
        for name in files:
            if not name.lower().endswith(".dsf"):
                continue
            full = os.path.join(current, name)
            try:
                info = os.stat(full)
            except OSError:
                continue
            if since is not None and info.st_mtime < since:
                continue
            count += 1
            total += info.st_size
            if info.st_size <= MIN_TRACK_FILE_BYTES:
                small += 1
    return count, total, small


def tidy_track_name(filename):
    """把 sacd_extract 的占位曲名（NN - unknown track title.dsf）收敛为 NN.dsf。"""
    match = re.match(r"^(\d+)\s*-\s*unknown track title\.dsf$", filename.strip(), re.IGNORECASE)
    if match:
        return "%s.dsf" % match.group(1)
    return filename


def flatten_outdir(outdir):
    """把 sacd_extract 建出的子目录中的 DSF 平铺到 outdir 顶层，并清理空目录。

    返回 (移出文件数, 重命名文件数)。
    """
    moved = 0
    renamed = 0
    if not os.path.isdir(outdir):
        return 0, 0
    try:
        entries = sorted(os.listdir(outdir))
    except OSError:
        return 0, 0
    for entry in entries:
        sub = os.path.join(outdir, entry)
        if not os.path.isdir(sub):
            continue
        for current, _dirs, files in os.walk(sub, topdown=False):
            for name in sorted(files):
                if not name.lower().endswith(".dsf"):
                    continue
                src = os.path.join(current, name)
                target_name = tidy_track_name(name)
                if target_name != name:
                    renamed += 1
                dst = os.path.join(outdir, target_name)
                if os.path.exists(dst):
                    stem, ext = os.path.splitext(target_name)
                    index = 2
                    while os.path.exists(os.path.join(outdir, "%s (%d)%s" % (stem, index, ext))):
                        index += 1
                    dst = os.path.join(outdir, "%s (%d)%s" % (stem, index, ext))
                try:
                    shutil.move(src, dst)
                    moved += 1
                except OSError:
                    continue
            try:
                os.rmdir(current)
            except OSError:
                pass
    return moved, renamed


def locate_tool():
    """按优先级定位 sacd_extract：同目录 > ../bin > PATH。"""
    candidates = [
        os.path.join(SCRIPT_DIR, "sacd_extract"),
        os.path.normpath(os.path.join(SCRIPT_DIR, os.pardir, "bin", "sacd_extract")),
    ]
    for path in candidates:
        if os.path.isfile(path):
            make_executable(path)
            return path
    found = shutil.which("sacd_extract")
    if found:
        make_executable(found)
        return found
    return ""


def probe_tool_version(tool):
    """读取 sacd_extract 版本号（首行非空输出）。"""
    if not tool:
        return ""
    try:
        proc = subprocess.run(
            [tool, "-v"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    text = decode_output(proc.stdout) + "\n" + decode_output(proc.stderr)
    line = first_error_line(text)
    return line


# --------------------------------------------------------------------------
# 日志缓冲
# --------------------------------------------------------------------------

class LogBuffer:
    """带序号的内存日志环形缓冲，同时落盘并做大小轮转。"""

    def __init__(self, path):
        self._lock = threading.Lock()
        self._path = path
        self._buf = collections.deque(maxlen=LOG_MAX_LINES)
        self._seq = 0

    @property
    def offset(self):
        """下一条日志的序号，前端用它作为增量拉取的游标。"""
        with self._lock:
            return self._seq

    def log(self, message):
        line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), message)
        with self._lock:
            self._buf.append((self._seq, line))
            self._seq += 1
            self._write_locked(line)

    def _write_locked(self, line):
        """持锁写入日志文件，异常一律吞掉（日志不能影响业务）。"""
        try:
            directory = os.path.dirname(self._path)
            if directory and not os.path.isdir(directory):
                os.makedirs(directory, exist_ok=True)
            if os.path.exists(self._path) and os.path.getsize(self._path) > LOG_MAX_BYTES:
                rotated = self._path + ".1"
                try:
                    if os.path.exists(rotated):
                        os.remove(rotated)
                    os.replace(self._path, rotated)
                except OSError:
                    pass
            with open(self._path, "a", encoding="utf-8") as fp:
                fp.write(line + "\n")
        except OSError:
            pass

    def since(self, offset):
        """返回 (新的游标, 从 offset 起的所有日志行)。"""
        with self._lock:
            lines = [text for seq, text in self._buf if seq >= offset]
            return self._seq, lines


# --------------------------------------------------------------------------
# 业务主体
# --------------------------------------------------------------------------

class AppService:
    """扫描 / 转换任务的状态机，供 HTTP 层调用。"""

    def __init__(self, data_dir):
        self.data_dir = data_dir
        self.config_path = os.path.join(data_dir, "config.json")
        self.state_path = os.path.join(data_dir, "state.json")
        self.logger = LogBuffer(os.path.join(data_dir, "sacd2dsf.log"))

        self.lock = threading.RLock()
        self.items = []
        self.phase = "idle"
        self.running = False
        self.stop_event = threading.Event()
        self.worker = None
        self._last_save = 0.0
        # 扫描闸门：只有完成过一次有效扫描且相关配置未变更时，才允许开始转换
        self.scanned = False
        self.scan_sig = ""
        # 扫描结果是否因配置变更而作废（用于区分"从未扫描"与"需重新扫描"的提示）
        self.scan_stale = False

        self.tool_path = locate_tool()
        self.tool_ok = bool(self.tool_path)
        self.tool_version = probe_tool_version(self.tool_path)

        self.config = self._load_config()
        self._load_state()

        if self.tool_ok:
            self.logger.log("找到 sacd_extract：%s（%s）" % (self.tool_path, self.tool_version or "版本未知"))
        else:
            self.logger.log("未找到 sacd_extract，扫描与转换将不可用")

    # ---------------- 配置与状态持久化 ----------------

    def _load_config(self):
        raw = read_json_file(self.config_path, {})
        config = dict(CONFIG_DEFAULTS)
        config["scan_dirs"] = normalize_dirs(raw.get("scan_dirs"))
        config["output_dir"] = normalize_path(raw.get("output_dir"))
        config["output_mode"] = normalize_output_mode(raw.get("output_mode"))
        config["output_layout"] = "folder"
        config["delete_source"] = to_bool(raw.get("delete_source"), False)
        config["skip_existing"] = to_bool(raw.get("skip_existing"), True)
        config["min_free_gb"] = to_int(raw.get("min_free_gb"), 5, 0, 100000)
        return config

    def _write_config(self):
        try:
            atomic_write_json(self.config_path, self.config)
        except OSError as exc:
            self.logger.log("保存配置失败：%s" % exc)

    def _load_state(self):
        raw = read_json_file(self.state_path, {})
        items = raw.get("items")
        scanned = to_bool(raw.get("scanned"), False)
        scan_sig = raw.get("scan_sig")
        if not isinstance(scan_sig, str):
            scan_sig = ""
        loaded = []
        if isinstance(items, list):
            for entry in items:
                if not isinstance(entry, dict):
                    continue
                path = entry.get("path")
                if not isinstance(path, str) or not path:
                    continue
                status = entry.get("status")
                if status not in STATUS_TEXT:
                    status = "pending"
                # 上次退出时仍在运行的条目回退为待处理，避免状态悬挂
                message = entry.get("message") or ""
                if status == "running":
                    status = "pending"
                    message = "上次任务被中断，已重置为待处理"
                loaded.append({
                    "path": path,
                    "name": entry.get("name") or os.path.basename(path),
                    "size": to_int(entry.get("size"), 0, 0),
                    "mtime": float(entry.get("mtime") or 0),
                    "status": status,
                    "tracks": to_int(entry.get("tracks"), 0, 0),
                    "produced": to_int(entry.get("produced"), 0, 0),
                    "produced_bytes": to_int(entry.get("produced_bytes"), 0, 0),
                    "message": message,
                    "updated_at": entry.get("updated_at") or "",
                })
        with self.lock:
            self.items = loaded
            # 上次扫描结果仍然有效的前提：确实扫描过、队列非空、且配置指纹未变
            self.scanned = bool(scanned and loaded)
            self.scan_sig = scan_sig if self.scanned else ""
            # 曾扫描过但配置指纹不匹配，或结果已被标记失效时，提示用户重新扫描
            self.scan_stale = bool(
                loaded and (not self.scanned or self.scan_sig != config_signature(self.config))
            )
        if loaded:
            self.logger.log("载入上次任务状态，共 %d 个条目" % len(loaded))

    def _save_state(self, force=False):
        """状态落盘；非强制时按最小间隔合并写入，降低 IO 频率。"""
        with self.lock:
            now = time.time()
            if not force and now - self._last_save < 1.0:
                return
            self._last_save = now
            payload = {
                "items": self.items,
                "running": self.running,
                "phase": self.phase,
                "scanned": self.scanned,
                "scan_sig": self.scan_sig,
                "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
        try:
            atomic_write_json(self.state_path, payload)
        except OSError as exc:
            self.logger.log("保存任务状态失败：%s" % exc)

    # ---------------- 扫描闸门 ----------------

    def _invalidate_scan_if_changed(self):
        """配置指纹变化时作废已有扫描结论，强制用户重新扫描。"""
        with self.lock:
            if not self.scanned and not self.scan_sig:
                return False
            if self.scan_sig == config_signature(self.config):
                return False
            self.scanned = False
            self.scan_sig = ""
            self.scan_stale = True
            self._save_state(force=True)
        self.logger.log("设置已变更，已有扫描结果作废，请重新扫描后再转换")
        return True

    def _scan_invalid_reason(self):
        """返回「必须先扫描 / 需重新扫描」的原因；可转换时返回空串。"""
        with self.lock:
            if self.running or self.phase == "scanning":
                return "任务运行中，结束后可再次操作"
            if not self.tool_ok:
                return "未找到 sacd_extract 可执行文件，无法转换"
            if not self.scanned or self.scan_sig != config_signature(self.config):
                if self.scan_stale:
                    return "设置已变更，请重新扫描后再转换"
                return "请先点击「扫描 ISO」，扫描完成后才能开始转换"
            has_pending = any(item.get("status") == "pending" for item in self.items)
        if not has_pending:
            return "当前没有待转换的任务，请重新扫描"
        return ""

    # ---------------- 对外数据 ----------------

    def build_status(self):
        with self.lock:
            items = [dict(item) for item in self.items]
            config = dict(self.config)
            running = self.running
            phase = self.phase
            scanned = bool(self.scanned) and self.scan_sig == config_signature(config)
            pending_count = sum(1 for item in items if item.get("status") == "pending")
        if normalize_output_mode(config.get("output_mode")) == OUTPUT_MODE_CUSTOM:
            free_gb = disk_free_gb(config.get("output_dir") or "")
        else:
            free_gb = None
        if free_gb is None and config.get("scan_dirs"):
            free_gb = disk_free_gb(config["scan_dirs"][0])
        if running:
            convert_hint = "任务运行中，结束后可再次操作"
        elif not self.tool_ok:
            convert_hint = "未找到 sacd_extract 可执行文件，无法转换"
        elif not scanned:
            convert_hint = ("设置已变更，请重新扫描后再转换"
                            if self.scan_stale else "请先点击「扫描 ISO」，扫描完成后才能开始转换")
        elif pending_count == 0:
            convert_hint = "当前没有待转换的任务，请重新扫描"
        else:
            convert_hint = ""
            self.scan_stale = False
        return {
            "ok": True,
            "version": APP_VERSION,
            "running": running,
            "phase": phase,
            "config": config,
            "items": items,
            "tool_ok": self.tool_ok,
            "tool_version": self.tool_version,
            "disk_free_gb": None if free_gb is None else round(free_gb, 2),
            "scanned": scanned,
            "pending_count": pending_count,
            "can_convert": not running and scanned and pending_count > 0 and self.tool_ok,
            "convert_hint": convert_hint,
        }

    def update_config(self, payload):
        with self.lock:
            config = dict(self.config)
            if "scan_dirs" in payload:
                config["scan_dirs"] = normalize_dirs(payload.get("scan_dirs"))
            if "output_dir" in payload:
                config["output_dir"] = normalize_path(payload.get("output_dir"))
            if "output_mode" in payload:
                config["output_mode"] = normalize_output_mode(payload.get("output_mode"))
            if "output_layout" in payload:
                config["output_layout"] = "folder"
            if "delete_source" in payload:
                config["delete_source"] = to_bool(payload.get("delete_source"), False)
            if "skip_existing" in payload:
                config["skip_existing"] = to_bool(payload.get("skip_existing"), True)
            if "min_free_gb" in payload:
                config["min_free_gb"] = to_int(payload.get("min_free_gb"), 5, 0, 100000)
            self.config = config
        self._write_config()
        self._invalidate_scan_if_changed()
        self.logger.log(
            "配置已更新：扫描目录 %d 个，输出位置 %s，转换后删除原 ISO=%s，跳过已有产物=%s，最小剩余空间=%d GB"
            % (
                len(config["scan_dirs"]),
                ("指定目录 " + config["output_dir"]) if normalize_output_mode(config.get("output_mode")) == OUTPUT_MODE_CUSTOM
                else "与 ISO 同目录",
                "是" if config["delete_source"] else "否",
                "是" if config["skip_existing"] else "否",
                config["min_free_gb"],
            )
        )
        return {"ok": True, "config": config}

    def clear_items(self):
        """清空任务列表；运行中只保留正在转换的条目。"""
        with self.lock:
            if self.running:
                kept = [item for item in self.items if item.get("status") == "running"]
                removed = len(self.items) - len(kept)
                self.items = kept
            else:
                removed = len(self.items)
                self.items = []
            # 列表被清空后没有可用的扫描结果，转换闸门重新闭合
            self.scanned = False
            self.scan_sig = ""
            self.scan_stale = False
            self._save_state(force=True)
        self.logger.log("已清空任务列表，移除 %d 个条目" % removed)
        return {"ok": True, "removed": removed}

    def reset_failed(self):
        """把所有失败条目重置为待处理，便于补转。"""
        count = 0
        with self.lock:
            for item in self.items:
                if item.get("status") == "failed":
                    item["status"] = "pending"
                    item["message"] = "已重置为待处理"
                    count += 1
            if count:
                self._save_state(force=True)
        if count:
            self.logger.log("已重置 %d 个失败条目" % count)
        return {"ok": True, "reset": count}

    def request_stop(self):
        """请求停止当前任务，工作线程会在条目边界退出。"""
        with self.lock:
            running = self.running
        if running:
            self.stop_event.set()
            self.logger.log("收到停止请求，等待当前条目结束后退出")
        return {"ok": True, "running": running}

    # ---------------- 扫描 ----------------

    def start_scan(self):
        with self.lock:
            if self.running:
                return False, "已有任务正在运行，请先等待或停止"
            if not self.tool_ok:
                return False, "未找到 sacd_extract 可执行文件，无法预检 ISO"
            self.running = True
            self.phase = "scanning"
            self.stop_event.clear()
            self._save_state(force=True)
            self.worker = threading.Thread(target=self._scan_worker, name="scan", daemon=True)
            self.worker.start()
        return True, ""

    def _collect_isos(self):
        """按配置的扫描目录递归收集 ISO，自动跳过隐藏目录与回收站。"""
        found = []
        seen = set()
        for root_dir in self.config.get("scan_dirs", []):
            if not root_dir:
                continue
            if not os.path.isdir(root_dir):
                self.logger.log("扫描目录不存在，已跳过：%s" % root_dir)
                continue
            for current, dirs, files in os.walk(root_dir):
                dirs[:] = [
                    name for name in dirs
                    if not name.startswith(".") and not name.startswith("@") and name not in ("#recycle",)
                ]
                for name in files:
                    if not name.lower().endswith(".iso"):
                        continue
                    full = os.path.join(current, name)
                    if full in seen:
                        continue
                    seen.add(full)
                    found.append(full)
        found.sort()
        return found

    def _probe_iso(self, iso_path):
        """预检单个 ISO，返回 (状态, 轨道数, 说明)。"""
        try:
            proc = subprocess.run(
                [self.tool_path, "-P", "-i", iso_path],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=PROBE_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            return "failed", 0, "预检超时（%d 秒）" % PROBE_TIMEOUT
        except OSError as exc:
            return "failed", 0, "预检失败：%s" % exc

        text = decode_output(proc.stdout) + "\n" + decode_output(proc.stderr)
        tracks = parse_track_count(text)
        if tracks >= 1:
            return "pending", tracks, ""
        if is_non_sacd(text):
            return "unsupported", 0, "非 SACD 光盘（DVD 或视频镜像），不支持转换"
        if proc.returncode != 0:
            return "failed", 0, "预检失败：%s" % describe_failure(text, proc.returncode)
        return "unsupported", 0, "非 SACD 光盘（未解析到轨道），不支持转换"

    def _scan_worker(self):
        try:
            with self.lock:
                previous = {item["path"]: item for item in self.items}
            isos = self._collect_isos()
            self.logger.log("开始扫描，共发现 %d 个 ISO 文件" % len(isos))
            collected = []
            for index, iso_path in enumerate(isos, 1):
                if self.stop_event.is_set():
                    self.logger.log("扫描被用户停止，已处理 %d/%d" % (index - 1, len(isos)))
                    break
                try:
                    stat = os.stat(iso_path)
                except OSError as exc:
                    self.logger.log("读取文件信息失败，已跳过：%s（%s）" % (iso_path, exc))
                    continue
                size = stat.st_size
                mtime = stat.st_mtime
                old = previous.get(iso_path)
                if old and old.get("size") == size and abs(float(old.get("mtime") or 0) - mtime) < 0.001 \
                        and old.get("status") not in ("running", "failed"):
                    # 文件未变化，直接复用上次预检结果，避免重复调用工具；
                    # failed 不复用，让用户重扫即可自动重试失败项
                    collected.append(old)
                    with self.lock:
                        self.items = list(collected)
                    continue

                status, tracks, message = self._probe_iso(iso_path)
                item = {
                    "path": iso_path,
                    "name": os.path.basename(iso_path),
                    "size": size,
                    "mtime": mtime,
                    "status": status,
                    "tracks": tracks,
                    "produced": 0,
                    "produced_bytes": 0,
                    "message": message,
                    "updated_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime)),
                }
                collected.append(item)
                with self.lock:
                    self.items = list(collected)
                    self._save_state()
                self.logger.log(
                    "预检 [%d/%d] %s → %s%s"
                    % (
                        index,
                        len(isos),
                        item["name"],
                        STATUS_TEXT.get(status, status),
                        ("（%d 轨）" % tracks) if tracks else ("（%s）" % message if message else ""),
                    )
                )
        except Exception as exc:  # noqa: BLE001 - 线程内兜底，避免静默退出
            self.logger.log("扫描异常终止：%s" % exc)
        finally:
            with self.lock:
                counts = collections.Counter(item.get("status") for item in self.items)
                self.running = False
                self.phase = "idle"
                # 扫描结果为空时不算有效扫描，转换闸门保持闭合
                self.scanned = bool(self.items)
                self.scan_sig = config_signature(self.config) if self.scanned else ""
                self.scan_stale = False
                self._save_state(force=True)
            self.logger.log(
                "扫描结束：共 %d 个，待处理 %d，不支持 %d，失败 %d"
                % (
                    len(self.items),
                    counts.get("pending", 0),
                    counts.get("unsupported", 0),
                    counts.get("failed", 0),
                )
            )

    # ---------------- 转换 ----------------

    def start_convert(self):
        with self.lock:
            if self.running:
                return False, "已有任务正在运行，请先等待或停止"
            # 必须先完成扫描（且配置未变更）才允许转换，前端按钮禁用与此保持一致
            reason = self._scan_invalid_reason()
            if reason:
                return False, reason
            pending = [item for item in self.items if item.get("status") == "pending"]
            if not pending:
                return False, "没有待转换的任务，请先扫描 ISO"
            if normalize_output_mode(self.config.get("output_mode")) == OUTPUT_MODE_CUSTOM \
                    and not self.config.get("output_dir"):
                return False, "已选择「指定目录」模式，请先选择输出文件夹"
            if not self.tool_ok:
                return False, "未找到 sacd_extract 可执行文件，无法转换"
            self.running = True
            self.phase = "converting"
            self.stop_event.clear()
            self._save_state(force=True)
            self.worker = threading.Thread(target=self._convert_worker, name="convert", daemon=True)
            self.worker.start()
        return True, ""

    def _set_item(self, item, **fields):
        """更新单个条目的字段并落盘。"""
        with self.lock:
            item.update(fields)
            self._save_state()

    def _convert_one(self, item, index, total):
        """转换单个 ISO；返回 done / failed / skipped / nospace。"""
        iso_path = item["path"]
        name = item["name"]
        outdir, output_root = resolve_output_dir(iso_path, self.config)

        self._set_item(item, status="running", message="转换中…")
        try:
            os.makedirs(outdir, exist_ok=True)
        except OSError as exc:
            self._set_item(item, status="failed", message="无法创建输出目录：%s" % exc)
            self.logger.log("[%d/%d] %s 创建输出目录失败：%s" % (index, total, name, exc))
            return "failed"

        if self.config.get("skip_existing"):
            exist_count, exist_bytes, _small = inspect_outdir(outdir)
            if exist_count > 0:
                self._set_item(
                    item,
                    status="skipped",
                    produced=exist_count,
                    produced_bytes=exist_bytes,
                    message="输出目录已存在 %d 个 DSF，按设置跳过" % exist_count,
                )
                self.logger.log("[%d/%d] 跳过 %s（产物已存在 %d 个 DSF）" % (index, total, name, exist_count))
                return "skipped"

        free_gb = disk_free_gb(output_root)
        min_free = to_int(self.config.get("min_free_gb"), 0, 0, 100000)
        if free_gb is not None and free_gb < min_free:
            self._set_item(item, status="pending", message="剩余空间不足：%.1f GB < %d GB" % (free_gb, min_free))
            self.logger.log(
                "剩余空间不足（可用 %.1f GB，阈值 %d GB），转换队列已暂停" % (free_gb, min_free)
            )
            return "nospace"

        started = time.time()
        self.logger.log("[%d/%d] 开始转换 %s" % (index, total, name))
        tracks = to_int(item.get("tracks"), 0, 0)
        expected = tracks if tracks > 0 else 1
        attempt = 0
        proc = None
        dsf_count = 0
        dsf_bytes = 0
        small = 0
        failure_text = ""
        ok = False

        while True:
            attempt += 1
            attempt_started = time.time()
            try:
                proc = subprocess.run(
                    [self.tool_path, "-2", "-s", "-c", "-i", iso_path, "-y", outdir],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
            except OSError as exc:
                self._set_item(item, status="failed", message="无法启动内置转换工具：%s" % exc)
                self.logger.log("[%d/%d] %s 无法启动转换工具：%s" % (index, total, name, exc))
                return "failed"

            failure_text = decode_output(proc.stdout) + "\n" + decode_output(proc.stderr)
            for line in tail_lines(proc.stdout, proc.stderr, 5):
                self.logger.log("    %s" % line)

            moved, renamed = flatten_outdir(outdir)
            if moved:
                self.logger.log(
                    "    已把 %d 个 DSF 平铺到输出目录顶层（占位曲名归正 %d 个）" % (moved, renamed)
                )

            dsf_count, dsf_bytes, small = inspect_outdir(outdir, since=attempt_started - 2)
            ok = proc.returncode == 0 and dsf_count >= expected and small == 0
            if ok:
                break
            if is_non_sacd(failure_text):
                break
            if attempt >= CONVERT_MAX_ATTEMPTS:
                break
            self.logger.log(
                "[%d/%d] %s 第 %d 次转换未完成（%s），清理残留后自动重试"
                % (index, total, name, attempt, describe_failure(failure_text, proc.returncode))
            )
            cleanup_partial(outdir, since=attempt_started - 2)
            time.sleep(CONVERT_RETRY_DELAY)

        cost = time.time() - started
        if not ok:
            if is_non_sacd(failure_text):
                self._set_item(
                    item,
                    status="unsupported",
                    produced=0,
                    produced_bytes=0,
                    message="非 SACD 光盘（DVD 或视频镜像），不支持转换",
                )
                self.logger.log(
                    "[%d/%d] %s 跳过：非 SACD 光盘（DVD 或视频镜像）" % (index, total, name)
                )
                return "unsupported"
            message = "转换失败：%s" % describe_failure(failure_text, proc.returncode)
            message += "（已产出 %d/%s 轨）" % (dsf_count, tracks if tracks > 0 else "?")
            if small > 0:
                message += "，%d 个文件异常偏小" % small
            if attempt > 1:
                message += "，已自动重试 %d 次" % (attempt - 1)
            self._set_item(
                item,
                status="failed",
                produced=dsf_count,
                produced_bytes=dsf_bytes,
                message=message,
            )
            self.logger.log("[%d/%d] %s %s" % (index, total, name, message))
            return "failed"

        message = "转换完成，%d 轨，耗时 %s" % (dsf_count, format_duration(cost))
        if self.config.get("delete_source"):
            try:
                os.remove(iso_path)
                message += "，已删除原 ISO"
            except OSError as exc:
                message += "，删除原 ISO 失败：%s" % exc
                self.logger.log("[%d/%d] %s 删除原 ISO 失败：%s" % (index, total, name, exc))
        self._set_item(
            item,
            status="done",
            produced=dsf_count,
            produced_bytes=dsf_bytes,
            message=message,
        )
        self.logger.log(
            "[%d/%d] %s 转换完成，%d 轨，耗时 %s" % (index, total, name, dsf_count, format_duration(cost))
        )
        return "done"

    def _convert_worker(self):
        try:
            custom_root = ""
            if normalize_output_mode(self.config.get("output_mode")) == OUTPUT_MODE_CUSTOM:
                custom_root = normalize_path(self.config.get("output_dir")) or ""
                try:
                    os.makedirs(custom_root, exist_ok=True)
                except OSError as exc:
                    self.logger.log("创建输出目录失败：%s" % exc)
                    with self.lock:
                        for item in self.items:
                            if item.get("status") == "pending":
                                item["message"] = "输出目录不可用：%s" % exc
                    return

            with self.lock:
                targets = [item for item in self.items if item.get("status") == "pending"]
            total = len(targets)
            self.logger.log(
                "开始批量转换，待处理 %d 项，输出位置 %s"
                % (total, ("指定目录 " + custom_root) if custom_root else "各 ISO 所在文件夹（与其同目录）")
            )

            stats = collections.Counter()
            for index, item in enumerate(targets, 1):
                if self.stop_event.is_set():
                    self.logger.log("转换被用户停止，剩余 %d 项保持待处理" % (total - index + 1))
                    break
                result = self._convert_one(item, index, total)
                stats[result] += 1
                if result == "nospace":
                    break
                if index < total and not self.stop_event.is_set():
                    time.sleep(CONVERT_GAP_SECONDS)
            self.logger.log(
                "批量转换结束：成功 %d，跳过 %d，失败 %d，不支持 %d"
                % (
                    stats.get("done", 0),
                    stats.get("skipped", 0),
                    stats.get("failed", 0),
                    stats.get("unsupported", 0),
                )
            )
        except Exception as exc:  # noqa: BLE001 - 线程内兜底
            self.logger.log("转换异常终止：%s" % exc)
        finally:
            with self.lock:
                self.running = False
                self.phase = "idle"
                self._save_state(force=True)

    # ---------------- 退出 ----------------

    def shutdown(self):
        """退出前尽力通知工作线程收尾。"""
        self.stop_event.set()
        worker = self.worker
        if worker and worker.is_alive():
            worker.join(timeout=WAIT_STOP_SECONDS)


# --------------------------------------------------------------------------
# HTTP 层
# --------------------------------------------------------------------------

class RequestHandler(BaseHTTPRequestHandler):
    """基于 unix socket 的 HTTP 请求处理器。"""

    server_version = "%s/%s" % (APP_NAME, APP_VERSION)
    protocol_version = "HTTP/1.1"
    timeout = 60

    # 屏蔽默认的 stderr 访问日志
    def log_message(self, fmt, *args):
        return

    # ---------------- 路由 ----------------

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def _dispatch(self, method):
        try:
            parsed = urlparse(self.path)
            path = strip_prefix(parsed.path)
            query = parse_qs(parsed.query)
            service = self.server.service

            if method == "GET" and path in ("/", "/index.html"):
                self._serve_static("index.html")
                return

            if method == "GET" and path == "/api/status":
                self._send_json(service.build_status())
                return

            if method == "GET" and path == "/api/log":
                raw_offset = (query.get("offset") or ["0"])[0]
                offset = to_int(raw_offset, 0, 0)
                next_offset, lines = service.logger.since(offset)
                self._send_json({"ok": True, "offset": next_offset, "lines": lines})
                return

            if method == "GET" and path == "/api/fs/list":
                target = (query.get("path") or [""])[0]
                try:
                    payload = list_directories(target)
                except FileNotFoundError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 404)
                    return
                except PermissionError:
                    self._send_json({"ok": False, "error": "没有权限读取该目录"}, 403)
                    return
                payload["quick"] = quick_dirs(service.config)
                self._send_json(payload)
                return

            if method == "GET" and path == "/api/fs/entries":
                target = (query.get("path") or [""])[0]
                focus = (query.get("focus") or [""])[0]
                try:
                    payload = list_directory_entries(target, focus)
                except FileNotFoundError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 404)
                    return
                except PermissionError:
                    self._send_json({"ok": False, "error": "没有权限读取该目录"}, 403)
                    return
                except OSError as exc:
                    self._send_json({"ok": False, "error": "读取目录失败：%s" % exc}, 500)
                    return
                self._send_json(payload)
                return

            if method == "POST" and path == "/api/config":
                payload = self._read_json()
                if payload is None:
                    return
                self._send_json(service.update_config(payload))
                return

            if method == "POST" and path == "/api/scan":
                ok, error = service.start_scan()
                self._send_json({"ok": ok, "error": error} if not ok else {"ok": True}, 200 if ok else 409)
                return

            if method == "POST" and path == "/api/convert":
                ok, error = service.start_convert()
                self._send_json({"ok": ok, "error": error} if not ok else {"ok": True}, 200 if ok else 409)
                return

            if method == "POST" and path == "/api/stop":
                self._send_json(service.request_stop())
                return

            if method == "POST" and path == "/api/clear":
                self._send_json(service.clear_items())
                return

            if method == "POST" and path == "/api/reset-failed":
                self._send_json(service.reset_failed())
                return

            if method == "GET":
                relative = path.lstrip("/")
                if relative and not relative.startswith("api/"):
                    self._serve_static(relative)
                    return

            self._send_json({"ok": False, "error": "接口不存在：%s" % path}, 404)
        except Exception as exc:  # noqa: BLE001 - 任何异常都转成 JSON 500
            try:
                self._send_json({"ok": False, "error": "服务内部错误：%s" % exc}, 500)
            except Exception:  # noqa: BLE001
                pass

    # ---------------- 响应辅助 ----------------

    def _read_json(self):
        """读取并校验 JSON 请求体；非法时已回写 400 并返回 None。"""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        raw = self.rfile.read(length) if length > 0 else b""
        if not raw:
            return {}
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send_json({"ok": False, "error": "请求体不是合法 JSON"}, 400)
            return None
        if not isinstance(payload, dict):
            self._send_json({"ok": False, "error": "请求体必须是 JSON 对象"}, 400)
            return None
        return payload

    def _send_json(self, payload, code=200):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _serve_static(self, relative_path):
        """安全地提供 ui 目录下的静态文件，禁止路径穿越。"""
        root = os.path.normpath(self.server.ui_dir)
        cleaned = relative_path.replace("\\", "/").lstrip("/")
        target = os.path.normpath(os.path.join(root, cleaned))
        if target != root and not target.startswith(root + os.sep):
            self._send_json({"ok": False, "error": "非法路径"}, 403)
            return
        if os.path.isdir(target):
            target = os.path.join(target, "index.html")
        if not os.path.isfile(target):
            self._send_json({"ok": False, "error": "文件不存在"}, 404)
            return
        suffix = os.path.splitext(target)[1].lower()
        content_type = CONTENT_TYPES.get(suffix, "application/octet-stream")
        try:
            with open(target, "rb") as fp:
                data = fp.read()
        except OSError as exc:
            self._send_json({"ok": False, "error": "读取文件失败：%s" % exc}, 500)
            return
        try:
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass


def strip_prefix(path):
    """去掉网关前缀 /app/sacd2dsf，得到应用内部路由。"""
    if not path:
        return "/"
    if path == APP_PREFIX:
        return "/"
    if path.startswith(APP_PREFIX + "/"):
        return path[len(APP_PREFIX):]
    return path


# Python 3.12 起 socketserver 提供 ThreadingUnixStreamServer；
# 3.11 及更早版本需要自己用 ThreadingMixIn + UnixStreamServer 组合，
# 少数平台（如 Windows）没有 AF_UNIX，这里只保证模块仍可导入以便单测辅助函数。
if hasattr(socketserver, "ThreadingUnixStreamServer"):
    class _UnixStreamServerBase(socketserver.ThreadingUnixStreamServer):
        """Python 3.12+ 内置的多线程 unix socket 服务端。"""
        pass
elif hasattr(socketserver, "UnixStreamServer"):
    class _UnixStreamServerBase(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        """Python 3.11 及更早：手动组合出多线程 unix socket 服务端。"""
        pass
else:
    class _UnixStreamServerBase(socketserver.ThreadingMixIn):
        """无 AF_UNIX 平台的占位基类，仅用于导入。"""
        pass


class UnixHTTPServer(_UnixStreamServerBase):
    """把 unix socket 接入 HTTP 处理器的多线程服务端。"""

    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, socket_path, ui_dir, service):
        self.ui_dir = ui_dir
        self.service = service
        super().__init__(socket_path, RequestHandler)

    def get_request(self):
        """unix socket 没有对端地址，这里补一个占位值供 BaseHTTPRequestHandler 使用。"""
        conn, address = super().get_request()
        if not address or not isinstance(address, tuple):
            address = ("localhost", 0)
        return conn, address


def install_signal_handlers(server, service):
    """响应 TERM/INT，触发优雅退出并清理 socket。"""

    def _handler(signum, frame):  # noqa: ARG001
        service.request_stop()
        threading.Thread(target=server.shutdown, daemon=True).start()

    for signum in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(signum, _handler)
        except (ValueError, OSError):
            pass


def parse_args(argv):
    parser = argparse.ArgumentParser(description="sacd2dsf 后端服务")
    parser.add_argument("-data", "--data", dest="data", required=True,
                        help="数据目录（存放 config.json / state.json / 日志）")
    parser.add_argument("-socket", "--socket", dest="socket", default="",
                        help="unix socket 路径，默认使用数据目录下的 app.sock")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    data_dir = os.path.abspath(os.path.expanduser(args.data))
    os.makedirs(data_dir, exist_ok=True)

    if args.socket:
        socket_path = os.path.abspath(os.path.expanduser(args.socket))
    else:
        socket_path = os.path.join(data_dir, "app.sock")
    socket_dir = os.path.dirname(socket_path)
    if socket_dir:
        os.makedirs(socket_dir, exist_ok=True)

    service = AppService(data_dir)
    if not os.path.isdir(UI_DIR):
        service.logger.log("界面目录不存在：%s" % UI_DIR)

    # 启动前清理残留 socket，避免 bind 失败
    if os.path.exists(socket_path):
        try:
            os.remove(socket_path)
        except OSError as exc:
            print("清理旧 socket 失败：%s" % exc, file=sys.stderr)

    server = UnixHTTPServer(socket_path, UI_DIR, service)
    try:
        os.chmod(socket_path, 0o666)
    except OSError:
        pass
    install_signal_handlers(server, service)

    print("sacd2dsf %s 已启动：socket=%s 数据目录=%s" % (APP_VERSION, socket_path, data_dir))
    sys.stdout.flush()
    service.logger.log("服务启动：socket=%s，数据目录=%s，界面目录=%s" % (socket_path, data_dir, UI_DIR))
    # 启动阶段不执行任何扫描：扫描只能由界面上的「扫描 ISO」按钮触发（POST /api/scan）
    service.logger.log("启动阶段不自动扫描，等待用户点击「扫描 ISO」后再开始扫描")

    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("收到中断信号，正在退出")
    finally:
        service.shutdown()
        try:
            server.server_close()
        except OSError:
            pass
        # 退出时清理 socket
        try:
            if os.path.exists(socket_path):
                os.remove(socket_path)
        except OSError:
            pass
        service.logger.log("服务已退出")
    return 0


if __name__ == "__main__":
    sys.exit(main())
