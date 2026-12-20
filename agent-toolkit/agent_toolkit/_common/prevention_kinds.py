"""`再発防止:`の行の先頭に置く対策の種類の語と、その判定。  pyfltr: allow-comment

語の定義元は`agent-basics:bugfix/references/prevention-and-ci.md`「`再発防止:`の行」である。
AWIの原因分析の保存時の検査（`_plan/structure/sections_bugs.py`）で使う。
"""

import re

ADOPTED_KINDS = ("原因の除去", "入力の制限", "判断の集約", "設計", "自動検出", "確認項目", "文書")

NOT_ADOPTED_KINDS = ("非欠陥", "被覆", "所有範囲外", "見送り")

UNRESOLVED_KIND = "引き継ぎ"

RETIRED_KINDS = ("手順", "処置済み")
"""区分から外した語。`手順`は後に残る成果物を名指さずに書けたため、
`処置済み`は何も変えずに再発防止を見送る報告に使われたため外した。

保存済みの記録の読み取りと、原因分析を変えない編集では受け付ける。 pyfltr: allow-comment
"""

PREVENTION_KINDS = (*ADOPTED_KINDS, *NOT_ADOPTED_KINDS, UNRESOLVED_KIND)

# 語の直後を区切りに限り、「設計書」「文書化」のような語の一部の一致を除く。  pyfltr: allow-comment
_KIND_HEAD = re.compile(
    "(?:" + "|".join(re.escape(kind) for kind in sorted(PREVENTION_KINDS, key=len, reverse=True)) + r")(?=$|[\s:：、。,（(*_`])"
)
_LEADING_DECORATION = " \t　*_`~"

KINDS_GUIDANCE = (
    "採る策は"
    + "・".join(f"`{kind}`" for kind in ADOPTED_KINDS)
    + "、採らない場合は"
    + "・".join(f"`{kind}`" for kind in NOT_ADOPTED_KINDS)
    + f"、調査へ引き継ぐ場合は`{UNRESOLVED_KIND}`で始める。"
    + "・".join(f"`{kind}`" for kind in ("被覆", UNRESOLVED_KIND))
    + "には所在（WIのファイル名、7桁以上の16進のcommitのOID、原稿キーの参照`{{key:<キー名>}}`のどれか）を添える。"
    "複数の策は`自動検出: <策>。文書: <策>`のように策ごとに語を置く"
    "（定義元は`agent-basics:bugfix/references/prevention-and-ci.md`「`再発防止:`の行」）"
)


def starts_with_kind(text: str) -> bool:
    return _KIND_HEAD.match(text.lstrip(_LEADING_DECORATION)) is not None


_RETIRED_HEAD = re.compile("(?:" + "|".join(re.escape(kind) for kind in RETIRED_KINDS) + r")(?=$|[\s:：、。,（(*_`])")


def retired_kind(text: str) -> str | None:
    match = _RETIRED_HEAD.match(text.lstrip(_LEADING_DECORATION))
    return match.group(0) if match is not None else None


# 2つ目以降の策の語は、文の区切りの直後に置かれたものだけを数え、要旨の中の語と取り違えない。  pyfltr: allow-comment
_NEXT_KIND = re.compile(r"[。;；][ \t　*_`]*(?=" + _KIND_HEAD.pattern + ")")
_SUMMARY_SEPARATORS = " \t　:：、。,;；.*_`"


LOCATED_KINDS = ("被覆", UNRESOLVED_KIND)
"""要旨に所在（引継先・被覆する対策）を要する語。 pyfltr: allow-comment"""

_LOCATION = re.compile(
    r"(?<![0-9A-Za-z])(?:[0-9]{8}-[0-9]{6}-[0-9]{3}(?:\.md)?|[0-9a-f]{7,40})(?![0-9A-Za-z])|\{\{key:[^{}\s]+\}\}"
)
"""所在とみなす形。WIのファイル名、7桁以上の16進のcommitのOID、AWIの一括保存の原稿キーの参照。

実在は確かめない。善意の担当が所在を書き忘れることだけを防ぐ。 pyfltr: allow-comment
"""


def _segments(text: str) -> list[tuple[str, str]] | None:
    body = text.lstrip(_LEADING_DECORATION)
    if (first := _KIND_HEAD.match(body)) is None:
        return None
    kinds = [first, *(_KIND_HEAD.match(body, found.end()) for found in _NEXT_KIND.finditer(body, first.end()))]
    found = [kind for kind in kinds if kind is not None]
    ends = [kind.start() for kind in found[1:]] + [len(body)]
    return [(kind.group(0), body[kind.end() : end]) for kind, end in zip(found, ends, strict=True)]


def kinds_missing_location(text: str) -> list[str]:
    """`再発防止:`の行の本文で、所在を要する語のうち要旨に所在がないものを返す。 pyfltr: allow-comment"""
    return [kind for kind, summary in _segments(text) or () if kind in LOCATED_KINDS and _LOCATION.search(summary) is None]


def temporary_only(text: str) -> bool:
    text = text.replace("確認項目として", "確認項目: ", 1)
    target = r"(?:dir-\d+|directive|判断記録|一時メモ|作業メモ|会話内の約束|暫定指示)"
    action = r"(?:記録|登録|保存|申し送|引き継|残す|残した|伝え|共有|追記)"
    for kind, summary in _segments(text) or ():
        if kind not in ADOPTED_KINDS:
            continue
        for clause in re.split(r"[。、;；\n]", summary):
            plain = re.sub(r"[（(][^（）()]*[）)]", "", clause)
            if re.search(
                target
                + r"[`\s]*(?:を|に|として)?\s*(?:後任に|次の担当に)?\s*"
                + action
                + r"(?:し(?:た|ます|ました)?|する|る|た|った|ぐ|いだ)?[。\s]*$",
                plain,
                re.IGNORECASE,
            ):
                return True
    return False


def states_summary(text: str) -> bool:
    """`再発防止:`の行の本文が種類の語で始まり、各語の後に要旨が続き、所在を要する語に所在があるかを返す。

    pyfltr: allow-comment
    """
    segments = _segments(text)
    if segments is None or temporary_only(text):
        return False
    return all(summary.strip(_SUMMARY_SEPARATORS) for _, summary in segments) and not kinds_missing_location(text)


RECURRENCE_KINDS = ("未適用", "範囲不足", "効果不足", "読込喪失", "削除", "未配布", "誘発入力")
"""`再発:`の行の先頭に置く、前回の対策が防げなかった理由の区分。

定義元は`agent-basics:bugfix/SKILL.md`「`再発:`の行」。 pyfltr: allow-comment
"""

RECURRENCE_NOT_APPLICABLE = "該当なし"
"""前回の対策が無かった時と、逐語引用が同じ問題の反復を述べていなかった時に`再発:`の行の先頭に置く語。 pyfltr: allow-comment"""

_RECURRENCE_HEAD = re.compile(
    "(?:"
    + "|".join(re.escape(kind) for kind in (*RECURRENCE_KINDS, RECURRENCE_NOT_APPLICABLE))
    + r")(?=$|[\s:：、。,（(*_`・])"
)

RECURRENCE_GUIDANCE = (
    "前回の対策が防げなかった理由を"
    + "・".join(f"`{kind}`" for kind in RECURRENCE_KINDS)
    + "のどれかで始め、前回の対策が無い時と、引用が同じ問題の反復を述べていない時は"
    + f"`{RECURRENCE_NOT_APPLICABLE}`で始めて根拠を書く"
    "（定義元は`agent-basics:bugfix/SKILL.md`「`再発:`の行」）"
)


def recurrence_reason(text: str) -> str:
    """`再発:`の行の本文から、区分の語と区切りを除いた理由を返す。区分がなければ空文字列を返す。 pyfltr: allow-comment"""
    body = text.lstrip(_LEADING_DECORATION)
    match = _RECURRENCE_HEAD.match(body)
    if match is None:
        return ""
    return body[match.end() :].strip(" \t　:：、。,・;；.").strip()


def recurrence_kind(text: str) -> str | None:
    """`再発:`の行の本文の先頭にある区分の語を返す。なければNoneを返す。 pyfltr: allow-comment"""
    match = _RECURRENCE_HEAD.match(text.lstrip(_LEADING_DECORATION))
    return match.group(0) if match is not None else None


_RECURRENCE_MENTION = re.compile(
    r"(?:何度も|何回も|何度か|前にも|以前にも|以前も|過去にも|過去に|前に|以前|繰り返し|毎日|毎回)[^。！？\n]{0,12}?"
    r"(?:指摘|言(?:って|った|って)|書(?:いて|いた)|伝え(?:て|た))"
    r"|(?:指摘|言った|伝えた)[^。！？\n]{0,12}?(?:再発|また同じ)"
)
"""ユーザーが同じ問題を繰り返し指摘したと読める言及。

語と距離による候補の検出であり、反復かどうかの確定ではない。
確定は起草者が`再発:`の行で示し、反復でなければ`該当なし`と根拠の1行で保存できる。
候補は、ユーザーが過去に指摘・発言したことと、その反復か再発を同じ文で述べた時に限る。
単語だけの判定は「何度も表示される」「以前も使った」「何度も入力を間違える研修」などの定常の挙動や、
意図した反復まで止めたため（2026年11月25日の実行レビュー）、不具合の反復と確定できない文では止めない。 pyfltr: allow-comment
"""


def mentions_recurrence(text: str) -> bool:
    """ユーザーの原文が、過去の指摘の反復か再発を述べているかを返す。 pyfltr: allow-comment"""
    return _RECURRENCE_MENTION.search(text) is not None
