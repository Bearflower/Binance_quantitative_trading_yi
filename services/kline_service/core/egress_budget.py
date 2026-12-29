"""本地服务只加载仓库的标准库配额模块，不引入交易客户端依赖。

镜像构建时直接复制同一份源文件到这里，不依赖仓库目录结构。
"""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import sys

_source = Path(__file__).resolve().parents[3] / 'shared' / 'egress_budget.py'
_spec = spec_from_file_location(__name__, _source)
_module = module_from_spec(_spec)
_spec.loader.exec_module(_module)
sys.modules[__name__] = _module
