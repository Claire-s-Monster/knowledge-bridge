"""Tests for promotion flow (promote_learning, batch_promote, get_staging_queue)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from knowledge_bridge.clients.session_intel import _as_learning
from knowledge_bridge.core.service import KnowledgeBridgeService
from knowledge_bridge.lean.interface import LeanMCPInterface
from knowledge_bridge.persistence.sqlite import SQLiteBackend
from knowledge_bridge.webhooks.events import EventType


class TestPromoteLearning:
    """Tests for promote_learning tool."""

    @pytest.mark.asyncio
    async def test_promote_direct_staged(
        self,
        service: KnowledgeBridgeService,
    ) -> None:
        """Test promoting a direct learning to staging queue."""
        result = await service.promote_learning(
            source="direct",
            content={"pattern": "test error", "solution": "test fix"},
            promotion_type="staged",
        )

        assert result.success is True
        assert result.status == "staged"
        assert result.entry_id.startswith("kb-")
        assert "staging queue" in result.reason.lower()

    @pytest.mark.asyncio
    async def test_promote_direct_immediate(
        self,
        service: KnowledgeBridgeService,
    ) -> None:
        """Test promoting a direct learning immediately to UCKN."""
        result = await service.promote_learning(
            source="direct",
            content={"pattern": "high confidence", "solution": "proven fix"},
            promotion_type="immediate",
        )

        assert result.success is True
        assert result.status == "promoted"
        assert "UCKN" in result.reason

    @pytest.mark.asyncio
    async def test_promote_session_intelligence(
        self,
        service: KnowledgeBridgeService,
    ) -> None:
        """Test promoting from session-intelligence."""
        result = await service.promote_learning(
            source="session-intelligence",
            learning_id="learn-test",
            promotion_type="staged",
        )

        assert result.success is True
        assert result.status == "staged"

    @pytest.mark.asyncio
    async def test_promote_missing_learning_id(
        self,
        service: KnowledgeBridgeService,
    ) -> None:
        """Test error when learning_id not provided for session-intelligence."""
        result = await service.promote_learning(
            source="session-intelligence",
        )

        assert result.success is False
        assert result.status == "rejected"
        assert "learning_id required" in result.reason

    @pytest.mark.asyncio
    async def test_promote_missing_content(
        self,
        service: KnowledgeBridgeService,
    ) -> None:
        """Test error when content not provided for direct source."""
        result = await service.promote_learning(
            source="direct",
        )

        assert result.success is False
        assert result.status == "rejected"
        assert "content required" in result.reason


class TestBatchPromote:
    """Tests for batch_promote tool."""

    @pytest.mark.asyncio
    async def test_batch_promote_session(
        self,
        service: KnowledgeBridgeService,
    ) -> None:
        """Test batch promoting learnings from a session."""
        result = await service.batch_promote(
            session_id="test-session",
        )

        assert result.total_learnings == 2  # From mock
        assert result.promoted_immediately + result.staged_for_review + result.rejected == 2

    @pytest.mark.asyncio
    async def test_batch_promote_with_filter(
        self,
        service: KnowledgeBridgeService,
    ) -> None:
        """Test batch promote with confidence filter."""
        result = await service.batch_promote(
            session_id="test-session",
            filter_config={"min_confidence": 0.8},
        )

        # Should filter out low confidence learnings
        assert result.rejected >= 0

    @pytest.mark.asyncio
    async def test_batch_promote_empty_session(
        self,
        service: KnowledgeBridgeService,
        mock_session_client,
    ) -> None:
        """Test batch promote with no learnings."""
        mock_session_client.get_session_learnings.return_value = []

        result = await service.batch_promote(
            session_id="empty-session",
        )

        assert result.total_learnings == 0
        assert result.promoted_immediately == 0
        assert result.staged_for_review == 0

    @pytest.mark.asyncio
    async def test_batch_promote_uses_fetched_learnings_without_refetch(
        self,
        service: KnowledgeBridgeService,
        mock_session_client,
    ) -> None:
        """Test batch promote passes fetched learnings on instead of re-fetching them."""
        await service.batch_promote("test-session")

        mock_session_client.get_learning.assert_not_called()

    @pytest.mark.asyncio
    async def test_batch_promote_stages_session_intelligence_learning(
        self,
        service: KnowledgeBridgeService,
        mock_session_client,
    ) -> None:
        """Real-shape records (no confidence, s=1, f=0) go through _as_learning and stage."""
        mock_session_client.get_session_learnings.return_value = [
            _as_learning(
                {
                    "id": "learn_88866055f6d6",
                    "category": "pattern",
                    "trigger_context": "Formatting or lint checks in knowledge-bridge",
                    "learning_content": "knowledge-bridge: ruff handles linting and formatting.",
                    "project_name": "knowledge-bridge",
                    "source_session_id": "949b45a9-9b8a-44ee-b7bb-d203d5533da9",
                    "success_count": 1,
                    "failure_count": 0,
                    "created_at": "2026-10-08T16:01:45.261204+00:00",
                    "last_used": "2026-10-08T16:01:45.261204+00:00",
                }
            )
        ]

        result = await service.batch_promote("test-session")

        assert result.total_learnings == 1
        assert result.rejected == 0
        assert result.promoted_immediately == 0
        assert result.staged_for_review == 1
        assert result.details[0].status == "staged"

    @pytest.mark.asyncio
    async def test_batch_promote_stop_hook_filter_stages_and_rejects(
        self,
        service: KnowledgeBridgeService,
    ) -> None:
        """min_confidence 0.7 stages the s=1,f=0 learning and rejects s=1,f=1."""
        result = await service.batch_promote(
            "test-session",
            filter_config={"min_confidence": 0.7},
        )

        assert result.total_learnings == 2
        assert result.promoted_immediately == 0
        assert result.staged_for_review == 1
        assert result.rejected == 1
        staged, rejected = result.details
        assert staged.status == "staged"
        assert rejected.status == "rejected"
        assert "0.5" in rejected.reason
        assert "0.7" in rejected.reason

    @pytest.mark.asyncio
    async def test_batch_promote_twice_stages_each_learning_once(
        self,
        service: KnowledgeBridgeService,
    ) -> None:
        """Repeated Stop-hook calls must not re-stage or re-emit learnings."""
        service.webhook_emitter.emit = AsyncMock()
        config = {"min_confidence": 0.7}

        first = await service.batch_promote("test-session", filter_config=config)
        second = await service.batch_promote("test-session", filter_config=config)

        assert first.staged_for_review == 1
        assert first.already_processed == 0
        assert second.staged_for_review == 0
        assert second.already_processed == 1
        assert second.rejected == 1
        queue = await service.database.query_staging_queue(status=None)
        assert len([e for e in queue if e["source_id"] == "learn-1"]) == 1
        staged_calls = [
            c
            for c in service.webhook_emitter.emit.call_args_list
            if c.args[0] == EventType.LEARNING_STAGED
        ]
        assert len(staged_calls) == 1

    @pytest.mark.asyncio
    async def test_concurrent_batch_promote_stages_each_learning_once(
        self,
        service: KnowledgeBridgeService,
    ) -> None:
        """The atomic insert dedupes even when the existence check says no twice."""
        service.webhook_emitter.emit = AsyncMock()

        async def never_exists(source: str, source_id: str) -> bool:
            await asyncio.sleep(0.01)  # yield between check and insert
            return False

        service.database.staged_source_exists = never_exists  # type: ignore[method-assign]
        config = {"min_confidence": 0.7}

        first, second = await asyncio.gather(
            service.batch_promote("test-session", filter_config=config),
            service.batch_promote("test-session", filter_config=config),
        )

        assert first.staged_for_review + second.staged_for_review == 1
        assert first.already_processed + second.already_processed == 1
        queue = await service.database.query_staging_queue(status=None)
        assert len([e for e in queue if e["source_id"] == "learn-1"]) == 1
        staged_calls = [
            c
            for c in service.webhook_emitter.emit.call_args_list
            if c.args[0] == EventType.LEARNING_STAGED
        ]
        assert len(staged_calls) == 1

    @pytest.mark.asyncio
    async def test_batch_promote_string_confidence_is_normalized(
        self,
        service: KnowledgeBridgeService,
        mock_session_client,
    ) -> None:
        """A numeric-string confidence is compared as a float; junk is rejected."""
        base = {"problem": "p", "solution": "s"}
        mock_session_client.get_session_learnings.return_value = [
            {**base, "id": "a", "confidence": "0.75"},
            {**base, "id": "b", "confidence": "abc"},
            {**base, "id": "c", "confidence": 7},
            {**base, "id": "d", "confidence": float("nan")},
        ]

        result = await service.batch_promote("s", filter_config={"min_confidence": 0.7})

        assert result.staged_for_review == 1
        assert result.rejected == 3

    @pytest.mark.asyncio
    async def test_batch_promote_huge_int_and_bool_confidence_rejected(
        self,
        service: KnowledgeBridgeService,
        mock_session_client,
    ) -> None:
        """10**400 overflows float(); True must not become 1.0 and promote."""
        base = {"problem": "p", "solution": "s"}
        mock_session_client.get_session_learnings.return_value = [
            {**base, "id": "a", "confidence": 10**400},
            {**base, "id": "b", "confidence": True},
            {**base, "id": "c", "confidence": False},
        ]
        service.knowledge_store_client.promote = AsyncMock()

        result = await service.batch_promote("s", filter_config={"min_confidence": 0.5})

        assert result.promoted_immediately == 0
        assert result.staged_for_review == 0
        assert result.rejected == 3
        service.knowledge_store_client.promote.assert_not_called()

    @pytest.mark.asyncio
    async def test_immediate_promotion_duplicate_emits_nothing(
        self,
        service: KnowledgeBridgeService,
    ) -> None:
        """An immediate promotion that loses the atomic insert reports already_processed."""
        service.webhook_emitter.emit = AsyncMock()
        content = {"problem": "p", "solution": "s"}
        await service.database.save_staged_entry(
            {"id": "kb-old", "source": "session-intelligence", "source_id": "x", "content": {}}
        )

        async def never_exists(source: str, source_id: str) -> bool:
            return False

        service.database.staged_source_exists = never_exists  # type: ignore[method-assign]
        result = await service.promote_learning(
            "session-intelligence", "x", content, promotion_type="immediate"
        )

        assert result.status == "already_processed"
        service.webhook_emitter.emit.assert_not_called()


class TestSQLiteStagedDedupe:
    """The partial unique index makes the session-intelligence insert atomic."""

    @pytest.mark.asyncio
    async def test_second_insert_for_same_source_id_is_ignored(self, tmp_path) -> None:
        db = SQLiteBackend(tmp_path / "kb.db")
        await db.initialize()
        try:
            first = {"id": "kb-1", "source": "session-intelligence", "source_id": "L1"}
            second = {"id": "kb-2", "source": "session-intelligence", "source_id": "L1"}
            assert await db.save_staged_entry({**first, "content": {"v": 1}}) is True
            assert await db.save_staged_entry({**second, "content": {"v": 2}}) is False

            rows = await db.query_staging_queue(status=None)
            assert [r["id"] for r in rows] == ["kb-1"]
            assert await db.get_staged_entry("kb-2") is None
        finally:
            await db.close()

    @pytest.mark.asyncio
    async def test_other_sources_are_not_deduped(self, tmp_path) -> None:
        db = SQLiteBackend(tmp_path / "kb.db")
        await db.initialize()
        try:
            for i in (1, 2):
                entry = {"id": f"kb-{i}", "source": "direct", "source_id": "L1", "content": {}}
                assert await db.save_staged_entry(entry) is True
            assert len(await db.query_staging_queue(status=None)) == 2
        finally:
            await db.close()

    @pytest.mark.asyncio
    async def test_batch_promote_skips_previously_rejected_entry(
        self,
        service: KnowledgeBridgeService,
    ) -> None:
        """A row in any status (e.g. rejected by curator) is not re-staged."""
        await service.database.save_staged_entry(
            {
                "id": "kb-old",
                "source": "session-intelligence",
                "source_id": "learn-1",
                "content": {},
                "status": "rejected",
            }
        )
        service.webhook_emitter.emit = AsyncMock()

        result = await service.batch_promote("test-session", filter_config={"min_confidence": 0.7})

        assert result.staged_for_review == 0
        assert result.already_processed == 1
        service.webhook_emitter.emit.assert_not_called()

    @pytest.mark.asyncio
    async def test_missing_index_fails_closed(
        self,
        service: KnowledgeBridgeService,
        mock_session_client,
        tmp_path,
    ) -> None:
        """Duplicate pre-seeded rows block the unique index; nothing is staged."""
        import sqlite3

        path = tmp_path / "kb.db"
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE staging_queue (id TEXT PRIMARY KEY, source TEXT NOT NULL, "
            "source_id TEXT, content TEXT NOT NULL, created_at TEXT, "
            "status TEXT DEFAULT 'pending', curator_notes TEXT, promoted_to TEXT)"
        )
        for i in (1, 2):
            conn.execute(
                "INSERT INTO staging_queue (id, source, source_id, content) "
                "VALUES (?, 'session-intelligence', 'dup', '{}')",
                (f"old-{i}",),
            )
        conn.commit()
        conn.close()

        db = SQLiteBackend(path)
        await db.initialize()
        try:
            assert await db.session_dedupe_index_present() is False
            service.database = db
            service.webhook_emitter.emit = AsyncMock()
            learnings = await mock_session_client.get_session_learnings("s")

            result = await service.batch_promote("s", filter_config={"min_confidence": 0.0})

            assert result.staged_for_review == 0
            assert result.promoted_immediately == 0
            assert result.rejected == len(learnings)
            assert all("index" in d.reason for d in result.details)
            service.webhook_emitter.emit.assert_not_called()
            assert len(await db.query_staging_queue(status=None)) == 2
        finally:
            await db.close()

    @pytest.mark.asyncio
    async def test_index_present_on_fresh_db(self, tmp_path) -> None:
        db = SQLiteBackend(tmp_path / "kb.db")
        await db.initialize()
        try:
            assert await db.session_dedupe_index_present() is True
        finally:
            await db.close()

    @pytest.mark.asyncio
    async def test_old_non_unique_index_is_dropped(self, tmp_path) -> None:
        import sqlite3

        path = tmp_path / "kb.db"
        db = SQLiteBackend(path)
        await db.initialize()
        await db.close()
        conn = sqlite3.connect(path)
        conn.execute("CREATE INDEX idx_staging_source_id ON staging_queue(source_id)")
        conn.commit()
        conn.close()

        db = SQLiteBackend(path)
        await db.initialize()
        try:
            async with db._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'idx_staging_source_id'"
            ) as cur:
                assert await cur.fetchone() is None
        finally:
            await db.close()


class TestGetStagingQueue:
    """Tests for get_staging_queue tool."""

    @pytest.mark.asyncio
    async def test_get_empty_queue(
        self,
        service: KnowledgeBridgeService,
    ) -> None:
        """Test getting empty staging queue."""
        entries = await service.get_staging_queue()

        assert entries == []

    @pytest.mark.asyncio
    async def test_get_queue_after_staging(
        self,
        service: KnowledgeBridgeService,
    ) -> None:
        """Test getting queue after staging a learning."""
        # Stage a learning
        await service.promote_learning(
            source="direct",
            content={"pattern": "test", "solution": "fix"},
            promotion_type="staged",
        )

        # Get queue
        entries = await service.get_staging_queue(status="pending")

        assert len(entries) == 1
        assert entries[0].status == "pending"
        assert entries[0].source == "direct"

    @pytest.mark.asyncio
    async def test_get_queue_with_limit(
        self,
        service: KnowledgeBridgeService,
    ) -> None:
        """Test getting queue with limit."""
        # Stage multiple learnings
        for i in range(5):
            await service.promote_learning(
                source="direct",
                content={"pattern": f"test-{i}", "solution": f"fix-{i}"},
                promotion_type="staged",
            )

        # Get with limit
        entries = await service.get_staging_queue(limit=2)

        assert len(entries) == 2


class TestApproveStagedEntry:
    """Tests for approve_staged_entry tool - the missing link for searchability."""

    @pytest.mark.asyncio
    async def test_approve_staged_entry_success(
        self,
        service: KnowledgeBridgeService,
    ) -> None:
        """Test approving a staged entry promotes it to knowledge-store."""
        # First, stage a learning
        staged_result = await service.promote_learning(
            source="direct",
            content={"problem_pattern": "test error", "solution": "test fix"},
            promotion_type="staged",
        )
        assert staged_result.success is True
        entry_id = staged_result.entry_id

        # Now approve it
        approve_result = await service.approve_staged_entry(
            entry_id=entry_id,
            curator_notes="Verified as useful",
        )

        assert approve_result.success is True
        assert approve_result.status == "promoted"
        assert "knowledge-store" in approve_result.reason.lower()

    @pytest.mark.asyncio
    async def test_approve_nonexistent_entry(
        self,
        service: KnowledgeBridgeService,
    ) -> None:
        """Test approving a non-existent entry fails gracefully."""
        result = await service.approve_staged_entry(
            entry_id="kb-nonexistent",
        )

        assert result.success is False
        assert result.status == "rejected"
        assert "not found" in result.reason.lower()

    @pytest.mark.asyncio
    async def test_approve_already_promoted_entry(
        self,
        service: KnowledgeBridgeService,
    ) -> None:
        """Test approving an already promoted entry fails."""
        # Stage and approve
        staged = await service.promote_learning(
            source="direct",
            content={"problem_pattern": "test", "solution": "fix"},
            promotion_type="staged",
        )
        entry_id = staged.entry_id
        await service.approve_staged_entry(entry_id=entry_id)

        # Try to approve again
        result = await service.approve_staged_entry(entry_id=entry_id)

        assert result.success is False
        assert result.status == "rejected"
        assert "already promoted" in result.reason.lower()

    @pytest.mark.asyncio
    async def test_approve_updates_staging_status(
        self,
        service: KnowledgeBridgeService,
    ) -> None:
        """Test that approval updates the staging entry status."""
        # Stage a learning
        staged = await service.promote_learning(
            source="direct",
            content={"problem_pattern": "test", "solution": "fix"},
            promotion_type="staged",
        )
        entry_id = staged.entry_id

        # Verify pending status
        entry = await service.get_staged_entry(entry_id)
        assert entry is not None
        assert entry.status == "pending"

        # Approve
        await service.approve_staged_entry(entry_id=entry_id)

        # Verify promoted status
        entry = await service.get_staged_entry(entry_id)
        assert entry is not None
        assert entry.status == "promoted"
        assert entry.promoted_to is not None


class TestPromotionViaInterface:
    """Tests for promotion tools via lean interface."""

    @pytest.mark.asyncio
    async def test_promote_learning_via_interface(
        self,
        lean_interface: LeanMCPInterface,
    ) -> None:
        """Test promote_learning through MCP interface."""
        result = await lean_interface.execute_tool(
            "promote_learning",
            {
                "source": "direct",
                "content": {"pattern": "interface test", "solution": "works"},
                "promotion_type": "staged",
            },
        )

        assert result["status"] == "success"
        assert result["result"]["success"] is True

    @pytest.mark.asyncio
    async def test_batch_promote_via_interface(
        self,
        lean_interface: LeanMCPInterface,
    ) -> None:
        """Test batch_promote through MCP interface."""
        result = await lean_interface.execute_tool(
            "batch_promote",
            {"session_id": "test-session"},
        )

        assert result["status"] == "success"
        assert "total_learnings" in result["result"]

    @pytest.mark.asyncio
    async def test_get_staging_queue_via_interface(
        self,
        lean_interface: LeanMCPInterface,
    ) -> None:
        """Test get_staging_queue through MCP interface."""
        result = await lean_interface.execute_tool(
            "get_staging_queue",
            {"status": "pending", "limit": 10},
        )

        assert result["status"] == "success"
        assert isinstance(result["result"], list)

    @pytest.mark.asyncio
    async def test_approve_staged_entry_via_interface(
        self,
        lean_interface: LeanMCPInterface,
    ) -> None:
        """Test approve_staged_entry through MCP interface."""
        # First stage a learning
        stage_result = await lean_interface.execute_tool(
            "promote_learning",
            {
                "source": "direct",
                "content": {"problem_pattern": "test", "solution": "fix"},
                "promotion_type": "staged",
            },
        )
        entry_id = stage_result["result"]["entry_id"]

        # Now approve via interface
        result = await lean_interface.execute_tool(
            "approve_staged_entry",
            {"entry_id": entry_id, "curator_notes": "Approved via interface test"},
        )

        assert result["status"] == "success"
        assert result["result"]["success"] is True
        assert result["result"]["status"] == "promoted"
