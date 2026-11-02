"""Per-role prompt template resolution -- mirrors reasona's
`prompt_profile.py` three-layer lookup (project beats global beats
packaged) exactly, save for the default profile name (below).

    <workdir>/.reasona/prompts/<profile>/<role>.md   project-local
    ~/.reasona/prompts/<profile>/<role>.md           global
    packaged reference/prompts/<profile>/<role>.md   built-in default

**The default profile is `default-plan`, not `generic`.** Both reasona
and reasona-plan share ONE `.reasona/prompts/` tree per repo (and one
`~/.reasona/prompts/` globally) -- `config_file.py`'s own docstring
documents the same sharing for `reasona.yml` itself -- and both ship a
role called `review`. A shared filesystem path plus a shared profile name
is a real, observed collision: on any machine that already ran
reasona's own setup instructions, `~/.reasona/prompts/generic/review.md`
already exists, and it is dev-ralf's *code*-review prompt, not plan-ralf's
*plan*-review prompt. Resolving under the SAME default profile name
(`generic`) both products commonly use would silently load the wrong
rulebook rather than failing loudly. Naming this project's own default
profile `default-plan` instead keeps its path disjoint from reasona's own
profile names (`generic`, `rust`, `python`, ...) without needing a separate
product-namespace directory segment -- the profile name IS the
disambiguator. An operator who wants a different profile (a different
target-repo convention) names it through `resolve_profile_name()`'s chain
-- `--profile`, `REASONA_PLAN_PROFILE`, `plan-profile:` -- and keeping that
name distinct from reasona's profile names, the way `default-plan` is, is
the operator's own responsibility.

**Why a packaged fallback is safe here.** plan-ralf's roles
(`review`/`consolidate`/`dev_fix`/`final_review`) are not project- or
language-specific: they are the SAME plan-document assurance policy
dev-ralf itself ships as part of the skill (`roles.md`), bundled with the
tool rather than something a target repo authors per its own conventions.
A packaged fallback here is "the plan-ralf policy nobody customized"
rather than "a policy nobody chose" -- the project/global layers exist for
deliberate customization on top of it, not as the only path to a working
prompt. reasona's own `prompt_profile.py` used to draw a real
distinction here -- its review/bugbot/compliance prompts are genuinely
project- and language-specific (a Rust monorepo's review prompt is
Rust-aware; a Python one is not), which argued against a packaged
universal default there -- but that module's own packaged layer was
reinstated too (its `rust-dev`/`python-dev` are shipped defaults an
operator can still fully override, not the only safe choice for every
repo), so the two resolvers no longer differ on this axis. What still
differs is only the DEFAULT PROFILE NAME, for the collision reason below.

**Resolved via `Traversable.joinpath()`, not a dotted module import.**
`resources.files("reasona.plan.reference.prompts").joinpath(profile, ...)`
navigates the packaged directory tree directly rather than importing
`reasona.plan.reference.prompts.<profile>` as a submodule -- required
because a profile name containing a `-` (like `default-plan` itself) is not a
legal Python identifier, so it could never be a real dotted import path.
"""

from __future__ import annotations

from importlib import resources
from pathlib import Path

from reasona import prompt_profile as dev_prompt_profile

DEFAULT_PROFILE = "default-plan"

PROFILE_KEY = "plan-profile"
PROFILE_ENV = "REASONA_PLAN_PROFILE"

#: The prompts a refine-plan run dispatches.
ROLES = ("review", "consolidate", "dev_fix", "final_review", "confirm_regression", "final_confirm_regression")

#: make-prd dispatches this one and none of `ROLES`.
REFORMAT_ROLE = "reformat"


def resolve_profile_name(
    *,
    flag: str | None = None,
    env: dict[str, str] | None = None,
    project_cfg: dict | None = None,
    global_cfg: dict | None = None,
) -> str:
    """flag > REASONA_PLAN_PROFILE env var > project `plan-profile:` > global > "default-plan".

    run-plan's own chain under refine-plan's names, so `dev-profile` never
    selects a plan profile: the two name different prompt sets.
    """
    return dev_prompt_profile.resolve_profile_name(
        flag=flag, env=env, project_cfg=project_cfg, global_cfg=global_cfg,
        key=PROFILE_KEY, env_var=PROFILE_ENV, default=DEFAULT_PROFILE,
    )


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
