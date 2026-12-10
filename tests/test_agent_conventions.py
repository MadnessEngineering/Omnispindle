"""The words an agent reads about choices and review notes come from one place.

agent_conventions holds them; the remote schema, the stdio Field and every doc
level read from it, so the two transports can't explain the question format
two ways again (the remote add_todo schema had no `choices` at all).
"""
import pathlib

from Omnispindle.agent_conventions import (
    CHOICES_PARAM, CHOICES_GUIDE, REVIEW_NOTES_GUIDE, CHOICES_LINE, REVIEW_NOTES_LINE,
)
from Omnispindle.documentation_manager import DocumentationManager
from Omnispindle.mcp_handler import TOOL_SCHEMAS
from Omnispindle.response_shaping import compact_todo, apply_todo_list_diet
from Omnispindle.api_tools import _convert_api_todo_to_mcp_format

SRC = pathlib.Path(__file__).resolve().parent.parent / "src" / "Omnispindle"


def _doc(tool, loadout):
    return DocumentationManager(loadout=loadout).get_tool_documentation(tool)


def test_remote_add_todo_schema_describes_choices_with_the_shared_words():
    prop = TOOL_SCHEMAS["add_todo"]["inputSchema"]["properties"]["choices"]
    assert prop["description"] == CHOICES_PARAM
    assert prop["type"] == "array"


def test_stdio_add_todo_field_uses_the_shared_words():
    source = (SRC / "stdio_server.py").read_text()
    assert "Field(description=CHOICES_PARAM)" in source


def test_every_doc_level_that_reads_a_todo_names_both_fields():
    for loadout in ("basic", "admin"):
        doc = _doc("get_todo", loadout)
        assert CHOICES_LINE in doc and REVIEW_NOTES_LINE in doc, loadout
    full = _doc("get_todo", "full")
    assert CHOICES_GUIDE in full and REVIEW_NOTES_GUIDE in full


def test_writers_and_completers_get_their_half():
    assert CHOICES_GUIDE in _doc("add_todo", "full")
    assert CHOICES_GUIDE in _doc("update_todo", "full")
    assert "replaced whole" in _doc("update_todo", "basic")
    assert REVIEW_NOTES_GUIDE in _doc("complete_todo", "full")
    assert REVIEW_NOTES_LINE in _doc("complete_todo", "basic")


NOTES = [
    {"verdict": "changes", "status": "blocked", "text": "first pass", "by": "dan", "at": "2026-12-09T10:00:00Z"},
    {"verdict": "returned", "status": "in_progress", "text": "  Missing\nthe undo  ", "by": "dan", "at": "2026-12-10T10:00:00Z"},
    {"verdict": "approved", "text": "   "},
]


def test_brief_row_carries_the_newest_review_note():
    todo = {"id": "t1", "description": "x", "metadata": {"review_notes": NOTES, "files": ["a.py"]}}
    out = compact_todo(todo, brief=True)
    assert out["last_review"] == {"verdict": "returned", "text": "Missing the undo", "at": "2026-12-10T10:00:00Z"}
    assert "review_notes" not in out.get("metadata", {})


def test_full_read_keeps_the_notes_and_adds_nothing():
    todo = {"id": "t1", "description": "x", "metadata": {"review_notes": NOTES}}
    out = compact_todo(todo)
    assert out["metadata"]["review_notes"] == NOTES
    assert "last_review" not in out


def test_a_long_note_is_clipped_in_a_brief_row():
    todo = {"id": "t1", "metadata": {"review_notes": [{"verdict": "changes", "text": "w " * 300}]}}
    assert len(compact_todo(todo, brief=True)["last_review"]["text"]) == 200


def test_slim_list_rows_carry_it_too():
    fat = "n" * 5000
    items = [
        {"id": "t1", "description": "a", "notes": fat, "metadata": {"review_notes": NOTES}},
        {"id": "t2", "description": "b", "notes": fat},
    ]
    out, diet = apply_todo_list_diet(items)
    assert diet == "brief"
    assert out[0]["last_review"]["verdict"] == "returned"
    assert "last_review" not in out[1]


def test_api_mode_conversion_keeps_choices():
    choices = [{"id": "q1", "q": "A or B?", "options": [{"id": "a", "label": "A"}], "recommended": "a"}]
    out = _convert_api_todo_to_mcp_format({"id": "t1", "choices": choices, "metadata": {}})
    assert out["choices"] == choices
