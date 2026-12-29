"""post-applyの「旧配布物の削除」のステップが`cleanup`を実行する。
配布元のファイルを削除・改名した時と、post-applyが配置するファイルの配置先を変えたときは、同じ変更で旧パスを本書の表
へ登録する。 pyfltr: allow-comment(判断の理由)
"""

import datetime
import logging
import sys
from pathlib import Path

from pytools._internal import cleanup_paths, common, log_format, post_apply_outcome, setup_codex_links

logger = logging.getLogger(__name__)

# 各項目の登録日と期限の規則は`removal_registry`が定め、期限を過ぎた項目は不変条件のテストが検出する。
# 以前配布した`~/.config/agent-toolkit/serve.toml`は、ユーザーが書き足した値を失わないよう対象にしない。
# pyfltr: allow-comment(判断の理由)
_STATE_RECORDS = [
    cleanup_paths.RemovedPath(Path("agents-server/unavailable-candidates.json"), datetime.date(2026, 12, 24)),
    cleanup_paths.RemovedPath(Path("agents-server/.unavailable-candidates.lock"), datetime.date(2026, 12, 24)),
    cleanup_paths.RemovedPath(Path("claude-quota-blocks.json"), datetime.date(2026, 12, 24)),
    cleanup_paths.RemovedPath(Path("claude-quota-blocks.lock"), datetime.date(2026, 12, 24)),
    cleanup_paths.RemovedPath(Path("lane-runs"), datetime.date(2026, 12, 25), empty_dir_only=True),
]
_REMOVED_PATHS: dict[Path, list[cleanup_paths.RemovedPath]] = {
    Path.home() / ".local" / "state" / "agent-toolkit": _STATE_RECORDS,
    Path.home() / "AppData" / "Local" / "agent-toolkit": _STATE_RECORDS,
    Path.home() / ".claude": [
        cleanup_paths.RemovedPath(Path("references"), datetime.date(2026, 9, 18), empty_dir_only=True),
        cleanup_paths.RemovedPath(Path("skills/refine-prompt"), datetime.date(2026, 9, 29), empty_dir_only=True),
        cleanup_paths.RemovedPath(Path("skills/export-session"), datetime.date(2026, 9, 29), empty_dir_only=True),
        cleanup_paths.RemovedPath(Path("skills/session-review-dotfiles"), datetime.date(2026, 8, 7), empty_dir_only=True),
        cleanup_paths.RemovedPath(
            Path("skills/sync-cross-project/references"), datetime.date(2026, 9, 13), empty_dir_only=True
        ),
        cleanup_paths.RemovedPath(Path("skills/sync-cross-project"), datetime.date(2026, 9, 13), empty_dir_only=True),
        cleanup_paths.RemovedPath(
            Path("skills/ak110-projects-operations/references"), datetime.date(2026, 11, 1), empty_dir_only=True
        ),
        cleanup_paths.RemovedPath(Path("skills/ak110-projects-operations"), datetime.date(2026, 11, 1), empty_dir_only=True),
        cleanup_paths.RemovedPath(
            Path("skills/followup-ledger-reviews/references"), datetime.date(2026, 12, 18), empty_dir_only=True
        ),
        cleanup_paths.RemovedPath(Path("skills/followup-ledger-reviews"), datetime.date(2026, 12, 18), empty_dir_only=True),
        cleanup_paths.RemovedPath(
            Path("skills/followup-ledger-testing/references"), datetime.date(2026, 12, 18), empty_dir_only=True
        ),
        cleanup_paths.RemovedPath(Path("skills/followup-ledger-testing"), datetime.date(2026, 12, 18), empty_dir_only=True),
        cleanup_paths.RemovedPath(Path("rules/agent-toolkit"), datetime.date(2026, 11, 20), empty_dir_only=True),
    ],
    Path.home() / ".codex": [
        cleanup_paths.RemovedPath(Path("agent-toolkit/agents"), datetime.date(2026, 9, 3), empty_dir_only=True),
        cleanup_paths.RemovedPath(Path("skills/refine-prompt"), datetime.date(2026, 9, 29), empty_dir_only=True),
        cleanup_paths.RemovedPath(Path("skills/export-session"), datetime.date(2026, 9, 29), empty_dir_only=True),
        cleanup_paths.RemovedPath(Path("skills/session-review-dotfiles"), datetime.date(2026, 8, 7), empty_dir_only=True),
        cleanup_paths.RemovedPath(Path("skills/sync-cross-project"), datetime.date(2026, 9, 13), empty_dir_only=True),
        cleanup_paths.RemovedPath(Path("skills/ak110-projects-operations"), datetime.date(2026, 11, 1), empty_dir_only=True),
        cleanup_paths.RemovedPath(Path("skills/followup-ledger-reviews"), datetime.date(2026, 12, 18), empty_dir_only=True),
        cleanup_paths.RemovedPath(Path("skills/followup-ledger-testing"), datetime.date(2026, 12, 18), empty_dir_only=True),
        cleanup_paths.RemovedPath(Path("skills/apply-followup-ledger"), datetime.date(2026, 12, 27), empty_dir_only=True),
        cleanup_paths.RemovedPath(Path("skills/operate-ak110-projects"), datetime.date(2026, 12, 27), empty_dir_only=True),
        cleanup_paths.RemovedPath(Path("agent-toolkit/rules"), datetime.date(2026, 11, 20), empty_dir_only=True),
        cleanup_paths.RemovedPath(Path("agent-toolkit"), datetime.date(2026, 11, 20), empty_dir_only=True),
    ],
    Path.home() / ".ipython": [
        cleanup_paths.RemovedPath(Path("profile_default/startup"), datetime.date(2026, 8, 14), empty_dir_only=True),
        cleanup_paths.RemovedPath(Path("profile_default"), datetime.date(2026, 8, 14), empty_dir_only=True),
    ],
}


# 規範はb8e796c6fdの親のwrapped_body、ランチャーはfcb520c1feの親のinstall-claude.shとinstall-claude.ps1の出力。
# 生成物のうち内容を特定できないclaude-plans-viewerと.etagは残す。 pyfltr: allow-comment(判断の理由)
_REMOVED_PATHS_IF_CONTENT: dict[Path, list[cleanup_paths.RemovedPathIfContent]] = {
    Path.home() / ".claude": [
        cleanup_paths.RemovedPathIfContent(
            Path("references/session-review-dotfiles.md"),
            datetime.date(2026, 9, 18),
            "821dc36e7b4756cbe1f3e842974ee478c203354149c09e59dc5aa1755fec48fa",
        ),
        cleanup_paths.RemovedPathIfContent(
            Path("skills/refine-prompt/SKILL.md"),
            datetime.date(2026, 9, 29),
            "85f66fd5f9583e1a3330842f7923db4a7959f26e3b6da7f5ed3cf41045834533",
        ),
        cleanup_paths.RemovedPathIfContent(
            Path("skills/export-session/SKILL.md"),
            datetime.date(2026, 9, 29),
            "e5fe01a359bd440565617d1960f22e837fd2974f7ce97736ab5fe548c68d073c",
        ),
        cleanup_paths.RemovedPathIfContent(
            Path("skills/session-review-dotfiles/SKILL.md"),
            datetime.date(2026, 8, 7),
            "290d7ea9f174488508270eb1f39c7cb16a8169aec0ec78651420b16e0a950fa9",
        ),
        cleanup_paths.RemovedPathIfContent(
            Path("skills/sync-cross-project/SKILL.md"),
            datetime.date(2026, 9, 13),
            "be9203661bbcfd476d4b25b506fa34e4c5a10ff9902b6340c39956329f5b7358",
        ),
        cleanup_paths.RemovedPathIfContent(
            Path("skills/sync-cross-project/references/doc-structure.md"),
            datetime.date(2026, 9, 13),
            "96106916dfc2061052c1c00c2794abc77f40ca27a323a091bb800b10e93cd812",
        ),
        cleanup_paths.RemovedPathIfContent(
            Path("skills/ak110-projects-operations/SKILL.md"),
            datetime.date(2026, 11, 1),
            "17383e6389f5a3f5cbee81d4e5cd2246d7ea580dfd6d796414018f742b2ee5ed",
        ),
        cleanup_paths.RemovedPathIfContent(
            Path("skills/ak110-projects-operations/references/ci-and-tooling.md"),
            datetime.date(2026, 11, 1),
            "a9e4c5d0c700037787c63c6479569370c95d94b6456c4793fa1202488fbcb3b8",
        ),
        cleanup_paths.RemovedPathIfContent(
            Path("skills/ak110-projects-operations/references/doc-structure.md"),
            datetime.date(2026, 11, 1),
            "6b02fd459ab2c0da59660e033b5b90820270e1fabb9e07b15cf84a595aa3bcb3",
        ),
        cleanup_paths.RemovedPathIfContent(
            Path("skills/followup-ledger-reviews/SKILL.md"),
            datetime.date(2026, 12, 18),
            "07d5426bb17297b1d4fb9e0e2eaa3e7179c67fbd60c10bf79cbc162919d91245",
        ),
        cleanup_paths.RemovedPathIfContent(
            Path("skills/followup-ledger-reviews/references/followup-ledger-reviews.md"),
            datetime.date(2026, 12, 18),
            "65bee4f77a8c24a685fcecd544253e4b50c6313f09b7232d48020cf8d0aa8122",
        ),
        cleanup_paths.RemovedPathIfContent(
            Path("skills/followup-ledger-testing/SKILL.md"),
            datetime.date(2026, 12, 18),
            "bd7ba238b564ee1ed63ec942ce6f01fc03d4d2c4eb6c86428ed4c8ae3befa5a4",
        ),
        cleanup_paths.RemovedPathIfContent(
            Path("skills/followup-ledger-testing/references/followup-ledger-reviews-runtime.md"),
            datetime.date(2026, 12, 18),
            "79c6ebd6ca8c22980e7dc17f72f164326d85e49d52f911bc7a2bd9ce08edd660",
        ),
        cleanup_paths.RemovedPathIfContent(
            Path("skills/followup-ledger-testing/references/followup-ledger-settings-testing.md"),
            datetime.date(2026, 12, 18),
            "9e0bd0f35b1d68e5aba95a1eb02f9b360570a57c655cfd701c65c2a84a0cb5ff",
        ),
        cleanup_paths.RemovedPathIfContent(
            Path("rules/agent-toolkit/02-collaboration.md"),
            datetime.date(2026, 7, 26),
            "9c418a48a10adcf74fa2828d3f0a7a5e44689dd76b3ba3947f37edc03628c44f",
        ),
        cleanup_paths.RemovedPathIfContent(
            Path("rules/agent-toolkit/03-claude-code.md"),
            datetime.date(2026, 7, 26),
            "8956ff75fa3bc64dc74cd51cc3aea3837e52a17e762c6eeb9af15545a58ac54c",
        ),
        cleanup_paths.RemovedPathIfContent(
            Path("rules/agent-toolkit/04-styles.md"),
            datetime.date(2026, 7, 26),
            "6973d5727ff5d986554bdf68764ef21883b437462a4bbb7e55753c5567093754",
        ),
        cleanup_paths.RemovedPathIfContent(
            Path("rules/agent-toolkit/05-terminology.md"),
            datetime.date(2026, 7, 26),
            "567f0644d1523317fb792cfa5102cda93b3fc5f518cde13eae097d04379d0eef",
        ),
        cleanup_paths.RemovedPathIfContent(
            Path("rules/agent-toolkit/06-monitoring.md"),
            datetime.date(2026, 7, 26),
            "cea250c559668c5d6b14e5ba1e9b515486fcd2588f1586b70c5e551cf84d543d",
        ),
        cleanup_paths.RemovedPathIfContent(
            Path("rules/agent-toolkit/01-agent.md"),
            datetime.date(2026, 11, 20),
            "2de5204916b374b322c601c5d849911f5daf83f0bb1c14bc502ff21793275c1c",
        ),
        cleanup_paths.RemovedPathIfContent(
            Path("rules/agent-toolkit/02-agent-operations.md"),
            datetime.date(2026, 11, 20),
            "f84c9db4626de2bc1d2f4bace905bf5199e16dbf044fe67724c2ce1934fd5bdc",
        ),
    ],
    Path.home() / ".codex": [
        cleanup_paths.RemovedPathIfContent(
            Path("agent-toolkit/rules/01-agent.md"),
            datetime.date(2026, 11, 20),
            "2de5204916b374b322c601c5d849911f5daf83f0bb1c14bc502ff21793275c1c",
        ),
        cleanup_paths.RemovedPathIfContent(
            Path("agent-toolkit/rules/02-agent-operations.md"),
            datetime.date(2026, 11, 20),
            "f84c9db4626de2bc1d2f4bace905bf5199e16dbf044fe67724c2ce1934fd5bdc",
        ),
    ],
    Path.home() / ".local/bin": [
        cleanup_paths.RemovedPathIfContent(
            Path("atk"), datetime.date(2026, 9, 26), "84cd1155d851922a7b785927532898c60da540f9b63d255494df5a56b7f38331"
        ),
        cleanup_paths.RemovedPathIfContent(
            Path("atk.cmd"), datetime.date(2026, 9, 26), "ebf7584f31ccf1ad0897e803e513384e82d7441d395483a255db8e492c3d437a"
        ),
    ],
    Path.home(): [
        cleanup_paths.RemovedPathIfContent(
            Path(".screenrc"), datetime.date(2026, 10, 7), b"\ndefscrollback 1000000\n\nshell -${SHELL}\n"
        ),
    ],
    Path.home() / ".config": [
        cleanup_paths.RemovedPathIfContent(
            Path("pytools/claude-plans-viewer.toml"),
            datetime.date(2026, 9, 2),
            "c0541611fb6cd9a53073a1f4dd02392be373f8b2c25fec8bbd90a23b6744a69b",
        ),
        cleanup_paths.RemovedPathIfContent(Path("agent-toolkit/feedback-inbox.enabled"), datetime.date(2026, 9, 26), b""),
        cleanup_paths.RemovedPathIfContent(
            Path("agent-toolkit/review-balance-mode.claude-heavy"), datetime.date(2026, 9, 26), b""
        ),
        cleanup_paths.RemovedPathIfContent(
            Path("xonsh/rc.xsh"),
            datetime.date(2026, 10, 7),
            "d60e88ba9557971564d0b58f2f2483b2306182bd21069c377f5d1156b82e9278",
        ),
        cleanup_paths.RemovedPathIfContent(
            Path("yapf/style"), datetime.date(2026, 10, 7), b"[style]\nbased_on_style = google\ncolumn_limit = 256\n"
        ),
        cleanup_paths.RemovedPathIfContent(
            Path("pypoetry/config.toml"),
            datetime.date(2026, 10, 7),
            b"[virtualenvs]\nin-project = false\n\n[installer]\n",
        ),
        cleanup_paths.RemovedPathIfContent(Path("rest-client/environment.json"), datetime.date(2026, 10, 7), b""),
        cleanup_paths.RemovedPathIfContent(
            Path("uv/uv.toml"),
            datetime.date(2026, 12, 26),
            "75c6505c5a61b57c79d4b12558e577a49418c073347b9c2c2d9d23569902051d",
            windows_only=True,
        ),
    ],
    Path.home() / ".ipython": [
        cleanup_paths.RemovedPathIfContent(
            Path("profile_default/startup/README"),
            datetime.date(2026, 8, 14),
            "638ec6b584245b2ea977392aca550d2fa7814993142111b04f15cf505fc10417",
        ),
        cleanup_paths.RemovedPathIfContent(
            Path("profile_ipy/ipython_kernel_config.py"),
            datetime.date(2026, 10, 7),
            "0b6c81745268a31c9f862651f671f179ae5966d39c12e80b9c1f6034ce783760",
        ),
    ],
}


def cleanup() -> post_apply_outcome.PostApplyOutcome:
    total_removed = 0
    failures: list[str] = []
    for base_dir, content_entries in _REMOVED_PATHS_IF_CONTENT.items():
        total_removed += cleanup_paths.cleanup_paths_if_content_matches(
            base_dir,
            {e.path: e.expected for e in content_entries if not e.windows_only or sys.platform == "win32"},
            failures=failures,
        )
    root = common.find_dotfiles_root()
    for base_dir, entries in _REMOVED_PATHS.items():
        total_removed += cleanup_paths.cleanup_paths(
            base_dir, [e.path for e in entries if not e.empty_dir_only], failures=failures
        )

        if root is not None and base_dir.name == ".codex":
            for entry in entries:
                if entry.path == Path("agent-toolkit"):
                    continue
                path = base_dir / entry.path
                target = (
                    root / ".chezmoi-source/dot_claude" / entry.path if entry.path.parts[0] == "skills" else root / entry.path
                )
                try:
                    if common.is_link_like(path) and setup_codex_links.points_to(path, target):
                        total_removed += cleanup_paths.cleanup_paths(base_dir, [entry.path], failures=failures)
                except OSError as error:
                    failures.append(f"{path} のリンク先の検査に失敗: {error}")
        total_removed += cleanup_paths.cleanup_empty_dirs(
            base_dir, [e.path for e in entries if e.empty_dir_only], failures=failures
        )
    if total_removed == 0:
        logger.info(log_format.format_status("cleanup", "削除対象なし"))
    else:
        logger.info(log_format.format_status("cleanup", f"{total_removed} 件を削除した"))
    return post_apply_outcome.PostApplyOutcome(
        changed=total_removed > 0,
        failure=" / ".join(failures) or None,
        next_action="失敗した配布先の権限と使用中のプロセスを確認し、update-dotfilesを再実行する" if failures else None,
    )
