"""Tools supporting the Gitea integration used by the 'about_soliplex' room.

Issue creation talks to the Gitea REST API directly (no MCP server): the
repository is fixed by the room's tool configuration, so the agent cannot
file against an arbitrary repository.
"""

import contextlib
import typing
from collections.abc import Iterable
from collections.abc import Mapping

import httpx2
import pydantic
import pydantic_ai
import yaml
from soliplex import agents
from soliplex import models

from soliplex_concierge import audit
from soliplex_concierge import config
from soliplex_concierge import labels as sc_labels
from soliplex_concierge import tls
from soliplex_concierge.provisioner import timeouts as sc_timeouts


class UnknownRequestType(ValueError):
    """A 'request_type' with no matching issue-type label was supplied."""

    def __init__(self, request_type: str, supported: set[str]):
        self.request_type = request_type
        self.supported = supported
        super().__init__(
            f"unknown request_type {request_type!r}; "
            f"expected one of {sorted(supported)}"
        )


class AnonymousUser(ValueError):
    """No user profile is attached to the request; we cannot attribute it."""

    def __init__(self):
        super().__init__(
            "cannot file a room request for an anonymous user "
            "(no user profile is attached to this run)"
        )


class LabelNotApplied(RuntimeError):
    def __init__(self, request_type: str, number: int, url: str):
        self.request_type = request_type
        self.number = number
        self.url = url
        super().__init__(
            f"issue #{number} was created but its {request_type!r} label was "
            f"not applied -- the Gitea account likely lacks Write access to "
            f"the repository (a Read-only account can file issues but Gitea "
            f"silently drops their labels): {url}"
        )


class IssueNotFiled(pydantic_ai.ToolFailed):
    def __init__(self, error: Exception, title: str, body: str):
        self.error = error
        super().__init__(
            f"the request was not filed ({audit.reason(error)}). Tell the "
            "user, and show them this draft to submit to an administrator "
            f"themselves:\n\n{title}\n\n{body}"
        )


class IssueFiledWithoutLabel(pydantic_ai.ToolFailed):
    def __init__(self, error: LabelNotApplied):
        self.error = error
        super().__init__(
            f"issue #{error.number} was filed ({error.url}), but without its "
            f"{error.request_type!r} label, so triage may miss it. Give the "
            "user the link, tell them an administrator must label it, and do "
            "not file the request again"
        )


class IssueMaybeFiled(pydantic_ai.ToolFailed):
    def __init__(self, error: Exception):
        self.error = error
        super().__init__(
            "Gitea gave no usable answer to the filing "
            f"({audit.reason(error)}), so the issue may exist. Tell the user "
            "to ask an administrator to check for it, and do not file the "
            "request again"
        )


# How the requesting user's profile was recorded on their issue:
# - 'attached': as the YAML attachment
# - 'commented': as a comment holding the YAML, Gitea having refused the
#   attachment
# - 'missing': not at all, Gitea having refused the comment too
ProfileRecord = typing.Literal["attached", "commented", "missing"]


class CreatedGiteaIssue(pydantic.BaseModel):
    """A Gitea issue created on behalf of a room request."""

    number: int
    url: str
    title: str
    profile: ProfileRecord = "attached"


NOT_PROVIDED = "*(not provided)*"


def _section(heading: str, text: str | None) -> str:
    return f"## {heading}\n\n{text or NOT_PROVIDED}\n"


class NewRoomRequest(pydantic.BaseModel):
    """A request for a room that does not exist yet."""

    kind: typing.Literal["new-room"]  # no default: LLM must send it
    name: str = pydantic.Field(min_length=1, description="The room's name.")
    purpose: str = pydantic.Field(
        min_length=1, description="What the room is for, in a sentence or two."
    )
    knowledge_sources: str | None = pydantic.Field(
        None,
        description="Documents, URLs or datasets the room should draw from.",
    )
    access: str | None = pydantic.Field(
        None,
        description="Who should have access: everyone, a group, or people.",
    )
    tools_and_skills: str | None = pydantic.Field(
        None, description="Tools or skills the room should provide."
    )
    notes: str | None = pydantic.Field(
        None, description="Anything else an administrator should know."
    )

    @property
    def title(self) -> str:
        return f"New room request: {self.name}"

    @property
    def body(self) -> str:
        return "\n".join(
            [
                f"# {self.title}\n",
                "- **Request type:** New room\n",
                _section("Purpose", self.purpose),
                _section("Knowledge sources", self.knowledge_sources),
                _section("Access", self.access),
                _section("Tools & skills", self.tools_and_skills),
                _section("Additional notes", self.notes),
            ]
        )


class RoomAccessRequest(pydantic.BaseModel):
    """A request for access to an existing private room."""

    kind: typing.Literal["room-access"]  # no default: LLM must send it
    room: str = pydantic.Field(
        min_length=1, description="The existing private room."
    )
    justification: str = pydantic.Field(
        min_length=1, description="Why the user needs access."
    )
    notes: str | None = pydantic.Field(
        None, description="Anything else an administrator should know."
    )

    @property
    def title(self) -> str:
        return f"Room access request: {self.room}"

    @property
    def body(self) -> str:
        return "\n".join(
            [
                f"# {self.title}\n",
                "- **Request type:** Access to an existing private room\n",
                _section("Room", self.room),
                _section("Justification", self.justification),
                _section("Additional notes", self.notes),
            ]
        )


RequestDetails = typing.Annotated[
    NewRoomRequest | RoomAccessRequest, pydantic.Field(discriminator="kind")
]


# The steps that file an issue are written once, sans-IO: each step is a
# generator that yields '(method, url, kwargs)' for every HTTP call it needs
# and is sent back the response. '_drive_sync' / '_drive_async' run them
# against an 'httpx2.Client' / 'httpx2.AsyncClient'. The synchronous function
# runs them chained in '_file_issue'. The room tool runs them one at a time,
# to tell which step failed.
_Request = tuple[str, str, dict[str, typing.Any]]
_Steps = typing.Generator[_Request, httpx2.Response, typing.Any]

# What a failed request, or an answer that is not what Gitea documents,
# raises: a non-JSON body (ValueError), a missing field (KeyError), a value
# of the wrong type (TypeError, AttributeError).
_UPSTREAM_ERRORS = (
    httpx2.HTTPError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
)


def _find_label(
    repo_url: str,
    headers: dict[str, str],
    name: str,
) -> _Steps:
    """Return the id of the named repo label, or None if it is not defined.

    Walks the repository's paginated label listing rather than trusting the
    first page: a canonical label sitting past the page boundary must not be
    mistaken for a missing one (see 'soliplex_concierge.labels').
    """
    for page in range(1, sc_labels.MAX_LABEL_PAGES + 1):
        response = yield (
            "get",
            f"{repo_url}/labels",
            {
                "headers": headers,
                "params": {"page": page, "limit": sc_labels.LABEL_PAGE_SIZE},
            },
        )
        response.raise_for_status()
        labels = response.json()
        if not labels:
            return None
        for label in labels:
            if label["name"] == name:
                return label["id"]
    return None


def _ensure_label(
    repo_url: str,
    headers: dict[str, str],
    name: str,
) -> _Steps:
    """Return the id of the named repo label, creating it if it is absent."""
    label_id = yield from _find_label(repo_url, headers, name)
    if label_id is not None:
        return label_id

    spec = sc_labels.ISSUE_TYPE_LABELS[name]
    response = yield (
        "post",
        f"{repo_url}/labels",
        {
            "headers": headers,
            "json": {
                "name": name,
                "color": spec["color"],
                "description": spec["description"],
            },
        },
    )
    response.raise_for_status()
    return response.json()["id"]


def _failure(error: Exception) -> str:
    """A short description of a failed request, for an issue comment."""
    if isinstance(error, httpx2.HTTPStatusError):
        return f"HTTP {error.response.status_code}"
    return type(error).__name__


def _record_user_profile(
    repo_url: str,
    headers: dict[str, str],
    number: int,
    claims: dict[str, typing.Any],
    name: str,
    exclude_claims: list[str],
) -> _Steps:
    """Record the requesting user's profile on the issue; return how.

    Attaches it as a YAML file. When Gitea refuses the attachment (e.g. a
    server whose '[attachment] ALLOWED_TYPES' lacks the name's extension),
    comments it on the issue instead, as a fenced YAML block; when Gitea
    refuses that too, the issue keeps no profile. Fields named in
    'exclude_claims' are dropped from the profile first. Returns a
    'ProfileRecord'.
    """
    claims = dict(claims)
    for claim in exclude_claims:
        claims.pop(claim, None)
    content = yaml.safe_dump(claims, sort_keys=False)
    try:
        response = yield (
            "post",
            f"{repo_url}/issues/{number}/assets",
            {
                "headers": headers,
                "params": {"name": name},
                "files": {
                    "attachment": (
                        name,
                        content.encode("utf-8"),
                        "application/x-yaml",
                    )
                },
            },
        )
        response.raise_for_status()
    except httpx2.HTTPError as error:
        attach_error = error
    else:
        return "attached"

    body = (
        f"The requester's profile (attaching it as `{name}` failed: "
        f"{_failure(attach_error)}):\n\n```yaml\n{content}```\n"
    )
    try:
        response = yield (
            "post",
            f"{repo_url}/issues/{number}/comments",
            {"headers": headers, "json": {"body": body}},
        )
        response.raise_for_status()
    except httpx2.HTTPError:
        return "missing"
    return "commented"


def _file_issue(
    *,
    host: str,
    token: str,
    owner: str,
    repo: str,
    profile_attachment_name: str,
    exclude_claims: list[str],
    claims: dict[str, typing.Any],
    title: str,
    body: str,
    request_type: str,
) -> _Steps:
    """Ensure the type label, file the issue, and record the user profile.

    Once the issue exists, recording the profile is best-effort (see
    '_record_user_profile'): the issue is returned however that goes.
    """
    repo_url = _repo_url(host, owner, repo)
    headers = _headers(token)

    label_id = yield from _ensure_label(repo_url, headers, request_type)
    data = yield from _post_issue(
        repo_url, headers, label_id, title, body, request_type
    )
    profile = yield from _record_user_profile(
        repo_url,
        headers,
        data["number"],
        claims,
        profile_attachment_name,
        exclude_claims,
    )
    return _created(data, profile)


def _repo_url(host: str, owner: str, repo: str) -> str:
    return f"{host.rstrip('/')}/api/v1/repos/{owner}/{repo}"


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"token {token}"}


def _post_issue(
    repo_url: str,
    headers: dict[str, str],
    label_id: int,
    title: str,
    body: str,
    request_type: str,
) -> _Steps:
    """File the issue with its type label; return Gitea's answer.

    Raises 'LabelNotApplied' when the issue was created without the label.
    """
    response = yield (
        "post",
        f"{repo_url}/issues",
        {
            "headers": headers,
            "json": {"title": title, "body": body, "labels": [label_id]},
        },
    )
    response.raise_for_status()
    data = response.json()

    applied = {label["name"] for label in data.get("labels", [])}
    if request_type not in applied:
        raise LabelNotApplied(request_type, data["number"], data["html_url"])
    return data


def _created(data: dict, profile: ProfileRecord) -> CreatedGiteaIssue:
    return CreatedGiteaIssue(
        number=data["number"],
        url=data["html_url"],
        title=data["title"],
        profile=profile,
    )


def _record_filed(
    log: audit.RoomRequestsAuditLog,
    created: CreatedGiteaIssue,
    request_type: str,
    exclude_claims: Iterable[str],
) -> None:
    log.issue_filed(
        number=created.number,
        request_type=request_type,
        profile=created.profile,
        excluded_claims=sorted(exclude_claims),
    )


def _drive_sync(client: httpx2.Client, steps: _Steps) -> typing.Any:
    """Run 'steps' to completion, issuing its requests via 'client'.

    An error raised by a request is thrown into 'steps' at the 'yield' that
    asked for it, so the step sees (and its frames appear in the traceback
    of) its own failure; 'steps' is closed however the drive ends.
    """
    with contextlib.closing(steps):
        try:
            method, url, kwargs = next(steps)
            while True:
                try:
                    response = getattr(client, method)(url, **kwargs)
                except Exception as exc:
                    method, url, kwargs = steps.throw(exc)
                else:
                    method, url, kwargs = steps.send(response)
        except StopIteration as stop:
            return stop.value


async def _drive_async(
    client: httpx2.AsyncClient, steps: _Steps
) -> typing.Any:
    """Run 'steps' to completion, awaiting its requests via 'client'.

    See '_drive_sync': request errors are thrown into 'steps', which is
    closed however the drive ends (including on cancellation).
    """
    with contextlib.closing(steps):
        try:
            method, url, kwargs = next(steps)
            while True:
                try:
                    response = await getattr(client, method)(url, **kwargs)
                except Exception as exc:
                    method, url, kwargs = steps.throw(exc)
                else:
                    method, url, kwargs = steps.send(response)
        except StopIteration as stop:
            return stop.value


def create_gitea_issue_sync(
    *,
    host: str,
    token: str,
    owner: str,
    repo: str,
    user: models.UserProfile | Mapping[str, typing.Any],
    title: str,
    body: str,
    request_type: str,
    profile_attachment_name: str = config.DEFAULT_PROFILE_ATTACHMENT_NAME,
    exclude_claims: Iterable[str] = (),
) -> CreatedGiteaIssue:
    """File a room request as a Gitea issue, outside any agent run.

    The synchronous counterpart of the 'create_gitea_issue' room tool, for
    callers (e.g. a room provisioner) with no pydantic-ai run context: the
    connection and profile settings the tool reads from its config, and the
    requesting user it reads from the run's dependencies, are passed in
    explicitly. The issue filed is the same one the tool would file.

    Args:
        host: the Gitea base URL, e.g. 'https://gitea.example.com'.
        token: a Gitea access token with Write access to the repository.
        owner: the tracking repository's owner.
        repo: the tracking repository's name.
        user: the requesting user's profile, or a mapping of their claims;
            attached to the issue as a YAML file (or, when Gitea refuses
            the attachment, commented on it).
        title: the issue title.
        body: the issue body (Markdown).
        request_type: 'new-room' or 'room-access'.
        profile_attachment_name: filename the profile is attached under.
        exclude_claims: claims dropped from the profile before attaching it.

    Returns:
        CreatedGiteaIssue: the 'number', 'url', and 'title' of the new issue,
            and how its 'profile' was recorded ('attached', 'commented' or
            'missing').

    Raises:
        UnknownRequestType: if 'request_type' is not a known issue-type label.
        LabelNotApplied: if the created issue did not receive its type label
            (typically the Gitea account lacks Write access to the repo).
    """
    if request_type not in sc_labels.ISSUE_TYPE_LABELS:
        raise UnknownRequestType(
            request_type,
            set(sc_labels.ISSUE_TYPE_LABELS),
        )

    if isinstance(user, models.UserProfile):
        claims = user.model_dump()
    else:
        claims = dict(user)

    steps = _file_issue(
        host=host,
        token=token,
        owner=owner,
        repo=repo,
        profile_attachment_name=profile_attachment_name,
        exclude_claims=list(exclude_claims),
        claims=claims,
        title=title,
        body=body,
        request_type=request_type,
    )
    log = audit.RoomRequestsAuditLog(
        claims=audit.audited_claims(claims, exclude_claims)
    )
    try:
        with httpx2.Client(
            verify=tls.httpx_verify(),
            timeout=sc_timeouts.HTTP_TIMEOUT,
        ) as client:
            created = _drive_sync(client, steps)
    except Exception as error:
        log.issue_filing_failed(
            request_type=request_type, reason=audit.reason(error)
        )
        raise
    _record_filed(log, created, request_type, exclude_claims)
    return created


async def create_gitea_issue(
    ctx: pydantic_ai.RunContext[agents.AgentDependencies],
    request: RequestDetails,
) -> CreatedGiteaIssue:
    """File a room request as a Gitea issue and return its number and link.

    The target repository is fixed by this room's configuration, so you do
    not choose it. Pass every detail you collected in 'request'; leave out
    what the user did not say. The requesting user's profile is attached to
    the issue, so you need not record who they are.

    Report the returned issue number and URL back to the user. If the
    returned 'profile' is 'missing', also tell them the issue does not
    record who they are, so an administrator may ask. When filing fails,
    the failure says whether the issue exists, and what to tell the user.

    Args:
        request: a new-room request, or a request for access to an existing
            private room.

    Returns:
        CreatedGiteaIssue: the 'number', 'url', and 'title' of the new issue,
            and how its 'profile' was recorded ('attached', 'commented' or
            'missing').

    Raises:
        IssueNotFiled: if no issue was filed (including for a run with no
            user profile attached).
        IssueFiledWithoutLabel: if the issue was filed without its type
            label (typically the Gitea account lacks Write access).
        IssueMaybeFiled: if Gitea gave no usable answer to the filing itself.
    """
    title, body, request_type = request.title, request.body, request.kind
    deps = ctx.deps
    if deps.user is None:
        raise IssueNotFiled(AnonymousUser(), title, body)

    tool_config = deps.tool_configs[config.CGI_TOOL_KIND]
    claims = deps.user.model_dump()
    log = audit.RoomRequestsAuditLog(
        claims=audit.audited_claims(claims, tool_config.exclude_claims),
        room_id=deps.room_id,
        thread_id=deps.thread_id,
        run_id=deps.run_id,
    )
    repo_url = _repo_url(tool_config.host, tool_config.owner, tool_config.repo)
    headers = _headers(tool_config.token)

    # The phases are driven one at a time: which one failed decides whether
    # the issue exists.
    posting = False
    try:
        async with httpx2.AsyncClient(
            verify=tls.httpx_verify(),
            timeout=sc_timeouts.HTTP_TIMEOUT,
        ) as client:
            label_id = await _drive_async(
                client, _ensure_label(repo_url, headers, request_type)
            )
            posting = True
            data = await _drive_async(
                client,
                _post_issue(
                    repo_url, headers, label_id, title, body, request_type
                ),
            )
            profile = await _drive_async(
                client,
                _record_user_profile(
                    repo_url,
                    headers,
                    data["number"],
                    claims,
                    tool_config.profile_attachment_name,
                    tool_config.exclude_claims,
                ),
            )
            created = _created(data, profile)
    except Exception as error:
        log.issue_filing_failed(
            request_type=request_type, reason=audit.reason(error)
        )
        if isinstance(error, LabelNotApplied):
            raise IssueFiledWithoutLabel(error) from error
        if isinstance(error, _UPSTREAM_ERRORS):
            refused = (
                isinstance(error, httpx2.HTTPStatusError)
                and error.response.status_code < 500
            )
            if refused or not posting:
                raise IssueNotFiled(error, title, body) from error
            else:  # 50x => maybe
                raise IssueMaybeFiled(error) from error
        raise
    _record_filed(log, created, request_type, tool_config.exclude_claims)
    return created
