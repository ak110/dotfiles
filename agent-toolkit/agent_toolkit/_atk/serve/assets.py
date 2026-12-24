import base64
import hashlib
import pathlib

# ruff: noqa: E501

THEME_COLOR = "#3157d5"
FAVICON_SVG = """\
<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none">
  <path stroke="none" d="M0 0h24v24H0z" fill="none"/>
  <g stroke="white" stroke-width="5" stroke-linecap="round" stroke-linejoin="round" fill="white">
    <path d="M4 13h3l3 3h4l3 -3h3"/>
    <path d="M4 13v4a2 2 0 0 0 2 2h12a2 2 0 0 0 2 -2v-4l-3 -8a2 2 0 0 0 -2 -1h-6a2 2 0 0 0 -2 1z"/>
  </g>
  <g stroke="#3157d5" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" fill="none">
    <path d="M4 13h3l3 3h4l3 -3h3"/>
    <path d="M4 13v4a2 2 0 0 0 2 2h12a2 2 0 0 0 2 -2v-4l-3 -8a2 2 0 0 0 -2 -1h-6a2 2 0 0 0 -2 1z"/>
  </g>
</svg>
"""
# 既存URLを参照するインストール済みPWAとの互換性を保つ。
ICON_192_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAMAAAADACAYAAABS3GwHAAABiUlEQVR42u3TMQ0AAAjAMCyhBuXoARN89KiBJYusHvgqRMAAYAAwABgADAAGAAOAAcAAYAAwABgADAAGAAOAAcAAYAAwABgADAAGAAOAAcAAYAAwABgADAAGAAOAAcAAYAAwABgADAAGAAOAAcAAYAAwABgADAAGAAOAAcAAYAAwAAYQAQOAAcAAYAAwABgADAAGAAOAAcAAYAAwABgADAAGAAOAAcAAYAAwABgADAAGAAOAAcAAYAAwABgADAAGAAOAAcAAYAAwABgADAAGAAOAAcAAYAAwABgADAAGAAOAAcAAGAAMAAYAA4ABwABgADAAGAAMAAYAA4ABwABgADAAGAAMAAYAA4ABwABgADAAGAAMAAYAA4ABwABgADAAGAAMAAYAA4ABwABgADAAGAAMAAYAA4ABwABgADAAGAAMAAbAACJgADAAGAAMAAYAA4ABwABgADAAGAAMAAYAA4ABwABgADAAGAAMAAYAA4ABwABgADAAGAAMAAYAA4ABwABgADAAGAAuLQQp097LuitXAAAAAElFTkSuQmCC"
)
ICON_512_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAgAAAAIACAYAAAD0eNT6AAAG40lEQVR42u3WMQEAAAQAQZWkkVweStjccAV++sjqAQB+CREAwAAAAAYAADAAAIABAAAMAABgAAAAAwAAGAAAwAAAAAYAADAAAIABAAAMAABgAAAAAwAAGAAAwAAAgAEAAAwAAGAAAAADAAAYAADAAAAABgAAMAAAgAEAAAwAAGAAAAADAAAYAADAAAAABgAAMAAAgAEAAAMAABgAAMAAAAAGAAAwAACAAQAADAAAYAAAAAMAABgAAMAAAAAGAAAwAACAAQAADAAAYAAAAAMAAAYAADAAAIABAAAMAABgAAAAAwAAGAAAwAAAAAYAADAAAIABAAAMAABgAAAAAwAAGAAAwAAAAAYAAAyAEABgAAAAAwAAGAAAwAAAAAYAADAAAIABAAAMAABgAAAAAwAAGAAAwAAAAAYAADAAAIABAAAMAAAYABEAwAAAAAYAADAAAIABAAAMAABgAAAAAwAAGAAAwAAAAAYAADAAAIABAAAMAABgAAAAAwAAGAAAwAAAgAEAAAwAAGAAAAADAAAYAADAAAAABgAAMAAAgAEAAAwAAGAAAAADAAAYAADAAAAABgAAMAAAgAEAAAMAABgAAMAAAAAGAAAwAACAAQAADAAAYAAAAAMAABgAAMAAAAAGAAAwAACAAQAADAAAYAAAAAMAAAYAADAAAIABAAAMAABgAAAAAwAAGAAAwAAAAAYAADAAAIABAAAMAABgAAAAAwAAGAAAwAAAAAYAAAyAEABgAAAAAwAAGAAAwAAAAAYAADAAAIABAAAMAABgAAAAAwAAGAAAwAAAAAYAADAAAIABAAAMAAAYABEAwAAAAAYAADAAAIABAAAMAABgAAAAAwAAGAAAwAAAAAYAADAAAIABAAAMAABgAAAAAwAAGAAAwAAAgAEAAAwAAGAAAAADAAAYAADAAAAABgAAMAAAgAEAAAwAAGAAAAADAAAYAADAAAAABgAAMAAAgAEAAAMAABgAAMAAAAAGAAAwAACAAQAADAAAYAAAAAMAABgAAMAAAAAGAAAwAACAAQAADAAAYAAAAAMAAAYAADAAAIABAAAMAABgAAAAAwAAGAAAwAAAAAYAADAAAIABAAAMAABgAAAAAwAAGAAAwAAAAAYAAAyAEABgAAAAAwAAGAAAwAAAAAYAADAAAIABAAAMAABgAAAAAwAAGAAAwAAAAAYAADAAAIABAAAMAAAYABEAwAAAAAYAADAAAIABAAAMAABgAAAAAwAAGAAAwAAAAAYAADAAAIABAAAMAABgAAAAAwAAGAAAwAAAgAEAAAwAAGAAAAADAAAYAADAAAAABgAAMAAAgAEAAAwAAGAAAAADAAAYAADAAAAABgAAMAAAgAEAAAMAABgAAMAAAAAGAAAwAACAAQAADAAAYAAAAAMAABgAAMAAAAAGAAAwAACAAQAADAAAYAAAAAMAAAYAADAAAIABAAAMAABgAAAAAwAAGAAAwAAAAAYAADAAAIABAAAMAABgAAAAAwAAGAAAwAAAAAYAAAyAEABgAAAAAwAAGAAAwAAAAAYAADAAAIABAAAMAABgAAAAAwAAGAAAwAAAAAYAADAAAIABAAAMAAAYABEAwAAAAAYAADAAAIABAAAMAABgAAAAAwAAGAAAwAAAAAYAADAAAIABAAAMAABgAAAAAwAAGAAAwAAAgAEAAAwAAGAAAAADAAAYAADAAAAABgAAMAAAgAEAAAwAAGAAAAADAAAYAADAAAAABgAAMAAAgAEAAAMAABgAAMAAAAAGAAAwAACAAQAADAAAYAAAAAMAABgAAMAAAAAGAAAwAACAAQAADAAAYAAAAAMAAAYAADAAAIABAAAMAABgAAAAAwAAGAAAwAAAAAYAADAAAIABAAAMAABgAAAAAwAAGAAAwAAAAAYAAAyAEABgAAAAAwAAGAAAwAAAAAYAADAAAIABAAAMAABgAAAAAwAAGAAAwAAAAAYAADAAAIABAAAMAAAYABEAwAAAAAYAADAAAIABAAAMAABgAAAAAwAAGAAAwAAAAAYAADAAAIABAAAMAABgAAAAAwAAGAAAwAAAgAEAAAwAAGAAAAADAAAYAADAAAAABgAAMAAAgAEAAAwAAGAAAAADAAAYAADAAAAABgAAMAAAgAEAAAMAABgAAMAAAAAGAAAwAACAAQAADAAAYAAAAAMAABgAAMAAAAAGAAAwAACAAQAADAAAYAAAAAMAAAYAADAAAIABAAAMAABgAAAAAwAAGAAAwAAAAAYAADAAAIABAAAMAABgAAAAAwAAGAAAwAAAAAYAAAyAEABgAAAAAwAAGAAAwAAAAAYAADAAAIABAAAMAABgAAAAAwAAGAAA4M4Co2GNkXMVNYcAAAAASUVORK5CYII="
)


_STATIC_DIR = pathlib.Path(__file__).with_name("static")
ASSET_VERSION = hashlib.sha256(
    b"".join(path.read_bytes() for path in sorted(_STATIC_DIR.iterdir()) if path.is_file())
).hexdigest()[:16]
"""配信する画面資産の版。応答の`X-Atk-Assets`と画面の埋め込みで比べ、開いたままの古い画面を読み直させる。  pyfltr: allow-comment"""


def _read_static_text(filename: str) -> str:
    """pluginへ同梱したフロントエンド資産をUTF-8で読み込む。"""
    return (_STATIC_DIR / filename).read_text(encoding="utf-8")


HTML = (
    _read_static_text("index.html")
    .removesuffix("\n")
    .replace("__ICON_SPRITE__", _read_static_text("icons.svg").removesuffix("\n"))
)

LOGIN_HTML = _read_static_text("login.html")

STYLES = {
    filename: _read_static_text(filename)
    for filename in (
        "app.css",
        "app_ui.css",
        "app_ui_parts.css",
        "app_wi_list.css",
        "app_wi_dialogs.css",
        "app_markdown.css",
        "app_plans.css",
        "app_sessions.css",
        "app_events.css",
        "app_process_loop.css",
        "app_agents.css",
        "app_monitoring.css",
        "app_settings.css",
    )
}
CSS = "".join(STYLES.values()).removesuffix("\n")

SCRIPTS = {
    filename: _read_static_text(filename)
    for filename in (
        "shell.js",
        "common.js",
        "current_read.js",
        "write_request.js",
        "copy_button.js",
        "confirm_dialog.js",
        "drafts.js",
        "events_worker.js",
        "wi_state.js",
        "wi_feedback.js",
        "wi_list_render.js",
        "wi_list.js",
        "wi_push.js",
        "wi_attachments.js",
        "wi_metadata.js",
        "wi_drafts.js",
        "wi_detail.js",
        "wi_detail_view.js",
        "wi_detail_inputs.js",
        "wi_detail_controls.js",
        "wi_reference.js",
        "wi_waiting.js",
        "wi_mutations.js",
        "wi_create.js",
        "wi.js",
        "plans.js",
        "plans_preview.js",
        "sessions.js",
        "sessions_detail.js",
        "session_event.js",
        "process_loop.js",
        "process_loop_directives.js",
        "process_loop_drain.js",
        "process_loop_glatasks.js",
        "process_loop_intervene.js",
        "process_loop_places.js",
        "process_loop_reports.js",
        "process_loop_repositories.js",
        "process_loop_transcript.js",
        "agents.js",
        "settings.js",
        "settings_parts.js",
        "settings_repositories.js",
        "settings_overrides.js",
        "settings_view.js",
        "usage.js",
        "usage_display.js",
        "usage_payg.js",
        "login.js",
        "passkey.js",
        "settings_passkeys.js",
    )
}
"""`/static/<name>.js`で配信するESモジュール。ファイル名を指定して本文を取得する。"""
