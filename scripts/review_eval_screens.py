#!/usr/bin/env python3
"""画面の良否を判定する担当を評価するため、修正の前後の画面を同じデータ・同じ幅で撮り直す。  pyfltr: allow-comment

題材と正解は`review_eval_materials/screens/cases.json`にあり、画像は保存しない。
修正の直前と直後のcommitを取り出し、各版の試験用アプリを隔離して起動し、同じ応答を差し込んで撮る。

実行例:
    uv run --frozen python scripts/review_eval_screens.py capture --out <managed-tempの絶対パス>
    uv run --frozen python scripts/review_eval_screens.py capture --case tabs-look-inactive --out <絶対パス>
    uv run --frozen python scripts/review_eval_screens.py score --key <絶対パス>/key.json --hits <判定のJSON>
"""

import argparse
import asyncio
import contextlib
import dataclasses
import datetime
import json
import os
import pathlib
import random
import socket
import subprocess
import sys
import tarfile
import tempfile
import typing
import urllib.parse
from collections.abc import AsyncGenerator, Sequence

import playwright.async_api
from agent_toolkit._common import process_tree

_ROOT = pathlib.Path(__file__).resolve().parent.parent
CASES_PATH = _ROOT / "scripts/review_eval_materials/screens/cases.json"
_START_SECONDS = 60


@dataclasses.dataclass(frozen=True)
class Case:
    """1件の題材。`points`はユーザーが直す前の画面に指摘した点で、判定する担当には渡さない。  pyfltr: allow-comment"""

    id: str
    revision: str
    path: str
    points: tuple[str, ...]
    origin: str
    responses: dict[str, dict[str, typing.Any]]
    clicks: tuple[str, ...] = ()
    height: int | None = None


@dataclasses.dataclass(frozen=True)
class CaseSet:
    clock: datetime.datetime
    viewport: tuple[int, int]
    cases: tuple[Case, ...]


def load_cases(path: pathlib.Path = CASES_PATH) -> CaseSet:
    data = json.loads(path.read_text(encoding="utf-8"))
    cases = []
    for row in data["cases"]:
        for response in row["responses"].values():
            entries = response.get("entries")
            if entries is not None:
                response["entries"] = [data["entry_defaults"] | entry for entry in entries]
        cases.append(
            Case(
                id=row["id"],
                revision=row["revision"],
                path=row["path"],
                points=tuple(row["points"]),
                origin=row["origin"],
                responses=row["responses"],
                clicks=tuple(row.get("clicks", ())),
                height=row.get("height"),
            )
        )
    width, height = data["viewport"]
    return CaseSet(datetime.datetime.fromisoformat(data["clock"]), (width, height), tuple(cases))


def neutral_labels(cases: Sequence[Case], seed: int) -> dict[tuple[str, str], str]:
    """画像の名前から前後と題材を読み取れないよう、(題材, before/after)を通し番号へ混ぜて割り当てる。  pyfltr: allow-comment"""
    pairs = [(case.id, side) for case in cases for side in ("before", "after")]
    random.Random(seed).shuffle(pairs)
    return {pair: f"image-{number:02d}" for number, pair in enumerate(pairs, start=1)}


def seen_through(key: dict[str, dict[str, str]], hits: dict[str, bool]) -> dict[str, bool]:
    """題材ごとに見抜けたかを返す。  pyfltr: allow-comment

    修正前の画像で同じ点を挙げ、修正後の画像では同じ点を挙げない時だけ、見抜けたと数える。
    `hits`は、画像の名前から、判定の返却が題材の`points`のどれかを挙げたかを引く。
    """
    if key.keys() != hits.keys():
        raise ValueError(f"判定と画像が一致しない: {sorted(key.keys() ^ hits.keys())}")
    sides: dict[str, dict[str, bool]] = {}
    for label, image in key.items():
        sides.setdefault(image["case"], {})[image["side"]] = hits[label]
    return {case: side["before"] and not side["after"] for case, side in sorted(sides.items())}


def _extract(revision: str, destination: pathlib.Path) -> pathlib.Path:
    destination.mkdir()
    with tempfile.TemporaryFile() as archive:
        subprocess.run(  # noqa: S603
            ["git", "-C", str(_ROOT), "archive", revision, "agent-toolkit"],  # noqa: S607
            check=True,
            stdout=archive,
        )
        archive.seek(0)
        with tarfile.open(fileobj=archive) as tar:
            tar.extractall(destination, filter="data")
    return destination / "agent-toolkit"


@contextlib.asynccontextmanager
async def _serve(plugin: pathlib.Path, work: pathlib.Path) -> AsyncGenerator[str]:
    # pyfltr: allow-comment 手動確認の入口は、2026-12-08より前の版では試験の補助のファイルにある。
    manual = plugin / "agent_toolkit/_testing/serve_browser_manual.py"
    module = (
        "agent_toolkit._testing.serve_browser_manual" if manual.exists() else "agent_toolkit._atk.serve.browser_support_test"
    )
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    root = work / "home"
    root.mkdir()
    with (
        (work / "serve.log").open("wb") as log,
        subprocess.Popen(  # noqa: S603
            [sys.executable, "-m", module, "fixture", str(root), "--port", str(port)],
            cwd=plugin,
            env={**os.environ, "PYTHONPATH": str(plugin)},
            stdout=log,
            stderr=subprocess.STDOUT,
        ) as process,
    ):
        try:
            async with asyncio.timeout(_START_SECONDS):
                while True:
                    with contextlib.suppress(OSError):
                        _, writer = await asyncio.open_connection("127.0.0.1", port)
                        writer.close()
                        break
                    if process.poll() is not None:
                        raise RuntimeError(f"試験用アプリが起動せずに終わった: {work / 'serve.log'}")
                    await asyncio.sleep(0.2)
            yield f"http://127.0.0.1:{port}"
        finally:
            # pyfltr: allow-comment 起動役を止めるだけでは、起動役が分けた子のサーバーが残る。
            process_tree.stop_process_tree(process)


def _respond(case: Case) -> typing.Callable[[playwright.async_api.Route], typing.Awaitable[None]]:
    async def handle(route: playwright.async_api.Route) -> None:
        url = urllib.parse.urlsplit(route.request.url)
        fixed = case.responses.get(url.path)
        # pyfltr: allow-comment 2台目のホストへの問い合わせには、試験用アプリの合成した応答をそのまま使う。
        if fixed is None or "host" in urllib.parse.parse_qs(url.query):
            await route.continue_()
            return
        live = await route.fetch()
        base = await live.json() if live.ok else {}
        await route.fulfill(json={**base, **fixed})

    return handle


async def _capture(
    browser: playwright.async_api.Browser, cases: CaseSet, case: Case, plugin: pathlib.Path, image: pathlib.Path
) -> None:
    with tempfile.TemporaryDirectory(dir=plugin.parent, prefix="serve-", ignore_cleanup_errors=True) as work:
        async with _serve(plugin, pathlib.Path(work)) as base:
            width, height = cases.viewport
            context = await browser.new_context(
                viewport={"width": width, "height": case.height or height}, locale="ja-JP", timezone_id="Asia/Tokyo"
            )
            page = await context.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.clock.set_fixed_time(cases.clock)
            await page.route("**/api/**", _respond(case))
            await page.goto(base + case.path)
            await page.wait_for_timeout(2000)
            for selector in case.clicks:
                await page.locator(selector).first.click()
                await page.wait_for_timeout(300)
            await page.screenshot(path=image)
            # pyfltr: allow-comment 画面は裏で取得を続けるため、差し込みを外してから閉じる。
            await page.unroute_all(behavior="ignoreErrors")
            await context.close()
            if errors:
                raise RuntimeError(f"{case.id}の画面で例外が起きた: {errors}")


async def capture(cases: CaseSet, selected: Sequence[Case], out: pathlib.Path, seed: int) -> dict[str, dict[str, str]]:
    labels = neutral_labels(selected, seed)
    key: dict[str, dict[str, str]] = {}
    async with playwright.async_api.async_playwright() as driver:
        browser = await driver.chromium.launch()
        with tempfile.TemporaryDirectory(dir=out.parent, prefix="revisions-", ignore_cleanup_errors=True) as revisions:
            for case in selected:
                for side, revision in (("before", f"{case.revision}^"), ("after", case.revision)):
                    plugin = _extract(revision, pathlib.Path(revisions) / f"{case.id}-{side}")
                    label = labels[case.id, side]
                    await _capture(browser, cases, case, plugin, out / f"{label}.png")
                    key[label] = {"case": case.id, "side": side}
        await browser.close()
    return dict(sorted(key.items()))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    capturing = commands.add_parser("capture", help="題材の前後の画像と正解の対応を作る")
    capturing.add_argument("--out", type=pathlib.Path, required=True, help="未存在の出力先の絶対パス")
    capturing.add_argument("--case", action="append", help="撮る題材のID（省略すると全件）")
    capturing.add_argument("--seed", type=int, default=1, help="画像の名前を混ぜる乱数の種")
    scoring = commands.add_parser("score", help="画像ごとの判定から、見抜けた題材を数える")
    scoring.add_argument("--key", type=pathlib.Path, required=True, help="captureが書いたkey.json")
    scoring.add_argument(
        "--hits", type=pathlib.Path, required=True, help="画像の名前から、同じ点を挙げたか（true/false）を引くJSON"
    )
    args = parser.parse_args(argv)
    if args.command == "score":
        result = seen_through(
            json.loads(args.key.read_text(encoding="utf-8")), json.loads(args.hits.read_text(encoding="utf-8"))
        )
        print(json.dumps({"seen": sum(result.values()), "total": len(result), "cases": result}, ensure_ascii=False, indent=2))
        return 0
    cases = load_cases()
    known = {case.id for case in cases.cases}
    if unknown := set(args.case or ()) - known:
        parser.error(f"題材がない: {', '.join(sorted(unknown))}")
    selected = [case for case in cases.cases if not args.case or case.id in args.case]
    images = args.out / "images"
    images.mkdir(parents=True)
    key = asyncio.run(capture(cases, selected, images, args.seed))
    # pyfltr: allow-comment 判定する担当へは画像のディレクトリだけを渡すため、正解の対応は外へ置く。
    (args.out / "key.json").write_text(json.dumps(key, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
