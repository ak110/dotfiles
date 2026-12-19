from dataclasses import dataclass
from typing import Any, Literal, TypedDict

IdentitySource = Literal["requested", "launch_candidate", "observed"]


class PublicIdentity(TypedDict):
    engine: str
    model: str
    effort: str
    source: IdentitySource


@dataclass(frozen=True)
class RuntimeIdentity:
    engine: str
    model: str
    effort: str
    source: IdentitySource

    @property
    def machine(self) -> str:
        return f"{self.engine}:{self.model}/{self.effort}"

    def public(self) -> PublicIdentity:
        return {
            "engine": self.engine,
            "model": self.model,
            "effort": self.effort,
            "source": self.source,
        }


def observed_identity(entry: dict[str, Any], runtime: str) -> RuntimeIdentity | None:
    """ホスト記録1件からモデルと推論量の組を取り出し、両方が明記されている場合だけ返す。

    Claude Codeの記録はassistant行の`message.model`と最上位の`effort`に、Codexの記録は最上位の`type`が
    `turn_context`の行の`payload.model`と`payload.effort`に組を持つ（Claude Code 2.1.291とCodex 0.160.1の記録で確認）。
    Claude Codeが合成した応答の行は`effort`がnullのため、組を持たない行として除く。
    OpenCode v1.19.3のSQLite入力は原本assistantの`providerID`・`modelID`・`variant`を使い、
    `variant`がない場合は推論量を未確認として返さない。
    """
    fields = _observed_model_effort(entry, runtime)
    if fields is None:
        return None
    model, effort = fields
    if isinstance(effort, str) and effort:
        return RuntimeIdentity(runtime, model, effort, "observed")
    return None


def observed_model(entry: dict[str, Any], runtime: str) -> str | None:
    fields = _observed_model_effort(entry, runtime)
    return fields[0] if fields is not None else None


def _observed_model_effort(entry: dict[str, Any], runtime: str) -> tuple[str, Any] | None:
    if runtime == "codex":
        payload = entry.get("payload")
        if entry.get("type") != "turn_context" or not isinstance(payload, dict):
            return None
        model, effort = payload.get("model"), payload.get("effort")
    elif runtime == "claude":
        if entry.get("type") != "assistant":
            return None
        message = entry.get("message")
        model = message.get("model") if isinstance(message, dict) else None
        effort = entry.get("effort")
    elif runtime == "agy":
        original = entry.get("_agy_original", entry)
        body = original.get("step_update", original)
        if not isinstance(body, dict):
            return None
        model, effort = body.get("model"), body.get("effort")
    elif runtime == "opencode":
        source = entry.get("opencode_source")
        if not isinstance(source, dict) or source.get("table") != "message":
            return None
        body = source.get("data")
        if not isinstance(body, dict) or body.get("role") != "assistant":
            return None
        provider, model_id = body.get("providerID"), body.get("modelID")
        if not isinstance(provider, str) or not provider or not isinstance(model_id, str) or not model_id:
            return None
        model, effort = f"{provider}/{model_id}", body.get("variant")
    else:
        return None
    if isinstance(model, str) and model and model != "<synthetic>":
        return model, effort
    return None


def identity_observations(records: Any, runtime: str) -> list[tuple[int, RuntimeIdentity]]:
    result: list[tuple[int, RuntimeIdentity]] = []
    for fallback_line, record in enumerate(records, start=1):
        entry = getattr(record, "entry", record)
        if not isinstance(entry, dict):
            continue
        identity = observed_identity(entry, runtime)
        if identity is not None:
            result.append((int(getattr(record, "line", fallback_line)), identity))
    return result


def distinct_identities(records: Any, runtime: str) -> list[RuntimeIdentity]:
    result: list[RuntimeIdentity] = []
    seen: set[str] = set()
    for _line, identity in identity_observations(records, runtime):
        if identity.machine not in seen:
            seen.add(identity.machine)
            result.append(identity)
    return result


def latest_identity(records: Any, runtime: str, *, before_line: int) -> tuple[int, RuntimeIdentity] | None:
    return next(
        ((line, identity) for line, identity in reversed(identity_observations(records, runtime)) if line <= before_line),
        None,
    )
