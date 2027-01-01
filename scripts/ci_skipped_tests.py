"""1つのrunの全てのJUnit XMLを突き合わせ、どのジョブでも動かなかった試験を失敗にする。

`skip`は成功として扱われるため、必要なコマンドや権限がCIのどこにも無い試験は、壊れても公開の前に分からない。
pytestのジョブで動かせない試験は`linux_vm`の印で`test-linux`が、`windows`の印で`test-windows`が動かす。
どちらでも動かせない試験だけを、理由を付けて`_EXCLUDED`へ書く。
"""

import argparse
import pathlib
import xml.etree.ElementTree as ET

from check_rejection import Check

# JUnit XMLのファイル名の先頭。1つでも欠けたら、照合の対象が足りない。 pyfltr: allow-comment(判断の理由)
_SOURCES = ("pytest-root-junit-", "pytest-toolkit-junit-", "pytest-windows-junit-", "linux-vm-junit")
_CODEX = "Codex CLIが要る。JUnit XMLを出さないtest-windows (codex, atk-launcher)で動かす"
_CMD = "cmd.exeかWindows PowerShellが要る。JUnit XMLを出さないtest-windows (codex, atk-launcher)で動かす"
_LAUNCHER = "ビルドしたatk-launcher.exeが要る。JUnit XMLを出さないtest-windows (codex, atk-launcher)で動かす"
_TOOLKIT = "agent-toolkit.agent_toolkit."
_EXCLUDED = {
    f"{_TOOLKIT}_agents_server.codex_rpc_test::test_initialize_request_matches_installed_codex_cli_schema": _CODEX,
    f"{_TOOLKIT}_agents_server.codex_sandbox_integration_test::test_explore_start_reaches_normal_commands": _CODEX,
    f"{_TOOLKIT}_agents_server.codex_usage_limit_integration_test::"
    "test_usage_limit_hands_off_when_codex_refuses_another_provider": (
        "Codex CLIとPOSIXのシェルが要るが、CIでCodexを導入するのはWindowsのジョブだけである。"
        "Codexの接続と利用上限の処理を変えた担当が、手元のLinuxで確かめる"
    ),
    f"{_TOOLKIT}_common.batch_arguments_test::test_executable_receives_every_value_given_by_powershell": _LAUNCHER,
    f"{_TOOLKIT}_common.batch_arguments_test::test_executable_never_runs_with_a_cut_or_ambiguous_value": _LAUNCHER,
    f"{_TOOLKIT}_atk.ssh.remote_ssh_quoting_test::test_windows_ssh_preserves_space_free_greater_than_when_host_reachable": (
        "SSHで届くホストを設定した実機のWindowsだけで確かめる"
    ),
    f"{_TOOLKIT}_hooks.stop_intermission_test::test_runtime_stop_then_function_hook": (
        "Claude Codeの本体が要るが、CIには導入しない"
    ),
    "bin.update_dotfiles_launcher_test::test_launcher_replacement_preserves_update_exit": _CMD,
    "bin.update_dotfiles_launcher_test::test_windows_warning_redirects_as_utf8_without_bom": _CMD,
    "pytools._internal.codex_plugin_manifests_proxy_test::"
    "test_codex_registers_all_agent_toolkit_hooks_independent_of_project_trust": _CODEX,
    "pytools._internal.codex_plugin_manifests_proxy_test::test_codex_stdio_inherits_proxy_variables": _CODEX,
}
EXCLUDED_FILES = frozenset(f"{name.split('::')[0].replace('.', '/')}.py" for name in _EXCLUDED)
# 重いシナリオは、対象を変えた候補のCIのinterleavingと、毎日のAuditが環境変数を付けて動かす。
# pyfltr: allow-comment(判断の理由)
_EXHAUSTIVE_SUFFIX = "_interleaving_test"


def _excluded(module: str, name: str) -> bool:
    return module.endswith(_EXHAUSTIVE_SUFFIX) or f"{module}::{name.split('[', 1)[0]}" in _EXCLUDED


def never_run(paths: list[pathlib.Path]) -> dict[str, str]:
    ran: set[tuple[str, str]] = set()
    skipped: dict[tuple[str, str], str] = {}
    for path in paths:
        for case in ET.parse(path).getroot().iter("testcase"):
            key = (case.get("classname", ""), case.get("name", ""))
            skip = case.find("skipped")
            # 予期した失敗（xfail）もskippedの要素になるが、試験の本体は動いている。 pyfltr: allow-comment(外部制約)
            if skip is None or skip.get("type") == "pytest.xfail":
                ran.add(key)
            else:
                # 収集時のスキップの要素は、本文が`(ファイル, 行, 理由)`になる。 pyfltr: allow-comment(外部制約)
                skipped.setdefault(key, (skip.get("message") if key[0] else skip.text) or "")
    modules = {module for module, _ in ran}
    found = {}
    for (module, name), reason in sorted(skipped.items()):
        # ファイルごと収集で飛ばした時は、classnameが空で、nameがモジュール名になる。 pyfltr: allow-comment(外部制約)
        if (module, name) in ran or (not module and name in modules) or _excluded(module or name, name):
            continue
        found[f"{module}::{name}" if module else name] = " ".join(reason.split())
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", action="store_true", help="ブラウザーE2Eの1組のスキップをすべて検出する")
    parser.add_argument("path", type=pathlib.Path, help="JUnit XMLのディレクトリ。--browserではXMLファイル")
    args = parser.parse_args(argv)
    if args.browser:
        skipped = ET.parse(args.path).findall(".//testcase[skipped]")
        if not skipped:
            return 0
        print(f"::error::ブラウザーE2Eで{len(skipped)}件がスキップされた。試験の実行条件を確認する。")
        for case in skipped:
            print(f"  {case.get('classname', '')}::{case.get('name')}")
        print(Check.MISTAKE)
        return 1
    paths = sorted(args.path.rglob("*.xml"))
    missing = [source for source in _SOURCES if not any(path.name.startswith(source) for path in paths)]
    if missing:
        print(
            f"::error::照合するJUnit XMLが無い: {', '.join(missing)}。各ジョブの保存の手順とこのジョブの取得の手順を確認する。"
        )
        print(Check.MISTAKE)
        return 1
    found = never_run(paths)
    if not found:
        print(f"{len(paths)}件のJUnit XMLを照合し、除外を除く全ての試験がどれかのジョブで動いた。")
        return 0
    lines = [f"{name}: {reason}" for name, reason in found.items()]
    guide = (
        "コマンドか一般ユーザーの権限（名前空間の作成を含む）が要る試験には`@pytest.mark.linux_vm`、Windowsが要る試験には`@pytest.mark.windows`を付ける。"
        "CIで動かせない試験だけ、scripts/ci_skipped_tests.pyの`_EXCLUDED`へ理由を付けて加える。"
    )
    text = "\n".join([f"どのジョブでも動かなかった試験が{len(lines)}件ある。{guide}", *lines])
    print("::error title=どのジョブでも動かない試験::" + text.replace("%", "%25").replace("\n", "%0A"))
    print("\n".join(lines))
    print(Check.MISTAKE)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
