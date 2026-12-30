from __future__ import annotations

import re
from typing import Annotated, Any, Literal

import pydantic

from agent_toolkit._common.rejection import Check


class RepositoryAttributes(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid", strict=True)
    edit: Literal["allow", "awi", "deny"]
    short_name: str = ""
    path: str = ""
    process_loop: bool = False
    github_issues: bool = False
    github_issue_trusted_authors: list[str] | None = None
    platforms: Annotated[list[Literal["linux", "windows"]], pydantic.Field(min_length=1)] = ["linux", "windows"]
    branches: list[str] = []
    default_branch: str = ""
    merge_from: dict[str, str] = {}


def _attribute_errors(error: pydantic.ValidationError) -> str:
    found: dict[str, str] = {}
    for item in error.errors():
        name = str(item["loc"][0]) if item["loc"] else "登録"
        match item["type"]:
            case "literal_error":
                expected = "、".join(re.findall(r"'([^']*)'", item["ctx"]["expected"]))
                reason = f"{name}に使える値は{expected}（渡した値: {item['input']}）"
            case "missing" | "too_short":
                reason = f"{name}の値が必要"
            case "extra_forbidden":
                reason = f"{name}は使えない属性"
            case _:
                reason = f"{name}: {item['msg']}"
        found.setdefault(name, reason)
    return "。".join(found.values())


def validate(key: str, raw: Any, *, stored_shared: bool) -> dict[str, Any]:
    try:
        attributes = RepositoryAttributes.model_validate(raw)
    except pydantic.ValidationError as error:
        if stored_shared and all(e["type"] == "literal_error" and isinstance(e["input"], str) for e in error.errors()):
            # 登録を消すと端末に残る古い許可が有効になる。空の行は編集禁止とし、保存時に元の行を戻す。 pyfltr: allow-comment(判断の理由)
            return {}
        raise ValueError(Check.MISTAKE.explain(f"{key}のリポジトリ属性が不正: {_attribute_errors(error)}")) from error
    return attributes.model_dump(exclude_unset=True)
