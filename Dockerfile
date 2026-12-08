# 打样台纸型色阶校准表取表服务
# 同一镜像内包含 FastAPI 服务与写表进程 CLI（app.writer / app.proclock），
# 通过 docker compose exec api python -m app.writer ... 驱动写表演示。
FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    CALIB_DATA_DIR=/data

WORKDIR /app

# 先装依赖以利用构建缓存
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 拷贝应用代码与两种纸型样表
COPY app ./app
COPY samples ./samples

# 运行期数据目录（compose 中绑定挂载 ./var/data -> /data）
RUN mkdir -p /data/locks /data/good /data/staging /data/quarantine /data/archive /data/control

EXPOSE 8000

# 用标准库做健康检查，无需在镜像里装 curl
HEALTHCHECK --interval=5s --timeout=3s --start-period=8s --retries=10 \
    CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2); sys.exit(0 if r.status==200 else 1)"

# 单 worker：/proc/locks 中等待取表请求的线程归属本进程 TGID，
# 便于 /admin/locks 把“等锁请求”映射到 api 进程与纸型锁文件。
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
