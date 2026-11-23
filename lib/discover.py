#!/usr/bin/env python3
"""lsv 的服务检测器。

两种模式：
  * 目录模式：在给定目录树下找「看起来是个服务」的项目
  * 活体模式：扫描正在监听的端口和容器，反查它们的工作目录与命令

只做识别和提议，写不写由调用方决定。
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

EXCLUDE_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "dist", "build", "out",
    ".venv", "venv", "env", "__pycache__", "target", "vendor",
    ".next", ".nuxt", ".cache", ".turbo", ".parcel-cache",
    "coverage", ".idea", ".vscode", ".pytest_cache", ".mypy_cache",
}

# 框架默认端口。只在项目自己没说时才用，并且标成 medium。
FRAMEWORK_PORTS = {
    "vite": 5173,
    "next": 3000,
    "nuxt": 3000,
    "astro": 4321,
    "react-scripts": 3000,
    "@angular/cli": 4200,
    "@sveltejs/kit": 5173,
    "gatsby": 8000,
    "vue-cli-service": 8080,
}

PORT_FLAG_RE = re.compile(r"--port[= ]+(\d{2,5})|(?:^|\s)-p[= ]*(\d{2,5})")
ENV_PORT_RE = re.compile(r"^\s*PORT\s*=\s*(\d{2,5})\s*$", re.M)
LISTEN_RE = re.compile(r"\.listen\(\s*(?:process\.env\.PORT\s*\|\|\s*)?(\d{2,5})")


def _sanitize(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", str(name).lower()).strip("-")
    return s or "service"


def _cand(**kw) -> dict:
    kw.setdefault("kind", "proc")
    kw.setdefault("port", None)
    kw.setdefault("container", None)
    kw.setdefault("file", None)
    kw.setdefault("service", None)
    kw.setdefault("evidence", [])
    kw.setdefault("confidence", "medium")
    return kw


# ---------------------------------------------------------------- 端口推断

def _port_from_text(text: str):
    m = PORT_FLAG_RE.search(text or "")
    if m:
        return int(m.group(1) or m.group(2)), "启动命令里写了 --port"
    return None, None


def _port_from_envfiles(dirpath: Path):
    for name in (".env", ".env.local", ".env.development", ".env.dev"):
        f = dirpath / name
        if not f.is_file():
            continue
        try:
            m = ENV_PORT_RE.search(f.read_text(errors="replace"))
        except OSError:
            continue
        if m:
            return int(m.group(1)), f"端口来自 {name}"
    return None, None


def _port_from_deps(pkg: dict):
    deps = {}
    for key in ("dependencies", "devDependencies"):
        deps.update(pkg.get(key) or {})
    for dep, port in FRAMEWORK_PORTS.items():
        if dep in deps:
            return port, f"{dep} 的默认端口"
    return None, None


def _detect_pm(dirpath: Path) -> str:
    if (dirpath / "pnpm-lock.yaml").exists():
        return "pnpm"
    if (dirpath / "yarn.lock").exists():
        return "yarn"
    if (dirpath / "bun.lockb").exists() or (dirpath / "bun.lock").exists():
        return "bun"
    return "npm"


# ---------------------------------------------------------------- 目录扫描

def _from_package_json(dirpath: Path):
    f = dirpath / "package.json"
    try:
        pkg = json.loads(f.read_text())
    except (OSError, json.JSONDecodeError):
        return []
    scripts = pkg.get("scripts") or {}
    script = next((s for s in ("dev", "serve", "develop", "start", "preview")
                   if s in scripts), None)
    if not script:
        return []
    pm = _detect_pm(dirpath)
    cmd = f"npm run {script}" if pm == "npm" else f"{pm} run {script}"

    evidence = [f"{f.name} 的 scripts.{script}"]
    port, why = _port_from_text(scripts.get(script, ""))
    if port:
        evidence.append(why)
    if not port:
        port, why = _port_from_envfiles(dirpath)
        if port:
            evidence.append(why)
    if not port:
        port, why = _port_from_deps(pkg)
        if port:
            evidence.append(why)

    return [_cand(
        name=_sanitize(pkg.get("name") or dirpath.name),
        dir=str(dirpath.resolve()),
        cmd=cmd,
        port=port,
        evidence=evidence,
        confidence="medium",
    )]


def _from_compose(path: Path):
    try:
        import yaml
    except ImportError:  # 没装 PyYAML 就跳过 compose，不影响其它检测
        return []

    try:
        data = yaml.safe_load(path.read_text()) or {}
    except (OSError, yaml.YAMLError):
        return []
    services = data.get("services") or {}
    if not isinstance(services, dict):
        return []

    out = []
    for svc_name, conf in services.items():
        conf = conf or {}
        port = None
        for entry in (conf.get("ports") or []):
            port = _host_port(entry)
            if port:
                break
        out.append(_cand(
            name=_sanitize(f"{path.parent.name}-{svc_name}"),
            kind="compose",
            dir=str(path.parent.resolve()),
            file=str(path.resolve()),
            service=str(svc_name),
            port=port,
            evidence=[f"{path.name} 中的 services.{svc_name}"],
            confidence="high" if port else "medium",
        ))
    return out


def _host_port(entry) -> int | None:
    """从 compose 的 ports 条目里取宿主机端口。"""
    if isinstance(entry, dict):
        published = entry.get("published")
        try:
            return int(published)
        except (TypeError, ValueError):
            return None
    s = str(entry).split("/")[0]
    parts = s.split(":")
    if len(parts) >= 2:
        host = parts[-2]
        return int(host) if host.isdigit() else None
    return None  # 只写了容器内端口，没有对外发布


def _from_procfile(dirpath: Path):
    f = dirpath / "Procfile"
    if not f.is_file():
        return []
    try:
        lines = f.read_text().splitlines()
    except OSError:
        return []
    procs = {}
    for line in lines:
        m = re.match(r"^\s*([A-Za-z0-9_.-]+)\s*:\s*(.+?)\s*$", line)
        if m:
            procs[m.group(1)] = m.group(2)
    if not procs:
        return []
    target = "web" if "web" in procs else next(iter(procs))
    cmd = procs[target]
    port, why = _port_from_text(cmd)
    return [_cand(
        name=_sanitize(dirpath.name),
        dir=str(dirpath.resolve()),
        cmd=cmd,
        port=port,
        evidence=[f"Procfile 的 {target}" + (f"，{why}" if why else "")],
        confidence="medium",
    )]


def _from_python(dirpath: Path):
    if (dirpath / "manage.py").is_file():
        return [_cand(
            name=_sanitize(dirpath.name),
            dir=str(dirpath.resolve()),
            cmd="python3 manage.py runserver 8000",
            port=8000,
            evidence=["manage.py（Django）"],
            confidence="medium",
        )]

    for fname in ("app.py", "main.py", "server.py", "asgi.py", "wsgi.py"):
        f = dirpath / fname
        if not f.is_file():
            continue
        try:
            src = f.read_text(errors="replace")
        except OSError:
            continue
        mod = f.stem
        if "FastAPI(" in src:
            m = re.search(r"(\w+)\s*=\s*FastAPI\(", src)
            var = m.group(1) if m else "app"
            m2 = re.search(r"port\s*=\s*(\d{2,5})", src)
            port = int(m2.group(1)) if m2 else 8000
            return [_cand(
                name=_sanitize(dirpath.name),
                dir=str(dirpath.resolve()),
                cmd=f"uvicorn {mod}:{var} --reload",
                port=port,
                evidence=[f"{fname} 里定义了 FastAPI 应用"],
                confidence="medium",
            )]
        if "Flask(" in src:
            m2 = re.search(r"port\s*=\s*(\d{2,5})", src)
            port = int(m2.group(1)) if m2 else 5000
            return [_cand(
                name=_sanitize(dirpath.name),
                dir=str(dirpath.resolve()),
                cmd=f"python3 {fname}",
                port=port,
                evidence=[f"{fname} 里定义了 Flask 应用"],
                confidence="medium",
            )]
    return []


def _from_bare_node(dirpath: Path):
    """没有 package.json 的裸 node 服务，比如 hik/log 那种。"""
    for fname in ("server.mjs", "server.js", "index.mjs", "index.js", "app.js"):
        f = dirpath / fname
        if not f.is_file():
            continue
        try:
            src = f.read_text(errors="replace")
        except OSError:
            continue
        if not ("createServer" in src or "express(" in src or ".listen(" in src):
            continue
        m = LISTEN_RE.search(src)
        port = int(m.group(1)) if m else None
        return [_cand(
            name=_sanitize(dirpath.name),
            dir=str(dirpath.resolve()),
            cmd=f"node {fname}",
            port=port,
            evidence=[f"{fname} 里有 HTTP 服务" + ("，端口写在 listen()" if port else "")],
            confidence="medium" if port else "low",
        )]
    return []


def scan_dir(root: Path, max_depth: int = 3) -> list[dict]:
    """广度优先，限制层数，跳过依赖和构建产物目录。"""
    root = root.resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"目录不存在：{root}")

    found: list[dict] = []
    seen_names: dict[str, int] = {}

    def add(cands):
        for c in cands:
            base = c["name"]
            if base in seen_names:
                seen_names[base] += 1
                c["name"] = f"{base}-{seen_names[base]}"
            else:
                seen_names[base] = 0
            found.append(c)

    for dirpath, dirnames, filenames in os.walk(root):
        d = Path(dirpath)
        depth = len(d.relative_to(root).parts)
        if depth >= max_depth:
            dirnames[:] = []
        dirnames[:] = sorted(n for n in dirnames
                             if n not in EXCLUDE_DIRS and not n.startswith("."))

        names = set(filenames)
        add(_from_package_json(d))
        for cf in ("docker-compose.yml", "docker-compose.yaml",
                   "compose.yml", "compose.yaml"):
            if cf in names:
                add(_from_compose(d / cf))
                break
        add(_from_procfile(d))
        add(_from_python(d))
        if "package.json" not in names:
            add(_from_bare_node(d))

    return found


# ---------------------------------------------------------------- 活体扫描

def scan_live(port_map: dict, registered_ports: set[int],
              registered_names: set[str], ignored_ports: set[int]) -> list[dict]:
    found: list[dict] = []
    seen_names: dict[str, int] = {}

    def add(c):
        base = c["name"]
        if base in seen_names:
            seen_names[base] += 1
            c["name"] = f"{base}-{seen_names[base]}"
        else:
            seen_names[base] = 0
        found.append(c)

    for port in sorted(port_map):
        if port < 1024 or port in registered_ports or port in ignored_ports:
            continue
        info = port_map[port]
        pid = info.get("pid")
        if not pid:
            continue
        try:
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        cmd = " ".join(x.decode(errors="replace") for x in cmdline if x).strip()
        if not cmd:
            continue
        try:
            cwd = os.readlink(f"/proc/{pid}/cwd")
        except OSError:
            cwd = ""
        try:
            exe = os.readlink(f"/proc/{pid}/exe")
        except OSError:
            exe = ""

        if ".vscode-server" in exe or ".vscode-server" in cmd:
            continue
        if "/proc/" in cmd and "ss" in cmd:
            continue

        name = _sanitize(Path(cwd).name if cwd else Path(exe).stem or f"port-{port}")
        if name in registered_names:
            continue
        add(_cand(
            name=name,
            dir=cwd or None,
            cmd=cmd,
            port=port,
            evidence=[f"正在监听 {port}（pid {pid}）"],
            confidence="high",
        ))

    return found


def scan_containers(registered_containers: set[str]) -> list[dict]:
    import subprocess

    r = subprocess.run(
        ["docker", "ps", "--format", "{{.Names}}\t{{.Image}}\t{{.Ports}}"],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        return []
    out = []
    for line in r.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        name, image, ports = parts[0], parts[1], parts[2]
        if name in registered_containers:
            continue
        m = re.search(r":(\d+)->", ports)
        out.append(_cand(
            name=_sanitize(name),
            kind="docker",
            container=name,
            port=int(m.group(1)) if m else None,
            evidence=[f"运行中的容器 {name}（{image}）"],
            confidence="high",
        ))
    return out
