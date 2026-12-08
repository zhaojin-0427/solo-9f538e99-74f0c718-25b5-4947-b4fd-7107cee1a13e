FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# 先装依赖（利用层缓存）
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 应用代码（含 app/templates、app/static）与随附样例
COPY app ./app
COPY samples ./samples

# 镜像卷 /data 由 docker-compose 以只读绑定挂载提供；
# 任务产物与临时目录挂载到 /app/var。
RUN mkdir -p /data/images /app/var/jobs /app/var/tmp

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=5s --start-period=12s --retries=5 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4).status==200 else 1)"

# 单进程 Flask（台架内网工具）；制包路由内有串行锁，指标口径稳定
CMD ["python", "-m", "app.server"]
