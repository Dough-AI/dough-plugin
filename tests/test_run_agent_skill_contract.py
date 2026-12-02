"""Drift check: the run-agent skill must keep the claims that were measured.

Nothing here calls Dough or Claude. These assertions exist because every failure
mode in this skill is silent — a session that quietly did not move, or a guard
that fires on the success path and trains everyone to ignore it.

Each assertion pins a claim TOGETHER WITH ITS REASON. A bare substring check for
"pwd" would pass just as happily on a skill that told you to run it.
"""

import re
from pathlib import Path

ROOT = Path(__file__).parent.parent
SKILL = ROOT / "skills" / "run-agent" / "SKILL.md"
README = ROOT / "README.md"


def flat(path):
    """Whole file as one line — the docs are hard-wrapped, so a phrase can span a
    newline and any match on raw text would be luck."""
    return re.sub(r"\s+", " ", path.read_text(encoding="utf-8"))


def near(text, anchor, *needles, window=400):
    """True when every needle appears within `window` chars after `anchor` — i.e.
    in the same explanation, not merely elsewhere in the file."""
    for match in re.finditer(re.escape(anchor), text):
        chunk = text[match.start() : match.start() + window]
        if all(n in chunk for n in needles):
            return True
    return False


def test_skill_exists_with_frontmatter():
    text = SKILL.read_text(encoding="utf-8")
    assert text.startswith("---\n"), "SKILL.md must open with YAML frontmatter"
    assert re.search(r"^name: run-agent$", text, re.M), "skill name must be run-agent"
    # The description is the only thing that decides whether this skill is ever
    # reached, so it must name the phrasings a user actually types.
    desc = re.search(r"^description: (.+)$", text, re.M)
    assert desc, "SKILL.md needs a description"
    for verb in ("run", "use", "start"):
        assert verb in desc.group(1).lower(), f"description should trigger on '{verb}'"


def test_states_why_being_in_the_directory_matters():
    # Measured: --add-dir registers a directory's skills but does NOT load its
    # CLAUDE.md. That asymmetry is the entire reason this skill moves the session
    # instead of just adding the directory, and it fails silently, so a reader
    # who does not know it will "simplify" the skill straight into the bug.
    body = flat(SKILL)
    assert near(body, "--add-dir", "registers the skills", "does not load"), (
        "the skill must say why adding a directory is not the same as being in it"
    )


def test_fetches_with_sync_not_install():
    # `install`/`upgrade` are being removed; sync overwrites unconditionally,
    # which is why the skill has no "is it already there" branch to get wrong.
    body = flat(SKILL)
    assert "dough agent sync" in body
    assert "dough agent install" not in body
    assert "dough agent upgrade" not in body


def test_does_not_refuse_agents_that_need_credentials():
    # The whole point of the PreToolUse delivery path: a secret-bearing agent can
    # now run in-session. An earlier design refused these outright.
    body = flat(SKILL)
    assert near(body, "requires credentials", "not a refusal", "Keep going"), (
        "the skill must say that requiring credentials is not a reason to stop"
    )


def test_two_turn_protocol_is_explained_not_just_stated():
    body = flat(SKILL)
    assert near(body, "End your turn", "next message"), (
        "step 4 must tell the user when the agent actually becomes available"
    )


def test_pwd_is_forbidden_with_the_turn_boundary_reason():
    body = flat(SKILL)
    assert near(body, "Do not run `pwd`", "does not take effect", "until this turn ends"), (
        "forbidding pwd without the turn-boundary reason reads as arbitrary, and "
        "the reason is the whole point: the check fails a CORRECT switch"
    )


def test_bash_cd_is_forbidden_with_its_reason():
    body = flat(SKILL)
    assert near(body, "Do not fall back to a Bash `cd`", "does not move the session"), (
        "cd is the tempting wrong move when the change-directory tool looks inert"
    )


def test_says_the_session_holds_no_credentials():
    # The single most important thing this skill can say. Anyone who checks the
    # session environment finds it empty, and without this they will report a
    # bug, "fix" it, or refuse to proceed. (The old `!`-bypass caveat was pinned
    # here and is now gone: it only mattered while a hook injected per command,
    # and nothing is injected any more.)
    body = flat(SKILL)
    assert near(body, "This session holds none of them", "not a fault"), (
        "the skill must state that an empty session is correct, not broken"
    )
    assert near(body, "env | grep", "empty", "working"), (
        "name the exact check someone will run and say what it correctly shows"
    )
    assert "do\nnot try to fix it" in SKILL.read_text(encoding="utf-8") or near(
        body, "Do not report that as a problem", "do not try to fix it"
    ), "an explanation without an instruction still leaves room to 'fix' it"


def test_points_writers_at_the_loader():
    # The failure mode this prevents: a model writing its own script, finding
    # nothing in os.environ, and inlining a value into a command instead.
    body = flat(SKILL)
    assert near(body, "Run the agent's scripts", "dough_secrets.load()", window=300), (
        "the normal path — run what ships — must come before the write-your-own case"
    )
    assert near(body, "write your own script", "call the same", "loader"), (
        "improvised code must be told where credentials come from"
    )
    assert near(body, "do not try to read one out of the environment",
                "never inline a value into a command"), (
        "both wrong moves must be named, not just the right one"
    )


def test_never_runs_dough_agent_run_itself():
    # It launches a NEW session and refuses from inside one. Every mention must
    # be advice directed at the user, never an action the model takes.
    body = flat(SKILL)
    for match in re.finditer(r"dough agent run", body):
        chunk = body[max(0, match.start() - 200) : match.start() + 200].lower()
        assert any(
            phrase in chunk for phrase in ("from a terminal", "tell the user", "never")
        ), f"unqualified `dough agent run` near: {chunk[:160]!r}"


def test_terminal_cli_has_no_directory_change_tool_and_that_is_expected():
    # Without this, a terminal-CLI user gets a fetched agent and a stop nobody
    # warned them about, and the model reads its own correct stop as a failure.
    body = flat(SKILL)
    assert near(body, "Moving the session needs a directory-change tool", "terminal CLI does not",
                "stops at step 2", "expected result, not a fault"), (
        "the skill must say the terminal CLI cannot move the session, why, and that stopping is correct"
    )
    desc = re.search(r"^description: (.+)$", SKILL.read_text(encoding="utf-8"), re.M)
    assert desc and "in the terminal cli, it fetches the agent" in desc.group(1).lower(), (
        "the description must set the terminal-CLI expectation before the skill runs"
    )
    assert near(body, "Always look for the tool", "rather than guessing"), (
        "the surface is a hint, not a test: the model must still search for the tool"
    )


def test_stop_names_a_separate_terminal_exit_and_the_command():
    # "Run it from a terminal" is ambiguous when the user is already in one: they
    # need a terminal that is NOT this session, either a new one or this one after
    # leaving Claude.
    body = flat(SKILL)
    assert near(body, "If there is no such tool, STOP.", "agent is fetched", "give its path"), (
        "the stop must tell the user the fetch worked and where the agent is"
    )
    assert near(body, "If there is no such tool, STOP.", "separate terminal", "`/exit`",
                "`dough agent run <name>` from a terminal"), (
        "the stop must name both ways out of this session and the command to run there"
    )


def test_bang_is_named_with_the_reason_it_is_refused():
    # `!` looks like "run it in a terminal" but runs inside this session, where
    # `dough agent run` refuses. This is about the refusal, not credentials.
    body = flat(SKILL)
    assert near(body, "not to type it with `!`", "runs inside this session", "refused",
                window=150), (
        "warning against `!` without saying why reads as arbitrary"
    )
    assert near(body, "never something you run yourself.", "user typing it with `!`",
                "also runs inside this session", window=150), (
        "the never-run section must cover the user's `!` as well as the model's call"
    )
    for match in re.finditer(re.escape("`!`"), body):
        chunk = body[max(0, match.start() - 150) : match.start() + 150].lower()
        assert "credential" not in chunk, (
            "the `!` warning is about the refusal; the old credentials caveat stays removed"
        )


def test_enter_worktree_is_ruled_out_with_its_reason():
    # It is the tool a terminal-CLI model finds when it searches for a directory
    # change, and it fails on an agent folder.
    body = flat(SKILL)
    assert near(body, "`EnterWorktree` does not count", "only enters git worktrees",
                "agent folder is not one", window=200), (
        "EnterWorktree must be ruled out together with why it cannot work here"
    )


def test_new_session_describes_the_agent_and_waits():
    # Same behaviour as `dough agent run`'s opener in Dough-Alpha. It must not
    # start: unlike a hosted run, nobody has fixed a period or inputs yet.
    body = flat(SKILL)
    assert near(body, "asks for specific work, do that", "under 150 words",
                "what you would need from them"), (
        "with no specific request, the agent must say what it does and what it needs"
    )
    assert near(body, "For that reply, read only `agent.yaml`, `README.md` and `contract.yaml`",
                "transcripts can be uploaded", "Use no other tools", "do not run or change anything",
                window=300), (
        "reads must be limited with the reason: a free read could upload a customer file"
    )
    assert near(body, "Do not start the work unprompted", "which period or which files", window=120), (
        "the description must not start the work, and must say why"
    )
    assert re.search(r"^7\. \*\*From then on, follow the agent's own", SKILL.read_text(encoding="utf-8"), re.M), (
        "the steps must stay in order: describe first, then follow the agent"
    )


def test_credential_values_are_never_printed():
    body = flat(SKILL)
    assert near(body, "Never print", "credential", window=200)
    assert near(body, "never read the file one", "just to display it"), (
        "reading the credential file to show it is the loophole in 'never print'"
    )


def test_vault_failures_are_relayed_not_investigated():
    # These messages are written for a person and name the fix. A model that
    # treats one as a symptom burns a turn diagnosing something already diagnosed.
    body = flat(SKILL)
    assert near(body, "Relay that message", "rather than investigating"), (
        "the skill must say a vault message is the answer, not a clue"
    )


def test_readme_lists_the_skill():
    # README enumerates the skills by hand; a new one that is not listed is
    # invisible to anyone deciding whether to install.
    assert "run-agent" in README.read_text(encoding="utf-8"), (
        "add run-agent to the README skills list"
    )


# --- Here or in Dough's cloud (Production agents, Dough-Alpha spec 2026-12-01) ---


def test_no_name_switches_to_search_and_never_guesses():
    # Measured baseline: with no name, a model invented its own list step and
    # offered archived agents. The skill must say where the list comes from,
    # that archived agents are left out, and that it never starts on a guess.
    body = flat(SKILL)
    assert "dough agent list --json" in body
    assert near(body, "Which agent do you want to run?", "name, part of one, or what it does")
    assert near(body, "Leave out", "archived agents", window=80)
    assert near(body, "None: say so", "Never guess and start", window=120)


def test_cloud_is_offered_only_for_a_production_version():
    # The server refuses a cloud run for an agent not in Production; offering
    # the choice anyway sends the person down a path that ends in a refusal.
    body = flat(SKILL)
    assert near(body, "`production` is a version", "here, or in Dough's cloud?")
    assert near(body, "`production` is null", "runs here only", "turns Production on")


def test_terminal_here_is_explained_before_the_choice():
    # In the terminal CLI "here" stops at fetching; saying so before they pick
    # keeps a person from choosing an option that ends in "go elsewhere".
    body = flat(SKILL)
    assert near(body, "In the terminal CLI, add that", "here", "from a terminal", window=200)


def test_cloud_path_does_not_move_the_session():
    # Measured baseline: a model moved the session into the agent folder before
    # a cloud run, spending a whole turn on something the cloud never uses.
    body = flat(SKILL)
    assert near(body, "This session stays where it is", "do not move the session")
    assert near(body, "fresh temporary folder", "--version <production>", window=200)


def test_cloud_inputs_follow_the_contract_kinds():
    # Measured baseline: the run-file format and which inputs to ask for were guessed.
    body = flat(SKILL)
    for needle in ("`sheet` or `prior`", "`file`: a Drive file link", "`lake`: never asked",
                   "with an `id:` in the contract is fixed", "this step is yours; the run won't wait for it"):
        assert needle in body, needle
    assert near(body, "the output folder", "scratch folder in your own My Drive", "not a shared drive")
    assert "drive_folder:" in body and "drive_file:" in body


def test_cloud_run_command_and_refusal_loop():
    body = flat(SKILL)
    assert "dough hosted run --production <name> --period <YYYY-MM> --run-file <path> --json" in body
    assert near(body, "Relay each line as written", "ask only for what it names", "run file is kept")


def test_cloud_run_is_not_polled_and_the_sheet_is_not_read():
    # The person reviews the Sheet (ruling 2026-10-28); polling spends the
    # person's session on a run that tells them itself when it's done.
    body = flat(SKILL)
    assert near(body, "Do not poll the run", "do not open or read the Sheet", "the person reviews it")


def test_production_version_is_named():
    # Production runs the newest Approved version, which may not be the latest
    # published one; a person who isn't told assumes the latest.
    body = flat(SKILL)
    assert near(body, "always uses the `production` version", "newest Approved", "not necessarily the latest")


def test_cloud_inputs_may_be_found_by_drive_search_but_the_person_picks():
    # Uday, 2026-12-02: searching Drive for an input is fine when the person has no
    # link. A search can match last month's copy or a UAT copy, so the person chooses.
    body = flat(SKILL)
    assert near(body, "No link to hand?", "search their Drive", "`where:` hint", window=500)
    assert near(body, "No link to hand?", "name, owner and last modified", "the person picks", window=700)
    assert near(body, "No link to hand?", "never pick one yourself", window=700)
