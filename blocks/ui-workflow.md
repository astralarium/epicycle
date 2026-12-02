
## Contract

The main agent builds or sets up and launches the app, owns files and the session, and
reports. One driver agent interacts with the running app and reports facts. Reuse that
driver for follow-ups.

1. Launch the app into a known state and start a session (Launch and session).
2. Brief the driver with:
   - the session, the device or page, and the app identity (Launch and session);
   - the screen or page, the goal and the actions it may take;
   - pass/fail rules and the facts to return;
   - an exact path for each file it writes, if any.
3. Judge the result. Fix code yourself or through an implementer, never through the driver.
   After a fix, relaunch and reuse the session.
4. End the session when the check is done.

The main agent calls only the driver's tools that Launch and session names; all other
interaction with the app goes through the driver.

### Files

Default to no files. The driver reads its tools' output inline, or from the files a tool
writes to its own temporary folder. Temporary output stays out of the repo.

When a file is needed, the main agent:

1. Makes a new temporary directory and keeps its exact path.
2. Gives the driver an exact path inside it.
3. Uses the file.
4. Deletes that exact directory, named literally: never through a glob or an unresolved
   variable.

Without temporary storage, stay inline. Lasting images belong in golden-file tests, never
added to the repo by hand; report the path of any other file kept.

The project part below provides, under these names:

- **Driver**: the driver agent, its tools and their setup;
- **Launch and session**: launch, session start and end, the device or page and the app identity, relaunch
  after a fix, and the driver's tools the main agent calls;
- **Limits**: what the driver cannot check; those checks go to the user (Workflow: User
  checks).
