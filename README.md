# local-servers

本机所有长期后台服务的登记册。每个服务一个 `services/*.toml`，`bin/lsv` 负责
启停、状态、日志和开机自启。过几周或换台机器，不用再回忆"那服务当初怎么跑的"。

## 日常操作

```bash
make up           # 启动所有已登记服务
make down         # 停止所有
make status       # 看状态表
make ui           # 打开 Web 控制台 http://127.0.0.1:8099
make logs S=hik-log
make doctor       # 体检：残留进程、开机自启、未登记端口
```

Makefile 只是快捷方式，等价命令都在 `bin/lsv`。

`start` / `stop` / `restart` / `enable` / `disable` / `install` / `uninstall`
用同一套目标规则：可以一次给多个名字（`lsv start a b`）；`--all` 表示全部；
都不给就处理标了 `autostart` 的服务。

## 重启电脑之后

```bash
make boot         # 生成 systemd 单元并设为开机自启（一次性）
```

`make boot` 会提醒还需要执行一次：

```bash
sudo loginctl enable-linger $USER
```

做完这两步，开机后服务自己起来，不用再管。WSL 额外要求发行版本身被拉起
（Windows 侧计划任务跑一次 `wsl.exe -d <发行版> true`），否则里面没有 systemd 在跑。

WSL 从 2.5.4 起默认在最后一个 `wsl.exe` 客户端退出 15 秒后销毁发行版
（`[general] instanceIdleTimeout`），后台服务会跟着一起停，看起来就像“关掉终端
WSL 就退出了”。要让 WSL 常驻，在 Windows 用户目录的 `.wslconfig`（如
`C:\Users\<用户>\.wslconfig`）里加：

```ini
[wsl2]
vmIdleTimeout=-1

[general]
instanceIdleTimeout=-1
```

改完要 `wsl --shutdown`（或重启）才生效，会停掉正在跑的服务；这是一条全局设置，
对所有 WSL 2 发行版生效。

## 加一个新服务

页面上点右上角 **「扫描新服务」**，留空扫正在运行的进程，填目录扫目录，
勾选后点「登记选中」。不用开终端。

命令行等价：

```bash
./bin/lsv discover --dir ~/work --write    # 扫目录并登记
./bin/lsv discover --write                 # 扫正在跑的
```

目录里没有可识别的工程文件（package.json / compose / Procfile / manage.py）时：

```bash
./bin/lsv add my-api --dir ~/work/my-api --cmd "npm run serve" \
  --port 8080 --url http://127.0.0.1:8080 --autostart
```

## 服务长这样

```toml
name = "my-api"
description = "我的 API 服务"
kind = "proc"                 # proc | docker | compose
dir = "/home/you/work/my-api"
cmd = "npm run serve"         # 经 bash -lc 执行
port = 8080
url = "http://127.0.0.1:8080" # 有这行，网页上端口才可点
autostart = true
archived = false              # true = 归档：默认不显示，仍可查看和启动
notes = "数据在哪、账号在哪、踩过的坑"
```

docker 用 `container`（和可选的 `run`，容器被删时用来重建）；
compose 用 `file` + `service`。

## 打开服务（统一入口）

页面上每个服务只有一种打开方式：操作区最前面的 **「打开」** 按钮，位置固定、
行为一致——**没在跑就先启动，再打开界面**。

| 服务类型 | 「打开」做什么 |
|---|---|
| Web 服务（有 `url`） | 启动后在浏览器新标签页打开地址；已经在跑就直接开 |
| 桌面应用（有 `open`） | 启动后执行 `open` 命令，把窗口提到前面 |
| 纯后台（两者都没有） | 没有可打开的界面，不显示按钮 |

端口列只是信息，不再是链接。命令行等价 `./bin/lsv open <名字>`：Web 服务交给
系统浏览器（依次尝试 `$LSV_BROWSER` → `wslview` → `xdg-open` → WSL 的
`explorer.exe` → `gio`），想指定浏览器就 `export LSV_BROWSER=xdg-open`。

## 桌面应用（GUI）

桌面应用没有端口，注册表里用 `open` 记「怎么把窗口叫出来」：

```toml
name = "cc-switch"
description = "CC Switch：切换 Claude Code / Codex 的供应商"
kind = "proc"
dir = "/home/you"
cmd = "cc-switch"
open = "cc-switch"            # 有这行，才能「打开」出窗口
autostart = false
```

单实例的应用（如 cc-switch）重复执行只会聚焦，不会开第二个。`open` 和 `cmd`
一样经 `bash -lc` 执行，输出追加到 `logs/<name>.log`。

```bash
./bin/lsv add cc-switch --dir ~ --cmd 'cc-switch' --open 'cc-switch' \
  --desc 'CC Switch：切换供应商'
./bin/lsv open cc-switch
```

## 端口分配

所有服务用同一个端口池，按表格顺序取，避开 1024-9999 的常见端口和 Linux
临时端口段（32768+）。池的定义在 `config.toml`：

```toml
[ports]
pool = "20000-20099"
```

```bash
make ports            # 看分配表
./bin/lsv ports --all # 列出整个池
./bin/lsv ports --assign my-api   # 把下一个空闲端口分给它
```

登记新服务时用 `--port auto`，命令里写 `{port}` 占位，启动时自动替换：

```bash
./bin/lsv add my-api --dir ~/work/my-api \
  --cmd "python3 -u -m http.server {port} --bind 127.0.0.1" \
  --port auto --start
```

换端口不用改命令，改 TOML 里的 `port` 再 `lsv restart` 即可。

## 状态含义

`running` / `stopped` / `dead`（pid 文件残留）/ `conflict`（端口被别的服务占着）/
`missing`（容器或 compose 文件不存在）。

## 归档服务

不再常用的服务不用删登记，标成归档即可：工作台首页默认不显示，收在底部
「已归档」折叠区；`lsv list` 默认不列出，`lsv list --all` 才显示。

```bash
./bin/lsv archive config-audit-prototype    # 归档
./bin/lsv unarchive config-audit-prototype  # 恢复
./bin/lsv status config-audit-prototype     # 仍然可查
./bin/lsv start config-audit-prototype      # 仍然可显式启动
```

`start --all` / `restart --all` / `enable --all` 会跳过归档服务；显式点名不受限制。

## 注意

- **`services/*.toml` 是本地数据，不进版本库。** 里面是本机项目路径和启动命令，
  只存在这台机器上；换机器要重新登记。日志、pid 同理。
  三个目录各留一个入库的示例：`services/example.toml.example`（字段说明）、
  `logs/example.log.example`、`state/example.pid.example`。扩展名不是
  `.toml`，所以不会被当成服务加载。
- 日志在 `logs/<name>.log`；Python 服务启动命令要带 `-u`，否则日志是空的。
- 只有用 `lsv start` 起的进程才记录启动参数；在别处手动起的只能靠端口认出来。
- 删 `services/*.toml` 只是取消登记，不会停掉正在跑的服务；不想让它常驻首页
  用 `lsv archive`，不要删。

## 测试

```bash
make test     # CLI + 检测器 + Web 三套
```
