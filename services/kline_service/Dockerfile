FROM python:3.11-slim

ARG PIP_INDEX_URL=

WORKDIR /app

# 安装系统依赖
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libpq-dev \
    && rm -rf /var/lib/apt/lists/*

# 复制依赖文件
COPY services/kline_service/requirements.txt .

# 安装 Python 依赖
RUN pip install --no-cache-dir ${PIP_INDEX_URL:+--index-url $PIP_INDEX_URL} -r requirements.txt databases

# 复制共享模块（K 线服务自有共享模块，而非项目根目录 shared）
COPY services/kline_service/shared/ ./shared/

# 复制 K 线数据服务源代码
COPY services/kline_service/core/ ./core/
COPY shared/egress_budget.py /app/core/egress_budget.py
COPY services/kline_service/api/ ./api/
COPY services/kline_service/models/ ./models/
COPY services/kline_service/db/ ./db/
COPY services/kline_service/scripts/ ./scripts/
COPY services/kline_service/src/ ./src/

# 复制版本信息（部署五层验证需容器内 /app/VERSION 核对 DEPLOY_ID / GIT_COMMIT）
COPY VERSION /app/VERSION

# 设置 PYTHONPATH
ENV PYTHONPATH=/app:/app/src

# 创建日志目录
RUN mkdir -p /app/logs

# 暴露端口
EXPOSE 8000

# 健康检查：必须 HTTP 200 且 body.status == healthy（过期行情由 /health 返回 503）
HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD python -c "import requests, sys; r = requests.get('http://localhost:8000/api/v1/health', timeout=5); sys.exit(0 if r.status_code == 200 and r.json().get('status') == 'healthy' else 1)" || exit 1

# 启动命令
CMD ["uvicorn", "src.main:app", "--host", "0.0.0.0", "--port", "8000"]