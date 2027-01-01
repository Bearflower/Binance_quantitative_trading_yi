# StratTuneAI 多策略AI调优系统 Dockerfile
FROM python:3.10-slim

ARG PIP_INDEX_URL=

# 时区与 Python 环境变量
ENV TZ=Asia/Shanghai \
    PYTHONPATH="/app:/app/ai_tuner" \
    PYTHONUNBUFFERED=1

RUN ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone

WORKDIR /app

# 安装系统依赖（asyncpg 编译需要 gcc）
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    && rm -rf /var/lib/apt/lists/*

# 安装 Python 依赖
COPY ai_tuner/requirements.txt /app/ai_tuner/
RUN pip install --no-cache-dir ${PIP_INDEX_URL:+--index-url $PIP_INDEX_URL} -r /app/ai_tuner/requirements.txt

# 复制应用代码
COPY ai_tuner/ /app/ai_tuner/
COPY shared/ /app/shared/
COPY scripts/ai_tuner_mvp.py /app/scripts/ai_tuner_mvp.py
# 三策略月结在授权前检查退役策略的持仓、占用和开仓权限。
COPY scripts/ops/four_strategy.py /app/scripts/ops/four_strategy.py
# Classic ownership maintenance reuses the reviewed economic ledger replay.
COPY scripts/reconcile_income_attribution.py scripts/audit_algo_attribution.py scripts/export_execution_facts.py scripts/report_economic_ledger.py /app/scripts/

# 复制 VERSION 文件（部署时生成，用于版本验证）
COPY VERSION /app/VERSION

# 复制策略配置文件（适配器运行需要读取配置）
# 顺序与 ai_tuner/config.yaml 的 strategies 声明保持一致：
# btc_eth（旧契约）→ btc_eth_aggressive（MVP 候选，新契约）→ grid → hrs（MVP 候选，新契约）→ new_coin
COPY strategies/btc_eth/config.yaml /app/strategies/btc_eth/config.yaml
COPY strategies/btc_eth_aggressive/config.yaml /app/strategies/btc_eth_aggressive/config.yaml
COPY strategies/grid/config.yaml /app/strategies/grid/config.yaml
COPY strategies/hrs/config.yaml /app/strategies/hrs/config.yaml
COPY strategies/new_coin/config.yaml /app/strategies/new_coin/config.yaml

# 调优/资格回放直接复用实盘纯计算核心，不能依赖宿主代码目录挂载补齐。
COPY strategies/hrs/ /app/strategies/hrs/
COPY strategies/btc_eth_aggressive/ /app/strategies/btc_eth_aggressive/

# 构建期验证实际入口及两套回放适配器；仅导入，不连接账户或启动任务。
RUN python -c "import ai_tuner.main; import ai_tuner.snapshots.cli; import ai_tuner.funding_schedule.cli; import ai_tuner.replay.adapters.hrs; import ai_tuner.replay.adapters.mtpcs_aggressive; import shared.accounting.classic_attribution; import ai_tuner.allocation.classic_publication; import ai_tuner.allocation.three_publication; from scripts.ops.four_strategy import INVENTORY"

# 创建日志目录
RUN mkdir -p /app/logs

# 健康检查
HEALTHCHECK --interval=30s --timeout=10s --retries=3 --start-period=10s \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8777/api/v1/health')" || exit 1

# 切换到非 root 用户
RUN useradd -m -u 1000 tuner && chown -R tuner:tuner /app
USER 1000:1000

# 启动命令
CMD ["python", "/app/ai_tuner/main.py"]
