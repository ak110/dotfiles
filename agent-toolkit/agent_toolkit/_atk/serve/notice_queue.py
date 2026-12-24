import asyncio


class NoticeQueue(asyncio.Queue[str]):
    def __init__(self) -> None:
        super().__init__()
        self._payloads: dict[str, str] = {}

    def notify(self, key: str, payload: str) -> None:
        waiting = key in self._payloads
        self._payloads[key] = payload
        if not waiting:
            self.put_nowait(key)

    def count(self, prefix: str) -> int:
        return sum(key.startswith(prefix) for key in self._payloads)

    def discard(self, prefix: str) -> None:
        kept = [(key, payload) for key, payload in self._payloads.items() if not key.startswith(prefix)]
        while not self.empty():
            self.get_nowait()
        for key, payload in kept:
            self.notify(key, payload)

    def _get(self) -> str:
        return self._payloads.pop(super()._get())
