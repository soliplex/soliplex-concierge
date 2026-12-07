# Setting up the concierge

Adding the concierge to an installation means creating the about-room,
wiring in the `soliplex-concierge-room` and `soliplex-docs` skills,
registering the `create_gitea_issue`, `request_room` and `check_room_request`
tools, and declaring the Gitea connection. This page covers:

- [installing it with the `soliplex-concierge-installer` skill](#the-installer-skill-recommended),
  which does all of this for you on a
  [`soliplex-template`](https://github.com/soliplex/soliplex-template)-generated
  stack
- [customized installations](#customized-installations): wiring it by hand
  on a stack `soliplex-template` did not generate
- [creating the request labels](#create-the-request-labels), once per
  tracking repository, however you installed
- [configuring the about-room](#configuring-the-about-room), however it was
  installed: what it needs to create rooms on request, bringing an older
  about-room up to date, and what it answers questions from

Either way you install it, you will need a Gitea repository to file requests
against, and an access token whose account has **Write** access to it — not
just Read. Gitea lets a Read-only account open issues but silently drops their
labels, so requests would be filed untagged and slip past triage
([issue #59]). A fine-grained token additionally needs the `write:issue` and
`read:repository` scopes.

## The installer skill (recommended)

Run the `soliplex-concierge-installer` skill from an external coding agent
(e.g. Claude Code). It runs its bundled `scripts/install_concierge.py` with
`uv run` — a thin shim that provisions `soliplex-concierge` from its
[PEP 723](https://peps.python.org/pep-0723/) header (so no install step is
needed) and delegates to the `soliplex_concierge.installer` module — applying
every change idempotently.

Preview first with `--dry-run`, then apply:

```sh
# dry run — report changes without writing
uv run scripts/install_concierge.py --stack-dir /path/to/stack \
    --owner <gitea-owner> --repo <gitea-repo> --dry-run

# apply, pinning the dependency version
uv run scripts/install_concierge.py --stack-dir /path/to/stack \
    --owner <gitea-owner> --repo <gitea-repo> --version <X.Y>
```

### What it changes

It applies these idempotent edits to the stack:

- Adds `soliplex-concierge` to `backend/pyproject.toml`, **and** to the list
  of packages the backend image installs: `backend/requirements.txt` in a
  stack built on a soliplex release image, or the `backend/Dockerfile`
  `uv add` block in an older stack (whose Dockerfile ignores the
  `pyproject.toml` deps).
- Merges its entries into `backend/environment/installation.yaml`:
  `meta.tool_configs` (the three tool-config classes),
  `meta.run_input_fixups` (`soliplex_a2ui.apply_user_action`),
  `environment`, `secrets`, and `room_paths`. On a stack with an explicit
  filesystem `skill_configs` allow-list, it also adds the two skills there,
  but only with `--confirm-skill-allow-list`; otherwise it stops with an
  error.
- Copies the about-room into `backend/environment/rooms/<room-id>/`
  (`about_<compose-project-name>` by default; override with `--room-id`).
- Downloads and installs the `soliplex-concierge-room` and `soliplex-docs`
  filesystem skills into `backend/environment/skills/`, stripping their
  `scripts/skill_versions.py` helper: it rewrites files and calls out to
  GitHub / PyPI, which room users must never reach.
- Appends the `GITEA_HOST` / `GITEA_ACCESS_TOKEN` placeholders to `.env` —
  unless the stack ships a **local Gitea service** (see below), in which case
  `.env` is left for that service's own `scripts/init_gitea.py` to populate.
- Writes the admin `scripts/gitea_issues.py` CLI (see
  [Admin](../admin/index.md)).

### Useful flags

- `--version <X.Y>` — pin the dependency added to the stack; omitting it warns
  about version skew, `--version latest` opts into the newest release.
- `--room-id` — room id to create (default `about_<compose-project-name>`).
- `--gitea-host` / `--gitea-token` — fill real `.env` values instead
  of placeholders.
- `--no-local-gitea` — skip local-Gitea auto-detection (see below) and keep the
  external-Gitea defaults (placeholder `.env` values and room `owner`/`repo`).
- `--with-truststore` — install the `soliplex-concierge[truststore]` extra
  so the tool verifies TLS against the OS trust store rather than `certifi`'s
  bundle; use when the Gitea host's certificate chains to an enterprise /
  internal CA ([issue #46]).
- `--room-skill-dir` / `--docs-skill-dir` (or `--room-skill-version` /
  `--docs-skill-version`) — install the skills from a local copy or a pinned
  tag instead of downloading the latest.
- `--force` — overwrite an existing room/skill. This replaces the whole room
  directory, so any edits to its `room_config.yaml` (the Gitea `owner` /
  `repo`, `exclude_claims`, a RAG `skill_configs` block, tool settings) and
  `prompt.txt` are lost: copy them aside first and re-apply them afterwards.

Afterwards, set the real Gitea values in `.env` and rebuild:
`docker compose build backend && docker compose up -d`. Confirm both skills are
present under `backend/environment/skills/` and that
`uv run scripts/gitea_issues.py --help` works, then
[create the request labels](#create-the-request-labels).

### Local Gitea service

When the target stack was generated by `soliplex-template` with
`include_gitea`, its `docker-compose.yml` defines a `gitea` service (backed by
Postgres) and the stack ships a `scripts/init_gitea.py` shim that provisions
it. The installer detects that service and, instead of emitting dead
placeholders:

- wires the room's `create_gitea_issue` tool to
  `soliplex-admin/soliplex-requests` — the service account and repository
  `init_gitea.py` creates, and
- leaves `.env` untouched, since `init_gitea.py` writes `GITEA_HOST` /
  `GITEA_ACCESS_TOKEN` itself.

The order is then: run the installer → `docker compose up -d` →
`uv run scripts/init_gitea.py` (mints the token, creates the repo, populates
`.env`) → `docker compose up -d backend` to pick up the new `.env` →
[create the request labels](#create-the-request-labels). Pass `--owner` /
`--repo` to override the defaults, or `--no-local-gitea` to opt out of
detection entirely (for an external Gitea).

## Customized installations

!!! warning "Prefer a `soliplex-template` stack"

    The installer only works on a stack `soliplex-template` generated: it
    refuses any directory lacking that stack's files (`docker-compose.yml`,
    `backend/environment/installation.yaml`, `backend/pyproject.toml`,
    `backend/Dockerfile`, `.env`). Everything else the concierge assumes —
    a room provisioner service, the signing secret, the `skills/` layout, a
    local Gitea — also comes from that template. If you can, generate the
    stack with `soliplex-template` and let the installer wire it; wiring by
    hand means owning every step the installer would have checked for you,
    and re-doing them yourself on each upgrade.

On such an installation, do the installer's steps by hand:

1. **Install the package** into the environment that runs Soliplex (it depends
   on `soliplex`). In a containerized stack, add `soliplex-concierge` to
   whatever the backend image build installs from — `backend/requirements.txt`,
   or the `uv add` block in an older stack's `backend/Dockerfile` — and rebuild
   the image; an entry only in a `pyproject.toml` the Dockerfile ignores is not
   enough. For an environment managed directly:

    ```sh
    # a uv-managed project
    uv add soliplex-concierge
    # an existing virtual environment
    uv pip install soliplex-concierge
    ```

    For an enterprise / internal CA, install `soliplex-concierge[truststore]`
    instead so the tool verifies TLS against the OS trust store ([issue #46]).

2. **Merge the `installation.yaml` entries** from the bundled
   [`installation-snippet.yaml`](https://github.com/soliplex/soliplex-concierge/blob/main/skills/soliplex-concierge-installer/assets/installation-snippet.yaml).
   They:
   - register the tool-config classes via `meta.tool_configs` (Soliplex
     resolves each tool by its dotted `tool_name`; no core edit is needed);
   - register `soliplex_a2ui.apply_user_action` via `meta.run_input_fixups`,
     which turns a submitted request form into a message for the room's
     agent;
   - add the directories of the two filesystem skills the about-room uses
     (`soliplex-concierge-room` and `soliplex-docs`) to
     `filesystem_skills_paths`, and enable both under `skill_configs`;
   - declare the `GITEA_HOST` environment variable and `GITEA_ACCESS_TOKEN`
     secret the tool reads to call the Gitea REST API (no MCP server or
     external binary is required).

    The snippet also lists both skills under `skill_configs`. Merge that part
    **only if** your `skill_configs` already lists filesystem skills. Until it
    names one, Soliplex loads every filesystem skill it finds; after that, it
    loads only the ones named. So adding the snippet's entries where there
    were none turns off every other filesystem skill, and leaving them out
    where there were some turns off these two.

3. **Install the skills.** Unpack the
   [`soliplex-concierge-room`](../../skills/soliplex-concierge-room.md) and
   [`soliplex-docs`](https://soliplex.github.io/soliplex/docs-skill/)
   release tarballs into the directories you listed in
   `filesystem_skills_paths`, then delete `scripts/skill_versions.py` from
   each (see [What it changes](#what-it-changes)).

4. **Copy the about-room** template from
   [`rooms/about_soliplex/`](https://github.com/soliplex/soliplex-concierge/tree/main/skills/soliplex-concierge-installer/assets/rooms/about_soliplex)
   into a directory your installation's `room_paths` discovers, then edit its
   `room_config.yaml`:

    - Set `id` to match the directory name; the template says
      `about_soliplex`.
    - Set `owner` / `repo` on the `create_gitea_issue` tool to your tracking
      repository; until you do, it files to the placeholder
      `your-gitea-owner/soliplex-requests`. Either may be a literal value or
      a Soliplex interpolation string such as `env:GITEA_OWNER`.
    - **Keep the `request_room` and `check_room_request` tools**, even without
      a room provisioner or `URL_SAFE_TOKEN_SECRET` (see
      [Configuring the about-room](#configuring-the-about-room)). Each
      new-room request then makes one failed call (`ServiceUnavailable` or
      `SigningSecretMissing`), and the agent files an issue instead. Deleting
      the tools is not enough: the room's `prompt.txt` tells the agent to call
      `request_room` first. To create rooms on request, run your own
      provisioner (see [Implementing a provisioner](../provisioners/index.md))
      and point each tool's `service_url` at it.

5. **Set the Gitea connection** — `GITEA_HOST` and the `GITEA_ACCESS_TOKEN`
   secret (see the `.env` lines at the bottom of the snippet), using a token
   with Write access as noted above.

6. **Create the request labels**, as below.

## Create the request labels

Run the admin CLI's `init` **once per tracking repository**, after the
repository exists and before anyone approves or denies a request:

```sh
uv run scripts/gitea_issues.py init --owner <owner> --repo <repo>
```

It creates the four request labels (`new-room`, `room-access`, `approved`,
`denied`), and is idempotent — re-running reports each as `created` or
`exists`. The about-room creates the two type labels itself when it first
files a request of that type, but **nothing else creates `approved` and
`denied`**: until `init` has run, `gitea_issues.py approve` and `deny` fail
with a "missing label" error. The connection comes from `--host` /
`GITEA_HOST` and `--token` / `GITEA_ACCESS_TOKEN`; see
[Administering requests](../admin/index.md#the-gitea_issuespy-cli).

## Configuring the about-room

The about-room asks for request details with an A2UI form
(`room_request_form`), so its users need a frontend that renders A2UI
surfaces. The submitted form reaches the room's agent through the
`soliplex_a2ui.apply_user_action` run-input fixup, which needs a soliplex
with `meta.run_input_fixups`. An older soliplex refuses an
`installation.yaml` that lists it.

The `request_room` and `check_room_request` tools (see
[New rooms on request](index.md#new-rooms-on-request)) need:

- the address of the stack's room provisioner service: each tool's
  `service_url`, which defaults to `http://soliplex-provisioner:8090`, a
  `soliplex-template` stack's service
- the installation's `URL_SAFE_TOKEN_SECRET` secret, to sign their requests
  (a `soliplex-template` stack declares it)

Whether a user may create rooms is the provisioner's call: it admits admins,
and users granted WRITE on the reserved room id `__provision__`. The
`soliplex-template` docs on
[the provisioner service](https://soliplex.github.io/soliplex-template/users/operations/room-provisioning/service/)
show how to write that policy.

An about-room installed before these tools existed lacks them: re-run the
installer with [`--force`](#useful-flags) to replace the room, or add the two
tool entries from the bundled
[`room_config.yaml`](https://github.com/soliplex/soliplex-concierge/blob/main/skills/soliplex-concierge-installer/assets/rooms/about_soliplex/room_config.yaml)
and the new `prompt.txt` by hand.

The about-room answers questions from the bundled `soliplex-docs` skill, so no
RAG database is required. To *also* answer from this installation's own
ingested content, uncomment the `skill_configs` block in the room's
`room_config.yaml`, pointing `rag_lancedb_stem` at a database under `rag/db/`.
The [`soliplex-template`](https://github.com/soliplex/soliplex-template) skill
can generate and ingest one (see the
[RAG DB docs](https://soliplex.github.io/soliplex/config/rag/)).

## The audit trail

The room tools record what they do on a user's behalf to soliplex's
`soliplex-audit` logger, under the scope `room-requests`, alongside
soliplex's own audit records: each service token minted for the user (and
for which call), each room requested or checked on, and each Gitea issue
filed, with how its profile was recorded. Each record names the user by
their claims, less any `exclude_claims` the `create_gitea_issue` tool sets,
and the room, thread and run it came from.

[issue #46]: https://github.com/soliplex/soliplex-concierge/issues/46
[issue #59]: https://github.com/soliplex/soliplex-concierge/issues/59
