#!/usr/bin/env python3
"""
Stdio-based MCP server for Omnispindle using FastMCP.

This module provides a standard input/output transport layer for the MCP protocol,
allowing the Omnispindle tools to be used by Claude Desktop and other MCP clients
that expect stdio communication.

Usage:
    python -m src.Omnispindle.stdio_server
"""

import asyncio
import logging
import os
import sys
import time
import hashlib
from typing import Dict, Any, List, Optional, Annotated

from pydantic import Field
from jose import jwt
from jose.exceptions import JWTError

from .auth_flow import run_async_in_thread
from . import device_auth
from .auth_utils import verify_auth0_token, get_jwks, AUTH_CONFIG
from fastmcp import FastMCP
from .context import Context
from . import tools
from .documentation_manager import get_tool_doc, build_tool_docstring

# Configure logging to stderr so it doesn't interfere with stdio protocol
logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Auth result caching to avoid thread blocking on every tool call
# Cache format: {token_hash: (payload, expiry_time)}
_auth_cache: Dict[str, tuple[Dict[str, Any], float]] = {}
_auth_cache_ttl = 300  # 5 minutes TTL for auth results

# Tool loadout configurations - same as FastAPI server
# Import shared loadout definitions
from .tool_loadouts import get_loadout, get_all_loadouts


async def verify_auth0_token(token: str) -> Optional[Dict[str, Any]]:
    """Verifies an Auth0 token and returns the payload."""
    try:
        unverified_header = jwt.get_unverified_header(token)
        jwks = await get_jwks()
        rsa_key = {}
        for key in jwks["keys"]:
            if key["kid"] == unverified_header["kid"]:
                rsa_key = {
                    "kty": key["kty"],
                    "kid": key["kid"],
                    "use": key["use"],
                    "n": key["n"],
                    "e": key["e"],
                }
                break

        if not rsa_key:
            logger.error("Unable to find appropriate key in JWKS")
            return None

        payload = jwt.decode(
            token,
            rsa_key,
            algorithms=["RS256"],
            audience=AUTH_CONFIG.audience,
            issuer=f"https://{AUTH_CONFIG.domain}/",
        )
        return payload

    except JWTError as e:
        logger.error(f"JWT Error: {e}")
        return None
    except Exception as e:
        logger.error(f"An unexpected error occurred during token verification: {e}")
        return None


def _create_context() -> Context:
    """Create a context object with REQUIRED environment-based user information."""
    # Priority 1: Auth0 Token
    auth0_token = os.getenv("AUTH0_TOKEN")
    from_device_login = False

    # No token and no other identity configured: device-flow login. Raises LoginRequired
    # (a sign-in link) until the user approves; the tool call after that gets the token.
    if not auth0_token and not any(os.getenv(v) for v in ("MCP_API_KEY", "MCP_USER_EMAIL", "MCP_USER_ID")):
        auth0_token = device_auth.get_token_or_prompt()
        from_device_login = True

    if auth0_token:
        # Performance optimization: Cache auth results to avoid thread blocking on every call
        token_hash = hashlib.sha256(auth0_token.encode()).hexdigest()
        now = time.time()

        # Check cache first
        if token_hash in _auth_cache:
            cached_payload, expiry_time = _auth_cache[token_hash]
            if now < expiry_time:
                cache_age = now - (expiry_time - _auth_cache_ttl)
                logger.debug(f"⚡ Using cached auth result (age: {cache_age:.1f}s)")
                cached_payload["auth_method"] = "auth0"
                cached_payload["access_token"] = auth0_token
                return Context(user=cached_payload)
            else:
                logger.debug("🔄 Auth cache expired, re-verifying token")

        # Cache miss or expired - verify token
        logger.info("🔐 Found AUTH0_TOKEN, attempting verification...")
        user_payload = {}

        async def verify_token_async():
            nonlocal user_payload
            payload = await verify_auth0_token(auth0_token)
            if payload:
                user_payload.update(payload)

        start_time = time.time()
        run_async_in_thread(verify_token_async())
        verify_time = time.time() - start_time

        if user_payload:
            # Cache the result
            expiry_time = now + _auth_cache_ttl
            _auth_cache[token_hash] = (user_payload.copy(), expiry_time)
            logger.info(f"✅ Auth0 verified in {verify_time:.3f}s, cached for {_auth_cache_ttl}s: {user_payload.get('sub')}")

            user_payload["auth_method"] = "auth0"
            user_payload["access_token"] = auth0_token
            return Context(user=user_payload)
        else:
            logger.error("Auth0 token verification failed. Falling back.")
            if from_device_login:
                # A cached login that no longer verifies (revoked, key rotated): start over
                device_auth.clear_token()
                device_auth.get_token_or_prompt()

    # Check for API key first, then fall back to email/user_id
    api_key = os.getenv("MCP_API_KEY")
    user_email = os.getenv("MCP_USER_EMAIL")
    user_id = os.getenv("MCP_USER_ID")

    if api_key:
        logger.info(f"🔐 Using API key authentication: {api_key[:12]}...")

        # Resolve real user identity via direct MongoDB lookup.
        # Requires MONGODB_URI to point to the database where API keys are stored.
        resolved_user = {}
        try:
            from .auth import verify_api_key
            import asyncio

            def sync_verify():
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                try:
                    return loop.run_until_complete(verify_api_key(api_key))
                finally:
                    loop.close()

            result = sync_verify()
            if result:
                resolved_user = result
        except Exception as e:
            logger.debug(f"🔍 API key DB lookup failed (will fall back): {e}")

        if resolved_user and resolved_user.get("email"):
            logger.info(f"✅ API key resolved to user: {resolved_user.get('email')} (db: {resolved_user.get('user_database')})")
            resolved_user["auth_method"] = "api_key"
            resolved_user["api_key"] = api_key
            return Context(user=resolved_user)

        # Fallback: companion env vars take priority over anonymous placeholder
        fallback_email = user_email or "api-key-user"
        fallback_sub = user_id or user_email or api_key[:16]
        if fallback_email == "api-key-user":
            logger.warning("⚠️ API key could not be resolved. Set MONGODB_URI or add MCP_USER_EMAIL alongside MCP_API_KEY.")
        else:
            logger.info(f"🔐 Using companion env vars for identity: {fallback_email}")
        user = {
            "email": fallback_email,
            "sub": fallback_sub,
            "auth_method": "api_key",
            "api_key": api_key
        }
        return Context(user=user)

    if not user_email and not user_id:
        logger.error("❌ Authentication required for STDIO MCP server")
        logger.error("💡 Sign in with: omnispindle login")
        logger.error("🔑 Or manually set: MCP_USER_EMAIL, MCP_USER_ID, or MCP_API_KEY environment variables")
        logger.error("🔑 Alternatively, provide an AUTH0_TOKEN for secure authentication.")
        raise ValueError(
            "Authentication required: MCP_USER_EMAIL, MCP_USER_ID, or MCP_API_KEY must be set. "
            "Or run `omnispindle login` to sign in."
        )

    user = {
        "email": user_email,
        "sub": user_id or user_email,  # Use email as fallback ID
        "auth_method": "environment"
    }
    logger.info(f"🔐 Authenticated user: {user_email or user_id}")

    return Context(user=user)


class OmniSpindleStdioServer:
    """Stdio-based MCP server for Omnispindle tools using FastMCP."""

    def __init__(self):
        self.server = FastMCP(name="omnispindle")
        self._register_tools()
        logger.info("OmniSpindleStdioServer initialized with FastMCP")

    def _register_tools(self):
        """Register tools based on OMNISPINDLE_TOOL_LOADOUT env var."""

        loadout = os.getenv("OMNISPINDLE_TOOL_LOADOUT", "full").lower()
        # Validate loadout (get_loadout handles invalid names by defaulting to 'full')
        enabled = get_loadout(loadout, mode="local")
        logger.info(f"Loading '{loadout}' loadout (local mode, {len(enabled)} tools): {enabled}")

        # Tool registry with loadout-aware documentation
        tool_registry = {
            "add_todo": {
                "func": tools.add_todo,
                "doc": get_tool_doc("add_todo")
            },
            "query_todos": {
                "func": tools.query_todos,
                "doc": get_tool_doc("query_todos")
            },
            "update_todo": {
                "func": tools.update_todo,
                "doc": get_tool_doc("update_todo")
            },
            "delete_todo": {
                "func": tools.delete_todo,
                "doc": get_tool_doc("delete_todo")
            },
            "get_todo": {
                "func": tools.get_todo,
                "doc": get_tool_doc("get_todo")
            },
            "complete_todo": {
                "func": tools.complete_todo,
                "doc": get_tool_doc("complete_todo")
            },
            "list_todos_by_status": {
                "func": tools.list_todos_by_status,
                "doc": get_tool_doc("list_todos_by_status")
            },
            "search_todos": {
                "func": tools.search_todos,
                "doc": get_tool_doc("search_todos")
            },
            "list_project_todos": {
                "func": tools.list_project_todos,
                "doc": get_tool_doc("list_project_todos")
            },
            "add_lesson": {
                "func": tools.add_lesson,
                "doc": get_tool_doc("add_lesson")
            },
            "get_lesson": {
                "func": tools.get_lesson,
                "doc": get_tool_doc("get_lesson")
            },
            "update_lesson": {
                "func": tools.update_lesson,
                "doc": get_tool_doc("update_lesson")
            },
            "delete_lesson": {
                "func": tools.delete_lesson,
                "doc": get_tool_doc("delete_lesson")
            },
            "regenerate_embedding": {
                "func": tools.regenerate_embedding,
                "doc": get_tool_doc("regenerate_embedding")
            },
            "search_lessons": {
                "func": tools.search_lessons,
                "doc": get_tool_doc("search_lessons")
            },
            "grep_lessons": {
                "func": tools.grep_lessons,
                "doc": get_tool_doc("grep_lessons")
            },
            "list_lessons": {
                "func": tools.list_lessons,
                "doc": get_tool_doc("list_lessons")
            },
            "query_todo_logs": {
                "func": tools.query_todo_logs,
                "doc": get_tool_doc("query_todo_logs")
            },
            "list_projects": {
                "func": tools.list_projects,
                "doc": get_tool_doc("list_projects")
            },
            "explain": {
                "func": tools.explain_tool,
                "doc": get_tool_doc("explain")
            },
            "add_explanation": {
                "func": tools.add_explanation,
                "doc": get_tool_doc("add_explanation")
            },
            "point_out_obvious": {
                "func": tools.point_out_obvious,
                "doc": get_tool_doc("point_out_obvious")
            },
            "bring_your_own": {
                "func": tools.bring_your_own,
                "doc": get_tool_doc("bring_your_own")
            },
            "inventorium_sessions_list": {
                "func": tools.inventorium_sessions_list,
                "doc": get_tool_doc("inventorium_sessions_list")
            },
            "inventorium_sessions_get": {
                "func": tools.inventorium_sessions_get,
                "doc": get_tool_doc("inventorium_sessions_get")
            },
            "inventorium_sessions_create": {
                "func": tools.inventorium_sessions_create,
                "doc": get_tool_doc("inventorium_sessions_create")
            },
            "inventorium_sessions_spawn": {
                "func": tools.inventorium_sessions_spawn,
                "doc": get_tool_doc("inventorium_sessions_spawn")
            },
            "inventorium_todos_link_session": {
                "func": tools.inventorium_todos_link_session,
                "doc": get_tool_doc("inventorium_todos_link_session")
            },
            "world_status": {
                "func": tools.world_status,
                "doc": get_tool_doc("world_status")
            },
            "arrange_nodes": {
                "func": tools.arrange_nodes,
                "doc": get_tool_doc("arrange_nodes")
            },
            "show_in_world": {
                "func": tools.show_in_world,
                "doc": get_tool_doc("show_in_world")
            },
            "inventorium_sessions_fork": {
                "func": tools.inventorium_sessions_fork,
                "doc": get_tool_doc("inventorium_sessions_fork")
            },
            "inventorium_sessions_genealogy": {
                "func": tools.inventorium_sessions_genealogy,
                "doc": get_tool_doc("inventorium_sessions_genealogy")
            },
            "inventorium_sessions_tree": {
                "func": tools.inventorium_sessions_tree,
                "doc": get_tool_doc("inventorium_sessions_tree")
            },
            "get_context_bundle": {
                "func": tools.get_context_bundle,
                "doc": get_tool_doc("get_context_bundle")
            },
            "find_relevant": {
                "func": tools.find_relevant,
                "doc": get_tool_doc("find_relevant")
            },
            "preflight_rag": {
                "func": tools.preflight_rag,
                "doc": get_tool_doc("preflight_rag")
            },
            "write_agent_journal": {
                "func": tools.write_agent_journal,
                "doc": get_tool_doc("write_agent_journal")
            },
            "read_agent_journal": {
                "func": tools.read_agent_journal,
                "doc": get_tool_doc("read_agent_journal")
            },
            "query_todos_near": {
                "func": tools.query_todos_near,
                "doc": get_tool_doc("query_todos_near")
            },
            "link_todos": {
                "func": tools.link_todos,
                "doc": get_tool_doc("link_todos")
            },
            "create_quest": {
                "func": tools.create_quest,
                "doc": get_tool_doc("create_quest")
            },
            "check_quest": {
                "func": tools.check_quest,
                "doc": get_tool_doc("check_quest")
            },
            "list_quests": {
                "func": tools.list_quests,
                "doc": get_tool_doc("list_quests")
            },
            "link_quest": {
                "func": tools.link_quest,
                "doc": get_tool_doc("link_quest")
            },
            "update_quest": {
                "func": tools.update_quest,
                "doc": get_tool_doc("update_quest")
            }
        }

        # Register enabled tools dynamically
        for tool_name in enabled:
            if tool_name in tool_registry:
                tool_info = tool_registry[tool_name]

                # Create dynamic tool function with proper signature
                def make_tool(name, func, docstring):
                    def create_wrapper():
                        if name == "add_todo":
                            @self.server.tool(description=docstring)
                            async def add_todo(
                                description: Annotated[str, Field(description="Task description")],
                                project: Annotated[str, Field(description="Project name")],
                                priority: Annotated[str, Field(description="Critical|High|Medium|Low")] = "Medium",
                                target_agent: Annotated[str, Field(description="user|AI name")] = "user",
                                notes: Annotated[str, Field(description="User-facing notes/context (optional)")] = "",
                                ticket: Annotated[str, Field(description="External ticket reference (optional)")] = "",
                                metadata: Annotated[Optional[Dict[str, Any]], Field(description="{key: value} pairs. Always include 'files': ['path/to/main/file'] so SwarmDesk can link this todo to its source node in the 3D view.")] = None,
                                choices: Annotated[Optional[List[Dict[str, Any]]], Field(description="Questions you cannot decide alone: [{id, q, options:[{id,label,detail}], recommended, answer}]. A human answers them in Inventorium. Always set 'recommended'; at most two per todo.")] = None
                            ) -> str:
                                """Create task. Returns ID and project stats. Always include metadata={'files': ['path/to/relevant/file']} — SwarmDesk uses this to resolve which 3D node the todo belongs to."""
                                ctx = _create_context()
                                return await func(description, project, priority, target_agent, notes, ticket, metadata, choices, ctx=ctx)
                            return add_todo

                        elif name == "query_todos":
                            @self.server.tool(description=docstring)
                            async def query_todos(
                                filter: Annotated[Optional[Dict[str, Any]], Field(description="{status: 'pending', project: 'name'}")] = None,
                                projection: Annotated[Optional[Dict[str, Any]], Field(description="{field: 1} to include")] = None,
                                limit: Annotated[int, Field(description="Max results")] = 100,
                                offset: Annotated[int, Field(description="Skip N results for pagination")] = 0,
                                exclude_completed: Annotated[bool, Field(description="Exclude completed items")] = True,
                                since: Annotated[Optional[int], Field(description="Unix timestamp — only return items modified after this time")] = None,
                                brief: Annotated[Optional[bool], Field(description="Force strip notes + non-essential metadata. Omit for auto-sizing.")] = None,
                                ctx: Annotated[Optional[str], Field(description="Additional context")] = None
                            ) -> str:
                                """Query with MongoDB filters. Excludes completed items by default. Use offset for pagination. Auto-sizes response: fat multi-item sets come back slim."""
                                context = _create_context()
                                return await func(filter, projection, limit, offset, exclude_completed, since, None, brief, ctx=context)
                            return query_todos

                        elif name == "update_todo":
                            @self.server.tool(description=docstring)
                            async def update_todo(
                                todo_id: Annotated[str, Field(description="Todo ID")],
                                updates: Annotated[dict, Field(description="{field: new_value}")]
                            ) -> str:
                                """Update todo. Fields: description, priority, status, metadata."""
                                ctx = _create_context()
                                return await func(todo_id, updates, ctx=ctx)
                            return update_todo

                        elif name == "delete_todo":
                            @self.server.tool(description=docstring)
                            async def delete_todo(
                                todo_id: Annotated[str, Field(description="Todo ID")]
                            ) -> str:
                                """Delete todo by ID"""
                                ctx = _create_context()
                                return await func(todo_id, ctx=ctx)
                            return delete_todo

                        elif name == "get_todo":
                            @self.server.tool(description=docstring)
                            async def get_todo(
                                todo_id: Annotated[str, Field(description="Todo ID")]
                            ) -> str:
                                """Get todo by ID"""
                                ctx = _create_context()
                                return await func(todo_id, ctx=ctx)
                            return get_todo

                        elif name == "complete_todo":
                            @self.server.tool(description=docstring)
                            async def complete_todo(
                                todo_id: Annotated[str, Field(description="Todo ID")],
                                comment: Annotated[Optional[str], Field(description="Optional completion comment")] = None,
                                files: Annotated[Optional[List[str]], Field(description="File paths changed. Feeds SwarmDesk connected buildings.")] = None
                            ) -> str:
                                """Mark completed. Optional comment and changed files list."""
                                ctx = _create_context()
                                return await func(todo_id, comment, files, ctx=ctx)
                            return complete_todo

                        elif name == "list_todos_by_status":
                            @self.server.tool(description=docstring)
                            async def list_todos_by_status(
                                status: Annotated[str, Field(description="pending|completed|initial|blocked|in_progress|review")],
                                limit: Annotated[int, Field(description="Max results")] = 100,
                                offset: Annotated[int, Field(description="Skip N results for pagination")] = 0,
                                brief: Annotated[bool, Field(description="Strip notes + non-essential metadata")] = True
                            ) -> str:
                                """Quick status filter. Returns todos matching a single status with pagination. Brief by default."""
                                ctx = _create_context()
                                return await func(status, limit, offset, brief, ctx=ctx)
                            return list_todos_by_status

                        elif name == "search_todos":
                            @self.server.tool(description=docstring)
                            async def search_todos(
                                query: Annotated[str, Field(description="Search text. Tokenized regex over description+project; there is no 'project:Name' syntax")],
                                fields: Annotated[Optional[list], Field(description="Fields to search")] = None,
                                limit: Annotated[int, Field(description="Max results")] = 20,
                                brief: Annotated[Optional[bool], Field(description="Force strip notes + non-essential metadata. Omit for auto-sizing.")] = None,
                                ctx: Annotated[Optional[str], Field(description="Additional context")] = None
                            ) -> str:
                                """Text search shorthand. Tokenized regex on description+project. No project param — filter by project with query_todos(filter={"project": "name"}). Auto-sizes response: multi-hit brief, single hit full."""
                                context = _create_context()
                                return await func(query, fields, limit, brief, ctx=context)
                            return search_todos

                        elif name == "list_project_todos":
                            @self.server.tool(description=docstring)
                            async def list_project_todos(
                                project: Annotated[str, Field(description="Project name")],
                                limit: Annotated[int, Field(description="Max results")] = 5,
                                offset: Annotated[int, Field(description="Skip N results for pagination")] = 0,
                                brief: Annotated[bool, Field(description="Strip notes + non-essential metadata")] = True,
                                projection: Annotated[Optional[Dict[str, Any]], Field(description="MongoDB projection passthrough")] = None
                            ) -> str:
                                """Quick project filter. Returns recent pending and in_progress todos for one project. Brief by default."""
                                ctx = _create_context()
                                return await func(project, limit, offset, brief, projection, ctx=ctx)
                            return list_project_todos

                        elif name == "add_lesson":
                            @self.server.tool(description=docstring)
                            async def add_lesson(
                                language: Annotated[str, Field(description="Programming language")],
                                topic: Annotated[str, Field(description="Topic/category")],
                                lesson_learned: Annotated[str, Field(description="Lesson content")],
                                tags: Annotated[Optional[list], Field(description="Tags (optional)")] = None
                            ) -> str:
                                """Add lesson to knowledge base"""
                                ctx = _create_context()
                                return await func(language, topic, lesson_learned, tags, ctx=ctx)
                            return add_lesson

                        elif name == "get_lesson":
                            @self.server.tool(description=docstring)
                            async def get_lesson(
                                lesson_id: Annotated[str, Field(description="Lesson ID")]
                            ) -> str:
                                """Get lesson by ID"""
                                ctx = _create_context()
                                return await func(lesson_id, ctx=ctx)
                            return get_lesson

                        elif name == "update_lesson":
                            @self.server.tool(description=docstring)
                            async def update_lesson(
                                lesson_id: Annotated[str, Field(description="Lesson ID")],
                                updates: Annotated[dict, Field(description="{field: new_value}")]
                            ) -> str:
                                """Update lesson by ID"""
                                ctx = _create_context()
                                return await func(lesson_id, updates, ctx=ctx)
                            return update_lesson

                        elif name == "delete_lesson":
                            @self.server.tool(description=docstring)
                            async def delete_lesson(
                                lesson_id: Annotated[str, Field(description="Lesson ID")]
                            ) -> str:
                                """Delete lesson by ID"""
                                ctx = _create_context()
                                return await func(lesson_id, ctx=ctx)
                            return delete_lesson

                        elif name == "regenerate_embedding":
                            @self.server.tool(description=docstring)
                            async def regenerate_embedding(
                                lesson_id: Annotated[str, Field(description="Lesson ID")]
                            ) -> str:
                                """Recompute embedding for a lesson and stamp embedding_updated_at"""
                                ctx = _create_context()
                                return await func(lesson_id, ctx=ctx)
                            return regenerate_embedding

                        elif name == "search_lessons":
                            @self.server.tool(description=docstring)
                            async def search_lessons(
                                query: Annotated[str, Field(description="Search text")],
                                fields: Annotated[Optional[list], Field(description="Fields to search")] = None,
                                limit: Annotated[int, Field(description="Max results")] = 20,
                                brief: Annotated[Optional[bool], Field(description="Force topic+tags only, no lesson_learned. Omit for auto-sizing.")] = None
                            ) -> str:
                                """Text search across lesson topic, content, and tags. Auto-sizes: fat result sets come back as match-relevant snippets. For semantic search, use find_relevant."""
                                ctx = _create_context()
                                return await func(query, fields, limit, brief, ctx=ctx)
                            return search_lessons

                        elif name == "grep_lessons":
                            @self.server.tool(description=docstring)
                            async def grep_lessons(
                                pattern: Annotated[str, Field(description="Regex pattern")],
                                limit: Annotated[int, Field(description="Max results")] = 20
                            ) -> str:
                                """Pattern match on topic and content only (no tags). Use search_lessons for broader search."""
                                ctx = _create_context()
                                return await func(pattern, limit, ctx=ctx)
                            return grep_lessons

                        elif name == "list_lessons":
                            @self.server.tool(description=docstring)
                            async def list_lessons(
                                limit: Annotated[int, Field(description="Max results")] = 20,
                                brief: Annotated[Optional[bool], Field(description="Force topic+tags only, no lesson_learned. Omit for auto-sizing.")] = None
                            ) -> str:
                                """List all lessons (newest first). Auto-sizes: lesson_learned is snipped once the set gets fat."""
                                ctx = _create_context()
                                return await func(limit, brief, ctx=ctx)
                            return list_lessons

                        elif name == "query_todo_logs":
                            @self.server.tool(description=docstring)
                            async def query_todo_logs(
                                filter_type: Annotated[str, Field(description="all|create|update|delete|complete")] = 'all',
                                project: Annotated[str, Field(description="Project name or 'all'")] = 'all',
                                page: Annotated[int, Field(description="Page number")] = 1,
                                page_size: Annotated[int, Field(description="Results per page")] = 20
                            ) -> str:
                                """Query audit logs with filtering"""
                                ctx = _create_context()
                                return await func(filter_type, project, page, page_size, ctx=ctx)
                            return query_todo_logs

                        elif name == "list_projects":
                            @self.server.tool(description=docstring)
                            async def list_projects(
                                include_details: Annotated[bool, Field(description="Include metadata")] = False,
                                madness_root: Annotated[str, Field(description="Madness root path")] = "/Users/d.edens/lab/madness_interactive"
                            ) -> str:
                                """List all valid projects"""
                                ctx = _create_context()
                                return await func(include_details, madness_root, ctx=ctx)
                            return list_projects

                        elif name == "explain":
                            @self.server.tool(description=docstring)
                            async def explain(
                                topic: Annotated[str, Field(description="Topic/project name")]
                            ) -> str:
                                """Explain project or concept"""
                                ctx = _create_context()
                                return await func(topic, ctx=ctx)
                            return explain

                        elif name == "add_explanation":
                            @self.server.tool(description=docstring)
                            async def add_explanation(
                                topic: Annotated[str, Field(description="Topic name")],
                                content: Annotated[str, Field(description="Explanation content")],
                                kind: Annotated[str, Field(description="Type (concept|project)")] = "concept",
                                author: Annotated[str, Field(description="Author name")] = "system"
                            ) -> str:
                                """Add static explanation to knowledge base"""
                                ctx = _create_context()
                                return await func(topic, content, kind, author, ctx=ctx)
                            return add_explanation

                        elif name == "point_out_obvious":
                            @self.server.tool(description=docstring)
                            async def point_out_obvious(
                                observation: Annotated[str, Field(description="Obvious observation")],
                                sarcasm_level: Annotated[int, Field(description="Sarcasm level (1-10)")] = 5
                            ) -> str:
                                """Point out obvious with humor"""
                                ctx = _create_context()
                                return await func(observation, sarcasm_level, ctx=ctx)
                            return point_out_obvious

                        elif name == "bring_your_own":
                            @self.server.tool(description=docstring)
                            async def bring_your_own(
                                tool_name: Annotated[str, Field(description="Tool name")],
                                code: Annotated[str, Field(description="Code to execute")],
                                runtime: Annotated[str, Field(description="python|javascript|bash")] = "python",
                                timeout: Annotated[int, Field(description="Timeout in seconds")] = 30,
                                args: Annotated[Optional[Dict[str, Any]], Field(description="Arguments dict")] = None,
                                persist: Annotated[bool, Field(description="Persist tool")] = False
                            ) -> str:
                                """Run custom code (Python|JS|Bash)"""
                                ctx = _create_context()
                                return await func(tool_name, code, runtime, timeout, args, persist, ctx=ctx)
                            return bring_your_own


                        elif name == "inventorium_sessions_list":
                            @self.server.tool(description=docstring)
                            async def inventorium_sessions_list(
                                project: Annotated[Optional[str], Field(description="Project filter (optional)")] = None,
                                limit: Annotated[int, Field(description="Max results")] = 50
                            ) -> str:
                                """List chat sessions. Filter by project."""
                                ctx = _create_context()
                                return await func(project, limit, ctx=ctx)
                            return inventorium_sessions_list

                        elif name == "inventorium_sessions_get":
                            @self.server.tool(description=docstring)
                            async def inventorium_sessions_get(
                                session_id: Annotated[str, Field(description="Session ID")]
                            ) -> str:
                                """Get session details by ID"""
                                ctx = _create_context()
                                return await func(session_id, ctx=ctx)
                            return inventorium_sessions_get

                        elif name == "inventorium_sessions_create":
                            @self.server.tool(description=docstring)
                            async def inventorium_sessions_create(
                                project: Annotated[str, Field(description="Project name")],
                                title: Annotated[Optional[str], Field(description="Session title (optional)")] = None,
                                initial_prompt: Annotated[Optional[str], Field(description="First message (optional)")] = None,
                                agentic_tool: Annotated[str, Field(description="Agent tool name")] = "claude-code"
                            ) -> str:
                                """Create chat session for project"""
                                ctx = _create_context()
                                return await func(project, title, initial_prompt, agentic_tool, ctx=ctx)
                            return inventorium_sessions_create

                        elif name == "inventorium_sessions_spawn":
                            @self.server.tool(description=docstring)
                            async def inventorium_sessions_spawn(
                                parent_session_id: Annotated[str, Field(description="Parent session ID")],
                                prompt: Annotated[str, Field(description="Initial prompt")],
                                todo_id: Annotated[Optional[str], Field(description="Todo ID to link (optional)")] = None,
                                title: Annotated[Optional[str], Field(description="Session title (optional)")] = None
                            ) -> str:
                                """Spawn child session from parent with prompt"""
                                ctx = _create_context()
                                return await func(parent_session_id, prompt, todo_id, title, ctx=ctx)
                            return inventorium_sessions_spawn

                        elif name == "inventorium_todos_link_session":
                            @self.server.tool(description=docstring)
                            async def inventorium_todos_link_session(
                                todo_id: Annotated[str, Field(description="Todo ID")],
                                session_id: Annotated[str, Field(description="Session ID")]
                            ) -> str:
                                """Link todo to session (idempotent)"""
                                ctx = _create_context()
                                return await func(todo_id, session_id, ctx=ctx)
                            return inventorium_todos_link_session

                        elif name == "world_status":
                            @self.server.tool(description=docstring)
                            async def world_status() -> str:
                                """Is a SwarmDesk tab listening, and how many pushes wait in the user's world inbox?"""
                                ctx = _create_context()
                                return await func(ctx=ctx)
                            return world_status

                        elif name == "arrange_nodes":
                            @self.server.tool(description=docstring)
                            async def arrange_nodes(
                                request: Annotated[str, Field(description="How to arrange the todos, in plain words (max 500 characters)")],
                                presenter: Annotated[Optional[str], Field(description="Who is asking, shown to the user")] = "Claude"
                            ) -> str:
                                """Ask the open SwarmDesk to propose a todo arrangement. delivered 0 + queued = held in the user's inbox until they press Run."""
                                ctx = _create_context()
                                return await func(request, presenter, ctx=ctx)
                            return arrange_nodes

                        elif name == "show_in_world":
                            @self.server.tool(description=docstring)
                            async def show_in_world(
                                highlights: Annotated[Optional[List[str]], Field(description="Todo ids or file paths to highlight")] = None,
                                links: Annotated[Optional[List[Dict[str, Any]]], Field(description="Labelled lines: objects {a, b, label}")] = None,
                                notes: Annotated[Optional[List[Dict[str, Any]]], Field(description="Notes pinned to a thing: objects {target, text}")] = None,
                                title: Annotated[Optional[str], Field(description="Short title for the view")] = None,
                                focus: Annotated[Optional[str], Field(description="One todo id, file path or concept id to fly to")] = None,
                                concepts: Annotated[Optional[List[Dict[str, Any]]], Field(description="Temporary concept nodes: objects {id, label, text?, near?}; links/notes/focus may name them by id")] = None,
                                presenter: Annotated[Optional[str], Field(description="Who is showing, shown to the user (default Claude)")] = "Claude"
                            ) -> str:
                                """Draw on the open SwarmDesk: highlights, concepts, links, notes. Ephemeral, never saved. delivered 0 + queued = held in the user's inbox."""
                                ctx = _create_context()
                                return await func(highlights, links, notes, title, focus, concepts, presenter, ctx=ctx)
                            return show_in_world

                        elif name == "inventorium_sessions_fork":
                            @self.server.tool(description=docstring)
                            async def inventorium_sessions_fork(
                                session_id: Annotated[str, Field(description="Session ID to fork")],
                                title: Annotated[Optional[str], Field(description="New session title (optional)")] = None,
                                include_messages: Annotated[bool, Field(description="Copy message history")] = True,
                                inherit_todos: Annotated[bool, Field(description="Inherit todos")] = True,
                                initial_status: Annotated[Optional[str], Field(description="Initial status (optional)")] = None
                            ) -> str:
                                """Clone session (optional: copy history/todos)"""
                                ctx = _create_context()
                                return await func(session_id, title, include_messages, inherit_todos, initial_status, ctx=ctx)
                            return inventorium_sessions_fork

                        elif name == "inventorium_sessions_genealogy":
                            @self.server.tool(description=docstring)
                            async def inventorium_sessions_genealogy(
                                session_id: Annotated[str, Field(description="Session ID")]
                            ) -> str:
                                """Get parents and children for session"""
                                ctx = _create_context()
                                return await func(session_id, ctx=ctx)
                            return inventorium_sessions_genealogy

                        elif name == "inventorium_sessions_tree":
                            @self.server.tool(description=docstring)
                            async def inventorium_sessions_tree(
                                project: Annotated[Optional[str], Field(description="Project filter (optional)")] = None,
                                limit: Annotated[int, Field(description="Max sessions")] = 200
                            ) -> str:
                                """Get full session tree for project"""
                                ctx = _create_context()
                                return await func(project, limit, ctx=ctx)
                            return inventorium_sessions_tree

                        elif name == "get_context_bundle":
                            @self.server.tool(description=docstring)
                            async def get_context_bundle(
                                project: Annotated[Optional[str], Field(description="Project name (optional)")] = None,
                                keywords: Annotated[Optional[List[str]], Field(description="Keywords to search across todos and lessons")] = None,
                                include_completed: Annotated[bool, Field(description="Include recent completed todos")] = False,
                                since: Annotated[Optional[int], Field(description="Unix timestamp — adds changed_todos section with items modified after this time")] = None,
                                files: Annotated[Optional[List[str]], Field(description="Git-aware: paths being worked on; adds work_context with open todos ranked by metadata.files overlap")] = None,
                                branch: Annotated[Optional[str], Field(description="Git-aware: current branch; +1 for todos whose metadata.branch matches")] = None,
                                query: Annotated[Optional[str], Field(description="Git-aware: text to match lessons against (semantic, regex fallback)")] = None,
                                limit: Annotated[int, Field(description="Git-aware: max todos and lessons in work_context (default 3)")] = 3
                            ) -> str:
                                """Session startup bundle. Returns slim todo/lesson/session summaries in one call. Use at conversation start. Use 'since' for change detection. Pass files/branch (+query, limit) for a git-aware work_context of relevant todos/lessons with reasons; it replaces project_todos."""
                                ctx = _create_context()
                                return await func(project=project, keywords=keywords, include_completed=include_completed, since=since, files=files, branch=branch, query=query, limit=limit, ctx=ctx)
                            return get_context_bundle

                        elif name == "find_relevant":
                            @self.server.tool(description=docstring)
                            async def find_relevant(
                                query: Annotated[str, Field(description="Natural language search query")],
                                types: Annotated[Optional[List[str]], Field(description="Types to search: ['todos', 'lessons'] (default: both)")] = None,
                                limit: Annotated[int, Field(description="Max results per type (default: 5)")] = 5
                            ) -> str:
                                """Semantic search across todos AND lessons. Use for ad-hoc 'find related items' queries mid-task. Embeddings when available, regex fallback."""
                                ctx = _create_context()
                                return await func(query=query, types=types, limit=limit, ctx=ctx)
                            return find_relevant

                        elif name == "preflight_rag":
                            @self.server.tool(description=docstring)
                            async def preflight_rag(
                                intent: Annotated[str, Field(description="What the agent is about to do (natural language)")],
                                project: Annotated[Optional[str], Field(description="Project scope to prioritise project-specific lessons")] = None,
                                tags: Annotated[Optional[List[str]], Field(description="Tags to narrow the search (e.g. ['deployment', 'auth'])")] = None,
                                limit: Annotated[int, Field(description="Max lessons to return (default: 5)")] = 5
                            ) -> str:
                                """Pre-task lessons check. Searches lessons only, classifies into solutions vs pitfalls. Use before starting work."""
                                ctx = _create_context()
                                return await func(intent=intent, project=project, tags=tags, limit=limit, ctx=ctx)
                            return preflight_rag

                        elif name == "write_agent_journal":
                            @self.server.tool(description=docstring)
                            async def write_agent_journal(
                                agent_name: Annotated[str, Field(description="Agent identifier (e.g. 'claude', 'gemini', 'user')")],
                                content: Annotated[str, Field(description="Journal entry text (max 500 chars)")],
                                entry_type: Annotated[str, Field(description="Entry category: note|annotation|session_start|session_end")] = "note"
                            ) -> str:
                                """Append timestamped entry to agent's journal. Visible in SwarmDesk 3D world. Other agents can read it."""
                                ctx = _create_context()
                                return await func(agent_name=agent_name, content=content, entry_type=entry_type, ctx=ctx)
                            return write_agent_journal

                        elif name == "read_agent_journal":
                            @self.server.tool(description=docstring)
                            async def read_agent_journal(
                                agent_name: Annotated[str, Field(description="Agent identifier to read (e.g. 'claude', 'gemini', 'user')")],
                                limit: Annotated[int, Field(description="Number of recent entries (default: 10, max: 50)")] = 10
                            ) -> str:
                                """Read recent journal entries for any agent. Cross-agent awareness — see what peers are working on."""
                                ctx = _create_context()
                                return await func(agent_name=agent_name, limit=limit, ctx=ctx)
                            return read_agent_journal

                        elif name == "query_todos_near":
                            @self.server.tool(description=docstring)
                            async def query_todos_near(
                                todo_id: Annotated[Optional[str], Field(description="Anchor todo UUID — inherit its district and coordinates")] = None,
                                district: Annotated[Optional[str], Field(description="District label to match (e.g. 'rag', 'ui', 'infra')")] = None,
                                radius: Annotated[float, Field(description="Max Euclidean distance for coordinate matching (default: 2.0)")] = 2.0,
                                limit: Annotated[int, Field(description="Max results (default: 20)")] = 20
                            ) -> str:
                                """Find todos in the same district or within spatial radius. Requires todo_id or district."""
                                ctx = _create_context()
                                return await func(todo_id=todo_id, district=district, radius=radius, limit=limit, ctx=ctx)
                            return query_todos_near

                        elif name == "link_todos":
                            @self.server.tool(description=docstring)
                            async def link_todos(
                                blocker_id: Annotated[str, Field(description="Todo that must complete first")],
                                blocked_id: Annotated[str, Field(description="Todo that depends on blocker_id")]
                            ) -> str:
                                """Mark blocker_id as a dependency of blocked_id. Use query_todos(graph_root=id) to visualize."""
                                ctx = _create_context()
                                return await func(blocker_id=blocker_id, blocked_id=blocked_id, ctx=ctx)
                            return link_todos

                        elif name == "create_quest":
                            @self.server.tool(description=docstring)
                            async def create_quest(
                                name: Annotated[str, Field(description="Quest name, e.g. 'Tag System Overhaul'")],
                                description: Annotated[str, Field(description="Goal statement")],
                                project: Annotated[str, Field(description="Project scope")],
                                chains: Annotated[str, Field(description="JSON array of chains. todos[] must be EXISTING UUIDs — add_todo first, collect IDs, then list them here: [{\"label\": \"Phase 1\", \"todos\": [\"uuid1\", \"uuid2\"], \"parallel\": false, \"gate_todo\": null}]")] = "[]",
                                tags: Annotated[str, Field(description="Comma-separated tags")] = "",
                                success_criteria: Annotated[str, Field(description="Comma-separated success criteria")] = ""
                            ) -> str:
                                """Create a quest — TODOS FIRST: add_todo for each task, collect IDs, then create_quest with chains pre-loaded. todos[] must be existing todo UUIDs."""
                                ctx = _create_context()
                                return await func(name=name, description=description, project=project, chains=chains, tags=tags, success_criteria=success_criteria, ctx=ctx)
                            return create_quest

                        elif name == "check_quest":
                            @self.server.tool(description=docstring)
                            async def check_quest(
                                quest_id: Annotated[str, Field(description="Quest UUID")]
                            ) -> str:
                                """Agent orientation tool. Returns quest progress, per-chain status, next actions, blockers, and summary."""
                                ctx = _create_context()
                                return await func(quest_id=quest_id, ctx=ctx)
                            return check_quest

                        elif name == "list_quests":
                            @self.server.tool(description=docstring)
                            async def list_quests(
                                status: Annotated[str, Field(description="Filter: active|completed|archived|abandoned|all")] = "active",
                                project: Annotated[str, Field(description="Filter by project (optional)")] = "",
                                limit: Annotated[int, Field(description="Max results")] = 20
                            ) -> str:
                                """List quests filtered by status and project."""
                                ctx = _create_context()
                                return await func(status=status, project=project, limit=limit, ctx=ctx)
                            return list_quests

                        elif name == "link_quest":
                            @self.server.tool(description=docstring)
                            async def link_quest(
                                quest_id: Annotated[str, Field(description="Quest UUID")],
                                todo_id: Annotated[str, Field(description="Todo UUID to add")],
                                chain_label: Annotated[str, Field(description="Name of the chain to add to")],
                                position: Annotated[int, Field(description="Insert position (-1 = append)")] = -1
                            ) -> str:
                                """Add a todo to an existing quest chain retroactively."""
                                ctx = _create_context()
                                return await func(quest_id=quest_id, todo_id=todo_id, chain_label=chain_label, position=position, ctx=ctx)
                            return link_quest

                        elif name == "update_quest":
                            @self.server.tool(description=docstring)
                            async def update_quest(
                                quest_id: Annotated[str, Field(description="Quest UUID")],
                                updates: Annotated[str, Field(description="JSON string of fields to update")] = "{}"
                            ) -> str:
                                """Update quest fields (name, description, status, success_criteria, metadata)."""
                                ctx = _create_context()
                                return await func(quest_id=quest_id, updates=updates, ctx=ctx)
                            return update_quest

                    return create_wrapper()

                make_tool(tool_name, tool_info["func"], tool_info["doc"])

    async def run(self):
        """Run the stdio server."""
        logger.info("Starting Omnispindle stdio MCP server with FastMCP")
        await self.server.run_stdio_async()


async def main():
    """Main entry point for stdio server."""
    server = OmniSpindleStdioServer()
    await server.run()


def run():
    """
    Sync console-script entry point (omnispindle-stdio).

    OMNISPINDLE_MODE=api (the default) relays to the hosted service at madnessinteractive.cc.
    local runs the tools in-process against your own MongoDB (MONGODB_URI), for self-hosting;
    nothing written there reaches the website. hybrid and auto have no stdio meaning of their
    own and run as local.
    """
    mode = os.getenv("OMNISPINDLE_MODE", "api").strip().lower()
    if mode == "api":
        from .stdio_relay import serve
        asyncio.run(serve())
        return
    if mode != "local":
        logger.warning(f"OMNISPINDLE_MODE={mode} runs as local in the stdio server (your own MongoDB)")
    asyncio.run(main())


if __name__ == "__main__":
    run()
