"""難読化した値を読めない旧バージョンのコードは、稼働中の旧バージョンの管理サービスと、使用中の旧バージョンの配布物の複製から起動した
`apiKeyHelper`が設定ファイルを直接読む。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

from agent_toolkit._atk import running_versions
from agent_toolkit._common import agents_generation_index

OBFUSCATED_READER_MINIMUM = (2, 351, 0)


def _reads_obfuscated(version: object) -> bool:
    if not isinstance(version, str):
        return False
    try:
        return agents_generation_index.version_tuple(version) >= OBFUSCATED_READER_MINIMUM
    except ValueError:
        return False


def ready() -> bool:
    return running_versions.all_support(lambda version, _root: _reads_obfuscated(version))
