"""R22C3 —— 把 pg_support 里的 fixture 暴露给 tests/integration。

为什么需要这个文件：
  pg_support.py 是一个普通模块，它的 @pytest.fixture() 装饰器不会自动注册。
  只有在 conftest.py 里 import 进来，pytest 才会发现它们。

  另一种写法是把所有 fixture 直接写进 conftest.py，但那样这个模块就不能被
  scripts/ 里的探针脚本复用。这里选择"实现放模块，注册放 conftest"。
"""
from tests.integration.pg_support import pg_evidence  # noqa: F401
