"""Name -> `Provider` lookup. Single authority: PR 4's dispatcher and any
test that needs a provider both go through `get()`, never through a
hand-built `{...}[name]` of their own.
"""
from __future__ import annotations

from .agy import AgyProvider
from .base import Provider, UnknownProviderError
from .claude import ClaudeProvider
from .codex import CodexProvider
from .cursor import CursorProvider
from .muse import MuseProvider
from .ocr import OcrProvider
from .omp import OmpProvider
from .opencode import OpencodeProvider

_PROVIDERS: dict[str, Provider] = {
    p.name: p
    for p in (
        ClaudeProvider(),
        CodexProvider(),
        AgyProvider(),
        CursorProvider(),
        OpencodeProvider(),
        OmpProvider(),
        OcrProvider(),
        MuseProvider(),
    )
}


def get(name: str) -> Provider:
    """Look up a provider by name. Raises `UnknownProviderError` -- a
    misconfigured `.reasona/reasona.yaml` should fail loudly at dispatch
    time, not fall back to a guessed default.
    """
    try:
        return _PROVIDERS[name]
    except KeyError:
        known = ", ".join(sorted(_PROVIDERS))
        raise UnknownProviderError(f"unknown agent provider {name!r} (known: {known})") from None


def names() -> list[str]:
    return sorted(_PROVIDERS)
