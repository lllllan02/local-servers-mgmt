# 常用命令的短名字。真正的逻辑在 bin/lsv。
# 帮助里不列「停止所有」：它会连 cloudcli 一起停掉，请按名字停服务。

SHELL := /bin/bash
LSV   := ./bin/lsv
S     ?=
D     ?=

.DEFAULT_GOAL := help
.PHONY: help up down restart status logs ui doctor boot discover ports test

help:
	@echo "make ui               启动并打开 Web 控制台"
	@echo "make status           看所有服务状态"
	@echo "make logs S=<名字>     跟随某个服务的日志"
	@echo "make discover D=<目录> 扫描目录里的服务（不给 D 就扫正在运行的）"
	@echo "make ports            端口分配表"
	@echo "make doctor           体检"
	@echo "make up / restart     启动 / 重启所有未归档服务"
	@echo "make boot             所有未归档服务设为开机自启"
	@echo "make test             跑三套测试"
	@echo
	@echo "单个服务用 ./bin/lsv：lsv start|stop|restart|open|logs <名字>"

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
	@$(LSV) open lsv-ui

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
