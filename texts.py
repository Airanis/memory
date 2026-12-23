"""Texts sent to the model, outside the code: texts/<lang>.toml, then your own files.

Language: AIRANIS_LANG (default "en"). Your files: <lang>.toml in the folders of AIRANIS_TEXTS_DIRS (comma
separated); they win over the shipped ones. Placeholders use $name (string.Template).
"""
from __future__ import annotations

import os
import tomllib
from pathlib import Path
from string import Template

SHIPPED = Path(__file__).parent / "texts"


def _flatten(data: dict, prefix: str = "") -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in data.items():
        if isinstance(value, dict):
            out.update(_flatten(value, f"{prefix}{key}."))
        else:
            out[f"{prefix}{key}"] = str(value)
    return out


class Texts:
    def __init__(self, lang: str | None = None, dirs: list[str] | None = None):
        self.lang = lang or os.environ.get("AIRANIS_LANG", "") or "en"
        if dirs is None:
            dirs = [d.strip() for d in os.environ.get("AIRANIS_TEXTS_DIRS", "").split(",") if d.strip()]
        self.texts: dict[str, str] = {}
        for folder in [SHIPPED, *map(Path, dirs)]:
            for name in dict.fromkeys(["en", self.lang]):
                f = folder / f"{name}.toml"
                if f.is_file():
                    self.texts.update(_flatten(tomllib.loads(f.read_text(encoding="utf-8"))))

    def __call__(self, key: str, **values) -> str:
        if key not in self.texts:
            raise KeyError(f"no text for {key!r} ({self.lang})")
        return Template(self.texts[key]).safe_substitute(values)


T = Texts()
