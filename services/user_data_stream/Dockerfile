FROM python:3.11-slim

ARG PIP_INDEX_URL=

WORKDIR /app

COPY services/user_data_stream/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir ${PIP_INDEX_URL:+--index-url $PIP_INDEX_URL} -r /tmp/requirements.txt

COPY VERSION /app/VERSION
COPY shared/egress_budget.py /app/shared/egress_budget.py
COPY services/user_data_stream /app/services/user_data_stream

ENV PYTHONPATH=/app
ENV PYTHONUNBUFFERED=1
ENV USER_DATA_BASE_DIR=/app

CMD ["python", "-m", "services.user_data_stream.cli", "serve"]
