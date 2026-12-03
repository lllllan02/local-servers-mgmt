#!/usr/bin/env python3
"""lsv discover 的端到端测试：造一批假项目目录，看检测结果对不对。"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class DiscoverStaticTest(unittest.TestCase):
    """给定目录 -> 找出潜在的 proc / compose 服务。"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="lsv-disc-"))
        cls.env = dict(os.environ, LSV_ROOT=str(cls.tmp / "root"), NO_COLOR="1")
        (cls.tmp / "root").mkdir()
        proj = cls.tmp / "proj"

        # 1) vite 前端：npm + vite 默认端口
        (proj / "web").mkdir(parents=True)
        (proj / "web" / "package.json").write_text(json.dumps({
            "name": "my-frontend",
            "scripts": {"dev": "vite"},
            "dependencies": {"vite": "^5.0.0"},
        }))
        (proj / "web" / "package-lock.json").write_text("{}")

        # 2) 脚本里显式写了端口
        (proj / "svc").mkdir(parents=True)
        (proj / "svc" / "package.json").write_text(json.dumps({
            "name": "svc-api",
            "scripts": {"start": "node server.js --port 8123"},
        }))

        # 3) .env 里有 PORT
        (proj / "envport").mkdir(parents=True)
        (proj / "envport" / "package.json").write_text(json.dumps({
            "name": "envport", "scripts": {"dev": "nodemon index.js"},
        }))
        (proj / "envport" / ".env").write_text("PORT=4555\nOTHER=1\n")

        # 4) FastAPI
        (proj / "api").mkdir(parents=True)
        (proj / "api" / "app.py").write_text(textwrap.dedent("""
            from fastapi import FastAPI
            app = FastAPI()
        """))

        # 5) Django
        (proj / "django-app").mkdir(parents=True)
        (proj / "django-app" / "manage.py").write_text("#!/usr/bin/env python\n")

        # 6) docker compose，两个服务
        (proj / "stack").mkdir(parents=True)
        (proj / "stack" / "docker-compose.yml").write_text(textwrap.dedent("""
            services:
              web:
                image: nginx:alpine
                ports:
                  - "8081:80"
              db:
                image: postgres:16
                ports:
                  - "127.0.0.1:5433:5432"
        """))

        # 7) Procfile
        (proj / "proc").mkdir(parents=True)
        (proj / "proc" / "Procfile").write_text("web: python3 -m http.server 9100\n")

        # 8) 没有 package.json 的裸 node 服务
        (proj / "bare").mkdir(parents=True)
        (proj / "bare" / "server.mjs").write_text(
            "import http from 'node:http';\n"
            "http.createServer((q,s)=>s.end('ok')).listen(9200);\n"
        )

        # 9) 应当被排除的目录
        (proj / "web" / "node_modules" / "junk").mkdir(parents=True)
        (proj / "web" / "node_modules" / "junk" / "package.json").write_text(
            json.dumps({"name": "junk", "scripts": {"dev": "x"}}))
        (proj / ".git").mkdir()

        # 10) 超出深度
        deep = proj / "a" / "b" / "c" / "d"
        deep.mkdir(parents=True)
        (deep / "package.json").write_text(
            json.dumps({"name": "too-deep", "scripts": {"dev": "vite"}}))

        cls.proj = proj

    @classmethod
    def tearDownClass(cls):
        subprocess.run(["rm", "-rf", str(cls.tmp)])

    def discover(self, *args):
        r = subprocess.run(
            [sys.executable, "-I", str(REPO / "lib" / "lsv.py"),
             "discover", "--dir", str(self.proj), "--json", *args],
            env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        return {c["name"]: c for c in json.loads(r.stdout)["candidates"]}

    def test_finds_vite_app_with_default_port(self):
        c = self.discover()["my-frontend"]
        self.assertEqual(c["cmd"], "npm run dev")
        self.assertEqual(c["port"], 5173)
        self.assertEqual(c["kind"], "proc")
        self.assertIn("vite", c["evidence"][0].lower() + str(c["evidence"]))

    def test_port_from_script_flag(self):
        c = self.discover()["svc-api"]
        self.assertEqual(c["port"], 8123)
        self.assertIn("npm run start", c["cmd"])

    def test_port_from_env_file(self):
        self.assertEqual(self.discover()["envport"]["port"], 4555)

    def test_fastapi(self):
        c = self.discover()["api"]
        self.assertEqual(c["cmd"], "uvicorn app:app --reload")
        self.assertEqual(c["port"], 8000)

    def test_django(self):
        c = self.discover()["django-app"]
        self.assertIn("manage.py runserver", c["cmd"])
        self.assertEqual(c["port"], 8000)

    def test_compose_services(self):
        got = self.discover()
        web = got["stack-web"]
        self.assertEqual(web["kind"], "compose")
        self.assertEqual(web["port"], 8081)
        self.assertEqual(web["service"], "web")
        self.assertEqual(Path(web["file"]).name, "docker-compose.yml")
        self.assertEqual(got["stack-db"]["port"], 5433)

    def test_procfile(self):
        c = self.discover()["proc"]
        self.assertIn("http.server 9100", c["cmd"])

    def test_bare_node_server(self):
        c = self.discover()["bare"]
        self.assertEqual(c["cmd"], "node server.mjs")
        self.assertEqual(c["port"], 9200)

    def test_excludes_node_modules_and_git(self):
        names = self.discover()
        self.assertNotIn("junk", names)

    def test_depth_limit(self):
        self.assertNotIn("too-deep", self.discover())
        self.assertIn("too-deep", self.discover("--depth", "8"))

    def test_names_unique(self):
        names = list(self.discover())
        self.assertEqual(len(names), len(set(names)))


class DiscoverWriteTest(unittest.TestCase):
    """--write 应当写出 TOML，且第二次不重复写。"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="lsv-discw-"))
        cls.root = cls.tmp / "root"
        cls.proj = cls.tmp / "proj"
        cls.proj.mkdir(parents=True)
        (cls.proj / "package.json").write_text(json.dumps({
            "name": "writer-app", "scripts": {"dev": "vite"},
            "dependencies": {"vite": "^5"},
        }))
        cls.env = dict(os.environ, LSV_ROOT=str(cls.root), NO_COLOR="1")

    @classmethod
    def tearDownClass(cls):
        subprocess.run(["rm", "-rf", str(cls.tmp)])

    def run_lsv(self, *args):
        return subprocess.run(
            [sys.executable, "-I", str(REPO / "lib" / "lsv.py"), *args],
            env=self.env, capture_output=True, text=True,
        )

    def test_write_creates_toml_and_is_idempotent(self):
        r = self.run_lsv("discover", "--dir", str(self.proj), "--write")
        self.assertEqual(r.returncode, 0, r.stderr)
        toml = self.root / "services" / "writer-app.toml"
        self.assertTrue(toml.exists(), r.stdout + r.stderr)
        body = toml.read_text()
        self.assertIn('cmd = "npm run dev"', body)
        self.assertIn("port = 5173", body)

        r2 = self.run_lsv("discover", "--dir", str(self.proj), "--write")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertIn("已存在", r2.stdout)

        listed = self.run_lsv("list")
        self.assertIn("writer-app", listed.stdout)


    def test_skips_dir_already_registered_under_other_name(self):
        root = self.tmp / "root2"
        (root / "services").mkdir(parents=True)
        (root / "services" / "custom-name.toml").write_text(
            f'name = "custom-name"\nkind = "proc"\n'
            f'dir = "{self.proj.resolve()}"\ncmd = "true"\n'
        )
        env = dict(os.environ, LSV_ROOT=str(root), NO_COLOR="1")
        r = subprocess.run(
            [sys.executable, "-I", str(REPO / "lib" / "lsv.py"),
             "discover", "--dir", str(self.proj), "--write"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("已登记为 custom-name", r.stdout)
        self.assertFalse((root / "services" / "writer-app.toml").exists())


    def test_repairs_registered_service_when_dir_moved(self):
        """项目目录被移动后重新扫描：更新原条目，而不是当成已登记跳过。"""
        root = self.tmp / "root-moved"
        (root / "services").mkdir(parents=True)
        moved = self.tmp / "moved-app"
        moved.mkdir(parents=True)
        (moved / "package.json").write_text(json.dumps({
            "name": "moved-app", "scripts": {"dev": "vite"},
            "dependencies": {"vite": "^5"},
        }))
        gone = self.tmp / "gone-app"
        toml = root / "services" / "moved-app.toml"
        toml.write_text(
            'name = "moved-app"\nkind = "proc"\n'
            f'dir = "{gone}"\ncmd = "npm run dev"\n'
            'port = 5173\nurl = "http://127.0.0.1:5173"\n'
        )
        env = dict(os.environ, LSV_ROOT=str(root), NO_COLOR="1")
        r = subprocess.run(
            [sys.executable, "-I", str(REPO / "lib" / "lsv.py"),
             "discover", "--dir", str(moved), "--write"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("更新 moved-app", r.stdout)
        body = toml.read_text()
        self.assertIn(f'dir = "{moved.resolve()}"', body)
        self.assertNotIn(str(gone), body)
        self.assertIn("更新 1 个", r.stdout)

    def test_missing_dir_shows_up_in_status_and_start_error(self):
        """登记目录没了要显眼：status 标 missing，start 给出修复办法。"""
        root = self.tmp / "root-gone"
        (root / "services").mkdir(parents=True)
        gone = self.tmp / "no-such-project"
        (root / "services" / "gone-app.toml").write_text(
            'name = "gone-app"\nkind = "proc"\n'
            f'dir = "{gone}"\ncmd = "npm run dev"\n'
        )
        env = dict(os.environ, LSV_ROOT=str(root), NO_COLOR="1")
        st = subprocess.run(
            [sys.executable, "-I", str(REPO / "lib" / "lsv.py"), "status", "gone-app"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(st.returncode, 0, st.stderr)
        self.assertIn("missing", st.stdout)
        self.assertIn("工作目录不存在", st.stdout)

        started = subprocess.run(
            [sys.executable, "-I", str(REPO / "lib" / "lsv.py"), "start", "gone-app"],
            env=env, capture_output=True, text=True,
        )
        self.assertNotEqual(started.returncode, 0)
        self.assertIn("工作目录不存在", started.stdout)
        self.assertIn("lsv discover", started.stdout)


    def test_skips_nested_project_inside_registered_dir(self):
        parent = self.tmp / "parent-project"
        (parent / "sub").mkdir(parents=True)
        (parent / "sub" / "package.json").write_text(json.dumps({
            "name": "sub-app", "scripts": {"dev": "vite"},
            "dependencies": {"vite": "^5"},
        }))
        root = self.tmp / "root3"
        (root / "services").mkdir(parents=True)
        (root / "services" / "parent-svc.toml").write_text(
            f'name = "parent-svc"\nkind = "proc"\n'
            f'dir = "{parent.resolve()}"\ncmd = "true"\n'
        )
        env = dict(os.environ, LSV_ROOT=str(root), NO_COLOR="1")
        r = subprocess.run(
            [sys.executable, "-I", str(REPO / "lib" / "lsv.py"),
             "discover", "--dir", str(parent), "--write"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("已登记为 parent-svc", r.stdout)
        self.assertFalse((root / "services" / "sub-app.toml").exists())


    def test_broad_home_dir_does_not_swallow_projects(self):
        """家目录被登记成服务时，不能把它下面的项目全判成重复。"""
        fakehome = self.tmp / "fakehome"
        proj = fakehome / "work" / "deep" / "app"
        proj.mkdir(parents=True)
        (proj / "package.json").write_text(json.dumps({
            "name": "deep-app", "scripts": {"dev": "vite"},
            "dependencies": {"vite": "^5"},
        }))
        root = self.tmp / "root4"
        (root / "services").mkdir(parents=True)
        (root / "services" / "shell.toml").write_text(
            f'name = "shell"\nkind = "proc"\n'
            f'dir = "{fakehome.resolve()}"\ncmd = "true"\n'
        )
        env = dict(os.environ, LSV_ROOT=str(root), NO_COLOR="1",
                   HOME=str(fakehome))
        r = subprocess.run(
            [sys.executable, "-I", str(REPO / "lib" / "lsv.py"),
             "discover", "--dir", str(fakehome), "--write"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("已登记为 shell", r.stdout)
        self.assertTrue((root / "services" / "deep-app.toml").exists(), r.stdout)


    def test_scan_prunes_registered_service_dirs(self):
        """已登记的服务仍然列出来（由前端标记为重复），但要带上所在目录。"""
        root = self.tmp / "root5"
        (root / "services").mkdir(parents=True)
        (root / "services" / "writer-app.toml").write_text(
            f'name = "writer-app"\nkind = "proc"\n'
            f'dir = "{self.proj.resolve()}"\ncmd = "npm run dev"\n'
        )
        env = dict(os.environ, LSV_ROOT=str(root), NO_COLOR="1")
        r = subprocess.run(
            [sys.executable, "-I", str(REPO / "lib" / "lsv.py"),
             "discover", "--dir", str(self.tmp), "--json"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        cands = json.loads(r.stdout)["candidates"]
        names = [c["name"] for c in cands]
        self.assertIn("writer-app", names)
        cand = next(c for c in cands if c["name"] == "writer-app")
        self.assertEqual(cand["dir"], str(self.proj.resolve()))


class DiscoverLiveTest(unittest.TestCase):
    """扫描正在监听的进程。"""

    def test_finds_running_process_and_its_cwd(self):
        tmp = Path(tempfile.mkdtemp(prefix="lsv-live-"))
        root = tmp / "root"
        root.mkdir()
        work = tmp / "myservice"
        work.mkdir()
        port = free_port()
        proc = subprocess.Popen(
            [sys.executable, "-I", "-u", "-m", "http.server", str(port),
             "--bind", "127.0.0.1"],
            cwd=work, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            time.sleep(1.2)
            env = dict(os.environ, LSV_ROOT=str(root), NO_COLOR="1")
            r = subprocess.run(
                [sys.executable, "-I", str(REPO / "lib" / "lsv.py"),
                 "discover", "--json"],
                env=env, capture_output=True, text=True,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            cands = json.loads(r.stdout)["candidates"]
            mine = [c for c in cands if c.get("port") == port]
            self.assertEqual(len(mine), 1, [c["name"] for c in cands])
            c = mine[0]
            self.assertEqual(c["kind"], "proc")
            self.assertEqual(c["dir"], str(work.resolve()))
            self.assertIn(str(port), c["cmd"])
            self.assertEqual(c["confidence"], "high")
        finally:
            proc.terminate()
            proc.wait(timeout=5)
            subprocess.run(["rm", "-rf", str(tmp)])


if __name__ == "__main__":
    unittest.main(verbosity=2)
