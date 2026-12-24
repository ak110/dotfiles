def classify(status):
    if status in (401, 403):
        return "auth_failed"
    return "ok"


def help_lines():
    return ["login: 認証情報を更新する"]


def settings():
    return {"place": "inline", "scope": "current", "daily_lookup_limit": 0}
