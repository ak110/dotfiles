import pathlib


class Attachments:
    def __init__(self, root: str) -> None:
        self.root = pathlib.PurePosixPath(root)
        self.links: dict[str, str] = {}

    def reference(self, name: str) -> str:
        return str(self.root / name)

    def associate(self, name: str, owner: str) -> str:
        self.links[name] = owner
        return name

    def delete(self, name: str) -> bool:
        return self.links.pop(name, None) is not None
