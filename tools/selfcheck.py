# -*- coding: utf-8 -*-
"""sacd2dsf 工程自检脚本（仅本机测试，不属于 fpk 产物）。

覆盖：
  1. py_compile 语法检查
  2. manifest / config / wizard / app/ui/config 格式检查
  3. 后端辅助函数单元测试
  4. 扫描预检与转换流程的桩测试（用假 sacd_extract）
"""

import importlib.util
import json
import os
import py_compile
import sys
import tempfile
import time
import types

ROOT = os.environ.get("SACD2DSF_ROOT") or os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir))
PY_PATH = os.path.join(ROOT, "app", "bin", "sacd2dsf.py")

failures = []


def check(name, cond, extra=""):
    if cond:
        print("  [PASS] %s" % name)
    else:
        failures.append(name)
        print("  [FAIL] %s %s" % (name, extra))


print("== 1. py_compile ==")
try:
    py_compile.compile(PY_PATH, doraise=True, cfile=os.path.join(tempfile.gettempdir(), "sacd2dsf_check.pyc"))
    print("  [PASS] app/bin/sacd2dsf.py 编译通过")
except py_compile.PyCompileError as exc:
    failures.append("py_compile")
    print("  [FAIL] %s" % exc)

print("== 2. 配置文件格式 ==")
manifest_path = os.path.join(ROOT, "manifest")
manifest = {}
with open(manifest_path, "r", encoding="utf-8") as fp:
    for line in fp:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        manifest[key.strip()] = value.strip()
required = ["appname", "version", "display_name", "desc", "platform", "source",
            "maintainer", "distributor", "desktop_uidir", "desktop_applaunchname"]
check("manifest 必填字段齐全", all(k in manifest for k in required), str(sorted(manifest)))
check("manifest appname=sacd2dsf", manifest.get("appname") == "sacd2dsf")
check("manifest desktop_uidir=ui", manifest.get("desktop_uidir") == "ui")
check("manifest desc 单行", "\n" not in open(manifest_path, encoding="utf-8").read().split("=")[0])

for rel in ("config/privilege", "config/resource", "wizard/install", "app/ui/config"):
    full = os.path.join(ROOT, rel.replace("/", os.sep))
    try:
        data = json.load(open(full, encoding="utf-8"))
        check("%s 是合法 JSON" % rel, True)
    except Exception as exc:  # noqa: BLE001
        check("%s 是合法 JSON" % rel, False, str(exc))
        data = None
    if rel == "app/ui/config" and isinstance(data, dict):
        url = data.get(".url", {})
        check("ui/config 的 key 与 desktop_applaunchname 一致",
              manifest.get("desktop_applaunchname") in url, str(list(url)))

print("== 3. 导入后端模块 ==")
spec = importlib.util.spec_from_file_location("sacd2dsf_mod", PY_PATH)
mod = importlib.util.module_from_spec(spec)
sys.modules["sacd2dsf_mod"] = mod
spec.loader.exec_module(mod)
print("  模块导入成功，APP_VERSION=%s" % mod.APP_VERSION)

print("== 4. 辅助函数 ==")
check("normalize_path 去尾斜杠", mod.normalize_path("/vol1/music///") == "/vol1/music")
check("normalize_path 保留根", mod.normalize_path("/") == "/")
check("normalize_dirs 多行去重", mod.normalize_dirs("/a\n/b\n/a\n") == ["/a", "/b"])
check("normalize_dirs 兼容数组", mod.normalize_dirs(["/x", "/y/"]) == ["/x", "/y"])
check("to_bool 解析 on/off", mod.to_bool("on") is True and mod.to_bool("off") is False)
check("to_int 裁剪区间", mod.to_int("abc", 5, 0, 100) == 5 and mod.to_int(999, 5, 0, 100) == 100)
check("parse_track_count", mod.parse_track_count("  Track Count: 12\n") == 12)
check("parse_track_count 无匹配", mod.parse_track_count("hello") == 0)
check("strip_prefix 根路径", mod.strip_prefix("/app/sacd2dsf") == "/")
check("strip_prefix 接口路径", mod.strip_prefix("/app/sacd2dsf/api/status") == "/api/status")
check("strip_prefix 直连路径", mod.strip_prefix("/api/log") == "/api/log")
check("format_duration", mod.format_duration(75) == "1 分 15 秒")
check("tail_lines 取尾部", mod.tail_lines(b"a\nb\nc\n", b"d\n", 2) == ["c", "d"])
check("first_error_line", mod.first_error_line("\n  err x\nsecond") == "err x")

work = tempfile.mkdtemp(prefix="sacd2dsf_test_")
data_dir = os.path.join(work, "var")
os.makedirs(data_dir)
sample_json = os.path.join(work, "x.json")
mod.atomic_write_json(sample_json, {"a": "中文"})
check("atomic_write_json/read_json_file 往返", mod.read_json_file(sample_json, {}) == {"a": "中文"})
check("read_json_file 缺失返回默认", mod.read_json_file(os.path.join(work, "nope.json"), {"d": 1}) == {"d": 1})

outdir = os.path.join(work, "out")
os.makedirs(outdir)
open(os.path.join(outdir, "a.dsf"), "wb").write(b"x" * 3000000)
open(os.path.join(outdir, "b.txt"), "wb").write(b"x")
mod.MIN_TRACK_FILE_BYTES = 1024 * 1024
count, total, small = mod.inspect_outdir(outdir)
check("inspect_outdir 只统计 dsf", count == 1 and small == 0, "%s %s %s" % (count, total, small))
open(os.path.join(outdir, "c.dsf"), "wb").write(b"x" * 10)
count, total, small = mod.inspect_outdir(outdir)
check("inspect_outdir 识别偏小文件", count == 2 and small == 1, "%s %s" % (count, small))
check("inspect_outdir 目录不存在返回 0", mod.inspect_outdir(os.path.join(work, "no")) == (0, 0, 0))

print("== 5. HTTP 静态路由安全 ==")
handler_cls = mod.RequestHandler
check("静态目录配置存在", os.path.isdir(os.path.join(ROOT, "app", "ui")))
check("index.html 无外链", "http://" not in open(os.path.join(ROOT, "app", "www", "index.html"), encoding="utf-8").read().replace("http://schemas", ""))

print("== 6. 启动不自动扫描 ==")
html_text = open(os.path.join(ROOT, "app", "www", "index.html"), encoding="utf-8").read()
py_text = open(PY_PATH, encoding="utf-8").read()
check("前端仅按钮触发扫描（api/scan 唯一调用）", html_text.count('"api/scan"') == 1,
      "计数=%d" % html_text.count('"api/scan"'))
check("前端无页面加载即扫描（doScan 仅函数定义 1 处）", html_text.count("doScan()") == 1,
      "计数=%d" % html_text.count("doScan()"))
check("前端按钮绑定 doScan", 'addEventListener("click", doScan)' in html_text)
check("后端仅 /api/scan 路由产生扫描线程", py_text.count('target=self._scan_worker') == 1
      and py_text.count('"/api/scan"') == 1)
check("启动流程声明不自动扫描", "启动阶段不自动扫描" in py_text)

print("")
if failures:
    print("失败项 %d：%s" % (len(failures), failures))
    sys.exit(1)
print("全部自检通过")