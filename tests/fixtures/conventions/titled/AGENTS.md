# Project

## Workflow

- **Plan**: `plan/<nn>-<slug>.md`.
- **Gates**: `true` for every change.

<!-- agent-kit:subagents -->
<!-- agent-kit:subagents -->

<!-- agent-kit:prose -->
<!-- agent-kit:prose -->

<!-- agent-kit:comments -->
<!-- agent-kit:comments -->

<!-- agent-kit:reviews -->
<!-- agent-kit:reviews -->

## Design

Extract generic logic into reusable components; inline the rest.

## Tests

Test names are spec sentences: declarative present tense,
the package (or component) as subject.

## Git

Conventional commits: `type(scope): summary`.

## Telemetry

Log through the project's logger; program output goes to the console.

## l10n

Keys name usage, not text.

## Language

Use the workspace's package manager.

After any changes:

- `format`
- `lint`
- `check-types`
- `test`

Document interfaces/types/functions/constants.
