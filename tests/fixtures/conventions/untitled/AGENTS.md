## Workflow

- **Spec**: the rules doc and the app doc in `design/docs/`.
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

Test names are spec sentences: declarative present tense.

## Git

Conventional commits: `type(scope): summary`.

## Rules Doc

The rules doc records rules decisions.

## Language

Workspace in `code/`.

Document interfaces/types/functions/constants.

### Browser

Load the browser workflow skill.

#### Focus hierarchy

Region, grid, item. Enter goes deeper, Escape goes up.

#### Scene graph

Reload with an init script that installs a collector:

```js
window.collector = {
  observe(event) {
    (window.observed ||= []).push(event);
  },
};
```

## Dev Gotchas

- A drift between client and server: log both sides, diff, then remove the logs.

## Backend

Pre-authorized, no confirmation needed: restart dev servers.
