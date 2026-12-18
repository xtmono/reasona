"""Per-project review/bugbot/compliance prompt profiles.

dev-ralf's actual review/bugbot/compliance prompts (worker.md -> *Verify
cycles* / *Role I/O*) are project- and language-specific -- a Rust
monorepo's are Rust-aware (`agent/rust-rules.md`, cargo-specific bug
classes) and dispatch to that project's own skills (`ext-bugbot`,
`ext-review`). A different project
(a Python monorepo, a Go service) needs different prompts, not reasona's
own hardcoded ones -- so these live as plain files under `.reasona/prompts/
<profile>/`, selected by NAME through the same flag > env var > project cfg
> global cfg > default chain as every other setting in this project.

Profile name resolution reads `dev-profile:` from the same `reasona.yml`
`reasona.config_file` already reads `dev-models:` from ("dev-profile"
for symmetry with "dev-models" -- both namespaced under this project's
`dev-` prefix in that shared, product-namespaced file; see config_file.py).

Prompt file resolution, once the profile name is known -- three layers,
project beats global beats packaged, mirroring `reasona.plan.
prompt_profile`'s own resolution chain on the refine-plan side:

    <workdir>/.reasona/prompts/<profile>/<role>.md      project-local (a target repo's own profile)
    ~/.reasona/prompts/<profile>/<role>.md               global (an operator's shared profile across repos)
    packaged reference/templates/<role>.md               built-in default, filled with
             reference/prompts/<profile>/fragments.yaml  what that profile supplies

**One body per role in the packaged layer.** The packaged profiles used to
be whole copies of each other, differing in two example lines per file, so
every edit to review policy had to be made once per language and the copies
drifted. A role's text now lives once, as a `string.Template`
(`reference/templates/<role>.md`), and a packaged profile is the values it
fills in (`fragments.yaml`): its example finding, and the paragraphs only
its language has -- the defect forms bugbot hunts, how a weakened check is
spelled. A profile with nothing to add gives an empty value, and the
paragraph is dropped. The two writable layers are unchanged: a file there
is the operator's whole prompt for that role, returned verbatim.

**What a repository adds, without replacing.** A whole `<role>.md` cuts a
repository off from every later edit of the packaged prompt, which is too
much to pay for one added sentence. A `fragments.yaml` in a writable layer
gives the `PROJECT_FRAGMENTS` instead -- `<role>_rules`, a paragraph no
profile fills, one per role in `PROJECT_RULE_ROLES` -- and the packaged
body and the profile's own fragments stay in force around them. It may give nothing else: a profile's
fragment is replaced only by replacing the prompt. `project_fragments()`
refuses whatever would not reach a prompt rather than skipping it.

**Packaged fallback, reinstated.** This module used to stop at two layers,
on the grounds that these prompts are project- and language-specific with
no safe universal default, and a third, invisible layer inside
site-packages is one an operator cannot see or edit. That trade is no
longer the one this project makes: a profile per supported language
(`rust-dev`, `python-dev`, `go-dev`, `node-dev`, `php-dev`) ships packaged, so an operator gets a
working prompt for each out of the box, same as refine-plan's own
`default-plan` default. A profile name that is neither packaged nor defined in either
`.reasona/prompts/` layer still resolves to `None` for every role -- an
unknown name is not silently mapped onto a packaged one it never asked for.

`<role>` is one of `review`/`recheck`/`bugbot`/`compliance`/`final_audit`
in practice -- `dev` has no fixed prompt file of its own (dev-ralf-faithful:
its task content IS the plan document's own PR section, not a template).

**Per-PR-unit profiles, for repos with more than one language.** A single
repo-wide `dev-profile:` cannot express a monorepo whose Rust crates and
Python services need different review policies -- reviewing a Python
service against Rust-aware prompts is worse than having no profile at all,
because it produces confident findings from the wrong rulebook. So the
profile is resolved PER PR UNIT, from the `files:` that unit already
declares in the manifest (the same retrieval key `memory.select()` uses, so
it costs nothing new):

    pr_unit's own `profile:`     explicit, wins outright
    dev-profile-map: glob match  declared once per repo
    dev-profile:                 repo-wide default
    "python-dev"                 built-in default name

    # <repo>/.reasona/reasona.yml
    dev-profile: rust-dev
    dev-profile-map:
      "crates/**": rust
      "services/**/*.py": python

**A unit whose files map to two different profiles is refused, not
resolved.** Picking the most-specific glob or the majority language would
be deterministic and would also mean a unit spanning two languages gets
reviewed under one language's policy with nothing said about it. The other
half of the change goes unreviewed by any rulebook that applies to it,
silently -- the exact substitution failure this module already refuses for
an unknown profile name. The author either states `profile:` explicitly or
splits the unit, and splitting is what the 5-unit plan cap is pushing
toward anyway.
"""

from __future__ import annotations

import fnmatch
import os
import re
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path
from string import Template

import yaml

#: `python-dev` rather than another packaged profile: none is more
#: correct in the abstract, so the tie goes to the language this tool is
#: written in -- a repo that runs reasona on reasona gets a working
#: profile without stating one. A Rust repo says `dev-profile: rust-dev`.
DEFAULT_PROFILE = "python-dev"

PROFILE_KEY = "dev-profile"
PROFILE_ENV = "REASONA_DEV_PROFILE"

#: A packaged profile is this one file: the values it gives the shared role
#: templates. A directory without it is not a profile.
FRAGMENTS_FILE = "fragments.yaml"

_TEMPLATE_SUFFIX = ".md"

#: The roles a repository may add rules to: each judges the whole change.
#: `recheck` is left out -- it confirms named findings and checks their fix
#: for regressions, and a rule added there would be a third thing to judge by.
PROJECT_RULE_ROLES = ("review", "bugbot", "compliance", "final_audit")

#: Fragments a repository gives rather than a profile -- `<role>_rules`,
#: each mapped to the role whose prompt it is added to. No packaged profile
#: gives one: the paragraph is absent until a repository's own
#: `fragments.yaml` fills it.
PROJECT_FRAGMENTS = {f"{role}_rules": role for role in PROJECT_RULE_ROLES}

#: A fragment stands as a paragraph of its own in a template. One a profile
#: leaves empty leaves the blank lines around it behind.
_PARAGRAPH_GAP = re.compile(r"\n{3,}")


class FragmentError(ValueError):
    """A repository's `fragments.yaml` holds something no prompt would use.

    Raised rather than skipped: an addition dropped without a word is
    dropped again on every run after it.
    """


class ProfileConflict(ValueError):
    """One PR unit's files map to more than one profile.

    Carries the per-path mapping so the caller can name the conflict
    concretely -- "PR 3 spans two profiles" is only actionable if it also
    says which file pulled in which.
    """

    def __init__(self, unit_index: str, mapping: dict[str, str]) -> None:
        self.unit_index = unit_index
        self.mapping = mapping
        detail = "\n  ".join(f"{path} -> {profile}" for path, profile in sorted(mapping.items()))
        super().__init__(
            f"PR {unit_index} spans {len(set(mapping.values()))} profiles:\n  {detail}\n"
            "A single review policy cannot cover both. Either set `profile:` on "
            f"PR {unit_index} explicitly, or split it into separate PR units."
        )


def _profile_map(cfg: dict | None) -> dict[str, str]:
    raw = (cfg or {}).get("dev-profile-map")
    if not isinstance(raw, dict):
        return {}
    return {
        str(glob): str(name).strip()
        for glob, name in raw.items()
        if isinstance(name, str) and name.strip()
    }


def parse_profile_map(entries) -> dict[str, str]:
    """`GLOB=PROFILE` pairs from a repeated flag or a comma-separated env
    var, in the order given -- the same two shapes `--review` and
    `REASONA_*_REVIEW_MODEL` already use for a repeatable setting, rather
    than a third syntax for the same idea.

    Split on the FIRST `=`: a profile name never contains one, a glob
    plausibly could. An entry with no `=`, an empty glob or an empty name
    raises rather than being dropped -- a mapping silently missing one
    entry sends that unit's files to the default profile, which is the
    silent-substitution failure this module refuses everywhere else.
    """
    if isinstance(entries, str):
        entries = [e for e in entries.split(",")]
    mapping: dict[str, str] = {}
    for entry in entries or []:
        entry = str(entry).strip()
        if not entry:
            continue
        glob, sep, name = entry.partition("=")
        glob, name = glob.strip(), name.strip()
        if not sep or not glob or not name:
            raise ValueError(f"profile map entry must be GLOB=PROFILE, got {entry!r}")
        mapping[glob] = name
    return mapping


def _match_glob(path: str, glob: str) -> bool:
    """`fnmatch` with the `**/` prefix people expect -- same reasoning as
    the glob helpers elsewhere in this project: `fnmatch`'s `*` already
    crosses `/`, so
    a literal `**/x` demands a separator and misses a top-level match.
    """
    if fnmatch.fnmatch(path, glob):
        return True
    if glob.startswith("**/") and fnmatch.fnmatch(path, glob[3:]):
        return True
    return False


def resolve_unit_profile(
    *,
    files: list[str],
    unit_profile: str | None = None,
    unit_index: str = "?",
    project_cfg: dict | None = None,
    global_cfg: dict | None = None,
    fallback: str | None = None,
    flag_map: dict[str, str] | None = None,
    env: dict[str, str] | None = None,
) -> str:
    """The profile one PR unit is reviewed under.

    `unit_profile` (the manifest's own `profile:`) wins outright -- it is the
    author stating the answer, and a path map is a default, never an
    override of an explicit statement.

    Otherwise every declared file is matched against the profile map,
    resolved through the same five layers every other setting uses
    (`--profile-map GLOB=PROFILE` repeated > `REASONA_DEV_PROFILE_MAP`
    comma-separated > project `dev-profile-map:` > global > empty),
    whole-block at each. Files matching nothing are ignored rather than treated as the
    default profile: a PR that edits `crates/x/lib.rs` and `README.md` is a
    Rust PR, and counting the README as "rust-dev" would manufacture a
    conflict out of every doc change.

    Raises `ProfileConflict` when the matched files disagree.
    """
    if unit_profile and unit_profile.strip():
        return unit_profile.strip()

    # flag (this call's own, then this process's `--profile-map`) >
    # REASONA_DEV_PROFILE_MAP > project > global, whole-block at
    # every layer -- the same precedence `resolve_profile_name()` applies to
    # the single `dev-profile:`, and whole-block for the reason the
    # docstring above gives: half a mapping from one layer and half from
    # another is a map nobody wrote.
    from reasona import config_file

    env = env if env is not None else dict(os.environ)
    mapping = (
        (flag_map or {})
        or config_file.profile_map_pin()
        or parse_profile_map(env.get("REASONA_DEV_PROFILE_MAP") or "")
        or _profile_map(project_cfg)
        or _profile_map(global_cfg)
    )
    matched: dict[str, str] = {}
    for path in files or []:
        for glob, name in mapping.items():
            if _match_glob(path, glob):
                matched[path] = name
                break

    distinct = set(matched.values())
    if len(distinct) > 1:
        raise ProfileConflict(unit_index, matched)
    if distinct:
        return distinct.pop()
    return fallback or DEFAULT_PROFILE


def resolve_profile_name(
    *,
    flag: str | None = None,
    env: dict[str, str] | None = None,
    project_cfg: dict | None = None,
    global_cfg: dict | None = None,
    key: str = PROFILE_KEY,
    env_var: str = PROFILE_ENV,
    default: str = DEFAULT_PROFILE,
) -> str:
    """flag > REASONA_DEV_PROFILE env var > project `dev-profile:` > global > "python-dev".

    `project_cfg`/`global_cfg` are the same loaded `reasona.yml` dicts
    `reasona.model_config.resolve()` takes -- callers that already
    loaded them once (e.g. `resolve_all`'s caller) pass the same dicts
    through instead of re-reading the file.

    `key`/`env_var`/`default` name the setting. refine-plan resolves its own
    `plan-profile` through this same chain (`reasona.plan.prompt_profile`).
    """
    if flag and flag.strip():
        return flag.strip()

    env = env if env is not None else dict(os.environ)
    env_val = env.get(env_var)
    if env_val and env_val.strip():
        return env_val.strip()

    project_cfg = project_cfg or {}
    project_val = project_cfg.get(key)
    if isinstance(project_val, str) and project_val.strip():
        return project_val.strip()

    global_cfg = global_cfg or {}
    global_val = global_cfg.get(key)
    if isinstance(global_val, str) and global_val.strip():
        return global_val.strip()

    return default


def resolve_prompt(role: str, *, profile: str, workdir: str | Path | None = None) -> str | None:
    """Return `role`'s prompt text under `profile`, project then global then
    packaged, or None if no layer has it.

    None is a legitimate outcome, not an error -- a profile that doesn't
    define e.g. `final_audit.md` anywhere means that role runs without a
    fixed prompt override (caller decides the fallback, if any). This
    function never falls back to a DIFFERENT profile's files -- an operator
    who names a profile that is neither packaged nor defined in either
    `.reasona/prompts/` layer gets None for
    every role, not a silent slide onto a packaged default it never asked
    for (that would be exactly the kind of silent substitution
    CONDUCTOR-COLLAPSE guards against elsewhere in this project).
    """
    workdir = Path(workdir) if workdir is not None else Path.cwd()
    added = project_fragments(profile, workdir)
    for layer in _writable_layers(profile, workdir):
        path = layer / f"{role}.md"
        if path.is_file():
            return path.read_text(encoding="utf-8")
    return _packaged_prompt(role, profile, added)


def _writable_layers(profile: str, workdir: Path) -> tuple[Path, Path]:
    """`profile`'s directory in the project layer, then the global one."""
    return (
        workdir / ".reasona" / "prompts" / profile,
        Path.home() / ".reasona" / "prompts" / profile,
    )


def _read_project_fragments(path: Path) -> dict[str, str]:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise FragmentError(f"{path}: not valid YAML ({exc})") from exc

    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise FragmentError(f"{path}: must map a fragment name to its text")

    allowed = ", ".join(sorted(PROJECT_FRAGMENTS))
    for name, text in raw.items():
        if name not in PROJECT_FRAGMENTS:
            raise FragmentError(
                f"{path}: {name!r} is not a fragment a repository gives (it may give: {allowed}). "
                "To change the rest of a prompt, replace it whole with a <role>.md beside this file."
            )
        if not isinstance(text, str):
            raise FragmentError(f"{path}: {name!r} must be text")
    return {name: text.strip() for name, text in raw.items()}


def project_fragments(profile: str, workdir: str | Path | None = None) -> dict[str, str]:
    """What the repository adds to `profile`'s packaged prompts: the
    `PROJECT_FRAGMENTS` its own `fragments.yaml` gives, project layer over
    global, name by name.

    Raises `FragmentError` for anything that would not reach a prompt -- a
    name outside `PROJECT_FRAGMENTS`, an addition to a role whose prompt a
    `<role>.md` replaces whole, an addition to a profile that is not
    packaged and so has no prompt to add to.
    """
    workdir = Path(workdir) if workdir is not None else Path.cwd()
    project, global_ = _writable_layers(profile, workdir)

    added: dict[str, str] = {}
    sources: dict[str, Path] = {}
    # Global first: the project layer's value for a name replaces it.
    for layer in (global_, project):
        path = layer / FRAGMENTS_FILE
        if not path.is_file():
            continue
        for name, text in _read_project_fragments(path).items():
            added[name] = text
            sources[name] = path

    added = {name: text for name, text in added.items() if text}
    if not added:
        return added

    if _packaged_fragments(profile) is None:
        path = sources[next(iter(added))]
        raise FragmentError(
            f"{path}: profile {profile!r} is not packaged, so there is no packaged prompt to add to. "
            "Write the text into this profile's own <role>.md."
        )

    for name in added:
        role = PROJECT_FRAGMENTS[name]
        for layer in (project, global_):
            whole = layer / f"{role}.md"
            if whole.is_file():
                raise FragmentError(
                    f"{sources[name]}: {name!r} adds to the packaged {role} prompt, but {whole} "
                    "replaces that prompt whole, so the addition would never be used. Remove one."
                )
    return added


def _templates() -> Traversable:
    return resources.files("reasona.reference").joinpath("templates")


def _packaged_fragments(profile: str) -> dict[str, str] | None:
    """What packaged `profile` gives the role templates, or None when no
    such profile ships. An empty name would otherwise read a file beside
    the profile directories as a profile."""
    if not profile:
        return None

    try:
        path = resources.files("reasona.reference.prompts").joinpath(profile, FRAGMENTS_FILE)
        if not path.is_file():
            return None
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (ModuleNotFoundError, FileNotFoundError):
        return None

    if not isinstance(raw, dict) or not all(isinstance(v, str) for v in raw.values()):
        raise ValueError(f"packaged profile {profile!r}: {FRAGMENTS_FILE} must map names to text")
    return {str(name): text.strip() for name, text in raw.items()}


def _packaged_prompt(role: str, profile: str, added: dict[str, str] | None = None) -> str | None:
    """`role`'s shared template filled with packaged `profile`'s fragments,
    and with `added` -- what the repository gives (`project_fragments()`).

    One body per role, so a sentence of review policy is edited once for
    every language. The body is never a fallback: a name that ships no
    fragments gets None, the same refusal `resolve_prompt()` documents.
    A fragment the template names and the profile lacks raises -- a
    packaging defect, not a state an operator can reach.
    """
    fragments = _packaged_fragments(profile)
    if fragments is None:
        return None

    try:
        template = _templates().joinpath(f"{role}{_TEMPLATE_SUFFIX}")
        if not template.is_file():
            return None
        body = template.read_text(encoding="utf-8")
    except (ModuleNotFoundError, FileNotFoundError):
        return None
    values = {**dict.fromkeys(PROJECT_FRAGMENTS, ""), **fragments, **(added or {})}
    return _PARAGRAPH_GAP.sub("\n\n", Template(body).substitute(values))


def _packaged_profiles() -> dict[str, set[str]]:
    """profile name -> role names shipped in `reference/`: every profile
    that ships fragments has every role that ships a template.

    Isolated from `available_profiles()`'s filesystem-layer loop below
    because `Traversable.iterdir()` (unlike `Path.iterdir()`) is not
    guaranteed by every resource backend `importlib.resources` can return --
    a packaged-layer read failure here is a diagnostic gap, never a reason
    to fail the caller that just wants to know what the two writable layers
    contain.
    """
    found: dict[str, set[str]] = {}
    try:
        roles = {
            p.name[: -len(_TEMPLATE_SUFFIX)] for p in _templates().iterdir() if p.name.endswith(_TEMPLATE_SUFFIX)
        }
        if not roles:
            return found

        for profile_dir in resources.files("reasona.reference.prompts").iterdir():
            if profile_dir.is_dir() and profile_dir.joinpath(FRAGMENTS_FILE).is_file():
                found[profile_dir.name] = set(roles)
    except (ModuleNotFoundError, FileNotFoundError, NotADirectoryError):
        pass
    return found


def available_profiles(workdir: str | Path | None = None) -> dict[str, list[str]]:
    """profile name -> sorted role names, merged across all three layers.

    A diagnostic for the failure this layering makes possible: `pr_cycle`
    aborting with "no review prompt for profile 'some-typo'" says what is
    missing but not what IS present, and an operator whose global layer was
    never set up has no way to tell that apart from a typo'd profile name.
    Project entries shadow global ones which shadow packaged ones per
    (profile, role), matching `resolve_prompt`'s own precedence -- though
    for this function shadowing only affects nothing, since every layer
    contributes to the same role-name SET rather than overwriting a value.
    """
    workdir = Path(workdir) if workdir is not None else Path.cwd()
    found: dict[str, set[str]] = _packaged_profiles()
    # Global first, then project -- later writes win, same as resolution.
    for root in (
        Path.home() / ".reasona" / "prompts",
        workdir / ".reasona" / "prompts",
    ):
        if not root.is_dir():
            continue
        for profile_dir in sorted(root.iterdir()):
            if not profile_dir.is_dir():
                continue
            roles = {p.stem for p in profile_dir.glob("*.md")}
            if roles:
                found.setdefault(profile_dir.name, set()).update(roles)
    return {name: sorted(roles) for name, roles in sorted(found.items())}
