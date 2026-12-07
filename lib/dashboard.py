#!/usr/bin/env python3
"""lsv 的本地 Web 控制台：只监听回环地址，只读写本机注册表。

安全边界：
  * 默认只绑 127.0.0.1（--host 才能改）
  * 每个动作请求必须带页面里内嵌的一次性 token 头，跨站请求拿不到
  * 校验 Host 头，挡住 DNS rebinding
  * 不发任何 CORS 头，浏览器预检直接失败
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import secrets
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import lsv  # noqa: E402

ACTIONS = {"start", "stop", "restart", "open", "archive", "unarchive"}
TOKEN = secrets.token_urlsafe(24)


def services_payload() -> dict:
    services, errors = lsv.load_services()
    groups, group_errors = lsv.load_groups(services)
    errors = errors + group_errors
    ports = lsv.port_map()
    status_of = lsv.status_resolver(services, ports)
    group_of = lsv.group_name_map(groups)
    out = []
    for name in sorted(services, key=lambda n: lsv.service_sort_key(n, services[n])):
        svc = services[name]
        st = status_of(name)
        out.append({
            "name": name,
            "description": svc.get("description", ""),
            "kind": svc["kind"],
            "port": svc.get("port"),
            "url": lsv.render_url(svc),
            "open": bool(svc.get("open")),
            "dir": svc.get("dir") or svc.get("container"),
            "state": st["state"],
            "via": st.get("via"),
            "pid": st.get("pid"),
            "detail": st.get("detail"),
            "uptime_text": lsv.human_dur(st["uptime"]) if st.get("uptime") else None,
            "autostart": svc.get("autostart", False),
            "archived": svc.get("archived", False),
            "notes": svc.get("notes", ""),
            "order": svc.get("order"),
            "group": group_of.get(name),
            "systemd": lsv.uses_systemd(name),
        })
    groups_out = []
    for group in sorted(groups.values(), key=lsv.group_sort_key):
        gname = group["name"]
        st = lsv.group_status(group, services, ports, groups, status_of=status_of)
        entry = lsv.group_entry(group, services, groups)
        entry_svc = services.get(entry) if entry else None
        groups_out.append({
            "name": gname,
            "description": group.get("description", ""),
            "parent": group.get("parent") or None,
            "members": list(group["members"]),
            "entry": entry,
            "entry_url": lsv.render_url(entry_svc) if entry_svc else None,
            "entry_open": bool(entry_svc and entry_svc.get("open")),
            "order": group.get("order"),
            "state": st["state"],
            "running": st["running"],
            "total": st["total"],
            "states": st["states"],
        })
    return {"services": out, "groups": groups_out,
            "errors": errors, "generated": time.time()}


def sites_payload() -> dict:
    """读 sites.toml 的 [[site]] 列表。每次请求现读，改文件不用重启控制台。"""
    import tomllib

    path = lsv.ROOT / "sites.toml"
    if not path.exists():
        return {"sites": [], "errors": []}
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except (tomllib.TOMLDecodeError, OSError) as e:
        return {"sites": [], "errors": [f"sites.toml: {e}"]}

    sites, errors = [], []
    for i, s in enumerate(data.get("site") or [], 1):
        name = s.get("name") if isinstance(s, dict) else None
        url = s.get("url") if isinstance(s, dict) else None
        if not isinstance(name, str) or not isinstance(url, str) or not name or not url:
            errors.append(f"sites.toml 第 {i} 个 [[site]] 缺 name 或 url")
            continue
        # 只放行 http(s)，免得 javascript: 之类的链接混进页面
        if urlparse(url).scheme not in ("http", "https"):
            errors.append(f"sites.toml: {name} 的 url 不是 http(s)：{url}")
            continue
        sites.append({"name": name, "url": url})
    return {"sites": sites, "errors": errors}


def run_action(name: str, action: str) -> dict:
    services, _ = lsv.load_services()
    svc = lsv.get_service(services, name)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        if action == "start":
            lsv.start_service(svc, services)
        elif action == "stop":
            lsv.stop_service(svc, services=services)
        elif action == "restart":
            lsv.restart_service(svc, services)
        elif action == "open":
            lsv.open_service(svc, services)
        elif action == "archive":
            lsv.set_archived(svc, True)
        elif action == "unarchive":
            lsv.set_archived(svc, False)
        else:  # pragma: no cover - 路由层已过滤
            raise lsv.LsvError(f"未知动作 {action}")
    message = lsv.ANSI_RE.sub("", buf.getvalue()).strip() or "done"
    return {"ok": True, "message": message}


def run_group_action(name: str, action: str) -> dict:
    services, _ = lsv.load_services()
    groups, _ = lsv.load_groups(services)
    group = lsv.get_group(groups, name)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        if action == "start":
            res = lsv.start_group(group, services, groups=groups)
        elif action == "stop":
            res = lsv.stop_group(group, services, groups=groups)
        elif action == "restart":
            res = lsv.restart_group(group, services, groups=groups)
        elif action == "open":
            res = lsv.open_group(group, services, groups=groups)
        else:  # pragma: no cover - 路由层已过滤
            raise lsv.LsvError(f"未知组动作 {action}")
    message = lsv.ANSI_RE.sub("", buf.getvalue()).strip() or "done"
    return {"ok": not res["failed"], "message": message}


def run_reorder(payload: dict) -> dict:
    """拖拽排序的落盘：组顺序、组内成员顺序、未分组服务顺序。"""
    kind = payload.get("kind")
    order = payload.get("order")
    if (not isinstance(order, list) or not order
            or not all(isinstance(x, str) and x for x in order)):
        raise lsv.LsvError("order 必须是非空的名字列表")
    if len(set(order)) != len(order):
        raise lsv.LsvError("order 里有重复的名字")

    services, _ = lsv.load_services()
    groups, _ = lsv.load_groups(services)

    if kind == "members":
        gname = payload.get("group")
        if not isinstance(gname, str) or not gname:
            raise lsv.LsvError("调整成员顺序需要 group")
        group = lsv.get_group(groups, gname)
        if set(order) != set(group["members"]):
            raise lsv.LsvError("成员列表已变化，刷新页面后再拖")
        group["members"] = list(order)
        lsv.save_group(group)
        return {"ok": True, "message": f"{gname}: 成员顺序已保存"}

    if kind == "groups":
        parent = payload.get("parent")
        if parent is not None and (not isinstance(parent, str) or not parent):
            raise lsv.LsvError("parent 必须是组名")
        if parent is not None:
            lsv.get_group(groups, parent)
        expected = {g["name"] for g in lsv.group_children(groups, parent)}
        if set(order) != expected:
            raise lsv.LsvError("组列表已变化，刷新页面后再拖")
        for i, gname in enumerate(order):
            group = groups[gname]
            group["order"] = i * 10
            lsv.save_group(group)
        return {"ok": True, "message": "组顺序已保存"}

    if kind == "services":
        group_of = lsv.group_name_map(groups)
        expected = {n for n, s in services.items()
                    if not s.get("archived") and n not in group_of}
        if set(order) != expected:
            raise lsv.LsvError("服务列表已变化，刷新页面后再拖")
        for i, name in enumerate(order):
            svc = services[name]
            svc["order"] = i * 10
            lsv.save_service(svc, order=i * 10)
        return {"ok": True, "message": "服务顺序已保存"}

    raise lsv.LsvError("未知的排序类型")


def log_text(name: str, lines: int) -> str:
    path = lsv.LOGS_DIR / f"{name}.log"
    if not path.exists():
        services, _ = lsv.load_services()
        if name in services and lsv.uses_systemd(name):
            import subprocess
            r = subprocess.run(
                ["journalctl", "--user", "-u", lsv.unit_name(name),
                 "-n", str(lines), "--no-pager"],
                capture_output=True, text=True,
            )
            return r.stdout or r.stderr
        raise FileNotFoundError(
            f"{name} 还没有日志文件（可能从没启动过）"
        )
    data = path.read_text(errors="replace").splitlines()
    return "\n".join(data[-lines:])


class Handler(BaseHTTPRequestHandler):
    server_version = "lsv"
    protocol_version = "HTTP/1.1"

    # ------------------------------------------------------------ 响应工具
    def _send(self, status: int, body: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def json(self, status: int, obj) -> None:
        self._send(status, json.dumps(obj, ensure_ascii=False).encode(), "application/json")

    def text(self, status: int, body: str, ctype="text/plain; charset=utf-8") -> None:
        self._send(status, body.encode(), ctype)

    def error(self, status: int, msg: str) -> None:
        self.json(status, {"error": msg})

    def log_message(self, fmt, *args) -> None:
        if not self.server.quiet:
            sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    # ------------------------------------------------------------ 校验
    def _host_ok(self) -> bool:
        allowed = self.server.allowed_hosts
        return self.headers.get("Host", "") in allowed

    def _token_ok(self) -> bool:
        return secrets.compare_digest(self.headers.get("X-LSV-Token", ""), TOKEN)

    def _guard(self, need_token: bool) -> bool:
        if not self._host_ok():
            self.error(403, "Host 不被允许")
            return False
        if need_token and not self._token_ok():
            self.error(403, "缺少或错误的 X-LSV-Token")
            return False
        return True

    # ------------------------------------------------------------ 路由
    def _discover(self, url) -> None:
        import discover as disc

        q = parse_qs(url.query)
        target = (q.get("dir") or [""])[0].strip()
        try:
            depth = max(1, min(8, int((q.get("depth") or ["3"])[0])))
        except ValueError:
            return self.error(400, "depth 必须是整数")

        services, _ = lsv.load_services()
        if target:
            root = Path(target).expanduser()
            if not root.is_dir():
                return self.error(404, f"目录不存在：{root}")
            cands = disc.scan_dir(root, depth)
            where = str(root)
        else:
            cands = lsv.scan_live_candidates(services)
            where = "正在运行的服务"

        for c in cands:
            c["registered_as"] = lsv.registered_owner(c, services)
            # 登记条目的目录已经不在了（项目被移动）：允许重新登记以更新路径
            c["stale_as"] = lsv.repair_owner(c, services)

        # 只把名字交给前端，登记时按名字回查这份结果，
        # 免得客户端能自己编造 cmd 塞进注册表。
        self.server.last_candidates = {c["name"]: c for c in cands}
        return self.json(200, {"candidates": cands, "where": where})

    def _adopt(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return self.error(400, "请求体必须是 JSON")
        names = payload.get("names") or []
        if not isinstance(names, list) or not names:
            return self.error(400, "names 不能为空")

        pool = getattr(self.server, "last_candidates", {})
        cands = []
        for n in names:
            if n not in pool:
                return self.error(400, f"候选已过期或不认识：{n}，请重新扫描")
            cands.append(pool[n])

        services, _ = lsv.load_services()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            lsv.adopt(cands, services, include_low=True)
        msg = lsv.ANSI_RE.sub("", buf.getvalue()).strip()
        return self.json(200, {"ok": True, "message": msg})

    def do_GET(self) -> None:  # noqa: N802 - http.server 的约定
        if not self._guard(need_token=False):
            return
        url = urlparse(self.path)
        parts = [p for p in url.path.split("/") if p]

        if not parts:
            page = (HERE / "dashboard.html").read_text()
            return self.text(200, page.replace("__TOKEN__", TOKEN), "text/html; charset=utf-8")

        if parts == ["api", "services"]:
            return self.json(200, services_payload())

        if parts == ["api", "sites"]:
            return self.json(200, sites_payload())

        if parts == ["api", "discover"]:
            if not self._guard(need_token=True):
                return
            return self._discover(url)

        if len(parts) == 3 and parts[0] == "api" and parts[2] == "logs":
            if not self._guard(need_token=True):
                return
            name = parts[1]
            try:
                n = max(1, min(5000, int(parse_qs(url.query).get("n", ["200"])[0])))
            except ValueError:
                return self.error(400, "n 必须是整数")
            try:
                return self.text(200, log_text(name, n))
            except FileNotFoundError as e:
                return self.error(404, str(e))

        return self.error(404, "not found")

    def do_POST(self) -> None:  # noqa: N802
        if not self._guard(need_token=True):
            return
        parts = [p for p in urlparse(self.path).path.split("/") if p]
        if parts == ["api", "reorder"]:
            length = int(self.headers.get("Content-Length") or 0)
            try:
                payload = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                return self.error(400, "请求体必须是 JSON")
            if not isinstance(payload, dict):
                return self.error(400, "请求体必须是 JSON 对象")
            try:
                return self.json(200, run_reorder(payload))
            except lsv.LsvError as e:
                return self.error(400, str(e))
            except Exception as e:  # noqa: BLE001
                return self.error(500, f"{type(e).__name__}: {e}")
        if parts == ["api", "adopt"]:
            try:
                return self._adopt()
            except lsv.LsvError as e:
                return self.error(400, str(e))
            except Exception as e:  # noqa: BLE001
                return self.error(500, f"{type(e).__name__}: {e}")
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "group":
            if parts[3] not in {"start", "stop", "restart", "open"}:
                return self.error(404, "not found")
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            try:
                return self.json(200, run_group_action(parts[2], parts[3]))
            except lsv.LsvError as e:
                return self.error(400, str(e))
            except Exception as e:  # noqa: BLE001
                return self.error(500, f"{type(e).__name__}: {e}")
        if len(parts) != 3 or parts[0] != "api" or parts[2] not in ACTIONS:
            return self.error(404, "not found")
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)  # 不读会破坏 keep-alive
        try:
            return self.json(200, run_action(parts[1], parts[2]))
        except lsv.LsvError as e:
            return self.error(400, str(e))
        except Exception as e:  # noqa: BLE001 - 别让一个请求打挂线程
            return self.error(500, f"{type(e).__name__}: {e}")

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()


def serve(host: str, port: int, quiet: bool = False) -> None:
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.daemon_threads = True
    httpd.quiet = quiet
    httpd.allowed_hosts = {
        f"127.0.0.1:{port}", f"localhost:{port}",
        f"[::1]:{port}", f"{host}:{port}",
    }
    shown = "127.0.0.1" if host in ("0.0.0.0", "") else host
    print(f"lsv 控制台： http://{shown}:{port}  （Ctrl-C 退出）", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nbye", flush=True)
    finally:
        httpd.server_close()


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="lsv 本地 Web 控制台")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8099)
    p.add_argument("--quiet", action="store_true")
    args = p.parse_args(argv)
    serve(args.host, args.port, args.quiet)
    return 0


if __name__ == "__main__":
    sys.exit(main())
