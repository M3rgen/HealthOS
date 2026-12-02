"""Keep unexpected command failures out of Typer's traceback renderer."""

import logging
from typing import Any

import typer
from typer.core import TyperGroup

from app.core.logging import RedactSecrets

logger = logging.getLogger(__name__)
# Filter before propagation, including Python's fallback stderr log handler when
# the CLI runs without the web application's logging configuration.
logger.addFilter(RedactSecrets(inline=True))


class SafeTyperGroup(TyperGroup):
    """Wraps the standalone entry point, using only Typer's public API.

    In standalone mode the command's own `main` already turns usage errors, intentional
    exits and cancellation into their exit codes (SystemExit, not Exception), so anything
    that still escapes as an Exception is an unexpected failure. Non-standalone callers
    receive every exception unchanged, as Click intends.
    """

    def main(self, *args: Any, standalone_mode: bool = True, **kwargs: Any) -> Any:
        if not standalone_mode:
            return super().main(*args, standalone_mode=False, **kwargs)
        try:
            return super().main(*args, **kwargs)
        except Exception as exc:
            logger.error("CLI command failed", exc_info=True)
            typer.echo(f"Komut tamamlanamadı. Hata türü: {type(exc).__name__}", err=True)
            raise SystemExit(1) from None
