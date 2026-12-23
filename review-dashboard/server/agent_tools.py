"""Owner sign-in under the application's dedicated agent home."""

import subprocess
import sys

from settings import command_settings
from adapters import get_adapter, login_environment


def login(settings):
    adapter = get_adapter(settings)
    command = adapter.login_command()
    if not command:
        print(
            "Set the API key environment variable or dedicated keyFile configured in local.json, then run make agent-check LIVE=1"
            + (
                " ROLE=review"
                if settings.role == "review"
                else " ADAPTER=" + settings.adapter
            )
        )
        return 0
    return subprocess.call(command, env=login_environment(adapter, settings))


def main():
    try:
        if sys.argv[1:] == ["login"]:
            return login(command_settings())
        raise ValueError("Use login")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(
            "FAIL: " + (str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
