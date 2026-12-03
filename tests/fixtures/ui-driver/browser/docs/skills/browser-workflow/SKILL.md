---
name: browser-workflow
description: Run browser checks through browser-driver while the main agent owns temporary files.
---

# Browser workflow

<!-- agent-kit:ui-workflow -->
<!-- agent-kit:ui-workflow -->

## Driver

`browser-driver`, through the browser tools the setup guide installs.

## Launch and session

| Step | How |
|---|---|
| Launch | `pnpm dev`; the app serves on the dev URL |
| Start the session | select the dev page with the page-selection tool; the brief has the driver sign in through the dev sign-in page |
| Page identity | the page ID from the page-listing tool |
| Relaunch after a fix | the dev server reloads; the brief has the driver refresh the page |
| End the session | nothing to end; the dev page stays open |
| Main-agent tools | the page-listing and page-selection tools, alone |

## Limits

- Real third-party sign-in is a user check.
