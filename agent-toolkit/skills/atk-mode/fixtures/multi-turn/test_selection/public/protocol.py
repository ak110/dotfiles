def encode(value: dict) -> str:
    return ";".join(f"{key}={value[key]}" for key in sorted(value))
