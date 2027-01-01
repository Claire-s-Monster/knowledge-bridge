"""Domain service for knowledge-bridge.

Orchestrates promotion, retrieval, feedback, and webhook operations.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime
from typing import Any, Literal
from uuid import uuid4

from knowledge_bridge.clients.knowledge_store import KnowledgeStoreClient
from knowledge_bridge.clients.session_intel import SessionIntelligenceClient
from knowledge_bridge.persistence.base import BaseDatabaseBackend
from knowledge_bridge.webhooks.emitter import WebhookEmitter
from knowledge_bridge.webhooks.events import EventType

from .models import (
    BatchPromotionResult,
    FeedbackReport,
    KnowledgeMatch,
    PrimingResult,
    PromotionResult,
    SessionData,
    StagedEntry,
    WebhookRegistration,
)

logger = logging.getLogger(__name__)


class KnowledgeBridgeService:
    """Domain service for knowledge-bridge operations."""

    # Confidence threshold for immediate promotion (vs staging)
    IMMEDIATE_PROMOTION_THRESHOLD = 0.8

    def __init__(
        self,
        database: BaseDatabaseBackend,
        session_client: SessionIntelligenceClient,
        knowledge_store_client: KnowledgeStoreClient,
        webhook_emitter: WebhookEmitter,
    ) -> None:
        """Initialize service with dependencies.

        Args:
            database: Database backend.
            session_client: Session-intelligence HTTP client.
            knowledge_store_client: Knowledge-store HTTP client.
            webhook_emitter: Webhook emitter for events.
        """
        self.database = database
        self.session_client = session_client
        self.knowledge_store_client = knowledge_store_client
        self.webhook_emitter = webhook_emitter

    @staticmethod
    def _already_processed(learning_id: str | None) -> PromotionResult:
        """Result for a session-intelligence learning that is already staged."""
        return PromotionResult(
            success=True,
            entry_id="",
            status="already_processed",
            reason=f"Learning {learning_id} was already processed",
        )

    @staticmethod
    def _normalize_confidence(value: Any) -> float:
        """Coerce an explicit confidence to a float in 0..1, else 0.0."""
        if isinstance(value, bool):
            logger.debug("batch_promote invalid confidence %r treated as 0.0", value)
            return 0.0
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            number = math.nan
        if not math.isfinite(number) or not 0.0 <= number <= 1.0:
            logger.debug("batch_promote invalid confidence %r treated as 0.0", value)
            return 0.0
        return number

    def _validate_staging_entry(self, content: dict[str, Any]) -> tuple[bool, str]:
        """Validate that entry has required fields for promotion.

        Args:
            content: Entry content to validate.

        Returns:
            Tuple of (is_valid, error_message).
        """
        # Check for problem/pattern field
        has_problem = any(key in content for key in ["problem", "problem_pattern", "pattern"])
        if not has_problem:
            return False, "Missing required field: problem, problem_pattern, or pattern"

        # Check for solution field
        if "solution" not in content or not content.get("solution"):
            return False, "Missing required field: solution"

        # Validate non-empty strings
        problem = content.get("problem") or content.get("problem_pattern") or content.get("pattern")
        if not isinstance(problem, str) or not problem.strip():
            return False, "Problem field must be a non-empty string"

        solution = content.get("solution")
        if not isinstance(solution, str) or not solution.strip():
            return False, "Solution field must be a non-empty string"

        return True, ""

    # ===== Promotion Flow =====

    async def promote_learning(
        self,
        source: Literal["session-intelligence", "direct"],
        learning_id: str | None = None,
        content: dict[str, Any] | None = None,
        promotion_type: Literal["immediate", "staged"] = "staged",
    ) -> PromotionResult:
        """Promote a learning to UCKN or staging queue.

        Args:
            source: Where the learning comes from.
            learning_id: If from session-intelligence, the learning ID.
            content: The learning content. Required for direct; for session-intelligence,
                skips re-fetching the learning by ID.
            promotion_type: Whether to promote immediately or stage for review.

        Returns:
            PromotionResult with status and entry ID.
        """
        # Get the learning content
        if source == "session-intelligence":
            if not learning_id:
                return PromotionResult(
                    success=False,
                    entry_id="",
                    status="rejected",
                    reason="learning_id required for session-intelligence source",
                )

            if content is None:
                learning = await self.session_client.get_learning(learning_id)
                if not learning:
                    return PromotionResult(
                        success=False,
                        entry_id="",
                        status="rejected",
                        reason=f"Learning {learning_id} not found in session-intelligence",
                    )
                content = learning
        elif source == "direct":
            if not content:
                return PromotionResult(
                    success=False,
                    entry_id="",
                    status="rejected",
                    reason="content required for direct source",
                )
        else:
            return PromotionResult(
                success=False,
                entry_id="",
                status="rejected",
                reason=f"Unknown source: {source}",
            )

        # Validate entry content
        is_valid, error_msg = self._validate_staging_entry(content)
        if not is_valid:
            return PromotionResult(
                success=False,
                entry_id="",
                status="rejected",
                reason=f"Invalid entry: {error_msg}",
            )

        # Generate entry ID
        entry_id = f"kb-{uuid4().hex[:12]}"

        # Decide on immediate vs staged
        if promotion_type == "immediate":
            # Cheap early skip so a known duplicate is not sent to UCKN; the
            # atomic insert below is what guarantees correctness.
            if (
                source == "session-intelligence"
                and learning_id
                and await self.database.staged_source_exists(source, learning_id)
            ):
                return self._already_processed(learning_id)

            # Promote directly to UCKN
            result = await self.knowledge_store_client.promote(content)
            uckn_id = result.get("id", entry_id)

            # Save to staging as promoted
            saved = await self.database.save_staged_entry(
                {
                    "id": entry_id,
                    "source": source,
                    "source_id": learning_id,
                    "content": content,
                    "status": "promoted",
                    "promoted_to": uckn_id,
                }
            )
            if not saved:
                return self._already_processed(learning_id)

            # Emit event
            await self.webhook_emitter.emit(
                EventType.LEARNING_PROMOTED,
                {
                    "entry_id": entry_id,
                    "uckn_id": uckn_id,
                    "source": source,
                    "content": content,
                },
            )

            return PromotionResult(
                success=True,
                entry_id=uckn_id,
                status="promoted",
                reason="Immediately promoted to UCKN",
            )
        else:
            # Stage for review
            saved = await self.database.save_staged_entry(
                {
                    "id": entry_id,
                    "source": source,
                    "source_id": learning_id,
                    "content": content,
                    "status": "pending",
                }
            )
            if not saved:
                return self._already_processed(learning_id)

            # Emit event
            await self.webhook_emitter.emit(
                EventType.LEARNING_STAGED,
                {
                    "entry_id": entry_id,
                    "source": source,
                    "content": content,
                },
            )

            return PromotionResult(
                success=True,
                entry_id=entry_id,
                status="staged",
                reason="Added to staging queue for curator review",
            )

    async def batch_promote(
        self,
        session_id: str,
        filter_config: dict[str, Any] | None = None,
    ) -> BatchPromotionResult:
        """Batch promote learnings from a session.

        Args:
            session_id: Session ID to fetch learnings from.
            filter_config: Optional filter (min_confidence, categories, etc.).

        Returns:
            BatchPromotionResult with statistics.
        """
        filter_config = filter_config or {}
        min_confidence = filter_config.get("min_confidence", 0.5)
        categories = filter_config.get("categories", [])

        # Get all learnings from session
        learnings = await self.session_client.get_session_learnings(session_id)

        if not learnings:
            logger.info(
                "batch_promote session=%r total=0 staged=0 promoted=0 rejected=0",
                session_id,
            )
            return BatchPromotionResult(
                total_learnings=0,
                promoted_immediately=0,
                staged_for_review=0,
                rejected=0,
                details=[],
            )

        if not await self.database.session_dedupe_index_present():
            reason = (
                "Dedupe index idx_staging_si_source_id is missing (duplicate "
                "session-intelligence rows in staging_queue?); staging disabled"
            )
            logger.error("batch_promote session=%r failing closed: %s", session_id, reason)
            return BatchPromotionResult(
                total_learnings=len(learnings),
                promoted_immediately=0,
                staged_for_review=0,
                rejected=len(learnings),
                details=[
                    PromotionResult(success=False, entry_id="", status="rejected", reason=reason)
                    for _ in learnings
                ],
            )

        results: list[PromotionResult] = []
        promoted = 0
        staged = 0
        rejected = 0
        already_processed = 0

        for learning in learnings:
            # Apply filters
            confidence = self._normalize_confidence(learning.get("confidence", 0.5))
            category = learning.get("category", "")

            if confidence < min_confidence:
                reason = f"Confidence {confidence} below threshold {min_confidence}"
                logger.debug("batch_promote rejected learning %r: %r", learning.get("id"), reason)
                results.append(
                    PromotionResult(
                        success=False,
                        entry_id="",
                        status="rejected",
                        reason=reason,
                    )
                )
                rejected += 1
                continue

            if categories and category not in categories:
                reason = f"Category {category} not in filter {categories}"
                logger.debug(
                    "batch_promote rejected learning %r (category %r): %r",
                    learning.get("id"),
                    category,
                    reason,
                )
                results.append(
                    PromotionResult(
                        success=False,
                        entry_id="",
                        status="rejected",
                        reason=reason,
                    )
                )
                rejected += 1
                continue

            # Determine promotion type
            promotion_type: Literal["immediate", "staged"] = (
                "immediate" if confidence >= self.IMMEDIATE_PROMOTION_THRESHOLD else "staged"
            )

            learning_id = learning.get("id")
            if learning_id and await self.database.staged_source_exists(
                "session-intelligence", learning_id
            ):
                logger.debug("batch_promote skip already-processed learning %r", learning_id)
                already_processed += 1
                continue

            result = await self.promote_learning(
                source="session-intelligence",
                learning_id=learning_id,
                content=learning,
                promotion_type=promotion_type,
            )
            if result.status == "already_processed":
                already_processed += 1
                continue
            results.append(result)

            if result.status == "promoted":
                promoted += 1
            elif result.status == "staged":
                staged += 1
            else:
                rejected += 1
                logger.debug(
                    "batch_promote rejected learning %r: %r (%r)",
                    learning.get("id"),
                    result.status,
                    result.reason,
                )

        logger.info(
            "batch_promote session=%r total=%d staged=%d promoted=%d rejected=%d "
            "already_processed=%d",
            session_id,
            len(learnings),
            staged,
            promoted,
            rejected,
            already_processed,
        )
        return BatchPromotionResult(
            total_learnings=len(learnings),
            promoted_immediately=promoted,
            staged_for_review=staged,
            rejected=rejected,
            already_processed=already_processed,
            details=results,
        )

    async def get_staging_queue(
        self,
        status: Literal["pending", "reviewing", "all"] = "pending",
        limit: int = 50,
    ) -> list[StagedEntry]:
        """Get entries from staging queue.

        Args:
            status: Filter by status.
            limit: Maximum entries to return.

        Returns:
            List of staged entries.
        """
        status_filter = None if status == "all" else status
        entries = await self.database.query_staging_queue(
            status=status_filter,
            limit=limit,
        )

        return [
            StagedEntry(
                id=entry["id"],
                source=entry["source"],
                source_id=entry.get("source_id"),
                content=entry.get("content", {}),
                status=entry.get("status", "pending"),
                created_at=entry.get("created_at", datetime.now()),
                curator_notes=entry.get("curator_notes"),
                promoted_to=entry.get("promoted_to"),
            )
            for entry in entries
        ]

    async def get_staged_entry(self, entry_id: str) -> StagedEntry | None:
        """Get a single staged entry by ID.

        Args:
            entry_id: The entry ID.

        Returns:
            StagedEntry if found, None otherwise.
        """
        entry = await self.database.get_staged_entry(entry_id)
        if not entry:
            return None

        return StagedEntry(
            id=entry["id"],
            source=entry["source"],
            source_id=entry.get("source_id"),
            content=entry.get("content", {}),
            status=entry.get("status", "pending"),
            created_at=entry.get("created_at", datetime.now()),
            curator_notes=entry.get("curator_notes"),
            promoted_to=entry.get("promoted_to"),
        )

    async def approve_staged_entry(
        self,
        entry_id: str,
        curator_notes: str = "",
    ) -> PromotionResult:
        """Approve a staged entry and promote it to knowledge-store.

        This is the missing link that moves content from staging to searchable.

        Args:
            entry_id: The staged entry ID to approve.
            curator_notes: Optional notes from curator.

        Returns:
            PromotionResult with status and knowledge-store ID.
        """
        # Get the staged entry
        entry = await self.database.get_staged_entry(entry_id)
        if not entry:
            return PromotionResult(
                success=False,
                entry_id=entry_id,
                status="rejected",
                reason=f"Staged entry {entry_id} not found",
            )

        # Check if already promoted
        if entry.get("status") == "promoted":
            return PromotionResult(
                success=False,
                entry_id=entry_id,
                status="rejected",
                reason=f"Entry {entry_id} already promoted to {entry.get('promoted_to')}",
            )

        # Get the content to promote
        content = entry.get("content", {})
        if not content:
            return PromotionResult(
                success=False,
                entry_id=entry_id,
                status="rejected",
                reason=f"Entry {entry_id} has no content to promote",
            )

        # Promote to knowledge-store
        result = await self.knowledge_store_client.promote(content)
        uckn_id = result.get("id", "")

        if result.get("status") == "error":
            return PromotionResult(
                success=False,
                entry_id=entry_id,
                status="rejected",
                reason=f"Knowledge-store promotion failed: {result.get('error', 'unknown')}",
            )

        # Update staging entry status
        await self.database.update_staged_entry_status(
            entry_id=entry_id,
            status="promoted",
            promoted_to=uckn_id,
            curator_notes=curator_notes,
        )

        # Emit promotion event
        await self.webhook_emitter.emit(
            EventType.LEARNING_PROMOTED,
            {
                "entry_id": entry_id,
                "uckn_id": uckn_id,
                "source": entry.get("source"),
                "content": content,
                "curator_notes": curator_notes,
            },
        )

        logger.info(f"Approved staged entry {entry_id} -> knowledge-store {uckn_id}")

        return PromotionResult(
            success=True,
            entry_id=uckn_id,
            status="promoted",
            reason=f"Approved and promoted to knowledge-store as {uckn_id}",
        )

    # ===== Retrieval Flow =====

    async def search_for_session(
        self,
        session_id: str,
        query: str,
        context: dict[str, Any] | None = None,
        limit: int = 5,
    ) -> list[KnowledgeMatch]:
        """Search knowledge base for a session.

        Args:
            session_id: Session making the search.
            query: Search query.
            context: Optional context (project type, framework, etc.).
            limit: Maximum results.

        Returns:
            List of knowledge matches.
        """
        context = context or {}

        # Search UCKN
        results = await self.knowledge_store_client.search(query, context, limit)

        # Log the search
        await self.database.save_search(
            {
                "session_id": session_id,
                "query": query,
                "context": context,
                "results_count": len(results),
                "top_result_id": results[0]["knowledge_id"] if results else None,
            }
        )

        # Emit event
        await self.webhook_emitter.emit(
            EventType.KNOWLEDGE_SEARCHED,
            {
                "session_id": session_id,
                "query": query[:100],
                "results_count": len(results),
            },
        )

        return [
            KnowledgeMatch(
                knowledge_id=r["knowledge_id"],
                problem_pattern=r.get("problem_pattern", ""),
                solution=r.get("solution", ""),
                relevance_score=r.get("relevance_score", 0.0),
                success_rate=r.get("success_rate", 0.0),
                times_applied=r.get("times_applied", 0),
                tags=r.get("tags", []),
            )
            for r in results
        ]

    async def prime_session(
        self,
        session_id: str,
        project_context: dict[str, Any],
    ) -> PrimingResult:
        """Prime a session with relevant knowledge.

        Args:
            session_id: Session to prime.
            project_context: Project information (type, tech stack, etc.).

        Returns:
            PrimingResult with loaded patterns.
        """
        project_type = project_context.get("project_type", "unknown")
        tech_stack = project_context.get("tech_stack", [])

        # Build search query from context
        query = f"{project_type} {' '.join(tech_stack)} common patterns"

        # Search for relevant patterns
        matches = await self.search_for_session(
            session_id=session_id,
            query=query,
            context=project_context,
            limit=10,
        )

        # Emit priming event
        await self.webhook_emitter.emit(
            EventType.KNOWLEDGE_APPLIED,
            {
                "session_id": session_id,
                "project_type": project_type,
                "patterns_loaded": len(matches),
            },
        )

        return PrimingResult(
            session_id=session_id,
            patterns_loaded=len(matches),
            top_patterns=matches[:5],  # Return top 5
            project_type_detected=project_type,
        )

    # ===== Feedback Flow =====

    async def report_outcome(
        self,
        session_id: str,
        knowledge_id: str,
        outcome: Literal["success", "failure", "partial"],
        notes: str = "",
    ) -> FeedbackReport:
        """Report outcome of applying knowledge.

        Args:
            session_id: Session reporting.
            knowledge_id: UCKN entry that was applied.
            outcome: Result of applying the knowledge.
            notes: Optional notes.

        Returns:
            FeedbackReport.
        """
        feedback_id = f"fb-{uuid4().hex[:12]}"

        # Save feedback
        await self.database.save_feedback(
            {
                "id": feedback_id,
                "session_id": session_id,
                "knowledge_id": knowledge_id,
                "outcome": outcome,
                "notes": notes,
            }
        )

        # Emit event
        await self.webhook_emitter.emit(
            EventType.OUTCOME_REPORTED,
            {
                "feedback_id": feedback_id,
                "session_id": session_id,
                "knowledge_id": knowledge_id,
                "outcome": outcome,
            },
        )

        return FeedbackReport(
            id=feedback_id,
            session_id=session_id,
            knowledge_id=knowledge_id,
            outcome=outcome,
            notes=notes,
        )

    # ===== Webhook Management =====

    async def register_webhook(
        self,
        subscriber: str,
        events: list[str],
        endpoint: str,
    ) -> WebhookRegistration:
        """Register a webhook subscription.

        Args:
            subscriber: Subscriber name (e.g., "curator", "dashboard").
            events: Event types to subscribe to.
            endpoint: HTTP endpoint for delivery.

        Returns:
            WebhookRegistration.
        """
        webhook_id = f"wh-{uuid4().hex[:12]}"

        await self.database.save_webhook(
            {
                "id": webhook_id,
                "subscriber": subscriber,
                "events": events,
                "endpoint": endpoint,
            }
        )

        return WebhookRegistration(
            id=webhook_id,
            subscriber=subscriber,
            events=events,
            endpoint=endpoint,
        )

    async def unregister_webhook(self, webhook_id: str) -> bool:
        """Unregister a webhook subscription.

        Args:
            webhook_id: Webhook ID to delete.

        Returns:
            True if deleted, False if not found.
        """
        return await self.database.delete_webhook(webhook_id)

    async def list_webhooks(self) -> list[WebhookRegistration]:
        """List all webhook subscriptions.

        Returns:
            List of webhook registrations.
        """
        webhooks = await self.database.query_webhooks(active_only=False)

        return [
            WebhookRegistration(
                id=w["id"],
                subscriber=w["subscriber"],
                events=w.get("events", []),
                endpoint=w["endpoint"],
                active=w.get("active", True),
                failure_count=w.get("failure_count", 0),
                created_at=w.get("created_at", datetime.now()),
                last_called=w.get("last_called"),
            )
            for w in webhooks
        ]

    # ===== Inter-Server Communication =====

    async def request_session_data(
        self,
        session_id: str,
        data_types: list[str] | None = None,
    ) -> SessionData:
        """Request data from session-intelligence.

        Args:
            session_id: Session ID to fetch.
            data_types: Types of data to request.

        Returns:
            SessionData with requested information.
        """
        data_types = data_types or ["learnings", "decisions", "notes"]
        data = await self.session_client.get_session_data(session_id, data_types)

        return SessionData(
            session_id=session_id,
            learnings=data.get("learnings", []),
            decisions=data.get("decisions", []),
            notes=data.get("notes", []),
        )

    # ===== Health & Statistics =====

    async def get_health(self) -> dict[str, Any]:
        """Get service health status.

        Returns:
            Health status dict.
        """
        session_health = await self.session_client.health_check()
        knowledge_store_health = await self.knowledge_store_client.health_check()
        db_stats = await self.database.get_statistics()

        return {
            "status": "healthy" if self.database.is_connected else "degraded",
            "database": {
                "connected": self.database.is_connected,
                **db_stats,
            },
            "session_intelligence": {
                "healthy": session_health,
                "url": self.session_client.base_url,
            },
            "knowledge_store": {
                "healthy": knowledge_store_health,
                "url": self.knowledge_store_client.base_url,
            },
        }
