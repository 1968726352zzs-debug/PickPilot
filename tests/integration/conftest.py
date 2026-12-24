"""真实 PostgreSQL 测试需要显式指定维护凭据别名，凭据值始终只从系统中读取。"""

import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--pg-admin-ref", help="仅供创建并清理本次 PostgreSQL 临时库的本机凭据别名")
