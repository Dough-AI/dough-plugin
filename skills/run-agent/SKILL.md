---
name: run-agent
description: Run a Dough agent, here in this session or in Dough's cloud. Use when asked to run, use, start, or switch to a Dough agent — by name ("run the campfire agent", "use rental-agent-demo"), by what it does ("run the AR roll-forward one"), or with no name at all. In the terminal CLI, it fetches the agent and tells the user how to open it there.
---

# Run a Dough agent, here or in Dough's cloud

A Dough agent is a directory: its instructions live in its own `CLAUDE.md` and
its skills in `.claude/skills/`. **Being in that directory is what loads both**,
and it is also what lets the agent's scripts find the credentials they need. Adding it to the
session with `--add-dir` registers the skills but does not load `CLAUDE.md`,
which is not the same thing and fails silently.

So this skill finds the agent, asks where to run it, and then does one of two things:
**here**, it fetches the agent and moves the session into it; **in Dough's cloud**, it
collects the month's inputs and starts a run on Dough's machines, leaving this session
where it is.

## First: which agent, and where

**A. Which agent.** Run `dough agent list --json`. It prints
`{"agents":[{name, description, latestVersion, archived, production}]}`. If it says
`list` does not take `--json`, the CLI is older than 0.3.26: tell the user to update it
with the command under "Updating the CLI" in `dough --help`, and stop.

- **No name given** (`/dough:run-agent` alone, or "run an agent"): ask "Which agent do
  you want to run?" They may answer with a name, part of one, or what it does.
- Match the name or answer against each agent's `name` and `description`. Leave out
  archived agents.
  - They typed an agent's exact name: go on, no confirming.
  - One clear match otherwise: confirm it in the same message as **B**'s question
    ("Run `ar-rollforward` here, or in Dough's cloud?"), or in one line when there is
    no choice to offer.
  - Several: show up to 5, each with its one-line description, and ask which.
  - None: say so, show the closest, and ask again. Never guess and start.

**B. Where.** The agent's `production` field decides:

- **`production` is a version:** ask "Run `<name>` here, or in Dough's cloud?" In the
  terminal CLI, add that "here" means leaving this session and running
  `dough agent run <name>` from a terminal, so they don't pick an option that stops.
- **`production` is null:** say in one line that `<name>` isn't in Production, so it
  runs here only (an org admin turns Production on from the agent's page), and go to
  **Here**.

Never ask for something the user already said: where ("in the cloud", "here"), the
agent, or the month ("September 2026" is `2026-09`).

A Production run always uses the `production` version: the newest Approved one, not
necessarily the latest published. Say which version when you start either kind of run.

## Here

### Where this works

Moving the session needs a directory-change tool. The Claude desktop app has one. The
terminal CLI does not, so there the skill fetches the agent and stops at step 2. That is
the expected result, not a fault. Always look for the tool rather than guessing from
the surface.

### Steps

1. **Fetch the agent.** Run `dough agent sync <name>`, adding `--version <production>`
   when the list gave a Production version. It prints the agent's
   version and its **absolute path**, and it overwrites the directory whether or
   not it already exists — so there is nothing to check first and no "already
   installed" state to reason about.

   If it reports that the agent requires credentials, that is information, not a
   refusal. Keep going: credentials are delivered to this session by the Dough
   hook once you are inside the directory.

2. **Find a directory-change tool.** You need one that changes the *session's*
   working directory. If your harness defers tools until they are searched for,
   **search for it and load it now** — you will not reach for a tool you cannot
   see.

   `EnterWorktree` does not count: it only enters git worktrees, and an agent folder is
   not one.

   **If there is no such tool, STOP.** Tell the user the agent is fetched and give its
   path. Tell them to open a separate terminal, or leave this session with `/exit`, and
   run `dough agent run <name>` from a terminal there. Tell them not to type it with `!`:
   that runs inside this session and is refused. Do not improvise a substitute; see step 4.

3. **Change the session directory** to the absolute path from step 1.

4. **Stop there. End your turn.** Tell the user the agent's instructions and
   skills take effect on their next message.

   Two things not to do, both of which look like diligence and are not:

   - **Do not run `pwd` to confirm the move.** The move does not take effect
     until this turn ends. `pwd` still reports the old directory, so checking now
     fails a switch that actually worked — and a check that fires on success is
     worse than no check, because it teaches everyone to ignore it. The same goes
     for reading `./CLAUDE.md` or any other relative path this turn.
   - **Do not fall back to a Bash `cd`.** It does not move the session, and every
     Bash call is a fresh shell, so it does not survive to the next command
     either. When the directory-change tool appears to do nothing, `cd` is
     exactly the wrong conclusion to draw.

5. **On your next turn, confirm the move landed.** Check your working directory
   and that the agent's `CLAUDE.md` is loaded. If either is missing, the move did
   not happen — tell the user to run `dough agent run <name>` from a terminal.

   Do not check for credentials as part of this. They are not in the session by
   design, so their absence tells you nothing about whether the move worked.

6. **If the user's next message asks for specific work, do that.** If it does not,
   say in under 150 words what the agent does and what you would need from them to
   run it. For that reply, read only `agent.yaml`, `README.md` and `contract.yaml`
   from its folder, if they exist, because session transcripts can be uploaded with
   what was read. Use no other tools, and do not run or change anything. Then wait
   for them to say what to do. Do not start the work unprompted: nobody has said
   which period or which files yet.

7. **From then on, follow the agent's own `CLAUDE.md`.** You are the agent now;
   this skill's job is finished.

## In Dough's cloud

The run happens on Dough's machines, as the person who starts it: their Google account
reads the inputs and writes the Sheet. This session stays where it is: do not fetch the
agent into a working folder and do not move the session.

1. **Read the contract.** Fetch the Production version into a fresh temporary folder:
   `DOUGH_AGENT_DIR="$(mktemp -d)" dough agent sync <name> --version <production>`
   (PowerShell: set `$env:DOUGH_AGENT_DIR` to a new folder under `$env:TEMP` first). Read
   `contract.yaml` from the folder it prints, and nothing else there; then remove that
   folder.
2. **Ask, one question at a time**, quoting each input's `where:` hint:
   1. the month, as `YYYY-MM`;
   2. each input by its `kind:`
      - `sheet` or `prior`: a Google Sheet link. A `sheet` input with an `id:` in the
        contract is fixed: don't ask for it.
      - `file`: a Drive file link.
      - `lake`: never asked; Dough reads it.
      - `manual`: not asked. List it before the run with "this step is yours; the run
        won't wait for it".

      No link to hand? With their yes, search their Drive for it, using the input's
      name and its `where:` hint (`gws drive files list` with a `name contains`
      query). Show each match with its name, owner and last modified date, and the
      person picks: a search can also find last month's copy or a test copy, so
      never pick one yourself.
   3. the output folder: "a scratch folder in your own My Drive (not a shared drive,
      and not the folder your inputs are in)". The run writes its Sheet there.
3. **Write the run file** to a temporary path (never the working folder or an agent
   folder). Links pasted from Drive are fine:

   ```yaml
   inputs:
     adjustments:   { sheet: https://docs.google.com/spreadsheets/d/<id>/edit }
     ledger_export: { drive_file: https://drive.google.com/file/d/<id>/view }
   output:
     drive_folder: https://drive.google.com/drive/folders/<id>
   ```

4. **Start the run:**
   `dough hosted run --production <name> --period <YYYY-MM> --run-file <path> --json`.
   It prints `{"run_id", "url"}`. Dough checks everything before a machine starts, and a
   refusal says what is wrong, one problem per line. Relay each line as written and ask
   only for what it names, change just that line of the run file, then run the same
   command again: the run file is kept, so nothing else is asked twice.
   - An input "can't open that file": the account it names is the Google account this
     run uses, usually the person's own. Say so, and ask them to open that file in Drive
     while signed in as that account, have its owner share it with that account, or
     paste another link.
   - Google or Claude not connected: give the `dough hosted connect google` or
     `dough hosted connect claude` command the message names; the person signs in in their
     browser.
   - "already has a run going (who, period)": tell them whose run it is and to wait for
     it to finish.
   - Not in Production, or no Approved version: say so; an org admin fixes it from the
     agent's page.
5. **Hand over the link.** Say which version is running, that it runs on its own, that
   the page shows when it's done, and that they can watch it and ask it questions on that
   page while it runs and for a while after it finishes.
6. **Stop.** Do not poll the run, and do not open or read the Sheet it makes: the person
   reviews it.

## Credentials

**This session holds none of them, and that is not a fault.** An agent's own
scripts fetch their credentials from the Dough vault when they run. Nothing is
placed in the session environment, so `env | grep TOKEN` comes back empty even
when everything is working perfectly. Do not report that as a problem, and do
not try to fix it.

What this means in practice:

- **Run the agent's scripts and let them do it.** A script calls
  `dough_secrets.load()` at startup and gets what it needs.
- **If you write your own script that needs a credential**, call the same
  loader — do not try to read one out of the environment, and never inline a
  value into a command. `load()`'s own docstring carries the few lines that put
  it on your import path.
- **Never print, echo, or copy a credential value**, and never read the file one
  lives in just to display it.

When a credential cannot be resolved, the script fails with a sentence written
for a person: not signed in, a provider an admin has not configured, or the
user's own connection to that provider having expired, with where to reconnect
it. Relay that message and act on it rather than investigating further — it is
the answer, not a symptom.

## Never call `dough agent run` from inside a session

That command launches a *new* Claude Code session, and it refuses to start when
it detects it is already running inside one. It is the terminal entry point, and
it is what you tell the user to run when this skill cannot finish — never
something you run yourself. The same goes for the user typing it with `!`, which
also runs inside this session.
