"""One source for the model every AgentStack Qoder entry uses (user ruling 2026-12-07).

The model name below is not a guess: it is the exact string the installed CLI
returns from `node .../qodercli.js --list-models` for this user (2026-12-07,
CLI 1.1.28). The CLI help states that default/new models are addressed by model
name and only custom providers need a modelID, so the name is the whole value.

Every entry point resolves through `for_role()` instead of carrying its own
literal default. A project row stored in the Router database is still an
explicit operator override; it is not silently rewritten here, but the audit
table in the delivery report lists every row's effective value.

The isolated stack resolves through its own single source (`iso/bin/sbp9_env.sh`
SBP9_MODEL), which the LocalIsolatedBackend preflight compares with
`for_role('reviewer')` so the two cannot drift apart silently.
"""

MODEL = 'DeepSeek-Flash'

ROLES = {
    'router': MODEL,        # target planning (router/cli.py PlanningQueue)
    'planner': MODEL,       # Planner subprocess
    'development': MODEL,   # team developer / project default
    'reviewer': MODEL,      # single-reviewer read-only MR review
    'mr': MODEL,            # GitLab MR assistant / mock review
    'admin': MODEL,         # MM-authored team configuration planner
    'maintenance': MODEL,   # maintenance and configuration planning
    'diagnostics': MODEL,   # diagnostics / repair helpers that call the CLI
}


def for_role(role):
    """Effective model for a registered AgentStack role.

    Unknown roles fall back to the single project model instead of `Auto`
    (a silent provider routing choice), so a new entry cannot reintroduce the
    old default by omission.
    """
    return ROLES.get(role, MODEL)
