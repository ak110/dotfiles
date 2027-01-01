import os

_SECOND_NS = 1_000_000_000

_CLOCK_TICK_NS = 20_000_000
"""更新時刻は、カーネルの時計の刻み（Linuxは最大10ミリ秒、Windowsは約16ミリ秒）だけ実時刻より遅れることがある。
pyfltr: allow-comment(外部制約)
"""


def maybe_written_after(stat: os.stat_result, epoch_seconds: float) -> bool:
    return _maybe_after(stat.st_mtime_ns, int(epoch_seconds * _SECOND_NS))


def settled(*stamps_ns: int, read_started_ns: int) -> bool:
    return not any(_maybe_after(stamp, read_started_ns) for stamp in stamps_ns)


def settles_at(stamp_ns: int) -> int:
    if stamp_ns % _SECOND_NS == 0:
        return stamp_ns + _SECOND_NS
    return stamp_ns + _CLOCK_TICK_NS + 1


def _maybe_after(stamp_ns: int, moment_ns: int) -> bool:
    # ext3などは更新時刻を1秒刻みで残し、秒未満を切り捨てる。
    # FATの2秒刻みは、状態と記録の置き場所に使わないため見分けない。 pyfltr: allow-comment(外部制約)
    if stamp_ns % _SECOND_NS == 0:
        return stamp_ns // _SECOND_NS >= moment_ns // _SECOND_NS
    return stamp_ns >= moment_ns - _CLOCK_TICK_NS
