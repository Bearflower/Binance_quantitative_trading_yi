"""宿主机巡检飞书回执严格 JSON 解析与 Webhook 读取测试。"""
import importlib.util
from pathlib import Path

import pytest

_MODULE_PATH = (Path(__file__).resolve().parents[2]
                / 'deployment' / 'host-inspection' / 'send_feishu_report.py')
_SPEC = importlib.util.spec_from_file_location('send_feishu_report', _MODULE_PATH)
report = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(report)


@pytest.mark.parametrize('body, expected', [
    ('{"code":0}', True),
    ('{"code": 0}', True),
    ('{"StatusCode": 0}', True),
    ('{"code":0,"StatusCode":0}', True),
    ('{"code":1,"StatusCode":0}', False),
    ('{"code":0,"StatusCode":1}', False),
    ('{"code":1}', False),
    ('{"StatusCode":1}', False),
    ('{"code":true}', False),
    ('not-json', False),
])
def test_receipt_ok(body, expected):
    assert report.receipt_ok(body) is expected


def test_read_webhook_from_protected_config(tmp_path):
    config = tmp_path / 'server_check.conf'
    config.write_text('OTHER=1\nFEISHU_WEBHOOK="https://example/hook"\n',
                      encoding='utf-8')
    assert report.read_webhook(str(config)) == 'https://example/hook'
