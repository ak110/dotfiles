import sys
from pathlib import Path

from agent_toolkit._atk import config_settings
from agent_toolkit._git import public_destination, push_guard


def check(repo: Path, url: str, lines: list[str]) -> list[str]:
    terms = config_settings.saved_private_terms()
    private = bool(terms) and public_destination.private_repository(public_destination.github_repo(url), repo)
    failures, notice = push_guard.check_updates(repo, url, lines, terms, private=private)
    if notice:
        print(notice, file=sys.stderr)
    return failures


if __name__ == "__main__":
    errors = check(Path.cwd(), sys.argv[1], list(sys.stdin))
    for error in errors:
        print(error, file=sys.stderr)
    sys.exit(int(bool(errors)))
