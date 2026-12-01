"""Allow running the AWS FinOps CLI via ``python -m aws_finops``."""

from __future__ import annotations

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
