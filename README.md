# local-servers

本机长期服务的登记册和控制台。每个服务登记一次，以后启动、停止、看日志、开机自启都在一个地方做，不用再回忆"当初怎么跑的"。

## 打开控制台

```bash
make ui        # 启动控制台并在浏览器打开 http://127.0.0.1:8099
```

页面上能做的事：

- **打开**：没在跑就先启动，再打开界面。Web 服务开浏览器，桌面应用把窗口提到前面。
- **启动 / 停止 / 重启 / 日志**：每行服务右侧的按钮。
- **扫描新服务**：右上角。留空扫正在运行的进程和容器，填目录就扫目录；勾选后点「登记选中」。
- **归档**：不常用的服务收到底部「已归档」，随时可以取消归档。
- **服务组**：要一起启动才可用的服务（数据库 + 后端 + 前端）收成一个可展开的组，默认收起；组头能一次全部启动、停止、重启或打开入口。
- **拖拽排序**：拖每行的 `⠿` 把手，调整组的上下顺序、组内成员顺序（同时决定组启动顺序）、未分组服务的顺序，松手即保存。

## 常用命令

| 想做什么 | 命令 |
|---|---|
| 看所有服务状态 | `./bin/lsv`（包括归档的：`lsv list --all`） |
| 启动 / 停止 / 重启 | `lsv start <名字>`、`lsv stop <名字>`、`lsv restart <名字>` |
| 一次操作多个 | `lsv start a b c` |
| 打开界面 | `lsv open <名字>` |
| 看日志 | `lsv logs <名字>`，跟随输出加 `-f` |
| 看某个服务的详情 | `lsv status <名字>` |
| 建服务组 / 看组状态 | `lsv group add <组名> <服务...> --entry <入口>`、`lsv group` |
| 整组启动 / 停止 / 重启 / 打开 | `lsv group start\|stop\|restart\|open <组名>` |
| 体检 | `lsv doctor`：残留进程、开机自启、没登记的端口 |
| 端口被谁占了 | `lsv port <端口>` |
| 归档 / 取消归档 | `lsv archive <名字>`、`lsv unarchive <名字>` |

`lsv` 指 `./bin/lsv`。`make` 里有同名快捷方式，`make help` 可以看。

批量命令（start、stop、restart、enable、disable、install、uninstall）的规则相同：给名字就处理这些服务；加 `--all` 处理全部；什么都不给就处理标了 `autostart` 的服务。start、restart、enable 加 `--all` 时会跳过归档服务。

> 不要用 `make down` 或 `lsv stop --all`：它会连 cloudcli 一起停掉。停服务请按名字停。

## 登记新服务

**目录里有工程文件**（package.json、compose 文件、Procfile、manage.py 等）：

```bash
lsv discover --dir ~/work/my-api           # 先看找到了什么
lsv discover --dir ~/work/my-api --write   # 确认后登记
```

不带 `--dir` 就扫正在运行、还没登记的服务。

**目录里没有能识别的文件**，就手动登记：

```bash
lsv add my-api --dir ~/work/my-api \
  --cmd 'python3 -u -m http.server {port} --bind 127.0.0.1' \
  --port auto --desc '我的 API'
```

- `--port auto` 从端口池取下一个空闲端口，命令里的 `{port}` 在启动时替换成这个端口。
- 加 `--start` 登记后立即启动，加 `--autostart` 标记为开机自启。
- 桌面应用（没有端口、要弹窗口）用 `--open '<打开命令>'`，不传 `--port`：

  ```bash
  lsv add cc-switch --dir ~ --cmd 'cc-switch' --open 'cc-switch' --desc '切换供应商'
  ```

登记只是写进 `services/<名字>.toml`，不会自动启动。

## 服务定义

每个服务一个 `services/<名字>.toml`。一般由 `lsv add` 或 `discover` 生成，需要改时用 `lsv edit <名字>`。完整字段见 [services/example.toml.example](services/example.toml.example)。

```toml
name = "my-api"
description = "我的 API"
kind = "proc"                     # proc | docker | compose
dir = "/home/you/work/my-api"
cmd = "python3 -u -m http.server {port} --bind 127.0.0.1"
port = 20010
url = "http://127.0.0.1:{port}"
autostart = false
notes = "数据在哪、账号存在哪、踩过的坑"
```

- `kind = "docker"` 用 `container`，可选 `run`（容器被删时用来重建）。
- `kind = "compose"` 用 `file` 和 `service`。
- 有 `url` 的服务，「打开」会开浏览器；有 `open` 的服务，「打开」会执行这条命令。两个都没有的服务没有「打开」按钮。
- `archived = true` 表示归档：首页和 `lsv list` 默认不显示，仍然可以查看和启动。

### 数据库服务用 DBX 打开

MySQL / PostgreSQL / Redis 没有网页界面，可以用 `bin/dbx-open` 把「打开」接到 DBX：

```toml
open = "/home/you/hik/local-servers/bin/dbx-open --type mysql --port {port} --name my-db --env-file ~/.config/my/mysql.env --wait 20"
```

- 它生成 DBX 的 `dbx://connection/new?…` 深链并启动 DBX；默认 `one_time=true`，断开后 DBX 自动删除这条临时连接，不会在侧栏堆积。
- 凭据只在打开时从 `--env-file` 读：MySQL 默认用 `MYSQL_USER` / `MYSQL_PASSWORD` / `MYSQL_DATABASE`，PostgreSQL 用 `PGUSER` / `PGPASSWORD` / `PGDATABASE`，Redis 用 `REDIS_PASSWORD`；也可以用 `--user-env`、`--password-env`、`--database-env` 指定别的变量名。
- 密码不写进 `services/*.toml`；`lsv` 日志里只有命令文本（变量名），没有展开后的值。
- `--wait 20` 先等端口可连再打开，避免容器刚启动、MySQL 还没就绪。调试时加 `--print` 只输出深链、不启动 DBX（输出含密码，不要贴到共享的地方）。

## 服务组

一组服务要一起起来才能用（数据库 + 后端 + 前端），就把它们登记成一个组。工作台里显示成一行组头，成员默认收起，点组头展开；组头上有「全部启动 / 全部停止 / 重启 / 打开入口」，整组状态只有在全部成员都运行时才算 `running`。

```bash
lsv group add config-audit config-audit-mysql config-audit-backend config-audit-frontend \
  --entry config-audit-frontend --desc '配置审计平台'
lsv group add config-audit-testdb ... --parent config-audit --desc '测试库'
lsv group                       # 看所有组和成员状态
lsv group start config-audit    # 按成员顺序启动（会带上子组）
lsv group stop config-audit     # 按相反顺序停止
lsv group restart config-audit
lsv group open config-audit     # 启动整组再打开入口
lsv group rm config-audit       # 删除组；服务本身不受影响
```

- `members` 的顺序就是启动顺序（停止时反过来），把数据库写在应用前面。启动整组时，会等前一个带端口的成员真正监听，再起下一个。工作台里展开组后拖 `⠿` 可以直接改这个顺序。
- `parent` 可以把一个组挂到另一个组下面，工作台里显示成缩进的子分组。父组的整组状态、启动 / 停止 / 重启 / 打开都包含整棵子树：启动时子组先起、父组成员后起，停止时反过来。不想挂在一起就别写 `parent`。
- `entry` 是「打开入口」的目标；不写就取最后一个有 `url` / `open` 的成员。
- 一个服务最多属于一个组：不同组的成员不共享，免得停 A 组把 B 组的数据库也停了。
- 组定义在 `groups/<组名>.toml`，服务定义仍是 `services/*.toml`。手写格式见 [groups/example.toml.example](groups/example.toml.example)。
- 工作台的拖拽顺序会写回 `order` 字段（组和服务都有），不需要手动维护。
- 开机自启仍按每个服务自己的 `autostart` / `lsv enable` 设置，不跟随组。

## 端口

新服务统一从端口池取端口，池在 `config.toml` 里定义，默认是 `20000-20099`。这个范围避开了常见服务端口和 Linux 的临时端口段。

```bash
lsv ports                  # 看分配表
lsv ports --assign my-api  # 给服务换一个空闲端口，之后 lsv restart my-api
```

命令和 url 里写的是 `{port}`，所以换端口只需要改 `port` 这一个字段。

## 状态

| 状态 | 意思 |
|---|---|
| `running` | 在运行 |
| `stopped` | 没在运行 |
| `dead` | pid 文件还在，进程已经没了；`lsv stop <名字>` 可以清理 |
| `conflict` | 端口被另一个已登记的服务占着，先停那个 |
| `missing` | 容器或 compose 文件不存在 |

## 开机自启

```bash
lsv enable <名字>     # 生成 systemd 用户单元并启用；docker 服务改成 restart=unless-stopped
lsv disable <名字>    # 取消
make boot             # 给所有未归档的服务都设上开机自启
```

前提条件是执行过一次 `sudo loginctl enable-linger $USER`（`lsv doctor` 会检查）。

用了 systemd 的服务，`lsv logs` 会改读 journalctl。

### WSL 注意

- 开机后 WSL 发行版要先被拉起来，里面的 systemd 才会运行。可以在 Windows 计划任务里执行一次 `wsl.exe -d <发行版> true`。
- WSL 默认在最后一个终端关闭 15 秒后停掉发行版，后台服务会一起停。要让 WSL 常驻，在 `C:\Users\<用户>\.wslconfig` 里写：

  ```ini
  [wsl2]
  vmIdleTimeout=-1

  [general]
  instanceIdleTimeout=-1
  ```

  改完执行 `wsl --shutdown` 才生效。这一步会停掉所有正在运行的服务，而且对所有 WSL 2 发行版都生效。

## 常用网站

控制台顶部可以放一组常用链接。把 [sites.example.toml](sites.example.toml) 复制成 `sites.toml` 再填写，改完刷新页面就能看到。只支持 http(s) 链接，不要在 url 里写 token 或密码。

## 文件在哪

| 路径 | 内容 | 入库 |
|---|---|---|
| `services/*.toml` | 服务登记 | 否，只在本机 |
| `groups/*.toml` | 服务组定义 | 否，只在本机 |
| `logs/<名字>.log` | 服务输出 | 否 |
| `state/<名字>.pid` | lsv 启动的进程号 | 否 |
| `config.toml` | 端口池、doctor 忽略的端口 | 是 |
| `sites.toml` | 常用网站 | 否 |

每个目录里有一个 `*.example` 示例文件。换机器要重新登记服务。

## 容易踩的坑

- Python 服务的启动命令要带 `-u`（或设置 `PYTHONUNBUFFERED=1`），不然日志是空的。
- 删除 `services/*.toml` 只是取消登记，不会停掉正在运行的服务。不想在首页看到它，用 `lsv archive`。
- 不是用 lsv 启动的进程，只能靠端口认出来。

## 开发

```bash
make test    # 三套测试：CLI、检测器、Web 控制台
```

代码在 `lib/`：`lsv.py` 是命令行，`discover.py` 是服务检测，`dashboard.py` 和 `dashboard.html` 是控制台。改完代码要执行 `lsv restart lsv-ui`，控制台才会用上新代码。
