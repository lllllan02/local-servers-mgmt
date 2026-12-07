#!/usr/bin/env bash
# lsv 的端到端测试。不碰真实注册表：通过 LSV_ROOT / LSV_UNIT_DIR 指向临时目录。
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMP="$(mktemp -d)"
export LSV_ROOT="$TMP"
export LSV_UNIT_DIR="$TMP/units"
export NO_COLOR=1
PORT="$(python3 -I -c 'import socket;s=socket.socket();s.bind(("127.0.0.1",0));print(s.getsockname()[1]);s.close()')"
PORT2="$(python3 -I -c 'import socket;s=socket.socket();s.bind(("127.0.0.1",0));print(s.getsockname()[1]);s.close()')"
mkdir -p "$TMP/www"
printf 'hello\n' > "$TMP/www/index.html"

PASS=0
FAIL=0
CURRENT=""

lsv() { python3 -I "$REPO/lib/lsv.py" "$@"; }

check() {
  local desc="$1"; shift
  if "$@" >/dev/null 2>&1; then
    PASS=$((PASS + 1))
  else
    FAIL=$((FAIL + 1))
    printf 'FAIL [%s] %s\n' "$CURRENT" "$desc"
  fi
}

check_out() { # desc, needle, cmd...
  local desc="$1" needle="$2"; shift 2
  local out
  out="$("$@" 2>&1)"
  if printf '%s' "$out" | grep -qF -- "$needle"; then
    PASS=$((PASS + 1))
  else
    FAIL=$((FAIL + 1))
    printf 'FAIL [%s] %s\n  期望包含: %s\n  实际输出: %s\n' "$CURRENT" "$desc" "$needle" "$out"
  fi
}

check_fail() { # desc, cmd... (期望非零退出)
  local desc="$1"; shift
  if "$@" >/dev/null 2>&1; then
    FAIL=$((FAIL + 1))
    printf 'FAIL [%s] %s（本应失败却成功）\n' "$CURRENT" "$desc"
  else
    PASS=$((PASS + 1))
  fi
}

check_absent() { # desc, needle, cmd... (期望输出里没有)
  local desc="$1" needle="$2"; shift 2
  local out
  out="$("$@" 2>&1)"
  if printf '%s' "$out" | grep -qF -- "$needle"; then
    FAIL=$((FAIL + 1))
    printf 'FAIL [%s] %s\n  不应包含: %s\n  实际输出: %s\n' "$CURRENT" "$desc" "$needle" "$out"
  else
    PASS=$((PASS + 1))
  fi
}

cleanup() {
  lsv stop demo >/dev/null 2>&1 || true
  lsv stop demo2 >/dev/null 2>&1 || true
  lsv stop desk >/dev/null 2>&1 || true
  lsv stop ga gb gc >/dev/null 2>&1 || true
  rm -rf "$TMP"
}
trap cleanup EXIT

# ---------------------------------------------------------------- 1. 空注册表
CURRENT="空注册表"
check_out "list 提示如何添加" "还没有登记任何服务" lsv list
check_out "无参数等于 list" "还没有登记任何服务" lsv

# ---------------------------------------------------------------- 2. add
CURRENT="add"
check "add 成功" lsv add demo --dir "$TMP/www" --cmd "python3 -I -u -m http.server $PORT --bind 127.0.0.1" --port "$PORT" --desc "测试服务"
check "toml 文件存在" test -f "$TMP/services/demo.toml"
check_fail "重复 add 失败" lsv add demo --dir "$TMP/www" --cmd "true"
check_fail "proc 缺 --cmd 失败" lsv add broken --dir "$TMP/www"
check_fail "docker 缺 --container 失败" lsv add d --kind docker

CURRENT="list"
check_out "列出 demo" "demo" lsv list
check_out "初始为 stopped" "stopped" lsv list
lsv list --json > "$TMP/out.json" 2>/dev/null
check "JSON 输出可解析" python3 -I -c "import json; d=json.load(open('$TMP/out.json')); assert d['demo']['port']==$PORT"

# ---------------------------------------------------------------- 3. start
CURRENT="start"
check "start 成功" lsv start demo
check "pid 文件存在" test -f "$TMP/state/demo.pid"
check_out "list 显示 running" "running" lsv list
check "端口已监听" bash -c "ss -tln | grep -q ':$PORT '"
check_out "重复 start 幂等" "已在运行" lsv start demo
check_out "status 详情" "python3" lsv status demo
check "日志文件已生成" test -f "$TMP/logs/demo.log"
check_out "日志含启动标记" "start:" lsv logs demo -n 20
check_out "日志含 http.server 输出" "Serving HTTP" lsv logs demo -n 20

# ---------------------------------------------------------------- 4. 端口冲突
CURRENT="端口冲突"
lsv add demo2 --dir "$TMP/www" --cmd "python3 -I -m http.server $PORT --bind 127.0.0.1" --port "$PORT" >/dev/null 2>&1
check_out "同端口启动被拒" "占用" lsv start demo2

# ---------------------------------------------------------------- 5. stop / restart
CURRENT="stop"
check "stop 成功" lsv stop demo
check "pid 文件已清理" bash -c "test ! -f '$TMP/state/demo.pid'"
check_out "list 回到 stopped" "stopped" lsv list
check_out "重复 stop 不报错" "本来就没在运行" lsv stop demo
check "端口已释放" bash -c "! ss -tln | grep -q ':$PORT '"

CURRENT="restart"
check "restart 成功" lsv restart demo
check_out "restart 后 running" "running" lsv list
check "stop 后清理" lsv stop demo

# ---------------------------------------------------------------- 6. 未登记服务/端口
CURRENT="错误处理"
check_fail "未知服务 start 失败" lsv start nope
check_out "未知服务有提示" "没有登记名为" lsv start nope
check_out "未知服务日志有提示" "没有登记名为" lsv logs nope

# ---------------------------------------------------------------- 7. 坏 TOML 不影响其它
CURRENT="坏 TOML"
printf 'name = "oops"\nkind = "proc"\n' > "$TMP/services/broken2.toml"
check_out "报告缺字段" "缺少字段" lsv list
check_out "其它服务仍加载" "demo" lsv list
check_fail "start 在注册表有错时拒绝" lsv start demo
rm -f "$TMP/services/broken2.toml"

# ---------------------------------------------------------------- 8. install
CURRENT="install"
check "install 成功" lsv install demo
UNIT="$TMP/units/lsv-demo.service"
check "单元文件存在" test -f "$UNIT"
check_out "单元含 WorkingDirectory" "WorkingDirectory=$TMP/www" grep -F "WorkingDirectory=$TMP/www" "$UNIT"
check_out "单元含启动命令" "http.server $PORT" grep -F "http.server $PORT" "$UNIT"
check_out "单元含 WantedBy" "WantedBy=default.target" grep -F "WantedBy=default.target" "$UNIT"
check "uninstall 成功" lsv uninstall demo
check "单元文件已删除" test ! -f "$UNIT"

# ---------------------------------------------------------------- 9. doctor / port
CURRENT="doctor"
check_out "doctor 能跑" "开机自启" lsv doctor
CURRENT="port"
check_out "port 查询空闲端口" "没有在监听" lsv port "$PORT"

# ---------------------------------------------------------------- 10. 批量启停
CURRENT="批量启停"
rm -f "$TMP/services/demo2.toml"
check "start --all 成功" lsv start --all
check_out "启动后 running" "running" lsv list
check_out "重复 start 不报错" "已在运行" lsv start --all
check "stop --all 成功" lsv stop --all
check_out "全部 stopped" "stopped" lsv list
check "restart --all 成功" lsv restart --all
check_out "restart 后 running" "running" lsv list
check "再次 stop --all" lsv stop --all
check_fail "无名字无 autostart 时 start 报错" lsv start
lsv add demo3 --dir "$TMP/www" --cmd "sleep 300" >/dev/null 2>&1
check "start 可一次给多个名字" lsv start demo demo3
check_out "多个名字都启动了" "running" lsv status demo3
check "stop 可一次给多个名字" lsv stop demo demo3
check_out "多个名字都停了" "stopped" lsv status demo3
check_fail "多个名字里有未知服务时报错" lsv start demo nosuch
rm -f "$TMP/services/demo3.toml"

# ---------------------------------------------------------------- 11. 端口池
CURRENT="端口池"
check_out "ports 显示池" "20000" lsv ports
check "add --port auto" lsv add autop --dir "$TMP/www" \
  --cmd "python3 -I -u -m http.server {port} --bind 127.0.0.1" --port auto
AUTOPORT=$(python3 -I -c "import tomllib;print(tomllib.load(open('$TMP/services/autop.toml','rb'))['port'])")
check "端口落在池内" test "$AUTOPORT" -ge 20000 -a "$AUTOPORT" -le 20099
check_out "url 自动补全" "url = \"http://127.0.0.1:$AUTOPORT\"" grep -F "http://127.0.0.1:$AUTOPORT" "$TMP/services/autop.toml"
check "启动成功" lsv start autop
check "监听分配的端口" bash -c "ss -tln | grep -q ':$AUTOPORT '"
check_out "{port} 已替换" "http.server $AUTOPORT" lsv logs autop -n 10
check "停止" lsv stop autop
check_out "assign 分配新端口" "已分配" lsv ports --assign demo
check_fail "端口池用尽时报错" lsv ports --assign nosuch

CURRENT="端口占位"
lsv add urlph --dir "$TMP/www" --url "http://127.0.0.1:{port}" --port auto \
  --cmd "python3 -I -u -m http.server {port}" >/dev/null 2>&1
URLPHPORT=$(python3 -I -c "import tomllib;d=tomllib.load(open('$TMP/services/urlph.toml','rb'));print(d['port'])")
check_out "status 里的地址替换 {port}" \
  "http://127.0.0.1:$URLPHPORT" lsv status urlph
check_out "注册表里保留占位符" \
  "url = \"http://127.0.0.1:{port}\"" grep -F 'url = "http://127.0.0.1:{port}"' "$TMP/services/urlph.toml"
rm -f "$TMP/services/urlph.toml"

lsv add noport --dir "$TMP/www" --cmd "python3 -I -u -m http.server {port}" >/dev/null 2>&1
check_out "{port} 无端口时明确报错" "没有设置 port" lsv start noport
check_out "报错后不留 pid 文件" "stopped" lsv list
rm -f "$TMP/services/noport.toml"   # 后面批量启动不再需要它（无端口会失败）

# ---------------------------------------------------------------- 12. 归档
CURRENT="归档"
check "archive 成功" lsv archive demo
check_out "重复 archive 幂等" "已经是归档状态" lsv archive demo
check_out "toml 里记录 archived" "archived = true" grep -F "archived = true" "$TMP/services/demo.toml"
check_absent "list 默认隐藏归档服务" "demo" lsv list
check_out "list --all 显示归档标记" "（归档）" lsv list --all
check_out "list 汇总提示归档数" "另有 1 个已归档" lsv list
check_out "status 仍可查看" "归档" lsv status demo
check_out "JSON 保留 archived" "\"archived\": true" lsv list --json
check "start 归档服务仍可手动启动" lsv start demo
check_out "归档服务运行中" "running" lsv status demo
check "stop 归档服务" lsv stop demo
lsv start --all >/dev/null 2>&1 || true
check_out "批量启动没有带起归档服务" "stopped" lsv status demo
lsv stop --all >/dev/null 2>&1 || true
check "unarchive 成功" lsv unarchive demo
check_out "重复 unarchive 幂等" "已经是未归档状态" lsv unarchive demo
check_out "归档标记已移除" "archived = false" grep -F "archived = false" "$TMP/services/demo.toml"
check_out "unarchive 后回到列表" "demo" lsv list
check_fail "归档未知服务失败" lsv archive nosuch

# ---------------------------------------------------------------- 13. 桌面应用（open）
CURRENT="桌面应用"
DESK="$TMP/desk-open.txt"
check "add --open 成功" lsv add desk --dir "$TMP/www" --cmd "sleep 300" \
  --open "echo opened >> $DESK" --desc "假桌面应用"
check_out "toml 里记录 open" "open = \"echo opened >> $DESK\"" \
  grep -F "open = \"echo opened >> $DESK\"" "$TMP/services/desk.toml"
check_absent "桌面应用不占端口" "port =" cat "$TMP/services/desk.toml"
check_out "status 显示打开命令" "打开" lsv status desk
check_out "open 顺带启动" "started desk" lsv open desk
check "open 后服务在跑" bash -c "test -f '$TMP/state/desk.pid'"
check "open 命令被执行" test -s "$DESK"
check_out "再 open 只置前不重启" "opened desk" lsv open desk
check_absent "再 open 不重复启动" "started desk" lsv open desk
check "open 命令被执行三次" bash -c \
  "for i in \$(seq 20); do [ \$(wc -l < '$DESK') -ge 3 ] && exit 0; sleep 0.1; done; exit 1"
check "停止桌面应用" lsv stop desk
rm -f "$TMP/services/desk.toml"

# ---------------------------------------------------------------- 14. 统一「打开」：Web 也走它
CURRENT="统一打开（Web）"
lsv add webo --dir "$TMP/www" \
  --cmd "python3 -I -u -m http.server $PORT --bind 127.0.0.1" \
  --port "$PORT" --url "http://127.0.0.1:{port}" >/dev/null 2>&1
export LSV_BROWSER="echo"          # 假浏览器：把地址打到日志里
check "Web 服务没有 open 命令也能打开" lsv open webo
check "Web 服务被顺带启动" bash -c "ss -tln | grep -q ':$PORT '"
check_out "交给浏览器的是真实地址" "http://127.0.0.1:$PORT" lsv logs webo -n 20
check_out "日志记录 open 动作" "open: echo" lsv logs webo -n 20
check_out "在跑时再打开不重复启动" "opened http" lsv open webo
check "停止 Web 服务" lsv stop webo
unset LSV_BROWSER
rm -f "$TMP/services/webo.toml"

lsv add noface --dir "$TMP/www" --cmd "sleep 300" --desc "没有界面" >/dev/null 2>&1
check_fail "没有界面可开的服务 open 失败" lsv open noface
check_out "提示没有能打开的界面" "没有能打开的界面" lsv open noface
rm -f "$TMP/services/noface.toml"

# ---------------------------------------------------------------- 15. DBX 深链
CURRENT="DBX 深链"
DBXENV="$TMP/dbx.env"
cat > "$DBXENV" <<'EOF'
MYSQL_USER=app
MYSQL_PASSWORD='p@ss&word/+='
MYSQL_DATABASE=demo_db
EOF
DBX_OPEN="$REPO/bin/dbx-open"
check_out "按类型读取 MYSQL_* 凭据" "user=app" \
  "$DBX_OPEN" --print --type mysql --port 20005 --name demo-db --env-file "$DBXENV"
check_out "密码做 URL 编码" "password=p%40ss%26word%2F%2B%3D" \
  "$DBX_OPEN" --print --type mysql --port 20005 --env-file "$DBXENV"
check_out "带上数据库名" "database=demo_db" \
  "$DBX_OPEN" --print --type mysql --port 20005 --env-file "$DBXENV"
check_out "默认是一次性连接" "one_time=true" \
  "$DBX_OPEN" --print --type mysql --port 20005 --env-file "$DBXENV"
check_absent "可关掉一次性连接" "one_time=" \
  "$DBX_OPEN" --print --type mysql --port 20005 --env-file "$DBXENV" --no-one-time
check_out "端口原样带入" "port=20005" \
  "$DBX_OPEN" --print --type mysql --port 20005 --env-file "$DBXENV"
check_fail "凭据文件不存在时报错" \
  "$DBX_OPEN" --print --port 20005 --env-file "$TMP/no-such.env"

# ---------------------------------------------------------------- 16. 服务组
CURRENT="服务组"
lsv add ga --dir "$TMP/www" --cmd "sleep 300" >/dev/null 2>&1
lsv add gb --dir "$TMP/www" --cmd "sleep 300" >/dev/null 2>&1
check "group add 成功" lsv group add pair ga gb --desc "测试组"
check_out "组文件记录成员顺序" 'members = ["ga", "gb"]' \
  grep -F 'members = ["ga", "gb"]' "$TMP/groups/pair.toml"
check_out "组文件记录描述" 'description = "测试组"' \
  grep -F 'description = "测试组"' "$TMP/groups/pair.toml"
check_out "group list 显示组描述" "测试组" lsv group list
check_out "group list 列出成员" "ga" lsv group list
check "group start 启动整组" lsv group start pair
check_out "ga 在运行" "running" lsv status ga
check_out "gb 在运行" "running" lsv status gb
check_out "重复 group start 幂等" "已在运行" lsv group start pair
check_out "list 显示所属组" "pair" lsv list
check "group stop 停止整组" lsv group stop pair
check_out "ga 已停止" "stopped" lsv status ga
check_out "gb 已停止" "stopped" lsv status gb
check "group restart 整组重启" lsv group restart pair
check_out "重启后在运行" "running" lsv status ga
lsv group stop pair >/dev/null 2>&1
check_fail "未知组操作失败" lsv group start nosuch
check_out "未知组有提示" "没有登记名为" lsv group start nosuch
check_fail "未知成员不能建组" lsv group add bad ga nosuch
check_fail "组名重复" lsv group add pair ga gb
check_fail "成员重复" lsv group add dup ga ga
check_fail "成员只能属于一个组" lsv group add other gb
check_fail "entry 必须在成员里" lsv group add e1 ga gb --entry nosuch
lsv add gc --dir "$TMP/www" --cmd "sleep 300" >/dev/null 2>&1
check "子组 add 成功" lsv group add pair-sub gc --parent pair --desc "子组"
check_out "子组文件记录 parent" 'parent = "pair"' \
  grep -F 'parent = "pair"' "$TMP/groups/pair-sub.toml"
check_out "group list 缩进显示子组" "  pair-sub" lsv group list
check "父组启动带上子组" lsv group start pair
check_out "子组服务在运行" "running" lsv status gc
check "父组停止带上子组" lsv group stop pair
check_out "子组服务已停止" "stopped" lsv status gc
check_fail "父组不存在不能建子组" lsv group add badsub gc --parent nosuch
check "子组删除成功" lsv group rm pair-sub
check "group rm 成功" lsv group rm pair
check "组文件已删除" test ! -f "$TMP/groups/pair.toml"
check_out "删除组不影响服务" "ga" lsv status ga
rm -f "$TMP/services/ga.toml" "$TMP/services/gb.toml" "$TMP/services/gc.toml"

# ---------------------------------------------------------------- 17. 状态批量查询
CURRENT="状态批量查询"
FAKEBIN="$TMP/fakebin"
mkdir -p "$FAKEBIN"
DOCKER_CALLS="$TMP/docker.calls"
cat > "$FAKEBIN/docker" <<'EOF'
#!/bin/sh
printf '%s\n' "$*" >> "$DOCKER_CALLS"
case "$1" in
  inspect) printf '/fake-docker true\n' ;;
  compose)
    printf '%s\n' '{"Service":"web","State":"running","ID":"abcdef123456"}'
    printf '%s\n' '{"Service":"api","State":"exited","ID":"fedcba654321"}'
    ;;
esac
EOF
chmod +x "$FAKEBIN/docker"
printf 'services: {}\n' > "$TMP/compose.yaml"
cat > "$TMP/services/fake-docker.toml" <<'EOF'
name = "fake-docker"
description = "假 docker 容器"
kind = "docker"
container = "fake-docker"
EOF
for spec in "fake-compose-web web" "fake-compose-api api"; do
  set -- $spec
  cat > "$TMP/services/$1.toml" <<EOF
name = "$1"
description = "假 compose 服务"
kind = "compose"
dir = "$TMP/www"
file = "$TMP/compose.yaml"
service = "$2"
EOF
done
OLD_PATH="$PATH"
export PATH="$FAKEBIN:$PATH"
export DOCKER_CALLS
lsv list > "$TMP/list.out" 2>&1
check_out "docker 服务状态" "fake-docker" cat "$TMP/list.out"
check_out "compose 运行中" "running" cat "$TMP/list.out"
check_out "compose 已停止" "stopped" cat "$TMP/list.out"
check "compose 文件只查一次" bash -c \
  "test \$(grep -c '^compose -f' '$DOCKER_CALLS') -eq 1"
check "docker inspect 只查一次" bash -c \
  "test \$(grep -c '^inspect ' '$DOCKER_CALLS') -eq 1"
export PATH="$OLD_PATH"
unset DOCKER_CALLS
rm -f "$TMP/services/fake-docker.toml" "$TMP/services/fake-compose-web.toml" \
      "$TMP/services/fake-compose-api.toml"

# ---------------------------------------------------------------- 结果
echo
echo "passed: $PASS  failed: $FAIL"
[ "$FAIL" -eq 0 ]
