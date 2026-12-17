"""The code host, reached through its REST API and its CLI.

The seam rests on what GitHub, GitLab and Codeberg/Forgejo share: a PR or MR, its draft state,
assignees, issues, comments, reviews, an author's permission and a CLI. GitHub is the one provider.

Environment: EPICYCLE_GITHUB_API (the GitHub API's base URL; default https://api.github.com),
EPICYCLE_GITHUB_GIT (the base URL epc pushes GitHub repos to; default https://github.com), GH_TOKEN
(the user's GitHub token outside an agent session; default: `gh auth token`), EPICYCLE_USER (the
user's login; default: the agents' app's owner, else the token's), EPICYCLE_AGENT (set in an agent
session); those of epicycle.agent.
"""

import datetime
import functools
import json
import os
import re
import subprocess
import urllib.parse
from dataclasses import dataclass, replace

from epicycle.body import normalised

# Writes a body edit makes at most, its repairs of a peer's write included.
WRITES = 3
# Seconds each call of the provider's CLI, and each API request, gets.
TIMEOUT = 30
# Concurrent requests of open_pulls.
LOOKUPS = 8
# The title prefix of a PR epc reads as a draft: a ready PR on a host refusing drafts.
DRAFT_PREFIX = "Draft: "
# Seconds a head with no checks and a workflow file stays pending, from the later of its commit
# and the PR's creation or last reopening.
QUIET = 600
# Check results: pending while one runs; failed where one ends so.
PENDING = ("queued", "in_progress", "waiting", "requested", "pending")
FAILED = ("failure", "cancelled", "timed_out", "startup_failure", "action_required", "error")
# The host's time format.
STAMP = "%Y-%m-%dT%H:%M:%SZ"
# An issue's statuses, in the order its work moves through them.
STATUSES = ("Backlog", "Todo", "In progress", "In review", "Done")
# An author's trust level: core directs work, team informs it, community offers input.
CORE, TEAM, COMMUNITY = "core", "team", "community"


@dataclass(frozen=True)
class Details:
    """A PR or issue as epc pr view and epc issue view print it."""

    repo: str  # owner/repo
    number: int
    kind: str  # pr or issue
    state: str  # open, draft, closed or merged
    author: str
    title: str
    body: str
    assignees: tuple
    milestone: str  # empty without one
    base: str  # a PR's base branch; empty for an issue
    head: str  # a PR's head branch; empty for an issue
    fork: bool  # a PR whose head lives in another repo
    sha: str = ""  # a PR's head commit; empty for an issue, or a PR read from the issues list
    merge_commit_sha: str = ""  # a merged PR's merge or squash commit; else empty
    created: str = ""  # ISO 8601 UTC
    id: int = 0  # an issue's id on the host, which its sub-issue calls take; 0 for a PR read from its pulls entry
    status: str = ""  # an issue's status, of STATUSES or past them; empty where the host gives none
    node: str = ""  # a PR's GraphQL node id; empty for an issue, or a PR read from the issues list
    association: str = ""  # the author's relation to the repo, the host's author_association: OWNER, NONE, …

    @property
    def reference(self):
        return f"{self.repo}#{self.number}"

    @property
    def key(self):
        return self.repo.lower(), self.number


@dataclass(frozen=True)
class Milestone:
    number: int
    title: str
    description: str


@dataclass(frozen=True)
class Part:
    """A comment, review or inline review comment of an item."""

    kind: str  # comment, review or review comment
    author: str
    time: str  # ISO 8601 UTC
    body: str
    note: str  # a review's verdict, a review comment's file and line; else empty
    association: str = ""  # the author's relation to the repo, as Details.association


@dataclass(frozen=True)
class Event:
    """A state, assignee or title change of an item."""

    kind: str  # the host's event name: closed, reopened, merged, assigned, renamed, …
    time: str  # ISO 8601 UTC
    rename: tuple = ()  # a renamed event's (old title, new title)
    # The login that made it, an assignment's assigner; a bot's ending in [bot]; ghost for a deleted account.
    actor: str = ""


@dataclass(frozen=True)
class Edit:
    """An edit of an item's body: the body it left."""

    time: str  # ISO 8601 UTC
    editor: str  # the editor's login, a bot's ending in [bot]; ghost for a deleted account
    body: str


@dataclass(frozen=True)
class Check:
    """A check run or commit status of a head."""

    name: str
    result: str  # one of PENDING while it runs, then its conclusion
    time: str  # when it finished; empty while pending


@dataclass(frozen=True)
class Checks:
    """A PR head's checks as the Checks rule reads them."""

    head: str
    runs: tuple  # Check
    verdict: str  # pending, failed or passed
    workflows: tuple  # the workflow files of a head with no checks
    finished: str  # when the last check finished, or a head with none passed; else empty

    def described(self, shown=True):
        """The checks as words: each job and its result, else the wait on the workflow files,
        named where shown."""
        if self.runs:
            return listed(self.runs)
        if not self.workflows:
            return "none; the head holds no workflow file"
        files = f"; workflows {', '.join(self.workflows)}" if shown else ""
        return ("none yet" if self.verdict == "pending" else f"none in {QUIET // 60} minutes") + files


@dataclass(frozen=True)
class Settings:
    """A repo's settings on the host against the kit's."""

    differs: tuple  # each setting that differs, as its line with its fix
    unread: tuple  # (name, why) of each setting the token cannot read
    changes: tuple = ()  # each Change bringing a differing setting to the kit's


@dataclass(frozen=True)
class Change:
    """A change of a repo's settings toward the kit's: repo fields, a ruleset or the Actions workflow
    permissions."""

    line: str  # the change as epc doctor --fix prints it
    fields: dict  # the repo fields it sets by a PATCH of the repo; empty for the others
    ruleset: dict  # the ruleset it creates, or merges into the existing one; empty for the others
    existing: int = None  # the id of the repo's ruleset of the kit's name, which it updates
    workflow: dict = None  # the Actions workflow permissions it PUTs; None for the others


@dataclass(frozen=True)
class Unread:
    """A read of a setting that failed: why."""

    reason: str


def listed(runs):
    """Each of runs, a Check, as its name and result."""
    return ", ".join(f"{run.name} {run.result}" for run in runs)


class HostError(Exception):
    """A request the host failed or refused; status is the HTTP status, None without one; detail
    the answer's body; headers the answer's headers."""

    def __init__(self, message, status=None, detail="", headers=None):
        super().__init__(message)
        self.status, self.detail, self.headers = status, detail, headers or {}


class GitHub:
    name = "GitHub"
    # An origin URL on github.com, https, ssh or scp-like, any user; the group is owner/repo.
    URL = re.compile(r"^(?:https://|ssh://)?(?:[^/@]+@)?github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$")
    # API statuses meaning the token or the repo is wrong; a rate-limited 403 is none of them.
    FATAL = (401, 403, 404, 410, 422)

    # A PR's or issue's page: its repo and number.
    ITEM_URL = re.compile(r"^https://github\.com/([^/]+/[^/]+)/(?:pull|issues)/([0-9]+)(?:[/?#].*)?$")
    # Permissions granting write access: role names, then the legacy permission field.
    WRITE_ROLES = ("admin", "maintain", "write")
    # The author associations of the team trust level: a relation to the repo, collaborators at any level.
    TEAM = ("OWNER", "MEMBER", "COLLABORATOR")
    # A review's state -> its verdict.
    VERDICTS = {"APPROVED": "approved", "CHANGES_REQUESTED": "changes requested", "COMMENTED": "comment",
                "DISMISSED": "dismissed"}

    def repo(self, url):
        """The owner/repo of a GitHub origin URL, or None."""
        match = self.URL.match(url)
        return match.group(1) if match else None

    def item_page(self, url):
        """(owner/repo, number) of a PR's or issue's URL, or None."""
        match = self.ITEM_URL.match(url)
        return (match.group(1), int(match.group(2))) if match else None

    def ready_mutation(self, node, ready):
        """(the GraphQL URL, the mutation marking the PR of node ready where ready, else returning it to
        draft)."""
        name = "markPullRequestReadyForReview" if ready else "convertPullRequestToDraft"
        return f"{self.base()}/graphql", {
            "query": f"mutation($id: ID!) {{ {name}(input: {{pullRequestId: $id}}) {{ pullRequest {{ isDraft }} }} }}",
            "variables": {"id": node}}

    # The owner of the host's own apps, whose bots no trust reaches.
    HOST_APPS = "github"

    def app_url(self, slug):
        """The app of slug, its owner included."""
        return f"{self.base()}/apps/{urllib.parse.quote(slug)}"

    def request_repo(self, url):
        """The owner/repo of a request's URL under /repos/; None for another."""
        match = re.match(re.escape(self.base()) + r"/repos/([^/?#]+/[^/?#]+)", url)
        return match.group(1) if match else None

    def request_writes(self, url, method, data):
        """Whether a request writes: a GraphQL mutation, any other method than GET elsewhere."""
        if url.partition("?")[0] == f"{self.base()}/graphql":
            return str((data or {}).get("query", "")).lstrip().startswith("mutation")
        return method != "GET"

    def issues_url(self, repo, since):
        """The repo's PRs and issues updated at or after since (ISO 8601 UTC), oldest first."""
        return f"{self.api(repo)}/issues?state=all&sort=updated&direction=asc&per_page=100&since={since}"

    def item_url(self, repo, number):
        """The PR or issue number, in the shape of an entry of the issues list."""
        return f"{self.api(repo)}/issues/{number}"

    def assignees_url(self, repo, number):
        return f"{self.api(repo)}/issues/{number}/assignees"

    def new_issue_url(self, repo):
        return f"{self.api(repo)}/issues"

    def issue_types_url(self, repo):
        """The issue types repo offers; 404 for none."""
        return f"{self.api(repo)}/issue-types"

    def issue_data(self, title, body, kind, milestone=None):
        """The answer creating an issue of title and body, of the issue type kind and in the milestone
        number milestone where given."""
        return {"title": title, "body": body, **({"type": kind} if kind else {}),
                **({"milestone": milestone} if milestone is not None else {})}

    def type_names(self, data):
        """The names of the enabled types of an issue types answer."""
        return [entry.get("name") for entry in data
                if isinstance(entry, dict) and entry.get("name") and entry.get("is_enabled") is True]

    def user_url(self):
        """The token's user."""
        return os.environ.get("EPICYCLE_GITHUB_API", "https://api.github.com").rstrip("/") + "/user"

    def pull_url(self, repo, number):
        return f"{self.api(repo)}/pulls/{number}"

    def pulls_url(self, repo):
        return f"{self.api(repo)}/pulls"

    def reviewers_url(self, repo, number):
        """The PR's pending review requests."""
        return f"{self.api(repo)}/pulls/{number}/requested_reviewers"

    def reviewer_logins(self, data):
        """The logins of a pending review requests answer."""
        return [login(entry) for entry in (data.get("users") or []) if isinstance(entry, dict)] \
            if isinstance(data, dict) else []

    def events_url(self, repo, number):
        return f"{self.api(repo)}/issues/{number}/events?per_page=100"

    def check_runs_url(self, repo, sha):
        return f"{self.api(repo)}/commits/{sha}/check-runs?per_page=100"

    def statuses_url(self, repo, sha):
        """The commit's latest status of each context."""
        return f"{self.api(repo)}/commits/{sha}/status?per_page=100"

    def commit_url(self, repo, sha):
        return f"{self.api(repo)}/commits/{sha}"

    def workflows_url(self, repo, sha):
        return f"{self.api(repo)}/contents/.github/workflows?ref={sha}"

    def rules_url(self, repo, branch):
        """The rules of the repo's rulesets in force on branch."""
        return f"{self.api(repo)}/rules/branches/{urllib.parse.quote(branch, safe='')}?per_page=100"

    def branch_url(self, repo, branch):
        """The branch with its classic branch protection."""
        return f"{self.api(repo)}/branches/{urllib.parse.quote(branch, safe='')}"

    def protection_url(self, repo, branch):
        """The branch's classic branch protection; admin access reads it."""
        return f"{self.api(repo)}/branches/{urllib.parse.quote(branch, safe='')}/protection"

    # Where the settings live in the host's web UI.
    PULL_REQUESTS = "Settings > General > Pull Requests"
    RULESETS = "Settings > Rules > Rulesets"
    # A fork's one setting, in REPO_SETTINGS' shape: its default branch mirrors upstream's.
    FORK_SETTINGS = (
        ("has_issues", True, "issues", "is a fork with issues off; turn on Issues in Settings > General > Features"),
    )
    # The kit's settings in the repo answer: (field, value, name, the line where it differs).
    REPO_SETTINGS = (
        ("allow_merge_commit", True, "merge commits", f"refuses merge commits; allow them in {PULL_REQUESTS}"),
        ("allow_squash_merge", False, "squash merging", f"allows squash merging; turn it off in {PULL_REQUESTS}"),
        ("allow_rebase_merge", False, "rebase merging", f"allows rebase merging; turn it off in {PULL_REQUESTS}"),
        ("allow_auto_merge", False, "auto-merge", f"allows auto-merge; turn it off in {PULL_REQUESTS}"),
        ("delete_branch_on_merge", True, "head branch deletion",
         f"keeps head branches after a merge; turn on Automatically delete head branches in {PULL_REQUESTS}"),
    )
    # The kit's rules of the default branch: (ruleset rule type, the protection field and its
    # enabled value, name, the line where it differs).
    BRANCH_RULES = (
        ("pull_request", "required_pull_request_reviews", None, "pull request required",
         f"takes changes without a pull request; require one in {RULESETS}"),
        ("non_fast_forward", "allow_force_pushes", False, "force pushes blocked",
         f"allows force pushes; block them in {RULESETS}"),
        ("deletion", "allow_deletions", False, "deletion restricted",
         f"allows its deletion; restrict deletions in {RULESETS}"),
    )
    # Admins meet each BRANCH_RULES rule: a ruleset with an empty bypass list gives it, or the
    # protection gives it with enforce_admins on.
    ADMINS = "admins included"
    PROTECTION_BYPASS = ("lets admins bypass its protection; turn on Do not allow bypassing the above settings "
                         "in Settings > Branches, or give the rules by a ruleset")
    RULESET_BYPASS = f"lets its ruleset's bypass list skip the rules; empty the bypass list in {RULESETS}"
    # Why a setting the token cannot read is unread.
    ADMIN_READ = "a token with admin access reads these settings"
    # Why a setting is unread where the host answers 403 "Upgrade to ..." for an API the repo's plan lacks.
    PLAN_LACKS = "the repository's plan lacks the API; upgrade the plan or make the repository public"
    @staticmethod
    def plan_lacks(error):
        """Whether a HostError is the host's 403 for an API the repo's plan lacks."""
        return error.status == 403 and "upgrade to" in error.detail.lower()

    # The parameters of the ruleset rule pull_request the kit creates: a PR, no review required.
    PULL_REQUEST = {"required_approving_review_count": 0, "dismiss_stale_reviews_on_push": False,
                    "require_code_owner_review": False, "require_last_push_approval": False,
                    "required_review_thread_resolution": False,
                    "require_extra_approval_for_unattributed_changes": False}
    # The pull_request parameters of the approval rule: one approval, of the last push too, dismissed
    # by a new push; no extra approval, whatever the host attributes.
    APPROVAL = {"required_approving_review_count": 1, "require_last_push_approval": True,
                "dismiss_stale_reviews_on_push": True, "require_extra_approval_for_unattributed_changes": False}

    def rulesets_url(self, repo):
        return f"{self.api(repo)}/rulesets"

    # The names of the rulesets epc doctor --fix creates.
    BRANCH_RULESET = "default branch rules"
    CHECKS_RULESET = "required checks"
    AGENT_RULESET = "agent limits"
    # The agent limits ruleset's one bypass actor: the repository admin role, id 5 on GitHub.
    ADMIN_ROLE = {"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "always"}
    # The line of a default branch without an approval rule; {bypass} words the bypass list it asks for.
    AGENT_LIMITS = ("holds no rule requiring an approval of a PR's last push that the repository admin role alone "
                    "bypasses; require one approval, of the last push too, dismissed by a new push and with the extra approval for "
                    "unattributed changes off, by a ruleset "
                    "{bypass} in " + RULESETS)
    # The fields of a ruleset a PUT replaces.
    RULESET_FIELDS = ("name", "target", "enforcement", "bypass_actors", "conditions", "rules")

    def ruleset(self, name, rules, bypass=()):
        """A new ruleset of the default branch, its bypass list bypass."""
        return {"name": name, "target": "branch", "enforcement": "active", "bypass_actors": list(bypass),
                "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}}, "rules": rules}

    def rulesets_list_url(self, repo):
        """The repo's own rulesets, those of its organization left out."""
        return f"{self.rulesets_url(repo)}?includes_parents=false&per_page=100"

    def own_ruleset(self, entry):
        """Whether a rulesets list entry is a ruleset of the repo itself."""
        return isinstance(entry, dict) and isinstance(entry.get("id"), int) \
            and entry.get("source_type", "Repository") == "Repository"

    def includes_default(self, ruleset):
        """Whether a ruleset answer's ref_name condition includes the default branch."""
        include = ((ruleset.get("conditions") or {}).get("ref_name") or {}).get("include") or ()
        return "~DEFAULT_BRANCH" in include or "~ALL" in include

    def ruleset_fixes(self, ruleset):
        """What making a ruleset answer apply to the default branch changes, as words."""
        fixes = [] if ruleset.get("enforcement") == "active" else ["enable the ruleset"]
        if ruleset.get("target", "branch") != "branch" \
                or "conditions" in ruleset and not self.includes_default(ruleset):
            fixes.append("add the default branch to the ruleset's targets")
        return fixes

    def ruleset_change(self, repo, branch, wanted, named, gives):
        """The Change creating the ruleset wanted, or updating the repo's ruleset of its name (named:
        name -> its ruleset answer) to it; gives words what it requires."""
        existing = named.get(wanted["name"])
        if existing is None:
            return Change(f"{repo}'s {branch}: create a ruleset requiring {gives}", {}, wanted)
        fixes = "".join(f"; {fix}" for fix in self.ruleset_fixes(existing))
        return Change(f"{repo}'s {branch}: update ruleset {existing['id']}, {wanted['name']}, to require {gives}"
                      f"{fixes}", {}, wanted, existing["id"])

    def approvals(self, parameters):
        """The approval count of the approval rule merged into pull_request parameters: theirs where higher."""
        count = parameters.get("required_approving_review_count")
        return max(count, 1) if isinstance(count, int) and not isinstance(count, bool) else 1

    def approved(self, parameters):
        """pull_request parameters made the approval rule's, their other parameters and a higher count kept."""
        return dict(parameters, **dict(self.APPROVAL, required_approving_review_count=self.approvals(parameters)))

    def approves(self, rule):
        """Whether a rule of a rules answer is an approval rule: a pull_request rule requiring one approval
        or more, of the last push too, dismissed by a new push, with the extra approval for unattributed
        changes off."""
        parameters = rule.get("parameters") if rule.get("type") == "pull_request" else None
        if not isinstance(parameters, dict):
            return False
        count = parameters.get("required_approving_review_count")
        return isinstance(count, int) and not isinstance(count, bool) and count >= 1 \
            and parameters.get("require_last_push_approval") is True \
            and parameters.get("dismiss_stale_reviews_on_push") is True \
            and parameters.get("require_extra_approval_for_unattributed_changes") is not True

    def merged_ruleset(self, existing, wanted):
        """The ruleset answer existing with wanted's rules: a rule type it lacks added, required check
        contexts joined, the agent limits' pull_request rule made the approval rule; its other rules
        kept. It is made an active branch ruleset including the default branch; the branch rules'
        ruleset gets an empty bypass list, the agent limits' keeps an empty one or one holding the
        repository admin role alone and else takes wanted's."""
        merged = {field: existing[field] for field in self.RULESET_FIELDS if field in existing}
        merged.update(enforcement="active", target="branch")
        if not self.includes_default(existing):
            conditions = dict(existing.get("conditions") or {})
            ref_name = dict(conditions.get("ref_name") or {})
            ref_name.update(include=[*(ref_name.get("include") or ()), "~DEFAULT_BRANCH"],
                            exclude=ref_name.get("exclude") or [])
            merged["conditions"] = dict(conditions, ref_name=ref_name)
        rules = [dict(rule) for rule in existing.get("rules") or ()]
        for rule in wanted["rules"]:
            held = next((found for found in rules if found.get("type") == rule["type"]), None)
            if held is None:
                rules.append(rule)
            elif rule["type"] == "required_status_checks":
                parameters = dict(held.get("parameters") or {})
                checks = list(parameters.get("required_status_checks") or ())
                contexts = {check.get("context") for check in checks}
                checks += [check for check in rule["parameters"]["required_status_checks"]
                           if check["context"] not in contexts]
                held["parameters"] = dict(parameters, required_status_checks=checks)
            elif rule["type"] == "pull_request" and wanted["name"] == self.AGENT_RULESET:
                held["parameters"] = self.approved(held.get("parameters") or {})
        merged["rules"] = rules
        kept = self.unbypassed(existing) or self.admins_alone(existing)
        if wanted["name"] == self.BRANCH_RULESET or (wanted["name"] == self.AGENT_RULESET and not kept):
            merged["bypass_actors"] = list(wanted["bypass_actors"])
        return merged

    def repo_fields(self, repo, data, expected):
        """(differs, unread, changes) of the repo answer data against expected, in REPO_SETTINGS'
        shape."""
        differs, unread, changes = [], [], []
        for field, value, name, line in expected:
            if not isinstance(data.get(field), bool):
                unread.append((name, self.ADMIN_READ))
            elif data[field] is not value:
                differs.append(f"{repo} {line}")
                changes.append(Change(f"{repo}: turn {name} {'on' if value else 'off'}", {field: value}, {}))
        return differs, unread, changes

    def merged_pulls_url(self, repo, branch):
        """The closed PRs into branch, most recently updated first."""
        return (f"{self.api(repo)}/pulls?state=closed&base={urllib.parse.quote(branch, safe='')}"
                "&sort=updated&direction=desc&per_page=100")

    def ruleset_url(self, repo, number):
        return f"{self.api(repo)}/rulesets/{number}"

    def rule_types(self, rules):
        """The rule types of a rules list; None for a malformed list."""
        if not isinstance(rules, list) or not all(isinstance(rule, dict) and isinstance(rule.get("type"), str)
                                                  for rule in rules):
            return None
        return {rule["type"] for rule in rules}

    def branch_rulesets(self, rules):
        """BRANCH_RULES type -> the ids of the rulesets giving it in a rules list; None where a rule
        lacks its id."""
        found = {kind: sorted({rule.get("ruleset_id") for rule in rules if rule["type"] == kind})
                 for kind, *_ in self.BRANCH_RULES}
        return None if not all(isinstance(number, int) for ids in found.values() for number in ids) else found

    def admins_alone(self, data):
        """Whether a ruleset answer's bypass list holds the repository admin role alone; None where the
        answer leaves the list out."""
        actors = data.get("bypass_actors") if isinstance(data, dict) else None
        if not isinstance(actors, list):
            return None
        return len(actors) == 1 and isinstance(actors[0], dict) and actors[0].get("actor_type") == "RepositoryRole" \
            and actors[0].get("actor_id") == self.ADMIN_ROLE["actor_id"]

    def unbypassed(self, data):
        """Whether a ruleset answer holds an empty bypass list."""
        return self.bypassed(data) is False

    def bypassed(self, data):
        """Whether a ruleset answer holds a bypass list; None where the answer leaves it out."""
        actors = data.get("bypass_actors") if isinstance(data, dict) else None
        return None if not isinstance(actors, list) else bool(actors)

    def last_merged(self, pulls):
        """The head commit of the most recently merged PR of a pulls list; None without one."""
        merged = [pull for pull in pulls if isinstance(pull, dict) and pull.get("merged_at")]
        return max(merged, key=lambda pull: pull["merged_at"])["head"]["sha"] if merged else None

    def protects(self, protection, field, value):
        """Whether a protection answer sets field: present where value is None, else enabled at value."""
        found = protection.get(field)
        if value is None:
            return isinstance(found, dict)
        return isinstance(found, dict) and found.get("enabled") is value

    def settings(self, repo, data, rulesets, protection, reported, required, named=None, limited=True):
        """The Settings of a repo answer data; of its default branch: BRANCH_RULES type -> whether
        each ruleset giving it holds a bypass list, True, False or an Unread (rulesets), the
        protection answer ({} unprotected), the checks a merged PR's head reports (reported) and
        the required checks; each of the last four an Unread where unread; named, the repo's
        own rulesets of the kit's names, name -> its ruleset answer; limited, whether a ruleset whose
        bypass list is empty or the repository admin role alone gives an approval rule, or an Unread.
        A fork's are FORK_SETTINGS alone."""
        named = named or {}
        if data.get("fork") is True:
            return Settings(*map(tuple, self.repo_fields(repo, data, self.FORK_SETTINGS)))
        differs, unread, changes = self.repo_fields(repo, data, self.REPO_SETTINGS)
        branch = data.get("default_branch")
        if not isinstance(branch, str) or not branch:
            unread += [(name, "the repo names no default branch") for name in
                       [rule[3] for rule in self.BRANCH_RULES] + [self.ADMINS, "required checks", self.AGENT_RULESET]]
            return Settings(tuple(differs), tuple(unread), tuple(changes))
        ruled = len(differs)

        bypassed, admins_unread = [], []

        def unmet(name, line):
            """Records a rule neither the rulesets nor the protection meet; an unread one leaves its
            admins unread too."""
            held = next((read for read in (rulesets, protection) if isinstance(read, Unread)), None)
            if held is not None:
                unread.append((name, held.reason))
                admins_unread.append(held.reason)
            else:
                differs.append(f"{repo}'s {branch} {line}")

        enforced = isinstance(protection, dict) and self.protects(protection, "enforce_admins", True)
        for kind, field, value, name, line in self.BRANCH_RULES:
            given = () if isinstance(rulesets, Unread) else rulesets.get(kind, ())
            classic = isinstance(protection, dict) and self.protects(protection, field, value)
            if not given and not classic:
                unmet(name, line)
                continue
            if (classic and enforced) or False in given:
                continue
            held = next((read for read in (*given, rulesets, protection) if isinstance(read, Unread)), None)
            if held is not None:
                admins_unread.append(held.reason)
                continue
            bypassed += [fix for fix, source in ((self.PROTECTION_BYPASS, classic), (self.RULESET_BYPASS, given))
                         if source and fix not in bypassed]
        differs += [f"{repo}'s {branch} {fix}" for fix in bypassed]
        if len(differs) > ruled:
            changes.append(self.ruleset_change(
                repo, branch, self.ruleset(self.BRANCH_RULESET, [
                    {"type": "pull_request", "parameters": self.PULL_REQUEST}, {"type": "non_fast_forward"},
                    {"type": "deletion"}]), named,
                "a pull request, blocked force pushes and restricted deletion, its bypass list empty"))
        if admins_unread and not bypassed:
            unread.append((self.ADMINS, admins_unread[0]))
        held = next((read for read in (reported, required) if isinstance(read, Unread)), None)
        if held is not None:
            unread.append(("required checks", held.reason))
        elif reported - required:
            differs.append(f"{repo}'s {branch} requires no check {', '.join(sorted(reported - required))} of those "
                           f"a merged PR's head reports; require them in a ruleset, {self.RULESETS}")
            changes.append(self.ruleset_change(
                repo, branch, self.ruleset(self.CHECKS_RULESET, [{"type": "required_status_checks", "parameters": {
                    "strict_required_status_checks_policy": False,
                    "required_status_checks": [{"context": name} for name in sorted(reported)]}}]), named,
                f"the checks {', '.join(sorted(reported))}"))
        if isinstance(limited, Unread):
            unread.append((self.AGENT_RULESET, limited.reason))
        elif not limited:
            unbypassed = self.unbypassed(named.get(self.AGENT_RULESET))
            differs.append(f"{repo}'s {branch} " + self.AGENT_LIMITS.format(
                bypass="whose bypass list is empty" if unbypassed else "the repository admin role alone bypasses"))
            changes.append(self.ruleset_change(
                repo, branch, self.ruleset(self.AGENT_RULESET, [
                    {"type": "pull_request", "parameters": dict(self.PULL_REQUEST, **self.APPROVAL)}],
                    [self.ADMIN_ROLE]), named, self.approval_words(named.get(self.AGENT_RULESET))))
        return Settings(tuple(differs), tuple(unread), tuple(changes))

    def approval_words(self, existing):
        """What the agent limits ruleset requires once it holds the approval rule, as words; existing, the
        repo's ruleset answer of that name, or None."""
        rules = (existing or {}).get("rules")
        held = next((rule.get("parameters") for rule in rules if isinstance(rule, dict)
                     and rule.get("type") == "pull_request"), None) if isinstance(rules, list) else None
        count = self.approvals(held if isinstance(held, dict) else {})
        bypass = "its bypass list empty" if self.unbypassed(existing) \
            else "the repository admin role its one bypass actor"
        return (f"{'one approval' if count == 1 else f'{count} approvals'}, of the last push too and dismissed by "
                f"a new push, {bypass}")

    # The Actions secrets as a setting, which a token with admin access reads.
    SECRETS = "Actions secrets"
    # Actions approving pull requests as a setting, which a token with admin access reads.
    ACTIONS_APPROVALS = "Actions approvals"
    APPROVING_ACTIONS = ("Actions approve pull requests; turn off Allow GitHub Actions to create and approve pull "
                         "requests in Settings > Actions > General")

    def workflow_url(self, repo):
        """The repo's Actions workflow permissions: the GITHUB_TOKEN's default and whether it approves PRs."""
        return f"{self.api(repo)}/actions/permissions/workflow"

    def actions_approvals(self, repo, data):
        """(differs, unread, changes) of the repo's Actions workflow permissions answer data, an Unread where
        unread: Actions approving no pull request."""
        if isinstance(data, Unread):
            return [], [(self.ACTIONS_APPROVALS, data.reason)], []
        approves = data.get("can_approve_pull_request_reviews") if isinstance(data, dict) else None
        default = data.get("default_workflow_permissions") if isinstance(data, dict) else None
        if not isinstance(approves, bool) or not isinstance(default, str):
            return [], [(self.ACTIONS_APPROVALS, f"{self.workflow_url(repo)}: malformed answer")], []
        if not approves:
            return [], [], []
        return [f"{repo}'s {self.APPROVING_ACTIONS}"], [], [Change(
            f"{repo}: turn {self.ACTIONS_APPROVALS} off", {}, {}, workflow={
                "default_workflow_permissions": default, "can_approve_pull_request_reviews": False})]

    def secrets_url(self, repo, environment=None):
        """The Actions secrets of repo, or of its environment."""
        place = f"/environments/{urllib.parse.quote(environment, safe='')}" if environment else "/actions"
        return f"{self.api(repo)}{place}/secrets?per_page=100"

    def environments_url(self, repo):
        return f"{self.api(repo)}/environments?per_page=100"

    def branch_policies_url(self, repo, environment):
        return (f"{self.api(repo)}/environments/{urllib.parse.quote(environment, safe='')}"
                "/deployment-branch-policies?per_page=100")

    def custom_policies(self, environment):
        """Whether an environment answer deploys from its custom branch and tag policies alone, rather than
        from any branch or any protected one."""
        policy = environment.get("deployment_branch_policy")
        return isinstance(policy, dict) and policy.get("custom_branch_policies") is True \
            and policy.get("protected_branches") is not True

    def past(self, policies, branch):
        """Whether a branch policies list lets a branch besides branch, or a tag, deploy."""
        return any(entry.get("type", "branch") != "branch" or entry.get("name") != branch for entry in policies)

    def secret_line(self, repo, branch, name, environment=None):
        """The line naming the secret name, of repo or its environment, which a workflow on a branch
        besides branch reads, with its fix."""
        where = f" of the environment {environment}" if environment else ""
        reach = "a branch or tag besides " + branch if environment else "any branch"
        return (f"{repo}'s Actions secret {name}{where} is readable by a workflow on {reach}; move the secret to an "
                f"environment deploying from {branch} alone")

    def secret_names(self, secrets):
        """The names of a secrets list; None for a malformed one."""
        if not all(isinstance(entry, dict) and isinstance(entry.get("name"), str) for entry in secrets):
            return None
        return [entry["name"] for entry in secrets]

    def ruled_checks(self, rules):
        """The status check contexts the rules of a rules list require; None for a malformed list."""
        if not all(isinstance(rule, dict) for rule in rules):
            return None
        found = [(rule.get("parameters") or {}) for rule in rules if rule.get("type") == "required_status_checks"]
        if not all(isinstance(parameters, dict) for parameters in found):
            return None
        return contexts(check for parameters in found for check in parameters.get("required_status_checks") or ())

    def protected_checks(self, data):
        """The status check contexts a branch answer's protection requires; None for a malformed
        answer."""
        protection = data.get("protection") or {} if isinstance(data, dict) else None
        required = protection.get("required_status_checks") or {} if isinstance(protection, dict) else None
        if not isinstance(required, dict) or not isinstance(required.get("contexts") or [], list):
            return None
        checks = contexts(required.get("checks") or ())
        names = required.get("contexts") or []
        if checks is None or not all(isinstance(name, str) for name in names):
            return None
        return checks | set(names)

    def refuses_drafts(self, detail):
        """Whether a failure's detail, an API answer or a GraphQL error, is the host refusing a draft
        in the repo."""
        detail = detail.lower()
        return "draft" in detail and "not supported" in detail

    def parts_urls(self, repo, number, pr, since=None):
        """kind -> the list of the item's parts of that kind; since (ISO 8601 UTC) narrows the
        comments to those updated from then on."""
        after = f"&since={since}" if since else ""
        urls = {"comment": f"{self.api(repo)}/issues/{number}/comments?per_page=100{after}"}
        if pr:
            urls["review"] = f"{self.api(repo)}/pulls/{number}/reviews?per_page=100"
            urls["review comment"] = f"{self.api(repo)}/pulls/{number}/comments?per_page=100{after}"
        return urls

    def permission_url(self, repo, login):
        return f"{self.api(repo)}/collaborators/{login}/permission"

    def contents_url(self, repo, path, ref):
        return f"{self.api(repo)}/contents/{urllib.parse.quote(path)}?ref={urllib.parse.quote(ref, safe='')}"

    def fork(self, data):
        """Whether a repo answer is a fork."""
        return data.get("fork") is True

    def parent(self, data):
        """The owner/repo a repo answer forks; None for a repo forking none."""
        parent = data.get("parent")
        name = parent.get("full_name") if isinstance(parent, dict) else None
        return name if isinstance(name, str) and name else None

    def merge_upstream_url(self, repo):
        """A POST syncs a branch of the fork repo with its upstream's."""
        return f"{self.api(repo)}/merge-upstream"

    def forks_url(self, repo):
        """A POST makes the token's user a fork of repo."""
        return f"{self.api(repo)}/forks"

    def fork_url(self, url, repo):
        """url, a GitHub URL, naming repo in its place."""
        match = self.URL.match(url)
        return url[:match.start(1)] + repo + url[match.end(1):]

    def actions_page(self, repo):
        """The page of repo's Actions, where a fork's workflows are turned on."""
        return f"https://github.com/{repo}/actions"

    def push_refusal(self, detail):
        """Whether an error answer's detail refuses a token for its lack of push access."""
        return "must have push access" in detail.lower()

    def rate_limit(self, detail):
        """Whether an error answer's detail names a rate limit, a secondary one included."""
        return "rate limit" in detail.lower()

    def unpushable(self, data):
        """Whether a repo answer states the token's permissions and grants it no write access; False for an
        answer stating none."""
        return isinstance(data.get("permissions"), dict) and not self.pushes(data)

    def pushes(self, data):
        """Whether a repo answer grants the token's user write access or more."""
        permissions = data.get("permissions") or {}
        return isinstance(permissions, dict) and any(permissions.get(role) is True
                                                     for role in ("admin", "maintain", "push"))

    def sub_issues_base(self, repo, number):
        """The issue's sub-issues; a POST adds one last."""
        return f"{self.item_url(repo, number)}/sub_issues"

    def sub_issues_url(self, repo, number):
        return f"{self.sub_issues_base(repo, number)}?per_page=100"

    def sub_issue_priority_url(self, repo, number):
        """A PATCH moves a sub-issue ahead of another."""
        return f"{self.sub_issues_base(repo, number)}/priority"

    def remove_sub_issue_url(self, repo, number):
        """A DELETE removes a sub-issue."""
        return f"{self.item_url(repo, number)}/sub_issue"

    def comments_url(self, repo, number):
        return f"{self.api(repo)}/issues/{number}/comments"

    def comment_url(self, repo, comment):
        """A comment of an issue or PR of repo, by its id."""
        return f"{self.api(repo)}/issues/comments/{comment}"

    def milestones_url(self, repo, state):
        """The repo's milestones; state: open, closed or all."""
        return f"{self.api(repo)}/milestones?state={state}&per_page=100"

    def open_issues_url(self, repo):
        """The repo's open PRs and issues."""
        return f"{self.api(repo)}/issues?state=open&per_page=100"

    def milestone_issues_url(self, repo, number):
        """The open PRs and issues of the repo's milestone number."""
        return f"{self.api(repo)}/issues?milestone={number}&state=open&per_page=100"

    def head_pulls_url(self, repo, branch, state="all"):
        """The PRs in state (open, closed or all) whose head is branch of repo."""
        head = urllib.parse.quote(f"{repo.split('/')[0]}:{branch}", safe="")
        return f"{self.api(repo)}/pulls?state={state}&head={head}&per_page=100"

    def open_pulls_url(self, repo):
        return f"{self.api(repo)}/pulls?state=open&per_page=100"

    def repo_url(self, repo):
        return self.api(repo)

    def api(self, repo):
        return f"{self.base()}/repos/{repo}"

    def base(self):
        return os.environ.get("EPICYCLE_GITHUB_API", "https://api.github.com").rstrip("/")

    def git_url(self, repo):
        """The HTTPS URL epc pushes repo to."""
        base = os.environ.get("EPICYCLE_GITHUB_GIT", "https://github.com").rstrip("/")
        return f"{base}/{repo}.git"

    def body_history(self, repo, number, after=None):
        """(the GraphQL URL, the query of the item's body and a page of its body edits, newest
        first, after the cursor after)."""
        owner, name = repo.split("/", 1)
        fields = ("body userContentEdits(first: 100, after: $after) "
                  "{ nodes { editedAt diff editor { login __typename } } pageInfo { hasNextPage endCursor } }")
        query = ("query($owner: String!, $name: String!, $number: Int!, $after: String) "
                 "{ repository(owner: $owner, name: $name) "
                 f"{{ issueOrPullRequest(number: $number) {{ ... on Issue {{ {fields} }} "
                 f"... on PullRequest {{ {fields} }} }} }} }}")
        return f"{self.base()}/graphql", {"query": query, "variables": {
            "owner": owner, "name": name, "number": number, "after": after}}

    def history_page(self, data):
        """(the body, the edits as Edit, newest first, the next page's cursor or None) of a body_history
        answer."""
        item = ((data.get("data") or {}).get("repository") or {}).get("issueOrPullRequest") or {}
        edits = item.get("userContentEdits") or {}
        info = edits.get("pageInfo") or {}
        return (item.get("body") or "", [Edit(edit.get("editedAt") or "", self.editor(edit.get("editor")),
                                              edit.get("diff") or "") for edit in edits.get("nodes") or () if edit],
                info.get("endCursor") if info.get("hasNextPage") else None)

    def editor(self, actor):
        """The login of a GraphQL actor, a bot's taking [bot] as REST names it; ghost for none."""
        found = login(actor)
        return f"{found}[bot]" if isinstance(actor, dict) and actor.get("__typename") == "Bot" else found

    def graphql_error(self, url, errors):
        """The HostError of a GraphQL answer's errors, their messages its detail: a rate limit is retried
        as REST's is."""
        if any(error.get("type") == "RATE_LIMITED" for error in errors):
            return HostError(f"{url}: rate limited", 429)
        message = errors[0].get("message", "GraphQL error")
        return HostError(f"{url}: {message}", 200, "\n".join(str(error.get("message", "")) for error in errors))

    def no_token(self):
        """The refusal without the user's token, naming its fix: in an agent session gh's login."""
        if os.environ.get("EPICYCLE_AGENT", "").strip():
            return f"no {self.name} token; run `gh auth login`"
        return f"no {self.name} token; set GH_TOKEN or run `gh auth login`"

    def token(self):
        """The user's token, or None: GH_TOKEN outside an agent session, else `gh auth token`, in an
        agent session with GH_TOKEN, GITHUB_TOKEN and GH_ENTERPRISE_TOKEN unset."""
        session = bool(os.environ.get("EPICYCLE_AGENT", "").strip())
        if os.environ.get("GH_TOKEN") and not session:
            return os.environ["GH_TOKEN"]
        env = cli_env()
        if session:
            for name in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN"):
                env.pop(name, None)
        try:
            run = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, env=env,
                                 stdin=subprocess.DEVNULL, timeout=TIMEOUT)
        except (OSError, subprocess.TimeoutExpired):
            return None
        token = run.stdout.strip() if run.returncode == 0 else ""
        return token or None

    def headers(self, token):
        """A request's headers; token None: an anonymous request."""
        return {**({"Authorization": f"Bearer {token}"} if token else {}), "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28"}

    def refused(self, status, headers):
        """Whether an API error answer with status and headers is final: a wrong token or repo.
        A rate limit and a server error pass in time."""
        limited = headers.get("X-RateLimit-Remaining") == "0" or "Retry-After" in headers
        return status in self.FATAL and not (status == 403 and limited)

    def state(self, data):
        """The state of one entry of the issues list: open, draft, closed or merged."""
        pull = data.get("pull_request")
        if pull is None:
            return data["state"]
        if pull.get("merged_at"):
            return "merged"
        if data["state"] == "open" and (data.get("draft") or drafted(data)):
            return "draft"
        return data["state"]

    def details(self, repo, issue, pull):
        """The Details of an issues entry and, for a PR, its pulls entry; a PR without its pulls
        entry holds no base, head or fork."""
        head = (pull or {}).get("head") or {}
        fork = pull is not None and (head.get("repo") or {}).get("full_name", "").lower() != repo.lower()
        milestone = issue.get("milestone") or {}
        return Details(repo=repo, number=issue["number"], kind="issue" if "pull_request" not in issue else "pr",
                       state=self.state(issue), author=login(issue.get("user")),
                       title=issue.get("title") or "", body=issue.get("body") or "",
                       assignees=tuple(login(user) for user in issue.get("assignees") or ()),
                       milestone=milestone.get("title") or "",
                       base=((pull or {}).get("base") or {}).get("ref", ""), head=head.get("ref", ""), fork=fork,
                       merge_commit_sha=merge_commit(pull),
                       sha=head.get("sha", ""), created=issue.get("created_at", ""), id=issue.get("id") or 0,
                       status=self.status_name(issue) if "pull_request" not in issue else "",
                       node=(pull or {}).get("node_id") or "", association=association(issue))

    def status_name(self, issue):
        """The name of an issues entry's status; empty for none or one of another shape."""
        status = issue.get("status")
        return (status.get("name") or "") if isinstance(status, dict) else ""

    def pull_details(self, repo, pull):
        """The Details of a pulls entry."""
        state = "merged" if pull.get("merged_at") else pull.get("state", "open")
        if state == "open" and (pull.get("draft") or drafted(pull)):
            state = "draft"
        head = pull.get("head") or {}
        return Details(repo=repo, number=pull["number"], kind="pr", state=state, author=login(pull.get("user")),
                       title=pull.get("title") or "", body=pull.get("body") or "",
                       assignees=tuple(login(user) for user in pull.get("assignees") or ()),
                       milestone=(pull.get("milestone") or {}).get("title") or "",
                       base=(pull.get("base") or {}).get("ref", ""), head=head.get("ref", ""),
                       merge_commit_sha=merge_commit(pull),
                       fork=(head.get("repo") or {}).get("full_name", "").lower() != repo.lower(),
                       sha=head.get("sha", ""), created=pull.get("created_at", ""), node=pull.get("node_id") or "",
                       association=association(pull))

    def entry_repo(self, data):
        """The owner/repo of an issues entry."""
        return "/".join(data["repository_url"].rstrip("/").split("/")[-2:])

    def milestone(self, data):
        return Milestone(data["number"], data.get("title") or "", data.get("description") or "")

    def public(self, data):
        """Whether a repo answer is public; an internal repo is not."""
        return (data.get("visibility") or ("private" if data.get("private") else "public")) == "public"

    def default_branch(self, data):
        """The default branch of a repo answer."""
        return data.get("default_branch") or ""

    def part(self, kind, data):
        """The Part of kind of one entry of its list; None for a review not yet submitted."""
        if kind == "review":
            if not data.get("submitted_at"):
                return None
            return Part(kind, login(data.get("user")), data["submitted_at"], data.get("body") or "",
                        self.VERDICTS.get(data.get("state"), (data.get("state") or "").lower()), association(data))
        note = ""
        if kind == "review comment":
            line = data.get("line") or data.get("original_line")
            note = f"{data.get('path', '')}:{line}" if line else data.get("path", "")
        return Part(kind, login(data.get("user")), data.get("created_at", ""), data.get("body") or "", note,
                    association(data))

    def writes(self, data):
        """Whether a permission answer grants write access or more."""
        return data.get("role_name") in self.WRITE_ROLES or data.get("permission") in self.WRITE_ROLES

    def event(self, data):
        """The Event of an issue event; an assignment's actor is its assignee, its author its assigner."""
        rename = data.get("rename") or {}
        kind = data.get("event", "")
        author = (data.get("assigner") if kind in ("assigned", "unassigned") else None) or data.get("actor")
        return Event(kind, data.get("created_at", ""),
                     (rename.get("from", ""), rename.get("to", "")) if rename else (), login(author))

    def check_run(self, data):
        if data.get("status") != "completed":
            return Check(data.get("name", ""), data.get("status") or "queued", "")
        return Check(data.get("name", ""), data.get("conclusion") or "neutral", data.get("completed_at") or "")

    def status(self, data):
        """The Check of a commit status."""
        state = data.get("state", "pending")
        return Check(data.get("context", ""), state, "" if state == "pending" else data.get("updated_at", ""))

    def commit_time(self, data):
        return ((data.get("commit") or {}).get("committer") or {}).get("date", "")

    def workflow_files(self, data):
        """The paths of the workflow files of a workflows folder listing."""
        return tuple(sorted(entry["path"] for entry in data if isinstance(entry, dict) and entry.get("type") == "file"
                            and entry.get("name", "").endswith((".yml", ".yaml"))))

    def person(self, data):
        """The login of a user answer; None for a bot."""
        found = data.get("login") or ""
        return None if data.get("type") == "Bot" or found.endswith("[bot]") or not found else found


# The folder of the kit's gh shim, under a workspace: <ws>/.claude/shims.
SHIMS = os.path.join(".claude", "shims")


def cli_env():
    """The environment epc runs the provider's CLI with: the shim's folder off PATH."""
    env = dict(os.environ)
    env["PATH"] = os.pathsep.join(folder for folder in env.get("PATH", "").split(os.pathsep)
                                  if not os.path.normpath(folder).endswith(os.sep + SHIMS))
    return env


def contexts(checks):
    """The context of each required check object of checks; None where one is malformed."""
    checks = list(checks) if not isinstance(checks, (str, dict)) else None
    if checks is None or not all(isinstance(check, dict) and isinstance(check.get("context", ""), str)
                                 for check in checks):
        return None
    return {check.get("context", "") for check in checks}


def drafted(data):
    """Whether an API PR's title marks it a draft."""
    return (data.get("title") or "").startswith(DRAFT_PREFIX)


def merge_commit(pull):
    """The merge_commit_sha of a merged PR's pulls entry; empty for none or an unmerged PR."""
    found = (pull or {}).get("merge_commit_sha") if (pull or {}).get("merged_at") else None
    return found if isinstance(found, str) else ""


def login(user):
    """The login of an API user object; ghost for a deleted account and a malformed one."""
    found = user.get("login") if isinstance(user, dict) else None
    return found if isinstance(found, str) and found else "ghost"


def association(data):
    """The author_association of an item, comment or review answer; empty where it holds none."""
    found = data.get("author_association")
    return found if isinstance(found, str) else ""


# An item's name besides a URL: <n>, #<n> or <owner>/<repo>#<n>.
NAME = re.compile(r"(?:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#|#)?([0-9]+)")


def parse_name(text):
    """(host, owner/repo, number) of an item's name; host and repo are None for a bare number,
    host None for <owner>/<repo>#<n>. Raises ValueError for any other text."""
    match = NAME.fullmatch(text.strip())
    if match:
        return None, match.group(1), int(match.group(2))
    for host in PROVIDERS:
        found = host.item_page(text.strip())
        if found:
            return (host, *found)
    raise ValueError(f"{text!r} names no item: give <n>, <owner>/<repo>#<n> or the item's URL")


class Session:
    """Calls of one host's API, each with token, else with the token tokens (an agent.Tokens) gives its
    repo; each author's trust level, each app's owner and each repo's answer is asked once. now is the host's
    time at its last answer, started at its first; None for an answer without a Date."""

    def __init__(self, host, token=None, tokens=None):
        self.host, self.token, self.tokens, self.permissions, self.repos = host, token, tokens, {}, {}
        self.now, self.started, self.heads, self.apps = None, None, {}, {}

    def get(self, url, method="GET", data=None, repo=None, token=None):
        """The decoded answer, None for a 204, and its next page's URL, or None; data goes as the
        JSON body; repo: the repo of a request whose URL names none; token, where given, the request's
        own. A 401 of the app's token renews it, and the request runs once more."""
        # Loaded at the first request: importers of this module stay off the network modules.
        import http.client
        import urllib.error
        import urllib.request
        repo = repo or self.host.request_repo(url)
        for renewed in (False, True):
            held = token or (self.token if self.tokens is None else
                             self.tokens.token(repo, self.host.request_writes(url, method, data)))
            headers = dict(self.host.headers(held), **({"Content-Type": "application/json"} if data is not None else {}))
            request = urllib.request.Request(url, headers=headers, method=method,
                                             data=None if data is None else json.dumps(data).encode())
            try:
                with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                    self.clock(response.headers)
                    answer = None if response.status == 204 else json.load(response)
                    link = re.search(r'<([^>]+)>;\s*rel="next"', response.headers.get("Link") or "")
                return answer, link.group(1) if link else None
            except urllib.error.HTTPError as error:
                try:
                    detail = error.read().decode(errors="replace")
                except (OSError, http.client.HTTPException):
                    detail = ""
                error.close()
                if error.code == 401 and not renewed and token is None and self.tokens is not None \
                        and self.tokens.renew(repo):
                    continue
                raise HostError(f"{error.code} {error.reason} from {url}", error.code, detail,
                                error.headers) from error
            except (OSError, ValueError, http.client.HTTPException) as error:
                raise HostError(f"{url}: {' '.join(str(error).split())}") from error

    def graphql(self, repo, request):
        """The answer of request, (the GraphQL URL, its query), which takes the token of repo; raises
        graphql_error's HostError for an answer holding errors."""
        url, query = request
        data = self.get(url, "POST", query, repo=repo)[0]
        if data.get("errors"):
            raise self.host.graphql_error(url, data["errors"])
        return data

    def clock(self, headers):
        """Sets now, and started at the first answer, from an answer's Date header."""
        import email.utils
        try:
            moment = email.utils.parsedate_to_datetime(headers.get("Date") or "")
        except (TypeError, ValueError):
            moment = None
        self.now = None if moment is None else moment.astimezone(datetime.timezone.utc).strftime(STAMP)
        if self.started is None:
            self.started = self.now

    def pages(self, url, key=None, repo=None):
        """Every entry of a paged list; key names the list inside each page's object. Each page takes
        the token of repo, by default the first URL's: the host's next pages name the repo by its id."""
        repo = repo or self.host.request_repo(url)
        out = []
        while url:
            data, url = self.get(url, repo=repo)
            out += data if key is None else data.get(key) or []
        return out

    def details(self, repo, number):
        issue = self.get(self.host.item_url(repo, number))[0]
        pull = self.get(self.host.pull_url(repo, number))[0] if "pull_request" in issue else None
        return self.host.details(repo, issue, pull)

    def pull(self, repo, number):
        """The Details of a PR, read from its pulls entry alone."""
        return self.host.pull_details(repo, self.get(self.host.pull_url(repo, number))[0])

    def stamped(self, repo, since):
        """([(Details, its stamp)] of the PRs and issues the host stamped at or after since, from
        the issues list; the host's time at its first page)."""
        data, url = self.get(self.host.issues_url(repo, since))
        at = self.now
        return [(self.host.details(repo, entry, None), entry.get("updated_at") or "")
                for entry in data + (self.pages(url, repo=repo) if url else [])], at

    def open_items(self, repo):
        """The Details of the repo's open issues and PRs, each PR from its pulls entry."""
        pulls = {pull.number: pull for pull in self.open_pulls(repo)}
        issues = [self.host.details(repo, data, None) for data in self.pages(self.host.open_issues_url(repo))]
        return [pulls.get(item.number, item) for item in issues if item.kind == "issue" or item.number in pulls]

    def events(self, repo, number):
        return [self.host.event(data) for data in self.pages(self.host.events_url(repo, number))]

    def body_edits(self, repo, number, until=None):
        """(the item's body, its edits as Edit, oldest first, the earliest the original body where it
        was edited). Pages the edits, newest first, until one precedes until (ISO 8601 UTC) where
        given, else to the first."""
        edits, after = [], None
        while True:
            body, page, after = self.host.history_page(
                self.graphql(repo, self.host.body_history(repo, number, after)))
            edits += page
            if after is None or until is not None and any(edit.time < until for edit in page):
                break
        return body, sorted(edits, key=lambda edit: edit.time)

    def checks(self, repo, pull):
        """The Checks of the PR's head (Details with its sha), by the Checks rule at the host's
        time: pending while a check runs, failed where one failed; with none, passed where the
        head holds no workflow file, else pending for QUIET seconds."""
        runs = self.commit_checks(repo, pull.sha)
        if runs:
            if any(run.result in PENDING for run in runs):
                return Checks(pull.sha, runs, "pending", (), "")
            verdict = "failed" if any(run.result in FAILED for run in runs) else "passed"
            return Checks(pull.sha, runs, verdict, (), max(run.time for run in runs))
        committed, workflows = self.head(repo, pull.sha)
        if not workflows:
            return Checks(pull.sha, (), "passed", (), "")
        reopened = [event.time for event in self.events(repo, pull.number) if event.kind == "reopened"]
        opened = datetime.datetime.strptime(max([committed, pull.created, *reopened]), STAMP)
        until = (opened + datetime.timedelta(seconds=QUIET)).strftime(STAMP)
        if self.now is not None and self.now < until:
            return Checks(pull.sha, (), "pending", workflows, "")
        return Checks(pull.sha, (), "passed", workflows, until)

    def required_checks(self, repo, branch):
        """The status check contexts branch requires before a merge, by its rulesets and its branch
        protection; a read that fails gives none."""
        return self.required_reads(repo, branch)[0]

    def required_reads(self, repo, branch):
        """(required_checks of branch, the error of a read of them that failed, or None)."""
        required, failed = set(), None
        for url, read, parse in ((self.host.rules_url(repo, branch), self.pages, self.host.ruled_checks),
                                 (self.host.branch_url(repo, branch), lambda url: self.get(url)[0],
                                  self.host.protected_checks)):
            try:
                found = parse(read(url))
                if found is None:
                    raise HostError(f"{url}: malformed answer", 200)
                required |= found
            except HostError as error:
                failed = failed or (self.host.PLAN_LACKS if self.host.plan_lacks(error) else str(error))
        return frozenset(required - {""}), failed

    def settings(self, repo, unmanaged=False):
        """The Settings of repo against the kit's, its Actions approvals and secrets included; reads only.
        A fork's are FORK_SETTINGS alone, and an unmanaged repo, one yet to adopt the kit, takes a fork's
        settings alone. Raises HostError where the repo itself fails to read."""
        url = self.host.repo_url(repo)
        data = self.get(url)[0]
        if not isinstance(data, dict):
            raise HostError(f"{url}: malformed answer", 200)
        if unmanaged and data.get("fork") is not True:
            return Settings((), ())
        found = self.branch_settings(repo, data)
        branch = data.get("default_branch")
        if data.get("fork") is True:
            return found
        url = self.host.workflow_url(repo)
        workflow, _ = self.read(lambda: self.get(url)[0], url, admin=True)
        differs, unread, changes = self.host.actions_approvals(repo, workflow)
        found = Settings(found.differs + tuple(differs), found.unread + tuple(unread), found.changes + tuple(changes))
        if not isinstance(branch, str) or not branch:
            return replace(found, unread=found.unread + ((self.host.SECRETS, "the repo names no default branch"),))
        secrets = self.secrets(repo, branch)
        if isinstance(secrets, Unread):
            return replace(found, unread=found.unread + ((self.host.SECRETS, secrets.reason),))
        return replace(found, differs=found.differs + tuple(secrets))

    def branch_settings(self, repo, data):
        """The Settings of repo, its answer data, its Actions secrets aside."""
        branch = data.get("default_branch")
        if data.get("fork") is True or not isinstance(branch, str) or not branch:
            return self.host.settings(repo, data, *[None] * 4)
        rules_url = self.host.rules_url(repo, branch)
        rules, _ = self.read(lambda: self.pages(rules_url), rules_url)
        rulesets, limited = (rules, rules) if isinstance(rules, Unread) else self.branch_rules(repo, rules_url, rules)
        protection, _ = self.read(lambda: self.get(self.host.protection_url(repo, branch))[0],
                                  self.host.protection_url(repo, branch), admin=True, unprotected=True)
        if not isinstance(protection, (dict, Unread)):
            protection = Unread(f"{self.host.protection_url(repo, branch)}: malformed answer")
        required, failed = self.required_reads(repo, branch)
        reported, _ = self.read(lambda: self.merged_checks(repo, branch), self.host.merged_pulls_url(repo, branch))
        named = self.named_rulesets(repo)
        return self.host.settings(repo, data, rulesets, protection, reported,
                                  Unread(failed) if failed else required, named, limited)

    def secrets(self, repo, branch):
        """The secret_line of each Actions secret a workflow on a branch besides branch, or on a tag, reads:
        the repo's own and its environments' deploying past branch; an Unread where a list fails to read."""
        url = self.host.secrets_url(repo)
        listed, failed = self.read(lambda: self.pages(url, "secrets"), url, admin=True)
        if failed:
            return failed
        names = self.host.secret_names(listed)
        if names is None:
            return Unread(f"{url}: malformed answer")
        out = [self.host.secret_line(repo, branch, name) for name in names]
        listing = self.host.environments_url(repo)
        environments, failed = self.read(lambda: self.pages(listing, "environments"), listing, admin=True)
        if failed:
            return failed
        for environment in environments:
            name = environment.get("name") if isinstance(environment, dict) else None
            if not isinstance(name, str):
                return Unread(f"{listing}: malformed answer")
            if self.host.custom_policies(environment):
                url = self.host.branch_policies_url(repo, name)
                policies, failed = self.read(lambda: self.pages(url, "branch_policies"), url, admin=True)
                if failed:
                    return failed
                if not all(isinstance(entry, dict) for entry in policies):
                    return Unread(f"{url}: malformed answer")
                if not self.host.past(policies, branch):
                    continue
            url = self.host.secrets_url(repo, name)
            listed, failed = self.read(lambda: self.pages(url, "secrets"), url, admin=True)
            names = None if failed else self.host.secret_names(listed)
            if names is None:
                return failed or Unread(f"{url}: malformed answer")
            out += [self.host.secret_line(repo, branch, secret, name) for secret in names]
        return out

    def named_rulesets(self, repo):
        """The repo's own rulesets of the kit's names: name -> its ruleset answer, else its list entry
        where that fails to read; none where the list fails to read."""
        url = self.host.rulesets_list_url(repo)
        listed, _ = self.read(lambda: self.pages(url), url)
        names = (self.host.BRANCH_RULESET, self.host.CHECKS_RULESET, self.host.AGENT_RULESET)
        named = {}
        for entry in () if isinstance(listed, Unread) else listed:
            if self.host.own_ruleset(entry) and entry.get("name") in names:
                found, _ = self.read(lambda: self.get(self.host.ruleset_url(repo, entry["id"]))[0], url)
                named[entry["name"]] = dict(entry, **found) if isinstance(found, dict) else entry
        return named

    def apply(self, repo, changes):
        """Makes changes, the Changes of repo's Settings: the repo fields in one PATCH of the repo, each new
        ruleset by a POST, each existing one by a PUT of it merged, read right before, the Actions workflow
        permissions by a PUT; a failed one leaves the rest to run. (a line per change made, a ruleset's
        naming its id; a line per change that failed, with its error)."""
        done, failed = [], []
        fields = [change for change in changes if change.fields]
        if fields:
            try:
                self.get(self.host.repo_url(repo), "PATCH",
                         {field: value for change in fields for field, value in change.fields.items()})
                done += [change.line for change in fields]
            except HostError as error:
                failed += [f"{change.line}: {error}" for change in fields]
        for change in changes:
            if change.workflow:
                try:
                    self.get(self.host.workflow_url(repo), "PUT", change.workflow)
                    done.append(change.line)
                except HostError as error:
                    failed.append(f"{change.line}: {error}")
                continue
            if not change.ruleset:
                continue
            try:
                if change.existing is None:
                    answer = self.get(self.host.rulesets_url(repo), "POST", change.ruleset)[0]
                else:
                    url = self.host.ruleset_url(repo, change.existing)
                    existing = self.get(url)[0]
                    if not isinstance(existing, dict):
                        raise HostError(f"{url}: malformed answer", 200)
                    answer = self.get(url, "PUT", self.host.merged_ruleset(existing, change.ruleset))[0]
            except HostError as error:
                failed.append(f"{change.line}: {error}")
                continue
            number = answer.get("id") if isinstance(answer, dict) else None
            done.append(f"{change.line}: ruleset {number}")
        return done, failed

    def read(self, call, url, admin=False, unprotected=False):
        """(call's answer, None), or (an Unread, the Unread) where it fails: a 403 or 404 asks for admin
        access where admin; a 404 Branch not protected answers {} where unprotected."""
        try:
            return call(), None
        except HostError as error:
            if unprotected and error.status == 404 and "not protected" in error.detail.lower():
                return {}, None
            if self.host.plan_lacks(error):
                unread = Unread(self.host.PLAN_LACKS)
                return unread, unread
            unread = Unread(self.host.ADMIN_READ if admin and error.status in (403, 404) else str(error))
            return unread, unread
        except (KeyError, TypeError, AttributeError):
            unread = Unread(f"{url}: malformed answer")
            return unread, unread

    def branch_rules(self, repo, rules_url, rules):
        """(rulesets, limited) of a branch's rules answer: BRANCH_RULES type -> whether each ruleset giving
        it holds a bypass list, True, False or an Unread where its bypass list fails to read; the
        rules of an approval ruleset, and of the repo's own agent limits whatever rules it holds, left
        out where the repository admin role alone bypasses it;
        limited, whether a ruleset whose bypass list is empty or that role alone gives an approval rule,
        an Unread where none does while a bypass list fails to read. Both an Unread for malformed rules."""
        given = self.host.branch_rulesets(rules) if self.host.rule_types(rules) is not None else None
        if given is None:
            malformed = Unread(f"{rules_url}: malformed answer")
            return malformed, malformed
        approving = {rule["ruleset_id"] for rule in rules if self.host.approves(rule)}
        answers = {}
        for number in sorted({number for ids in given.values() for number in ids}):
            url = self.host.ruleset_url(repo, number)
            data, failed = self.read(lambda: self.get(url)[0], url, admin=True)
            answers[number] = None if failed else data
        admins = {number for number in approving if self.host.admins_alone(answers[number])}
        skipped = admins | {number for number in answers if self.host.admins_alone(answers[number])
                            and self.host.own_ruleset(answers[number])
                            and answers[number].get("name") == self.host.AGENT_RULESET}

        def bypassed(number):
            held = self.host.bypassed(answers[number])
            return Unread(self.host.ADMIN_READ) if held is None else held

        found = {kind: tuple(bypassed(number) for number in ids if number not in skipped)
                 for kind, ids in given.items()}
        if any(number in admins or bypassed(number) is False for number in approving):
            return found, True
        return found, next((held for held in map(bypassed, sorted(approving)) if isinstance(held, Unread)), False)

    def merged_checks(self, repo, branch):
        """The names of the checks the head of the PR last merged into branch reports; an Unread
        without one. Reads one page: the 100 closed PRs into branch most recently updated."""
        sha = self.host.last_merged(self.get(self.host.merged_pulls_url(repo, branch))[0])
        if sha is None:
            return Unread(f"no PR merged into {branch}")
        return {run.name for run in self.commit_checks(repo, sha)}

    def commit_checks(self, repo, sha):
        """The check runs and commit statuses of the commit sha, as Check."""
        runs = tuple(self.host.check_run(data)
                     for data in self.pages(self.host.check_runs_url(repo, sha), "check_runs"))
        return runs + tuple(self.host.status(data) for data in
                            self.get(self.host.statuses_url(repo, sha))[0].get("statuses") or ())

    def head(self, repo, sha):
        """(the commit's time, its workflow files), each read once."""
        key = (repo.lower(), sha)
        if key not in self.heads:
            try:
                workflows = self.host.workflow_files(self.get(self.host.workflows_url(repo, sha))[0])
            except HostError as error:
                if error.status != 404:
                    raise
                workflows = ()
            committed = self.host.commit_time(self.get(self.host.commit_url(repo, sha))[0]) if workflows else ""
            self.heads[key] = committed, workflows
        return self.heads[key]

    def edit_body(self, repo, number, edit, claim=False):
        """Reads the item's body right before the write, writes edit(body) where it differs beyond line
        endings and trailing whitespace, then checks the write against the edit history: a peer's body
        written between the read and the write takes edit and is written again, at most WRITES writes in
        all, past which a warning names the item; where edit refuses a peer's body, or its owner check
        refuses or fails, the peer's body is written back (write_back) and the error raised. With the
        agents' app, refuses a write of a body another bot owns (tracking.owned_body) with
        tracking.Owned, a peer's take written back; claim, the write of an Owner line, passes it. Whether
        it wrote."""
        from epicycle import tracking
        url = self.host.item_url(repo, number)
        item = self.host.details(repo, self.get(url)[0], None)
        before = item.body
        written = edit(before)
        if normalised(written) == normalised(before):
            return False
        refusal = None if claim else tracking.owned_body(self, item)
        if refusal:
            raise tracking.Owned(refusal)
        for count in range(1, WRITES + 1):
            self.get(url, "PATCH", {"body": written})
            peer = self.peer_body(repo, number, before, written)
            if peer is None:
                break
            if count == WRITES:
                print(f"epc: {item.reference}: a peer's last change stands overwritten after {WRITES} writes; "
                      f"check {item.reference}", flush=True)
                break
            try:
                refusal = None if claim else tracking.owned_body(self, replace(item, body=peer))
                if refusal:
                    raise tracking.Owned(refusal)
                repaired = edit(peer)
            except Exception:
                self.write_back(url, item.reference, peer)
                raise
            if normalised(repaired) == normalised(written):
                break
            before, written = written, repaired
        return True

    def write_back(self, url, reference, peer):
        """Writes peer, a peer's body, back over this run's write of the item at url; a failure warns."""
        try:
            self.get(url, "PATCH", {"body": peer})
        except HostError as error:
            print(f"epc: {reference}: a peer's change stands overwritten: its write-back failed: {error}; "
                  f"check {reference}", flush=True)

    def peer_body(self, repo, number, before, written):
        """The body a peer wrote ahead of the write of written over before, the body read or the previous
        write: on the first page of the item's edit history, the edit below the newest run of edits holding
        written, its own edit and a peer's same write; None where that edit holds before, or, warning, where
        a newer edit follows, the history lacks written or goes unread."""
        reference = f"{repo}#{number}"
        try:
            edits = self.host.history_page(self.graphql(repo, self.host.body_history(repo, number)))[1]
        except HostError as error:
            print(f"epc: {reference}: its body's write stands unchecked: {error}", flush=True)
            return None
        held = [normalised(edit.body) == normalised(written) for edit in edits]
        if True not in held:
            print(f"epc: {reference}: its body's write stands unchecked: the edit history's first page lacks the write",
                  flush=True)
            return None
        newest = held.index(True)
        below = next((index for index in range(newest, len(edits)) if not held[index]), len(edits))
        if below == len(edits) or normalised(edits[below].body) == normalised(before):
            return None
        if newest > 0:
            print(f"epc: {reference}: a peer's change may be lost: it fell between this edit's read and its "
                  f"write, and a newer edit follows; check {reference}", flush=True)
            return None
        return edits[below].body

    def create_pull(self, repo, head, base, title, body):
        """The Details of a new draft PR of head into base. A host refusing drafts gets a ready PR,
        its title opening with DRAFT_PREFIX."""
        data = {"head": head, "base": base, "title": title, "body": body, "draft": True}
        try:
            answer = self.get(self.host.pulls_url(repo), "POST", data)[0]
        except HostError as error:
            if not (error.status == 422 and self.host.refuses_drafts(error.detail)):
                raise
            answer = self.get(self.host.pulls_url(repo), "POST",
                              dict(data, draft=False, title=DRAFT_PREFIX + title))[0]
        return self.host.pull_details(repo, answer)

    def to_draft(self, details):
        """Returns the open PR, Details with its node, to draft; a host refusing drafts gets DRAFT_PREFIX
        on its title. Whether the title took the prefix."""
        try:
            self.graphql(details.repo, self.host.ready_mutation(details.node, False))
        except HostError as error:
            if not self.host.refuses_drafts(error.detail):
                raise
            self.set_title(details.repo, details.number, DRAFT_PREFIX + details.title)
            return True
        return False

    def ready(self, repo, number):
        """Marks the PR ready, read right before: a draft by its mutation, a title opening with
        DRAFT_PREFIX without it. Whether the title lost the prefix."""
        data = self.get(self.host.pull_url(repo, number))[0]
        if data.get("draft"):
            self.graphql(repo, self.host.ready_mutation(data.get("node_id") or "", True))
        if drafted(data):
            self.set_title(repo, number, data["title"][len(DRAFT_PREFIX):])
            return True
        return False

    def set_milestone(self, repo, number, milestone):
        """Puts the PR or issue in the repo's milestone number."""
        self.get(self.host.item_url(repo, number), "PATCH", {"milestone": milestone})

    def clear_milestone(self, repo, number):
        """Takes the PR or issue out of its milestone."""
        self.get(self.host.item_url(repo, number), "PATCH", {"milestone": None})

    def set_title(self, repo, number, title):
        self.get(self.host.item_url(repo, number), "PATCH", {"title": title})

    def assign(self, repo, number, login):
        self.get(self.host.assignees_url(repo, number), "POST", {"assignees": [login]})

    def unassign(self, repo, number, login):
        self.get(self.host.assignees_url(repo, number), "DELETE", {"assignees": [login]})

    def requested_reviewers(self, repo, number):
        """The logins whose review of the PR is pending."""
        return self.host.reviewer_logins(self.get(self.host.reviewers_url(repo, number))[0])

    def request_review(self, repo, number, login):
        self.get(self.host.reviewers_url(repo, number), "POST", {"reviewers": [login]})

    def set_base(self, repo, number, base):
        """Points the PR's base at the branch base."""
        self.get(self.host.pull_url(repo, number), "PATCH", {"base": base})

    def issue_types(self, repo):
        """The names of the issue types repo offers; none for a repo offering none."""
        try:
            data = self.get(self.host.issue_types_url(repo))[0]
        except HostError as error:
            if error.status not in (403, 404):
                raise
            return []
        return self.host.type_names(data) if isinstance(data, list) else []

    def create_issue(self, repo, title, body, kind=None, milestone=None):
        """The Details of a new issue of repo, of the issue type kind where repo offers it, in the
        milestone number milestone where given; a type the host refuses gives way to none."""
        offered = kind is not None and kind in self.issue_types(repo)
        url = self.host.new_issue_url(repo)
        try:
            data = self.get(url, "POST", self.host.issue_data(title, body, kind if offered else None, milestone))[0]
        except HostError as error:
            if not (offered and error.status == 422):
                raise
            data = self.get(url, "POST", self.host.issue_data(title, body, None, milestone))[0]
        return self.host.details(repo, data, None)

    def comment(self, repo, number, text):
        self.get(self.host.comments_url(repo, number), "POST", {"body": text})

    def edit_comment(self, repo, comment, text):
        """Rewrites the comment of id comment in repo with text."""
        self.get(self.host.comment_url(repo, comment), "PATCH", {"body": text})

    def add_sub_issue(self, repo, number, sub, before=None):
        """Makes sub, an issue's Details, the last sub-issue of repo#number, or the one ahead of
        before where given."""
        self.get(self.host.sub_issues_base(repo, number), "POST", {"sub_issue_id": sub.id})
        if before is not None:
            self.get(self.host.sub_issue_priority_url(repo, number), "PATCH",
                     {"sub_issue_id": sub.id, "before_id": before.id})

    def remove_sub_issue(self, repo, number, sub):
        """Removes sub, an issue's Details, from the sub-issues of repo#number."""
        self.get(self.host.remove_sub_issue_url(repo, number), "DELETE", {"sub_issue_id": sub.id})

    def advance(self, issue, status):
        """Moves issue's status forward to status, of STATUSES; an issue without a status, at status
        or past it keeps its own. Best effort: a refused write passes. Whether it wrote."""
        if issue.status not in STATUSES or STATUSES.index(issue.status) >= STATUSES.index(status):
            return False
        try:
            self.get(self.host.item_url(issue.repo, issue.number), "PATCH", {"status": status})
        except HostError:
            return False
        return True

    def set_status(self, issue, status):
        """Sets issue's status to status, of STATUSES, forward or backward; an issue at status keeps it.
        Whether it wrote."""
        if issue.status == status:
            return False
        self.get(self.host.item_url(issue.repo, issue.number), "PATCH", {"status": status})
        return True

    def reopen(self, issue, status):
        """Reopens issue, then sets its status to status, of STATUSES. Best effort for the status:
        a refused write passes. Whether the status wrote."""
        self.get(self.host.item_url(issue.repo, issue.number), "PATCH", {"state": "open", "state_reason": "reopened"})
        try:
            self.get(self.host.item_url(issue.repo, issue.number), "PATCH", {"status": status})
        except HostError:
            return False
        return True

    def close_pull(self, repo, number):
        """Closes the PR unmerged."""
        self.get(self.host.pull_url(repo, number), "PATCH", {"state": "closed"})

    def close_issue(self, repo, number, reason="completed"):
        """Closes the issue for reason: completed or not_planned."""
        self.get(self.host.item_url(repo, number), "PATCH", {"state": "closed", "state_reason": reason})

    def sub_issues(self, repo, number):
        """The Details of the issue's sub-issues in their order."""
        return [self.host.details(self.host.entry_repo(data), data, None)
                for data in self.pages(self.host.sub_issues_url(repo, number))]

    def milestones(self, repo, state="all"):
        return [self.host.milestone(data) for data in self.pages(self.host.milestones_url(repo, state))]

    def milestone_issues(self, repo, number):
        """The Details of the open issues, no PR, of the repo's milestone number."""
        return [self.host.details(repo, data, None) for data in self.pages(self.host.milestone_issues_url(repo, number))
                if "pull_request" not in data]

    def open_issues(self, repo):
        """The Details of the repo's open issues, no PR."""
        return [self.host.details(repo, data, None) for data in self.pages(self.host.open_issues_url(repo))
                if "pull_request" not in data]

    def head_pulls(self, repo, branch, state="all"):
        """The Details of the PRs in state (open, closed or all) whose head is branch of repo
        itself, by number."""
        found = (self.host.pull_details(repo, data)
                 for data in self.pages(self.host.head_pulls_url(repo, branch, state)))
        return sorted((pull for pull in found if not pull.fork and pull.head == branch), key=lambda pull: pull.number)

    def open_pulls(self, repo):
        """The Details of the repo's open PRs, forks' included."""
        return [self.host.pull_details(repo, data) for data in self.pages(self.host.open_pulls_url(repo))]

    def trusted_open(self, pull):
        """Whether pull is open, a draft included, and opened by a core author of its repo."""
        return pull.state in ("open", "draft") and self.trusted(pull.repo, pull.author)

    def public(self, repo):
        """Whether repo is public."""
        return self.host.public(self.repo(repo))

    def default_branch(self, repo):
        """The default branch of repo."""
        return self.host.default_branch(self.repo(repo))

    def parent(self, repo):
        """The owner/repo repo forks; None for none."""
        return self.host.parent(self.repo(repo))

    def sync_fork(self, repo, branch):
        """Syncs branch of the fork repo with its upstream's on the host."""
        self.get(self.host.merge_upstream_url(repo), "POST", {"branch": branch})

    def user_fork(self, upstream):
        """The owner/repo of the token's user's fork of upstream under upstream's name; None for none."""
        login = self.token_user.get("login")
        if not login:
            raise HostError(f"{self.host.user_url()}: the token names no user", 200)
        name = f"{login}/{upstream.split('/', 1)[1]}"
        try:
            data = self.get(self.host.repo_url(name))[0]
        except HostError as error:
            if error.status == 404:
                return None
            raise
        parent = self.host.parent(data) if isinstance(data, dict) else None
        if not parent or parent.lower() != upstream.lower():
            return None
        self.repos[data["full_name"].lower()] = data
        return data["full_name"]

    def make_fork(self, upstream):
        """(owner/repo, whether the host made it now) of the token's user's fork of upstream, which the
        host answers where the user holds one; the host makes a new fork's content in time. An answer
        naming the fork's parent is kept as the fork's answer."""
        url = self.host.forks_url(upstream)
        asked = self.now
        data = self.get(url, "POST", {})[0]
        if not isinstance(data, dict) or not isinstance(data.get("full_name"), str):
            raise HostError(f"{url}: malformed answer", 200)
        created = data.get("created_at")
        made = not (asked and isinstance(created, str) and created < asked)
        if self.host.parent(data):
            self.repos[data["full_name"].lower()] = data
        return data["full_name"], made

    def serves(self, repo, branch):
        """Whether the host serves branch of repo."""
        try:
            self.get(self.host.branch_url(repo, branch))
        except HostError as error:
            if error.status in (404, 409):
                return False
            raise
        return True

    def turn_on_issues(self, repo):
        """Turns repo's issues on, FORK_SETTINGS' issues field, where they are off; whether it did."""
        field, value = next((field, value) for field, value, name, _ in self.host.FORK_SETTINGS if name == "issues")
        url = self.host.repo_url(repo)
        data = self.get(url)[0]
        if isinstance(data, dict) and data.get(field) == value:
            return False
        self.get(url, "PATCH", {field: value})
        return True

    def repo(self, repo):
        """repo's answer, asked once."""
        if repo.lower() not in self.repos:
            self.repos[repo.lower()] = self.get(self.host.repo_url(repo))[0]
        return self.repos[repo.lower()]

    def holds(self, repo, path, ref):
        """Whether repo holds the file path at ref."""
        try:
            self.get(self.host.contents_url(repo, path, ref))
        except HostError as error:
            if error.status == 404:
                return False
            raise
        return True

    def parts(self, details, since=None):
        """The item's comments, reviews and review comments in time order; since (ISO 8601 UTC)
        keeps those dated from then on."""
        found = [self.host.part(kind, data)
                 for kind, url in self.host.parts_urls(details.repo, details.number, details.kind == "pr",
                                                        since).items()
                 for data in self.pages(url)]
        if since:
            found = [part for part in found if part is not None and part.time >= since]
        return sorted((part for part in found if part is not None), key=lambda part: part.time)

    def trusted(self, repo, author):
        """Whether author is of the core trust level in repo: the host gives it write access or more, it is the
        user or, without the agents' app, the token's own login, a bot's included; or it is a bot whose
        app's owner is core, the host's own apps aside. Where the host refuses the permission read to a
        token without push access, or answers 404, the user and the token's own login alone."""
        key = (repo.lower(), author.lower())
        if key not in self.permissions:
            self.permissions[key] = self.judged(repo, author)
        return self.permissions[key]

    def trust_level(self, repo, author, association=""):
        """author's trust level in repo: CORE as trusted says; else TEAM for an author whose association, the
        host's author_association on the text, relates it to the repo; else COMMUNITY, a bot's
        included."""
        if self.trusted(repo, author):
            return CORE
        return TEAM if association in self.host.TEAM and not author.lower().endswith("[bot]") else COMMUNITY

    def judged(self, repo, author):
        name = author.lower()
        if name.endswith("[bot]"):
            if name == self.own_login() or self.app() and name == self.tokens.bot().lower():
                return True
            owner = self.app_owner(author[:-len("[bot]")], repo)
            return owner is not None and owner.lower() != self.host.HOST_APPS and self.trusted(repo, owner)
        url = self.host.permission_url(repo, author)
        try:
            data = self.get(url)[0]
        except HostError as error:
            if error.status != 404 and not self.unpushed(repo, error):
                raise
            data = {}
        if not isinstance(data, dict):
            raise HostError(f"{url}: malformed answer", 200)
        return self.host.writes(data) or name == self.own_login() or name == (self.user or "").lower()

    def unpushed(self, repo, error):
        """Whether error, a permission read's, is the host's refusal of a token without push access to repo:
        a final 403 naming it, or one where repo's answer states the token's permissions, push access
        absent; a 403 naming a rate limit is none, with or without rate-limit headers."""
        if error.status != 403 or not self.host.refused(error.status, error.headers) \
                or self.host.rate_limit(error.detail):
            return False
        return self.host.push_refusal(error.detail) or self.host.unpushable(self.repo(repo))

    def app(self):
        """Whether the agents' app serves this Session's requests."""
        return self.tokens is not None and self.tokens.app is not None

    def own_login(self):
        """The token's login, lowered; None with the agents' app, whose tokens are its bot's."""
        if self.app():
            return None
        return (self.token_user.get("login") or "").lower()

    def app_owner(self, slug, repo):
        """The login of the owner of the app of slug, read with the token of repo, the item's whose text
        the app's bot wrote; None for an app the host lacks."""
        if slug.lower() not in self.apps:
            url = self.host.app_url(slug)
            try:
                data = self.get(url, repo=repo)[0]
            except HostError as error:
                if error.status != 404:
                    raise
                data = {"owner": None}
            if not isinstance(data, dict):
                raise HostError(f"{url}: malformed answer", 200)
            found = login(data.get("owner"))
            self.apps[slug.lower()] = None if found == "ghost" else found
        return self.apps[slug.lower()]

    @functools.cached_property
    def token_user(self):
        """The user answer of the token; {} for a token with no login."""
        url = self.host.user_url()
        try:
            data = self.get(url)[0]
        except HostError as error:
            if error.status not in (403, 404):
                raise
            return {}
        if not isinstance(data, dict) or not isinstance(data.get("login") or "", str):
            raise HostError(f"{url}: malformed answer", 200)
        return data

    @functools.cached_property
    def user(self):
        """The user's login: EPICYCLE_USER, else the agents' app's owner, else the token's; None for a
        bot's token and one with no login."""
        held = os.environ.get("EPICYCLE_USER", "").strip()
        owner = None if held or self.tokens is None else self.tokens.owner()
        return held or owner or self.host.person(self.token_user)


PROVIDERS = (GitHub(),)


def session_of(host, cwd=None):
    """A Session of host whose requests take agent.Tokens' tokens, the agents' app found from cwd
    (default: the current directory); raises HostError without a token or for a broken app."""
    from epicycle import agent
    return Session(host, tokens=agent.Tokens(host, cwd))


def user_session(host):
    """A Session of host with the user's token alone; raises HostError without one."""
    token = host.token()
    if token is None:
        raise HostError(host.no_token())
    return Session(host, token)


def origin_url(root):
    run = subprocess.run(["git", "remote", "get-url", "origin"], cwd=root, capture_output=True, text=True)
    return run.stdout.strip() if run.returncode == 0 else ""


def provider(url):
    """The provider serving url and the repo it names there, or (None, None)."""
    for host in PROVIDERS:
        repo = host.repo(url)
        if repo:
            return host, repo
    return None, None


def open_pulls(heads):
    """The Details of the open PR of each (checkout, branch, base) of heads on the code host of the
    checkout's origin, by a core author: the one into base, else the newest; None without one, a
    provider for its host, a token or an answer. One Session per host serves every lookup; threads
    read the heads' open PRs, the calling thread their authors' trust levels, asking once for an author and
    repo whose trust level read fails."""
    from concurrent.futures import ThreadPoolExecutor
    found = [provider(origin_url(root)) for root, _, _ in heads]
    sessions = {}
    for host, _ in found:
        if host is not None and host.name not in sessions:
            try:
                sessions[host.name] = session_of(host)
            except HostError:
                sessions[host.name] = None

    def session(origin):
        host, _ = origin
        return sessions.get(host.name) if host is not None else None

    def lookup(head, origin):
        _, branch, _ = head
        _, repo = origin
        held = session(origin)
        if held is None:
            return None
        try:
            return held.head_pulls(repo, branch, "open")
        except (HostError, KeyError, TypeError, AttributeError):
            return None

    # (host, repo, author) of each trust level read that failed.
    failed = set()

    def pick(head, origin, pulls):
        if pulls is None:
            return None
        _, _, base = head
        host, _ = origin
        held = session(origin)
        kept = []
        for pull in pulls:
            key = (host.name, pull.repo.lower(), pull.author.lower())
            if key in failed:
                return None
            try:
                if held.trusted_open(pull):
                    kept.append(pull)
            except HostError:
                failed.add(key)
                return None
        return next((pull for pull in kept if pull.base == base), kept[-1] if kept else None)

    with ThreadPoolExecutor(max_workers=LOOKUPS) as pool:
        read = list(pool.map(lookup, heads, found))
    return [pick(head, origin, pulls) for head, origin, pulls in zip(heads, found, read)]
