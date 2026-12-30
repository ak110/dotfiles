import json
import os
import subprocess
import typing

_REQUIRED_FILE_COUNT = 200
_WINDOWS_SUFFIXES = (".cmd", ".ps1", ".ps1.tmpl", ".win32.json")

_LANE_REF_PREFIX = "refs/heads/ci-lane/"
_FULL_CANDIDATE_REF_PREFIX = "refs/heads/ci-candidate/"
_CANDIDATE_REF_PREFIXES = (_FULL_CANDIDATE_REF_PREFIX, _LANE_REF_PREFIX)

SHARED_FILES = frozenset(
    {
        "Makefile",
        "mise.toml",
        "mise.lock",
        ".python-version",
        "Cargo.toml",
        "Cargo.lock",
        "rust-toolchain",
        "rust-toolchain.toml",
    }
)

RUST_TEST_INPUTS = frozenset({"agent-toolkit/agent_toolkit/_common/agents_db_storage.py"})
"""Rustの試験が`include_str!`で読む、`rust/`の外のファイル。 pyfltr: allow-comment(連動先)"""


def _git_succeeds(*arguments: str) -> bool:
    return subprocess.run(["git", *arguments], check=False, capture_output=True).returncode == 0


def compare_base(event: str, current: str, ref: str = "") -> str:
    """統合候補の一時ブランチは作業ツリーごとに使い回し、プッシュ前のOIDは前の候補を指す。
    developのプッシュと同じ基点で比べて結果を再利用できるよう、候補では`origin/develop`とのmerge-baseを使う。
    pyfltr: allow-comment(判断の理由)
    """
    if event == "pull_request":
        return os.environ["PR_BASE_SHA"]
    if event != "push" or not current:
        return ""
    before = os.environ["BEFORE_SHA"]
    if ref.startswith(_CANDIDATE_REF_PREFIXES):
        print("統合候補のため、比較元をorigin/developとのmerge-baseにする。")
    elif before and set(before) != {"0"}:
        if _git_succeeds("cat-file", "-e", f"{before}^{{commit}}"):
            return before
        print(f"プッシュ前のOID {before} を取得できないため、比較元をorigin/developとのmerge-baseにする。")
    else:
        print("初回プッシュのため、比較元をorigin/developとのmerge-baseにする。")
    result = subprocess.run(
        ["git", "merge-base", "refs/remotes/origin/develop", current],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return result.stdout.strip() if result.returncode == 0 else ""


def is_shared(path: str) -> bool:
    return (
        path in SHARED_FILES
        or path.startswith((".github/", ".cargo/"))
        or path.endswith(("pyproject.toml", "uv.lock", ".py.lock"))
    )


def _affects_rust(path: str) -> bool:
    return is_shared(path) or path.startswith("rust/") or path in RUST_TEST_INPUTS


def _affects_browser(path: str) -> bool:
    wrapped = f"/{path}"
    name = path.rsplit("/", 1)[-1].lower()
    return (
        is_shared(path) or "/_atk/serve/" in wrapped or "/_testing/" in wrapped or name == "auth_store.py" or "browser" in name
    )


_SCREEN_ASSETS = "agent-toolkit/agent_toolkit/_atk/serve/static/"
"""画面のJavaScriptとCSSだけの変更をCIに通さないと、当たる画面の試験を統合時の検証がホストで動かす。
pyfltr: allow-comment(判断の理由)
"""


def requires_impact_record(relative_paths: list[str]) -> bool:
    return any(
        path.endswith(".py")
        or (path.startswith("agent-toolkit/skills/delegate/roles/") and path.endswith(".subagent.md"))
        or path.startswith(_SCREEN_ASSETS)
        for path in relative_paths
    )


def required_reasons(paths: list[str]) -> list[str]:
    reasons = ci_only_reasons(paths)
    if len(paths) >= _REQUIRED_FILE_COUNT:
        reasons.append(f"変更ファイルが{len(paths)}件（{_REQUIRED_FILE_COUNT}件以上）")
    if requires_impact_record(paths):
        reasons.append("Pythonファイル・役割文書・画面の資産")
    return reasons


def ci_only_reasons(paths: list[str]) -> list[str]:
    reasons = []
    rules = (
        (
            "CIの設定と判定スクリプト",
            lambda path, name: path.startswith(".github/") or (path.startswith("scripts/ci_") and path.endswith(".py")),
        ),
        (
            "性能回帰のチェックの基盤",
            lambda path, name: path == "agent-toolkit/agent_toolkit/_testing/work_scenarios.py" or "perf_regression" in path,
        ),
        (
            "更新の処理（update-dotfilesと更新時に実行されるchezmoiの設定・スクリプト）",
            lambda path, name: (
                "update_dotfiles" in name
                or name.startswith("update-dotfiles")
                or path == "scripts/check_update_dotfiles_upgrade.py"
                or path == ".chezmoiroot"
                or (path.startswith(".chezmoi-source/") and path.count("/") == 1 and name.startswith((".chezmoi", "run_")))
            ),
        ),
        (
            "Windowsだけで動く処理",
            lambda path, name: name.endswith(_WINDOWS_SUFFIXES) or "-windows" in path or "windows" in name.lower(),
        ),
    )
    for label, matches in rules:
        hits = [path for path in paths if matches(path, path.rsplit("/", 1)[-1])]
        if hits:
            reasons.append(f"{label}（{', '.join(hits[:3])}{' ほか' if len(hits) > 3 else ''}）")
    return reasons


def platform_path_reasons(paths: list[str]) -> list[str]:
    reasons = ci_only_reasons(paths)
    rules: tuple[tuple[str, typing.Callable[[str], bool]], ...] = (
        ("Rustと共有の設定", lambda path: path.startswith("rust/") or is_shared(path)),
        (
            "導入と適用の処理",
            lambda path: (
                path.startswith(("install.", "install_", "pytools/_internal/", "pytools/post_apply.py", "bin/", "libexec/"))
                or path.endswith((".sh", ".tmpl"))
            ),
        ),
    )
    for label, matches in rules:
        if hits := [path for path in paths if matches(path)]:
            reasons.append(f"{label}（{', '.join(hits[:3])}{' ほか' if len(hits) > 3 else ''}）")
    return reasons


def documents_only(base: str, head: str) -> bool:
    changed = subprocess.check_output(["git", "diff", "--no-renames", "--name-only", "-z", base, head, "--"])
    paths = [path.decode("utf-8") for path in changed.split(b"\0") if path]
    return (
        bool(paths)
        and all(path.endswith(".md") for path in paths)
        and not platform_path_reasons(paths)
        and not required_reasons(paths)
    )


def main() -> None:
    rust = browser = True
    event = os.environ["EVENT_NAME"]
    reason = "判定できない入力のため全体を実行する。"
    ref = os.environ["REF_NAME"] if event == "push" else ""
    integration = event == "push" and (
        ref in {"refs/heads/master", "refs/heads/develop"}
        or ref.startswith(("refs/heads/release/", _FULL_CANDIDATE_REF_PREFIX))
    )
    lane = ref.startswith(_LANE_REF_PREFIX)
    if integration:
        reason = "master・develop・リリース・統合候補のブランチへのプッシュは全体を実行する。"
    elif event == "push" and not lane and (not os.environ["BEFORE_SHA"] or set(os.environ["BEFORE_SHA"]) == {"0"}):
        reason = "初回プッシュは全体を実行する。"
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
            rust = any(map(_affects_rust, paths))
            browser = any(map(_affects_browser, paths)) if lane else False
            categories = set()
            for path in paths:
                if is_shared(path):
                    browser = True
                    categories.add("共有・実行設定")
                elif path.startswith("rust/"):
                    categories.add("Rust")
                elif path.endswith((".md", ".md.tmpl")):
                    categories.add("文書")
                elif path.endswith(".py") or path.startswith("agent-toolkit/agent_toolkit/_atk/serve/"):
                    browser = browser or not lane
                    categories.add("Python・serve")
                else:
                    rust = rust or not lane
                    browser = browser or not lane
                    categories.add("未知のパス")
            reason = "変更領域: " + "、".join(sorted(categories))
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            rust = browser = True
            detail = str(error)
            if isinstance(error, subprocess.CalledProcessError) and error.stderr:
                stderr = error.stderr.decode("utf-8", errors="replace") if isinstance(error.stderr, bytes) else error.stderr
                detail += f": {stderr.strip()}"
            reason = "比較元・履歴・差分を確認できないため全体を実行する。理由: " + " ".join(detail.splitlines())
    print(f"Rust={str(rust).lower()}, browser={str(browser).lower()}: {reason}")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(
            f"rust={str(rust).lower()}\nbrowser={str(browser).lower()}\n"
            f"scope_reason={reason}\n"
            f"compare_base={compare_base(event, os.environ['CURRENT_SHA'], ref)}\n"
        )


if __name__ == "__main__":
    main()
