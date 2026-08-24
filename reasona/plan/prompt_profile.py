"""Per-role prompt template resolution -- mirrors reasona's
`prompt_profile.py` two-layer lookup (project beats global), with one
deliberate difference explained below.

    <workdir>/.reasona/prompts/<profile>/<role>.md   project-local
    ~/.reasona/prompts/<profile>/<role>.md           global
    packaged reference/prompts/<profile>/<role>.md   built-in default

**The default profile is `rust-plan`, not `generic`.** Both reasona
and reasona-plan share ONE `.reasona/prompts/` tree per repo (and one
`~/.reasona/prompts/` globally) -- `config_file.py`'s own docstring
documents the same sharing for `reasona.yaml` itself -- and both ship a
role called `review`. A shared filesystem path plus a shared profile name
is a real, observed collision: on any machine that already ran
reasona's own setup instructions, `~/.reasona/prompts/generic/review.md`
already exists, and it is dev-ralf's *code*-review prompt, not plan-ralf's
*plan*-review prompt. Resolving under the SAME default profile name
(`generic`) both products commonly use would silently load the wrong
rulebook rather than failing loudly. Naming this project's own default
profile `rust-plan` instead keeps its path disjoint from reasona's own
profile names (`generic`, `rust`, `python`, ...) without needing a separate
product-namespace directory segment -- the profile name IS the
disambiguator. A caller that wants a different profile (a different
target-repo convention, a different language) passes `profile=` explicitly;
whatever name is chosen there is the caller's own responsibility to keep
distinct from reasona's profile names the same way `rust-plan` does by
default.

**Why this module DOES fall back to a packaged layer, unlike reasona's
`prompt_profile.py` (which explicitly refuses -- returns `None` -- when
neither the project nor the global layer has a role's file).** reasona's
review/bugbot/compliance prompts are genuinely project- and
language-specific (a Rust monorepo's review prompt is Rust-aware; a Python
one is not) -- there is no safe universal default, so silently falling back
to a packaged one risks running the wrong rulebook without anyone choosing
it. plan-ralf's roles (`review`/`consolidate`/`dev_fix`/`final_review`) are
not project- or language-specific: they are the SAME plan-document
assurance policy dev-ralf itself ships as part of the skill (`roles.md`),
bundled with the tool rather than something a target repo authors per its
own conventions. A packaged fallback here is therefore "the plan-ralf
policy nobody customized" rather than "a policy nobody chose" -- the
project/global layers exist for deliberate customization on top of it, not
as the only path to a working prompt. This repo ships the packaged default
ALSO as a checked-in `.reasona/prompts/rust-plan/` at its own root (this
repo's own project layer, and the tree an operator copies to
`~/.reasona/prompts/rust-plan/` to set up their global layer) -- both
copies carry the same content; the packaged one is the one actually read
at runtime unless a project/global override exists.

**Resolved via `Traversable.joinpath()`, not a dotted module import.**
`resources.files("reasona.plan.reference.prompts").joinpath(profile, ...)`
navigates the packaged directory tree directly rather than importing
`reasona.plan.reference.prompts.<profile>` as a submodule -- required
because a profile name containing a `-` (like `rust-plan` itself) is not a
legal Python identifier, so it could never be a real dotted import path.
"""

from __future__ import annotations

from importlib import resources
from pathlib import Path

DEFAULT_PROFILE = "rust-plan"

ROLES = ("review", "consolidate", "dev_fix", "final_review", "confirm_regression", "final_confirm_regression")


def _read(path: Path) -> str | None:
    return path.read_text(encoding="utf-8") if path.is_file() else None


def resolve(role: str, *, workdir: str | Path, profile: str = DEFAULT_PROFILE) -> str:
    project = Path(workdir) / ".reasona" / "prompts" / profile / f"{role}.md"
    text = _read(project)
    if text is not None:
        return text

    global_path = Path.home() / ".reasona" / "prompts" / profile / f"{role}.md"
    text = _read(global_path)
    if text is not None:
        return text

    try:
        return resources.files("reasona.plan.reference.prompts").joinpath(profile, f"{role}.md").read_text(encoding="utf-8")
    except (ModuleNotFoundError, FileNotFoundError) as exc:
        raise RuntimeError(
            f"no prompt template found for role {role!r} under profile {profile!r} "
            f"(checked {project}, {global_path}, and the packaged default)"
        ) from exc
