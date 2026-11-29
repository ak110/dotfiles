import argparse
import json
import pathlib


def main() -> None:
    root = pathlib.Path(__file__).resolve().parent
    scenarios = json.loads((root / "scenarios.json").read_text(encoding="utf-8"))
    parser = argparse.ArgumentParser(description="公開のスナップショットから1資料を取得し、比較用に読み出した量を記録する。")
    parser.add_argument("condition", choices=("before", "after"))
    parser.add_argument("request", choices=scenarios)
    parser.add_argument("source")
    args = parser.parse_args()
    skill = root / "documents" / scenarios[args.request]["skill"]
    source = "SKILL.md" if args.source == "description" else args.source
    candidates = [(skill / condition / (source + ".txt")).resolve() for condition in (args.condition, "before")]
    if any(not path.is_relative_to(skill) for path in candidates):
        parser.error("資料はスキル内の相対パスで指定してください")
    selected = next((path for path in candidates if path.is_file()), None)
    if selected is None:
        parser.error(f"資料が見つかりません: {source}")
    body = selected.read_text(encoding="utf-8")
    if args.source == "description":
        body = body.split("---", 2)[1]
    with (root / "reads.jsonl").open("a", encoding="utf-8") as log:
        log.write(json.dumps({"request": args.request, "source": args.source, "characters": len(body)}, ensure_ascii=False))
        log.write("\n")
    print(body, end="")


if __name__ == "__main__":
    main()
