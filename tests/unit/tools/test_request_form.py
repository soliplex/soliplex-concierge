from unittest import mock

import pydantic
import pydantic_ai
import pytest
import soliplex_a2ui
from soliplex_a2ui import validation

from soliplex_concierge.tools import gitea
from soliplex_concierge.tools import request_form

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

KINDS = pytest.mark.parametrize(
    "kind, model",
    [
        ("new-room", gitea.NewRoomRequest),
        ("room-access", gitea.RoomAccessRequest),
    ],
)


def _components(operations):
    return {
        c["id"]: c
        for o in operations
        if "updateComponents" in o
        for c in o["updateComponents"]["components"]
    }


def _data(operations):
    return next(
        o["updateDataModel"]["value"]
        for o in operations
        if "updateDataModel" in o
    )


def _fields(operations):
    components = _components(operations)
    column = components[components["root"]["child"]]
    return [
        components[child]
        for child in column["children"]
        if components[child]["component"] == "TextField"
    ]


def _button(operations):
    return next(
        c
        for c in _components(operations).values()
        if c["component"] == "Button"
    )


def _required_paths(component):
    return {
        check["condition"]["args"]["value"]["@path"]
        for check in component.get("checks", [])
        if check["condition"]["@call"] == "required"
    }


def _required(model):
    return {
        f"/{name}"
        for name, field in model.model_fields.items()
        if field.is_required() and name != "kind"
    }


@KINDS
def test_form_passes_validation(kind, model):
    operations = request_form.form_operations("s", kind, {})

    assert validation.validation_errors(operations) == []


@KINDS
def test_form_has_a_field_per_request_field(kind, model):
    operations = request_form.form_operations("s", kind, {})

    fields = _fields(operations)

    names = [name for name in model.model_fields if name != "kind"]
    assert [f["value"] for f in fields] == [{"@path": f"/{n}"} for n in names]
    assert [f["label"] for f in fields] == [LABELS[n] for n in names]
    assert _data(operations) == dict.fromkeys(names, "")


def test_form_prefills_values():
    operations = request_form.form_operations(
        "s", "room-access", {"room": "finance"}
    )

    assert _data(operations) == {
        "room": "finance",
        "justification": "",
        "notes": "",
    }


@pytest.mark.parametrize(
    "kind, long_text",
    [("new-room", "/purpose"), ("room-access", "/justification")],
)
def test_form_explanation_takes_long_text(kind, long_text):
    fields = _fields(request_form.form_operations("s", kind, {}))

    assert [f["value"]["@path"] for f in fields if "variant" in f] == [
        long_text
    ]
    assert all(f.get("variant", "longText") == "longText" for f in fields)


@KINDS
def test_form_requires_the_required_fields(kind, model):
    operations = request_form.form_operations("s", kind, {})

    on_fields = set().union(*map(_required_paths, _fields(operations)))
    assert on_fields == _required(model)
    assert _required_paths(_button(operations)) == _required(model)


@KINDS
def test_form_action_context_is_the_request(kind, model):
    values = {
        name: f"{name} value"
        for name in model.model_fields
        if name not in ("kind", "notes")
    }
    operations = request_form.form_operations("s", kind, values)
    data = _data(operations)

    event = _button(operations)["action"]["event"]
    context = {
        key: data[value["@path"].lstrip("/")]
        if isinstance(value, dict)
        else value
        for key, value in event["context"].items()
    }

    assert event["name"] == kind
    request = pydantic.TypeAdapter(gitea.RequestDetails).validate_python(
        context
    )
    assert request == model(kind=kind, **values, notes="")


def test_form_rejects_unknown_values():
    with pytest.raises(pydantic_ai.ModelRetry, match="justification"):
        request_form.form_operations("s", "room-access", {"why": "x"})


@pytest.mark.anyio
async def test_room_request_form_shows_the_form():
    ctx = mock.Mock(tool_call_id="call_1")

    result = await request_form.room_request_form(
        ctx, "new-room", {"name": "Q3"}
    )

    [event] = result.metadata
    assert event.message_id == "a2ui-surface-call_1"
    assert event.activity_type == soliplex_a2ui.ACTIVITY_TYPE
    assert event.content[soliplex_a2ui.OPERATIONS_KEY] == (
        request_form.form_operations(
            "room_request_call_1", "new-room", {"name": "Q3"}
        )
    )
    assert "A2UI user action" in str(result.return_value)


@pytest.mark.anyio
async def test_room_request_form_without_values():
    ctx = mock.Mock(tool_call_id="call_1")

    result = await request_form.room_request_form(ctx, "room-access")

    [event] = result.metadata
    assert _data(event.content[soliplex_a2ui.OPERATIONS_KEY])["room"] == ""


@KINDS
def test_form_check_messages_name_the_field(kind, model):
    button = _button(request_form.form_operations("s", kind, {}))

    assert [check["message"] for check in button["checks"]] == [
        f"{LABELS[name]} is required."
        for name, field in model.model_fields.items()
        if field.is_required() and name != "kind"
    ]
