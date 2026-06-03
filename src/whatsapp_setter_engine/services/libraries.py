from __future__ import annotations

import json
from functools import lru_cache
from importlib.resources import files
from typing import Any


def _load_json(name: str) -> Any:
    path = files("whatsapp_setter_engine.data").joinpath(name)
    return json.loads(path.read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def resources_catalog() -> list[dict[str, Any]]:
    return _load_json("resources.json")


@lru_cache(maxsize=1)
def case_study_catalog() -> list[dict[str, Any]]:
    return _load_json("case_studies.json")


@lru_cache(maxsize=1)
def chat_framework() -> dict[str, Any]:
    return _load_json("chat_framework.json")


@lru_cache(maxsize=1)
def company_context() -> dict[str, Any]:
    return _load_json("company_context.json")
