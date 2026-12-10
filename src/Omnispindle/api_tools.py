"""
API-based tools for Omnispindle MCP server.
Replaces direct database operations with HTTP API calls to madnessinteractive.cc/api
"""
import json
import re
import uuid
import logging
from typing import Union, List, Dict, Optional, Any
from datetime import datetime, timezone

from .api_client import MadnessAPIClient, APIResponse, get_default_client, get_cached_client, loopback_api_url
from .context import Context
from .utils import create_response
from .response_shaping import (
    apply_response_diet,
    apply_todo_list_diet,
    compact_todo_list,
    meaningful_tokens,
    strip_empty_fields,
)
from .schemas.todo_metadata_schema import normalize_priority

logger = logging.getLogger(__name__)

# Project validation - will be fetched from API
FALLBACK_VALID_PROJECTS = [
    "madness_interactive", "regressiontestkit", "omnispindle",
    "todomill_projectorium", "swarmonomicon", "hammerspoon",
    "lab_management", "cogwyrm", "docker_implementation",
    "documentation", "eventghost-rust", "hammerghost",
    "quality_assurance", "spindlewrit", "inventorium"
]

def _get_auth_from_context(ctx: Optional[Context]) -> tuple[Optional[str], Optional[str]]:
    """Extract authentication tokens from context"""
    auth_token = None
    api_key = None
    
    if ctx and ctx.user:
        # Try to extract JWT token from user context
        auth_token = ctx.user.get("access_token")
        # Or API key if provided
        api_key = ctx.user.get("api_key")

    # The remote JSON-RPC route verifies the caller but keeps the raw credential off `user` (it is
    # handed to loggers); it travels on ctx.credential. Without this every api_tools tool (sessions,
    # world) failed "Authentication required" for an API-key connection.
    credential = getattr(ctx, "credential", None) if ctx else None
    if credential and not auth_token and not api_key:
        if credential.startswith("omni_"):
            api_key = credential
        else:
            auth_token = credential

    return auth_token, api_key

def _require_api_auth(ctx: Optional[Context]) -> tuple[Optional[str], Optional[str]]:
    """Ensure API-backed tools have credentials."""
    auth_token, api_key = _get_auth_from_context(ctx)
    if not auth_token and not api_key:
        raise RuntimeError("Authentication required. Configure AUTH0_TOKEN or MCP_API_KEY for Omnispindle MCP tools.")
    return auth_token, api_key

def _convert_api_todo_to_mcp_format(api_todo: dict) -> dict:
    """
    Convert API todo format to MCP format for backward compatibility
    """
    # API uses different field names than our MCP tools expect
    mcp_todo = {
        "id": api_todo.get("id"),
        "description": api_todo.get("description"),
        "project": api_todo.get("project"),
        "priority": api_todo.get("priority", "Medium"),
        "status": api_todo.get("status", "pending"),
        "created_at": api_todo.get("created_at"),
        "metadata": api_todo.get("metadata", {})
    }
    
    # Handle completion data
    if api_todo.get("completed_at"):
        mcp_todo["completed_at"] = api_todo["completed_at"]
    if api_todo.get("duration"):
        mcp_todo["duration"] = api_todo["duration"]
    if api_todo.get("duration_sec"):
        mcp_todo["duration_sec"] = api_todo["duration_sec"]
    
    # Handle completion comment from metadata
    if api_todo.get("completion_comment"):
        mcp_todo["metadata"]["completion_comment"] = api_todo["completion_comment"]

    # Open questions are a top-level field (agent_conventions.CHOICES_GUIDE); without
    # this an API-mode agent never saw a question a person had answered.
    if isinstance(api_todo.get("choices"), list) and api_todo["choices"]:
        mcp_todo["choices"] = api_todo["choices"]

    # Carry the backend's scope tag through ('personal'|'shared'|'team:<slug>') so
    # an 'all' query still tells the caller which scope each row came from.
    if api_todo.get("_scope"):
        mcp_todo["_scope"] = api_todo["_scope"]

    return mcp_todo

def _handle_api_response(api_response: APIResponse) -> str:
    """
    Convert API response to MCP tool response format
    """
    if not api_response.success:
        return create_response(False, message=api_response.error or "API request failed")
    
    return create_response(True, api_response.data)

async def add_todo(description: str, project: str, priority: str = "Medium",
                  target_agent: str = "user", notes: str = "", ticket: str = "",
                  metadata: Optional[Dict[str, Any]] = None, scope: Optional[str] = None,
                  ctx: Optional[Context] = None) -> str:
    """
    Creates a task in the specified project with the given priority and target agent.

    Args:
        description: Task description
        project: Project name
        priority: Priority level (default: "Medium")
        target_agent: Who should work on this (default: "user")
        notes: User-facing notes/context (default: "")
        ticket: External ticket reference (default: "")
        metadata: Optional structured metadata. Always include 'files': ['path/to/main/file']
            so SwarmDesk can link this todo to its source node in the 3D view.
            Example: {"files": ["src/components/Dashboard.js"], "tags": ["bug", "ui"]}
        scope: Where to create it (default 'personal'). 'shared'/'team:<slug>' routes
            the write through the backend's membership gate (viewer role refused).
        ctx: Context with user information

    Returns a compact representation of the created todo with an ID for reference.
    """
    try:
        logger.info(f"🐛 add_todo called with metadata: {metadata}")
        # Canonicalize priority so AI-supplied 'low'/'LOW'/synonyms don't read as Medium downstream.
        priority = normalize_priority(priority)
        auth_token, api_key = _get_auth_from_context(ctx)

        # Add target_agent to metadata if provided
        if not metadata:
            metadata = {}
        if target_agent and target_agent != "user":
            metadata["target_agent"] = target_agent

        logger.info(f"🐛 add_todo sending to API with metadata: {metadata}, scope={scope}")

        client = await get_cached_client(auth_token=auth_token, api_key=api_key)
        api_response = await client.create_todo(
            description=description,
            project=project,
            priority=priority,
            metadata=metadata,
            scope=scope
        )
        
        if not api_response.success:
            return create_response(False, message=api_response.error or "Failed to create todo")
        
        # Extract todo from API response
        api_data = api_response.data
        if isinstance(api_data, dict) and 'todo' in api_data:
            todo_data = api_data['todo']
        elif isinstance(api_data, dict) and 'data' in api_data:
            todo_data = api_data['data']
        else:
            todo_data = api_data
        
        # Convert to MCP format
        mcp_todo = _convert_api_todo_to_mcp_format(todo_data)

        # Return enriched response with agent context
        return json.dumps({
            "id": mcp_todo["id"],
            "project": mcp_todo.get("project", project),
            "priority": mcp_todo.get("priority", priority),
            "target_agent": target_agent,
            "created_at": mcp_todo.get("created_at"),
        })
        
    except Exception as e:
        logger.error(f"Failed to create todo via API: {str(e)}")
        return create_response(False, message=f"API error: {str(e)}")

async def query_todos(filter: Optional[Dict[str, Any]] = None, projection: Optional[Dict[str, Any]] = None,
                     limit: int = 100, brief: Optional[bool] = None, scope: Optional[str] = None, ctx: Optional[Context] = None) -> str:
    """
    Query todos with flexible filtering options from API.

    scope ('all'|'personal'|'shared'|'team:<slug>') forwards to the backend, which
    membership-gates it and tags each row with its _scope. brief=None (default)
    auto-sizes the response — see apply_todo_list_diet.
    """
    try:
        auth_token, api_key = _get_auth_from_context(ctx)
        
        # Convert MongoDB-style filter to API query parameters
        project = None
        status = None
        priority = None
        
        if filter:
            project = filter.get("project")
            status = filter.get("status")
            priority = filter.get("priority")
            # Convert MongoDB $in operator to comma-separated string for API
            if isinstance(status, dict) and "$in" in status:
                status = ",".join(status["$in"])

        client = await get_cached_client(auth_token=auth_token, api_key=api_key)
        api_response = await client.get_todos(
            project=project,
            status=status,
            priority=priority,
            limit=limit,
            scope=scope
        )
        
        if not api_response.success:
            return create_response(False, message=api_response.error or "Failed to query todos")
        
        # Extract todos from API response
        api_data = api_response.data
        if isinstance(api_data, dict) and 'todos' in api_data:
            todos_list = api_data['todos']
        else:
            todos_list = api_data if isinstance(api_data, list) else []
        
        # Convert each todo to MCP format
        mcp_todos = [_convert_api_todo_to_mcp_format(todo) for todo in todos_list]

        if brief is None:
            mcp_todos, diet = apply_todo_list_diet(mcp_todos)
        else:
            mcp_todos = compact_todo_list(mcp_todos, brief=brief)
            diet = "brief" if brief else "full"

        return json.dumps({"items": mcp_todos, "count": len(mcp_todos), "diet": diet})
        
    except Exception as e:
        logger.error(f"Failed to query todos via API: {str(e)}")
        return create_response(False, message=f"API error: {str(e)}")

async def _resolve_todo_id_api(todo_id: str, client: "MadnessAPIClient") -> Optional[str]:
    """Pass the todo ID through as-is. Full UUIDs only — short-id prefixes removed
    (numeric-looking short ids overflowed to float inf before validation)."""
    return str(todo_id) if todo_id is not None else None


async def update_todo(todo_id: str, updates: dict, scope: Optional[str] = None, ctx: Optional[Context] = None) -> str:
    """
    Update a todo with the provided changes. scope ('team:<slug>'/'shared') targets
    the todo in that membership-gated scope via the backend.
    """
    # Completion must go through complete_todo — not update_todo
    if updates.get("status", "").lower() == "completed":
        return create_response(
            False,
            message=(
                f"Use complete_todo to complete a todo — not update_todo.\n\n"
                f"Why: complete_todo records git context (branch & commit at completion), "
                f"calculates duration, stores a completion comment in metadata, and writes a "
                f"proper audit log entry. Bypassing it via update_todo loses all of that.\n\n"
                f"Correct call:\n"
                f"  complete_todo(todo_id=\"{todo_id}\", comment=\"what you finished and why\")\n\n"
                f"The comment parameter is optional but strongly encouraged — it is the only "
                f"place to capture what was actually accomplished."
            ),
        )

    try:
        auth_token, api_key = _get_auth_from_context(ctx)

        client = await get_cached_client(auth_token=auth_token, api_key=api_key)
        todo_id = await _resolve_todo_id_api(todo_id, client) or todo_id
        api_response = await client.update_todo(todo_id, updates, scope=scope)
        
        if not api_response.success:
            return create_response(False, message=api_response.error or f"Failed to update todo {todo_id}")

        return json.dumps({"id": todo_id})
        
    except Exception as e:
        logger.error(f"Failed to update todo via API: {str(e)}")
        return create_response(False, message=f"API error: {str(e)}")

async def delete_todo(todo_id: str, scope: Optional[str] = None, ctx: Optional[Context] = None) -> str:
    """
    Delete a todo item by its ID. scope ('team:<slug>'/'shared') targets the todo
    in that membership-gated scope via the backend.
    """
    try:
        auth_token, api_key = _get_auth_from_context(ctx)

        client = await get_cached_client(auth_token=auth_token, api_key=api_key)
        todo_id = await _resolve_todo_id_api(todo_id, client) or todo_id
        api_response = await client.delete_todo(todo_id, scope=scope)
        
        if not api_response.success:
            return create_response(False, message=api_response.error or f"Failed to delete todo {todo_id}")

        return json.dumps({"id": todo_id})
        
    except Exception as e:
        logger.error(f"Failed to delete todo via API: {str(e)}")
        return create_response(False, message=f"API error: {str(e)}")

async def get_todo(todo_id: str, scope: Optional[str] = None, ctx: Optional[Context] = None) -> str:
    """
    Get a specific todo item by its ID. scope ('team:<slug>'/'shared') reads the
    todo from that membership-gated scope via the backend.
    """
    try:
        auth_token, api_key = _get_auth_from_context(ctx)

        client = await get_cached_client(auth_token=auth_token, api_key=api_key)
        todo_id = await _resolve_todo_id_api(todo_id, client) or todo_id
        api_response = await client.get_todo(todo_id, scope=scope)
        
        if not api_response.success:
            return create_response(False, message=api_response.error or f"Todo with ID {todo_id} not found.")

        # Convert to MCP format and strip empty fields
        mcp_todo = _convert_api_todo_to_mcp_format(api_response.data)
        # Remove MongoDB _id if present
        if '_id' in mcp_todo:
            del mcp_todo['_id']
        return json.dumps(strip_empty_fields(mcp_todo))
        
    except Exception as e:
        logger.error(f"Failed to get todo via API: {str(e)}")
        return create_response(False, message=f"API error: {str(e)}")

async def complete_todo(todo_id: str, comment: Optional[str] = None, scope: Optional[str] = None, ctx: Optional[Context] = None) -> str:
    """
    Mark a todo as completed. scope ('team:<slug>'/'shared') targets the todo in
    that membership-gated scope via the backend.
    """
    try:
        auth_token, api_key = _get_auth_from_context(ctx)

        client = await get_cached_client(auth_token=auth_token, api_key=api_key)
        todo_id = await _resolve_todo_id_api(todo_id, client) or todo_id
        api_response = await client.complete_todo(todo_id, comment, scope=scope)
        
        if not api_response.success:
            return create_response(False, message=api_response.error or f"Failed to complete todo {todo_id}")

        return json.dumps({"id": todo_id})
        
    except Exception as e:
        logger.error(f"Failed to complete todo via API: {str(e)}")
        return create_response(False, message=f"API error: {str(e)}")

async def list_todos_by_status(status: str, limit: int = 100, scope: Optional[str] = None, ctx: Optional[Context] = None) -> str:
    """
    List todos filtered by their status. scope forwards to the backend (see query_todos).
    """
    if status.lower() not in ['pending', 'completed', 'review']:
        return create_response(False, message="Invalid status. Must be one of 'pending', 'completed', 'review'.")

    return await query_todos(filter={"status": status.lower()}, limit=limit, scope=scope, ctx=ctx)

async def search_todos(query: str, fields: Optional[list] = None, limit: int = 20,
                       brief: Optional[bool] = None, scope: Optional[str] = None, ctx: Optional[Context] = None) -> str:
    """
    Search todos with text search capabilities.

    The API has no text-search endpoint yet, so this pulls a candidate pool and
    filters client-side, mirroring the local implementation's two-pass shape:
    strict AND-match on meaningful tokens first, fuzzy OR ranked by token
    density only when strict comes back empty.

    scope (default 'all'): forwarded to the backend so the candidate pool spans
    personal + shared + your teams (each row _scope-tagged and preserved through
    the client-side filter), matching the local search. Narrow with 'personal' /
    'shared' / 'team:<slug>'. Without this the pool was personal-only, so a fuzzy
    match never saw shared or team todos.

    brief=None (default) auto-sizes the response — see apply_response_diet.
    """
    try:
        auth_token, api_key = _get_auth_from_context(ctx)

        client = await get_cached_client(auth_token=auth_token, api_key=api_key)
        # Filtering happens client-side, so the fetch pool has to be much larger
        # than `limit` or the search only ever sees the newest `limit` todos.
        pool = min(max(limit * 10, 200), 500)
        api_response = await client.get_todos(limit=pool, scope=scope or "all")

        if not api_response.success:
            return create_response(False, message=api_response.error or "Failed to search todos")

        # Extract todos from API response
        api_data = api_response.data
        if isinstance(api_data, dict) and 'todos' in api_data:
            todos_list = api_data['todos']
        else:
            todos_list = api_data if isinstance(api_data, list) else []

        if fields is None:
            fields = ["description", "project"]

        tokens = [t.lower() for t in meaningful_tokens(query)]

        def field_text(todo):
            return " ".join(str(todo.get(f, "")) for f in fields).lower()

        # Pass 1 — strict AND: every token must appear somewhere in the fields
        matched = [t for t in todos_list if all(tok in field_text(t) for tok in tokens)]
        search_mode = "strict"

        # Pass 2 — fuzzy OR, ranked by how many tokens hit
        if not matched and tokens:
            scored = [(sum(1 for tok in tokens if tok in field_text(t)), t) for t in todos_list]
            matched = [t for score, t in sorted(scored, key=lambda p: p[0], reverse=True) if score]
            search_mode = "fuzzy_or"

        # _convert_api_todo_to_mcp_format drops notes (it feeds list endpoints
        # that have no brief control). Search carries them so results match the
        # local implementation — the diet below is what keeps them in budget.
        items = []
        for raw in matched[:limit]:
            item = _convert_api_todo_to_mcp_format(raw)
            if raw.get("notes"):
                item["notes"] = raw["notes"]
            items.append(item)

        if brief is None:
            items, diet = apply_response_diet(items, query)
        else:
            items = compact_todo_list(items, brief=brief)
            diet = "brief" if brief else "full"

        return json.dumps({
            "items": items,
            "count": len(items),
            "search_mode": search_mode,
            "diet": diet,
        })

    except Exception as e:
        logger.error(f"Failed to search todos via API: {str(e)}")
        return create_response(False, message=f"API error: {str(e)}")

async def list_project_todos(project: str, limit: int = 5, scope: Optional[str] = None, ctx: Optional[Context] = None) -> str:
    """
    List recent active todos for a specific project. scope forwards to the backend.
    """
    return await query_todos(
        filter={"project": project.lower(), "status": {"$in": ["pending", "in_progress"]}},
        limit=limit,
        scope=scope,
        ctx=ctx
    )

async def list_projects(include_details: Union[bool, str] = False, madness_root: str = "/Users/d.edens/lab/madness_interactive", ctx: Optional[Context] = None) -> str:
    """
    List all valid projects from the API.
    """
    try:
        auth_token, api_key = _get_auth_from_context(ctx)
        
        client = await get_cached_client(auth_token=auth_token, api_key=api_key)
        api_response = await client.get_projects()
        
        if not api_response.success:
            # Fallback to hardcoded projects if API fails
            logger.warning(f"API projects fetch failed, using fallback: {api_response.error}")
            return create_response(True, {"projects": FALLBACK_VALID_PROJECTS})
        
        # Extract projects from API response
        api_data = api_response.data
        if isinstance(api_data, dict) and 'projects' in api_data:
            projects_list = api_data['projects']
            # Extract just the project names for compatibility
            project_names = [proj.get('id', proj.get('name', '')) for proj in projects_list]
            return create_response(True, {"projects": project_names})
        else:
            return create_response(True, {"projects": FALLBACK_VALID_PROJECTS})
        
    except Exception as e:
        logger.error(f"Failed to get projects via API: {str(e)}")
        # Fallback to hardcoded projects
        return create_response(True, {"projects": FALLBACK_VALID_PROJECTS})

async def inventorium_sessions_list(project: Optional[str] = None, limit: int = 50, ctx: Optional[Context] = None) -> str:
    """List chat sessions scoped to the authenticated user."""
    try:
        auth_token, api_key = _require_api_auth(ctx)
        client = await get_cached_client(auth_token=auth_token, api_key=api_key)
        response = await client.list_chat_sessions(project=project, limit=limit)
        if not response.success:
            return create_response(False, message=response.error or "Failed to list chat sessions")
        data = response.data or {}
        count = data.get("count", len(data.get("sessions", [])))
        return create_response(True, data, message=f"Fetched {count} chat sessions")
    except Exception as e:
        logger.error(f"Failed to list chat sessions: {str(e)}")
        return create_response(False, message=f"API error: {str(e)}")

async def inventorium_sessions_get(session_id: str, ctx: Optional[Context] = None) -> str:
    """Load a specific chat session by ID."""
    try:
        auth_token, api_key = _require_api_auth(ctx)
        client = await get_cached_client(auth_token=auth_token, api_key=api_key)
        response = await client.get_chat_session(session_id)
        if not response.success:
            return create_response(False, message=response.error or f"Session {session_id} not found")
        session_data = response.data
        if isinstance(session_data, dict) and '_id' in session_data:
            del session_data['_id']
        return json.dumps(strip_empty_fields(session_data))
    except Exception as e:
        logger.error(f"Failed to fetch chat session {session_id}: {str(e)}")
        return create_response(False, message=f"API error: {str(e)}")

async def inventorium_sessions_create(project: str, title: Optional[str] = None, initial_prompt: Optional[str] = None,
                                      agentic_tool: str = "claude-code", ctx: Optional[Context] = None) -> str:
    """Create a new chat session and optionally seed it with a prompt."""
    try:
        auth_token, api_key = _require_api_auth(ctx)
        payload: Dict[str, Any] = {
            "project": project,
            "agentic_tool": agentic_tool,
        }
        if title:
            payload["title"] = title
        if initial_prompt:
            payload["initial_prompt"] = initial_prompt

        client = await get_cached_client(auth_token=auth_token, api_key=api_key)
        response = await client.create_chat_session(payload)
        if not response.success:
            return create_response(False, message=response.error or "Failed to create chat session")
        session = response.data.get("session") if isinstance(response.data, dict) else response.data
        session_id = session.get("id") if isinstance(session, dict) else session
        return json.dumps({"id": session_id})
    except Exception as e:
        logger.error(f"Failed to create chat session: {str(e)}")
        return create_response(False, message=f"API error: {str(e)}")

# --- World tools: reach the user's open SwarmDesk (quest bd3da24b) -----------------------------
# The browser listens on GET /api/world/stream while SwarmDesk is the page the user is on. These tools
# push to it with POST /api/world/push. INTENT only: the agent says what it wants arranged or shown, the
# page validates it against the board and places it, and nothing is saved until the user presses Keep.

WORLD_REQUEST_MAX = 500          # backend/services/worldEvents.js clips at this; refuse rather than cut
# No tab heard it, but the backend kept it in the user's world inbox (todo 91b4d302). Pushing again
# would only add a second copy for them to dismiss.
WORLD_HELD = {
    "arrange-request": (
        "NOT delivered live: no SwarmDesk tab is open, so it was HELD in the user's world inbox (kept 7 days). "
        "It does NOT run by itself: they see a 📥 count next time they open SwarmDesk and press Run there "
        "(it spends their model tokens). Do not push it again; tell them it is waiting in the inbox."
    ),
    "show": (
        "NOT delivered live: no SwarmDesk tab is open, so it was HELD in the user's world inbox (kept 7 days). "
        "If they open SwarmDesk (press 0 on /dashboard) within 10 minutes it is drawn then; later it waits in "
        "the inbox (📥) for them to press Show. Do not push it again."
    ),
}
# No tab, and the inbox could not keep it either (its database was unreachable, or an older backend)
WORLD_NOT_DELIVERED = (
    "NOT delivered: no SwarmDesk tab is open for this user, and nothing was held. "
    "Ask them to open SwarmDesk (press 0 on /dashboard) and check the toolbar chip says 'Linked', then try again."
)

def _coerce_list(value: Any, name: str) -> list:
    """Some MCP clients send a list as a JSON string; accept both, refuse anything else."""
    if value is None or value == "":
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            raise ValueError(f"{name} must be a list (or a JSON list written as text)")
    if not isinstance(value, list):
        raise ValueError(f"{name} must be a list")
    return value

async def _world_push(kind: str, payload: Dict[str, Any], ctx: Optional[Context]) -> str:
    """Send one world event and say plainly whether anyone heard it."""
    try:
        auth_token, api_key = _require_api_auth(ctx)
        client = await get_cached_client(auth_token=auth_token, api_key=api_key, base_url=loopback_api_url())
        response = await client.world_push(kind, payload)
        if not response.success:
            return create_response(False, message=response.error or "Failed to push to SwarmDesk")
        data = response.data if isinstance(response.data, dict) else {}
        delivered = 1 if data.get("delivered") else 0
        queued = bool(data.get("queued")) and not delivered
        result = {"delivered": delivered, "event_id": data.get("id"), "kind": kind, "queued": queued, "inbox_id": data.get("inbox_id")}
        if delivered:
            return create_response(True, result, message="Delivered to the user's open SwarmDesk tab")
        if queued:
            return create_response(True, result, message=WORLD_HELD.get(kind, WORLD_HELD["show"]))
        return create_response(True, result, message=WORLD_NOT_DELIVERED)
    except Exception as e:
        logger.error(f"Failed to push {kind} to the world stream: {str(e)}")
        return create_response(False, message=f"API error: {str(e)}")

async def world_status(ctx: Optional[Context] = None) -> str:
    """Is the user's SwarmDesk listening right now, and how many pushes already wait in their world inbox?"""
    try:
        auth_token, api_key = _require_api_auth(ctx)
        client = await get_cached_client(auth_token=auth_token, api_key=api_key, base_url=loopback_api_url())
        response = await client.world_status()
        if not response.success:
            return create_response(False, message=response.error or "Failed to read the world link")
        data = response.data if isinstance(response.data, dict) else {}
        connected = bool(data.get("connected"))
        tabs = int(data.get("subscribers") or 0)
        missed = data.get("missed") if isinstance(data.get("missed"), int) else None
        result = {"connected": connected, "tabs": tabs, "missed": missed}
        if connected:
            message = "A SwarmDesk tab is listening: arrange_nodes and show_in_world reach it now."
            if tabs > 1:
                message += f" {tabs} tabs are open; only the newest gets pushes."
        else:
            message = ("No SwarmDesk tab is listening. A push now waits in the user's world inbox: "
                       "an arrange request runs only when they open SwarmDesk and press Run.")
        if missed:
            message += f" {missed} earlier push{'' if missed == 1 else 'es'} already wait{'s' if missed == 1 else ''} in the inbox."
        return create_response(True, result, message=message)
    except Exception as e:
        logger.error(f"Failed to read the world link status: {str(e)}")
        return create_response(False, message=f"API error: {str(e)}")

async def arrange_nodes(request: str, presenter: Optional[str] = "Claude", ctx: Optional[Context] = None) -> str:
    """Ask the user's open SwarmDesk to propose a todo arrangement from a request in plain words."""
    text = (request or "").strip() if isinstance(request, str) else ""
    if not text:
        return create_response(False, message="request is required: say how the todos should be grouped")
    if len(text) > WORLD_REQUEST_MAX:
        return create_response(False, message=f"request is {len(text)} characters; the limit is {WORLD_REQUEST_MAX}. Shorten it.")
    payload: Dict[str, Any] = {"request": text}
    who = (presenter or "").strip() if isinstance(presenter, str) else ""
    if who:
        payload["presenter"] = who
    return await _world_push("arrange-request", payload, ctx)

WORLD_CONCEPT_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,40}$")   # the backend strips anything else, which would orphan the links naming it

async def show_in_world(highlights: Optional[list] = None, links: Optional[list] = None, notes: Optional[list] = None,
                        title: Optional[str] = None, focus: Optional[str] = None, concepts: Optional[list] = None,
                        presenter: Optional[str] = "Claude", ctx: Optional[Context] = None) -> str:
    """Point at todos, files and temporary concepts in the user's open SwarmDesk, with labelled links and short notes."""
    try:
        highlights = _coerce_list(highlights, "highlights")
        links = _coerce_list(links, "links")
        notes = _coerce_list(notes, "notes")
        concepts = _coerce_list(concepts, "concepts")
    except ValueError as e:
        return create_response(False, message=str(e))

    seen_concepts = set()
    for i, c in enumerate(concepts):
        if not isinstance(c, dict) or not str(c.get("label") or "").strip():
            return create_response(False, message=f"concepts[{i}] must be an object with 'id' and 'label' (and optional 'text', 'near')")
        cid = c.get("id")
        if not isinstance(cid, str) or not WORLD_CONCEPT_ID.match(cid):
            return create_response(False, message=f"concepts[{i}].id must be 1-40 letters, digits, _ . : or - (links, notes and focus name the concept by it)")
        if cid in seen_concepts:
            return create_response(False, message=f"concepts[{i}].id '{cid}' is used twice")
        seen_concepts.add(cid)

    for i, h in enumerate(highlights):
        if not isinstance(h, str) or not h.strip():
            return create_response(False, message=f"highlights[{i}] must be a todo id or file path (text)")
    for i, l in enumerate(links):
        if not isinstance(l, dict) or not str(l.get("a") or "").strip() or not str(l.get("b") or "").strip():
            return create_response(False, message=f"links[{i}] must be an object with 'a' and 'b' (todo ids or file paths) and an optional 'label'")
    for i, n in enumerate(notes):
        if not isinstance(n, dict) or not str(n.get("target") or "").strip() or not str(n.get("text") or "").strip():
            return create_response(False, message=f"notes[{i}] must be an object with 'target' (todo id or file path) and 'text'")
    if not (highlights or links or notes or concepts):
        return create_response(False, message="show_in_world needs at least one highlight, link, note or concept")

    payload: Dict[str, Any] = {"highlights": highlights, "links": links, "notes": notes}
    if concepts:
        payload["concepts"] = [
            {k: (c[k].strip() if isinstance(c[k], str) else c[k]) for k in ("id", "label", "text", "near") if c.get(k)}
            for c in concepts
        ]
    if isinstance(title, str) and title.strip():
        payload["title"] = title.strip()
    if isinstance(focus, str) and focus.strip():
        payload["focus"] = focus.strip()
    who = (presenter or "").strip() if isinstance(presenter, str) else ""
    if who:
        payload["presenter"] = who
    return await _world_push("show", payload, ctx)

async def inventorium_sessions_spawn(parent_session_id: str, prompt: str, todo_id: Optional[str] = None,
                                     title: Optional[str] = None, ctx: Optional[Context] = None) -> str:
    """Spawn a child session (Phase 2 genealogy stub)."""
    try:
        auth_token, api_key = _require_api_auth(ctx)
        client = await get_cached_client(auth_token=auth_token, api_key=api_key)
        parent_response = await client.get_chat_session(parent_session_id)
        if not parent_response.success:
            return create_response(False, message=parent_response.error or "Parent session not found")

        parent_session = parent_response.data or {}
        payload: Dict[str, Any] = {
            "project": parent_session.get("project"),
            "agentic_tool": parent_session.get("agentic_tool", "claude-code"),
            "parent_session_id": parent_session_id,
            "forked_from_session_id": parent_session_id,
            "initial_prompt": prompt,
        }
        payload["title"] = title or f"Child of {parent_session.get('title') or parent_session.get('short_id')}"
        if todo_id:
            payload["linked_todo_ids"] = [todo_id]

        spawn_response = await client.create_chat_session(payload)
        if not spawn_response.success:
            return create_response(False, message=spawn_response.error or "Failed to spawn session")
        session = spawn_response.data.get("session") if isinstance(spawn_response.data, dict) else spawn_response.data
        session_id = session.get("id") if isinstance(session, dict) else session
        return json.dumps({"id": session_id})
    except Exception as e:
        logger.error(f"Failed to spawn chat session: {str(e)}")
        return create_response(False, message=f"API error: {str(e)}")

async def inventorium_todos_link_session(todo_id: str, session_id: str, ctx: Optional[Context] = None) -> str:
    """Link an Omnispindle todo to a chat session."""
    try:
        auth_token, api_key = _require_api_auth(ctx)
        client = await get_cached_client(auth_token=auth_token, api_key=api_key)
        session_resp = await client.get_chat_session(session_id)
        if not session_resp.success:
            return create_response(False, message=session_resp.error or f"Session {session_id} not found")
        session = session_resp.data or {}
        current_links = session.get("linked_todo_ids", [])
        if todo_id in current_links:
            return create_response(True, session, message="Todo already linked to session")
        updates = {"linked_todo_ids": current_links + [todo_id]}
        update_resp = await client.update_chat_session(session_id, updates)

        if not update_resp.success:
            return create_response(False, message=update_resp.error or "Failed to link todo to session")
        return create_response(True, update_resp.data.get("session", update_resp.data), message="Todo linked to session")
    except Exception as e:
        logger.error(f"Failed to link todo {todo_id} to session {session_id}: {str(e)}")
        return create_response(False, message=f"API error: {str(e)}")

async def inventorium_sessions_fork(session_id: str, title: Optional[str] = None, include_messages: bool = True,
                                    inherit_todos: bool = True, initial_status: Optional[str] = None,
                                    ctx: Optional[Context] = None) -> str:
    """Fork an existing session to explore alternate ideas."""
    try:
        auth_token, api_key = _require_api_auth(ctx)
        payload: Dict[str, Any] = {
            "include_messages": include_messages,
            "inherit_todos": inherit_todos,
        }
        if title:
            payload["title"] = title
        if initial_status:
            payload["initial_status"] = initial_status

        client = await get_cached_client(auth_token=auth_token, api_key=api_key)
        response = await client.fork_chat_session(session_id, payload)
        if not response.success:
            return create_response(False, message=response.error or "Failed to fork session")
        session = response.data.get("session", response.data)
        session_id = session.get("id") if isinstance(session, dict) else session
        return json.dumps({"id": session_id})
    except Exception as e:
        logger.error(f"Failed to fork session {session_id}: {str(e)}")
        return create_response(False, message=f"API error: {str(e)}")

async def inventorium_sessions_genealogy(session_id: str, ctx: Optional[Context] = None) -> str:
    """Retrieve genealogy (parents/children) for a session."""
    try:
        auth_token, api_key = _require_api_auth(ctx)
        client = await get_cached_client(auth_token=auth_token, api_key=api_key)
        response = await client.get_chat_session_genealogy(session_id)
        if not response.success:
            return create_response(False, message=response.error or "Failed to load genealogy")
        return create_response(True, response.data, message="Genealogy fetched")
    except Exception as e:
        logger.error(f"Failed to fetch genealogy for {session_id}: {str(e)}")
        return create_response(False, message=f"API error: {str(e)}")

async def inventorium_sessions_tree(project: Optional[str] = None, limit: int = 200,
                                    ctx: Optional[Context] = None) -> str:
    """Fetch the full session tree for a project."""
    try:
        auth_token, api_key = _require_api_auth(ctx)
        client = await get_cached_client(auth_token=auth_token, api_key=api_key)
        response = await client.get_chat_session_tree(project=project, limit=limit)
        if not response.success:
            return create_response(False, message=response.error or "Failed to fetch session tree")
        return create_response(True, response.data, message="Session tree loaded")
    except Exception as e:
        logger.error(f"Failed to fetch session tree: {str(e)}")
        return create_response(False, message=f"API error: {str(e)}")

# Placeholder functions for non-todo operations that aren't yet available via API
# These maintain backward compatibility while we transition

async def add_lesson(language: str, topic: str, lesson_learned: str, tags: Optional[list] = None, ctx: Optional[Context] = None) -> str:
    """Add a new lesson to the knowledge base - API not yet available"""
    return create_response(False, message="Lesson management not yet available via API. Use local mode.")

async def get_lesson(lesson_id: str, ctx: Optional[Context] = None) -> str:
    """Get a specific lesson by its ID - API not yet available"""
    return create_response(False, message="Lesson management not yet available via API. Use local mode.")

async def update_lesson(lesson_id: str, updates: dict, ctx: Optional[Context] = None) -> str:
    """Update an existing lesson - API not yet available"""
    return create_response(False, message="Lesson management not yet available via API. Use local mode.")

async def delete_lesson(lesson_id: str, ctx: Optional[Context] = None) -> str:
    """Delete a lesson by its ID - API not yet available"""
    return create_response(False, message="Lesson management not yet available via API. Use local mode.")

async def regenerate_embedding(lesson_id: str, ctx: Optional[Context] = None) -> str:
    """Regenerate embedding for a lesson - API not yet available"""
    return create_response(False, message="Lesson management not yet available via API. Use local mode.")

async def search_lessons(query: str, fields: Optional[list] = None, limit: int = 20, brief: Optional[bool] = None, ctx: Optional[Context] = None) -> str:
    """Search lessons with text search capabilities - API not yet available"""
    return create_response(False, message="Lesson management not yet available via API. Use local mode.")

async def grep_lessons(pattern: str, limit: int = 20, ctx: Optional[Context] = None) -> str:
    """Search lessons with grep-style pattern matching - API not yet available"""
    return create_response(False, message="Lesson management not yet available via API. Use local mode.")

async def list_lessons(limit: int = 20, brief: Optional[bool] = None, ctx: Optional[Context] = None) -> str:
    """List all lessons, sorted by creation date - API not yet available"""
    return create_response(False, message="Lesson management not yet available via API. Use local mode.")

async def query_todo_logs(filter_type: str = 'all', project: str = 'all',
                       page: int = 1, page_size: int = 20, ctx: Optional[Context] = None) -> str:
    """Query todo logs - API not yet available"""
    return create_response(False, message="Todo logs not yet available via API. Use local mode.")

async def add_explanation(topic: str, content: str, kind: str = "concept", author: str = "system", ctx: Optional[Context] = None) -> str:
    """Add explanation - API not yet available"""
    return create_response(False, message="Explanations not yet available via API. Use local mode.")

async def explain_tool(topic: str, brief: bool = False, ctx: Optional[Context] = None) -> str:
    """Explain tool - API not yet available"""
    return create_response(False, message="Explanations not yet available via API. Use local mode.")

async def point_out_obvious(observation: str, sarcasm_level: int = 5, ctx: Optional[Context] = None) -> str:
    """Point out obvious - API not yet available"""
    return create_response(False, message="This tool is not yet available via API. Use local mode.")

async def bring_your_own(tool_name: str, code: str, runtime: str = "python", 
                         timeout: int = 30, args: Optional[Dict[str, Any]] = None,
                         persist: bool = False, ctx: Optional[Context] = None) -> str:
    """Bring your own tool - API not yet available"""
    return create_response(False, message="Custom tools not yet available via API. Use local mode.")
