import importlib


def resolve(name: str):
    module, _, function = name.partition(":")
    return getattr(importlib.import_module(module), function)
