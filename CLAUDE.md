# local-servers：给 Claude 的工作约定

这个仓库是用户本机所有长期服务的登记册。用户不写 TOML，也不敲命令：他在网页上点，或者说一句话，剩下的由你完成。下面的规则直接照做，不用逐条问。用法细节见 README.md。

## 硬性规则

- **不要执行 `make down` 或 `lsv stop --all`。** 它会把 cloudcli（3001）一起停掉，用户当前的对话也就断了。要停服务就按名字停。
- **不要重启 cloudcli（3001）。** 用户的会话很可能跑在它里面。动手前用 `ps -o pid,ppid,comm -p $$` 往上追进程树，祖先里有 cloudcli 就不能动它。需要重启时，请用户自己在外部终端做。
- **`services/*.toml` 是唯一事实来源。** 不要另建数据库或状态文件。
- **新服务用端口池。** 用 `--port auto`，命令和 url 里写 `{port}`。不要随手写一个端口。换端口用 `lsv ports --assign <名字>`，再 `lsv restart <名字>`。
- **`autostart` 默认是 false。** 只有用户明确说要开机自启才设成 true，同时提醒前提条件 `sudo loginctl enable-linger $USER`。
- **`notes` 里不写明文密码、token、auth code**，只写账号存在哪。以前 siyuan 的 `run` 字段里出现过明文 accessAuthCode。
- **删服务前先查数据在哪。** 用 `docker inspect <容器> --format '{{range .Mounts}}...'` 区分 bind mount 和 volume。bind mount 的数据在宿主机上，删容器不会删数据。删数据是另一件事，必须单独确认。
- **`conflict` 状态不是 bug。** 它说明端口被另一个已登记的服务占着，先停那个服务。

## 常见请求怎么做

**"某某目录下有新服务"**

1. 先看，不写：`./bin/lsv discover --dir <目录>`
2. 把候选的名字、端口、依据告诉用户。端口明显不对或命令不像，先问一句。
3. 用户确认后再写：`./bin/lsv discover --dir <目录> --write`
4. 告诉用户登记了什么，并说明只是登记，还没有启动。

**"看看还有什么没接管的"**：执行 `./bin/lsv discover`（不带 `--dir`），它扫的是正在监听的端口和容器。

**用户描述了一个服务，但目录里没有能识别的工程文件**：用 `lsv add`，不要手写 TOML。

```bash
./bin/lsv add <kebab-case 名字> --dir <绝对路径> --cmd '<启动命令，端口写 {port}>' \
  --port auto --desc '<一句话>' --notes '<数据在哪、依赖什么>' [--start]
```

桌面应用（没有端口、要弹窗口）不传 `--port`，改用 `--open '<打开命令>'`：

```bash
./bin/lsv add cc-switch --dir ~ --cmd 'cc-switch' --open 'cc-switch' --desc '<一句话>'
```

页面上的「打开」按钮和 `lsv open <名字>` 都是先确保服务在运行，再打开界面：Web 服务开浏览器打开 `url`，桌面应用执行 `open` 命令。

## 改代码之后

1. 三套测试全部通过才算完成：`make test`（CLI 107 项、检测器 17 项、Web 32 项）。测试通过 `LSV_ROOT` 和 `LSV_UNIT_DIR` 指向临时目录，不会碰真实注册表。
2. 改了 `lib/` 下的代码，必须执行 `./bin/lsv restart lsv-ui`。控制台是常驻进程，不重启的话网页按钮还在跑旧代码。以前就因为这个，`{port}` 替换没生效，服务以 exit 2 退出。

代码结构：`lib/lsv.py` 是命令行（注册表、状态、启停、systemd 单元），`lib/discover.py` 是检测器，`lib/dashboard.py` 和 `lib/dashboard.html` 是 Web 控制台（只绑 127.0.0.1，用 token 鉴权）。

## 本机环境

- WSL2，systemd 是 PID 1。linger 已在 2026-12-02 打开，用户级单元可以脱离登录运行。
- WSL 默认在最后一个 `wsl.exe` 客户端退出 15 秒后停掉发行版，systemd 服务会一起停。已经在 `C:\Users\sutongbo\.wslconfig` 里设了 `instanceIdleTimeout=-1` 和 `vmIdleTimeout=-1`，WSL 现在常驻。
- 可用：`tmux`、`docker`、`python3.12`、`ss`、PyYAML。没有 pm2 和 supervisor。
- Python 服务写日志文件时是块缓冲，启动命令必须带 `-u` 或设置 `PYTHONUNBUFFERED=1`。
