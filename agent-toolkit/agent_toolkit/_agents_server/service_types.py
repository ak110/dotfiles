from __future__ import annotations

from typing import Any, Literal, NotRequired, ReadOnly, TypedDict, TypeIs


class Endpoint(TypedDict):
    endpoint: str
    process: str


class GenerationTarget(Endpoint):
    generation: str
    root: NotRequired[ReadOnly[str]]
    server_instance: NotRequired[ReadOnly[str]]
    epoch: NotRequired[ReadOnly[int]]


class Peer(TypedDict):
    generation: str
    process: str


class TurnTarget(TypedDict):
    generation: str
    epoch: int
    process: NotRequired[ReadOnly[str]]


class ReadyTarget(GenerationTarget):
    epoch: int
    root: str
    server_instance: str


class GenerationEntry(TurnTarget):
    root: str
    version: str
    ready: bool
    process: NotRequired[str]
    endpoint: NotRequired[str]
    server_instance: NotRequired[str]
    retired: NotRequired[bool]
    handover_source: NotRequired[list[str]]
    handover_confirmed: NotRequired[bool]


class PublishedGeneration(GenerationTarget):
    epoch: int
    root: str
    version: str
    ready: bool
    server_instance: NotRequired[str]
    retired: NotRequired[bool]
    handover_source: NotRequired[list[str]]
    handover_confirmed: NotRequired[bool]


class GenerationIndex(TypedDict):
    schema: Literal[1]
    current: str | None
    generations: dict[str, GenerationEntry]
    next_epoch: int
    repository_reader_minimum: NotRequired[list[int]]


class ExcludedCandidate(TypedDict):
    engine: str
    model: str
    effort: str
    reason: str


class HandoffFailure(TypedDict):
    status: Literal["failed"]
    excluded_candidates: NotRequired[list[ExcludedCandidate]]


class HandoffSuccess(TypedDict):
    status: Literal["running", "completed"]
    session_id: str
    label: str
    cwd: str
    model_type: str


class HandoffUnresolved(TypedDict):
    status: Literal["starting", "interrupted"]


type HandoffOutcome = HandoffSuccess | HandoffFailure | HandoffUnresolved


def published(response: HandoffOutcome) -> TypeIs[HandoffSuccess]:
    return response["status"] in {"running", "completed"}


class StartIdentity(TypedDict):
    owner: str
    digest: str
    process: str
    cwd: str
    attempt: NotRequired[int]
    candidate: NotRequired[str]


class Pending(StartIdentity):
    state: Literal["pending"]


class StartResult(TypedDict):
    session_id: str
    cwd: NotRequired[str]
    model_type: NotRequired[str]
    status: NotRequired[Literal["starting", "running", "completed", "failed", "interrupted"]]


class Started(StartIdentity):
    state: Literal["started"]
    result: StartResult


class Failed(StartIdentity):
    state: Literal["failed"]
    diagnostics: list[str]
    start_failure: NotRequired[dict[str, Any]]


class Unknown(StartIdentity):
    state: Literal["unknown"]
    diagnostics: NotRequired[list[str]]


type StartRecord = Pending | Started | Failed | Unknown


def started(record: StartIdentity, result: StartResult) -> Started:
    return {**record, "state": "started", "result": result}


def failed(record: StartIdentity, diagnostics: list[str]) -> Failed:
    return {**record, "state": "failed", "diagnostics": diagnostics}


def unknown(record: StartIdentity, diagnostics: list[str] | None = None) -> Unknown:
    if diagnostics is None:
        return {**record, "state": "unknown"}
    return {**record, "state": "unknown", "diagnostics": diagnostics}


class EncodedScalar(TypedDict):
    kind: Literal["value"]
    value: object


class EncodedSequence(TypedDict):
    kind: Literal["list", "tuple", "set", "frozenset"]
    items: list[Encoded]


class EncodedMapping(TypedDict):
    kind: Literal["dict"]
    items: dict[str, Encoded]


class EncodedData(TypedDict):
    kind: Literal["dataclass"]
    type: str
    fields: dict[str, Encoded]


class EncodedEnum(TypedDict):
    kind: Literal["enum"]
    type: str
    name: str


class EncodedModel(TypedDict):
    kind: Literal["validated"]
    type: str
    value: object


type Encoded = EncodedScalar | EncodedSequence | EncodedMapping | EncodedData | EncodedEnum | EncodedModel
