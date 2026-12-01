"""Memanto MCP tools.

Each tool is a thin, well-documented wrapper around the Memanto ``SdkClient``.
Tool descriptions are tuned for LLM tool-selection: they start with a verb,
explain *when* to use the tool, and list its non-obvious constraints.

Tools never raise raw Python exceptions back through the MCP transport - they
catch and re-format them so the calling model gets actionable feedback.

Note: this module deliberately does NOT use ``from __future__ import
annotations``. FastMCP evaluates parameter annotations with ``eval_str=True``
at tool-registration time, and we use closure-scoped type aliases (e.g.
``AgentIdField``) that won't resolve once they have been deferred to strings.
"""

import inspect
import logging
import os
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Annotated, Any, Literal, TypeVar

from mcp.server.fastmcp import Context
from memanto.app.constants import (
    VALID_MEMORY_TYPES,
    VALID_PROVENANCE_TYPES,
)
from memanto.app.core import (
    SOURCE_MAX_LENGTH,
    SOURCE_PATTERN,
    is_valid_source,
)
from memanto.app.utils.client_identity import (
    ClientIdentity,
    display_for,
    normalize_tool,
    reset_client,
    set_client,
)
from memanto.app.utils.errors import (
    AgentAlreadyExistsError,
    AgentNotFoundError,
    MemantoError,
    MemoryError,
)
from memanto.app.utils.validation import InputLimits
from pydantic import BaseModel, Field

from memanto_mcp.lifecycle import MemantoLifecycle, NoAgentConfiguredError

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Type aliases pulled from Memanto core so the JSON schema we expose matches
# what the server validates internally. Keeping these as Literals gives the
# calling model a hard enum to pick from.
# ---------------------------------------------------------------------------

MemoryTypeLiteral = Literal[
    "fact",
    "preference",
    "goal",
    "decision",
    "artifact",
    "learning",
    "event",
    "instruction",
    "relationship",
    "context",
    "observation",
    "commitment",
    "error",
]

ProvenanceLiteral = Literal[
    "explicit_statement",
    "inferred",
    "corrected",
    "validated",
    "observed",
    "imported",
]

# Attribution fallback when the transport carries no client identity.
DEFAULT_SOURCE = "mcp-agent"

# A source names the writer of a memory. Memanto keeps it open ("user",
# "agent", "cursor", "codex", ...) but bounded, so reuse core's own rule rather
# than restating it here: the schema we advertise then matches what core will
# accept at write time.
SOURCE_CONSTRAINT = Field(
    default=None,
    description=(
        "Who wrote this memory. Defaults to the connected MCP client "
        "(e.g. 'cursor', 'codex', 'claude-ai'), falling back to "
        f"'{DEFAULT_SOURCE}'. Up to {SOURCE_MAX_LENGTH} letters, digits, "
        "'.', '_', or '-'."
    ),
    max_length=SOURCE_MAX_LENGTH,
    pattern=SOURCE_PATTERN,
)

_SOURCE_SANITIZE_RE = re.compile(r"[^A-Za-z0-9._-]+")

# Hard caps mirroring the Memanto core service (see SdkClient).
_MAX_CONTENT_LENGTH = InputLimits.MAX_TEXT_LENGTH
_MAX_TITLE_LENGTH = 100
_MAX_BATCH_SIZE = 100


# ---------------------------------------------------------------------------
# Structured output models. FastMCP serializes return values to text content,
# but using BaseModel keeps the schema self-documenting and stable.
# ---------------------------------------------------------------------------


class RememberResult(BaseModel):
    """Outcome of storing a single memory."""

    status: str = Field(description="'ok' on success, 'error' otherwise.")
    memory_id: str | None = Field(default=None, description="Memanto-assigned ID.")
    agent_id: str = Field(description="Agent the memory belongs to.")
    namespace: str | None = Field(default=None, description="Underlying namespace.")
    confidence: float | None = Field(default=None, description="Confidence stored.")
    message: str | None = Field(default=None, description="Human-readable detail.")


class BatchMemoryItem(BaseModel):
    """A single memory item in a batch_remember request."""

    content: str = Field(
        description=f"The memory itself - one atomic statement. Max {_MAX_CONTENT_LENGTH} characters.",
        min_length=1,
        max_length=_MAX_CONTENT_LENGTH,
    )
    type: MemoryTypeLiteral = Field(
        description=(
            "Semantic memory type. Use 'preference' for likes/styles, "
            "'fact' for stable factual claims, 'decision' for choices the user "
            "has made, 'goal' for objectives, 'instruction' for explicit how-to "
            "directives, 'event' for things that happened, 'observation' for inferred behavior."
        )
    )
    confidence: float = Field(
        description="How sure you are this is true (0.0-1.0).",
        ge=0.0,
        le=1.0,
    )
    provenance: ProvenanceLiteral = Field(
        description=(
            "How this memory was obtained. 'explicit_statement' means the user "
            "said it; 'inferred' means you deduced it; 'observed' means you saw "
            "it during a tool call; 'corrected' means it overrides an earlier wrong memory."
        )
    )
    title: str | None = Field(
        default=None,
        description="Short label (<= 100 chars). If omitted, derived from content.",
        max_length=_MAX_TITLE_LENGTH,
    )
    tags: list[str] | str | None = Field(
        default=None,
        description="Optional lowercase tag list or comma-separated string for later filtering.",
    )
    source: str | None = Field(
        default=None,
        description="Optional source identifier. If omitted, attributed to the calling client.",
    )


class MemoryHit(BaseModel):
    """A single retrieved memory."""

    id: str | None = None
    type: str | None = None
    title: str | None = None
    content: str | None = None
    confidence: float | None = None
    tags: list[str] = Field(default_factory=list)
    status: str | None = None
    source: str | None = Field(
        default=None, description="Origin of the memory (e.g. user, agent, tool)."
    )
    source_ref: str | None = Field(
        default=None, description="Reference to the source (e.g. file name, tool id)."
    )
    provenance: str | None = Field(
        default=None,
        description="How the memory was obtained (explicit_statement, inferred, ...).",
    )
    created_at: str | None = None
    score: float | None = Field(
        default=None, description="Similarity score when available."
    )


class RecallResult(BaseModel):
    """Outcome of a recall query."""

    status: str
    agent_id: str
    query: str | None = None
    mode: str = Field(
        default="semantic", description="semantic | recent | as_of | changed_since"
    )
    count: int = 0
    memories: list[MemoryHit] = Field(default_factory=list)
    message: str | None = None


class AnswerResult(BaseModel):
    """Outcome of a RAG ``answer`` call."""

    status: str
    agent_id: str
    question: str
    answer: str | None = None
    sources: list[Any] = Field(default_factory=list)
    namespace: str | None = None
    message: str | None = None


class BatchRememberItemResult(BaseModel):
    """Result for one item in a batch memory write."""

    id: str | None = None
    status: str
    error: str | None = None


class BatchRememberResult(BaseModel):
    """Response returned by the batch_remember MCP tool."""

    status: str
    agent_id: str
    namespace: str | None = None
    total_submitted: int = 0
    successful: int = 0
    failed: int = 0
    results: list[BatchRememberItemResult] = Field(default_factory=list)
    message: str | None = None


class AgentInfoResult(BaseModel):
    """Agent metadata returned by MCP admin tools."""

    status: str
    agent_id: str | None = None
    namespace: str | None = None
    pattern: str | None = None
    description: str | None = None
    created_at: str | None = None
    message: str | None = None


class AgentListResult(BaseModel):
    """Collection response for listing Memanto agents."""

    status: str
    count: int = 0
    agents: list[dict[str, Any]] = Field(default_factory=list)
    message: str | None = None


# ---------------------------------------------------------------------------
# Error shaping
# ---------------------------------------------------------------------------


T = TypeVar("T", bound=BaseModel)
# NOTE: we cannot use 'from __future__ import annotations' here (see module docstring)
# so we use traditional type hints.


def _error_payload(model_cls: type[T], message: str, **defaults: Any) -> T:
    """Build a uniform error response of the given result model type."""
    return model_cls(status="error", message=message, **defaults)


def _format_exception(exc: Exception) -> str:
    """Render an exception as a short human-readable string."""
    if isinstance(exc, MemantoError):
        return str(exc.message)
    return f"{type(exc).__name__}: {exc}"


def _project_tags(project: str | None) -> list[str] | None:
    """Tag filter for one project: ``project_<slug>``, as Memanto Cloud writes it.

    Mirrors ``memanto.app.utils.client_identity.project_tag``; kept here so
    this package still works with memanto releases that predate it.
    """
    if project is None:
        return None
    slug = re.sub(r"[^a-z0-9]+", "_", project.lower()).strip("_")
    if not slug:
        raise ValueError("project must contain letters or digits")
    return [("project_" + slug)[:64]]


def _sanitize_source(raw: Any) -> str | None:
    """Coerce a client-supplied name into a valid Memanto source label.

    Client names are free text ("Visual Studio Code", "Claude Code"), so fold
    them to the bounded label shape instead of dropping the attribution.
    """
    if not raw:
        return None
    token = _SOURCE_SANITIZE_RE.sub("-", str(raw).strip().lower()).strip("-")
    return token[:SOURCE_MAX_LENGTH] or None


def _client_source(ctx: Context | None, default_source: str | None = None) -> str:
    """Name the MCP client behind this call so writes stay attributable.

    Clients identify themselves during the initialize handshake ("cursor",
    "codex", "claude-ai", ...), which is exactly the per-writer observability
    Memanto's open ``source`` field is for. Falls back to a generic label when
    no client info reached us (direct calls, clients that omit it).
    """
    if default_source:
        return _sanitize_source(default_source) or DEFAULT_SOURCE

    env_default = os.environ.get("MEMANTO_DEFAULT_SOURCE")
    if env_default:
        return _sanitize_source(env_default) or DEFAULT_SOURCE

    try:
        client_params = ctx.session.client_params if ctx is not None else None
        name = client_params.clientInfo.name if client_params else None
    except AttributeError:
        name = None
    return _sanitize_source(name) or DEFAULT_SOURCE


_NON_TOOL_SOURCES = frozenset(
    {"user", "agent", "human", "conversation", "system", "tool", "mcp-agent"}
)


def _tool_from_source(source: str | None) -> str | None:
    if source and source.strip().lower() not in _NON_TOOL_SOURCES:
        return source.strip()
    return None


def _call_sdk(fn: Callable[..., Any], **kwargs: Any) -> Any:
    """Call an SdkClient method, dropping `source` only if an older memanto (<0.2.31) lacks it."""
    if "source" in kwargs:
        try:
            params = inspect.signature(fn).parameters
            has_var_kw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
            if not has_var_kw and "source" not in params:
                kwargs.pop("source", None)
        except (TypeError, ValueError) as exc:
            # Built-in or non-introspectable callables (e.g. C extensions or
            # certain test doubles) may raise on signature inspection; proceed
            # with the original kwargs rather than failing the tool call.
            logger.debug("Could not inspect signature for %r: %s", fn, exc)
    return fn(**kwargs)


@contextmanager
def _attributed(
    ctx: Context | None,
    default_source: str | None = None,
    explicit_source: str | None = None,
) -> Iterator[str]:
    """Attribute activity logged during this tool call to the MCP client and yield the resolved source.

    The MCP server runs as its own process, so its environment says nothing
    about which editor is driving it unless ``MEMANTO_DEFAULT_SOURCE`` is set.
    Resolving ``explicit_source`` -> ``MEMANTO_DEFAULT_SOURCE`` -> handshake
    ``clientInfo`` here ensures the ``source`` parameter is automatically
    populated and bound on every MCP operation. When ``explicit_source`` is a
    generic writer role (e.g. ``"user"``), the memory keeps ``"user"`` as its
    stored source while activity is still attributed to the calling MCP client.
    """
    client_source = _client_source(ctx, default_source)
    resolved_source = explicit_source or client_source
    tool_name = _tool_from_source(explicit_source) or _tool_from_source(client_source)
    if not tool_name:
        yield resolved_source
        return
    slug = normalize_tool(tool_name)
    token = set_client(ClientIdentity(tool=slug, display=display_for(slug)))
    try:
        yield resolved_source
    finally:
        reset_client(token)


def _normalize_tags(raw: Any) -> list[str]:
    """Accept MCP client tag shapes while preserving SDK list semantics."""
    if raw is None:
        return []
    if isinstance(raw, str):
        return [tag.strip() for tag in raw.split(",") if tag.strip()]
    if isinstance(raw, list):
        return [str(tag).strip() for tag in raw if str(tag).strip()]
    tag = str(raw).strip()
    return [tag] if tag else []


# ---------------------------------------------------------------------------
# Tool registration
# ---------------------------------------------------------------------------


def register_tools(mcp: Any, lifecycle: MemantoLifecycle) -> None:
    """Register every Memanto MCP tool against the given FastMCP instance.

    Imported lazily so tests can swap out the lifecycle implementation.
    """

    settings = lifecycle.settings
    default_source = getattr(settings, "default_source", None)
    default_hint = " (defaults to the agent active in Memanto on this computer" + (
        f", else '{settings.default_agent_id}')" if settings.default_agent_id else ")"
    )

    AgentIdField = Annotated[
        str | None,
        Field(
            default=None,
            description=(
                "Memanto agent identifier the memory belongs to" + default_hint + "."
            ),
        ),
    ]

    # ============================================================ #
    # remember
    # ============================================================ #
    @mcp.tool(
        name="remember",
        description=(
            "Save one durable piece of information to long-term memory so it "
            "is available in future sessions. Call this on your own, without "
            "waiting for the user to say 'remember', whenever:\n"
            "- the user states a rule or standing instruction ('never push "
            "without asking me', 'always use pnpm')\n"
            "- the user states a preference or makes a decision\n"
            "- a goal, deadline or commitment is agreed\n"
            "- you learn a stable fact about the user, the project or its "
            "setup\n"
            "- a bug fix, failed attempt or correction teaches a lesson "
            "worth keeping\n"
            "Write one short, general statement ('Ask the user before any git "
            "push'), not a transcript. Skip small talk and one-off details. "
            "For important items, a quick `recall` first avoids duplicates. "
            f"Content is capped at {_MAX_CONTENT_LENGTH} characters."
        ),
    )
    def remember(
        content: Annotated[
            str,
            Field(
                description=(
                    "The memory itself - one atomic statement. "
                    f"Max {_MAX_CONTENT_LENGTH} characters."
                ),
                min_length=1,
                max_length=_MAX_CONTENT_LENGTH,
            ),
        ],
        type: Annotated[
            MemoryTypeLiteral,
            Field(
                description=(
                    "Semantic memory type. Use 'preference' for likes/styles, "
                    "'fact' for stable factual claims, 'decision' for choices "
                    "the user has made, 'goal' for objectives, 'instruction' "
                    "for explicit how-to directives, 'event' for things that "
                    "happened, 'observation' for inferred behavior."
                ),
            ),
        ],
        confidence: Annotated[
            float,
            Field(
                description=(
                    "How sure you are this is true (0.0-1.0). Use 1.0 only "
                    "for things the user stated explicitly. 0.6-0.8 is a "
                    "sensible default for inferred information."
                ),
                ge=0.0,
                le=1.0,
            ),
        ],
        provenance: Annotated[
            ProvenanceLiteral,
            Field(
                description=(
                    "How this memory was obtained. 'explicit_statement' means "
                    "the user said it; 'inferred' means you deduced it; "
                    "'observed' means you saw it during a tool call; "
                    "'corrected' means it overrides an earlier wrong memory."
                ),
            ),
        ],
        title: Annotated[
            str | None,
            Field(
                default=None,
                description=(
                    "Short label (<= 100 chars). If omitted, derived from content."
                ),
                max_length=_MAX_TITLE_LENGTH,
            ),
        ] = None,
        tags: Annotated[
            list[str] | None,
            Field(
                default=None,
                description="Optional lowercase tag list for later filtering.",
            ),
        ] = None,
        source: Annotated[str | None, SOURCE_CONSTRAINT] = None,
        agent_id: AgentIdField = None,
        ctx: Context | None = None,
    ) -> RememberResult:
        """Store a single memory for the resolved agent."""
        try:
            with _attributed(ctx, default_source, source) as resolved_source:
                resolved = lifecycle.resolve_agent_id(agent_id)
                client = lifecycle.ensure_ready(resolved)
                resolved_title = title or (
                    content[: _MAX_TITLE_LENGTH - 3] + "..."
                    if len(content) > _MAX_TITLE_LENGTH
                    else content
                )
                result = client.remember(
                    agent_id=resolved,
                    memory_type=type,
                    title=resolved_title,
                    content=content,
                    confidence=confidence,
                    tags=_normalize_tags(tags),
                    source=resolved_source,
                    provenance=provenance,
                )
                return RememberResult(
                    status="ok",
                    memory_id=result.get("memory_id"),
                    agent_id=resolved,
                    namespace=result.get("namespace"),
                    confidence=result.get("confidence", confidence),
                )
        except NoAgentConfiguredError as exc:
            return _error_payload(RememberResult, str(exc), agent_id=agent_id or "")
        except Exception as exc:
            logger.exception("remember failed")
            return _error_payload(
                RememberResult,
                _format_exception(exc),
                agent_id=agent_id or settings.default_agent_id or "",
            )

    # ============================================================ #
    # batch_remember
    # ============================================================ #
    @mcp.tool(
        name="batch_remember",
        description=(
            "Store many memories at once (up to 100). Use this when you have "
            "a list of independent facts to persist - e.g. extracting "
            "structured data from a document. For a single item, prefer "
            "`remember`."
        ),
    )
    def batch_remember(
        memories: Annotated[
            list[BatchMemoryItem],
            Field(
                description=(
                    "List of memory items. Each item requires 'content', 'type', "
                    "'confidence' (0.0-1.0), and 'provenance' (same allowed values "
                    "as `remember`); 'title', 'tags', and 'source' are optional "
                    "(missing source is attributed to the calling client). Max 100 items."
                ),
                min_length=1,
                max_length=_MAX_BATCH_SIZE,
            ),
        ],
        agent_id: AgentIdField = None,
        ctx: Context | None = None,
    ) -> BatchRememberResult:
        """Validate and store multiple memories for the resolved agent."""
        try:
            with _attributed(ctx, default_source) as batch_default_source:
                resolved = lifecycle.resolve_agent_id(agent_id)
                # Validate before round-trip so we fail fast with a clear error.
                normalized_memories: list[dict[str, Any]] = []
                for i, raw_item in enumerate(memories):
                    if isinstance(raw_item, BaseModel):
                        item = raw_item.model_dump()
                    elif isinstance(raw_item, dict):
                        item = dict(raw_item)
                    else:
                        raise ValueError(
                            f"memories[{i}] must be an object, got {type(raw_item).__name__}"
                        )
                    if "content" not in item or not str(item["content"]).strip():
                        raise ValueError(
                            f"memories[{i}] is missing required field 'content'"
                        )
                    m_type = item.get("type")
                    if m_type not in VALID_MEMORY_TYPES:
                        raise ValueError(
                            f"memories[{i}] is missing required valid field 'type'. "
                            f"Choose one of: {sorted(VALID_MEMORY_TYPES)}"
                        )

                    if "confidence" not in item:
                        raise ValueError(
                            f"memories[{i}] is missing required field 'confidence' (0.0-1.0)"
                        )

                    prov = item.get("provenance")
                    if prov not in VALID_PROVENANCE_TYPES:
                        raise ValueError(
                            f"memories[{i}] is missing required valid field 'provenance'. "
                            f"Choose one of: {sorted(VALID_PROVENANCE_TYPES)}"
                        )
                    src = item.get("source") or batch_default_source
                    if not is_valid_source(src):
                        raise ValueError(
                            f"memories[{i}].source={src!r} is not valid. Use up to "
                            f"{SOURCE_MAX_LENGTH} letters, digits, '.', '_', or '-'."
                        )
                    normalized_item = dict(item)
                    normalized_item["tags"] = _normalize_tags(item.get("tags"))
                    # The SDK defaults a missing source to "user"; attribute the
                    # write to the calling client instead, like `remember` does.
                    normalized_item["source"] = src
                    normalized_memories.append(normalized_item)

                client = lifecycle.ensure_ready(resolved)
                result = _call_sdk(
                    client.batch_remember,
                    agent_id=resolved,
                    memories=normalized_memories,
                    source=batch_default_source,
                )
                sub_results = _to_batch_item_results(result.get("results"))
                return BatchRememberResult(
                    status="ok",
                    agent_id=resolved,
                    namespace=result.get("namespace"),
                    total_submitted=result.get("total_submitted", len(memories)),
                    successful=result.get("successful", 0),
                    failed=result.get("failed", 0),
                    results=sub_results,
                )
        except NoAgentConfiguredError as exc:
            return _error_payload(
                BatchRememberResult, str(exc), agent_id=agent_id or ""
            )
        except Exception as exc:
            logger.exception("batch_remember failed")
            return _error_payload(
                BatchRememberResult,
                _format_exception(exc),
                agent_id=agent_id or settings.default_agent_id or "",
            )

    # ============================================================ #
    # recall
    # ============================================================ #
    @mcp.tool(
        name="recall",
        description=(
            "Search long-term memory for relevant context (semantic search, "
            "top-N results). Call this on your own, without waiting to be "
            "asked:\n"
            "- at the start of a new task or topic, before writing code or "
            "running commands, to pick up the user's rules, preferences and "
            "earlier decisions\n"
            "- when the user refers to earlier work ('like last time', 'the "
            "bug we fixed')\n"
            "- before choosing a library, pattern or convention the user "
            "hasn't specified\n"
            "- before asking the user for something they may have told you "
            "before\n"
            "Use a natural-language query ('what are the user's rules for "
            "git?'), not keywords."
        ),
    )
    def recall(
        query: Annotated[
            str,
            Field(
                description="Natural-language search query.",
                min_length=1,
                max_length=2000,
            ),
        ],
        limit: Annotated[
            int,
            Field(
                description="Max number of memories to return (1-100).",
                ge=1,
                le=100,
            ),
        ] = 10,
        type: Annotated[
            list[MemoryTypeLiteral] | None,
            Field(
                default=None,
                description=(
                    "Optional type filter - e.g. ['preference'] to only "
                    "retrieve user preferences."
                ),
            ),
        ] = None,
        min_similarity: Annotated[
            float | None,
            Field(
                default=None,
                ge=0.0,
                le=1.0,
                description=(
                    "Minimum similarity score 0-1. Applied by the search "
                    "backend, so the top-N is filled with results that pass "
                    "the threshold. Defaults to the server config value."
                ),
            ),
        ] = None,
        project: Annotated[
            str | None,
            Field(
                default=None,
                max_length=200,
                description=(
                    "Optional: only memories saved from this project (its git "
                    "folder name, e.g. 'memanto'). Memanto Cloud tags each "
                    "memory with the project it was saved from. Omit to search "
                    "every project."
                ),
            ),
        ] = None,
        agent_id: AgentIdField = None,
        ctx: Context | None = None,
    ) -> RecallResult:
        """Search memories semantically for the resolved agent."""
        try:
            with _attributed(ctx, default_source) as resolved_source:
                resolved = lifecycle.resolve_agent_id(agent_id)
                client = lifecycle.ensure_ready(resolved)
                result = _call_sdk(
                    client.recall,
                    agent_id=resolved,
                    query=query,
                    limit=limit,
                    type=list(type) if type else None,
                    tags=_project_tags(project),
                    min_similarity=min_similarity,
                    source=resolved_source,
                )
                hits = [_to_memory_hit(m) for m in result.get("memories", [])]
                return RecallResult(
                    status="ok",
                    agent_id=resolved,
                    query=query,
                    mode="semantic",
                    count=len(hits),
                    memories=hits,
                )
        except NoAgentConfiguredError as exc:
            return _error_payload(
                RecallResult, str(exc), agent_id=agent_id or "", query=query
            )
        except Exception as exc:
            logger.exception("recall failed")
            return _error_payload(
                RecallResult,
                _format_exception(exc),
                agent_id=agent_id or settings.default_agent_id or "",
                query=query,
            )

    # ============================================================ #
    # recall_recent
    # ============================================================ #
    @mcp.tool(
        name="recall_recent",
        description=(
            "Return the most recently stored memories (newest first). Use "
            "this to surface fresh context - e.g. 'what did we just decide?' "
            "- when you don't have a specific search query."
        ),
    )
    def recall_recent(
        limit: Annotated[
            int,
            Field(description="Max number of memories to return.", ge=1, le=100),
        ] = 10,
        type: Annotated[
            list[MemoryTypeLiteral] | None,
            Field(default=None, description="Optional type filter."),
        ] = None,
        agent_id: AgentIdField = None,
        ctx: Context | None = None,
    ) -> RecallResult:
        """Return the most recent memories for the resolved agent."""
        try:
            with _attributed(ctx, default_source) as resolved_source:
                resolved = lifecycle.resolve_agent_id(agent_id)
                client = lifecycle.ensure_ready(resolved)
                result = _call_sdk(
                    client.recall_recent,
                    agent_id=resolved,
                    limit=limit,
                    type=list(type) if type else None,
                    source=resolved_source,
                )
                hits = [_to_memory_hit(m) for m in result.get("memories", [])]
                return RecallResult(
                    status="ok",
                    agent_id=resolved,
                    mode="recent",
                    count=len(hits),
                    memories=hits,
                )
        except NoAgentConfiguredError as exc:
            return _error_payload(RecallResult, str(exc), agent_id=agent_id or "")
        except Exception as exc:
            logger.exception("recall_recent failed")
            return _error_payload(
                RecallResult,
                _format_exception(exc),
                agent_id=agent_id or settings.default_agent_id or "",
            )

    # ============================================================ #
    # recall_as_of
    # ============================================================ #
    @mcp.tool(
        name="recall_as_of",
        description=(
            "Point-in-time recall: return only memories that were known "
            "before the given timestamp. Use this when the user asks "
            "historical questions like 'what did we know on 2025-11-01?' or "
            "to reconstruct context at a previous moment."
        ),
    )
    def recall_as_of(
        as_of: Annotated[
            str,
            Field(
                description=(
                    "Cutoff timestamp. Accepts YYYY-MM-DD (interpreted as end "
                    "of that day) or full ISO 8601 e.g. 2025-11-01T14:30:00Z."
                ),
                min_length=1,
            ),
        ],
        limit: Annotated[int, Field(ge=1, le=100)] = 10,
        type: Annotated[
            list[MemoryTypeLiteral] | None,
            Field(default=None, description="Optional type filter."),
        ] = None,
        agent_id: AgentIdField = None,
        ctx: Context | None = None,
    ) -> RecallResult:
        """Recall memories that were valid at a point in time."""
        try:
            with _attributed(ctx, default_source) as resolved_source:
                resolved = lifecycle.resolve_agent_id(agent_id)
                client = lifecycle.ensure_ready(resolved)
                result = _call_sdk(
                    client.recall_as_of,
                    agent_id=resolved,
                    as_of=as_of,
                    limit=limit,
                    type=list(type) if type else None,
                    source=resolved_source,
                )
                hits = [_to_memory_hit(m) for m in result.get("memories", [])]
                return RecallResult(
                    status="ok",
                    agent_id=resolved,
                    mode="as_of",
                    count=len(hits),
                    memories=hits,
                    message=f"as_of={as_of}",
                )
        except NoAgentConfiguredError as exc:
            return _error_payload(RecallResult, str(exc), agent_id=agent_id or "")
        except Exception as exc:
            logger.exception("recall_as_of failed")
            return _error_payload(
                RecallResult,
                _format_exception(exc),
                agent_id=agent_id or settings.default_agent_id or "",
            )

    # ============================================================ #
    # recall_changed_since
    # ============================================================ #
    @mcp.tool(
        name="recall_changed_since",
        description=(
            "Differential retrieval: return memories created or updated "
            "after the given timestamp. Use this for 'what's new since X?' "
            "or to catch up on activity between sessions."
        ),
    )
    def recall_changed_since(
        since: Annotated[
            str,
            Field(
                description=(
                    "Lower-bound timestamp. Accepts YYYY-MM-DD (start of day) "
                    "or full ISO 8601 e.g. 2025-11-01T00:00:00Z."
                ),
                min_length=1,
            ),
        ],
        limit: Annotated[int, Field(ge=1, le=100)] = 10,
        type: Annotated[
            list[MemoryTypeLiteral] | None,
            Field(default=None, description="Optional type filter."),
        ] = None,
        agent_id: AgentIdField = None,
        ctx: Context | None = None,
    ) -> RecallResult:
        """Recall memories changed after the supplied timestamp."""
        try:
            with _attributed(ctx, default_source) as resolved_source:
                resolved = lifecycle.resolve_agent_id(agent_id)
                client = lifecycle.ensure_ready(resolved)
                result = _call_sdk(
                    client.recall_changed_since,
                    agent_id=resolved,
                    since=since,
                    limit=limit,
                    type=list(type) if type else None,
                    source=resolved_source,
                )
                hits = [_to_memory_hit(m) for m in result.get("memories", [])]
                return RecallResult(
                    status="ok",
                    agent_id=resolved,
                    mode="changed_since",
                    count=len(hits),
                    memories=hits,
                    message=f"since={since}",
                )
        except NoAgentConfiguredError as exc:
            return _error_payload(RecallResult, str(exc), agent_id=agent_id or "")
        except Exception as exc:
            logger.exception("recall_changed_since failed")
            return _error_payload(
                RecallResult,
                _format_exception(exc),
                agent_id=agent_id or settings.default_agent_id or "",
            )

    # ============================================================ #
    # answer (RAG)
    # ============================================================ #
    @mcp.tool(
        name="answer",
        description=(
            "Ask a natural-language question and get an LLM-generated answer "
            "grounded ONLY in the agent's stored memories (RAG). Prefer this "
            "over `recall` when you need a synthesized answer rather than a "
            "ranked list, e.g. 'what did we decide about X?'. Returns the "
            "answer text plus the supporting memory sources."
        ),
    )
    def answer(
        question: Annotated[
            str,
            Field(description="The question to answer.", min_length=1, max_length=2000),
        ],
        limit: Annotated[
            int | None,
            Field(
                default=None,
                ge=1,
                le=100,
                description="Number of context memories to retrieve. Defaults to server config.",
            ),
        ] = None,
        temperature: Annotated[
            float | None,
            Field(
                default=None,
                ge=0.0,
                le=2.0,
                description="LLM temperature. Defaults to server config.",
            ),
        ] = None,
        kiosk_mode: Annotated[
            bool | None,
            Field(
                default=None,
                description=(
                    "If true, refuses to answer when no memory clears the "
                    "similarity threshold (useful for strictly grounded "
                    "applications). Defaults to the server config value."
                ),
            ),
        ] = None,
        agent_id: AgentIdField = None,
        ctx: Context | None = None,
    ) -> AnswerResult:
        """Answer a question using memories from the resolved agent."""
        try:
            with _attributed(ctx, default_source) as resolved_source:
                resolved = lifecycle.resolve_agent_id(agent_id)
                client = lifecycle.ensure_ready(resolved)
                result = _call_sdk(
                    client.answer,
                    agent_id=resolved,
                    question=question,
                    limit=limit,
                    temperature=temperature,
                    kiosk_mode=kiosk_mode,
                    source=resolved_source,
                )
                return AnswerResult(
                    status="ok",
                    agent_id=resolved,
                    question=question,
                    answer=result.get("answer"),
                    sources=result.get("sources", []),
                    namespace=result.get("namespace"),
                )
        except NoAgentConfiguredError as exc:
            return _error_payload(
                AnswerResult, str(exc), agent_id=agent_id or "", question=question
            )
        except Exception as exc:
            logger.exception("answer failed")
            return _error_payload(
                AnswerResult,
                _format_exception(exc),
                agent_id=agent_id or settings.default_agent_id or "",
                question=question,
            )

    # ============================================================ #
    # Optional agent administration tools
    # ============================================================ #
    if settings.expose_admin_tools:
        _register_admin_tools(mcp, lifecycle)


def _register_admin_tools(mcp: Any, lifecycle: MemantoLifecycle) -> None:
    """Optional agent lifecycle tools, gated by MEMANTO_EXPOSE_ADMIN."""

    @mcp.tool(
        name="create_agent",
        description=(
            "Create a new Memanto agent (memory namespace). Most users only "
            "need one agent per project - it is fine to leave this disabled "
            "and rely on auto-create."
        ),
    )
    def create_agent(
        agent_id: Annotated[
            str,
            Field(
                description="Unique agent id (letters, numbers, '-', '_').",
                min_length=1,
                max_length=64,
            ),
        ],
        pattern: Annotated[
            Literal["support", "project", "tool"],
            Field(description="Agent pattern - affects default behaviors."),
        ] = "tool",
        description: Annotated[
            str | None,
            Field(default=None, description="Optional human-readable description."),
        ] = None,
    ) -> AgentInfoResult:
        """Create a Memanto agent through the admin client."""
        try:
            agent = lifecycle.client.create_agent(
                agent_id=agent_id, pattern=pattern, description=description
            )
            return AgentInfoResult(
                status="ok",
                agent_id=agent.get("agent_id"),
                namespace=agent.get("namespace"),
                pattern=agent.get("pattern"),
                description=agent.get("description"),
                created_at=str(agent.get("created_at"))
                if agent.get("created_at")
                else None,
            )
        except AgentAlreadyExistsError as exc:
            return AgentInfoResult(
                status="exists",
                agent_id=agent_id,
                message=exc.message,
            )
        except Exception as exc:
            logger.exception("create_agent failed")
            return _error_payload(
                AgentInfoResult, _format_exception(exc), agent_id=agent_id
            )

    @mcp.tool(
        name="list_agents",
        description="List every Memanto agent visible to the current API key.",
    )
    def list_agents() -> AgentListResult:
        """List available Memanto agents through the admin client."""
        try:
            # SdkClient returned a bare list of agents up to memanto 0.2.12 and
            # a {"agents", "count", "warnings"} envelope after it. Both are in
            # our supported range, so accept either. The warnings flag agents
            # whose local metadata could not be read: surface them instead of
            # silently reporting a short list.
            response = lifecycle.client.list_agents()
            if isinstance(response, dict):
                agents = response.get("agents", [])
                count = response.get("count", len(agents))
                warnings = response.get("warnings", [])
            else:
                agents = list(response)
                count = len(agents)
                warnings = []
            return AgentListResult(
                status="ok",
                count=count,
                agents=agents,
                message="; ".join(warnings) if warnings else None,
            )
        except Exception as exc:
            logger.exception("list_agents failed")
            return _error_payload(AgentListResult, _format_exception(exc))

    @mcp.tool(
        name="get_agent",
        description="Look up an agent's metadata by id.",
    )
    def get_agent(
        agent_id: Annotated[
            str, Field(description="Agent id to look up.", min_length=1)
        ],
    ) -> AgentInfoResult:
        """Fetch one Memanto agent by identifier."""
        try:
            agent = lifecycle.client.get_agent(agent_id)
            return AgentInfoResult(
                status="ok",
                agent_id=agent.get("agent_id"),
                namespace=agent.get("namespace"),
                pattern=agent.get("pattern"),
                description=agent.get("description"),
                created_at=str(agent.get("created_at"))
                if agent.get("created_at")
                else None,
            )
        except AgentNotFoundError as exc:
            return AgentInfoResult(
                status="not_found", agent_id=agent_id, message=exc.message
            )
        except Exception as exc:
            logger.exception("get_agent failed")
            return _error_payload(
                AgentInfoResult, _format_exception(exc), agent_id=agent_id
            )

    @mcp.tool(
        name="delete_agent",
        description=(
            "Delete a Memanto agent. On Memanto local, memories in Moorcheh "
            "are kept unless delete_memories=True. On Memanto Cloud, deleting "
            "an agent always deletes its memories, so delete_memories=True is "
            "required."
        ),
    )
    def delete_agent(
        agent_id: Annotated[
            str, Field(description="Agent id to delete.", min_length=1)
        ],
        delete_memories: Annotated[
            bool,
            Field(
                description=(
                    "Also permanently delete the agent's memories (required "
                    "on Memanto Cloud)."
                )
            ),
        ] = False,
    ) -> AgentInfoResult:
        """Delete one Memanto agent by identifier."""
        try:
            lifecycle.client.delete_agent(agent_id, delete_memories=delete_memories)
            return AgentInfoResult(status="ok", agent_id=agent_id, message="deleted")
        except AgentNotFoundError as exc:
            return AgentInfoResult(
                status="not_found", agent_id=agent_id, message=exc.message
            )
        except Exception as exc:
            logger.exception("delete_agent failed")
            return _error_payload(
                AgentInfoResult, _format_exception(exc), agent_id=agent_id
            )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _to_memory_hit(raw: dict[str, Any]) -> MemoryHit:
    """Map a Memanto recall result row into the MCP MemoryHit shape.

    Memanto returns slightly different keys across endpoints (e.g. ``score``
    vs ``similarity_score``). We coalesce them here so tool consumers see a
    stable schema.
    """
    return MemoryHit(
        id=str(raw.get("id")) if raw.get("id") is not None else None,
        type=raw.get("type"),
        title=raw.get("title"),
        content=raw.get("content"),
        confidence=raw.get("confidence"),
        tags=list(raw.get("tags") or []),
        status=raw.get("status"),
        source=raw.get("source"),
        source_ref=raw.get("source_ref"),
        provenance=raw.get("provenance"),
        created_at=str(raw.get("created_at")) if raw.get("created_at") else None,
        score=(
            raw.get("score")
            if raw.get("score") is not None
            else raw.get("similarity_score")
        ),
    )


def _string_or_none(value: Any) -> str | None:
    return str(value) if value is not None else None


def _to_batch_item_results(raw_results: Any) -> list[BatchRememberItemResult]:
    """Normalize per-item batch results, failing fast on malformed data."""
    if not isinstance(raw_results, list):
        raise MemoryError(
            message="Data corruption detected: Received malformed batch result array from storage layer in MCP integration.",
            details={"items_preview": str(raw_results)[:100]},
        )

    items: list[BatchRememberItemResult] = []
    for raw in raw_results:
        if not isinstance(raw, dict):
            raise MemoryError(
                message="Data corruption detected: Received malformed batch result from storage layer in MCP integration.",
                details={"item_preview": str(raw)[:100]},
            )
        try:
            items.append(
                BatchRememberItemResult(
                    id=_string_or_none(raw.get("id")),
                    status=str(raw.get("status") or "queued"),
                    error=_string_or_none(raw.get("error")),
                )
            )
        except (TypeError, ValueError):
            continue
    return items
