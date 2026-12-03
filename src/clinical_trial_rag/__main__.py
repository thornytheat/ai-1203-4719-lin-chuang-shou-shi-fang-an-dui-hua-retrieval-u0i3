from __future__ import annotations

import os
import sys
from typing import Sequence

from .cli import main as cli_main

EXIT_OK = 0
EXIT_VALIDATION_ERROR = 2
EXIT_RUNTIME_CONFLICT = 3
EXIT_INTERRUPTED = 130


def configure_stdio_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8")
            except OSError:
                continue


def run_entrypoint(argv: Sequence[str] | None = None) -> int:
    configure_stdio_utf8()
    os.environ.setdefault("PYTHONUTF8", "1")
    try:
        return int(cli_main(argv))
    except KeyboardInterrupt:
        sys.stderr.write("Interrupted by user.\n")
        return EXIT_INTERRUPTED
    except ValueError as exc:
        sys.stderr.write(f"Validation error: {exc}\n")
        return EXIT_VALIDATION_ERROR
    except RuntimeError as exc:
        sys.stderr.write(f"Runtime conflict: {exc}\n")
        return EXIT_RUNTIME_CONFLICT


if __name__ == "__main__":
    exit_code = run_entrypoint(sys.argv[1:])
    raise SystemExit(exit_code)
