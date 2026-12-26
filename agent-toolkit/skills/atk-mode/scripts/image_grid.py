from __future__ import annotations

import argparse
import io
import itertools
import math
import pathlib

from agent_toolkit._atk import outcome
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.next_action import for_error
from PIL import Image, ImageDraw, ImageFont

_GAP = 12
_HEADER = 32


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="atk run-script image-grid --",
        description="画像を入力順に左から原寸で並べます。見出しの番号は入力順です。",
        epilog="例: atk run-script image-grid -- -o grid.png -c 2 before.png after.png --crop long.png 400 900",
    )
    parser.add_argument(
        "-o",
        "--output",
        required=True,
        type=pathlib.Path,
        metavar="PATH",
        help="PNGの保存先（前の画像は置き換えます。並べる画像とは別のパス）",
    )
    parser.add_argument("-c", "--columns", type=int, default=2, help="列数（既定は2）")
    parser.add_argument("images", nargs="*", type=pathlib.Path, metavar="PATH", help="全体を並べる画像")
    parser.add_argument(
        "--crop",
        nargs=3,
        action="append",
        metavar=("IMAGE", "TOP", "BOTTOM"),
        help="全体画像の後に、上端からTOP以上BOTTOM未満の範囲を追加します（ピクセル単位、複数指定可）。",
    )
    args = parser.parse_args()
    if args.columns < 1 or not (args.images or args.crop):
        parser.error("1以上の列数と画像を指定してください。")
    try:
        for source in [*args.images, *(pathlib.Path(name) for name, _, _ in args.crop or [])]:
            if args.output.exists() and args.output.samefile(source):
                raise ValueError(f"保存先が、並べる画像と同じファイルです: {args.output}")
        tiles = [_tile(path, i) for i, path in enumerate(args.images, 1)]
        for name, top, bottom in args.crop or []:
            tiles.append(_tile(pathlib.Path(name), len(tiles) + 1, (int(top), int(bottom))))
        grid = _grid(tiles, min(args.columns, len(tiles)))
        encoded = io.BytesIO()
        grid.save(encoded, "PNG")
        atomic_write(args.output, encoded.getvalue(), mode=0o644)
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        outcome.report_failure(
            str(exc),
            next_action=for_error(exc, hint="画像と切り出す範囲を確認し、-o に並べる画像とは別の保存先を指定してください。"),
        )
        return 1
    outcome.report_success(str(args.output))
    return 0


def _tile(path: pathlib.Path, index: int, span: tuple[int, int] | None = None) -> Image.Image:
    with Image.open(path) as source:
        title = f"#{index}  {source.width}x{source.height}"
        if span is not None:
            top, bottom = span
            if not 0 <= top < bottom <= source.height:
                raise ValueError(f"{path}: 0 <= TOP < BOTTOM <= {source.height}")
            title += f"  y={top}:{bottom}"
            source_region = source.crop((0, top, source.width, bottom))
        else:
            source_region = source
        image = source_region.convert("RGBA")
    if path.name.isascii() and path.name.isprintable():
        title += f"  {path.name}"
    font = ImageFont.load_default(size=16)
    width = max(image.width, math.ceil(font.getbbox(title)[2]) + 2 * _GAP)
    tile = Image.new("RGB", (width, image.height + _HEADER), "white")
    draw = ImageDraw.Draw(tile)
    draw.rectangle((0, 0, width, _HEADER - 1), fill="#24344a")
    draw.text((_GAP, 6), title, font=font, fill="white")
    tile.paste(image, (0, _HEADER), image)
    return tile


def _grid(tiles: list[Image.Image], columns: int) -> Image.Image:
    rows = list(itertools.batched(tiles, columns, strict=False))
    widths = [max(tile.width for tile in tiles[i::columns]) for i in range(columns)]
    heights = [max(tile.height for tile in row) for row in rows]
    size = sum(widths) + (columns + 1) * _GAP, sum(heights) + (len(rows) + 1) * _GAP
    grid = Image.new("RGB", size, "#aab6c6")
    y = _GAP
    for row, height in zip(rows, heights, strict=True):
        x = _GAP
        for tile, width in zip(row, widths, strict=False):
            grid.paste(tile, (x, y))
            x += width + _GAP
        y += height + _GAP
    return grid


if __name__ == "__main__":
    raise SystemExit(main())
