# 本地服务的一键开关。真正的逻辑在 bin/lsv，这里只是常用命令的短名字。

SHELL := /bin/bash
LSV   := ./bin/lsv
S     ?=
D     ?=

.DEFAULT_GOAL := help
.PHONY: help up down restart status logs ui doctor boot discover ports test

help:
	@echo "make up              启动所有已登记服务"
	@echo "make down            停止所有服务"
	@echo "make restart         重启所有服务"
	@echo "make status          状态表"
	@echo "make ui              打开 Web 控制台"
	@echo "make logs S=<名字>    跟随某个服务的日志"
	@echo "make doctor          体检"
	@echo "make discover D=<目录> 扫描目录（不给 D 则扫运行中的）"
	@echo "make ports           端口分配表"
	@echo "make boot            生成并启用 systemd 单元（开机自启）"
	@echo "make test            跑三套测试"

up:
	@$(LSV) start --all

down:
	@$(LSV) stop --all

restart:
	@$(LSV) restart --all

status:
	@$(LSV) list

logs:
	@if [ -z "$(S)" ]; then echo "用法: make logs S=<服务名>"; exit 1; fi
	@$(LSV) logs -f "$(S)"

ui:
	@$(LSV) start lsv-ui >/dev/null 2>&1 || true
	@echo "控制台： http://127.0.0.1:8099"

doctor:
	@$(LSV) doctor

discover:
	@$(LSV) discover $(if $(D),--dir "$(D)",)

ports:
	@$(LSV) ports

boot:
	@$(LSV) install --all
	@$(LSV) enable --all
	@echo
	@echo "还差一步（只需做一次）："
	@echo "  sudo loginctl enable-linger $$USER"
	@echo "之后开机自动启动；想立刻拉起来用 'make up'。"

test:
	@./tests/test_lsv.sh
	@python3 -I tests/test_discover.py
	@python3 -I tests/test_dashboard.py
