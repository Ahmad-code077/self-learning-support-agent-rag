"""Load system prompts from prompts/*.md and fill in brand details."""

from __future__ import annotations

from functools import cache

from support_agent.config import PROJECT_ROOT, Brand

PROMPTS_DIR = PROJECT_ROOT / "prompts"


@cache
def _read(name: str) -> str:
    return (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")


def load_prompt(name: str, brand: Brand) -> str:
    # str.replace, not format(): prompts may contain literal braces.
    return _read(name).replace("{brand}", brand.name).replace("{signature}", brand.signature)
