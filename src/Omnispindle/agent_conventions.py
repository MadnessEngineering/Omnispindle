"""
The two todo fields a human writes back to an agent, explained once.

Every transport hands an agent its tool descriptions from its own table: the
remote JSON-RPC server from mcp_handler.TOOL_SCHEMAS + documentation_manager,
the stdio server from pydantic Field descriptions + documentation_manager. The
guidance for `choices` lived only in tools.py docstrings, which no client
reads, so each transport explained the question format its own way (the
remote add_todo schema did not list `choices` at all). Each of those tables
reads its words from here, so they can't disagree again.

- choices: questions an agent could not decide alone, answered by a person in
  Inventorium. Shape mirrors tools._normalize_choices and Inventorium's
  src/utils/todoChoices.js.
- metadata.review_notes: what a reviewer said when they ruled on a todo in
  review. Written by Inventorium's review card (src/utils/reviewNotes.js);
  agents read them.
"""

# The `choices` parameter itself: short, it sits in every add_todo schema.
CHOICES_PARAM = (
    "Questions you can't decide alone, answered by a person in Inventorium: "
    "[{id:'q1', q:'the question', options:[{id:'a', label, detail?}], recommended:'a'}]. "
    "Leave 'answer' out: that is how unanswered is spelled. Always set 'recommended' "
    "and carry on with it rather than wait; at most two per todo."
)

# For the full docs of tools that read or write choices.
CHOICES_GUIDE = """Open questions (top-level `choices`, one entry per question):
  {id, q, options: [{id, label, detail?}], recommended, answer?, answered_by?, answered_at?, note?, noted_by?, noted_at?}
- Open until `answer` holds an option id (or free text). Answered: act on the answer.
  Open with `recommended`: proceed on the recommendation; the entry records what you assumed.
- `note` is a person's reasoning beside a question ("b, but only until the vendor replies").
  It is NOT an answer: a question with a note and no answer is still open.
- choices is replaced whole on write: get_todo first, send the entire array back with
  your change, carry every answer and note through untouched, never clear one you didn't write.
- Brief list rows drop the array and carry `open_questions: N`; get_todo has the rest."""

# For the full docs of tools an agent reads a todo with, or hands one to review with.
REVIEW_NOTES_GUIDE = """Review notes (`metadata.review_notes`, oldest first), written by the person who
ruled on the todo in review: [{verdict, status, text, by, at}].
- verdict 'changes' set the todo to blocked, 'returned' set it back to in_progress,
  'approved' completed it. The newest note says what to fix: read it before resuming.
- A reviewer writes these in Inventorium; agents only read them.
- Brief list rows carry the newest one as `last_review: {verdict, text, at}`."""

# One line for the short doc levels.
CHOICES_LINE = "choices = open questions for a person (always set 'recommended')."
REVIEW_NOTES_LINE = "metadata.review_notes = what a reviewer said; the newest says why it came back."
