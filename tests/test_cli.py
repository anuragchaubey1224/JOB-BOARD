"""The CLI exists to make provenance visible in one command."""

from __future__ import annotations

import io

from liveness.__main__ import main, print_config
from liveness.config import Settings


def test_config_command_runs() -> None:
    assert main(["config"]) == 0


def test_output_separates_assumed_from_measured() -> None:
    out = io.StringIO()
    print_config(Settings(_env_file=None), stream=out)
    text = out.getvalue()

    assert "ASSUMED" in text
    assert "lambda_per_day" in text
    assert "hazard.lambda_per_day" in text  # listed again in the warning block
    assert "open item #1" in text


def test_credentials_are_masked() -> None:
    out = io.StringIO()
    print_config(Settings(_env_file=None), stream=out)
    assert "liveness:liveness@" not in out.getvalue()
