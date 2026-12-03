# local-servers — 给 Claude 的工作约定

这个仓库是用户本机所有长期服务的登记册。用户**不写 TOML、不执行命令**，
他看到网页或说一句话，剩下的由你完成。以下规则照做，不要逐条问。

## 用户说"某某目录下有新服务"时

1. 先看，不写：

   ```bash
   ./bin/lsv discover --dir <目录>
   ```

2. 把候选表念给用户（名字、端口、依据），有问题（端口明显不对、命令不像）
   先问一句再写。
3. 确认后写：

   ```bash
   ./bin/lsv discover --dir <目录> --write
   ```

4. 报告登记了什么，以及"只登记、没启动"这一点。

用户说"帮我看看还有什么没接管的"，就跑不带 `--dir` 的 `lsv discover`，
它扫的是正在监听的端口和容器。

## 用户描述了一个服务，但目录里没有可识别的工程文件时

用 `lsv add`，不要手拼 TOML：

```bash
./bin/lsv add <kebab-case 名字> \
  --dir <绝对路径> --cmd '<启动命令>' \
  --port <端口> --url http://127.0.0.1:<端口> \
  --desc '<一句话>' --notes '<数据在哪、依赖什么>' \
  [--autostart] [--start]
```

**桌面应用（GUI：没有端口、要弹窗口）加 `--open`、不传 `--port`**：页面上的「打开」
按钮对它是「没在跑先启动，再执行 `open` 把窗口置前」；Web 服务的「打开」则是启动后
在浏览器打开 `url`。两种服务同一个按钮、同一个 `lsv open <名字>`，端口列只是信息。

```bash
./bin/lsv add cc-switch --dir ~ --cmd 'cc-switch' --open 'cc-switch' --desc '<一句话>'
```

## 硬性规则

- **不要执行 `make down` / `lsv stop --all`。** 它会把 cloudcli（3001）一起停掉，
  也就掐断了用户当前的对话。需要停某个服务时按名字单独停。
- **`services/*.toml` 是唯一事实来源。** 不要另建数据库或状态文件。
- **新服务默认用端口池，不要随手拍一个端口。** `config.toml` 的
  `[ports] pool` 是分配表，用 `--port auto` 取下一个空闲端口，命令里写
  `{port}` 占位（`lsv` 启动时会替换）。看分配表用 `./bin/lsv ports`，
  改某个服务的端口用 `./bin/lsv ports --assign <名字>` 再 `lsv restart`。
- **`autostart` 默认 false。** 只在用户明确说要开机自启时才设 true，
  并且要提醒他 `sudo loginctl enable-linger $USER` 这条前置条件。
- **不要重启 `cloudcli`（3001）。** 用户的对话会话很可能就跑在它里面，
  重启等于掐断正在进行的对话。动手前先看进程树：
  `ps -o pid,ppid,comm -p $$` 往上追，若祖先里有 cloudcli 就不能重启它。
  需要重启时让用户自己在外部终端做。
- **`notes` 里不写明文密码、token、auth code。** 只写"账号存在哪"。
  （历史教训：siyuan 的 `run` 字段里曾带明文 accessAuthCode。）
- **删服务前先查数据在哪。** `docker inspect <容器> --format '{{range .Mounts}}...'`
  区分 bind mount 和 volume；bind mount 说明数据在宿主机，删容器不删数据。
  删数据是另一件事，必须单独确认。
- **端口可能被别的已登记服务占着。** 状态里的 `conflict` 不是 bug，
  是提醒你先停那个服务。

## 观测到的环境

- **改完 `lib/` 下的代码，必须 `./bin/lsv restart lsv-ui`。** 控制台是常驻进程，
  启动时就把 `lsv` 模块载入内存了；不重启的话网页上的按钮还在跑旧逻辑
  （踩过：`{port}` 替换没生效，服务以 exit 2 退出）。
- WSL2，systemd 是 PID 1。linger 已于 2026-12-02 打开（`Linger=yes`），用户级单元
  可以脱离登录运行。
- WSL 3.x 默认 `[general] instanceIdleTimeout=15000`：最后一个 `wsl.exe` 客户端退出
  15 秒后发行版会被销毁，systemd 服务一起没。已在 `C:\Users\sutongbo\.wslconfig`
  设 `instanceIdleTimeout=-1`、`vmIdleTimeout=-1`，WSL 常驻。
- 可用的：`tmux`、`docker`、`python3.12`、`ss`、PyYAML。没有 pm2/supervisor。
- Python 服务往日志文件写时是块缓冲，启动命令必须带 `-u` 或设 `PYTHONUNBUFFERED=1`。

## 改代码后必须做的

```bash
./tests/test_lsv.sh                 # CLI，107 项
python3 -I tests/test_discover.py   # 检测器，17 项
python3 -I tests/test_dashboard.py  # Web，32 项
# 或一次跑完：make test
```

三套全绿才算完成。测试用 `LSV_ROOT`/`LSV_UNIT_DIR` 指向临时目录，
不会碰真实注册表。

## 结构

- `lib/lsv.py` — CLI：注册表读写、状态推断、启停、systemd 单元生成
- `lib/discover.py` — 检测器：目录扫描 + 活体扫描
- `lib/dashboard.py` + `dashboard.html` — Web 控制台（只绑 127.0.0.1，token 鉴权）
- `services/*.toml` — 登记
- `logs/`、`state/` — 运行时产物，不入库
