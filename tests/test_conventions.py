"""The kit's conventions block installed into fixture consumers shaped like the projects taking it,
and epc doctor's demands on AGENTS.md and CLAUDE.md.

Each directory under tests/fixtures/conventions holds a consumer's Markdown files with an empty
conventions marker pair; each consumer is the primary checkout of a one-repo workspace. The kit is
the working tree's bin/, lib/, hooks/, blocks/, agents/ and skills/ committed to a throwaway
repository, tagged v0.1.0 and served by a local bare remote and file:// archives.
"""

import json
import os
import re
import sys
import shutil
import tempfile
import unittest
from pathlib import Path

from test_epicycle import EPC, FIXTURES, ROOT, block, commit, git, run, serve, served, without_blocks, workspace

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import hooks  # noqa: E402

PAIR = "<!-- epicycle:conventions -->\n<!-- epicycle:conventions -->\n"
SHAPES = FIXTURES / "conventions"
KIT_PATHS = ("bin", "lib", "hooks", "blocks", "agents", "skills")
CONVENTIONS = (ROOT / "blocks" / "conventions.md").read_text()
CONFIG = {"version": "", "commit": "", "check": "true"}


def setUpModule():
    global TMP, KIT, RELEASES
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-conventions."))
    KIT = TMP / "kit"
    run("git", "init", "-q", "-b", "main", KIT, cwd=TMP)
    for name in KIT_PATHS:
        if (ROOT / name).is_dir():
            shutil.copytree(ROOT / name, KIT / name, symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))
    git("add", "-A", cwd=KIT)
    git("commit", "-qm", "feat: kit", cwd=KIT)
    git("tag", "-a", "v0.1.0", "-m", "Release", cwd=KIT)
    RELEASES = served(*serve(KIT, TMP), TMP / "cache")


def tearDownModule():
    shutil.rmtree(TMP)


class ConventionBlocksTest(unittest.TestCase):
    def consumer(self, shape):
        """A committed consumer of the shape's Markdown files, an unpinned config and a verify skill
        with an empty verify block, in a workspace pinning the kit's release, its harness written."""
        path = workspace(Path(tempfile.mkdtemp(dir=TMP)) / "ws", shape.name)
        shutil.copytree(shape, path, dirs_exist_ok=True)
        verify = path / ".claude" / "skills" / "verify" / "SKILL.md"
        verify.parent.mkdir(parents=True)
        verify.write_text("# Verify\n\n<!-- epicycle:verify -->\n<!-- epicycle:verify -->\n")
        (path / "epicycle.json").write_text(json.dumps(CONFIG, indent=2) + "\n")
        commit(path, "chore: start")
        self.epc(path.parent.parent, "install")
        return path

    def epc(self, cwd, *args, ok=True, env=None):
        result = run(EPC, *args, cwd=cwd, env=env or RELEASES, check=False)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result

    def installed(self, shape="titled"):
        """A consumer of the shape with the kit installed."""
        path = self.consumer(SHAPES / shape)
        self.epc(path, "install", "v0.1.0")
        return path

    def test_each_consumer_shape_takes_the_conventions_block_once_in_agents_md_and_passes_doctor(self):
        shapes = sorted(p for p in SHAPES.iterdir() if p.is_dir())
        self.assertEqual(len(shapes), 5)
        for shape in shapes:
            with self.subTest(shape=shape.name):
                path = self.consumer(shape)
                names = sorted(p.name for p in shape.glob("*.md"))
                before = {name: (path / name).read_text() for name in names}

                self.epc(path, "install", "v0.1.0")
                self.epc(path, "doctor")

                after = {name: (path / name).read_text() for name in names}
                holders = [n for n, text in after.items() for _ in range(text.count("<!-- epicycle:conventions -->") // 2)]
                self.assertEqual(holders, ["AGENTS.md"])
                self.assertEqual(block(after["AGENTS.md"], "conventions"), CONVENTIONS)
                for name in names:
                    self.assertEqual(without_blocks(after[name]), before[name])

                self.epc(path, "install", "v0.1.0")
                self.assertEqual({name: (path / name).read_text() for name in names}, after)

    def test_epc_install_in_a_primary_checkout_rewrites_the_workspace_harness_and_leaves_doctor_passing(self):
        path = self.consumer(SHAPES / "titled")
        (path / "AGENTS.md").write_text((path / "AGENTS.md").read_text().replace(PAIR + "\n", ""))
        commit(path, "docs: drop the conventions markers")
        ws = path.parent.parent
        self.epc(ws, "install")
        self.assertIn("/blocks/conventions.md\n", (ws / "AGENTS.md").read_text())
        self.epc(path, "install", "v0.1.0")
        self.assertNotIn("conventions.md", (ws / "AGENTS.md").read_text())
        self.epc(path, "doctor")

    def test_epc_install_adds_the_conventions_block_to_an_agents_md_lacking_it_and_keeps_the_projects_text(self):
        for shape in sorted(p for p in SHAPES.iterdir() if p.is_dir()):
            with self.subTest(shape=shape.name):
                path = self.consumer(shape)
                before = (path / "AGENTS.md").read_text().replace(PAIR + "\n", "")
                (path / "AGENTS.md").write_text(before)
                commit(path, "docs: drop the conventions markers")

                result = self.epc(path, "install", "v0.1.0")
                self.assertIn("added the conventions block to AGENTS.md", result.stdout)
                after = (path / "AGENTS.md").read_text()
                self.assertEqual(block(after, "conventions"), CONVENTIONS)
                self.assertEqual(without_blocks(after).replace(PAIR + "\n", ""), before)
                self.assertNotRegex(without_blocks(after), r"\S\n" + re.escape(PAIR))
                self.epc(path, "doctor")
                self.epc(path, "install", "v0.1.0")
                self.assertEqual((path / "AGENTS.md").read_text(), after)

    def test_epc_install_creates_agents_md_holding_the_conventions_block_in_a_consumer_without_one(self):
        path = self.consumer(SHAPES / "titled")
        git("rm", "-q", "AGENTS.md", cwd=path)
        commit(path, "docs: drop AGENTS.md")
        result = self.epc(path, "install", "v0.1.0")
        self.assertIn("created AGENTS.md holding the conventions block", result.stdout)
        agents = (path / "AGENTS.md").read_text()
        self.assertEqual(without_blocks(agents), PAIR)
        self.assertEqual(block(agents, "conventions"), CONVENTIONS)

    def test_epc_doctor_fails_on_an_agents_md_without_the_conventions_block(self):
        path = self.installed()
        agents = (path / "AGENTS.md").read_text()
        (path / "AGENTS.md").write_text(without_blocks(agents).replace(PAIR, ""))
        result = self.epc(path, "doctor", ok=False)
        self.assertIn(f"epc doctor: main/{path.name}: AGENTS.md holds no conventions block; run `epc install`", result.stderr)
        self.assertIn("epc doctor: the harness's AGENTS.md differs from what the harness writes", result.stderr)
        self.assertIn("epc doctor: 2 failed", result.stderr)
        (path / "AGENTS.md").unlink()
        result = self.epc(path, "doctor", ok=False)
        self.assertIn("AGENTS.md is missing; run `epc install`", result.stderr)

    def test_epc_doctor_and_epc_install_name_a_marker_of_a_retired_block_as_any_block_the_kit_lacks(self):
        path = self.installed()
        agents = (path / "AGENTS.md").read_text()
        line = len(agents.splitlines()) + 2
        for name in ("prose", "unheard-of"):
            with self.subTest(block=name):
                (path / "AGENTS.md").write_text(f"{agents}\n<!-- epicycle:{name} -->\n<!-- epicycle:{name} -->\n")
                result = self.epc(path, "doctor", ok=False)
                self.assertIn(f"AGENTS.md:{line}: block {name} is not in ", result.stderr)
                self.assertNotIn("retired", result.stderr)
                result = self.epc(path, "install", "v0.1.0", ok=False)
                self.assertIn(f"epc install: AGENTS.md: kit v0.1.0 has no block {name}\n", result.stderr)

    def test_epc_doctor_fails_when_claude_md_exists_without_importing_agents_md(self):
        path = self.installed()
        for text, ok in (("## Models\n\nThe worker model for sweeps.\n", False),
                         ("Use `@AGENTS.md` in prose.\n\n```\n@AGENTS.md\n```\n", False),
                         ("## Models\n\nThe worker model for sweeps.\n\n@AGENTS.md\n", True),
                         ("Conventions: @./AGENTS.md\n", True)):
            with self.subTest(text=text):
                (path / "CLAUDE.md").write_text(text)
                result = self.epc(path, "doctor", ok=ok)
                if not ok:
                    self.assertIn(f"epc doctor: main/{path.name}: CLAUDE.md imports no AGENTS.md; add the line @AGENTS.md", result.stderr)
        (path / "CLAUDE.md").unlink()
        (path / "CLAUDE.md").symlink_to("AGENTS.md")
        self.epc(path, "doctor")

    def test_epc_install_puts_the_conventions_block_before_a_code_fence_left_open_to_the_end_of_agents_md(self):
        path = self.consumer(SHAPES / "titled")
        (path / "AGENTS.md").write_text("# Project\n\nIntro.\n\n```\ncode\n")
        commit(path, "docs: an open fence")
        self.epc(path, "install", "v0.1.0")
        agents = (path / "AGENTS.md").read_text()
        self.assertEqual(without_blocks(agents), "# Project\n\nIntro.\n\n" + PAIR + "\n```\ncode\n")
        self.assertEqual(block(agents, "conventions"), CONVENTIONS)
        self.epc(path, "doctor")
        self.epc(path, "install", "v0.1.0")
        self.assertEqual((path / "AGENTS.md").read_text(), agents)

    def test_epc_doctor_names_a_conventions_block_outside_agents_md(self):
        path = self.installed("models-in-claude-md")
        claude = (path / "CLAUDE.md").read_text()
        (path / "CLAUDE.md").write_text(f"{claude}\n<!-- epicycle:conventions -->\n{CONVENTIONS}<!-- epicycle:conventions -->\n")
        line = len(claude.splitlines()) + 2
        result = self.epc(path, "doctor", ok=False)
        self.assertIn(f"CLAUDE.md:{line}: block conventions belongs in AGENTS.md alone, which every agent loads",
                      result.stderr)
        self.assertIn("epc doctor: 1 failed", result.stderr)

        (path / "CLAUDE.md").write_text((path / "AGENTS.md").read_text())
        (path / "AGENTS.md").unlink()
        (path / "AGENTS.md").symlink_to("CLAUDE.md")
        self.epc(path, "install", "v0.1.0")
        self.assertEqual((path / "CLAUDE.md").read_text().count("<!-- epicycle:conventions -->"), 2)
        self.epc(path, "doctor")

    def test_epc_install_through_an_agents_md_linked_to_claude_md_fills_claude_mds_other_blocks_and_adds_the_conventions_block_in_one_run(self):
        path = self.consumer(SHAPES / "titled")
        claude = (path / "AGENTS.md").read_text().replace(PAIR + "\n", "")
        (path / "CLAUDE.md").write_text(f"{claude}\n<!-- epicycle:verify -->\nstale text\n<!-- epicycle:verify -->\n")
        (path / "AGENTS.md").unlink()
        (path / "AGENTS.md").symlink_to("CLAUDE.md")
        commit(path, "docs: link AGENTS.md to CLAUDE.md")

        result = self.epc(path, "install", "v0.1.0")
        self.assertIn("added the conventions block to AGENTS.md", result.stdout)
        self.assertTrue((path / "AGENTS.md").is_symlink())
        after = (path / "CLAUDE.md").read_text()
        self.assertEqual(block(after, "verify"), (ROOT / "blocks" / "verify.md").read_text())
        self.assertEqual(block(after, "conventions"), CONVENTIONS)
        self.epc(path, "doctor")

    def test_epc_update_refused_for_a_block_the_kit_lacks_prints_the_release_notes_since_the_pin(self):
        folder = Path(tempfile.mkdtemp(dir=TMP))
        kit = folder / "kit"
        run("git", "clone", "-q", KIT, kit, cwd=folder)
        git("commit", "-q", "--allow-empty", "-m", "feat(blocks)!: retire the prose block", cwd=kit)
        notes = "BREAKING CHANGE:\nreplace the prose block's markers with the conventions block's"
        git("tag", "-a", "v0.2.0", "-m", notes, cwd=kit)
        env = served(*serve(kit, folder), folder / "cache")
        path = self.consumer(SHAPES / "titled")
        self.epc(path, "install", "v0.1.0", env=env)
        with open(path / "AGENTS.md", "a") as f:
            f.write("\n<!-- epicycle:prose -->\n<!-- epicycle:prose -->\n")
        commit(path, "chore: take epicycle")

        result = self.epc(path, "update", ok=False, env=env)
        self.assertIn("AGENTS.md: kit v0.2.0 has no block prose\n", result.stderr)
        self.assertEqual(result.stdout, "epc: release notes since v0.1.0; make the edits they name:\nv0.2.0:\n"
                                        "  BREAKING CHANGE:\n  replace the prose block's markers with the conventions block's\n")
        self.assertEqual(json.loads((path / "epicycle.json").read_text())["version"], "v0.1.0")

    def test_epc_install_in_a_workspace_checkout_writes_the_pin_the_conventions_block_and_the_shims(self):
        path = self.consumer(SHAPES / "titled")
        result = self.epc(path, "install", "v0.1.0")
        self.assertIn("installed v0.1.0", result.stdout)
        config = json.loads((path / "epicycle.json").read_text())
        self.assertEqual((config["version"], config["commit"]), ("v0.1.0", git("rev-parse", "v0.1.0^{commit}", cwd=KIT)))
        self.assertEqual(block((path / "AGENTS.md").read_text(), "conventions"), CONVENTIONS)
        for name in hooks.NAMES:
            shim = path / ".git" / "hooks" / name
            self.assertEqual(shim.read_text(), hooks.shim(name))
            self.assertTrue(os.access(shim, os.X_OK))
        self.assertEqual(hooks.shim_problems(path), [])


class LocalNotesTest(unittest.TestCase):
    def setUp(self):
        self.block = " ".join(CONVENTIONS.split())

    def test_the_deliver_skill_and_the_conventions_block_point_private_notes_at_ws_notes(self):
        self.assertIn("local notes live in `<ws>/.notes/`, untracked.", self.block)
        deliver = " ".join((ROOT / "skills" / "deliver" / "SKILL.md").read_text(encoding="utf-8").split())
        self.assertIn("The standing note is `<ws>/.notes/<epic>.md`", deliver)

    def test_no_tracked_file_outside_tests_names_the_kits_plan_doc_the_plan_key_the_plan_flag_or_dot_plans(self):
        names = (b"plans/01-shared-kit.md", b"epicyclePlan", b"--plan <doc>", b"worktree add --plan", b".plans")
        tracked = git("ls-files", "-z", cwd=ROOT).split("\0")
        files = [rel for rel in tracked if rel and not rel.startswith("tests/") and (ROOT / rel).is_file()]
        found = [(rel, name.decode()) for rel in files for name in names if name in (ROOT / rel).read_bytes()]
        self.assertTrue(files)
        self.assertEqual(found, [])

    def test_the_conventions_block_keeps_a_workspaces_own_paths_out_of_committed_docs_issues_and_prs(self):
        self.assertIn("Committed docs, issues and PRs never name a workspace's own location, paths or notes; "
                      "the `<ws>/…` layout placeholders are fine.", self.block)


def kit_milestone_texts():
    """Each skill, agent, block and doc of the kit, its root Markdown files and bin/epc."""
    files = sorted(ROOT.glob("*.md")) + [ROOT / "bin" / "epc"]
    for folder in ("skills", "agents", "blocks", "docs"):
        files += sorted(p for p in (ROOT / folder).rglob("*") if p.is_file())
    return files


class DeliveryModelTest(unittest.TestCase):
    def setUp(self):
        self.block = " ".join(CONVENTIONS.split())

    def test_the_conventions_block_names_the_status_boards_states_a_ready_stacked_pr_merging_after_its_base_pr(self):
        self.assertIn("is ready to merge, after its base PR where its Needs attention names one; and an issue "
                      "assigned to the user holds an item due after the merge.", self.block)

    def test_the_conventions_blocks_board_gives_an_unassigned_draft_listing_the_items_agents_hold_each_worked_on_its_default_a_draft_assigned_to_the_user_holding_items_due_and_a_ready_pr_with_the_users_review_requested(
            self):
        self.assertIn("PRs are the status board: a draft assigned to no one has agents working, its Needs attention "
                      "listing the items agents hold, each worked on its default; a draft assigned to the user holds "
                      "items due; a ready PR, the user's review requested, is ready to merge,", self.block)

    def test_the_conventions_block_names_assign_handing_the_open_items_to_the_user(self):
        host = " ".join(section_text(CONVENTIONS, "### The host").split())
        self.assertIn("`--assign` hands the open items to the user", host)

    def test_the_conventions_block_names_a_task_by_its_repo_and_its_branch_and_trailer_by_that_id(self):
        self.assertIn("A task `<repo>#<n>.<k>`, task `<k>` of the repo's feature issue `<n>`, is a branch "
                      "`task/<feature branch>/<repo>-<n>.<k>`, landing on its feature as one squashed commit with a "
                      "`Task: <repo>#<n>.<k>` trailer", self.block)

    def test_the_conventions_block_names_a_feature_worktrees_and_a_peers_uncommitted_work_as_the_users(self):
        self.assertIn("Uncommitted work in a feature worktree or a peer is the user's.", self.block)
        self.assertIn("in a feature worktree or a peer the uncommitted work is the user's", self.block)

    def test_the_conventions_block_names_a_patch_a_branch_without_a_feature_issue_with_one_task_repo_0_1(self):
        self.assertIn("A patch, a branch without a feature issue, has one task, `<repo>#0.1`.", self.block)

    def test_no_file_of_bin_lib_skills_agents_or_blocks_names_a_changes_pr_task_or_brief_or_a_one_task_change(self):
        names = re.compile(r"\bchange's (?:PR|task|brief)\b|\bone-task change\b", re.IGNORECASE)
        files = [path for folder in ("bin", "lib", "skills", "agents", "blocks")
                 for path in sorted((ROOT / folder).rglob("*")) if path.is_file() and "__pycache__" not in path.parts]
        self.assertIn(ROOT / "lib" / "epicycle" / "tracking.py", files)
        found = [(path.relative_to(ROOT).as_posix(), match.group())
                 for path in files for match in names.finditer(" ".join(path.read_text(errors="replace").split()))]
        self.assertEqual(found, [])

    def test_the_conventions_block_lists_what_epc_does_for_agents_leaving_the_retarget_and_the_close_to_the_host(self):
        self.assertIn("`epc` keeps the bookkeeping; leave it to `epc`: the feature issue's task lines, the feature's "
                      "draft PR, the epic's lists, the issues' statuses, posting the feature issues (`epc plan add`).",
                      self.block)
        self.assertNotIn("retargeting", self.block)
        self.assertIn("the feature issue closes at the merge", self.block)

    def test_the_conventions_blocks_bookkeeping_names_the_issues_statuses_and_posting_the_feature_issues_with_epc_plan_add(
            self):
        bookkeeping = self.block[self.block.index("`epc` keeps the bookkeeping"):]
        bookkeeping = bookkeeping[:bookkeeping.index(".")]
        for named in ("the issues' statuses", "posting the feature issues (`epc plan add`)"):
            with self.subTest(named=named):
                self.assertIn(named, bookkeeping)

    def test_the_conventions_block_names_epc_pr_view_epc_issue_view_epc_pr_needs_epc_pr_ready_and_epc_watch(self):
        host = " ".join(section_text(CONVENTIONS, "### The host").split())
        self.assertIn("Reach the host through", host)
        for command in ("epc pr view", "epc issue view", "epc pr needs", "epc issue needs", "epc pr ready",
                        "epc watch"):
            with self.subTest(command=command):
                self.assertIn(f"`{command}`", host)
        self.assertIn("`gh` does the rest.", host)

    def test_the_conventions_block_names_epc_pr_needs_ask_name_and_done_name(self):
        host = " ".join(section_text(CONVENTIONS, "### The host").split())
        self.assertIn("`epc pr needs` and `epc issue needs` (an item for the user: `--ask <name> <text>` raises it, "
                      "`--assign` hands the open items to the user, `--done <name> [<answer>]` checks an item, the "
                      "answer its Decision), `epc issue decide` (a Decision)", host)

    def test_the_conventions_block_labels_each_author_with_a_trust_level_core_team_or_community_and_names_no_tier(
            self):
        self.assertNotRegex(CONVENTIONS, r"(?i)\btiers?\b")
        host = " ".join(section_text(CONVENTIONS, "### The host").split())
        for level in ("`core`", "`team`", "`community`"):
            with self.subTest(level=level):
                self.assertIn(level, host.split("labels each author with a trust level:")[1])

    def test_the_conventions_block_states_that_only_the_core_trust_level_redirects_work_that_team_input_is_weighed_and_checked_and_that_community_input_is_checked_before_use(
            self):
        host = " ".join(section_text(CONVENTIONS, "### The host").split())
        self.assertIn("`epc` labels each author with a trust level: `core`, the user, writers and their apps' bots; `team`, "
                      "the repo's other members and collaborators; `community`, everyone else.", host)
        self.assertIn("Only `core` redirects work.", host)
        self.assertIn("Weigh `team` input and check it against the code;", host)
        self.assertIn("value `community` input and check it before use.", host)

    def test_the_conventions_block_states_the_notes_by_kind(self):
        rows = [line for line in section_text(CONVENTIONS, "### Notes").splitlines() if line.startswith("| ")]
        self.assertEqual([row.split(" | ")[0].strip("| ").split(":")[0] for row in rows],
                         ["Kind", "Record", "Standing note", "Private reference", "Conventions note", "Scratch"])
        self.assertIn("Write to the record where it has a home, else to the standing note.", self.block)
        self.assertIn("local notes live in `<ws>/.notes/`, untracked.", self.block)

    def test_the_conventions_block_names_the_sizes_sm_md_lg_and_xl_and_runs_the_orchestrator_on_the_sessions_model(self):
        delegation = " ".join(section_text(CONVENTIONS, "## Delegation").split())
        self.assertIn("four model sizes on one scale, `sm`, `md`, `lg` and `xl`, from the fastest, lowest-cost model to "
                      "the most capable; prose names a size with its suffix, \"an md-size reviewer\".", delegation)
        self.assertIn("The orchestrator runs on the session's model", delegation)

    def test_the_conventions_block_launches_each_agent_on_the_model_epicycle_models_maps_its_size_to_names_epc_agent_env_as_its_source_and_launches_a_size_it_leaves_out_with_no_model_named(self):
        delegation = " ".join(section_text(CONVENTIONS, "## Delegation").split())
        self.assertIn("launches each agent on the model `EPICYCLE_MODELS` maps its size to, `epc agent env` printing "
                      "the map; a size the map leaves out launches with no model named.", delegation)

    def test_the_conventions_block_gives_each_round_a_fresh_agent_with_a_short_brief_and_resumes_only_an_agent_whose_context_is_small(self):
        delegation = " ".join(section_text(CONVENTIONS, "## Delegation").split())
        self.assertIn("takes a fresh agent with a short brief; resume an agent only where its context is small.",
                      delegation)

    def test_the_conventions_block_names_the_users_step_before_a_merge_approval_and_keeps_the_hosts_review_request(self):
        host = " ".join(section_text(CONVENTIONS, "### The host").split())
        self.assertIn("The user's step before a merge is approval; the host's own names stay, as its review request.",
                      host)

    def test_the_conventions_block_runs_check_commit_and_check_merge_alone_through_epc_check_every_other_suite_wide_run_through_epc_lock_and_a_scoped_run_direct(self):
        git_rules = " ".join(section_text(CONVENTIONS, "## Git").split())
        self.assertIn("Run `check.commit` or `check.merge` alone through `epc check` or `epc check --merge`. Run every "
                      "other suite-wide run through `epc lock -- <command>`, and a run scoped to the code a change "
                      "touches direct.", git_rules)

    def test_the_conventions_block_has_an_agent_wait_on_background_work_through_its_completion_notice(self):
        delegation = " ".join(section_text(CONVENTIONS, "## Delegation").split())
        self.assertIn("Wait on background work through its completion notice;", delegation)

    def test_the_conventions_block_makes_the_commit_the_check_where_pre_commit_runs_check_commit(self):
        git_rules = " ".join(section_text(CONVENTIONS, "## Git").split())
        self.assertIn("Commit each step whose check passes; where `pre-commit` runs `check.commit`, a commit runs the "
                      "check and a failing check refuses it; run the check alone only to diagnose a failure.", git_rules)

    def test_the_conventions_block_gives_a_polling_loop_a_timeout(self):
        delegation = " ".join(section_text(CONVENTIONS, "## Delegation").split())
        self.assertIn("a loop that must poll has a timeout.", delegation)

    def test_development_mds_releases_section_lists_the_waiting_rule_among_the_items_checked_before_each_release_with_the_condition_that_retires_it(self):
        text = (ROOT / "DEVELOPMENT.md").read_text(encoding="utf-8")
        releases = " ".join(text.split("\n## Releases\n", 1)[1].split("\n## ", 1)[0].split())
        before = releases.index("Before each release, check")
        rule = releases.index("- Waiting on background work, in Delegation: retires once the models the kit "
                              "supports wait on their completion notices unprompted.")
        self.assertLess(before, rule)
        self.assertLess(rule, releases.index("Run the `release` workflow"))
        self.assertIn("Check too the conventions block's rules working around a habit of current models: "
                      "- Waiting on background work", releases)

    def test_the_conventions_block_states_that_each_sentence_of_committed_prose_starts_a_line(self):
        self.assertIn("Write committed prose in semantic lines: each sentence starts a line.", self.block)

    def test_the_conventions_block_states_that_a_sentence_past_100_columns_breaks_after_a_clause(self):
        self.assertIn("A sentence past 100 columns, its indentation included, breaks after a clause.", self.block)

    def test_the_conventions_block_states_that_an_edit_rebreaks_its_own_sentence_alone(self):
        self.assertIn("An edit rebreaks its own sentence alone.", self.block)

    def test_the_conventions_block_states_that_front_matter_keeps_each_field_on_one_line(self):
        self.assertIn("Front matter, between its opening `---` lines, keeps each field on one line:", self.block)

    def test_the_conventions_block_places_how_a_mechanism_works_in_its_code_and_doc_comments(self):
        self.assertIn("how a mechanism works lives in its code and doc comments.", self.block)

    def test_the_kits_agents_md_states_that_each_import_statement_imports_one_name(self):
        agents = " ".join((ROOT / "AGENTS.md").read_text(encoding="utf-8").split())
        self.assertIn("Each import statement imports one name.", agents)

    def test_the_kits_agents_md_states_that_a_test_of_prose_pins_the_fewest_words_stating_its_fact(self):
        agents = " ".join((ROOT / "AGENTS.md").read_text(encoding="utf-8").split())
        self.assertIn("A test of prose pins the fewest words stating its fact, its whitespace normalised.", agents)

    def test_the_conventions_block_says_plain_gh_pr_view_and_gh_issue_view_print_every_authors_text_unlabelled(self):
        host = " ".join(section_text(CONVENTIONS, "### The host").split())
        self.assertIn("Plain `gh pr view` and `gh issue view` print every author's text unlabelled.", host)

    def test_the_kits_agents_md_counts_a_skills_or_agents_workflow_as_consumer_interface(self):
        agents = " ".join((ROOT / "AGENTS.md").read_text(encoding="utf-8").split())
        self.assertIn("`!` marks a change to the consumer interface: a config field, a block name, a hook's contract, "
                      "a skill's or agent's workflow.", agents)

    def test_no_skill_agent_block_doc_or_agents_md_of_the_kit_nor_bin_epc_names_a_milestone_review(self):
        names = re.compile(r"milestone review|milestone and final reviews?|at each milestone|milestone's diff",
                           re.IGNORECASE)
        files = kit_milestone_texts()
        self.assertIn(ROOT / "AGENTS.md", files)
        self.assertIn(ROOT / "agents" / "reviewer.md", files)
        self.assertIn(ROOT / "skills" / "deliver" / "SKILL.md", files)
        for path in files:
            with self.subTest(path=path.relative_to(ROOT).as_posix()):
                self.assertIsNone(names.search(" ".join(path.read_text(encoding="utf-8").split())))


def kit_review_texts():
    """Each file of the kit's skills, agents, blocks, bin and lib."""
    return [path for folder in ("skills", "agents", "blocks", "bin", "lib") for path in sorted((ROOT / folder).rglob("*"))
            if path.is_file() and "__pycache__" not in path.parts]


class ReviewNamesTest(unittest.TestCase):
    def test_no_file_of_skills_agents_blocks_bin_or_lib_names_a_final_review_a_milestone_review_or_an_iteration(self):
        names = re.compile(r"final[ -]reviews?|milestone reviews?|\biterations?\b", re.IGNORECASE)
        files = kit_review_texts()
        self.assertIn(ROOT / "bin" / "epc", files)
        self.assertIn(ROOT / "skills" / "deliver" / "templates" / "pr.md", files)
        for path in files:
            with self.subTest(path=path.relative_to(ROOT).as_posix()):
                self.assertIsNone(names.search(" ".join(path.read_text(encoding="utf-8", errors="replace").split())))

    def test_agents_md_holds_the_conventions_blocks_text(self):
        self.assertEqual(block((ROOT / "AGENTS.md").read_text(), "conventions"), CONVENTIONS)


class ApprovalTest(unittest.TestCase):
    def setUp(self):
        self.guard, = [item for item in " ".join(section_text(CONVENTIONS, "## Git").split()).split(" - ")
                       if item.startswith("The agent guard blocks, in every checkout:")]

    def test_the_conventions_block_names_gh_pr_review_approve_and_a_gh_api_approval_or_merge_among_the_guards_blocks_the_approval_the_users(
            self):
        self.assertIn("`gh pr merge`, `gh pr ready`, `gh pr review --approve` and a `gh api` approval or merge of a "
                      "pull request (the merge and its approval are the user's: `epc pr ready <n>`);", self.guard)

    def test_the_conventions_blocks_line_opening_gh_pr_view_comments_and_its_other_sentences_stay_as_they_are_and_its_copy_in_agents_md_matches_it(
            self):
        self.assertIn("`gh pr view --comments`, `gh issue view --comments` and a `--json` naming `comments`,",
                      " ".join(CONVENTIONS.split()))
        self.assertTrue(self.guard.startswith(
            "The agent guard blocks, in every checkout: skipping the hooks (`commit -n`, `commit --no-verify`, "
            "`push --no-verify`); every `git stash` except `list` and `show` (every worktree shares the stash; in a "
            "task worktree commit work in progress on its branch, in a feature worktree or a peer the uncommitted "
            "work is the user's, elsewhere `epc task start <task>`); `gh pr merge`, `gh pr ready`, "
            "`gh pr review --approve` and a `gh api` approval or merge of a pull request (the merge and its approval "
            "are the user's: `epc pr ready <n>`); "
            "`epc doctor --fix` (the repository settings are the user's: ask the user to run it in a terminal outside "
            "the agent session); `gh pr create` without `--draft`; the host reads `epc` serves: "
            "`gh pr view --comments`, `gh issue view --comments` and "
            "a `--json` naming `comments`, `reviews` or `latestReviews` (`epc pr view`, `epc issue view`); "
            "`gh pr checkout`"), self.guard)
        self.assertTrue(self.guard.endswith("Each block names its fix."), self.guard)
        self.assertEqual(block((ROOT / "AGENTS.md").read_text(), "conventions"), CONVENTIONS)


class AgentIdentityTest(unittest.TestCase):
    def setUp(self):
        self.host = " ".join(section_text(CONVENTIONS, "### The host").split())

    def test_the_conventions_block_states_that_agents_act_on_the_host_as_the_users_app_its_bot_the_author_of_their_writes_and_commits(self):
        self.assertIn("Agents act on the host as the user's app: its bot authors their host writes and commits, the "
                      "user the committer.", self.host)

    def test_the_conventions_block_has_an_agent_without_the_app_stop_at_its_first_host_write_and_ask_the_user_to_run_epc_agent_setup(self):
        self.assertIn("An agent without the app stops at its first host write and asks the user to run "
                      "`epc agent setup`.", self.host)

    def test_the_conventions_block_gives_the_users_commands_the_users_token(self):
        self.assertIn("The user's own commands, `epc agent setup`, `epc doctor --fix`, `epc repo add --fork` and "
                      "`epc clone --fork`, take the user's token.", self.host)

    def test_the_conventions_block_names_no_epc_host_setup(self):
        self.assertNotIn("host setup", CONVENTIONS)

    def test_the_conventions_blocks_guard_bullet_names_epc_agent_setup_and_a_gh_write_without_an_app(self):
        guard, = [item for item in " ".join(section_text(CONVENTIONS, "## Git").split()).split(" - ")
                  if item.startswith("The agent guard blocks, in every checkout:")]
        self.assertIn("`epc agent setup` and, in a workspace without the agents' app, a `gh` write (ask the user to "
                      "run `epc agent setup`).", guard)

    def test_the_conventions_blocks_guard_bullet_names_epc_repo_add_fork_and_epc_clone_fork_as_the_users(self):
        guard, = [item for item in " ".join(section_text(CONVENTIONS, "## Git").split()).split(" - ")
                  if item.startswith("The agent guard blocks, in every checkout:")]
        self.assertIn("`epc repo add --fork` and `epc clone --fork`, the user's (ask the user to run it);", guard)


class OwnershipTest(unittest.TestCase):
    def test_the_conventions_block_states_the_features_one_owner_named_by_its_owner_line_the_epics_lead_and_take(self):
        delegation = " ".join(section_text(CONVENTIONS, "## Delegation").split())
        self.assertIn("One orchestrator owns a feature; the feature issue's Owner line names the owner's bot.",
                      delegation)
        self.assertIn("The user picks each epic's lead, which plans the epic and keeps its text and standing note, as "
                      "the deliver skill's Ownership sets out.", delegation)
        self.assertIn("`epc worktree add <branch> --take`", delegation)

    def test_the_conventions_block_takes_a_feature_over_only_when_the_user_asks_and_leaves_another_bots_feature(self):
        delegation = " ".join(section_text(CONVENTIONS, "## Delegation").split())
        self.assertIn("Leave a feature whose Owner line names another bot, and stop work on yours once its line does. "
                      "Take a feature over, through `epc worktree add <branch> --take`, only when the user asks.",
                      delegation)

    def test_the_conventions_block_gives_the_standing_note_to_the_epics_lead(self):
        row, = [line for line in section_text(CONVENTIONS, "### Notes").splitlines()
                if line.startswith("| Standing note")]
        self.assertIn("| one local file per epic, kept by the epic's lead, rewritten in place |", row)

    def test_the_conventions_block_names_epc_worktree_add_branch_take_for_gh_pr_checkout_and_gh_co(self):
        guard, = [item for item in " ".join(section_text(CONVENTIONS, "## Git").split()).split(" - ")
                  if item.startswith("The agent guard blocks, in every checkout:")]
        self.assertIn("`gh pr checkout` and `gh co` (`epc worktree add <branch> --take`, at the user's word);", guard)


class UnmanagedRepoTest(unittest.TestCase):
    def setUp(self):
        self.git_rules = " ".join(section_text(CONVENTIONS, "## Git").split())

    def test_the_conventions_block_scopes_the_commit_format_and_the_hooks_to_repos_holding_epicycle_json(self):
        scope = "A repo holding `epicycle.json` follows the commit format, hooks and repository settings below."
        self.assertTrue(self.git_rules.startswith(scope), self.git_rules[:200])
        self.assertLess(self.git_rules.index(scope), self.git_rules.index("Conventional commits:"))

    def test_the_conventions_block_has_an_unmanaged_repo_keep_its_own_commit_and_pr_conventions_and_hooks(self):
        self.assertIn("An unmanaged repo, its default branch holding no `epicycle.json`, keeps its own commit and PR "
                      "conventions (its contributing guide, PR template and history) and its own hooks.",
                      self.git_rules)

    def test_the_conventions_block_holds_the_guard_in_every_checkout(self):
        self.assertIn("The agent guard holds in every checkout.", self.git_rules)
        self.assertIn("The agent guard blocks, in every checkout:", self.git_rules)

    def test_the_conventions_blocks_notes_table_holds_the_unmanaged_repos_conventions_note(self):
        rows = [line for line in section_text(CONVENTIONS, "### Notes").splitlines()
                if line.startswith("| Conventions note:")]
        self.assertEqual(rows, ["| Conventions note: an unmanaged repo's commit, PR and merge rules, each with its source | "
                                "`<ws>/.notes/unmanaged/<repo>.md`, written by the deliver skill | "
                                "the repo adopts the kit or leaves the workspace |"])

    def test_development_md_states_an_unmanaged_repo_holds_nothing_for_the_kit_and_names_the_workspaces_entry_as_its_source_of_check_and_checkout(self):
        text = (ROOT / "DEVELOPMENT.md").read_text(encoding="utf-8")
        interface = " ".join(section_text(text, "## The consumer interface").split())
        self.assertIn("A repo whose default branch holds no `epicycle.json` is unmanaged: it holds nothing for the "
                      "kit, and the workspace's entry for it holds its check and checkout commands.", interface)


def section_text(text, heading):
    """The text from the heading to the next heading of its level or higher."""
    rest = text[text.index(heading + "\n") + len(heading) + 1:]
    end = re.search(r"(?m)^#{1,%d} " % heading.index(" "), rest)
    return rest[:end.start()] if end else rest


if __name__ == "__main__":
    unittest.main()
