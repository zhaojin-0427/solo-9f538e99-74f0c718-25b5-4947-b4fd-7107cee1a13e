.PHONY: help install image samples compile test e2e resource verify run up down logs clean

PY ?= python3
PORT ?= 8000

help:
	@echo "可用目标："
	@echo "  make install   安装 Flask（宿主机直接运行用）"
	@echo "  make image     生成 16 MiB 只读卷读回镜像 data/images/rp2040_readback.bin"
	@echo "  make samples   生成两个交付样例到 samples/"
	@echo "  make compile   语法编译检查"
	@echo "  make e2e       起服务并跑 30 项端到端实测（tools/e2e_check.py）"
	@echo "  make resource  逐页样例资源实测（RSS<=64MiB / 实读<=17MiB）"
	@echo "  make verify    用最新 e2e 下载产物做补齐后读回核对"
	@echo "  make run       宿主机直接启动 Flask（http://localhost:$(PORT)）"
	@echo "  make up        Docker Compose 构建并启动（主交付方式）"
	@echo "  make down      Docker Compose 停止"
	@echo "  make logs      查看 compose 日志"
	@echo "  make clean     清理本地任务产物与缓存（保留镜像与样例）"

install:
	$(PY) -m pip install -r requirements.txt

image:
	$(PY) tools/prepare_image.py

samples:
	$(PY) tools/make_samples.py

compile:
	$(PY) -m py_compile app/*.py tools/*.py

e2e: compile
	$(PY) tools/e2e_check.py --port 8011

resource:
	$(PY) tools/resource_check.py --port 8012

verify:
	$(PY) tools/verify_uf2.py \
	  --image data/images/rp2040_readback.bin \
	  --patch samples/patch_page_one_block.uf2 \
	  --uf2 /tmp/uf2-e2e/downloaded-good.uf2 \
	  --write-post /tmp/uf2-e2e/post-flash-readback.bin

run:
	UF2_PORT=$(PORT) $(PY) -m app.server

up:
	docker compose up --build -d
	@echo "已启动： http://localhost:$(PORT)"

down:
	docker compose down

logs:
	docker compose logs -f uf2-pack

clean:
	rm -rf app/__pycache__ tools/__pycache__
	find var/jobs -mindepth 1 -maxdepth 1 ! -name .gitkeep -exec rm -rf {} +
	find var/tmp -mindepth 1 -maxdepth 1 ! -name .gitkeep -exec rm -rf {} +
