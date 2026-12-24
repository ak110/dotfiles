# PYTHON_ARGCOMPLETE_OK

import argparse
import pathlib
import secrets
import sys

lazy import tqdm

from pytools._internal.cli import enable_completion

_CHUNK = 1 << 20


def main() -> None:
    parser = argparse.ArgumentParser(description="ランダムバイトのファイルを生成する")
    parser.add_argument("filename", nargs="?", type=pathlib.Path, default=pathlib.Path("randfile.dat"))
    parser.add_argument("size", nargs="?", type=int, default=1024, help="生成サイズ (バイト)")
    parser.add_argument("--force", action="store_true", help="既存ファイルを上書きする")
    enable_completion(parser)
    args = parser.parse_args()
    create(args.filename, args.size, force=args.force)
    sys.exit(0)


def create(path: pathlib.Path, size: int, *, force: bool = False) -> None:
    if path.exists() and not force:
        raise FileExistsError(
            f"出力先ファイルが既に存在します: {path}。"
            f"存在しない出力先を指定してください。"
            f"上書きしてよい場合だけ--forceを指定してください。"
        )
    remaining = size
    with path.open("wb") as fp, tqdm.tqdm(total=size, unit="B", unit_scale=True, ascii=True, ncols=80) as pbar:
        while remaining > 0:
            n = min(_CHUNK, remaining)
            fp.write(secrets.token_bytes(n))
            remaining -= n
            pbar.update(n)


if __name__ == "__main__":
    main()
