"""只读检查成交采集水位，不加载采集器、网络客户端或数据库。"""
import argparse
import json
from pathlib import Path
import time

DEFAULT_HEALTH_PATH = '/app/logs/execution-facts-health.json'


def healthy(path, now_ms=None):
    try:
        row=json.loads(Path(path).read_text())
        now_ms=int(time.time()*1000) if now_ms is None else now_ms
        return (isinstance(row, dict) and row.get('complete') is True and type(row.get('observed_at_ms')) is int
                and 0<=now_ms-row['observed_at_ms']<=90000
                and type(row.get('common_covered_until_ms')) is int
                and 0<=now_ms-row['common_covered_until_ms']<=120000)
    except (OSError,ValueError,TypeError):
        return False


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--health-path', default=DEFAULT_HEALTH_PATH)
    raise SystemExit(0 if healthy(parser.parse_args().health_path) else 1)
