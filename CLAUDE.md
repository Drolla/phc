# Project Instructions

## Shared Conventions

See [.agentic_flowspace/README.md](.agentic_flowspace/README.md) for this
repo's shared conventions and how to use them. This is also the only home
for this repo's skills, agents, and prompts
([.agentic_flowspace/skills/](.agentic_flowspace/skills/),
[.agentic_flowspace/agents/](.agentic_flowspace/agents/)) — read and follow
them from there; do not add or duplicate one under `.claude/`.

## Releases

A release is made by pushing a tag `vX.Y.Z` on `main`; the
`.github/workflows/release.yml` workflow then runs the tests and publishes
the GitHub release. Pushing the tag publishes the release at once. Before
tagging:

- Set the version in both `pyproject.toml` and `phc/__init__.py`; the tag
  must match them.
- Date the `## [X.Y.Z]` section of `CHANGELOG.md`; its text is the release
  notes.
- Merge the release topic branch into `main` with `git merge --no-ff` and
  check the CI of the commit.
- Tag the merge commit with `git tag -a vX.Y.Z -m "PHC X.Y.Z"`.

# Model & Effort Guidance

Claude Code should choose model and effort level based on the type of task at hand, using the
rules below as a starting point. When unsure which category a task falls into, default to
Sonnet at high effort.

## Subagents

If this repo uses subagents for specific jobs (linting, test generation, doc updates, etc.),
pin their model/effort directly in the subagent's frontmatter rather than relying on this file,
e.g.:

```yaml
---
name: lint-fixer
model: haiku
effort: low
---
```

```yaml
---
name: root-cause-debugger
model: opus
effort: high
---
```

This guidance is a default, not a hard rule — feel free to override with `/model` or `/effort`
for any specific task.
