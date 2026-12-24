"""Bashのコマンドの書き方の表。行を足すと、hookと集計の全部の検査がその書き方で確かめられる。コマンドの読み方の不具合を直した
時は、検査ごとの試験ではなくここへ書き方を足す。 pyfltr: allow-comment(判断の理由)
"""

EXECUTED = [
    "CHANGE",
    "( cd /x && CHANGE )",
    "{ CHANGE; }",
    "! CHANGE",
    "for i in a b; do CHANGE; done",
    "for i in a b\ndo\nCHANGE\ndone",
    "while true; do CHANGE; break; done",
    "x=(a b); CHANGE",
    "x+=(a 'b)'); CHANGE",
    "if [[ $x =~ ^(a|b)$ ]]; then CHANGE; fi",
    "case $x in a|b) CHANGE;; esac",
    "cat > memo.md <<'E'\nit's; a (memo\nE\nCHANGE",
    "bash <<'E'\nCHANGE\nE",
    "main() { CHANGE; }; main",
    "bash -c '{ CHANGE; }'",
    'echo "a;b" # note; |\nCHANGE',
    "ls a/{b,c}.py; CHANGE",
    "timeout 5 CHANGE",
    "timeout -k 5 --signal=KILL --foreground 10 CHANGE",
    "sudo -n -u root CHANGE",
]
DATA = [
    "echo 'CHANGE'",
    "printf '%s\\n' 'x; CHANGE'",
    "grep -rn 'CHANGE' docs | head -5",
    "rg -n 'CHANGE' docs; bash build.sh",
    "cat > memo.md <<'E'\nCHANGE\nE",
    "cat > memo.md <<'E'\n$(CHANGE)\nE\ngit add memo.md",
    "x=('CHANGE'); ls",
    "main() { CHANGE; }; ls",
    "# CHANGE\nls",
    "git tag -a v1 -m 'CHANGE'",
]
