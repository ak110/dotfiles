"""markdown-it-pyはブロック規則に入るたびにDEBUGレコードを出力し、1200行の計画を確認する1件のテストで約40万件に達して、
本来1秒未満のテストが8〜11秒かかっていた。
`log_level`を下げる案は、本リポジトリのコードのDEBUGログを失敗報告から失い、姉妹プロジェクトと同じ値にそろえた設定の
目的に反するため採らない。 pyfltr: allow-comment(判断の理由)
"""

import logging

import pytest


def raise_dependency_logger_levels() -> None:
    for name in ("filelock", "markdown_it"):
        logging.getLogger(name).setLevel(logging.INFO)


@pytest.fixture(name="_quiet_dependency_loggers", scope="session", autouse=True)
def quiet_dependency_loggers() -> None:
    raise_dependency_logger_levels()
