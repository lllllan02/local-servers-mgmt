#!/usr/bin/env python3
"""lsv — 本地服务的注册、启动、停止与状态查看。

单一事实来源是 services/*.toml：每个服务一个文件，记录「在哪、怎么起、
什么端口、要不要自启」。本脚本只读这些文件，不把状态藏进数据库。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import tomllib
from pathlib import Path

DEFAULT_ROOT = Path(__file__).resolve().parent.parent
ROOT = Path(os.environ.get("LSV_ROOT") or DEFAULT_ROOT)
SERVICES_DIR = ROOT / "services"
GROUPS_DIR = ROOT / "groups"
LOGS_DIR = ROOT / "logs"
STATE_DIR = ROOT / "state"
UNIT_DIR = Path(
    os.environ.get("LSV_UNIT_DIR") or (Path.home() / ".config" / "systemd" / "user")
)
UNIT_PREFIX = "lsv-"
STOP_TIMEOUT = 10.0


# ---------------------------------------------------------------- 基础设施

class LsvError(Exception):
    """可预期的用户错误：打印一行提示并以非零码退出。"""


def _tty() -> bool:
    return sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def c(text: str, code: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _tty() else text


def ok(text: str) -> str:
    return c(text, "32")


def warn(text: str) -> str:
    return c(text, "33")


def bad(text: str) -> str:
    return c(text, "31")


def dim(text: str) -> str:
    return c(text, "2")


def bold(text: str) -> str:
    return c(text, "1")


ANSI_RE = re.compile(r"\033\[[0-9;]*m")


def visible_len(text: str) -> int:
    return len(ANSI_RE.sub("", text))


def ensure_dirs() -> None:
    for d in (SERVICES_DIR, GROUPS_DIR, LOGS_DIR, STATE_DIR):
        d.mkdir(parents=True, exist_ok=True)


def run(cmd, *, capture=False, check=True, cwd=None, timeout=None):
    try:
        r = subprocess.run(
            cmd,
            capture_output=capture,
            text=True,
            cwd=cwd,
            timeout=timeout,
        )
    except FileNotFoundError:
        raise LsvError(f"找不到命令：{cmd[0]}")
    if check and r.returncode != 0:
        detail = (r.stderr or r.stdout or "").strip()
        raise LsvError(f"命令失败：{' '.join(cmd)}" + (f"\n{detail}" if detail else ""))
    return r


# ---------------------------------------------------------------- 注册表

REQUIRED = {
    "proc": ("dir", "cmd"),
    "docker": ("container",),
    "compose": ("file", "service"),
}


def render_toml(fields: dict) -> str:
    """把服务字段写成 TOML。顺序固定，方便 diff。"""
    order = ["name", "description", "kind", "dir", "cmd", "container",
             "file", "service", "run", "port", "url", "open", "autostart",
             "archived", "parent", "members", "entry", "order", "notes"]
    keys = [k for k in order if k in fields]
    keys += [k for k in fields if k not in order]

    lines = []
    for k in keys:
        v = fields[k]
        if v is None or v == "":
            continue
        if isinstance(v, bool):
            lines.append(f"{k} = {'true' if v else 'false'}")
        elif isinstance(v, int):
            lines.append(f"{k} = {v}")
        elif isinstance(v, list):
            lines.append(f"{k} = {json.dumps(v, ensure_ascii=False)}")
        else:
            lines.append(f"{k} = {json.dumps(str(v), ensure_ascii=False)}")
    return "\n".join(lines) + "\n"


def load_services():
    """返回 (services, errors)。单个文件坏掉不影响其它文件加载。"""
    services: dict[str, dict] = {}
    errors: list[str] = []
    if not SERVICES_DIR.is_dir():
        return services, errors
    for path in sorted(SERVICES_DIR.glob("*.toml")):
        try:
            with path.open("rb") as f:
                data = tomllib.load(f)
        except Exception as e:  # noqa: BLE001 - 用户手写文件，报清楚就行
            errors.append(f"{path.name}: TOML 解析失败 — {e}")
            continue
        name = str(data.get("name") or path.stem)
        kind = str(data.get("kind") or "proc")
        if kind not in REQUIRED:
            errors.append(f"{path.name}: kind 必须是 {' / '.join(REQUIRED)}（现在是 {kind!r}）")
            continue
        missing = [k for k in REQUIRED[kind] if not data.get(k)]
        if missing:
            errors.append(f"{path.name}: 缺少字段 {', '.join(missing)}")
            continue
        if name in services:
            errors.append(f"{path.name}: 服务名 {name!r} 与 {services[name]['_path']} 重复")
            continue
        if "port" in data and not isinstance(data["port"], int):
            errors.append(f"{path.name}: port 必须是整数")
            continue
        if "order" in data and not isinstance(data["order"], int):
            errors.append(f"{path.name}: order 必须是整数（拖动排序时自动写入）")
            continue
        data.setdefault("description", "")
        data.setdefault("autostart", False)
        data.setdefault("archived", False)
        data["name"] = name
        data["kind"] = kind
        data["_path"] = str(path)
        services[name] = data
    return services, errors


def get_service(services, name):
    try:
        return services[name]
    except KeyError:
        known = ", ".join(sorted(services)) or "（无）"
        raise LsvError(f"没有登记名为 {name!r} 的服务。已登记：{known}")


# 拖动排序写在 toml 的 order 字段里；没写过的排在最后、按名字兜底。
ORDER_LAST = float("inf")


def service_sort_key(name: str, svc: dict):
    order = svc.get("order")
    return (order if isinstance(order, int) else ORDER_LAST, name)


def group_sort_key(group: dict):
    order = group.get("order")
    return (order if isinstance(order, int) else ORDER_LAST, group["name"])


def group_children(groups: dict, parent: str | None) -> list[dict]:
    """某个组下面的子组；顶层就是 parent 为空的那批。"""
    kids = [g for g in groups.values() if (g.get("parent") or None) == parent]
    return sorted(kids, key=group_sort_key)


def group_members(groups: dict, group: dict) -> list[str]:
    """整棵子树的成员：子组在前，自己的成员在后（启动顺序）。"""
    names: list[str] = []
    for child in group_children(groups, group["name"]):
        names.extend(group_members(groups, child))
    names.extend(group["members"])
    return names


def service_fields(svc: dict) -> dict:
    """去掉 _path 这类内部字段，剩下的就是要写回 TOML 的内容。"""
    return {k: v for k, v in svc.items() if not k.startswith("_")}


def save_service(svc: dict, **changes) -> None:
    """改几个字段后写回服务原来的 TOML 文件。"""
    fields = service_fields(svc)
    fields.update(changes)
    Path(svc["_path"]).write_text(render_toml(fields))


def registered_ports(services: dict) -> dict[int, str]:
    """{端口: 服务名}，只含设了端口的服务。"""
    return {s["port"]: n for n, s in services.items() if s.get("port")}


# ---------------------------------------------------------------- 服务组
#
# 组是「要用就得一起起来」的一组服务。定义在 groups/<组名>.toml，
# members 的顺序就是启动顺序（停止时反过来），所以数据库可以排在应用前面。
# 一个服务最多属于一个组，避免「停 A 组把 B 组的数据库也停了」。

def _validate_group_parents(groups: dict, errors: list[str]) -> None:
    """parent 必须指向存在的组，而且不能成环。坏掉的组直接丢弃。

    等所有组都加载完再校验，子组文件排在父组前面也没关系。
    """
    while True:
        changed = False
        for name in list(groups):
            parent = groups[name].get("parent")
            if parent is None:
                continue
            if not isinstance(parent, str) or not parent:
                errors.append(f"{groups[name]['_path']}: parent 必须是组名字符串")
                del groups[name]
                changed = True
            elif parent not in groups:
                errors.append(
                    f"{groups[name]['_path']}: parent {parent!r} 不存在"
                )
                del groups[name]
                changed = True
            elif parent == name:
                errors.append(f"{groups[name]['_path']}: parent 不能是自己")
                del groups[name]
                changed = True
        if not changed:
            break

    while True:
        cycle = None
        for name in list(groups):
            seen = [name]
            cur = groups[name].get("parent")
            while cur in groups and cur not in seen:
                seen.append(cur)
                cur = groups[cur].get("parent")
            if cur in seen:
                cycle = seen
                break
        if cycle is None:
            break
        chain = " → ".join(cycle + [groups[cycle[-1]].get("parent")])
        errors.append(
            f"{groups[cycle[0]]['_path']}: parent 形成了环：{chain}"
        )
        for member in cycle:
            groups.pop(member, None)


def load_groups(services: dict):
    """返回 (groups, errors)。坏掉的组不影响其它组加载。"""
    groups: dict[str, dict] = {}
    errors: list[str] = []
    if not GROUPS_DIR.is_dir():
        return groups, errors
    for path in sorted(GROUPS_DIR.glob("*.toml")):
        try:
            with path.open("rb") as f:
                data = tomllib.load(f)
        except Exception as e:  # noqa: BLE001 - 用户手写文件，报清楚就行
            errors.append(f"{path.name}: TOML 解析失败 — {e}")
            continue

        name = str(data.get("name") or path.stem)
        members = data.get("members")
        if (not isinstance(members, list) or not members
                or not all(isinstance(m, str) and m for m in members)):
            errors.append(f"{path.name}: members 必须是非空的服务名列表")
            continue
        if len(set(members)) != len(members):
            errors.append(f"{path.name}: members 里有重复的服务")
            continue

        unknown = [m for m in members if m not in services]
        if unknown:
            errors.append(f"{path.name}: 成员没有登记：{', '.join(unknown)}")
            continue
        if name in groups:
            errors.append(f"{path.name}: 组名 {name!r} 与 {groups[name]['_path']} 重复")
            continue

        shared = [(other_name, m) for other_name, other in groups.items()
                  for m in members if m in other["members"]]
        if shared:
            other_name, member = shared[0]
            errors.append(
                f"{path.name}: 服务 {member!r} 已经属于组 {other_name!r}，"
                "一个服务最多只能属于一个组"
            )
            continue

        entry = data.get("entry")
        if entry is not None and entry not in members:
            errors.append(f"{path.name}: entry {entry!r} 不在 members 里")
            continue
        if "order" in data and not isinstance(data["order"], int):
            errors.append(f"{path.name}: order 必须是整数（拖动排序时自动写入）")
            continue

        data.setdefault("description", "")
        data["name"] = name
        data["members"] = members
        data["_path"] = str(path)
        groups[name] = data
    _validate_group_parents(groups, errors)
    return groups, errors


def get_group(groups: dict, name: str) -> dict:
    try:
        return groups[name]
    except KeyError:
        known = ", ".join(sorted(groups)) or "（无）"
        raise LsvError(f"没有登记名为 {name!r} 的服务组。已登记：{known}")


def group_name_map(groups: dict) -> dict[str, str]:
    """{服务名: 组名}，给列表和详情补上所属组。"""
    return {m: gname for gname, g in groups.items() for m in g["members"]}


def group_entry(group: dict, services: dict, groups: dict | None = None) -> str | None:
    """组的入口服务：显式 entry，否则取最后一个有界面的成员。"""
    if group.get("entry"):
        return group["entry"]
    members = group_members(groups, group) if groups is not None else group["members"]
    for member in reversed(members):
        svc = services.get(member) or {}
        if svc.get("url") or svc.get("open"):
            return member
    return None


def load_config() -> dict:
    """读 config.toml；不存在或解析失败都当作空配置。"""
    cfg = ROOT / "config.toml"
    try:
        with cfg.open("rb") as f:
            return tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def ignore_ports() -> set[int]:
    try:
        return {int(p) for p in load_config().get("doctor", {}).get("ignore_ports", [])}
    except (TypeError, ValueError):
        return set()


# ---------------------------------------------------------------- 端口池

DEFAULT_POOL_SPEC = "20000-20099"


def port_pool() -> list[int]:
    """config.toml 里的 [ports] pool，支持 "20000-20099" 或 [20000, 20003]。"""
    spec = load_config().get("ports", {}).get("pool", DEFAULT_POOL_SPEC)
    if isinstance(spec, list):
        return [int(p) for p in spec]
    m = re.fullmatch(r"\s*(\d+)\s*-\s*(\d+)\s*", str(spec))
    if m:
        return list(range(int(m.group(1)), int(m.group(2)) + 1))
    return [int(x) for x in re.findall(r"\d+", str(spec))]


def alloc_port(services: dict) -> int:
    """按表格顺序取第一个既没被登记、也没人监听的端口。"""
    taken = set(registered_ports(services))
    live = set(port_map())
    for p in port_pool():
        if p not in taken and p not in live:
            return p
    raise LsvError("端口池已用尽，请扩大 config.toml 里的 [ports] pool")


# ---------------------------------------------------------------- 进程与端口

def pidfile(name: str) -> Path:
    return STATE_DIR / f"{name}.pid"


def read_pid(name: str):
    p = pidfile(name)
    try:
        return int(p.read_text().strip())
    except (FileNotFoundError, ValueError):
        return None


def write_pid(name: str, pid: int) -> None:
    ensure_dirs()
    pidfile(name).write_text(str(pid))


def clear_pid(name: str) -> None:
    pidfile(name).unlink(missing_ok=True)


def pid_alive(pid: int) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return Path(f"/proc/{pid}").exists()


def proc_name(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/comm").read_text().strip()
    except OSError:
        return "?"


def port_map() -> dict[int, dict]:
    """{端口: {pid, proc}}，无权限查看时 pid 为 None。"""
    try:
        out = run(["ss", "-tlnp"], capture=True, check=False, timeout=10).stdout
    except LsvError:
        return {}
    ports: dict[int, dict] = {}
    for line in (out or "").splitlines()[1:]:
        m = re.search(r":(\d+)\s", line)
        if not m:
            continue
        port = int(m.group(1))
        pm = re.search(r'users:\(\("([^"]+)",pid=(\d+)', line)
        entry = (
            {"pid": int(pm.group(2)), "proc": pm.group(1)}
            if pm
            else {"pid": None, "proc": None}
        )
        ports.setdefault(port, entry)
    return ports


# ---------------------------------------------------------------- 状态

def unit_name(name: str) -> str:
    return f"{UNIT_PREFIX}{name}.service"


def unit_path(name: str) -> Path:
    return UNIT_DIR / unit_name(name)


def uses_systemd(name: str) -> bool:
    return unit_path(name).exists()


def missing_dir(svc: dict) -> str | None:
    """proc 服务登记的工作目录不存在时返回它，否则 None。

    项目被移动、改名或删掉后，注册表里的 dir 就成了死路径：服务既起不来，
    重新扫描又会因为「同名」被当成已登记而跳过。所有相关判断都走这里。
    """
    if svc.get("kind", "proc") != "proc" or not svc.get("dir"):
        return None
    try:
        p = Path(svc["dir"]).expanduser()
    except (OSError, RuntimeError):
        return str(svc["dir"])
    return None if p.is_dir() else str(p)


def human_dur(seconds: float) -> str:
    s = max(0, int(seconds))
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    if d:
        return f"{d}d{h}h"
    if h:
        return f"{h}h{m}m"
    if m:
        return f"{m}m{s}s"
    return f"{s}s"


def _docker_running(services: dict) -> dict[str, bool]:
    """一次 docker inspect 查完所有 docker 服务，别一个个起进程。"""
    containers = sorted({s["container"] for s in services.values()
                         if s.get("kind") == "docker" and s.get("container")})
    if not containers:
        return {}
    try:
        r = run(["docker", "inspect", "-f", "{{.Name}} {{.State.Running}}",
                 *containers], capture=True, check=False)
    except LsvError:
        return {}
    states = {}
    for line in (r.stdout or "").splitlines():
        name, _, flag = line.rpartition(" ")
        if name:
            states[name.lstrip("/")] = flag.strip() == "true"
    return states


def _compose_running(services: dict) -> dict[tuple[str, str], dict]:
    """按 compose 文件批量查容器状态：一个文件只起一次 docker compose。"""
    files: dict[str, set[str]] = {}
    for svc in services.values():
        if svc.get("kind") == "compose" and svc.get("file"):
            cfile = str(Path(svc["file"]).expanduser())
            files.setdefault(cfile, set()).add(svc["service"])
    out: dict[tuple[str, str], dict] = {}
    for cfile, wanted in files.items():
        try:
            r = run(["docker", "compose", "-f", cfile, "ps", "-a",
                     "--format", "json"], capture=True, check=False)
        except LsvError:
            continue
        text = (r.stdout or "").strip()
        if not text:
            continue
        try:
            items = (json.loads(text) if text.startswith("[") else
                     [json.loads(line) for line in text.splitlines() if line.strip()])
        except json.JSONDecodeError:
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            name = item.get("Service")
            if name not in wanted:
                continue
            out[(cfile, name)] = {
                "running": item.get("State") == "running",
                "id": str(item.get("ID") or "")[:12],
            }
    return out


def status_resolver(services: dict, ports: dict | None = None):
    """返回 name -> status 的查询函数：状态只算一次，docker / compose 批量取。"""
    ports = port_map() if ports is None else ports
    docker = _docker_running(services)
    compose = _compose_running(services)
    cache: dict[str, dict] = {}

    def get(name: str) -> dict:
        if name not in cache:
            cache[name] = service_status(
                services[name], ports, services,
                docker_running=docker, compose_running=compose,
            )
        return cache[name]

    return get


def service_status(svc: dict, ports: dict | None = None, registry: dict | None = None,
                   *, docker_running: dict | None = None,
                   compose_running: dict | None = None) -> dict:
    name = svc["name"]
    ports = port_map() if ports is None else ports

    if svc["kind"] == "docker":
        if docker_running is not None:
            if svc["container"] not in docker_running:
                return {"state": "missing", "via": "docker", "pid": None,
                        "detail": f"容器 {svc['container']} 不存在"}
            running = docker_running[svc["container"]]
            return {"state": "running" if running else "stopped", "via": "docker",
                    "pid": None, "detail": svc["container"]}
        r = run(
            ["docker", "inspect", "-f", "{{.State.Running}}", svc["container"]],
            capture=True,
            check=False,
        )
        if r.returncode != 0:
            return {"state": "missing", "via": "docker", "pid": None,
                    "detail": f"容器 {svc['container']} 不存在"}
        running = r.stdout.strip() == "true"
        return {"state": "running" if running else "stopped", "via": "docker",
                "pid": None, "detail": svc["container"]}

    if svc["kind"] == "compose":
        cfile = Path(svc["file"]).expanduser()
        if not cfile.exists():
            return {"state": "missing", "via": "compose", "pid": None,
                    "detail": f"compose 文件不存在：{cfile}"}
        if compose_running is not None:
            item = compose_running.get((str(cfile), svc["service"]))
            if item is None:
                return {"state": "stopped", "via": "compose", "pid": None,
                        "detail": "容器尚未创建"}
            detail = f"容器 {item['id']}" if item["id"] else "容器已创建"
            return {"state": "running" if item["running"] else "stopped",
                    "via": "compose", "pid": None, "detail": detail}
        r = run(["docker", "compose", "-f", str(cfile), "ps", "-q", svc["service"]],
                capture=True, check=False)
        ids = [x for x in (r.stdout or "").split() if x]
        if not ids:
            return {"state": "stopped", "via": "compose", "pid": None,
                    "detail": "容器尚未创建"}
        insp = run(["docker", "inspect", "-f", "{{.State.Running}}", ids[0]],
                   capture=True, check=False)
        running = insp.stdout.strip() == "true"
        return {"state": "running" if running else "stopped", "via": "compose",
                "pid": None, "detail": f"容器 {ids[0][:12]}"}

    if uses_systemd(name):
        r = run(["systemctl", "--user", "is-active", unit_name(name)],
                capture=True, check=False)
        st = r.stdout.strip() or "inactive"
        return {"state": "running" if st == "active" else "stopped",
                "via": "systemd", "pid": None, "detail": st}

    pid = read_pid(name)
    if pid and pid_alive(pid):
        up = time.time() - pidfile(name).stat().st_mtime
        return {"state": "running", "via": "pidfile", "pid": pid, "uptime": up}

    port = svc.get("port")
    if port and (o := ports.get(port)) and o.get("pid"):
        owner_pid = o["pid"]
        # 端口可能属于另一个已登记的服务；那种情况不是「本服务在运行」
        rival = None
        for other_name, other in (registry or {}).items():
            if other_name == name or other.get("port") != port:
                continue
            other_pid = read_pid(other_name)
            if other_pid and other_pid == owner_pid and pid_alive(other_pid):
                rival = other_name
                break
        if rival:
            return {"state": "conflict", "via": "port", "pid": owner_pid,
                    "detail": f"端口 {port} 实际由 {rival}（pid {owner_pid}）占用"}
        return {"state": "running", "via": "port", "pid": owner_pid,
                "detail": f"{o['proc']} 监听 {port}"}
    if pid:
        return {"state": "dead", "via": "pidfile", "pid": pid,
                "detail": "pid 文件残留，进程已不在"}
    gone = missing_dir(svc)
    if gone:
        return {"state": "missing", "via": None, "pid": None,
                "detail": f"工作目录不存在：{gone}"}
    return {"state": "stopped", "via": None, "pid": None}


STATE_LABEL = {
    "running": lambda s: ok(f"running{s}"),
    "stopped": lambda s: dim("stopped"),
    "dead": lambda s: warn("dead"),
    "conflict": lambda s: bad("conflict"),
    "missing": lambda s: bad("missing"),
}


def state_cell(status: dict) -> str:
    state = status["state"]
    suffix = f" {human_dur(status['uptime'])}" if status.get("uptime") else ""
    fn = STATE_LABEL.get(state, lambda s: state)
    return fn(suffix)


# ---------------------------------------------------------------- 动作

def _fill_port(svc: dict, key: str, label: str) -> str:
    """把 svc[key] 里的 {port} 换成实际分配的端口。

    占位符没被替换就直接交给 shell 的话，服务会以
    『argument port: invalid int value: {port}』这种费解的方式退出，
    所以这里主动报错。
    """
    text = svc.get(key) or ""
    if "{port}" not in text:
        return text
    port = svc.get("port")
    if not port:
        raise LsvError(
            f"{svc.get('name', '?')} 的{label}里有 {{port}}，但没有设置 port"
        )
    return text.replace("{port}", str(port))


def render_cmd(svc: dict) -> str:
    return _fill_port(svc, "cmd", "启动命令")


def render_url(svc: dict) -> str | None:
    """把 url 里的 {port} 换成实际分配的端口。

    原样留着 {port} 的地址浏览器认不出来，点开只会得到一个
    about:blank#blocked 的空白页（Chromium 对非法 popup URL 的替换），
    所以对外输出地址时一律走这里。
    """
    url = svc.get("url")
    if not url:
        return None
    if "{port}" not in url:
        return url
    port = svc.get("port")
    if not port:
        return None
    return url.replace("{port}", str(port))


def render_open(svc: dict) -> str:
    """open 命令和 cmd 一样支持 {port} 占位（桌面应用一般用不到）。"""
    return _fill_port(svc, "open", " open 命令")


def url_opener(url: str) -> str:
    """没配 open 的 Web 服务，用系统里能用的 opener 打开地址。

    优先级：$LSV_BROWSER（测试或自定义用）→ wslview → xdg-open →
    WSL 的 explorer.exe（交给 Windows 默认浏览器）→ gio → sensible-browser。
    """
    browser = (os.environ.get("LSV_BROWSER") or "").strip()
    if browser:
        return f"{browser} {shlex.quote(url)}"
    for exe, prefix in (("wslview", ""), ("xdg-open", ""),
                        ("/mnt/c/Windows/explorer.exe", ""),
                        ("gio", "open "), ("sensible-browser", "")):
        found = exe if os.path.isabs(exe) else shutil.which(exe)
        if found and Path(found).exists():
            return f"{shlex.quote(found)} {prefix}{shlex.quote(url)}"
    raise LsvError(
        "找不到能打开网页的程序；设 $LSV_BROWSER（如 LSV_BROWSER=xdg-open）再试"
    )


def log_path(name: str) -> Path:
    return LOGS_DIR / f"{name}.log"


def spawn_logged(name: str, action: str, cmd: str, workdir: Path) -> subprocess.Popen:
    """经 bash -lc 在后台跑 cmd，输出追加到 logs/<name>.log，并写一行分隔标记。"""
    ensure_dirs()
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    with log_path(name).open("ab") as fh:
        fh.write(f"\n===== {stamp} {action}: {cmd} =====\n".encode())
        return subprocess.Popen(
            ["bash", "-lc", cmd],
            cwd=str(workdir),
            stdin=subprocess.DEVNULL,
            stdout=fh,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )


def start_service(svc: dict, services: dict | None = None) -> None:
    name = svc["name"]
    ports = port_map()
    st = service_status(svc, ports, services)
    if st["state"] == "running":
        raise LsvError(f"{name} 已在运行（pid {st.get('pid') or '-'}，via {st.get('via')}）")
    if st["state"] == "conflict":
        raise LsvError(f"{name} 无法启动：{st.get('detail')}")

    port = svc.get("port")
    if port and (owner := ports.get(port)):
        pid = owner.get("pid")
        raise LsvError(
            f"{name} 的端口 {port} 已被 {owner.get('proc') or '未知进程'}"
            f"（pid {pid or '-'}）占用，未启动"
        )

    if uses_systemd(name):
        run(["systemctl", "--user", "start", unit_name(name)])
        print(f"{ok('started')} {name}（systemd）")
        return

    if svc["kind"] == "compose":
        cfile = Path(svc["file"]).expanduser()
        if not cfile.exists():
            raise LsvError(f"compose 文件不存在：{cfile}")
        run(["docker", "compose", "-f", str(cfile), "up", "-d", svc["service"]])
        print(f"{ok('started')} {name}（compose: {svc['service']}）")
        return

    if svc["kind"] == "docker":
        container = svc["container"]
        exists = run(["docker", "inspect", container], capture=True, check=False).returncode == 0
        if not exists:
            spec = svc.get("run")
            if not spec:
                raise LsvError(
                    f"容器 {container} 不存在，且服务定义里没有 run 字段可供创建"
                )
            run(["docker", "run", "-d", "--name", container, *shlex.split(spec)])
        else:
            run(["docker", "start", container])
        print(f"{ok('started')} {name}（docker: {container}）")
        return

    workdir = Path(svc["dir"]).expanduser()
    if not workdir.is_dir():
        raise LsvError(
            f"{name} 的工作目录不存在：{workdir}\n"
            f"  项目可能被移动或改名了。重新扫描新位置即可更新登记：\n"
            f"    lsv discover <新的父目录> --write\n"
            f"  或手动改：lsv edit {name}"
        )
    log = log_path(name)
    proc = spawn_logged(name, "start", render_cmd(svc), workdir)
    write_pid(name, proc.pid)
    time.sleep(1.0)
    if (code := proc.poll()) is not None:
        clear_pid(name)
        raise LsvError(
            f"{name} 启动后立即退出（exit {code}）。日志末尾：\n{tail_text(log, 15)}"
        )
    print(f"{ok('started')} {name}（pid {proc.pid}，日志 logs/{name}.log）")
    if port:
        time.sleep(0.7)
        if port not in port_map():
            print(warn(f"  提示：端口 {port} 暂时还没监听，可能仍在启动"))


def stop_service(svc: dict, *, quiet: bool = False, services: dict | None = None) -> None:
    name = svc["name"]

    if uses_systemd(name):
        run(["systemctl", "--user", "stop", unit_name(name)])
        print(f"{ok('stopped')} {name}（systemd）")
        return

    if svc["kind"] == "compose":
        st = service_status(svc, registry=services)
        if st["state"] != "running":
            if not quiet:
                print(f"{name} 本来就没在运行")
            return
        run(["docker", "compose", "-f", str(Path(svc["file"]).expanduser()),
             "stop", svc["service"]])
        print(f"{ok('stopped')} {name}（compose）")
        return

    if svc["kind"] == "docker":
        st = service_status(svc)
        if st["state"] != "running":
            if not quiet:
                print(f"{name} 本来就没在运行")
            return
        run(["docker", "stop", svc["container"]])
        print(f"{ok('stopped')} {name}（docker）")
        return

    st = service_status(svc, registry=services)
    if st["state"] == "conflict":
        raise LsvError(f"{name} 未停止：{st.get('detail')}，请先停那个服务")

    pid = read_pid(name)
    via = "pidfile"
    if not (pid and pid_alive(pid)):
        port = svc.get("port")
        owner = port_map().get(port) if port else None
        pid = owner.get("pid") if owner else None
        via = "port"
    if not (pid and pid_alive(pid)):
        clear_pid(name)
        if not quiet:
            print(f"{name} 本来就没在运行")
        return

    try:
        if via == "pidfile":
            os.killpg(pid, signal.SIGTERM)
        else:
            os.kill(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass

    deadline = time.time() + STOP_TIMEOUT
    while time.time() < deadline and pid_alive(pid):
        time.sleep(0.2)

    if pid_alive(pid):
        print(warn(f"  {name}(pid {pid}) 未响应 SIGTERM，发送 SIGKILL"))
        for killer in (
            (lambda: os.killpg(pid, signal.SIGKILL)) if via == "pidfile"
            else (lambda: os.kill(pid, signal.SIGKILL)),
            lambda: os.kill(pid, signal.SIGKILL),
        ):
            try:
                killer()
                break
            except (ProcessLookupError, PermissionError):
                continue
        time.sleep(0.3)

    clear_pid(name)
    print(f"{ok('stopped')} {name}（pid {pid}，via {via}）")


def restart_service(svc: dict, services: dict | None = None) -> None:
    stop_service(svc, quiet=True, services=services)
    time.sleep(0.4)
    start_service(svc, services)


def tail_text(path: Path, n: int) -> str:
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return "（无日志）"
    return "\n".join(lines[-n:]) or "（日志为空）"


def open_service(svc: dict, services: dict | None = None) -> bool:
    """统一的「打开」：没在跑就先按注册表启动，再把界面亮出来。

    两种服务一套动作：
      * 桌面应用（有 open 字段）——执行 open 命令把窗口提到前面；
        单实例的应用（如 cc-switch）第二次执行只会聚焦，不会开第二个。
      * Web 服务（有 url）——交给系统浏览器打开地址。
    都没有的服务没有可打开的界面，直接报错。
    返回是否顺带启动了服务。
    """
    name = svc["name"]
    opener = (svc.get("open") or "").strip()
    url = render_url(svc)
    if not opener and not url:
        raise LsvError(
            f"{name} 既没有 open 命令也没有可用地址，没有能打开的界面"
        )
    cmd = render_open(svc) if opener else url_opener(url)

    started = False
    if service_status(svc, registry=services)["state"] != "running":
        start_service(svc, services)
        started = True

    workdir = Path(svc.get("dir") or Path.home()).expanduser()
    if not workdir.is_dir():
        workdir = Path.home()
    proc = spawn_logged(name, "open", cmd, workdir)
    target = url if not opener else name
    print(f"{ok('opened')} {target}（pid {proc.pid}）")
    time.sleep(0.3)
    # 桌面应用的启动器会留着进程；浏览器 opener 经常立刻返回，
    # 而且 explorer.exe 正常也返回 1，所以只对 open 命令报异常退出码。
    if opener and (code := proc.poll()) not in (None, 0):
        print(warn(f"  open 命令退出码 {code}，见 logs/{name}.log"))
    return started


# ---------------------------------------------------------------- 组动作

def group_status(group: dict, services: dict, ports: dict | None = None,
                 groups: dict | None = None, status_of=None) -> dict:
    """整组状态：子组和自身成员全部运行才算 running，部分运行是 partial。

    status_of 是 status_resolver 返回的查询函数；给了就复用同一份状态，
    避免父组和子组把成员重复查一遍。
    """
    if status_of is None:
        ports = port_map() if ports is None else ports
        status_of = lambda m: service_status(services[m], ports, services)
    members = group_members(groups, group) if groups is not None else group["members"]
    states = {m: status_of(m)["state"] for m in members}
    running = [m for m, s in states.items() if s == "running"]
    if not running:
        state = "stopped"
    elif len(running) == len(members):
        state = "running"
    else:
        state = "partial"
    return {
        "state": state,
        "running": len(running),
        "total": len(members),
        "states": states,
    }


def group_state_cell(st: dict) -> str:
    if st["state"] == "partial":
        return warn(f"partial {st['running']}/{st['total']}")
    suffix = f" {st['running']}/{st['total']}" if st["state"] == "running" else ""
    return STATE_LABEL[st["state"]](suffix)


def wait_listening(port: int, timeout: float) -> bool:
    """等端口开始监听。组的启动顺序靠它：数据库先就绪，应用再起。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if port in port_map():
            return True
        time.sleep(0.25)
    return False


def start_group(group: dict, services: dict, *, wait: bool = True,
                groups: dict | None = None) -> dict:
    """按成员的顺序逐个启动，已经在跑的跳过。

    有子组时先起子组（子组按自己的成员顺序），再起自己的成员。
    等待每个带端口的成员真正监听，再启动下一个，避免应用比数据库先起来。
    """
    started, skipped, failed = [], [], []
    members = group_members(groups, group) if groups is not None else group["members"]
    for member in members:
        svc = services[member]
        st = service_status(svc, registry=services)
        if st["state"] == "running":
            print(dim(f"{member} 已在运行"))
            skipped.append(member)
            continue
        try:
            start_service(svc, services)
        except LsvError as e:
            print(bad(f"{member}: {e}"))
            failed.append(member)
            continue
        started.append(member)
        port = svc.get("port")
        if wait and port and not wait_listening(port, 30.0):
            print(warn(f"  {member}: 端口 {port} 还没就绪，继续启动后面的成员"))
    return {"started": started, "skipped": skipped, "failed": failed}


def stop_group(group: dict, services: dict, *,
               groups: dict | None = None) -> dict:
    """按启动的逆序停止，先停应用再停数据库；子组最后停。"""
    stopped, skipped, failed = [], [], []
    members = group_members(groups, group) if groups is not None else group["members"]
    for member in reversed(members):
        svc = services[member]
        if service_status(svc, registry=services)["state"] != "running":
            skipped.append(member)
            continue
        try:
            stop_service(svc, services=services, quiet=True)
        except LsvError as e:
            print(bad(f"{member}: {e}"))
            failed.append(member)
            continue
        stopped.append(member)
    if not stopped and not failed:
        print(dim(f"{group['name']} 的成员都没在运行"))
    return {"stopped": stopped, "skipped": skipped, "failed": failed}


def restart_group(group: dict, services: dict, *,
                  groups: dict | None = None) -> dict:
    stop_group(group, services, groups=groups)
    time.sleep(0.4)
    return start_group(group, services, groups=groups)


def open_group(group: dict, services: dict, *,
               groups: dict | None = None) -> dict:
    """先把整组拉起来，再打开入口服务。"""
    entry = group_entry(group, services, groups=groups)
    if not entry:
        raise LsvError(
            f"组 {group['name']!r} 没有可打开的入口："
            "给成员配 url / open，或在组定义里设 entry"
        )
    res = start_group(group, services, groups=groups)
    svc = services[entry]
    if service_status(svc, registry=services)["state"] != "running":
        raise LsvError(f"入口 {entry} 没有启动成功，未打开")
    if svc.get("port") and not wait_listening(svc["port"], 10.0):
        print(warn(f"  入口 {entry} 的端口还没就绪，仍尝试打开"))
    open_service(svc, services)
    return res


# ---------------------------------------------------------------- 输出

def print_table(services: dict, ports: dict, *, show_archived: bool = False,
                groups: dict | None = None, status_of=None) -> int:
    """打印状态表，返回其中在运行的服务数。"""
    group_of = group_name_map(groups or {})
    rows = []
    running = 0
    for name in sorted(services):
        svc = services[name]
        if svc.get("archived") and not show_archived:
            continue
        st = status_of(name) if status_of else service_status(svc, ports, services)
        running += st["state"] == "running"
        label = name + (dim("（归档）") if svc.get("archived") else "")
        row = [label]
        if groups:
            row.append(group_of.get(name) or "-")
        row += [
            state_cell(st),
            str(svc.get("port") or "-"),
            str(st.get("pid") or "-"),
            st.get("via") or "-",
            str(svc.get("dir") or svc.get("container") or "-"),
        ]
        rows.append(row)
    headers = ["NAME"] + (["GROUP"] if groups else []) + [
        "STATE", "PORT", "PID", "VIA", "WHERE"]
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], visible_len(cell))

    def pad(cell: str, width: int) -> str:
        return cell + " " * max(0, width - visible_len(cell))

    print(bold("  ".join(pad(h, widths[i]) for i, h in enumerate(headers)).rstrip()))
    for row in rows:
        print("  ".join(
            pad(cell, widths[i]) if i < len(row) - 1 else cell
            for i, cell in enumerate(row)
        ).rstrip())
    return running


# ---------------------------------------------------------------- systemd

def systemd_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")


def unit_content(svc: dict) -> str:
    name = svc["name"]
    desc = svc.get("description") or name
    if svc["kind"] in ("docker", "compose"):
        docker = shutil.which("docker") or "/usr/bin/docker"
        if svc["kind"] == "docker":
            start = f"{docker} start {svc['container']}"
            stop = f"{docker} stop {svc['container']}"
            timeout = 120
        else:
            base = f"{docker} compose -f {svc['file']}"
            start = f"{base} up -d {svc['service']}"
            stop = f"{base} stop {svc['service']}"
            timeout = 180
        return f"""[Unit]
Description=lsv: {desc}
After=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStartPre=/bin/bash -c 'for i in $(seq 30); do {docker} info >/dev/null 2>&1 && exit 0; sleep 1; done; exit 1'
ExecStart={start}
ExecStop={stop}
TimeoutStartSec={timeout}

[Install]
WantedBy=default.target
"""
    cmd = systemd_escape(render_cmd(svc))
    workdir = svc["dir"]
    return f"""[Unit]
Description=lsv: {desc}
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory={workdir}
ExecStart=/bin/bash -lc "{cmd}"
Restart=on-failure
RestartSec=5
KillMode=mixed

[Install]
WantedBy=default.target
"""


# ---------------------------------------------------------------- 子命令

def cmd_list(args, services) -> int:
    if not services:
        print("还没有登记任何服务。用 `lsv add <名字> --dir <目录> --cmd '<命令>' --port <端口>` 添加。")
        return 0
    groups, group_errors = load_groups(services)
    ports = port_map()
    status_of = status_resolver(services, ports)
    group_of = group_name_map(groups)
    if args.json:
        out = {}
        for name, svc in sorted(services.items()):
            st = status_of(name)
            row = {k: v for k, v in svc.items() if not k.startswith("_")}
            row["url"] = render_url(svc)
            row["group"] = group_of.get(name)
            row.update({"state": st["state"], "via": st.get("via"),
                        "pid": st.get("pid")})
            out[name] = row
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    running = print_table(services, ports, show_archived=args.all, groups=groups,
                          status_of=status_of)
    for e in group_errors:
        print(bad(f"服务组错误: {e}"), file=sys.stderr)
    archived = [n for n, s in services.items() if s.get("archived")]
    shown = len(services) if args.all else len(services) - len(archived)
    if shown == 0:
        print(dim(f"\n{len(archived)} 个服务都已归档，`lsv list --all` 查看。"))
        return 0
    tail = ""
    if archived and not args.all:
        tail = f"；另有 {len(archived)} 个已归档，`--all` 查看"
    group_tail = f"；{len(groups)} 个服务组，`lsv group` 查看" if groups else ""
    print(dim(f"\n{shown} 个服务，{running} 个在运行{tail}{group_tail}"))
    return 0


def cmd_status(args, services) -> int:
    groups, _ = load_groups(services)
    group_of = group_name_map(groups)
    ports = port_map()
    status_of = status_resolver(services, ports)
    names = [args.name] if args.name else sorted(services)
    if not names:
        print("还没有登记任何服务。")
        return 0
    for name in names:
        svc = get_service(services, name)
        st = status_of(name)
        print(bold(name) + "  " + state_cell(st))
        if group_of.get(name):
            print(f"  {'组':4} {group_of[name]}")
        for label, key in (("说明", "description"), ("类型", "kind"),
                           ("目录", "dir"), ("容器", "container"),
                           ("命令", "cmd"), ("端口", "port"), ("地址", "url"),
                           ("打开", "open")):
            val = render_url(svc) if key == "url" else svc.get(key)
            if val:
                print(f"  {label:4} {val}")
        if st.get("pid"):
            print(f"  {'PID':4} {st['pid']}")
        if st.get("via"):
            print(f"  {'来源':4} {st['via']}")
        if st.get("detail"):
            print(f"  {'补充':4} {st['detail']}")
        if svc.get("archived"):
            print(f"  {'归档':4} 是（默认不在首页显示，可显式启动）")
        print(f"  {'定义':4} {svc['_path']}")
        if args.name is None and name != names[-1]:
            print()
    return 0


def _bulk_targets(args, services, *, include_archived: bool = True) -> list[str]:
    """批量命令的目标：显式名字 > --all > autostart 的服务。

    显式点名的服务总是可以操作（归档服务也能手动启动）；
    批量启动 / 重启 / 启用默认跳过归档服务，归档的也不会被 autostart 带起来。
    """
    names = getattr(args, "names", None)
    if names:
        for n in names:
            get_service(services, n)
        return names
    if getattr(args, "all", False):
        if include_archived:
            return sorted(services)
        return sorted(n for n, s in services.items() if not s.get("archived"))
    auto = sorted(n for n, s in services.items()
                  if s.get("autostart") and not s.get("archived"))
    if not auto:
        raise LsvError("没有标 autostart 的服务，请指定名字或用 --all")
    return auto


def cmd_start(args, services) -> int:
    targets = _bulk_targets(args, services, include_archived=False)
    rc = 0
    for name in targets:
        svc = services[name]
        st = service_status(svc, registry=services)
        if st["state"] == "running":
            print(dim(f"{name} 已在运行"))
            continue
        try:
            start_service(svc, services)
        except LsvError as e:
            print(bad(f"{name}: {e}"))
            rc = 1
    return rc


def cmd_stop(args, services) -> int:
    targets = _bulk_targets(args, services)
    rc = 0
    for name in targets:
        try:
            stop_service(services[name], services=services, quiet=len(targets) > 1)
        except LsvError as e:
            print(bad(f"{name}: {e}"))
            rc = 1
    return rc


def cmd_restart(args, services) -> int:
    targets = _bulk_targets(args, services, include_archived=False)
    rc = 0
    for name in targets:
        try:
            restart_service(services[name], services)
        except LsvError as e:
            print(bad(f"{name}: {e}"))
            rc = 1
    return rc


def cmd_open(args, services) -> int:
    svc = get_service(services, args.name)
    open_service(svc, services)
    return 0


def cmd_logs(args, services) -> int:
    name = args.name
    if name in services and uses_systemd(name):
        cmd = ["journalctl", "--user", "-u", unit_name(name), "-n", str(args.lines)]
        if args.follow:
            cmd.append("-f")
        os.execvp(cmd[0], cmd)

    path = LOGS_DIR / f"{name}.log"
    if not path.exists():
        if name not in services:
            get_service(services, name)  # 抛出统一的「未登记」错误
        raise LsvError(f"{name} 还没有日志文件（可能从没启动过）")
    cmd = ["tail", "-n", str(args.lines)]
    if args.follow:
        cmd.append("-f")
    cmd.append(str(path))
    os.execvp("tail", cmd)
    return 0


def cmd_doctor(args, services) -> int:
    ports = port_map()
    ignored = ignore_ports()
    issues = 0

    print(bold("服务"))
    if not services:
        print("  （无）")
    for name in sorted(services):
        svc = services[name]
        st = service_status(svc, ports, services)
        autostart = svc.get("autostart")
        notes = []
        if st["state"] == "dead":
            notes.append(warn("pid 文件残留，可执行 `lsv stop " + name + "` 清理"))
            issues += 1
        if st["state"] == "missing":
            if svc["kind"] == "proc":
                notes.append(bad(f"{st.get('detail') or '工作目录不存在'}，"
                                 "项目可能被移动了；重新扫描新位置可更新登记"))
            else:
                notes.append(bad("容器不存在"))
            issues += 1
        if autostart and svc["kind"] == "proc" and not uses_systemd(name):
            notes.append(warn("标了 autostart 但没有 systemd 单元，运行 `lsv install " + name + "`"))
            issues += 1
        if svc.get("archived"):
            notes.append(dim("已归档"))
        print(f"  {name:20} {state_cell(st):24} {'；'.join(notes)}")

    print(bold("\n开机自启"))
    linger = run(["loginctl", "show-user", os.environ.get("USER", ""), "-p", "Linger", "--value"],
                 capture=True, check=False).stdout.strip()
    if linger == "yes":
        print(f"  {ok('✓')} 用户 systemd 单元可脱离登录运行（linger 已开）")
    else:
        print(f"  {warn('✗')} linger 未开启，用户级服务不会在开机后启动")
        print("      sudo loginctl enable-linger " + os.environ.get("USER", "<user>"))
        print("      （WSL 里若 user 单元仍不自启，见 README「重启电脑之后」）")
        issues += 1

    enabled = run(["systemctl", "is-enabled", "docker"], capture=True, check=False).stdout.strip()
    if enabled == "enabled":
        print(f"  {ok('✓')} docker 开机自启已开启")
    else:
        print(f"  {warn('✗')} docker 未设为开机自启（systemctl is-enabled: {enabled or 'unknown'}）")
        print("      sudo systemctl enable --now docker")
        issues += 1

    print(bold("\n未被登记的监听端口"))
    registered = registered_ports(services)
    unknown = []
    for port in sorted(ports):
        if port in registered or port in ignored:
            continue
        info = ports[port]
        proc = info.get("proc") or "?"
        pid = info.get("pid")
        exe = ""
        if pid:
            try:
                exe = os.readlink(f"/proc/{pid}/exe")
            except OSError:
                exe = ""
        if port < 1024 or ".vscode-server" in exe:
            continue
        unknown.append((port, proc, pid))
    if not unknown:
        print(f"  {ok('✓')} 所有值得关注的监听端口都已登记")
    else:
        for port, proc, pid in unknown:
            print(f"  {warn(str(port)):8} {proc:16} pid {pid or '-':<8} {dim('未登记')}")
        print(dim("  考虑用 `lsv add` 登记，或在 config.toml 的 ignore_ports 里忽略"))
        issues += len(unknown)

    print()
    if issues:
        print(warn(f"共 {issues} 处需要处理"))
    else:
        print(ok("一切就绪"))
    return 1 if unknown else 0


def cmd_add(args, services) -> int:
    name = args.name
    if name in services:
        raise LsvError(f"服务 {name!r} 已存在：{services[name]['_path']}")
    kind = args.kind
    if kind == "proc":
        if not (args.dir and args.cmd):
            raise LsvError("proc 类型需要 --dir 和 --cmd")
    else:
        if not args.container:
            raise LsvError("docker 类型需要 --container")
    ensure_dirs()
    path = SERVICES_DIR / f"{name}.toml"
    fields = {"name": name, "description": args.desc or None, "kind": kind}
    if kind == "proc":
        fields["dir"] = str(Path(args.dir).expanduser().resolve())
        fields["cmd"] = args.cmd
    else:
        fields["container"] = args.container
        fields["run"] = args.run or None
    raw_port = str(args.port or "").strip().lower()
    if raw_port == "auto":
        port = alloc_port(services)
        if "{port}" not in (args.cmd or ""):
            print(warn(f"  提示：命令里没有 {{port}}，请确认服务真的会监听 {port}"))
    elif raw_port:
        try:
            port = int(raw_port)
        except ValueError:
            raise LsvError("--port 需要整数或 auto")
    else:
        port = None
    fields["port"] = port
    fields["url"] = args.url or (f"http://127.0.0.1:{port}" if port else None)
    fields["open"] = args.open or None
    fields["autostart"] = bool(args.autostart)
    fields["notes"] = args.notes or None
    path.write_text(render_toml(fields))
    print(f"{ok('added')} {name} → {path.relative_to(ROOT)}")
    if args.start:
        svc, _ = load_services()
        start_service(get_service(svc, name), svc)
    return 0


def cmd_edit(args, services) -> int:
    svc = get_service(services, args.name)
    editor = os.environ.get("EDITOR") or shutil.which("nano") or shutil.which("vim")
    if not editor:
        raise LsvError(f"没有设置 $EDITOR，文件在 {svc['_path']}")
    os.execvp(editor, [editor, svc["_path"]])
    return 0


def cmd_install(args, services) -> int:
    targets = _bulk_targets(args, services)
    UNIT_DIR.mkdir(parents=True, exist_ok=True)
    wrote = []
    for name in targets:
        svc = services[name]
        path = unit_path(name)
        path.write_text(unit_content(svc))
        wrote.append(name)
        print(f"{ok('wrote')} {path}")
    run(["systemctl", "--user", "daemon-reload"], check=False)
    if wrote:
        print(dim("\n启用（开机自启）："))
        for name in wrote:
            print(f"  systemctl --user enable --now {unit_name(name)}")
        print(dim("或对本工具执行 `lsv enable <服务>`。"))
    return 0


def cmd_uninstall(args, services) -> int:
    targets = _bulk_targets(args, services)
    for name in targets:
        path = unit_path(name)
        if path.exists():
            run(["systemctl", "--user", "disable", "--now", unit_name(name)], check=False)
            path.unlink()
            print(f"{ok('removed')} {path}")
        else:
            print(f"{name} 没有安装过 systemd 单元")
    run(["systemctl", "--user", "daemon-reload"], check=False)
    return 0


def cmd_enable(args, services) -> int:
    targets = _bulk_targets(args, services, include_archived=False)
    for name in targets:
        svc = services[name]
        if uses_systemd(name):
            run(["systemctl", "--user", "enable", "--now", unit_name(name)])
            print(f"{ok('enabled')} {name}（systemd）")
            continue
        if svc["kind"] == "docker":
            run(["docker", "update", "--restart", "unless-stopped", svc["container"]])
            print(f"{ok('enabled')} {name}（docker restart=unless-stopped）")
            continue

        # proc / compose：生成单元。已经在跑的先只 enable，
        # 免得 systemd 再起一份导致端口冲突；重启后自然由它接管。
        UNIT_DIR.mkdir(parents=True, exist_ok=True)
        unit_path(name).write_text(unit_content(svc))
        run(["systemctl", "--user", "daemon-reload"], check=False)
        run(["systemctl", "--user", "enable", unit_name(name)], check=False)
        if service_status(svc, registry=services)["state"] == "running":
            print(f"{ok('enabled')} {name}（正在运行，下次开机由 systemd 接管）")
        else:
            run(["systemctl", "--user", "start", unit_name(name)], check=False)
            print(f"{ok('enabled')} {name}（systemd）")
    return 0


def cmd_disable(args, services) -> int:
    targets = _bulk_targets(args, services)
    for name in targets:
        svc = services[name]
        if uses_systemd(name):
            run(["systemctl", "--user", "disable", "--now", unit_name(name)], check=False)
            print(f"{ok('disabled')} {name}（systemd 单元保留，开机不再启动）")
        elif svc["kind"] == "docker":
            run(["docker", "update", "--restart", "no", svc["container"]])
            print(f"{ok('disabled')} {name}（docker 不再自动重启）")
        else:
            print(dim(f"{name} 本来就不是开机自启的"))
    return 0


def set_archived(svc: dict, flag: bool) -> None:
    """归档只改注册表里的标记：服务仍可 status / start / logs，只是默认不露面。"""
    name = svc["name"]
    if bool(svc.get("archived")) == bool(flag):
        print(dim(f"{name} 已经是{'归档' if flag else '未归档'}状态"))
        return
    save_service(svc, archived=bool(flag))
    print(f"{ok('archived' if flag else 'restored')} {name}")


def cmd_archive(args, services) -> int:
    for name in args.names:
        set_archived(get_service(services, name), True)
    return 0


def cmd_unarchive(args, services) -> int:
    for name in args.names:
        set_archived(get_service(services, name), False)
    return 0


# ---------------------------------------------------------------- 子命令：组

GROUP_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def render_group_toml(group: dict) -> str:
    fields = {
        "name": group["name"],
        "description": group.get("description") or None,
        "parent": group.get("parent") or None,
        "members": group["members"],
        "entry": group.get("entry") or None,
        "order": group.get("order"),
    }
    return render_toml(fields)


def save_group(group: dict) -> Path:
    ensure_dirs()
    path = GROUPS_DIR / f"{group['name']}.toml"
    path.write_text(render_group_toml(group))
    return path


def print_groups(groups: dict, services: dict) -> int:
    if not groups:
        print("还没有服务组。用 `lsv group add <组名> <服务1> <服务2> ...` 创建。")
        return 0
    ports = port_map()
    status_of = status_resolver(services, ports)
    width = max(len(n) for n in services) if services else 8

    def show(group: dict, depth: int = 0) -> None:
        pad = "  " * depth
        gname = group["name"]
        st = group_status(group, services, ports, groups, status_of=status_of)
        entry = group_entry(group, services, groups)
        desc = group.get("description") or ""
        print(f"{pad}{bold(gname)}  {group_state_cell(st)}"
              + (f"  {dim(desc)}" if desc else ""))
        for member in group["members"]:
            mst = status_of(member)
            mark = "  ← 入口" if member == entry else ""
            print(f"{pad}  {member:<{width}}  {state_cell(mst)}{dim(mark)}")
        children = group_children(groups, gname)
        if not entry and not children:
            print(dim(f"{pad}  （没有可打开的入口）"))
        for child in children:
            show(child, depth + 1)

    for group in group_children(groups, None):
        show(group)
    return 0


def cmd_group(args, services) -> int:
    groups, errors = load_groups(services)
    action = getattr(args, "group_action", None) or "list"

    if action == "list":
        for e in errors:
            print(bad(f"服务组错误: {e}"), file=sys.stderr)
        return print_groups(groups, services)

    if action == "add":
        name = args.name
        if not GROUP_NAME_RE.fullmatch(name):
            raise LsvError("组名只能用字母、数字、点、下划线、短横线")
        if name in groups:
            raise LsvError(f"服务组 {name!r} 已存在：{groups[name]['_path']}")
        members = []
        for m in args.members:
            if m not in services:
                get_service(services, m)  # 抛统一的「未登记」错误
            if m in members:
                raise LsvError(f"成员 {m!r} 重复")
            members.append(m)
        owner = group_name_map(groups)
        for m in members:
            if m in owner:
                raise LsvError(f"服务 {m!r} 已经属于组 {owner[m]!r}，一个服务只能属于一个组")
        if args.entry and args.entry not in members:
            raise LsvError(f"--entry {args.entry!r} 必须在成员里")
        parent = getattr(args, "parent", None)
        if parent:
            get_group(groups, parent)
        group = {
            "name": name,
            "description": args.desc or "",
            "parent": parent,
            "members": members,
            "entry": args.entry or None,
        }
        path = save_group(group)
        print(f"{ok('added')} {name} → {path.relative_to(ROOT)}")
        print(dim("  启动顺序就是成员顺序；停止时反过来。"))
        return 0

    if action == "rm":
        for name in args.names:
            group = get_group(groups, name)
            Path(group["_path"]).unlink()
            print(f"{ok('removed')} {name}（服务本身不受影响）")
        return 0

    if action == "edit":
        group = get_group(groups, name=args.name)
        editor = os.environ.get("EDITOR") or shutil.which("nano") or shutil.which("vim")
        if not editor:
            raise LsvError(f"没有设置 $EDITOR，文件在 {group['_path']}")
        os.execvp(editor, [editor, group["_path"]])
        return 0

    # start / stop / restart / open
    for e in errors:
        print(bad(f"服务组错误: {e}"), file=sys.stderr)
    if errors:
        raise LsvError("服务组定义有错误，先修复再操作")
    group = get_group(groups, args.name)
    if action == "start":
        res = start_group(group, services, groups=groups)
        print(_group_summary(group, res))
        return 1 if res["failed"] else 0
    if action == "stop":
        res = stop_group(group, services, groups=groups)
        print(_group_summary(group, res))
        return 1 if res["failed"] else 0
    if action == "restart":
        res = restart_group(group, services, groups=groups)
        print(_group_summary(group, res))
        return 1 if res["failed"] else 0
    if action == "open":
        res = open_group(group, services, groups=groups)
        print(_group_summary(group, res))
        return 1 if res["failed"] else 0
    raise LsvError(f"未知的组操作 {action}")


def _group_summary(group: dict, res: dict) -> str:
    """一行收尾：启动/停止成功几个、失败几个。"""
    parts = []
    for key, verb in (("started", "启动"), ("stopped", "停止"),
                      ("skipped", "跳过")):
        if res.get(key):
            parts.append(f"{verb} {len(res[key])} 个")
    if res.get("failed"):
        parts.append(bad(f"失败 {len(res['failed'])} 个："
                         + ", ".join(res["failed"])))
    tail = "，".join(parts) or "没有变化"
    return dim(f"{group['name']}: {tail}")


def cmd_serve(args, services) -> int:
    """启动本地 Web 控制台（逻辑在 lib/dashboard.py）。"""
    script = Path(__file__).resolve().parent / "dashboard.py"
    cmd = [sys.executable, "-I", str(script),
           "--host", args.host, "--port", str(args.port)]
    if args.quiet:
        cmd.append("--quiet")
    os.execvp(cmd[0], cmd)
    return 0


def _discover_module():
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    import discover
    return discover


def scan_live_candidates(services: dict) -> list[dict]:
    """正在监听、但还没登记的进程和容器。CLI 和控制台共用。"""
    disc = _discover_module()
    cands = disc.scan_live(port_map(), set(registered_ports(services)),
                           set(services), ignore_ports())
    cands += disc.scan_containers(
        {s["container"] for s in services.values() if s.get("container")}
    )
    return cands


def cmd_discover(args, services) -> int:
    """扫描目录或运行中的服务，把找到的东西登记进来。"""
    disc = _discover_module()

    root = None
    if args.dir is None:
        cands = scan_live_candidates(services)
    else:
        root = Path(args.dir).expanduser()
        try:
            cands = disc.scan_dir(root, args.depth)
        except FileNotFoundError as e:
            raise LsvError(str(e))

    if args.json:
        print(json.dumps({"candidates": cands}, ensure_ascii=False, indent=2))
        return 0

    if not cands:
        print(f"{root} 下没发现服务。" if root else "没发现未登记的运行中服务。")
        return 0

    rows = [("NAME", "KIND", "PORT", "CONF", "DIR", "依据")]
    for c in cands:
        fix = repair_owner(c, services)
        owner = registered_owner(c, services)
        if fix:
            hint = f"已登记为 {fix}（目录已失效，登记将更新路径）"
        elif owner:
            hint = "已登记为 " + owner
        else:
            hint = c["evidence"][0] if c["evidence"] else ""
        rows.append((c["name"], c["kind"], str(c["port"] or "-"),
                     c["confidence"], c.get("dir") or "-", hint))

    widths = [max(visible_len(r[i]) for r in rows) for i in range(5)]
    for i, r in enumerate(rows):
        cells = []
        for j in range(5):
            pad = " " * (widths[j] - visible_len(r[j]))
            cells.append((bold(r[j]) if i == 0 else r[j]) + pad)
        print("  ".join(cells) + "  " + (bold(r[5]) if i == 0 else r[5]))

    if not args.write:
        print(dim(f"\n共 {len(cands)} 个候选。加 --write 直接登记。"))
        return 0

    return adopt(cands, services, include_low=args.all)


def _is_within(child: str, parent: str) -> bool:
    try:
        return Path(child).is_relative_to(Path(parent))
    except (OSError, ValueError):
        return False


def _cand_dir(c: dict):
    if not c.get("dir"):
        return None
    try:
        return str(Path(c["dir"]).expanduser().resolve())
    except OSError:
        return None


def registered_owner(cand: dict, services: dict) -> str | None:
    """这个候选是不是已经以别的名字登记过了？返回登记名，否则 None。"""
    name = cand.get("name")
    if name in services:
        return name

    cdir = _cand_dir(cand)
    if cdir:
        home = Path.home().resolve()
        for other, svc in services.items():
            if not svc.get("dir"):
                continue
            try:
                d = Path(svc["dir"]).expanduser().resolve()
            except OSError:
                continue
            # 家目录、/ 这种过宽的工作目录不参与包含判断
            if d == home or d == Path("/"):
                continue
            if not _is_within(cdir, str(d)):
                continue
            if len(Path(cdir).relative_to(d).parts) <= 2:
                return other

    if cand.get("container"):
        for other, svc in services.items():
            if svc.get("container") == cand["container"]:
                return other
    return None


def repair_owner(cand: dict, services: dict) -> str | None:
    """候选已登记、但登记条目的目录已经不在了：应该更新原服务而不是跳过。

    典型场景是项目被移动或改名后重新扫描。返回要更新的服务名，否则 None。
    """
    owner = registered_owner(cand, services)
    if not owner or not cand.get("dir"):
        return None
    svc = services.get(owner) or {}
    gone = missing_dir(svc)
    if not gone:
        return None
    new = _cand_dir(cand)
    if not new:
        return None
    try:
        if Path(gone).expanduser().resolve() == Path(new).resolve():
            return None
    except (OSError, RuntimeError):
        pass
    return owner


def _repair_service(svc: dict, cand: dict, used_ports: dict) -> list[str]:
    """把候选的目录/命令/端口写回已登记的服务，返回改动的字段。"""
    name = svc["name"]
    changes = {}
    if cand.get("dir") and str(cand["dir"]) != str(svc.get("dir")):
        changes["dir"] = cand["dir"]
    if cand.get("cmd") and str(cand["cmd"]) != str(svc.get("cmd")):
        changes["cmd"] = cand["cmd"]

    port, old_port = cand.get("port"), svc.get("port")
    if port and port != old_port:
        holder = used_ports.get(port)
        if holder and holder != name:
            print(warn(f"  {name}：端口 {port} 已被 {holder} 占用，保留原端口 {old_port or '-'}"))
        else:
            changes["port"] = port
            url = svc.get("url") or ""
            if old_port and re.search(rf":{old_port}\b", url):
                changes["url"] = re.sub(rf":{old_port}\b", f":{port}", url)
            elif not url:
                changes["url"] = f"http://127.0.0.1:{port}"
            if used_ports.get(old_port) == name:
                del used_ports[old_port]
            used_ports[port] = name

    if changes:
        save_service(svc, **changes)
        svc.update(changes)
    return sorted(changes)


def adopt(cands, services, *, include_low: bool) -> int:
    ensure_dirs()
    written = updated = skipped = 0
    used_ports = registered_ports(services)

    for c in cands:
        name = c["name"]
        owner = registered_owner(c, services)
        if owner:
            if repair_owner(c, services) == owner:
                changes = _repair_service(services[owner], c, used_ports)
                if changes:
                    print(f"{ok('更新')} {owner} → {c.get('dir') or '-'}（{', '.join(changes)}）")
                    updated += 1
                else:
                    print(dim(f"跳过 {name}：已登记为 {owner}，路径已是最新"))
                    skipped += 1
                continue
            if owner == name:
                print(dim(f"跳过 {name}：已存在"))
            else:
                print(dim(f"跳过 {name}：已登记为 {owner}"))
            skipped += 1
            continue

        if c["confidence"] == "low" and not include_low:
            print(dim(f"跳过 {name}：置信度低（加 --all 可强制登记）"))
            skipped += 1
            continue
        port = c.get("port")
        if port and port in used_ports:
            print(warn(f"跳过 {name}：端口 {port} 已被 {used_ports[port]} 占用"))
            skipped += 1
            continue

        fields = {
            "name": name,
            "description": (c["evidence"][0] if c.get("evidence") else ""),
            "kind": c["kind"],
            "dir": c.get("dir"),
            "cmd": c.get("cmd"),
            "container": c.get("container"),
            "file": c.get("file"),
            "service": c.get("service"),
            "port": port,
            "url": f"http://127.0.0.1:{port}" if port else None,
            "autostart": False,
            "notes": "由 lsv discover 自动登记，请核对命令与端口。",
        }
        path = SERVICES_DIR / f"{name}.toml"
        path.write_text(render_toml(fields))
        if port:
            used_ports[port] = name
        written += 1
        print(f"{ok('登记')} {name} → services/{name}.toml")

    print(dim(f"\n新登记 {written} 个，更新 {updated} 个，跳过 {skipped} 个。用 `lsv list` 查看。"))
    return 0


def cmd_ports(args, services) -> int:
    """端口分配表：池内按顺序，池外单列。"""
    pool = port_pool()
    by_port = registered_ports(services)
    live = port_map()

    if args.assign:
        name = args.assign
        get_service(services, name)
        port = alloc_port(services)
        set_service_port(services[name], port)
        print(f"{ok('已分配')} {name} → {port}")
        print(f"  定义已更新：{Path(services[name]['_path']).name}")
        print(f"  生效：`lsv restart {name}`")
        return 0

    used = [p for p in pool if p in by_port]
    free = [p for p in pool if p not in by_port]
    show = pool if args.all else used + free[:5]

    print(bold(f"{'PORT':<7} {'SERVICE':<26} 状态"))
    for p in show:
        if p in by_port:
            svc = services[by_port[p]]
            st = service_status(svc, live, services)["state"]
            print(f"{p:<7} {by_port[p]:<26} {state_cell({'state': st})}")
        elif p in live:
            print(dim(f"{p:<7} {'—':<26} 空闲（端口被外部进程占用）"))
        else:
            mark = " ← 下一个" if p in free[:1] else ""
            print(dim(f"{p:<7} {'—':<26} 空闲{mark}"))

    outside = sorted((p, n) for p, n in by_port.items() if p not in pool)
    if outside:
        print(bold("\n池外（固定端口）"))
        for p, n in outside:
            st = service_status(services[n], live, services)["state"]
            print(f"{p:<7} {n:<26} {state_cell({'state': st})}")

    free_n = len([p for p in pool if p not in by_port and p not in live])
    print(dim(f"\n池 {pool[0]}-{pool[-1]}：{len(pool)} 个，已用 {len(used)}，还剩 {free_n}"))
    return 0


def set_service_port(svc: dict, port: int) -> None:
    changes = {"port": port}
    old, url = svc.get("port"), svc.get("url")
    if url and old and re.search(rf":{old}\b", url):
        changes["url"] = re.sub(rf":{old}\b", f":{port}", url)
    save_service(svc, **changes)


def cmd_port(args, services) -> int:
    ports = port_map()
    info = ports.get(args.port)
    registered = registered_ports(services)
    if not info:
        print(f"端口 {args.port} 没有在监听")
        return 1
    proc = info.get("proc") or "?"
    pid = info.get("pid")
    exe = ""
    cwd = ""
    if pid:
        try:
            exe = os.readlink(f"/proc/{pid}/exe")
        except OSError:
            exe = ""
        try:
            cwd = os.readlink(f"/proc/{pid}/cwd")
        except OSError:
            cwd = ""
    print(f"{bold(str(args.port))}  ←  {proc}（pid {pid or '-'}）")
    if exe:
        print(f"  exe {exe}")
    if cwd:
        print(f"  cwd {cwd}")
    if args.port in registered:
        print(f"  已登记为服务：{ok(registered[args.port])}")
    else:
        print(warn("  未登记"))
    return 0


# ---------------------------------------------------------------- 入口

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="lsv",
        description="本地服务注册与生命周期管理（注册表：services/*.toml）",
    )
    sub = p.add_subparsers(dest="command")

    sp = sub.add_parser("list", help="列出所有服务及状态（默认命令）")
    sp.add_argument("--json", action="store_true", help="以 JSON 输出")
    sp.add_argument("--all", action="store_true", help="包括已归档的服务")
    sp.set_defaults(func=cmd_list)

    sp = sub.add_parser("status", help="查看服务详情")
    sp.add_argument("name", nargs="?")
    sp.set_defaults(func=cmd_status)

    # 这几个命令共用一套目标规则：显式名字（可多个）> --all > 标了 autostart 的
    for name, fn, help_text in (
        ("start", cmd_start, "启动服务"),
        ("stop", cmd_stop, "停止服务"),
        ("restart", cmd_restart, "重启服务"),
        ("enable", cmd_enable, "设为开机自启并立即启动"),
        ("disable", cmd_disable, "取消开机自启"),
        ("install", cmd_install, "只生成 systemd user 单元，不启用"),
        ("uninstall", cmd_uninstall, "删除 systemd user 单元"),
    ):
        sp = sub.add_parser(name, help=help_text + "（可给多个名字，或 --all）")
        sp.add_argument("names", nargs="*", metavar="SERVICE",
                        help="服务名；不给则处理标了 autostart 的服务")
        sp.add_argument("--all", action="store_true",
                        help="对所有已登记服务执行（start/restart/enable 跳过归档的）")
        sp.set_defaults(func=fn)

    sp = sub.add_parser("open", help="打开服务界面（没在跑就先启动；Web 开浏览器，桌面应用执行 open）")
    sp.add_argument("name")
    sp.set_defaults(func=cmd_open)

    sp = sub.add_parser("logs", help="查看服务日志")
    sp.add_argument("name")
    sp.add_argument("-n", "--lines", type=int, default=50)
    sp.add_argument("-f", "--follow", action="store_true")
    sp.set_defaults(func=cmd_logs)

    sp = sub.add_parser("add", help="登记一个新服务")
    sp.add_argument("name")
    sp.add_argument("--kind", choices=["proc", "docker"], default="proc")
    sp.add_argument("--dir", help="工作目录（proc）")
    sp.add_argument("--cmd", help="启动命令（proc，经 bash -lc 执行）")
    sp.add_argument("--container", help="容器名（docker）")
    sp.add_argument("--run", help="容器不存在时的 docker run 参数（docker）")
    sp.add_argument("--port", help="整数，或 auto 表示从端口池按顺序分配")
    sp.add_argument("--url")
    sp.add_argument("--open", help="桌面应用的打开命令（GUI 用，经 bash -lc 执行）")
    sp.add_argument("--desc", default="")
    sp.add_argument("--notes", default="")
    sp.add_argument("--autostart", action="store_true", help="标记为应当开机自启")
    sp.add_argument("--start", action="store_true", help="登记后立即启动")
    sp.set_defaults(func=cmd_add)

    sp = sub.add_parser("edit", help="用 $EDITOR 打开服务定义")
    sp.add_argument("name")
    sp.set_defaults(func=cmd_edit)

    for name, fn, help_text in (
        ("archive", cmd_archive, "归档：默认不显示，仍可 status / start / logs"),
        ("unarchive", cmd_unarchive, "取消归档"),
    ):
        sp = sub.add_parser(name, help=help_text)
        sp.add_argument("names", nargs="+", metavar="SERVICE")
        sp.set_defaults(func=fn)

    sp = sub.add_parser("group", help="服务组：一起启动 / 停止 / 打开")
    gp = sp.add_subparsers(dest="group_action")

    gsp = gp.add_parser("list", help="列出服务组和成员状态（默认）")
    gsp.set_defaults(func=cmd_group)

    gsp = gp.add_parser("add", help="创建服务组；成员顺序就是启动顺序")
    gsp.add_argument("name")
    gsp.add_argument("members", nargs="+", metavar="SERVICE")
    gsp.add_argument("--desc", default="")
    gsp.add_argument("--parent", help="父组名：把这个组挂到另一个组下面")
    gsp.add_argument("--entry", help="入口服务（不给则取最后一个有界面的成员）")
    gsp.set_defaults(func=cmd_group)

    gsp = gp.add_parser("rm", help="删除服务组（服务本身不受影响）")
    gsp.add_argument("names", nargs="+", metavar="GROUP")
    gsp.set_defaults(func=cmd_group)

    gsp = gp.add_parser("edit", help="编辑组定义文件")
    gsp.add_argument("name")
    gsp.set_defaults(func=cmd_group)

    for action, help_text in (
        ("start", "按成员顺序启动整组"),
        ("stop", "按逆序停止整组"),
        ("restart", "整组重启"),
        ("open", "启动整组并打开入口"),
    ):
        gsp = gp.add_parser(action, help=help_text)
        gsp.add_argument("name", metavar="GROUP")
        gsp.set_defaults(func=cmd_group)

    sp.set_defaults(func=cmd_group, group_action="list")

    sp = sub.add_parser("doctor", help="体检：残留状态、开机自启、未登记端口")
    sp.set_defaults(func=cmd_doctor)

    sp = sub.add_parser("discover", help="自动检测并登记服务")
    sp.add_argument("--dir", help="扫描这个目录下的项目（不给则扫描运行中的服务）")
    sp.add_argument("--depth", type=int, default=3, help="目录递归层数，默认 3")
    sp.add_argument("--json", action="store_true", help="以 JSON 输出候选")
    sp.add_argument("--write", action="store_true", help="直接写进 services/")
    sp.add_argument("--all", action="store_true", help="连低置信度的候选也登记")
    sp.set_defaults(func=cmd_discover)

    sp = sub.add_parser("port", help="查询端口被谁占用")
    sp.add_argument("port", type=int)
    sp.set_defaults(func=cmd_port)

    sp = sub.add_parser("ports", help="端口分配表（池内按顺序）")
    sp.add_argument("--all", action="store_true", help="列出整个池")
    sp.add_argument("--assign", metavar="SERVICE",
                    help="把下一个空闲端口分配给该服务")
    sp.set_defaults(func=cmd_ports)

    sp = sub.add_parser("serve", help="启动本地 Web 控制台")
    sp.add_argument("--host", default="127.0.0.1")
    sp.add_argument("--port", type=int, default=8099)
    sp.add_argument("--quiet", action="store_true", help="不打印每条请求")
    sp.set_defaults(func=cmd_serve)

    return p


def main(argv=None) -> int:
    parser = build_parser()
    if argv is None:
        argv = sys.argv[1:]
    if not argv:
        argv = ["list"]
    args = parser.parse_args(argv)

    services, errors = load_services()
    for e in errors:
        print(bad(f"注册表错误: {e}"), file=sys.stderr)
    if errors and (
        getattr(args, "command", None) in ("start", "restart")
        or (
            getattr(args, "command", None) == "group"
            and getattr(args, "group_action", None)
            in ("start", "stop", "restart", "open")
        )
    ):
        return 2
    try:
        return args.func(args, services)
    except LsvError as e:
        print(bad(str(e)), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
