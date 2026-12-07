#!/usr/bin/env python3
"""lsv Web 控制台的端到端测试：真起一个服务器，用 urllib 打它。"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class DashboardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="lsv-dash-"))
        (cls.tmp / "www").mkdir()
        (cls.tmp / "www" / "index.html").write_text("hello\n")
        cls.port = free_port()
        cls.svc_port = free_port()

        env = dict(os.environ)
        env["LSV_ROOT"] = str(cls.tmp)
        env["LSV_UNIT_DIR"] = str(cls.tmp / "units")
        env["NO_COLOR"] = "1"
        env["LSV_BROWSER"] = "echo"   # 假浏览器：地址会落到服务日志里
        cls.env = env

        # 用 CLI 登记一个服务，顺便验证两条路径共用同一个注册表
        subprocess.run(
            [sys.executable, "-I", str(REPO / "lib" / "lsv.py"), "add", "demo",
             "--dir", str(cls.tmp / "www"),
             "--cmd", f"python3 -I -u -m http.server {cls.svc_port} --bind 127.0.0.1",
             "--port", str(cls.svc_port), "--desc", "测试服务",
             "--url", "http://127.0.0.1:{port}"],
            env=env, check=True, capture_output=True,
        )
        # 一个已归档的服务：默认不露面，但仍可查看 / 启动
        subprocess.run(
            [sys.executable, "-I", str(REPO / "lib" / "lsv.py"), "add", "old",
             "--dir", str(cls.tmp / "www"),
             "--cmd", "python3 -I -u -m http.server {port} --bind 127.0.0.1",
             "--port", "auto", "--desc", "旧原型"],
            env=env, check=True, capture_output=True,
        )
        subprocess.run(
            [sys.executable, "-I", str(REPO / "lib" / "lsv.py"), "archive", "old"],
            env=env, check=True, capture_output=True,
        )
        # 一个桌面应用：没有端口，靠 open 命令「打开」（点按钮时先启动再置前）
        subprocess.run(
            [sys.executable, "-I", str(REPO / "lib" / "lsv.py"), "add", "desk",
             "--dir", str(cls.tmp / "www"), "--cmd", "sleep 300",
             "--open", f"echo launched >> {cls.tmp / 'desk.txt'}",
             "--desc", "假桌面应用"],
            env=env, check=True, capture_output=True,
        )
        # 纯后台服务：没有端口也没有 open，属于「没有能打开的界面」
        subprocess.run(
            [sys.executable, "-I", str(REPO / "lib" / "lsv.py"), "add", "worker",
             "--dir", str(cls.tmp / "www"), "--cmd", "sleep 300",
             "--desc", "后台任务"],
            env=env, check=True, capture_output=True,
        )
        # 父子组用：outer 下面挂 outer-sub
        for name, desc in (("inner", "父组成员"), ("inner-sub", "子组成员")):
            subprocess.run(
                [sys.executable, "-I", str(REPO / "lib" / "lsv.py"), "add", name,
                 "--dir", str(cls.tmp / "www"), "--cmd", "sleep 300",
                 "--desc", desc],
                env=env, check=True, capture_output=True,
            )

        # 一个服务组：worker 先起、demo 后起，入口是 demo
        (cls.tmp / "groups").mkdir(exist_ok=True)
        (cls.tmp / "groups" / "pair.toml").write_text(
            'name = "pair"\ndescription = "测试组"\n'
            'members = ["worker", "demo"]\nentry = "demo"\n'
        )
        (cls.tmp / "groups" / "outer.toml").write_text(
            'name = "outer"\ndescription = "外层组"\nmembers = ["inner"]\n'
        )
        (cls.tmp / "groups" / "outer-sub.toml").write_text(
            'name = "outer-sub"\ndescription = "子组"\nparent = "outer"\n'
            'members = ["inner-sub"]\n'
        )

        (cls.tmp / "sites.toml").write_text(
            '[[site]]\nname = "内网 Wiki"\nurl = "https://wiki.example.com"\n'
            '[[site]]\nname = "坏链接"\nurl = "javascript:alert(1)"\n'
            '[[site]]\nurl = "https://noname.example.com"\n'
        )

        cls.proc = subprocess.Popen(
            [sys.executable, "-I", str(REPO / "lib" / "dashboard.py"),
             "--port", str(cls.port), "--quiet"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        cls.base = f"http://127.0.0.1:{cls.port}"
        for _ in range(100):
            try:
                urllib.request.urlopen(cls.base + "/api/services", timeout=0.5).read()
                break
            except Exception:
                time.sleep(0.05)
        else:
            cls.tearDownClass()
            raise RuntimeError("dashboard 没起来：" + cls.proc.stderr.read().decode())

        html = urllib.request.urlopen(cls.base + "/").read().decode()
        import re
        cls.token = re.search(r'name="lsv-token" content="([^"]+)"', html).group(1)

    @classmethod
    def tearDownClass(cls):
        subprocess.run(
            [sys.executable, "-I", str(REPO / "lib" / "lsv.py"), "stop", "demo"],
            env=cls.env, capture_output=True,
        )
        subprocess.run(
            [sys.executable, "-I", str(REPO / "lib" / "lsv.py"), "stop", "desk"],
            env=cls.env, capture_output=True,
        )
        subprocess.run(
            [sys.executable, "-I", str(REPO / "lib" / "lsv.py"), "stop", "worker"],
            env=cls.env, capture_output=True,
        )
        subprocess.run(
            [sys.executable, "-I", str(REPO / "lib" / "lsv.py"), "stop",
             "inner", "inner-sub"],
            env=cls.env, capture_output=True,
        )
        cls.proc.terminate()
        try:
            cls.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            cls.proc.kill()
        subprocess.run(["rm", "-rf", str(cls.tmp)])

    # ------------------------------------------------------------ 工具
    def get(self, path, headers=None):
        req = urllib.request.Request(self.base + path, headers=headers or {})
        return urllib.request.urlopen(req)

    def post(self, path, token=None, headers=None):
        h = {"Content-Length": "0"}
        if token is not None:
            h["X-LSV-Token"] = token
        h.update(headers or {})
        req = urllib.request.Request(self.base + path, data=b"", method="POST", headers=h)
        return urllib.request.urlopen(req)

    def state_of(self, name="demo") -> str:
        data = json.loads(self.get("/api/services").read())
        return next(s["state"] for s in data["services"] if s["name"] == name)

    # ------------------------------------------------------------ 页面
    def test_index_serves_html_with_token(self):
        r = self.get("/")
        body = r.read().decode()
        self.assertEqual(r.headers["Content-Type"], "text/html; charset=utf-8")
        self.assertIn("本地服务", body)
        self.assertIn("已归档", body)
        self.assertIn("data-gact", body)
        self.assertIn("data-gtoggle", body)
        self.assertIn(self.token, body)
        self.assertNotIn("__TOKEN__", body)

    def test_index_has_no_referrer_and_nosniff(self):
        r = self.get("/")
        self.assertEqual(r.headers["Referrer-Policy"], "no-referrer")
        self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")

    def test_no_cors_headers(self):
        r = self.get("/api/services")
        self.assertIsNone(r.headers.get("Access-Control-Allow-Origin"))

    # ------------------------------------------------------------ 列表
    def test_services_json_shape(self):
        data = json.loads(self.get("/api/services").read())
        self.assertEqual(data["errors"], [])
        demo = next(s for s in data["services"] if s["name"] == "demo")
        self.assertEqual(demo["port"], self.svc_port)
        self.assertEqual(demo["description"], "测试服务")
        # url 里的 {port} 必须在页面数据里替换掉，否则点端口只会得到
        # about:blank#blocked
        self.assertEqual(demo["url"], f"http://127.0.0.1:{self.svc_port}")
        self.assertIn(demo["state"], {"running", "stopped"})
        self.assertEqual(demo["kind"], "proc")
        self.assertFalse(demo["archived"])
        old = next(s for s in data["services"] if s["name"] == "old")
        self.assertTrue(old["archived"])

    def test_archive_roundtrip(self):
        """归档只是标记：payload 带 archived，取消归档后恢复。"""
        r = self.post("/api/old/unarchive", token=self.token)
        self.assertTrue(json.loads(r.read())["ok"])
        old = next(s for s in json.loads(self.get("/api/services").read())["services"]
                   if s["name"] == "old")
        self.assertFalse(old["archived"])

        r = self.post("/api/old/archive", token=self.token)
        self.assertTrue(json.loads(r.read())["ok"])
        old = next(s for s in json.loads(self.get("/api/services").read())["services"]
                   if s["name"] == "old")
        self.assertTrue(old["archived"])

    def test_archived_service_can_still_start(self):
        """归档服务仍可显式启动。"""
        self.post("/api/old/start", token=self.token)
        deadline = time.time() + 12
        while time.time() < deadline:
            old = next(s for s in json.loads(self.get("/api/services").read())["services"]
                       if s["name"] == "old")
            if old["state"] == "running":
                break
            time.sleep(0.2)
        self.assertEqual(old["state"], "running")
        self.post("/api/old/stop", token=self.token)

    # ------------------------------------------------------------ 常用网站
    def test_sites_lists_valid_links(self):
        data = json.loads(self.get("/api/sites").read())
        self.assertEqual(data["sites"], [{"name": "内网 Wiki", "url": "https://wiki.example.com"}])

    def test_sites_rejects_non_http_and_incomplete(self):
        data = json.loads(self.get("/api/sites").read())
        self.assertEqual(len(data["errors"]), 2)
        self.assertTrue(any("javascript" in e for e in data["errors"]))
        self.assertTrue(any("缺 name" in e for e in data["errors"]))

    def test_unknown_path_404(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.get("/nope")
        self.assertEqual(ctx.exception.code, 404)
        self.assertIn("error", json.loads(ctx.exception.read()))

    # ------------------------------------------------------------ 校验
    def test_post_without_token_rejected(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.post("/api/demo/start")
        self.assertEqual(ctx.exception.code, 403)

    def test_post_with_wrong_token_rejected(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.post("/api/demo/start", token="nope")
        self.assertEqual(ctx.exception.code, 403)

    def test_dns_rebinding_host_rejected(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.get("/api/services", headers={"Host": "evil.example.com"})
        self.assertEqual(ctx.exception.code, 403)

    def test_logs_require_token(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.get("/api/demo/logs")
        self.assertEqual(ctx.exception.code, 403)

    def test_bad_n_param(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.get("/api/demo/logs?n=abc", headers={"X-LSV-Token": self.token})
        self.assertEqual(ctx.exception.code, 400)

    # ------------------------------------------------------------ 动作
    def test_start_stop_cycle(self):
        self.assertIn(self.state_of(), {"stopped", "running"})

        r = self.post("/api/demo/start", token=self.token)
        body = json.loads(r.read())
        self.assertTrue(body["ok"])
        self.assertIn("started", body["message"])
        self.assertTrue(self._wait_state("running"))

        # 重复启动应当被拒绝，且错误信息可读
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.post("/api/demo/start", token=self.token)
        self.assertEqual(ctx.exception.code, 400)
        self.assertIn("已在运行", json.loads(ctx.exception.read())["error"])

        r = self.post("/api/demo/stop", token=self.token)
        self.assertIn("stopped", json.loads(r.read())["message"])
        self.assertTrue(self._wait_state("stopped"))

    def test_logs_after_start(self):
        self.post("/api/demo/start", token=self.token)
        self.assertTrue(self._wait_state("running"))
        r = self.get("/api/demo/logs?n=50", headers={"X-LSV-Token": self.token})
        text = r.read().decode()
        self.assertIn("start:", text)
        self.post("/api/demo/stop", token=self.token)

    def test_logs_missing_service_404(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.get("/api/nosuch/logs", headers={"X-LSV-Token": self.token})
        self.assertEqual(ctx.exception.code, 404)

    def test_unknown_action_404(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.post("/api/demo/explode", token=self.token)
        self.assertEqual(ctx.exception.code, 404)

    def test_unknown_service_400(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.post("/api/nosuch/start", token=self.token)
        self.assertEqual(ctx.exception.code, 400)
        self.assertIn("没有登记", json.loads(ctx.exception.read())["error"])

    def test_restart(self):
        self.post("/api/demo/start", token=self.token)
        self.assertTrue(self._wait_state("running"))
        r = self.post("/api/demo/restart", token=self.token)
        self.assertTrue(json.loads(r.read())["ok"])
        self.assertTrue(self._wait_state("running"))
        self.post("/api/demo/stop", token=self.token)
        self.assertTrue(self._wait_state("stopped"))

    # ------------------------------------------------------------ 桌面应用
    def test_desktop_service_payload(self):
        """桌面应用：没有端口、payload 带 open，前端据此显示「打开」。"""
        data = json.loads(self.get("/api/services").read())
        desk = next(s for s in data["services"] if s["name"] == "desk")
        self.assertTrue(desk["open"])
        self.assertIsNone(desk["port"])
        self.assertIsNone(desk["url"])
        demo = next(s for s in data["services"] if s["name"] == "demo")
        self.assertFalse(demo["open"])

    def test_open_action_starts_and_launches(self):
        """点「打开」：没在跑就先启动，再执行 open 命令。"""
        marker = Path(self.env["LSV_ROOT"]) / "desk.txt"
        marker.unlink(missing_ok=True)

        r = self.post("/api/desk/open", token=self.token)
        body = json.loads(r.read())
        self.assertTrue(body["ok"])
        self.assertIn("opened", body["message"])
        self.assertIn("started", body["message"])
        self.assertTrue(self._wait_state("running", name="desk"))

        deadline = time.time() + 10
        while time.time() < deadline and not (
            marker.exists() and "launched" in marker.read_text()
        ):
            time.sleep(0.1)
        self.assertIn("launched", marker.read_text())

        # 已在运行时再点「打开」：只置前，不该报「已在运行」
        r = self.post("/api/desk/open", token=self.token)
        self.assertNotIn("已在运行", json.loads(r.read())["message"])

        self.post("/api/desk/stop", token=self.token)
        self.assertTrue(self._wait_state("stopped", name="desk"))

    def test_open_without_interface_400(self):
        """既没有 url 也没有 open 的服务（纯后台）没有可打开的界面。"""
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.post("/api/worker/open", token=self.token)
        self.assertEqual(ctx.exception.code, 400)
        self.assertIn("没有能打开的界面", json.loads(ctx.exception.read())["error"])

    def test_open_action_on_web_service(self):
        """Web 服务走同一个「打开」：先启动，再交给浏览器（LSV_BROWSER 记录地址）。"""
        self.post("/api/demo/stop", token=self.token)
        self.assertTrue(self._wait_state("stopped"))

        r = self.post("/api/demo/open", token=self.token)
        msg = json.loads(r.read())["message"]
        self.assertIn("started", msg)
        self.assertIn("opened", msg)
        self.assertTrue(self._wait_state("running"))

        deadline = time.time() + 10
        log = ""
        while time.time() < deadline:
            log = self.get("/api/demo/logs?n=50",
                           headers={"X-LSV-Token": self.token}).read().decode()
            if f"http://127.0.0.1:{self.svc_port}" in log:
                break
            time.sleep(0.1)
        self.assertIn(f"http://127.0.0.1:{self.svc_port}", log)
        self.assertIn("open:", log)

        self.post("/api/demo/stop", token=self.token)

    # ------------------------------------------------------------ 扫描 / 登记
    def test_discover_requires_token(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.get("/api/discover")
        self.assertEqual(ctx.exception.code, 403)

    def test_discover_live_returns_candidates(self):
        data = json.loads(
            self.get("/api/discover", headers={"X-LSV-Token": self.token}).read()
        )
        self.assertIn("candidates", data)
        self.assertIn("where", data)
        self.assertIsInstance(data["candidates"], list)

    def test_discover_dir_finds_project(self):
        proj = self.tmp / "scanme"
        proj.mkdir(exist_ok=True)
        (proj / "package.json").write_text(json.dumps({
            "name": "scan-target", "scripts": {"dev": "vite"},
            "dependencies": {"vite": "^5"},
        }))
        data = json.loads(self.get(
            "/api/discover?dir=" + urllib.parse.quote(str(proj)),
            headers={"X-LSV-Token": self.token},
        ).read())
        names = [c["name"] for c in data["candidates"]]
        self.assertIn("scan-target", names)
        cand = next(c for c in data["candidates"] if c["name"] == "scan-target")
        self.assertEqual(cand["port"], 5173)

    def test_discover_missing_dir_404(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.get("/api/discover?dir=/nope/nope",
                     headers={"X-LSV-Token": self.token})
        self.assertEqual(ctx.exception.code, 404)

    def test_adopt_requires_token(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.post_json("/api/adopt", {"names": ["x"]})
        self.assertEqual(ctx.exception.code, 403)

    def test_adopt_unknown_name_400(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.post_json("/api/adopt", {"names": ["ghost"]}, token=self.token)
        self.assertEqual(ctx.exception.code, 400)

    def test_adopt_registers_selected_candidate(self):
        proj = self.tmp / "adoptme"
        proj.mkdir(exist_ok=True)
        (proj / "package.json").write_text(json.dumps({
            "name": "adopt-target", "scripts": {"dev": "vite"},
            "dependencies": {"vite": "^5"},
        }))
        self.get("/api/discover?dir=" + urllib.parse.quote(str(proj)),
                 headers={"X-LSV-Token": self.token}).read()

        r = self.post_json("/api/adopt", {"names": ["adopt-target"]},
                           token=self.token)
        body = json.loads(r.read())
        self.assertTrue(body["ok"])
        self.assertIn("登记", body["message"])

        toml = Path(self.env["LSV_ROOT"]) / "services" / "adopt-target.toml"
        self.assertTrue(toml.exists())
        self.assertIn("port = 5173", toml.read_text())

        names = [s["name"] for s in
                 json.loads(self.get("/api/services").read())["services"]]
        self.assertIn("adopt-target", names)

    def test_discover_marks_already_registered(self):
        """已登记的项目应带 registered_as，前端据此置灰。"""
        proj = self.tmp / "regscan"
        proj.mkdir(exist_ok=True)
        (proj / "package.json").write_text(json.dumps({
            "name": "regscan-app", "scripts": {"start": "node x.js"},
        }))
        q = "?dir=" + urllib.parse.quote(str(proj))

        first = json.loads(self.get("/api/discover" + q,
                                    headers={"X-LSV-Token": self.token}).read())
        cand = next(c for c in first["candidates"] if c["name"] == "regscan-app")
        self.assertIsNone(cand["registered_as"])

        self.post_json("/api/adopt", {"names": ["regscan-app"]},
                       token=self.token).read()

        second = json.loads(self.get("/api/discover" + q,
                                     headers={"X-LSV-Token": self.token}).read())
        cand2 = next(c for c in second["candidates"] if c["name"] == "regscan-app")
        self.assertEqual(cand2["registered_as"], "regscan-app")

    def test_discover_can_repair_service_whose_dir_moved(self):
        """登记目录失效时，候选仍可选，重新登记会把路径改到新位置。"""
        proj = self.tmp / "moved-scan"
        proj.mkdir(exist_ok=True)
        (proj / "package.json").write_text(json.dumps({
            "name": "moved-scan", "scripts": {"dev": "vite"},
            "dependencies": {"vite": "^5"},
        }))
        toml = self.tmp / "services" / "moved-scan.toml"
        old = self.tmp / "old-place"
        toml.write_text(
            'name = "moved-scan"\nkind = "proc"\n'
            f'dir = "{old}"\ncmd = "npm run dev"\n'
            'port = 5173\nurl = "http://127.0.0.1:5173"\n'
        )
        q = "?dir=" + urllib.parse.quote(str(proj))
        data = json.loads(self.get("/api/discover" + q,
                                   headers={"X-LSV-Token": self.token}).read())
        cand = next(c for c in data["candidates"] if c["name"] == "moved-scan")
        self.assertEqual(cand["registered_as"], "moved-scan")
        self.assertEqual(cand["stale_as"], "moved-scan")

        r = self.post_json("/api/adopt", {"names": ["moved-scan"]},
                           token=self.token)
        self.assertIn("更新", json.loads(r.read())["message"])
        self.assertIn(f'dir = "{proj.resolve()}"', toml.read_text())

        svcs = json.loads(self.get("/api/services").read())["services"]
        moved = next(s for s in svcs if s["name"] == "moved-scan")
        self.assertEqual(moved["dir"], str(proj.resolve()))

    # ------------------------------------------------------------ 服务组
    def test_group_payload(self):
        data = json.loads(self.get("/api/services").read())
        group = next(g for g in data["groups"] if g["name"] == "pair")
        self.assertEqual(group["description"], "测试组")
        self.assertEqual(group["members"], ["worker", "demo"])
        self.assertEqual(group["entry"], "demo")
        self.assertEqual(group["entry_url"], f"http://127.0.0.1:{self.svc_port}")
        self.assertEqual(group["total"], 2)
        self.assertIn(group["state"], {"running", "partial", "stopped"})
        self.assertEqual(set(group["states"]), {"worker", "demo"})
        # 成员服务带上所属组，前端据此归到组头下面
        demo = next(s for s in data["services"] if s["name"] == "demo")
        self.assertEqual(demo["group"], "pair")
        desk = next(s for s in data["services"] if s["name"] == "desk")
        self.assertIsNone(desk["group"])

    def test_nested_group_payload(self):
        data = json.loads(self.get("/api/services").read())
        outer = next(g for g in data["groups"] if g["name"] == "outer")
        sub = next(g for g in data["groups"] if g["name"] == "outer-sub")
        self.assertIsNone(outer["parent"])
        self.assertEqual(sub["parent"], "outer")
        self.assertEqual(sub["members"], ["inner-sub"])
        # 父组的状态和总数算上整棵子树
        self.assertEqual(outer["total"], 2)
        self.assertEqual(set(outer["states"]), {"inner", "inner-sub"})
        self.assertEqual(sub["total"], 1)

    def test_nested_group_start_stop(self):
        for name in ("inner", "inner-sub"):
            self.post(f"/api/{name}/stop", token=self.token)
            self.assertTrue(self._wait_state("stopped", name=name))

        r = self.post("/api/group/outer/start", token=self.token)
        self.assertTrue(json.loads(r.read())["ok"])
        self.assertTrue(self._wait_state("running", name="inner"))
        self.assertTrue(self._wait_state("running", name="inner-sub"))

        outer = next(g for g in json.loads(self.get("/api/services").read())["groups"]
                     if g["name"] == "outer")
        self.assertEqual(outer["state"], "running")
        self.assertEqual(outer["running"], 2)

        self.post("/api/group/outer/stop", token=self.token)
        self.assertTrue(self._wait_state("stopped", name="inner"))
        self.assertTrue(self._wait_state("stopped", name="inner-sub"))

    def test_reorder_subgroups(self):
        r = self.post_json(
            "/api/reorder",
            {"kind": "groups", "parent": "outer", "order": ["outer-sub"]},
            token=self.token,
        )
        self.assertTrue(json.loads(r.read())["ok"])
        self.assertIn("order = 0",
                      (self.tmp / "groups" / "outer-sub.toml").read_text())

        # 子组不能混进顶层组的排序里
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.post_json(
                "/api/reorder",
                {"kind": "groups", "order": ["outer-sub"]},
                token=self.token,
            )
        self.assertEqual(ctx.exception.code, 400)

    def test_group_start_stop(self):
        for name in ("demo", "worker"):
            self.post(f"/api/{name}/stop", token=self.token)
            self.assertTrue(self._wait_state("stopped", name=name))

        r = self.post("/api/group/pair/start", token=self.token)
        body = json.loads(r.read())
        self.assertTrue(body["ok"])
        self.assertIn("started", body["message"])
        self.assertTrue(self._wait_state("running", name="demo"))
        self.assertTrue(self._wait_state("running", name="worker"))

        group = next(g for g in json.loads(self.get("/api/services").read())["groups"]
                     if g["name"] == "pair")
        self.assertEqual(group["state"], "running")
        self.assertEqual(group["running"], 2)

        r = self.post("/api/group/pair/start", token=self.token)
        self.assertIn("已在运行", json.loads(r.read())["message"])

        r = self.post("/api/group/pair/stop", token=self.token)
        self.assertIn("stopped", json.loads(r.read())["message"])
        self.assertTrue(self._wait_state("stopped", name="demo"))
        self.assertTrue(self._wait_state("stopped", name="worker"))

    def test_group_open_starts_all_and_opens_entry(self):
        for name in ("demo", "worker"):
            self.post(f"/api/{name}/stop", token=self.token)
            self.assertTrue(self._wait_state("stopped", name=name))

        r = self.post("/api/group/pair/open", token=self.token)
        body = json.loads(r.read())
        self.assertTrue(body["ok"])
        self.assertIn("started", body["message"])
        self.assertIn("opened", body["message"])
        self.assertTrue(self._wait_state("running", name="worker"))
        self.assertTrue(self._wait_state("running", name="demo"))

        deadline = time.time() + 10
        log = ""
        while time.time() < deadline:
            log = self.get("/api/demo/logs?n=50",
                           headers={"X-LSV-Token": self.token}).read().decode()
            if f"http://127.0.0.1:{self.svc_port}" in log:
                break
            time.sleep(0.1)
        self.assertIn(f"http://127.0.0.1:{self.svc_port}", log)

        self.post("/api/group/pair/stop", token=self.token)

    def test_group_unknown_400(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.post("/api/group/nosuch/start", token=self.token)
        self.assertEqual(ctx.exception.code, 400)
        self.assertIn("没有登记", json.loads(ctx.exception.read())["error"])

    # ------------------------------------------------------------ 拖拽排序
    def test_reorder_groups(self):
        (self.tmp / "groups" / "zzz.toml").write_text(
            'name = "zzz"\ndescription = "后加的组"\nmembers = ["desk"]\n'
        )
        data = json.loads(self.get("/api/services").read())
        names = [g["name"] for g in data["groups"] if not g["parent"]]
        self.assertIn("zzz", names)
        order = ["zzz"] + [n for n in names if n != "zzz"]

        r = self.post_json("/api/reorder", {"kind": "groups", "order": order},
                           token=self.token)
        self.assertTrue(json.loads(r.read())["ok"])

        data = json.loads(self.get("/api/services").read())
        self.assertEqual([g["name"] for g in data["groups"] if not g["parent"]],
                         order)
        self.assertIn("order = 0", (self.tmp / "groups" / "zzz.toml").read_text())

    def test_reorder_members(self):
        order = ["demo", "worker"]
        r = self.post_json(
            "/api/reorder",
            {"kind": "members", "group": "pair", "order": order},
            token=self.token,
        )
        self.assertTrue(json.loads(r.read())["ok"])

        data = json.loads(self.get("/api/services").read())
        pair = next(g for g in data["groups"] if g["name"] == "pair")
        self.assertEqual(pair["members"], order)
        self.assertIn('members = ["demo", "worker"]',
                      (self.tmp / "groups" / "pair.toml").read_text())

    def test_reorder_services(self):
        data = json.loads(self.get("/api/services").read())
        names = [s["name"] for s in data["services"]
                 if not s["archived"] and not s["group"]]
        self.assertGreater(len(names), 1)
        order = list(reversed(names))

        r = self.post_json("/api/reorder", {"kind": "services", "order": order},
                           token=self.token)
        self.assertTrue(json.loads(r.read())["ok"])

        data = json.loads(self.get("/api/services").read())
        got = [s["name"] for s in data["services"]
               if not s["archived"] and not s["group"]]
        self.assertEqual(got, order)

    def test_reorder_rejects_stale_list(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.post_json("/api/reorder", {"kind": "groups", "order": ["pair"]},
                           token=self.token)
        self.assertEqual(ctx.exception.code, 400)
        self.assertIn("已变化", json.loads(ctx.exception.read())["error"])

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.post_json("/api/reorder", {"kind": "nope", "order": ["x"]},
                           token=self.token)
        self.assertEqual(ctx.exception.code, 400)

    # ------------------------------------------------------------ 辅助
    def post_json(self, path, payload, token=None):
        data = json.dumps(payload).encode()
        h = {"Content-Type": "application/json",
             "Content-Length": str(len(data))}
        if token is not None:
            h["X-LSV-Token"] = token
        req = urllib.request.Request(self.base + path, data=data,
                                     method="POST", headers=h)
        return urllib.request.urlopen(req)

    def _wait_state(self, want: str, timeout: float = 12.0,
                    name: str = "demo") -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.state_of(name) == want:
                return True
            time.sleep(0.2)
        return False


if __name__ == "__main__":
    unittest.main(verbosity=2)
