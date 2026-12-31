_UNRELATED_WARNING = "warning: could not find /tmp, please create!"


def own_stderr(stderr: str) -> str:
    """Windowsでは、起動したGit付属のbashが、試すコマンドと無関係な警告をまれに標準エラーへ書く。
    pyfltr: allow-comment(外部制約)
    """
    return "".join(line for line in stderr.splitlines(keepends=True) if not line.rstrip().endswith(_UNRELATED_WARNING))
