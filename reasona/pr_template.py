"""The body skeleton of the PRs and issues this pipeline opens: the target
repository's own GitHub templates where it has them, the built-in default
otherwise.

A template is read into ordered `## ` sections, and only those headings
reach the body:

    template file                      what reasona reads from it
    -------------                      --------------------------
    # Pull Request          ─┐
    <!-- intro -->           ├──────▶  dropped: it sits above every section
                            ─┘
    ## Changes              ──────▶  heading (required, in this order)
    <!-- one bullet each --> ─────▶  guidance for the model, never output
    -                       ──────▶  guidance (a placeholder to fill in)
    ## Test                 ──────▶  heading
    - [x] tests pass        ──────▶  checklist, kept and output unticked
    Closes #                ──────▶  dropped: reasona writes its own line

The PR body always carries `## Plan reference`, the unit's identity line
(`gh_pr.plan_unit_reference()`): a template without the section gets it
appended last. `render()` fills each section from the text the model wrote
for it, else from what the caller knows without a model (`Fill`).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

import yaml

from reasona import config_file


class Fill(Enum):
    """What a section holds when the model wrote nothing usable for it.
    A section named like a default section (case-insensitive) takes that
    section's fill; without a `Changes` section, the template's first one
    describes the change; every other section is `TEMPLATE`."""

    #: What the change does. Its model-written text is also the squash
    #: commit body.
    CHANGES = "changes"
    #: Why the change is needed.
    PURPOSE = "purpose"
    #: How the change was verified.
    VERIFICATION = "verification"
    #: The unit's identity line. Never model-written.
    REFERENCE = "reference"
    #: The template's own checklist, else `(none)`.
    TEMPLATE = "template"


#: reasona's own identity section, the one heading every PR body carries.
PLAN_REFERENCE = "Plan reference"

#: What a section with nothing in it says.
EMPTY_TEXT = "(none)"

#: The default section a heading names, compared case-insensitively.
_DEFAULT_FILLS = {
    "changes": Fill.CHANGES,
    "why we need this": Fill.PURPOSE,
    "test": Fill.VERIFICATION,
    PLAN_REFERENCE.casefold(): Fill.REFERENCE,
}


@dataclass(frozen=True)
class Section:
    heading: str
    #: The template's own text for this section -- HTML comment contents
    #: and placeholder lines -- for the model to read, never output.
    guidance: str = ""
    #: Checklist lines, each box unticked, continuation lines kept.
    checklist: tuple[str, ...] = ()
    fill: Fill = Fill.TEMPLATE

    @property
    def key(self) -> str:
        """The heading compared case-insensitively: how model-written text
        is matched to a section, and a PR section to an issue section."""
        return self.heading.casefold()


@dataclass(frozen=True)
class BodyTemplate:
    sections: tuple[Section, ...]
    #: The repository-relative file it was read from; `None` for a default.
    source: str | None = None

    def headings(self) -> tuple[str, ...]:
        return tuple(s.heading for s in self.sections)

    def section_for(self, fill: Fill) -> Section | None:
        return next((s for s in self.sections if s.fill is fill), None)

    def heading_list(self) -> str:
        """The headings as a prompt or a refusal names them:
        `` `## Changes`, `## Test` ``."""
        return ", ".join(f"`## {h}`" for h in self.headings())


_HEADING_RE = re.compile(r"^ {0,3}##[ \t]+(?P<text>.*?)(?:[ \t]+#+)?[ \t]*$")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_COMMENT_RE = re.compile(r"<!--(?P<text>.*?)(?:-->|\Z)", re.DOTALL)
_COMMENT_TOKEN_RE = re.compile(r"\x00(\d+)\x00")
_CHECKLIST_RE = re.compile(r"^(?P<lead>\s*[-*+]\s+)\[[ xX]\](?P<rest>.*)$")
#: A closing-keyword line with or without its number (`Closes #`): GitHub's
#: link to an issue, which reasona writes itself when `pr.issue` is on.
_CLOSING_LINE_RE = re.compile(
    r"^\s*(?:clos(?:e|es|ed)|fix(?:e[sd])?|resolv(?:e|es|ed))\s+#\d*\s*$", re.IGNORECASE,
)


def parse(text: str, *, source: str | None = None) -> BodyTemplate | None:
    """`text`'s `## ` sections in order, or `None` when it has none.

    - Text above the first `## ` heading (a `# Title`, an intro) is dropped.
    - An HTML comment is guidance: its text goes to the section's
      `guidance`, never to the body. A heading inside one is no heading.
    - A `## ` line inside a fenced code block is no heading either.
    - A checklist item (`- [ ] ...`) is kept with its indented continuation
      lines, its box unticked: reasona ticks nothing it has not verified.
    - A closing-reference line (`Closes #`) is dropped.
    - Every other line is guidance.
    """
    comments: list[str] = []

    def _token(m: re.Match) -> str:
        comments.append(m.group("text"))
        return f"\x00{len(comments) - 1}\x00"

    flat = _COMMENT_RE.sub(_token, text.replace("\r\n", "\n"))

    raw: list[tuple[str, list[str]]] = []
    fence: str | None = None
    for line in flat.split("\n"):
        marker = m.group(1) if (m := _FENCE_RE.match(line)) else None
        if fence is None and marker:
            fence = marker
        elif fence is not None and marker and marker[0] == fence[0] and len(marker) >= len(fence):
            fence = None
        elif fence is None and (m := _HEADING_RE.match(line)) and m.group("text").strip():
            raw.append((_COMMENT_TOKEN_RE.sub("", m.group("text")).strip(), []))
            continue
        if raw:
            raw[-1][1].append(line)

    sections = [_section(heading, lines, comments) for heading, lines in raw if heading]
    if not sections:
        return None
    return BodyTemplate(tuple(_assign_fills(sections)), source)


def _section(heading: str, lines: list[str], comments: list[str]) -> Section:
    guidance: list[str] = []
    checklist: list[str] = []
    in_item = False
    for line in lines:
        for n in _COMMENT_TOKEN_RE.findall(line):
            guidance.append(_dedent(comments[int(n)]))
        line = _COMMENT_TOKEN_RE.sub("", line).rstrip()

        if in_item and line[:1].isspace() and line.strip() and not _CHECKLIST_RE.match(line):
            checklist.append(line)
            continue
        in_item = False
        if not line.strip() or _CLOSING_LINE_RE.match(line):
            continue

        m = _CHECKLIST_RE.match(line)
        if m:
            checklist.append(f"{m.group('lead')}[ ]{m.group('rest')}")
            in_item = True
            continue
        guidance.append(line.strip())
    return Section(heading, "\n".join(g for g in guidance if g), tuple(checklist))


def _dedent(comment: str) -> str:
    return "\n".join(line.strip() for line in comment.strip().splitlines() if line.strip())


def _assign_fills(sections: list[Section]) -> list[Section]:
    filled = [
        Section(s.heading, s.guidance, s.checklist, _DEFAULT_FILLS.get(s.key, Fill.TEMPLATE))
        for s in sections
    ]
    if any(s.fill is Fill.CHANGES for s in filled):
        return filled
    for i, s in enumerate(filled):
        if s.fill is Fill.TEMPLATE:
            filled[i] = Section(s.heading, s.guidance, s.checklist, Fill.CHANGES)
            break
    return filled


def with_reference(template: BodyTemplate) -> BodyTemplate:
    """`template` with `## Plan reference` appended last when it has none."""
    if template.section_for(Fill.REFERENCE) is not None:
        return template
    return BodyTemplate((*template.sections, Section(PLAN_REFERENCE, fill=Fill.REFERENCE)), template.source)


#: The PR body without a repository template: what every PR carried before
#: templates were read.
DEFAULT_PR = parse("## Changes\n\n## Why we need this\n\n## Test\n\n## Plan reference\n")

#: The issue body without a repository issue template: three of the PR
#: body's own headings, so an issue and its PR name the parts of one change
#: the same way.
DEFAULT_ISSUE = parse("## Why we need this\n\n## Changes\n\n## Test\n")


@dataclass(frozen=True)
class PrFormat:
    """How a repository wants its PRs written: the body skeleton and the
    language of the prose reasona generates for it."""

    pr: BodyTemplate
    language: str


DEFAULT_FORMAT = PrFormat(DEFAULT_PR, config_file.PR_LANGUAGE_DEFAULT)


def for_repo(repo_root: Path) -> PrFormat:
    """The format `repo_root`'s files ask for: `pr.template` and
    `pr.language` from `.reasona/reasona.yml` over the global file, and the
    template read from `repo_root` itself -- the base checkout, never a
    unit's worktree."""
    project, global_ = config_file.load_project(repo_root), config_file.load_global()
    return PrFormat(
        load_pr(repo_root, config_file.resolve_pr_template(project, global_)),
        config_file.resolve_pr_language(project, global_),
    )


#: Where GitHub looks for a single PR template, in the order read here.
_PR_TEMPLATE_DIRS = (".github", ".", "docs")
_PR_TEMPLATE_NAME = "pull_request_template.md"
_PR_TEMPLATE_SUBDIR = "pull_request_template"
_ISSUE_TEMPLATE_SUBDIR = "issue_template"


def load_pr(repo_root: Path, setting: config_file.PrTemplateSetting | None) -> BodyTemplate:
    """The PR body skeleton for `repo_root`, `## Plan reference` included.

    `setting` (`pr.template`) names the file; a file it names that does not
    exist is a `ConfigError`. Without it, the first of
    `.github/pull_request_template.md`, `pull_request_template.md` and
    `docs/pull_request_template.md` (file names compared case-insensitively),
    then the one `*.md` file in `.github/PULL_REQUEST_TEMPLATE/` when it
    holds exactly one. No template, or one without a `## ` section: the
    default."""
    if setting is not None:
        path = repo_root / setting.path
        if not path.is_file():
            raise config_file.ConfigError(f"{setting.source}: pr.template {setting.path} is not a file in {repo_root}")
    else:
        path = _discover_pr(repo_root)
    if path is None:
        return DEFAULT_PR

    parsed = parse(path.read_text(encoding="utf-8", errors="replace"), source=_relative(path, repo_root))
    return with_reference(parsed) if parsed is not None else DEFAULT_PR


def _discover_pr(repo_root: Path) -> Path | None:
    for directory in _PR_TEMPLATE_DIRS:
        found = _child(repo_root / directory, _PR_TEMPLATE_NAME, Path.is_file)
        if found is not None:
            return found

    subdir = _child(repo_root / ".github", _PR_TEMPLATE_SUBDIR, Path.is_dir)
    if subdir is None:
        return None
    candidates = [p for p in subdir.iterdir() if p.is_file() and p.suffix.casefold() == ".md"]
    return candidates[0] if len(candidates) == 1 else None


def _child(directory: Path, name: str, kind: Callable[[Path], bool]) -> Path | None:
    """`directory`'s entry called `name`, compared case-insensitively, that
    `kind` (`Path.is_file`, `Path.is_dir`) accepts."""
    if not directory.is_dir():
        return None
    for entry in sorted(directory.iterdir()):
        if entry.name.casefold() == name and kind(entry):
            return entry
    return None


def _relative(path: Path, repo_root: Path) -> str:
    return path.relative_to(repo_root).as_posix()


#: The words an issue template's name or labels carry for each kind of unit.
_BUG_WORDS = ("bug",)
_FEATURE_WORDS = ("feature", "enhancement")


def load_issue(repo_root: Path, unit_type: str) -> BodyTemplate:
    """The issue body skeleton for a unit of `unit_type`.

    Reads the Markdown templates (`*.md`) in `.github/ISSUE_TEMPLATE/`, in
    file-name order. A `fix` unit takes the first whose front matter `name`
    or `labels` mention "bug"; any other type the first mentioning "feature"
    or "enhancement"; failing that, the first template. The front matter
    itself is not body text, and its `labels` and `title` are not applied.
    Issue forms (`*.yml`/`*.yaml`) are not read. No Markdown template with a
    `## ` section: the default."""
    directory = _child(repo_root / ".github", _ISSUE_TEMPLATE_SUBDIR, Path.is_dir)
    if directory is None:
        return DEFAULT_ISSUE

    templates: list[tuple[str, BodyTemplate]] = []
    for path in sorted(directory.iterdir(), key=lambda p: p.name.casefold()):
        if not path.is_file() or path.suffix.casefold() != ".md":
            continue
        meta, body = _front_matter(path.read_text(encoding="utf-8", errors="replace"))
        parsed = parse(body, source=_relative(path, repo_root))
        if parsed is not None:
            templates.append((meta, parsed))
    if not templates:
        return DEFAULT_ISSUE

    words = _BUG_WORDS if unit_type == "fix" else _FEATURE_WORDS
    for meta, template in templates:
        if any(w in meta for w in words):
            return template
    return templates[0][1]


def _front_matter(text: str) -> tuple[str, str]:
    """The front matter's `name` and `labels`, folded into one lowercase
    string for word matching, and the text after it."""
    lines = text.replace("\r\n", "\n").split("\n")
    if not lines or lines[0].strip() != "---":
        return "", text
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        return "", text

    try:
        meta = yaml.safe_load("\n".join(lines[1:end]))
    except yaml.YAMLError:
        meta = None
    body = "\n".join(lines[end + 1:])
    if not isinstance(meta, dict):
        return "", body
    labels = meta.get("labels")
    labels = " ".join(map(str, labels)) if isinstance(labels, list) else str(labels or "")
    return f"{meta.get('name') or ''} {labels}".casefold(), body


def render(
    template: BodyTemplate, *, written: Mapping[str, str], fallback: Mapping[Fill, str], closes: int | None,
) -> str:
    """The body: each heading, then its text, then `Closes #<closes>` when
    given.

    A section's text is what the model wrote for it (`written`, by
    `Section.key`), else `fallback` for its fill; `(none)` written by the
    model counts as nothing written. The template's checklist follows that
    text. A section with neither says `(none)`. `REFERENCE` takes only its
    fallback: the identity line is never the model's to write."""
    parts: list[str] = []
    for section in template.sections:
        if section.fill is Fill.REFERENCE:
            content = fallback.get(Fill.REFERENCE, "").strip() or EMPTY_TEXT
        else:
            prose = written.get(section.key, "").strip()
            if prose == EMPTY_TEXT:
                prose = ""
            if not prose and section.fill is not Fill.TEMPLATE:
                prose = fallback.get(section.fill, "").strip()
            content = "\n\n".join(p for p in (prose, "\n".join(section.checklist)) if p) or EMPTY_TEXT
        parts += [f"## {section.heading}", content]
    if closes is not None:
        parts.append(f"Closes #{closes}")
    return "\n\n".join(parts)
