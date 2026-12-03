---
name: simulator-workflow
description: Check the running app in a simulator through one simulator-driver subagent while the main agent owns builds, files and the session.
---

# Simulator workflow

<!-- agent-kit:ui-workflow -->
<!-- agent-kit:ui-workflow -->

## Driver

`simulator-driver`, through the simulator's interaction tool. Setup: the setup guide.

## Launch and session

| Step | How |
|---|---|
| Launch | `./run app --screen <entry>`; prints the device ID |
| Start the session | the interaction tool's start call with the device ID and a session name |
| App identity | the device ID and the app's bundle ID |
| Relaunch after a fix | `./run app` again |
| End the session | the interaction tool's end call |

## Previews

The preview tool renders a preview to an image for a quick look; golden-file tests stay the
reference.

## Limits

- Stylus input is absent in the simulator; stylus behaviour is a device check for the user.
- Simulator performance says nothing about the target device.
