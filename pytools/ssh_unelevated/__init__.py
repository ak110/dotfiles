# PYTHON_ARGCOMPLETE_OK
"""管理者グループのユーザーでWindowsのOpenSSHへ入ると、セッションはUACで昇格したtokenで動き、そこで書いたファイルを同じ
ユーザーの普段のプロセスが読めなくなりうる。 pyfltr: allow-comment(外部制約)
"""

from pytools.ssh_unelevated._cli import main  # noqa: F401  (entry-point再export)
