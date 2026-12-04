#!/bin/sh
pytest tests/
mypy src/ynca --check-untyped-defs
