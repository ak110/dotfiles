import asyncio
import base64
import hashlib
import json
import logging
import math
import re
import time
import typing

import quart
import werkzeug.exceptions

from agent_toolkit._atk.loop import queue_progress
from agent_toolkit._atk.serve import plans as serve_plans
from agent_toolkit._atk.serve import request_parts
from agent_toolkit._atk.serve import runtime as _runtime
from agent_toolkit._atk.serve import shell_routes as _shell_routes
from agent_toolkit._atk.serve import state as serve_state
from agent_toolkit._atk.serve import wi_operations as _wi_operations
from agent_toolkit._atk.ssh.remote import read_failure_status
from agent_toolkit._atk.wi import add as awi_add
from agent_toolkit._atk.wi import attachments, history_view
from agent_toolkit._atk.wi import batch as awi_batch
from agent_toolkit._atk.wi import constants as wi_constants
from agent_toolkit._atk.wi import filters as wi_filters
from agent_toolkit._atk.wi.mutations import awi_settings

logger = logging.getLogger(__name__)

_STATUS_FILTERS = {"all", "active", "processable", *wi_constants.WI_STATES}


_ANSWERED_FILTERS = {"all", "yes", "no"}


_PLAN_FILTERS = {"all", "normal", "plan"}


_PERIOD_FILTERS = {"all", *_wi_operations.PERIOD_WEEKS}


_ENTRY_PAGE_SIZE = 300


_DECIMAL_INTEGER_RE = re.compile(r"[0-9]+")


async def _request_json() -> typing.Any:
    try:
        quart.g.request_json = await quart.request.get_json()
        return quart.g.request_json
    except werkzeug.exceptions.BadRequest as error:
        raise _wi_operations.WebApiInputError("JSON本文の構文が不正です") from error


def _json_object(
    value: typing.Any,
    *,
    allowed: set[str],
    required: set[str] | None = None,
) -> _wi_operations.JsonObject:
    if not isinstance(value, dict):
        raise _wi_operations.WebApiInputError("JSONオブジェクトを指定してください")
    unknown = set(value) - allowed
    if unknown:
        raise _wi_operations.WebApiInputError(f"未知のキーです: {', '.join(sorted(unknown))}")
    missing = (required or set()) - set(value)
    if missing:
        raise _wi_operations.WebApiInputError(f"必須キーがありません: {', '.join(sorted(missing))}")
    return value


def _strings(value: typing.Any, name: str) -> list[str]:
    if not isinstance(value, list) or not value or any(not isinstance(item, str) or not item for item in value):
        raise _wi_operations.WebApiInputError(f"{name}は空でない文字列の配列で指定してください")
    return value


def _optional_string(data: _wi_operations.JsonObject, name: str) -> str | None:
    value = data.get(name)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise _wi_operations.WebApiInputError(f"{name}は空でない文字列で指定してください")
    return value


def _specified_string(data: _wi_operations.JsonObject, name: str) -> str | None:
    if name not in data:
        return None
    value = data[name]
    if not isinstance(value, str) or not value.strip():
        raise _wi_operations.WebApiInputError(f"{name}は空でない文字列で指定してください")
    return value


def _specified_text(data: _wi_operations.JsonObject, name: str) -> str | None:
    if name not in data:
        return None
    value = data[name]
    if not isinstance(value, str):
        raise _wi_operations.WebApiInputError(f"{name}は文字列で指定してください")
    return value


def _attachment_changes(data: _wi_operations.JsonObject) -> attachments.Changes | None:
    added: list[tuple[str, bytes]] = []
    items = data.get("attachments", [])
    if not isinstance(items, list):
        raise _wi_operations.WebApiInputError("attachmentsは配列で指定してください")
    for item in items:
        fields = _json_object(item, allowed={"name", "data"}, required={"name", "data"})
        if not isinstance(fields["name"], str) or not isinstance(fields["data"], str):
            raise _wi_operations.WebApiInputError("attachmentsのnameとdataは文字列で指定してください")
        try:
            added.append((fields["name"], base64.b64decode(fields["data"], validate=True)))
        except ValueError as error:
            raise _wi_operations.WebApiInputError("attachmentsのdataはBase64で指定してください") from error
    removed = data.get("removed_attachments", {})
    if not isinstance(removed, dict) or any(
        not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value) for value in removed.values()
    ):
        raise _wi_operations.WebApiInputError("添付の中身を照合できません。画面を再読み込みして添付を選び直してください")
    return attachments.Changes(added=added, removed=removed) if added or removed else None


def _masked(changes: attachments.Changes | None) -> dict[str, list[str]]:
    return {"masked_attachments": changes.masked} if changes is not None and changes.masked else {}


_UPLOAD_PATH = re.compile(r".*/api/entries(?:/[^/]+){0,2}")


class UploadRequest(quart.Request):
    def __init__(self, method: str, scheme: str, path: str, *args: typing.Any, **kwargs: typing.Any) -> None:
        if (method == "POST" and path.endswith(("/api/entries", "/api/entries/answer"))) or (
            method == "PUT" and _UPLOAD_PATH.fullmatch(path)
        ):
            kwargs["max_content_length"] = upload_body_limit(kwargs.get("max_content_length"))
            kwargs["body_timeout"] = _UPLOAD_TIMEOUT_SEC
        super().__init__(method, scheme, path, *args, **kwargs)


_UPLOAD_TIMEOUT_SEC = 600


def upload_body_limit(base: int | None) -> int | None:
    return None if base is None else base + attachments.SCREEN_LIMITS["item"] * 4 // 3


def _ignored_single_fields(data: dict[str, typing.Any]) -> list[str]:
    ignored = [name for name in ("target_repo", "target_branch", "scope") if data.get(name)]
    question_type = data.get("question_type")

    if question_type is not None and question_type != wi_constants.QUESTION_TYPE_YES_NO:
        ignored.append("question_type")
    if data.get("choices"):
        ignored.append("choices")
    if data.get("confirm_plan"):
        ignored.append("confirm_plan")
    return ignored


def _entry_page(filters: dict[str, str]) -> int | None:
    raw_page = filters.get("page")
    if raw_page is None:
        return None
    if not _DECIMAL_INTEGER_RE.fullmatch(raw_page):
        raise _wi_operations.WebApiInputError("pageは正の10進整数で指定してください")
    try:
        page = int(raw_page)
    except ValueError as error:
        raise _wi_operations.WebApiInputError("pageは正の10進整数で指定してください") from error
    if page <= 0:
        raise _wi_operations.WebApiInputError("pageは正の10進整数で指定してください")
    return page


def _validate_entry_filters(filters: dict[str, str]) -> None:
    if "view" in filters and filters["view"] not in {"normal", "waiting"}:
        raise _wi_operations.WebApiInputError("viewはnormalまたはwaitingで指定してください")
    if filters.get("type", "all") not in {"all", *wi_constants.WI_TYPES}:
        raise _wi_operations.WebApiInputError("typeが不正です")
    if filters.get("status", "all") not in _STATUS_FILTERS:
        raise _wi_operations.WebApiInputError("statusが不正です")
    if filters.get("answered", "all") not in _ANSWERED_FILTERS:
        raise _wi_operations.WebApiInputError("answeredが不正です")
    if filters.get("merge_pending", "all") not in _ANSWERED_FILTERS:
        raise _wi_operations.WebApiInputError("merge_pendingが不正です")
    if filters.get("priority", "all") not in {"all", *wi_constants.WI_PRIORITIES}:
        raise _wi_operations.WebApiInputError("priorityはall、high、normal、lowで指定してください")
    if filters.get("cooldown", "all") not in _ANSWERED_FILTERS:
        raise _wi_operations.WebApiInputError("cooldownが不正です")
    if filters.get("plan", "all") not in _PLAN_FILTERS:
        raise _wi_operations.WebApiInputError("planが不正です")
    if filters.get("period", "all") not in _PERIOD_FILTERS:
        raise _wi_operations.WebApiInputError("periodが不正です")
    _entry_page(filters)
    for name in ("target_repo", "target_branch", "source", "q"):
        if name in filters and not filters[name].strip():
            raise _wi_operations.WebApiInputError(f"{name}は空でない文字列で指定してください")
    if filters.get("source", "").startswith("!") and filters["source"][1:] in wi_filters.SOURCE_CATEGORIES:
        raise _wi_operations.WebApiInputError("sourceのall・human・agentは否定できません")


class _Attachment(typing.TypedDict):
    name: str
    sha256: str
    image: bool
    size: int
    masked: typing.NotRequired[bool]


class _DetailWithAttachments(_wi_operations.Detail):
    attachments: list[_Attachment]


def _detail_with_attachments(ops: _wi_operations.Operations, state_name: str, filename: str) -> _DetailWithAttachments:
    entry = ops.detail(state_name, filename)
    name = str(entry["filename"])
    files: list[_Attachment] = []
    for path in attachments.paths(ops.private_notes, name):
        history = history_view.read(ops.private_notes, name) if path.name == attachments.HISTORY_NAME else []
        if history:
            records = "".join(f"<time>{timestamp}</time>{_wi_operations.MARKDOWN.render(body)}" for timestamp, body in history)
            entry["body_html"] = f"{entry['body_html']}<details><summary>経緯: {len(history)}件</summary>{records}</details>"
        data = path.read_bytes()
        files.append(
            {
                "name": path.name,
                "sha256": hashlib.sha256(data).hexdigest(),
                "image": not history
                and len(data) <= attachments.SCREEN_LIMITS["file"]
                and attachments.raster_type(data) is not None,
                "size": len(data),
                **({"masked": True} if attachments.has_marker(data) else {}),
            }
        )
    return {**entry, "attachments": files}


def _register_query_routes(app: quart.Quart, runtime: _runtime.ServeRuntime) -> None:
    ops, workers = runtime.operations, runtime.read_workers

    @app.post("/api/sync")
    async def sync() -> quart.Response:
        return quart.jsonify(synced=await runtime.synchronize())

    @app.get("/api/repos")
    async def repos() -> quart.Response:
        unknown = set(quart.request.args) - {"status"}
        if unknown:
            raise _wi_operations.WebApiInputError(f"未知のqueryです: {', '.join(sorted(unknown))}")
        status_filter = quart.request.args.get("status", "active")
        if status_filter not in _STATUS_FILTERS:
            raise _wi_operations.WebApiInputError("statusが不正です")
        repos = await workers.run(ops.target_repos, status_filter)
        registered, names = await workers.run(ops.repository_choices)
        return quart.jsonify(
            repos=repos,
            **({"registered_repos": registered} if registered else {}),
            **({"repo_names": names} if names else {}),
        )

    @app.get("/api/branches")
    async def branches() -> quart.Response:
        return quart.jsonify(repositories=await workers.run(ops.branch_registry))

    @app.get("/api/wi-reference-names")
    async def wi_reference_names() -> quart.Response:
        return quart.jsonify(names=await workers.run(ops.reference_names))

    @app.get("/api/uwi-notices")
    async def uwi_notices() -> quart.Response:
        entries, warnings = await workers.run(ops.notification_entries)
        return quart.jsonify(entries=entries, warnings=warnings)

    @app.get("/api/entries")
    async def entries() -> quart.Response:
        allowed = {
            "view",
            "type",
            "status",
            "answered",
            "merge_pending",
            "priority",
            "cooldown",
            "plan",
            "period",
            "page",
            "target_repo",
            "target_branch",
            "source",
            "q",
        }
        unknown = set(quart.request.args) - allowed
        if unknown:
            raise _wi_operations.WebApiInputError(f"未知のqueryです: {', '.join(sorted(unknown))}")
        filters = dict(quart.request.args.items())
        _validate_entry_filters(filters)
        result, warnings = await workers.run(ops.entries_with_warnings, filters)
        requested_page = _entry_page(filters)
        if requested_page is not None:
            total_count = len(result)
            page_count = max(1, math.ceil(total_count / _ENTRY_PAGE_SIZE))
            page = min(requested_page, page_count)
            start = (page - 1) * _ENTRY_PAGE_SIZE
            return quart.jsonify(
                entries=result[start : start + _ENTRY_PAGE_SIZE],
                warnings=warnings,
                pagination={
                    "page": page,
                    "page_size": _ENTRY_PAGE_SIZE,
                    "page_count": page_count,
                    "total_count": total_count,
                },
                **({} if filters.get("view") == "waiting" else {"state_counts": queue_progress.state_counts(result)}),
            )
        return quart.jsonify(entries=result, warnings=warnings)

    @app.get("/api/wi-attachments/<filename>/<name>")
    async def attachment(filename: str, name: str) -> quart.Response:
        def load() -> tuple[bytes, str | None]:
            entry = ops.detail(wi_constants.WI_STATE_INBOX, filename)
            try:
                return attachments.read_attachment(ops.private_notes, str(entry["filename"]), name)
            except ValueError as error:
                raise _wi_operations.WebApiInputError(str(error)) from error

        try:
            data, raster = await workers.run(load)
        except OSError as error:
            # 別のタブへ直接表示されるため、JSONではなく読める文で返す。 pyfltr: allow-comment(判断の理由)
            reason = "見つかりません" if isinstance(error, FileNotFoundError) else "読み取れません"
            return quart.Response(
                f"添付「{name}」が{reason}。このタブを閉じ、WIを開き直して、もう一度ダウンロードしてください。",
                status=read_failure_status(error),
                content_type="text/plain; charset=utf-8",
                headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"},
            )
        disposition = "inline" if raster else "attachment"
        return quart.Response(
            data,
            content_type=raster or "application/octet-stream",
            headers={
                "Content-Disposition": f'{disposition}; filename="{name}"',
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, no-store",
            },
        )

    @app.get("/api/entries/<state_name>/<filename>")
    async def detail(state_name: str, filename: str) -> quart.Response:
        entry = await workers.run(_detail_with_attachments, ops, state_name, filename)
        return quart.Response(
            json.dumps({"entry": entry}, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
            content_type="application/json",
        )

    @app.get("/api/entries/<filename>")
    async def stable_detail(filename: str) -> quart.Response:
        return await detail(wi_constants.WI_STATE_INBOX, filename)

    @app.get("/api/events")
    async def events() -> quart.Response:
        current_state: serve_state.ServeState = quart.current_app.config["SERVE_STATE"]
        return _shell_routes.event_stream(current_state.events(heartbeat=_runtime.SSE_HEARTBEAT_SEC))


async def _transition_request(runtime: _runtime.ServeRuntime, action: str, allowed: set[str]) -> quart.Response:
    data = _json_object(await _request_json(), allowed=allowed, required={"filenames"})
    filenames = _strings(data["filenames"], "filenames")
    optional = {name: _optional_string(data, name) for name in ("note", "commit", "target_repo") if name in allowed}
    force = False
    if "force" in allowed and "force" in data:
        if not isinstance(data["force"], bool):
            raise _wi_operations.WebApiInputError("forceはbooleanで指定してください")
        force = data["force"]
    state_name = _optional_string(data, "state") if "state" in allowed else None
    if state_name is not None:
        valid_states = wi_constants.TRANSITION_EXPLICIT_STATES.get(action, ())
        if state_name not in valid_states:
            rendered_states = "、".join(valid_states) if valid_states else "なし"
            raise _wi_operations.WebApiInputError(
                f"操作{action}はstate={state_name}を受理しません。明示stateとして受理する状態: {rendered_states}"
            )
    expected_content = _specified_text(data, "expected_content") if "expected_content" in allowed else None
    if state_name is None and expected_content is None:
        result = await runtime.workers.run(
            runtime.operations.transition,
            action,
            filenames,
            note=optional.get("note"),
            commit=optional.get("commit"),
            target_repo=optional.get("target_repo"),
            force=force,
        )
    else:
        result = await runtime.workers.run(
            runtime.operations.transition,
            action,
            filenames,
            note=optional.get("note"),
            commit=optional.get("commit"),
            target_repo=optional.get("target_repo"),
            force=force,
            state=state_name,
            expected_content=expected_content,
        )
    return quart.jsonify(filenames=result)


_CLOCK_MARGIN_SECONDS = 5.0


class _Creations:
    _LIMIT = 200

    def __init__(self) -> None:
        self._tasks: dict[str, tuple[asyncio.Task[typing.Any], awi_add.CreationProgress]] = {}
        self._started = time.monotonic()

    async def run[**P, R](
        self,
        workers: _runtime.BoundedWorkers,
        function: typing.Callable[P, R],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> R:
        request_id = quart.request.headers.get("X-Atk-Creation-Id")
        if request_id is None:
            return await workers.run(function, *args, **kwargs)
        if (previous := self._tasks.get(request_id)) is None:
            age = quart.request.headers.get("X-Atk-Creation-Age", type=float)
            if age is not None and time.monotonic() - self._started < age / 1000 + _CLOCK_MARGIN_SECONDS:
                raise request_parts.RestartedError
        else:
            task, progress = previous
            if not task.done() or task.cancelled() or progress.written or task.exception() is None:
                return await asyncio.shield(task)
            del self._tasks[request_id]
        progress = awi_add.CreationProgress()
        with awi_add.CREATION_PROGRESS.set(progress):
            task = asyncio.create_task(workers.run(function, *args, **kwargs))
        self._tasks[request_id] = task, progress
        task.add_done_callback(lambda done: done.cancelled() or done.exception())
        finished = [key for key, (value, _) in self._tasks.items() if value.done()]
        for key in finished[: max(0, len(self._tasks) - self._LIMIT)]:
            del self._tasks[key]
        return await asyncio.shield(task)


def _register_mutation_routes(app: quart.Quart, runtime: _runtime.ServeRuntime) -> None:
    ops, workers = runtime.operations, runtime.workers
    creations = _Creations()

    @app.errorhandler(request_parts.RestartedError)
    async def restarted(_error: request_parts.RestartedError) -> tuple[quart.Response, int]:
        return quart.jsonify(request_parts.RESTARTED), 409

    @app.after_request
    async def log_wi_mutation(response: quart.Response) -> quart.Response:
        path = quart.request.path
        if quart.request.method not in {"POST", "PUT"} or not (path == "/api/entries" or path.startswith("/api/entries/")):
            return response
        operation = quart.request.endpoint or "unknown"
        request_data = quart.g.get("request_json")
        filename = (quart.request.view_args or {}).get("filename")
        if filename is None and isinstance(request_data, dict):
            filename = request_data.get("filename")
        request_targets = [filename] if isinstance(filename, str) else []
        if not request_targets and isinstance(request_data, dict) and isinstance(request_data.get("filenames"), list):
            request_targets = [name for name in request_data["filenames"] if isinstance(name, str)]
        if response.status_code >= 400:
            logger.log(
                logging.WARNING if response.status_code >= 500 else logging.INFO,
                "WI更新失敗: 操作=%s 対象=%s HTTP=%s",
                operation,
                ", ".join(request_targets) or "-",
                response.status_code,
            )
            return response
        result = await response.get_json()
        filenames = result.get("filenames") if isinstance(result, dict) else None
        if filenames is None:
            filenames = request_targets
        outcome = result.get("changed", "完了") if isinstance(result, dict) else "完了"
        logger.info("WI更新: 操作=%s 対象=%s 結果=%s", operation, ", ".join(filenames) or "-", outcome)
        return response

    @app.put("/api/entries/<state_name>/<filename>")
    async def edit_entry(state_name: str, filename: str) -> quart.Response:
        data = _json_object(
            await _request_json(),
            allowed={"content", "expected_content", "attachments", "removed_attachments"},
            required={"content"},
        )
        if not isinstance(data["content"], str) or not data["content"].strip():
            raise _wi_operations.WebApiInputError("contentは空でない文字列で指定してください")
        expected_content = _specified_string(data, "expected_content")
        changes = _attachment_changes(data)
        changed = await workers.run(ops.edit, state_name, filename, data["content"], expected_content, changes)
        return quart.jsonify(changed=changed, **_masked(changes))

    @app.put("/api/entries/<filename>")
    async def stable_edit_entry(filename: str) -> quart.Response:
        current = await runtime.read_workers.run(ops.detail, wi_constants.WI_STATE_INBOX, filename)
        return await edit_entry(str(current["state"]), filename)

    @app.post("/api/entries/<filename>/settings")
    async def change_settings(filename: str) -> quart.Response:
        required = {"state", "expected_content"}
        data = _json_object(
            await _request_json(), allowed=required | {"target_repo", "priority", "confirm_plan"}, required=required
        )
        state = _specified_string(data, "state")
        expected = _specified_string(data, "expected_content")
        changes = {key: value for key, value in data.items() if key not in required}
        if (
            state is None
            or expected is None
            or not changes
            or not isinstance(changes.get("target_repo", ""), str)
            or changes.get("priority", "normal") not in wi_constants.WI_PRIORITIES
            or not isinstance(changes.get("confirm_plan", False), bool)
        ):
            raise _wi_operations.WebApiInputError(
                "stateとexpected_contentには文字列を指定し、target_repo（文字列）、priority（high、normal、low）、"
                "confirm_plan（boolean）のうち変えるものを指定してください"
            )
        return quart.jsonify(
            changed=await workers.run(
                ops.change_settings, state, filename, typing.cast("awi_settings.Changes", changes), expected
            )
        )

    @app.post("/api/entries/user-comment")
    async def save_user_comment() -> quart.Response:
        data = _json_object(
            await _request_json(),
            allowed={"state", "filename", "comment", "expected_content"},
            required={"state", "filename", "comment", "expected_content"},
        )
        state_name = data["state"]
        filename = data["filename"]
        comment = data["comment"]
        expected_content = data["expected_content"]
        for name, value in (
            ("state", state_name),
            ("filename", filename),
            ("expected_content", expected_content),
        ):
            if not isinstance(value, str) or not value.strip():
                raise _wi_operations.WebApiInputError(f"{name}は空でない文字列で指定してください")

        if not isinstance(comment, str):
            raise _wi_operations.WebApiInputError("commentは文字列で指定してください")
        return quart.jsonify(
            changed=await workers.run(
                ops.user_comment,
                state_name,
                filename,
                comment,
                expected_content,
            )
        )

    @app.post("/api/entries")
    async def add_entry() -> tuple[quart.Response, int]:
        data = _json_object(
            await _request_json(),
            allowed={
                "type",
                "messages",
                "target_repo",
                "target_branch",
                "scope",
                "question_type",
                "choices",
                "raw_text",
                "confirm_plan",
                "attachments",
            },
            required={"type", "messages"},
        )
        if data["type"] not in wi_constants.WI_TYPES:
            raise _wi_operations.WebApiInputError("typeが不正です")
        raw_text = data.get("raw_text")
        if raw_text is not None and not isinstance(raw_text, str):
            raise _wi_operations.WebApiInputError("raw_textは文字列で指定してください")
        confirm_plan = data.get("confirm_plan", False)
        if not isinstance(confirm_plan, bool):
            raise _wi_operations.WebApiInputError("confirm_planはbooleanで指定してください")

        attachment_changes = _attachment_changes(data)
        if raw_text is not None and awi_batch.is_show_batch_format(raw_text):
            if attachment_changes is not None:
                raise _wi_operations.WebApiInputError("一括登録では添付を保存できません。添付を外してください")
            result = await creations.run(workers, ops.add_batch, raw_text)
            return quart.jsonify(batch=True, ignored_fields=_ignored_single_fields(data), **result), 201
        messages = _strings(data["messages"], "messages")
        if attachment_changes is not None and len(messages) != 1:
            raise _wi_operations.WebApiInputError("attachmentsはmessagesが1件の時だけ指定できます")
        for key in ("target_repo", "target_branch"):
            if key in data and (not isinstance(data[key], str) or not data[key]):
                raise _wi_operations.WebApiInputError(f"{key}は空でない文字列で指定してください")
        question_type = data.get("question_type")
        filenames = await creations.run(
            workers,
            ops.add,
            messages,
            entry_type=data["type"],
            target_repo=data.get("target_repo"),
            target_branch=data.get("target_branch"),
            scope=data.get("scope"),
            question_type=question_type,
            choices=_strings(data["choices"], "choices") if "choices" in data else None,
            confirm_plan=confirm_plan,
            attachment_changes=attachment_changes,
        )
        return quart.jsonify(filenames=filenames, **_masked(attachment_changes)), 201

    @app.post("/api/entries/batch")
    async def add_batch() -> tuple[quart.Response, int]:
        data = _json_object(await _request_json(), allowed={"text"}, required={"text"})
        if not isinstance(data["text"], str) or not data["text"].strip():
            raise _wi_operations.WebApiInputError("textは空でない文字列で指定してください")
        result = await creations.run(workers, ops.add_batch, data["text"])
        return quart.jsonify(**result), 201

    @app.post("/api/entries/answer")
    async def answer_uwi() -> quart.Response:
        data = _json_object(
            await _request_json(),
            allowed={
                "filename",
                "state",
                "answer",
                "expected_content",
                "edit_latest",
                "attachments",
                "removed_attachments",
            },
            required={"filename", "answer"},
        )
        if not isinstance(data["answer"], str):
            raise _wi_operations.WebApiInputError("answerは文字列で指定してください")
        if not isinstance(data["filename"], str):
            raise _wi_operations.WebApiInputError("filenameは文字列で指定してください")
        edit_latest = data.get("edit_latest", True)
        if not isinstance(edit_latest, bool):
            raise _wi_operations.WebApiInputError("edit_latestはbooleanで指定してください")
        expected_content = _specified_string(data, "expected_content")
        state_name = _optional_string(data, "state")
        if state_name is not None and state_name not in (
            *wi_constants.WI_PROCESSABLE_STATES,
            wi_constants.WI_STATE_HOLD,
            wi_constants.WI_STATE_ADOPTED,
            wi_constants.WI_STATE_REJECTED,
        ):
            raise _wi_operations.WebApiInputError("stateはinbox、processing、hold、adoptedまたはrejectedで指定してください")
        changes = _attachment_changes(data)
        changed = await workers.run(
            ops.answer_uwi,
            data["filename"],
            data["answer"],
            expected_content,
            state_name,
            edit_latest=edit_latest,
            attachment_changes=changes,
        )
        saved = await runtime.read_workers.run(
            _detail_with_attachments, ops, state_name or wi_constants.WI_STATE_INBOX, data["filename"]
        )
        return quart.jsonify(changed=changed, state=saved["state"], entry=saved, **_masked(changes))

    @app.post("/api/entries/confirm-reply")
    async def confirm_reply() -> quart.Response:
        keys = {"filename", "expected_content"}
        data = _json_object(await _request_json(), allowed=keys, required=keys)
        filename, expected = _specified_string(data, "filename"), _specified_string(data, "expected_content")
        assert filename is not None and expected is not None
        return quart.jsonify(changed=await workers.run(ops.confirm_reply, filename, expected))

    transition_specs = {
        "start-processing": {"filenames", "target_repo", "state"},
        "return-to-inbox": {"filenames", "target_repo", "state"},
        "hold": {"filenames", "target_repo", "state"},
        "unhold": {"filenames", "target_repo"},
        "adopt": {"filenames", "note", "commit", "target_repo", "state", "expected_content"},
        "reject": {"filenames", "note", "commit", "target_repo", "state", "expected_content"},
        "remove": {"filenames", "note", "target_repo", "force", "state", "expected_content"},
    }

    def make_transition_handler(action: str, allowed: set[str]) -> typing.Callable[[], typing.Awaitable[quart.Response]]:
        async def transition_handler() -> quart.Response:
            return await _transition_request(runtime, action, allowed)

        return transition_handler

    for action, allowed in transition_specs.items():
        endpoint = action.replace("-", "_")
        app.add_url_rule(f"/api/entries/{action}", endpoint, make_transition_handler(action, allowed), methods=["POST"])


def register_wi_routes(
    app: quart.Quart,
    runtime: _runtime.ServeRuntime,
    plans_context: serve_plans.PlansContext,
) -> None:
    _shell_routes.register_awi_asset_routes(app, plans_context)
    _register_query_routes(app, runtime)
    _register_mutation_routes(app, runtime)
