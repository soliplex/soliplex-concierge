"""An A2UI form for a room request, shown by the 'about_soliplex' room.

The form has one field per field of the request model. Submitting it sends
the request, as 'create_gitea_issue' takes it, in the action's context.
"""

import typing

import pydantic
import pydantic_ai
import soliplex_a2ui
from soliplex_a2ui import capability as a2ui_capability

from soliplex_concierge.tools import gitea

RequestKind = typing.Literal["new-room", "room-access"]

MODELS: dict[str, type[pydantic.BaseModel]] = {
    "new-room": gitea.NewRoomRequest,
    "room-access": gitea.RoomAccessRequest,
}
HEADINGS = {
    "new-room": "Request a new room",
    "room-access": "Request access to a room",
}
# The models' field descriptions are written for the agent, these for the user.
LABELS = {
    "name": "Room name",
    "purpose": "Purpose",
    "knowledge_sources": "Documents or knowledge sources",
    "access": "Who should have access",
    "tools_and_skills": "Tools or skills",
    "room": "Room",
    "justification": "Why you need access",
    "notes": "Notes for the administrator",
}
LONG_TEXT = {"purpose", "justification"}


class UnknownFields(pydantic_ai.ModelRetry):
    def __init__(self, kind: str, unknown: list[str], fields: list[str]):
        super().__init__(
            f"Unknown fields {unknown}: a {kind} request has the fields "
            f"{fields}."
        )


def _required(name: str, label: str) -> dict[str, typing.Any]:
    return {
        "condition": {
            "@call": "required",
            "args": {"value": {"@path": f"/{name}"}},
        },
        "message": f"{label} is required.",
    }


def form_operations(
    surface_id: str, kind: RequestKind, values: dict[str, str]
) -> list[dict[str, typing.Any]]:
    """The A2UI messages showing the request form, pre-filled with 'values'"""
    model = MODELS[kind]
    fields = {n: f for n, f in model.model_fields.items() if n != "kind"}
    unknown = sorted(set(values) - set(fields))
    if unknown:
        raise UnknownFields(kind, unknown, list(fields))

    checks = [
        _required(name, LABELS[name])
        for name, field in fields.items()
        if field.is_required()
    ]
    inputs = [
        {
            "id": f"{name}_field",
            "component": "TextField",
            "label": LABELS[name],
            "value": {"@path": f"/{name}"},
            **({"variant": "longText"} if name in LONG_TEXT else {}),
            **(
                {"checks": [_required(name, LABELS[name])]}
                if field.is_required()
                else {}
            ),
        }
        for name, field in fields.items()
    ]
    components = [
        {"id": "root", "component": "Card", "child": "form"},
        {
            "id": "form",
            "component": "Column",
            "children": [
                "heading",
                *(i["id"] for i in inputs),
                "submit",
            ],
        },
        {
            "id": "heading",
            "component": "Text",
            "text": HEADINGS[kind],
        },
        *inputs,
        {
            "id": "submit",
            "component": "Button",
            "child": "submit_label",
            "variant": "primary",
            "checks": checks,
            "action": {
                "event": {
                    "name": kind,
                    "context": {
                        "kind": kind,
                        **{n: {"@path": f"/{n}"} for n in fields},
                    },
                },
            },
        },
        {"id": "submit_label", "component": "Text", "text": "Submit"},
    ]
    data = {name: values.get(name, "") for name in fields}
    return a2ui_capability.surface_operations(surface_id, components, data)


async def room_request_form(
    ctx: pydantic_ai.RunContext,
    kind: RequestKind,
    values: dict[str, str] | None = None,
) -> pydantic_ai.ToolReturn:
    """Show the user a form for a room request, pre-filled with 'values'

    'values' maps the request's field names to what the user has said.
    """
    tool_call_id = ctx.tool_call_id or "unknown"
    operations = form_operations(
        f"room_request_{tool_call_id}", kind, values or {}
    )
    return pydantic_ai.ToolReturn(
        return_value=(
            f"Showed the user a {kind} request form. The submitted request "
            "arrives as an 'A2UI user action' message whose 'context' is "
            "the request for 'create_gitea_issue'."
        ),
        metadata=[soliplex_a2ui.surface_event(tool_call_id, operations)],
    )
