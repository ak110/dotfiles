from __future__ import annotations

import pathlib
import subprocess
import sys
import types

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.serve.agent_routes import AgentListing
from agent_toolkit._common import published_distribution
from agent_toolkit._testing.atk_support import _isolate_agent_and_managed_temp_environment

__all__ = ["_isolate_agent_and_managed_temp_environment"]


class TestServeParser:
    def test_defaults_and_explicit_values(self) -> None:
        parser = atk._build_parser()  # noqa: SLF001
        defaults = parser.parse_args(["serve"])
        explicit = parser.parse_args(["serve", "--host", "0.0.0.0", "--port", "65535"])
        assert (defaults.host, defaults.port) == (None, None)
        assert (explicit.host, explicit.port) == ("0.0.0.0", 65535)

    @pytest.mark.parametrize("port", ["0", "65536"])
    def test_rejects_out_of_range_port(self, port: str) -> None:
        parser = atk._build_parser()  # noqa: SLF001
        with pytest.raises(SystemExit) as error:
            parser.parse_args(["serve", "--port", port])
        assert error.value.code == 2

    def test_dispatches_resolved_arguments(self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
        calls: list[dict[str, object]] = []

        def run(
            *,
            host: str | None,
            port: int | None,
            home: pathlib.Path,
            agent_listing: AgentListing,
        ) -> None:
            calls.append({"host": host, "port": port, "home": home, "agent_listing": agent_listing})

        serve = types.ModuleType("agent_toolkit._atk.serve.cli")
        serve.__dict__["run"] = run
        monkeypatch.setitem(sys.modules, "agent_toolkit._atk.serve.cli", serve)
        with pytest.raises(SystemExit) as error:
            atk.main(["serve", "--launched-code", "--host", "127.0.0.2", "--port", "28766"], home=tmp_path)
        assert error.value.code == 0
        assert calls == [
            {
                "host": "127.0.0.2",
                "port": 28766,
                "home": tmp_path,
                "agent_listing": atk.serve_agent_listing,
            }
        ]

    def test_returns_the_exit_code_of_the_distribution_it_moved_to(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        target = tmp_path / "release"
        moved: list[tuple[pathlib.Path, list[str]]] = []

        def restart(root: pathlib.Path, arguments: list[str]) -> int:
            moved.append((root, arguments))
            return 7

        monkeypatch.setattr(published_distribution, "serving_root", lambda _launched: target)
        monkeypatch.setattr(published_distribution, "restart_in_foreground", restart)
        monkeypatch.setattr(sys, "argv", ["atk.py", "serve", "--port", "28766"])
        with pytest.raises(SystemExit) as error:
            atk.main(["serve", "--port", "28766"], home=tmp_path)
        assert error.value.code == 7
        assert moved == [(target, ["serve", "--port", "28766"])]

    def test_non_serve_import_does_not_load_serve_dependencies(self) -> None:
        script_dir = pathlib.Path(atk.__file__).resolve().parent
        code = (
            "import sys; "
            f"sys.path.insert(0, {str(script_dir)!r}); "
            "import atk; "
            "raise SystemExit(1 if 'agent_toolkit._atk.serve.cli' in sys.modules else 0)"
        )

        result = subprocess.run([sys.executable, "-c", code], check=False)

        assert result.returncode == 0

    def test_wi_parser_loads_process_loop_and_glatasks_only_when_used(self) -> None:
        script_dir = pathlib.Path(atk.__file__).resolve().parent
        code = (
            "import sys; "
            f"sys.path.insert(0, {str(script_dir)!r}); "
            "import atk; "
            "atk._build_parser('wi', 'show'); "
            "heavy = {'agent_toolkit._atk.loop.cli', 'agent_toolkit._atk.glatasks', 'httpx'}; "
            "print(sorted(heavy & set(sys.modules)))"
        )

        result = subprocess.run([sys.executable, "-c", code], check=True, capture_output=True, text=True, encoding="utf-8")

        assert result.stdout.strip() == "[]"

    @pytest.mark.parametrize("arguments", [["process-loop", "status", "--local"], ["glatasks", "check", "--json"]])
    def test_wi_parser_registers_the_requested_subcommand(self, arguments: list[str]) -> None:
        requested = atk._build_parser("wi", arguments[0]).parse_args(["wi", *arguments])  # noqa: SLF001
        complete = atk._build_parser().parse_args(["wi", *arguments])  # noqa: SLF001
        ignored = {"subparser", "_help_parser"}
        assert {k: v for k, v in vars(requested).items() if k not in ignored} == {
            k: v for k, v in vars(complete).items() if k not in ignored
        }
