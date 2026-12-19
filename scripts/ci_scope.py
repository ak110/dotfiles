import json
import os
import subprocess

_CANDIDATE_REF_PREFIX = "refs/heads/ci-candidate/"


def _git_succeeds(*arguments: str) -> bool:
    return subprocess.run(["git", *arguments], check=False, capture_output=True).returncode == 0


def compare_base(event: str, current: str, ref: str = "") -> str:
    """増分を比べる検査（ファイル行数の予算、管理対象の設定の削除）へ渡す比較元のOIDを返す。  pyfltr: allow-comment

    PRは基点を使う。pushはpush前のOIDがcommitとして取得できればそれを使う（祖先かどうかは問わない）。
    統合候補の一時ブランチは作業ツリーごとに使い回し、push前のOIDは前の候補を指す。
    developのpushと同じ基点で比べて結果を再利用できるよう、候補では`origin/develop`とのmerge-baseを使う。
    強制pushで取得できない時と初回pushは、その旨を1行出して`origin/develop`とのmerge-baseに戻す。
    merge-baseも求められなければ空を返し、各検査の既定の比較元に任せる。
    """
    if event == "pull_request":
        return os.environ["PR_BASE_SHA"]
    if event != "push" or not current:
        return ""
    before = os.environ["BEFORE_SHA"]
    if ref.startswith(_CANDIDATE_REF_PREFIX):
        print("統合候補のため、比較元をorigin/developとのmerge-baseにする。")
    elif before and set(before) != {"0"}:
        if _git_succeeds("cat-file", "-e", f"{before}^{{commit}}"):
            return before
        print(f"push前のOID {before} を取得できないため、比較元をorigin/developとのmerge-baseにする。")
    else:
        print("初回pushのため、比較元をorigin/developとのmerge-baseにする。")
    result = subprocess.run(
        ["git", "merge-base", "refs/remotes/origin/develop", current],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return result.stdout.strip() if result.returncode == 0 else ""


def main() -> None:
    """GitHub Actionsの環境入力から判定結果を出力する。"""
    rust = browser = True
    event = os.environ["EVENT_NAME"]
    reason = "判定できない入力のため全体を実行する。"
    ref = os.environ["REF_NAME"] if event == "push" else ""
    integration = event == "push" and (
        ref in {"refs/heads/master", "refs/heads/develop"} or ref.startswith(("refs/heads/release/", _CANDIDATE_REF_PREFIX))
    )
    # 全件は統合先・公開・統合候補のpushとPRが持ち、作業ブランチへのpushだけが影響選択を使う。  pyfltr: allow-comment
    pytest_impact = event == "push" and not integration
    # developのpushの全件は依存の記録も取り、作業ブランチのCIの選定に使う（ci_pytest_fetch.py）。  pyfltr: allow-comment
    pytest_record = event == "push" and ref == "refs/heads/develop"
    if integration:
        reason = "master・develop・release・統合候補のbranchへのpushは全体を実行する。"
    elif event == "push" and (not os.environ["BEFORE_SHA"] or set(os.environ["BEFORE_SHA"]) == {"0"}):
        reason = "初回pushは全体を実行する。"
    elif event in {"push", "pull_request"}:
        try:
            base = os.environ["PR_BASE_SHA"] if event == "pull_request" else "refs/remotes/origin/develop"
            if not base or not os.environ["CURRENT_SHA"]:
                raise ValueError("比較元または対象のSHAがない")
            common = subprocess.run(
                ["git", "merge-base", base, os.environ["CURRENT_SHA"]],
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
            ).stdout.strip()
            changed = subprocess.run(
                ["git", "diff", "--name-only", "--no-renames", "-z", common, os.environ["CURRENT_SHA"], "--"],
                check=True,
                capture_output=True,
            ).stdout
            paths = [path.decode("utf-8", errors="surrogateescape") for path in changed.split(b"\0") if path]
            print("変更パス: " + json.dumps(paths, ensure_ascii=True))
            if not paths:
                raise ValueError("変更パスを取得できない")
            rust = browser = False
            categories = set()
            shared = {
                "Makefile",
                "mise.toml",
                "mise.lock",
                ".python-version",
                "Cargo.toml",
                "Cargo.lock",
                "rust-toolchain",
                "rust-toolchain.toml",
            }
            for path in paths:
                if (
                    path in shared
                    or path.startswith((".github/", ".cargo/"))
                    or path.endswith(("pyproject.toml", "uv.lock", ".py.lock"))
                ):
                    rust = browser = True
                    categories.add("共有・実行設定")
                elif path.startswith("rust/"):
                    rust = True
                    categories.add("Rust")
                elif path.endswith((".md", ".md.tmpl")):
                    categories.add("文書")
                elif path.endswith(".py") or path.startswith("agent-toolkit/agent_toolkit/_atk/serve/"):
                    browser = True
                    categories.add("Python・serve")
                else:
                    rust = browser = True
                    categories.add("未知のパス")
            reason = "変更領域: " + "、".join(sorted(categories))
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            rust = browser = True
            detail = str(error)
            if isinstance(error, subprocess.CalledProcessError) and error.stderr:
                stderr = error.stderr.decode("utf-8", errors="replace") if isinstance(error.stderr, bytes) else error.stderr
                detail += f": {stderr.strip()}"
            # GITHUB_OUTPUTの1行の値としても出すため、元の診断の改行を空白へ揃える。
            reason = "比較元・履歴・差分を確認できないため全体を実行する。理由: " + " ".join(detail.splitlines())
    print(f"Rust={str(rust).lower()}, browser={str(browser).lower()}, pytest_impact={str(pytest_impact).lower()}: {reason}")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(
            f"rust={str(rust).lower()}\nbrowser={str(browser).lower()}\n"
            f"pytest_impact={str(pytest_impact).lower()}\npytest_record={str(pytest_record).lower()}\n"
            f"scope_reason={reason}\n"
            f"compare_base={compare_base(event, os.environ['CURRENT_SHA'], ref)}\n"
        )


if __name__ == "__main__":
    main()
