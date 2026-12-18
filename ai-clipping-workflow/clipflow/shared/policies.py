"""Loads the YAML policy files in clipflow/policies/."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

import yaml

POLICY_DIR = Path(__file__).resolve().parent.parent / "policies"


@lru_cache
def load(name: str) -> dict:
    with open(POLICY_DIR / f"{name}.yaml", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def editorial() -> dict:
    return load("editorial")


def platform(name: str) -> dict:
    return load("platforms")["platforms"].get(name, {})
