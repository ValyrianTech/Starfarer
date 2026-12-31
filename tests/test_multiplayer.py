import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from backend.api.routes import (
    _cleanup_game_lock,
    _cleanup_stale_locks,
    _game_locks,
    _get_lock,
    _lock_last_access,
)
from backend.database import _opaque_entry_id, init_db
from backend.game.manager import GAME_STORE, game_save, new_game
from backend.main import app
from backend.models.discovery import Discovery, LoreFragment
from backend.multiplayer.api import (
    _check_game,
    _game_exists,
    _opaque_donor_id,
    _public_ghost_view,
    _public_item_view,
    _public_lore_view,
    _public_message_view,
    _public_ripple_view,
    _public_traffic_view,
    _safe_text,
)
from backend.multiplayer.crossroads import (
    claim_item,
    claim_lore,
    donate_item,
    donate_lore,
    get_available_items_list,
    get_available_lore_list,
    get_messages,
    post_message,
)
from backend.multiplayer.database import cleanup_expired_messages, init_multiplayer_db
from backend.multiplayer.ghosts import (
    get_system_ghosts,
    get_system_traffic,
    record_ghost,
    record_note,
    record_traffic_trace,
)
from backend.multiplayer.models import (
    CrossroadsItem,
    CrossroadsLore,
    CrossroadsMessage,
    GhostSignature,
    RippleEvent,
    TrafficTrace,
)
from backend.multiplayer.ripples import (
    acknowledge_ripple,
    create_ripple,
    get_pending_ripples,
)

client = TestClient(app)


@pytest.fixture(autouse=True)
def setup_db() -> None:
    with tempfile.NamedTemporaryFile(suffix='.db', delete=False) as tf:
        temp_db_path = tf.name
    try:
        with patch('backend.database.DB_PATH', Path(temp_db_path)):
            init_db()
            init_multiplayer_db()
            yield
    finally:
        os.unlink(temp_db_path)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_discovery(name: str = "Test Artifact", system_id: str = "sys-1", category: str = "artifact", value: int = 100) -> Discovery:
    import uuid
    return Discovery(
        id=str(uuid.uuid4()),
        category=category,
        name=name,
        description=f"A {name} found during exploration.",
        value=value,
        system_id=system_id,
    )


def _make_lore_fragment(fragment_id: str = "lore_architects_1", discovered: bool = True, arc: str = "architects", title: str = "Test Lore") -> LoreFragment:
    return LoreFragment(
        id=fragment_id,
        arc=arc,
        title=title,
        text="This is a test lore fragment.",
        discovered=discovered,
        fragment_number=1,
    )


def _ensure_game() -> str:
    """Create and return a real game id via the API.

    The Crossroads read endpoints now 404 for unknown games, so tests
    that only exercise those read paths need a real game to query against.
    """
    resp = client.post("/api/game/new", json={"shared_universe": True})
    assert resp.status_code == 200
    return resp.json()["game_id"]


# ---------------------------------------------------------------------------
# TestMultiplayerModels
# ---------------------------------------------------------------------------

class TestMultiplayerModels:
    def test_ghost_signature_roundtrip(self) -> None:
        gs = GhostSignature(
            id="ghost-1",
            game_id="game-1",
            player_name="TestPilot",
            system_id="sys-1",
            timestamp="2025-01-01T00:00:00Z",
            discoveries=["Artifact A", "Artifact B"],
            message="Hello from the void!",
            body_visits=["body-1", "body-2"],
        )
        d = gs.to_dict()
        gs2 = GhostSignature.from_dict(d)
        assert gs2.id == gs.id
        assert gs2.game_id == gs.game_id
        assert gs2.player_name == gs.player_name
        assert gs2.system_id == gs.system_id
        assert gs2.timestamp == gs.timestamp
        assert gs2.discoveries == gs.discoveries
        assert gs2.message == gs.message
        assert gs2.body_visits == gs.body_visits

    def test_crossroads_item_roundtrip(self) -> None:
        ci = CrossroadsItem(
            id="item-1",
            donor_game_id="game-1",
            donor_name="TestPilot",
            item_name="Rare Crystal",
            quantity=3,
            message="Enjoy!",
            value=500,
            claimed=True,
            claimer_game_id="game-2",
            created_at="2025-01-01T00:00:00Z",
        )
        d = ci.to_dict()
        ci2 = CrossroadsItem.from_dict(d)
        assert ci2.id == ci.id
        assert ci2.donor_game_id == ci.donor_game_id
        assert ci2.donor_name == ci.donor_name
        assert ci2.item_name == ci.item_name
        assert ci2.quantity == ci.quantity
        assert ci2.message == ci.message
        assert ci2.value == ci.value
        assert d["value"] == 500
        assert ci2.claimed == ci.claimed
        assert ci2.claimer_game_id == ci.claimer_game_id
        assert ci2.created_at == ci.created_at

    def test_crossroads_item_from_dict_defaults_value(self) -> None:
        ci = CrossroadsItem.from_dict({
            "id": "item-defaults",
            "donor_game_id": "game-1",
            "donor_name": "TestPilot",
            "item_name": "Legacy Crystal",
            "quantity": 1,
        })
        assert ci.value == 0
        d = ci.to_dict()
        assert d["value"] == 0

    def test_crossroads_lore_roundtrip(self) -> None:
        cl = CrossroadsLore(
            id="lore-1",
            donor_game_id="game-1",
            donor_name="TestPilot",
            fragment_id="lore_architects_1",
            message="Check this out!",
            claimed=False,
            claimer_game_id=None,
            created_at="2025-01-01T00:00:00Z",
        )
        d = cl.to_dict()
        cl2 = CrossroadsLore.from_dict(d)
        assert cl2.id == cl.id
        assert cl2.donor_game_id == cl.donor_game_id
        assert cl2.donor_name == cl.donor_name
        assert cl2.fragment_id == cl.fragment_id
        assert cl2.message == cl.message
        assert cl2.claimed == cl.claimed
        assert cl2.claimer_game_id == cl.claimer_game_id
        assert cl2.created_at == cl.created_at

    def test_crossroads_message_roundtrip(self) -> None:
        cm = CrossroadsMessage(
            id="msg-1",
            game_id="game-1",
            player_name="TestPilot",
            text="Hello Crossroads!",
            created_at="2025-01-01T00:00:00Z",
            expires_at="2025-01-08T00:00:00Z",
        )
        d = cm.to_dict()
        cm2 = CrossroadsMessage.from_dict(d)
        assert cm2.id == cm.id
        assert cm2.game_id == cm.game_id
        assert cm2.player_name == cm.player_name
        assert cm2.text == cm.text
        assert cm2.created_at == cm.created_at
        assert cm2.expires_at == cm.expires_at

    def test_ripple_event_roundtrip(self) -> None:
        re = RippleEvent(
            id="ripple-1",
            source_game_id="game-1",
            source_player_name="TestPilot",
            source_system_id="sys-1",
            target_system_id="sys-2",
            discovery_type="artifact",
            discovery_name="Ancient Relic",
            created_at="2025-01-01T00:00:00Z",
            acknowledged_by=["game-2", "game-3"],
        )
        d = re.to_dict()
        re2 = RippleEvent.from_dict(d)
        assert re2.id == re.id
        assert re2.source_game_id == re.source_game_id
        assert re2.source_player_name == re.source_player_name
        assert re2.source_system_id == re.source_system_id
        assert re2.target_system_id == re.target_system_id
        assert re2.discovery_type == re.discovery_type
        assert re2.discovery_name == re.discovery_name
        assert re2.created_at == re.created_at
        assert re2.acknowledged_by == re.acknowledged_by

    def test_ghost_signature_defaults(self) -> None:
        gs = GhostSignature(
            id="ghost-2",
            game_id="game-2",
            player_name="Pilot",
            system_id="sys-2",
            timestamp="2025-01-01T00:00:00Z",
        )
        assert gs.discoveries == []
        assert gs.message is None
        assert gs.body_visits == []

    def test_ripple_event_defaults(self) -> None:
        re = RippleEvent(
            id="ripple-2",
            source_game_id="game-1",
            source_player_name="Pilot",
            source_system_id="sys-1",
            target_system_id="sys-2",
            discovery_type="lore",
            discovery_name="Lost Fragment",
            created_at="2025-01-01T00:00:00Z",
        )
        assert re.acknowledged_by == []

    def test_ghost_signature_in_reply_to_roundtrip(self) -> None:
        gs = GhostSignature(
            id="ghost-reply-1",
            game_id="game-1",
            player_name="TestPilot",
            system_id="sys-1",
            timestamp="2025-01-01T00:00:00Z",
            message="A reply",
            in_reply_to="ghost-parent-1",
        )
        d = gs.to_dict()
        assert d["in_reply_to"] == "ghost-parent-1"
        gs2 = GhostSignature.from_dict(d)
        assert gs2.in_reply_to == "ghost-parent-1"

    def test_ghost_signature_in_reply_to_default(self) -> None:
        gs = GhostSignature(
            id="ghost-3",
            game_id="game-3",
            player_name="Pilot",
            system_id="sys-3",
            timestamp="2025-01-01T00:00:00Z",
        )
        assert gs.in_reply_to is None
        assert gs.to_dict()["in_reply_to"] is None

    def test_traffic_trace_roundtrip(self) -> None:
        tt = TrafficTrace(
            id="trace-1",
            game_id="game-1",
            player_name="TestPilot",
            system_id="sys-1",
            timestamp="2025-01-01T00:00:00Z",
            bodies_cleared=2,
            scanner_level=3,
            fuel=45,
        )
        d = tt.to_dict()
        assert d["id"] == "trace-1"
        assert d["game_id"] == "game-1"
        assert d["player_name"] == "TestPilot"
        assert d["system_id"] == "sys-1"
        assert d["timestamp"] == "2025-01-01T00:00:00Z"
        assert d["bodies_cleared"] == 2
        assert d["scanner_level"] == 3
        assert d["fuel"] == 45
        tt2 = TrafficTrace.from_dict(d)
        assert tt2.id == tt.id
        assert tt2.game_id == tt.game_id
        assert tt2.player_name == tt.player_name
        assert tt2.system_id == tt.system_id
        assert tt2.timestamp == tt.timestamp
        assert tt2.bodies_cleared == tt.bodies_cleared
        assert tt2.scanner_level == tt.scanner_level
        assert tt2.fuel == tt.fuel


# ---------------------------------------------------------------------------
# TestMultiplayerDatabase
# ---------------------------------------------------------------------------

class TestMultiplayerDatabase:
    @pytest.fixture(autouse=True)
    def cleanup_messages(self) -> None:
        from backend.multiplayer.database import get_db_ctx
        with get_db_ctx() as conn:
            conn.execute("DELETE FROM crossroads_messages")
        yield

    def test_save_and_get_ghost_signatures(self) -> None:
        from backend.multiplayer.database import (
            get_ghost_signatures,
            save_ghost_signature,
        )
        gs = GhostSignature(
            id="ghost-db-1",
            game_id="game-db-1",
            player_name="DBTester",
            system_id="sys-db-1",
            timestamp=datetime.now(UTC).isoformat(),
            discoveries=["Crystal", "Relic"],
            message="DB test ghost",
            body_visits=["body-a"],
        )
        save_ghost_signature(gs)
        ghosts = get_ghost_signatures("sys-db-1")
        assert len(ghosts) >= 1
        found = [g for g in ghosts if g.id == "ghost-db-1"]
        assert len(found) == 1
        assert found[0].player_name == "DBTester"
        assert found[0].discoveries == ["Crystal", "Relic"]
        assert found[0].message == "DB test ghost"
        assert found[0].body_visits == ["body-a"]

    def test_save_and_get_ghost_signatures_preserves_in_reply_to(self) -> None:
        from backend.multiplayer.database import (
            get_ghost_signatures,
            save_ghost_signature,
        )
        gs = GhostSignature(
            id="ghost-db-reply",
            game_id="game-db-1",
            player_name="DBTester",
            system_id="sys-db-1",
            timestamp=datetime.now(UTC).isoformat(),
            in_reply_to="ghost-db-1",
        )
        save_ghost_signature(gs)
        found = [g for g in get_ghost_signatures("sys-db-1") if g.id == "ghost-db-reply"]
        assert len(found) == 1
        assert found[0].in_reply_to == "ghost-db-1"

    def test_get_ghost_signature_by_id(self) -> None:
        from backend.multiplayer.database import (
            get_ghost_signature_by_id,
            save_ghost_signature,
        )
        gs = GhostSignature(
            id="ghost-db-byid",
            game_id="game-db-1",
            player_name="DBTester",
            system_id="sys-db-1",
            timestamp=datetime.now(UTC).isoformat(),
        )
        save_ghost_signature(gs)
        found = get_ghost_signature_by_id("ghost-db-byid")
        assert found is not None
        assert found.id == "ghost-db-byid"
        assert found.system_id == "sys-db-1"
        assert get_ghost_signature_by_id("does-not-exist") is None

    def test_delete_ghost_signatures_for_game_system(self) -> None:
        from backend.multiplayer.database import (
            delete_ghost_signatures_for_game_system,
            get_ghost_signatures,
            save_ghost_signature,
        )
        for i in range(3):
            save_ghost_signature(GhostSignature(
                id=f"ghost-db-del-{i}",
                game_id="game-db-del",
                player_name="DBTester",
                system_id="sys-db-del",
                timestamp=datetime.now(UTC).isoformat(),
            ))
        # A note for a different game/system should not be touched.
        save_ghost_signature(GhostSignature(
            id="ghost-db-del-keep",
            game_id="game-db-other",
            player_name="DBTester",
            system_id="sys-db-del",
            timestamp=datetime.now(UTC).isoformat(),
        ))
        removed = delete_ghost_signatures_for_game_system("game-db-del", "sys-db-del")
        assert removed == 3
        remaining_ids = {g.id for g in get_ghost_signatures("sys-db-del")}
        assert remaining_ids == {"ghost-db-del-keep"}

    def test_save_and_get_traffic_traces(self) -> None:
        from backend.multiplayer.database import (
            get_traffic_traces,
            save_traffic_trace,
        )
        trace = TrafficTrace(
            id="trace-db-1",
            game_id="game-db-1",
            player_name="DBTester",
            system_id="sys-db-1",
            timestamp=datetime.now(UTC).isoformat(),
            bodies_cleared=2,
            scanner_level=3,
            fuel=45,
        )
        save_traffic_trace(trace)
        traces = get_traffic_traces("sys-db-1")
        found = [t for t in traces if t.id == "trace-db-1"]
        assert len(found) == 1
        assert found[0].bodies_cleared == 2
        assert found[0].scanner_level == 3
        assert found[0].fuel == 45
        assert found[0].player_name == "DBTester"

    def test_get_traffic_traces_paginated(self) -> None:
        from backend.multiplayer.database import (
            get_traffic_traces_paginated,
            save_traffic_trace,
        )
        for i in range(15):
            save_traffic_trace(TrafficTrace(
                id=f"trace-db-pg-{i}",
                game_id=f"game-db-pg-{i}",
                player_name="DBTester",
                system_id="sys-db-pg",
                timestamp=(datetime.now(UTC) + timedelta(seconds=i)).isoformat(),
                bodies_cleared=i,
                scanner_level=1,
                fuel=10,
            ))
        traces, total, page, per_page = get_traffic_traces_paginated("sys-db-pg", page=1, per_page=10)
        assert total == 15
        assert page == 1
        assert per_page == 10
        assert len(traces) == 10
        # Most recent first.
        assert traces[0].id == "trace-db-pg-14"

    def test_get_latest_traffic_trace(self) -> None:
        from backend.multiplayer.database import (
            get_latest_traffic_trace,
            save_traffic_trace,
        )
        assert get_latest_traffic_trace("game-db-1", "sys-db-none") is None
        older = TrafficTrace(
            id="trace-db-old",
            game_id="game-db-latest",
            player_name="DBTester",
            system_id="sys-db-latest",
            timestamp=(datetime.now(UTC) - timedelta(seconds=30)).isoformat(),
            bodies_cleared=0,
            scanner_level=1,
            fuel=10,
        )
        newer = TrafficTrace(
            id="trace-db-new",
            game_id="game-db-latest",
            player_name="DBTester",
            system_id="sys-db-latest",
            timestamp=datetime.now(UTC).isoformat(),
            bodies_cleared=1,
            scanner_level=2,
            fuel=20,
        )
        save_traffic_trace(older)
        save_traffic_trace(newer)
        latest = get_latest_traffic_trace("game-db-latest", "sys-db-latest")
        assert latest is not None
        assert latest.id == "trace-db-new"

    def test_init_multiplayer_db_adds_ghost_in_reply_to_column(self) -> None:
        from backend.multiplayer.database import get_db_ctx
        with get_db_ctx() as conn:
            conn.execute("DROP TABLE IF EXISTS ghost_signatures")
            conn.execute(
                "CREATE TABLE ghost_signatures ("
                "id TEXT PRIMARY KEY,"
                "game_id TEXT NOT NULL,"
                "player_name TEXT NOT NULL,"
                "system_id TEXT NOT NULL,"
                "timestamp TEXT NOT NULL,"
                "discoveries TEXT NOT NULL DEFAULT '[]',"
                "message TEXT,"
                "body_visits TEXT NOT NULL DEFAULT '[]'"
                ")"
            )
            conn.commit()
        init_multiplayer_db()
        with get_db_ctx() as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(ghost_signatures)").fetchall()}
        assert "in_reply_to" in columns

    def test_init_multiplayer_db_ghost_in_reply_to_column_idempotent(self) -> None:
        # After init, the column already exists; a second init must not fail.
        init_multiplayer_db()
        from backend.multiplayer.database import get_db_ctx
        with get_db_ctx() as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(ghost_signatures)").fetchall()}
        assert "in_reply_to" in columns

    def test_save_and_get_available_items(self) -> None:
        from backend.multiplayer.database import (
            get_available_items,
            save_crossroads_item,
        )
        ci = CrossroadsItem(
            id="item-db-1",
            donor_game_id="game-db-1",
            donor_name="DBTester",
            item_name="Space Diamond",
            quantity=2,
            message="A gift",
            claimed=False,
            created_at=datetime.now(UTC).isoformat(),
        )
        save_crossroads_item(ci)
        items = get_available_items()
        found = [i for i in items if i.id == "item-db-1"]
        assert len(found) == 1
        assert found[0].item_name == "Space Diamond"
        assert found[0].quantity == 2

    def test_save_and_get_available_items_preserves_value(self) -> None:
        from backend.multiplayer.database import (
            get_available_items,
            save_crossroads_item,
        )
        ci = CrossroadsItem(
            id="item-db-value-1",
            donor_game_id="game-db-1",
            donor_name="DBTester",
            item_name="Valuable Gem",
            quantity=1,
            value=100,
            claimed=False,
            created_at=datetime.now(UTC).isoformat(),
        )
        save_crossroads_item(ci)
        items = get_available_items()
        found = [i for i in items if i.id == "item-db-value-1"]
        assert len(found) == 1
        assert found[0].value == 100

    def test_claim_item_returns_value(self) -> None:
        from backend.multiplayer.database import claim_item as db_claim_item
        from backend.multiplayer.database import save_crossroads_item
        ci = CrossroadsItem(
            id="item-claim-value-1",
            donor_game_id="game-db-1",
            donor_name="DBTester",
            item_name="Nebula Dust",
            quantity=1,
            value=100,
            claimed=False,
            created_at=datetime.now(UTC).isoformat(),
        )
        save_crossroads_item(ci)
        result = db_claim_item("item-claim-value-1", "claimer-game-1")
        assert isinstance(result, dict)
        assert result["value"] == 100

    def test_claim_item_partial_returns_value(self) -> None:
        from backend.multiplayer.database import (
            claim_item_partial,
            save_crossroads_item,
        )
        ci = CrossroadsItem(
            id="item-partial-value-1",
            donor_game_id="game-db-1",
            donor_name="DBTester",
            item_name="Partial Valuable Gem",
            quantity=3,
            value=100,
            claimed=False,
            created_at=datetime.now(UTC).isoformat(),
        )
        save_crossroads_item(ci)
        result = claim_item_partial("item-partial-value-1", "claimer", 1)
        assert result is not None
        assert result["value"] == 33
        assert result["quantity"] == 1
        assert result["remaining_quantity"] == 2

        remaining = claim_item_partial("item-partial-value-1", "claimer2", 2)
        assert remaining is not None
        assert remaining["value"] == 67
        assert remaining["quantity"] == 2
        assert remaining["remaining_quantity"] == 0

    def test_init_multiplayer_db_adds_value_column(self) -> None:
        from backend.multiplayer.database import get_db_ctx
        with get_db_ctx() as conn:
            conn.execute("DROP TABLE IF EXISTS crossroads_items")
            conn.execute(
                "CREATE TABLE crossroads_items ("
                "id TEXT PRIMARY KEY,"
                "donor_game_id TEXT NOT NULL,"
                "donor_name TEXT NOT NULL,"
                "item_name TEXT NOT NULL,"
                "quantity INTEGER NOT NULL DEFAULT 1,"
                "message TEXT,"
                "claimed INTEGER NOT NULL DEFAULT 0,"
                "claimer_game_id TEXT,"
                "created_at TEXT NOT NULL"
                ")"
            )
            conn.commit()
        init_multiplayer_db()
        with get_db_ctx() as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(crossroads_items)").fetchall()}
        assert "value" in columns

    def test_claim_item_success(self) -> None:
        from backend.multiplayer.database import claim_item as db_claim_item
        from backend.multiplayer.database import save_crossroads_item
        ci = CrossroadsItem(
            id="item-claim-1",
            donor_game_id="game-db-1",
            donor_name="DBTester",
            item_name="Nebula Dust",
            quantity=1,
            claimed=False,
            created_at=datetime.now(UTC).isoformat(),
        )
        save_crossroads_item(ci)
        result = db_claim_item("item-claim-1", "claimer-game-1")
        assert isinstance(result, dict)
        assert result["id"] == "item-claim-1"
        assert result["item_name"] == "Nebula Dust"
        assert result["quantity"] == 1
        assert result["claimed"] is True
        assert result["claimer_game_id"] == "claimer-game-1"

    def test_claim_item_already_claimed(self) -> None:
        from backend.multiplayer.database import claim_item as db_claim_item
        from backend.multiplayer.database import save_crossroads_item
        ci = CrossroadsItem(
            id="item-claim-2",
            donor_game_id="game-db-1",
            donor_name="DBTester",
            item_name="Stardust",
            quantity=1,
            claimed=False,
            created_at=datetime.now(UTC).isoformat(),
        )
        save_crossroads_item(ci)
        db_claim_item("item-claim-2", "claimer-a")
        ok = db_claim_item("item-claim-2", "claimer-b")
        assert ok is None

    def test_claim_item_not_found(self) -> None:
        from backend.multiplayer.database import claim_item as db_claim_item
        ok = db_claim_item("nonexistent-item-id", "claimer-x")
        assert ok is None

    def test_claim_item_select_returns_none(self) -> None:
        from backend.multiplayer.database import claim_item as db_claim_item

        update_cursor = MagicMock()
        update_cursor.rowcount = 1

        select_cursor = MagicMock()
        select_cursor.fetchone.return_value = None

        mock_conn = MagicMock()
        mock_conn.execute.side_effect = [update_cursor, select_cursor]

        with patch("backend.multiplayer.database.get_db_ctx") as mock_get_db_ctx:
            mock_get_db_ctx.return_value.__enter__.return_value = mock_conn
            result = db_claim_item("test-item-id", "test-claimer")
            assert result is None

    def test_save_and_get_available_lore(self) -> None:
        from backend.multiplayer.database import (
            get_available_lore,
            save_crossroads_lore,
        )
        cl = CrossroadsLore(
            id="lore-db-1",
            donor_game_id="game-db-1",
            donor_name="DBTester",
            fragment_id="lore_architects_1",
            message="Ancient text",
            claimed=False,
            created_at=datetime.now(UTC).isoformat(),
        )
        save_crossroads_lore(cl)
        lore_list = get_available_lore()
        found = [item for item in lore_list if item.id == "lore-db-1"]
        assert len(found) == 1
        assert found[0].fragment_id == "lore_architects_1"

    def test_claim_lore_success(self) -> None:
        from backend.multiplayer.database import claim_lore as db_claim_lore
        from backend.multiplayer.database import save_crossroads_lore
        cl = CrossroadsLore(
            id="lore-claim-1",
            donor_game_id="game-db-1",
            donor_name="DBTester",
            fragment_id="lore_wanderer_1",
            claimed=False,
            created_at=datetime.now(UTC).isoformat(),
        )
        save_crossroads_lore(cl)
        result = db_claim_lore("lore-claim-1", "claimer-game-1")
        assert isinstance(result, dict)
        assert result["id"] == "lore-claim-1"
        assert result["fragment_id"] == "lore_wanderer_1"
        assert result["claimed"] is True
        assert result["claimer_game_id"] == "claimer-game-1"

    def test_claim_lore_already_claimed(self) -> None:
        from backend.multiplayer.database import claim_lore as db_claim_lore
        from backend.multiplayer.database import save_crossroads_lore
        cl = CrossroadsLore(
            id="lore-claim-2",
            donor_game_id="game-db-1",
            donor_name="DBTester",
            fragment_id="lore_signal_1",
            claimed=False,
            created_at=datetime.now(UTC).isoformat(),
        )
        save_crossroads_lore(cl)
        db_claim_lore("lore-claim-2", "claimer-a")
        ok = db_claim_lore("lore-claim-2", "claimer-b")
        assert ok is None

    def test_claim_lore_select_returns_none(self) -> None:
        from backend.multiplayer.database import claim_lore as db_claim_lore

        update_cursor = MagicMock()
        update_cursor.rowcount = 1

        select_cursor = MagicMock()
        select_cursor.fetchone.return_value = None

        mock_conn = MagicMock()
        mock_conn.execute.side_effect = [update_cursor, select_cursor]

        with patch("backend.multiplayer.database.get_db_ctx") as mock_get_db_ctx:
            mock_get_db_ctx.return_value.__enter__.return_value = mock_conn
            result = db_claim_lore("test-lore-id", "test-claimer")
            assert result is None

    def test_get_lore_donation_returns_unclaimed(self) -> None:
        from backend.multiplayer.database import (
            get_lore_donation,
            save_crossroads_lore,
        )
        cl = CrossroadsLore(
            id="lore-donation-get-1",
            donor_game_id="game-db-1",
            donor_name="DBTester",
            fragment_id="lore_architects_1",
            message="Ancient text",
            claimed=False,
            created_at=datetime.now(UTC).isoformat(),
        )
        save_crossroads_lore(cl)
        result = get_lore_donation("lore-donation-get-1")
        assert result is not None
        assert result["id"] == "lore-donation-get-1"
        assert result["donor_game_id"] == "game-db-1"
        assert result["donor_name"] == "DBTester"
        assert result["fragment_id"] == "lore_architects_1"
        assert result["message"] == "Ancient text"
        assert result["claimed"] is False
        assert result["claimer_game_id"] is None
        assert result["created_at"] is not None

    def test_get_lore_donation_claimed_returns_none(self) -> None:
        from backend.multiplayer.database import (
            claim_lore as db_claim_lore,
        )
        from backend.multiplayer.database import (
            get_lore_donation,
            save_crossroads_lore,
        )
        cl = CrossroadsLore(
            id="lore-donation-get-2",
            donor_game_id="game-db-1",
            donor_name="DBTester",
            fragment_id="lore_signal_1",
            claimed=False,
            created_at=datetime.now(UTC).isoformat(),
        )
        save_crossroads_lore(cl)
        db_claim_lore("lore-donation-get-2", "claimer-x")
        result = get_lore_donation("lore-donation-get-2")
        assert result is None

    def test_get_lore_donation_not_found(self) -> None:
        from backend.multiplayer.database import get_lore_donation
        result = get_lore_donation("nonexistent-lore-donation")
        assert result is None

    def test_save_and_get_recent_messages(self) -> None:
        from backend.multiplayer.database import (
            get_recent_messages,
            save_crossroads_message,
        )
        cm = CrossroadsMessage(
            id="msg-db-1",
            game_id="game-db-1",
            player_name="DBTester",
            text="First post!",
            created_at=datetime.now(UTC).isoformat(),
            expires_at=(datetime.now(UTC) + timedelta(days=7)).isoformat(),
        )
        save_crossroads_message(cm)
        msgs = get_recent_messages(limit=10)
        found = [m for m in msgs if m.id == "msg-db-1"]
        assert len(found) == 1
        assert found[0].text == "First post!"

    def test_expired_messages_excluded(self) -> None:
        from backend.multiplayer.database import (
            get_recent_messages,
            save_crossroads_message,
        )
        cm = CrossroadsMessage(
            id="msg-expired-1",
            game_id="game-db-1",
            player_name="DBTester",
            text="Old message",
            created_at=(datetime.now(UTC) - timedelta(days=10)).isoformat(),
            expires_at=(datetime.now(UTC) - timedelta(days=3)).isoformat(),
        )
        save_crossroads_message(cm)
        msgs = get_recent_messages(limit=50)
        found = [m for m in msgs if m.id == "msg-expired-1"]
        assert len(found) == 0

    def test_cleanup_expired_messages(self) -> None:
        from backend.multiplayer.database import save_crossroads_message
        cm = CrossroadsMessage(
            id="msg-cleanup-1",
            game_id="game-db-1",
            player_name="DBTester",
            text="To be deleted",
            created_at=(datetime.now(UTC) - timedelta(days=10)).isoformat(),
            expires_at=(datetime.now(UTC) - timedelta(days=3)).isoformat(),
        )
        save_crossroads_message(cm)
        deleted = cleanup_expired_messages()
        assert deleted >= 1

    def test_save_and_get_ripple_events(self) -> None:
        from backend.multiplayer.database import get_pending_ripples as db_get_pending
        from backend.multiplayer.database import save_ripple_event
        re = RippleEvent(
            id="ripple-db-1",
            source_game_id="game-db-1",
            source_player_name="DBTester",
            source_system_id="sys-1",
            target_system_id="sys-rp-1",
            discovery_type="artifact",
            discovery_name="Void Gem",
            created_at=datetime.now(UTC).isoformat(),
        )
        save_ripple_event(re)
        # get_pending_ripples filters by target_system_id matching a game's current system,
        # so we need a game in sys-rp-1 to make this work
        # Create a game specifically for this test
        state = new_game(42, "RippleTest", shared_universe=True)
        state.ship.current_system_id = "sys-rp-1"
        state.systems["sys-rp-1"] = state.systems[next(iter(state.systems.keys()))]
        state.systems["sys-rp-1"].id = "sys-rp-1"
        GAME_STORE[state.id] = state
        game_save(state)
        ripples = db_get_pending(state.id)
        found = [r for r in ripples if r.id == "ripple-db-1"]
        assert len(found) == 1
        assert found[0].discovery_name == "Void Gem"
        # Clean up
        GAME_STORE.pop(state.id, None)

    def test_save_ripple_events_persists_multiple(self) -> None:
        from backend.multiplayer.database import get_db_ctx, save_ripple_events

        ripples = [
            RippleEvent(
                id=f"ripple-batch-{i}",
                source_game_id="game-batch",
                source_player_name="BatchPilot",
                source_system_id="sys-batch-src",
                target_system_id=f"sys-batch-tgt-{i}",
                discovery_type="artifact",
                discovery_name=f"Batch Relic {i}",
                created_at=datetime.now(UTC).isoformat(),
            )
            for i in range(3)
        ]
        save_ripple_events(ripples)
        with get_db_ctx() as conn:
            rows = conn.execute(
                "SELECT id, discovery_name FROM ripple_events WHERE source_game_id = ? ORDER BY id",
                ("game-batch",),
            ).fetchall()
        assert len(rows) == 3
        assert [r["id"] for r in rows] == ["ripple-batch-0", "ripple-batch-1", "ripple-batch-2"]
        assert [r["discovery_name"] for r in rows] == ["Batch Relic 0", "Batch Relic 1", "Batch Relic 2"]

    def test_save_ripple_events_empty_list_is_noop(self) -> None:
        from backend.multiplayer.database import save_ripple_events

        with patch("backend.multiplayer.database.get_db_ctx") as mock_get_db_ctx:
            save_ripple_events([])
        mock_get_db_ctx.assert_not_called()

    def test_acknowledge_ripple_success(self) -> None:
        from backend.multiplayer.database import acknowledge_ripple as db_ack_ripple
        from backend.multiplayer.database import save_ripple_event
        re = RippleEvent(
            id="ripple-ack-1",
            source_game_id="game-src",
            source_player_name="Someone",
            source_system_id="sys-a",
            target_system_id="sys-b",
            discovery_type="lore",
            discovery_name="Echo Fragment",
            created_at=datetime.now(UTC).isoformat(),
        )
        save_ripple_event(re)
        ok = db_ack_ripple("ripple-ack-1", "game-ack-1")
        assert ok is True

    def test_acknowledge_ripple_already_acknowledged(self) -> None:
        from backend.multiplayer.database import acknowledge_ripple as db_ack_ripple
        from backend.multiplayer.database import save_ripple_event
        re = RippleEvent(
            id="ripple-ack-2",
            source_game_id="game-src",
            source_player_name="Someone",
            source_system_id="sys-a",
            target_system_id="sys-b",
            discovery_type="lore",
            discovery_name="Already Acked",
            created_at=datetime.now(UTC).isoformat(),
        )
        save_ripple_event(re)
        db_ack_ripple("ripple-ack-2", "game-ack-2")
        ok = db_ack_ripple("ripple-ack-2", "game-ack-2")
        assert ok is False

    def test_acknowledge_ripple_not_found(self) -> None:
        from backend.multiplayer.database import acknowledge_ripple as db_ack_ripple
        ok = db_ack_ripple("nonexistent-ripple", "game-x")
        assert ok is False

    def test_acknowledge_ripple_concurrent_acknowledgments_preserved(self) -> None:
        import concurrent.futures
        import json
        import threading

        from backend.multiplayer.database import (
            acknowledge_ripple as db_ack_ripple,
        )
        from backend.multiplayer.database import (
            get_db_ctx,
            save_ripple_event,
        )

        re = RippleEvent(
            id="ripple-concurrent-1",
            source_game_id="game-src",
            source_player_name="Someone",
            source_system_id="sys-a",
            target_system_id="sys-b",
            discovery_type="lore",
            discovery_name="Concurrent Ripple",
            created_at=datetime.now(UTC).isoformat(),
        )
        save_ripple_event(re)

        NUM_ACKERS = 8
        barrier = threading.Barrier(NUM_ACKERS)

        def _worker(i: int) -> bool:
            barrier.wait()
            return db_ack_ripple("ripple-concurrent-1", f"game-concurrent-{i}")

        with concurrent.futures.ThreadPoolExecutor(max_workers=NUM_ACKERS) as executor:
            futures = [executor.submit(_worker, i) for i in range(NUM_ACKERS)]
            results = [f.result() for f in concurrent.futures.as_completed(futures)]

        assert all(r is True for r in results)

        with get_db_ctx() as conn:
            row = conn.execute(
                "SELECT acknowledged_by FROM ripple_events WHERE id = ?",
                ("ripple-concurrent-1",),
            ).fetchone()
        acked = json.loads(row["acknowledged_by"])
        assert set(acked) == {f"game-concurrent-{i}" for i in range(NUM_ACKERS)}

    def test_acknowledge_ripple_rollback_on_missing_row(self) -> None:
        from backend.multiplayer.database import acknowledge_ripple as db_ack_ripple

        select_cursor = MagicMock()
        select_cursor.fetchone.return_value = None

        mock_conn = MagicMock()
        mock_conn.execute.side_effect = [MagicMock(), select_cursor]

        with patch("backend.multiplayer.database.get_db_ctx") as mock_get_db_ctx:
            mock_get_db_ctx.return_value.__enter__.return_value = mock_conn
            result = db_ack_ripple("missing", "game-x")
            assert result is False
        assert mock_conn.rollback.called

    def test_acknowledge_ripple_rollback_on_already_acked(self) -> None:
        import json

        from backend.multiplayer.database import acknowledge_ripple as db_ack_ripple

        select_cursor = MagicMock()
        select_cursor.fetchone.return_value = {
            "id": "r1",
            "acknowledged_by": json.dumps(["game-x"]),
        }

        mock_conn = MagicMock()
        mock_conn.execute.return_value = select_cursor

        with patch("backend.multiplayer.database.get_db_ctx") as mock_get_db_ctx:
            mock_get_db_ctx.return_value.__enter__.return_value = mock_conn
            result = db_ack_ripple("r1", "game-x")
            assert result is False
        assert mock_conn.rollback.called

    def test_load_json_column_error_handling(self) -> None:
        from backend.multiplayer.database import _load_json_column
        result = _load_json_column("not valid json {{{")
        assert result == []
        result = _load_json_column("[1, 2, 3]")
        assert result == [1, 2, 3]

    def test_get_recent_messages_paginated_basic(self) -> None:
        from backend.multiplayer.database import (
            get_recent_messages_paginated,
            save_crossroads_message,
        )
        for i in range(10):
            cm = CrossroadsMessage(
                id=f"msg-pag-{i}",
                game_id="game-pag",
                player_name="PaginationTester",
                text=f"Paginated message {i}",
                created_at=(datetime.now(UTC) - timedelta(minutes=10 - i)).isoformat(),
                expires_at=(datetime.now(UTC) + timedelta(days=7)).isoformat(),
            )
            save_crossroads_message(cm)
        msgs, total, _, _ = get_recent_messages_paginated(page=1, per_page=5)
        assert len(msgs) == 5
        assert total == 10

    def test_get_recent_messages_paginated_page2(self) -> None:
        from backend.multiplayer.database import (
            get_recent_messages_paginated,
            save_crossroads_message,
        )
        for i in range(10):
            cm = CrossroadsMessage(
                id=f"msg-pag2-{i}",
                game_id="game-pag2",
                player_name="PaginationTester",
                text=f"Page 2 message {i}",
                created_at=(datetime.now(UTC) - timedelta(minutes=10 - i)).isoformat(),
                expires_at=(datetime.now(UTC) + timedelta(days=7)).isoformat(),
            )
            save_crossroads_message(cm)
        page1_msgs, _, _, _ = get_recent_messages_paginated(page=1, per_page=5)
        page2_msgs, _, _, _ = get_recent_messages_paginated(page=2, per_page=5)
        page1_ids = {m.id for m in page1_msgs}
        page2_ids = {m.id for m in page2_msgs}
        assert len(page1_msgs) == 5
        assert len(page2_msgs) == 5
        assert page1_ids.isdisjoint(page2_ids)

    def test_get_recent_messages_paginated_empty_page(self) -> None:
        from backend.multiplayer.database import (
            get_recent_messages_paginated,
            save_crossroads_message,
        )
        for i in range(3):
            cm = CrossroadsMessage(
                id=f"msg-empty-{i}",
                game_id="game-empty",
                player_name="EmptyTester",
                text=f"Empty page message {i}",
                created_at=(datetime.now(UTC) - timedelta(minutes=3 - i)).isoformat(),
                expires_at=(datetime.now(UTC) + timedelta(days=7)).isoformat(),
            )
            save_crossroads_message(cm)
        msgs, total, _, _ = get_recent_messages_paginated(page=10, per_page=5)
        assert len(msgs) == 0
        assert total == 3

    def test_get_recent_messages_paginated_expired_excluded(self) -> None:
        from backend.multiplayer.database import (
            get_recent_messages_paginated,
            save_crossroads_message,
        )
        active = CrossroadsMessage(
            id="msg-active",
            game_id="game-x",
            player_name="Tester",
            text="I am active",
            created_at=datetime.now(UTC).isoformat(),
            expires_at=(datetime.now(UTC) + timedelta(days=7)).isoformat(),
        )
        expired = CrossroadsMessage(
            id="msg-dead",
            game_id="game-x",
            player_name="Tester",
            text="I am expired",
            created_at=(datetime.now(UTC) - timedelta(days=10)).isoformat(),
            expires_at=(datetime.now(UTC) - timedelta(days=3)).isoformat(),
        )
        save_crossroads_message(active)
        save_crossroads_message(expired)
        msgs, total, _, _ = get_recent_messages_paginated(page=1, per_page=10)
        ids = {m.id for m in msgs}
        assert "msg-active" in ids
        assert "msg-dead" not in ids
        assert total == 1

    def test_get_recent_messages_paginated_total_count(self) -> None:
        import uuid

        from backend.multiplayer.database import (
            get_recent_messages_paginated,
            save_crossroads_message,
        )
        for i in range(7):
            cm = CrossroadsMessage(
                id=f"msg-count-{uuid.uuid4()}",
                game_id="game-count",
                player_name="CountTester",
                text=f"Count message {i}",
                created_at=datetime.now(UTC).isoformat(),
                expires_at=(datetime.now(UTC) + timedelta(days=7)).isoformat(),
            )
            save_crossroads_message(cm)
        _, total, _, _ = get_recent_messages_paginated(page=1, per_page=3)
        assert total == 7

    def test_get_recent_messages_paginated_per_page_capped(self) -> None:
        from backend.multiplayer.crossroads import get_messages
        from backend.multiplayer.database import save_crossroads_message
        # Insert 60 messages to ensure the cap is exercised
        for i in range(60):
            cm = CrossroadsMessage(
                id=f"msg-cap-{i}",
                game_id="game-cap",
                player_name="CapTester",
                text=f"Cap test message {i}",
                created_at=datetime.now(UTC).isoformat(),
                expires_at=(datetime.now(UTC) + timedelta(days=7)).isoformat(),
            )
            save_crossroads_message(cm)
        result = get_messages(page=1, per_page=100)
        assert len(result['messages']) == 50  # capped at 50
        assert result['per_page'] == 50

    def test_get_recent_messages_paginated_page_clamped(self) -> None:
        from backend.multiplayer.crossroads import get_messages
        from backend.multiplayer.database import save_crossroads_message
        # Insert 10 messages
        for i in range(10):
            cm = CrossroadsMessage(
                id=f"msg-clamp-{i}",
                game_id="game-clamp",
                player_name="ClampTester",
                text=f"Clamp test message {i}",
                created_at=(datetime.now(UTC) - timedelta(minutes=10 - i)).isoformat(),
                expires_at=(datetime.now(UTC) + timedelta(days=7)).isoformat(),
            )
            save_crossroads_message(cm)
        result = get_messages(page=0, per_page=10)
        result2 = get_messages(page=1, per_page=10)
        assert result['page'] == 1  # clamped from 0 to 1
        assert result['per_page'] == 10
        assert result['total_messages'] == 10
        # page=0 should be clamped to page=1, so results should be identical
        assert [m['id'] for m in result['messages']] == [m['id'] for m in result2['messages']]


# ---------------------------------------------------------------------------
# TestMultiplayerGhosts
# ---------------------------------------------------------------------------

class TestMultiplayerGhosts:
    def test_record_ghost_creates_signature(self) -> None:
        state = new_game(42, "GhostShip", shared_universe=True)
        GAME_STORE[state.id] = state
        system = state.get_current_system()
        assert system is not None
        result = record_ghost(state, system.id)
        assert "id" in result
        assert result["player_name"] == "GhostShip"
        assert result["system_id"] == system.id

        ghosts_data = get_system_ghosts(system.id)
        found = [g for g in ghosts_data["ghosts"] if g["id"] == result["id"]]
        assert len(found) == 1
        GAME_STORE.pop(state.id, None)

    def test_record_ghost_logs_note(self) -> None:
        state = new_game(42, "GhostShip", shared_universe=True)
        GAME_STORE[state.id] = state
        system = state.get_current_system()
        assert system is not None
        record_ghost(state, system.id)
        entry = state.log_entries[-1]
        assert entry["message"] == "Left a note in the system."
        assert entry["title"] == "Note Recorded"
        assert entry["category"] == "multiplayer"
        assert entry["system"] == system.id
        GAME_STORE.pop(state.id, None)

    def test_record_ghost_includes_discoveries(self) -> None:
        state = new_game(42, "GhostShip", shared_universe=True)
        GAME_STORE[state.id] = state
        system = state.get_current_system()
        disc = _make_discovery(name="Ghost Relic", system_id=system.id)
        state.discoveries.append(disc)
        result = record_ghost(state, system.id)
        assert "Ghost Relic" in result["discoveries"]
        GAME_STORE.pop(state.id, None)

    def test_record_ghost_filters_discoveries_by_system(self) -> None:
        """Verify that record_ghost filters both discoveries and body_visits to the current system."""
        state = new_game(42, "GhostShip", shared_universe=True)
        GAME_STORE[state.id] = state
        system = state.get_current_system()
        assert system is not None

        # Add a discovery in the current system with a body_id
        current_sys_disc = _make_discovery(
            name="Current System Relic",
            system_id=system.id,
        )
        current_sys_disc.body_id = "body-1"
        state.discoveries.append(current_sys_disc)

        # Add discoveries in other systems
        other_sys_disc1 = _make_discovery(
            name="Other System Artifact",
            system_id="other-system-1",
        )
        other_sys_disc1.body_id = "body-other-1"
        state.discoveries.append(other_sys_disc1)

        other_sys_disc2 = _make_discovery(
            name="Another System Relic",
            system_id="other-system-2",
        )
        state.discoveries.append(other_sys_disc2)

        result = record_ghost(state, system.id)

        # Should only include the current system discovery name
        assert "Current System Relic" in result["discoveries"]
        assert "Other System Artifact" not in result["discoveries"]
        assert "Another System Relic" not in result["discoveries"]
        assert len(result["discoveries"]) == 1

        # body_visits should only include body_id from current system discoveries that have a body_id
        assert "body-1" in result["body_visits"]
        assert "body-other-1" not in result["body_visits"]
        assert len(result["body_visits"]) == 1
        GAME_STORE.pop(state.id, None)

    def test_record_ghost_deduplicates_body_visits(self) -> None:
        state = new_game(42, "GhostShip", shared_universe=True)
        GAME_STORE[state.id] = state
        system = state.get_current_system()

        disc1 = _make_discovery(name="Artifact Alpha", system_id=system.id)
        disc1.body_id = "body-shared"
        state.discoveries.append(disc1)

        disc2 = _make_discovery(name="Artifact Beta", system_id=system.id)
        disc2.body_id = "body-shared"
        state.discoveries.append(disc2)

        disc3 = _make_discovery(name="Artifact Gamma", system_id=system.id)
        disc3.body_id = "body-shared"
        state.discoveries.append(disc3)

        result = record_ghost(state, system.id)

        assert "body-shared" in result["body_visits"]
        disambiguate = [b for b in result["body_visits"] if b == "body-shared"]
        assert len(disambiguate) == 1

        GAME_STORE.pop(state.id, None)

    def test_record_ghost_with_message(self) -> None:
        state = new_game(42, "GhostShip", shared_universe=True)
        GAME_STORE[state.id] = state
        system = state.get_current_system()
        result = record_ghost(state, system.id, message="Beware the void!")
        assert result["message"] == "Beware the void!"
        GAME_STORE.pop(state.id, None)

    def test_get_system_ghosts_returns_ghosts(self) -> None:
        state = new_game(42, "GhostShip", shared_universe=True)
        GAME_STORE[state.id] = state
        system = state.get_current_system()
        record_ghost(state, system.id, message="Ghost 1")
        record_ghost(state, system.id, message="Ghost 2")
        ghosts_data = get_system_ghosts(system.id)
        assert len(ghosts_data["ghosts"]) >= 2
        messages = [g["message"] for g in ghosts_data["ghosts"]]
        assert "Ghost 1" in messages
        assert "Ghost 2" in messages
        GAME_STORE.pop(state.id, None)

    def test_get_system_ghosts_empty(self) -> None:
        ghosts_data = get_system_ghosts("nonexistent-system-id-xyz")
        assert ghosts_data["ghosts"] == []
        assert ghosts_data["total_ghosts"] == 0
        assert ghosts_data["total_pages"] == 0

    def test_get_system_ghosts_empty_clamps_page(self) -> None:
        """When total ghosts is 0, page should be clamped to 1 even if page > 1."""
        ghosts_data = get_system_ghosts("nonexistent-system-id-xyz", page=10, per_page=10)
        assert ghosts_data["ghosts"] == []
        assert ghosts_data["total_ghosts"] == 0
        assert ghosts_data["total_pages"] == 0
        assert ghosts_data["page"] == 1, f"Expected page to be clamped to 1, got {ghosts_data['page']}"

    def test_get_system_ghosts_pagination_default(self) -> None:
        state = new_game(42, "GhostShip", shared_universe=True)
        GAME_STORE[state.id] = state
        system = state.get_current_system()
        for i in range(15):
            record_ghost(state, system.id, message=f"Ghost {i}")
        result = get_system_ghosts(system.id)
        assert result["page"] == 1
        assert result["per_page"] == 10
        assert result["total_ghosts"] >= 15
        assert result["total_pages"] >= 2
        assert len(result["ghosts"]) == 10
        GAME_STORE.pop(state.id, None)

    def test_get_system_ghosts_pagination_explicit(self) -> None:
        state = new_game(42, "GhostShip", shared_universe=True)
        GAME_STORE[state.id] = state
        system = state.get_current_system()
        for i in range(15):
            record_ghost(state, system.id, message=f"Ghost {i}")
        result = get_system_ghosts(system.id, page=2, per_page=5)
        assert result["page"] == 2
        assert result["per_page"] == 5
        assert result["total_ghosts"] >= 15
        assert result["total_pages"] >= 3
        assert len(result["ghosts"]) == 5
        GAME_STORE.pop(state.id, None)

    def test_get_system_ghosts_per_page_capped(self) -> None:
        state = new_game(42, "GhostShip", shared_universe=True)
        GAME_STORE[state.id] = state
        system = state.get_current_system()
        for i in range(5):
            record_ghost(state, system.id, message=f"Ghost {i}")
        result = get_system_ghosts(system.id, per_page=100)
        assert result["per_page"] == 50
        GAME_STORE.pop(state.id, None)

    def test_get_system_ghosts_page_beyond_total(self) -> None:
        state = new_game(42, "GhostShip", shared_universe=True)
        GAME_STORE[state.id] = state
        system = state.get_current_system()
        for i in range(5):
            record_ghost(state, system.id, message=f"Ghost {i}")
        result = get_system_ghosts(system.id, page=10, per_page=10)
        assert result["page"] == 1
        assert len(result["ghosts"]) == 5
        assert result["total_ghosts"] >= 5
        GAME_STORE.pop(state.id, None)

    def test_record_note_replaces_prior_note(self) -> None:
        state = new_game(42, "NoteShip", shared_universe=True)
        GAME_STORE[state.id] = state
        system = state.get_current_system()
        first = record_note(state, system.id, message="First note")
        second = record_note(state, system.id, message="Second note")
        assert first["id"] != second["id"]
        ghosts_data = get_system_ghosts(system.id)
        notes = [g for g in ghosts_data["ghosts"] if g["game_id"] == state.id]
        assert len(notes) == 1
        assert notes[0]["message"] == "Second note"
        GAME_STORE.pop(state.id, None)

    def test_record_traffic_trace_snapshots_state(self) -> None:
        from backend.multiplayer.database import get_traffic_traces

        state = new_game(42, "TrafficShip", shared_universe=True)
        GAME_STORE[state.id] = state
        system = state.get_current_system()
        for body in system.bodies:
            body.exploration_count = 3
        state.ship.scanner = 4
        state.ship.fuel = 55

        result = record_traffic_trace(state, system.id)
        assert result is not None
        assert result["system_id"] == system.id
        assert result["player_name"] == "TrafficShip"
        assert result["bodies_cleared"] == len(system.bodies)
        assert result["scanner_level"] == 4
        assert result["fuel"] == 55

        traces = get_traffic_traces(system.id)
        assert any(t.id == result["id"] for t in traces)
        GAME_STORE.pop(state.id, None)

    def test_record_traffic_trace_unknown_system_zero_cleared(self) -> None:
        state = new_game(42, "TrafficShip", shared_universe=True)
        GAME_STORE[state.id] = state
        result = record_traffic_trace(state, "unknown-system")
        assert result is not None
        assert result["bodies_cleared"] == 0
        GAME_STORE.pop(state.id, None)

    def test_record_traffic_trace_deduplicates_within_window(self) -> None:
        state = new_game(42, "TrafficShip", shared_universe=True)
        GAME_STORE[state.id] = state
        system = state.get_current_system()
        first = record_traffic_trace(state, system.id)
        assert first is not None
        # Immediately re-recording within the 5-second window must be skipped.
        second = record_traffic_trace(state, system.id)
        assert second is None
        GAME_STORE.pop(state.id, None)

    def test_record_traffic_trace_after_window_records_new(self) -> None:
        from backend.multiplayer.database import save_traffic_trace

        state = new_game(42, "TrafficShip", shared_universe=True)
        GAME_STORE[state.id] = state
        system = state.get_current_system()
        stale = TrafficTrace(
            id="trace-stale",
            game_id=state.id,
            player_name=state.ship.name,
            system_id=system.id,
            timestamp=(datetime.now(UTC) - timedelta(seconds=30)).isoformat(),
            bodies_cleared=0,
            scanner_level=1,
            fuel=10,
        )
        save_traffic_trace(stale)
        result = record_traffic_trace(state, system.id)
        assert result is not None
        assert result["id"] != "trace-stale"
        GAME_STORE.pop(state.id, None)

    def test_record_traffic_trace_ignores_unparseable_latest_timestamp(self) -> None:
        from backend.multiplayer.database import save_traffic_trace

        state = new_game(42, "TrafficShip", shared_universe=True)
        GAME_STORE[state.id] = state
        system = state.get_current_system()
        stale = TrafficTrace(
            id="trace-bad-ts",
            game_id=state.id,
            player_name=state.ship.name,
            system_id=system.id,
            timestamp="not-a-timestamp",
            bodies_cleared=0,
            scanner_level=1,
            fuel=10,
        )
        save_traffic_trace(stale)
        result = record_traffic_trace(state, system.id)
        assert result is not None
        GAME_STORE.pop(state.id, None)

    def test_record_traffic_trace_ignores_future_dated_latest_timestamp(self) -> None:
        from backend.multiplayer.database import save_traffic_trace

        state = new_game(42, "TrafficShip", shared_universe=True)
        GAME_STORE[state.id] = state
        system = state.get_current_system()
        future = TrafficTrace(
            id="trace-future",
            game_id=state.id,
            player_name=state.ship.name,
            system_id=system.id,
            timestamp=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            bodies_cleared=0,
            scanner_level=1,
            fuel=10,
        )
        save_traffic_trace(future)
        result = record_traffic_trace(state, system.id)
        assert result is not None
        assert result["id"] != "trace-future"
        GAME_STORE.pop(state.id, None)

    def test_get_system_traffic_pagination(self) -> None:
        from backend.multiplayer.database import save_traffic_trace

        state = new_game(42, "TrafficShip", shared_universe=True)
        GAME_STORE[state.id] = state
        system = state.get_current_system()
        for i in range(15):
            save_traffic_trace(TrafficTrace(
                id=f"trace-pg-{i}",
                game_id=f"game-{i}",
                player_name="TrafficShip",
                system_id=system.id,
                timestamp=(datetime.now(UTC) + timedelta(seconds=i)).isoformat(),
                bodies_cleared=i,
                scanner_level=1,
                fuel=10,
            ))
        result = get_system_traffic(system.id, page=1, per_page=10)
        assert result["total_traces"] == 15
        assert result["page"] == 1
        assert result["per_page"] == 10
        assert len(result["traffic"]) == 10
        assert result["total_pages"] == 2
        GAME_STORE.pop(state.id, None)

    def test_get_system_traffic_page_beyond_total_clamps(self) -> None:
        from backend.multiplayer.database import save_traffic_trace

        state = new_game(42, "TrafficShip", shared_universe=True)
        GAME_STORE[state.id] = state
        system = state.get_current_system()
        for i in range(5):
            save_traffic_trace(TrafficTrace(
                id=f"trace-clamp-{i}",
                game_id=f"game-{i}",
                player_name="TrafficShip",
                system_id=system.id,
                timestamp=(datetime.now(UTC) + timedelta(seconds=i)).isoformat(),
                bodies_cleared=i,
                scanner_level=1,
                fuel=10,
            ))
        result = get_system_traffic(system.id, page=10, per_page=10)
        assert result["page"] == 1
        assert len(result["traffic"]) == 5
        GAME_STORE.pop(state.id, None)

    def test_get_system_traffic_empty(self) -> None:
        result = get_system_traffic("nonexistent-system-id-xyz")
        assert result["traffic"] == []
        assert result["total_traces"] == 0
        assert result["total_pages"] == 0

    def test_get_system_traffic_empty_clamps_page(self) -> None:
        result = get_system_traffic("nonexistent-system-id-xyz", page=10, per_page=10)
        assert result["traffic"] == []
        assert result["total_traces"] == 0
        assert result["total_pages"] == 0
        assert result["page"] == 1


# ---------------------------------------------------------------------------
# TestMultiplayerCrossroads
# ---------------------------------------------------------------------------

class TestMultiplayerCrossroads:
    def test_donate_item_success(self) -> None:
        state = new_game(42, "DonorShip", shared_universe=True)
        GAME_STORE[state.id] = state
        disc = _make_discovery(name="Rare Ore")
        state.discoveries.append(disc)
        result = donate_item(state, "Rare Ore", 1)
        assert result["success"] is True
        assert result["donation"]["item_name"] == "Rare Ore"
        GAME_STORE.pop(state.id, None)

    def test_donate_item_not_found(self) -> None:
        state = new_game(42, "DonorShip", shared_universe=True)
        GAME_STORE[state.id] = state
        result = donate_item(state, "NonexistentItem", 1)
        assert result["success"] is False
        assert result["detail"] == "No discovery named 'NonexistentItem' in cargo."
        GAME_STORE.pop(state.id, None)

    @pytest.mark.parametrize("quantity", [0, -5])
    def test_donate_item_rejects_non_positive_quantity(self, quantity: int) -> None:
        state = new_game(42, "DonorShip", shared_universe=True)
        GAME_STORE[state.id] = state
        try:
            disc = _make_discovery(name="Reject Ore")
            state.discoveries.append(disc)
            result = donate_item(state, "Reject Ore", quantity)
            assert result["success"] is False
            assert "positive integer" in result["detail"]
            assert any(d.name == "Reject Ore" for d in state.discoveries)
            assert not any(i["item_name"] == "Reject Ore" for i in get_available_items_list())
        finally:
            GAME_STORE.pop(state.id, None)

    def test_donate_item_rejects_bool_quantity(self) -> None:
        state = new_game(42, "DonorShip", shared_universe=True)
        GAME_STORE[state.id] = state
        try:
            disc = _make_discovery(name="Reject Ore")
            state.discoveries.append(disc)
            result = donate_item(state, "Reject Ore", True)
            assert result["success"] is False
        finally:
            GAME_STORE.pop(state.id, None)

    def test_donate_item_pydantic_rejects_non_positive(self) -> None:
        from pydantic import ValidationError

        from backend.multiplayer.schemas import DonateItemRequest
        with pytest.raises(ValidationError):
            DonateItemRequest(game_id="g", item_name="i", quantity=0)
        with pytest.raises(ValidationError):
            DonateItemRequest(game_id="g", item_name="i", quantity=-5)
        req = DonateItemRequest(game_id="g", item_name="i", quantity=1)
        assert req.quantity == 1
        req_default = DonateItemRequest(game_id="g", item_name="i")
        assert req_default.quantity == 1

    def test_api_donate_item_non_positive_returns_422(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        resp = client.post(
            "/api/crossroads/donate-item",
            json={"game_id": game_id, "item_name": "X", "quantity": -5},
        )
        assert resp.status_code == 422
        assert not any(i["item_name"] == "X" for i in get_available_items_list())

    def test_donate_item_with_message(self) -> None:
        state = new_game(42, "DonorShip", shared_universe=True)
        GAME_STORE[state.id] = state
        disc = _make_discovery(name="Message Crystal")
        state.discoveries.append(disc)
        result = donate_item(state, "Message Crystal", 1, message="Handle with care")
        assert result["success"] is True
        assert result["donation"]["message"] == "Handle with care"
        GAME_STORE.pop(state.id, None)

    def test_donate_item_refuses_lore_linked_discovery(self) -> None:
        state = new_game(42, "DonorShip", shared_universe=True)
        GAME_STORE[state.id] = state
        try:
            disc = _make_discovery(name="Lore Ore")
            disc.lore_fragment_id = "lore_frag_1"
            state.discoveries.append(disc)

            result = donate_item(state, "Lore Ore", 1)

            assert result["success"] is False
            assert "is a lore-linked discovery and cannot be donated as an item" in result["detail"]
            assert "/api/crossroads/donate-lore" in result["detail"]
            assert result["detail"] != "No discovery named 'Lore Ore' in cargo."
            assert "No discovery named 'Lore Ore' in cargo." not in result["detail"]
            assert any(d.name == "Lore Ore" and d.lore_fragment_id == "lore_frag_1" for d in state.discoveries)
            assert not any(i["item_name"] == "Lore Ore" for i in get_available_items_list())
        finally:
            GAME_STORE.pop(state.id, None)

    def test_donate_item_mixed_cargo_removes_only_non_lore(self) -> None:
        state = new_game(42, "DonorShip", shared_universe=True)
        GAME_STORE[state.id] = state
        try:
            lore_disc = _make_discovery(name="Mixed Ore")
            lore_disc.lore_fragment_id = "lore_frag_2"
            plain_disc = _make_discovery(name="Mixed Ore")
            state.discoveries.append(lore_disc)
            state.discoveries.append(plain_disc)

            result = donate_item(state, "Mixed Ore", 2)

            assert result["success"] is True
            assert result["donation"]["quantity"] == 1
            remaining = [d for d in state.discoveries if d.name == "Mixed Ore"]
            assert len(remaining) == 1
            assert remaining[0].lore_fragment_id == "lore_frag_2"
        finally:
            GAME_STORE.pop(state.id, None)

    def test_donate_item_all_matches_lore_linked_refused(self) -> None:
        state = new_game(42, "DonorShip", shared_universe=True)
        GAME_STORE[state.id] = state
        try:
            disc = _make_discovery(name="AllLore Ore")
            disc.lore_fragment_id = "lore_frag_3"
            state.discoveries.append(disc)

            result = donate_item(state, "AllLore Ore", 1)

            assert result["success"] is False
            assert "is a lore-linked discovery and cannot be donated as an item" in result["detail"]
            assert "/api/crossroads/donate-lore" in result["detail"]
            assert result["detail"] != "No discovery named 'AllLore Ore' in cargo."
            assert "No discovery named 'AllLore Ore' in cargo." not in result["detail"]
            assert len(state.discoveries) == 1
            assert not any(i["item_name"] == "AllLore Ore" for i in get_available_items_list())
        finally:
            GAME_STORE.pop(state.id, None)

    def test_claim_item_success(self) -> None:
        # Donate from one game, claim from another
        donor = new_game(42, "DonorShip", shared_universe=True)
        GAME_STORE[donor.id] = donor
        disc1 = _make_discovery(name="Claimable Gem")
        disc2 = _make_discovery(name="Claimable Gem")
        donor.discoveries.append(disc1)
        donor.discoveries.append(disc2)
        don_result = donate_item(donor, "Claimable Gem", 2)

        claimer = new_game(43, "ClaimerShip", shared_universe=True)
        GAME_STORE[claimer.id] = claimer
        initial_disc_count = len(claimer.discoveries)
        result = claim_item(don_result["donation"]["id"], claimer)
        assert result["success"] is True
        assert len(claimer.discoveries) == initial_disc_count + don_result["donation"]["quantity"]
        GAME_STORE.pop(donor.id, None)
        GAME_STORE.pop(claimer.id, None)

    def test_claim_item_not_found(self) -> None:
        state = new_game(42, "ClaimerShip", shared_universe=True)
        GAME_STORE[state.id] = state
        result = claim_item("nonexistent-item-id", state)
        assert result["success"] is False
        GAME_STORE.pop(state.id, None)

    def test_claim_item_adds_to_discoveries(self) -> None:
        donor = new_game(42, "DonorShip", shared_universe=True)
        GAME_STORE[donor.id] = donor
        disc1 = _make_discovery(name="Discovery Crystal")
        disc2 = _make_discovery(name="Discovery Crystal")
        disc3 = _make_discovery(name="Discovery Crystal")
        donor.discoveries.append(disc1)
        donor.discoveries.append(disc2)
        donor.discoveries.append(disc3)
        don_result = donate_item(donor, "Discovery Crystal", 3)

        claimer = new_game(43, "ClaimerShip", shared_universe=True)
        GAME_STORE[claimer.id] = claimer
        claim_item(don_result["donation"]["id"], claimer)
        names = [d.name for d in claimer.discoveries]
        assert names.count("Discovery Crystal") == don_result["donation"]["quantity"]
        GAME_STORE.pop(donor.id, None)
        GAME_STORE.pop(claimer.id, None)

    def test_claim_item_creates_distinct_discovery_objects(self) -> None:
        """Verify that claiming an item with quantity > 1 creates distinct Discovery objects."""
        donor = new_game(42, "DonorShip", shared_universe=True)
        GAME_STORE[donor.id] = donor
        disc1 = _make_discovery(name="Distinct Crystal")
        disc2 = _make_discovery(name="Distinct Crystal")
        disc3 = _make_discovery(name="Distinct Crystal")
        donor.discoveries.append(disc1)
        donor.discoveries.append(disc2)
        donor.discoveries.append(disc3)
        don_result = donate_item(donor, "Distinct Crystal", 3)

        claimer = new_game(43, "ClaimerShip", shared_universe=True)
        GAME_STORE[claimer.id] = claimer
        initial_count = len(claimer.discoveries)
        claim_item(don_result["donation"]["id"], claimer)

        # Check count
        assert len(claimer.discoveries) == initial_count + 3

        # Get the newly added discoveries
        new_discs = [d for d in claimer.discoveries if d.name == "Distinct Crystal"]
        assert len(new_discs) == 3

        # Check all ids are unique
        ids = {d.id for d in new_discs}
        assert len(ids) == 3, f"Expected 3 unique ids, got {len(ids)}"

        # Check all objects are distinct (different memory references)
        assert new_discs[0] is not new_discs[1]
        assert new_discs[0] is not new_discs[2]
        assert new_discs[1] is not new_discs[2]

        GAME_STORE.pop(donor.id, None)
        GAME_STORE.pop(claimer.id, None)

    def test_donate_and_claim_preserves_value(self) -> None:
        donor = new_game(42, "DonorShip", shared_universe=True)
        GAME_STORE[donor.id] = donor
        disc1 = _make_discovery(name="Valuable Gem", value=100)
        disc2 = _make_discovery(name="Valuable Gem", value=100)
        donor.discoveries.append(disc1)
        donor.discoveries.append(disc2)
        don_result = donate_item(donor, "Valuable Gem", 2)

        claimer = new_game(43, "ClaimerShip", shared_universe=True)
        GAME_STORE[claimer.id] = claimer
        claim_item(don_result["donation"]["id"], claimer)

        claimed = [d for d in claimer.discoveries if d.name == "Valuable Gem"]
        assert len(claimed) == 2
        assert all(d.value == 100 for d in claimed)
        GAME_STORE.pop(donor.id, None)
        GAME_STORE.pop(claimer.id, None)

    def test_donate_multi_value_items_sums_value_and_claim_distributes(self) -> None:
        """Donating same-named discoveries with different values must sum their
        value, and claiming must distribute that total evenly without loss."""
        donor = new_game(42, "DonorShip", shared_universe=True)
        GAME_STORE[donor.id] = donor
        for v in (10, 200, 150):
            donor.discoveries.append(_make_discovery(name="Mixed Gem", value=v))
        don_result = donate_item(donor, "Mixed Gem", 3)
        assert don_result["success"] is True
        assert don_result["donation"]["value"] == 360
        assert don_result["donation"]["quantity"] == 3

        claimer = new_game(43, "ClaimerShip", shared_universe=True)
        GAME_STORE[claimer.id] = claimer
        claim_item(don_result["donation"]["id"], claimer)

        claimed = [d for d in claimer.discoveries if d.name == "Mixed Gem"]
        assert len(claimed) == 3
        assert all(isinstance(d.value, int) for d in claimed)
        assert sum(d.value for d in claimed) == 360
        GAME_STORE.pop(donor.id, None)
        GAME_STORE.pop(claimer.id, None)

    def test_partial_claim_preserves_total_value_across_claimers(self) -> None:
        """Partial claims across two claimers must preserve the full donated value."""
        donor = new_game(42, "DonorShip", shared_universe=True)
        GAME_STORE[donor.id] = donor
        for v in (10, 200, 150):
            donor.discoveries.append(_make_discovery(name="Split Gem", value=v))
        don_result = donate_item(donor, "Split Gem", 3)
        assert don_result["donation"]["value"] == 360

        claimer1 = new_game(43, "ClaimerPartial1", shared_universe=True)
        GAME_STORE[claimer1.id] = claimer1
        claimer1.ship.max_cargo = 2
        claimer1.discoveries.clear()
        claimer1.sync_cargo()
        result1 = claim_item(don_result["donation"]["id"], claimer1)
        assert result1["success"] is True
        assert result1["item"]["stored"] == 2
        claimer1_total = sum(d.value for d in claimer1.discoveries if d.name == "Split Gem")

        items = get_available_items_list()
        remaining = [i for i in items if i["id"] == don_result["donation"]["id"]]
        assert len(remaining) == 1
        assert remaining[0]["value"] == 360 - claimer1_total

        claimer2 = new_game(44, "ClaimerPartial2", shared_universe=True)
        GAME_STORE[claimer2.id] = claimer2
        result2 = claim_item(don_result["donation"]["id"], claimer2)
        assert result2["success"] is True
        assert result2["item"]["stored"] == 1
        claimer2_total = sum(d.value for d in claimer2.discoveries if d.name == "Split Gem")

        assert claimer1_total + claimer2_total == 360
        GAME_STORE.pop(donor.id, None)
        GAME_STORE.pop(claimer1.id, None)
        GAME_STORE.pop(claimer2.id, None)

    def test_full_claim_preserves_donated_sum(self) -> None:
        """A full claim of a multi-value stack must hand out exactly the donated sum."""
        donor = new_game(42, "DonorShip", shared_universe=True)
        GAME_STORE[donor.id] = donor
        for v in (10, 200, 150):
            donor.discoveries.append(_make_discovery(name="FullStack Gem", value=v))
        don_result = donate_item(donor, "FullStack Gem", 3)

        claimer = new_game(43, "ClaimerShip", shared_universe=True)
        GAME_STORE[claimer.id] = claimer
        result = claim_item(don_result["donation"]["id"], claimer)
        assert result["success"] is True
        assert result["item"]["value"] == 360
        claimed = [d for d in claimer.discoveries if d.name == "FullStack Gem"]
        assert sum(d.value for d in claimed) == 360
        GAME_STORE.pop(donor.id, None)
        GAME_STORE.pop(claimer.id, None)

    def test_partial_claims_never_lose_value_on_rounding(self) -> None:
        """A sequence of partial claims plus a final full claim must total the
        original donated value, regardless of rounding in intermediate claims."""
        donor = new_game(42, "DonorShip", shared_universe=True)
        GAME_STORE[donor.id] = donor
        for v in (1, 2, 3, 4, 5):
            donor.discoveries.append(_make_discovery(name="Rounding Gem", value=v))
        don_result = donate_item(donor, "Rounding Gem", 5)
        total_donated = don_result["donation"]["value"]

        received = 0
        claim_order = [2, 1, 2]
        for idx, amt in enumerate(claim_order):
            claimer = new_game(50 + idx, f"RoundClaimer{idx}", shared_universe=True)
            GAME_STORE[claimer.id] = claimer
            claimer.ship.max_cargo = amt
            claimer.discoveries.clear()
            claimer.sync_cargo()
            result = claim_item(don_result["donation"]["id"], claimer)
            assert result["success"] is True
            received += sum(d.value for d in claimer.discoveries if d.name == "Rounding Gem")
            GAME_STORE.pop(claimer.id, None)

        assert received == total_donated
        GAME_STORE.pop(donor.id, None)

    def test_claim_legacy_item_value_zero(self) -> None:
        from backend.multiplayer.database import save_crossroads_item
        item = CrossroadsItem(
            id="legacy-item-1",
            donor_game_id="game-legacy",
            donor_name="Donor",
            item_name="Legacy Gem",
            quantity=1,
            value=0,
            claimed=False,
            created_at=datetime.now(UTC).isoformat(),
        )
        save_crossroads_item(item)

        claimer = new_game(43, "ClaimerShip", shared_universe=True)
        GAME_STORE[claimer.id] = claimer
        claim_item("legacy-item-1", claimer)

        claimed = [d for d in claimer.discoveries if d.name == "Legacy Gem"]
        assert len(claimed) == 1
        assert claimed[0].value == 0
        GAME_STORE.pop(claimer.id, None)

    def test_get_available_items_list_preserves_value(self) -> None:
        state = new_game(42, "DonorShip", shared_universe=True)
        GAME_STORE[state.id] = state
        disc = _make_discovery(name="List Valuable Gem", value=100)
        state.discoveries.append(disc)
        donate_item(state, "List Valuable Gem", 1)
        items = get_available_items_list()
        found = [i for i in items if i["item_name"] == "List Valuable Gem"]
        assert len(found) >= 1
        assert all(i["value"] == 100 for i in found)
        GAME_STORE.pop(state.id, None)

    def test_donate_lore_success(self) -> None:
        state = new_game(42, "LoreDonor", shared_universe=True)
        GAME_STORE[state.id] = state
        lf = _make_lore_fragment("lore_architects_1", discovered=True)
        state.lore_fragments.append(lf)
        result = donate_lore(state, "lore_architects_1")
        assert result["success"] is True
        assert result["donation"]["fragment_id"] == "lore_architects_1"
        GAME_STORE.pop(state.id, None)

    def test_donate_lore_not_discovered(self) -> None:
        state = new_game(42, "LoreDonor", shared_universe=True)
        GAME_STORE[state.id] = state
        lf = _make_lore_fragment("lore_architects_1", discovered=False)
        state.lore_fragments.append(lf)
        result = donate_lore(state, "lore_architects_1")
        assert result["success"] is False
        GAME_STORE.pop(state.id, None)

    def test_donate_lore_marks_donated_not_removed(self) -> None:
        """After donating a lore fragment, it should remain in the player's lore_fragments
        list with ``donated`` set to True, preventing the same fragment from being donated
        multiple times without destroying collection totals."""
        state = new_game(42, "LoreDonor", shared_universe=True)
        GAME_STORE[state.id] = state
        lf = _make_lore_fragment("lore_double_donate", discovered=True)
        state.lore_fragments.append(lf)
        initial_count = len(state.lore_fragments)

        # First donation should succeed
        result1 = donate_lore(state, "lore_double_donate")
        assert result1["success"] is True

        # Fragment should remain in player's state, now marked as donated
        assert len(state.lore_fragments) == initial_count
        fragment_ids = [f.id for f in state.lore_fragments]
        assert "lore_double_donate" in fragment_ids
        assert lf.donated is True

        # Second donation should fail since fragment is already donated
        result2 = donate_lore(state, "lore_double_donate")
        assert result2["success"] is False
        assert "not found" in result2["detail"].lower()
        GAME_STORE.pop(state.id, None)

    def test_claim_lore_success(self) -> None:
        donor = new_game(42, "LoreDonor", shared_universe=True)
        GAME_STORE[donor.id] = donor
        lf = _make_lore_fragment("lore_claim_test", discovered=True)
        donor.lore_fragments.append(lf)
        don_result = donate_lore(donor, "lore_claim_test")

        claimer = new_game(43, "LoreClaimer", shared_universe=True)
        GAME_STORE[claimer.id] = claimer
        clf = _make_lore_fragment("lore_claim_test", discovered=False)
        claimer.lore_fragments.append(clf)
        result = claim_lore(don_result["donation"]["id"], claimer)
        assert result["success"] is True
        assert clf.discovered is True
        GAME_STORE.pop(donor.id, None)
        GAME_STORE.pop(claimer.id, None)

    def test_claim_lore_marks_fragment_discovered(self) -> None:
        donor = new_game(42, "LoreDonor", shared_universe=True)
        GAME_STORE[donor.id] = donor
        lf = _make_lore_fragment("lore_mark_test", discovered=True)
        donor.lore_fragments.append(lf)
        don_result = donate_lore(donor, "lore_mark_test")

        claimer = new_game(43, "LoreClaimer", shared_universe=True)
        GAME_STORE[claimer.id] = claimer
        clf = _make_lore_fragment("lore_mark_test", discovered=False)
        claimer.lore_fragments.append(clf)
        claim_lore(don_result["donation"]["id"], claimer)
        for lf_item in claimer.lore_fragments:
            if lf_item.id == "lore_mark_test":
                assert lf_item.discovered is True
                assert lf_item.discovery_timestamp != ""
                break
        GAME_STORE.pop(donor.id, None)
        GAME_STORE.pop(claimer.id, None)

    def test_donate_lore_keeps_collected_and_increments_donated(self) -> None:
        """Donating a lore fragment keeps lore_fragments_total and
        lore_fragments_collected stable while lore_fragments_donated
        increases by one and lore_fragments_available decreases by one."""
        state = new_game(42, "LoreDonor", shared_universe=True)
        GAME_STORE[state.id] = state
        lf = _make_lore_fragment("lore_total_test", discovered=True)
        state.lore_fragments.append(lf)

        summary_before = state.state_summary()
        total_before = summary_before["lore_fragments_total"]
        collected_before = summary_before["lore_fragments_collected"]
        donated_before = summary_before["lore_fragments_donated"]
        available_before = summary_before["lore_fragments_available"]

        result = donate_lore(state, "lore_total_test")
        assert result["success"] is True

        summary_after = state.state_summary()
        assert summary_after["lore_fragments_total"] == total_before
        assert summary_after["lore_fragments_collected"] == collected_before
        assert summary_after["lore_fragments_donated"] == donated_before + 1
        assert summary_after["lore_fragments_available"] == available_before - 1
        GAME_STORE.pop(state.id, None)

    def test_claim_lore_succeeds_after_donor_keeps_fragment(self) -> None:
        """A fragment the donor still holds (now donated) can be claimed by another game."""
        donor = new_game(42, "LoreDonor", shared_universe=True)
        GAME_STORE[donor.id] = donor
        lf = _make_lore_fragment("lore_claim_regression", discovered=True)
        donor.lore_fragments.append(lf)
        don_result = donate_lore(donor, "lore_claim_regression")
        assert don_result["success"] is True

        # Donor still holds the fragment (marked donated, not removed)
        assert any(f.id == "lore_claim_regression" for f in donor.lore_fragments)

        claimer = new_game(43, "LoreClaimer", shared_universe=True)
        GAME_STORE[claimer.id] = claimer
        clf = _make_lore_fragment("lore_claim_regression", discovered=False)
        claimer.lore_fragments.append(clf)

        result = claim_lore(don_result["donation"]["id"], claimer)
        assert result["success"] is True
        assert clf.discovered is True
        GAME_STORE.pop(donor.id, None)
        GAME_STORE.pop(claimer.id, None)

    def test_claim_lore_resets_donated_flag(self) -> None:
        """Claiming a fragment a player previously donated re-counts it as collected."""
        donor = new_game(42, "LoreDonor", shared_universe=True)
        GAME_STORE[donor.id] = donor
        lf = _make_lore_fragment("lore_reset_donated", discovered=True)
        donor.lore_fragments.append(lf)
        don_result = donate_lore(donor, "lore_reset_donated")
        assert don_result["success"] is True

        claimer = new_game(43, "LoreClaimer", shared_universe=True)
        GAME_STORE[claimer.id] = claimer
        clf = _make_lore_fragment("lore_reset_donated", discovered=True)
        clf.donated = True
        claimer.lore_fragments.append(clf)

        result = claim_lore(don_result["donation"]["id"], claimer)
        assert result["success"] is True
        assert clf.discovered is True
        assert clf.donated is False
        GAME_STORE.pop(donor.id, None)
        GAME_STORE.pop(claimer.id, None)

    def test_donate_lore_persists_donated_flag(self) -> None:
        """The donated flag survives a full save/load persistence round-trip."""
        from backend.game.manager import game_load

        state = new_game(42, "LoreDonor", shared_universe=True)
        GAME_STORE[state.id] = state
        lf = _make_lore_fragment("lore_persist_donated", discovered=True)
        state.lore_fragments.append(lf)
        result = donate_lore(state, "lore_persist_donated")
        assert result["success"] is True
        assert lf.donated is True

        game_save(state)
        loaded = game_load(state.id)
        assert loaded is not None
        loaded_lf = next(f for f in loaded.lore_fragments if f.id == "lore_persist_donated")
        assert loaded_lf.donated is True
        assert loaded_lf.discovered is True
        GAME_STORE.pop(state.id, None)

    def test_donate_lore_removes_linked_discovery_from_cargo(self) -> None:
        state = new_game(42, "LoreDonor", shared_universe=True)
        GAME_STORE[state.id] = state
        disc = _make_discovery("Architect Relic")
        disc.lore_fragment_id = "lore_architects_1"
        state.discoveries.append(disc)
        state.sync_cargo()
        lf = _make_lore_fragment("lore_architects_1", discovered=True)
        state.lore_fragments.append(lf)

        result = donate_lore(state, "lore_architects_1")
        assert result["success"] is True
        assert all(d.lore_fragment_id != "lore_architects_1" for d in state.discoveries)
        assert disc not in state.discoveries
        assert state.ship.cargo == len(state.discoveries)
        assert state.log_entries[-1]["cargo_change"] == -1
        GAME_STORE.pop(state.id, None)

    def test_donate_lore_removes_all_matching_discoveries(self) -> None:
        state = new_game(42, "LoreDonor", shared_universe=True)
        GAME_STORE[state.id] = state
        disc1 = _make_discovery("Architect Relic A")
        disc1.lore_fragment_id = "lore_architects_1"
        disc2 = _make_discovery("Architect Relic B")
        disc2.lore_fragment_id = "lore_architects_1"
        state.discoveries.extend([disc1, disc2])
        state.sync_cargo()
        lf = _make_lore_fragment("lore_architects_1", discovered=True)
        state.lore_fragments.append(lf)

        result = donate_lore(state, "lore_architects_1")
        assert result["success"] is True
        assert all(d.lore_fragment_id != "lore_architects_1" for d in state.discoveries)
        assert state.ship.cargo == len(state.discoveries) == 0
        assert state.log_entries[-1]["cargo_change"] == -2
        GAME_STORE.pop(state.id, None)

    def test_donate_lore_no_linked_discovery_leaves_cargo(self) -> None:
        state = new_game(42, "LoreDonor", shared_universe=True)
        GAME_STORE[state.id] = state
        plain = _make_discovery("Plain Artifact")
        state.discoveries.append(plain)
        state.sync_cargo()
        lf = _make_lore_fragment("lore_architects_1", discovered=True)
        state.lore_fragments.append(lf)

        result = donate_lore(state, "lore_architects_1")
        assert result["success"] is True
        assert len(state.discoveries) == 1
        assert state.ship.cargo == 1
        assert "cargo_change" not in state.log_entries[-1]
        GAME_STORE.pop(state.id, None)

    def test_donate_lore_maintains_cargo_invariant(self) -> None:
        state = new_game(42, "LoreDonor", shared_universe=True)
        GAME_STORE[state.id] = state
        disc = _make_discovery("Architect Relic")
        disc.lore_fragment_id = "lore_architects_1"
        state.discoveries.append(disc)
        state.sync_cargo()
        lf = _make_lore_fragment("lore_architects_1", discovered=True)
        state.lore_fragments.append(lf)

        donate_lore(state, "lore_architects_1")
        assert len(state.discoveries) == state.ship.cargo
        GAME_STORE.pop(state.id, None)

    def test_post_message_success(self) -> None:
        state = new_game(42, "Poster", shared_universe=True)
        GAME_STORE[state.id] = state
        result = post_message(state, "Hello from the crossroads!")
        assert result["success"] is True
        msg = result["message"]
        assert "id" in msg
        assert msg["text"] == "Hello from the crossroads!"
        assert msg["player_name"] == "Poster"
        GAME_STORE.pop(state.id, None)

    def test_get_messages_returns_messages(self) -> None:
        state = new_game(42, "Poster", shared_universe=True)
        GAME_STORE[state.id] = state
        post_message(state, "Message A")
        post_message(state, "Message B")
        result = get_messages()
        assert len(result["messages"]) >= 2
        GAME_STORE.pop(state.id, None)

    def test_post_message_empty_text_rejected(self) -> None:
        """post_message should reject empty text."""
        state = new_game(42, "Poster", shared_universe=True)
        GAME_STORE[state.id] = state
        result = post_message(state, "")
        assert result["success"] is False
        assert "cannot be empty" in result["detail"].lower()
        GAME_STORE.pop(state.id, None)

    def test_post_message_whitespace_text_rejected(self) -> None:
        """post_message should reject whitespace-only text."""
        state = new_game(42, "Poster", shared_universe=True)
        GAME_STORE[state.id] = state
        result = post_message(state, "   ")
        assert result["success"] is False
        assert "cannot be empty" in result["detail"].lower()
        GAME_STORE.pop(state.id, None)

    def test_post_message_too_long_rejected(self) -> None:
        """post_message should reject text longer than 500 characters."""
        state = new_game(42, "Poster", shared_universe=True)
        GAME_STORE[state.id] = state
        result = post_message(state, "x" * 501)
        assert result["success"] is False
        assert "exceeds" in result["detail"].lower()
        GAME_STORE.pop(state.id, None)

    def test_post_message_pydantic_rejects_empty(self) -> None:
        """PostMessageRequest schema should reject empty text."""
        from pydantic import ValidationError

        from backend.multiplayer.schemas import PostMessageRequest
        with pytest.raises(ValidationError):
            PostMessageRequest(game_id="game-1", text="")

    def test_post_message_pydantic_rejects_whitespace(self) -> None:
        """PostMessageRequest schema should reject whitespace-only text."""
        from pydantic import ValidationError

        from backend.multiplayer.schemas import PostMessageRequest
        with pytest.raises(ValidationError):
            PostMessageRequest(game_id="game-1", text="   ")

    def test_post_message_pydantic_rejects_too_long(self) -> None:
        """PostMessageRequest schema should reject text longer than 500 chars."""
        from pydantic import ValidationError

        from backend.multiplayer.schemas import PostMessageRequest
        with pytest.raises(ValidationError):
            PostMessageRequest(game_id="game-1", text="x" * 501)

    def test_post_message_pydantic_accepts_valid(self) -> None:
        """PostMessageRequest schema should accept valid text."""
        from backend.multiplayer.schemas import PostMessageRequest
        req = PostMessageRequest(game_id="game-1", text="Hello!")
        assert req.text == "Hello!"
        assert req.game_id == "game-1"

    def test_post_message_pydantic_strips_whitespace(self) -> None:
        """PostMessageRequest schema should strip leading/trailing whitespace."""
        from backend.multiplayer.schemas import PostMessageRequest
        req = PostMessageRequest(game_id="game-1", text="  Hello!  ")
        assert req.text == "Hello!"

    def test_claim_item_already_claimed_by_other(self) -> None:
        # Test that claiming an already-claimed item fails at the DB level
        donor = new_game(42, "DonorShip", shared_universe=True)
        GAME_STORE[donor.id] = donor
        disc = _make_discovery(name="Stealable Gem")
        donor.discoveries.append(disc)
        don_result = donate_item(donor, "Stealable Gem", 1)

        claimer1 = new_game(43, "Claimer1", shared_universe=True)
        GAME_STORE[claimer1.id] = claimer1
        result1 = claim_item(don_result["donation"]["id"], claimer1)
        assert result1["success"] is True

        claimer2 = new_game(44, "Claimer2", shared_universe=True)
        GAME_STORE[claimer2.id] = claimer2
        result2 = claim_item(don_result["donation"]["id"], claimer2)
        assert result2["success"] is False

        GAME_STORE.pop(donor.id, None)
        GAME_STORE.pop(claimer1.id, None)
        GAME_STORE.pop(claimer2.id, None)

    def test_claim_item_db_claim_race_condition(self) -> None:
        donor = new_game(42, "DonorShip", shared_universe=True)
        GAME_STORE[donor.id] = donor
        disc = _make_discovery(name="Race Item")
        donor.discoveries.append(disc)
        don_result = donate_item(donor, "Race Item", 1)

        claimer = new_game(43, "Claimer", shared_universe=True)
        GAME_STORE[claimer.id] = claimer

        with patch("backend.multiplayer.crossroads.db_claim_item_partial", return_value=None):
            result = claim_item(don_result["donation"]["id"], claimer)
        assert result["success"] is False

        GAME_STORE.pop(donor.id, None)
        GAME_STORE.pop(claimer.id, None)

    def test_claim_item_no_current_system(self) -> None:
        """claim_item should fail gracefully when ship has no current system."""
        donor = new_game(42, "DonorShip", shared_universe=True)
        GAME_STORE[donor.id] = donor
        disc = _make_discovery(name="NoSys Item")
        donor.discoveries.append(disc)
        don_result = donate_item(donor, "NoSys Item", 1)

        claimer = new_game(43, "ClaimerShip", shared_universe=True)
        GAME_STORE[claimer.id] = claimer
        claimer.ship.current_system_id = ""  # Simulate save corruption
        result = claim_item(don_result["donation"]["id"], claimer)
        assert result["success"] is False
        assert "no current system" in result["detail"].lower()

        # The item must NOT have been claimed in the DB as a side effect.
        items = get_available_items_list()
        still_available = [i for i in items if i["id"] == don_result["donation"]["id"]]
        assert len(still_available) == 1

        GAME_STORE.pop(donor.id, None)
        GAME_STORE.pop(claimer.id, None)

    def test_claim_item_no_current_system_does_not_claim_db(self) -> None:
        """db_claim_item must not be invoked when the ship has no current system."""
        donor = new_game(42, "DonorShip", shared_universe=True)
        GAME_STORE[donor.id] = donor
        disc = _make_discovery(name="NoSys Item Mock")
        donor.discoveries.append(disc)
        don_result = donate_item(donor, "NoSys Item Mock", 1)

        claimer = new_game(43, "ClaimerShip", shared_universe=True)
        GAME_STORE[claimer.id] = claimer
        claimer.ship.current_system_id = ""

        with patch("backend.multiplayer.crossroads.db_claim_item_partial") as mock_db_claim:
            result = claim_item(don_result["donation"]["id"], claimer)
        assert result["success"] is False
        mock_db_claim.assert_not_called()

        GAME_STORE.pop(donor.id, None)
        GAME_STORE.pop(claimer.id, None)

    def test_claim_lore_not_found(self) -> None:
        state = new_game(42, "Claimer", shared_universe=True)
        GAME_STORE[state.id] = state
        result = claim_lore("nonexistent-lore-donation-id", state)
        assert result["success"] is False
        GAME_STORE.pop(state.id, None)

    def test_claim_lore_already_claimed_by_other(self) -> None:
        donor = new_game(42, "LoreDonor", shared_universe=True)
        GAME_STORE[donor.id] = donor
        lf = _make_lore_fragment("lore_double", discovered=True)
        donor.lore_fragments.append(lf)
        don_result = donate_lore(donor, "lore_double")

        claimer1 = new_game(43, "LoreClaimer1", shared_universe=True)
        GAME_STORE[claimer1.id] = claimer1
        clf1 = _make_lore_fragment("lore_double", discovered=False)
        claimer1.lore_fragments.append(clf1)
        result1 = claim_lore(don_result["donation"]["id"], claimer1)
        assert result1["success"] is True

        claimer2 = new_game(44, "LoreClaimer2", shared_universe=True)
        GAME_STORE[claimer2.id] = claimer2
        clf2 = _make_lore_fragment("lore_double", discovered=False)
        claimer2.lore_fragments.append(clf2)
        result2 = claim_lore(don_result["donation"]["id"], claimer2)
        assert result2["success"] is False

        GAME_STORE.pop(donor.id, None)
        GAME_STORE.pop(claimer1.id, None)
        GAME_STORE.pop(claimer2.id, None)

    def test_claim_lore_db_claim_race_condition(self) -> None:
        donor = new_game(42, "LoreDonor", shared_universe=True)
        GAME_STORE[donor.id] = donor
        lf = _make_lore_fragment("lore_race", discovered=True)
        donor.lore_fragments.append(lf)
        don_result = donate_lore(donor, "lore_race")

        claimer = new_game(43, "LoreClaimer", shared_universe=True)
        GAME_STORE[claimer.id] = claimer
        clf = _make_lore_fragment("lore_race", discovered=False)
        claimer.lore_fragments.append(clf)

        with patch("backend.multiplayer.crossroads.db_claim_lore", return_value=None):
            result = claim_lore(don_result["donation"]["id"], claimer)
        assert result["success"] is False

        GAME_STORE.pop(donor.id, None)
        GAME_STORE.pop(claimer.id, None)

    def test_claim_lore_fragment_not_in_game_state(self) -> None:
        """claim_lore must not claim the donation when the fragment is absent."""
        donor = new_game(42, "LoreDonor", shared_universe=True)
        GAME_STORE[donor.id] = donor
        lf = _make_lore_fragment("lore_missing_state", discovered=True)
        donor.lore_fragments.append(lf)
        don_result = donate_lore(donor, "lore_missing_state")

        claimer = new_game(43, "LoreClaimer", shared_universe=True)
        GAME_STORE[claimer.id] = claimer
        # Claimer has no matching lore fragment in its state.
        result = claim_lore(don_result["donation"]["id"], claimer)
        assert result["success"] is False
        assert "not present in game state" in result["detail"].lower()

        # The donation must still be available (not claimed in the DB).
        lore_list = get_available_lore_list()
        still_available = [item for item in lore_list if item["id"] == don_result["donation"]["id"]]
        assert len(still_available) == 1

        GAME_STORE.pop(donor.id, None)
        GAME_STORE.pop(claimer.id, None)

    def test_claim_lore_fragment_not_in_game_state_does_not_claim_db(self) -> None:
        """db_claim_lore must not be invoked when the fragment is absent."""
        donor = new_game(42, "LoreDonor", shared_universe=True)
        GAME_STORE[donor.id] = donor
        lf = _make_lore_fragment("lore_missing_state_mock", discovered=True)
        donor.lore_fragments.append(lf)
        don_result = donate_lore(donor, "lore_missing_state_mock")

        claimer = new_game(43, "LoreClaimer", shared_universe=True)
        GAME_STORE[claimer.id] = claimer

        with patch("backend.multiplayer.crossroads.db_claim_lore") as mock_db_claim:
            result = claim_lore(don_result["donation"]["id"], claimer)
        assert result["success"] is False
        mock_db_claim.assert_not_called()

        GAME_STORE.pop(donor.id, None)
        GAME_STORE.pop(claimer.id, None)
        state = new_game(42, "Donor", shared_universe=True)
        GAME_STORE[state.id] = state
        disc = _make_discovery(name="ListTest Item")
        state.discoveries.append(disc)
        donate_item(state, "ListTest Item", 1)
        items = get_available_items_list()
        found = [i for i in items if i["item_name"] == "ListTest Item"]
        assert len(found) >= 1
        GAME_STORE.pop(state.id, None)

    def test_get_available_lore_list(self) -> None:
        state = new_game(42, "LoreDonor", shared_universe=True)
        GAME_STORE[state.id] = state
        lf = _make_lore_fragment("lore_list_test", discovered=True)
        state.lore_fragments.append(lf)
        donate_lore(state, "lore_list_test")
        lore_list = get_available_lore_list()
        found = [item for item in lore_list if item["fragment_id"] == "lore_list_test"]
        assert len(found) >= 1
        GAME_STORE.pop(state.id, None)

    def test_get_messages_paginated(self) -> None:
        state = new_game(42, "PosterPaginated", shared_universe=True)
        GAME_STORE[state.id] = state
        for i in range(12):
            post_message(state, f"Paginated message {i}")
        result = get_messages(page=1, per_page=5)
        assert result["page"] == 1
        assert result["per_page"] == 5
        assert result["total_messages"] >= 12
        assert result["total_pages"] >= 3
        assert len(result["messages"]) == 5
        result2 = get_messages(page=2, per_page=5)
        assert result2["page"] == 2
        assert len(result2["messages"]) == 5
        page1_texts = {m["text"] for m in result["messages"]}
        page2_texts = {m["text"] for m in result2["messages"]}
        assert page1_texts.isdisjoint(page2_texts)
        GAME_STORE.pop(state.id, None)


# ---------------------------------------------------------------------------
# TestMultiplayerRipples
# ---------------------------------------------------------------------------

class TestMultiplayerRipples:
    def test_create_ripple_within_radius(self) -> None:
        state = new_game(42, "RippleShip", shared_universe=True)
        GAME_STORE[state.id] = state
        system = state.get_current_system()
        disc = _make_discovery(name="Ripple Relic", system_id=system.id)
        result = create_ripple(state, disc)
        # Check that ripples were created for systems within 5 LY
        if result["ripples_created"] > 0:
            for r in result["ripples"]:
                assert r["source_system_id"] == system.id
                assert r["discovery_name"] == "Ripple Relic"
        GAME_STORE.pop(state.id, None)

    def test_create_ripple_batches_db_writes(self) -> None:
        state = new_game(42, "RippleShip", shared_universe=True)
        GAME_STORE[state.id] = state
        try:
            system = state.get_current_system()
            disc = _make_discovery(name="Batch Relic", system_id=system.id)
            with patch("backend.multiplayer.ripples.save_ripple_events") as mock_save:
                result = create_ripple(state, disc)

            assert mock_save.call_count == 1
            mock_save.assert_called_once()
            args = mock_save.call_args[0][0]
            assert isinstance(args, list)
            assert len(args) == result["ripples_created"]
            assert all(isinstance(ripple, RippleEvent) for ripple in args)
        finally:
            GAME_STORE.pop(state.id, None)

    def test_create_ripple_no_current_system(self) -> None:
        state = new_game(42, "RippleShip", shared_universe=True)
        GAME_STORE[state.id] = state
        state.ship.current_system_id = ""
        disc = _make_discovery(name="NoSys Relic")
        result = create_ripple(state, disc)
        assert result["ripples_created"] == 0
        assert result["ripples"] == []
        GAME_STORE.pop(state.id, None)

    def test_get_pending_ripples(self) -> None:
        # Create a ripple from game A targeting a system, then verify
        # game B can see it when in that target system
        state_a = new_game(42, "RippleSource", shared_universe=True)
        GAME_STORE[state_a.id] = state_a
        source_sys = state_a.get_current_system()
        disc = _make_discovery(name="Pending Relic Unique", system_id=source_sys.id)
        result = create_ripple(state_a, disc)

        # Ripples target other systems, not the source
        if result["ripples_created"] > 0:
            # Get the first target system from the created ripple
            _ = result["ripples"][0]["target_system_id"]
            # Now check that the ripple exists in the DB for that target
            from backend.multiplayer.database import (
                get_pending_ripples as db_get_pending,
            )
            db_ripples = db_get_pending(state_a.id)
            # The function filters by game_id not being in acknowledged_by
            # So our ripple should be in there
            names = [r.discovery_name for r in db_ripples]
            assert "Pending Relic Unique" in names
        GAME_STORE.pop(state_a.id, None)

    def test_get_pending_ripples_no_current_system(self) -> None:
        state = new_game(42, "RippleShip", shared_universe=True)
        GAME_STORE[state.id] = state
        state.ship.current_system_id = ""
        ripples = get_pending_ripples(state)
        assert ripples == []
        GAME_STORE.pop(state.id, None)

    def test_acknowledge_ripple_success(self) -> None:
        state = new_game(42, "RippleShip", shared_universe=True)
        GAME_STORE[state.id] = state
        system = state.get_current_system()
        disc = _make_discovery(name="Ack Relic", system_id=system.id)
        result = create_ripple(state, disc)
        if result["ripples_created"] > 0:
            ripple_id = result["ripples"][0]["id"]
            ack_result = acknowledge_ripple(ripple_id, state)
            assert ack_result["success"] is True
        GAME_STORE.pop(state.id, None)

    def test_acknowledge_ripple_not_found(self) -> None:
        state = new_game(42, "RippleShip", shared_universe=True)
        GAME_STORE[state.id] = state
        result = acknowledge_ripple("nonexistent-ripple-id", state)
        assert result["success"] is False
        GAME_STORE.pop(state.id, None)

    def test_create_ripple_propagates_to_all_in_range_systems(self) -> None:
        from backend.generation.universe import distance_between
        state = new_game(42, "RippleShip", shared_universe=True)
        GAME_STORE[state.id] = state
        system = state.get_current_system()
        assert system is not None

        systems_within_5ly = {
            sid for sid, s in state.systems.items()
            if sid != system.id and distance_between(system, s) / 10.0 <= 5
        }

        disc = _make_discovery(name="AllSystems Relic", system_id=system.id)
        result = create_ripple(state, disc)

        assert result["ripples_created"] == len(systems_within_5ly)

        ripple_target_ids = {r["target_system_id"] for r in result["ripples"]}
        assert ripple_target_ids == systems_within_5ly

        for sid in systems_within_5ly:
            assert sid in ripple_target_ids, f"Missing ripple for system {sid}"

        GAME_STORE.pop(state.id, None)

    def test_create_ripple_uses_full_universe_systems(self) -> None:
        from backend.generation.universe import distance_between
        state = new_game(42, "RippleShip", shared_universe=True)
        GAME_STORE[state.id] = state
        system = state.get_current_system()
        assert system is not None

        systems_within_5ly = {
            sid for sid, s in state.systems.items()
            if sid != system.id and distance_between(system, s) / 10.0 <= 5
        }

        for sid, s in state.systems.items():
            s.visited = sid in systems_within_5ly

        disc = _make_discovery(name="FullUniverse Relic", system_id=system.id)
        result = create_ripple(state, disc)

        assert result["ripples_created"] == len(systems_within_5ly)

        ripple_target_ids = {r["target_system_id"] for r in result["ripples"]}
        assert ripple_target_ids == systems_within_5ly

        GAME_STORE.pop(state.id, None)


# ---------------------------------------------------------------------------
# TestRippleRouteIntegration
# ---------------------------------------------------------------------------

class TestRippleRouteIntegration:
    def test_explore_creates_ripples_and_lists_and_acknowledges(self) -> None:
        from backend.multiplayer.database import get_db_ctx

        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]

        source = state.get_current_system()
        source_sys_id = source.id

        body = state.get_current_system().bodies[0]
        body.poi_count = 3
        state.ship.current_body_id = body.id
        game_save(state)

        resp = client.post(f"/api/game/{game_id}/explore")
        assert resp.status_code == 200
        assert len(resp.json()["discoveries"]) >= 1

        with get_db_ctx() as conn:
            rows = conn.execute(
                "SELECT source_game_id, source_system_id, target_system_id, id FROM ripple_events"
            ).fetchall()
        source_rows = [
            r for r in rows
            if r["source_game_id"] == game_id and r["source_system_id"] == source_sys_id
        ]
        assert len(source_rows) >= 1

        target_sys_id = source_rows[0]["target_system_id"]

        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        second_id = resp.json()["game_id"]
        second_state = GAME_STORE[second_id]
        second_state.ship.current_system_id = target_sys_id
        game_save(second_state)

        resp = client.get(f"/api/game/{second_id}/ripples")
        assert resp.status_code == 200
        ripples = resp.json()["ripples"]
        assert ripples
        for ripple in ripples:
            assert "source_game_id" not in ripple
            assert "acknowledged_by" not in ripple
        ripple_id = ripples[0]["id"]

        resp = client.post(f"/api/game/{second_id}/ripple/{ripple_id}/acknowledge")
        assert resp.status_code == 200
        assert resp.json() == {"success": True}

        resp = client.get(f"/api/game/{second_id}/ripples")
        assert resp.status_code == 200
        assert all(r["id"] != ripple_id for r in resp.json()["ripples"])

        GAME_STORE.pop(game_id, None)
        GAME_STORE.pop(second_id, None)

    def test_atmospheric_scan_creates_ripples_in_shared_universe(self) -> None:
        from backend.models.system import Body
        from backend.multiplayer.database import get_db_ctx

        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]

        body = Body(
            id="ripple_atmo_body",
            name="RippleAtmo",
            body_type="planet",
            size=5,
            distance_from_star=0.5,
            biome="volcanic",
            poi_count=3,
        )
        state.get_current_system().bodies.append(body)
        game_save(state)

        resp = client.post(f"/api/game/{game_id}/land/ripple_atmo_body")
        assert resp.status_code == 200

        resp = client.post(f"/api/game/{game_id}/atmospheric-scan")
        assert resp.status_code == 200

        with get_db_ctx() as conn:
            rows = conn.execute(
                "SELECT source_game_id, source_system_id, target_system_id, id FROM ripple_events"
            ).fetchall()
        assert any(r["source_game_id"] == game_id for r in rows)

        GAME_STORE.pop(game_id, None)

    def test_sub_surface_explore_creates_ripples_in_shared_universe(self) -> None:
        from backend.models.system import Body
        from backend.multiplayer.database import get_db_ctx

        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]

        body = Body(
            id="ripple_sub_body",
            name="RippleSub",
            body_type="planet",
            size=5,
            distance_from_star=0.5,
            biome="volcanic",
            poi_count=3,
        )
        state.get_current_system().bodies.append(body)
        game_save(state)

        resp = client.post(f"/api/game/{game_id}/land/ripple_sub_body")
        assert resp.status_code == 200

        resp = client.post(f"/api/game/{game_id}/sub-surface-explore")
        assert resp.status_code == 200

        with get_db_ctx() as conn:
            rows = conn.execute(
                "SELECT source_game_id, source_system_id, target_system_id, id FROM ripple_events"
            ).fetchall()
        assert any(r["source_game_id"] == game_id for r in rows)

        GAME_STORE.pop(game_id, None)

    def test_explore_does_not_create_ripples_in_single_player(self) -> None:
        from backend.multiplayer.database import get_db_ctx

        resp = client.post("/api/game/new", json={"shared_universe": False, "seed": 7})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        assert state.shared_universe is False

        body = state.get_current_system().bodies[0]
        body.poi_count = 3
        state.ship.current_body_id = body.id
        game_save(state)

        resp = client.post(f"/api/game/{game_id}/explore")
        assert resp.status_code == 200
        assert len(resp.json()["discoveries"]) >= 1

        with get_db_ctx() as conn:
            rows = conn.execute(
                "SELECT source_game_id, source_system_id, target_system_id, id FROM ripple_events"
            ).fetchall()
        assert not any(r["source_game_id"] == game_id for r in rows)

        GAME_STORE.pop(game_id, None)

    def _two_discoveries(self, state):
        from backend.models.discovery import Discovery
        sys_id = state.get_current_system().id
        d1 = Discovery(id="multi-disc-1", category="artifact", name="Multi Disc One", description="first", value=10, system_id=sys_id)
        d2 = Discovery(id="multi-disc-2", category="artifact", name="Multi Disc Two", description="second", value=20, system_id=sys_id)
        return [d1, d2]

    def test_atmospheric_scan_creates_one_ripple_per_discovery(self) -> None:
        from unittest.mock import patch

        from backend.multiplayer.database import get_db_ctx

        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        discoveries = self._two_discoveries(state)

        with patch("backend.api.routes.perform_atmospheric_scan", return_value=(True, discoveries)):
            resp = client.post(f"/api/game/{game_id}/atmospheric-scan")
        assert resp.status_code == 200

        with get_db_ctx() as conn:
            rows = conn.execute(
                "SELECT discovery_name FROM ripple_events WHERE source_game_id = ?",
                (game_id,),
            ).fetchall()
        names = {r["discovery_name"] for r in rows}
        assert "Multi Disc One" in names
        assert "Multi Disc Two" in names
        GAME_STORE.pop(game_id, None)

    def test_sub_surface_explore_creates_one_ripple_per_discovery(self) -> None:
        from unittest.mock import patch

        from backend.multiplayer.database import get_db_ctx

        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        discoveries = self._two_discoveries(state)

        with patch("backend.api.routes.perform_sub_surface_exploration", return_value=(True, discoveries)):
            resp = client.post(f"/api/game/{game_id}/sub-surface-explore")
        assert resp.status_code == 200

        with get_db_ctx() as conn:
            rows = conn.execute(
                "SELECT discovery_name FROM ripple_events WHERE source_game_id = ?",
                (game_id,),
            ).fetchall()
        names = {r["discovery_name"] for r in rows}
        assert "Multi Disc One" in names
        assert "Multi Disc Two" in names
        GAME_STORE.pop(game_id, None)

    def test_explore_creates_one_ripple_per_discovery(self) -> None:
        from unittest.mock import patch

        from backend.multiplayer.database import get_db_ctx

        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        discoveries = self._two_discoveries(state)

        with patch("backend.api.routes.explore_surface", return_value=(True, "Explored. Found 2 points of interest.", discoveries)):
            resp = client.post(f"/api/game/{game_id}/explore")
        assert resp.status_code == 200

        with get_db_ctx() as conn:
            rows = conn.execute(
                "SELECT discovery_name FROM ripple_events WHERE source_game_id = ?",
                (game_id,),
            ).fetchall()
        names = {r["discovery_name"] for r in rows}
        assert "Multi Disc One" in names
        assert "Multi Disc Two" in names
        GAME_STORE.pop(game_id, None)


# ---------------------------------------------------------------------------
# TestCrossroadsPublicViews
# ---------------------------------------------------------------------------

class TestCrossroadsPublicViews:
    def test_safe_text_none_returns_none(self) -> None:
        assert _safe_text(None) is None

    def test_safe_text_truncates(self) -> None:
        assert _safe_text("x" * 10, 4) == "xxxx"

    def test_safe_text_default_max_len(self) -> None:
        assert len(_safe_text("x" * 600)) == 500

    def test_opaque_donor_id_is_stable_and_short(self) -> None:
        assert _opaque_donor_id("game-1") == _opaque_donor_id("game-1")
        assert len(_opaque_donor_id("game-1")) == 12
        assert _opaque_donor_id("game-1") != _opaque_donor_id("game-2")

    def test_public_item_view_removes_game_ids_and_adds_donor_id(self) -> None:
        item = CrossroadsItem(
            id="item-1",
            donor_game_id="donor-game",
            donor_name="Name",
            item_name="Thing",
            quantity=1,
            message=None,
            claimed=False,
            claimer_game_id="claimer",
        ).to_dict()
        view = _public_item_view(item)
        assert "donor_game_id" not in view
        assert "claimer_game_id" not in view
        assert view["donor_id"] == _opaque_donor_id("donor-game")
        assert view["message"] is None
        assert "donor_game_id" in item

    def test_public_item_view_truncates_fields(self) -> None:
        item = CrossroadsItem(
            id="item-2",
            donor_game_id="donor-game",
            donor_name="x" * 200,
            item_name="Thing",
            quantity=1,
            message="y" * 600,
        ).to_dict()
        view = _public_item_view(item)
        assert len(view["donor_name"]) == 100
        assert len(view["message"]) == 500

    def test_public_lore_view_removes_game_ids_and_adds_donor_id(self) -> None:
        lore = CrossroadsLore(
            id="lore-1",
            donor_game_id="donor-game",
            donor_name="Name",
            fragment_id="lore_architects_1",
            message=None,
            claimed=False,
            claimer_game_id="claimer",
        ).to_dict()
        view = _public_lore_view(lore)
        assert "donor_game_id" not in view
        assert "claimer_game_id" not in view
        assert view["donor_id"] == _opaque_donor_id("donor-game")
        assert view["fragment_id"] == "lore_architects_1"
        assert "donor_game_id" in lore

    def test_public_lore_view_truncates_fields(self) -> None:
        lore = CrossroadsLore(
            id="lore-2",
            donor_game_id="donor-game",
            donor_name="x" * 200,
            fragment_id="lore_architects_1",
            message="y" * 600,
        ).to_dict()
        view = _public_lore_view(lore)
        assert len(view["donor_name"]) == 100
        assert len(view["message"]) == 500

    def test_public_message_view_removes_game_id(self) -> None:
        msg = CrossroadsMessage(
            id="msg-1",
            game_id="game-1",
            player_name="Pilot",
            text="Hello",
            created_at="2025-01-01T00:00:00Z",
            expires_at="2025-01-08T00:00:00Z",
        ).to_dict()
        view = _public_message_view(msg)
        assert "game_id" not in view
        assert view["player_name"] == "Pilot"
        assert view["text"] == "Hello"
        assert view["id"] == "msg-1"
        assert view["created_at"] == "2025-01-01T00:00:00Z"
        assert view["expires_at"] == "2025-01-08T00:00:00Z"
        assert "game_id" in msg

    def test_public_message_view_truncates_fields(self) -> None:
        msg = CrossroadsMessage(
            id="msg-2",
            game_id="game-1",
            player_name="x" * 200,
            text="y" * 600,
            created_at="2025-01-01T00:00:00Z",
            expires_at="2025-01-08T00:00:00Z",
        ).to_dict()
        view = _public_message_view(msg)
        assert len(view["player_name"]) == 100
        assert len(view["text"]) == 500


# ---------------------------------------------------------------------------
# TestGhostRipplePublicViews
# ---------------------------------------------------------------------------

class TestGhostRipplePublicViews:
    def test_public_ghost_view_removes_game_id(self) -> None:
        ghost = GhostSignature(
            id="ghost-pv-1",
            game_id="other-player-game",
            player_name="Pilot",
            system_id="sys-1",
            timestamp="2025-01-01T00:00:00Z",
            discoveries=["A"],
            message="hi",
            body_visits=["b1"],
        )
        d = ghost.to_dict()
        view = _public_ghost_view(d)
        assert "game_id" not in view
        assert view["player_name"] == "Pilot"
        assert view["message"] == "hi"
        assert view["id"] == "ghost-pv-1"
        assert view["system_id"] == "sys-1"
        assert view["discoveries"] == ["A"]
        assert view["body_visits"] == ["b1"]
        assert "game_id" in d

    def test_public_ghost_view_truncates_fields(self) -> None:
        ghost = GhostSignature(
            id="ghost-pv-2",
            game_id="g",
            player_name="x" * 200,
            system_id="s",
            timestamp="t",
            message="y" * 600,
        )
        view = _public_ghost_view(ghost.to_dict())
        assert len(view["player_name"]) == 100
        assert len(view["message"]) == 500

    def test_public_ripple_view_removes_game_ids_and_acknowledged_by(self) -> None:
        ripple = RippleEvent(
            id="ripple-pv-1",
            source_game_id="other-player-game",
            source_player_name="OtherPilot",
            source_system_id="a",
            target_system_id="b",
            discovery_type="artifact",
            discovery_name="Relic",
            created_at="2025-01-01T00:00:00Z",
            acknowledged_by=["game-x", "game-y"],
        )
        d = ripple.to_dict()
        view = _public_ripple_view(d)
        assert "source_game_id" not in view
        assert "acknowledged_by" not in view
        assert view["source_player_name"] == "OtherPilot"
        assert view["discovery_name"] == "Relic"
        assert view["id"] == "ripple-pv-1"
        assert view["target_system_id"] == "b"
        assert "source_game_id" in d
        assert "acknowledged_by" in d

    def test_public_ripple_view_truncates_fields(self) -> None:
        ripple = RippleEvent(
            id="ripple-pv-2",
            source_game_id="g",
            source_player_name="x" * 200,
            source_system_id="a",
            target_system_id="b",
            discovery_type="artifact",
            discovery_name="y" * 600,
            created_at="t",
        )
        view = _public_ripple_view(ripple.to_dict())
        assert len(view["source_player_name"]) == 100
        assert len(view["discovery_name"]) == 500

    def test_public_traffic_view_removes_game_id(self) -> None:
        trace = TrafficTrace(
            id="trace-pv-1",
            game_id="other-player-game",
            player_name="Pilot",
            system_id="sys-1",
            timestamp="2025-01-01T00:00:00Z",
            bodies_cleared=3,
            scanner_level=2,
            fuel=40,
        )
        d = trace.to_dict()
        view = _public_traffic_view(d)
        assert "game_id" not in view
        assert view["id"] == "trace-pv-1"
        assert view["system_id"] == "sys-1"
        assert view["bodies_cleared"] == 3
        assert view["scanner_level"] == 2
        assert view["fuel"] == 40
        assert "game_id" in d

    def test_public_traffic_view_truncates_player_name(self) -> None:
        trace = TrafficTrace(
            id="trace-pv-2",
            game_id="g",
            player_name="x" * 200,
            system_id="s",
            timestamp="t",
            bodies_cleared=0,
            scanner_level=1,
            fuel=0,
        )
        view = _public_traffic_view(trace.to_dict())
        assert len(view["player_name"]) == 100

    def test_api_system_ghosts_does_not_leak_game_id(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        sys_id = resp.json()["state"]["ship"]["current_system_id"]

        resp = client.post(
            f"/api/game/{game_id}/leave-ghost",
            json={"message": "no leak"},
        )
        assert resp.status_code == 200
        assert "game_id" not in resp.json()["ghost"]

        resp = client.get(f"/api/game/{game_id}/system/{sys_id}/ghosts")
        assert resp.status_code == 200
        data = resp.json()
        for ghost in data["ghosts"]:
            assert "game_id" not in ghost

    def test_api_ripples_does_not_leak_source_game_id(self) -> None:
        from backend.multiplayer.database import save_ripple_event

        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()

        ripple = RippleEvent(
            id="ripple-leak-test",
            source_game_id="other-secret-game",
            source_player_name="OtherPilot",
            source_system_id="other-sys",
            target_system_id=current_sys.id,
            discovery_type="artifact",
            discovery_name="Leak Ripple",
            created_at=datetime.now(UTC).isoformat(),
        )
        save_ripple_event(ripple)

        resp = client.get(f"/api/game/{game_id}/ripples")
        assert resp.status_code == 200
        for ripple in resp.json()["ripples"]:
            assert "source_game_id" not in ripple
            assert "acknowledged_by" not in ripple


# ---------------------------------------------------------------------------
# TestMultiplayerAPI
# ---------------------------------------------------------------------------

class TestMultiplayerAPI:
    def test_api_leave_ghost(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        resp = client.post(
            f"/api/game/{game_id}/leave-ghost",
            json={"message": "API ghost test"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "ghost" in data
        assert data["ghost"]["message"] == "API ghost test"

    def test_api_leave_ghost_no_current_system(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        # Clear current system
        GAME_STORE[game_id].ship.current_system_id = ""

        resp = client.post(
            f"/api/game/{game_id}/leave-ghost",
            json={"message": "Should fail"},
        )
        assert resp.status_code == 400

    def test_api_leave_ghost_game_not_found(self) -> None:
        resp = client.post(
            "/api/game/nonexistent-game/leave-ghost",
            json={"message": "Test"},
        )
        assert resp.status_code == 404

    def test_api_leave_ghost_replaces_prior_note(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        sys_id = resp.json()["state"]["ship"]["current_system_id"]

        first = client.post(
            f"/api/game/{game_id}/leave-ghost",
            json={"message": "First note"},
        )
        assert first.status_code == 200
        first_id = first.json()["ghost"]["id"]

        second = client.post(
            f"/api/game/{game_id}/leave-ghost",
            json={"message": "Second note"},
        )
        assert second.status_code == 200
        assert second.json()["ghost"]["id"] != first_id

        data = client.get(f"/api/game/{game_id}/system/{sys_id}/ghosts").json()
        assert data["total_ghosts"] == 1
        assert data["ghosts"][0]["message"] == "Second note"

    def test_api_leave_ghost_in_reply_to(self) -> None:
        resp_a = client.post("/api/game/new", json={"shared_universe": True})
        assert resp_a.status_code == 200
        game_a = resp_a.json()["game_id"]
        sys_a = resp_a.json()["state"]["ship"]["current_system_id"]

        parent = client.post(
            f"/api/game/{game_a}/leave-ghost",
            json={"message": "Parent note"},
        ).json()["ghost"]

        resp_b = client.post("/api/game/new", json={"shared_universe": True})
        assert resp_b.status_code == 200
        game_b = resp_b.json()["game_id"]
        sys_b = resp_b.json()["state"]["ship"]["current_system_id"]

        assert sys_b == sys_a

        reply = client.post(
            f"/api/game/{game_b}/leave-ghost",
            json={"message": "Reply note", "in_reply_to": parent["id"]},
        )
        assert reply.status_code == 200
        assert reply.json()["ghost"]["in_reply_to"] == parent["id"]

    def test_api_leave_ghost_self_reply_rejected(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        sys_id = resp.json()["state"]["ship"]["current_system_id"]

        parent = client.post(
            f"/api/game/{game_id}/leave-ghost",
            json={"message": "Parent note"},
        )
        assert parent.status_code == 200
        parent_id = parent.json()["ghost"]["id"]

        reply = client.post(
            f"/api/game/{game_id}/leave-ghost",
            json={"message": "Reply note", "in_reply_to": parent_id},
        )
        assert reply.status_code == 400
        assert reply.json()["detail"] == "Referenced note not found in this system"

        data = client.get(f"/api/game/{game_id}/system/{sys_id}/ghosts").json()
        assert data["total_ghosts"] == 1
        assert data["ghosts"][0]["id"] == parent_id
        assert data["ghosts"][0]["message"] == "Parent note"

    def test_api_leave_ghost_in_reply_to_nonexistent(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        reply = client.post(
            f"/api/game/{game_id}/leave-ghost",
            json={"message": "Reply note", "in_reply_to": "does-not-exist"},
        )
        assert reply.status_code == 400
        assert reply.json()["detail"] == "Referenced note not found in this system"

    def test_api_leave_ghost_in_reply_to_different_system(self) -> None:
        from backend.multiplayer.database import save_ghost_signature

        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        # A note in some other system than the player's current system.
        save_ghost_signature(GhostSignature(
            id="ghost-other-system",
            game_id="some-other-game",
            player_name="OtherPilot",
            system_id="some-other-system",
            timestamp=datetime.now(UTC).isoformat(),
        ))

        reply = client.post(
            f"/api/game/{game_id}/leave-ghost",
            json={"message": "Reply note", "in_reply_to": "ghost-other-system"},
        )
        assert reply.status_code == 400
        assert reply.json()["detail"] == "Referenced note not found in this system"

    def test_api_system_ghosts(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        sys_id = resp.json()["state"]["ship"]["current_system_id"]

        # Leave a ghost first
        client.post(
            f"/api/game/{game_id}/leave-ghost",
            json={"message": "For ghosts endpoint"},
        )

        resp = client.get(f"/api/game/{game_id}/system/{sys_id}/ghosts")
        assert resp.status_code == 200
        data = resp.json()
        assert "ghosts" in data
        assert len(data["ghosts"]) >= 1

    def test_api_system_ghosts_game_not_found(self) -> None:
        resp = client.get("/api/game/nonexistent/system/sys-1/ghosts")
        assert resp.status_code == 404

    def test_api_system_ghosts_pagination_default(self) -> None:
        # One active note per player per system: each distinct game can leave
        # exactly one note, so build 15 notes from 15 distinct games to
        # genuinely exercise pagination across different players.
        sys_id = None
        game_id = None
        for i in range(15):
            resp = client.post("/api/game/new", json={"shared_universe": True})
            assert resp.status_code == 200
            game_id = resp.json()["game_id"]
            if sys_id is None:
                sys_id = resp.json()["state"]["ship"]["current_system_id"]
            client.post(
                f"/api/game/{game_id}/leave-ghost",
                json={"message": f"Pagination ghost {i}"},
            )

        resp = client.get(f"/api/game/{game_id}/system/{sys_id}/ghosts")
        assert resp.status_code == 200
        data = resp.json()
        assert "ghosts" in data
        assert data["page"] == 1
        assert data["per_page"] == 10
        assert data["total_ghosts"] >= 15
        assert data["total_pages"] >= 2
        assert len(data["ghosts"]) == 10

    def test_api_system_ghosts_pagination_explicit(self) -> None:
        # See test_api_system_ghosts_pagination_default: build notes from
        # distinct games because each player has at most one note per system.
        sys_id = None
        game_id = None
        for i in range(15):
            resp = client.post("/api/game/new", json={"shared_universe": True})
            assert resp.status_code == 200
            game_id = resp.json()["game_id"]
            if sys_id is None:
                sys_id = resp.json()["state"]["ship"]["current_system_id"]
            client.post(
                f"/api/game/{game_id}/leave-ghost",
                json={"message": f"Explicit pag ghost {i}"},
            )

        resp = client.get(f"/api/game/{game_id}/system/{sys_id}/ghosts?page=2&per_page=5")
        assert resp.status_code == 200
        data = resp.json()
        assert data["page"] == 2
        assert data["per_page"] == 5
        assert data["total_ghosts"] >= 15
        assert data["total_pages"] >= 3
        assert len(data["ghosts"]) == 5

    def test_api_system_ghosts_per_page_capped(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        sys_id = resp.json()["state"]["ship"]["current_system_id"]

        for i in range(5):
            client.post(
                f"/api/game/{game_id}/leave-ghost",
                json={"message": f"Capped ghost {i}"},
            )

        resp = client.get(f"/api/game/{game_id}/system/{sys_id}/ghosts?per_page=100")
        assert resp.status_code == 200
        data = resp.json()
        assert data["per_page"] == 50

    def test_api_system_ghosts_page_out_of_range(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        sys_id = resp.json()["state"]["ship"]["current_system_id"]

        for i in range(5):
            client.post(
                f"/api/game/{game_id}/leave-ghost",
                json={"message": f"OOR ghost {i}"},
            )

        resp = client.get(f"/api/game/{game_id}/system/{sys_id}/ghosts?page=100")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Page out of range"

    def test_api_system_ghosts_page_less_than_one(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        sys_id = resp.json()["state"]["ship"]["current_system_id"]

        resp = client.get(f"/api/game/{game_id}/system/{sys_id}/ghosts?page=0")
        assert resp.status_code == 200
        data = resp.json()
        assert data["page"] == 1  # clamped from 0

    def test_api_system_ghosts_per_page_less_than_one(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        sys_id = resp.json()["state"]["ship"]["current_system_id"]

        resp = client.get(f"/api/game/{game_id}/system/{sys_id}/ghosts?per_page=0")
        assert resp.status_code == 200
        data = resp.json()
        assert data["per_page"] == 1  # clamped from 0

    def test_api_system_ghosts_page_out_of_range_empty(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        sys_id = resp.json()["state"]["ship"]["current_system_id"]

        resp = client.get(f"/api/game/{game_id}/system/{sys_id}/ghosts?page=2")
        assert resp.status_code == 200
        data = resp.json()
        assert data["ghosts"] == []
        assert data["total_ghosts"] == 0
        assert data["total_pages"] == 0

    def test_api_system_ghosts_total_ghosts_and_pages(self) -> None:
        # Build 7 notes from 7 distinct games (one note per player per system).
        sys_id = None
        game_id = None
        for i in range(7):
            resp = client.post("/api/game/new", json={"shared_universe": True})
            assert resp.status_code == 200
            game_id = resp.json()["game_id"]
            if sys_id is None:
                sys_id = resp.json()["state"]["ship"]["current_system_id"]
            client.post(
                f"/api/game/{game_id}/leave-ghost",
                json={"message": f"Total ghost {i}"},
            )

        resp = client.get(f"/api/game/{game_id}/system/{sys_id}/ghosts?per_page=3")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total_ghosts"] >= 7
        assert data["total_pages"] == 3
        assert len(data["ghosts"]) == 3

    def test_api_system_traffic(self) -> None:
        from backend.multiplayer.database import save_traffic_trace

        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        sys_id = resp.json()["state"]["ship"]["current_system_id"]

        save_traffic_trace(TrafficTrace(
            id="trace-api-1",
            game_id="other-game",
            player_name="OtherPilot",
            system_id=sys_id,
            timestamp=datetime.now(UTC).isoformat(),
            bodies_cleared=2,
            scanner_level=3,
            fuel=30,
        ))

        resp = client.get(f"/api/game/{game_id}/system/{sys_id}/traffic")
        assert resp.status_code == 200
        data = resp.json()
        assert "traffic" in data
        assert len(data["traffic"]) >= 1
        assert data["total_traces"] >= 1
        assert "game_id" not in data["traffic"][0]

    def test_api_system_traffic_game_not_found(self) -> None:
        resp = client.get("/api/game/nonexistent/system/sys-1/traffic")
        assert resp.status_code == 404

    def test_api_system_traffic_pagination(self) -> None:
        from backend.multiplayer.database import save_traffic_trace

        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        sys_id = resp.json()["state"]["ship"]["current_system_id"]

        for i in range(15):
            save_traffic_trace(TrafficTrace(
                id=f"trace-api-pg-{i}",
                game_id=f"game-{i}",
                player_name="Pilot",
                system_id=sys_id,
                timestamp=(datetime.now(UTC) + timedelta(seconds=i)).isoformat(),
                bodies_cleared=i,
                scanner_level=1,
                fuel=10,
            ))

        resp = client.get(f"/api/game/{game_id}/system/{sys_id}/traffic?per_page=5")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total_traces"] >= 15
        assert data["per_page"] == 5
        assert len(data["traffic"]) == 5

    def test_api_system_traffic_page_out_of_range(self) -> None:
        from backend.multiplayer.database import save_traffic_trace

        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        sys_id = resp.json()["state"]["ship"]["current_system_id"]

        save_traffic_trace(TrafficTrace(
            id="trace-api-oor",
            game_id="other-game",
            player_name="OtherPilot",
            system_id=sys_id,
            timestamp=datetime.now(UTC).isoformat(),
            bodies_cleared=0,
            scanner_level=1,
            fuel=10,
        ))

        resp = client.get(f"/api/game/{game_id}/system/{sys_id}/traffic?page=100")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Page out of range"

    def test_api_system_traffic_page_clamped(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        sys_id = resp.json()["state"]["ship"]["current_system_id"]

        resp = client.get(f"/api/game/{game_id}/system/{sys_id}/traffic?page=0&per_page=0")
        assert resp.status_code == 200
        data = resp.json()
        assert data["page"] == 1
        assert data["per_page"] == 1
        assert data["total_traces"] == 0
        assert data["total_pages"] == 0

    def test_api_jump_records_traffic_not_ghost(self) -> None:
        from backend.multiplayer.database import (
            get_ghost_signatures,
            get_traffic_traces,
        )

        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        sys_id = resp.json()["state"]["ship"]["current_system_id"]

        nearby = client.get(f"/api/game/{game_id}/nearby").json()
        reachable = [n for n in nearby["nearby"] if n["reachable"]]
        assert reachable, "expected at least one reachable system"
        target_id = reachable[0]["id"]

        resp = client.post(f"/api/game/{game_id}/jump/{target_id}")
        assert resp.status_code == 200

        traces = get_traffic_traces(sys_id)
        assert any(t.game_id == game_id and t.system_id == sys_id for t in traces)

        ghosts = get_ghost_signatures(sys_id)
        assert all(g.game_id != game_id for g in ghosts)

    def test_api_crossroads_items(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        state = GAME_STORE[game_id]
        disc = _make_discovery(
            name="Public View Item",
            system_id=state.get_current_system().id if state.get_current_system() else "sys-1",
        )
        state.discoveries.append(disc)
        game_save(state)

        resp = client.post(
            "/api/crossroads/donate-item",
            json={"game_id": game_id, "item_name": "Public View Item", "quantity": 1},
        )
        assert resp.status_code == 200

        resp = client.get(f"/api/crossroads/items?game_id={game_id}")
        assert resp.status_code == 200
        data = resp.json()
        assert "items" in data
        assert "page" in data
        assert "per_page" in data
        assert "total_items" in data
        assert "total_pages" in data
        assert len(data["items"]) >= 1
        for item in data["items"]:
            assert "donor_game_id" not in item
            assert "donor_id" in item

    def test_api_donate_item(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        sys_id = resp.json()["state"]["ship"]["current_system_id"]

        # Add a discovery to cargo
        state = GAME_STORE[game_id]
        disc = _make_discovery(name="API Donate Item", system_id=sys_id)
        state.discoveries.append(disc)
        game_save(state)

        resp = client.post(
            "/api/crossroads/donate-item",
            json={"game_id": game_id, "item_name": "API Donate Item", "quantity": 1},
        )
        assert resp.status_code == 200
        assert resp.json()["success"] is True

    def test_api_donate_item_not_found(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        resp = client.post(
            "/api/crossroads/donate-item",
            json={"game_id": game_id, "item_name": "NonexistentItem", "quantity": 1},
        )
        assert resp.status_code == 400

    def test_api_donate_item_lore_linked_returns_400(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        sys_id = resp.json()["state"]["ship"]["current_system_id"]

        state = GAME_STORE[game_id]
        disc = _make_discovery(name="Lore Ore", system_id=sys_id)
        disc.lore_fragment_id = "lore_frag_1"
        state.discoveries.append(disc)
        game_save(state)

        resp = client.post(
            "/api/crossroads/donate-item",
            json={"game_id": game_id, "item_name": "Lore Ore", "quantity": 1},
        )
        assert resp.status_code == 400
        assert "lore-linked discovery and cannot be donated as an item" in resp.json()["detail"]
        assert "No discovery named" not in resp.json()["detail"]

    def test_api_claim_item(self) -> None:
        # Create donor game and donate
        donor_resp = client.post("/api/game/new", json={"shared_universe": True, "ship_name": "Donor"})
        assert donor_resp.status_code == 200
        donor_id = donor_resp.json()["game_id"]

        donor_state = GAME_STORE[donor_id]
        disc = _make_discovery(name="API Claim Item")
        donor_state.discoveries.append(disc)
        game_save(donor_state)

        don_resp = client.post(
            "/api/crossroads/donate-item",
            json={"game_id": donor_id, "item_name": "API Claim Item", "quantity": 1},
        )
        assert don_resp.status_code == 200
        item_id = don_resp.json()["donation"]["id"]

        # Create claimer game and claim
        claimer_resp = client.post("/api/game/new", json={"shared_universe": True, "ship_name": "Claimer"})
        assert claimer_resp.status_code == 200
        claimer_id = claimer_resp.json()["game_id"]

        resp = client.post(
            f"/api/crossroads/claim-item/{item_id}",
            json={"game_id": claimer_id},
        )
        assert resp.status_code == 200
        assert resp.json()["success"] is True
        item = resp.json()["item"]
        assert "donor_game_id" not in item
        assert "claimer_game_id" not in item
        assert item["donor_id"] == _opaque_donor_id(donor_id)

    def test_api_claim_item_not_found(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        resp = client.post(
            "/api/crossroads/claim-item/nonexistent-item-id",
            json={"game_id": game_id},
        )
        assert resp.status_code == 400

    def test_api_crossroads_lore(self) -> None:
        game_id = _ensure_game()
        resp = client.get(f"/api/crossroads/lore?game_id={game_id}")
        assert resp.status_code == 200
        data = resp.json()
        assert "lore" in data
        assert "page" in data
        assert "per_page" in data
        assert "total_lore" in data
        assert "total_pages" in data

    def test_api_donate_lore(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        state = GAME_STORE[game_id]
        lf = _make_lore_fragment("lore_api_donate_1", discovered=True)
        state.lore_fragments.append(lf)
        game_save(state)

        resp = client.post(
            "/api/crossroads/donate-lore",
            json={"game_id": game_id, "fragment_id": "lore_api_donate_1"},
        )
        assert resp.status_code == 200
        assert resp.json()["success"] is True

    def test_api_donate_lore_not_discovered(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        state = GAME_STORE[game_id]
        lf = _make_lore_fragment("lore_api_not_disc", discovered=False)
        state.lore_fragments.append(lf)
        game_save(state)

        resp = client.post(
            "/api/crossroads/donate-lore",
            json={"game_id": game_id, "fragment_id": "lore_api_not_disc"},
        )
        assert resp.status_code == 400

    def test_api_claim_lore(self) -> None:
        # Donate lore from donor
        donor_resp = client.post("/api/game/new", json={"shared_universe": True, "ship_name": "LoreDonor"})
        assert donor_resp.status_code == 200
        donor_id = donor_resp.json()["game_id"]

        donor_state = GAME_STORE[donor_id]
        lf = _make_lore_fragment("lore_api_claim", discovered=True)
        donor_state.lore_fragments.append(lf)
        game_save(donor_state)

        don_resp = client.post(
            "/api/crossroads/donate-lore",
            json={"game_id": donor_id, "fragment_id": "lore_api_claim"},
        )
        assert don_resp.status_code == 200
        donation_id = don_resp.json()["donation"]["id"]

        # Claim from claimer
        claimer_resp = client.post("/api/game/new", json={"shared_universe": True, "ship_name": "LoreClaimer"})
        assert claimer_resp.status_code == 200
        claimer_id = claimer_resp.json()["game_id"]

        claimer_state = GAME_STORE[claimer_id]
        clf = _make_lore_fragment("lore_api_claim", discovered=False)
        claimer_state.lore_fragments.append(clf)
        game_save(claimer_state)

        resp = client.post(
            f"/api/crossroads/claim-lore/{donation_id}",
            json={"game_id": claimer_id},
        )
        assert resp.status_code == 200
        assert resp.json()["success"] is True
        lore = resp.json()["lore"]
        assert "donor_game_id" not in lore
        assert "claimer_game_id" not in lore
        assert lore["donor_id"] == _opaque_donor_id(donor_id)

    def test_api_claim_lore_not_found(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        resp = client.post(
            "/api/crossroads/claim-lore/nonexistent-donation-id",
            json={"game_id": game_id},
        )
        assert resp.status_code == 400

    def test_api_crossroads_messages(self) -> None:
        game_id = _ensure_game()
        resp = client.get(f"/api/crossroads/messages?game_id={game_id}")
        assert resp.status_code == 200
        data = resp.json()
        assert "messages" in data
        assert "page" in data
        assert "per_page" in data
        assert "total_messages" in data
        assert "total_pages" in data

    def test_api_crossroads_messages_pagination(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        for i in range(15):
            client.post(
                "/api/crossroads/post-message",
                json={"game_id": game_id, "text": f"Pagination test message {i}"},
            )

        r1 = client.get(f"/api/crossroads/messages?game_id={game_id}&page=1&per_page=5")
        assert r1.status_code == 200
        d1 = r1.json()
        assert len(d1["messages"]) == 5
        assert d1["page"] == 1
        assert d1["per_page"] == 5
        assert d1["total_messages"] >= 15
        assert d1["total_pages"] >= 3

        r2 = client.get(f"/api/crossroads/messages?game_id={game_id}&page=2&per_page=5")
        assert r2.status_code == 200
        d2 = r2.json()
        assert len(d2["messages"]) == 5

        r3 = client.get(f"/api/crossroads/messages?game_id={game_id}&page=3&per_page=5")
        assert r3.status_code == 200
        d3 = r3.json()
        assert len(d3["messages"]) == 5

        r4 = client.get(f"/api/crossroads/messages?game_id={game_id}&page=4&per_page=5")
        assert r4.status_code == 404

        r_default = client.get(f"/api/crossroads/messages?game_id={game_id}")
        assert r_default.status_code == 200
        d_default = r_default.json()
        assert len(d_default["messages"]) >= 10
        assert d_default["per_page"] == 10

        r_capped = client.get(f"/api/crossroads/messages?game_id={game_id}&per_page=100")
        assert r_capped.status_code == 200
        d_capped = r_capped.json()
        assert d_capped["per_page"] == 50

        for key in ("page", "per_page", "total_messages", "total_pages"):
            assert key in d1
            assert key in d2
            assert key in d3

    def test_api_crossroads_messages_page_less_than_one(self) -> None:
        """api_crossroads_messages should clamp page < 1 to 1."""
        game_id = _ensure_game()
        resp = client.get(f"/api/crossroads/messages?game_id={game_id}&page=0")
        assert resp.status_code == 200
        data = resp.json()
        assert data["page"] == 1
        for key in ("messages", "page", "per_page", "total_messages", "total_pages"):
            assert key in data


    def test_api_crossroads_messages_per_page_less_than_one(self) -> None:
        """api_crossroads_messages should clamp per_page < 1 to 1."""
        game_id = _ensure_game()
        resp = client.get(f"/api/crossroads/messages?game_id={game_id}&per_page=0")
        assert resp.status_code == 200
        data = resp.json()
        assert data["per_page"] == 1
        for key in ("messages", "page", "per_page", "total_messages", "total_pages"):
            assert key in data

    def test_api_crossroads_messages_page_out_of_range(self) -> None:
        """api_crossroads_messages should return 404 for out-of-range pages with messages."""
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        # Post 5 messages (so with per_page=5, there's exactly 1 page)
        for i in range(5):
            client.post(
                "/api/crossroads/post-message",
                json={"game_id": game_id, "text": f"OOR test message {i}"},
            )

        # Page 1 should work fine
        r1 = client.get(f"/api/crossroads/messages?game_id={game_id}&page=1&per_page=5")
        assert r1.status_code == 200
        data = r1.json()
        assert len(data["messages"]) == 5
        assert data["total_pages"] == 1

        # Page 2 should return 404 (out of range, and total_messages > 0)
        r2 = client.get(f"/api/crossroads/messages?game_id={game_id}&page=2&per_page=5")
        assert r2.status_code == 404
        assert r2.json()["detail"] == "Page out of range"

    def test_api_crossroads_messages_page_out_of_range_empty_db(self) -> None:
        """api_crossroads_messages should NOT return 404 for out-of-range pages when there are no messages."""
        game_id = _ensure_game()
        # No messages posted, so total_messages == 0
        r = client.get(f"/api/crossroads/messages?game_id={game_id}&page=2&per_page=5")
        assert r.status_code == 200
        data = r.json()
        assert len(data["messages"]) == 0
        assert data["total_messages"] == 0
        assert data["total_pages"] == 0

    def test_api_crossroads_items_pagination(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        state = GAME_STORE[game_id]
        for i in range(30):
            state.discoveries.append(_make_discovery(name=f"Pag Item {i}"))
        game_save(state)

        for i in range(30):
            resp = client.post(
                "/api/crossroads/donate-item",
                json={"game_id": game_id, "item_name": f"Pag Item {i}", "quantity": 1},
            )
            assert resp.status_code == 200

        r1 = client.get(f"/api/crossroads/items?game_id={game_id}&page=1&per_page=10")
        assert r1.status_code == 200
        d1 = r1.json()
        assert len(d1["items"]) == 10
        assert d1["page"] == 1
        assert d1["per_page"] == 10
        assert d1["total_items"] >= 30
        assert d1["total_pages"] >= 3

        r2 = client.get(f"/api/crossroads/items?game_id={game_id}&page=2&per_page=10")
        assert r2.status_code == 200
        d2 = r2.json()
        assert len(d2["items"]) == 10

        page1_ids = {i["id"] for i in d1["items"]}
        page2_ids = {i["id"] for i in d2["items"]}
        assert page1_ids.isdisjoint(page2_ids)

        for item in d1["items"] + d2["items"]:
            assert "donor_game_id" not in item
            assert "donor_id" in item

    def test_api_crossroads_items_per_page_capped(self) -> None:
        game_id = _ensure_game()
        resp = client.get(f"/api/crossroads/items?game_id={game_id}&per_page=100")
        assert resp.status_code == 200
        assert resp.json()["per_page"] == 50

    def test_api_crossroads_items_page_clamped(self) -> None:
        game_id = _ensure_game()
        resp = client.get(f"/api/crossroads/items?game_id={game_id}&page=0")
        assert resp.status_code == 200
        assert resp.json()["page"] == 1

    def test_api_crossroads_items_page_out_of_range_empty(self) -> None:
        game_id = _ensure_game()
        resp = client.get(f"/api/crossroads/items?game_id={game_id}&page=5&per_page=10")
        assert resp.status_code == 200
        data = resp.json()
        assert data["items"] == []
        assert data["total_items"] == 0
        assert data["total_pages"] == 0

    def test_api_crossroads_lore_pagination(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        state = GAME_STORE[game_id]
        for i in range(30):
            state.lore_fragments.append(_make_lore_fragment(f"lore_pag_{i}", discovered=True))
        game_save(state)

        for i in range(30):
            resp = client.post(
                "/api/crossroads/donate-lore",
                json={"game_id": game_id, "fragment_id": f"lore_pag_{i}"},
            )
            assert resp.status_code == 200

        r1 = client.get(f"/api/crossroads/lore?game_id={game_id}&page=1&per_page=10")
        assert r1.status_code == 200
        d1 = r1.json()
        assert len(d1["lore"]) == 10
        assert d1["page"] == 1
        assert d1["per_page"] == 10
        assert d1["total_lore"] >= 30
        assert d1["total_pages"] >= 3

        r2 = client.get(f"/api/crossroads/lore?game_id={game_id}&page=2&per_page=10")
        assert r2.status_code == 200
        d2 = r2.json()
        assert len(d2["lore"]) == 10

        for lore in d1["lore"] + d2["lore"]:
            assert "donor_game_id" not in lore
            assert "donor_id" in lore

    def test_api_crossroads_lore_per_page_capped(self) -> None:
        game_id = _ensure_game()
        resp = client.get(f"/api/crossroads/lore?game_id={game_id}&per_page=100")
        assert resp.status_code == 200
        assert resp.json()["per_page"] == 50

    def test_api_crossroads_lore_page_clamped(self) -> None:
        game_id = _ensure_game()
        resp = client.get(f"/api/crossroads/lore?game_id={game_id}&page=0")
        assert resp.status_code == 200
        assert resp.json()["page"] == 1

    def test_api_crossroads_lore_page_out_of_range_empty(self) -> None:
        game_id = _ensure_game()
        resp = client.get(f"/api/crossroads/lore?game_id={game_id}&page=5&per_page=10")
        assert resp.status_code == 200
        data = resp.json()
        assert data["lore"] == []
        assert data["total_lore"] == 0
        assert data["total_pages"] == 0

    def test_api_crossroads_messages_sanitized(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True, "ship_name": "MsgAuthor"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        resp = client.post(
            "/api/crossroads/post-message",
            json={"game_id": game_id, "text": "Sanitized message"},
        )
        assert resp.status_code == 200

        resp = client.get(f"/api/crossroads/messages?game_id={game_id}")
        assert resp.status_code == 200
        messages = resp.json()["messages"]
        assert len(messages) >= 1
        msg = messages[0]
        assert "game_id" not in msg
        assert msg["player_name"] == "MsgAuthor"
        assert msg["text"] == "Sanitized message"
        assert "id" in msg
        assert "created_at" in msg
        assert "expires_at" in msg

    def test_api_post_message(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        resp = client.post(
            "/api/crossroads/post-message",
            json={"game_id": game_id, "text": "API test message"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "message" in data
        assert data["message"]["text"] == "API test message"

    def test_api_post_message_returns_400_on_error(self) -> None:
        """api_post_message should return 400 when post_message returns an error."""
        from unittest.mock import patch
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        with patch("backend.multiplayer.api.post_message") as mock_post:
            mock_post.return_value = {"success": False, "detail": "Something went wrong"}
            resp = client.post(
                "/api/crossroads/post-message",
                json={"game_id": game_id, "text": "Valid text"},
            )
        assert resp.status_code == 400
        data = resp.json()
        assert "Something went wrong" in data["detail"]

    def test_api_ripples(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        # Get current system and create a ripple targeting it
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()

        import uuid

        from backend.multiplayer.database import save_ripple_event
        from backend.multiplayer.models import RippleEvent
        ripple = RippleEvent(
            id=str(uuid.uuid4()),
            source_game_id="other-game",
            source_player_name="OtherPilot",
            source_system_id="other-sys",
            target_system_id=current_sys.id,
            discovery_type="artifact",
            discovery_name="API Ripple Test",
            created_at=datetime.now(UTC).isoformat(),
        )
        save_ripple_event(ripple)

        resp = client.get(f"/api/game/{game_id}/ripples")
        assert resp.status_code == 200
        assert "ripples" in resp.json()

    def test_api_ripples_game_not_found(self) -> None:
        resp = client.get("/api/game/nonexistent/ripples")
        assert resp.status_code == 404

    def test_api_acknowledge_ripple(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()

        import uuid

        from backend.multiplayer.database import save_ripple_event
        from backend.multiplayer.models import RippleEvent
        ripple_id = str(uuid.uuid4())
        ripple = RippleEvent(
            id=ripple_id,
            source_game_id="other-game",
            source_player_name="OtherPilot",
            source_system_id="other-sys",
            target_system_id=current_sys.id,
            discovery_type="lore",
            discovery_name="API Ack Ripple",
            created_at=datetime.now(UTC).isoformat(),
        )
        save_ripple_event(ripple)

        resp = client.post(f"/api/game/{game_id}/ripple/{ripple_id}/acknowledge")
        assert resp.status_code == 200
        assert resp.json()["success"] is True

    def test_api_acknowledge_ripple_not_found(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        resp = client.post(f"/api/game/{game_id}/ripple/nonexistent-ripple/acknowledge")
        assert resp.status_code == 400

    def test_game_exists_in_store(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        assert _game_exists(game_id) is True

    def test_game_exists_in_db_not_in_store(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE.pop(game_id)
        game_save(state)
        assert game_id not in GAME_STORE
        assert _game_exists(game_id) is True

    def test_game_exists_not_found(self) -> None:
        assert _game_exists("nonexistent-game-id") is False

    def test_get_lock_returns_lock(self) -> None:
        """Verify that _get_lock returns a threading.Lock instance."""
        import threading

        from backend.api.routes import _get_lock
        lock = _get_lock("test-get-lock-1")
        assert isinstance(lock, type(threading.Lock()))

    def test_get_lock_same_game_id(self) -> None:
        """Verify that _get_lock returns the same lock for the same game_id."""
        from backend.api.routes import _get_lock
        lock1 = _get_lock("test-get-lock-2")
        lock2 = _get_lock("test-get-lock-2")
        assert lock1 is lock2

    def test_get_lock_different_game_ids(self) -> None:
        """Verify that _get_lock returns different locks for different game_ids."""
        from backend.api.routes import _get_lock
        lock1 = _get_lock("test-get-lock-3a")
        lock2 = _get_lock("test-get-lock-3b")
        assert lock1 is not lock2

    def test_cleanup_game_lock_removes_lock(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        _get_lock(game_id)
        assert game_id in _game_locks
        assert game_id in _lock_last_access

        _cleanup_game_lock(game_id)
        assert game_id not in _game_locks
        assert game_id not in _lock_last_access

    def test_cleanup_game_lock_nonexistent(self) -> None:
        _cleanup_game_lock("nonexistent-game-id")

    def test_check_game_404_preserves_held_lock(self) -> None:
        """_check_game's 404 path must not drop the lock the caller currently holds."""
        from fastapi import HTTPException

        game_id = "nonexistent-check-game-id"
        _game_locks.pop(game_id, None)
        _lock_last_access.pop(game_id, None)

        lock = _get_lock(game_id)
        assert game_id in _game_locks

        lock.acquire()
        try:
            with pytest.raises(HTTPException) as exc_info:
                _check_game(game_id)
            assert exc_info.value.status_code == 404
            assert game_id in _game_locks
            assert game_id in _lock_last_access
        finally:
            lock.release()

        _cleanup_game_lock(game_id)
        assert game_id not in _game_locks
        assert game_id not in _lock_last_access

    def test_get_lock_returns_same_lock_for_existing_game(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        lock1 = _get_lock(game_id)
        lock2 = _get_lock(game_id)
        assert lock1 is lock2

    def test_lock_serializes_concurrent_requests(self) -> None:
        """Verify that the lock serializes concurrent access to prevent state corruption."""
        import concurrent.futures

        from backend.api.routes import _game_locks

        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        sys_id = resp.json()["state"]["ship"]["current_system_id"]

        _game_locks.pop(game_id, None)

        ghost_count_before = len(client.get(
            f"/api/game/{game_id}/system/{sys_id}/ghosts"
        ).json()["ghosts"])

        num_threads = 5
        results = []

        def leave_ghost():
            r = client.post(
                f"/api/game/{game_id}/leave-ghost",
                json={"message": "Concurrent test"},
            )
            return r.status_code

        with concurrent.futures.ThreadPoolExecutor(max_workers=num_threads) as executor:
            futures = [executor.submit(leave_ghost) for _ in range(num_threads)]
            for future in concurrent.futures.as_completed(futures):
                results.append(future.result())

        assert all(r == 200 for r in results)

        ghost_count_after = len(client.get(
            f"/api/game/{game_id}/system/{sys_id}/ghosts"
        ).json()["ghosts"])
        # One active note per player per system: the five concurrent posts
        # from the same game are serialized by the per-game lock and each
        # replaces the prior note, so exactly one note remains.
        assert ghost_count_after == ghost_count_before + 1

    def test_get_lock_time_sweep_triggers(self) -> None:
        """A time-triggered sweep runs without deadlock when the interval elapses."""
        import backend.api.routes as api_routes

        try:
            api_routes._last_sweep = 0.0
            with patch("backend.api.routes.time.time", return_value=1000.0):
                for i in range(105):
                    lock = api_routes._get_lock(f"dummy-time-sweep-{i}")
                    assert lock is not None
            assert api_routes._last_sweep == 1000.0
        finally:
            for i in range(105):
                api_routes._cleanup_game_lock(f"dummy-time-sweep-{i}")
            api_routes._last_sweep = 0.0

    def test_get_lock_time_sweep_preserves_recently_accessed(self) -> None:
        """A time-triggered sweep does NOT remove recently accessed locks."""
        import backend.api.routes as api_routes

        game_id = "recently-accessed-game"
        api_routes._game_locks.pop(game_id, None)
        api_routes._lock_last_access.pop(game_id, None)

        try:
            with patch("backend.api.routes.time.time", return_value=1000.0):
                _get_lock(game_id)
                assert game_id in _game_locks

                api_routes._last_sweep = 0.0
                _get_lock("recently-accessed-other")

            assert game_id in _game_locks
        finally:
            _cleanup_game_lock(game_id)
            _cleanup_game_lock("recently-accessed-other")
            api_routes._last_sweep = 0.0

    def test_get_lock_time_sweep_removes_old_stale(self) -> None:
        """A time-triggered sweep removes locks not accessed past the stale threshold."""
        import backend.api.routes as api_routes

        stale_id = "old-stale-time-sweep-game"
        api_routes._game_locks.pop(stale_id, None)
        api_routes._lock_last_access.pop(stale_id, None)

        try:
            with patch("backend.api.routes.time.time", return_value=0.0):
                _get_lock(stale_id)
            assert stale_id in _game_locks

            api_routes._last_sweep = 0.0
            with patch("backend.api.routes.time.time", return_value=1000.0):
                _get_lock("old-stale-time-sweep-other")

            assert stale_id not in _game_locks
        finally:
            _cleanup_game_lock(stale_id)
            _cleanup_game_lock("old-stale-time-sweep-other")
            api_routes._last_sweep = 0.0

    def test_cleanup_game_lock_no_keyerror_with_time_sweep(self) -> None:
        """_cleanup_game_lock must not cause KeyError in _get_lock's sweep."""
        import backend.api.routes as api_routes

        stale_id = "race-condition-stale-game"
        api_routes._game_locks.pop(stale_id, None)
        api_routes._lock_last_access.pop(stale_id, None)

        try:
            with patch("backend.api.routes.time.time", return_value=0.0):
                _get_lock(stale_id)
                assert stale_id in _game_locks

                # Simulate the race: _cleanup_game_lock removes the entry while
                # _get_lock's sweep is about to process it. Both now acquire
                # _lock_for_locks, so this must not raise KeyError.
                _cleanup_game_lock(stale_id)
                api_routes._last_sweep = 0.0

            with patch("backend.api.routes.time.time", return_value=1000.0):
                _get_lock("race-condition-other")

            assert stale_id not in _game_locks
        finally:
            _cleanup_game_lock(stale_id)
            _cleanup_game_lock("race-condition-other")
            api_routes._last_sweep = 0.0

    def test_cleanup_stale_locks_concurrent_safety(self) -> None:
        """Verify _cleanup_stale_locks is safe when called concurrently with _get_lock."""
        import concurrent.futures
        
        # Create several game states
        states = {}
        for i in range(10):
            state = new_game(42 + i, f"ConcurrentTest-{i}", shared_universe=True)
            states[f"concurrent-game-{i}"] = state
            GAME_STORE[f"concurrent-game-{i}"] = state
        
        # Create locks for all games
        for gid in states:
            _get_lock(gid)
        
        # Remove some games from GAME_STORE to make them stale
        stale_ids = [f"concurrent-game-{i}" for i in range(5)]
        for gid in stale_ids:
            del GAME_STORE[gid]
        
        active_ids = [f"concurrent-game-{i}" for i in range(5, 10)]
        
        # Run cleanup and lock creation concurrently
        def run_cleanup():
            _cleanup_stale_locks()
        
        def create_new_lock():
            # Create a lock for a new game (simulating concurrent access)
            state = new_game(99, "NewConcurrent", shared_universe=True)
            gid = state.id
            GAME_STORE[gid] = state
            _get_lock(gid)
            # Also try to get locks for existing games
            for gid in active_ids:
                _get_lock(gid)
        
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
            futures = []
            for _ in range(5):
                futures.append(executor.submit(run_cleanup))
                futures.append(executor.submit(create_new_lock))
            concurrent.futures.wait(futures)
        
        # Check stale locks are removed
        for gid in stale_ids:
            assert gid not in _game_locks, f"Stale lock {gid} was not removed"
        
        # Check active locks are preserved
        for gid in active_ids:
            assert gid in _game_locks, f"Active lock {gid} was removed"
        
        # Clean up
        for gid in list(states.keys()):
            GAME_STORE.pop(gid, None)
        for gid in list(_game_locks.keys()):
            if gid not in active_ids:
                _game_locks.pop(gid, None)


# ---------------------------------------------------------------------------
# TestSharedUniverse
# ---------------------------------------------------------------------------

class TestSharedUniverse:
    def test_new_game_default_shared_universe_false(self) -> None:
        state = new_game(42, "TestDefault", shared_universe=False)
        assert state.shared_universe is False
        assert state.seed == 42

    def test_new_game_with_shared_universe_true(self) -> None:
        state = new_game(42, "TestShared", shared_universe=True)
        assert state.shared_universe is True
        # shared_universe=True forces seed=42
        assert state.seed == 42

    def test_new_game_with_shared_universe_false(self) -> None:
        state = new_game(999, "TestCustom", shared_universe=False)
        assert state.shared_universe is False
        assert state.seed == 999

    def test_api_create_game_with_shared_universe_true(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        data = resp.json()
        assert data["state"]["shared_universe"] is True
        assert data["state"]["seed"] == 42

    def test_api_create_game_with_shared_universe_false(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": False, "seed": 777})
        assert resp.status_code == 200
        data = resp.json()
        assert data["state"]["shared_universe"] is False
        assert data["state"]["seed"] == 777

    def test_shared_universe_in_state_summary(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        data = resp.json()
        assert "shared_universe" in data["state"]
        assert data["state"]["shared_universe"] is True

    def test_shared_universe_in_full_state_response(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        data = resp.json()
        assert "shared_universe" in data
        assert data["shared_universe"] is True


# ---------------------------------------------------------------------------
# TestLeaderboardMultiplayer
# ---------------------------------------------------------------------------

class TestLeaderboardMultiplayer:
    def test_leaderboard_includes_multiplayer_metrics(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        # Save state and ensure DB is populated
        state = GAME_STORE[game_id]
        game_save(state)

        resp = client.get("/api/leaderboard")
        assert resp.status_code == 200
        data = resp.json()
        assert "leaderboard" in data
        assert isinstance(data["leaderboard"], list)
        for entry in data["leaderboard"]:
            assert "ghost_signatures_left" in entry
            assert "items_donated" in entry
            assert "lore_donated" in entry

    def test_leaderboard_multiplayer_metrics_zero_when_no_activity(self) -> None:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        state = GAME_STORE[game_id]
        game_save(state)

        resp = client.get("/api/leaderboard")
        assert resp.status_code == 200
        data = resp.json()
        for entry in data["leaderboard"]:
            if entry["entry_id"] == _opaque_entry_id(game_id):
                assert entry["ghost_signatures_left"] >= 0
                assert entry["items_donated"] >= 0
                assert entry["lore_donated"] >= 0

    def test_leaderboard_multiplayer_metrics_operational_error_ghosts(self) -> None:
        """Leaderboard should handle OperationalError on ghost_signatures query."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "leaderboard-ghost-err"})
        assert resp.status_code == 200
        state = GAME_STORE["leaderboard-ghost-err"]
        game_save(state)

        from backend.database import get_db_ctx
        with get_db_ctx() as conn:
            conn.execute("DROP TABLE IF EXISTS ghost_signatures")
            conn.commit()

        resp = client.get("/api/leaderboard")
        assert resp.status_code == 200
        data = resp.json()
        assert "leaderboard" in data
        for entry in data["leaderboard"]:
            if entry["entry_id"] == _opaque_entry_id("leaderboard-ghost-err"):
                assert entry["ghost_signatures_left"] == 0
                break

    def test_leaderboard_multiplayer_metrics_operational_error_items(self) -> None:
        """Leaderboard should handle OperationalError on crossroads_items query."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "leaderboard-items-err"})
        assert resp.status_code == 200
        state = GAME_STORE["leaderboard-items-err"]
        game_save(state)

        from backend.database import get_db_ctx
        with get_db_ctx() as conn:
            conn.execute("DROP TABLE IF EXISTS crossroads_items")
            conn.commit()

        resp = client.get("/api/leaderboard")
        assert resp.status_code == 200
        data = resp.json()
        assert "leaderboard" in data
        for entry in data["leaderboard"]:
            if entry["entry_id"] == _opaque_entry_id("leaderboard-items-err"):
                assert entry["items_donated"] == 0
                break

    def test_leaderboard_multiplayer_metrics_operational_error_lore(self) -> None:
        """Leaderboard should handle OperationalError on crossroads_lore query."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "leaderboard-lore-err"})
        assert resp.status_code == 200
        state = GAME_STORE["leaderboard-lore-err"]
        game_save(state)

        from backend.database import get_db_ctx
        with get_db_ctx() as conn:
            conn.execute("DROP TABLE IF EXISTS crossroads_lore")
            conn.commit()

        resp = client.get("/api/leaderboard")
        assert resp.status_code == 200
        data = resp.json()
        assert "leaderboard" in data
        for entry in data["leaderboard"]:
            if entry["entry_id"] == _opaque_entry_id("leaderboard-lore-err"):
                assert entry["lore_donated"] == 0
                break

    def test_leaderboard_all_multiplayer_tables_operational_error(self) -> None:
        """Leaderboard should handle OperationalError on all three multiplayer tables."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "leaderboard-all-err"})
        assert resp.status_code == 200
        state = GAME_STORE["leaderboard-all-err"]
        game_save(state)

        from backend.database import get_db_ctx
        with get_db_ctx() as conn:
            conn.execute("DROP TABLE IF EXISTS ghost_signatures")
            conn.execute("DROP TABLE IF EXISTS crossroads_items")
            conn.execute("DROP TABLE IF EXISTS crossroads_lore")
            conn.commit()

        resp = client.get("/api/leaderboard")
        assert resp.status_code == 200
        data = resp.json()
        assert "leaderboard" in data
        for entry in data["leaderboard"]:
            if entry["entry_id"] == _opaque_entry_id("leaderboard-all-err"):
                assert entry["ghost_signatures_left"] == 0
                assert entry["items_donated"] == 0
                assert entry["lore_donated"] == 0
                break

    def test_leaderboard_grouped_counts_nonzero(self) -> None:
        """Grouped COUNT queries report correct non-zero multiplayer metrics."""
        from backend.database import get_leaderboard
        from backend.multiplayer.database import (
            save_crossroads_item,
            save_crossroads_lore,
            save_ghost_signature,
        )

        state = new_game(42, "GroupedCounts", shared_universe=True)
        GAME_STORE[state.id] = state
        game_id = state.id

        for i in range(3):
            save_ghost_signature(GhostSignature(
                id=f"ghost-gc-{game_id}-{i}",
                game_id=game_id,
                player_name="Pilot",
                system_id=f"sys-gc-{i}",
                timestamp=datetime.now(UTC).isoformat(),
            ))
        for i in range(2):
            save_crossroads_item(CrossroadsItem(
                id=f"item-gc-{game_id}-{i}",
                donor_game_id=game_id,
                donor_name="Pilot",
                item_name="Artifact",
                quantity=1,
                claimed=False,
                created_at=datetime.now(UTC).isoformat(),
            ))
        for i in range(4):
            save_crossroads_lore(CrossroadsLore(
                id=f"lore-gc-{game_id}-{i}",
                donor_game_id=game_id,
                donor_name="Pilot",
                fragment_id=f"frag-gc-{i}",
                created_at=datetime.now(UTC).isoformat(),
            ))

        game_save(state)

        result = get_leaderboard(limit=100)
        entry = next(e for e in result if e["entry_id"] == _opaque_entry_id(game_id))
        assert entry["ghost_signatures_left"] == 3
        assert entry["items_donated"] == 2
        assert entry["lore_donated"] == 4

        GAME_STORE.pop(game_id, None)

    def test_count_by_game_id_empty_input(self) -> None:
        """_count_by_game_id should return an empty dict for empty input."""
        from backend.database import _count_by_game_id, get_db_ctx
        with get_db_ctx() as conn:
            assert _count_by_game_id(conn, "ghost_signatures", "game_id", []) == {}

    def test_count_by_game_id_missing_table(self) -> None:
        """_count_by_game_id should return an empty dict for a missing table."""
        from backend.database import _count_by_game_id, get_db_ctx
        with get_db_ctx() as conn:
            result = _count_by_game_id(conn, "table_does_not_exist", "game_id", ["g1"])
        assert result == {}

    def test_count_by_game_id_rejects_invalid_identifiers(self) -> None:
        """_count_by_game_id should raise ValueError for non-identifier table/column."""
        from backend.database import _count_by_game_id, get_db_ctx
        with get_db_ctx() as conn:
            with pytest.raises(ValueError):
                _count_by_game_id(conn, "bad table;", "game_id", ["g1"])
            with pytest.raises(ValueError):
                _count_by_game_id(conn, "ghost_signatures", "bad column;", ["g1"])

    def test_leaderboard_grouped_queries_constant(self) -> None:
        """get_leaderboard must use a constant number of grouped COUNT queries."""
        from backend.database import get_leaderboard, save_game
        for i in range(5):
            save_game(f"lb-constant-{i}", {"seed": 42, "ship": {"name": f"S{i}"}})

        with patch("backend.database._count_by_game_id") as mock_count:
            mock_count.return_value = {}
            get_leaderboard(limit=10)
        assert mock_count.call_count == 3


# ---------------------------------------------------------------------------
# TestSyncCargoCrossroads
# ---------------------------------------------------------------------------

class TestSyncCargoCrossroads:
    """Regression tests verifying that the Crossroads code paths modified by
    PR #77 keep ``ship.cargo`` consistent with ``len(discoveries)``."""

    def test_donate_item_maintains_cargo_invariant(self) -> None:
        """donate_item should keep cargo in sync after removing donated items."""
        state = new_game(42, "DonorSync", shared_universe=True)
        GAME_STORE[state.id] = state
        disc1 = _make_discovery(name="CargoSync Donation")
        disc2 = _make_discovery(name="CargoSync Donation")
        state.discoveries.append(disc1)
        state.discoveries.append(disc2)
        result = donate_item(state, "CargoSync Donation", 1)
        assert result["success"] is True
        assert len(state.discoveries) == 1
        assert state.ship.cargo == len(state.discoveries)
        GAME_STORE.pop(state.id, None)

    def test_claim_item_maintains_cargo_invariant(self) -> None:
        """claim_item should keep the claimer's cargo in sync with discoveries."""
        donor = new_game(42, "DonorSync", shared_universe=True)
        GAME_STORE[donor.id] = donor
        disc1 = _make_discovery(name="Claimable Sync Gem")
        disc2 = _make_discovery(name="Claimable Sync Gem")
        donor.discoveries.append(disc1)
        donor.discoveries.append(disc2)
        don_result = donate_item(donor, "Claimable Sync Gem", 2)

        claimer = new_game(43, "ClaimerSync", shared_universe=True)
        GAME_STORE[claimer.id] = claimer
        result = claim_item(don_result["donation"]["id"], claimer)
        assert result["success"] is True
        assert len(claimer.discoveries) == 2
        assert claimer.ship.cargo == len(claimer.discoveries)
        GAME_STORE.pop(donor.id, None)
        GAME_STORE.pop(claimer.id, None)

    def test_claim_item_capacity_enforced_and_reports_stored(self) -> None:
        """claim_item should partially claim up to max_cargo and leave the remainder available."""
        donor = new_game(42, "DonorCap", shared_universe=True)
        GAME_STORE[donor.id] = donor
        for _ in range(3):
            donor.discoveries.append(_make_discovery(name="Capacity Gem"))
        don_result = donate_item(donor, "Capacity Gem", 3)

        claimer = new_game(43, "ClaimerCap", shared_universe=True)
        GAME_STORE[claimer.id] = claimer
        claimer.ship.max_cargo = 1
        claimer.discoveries.clear()
        claimer.sync_cargo()

        try:
            result = claim_item(don_result["donation"]["id"], claimer)
        finally:
            GAME_STORE.pop(donor.id, None)
            GAME_STORE.pop(claimer.id, None)

        assert result["success"] is True
        assert len(claimer.discoveries) == 1
        assert claimer.ship.cargo == 1
        assert result["item"]["stored"] == 1
        assert result["item"]["quantity"] == 1
        assert result["item"]["remaining_quantity"] == 2

        items = get_available_items_list()
        leftover = [i for i in items if i["id"] == don_result["donation"]["id"]]
        assert len(leftover) == 1
        assert leftover[0]["quantity"] == 2

        last_message = claimer.log_entries[-1]["message"]
        assert "left for others" in last_message

    def test_claim_item_full_cargo_accepts_nothing(self) -> None:
        """claim_item should refuse to claim anything when max_cargo is 0."""
        donor = new_game(42, "DonorFull", shared_universe=True)
        GAME_STORE[donor.id] = donor
        donor.discoveries.append(_make_discovery(name="Full Hold Artifact"))
        donor.discoveries.append(_make_discovery(name="Full Hold Artifact"))
        don_result = donate_item(donor, "Full Hold Artifact", 2)

        claimer = new_game(43, "ClaimerFull", shared_universe=True)
        GAME_STORE[claimer.id] = claimer
        claimer.ship.max_cargo = 0
        claimer.discoveries.clear()
        claimer.sync_cargo()

        try:
            result = claim_item(don_result["donation"]["id"], claimer)
        finally:
            GAME_STORE.pop(donor.id, None)
            GAME_STORE.pop(claimer.id, None)

        assert result["success"] is False
        assert "cargo hold is full" in result["detail"].lower()
        assert len(claimer.discoveries) == 0
        assert claimer.ship.cargo == 0

        items = get_available_items_list()
        leftover = [i for i in items if i["id"] == don_result["donation"]["id"]]
        assert len(leftover) == 1
        assert leftover[0]["quantity"] == 2

    def test_claim_item_partial_leaves_remainder_available(self) -> None:
        """A partial claim must leave the remainder claimable by another player."""
        donor = new_game(42, "DonorPartial", shared_universe=True)
        GAME_STORE[donor.id] = donor
        for _ in range(5):
            donor.discoveries.append(_make_discovery(name="Partial Gem"))
        don_result = donate_item(donor, "Partial Gem", 5)

        claimer1 = new_game(43, "ClaimerPartial1", shared_universe=True)
        GAME_STORE[claimer1.id] = claimer1
        claimer1.ship.max_cargo = 2
        claimer1.discoveries.clear()
        claimer1.sync_cargo()

        result1 = claim_item(don_result["donation"]["id"], claimer1)
        assert result1["success"] is True
        assert result1["item"]["stored"] == 2
        assert len(claimer1.discoveries) == 2

        claimer2 = new_game(44, "ClaimerPartial2", shared_universe=True)
        GAME_STORE[claimer2.id] = claimer2
        result2 = claim_item(don_result["donation"]["id"], claimer2)
        assert result2["success"] is True
        assert result2["item"]["stored"] == 3
        assert len(claimer2.discoveries) == 3

        items = get_available_items_list()
        remaining = [i for i in items if i["id"] == don_result["donation"]["id"]]
        assert len(remaining) == 0

        GAME_STORE.pop(donor.id, None)
        GAME_STORE.pop(claimer1.id, None)
        GAME_STORE.pop(claimer2.id, None)

    def test_claim_item_full_hold_does_not_claim(self) -> None:
        """claim_item must not invoke the DB claim when the hold is full."""
        donor = new_game(42, "DonorFullHold", shared_universe=True)
        GAME_STORE[donor.id] = donor
        donor.discoveries.append(_make_discovery(name="FullHold Gem"))
        don_result = donate_item(donor, "FullHold Gem", 1)

        claimer = new_game(43, "ClaimerFullHold", shared_universe=True)
        GAME_STORE[claimer.id] = claimer
        claimer.ship.max_cargo = 0
        claimer.discoveries.clear()
        claimer.sync_cargo()

        with patch("backend.multiplayer.crossroads.db_claim_item_partial") as mock_db_claim:
            result = claim_item(don_result["donation"]["id"], claimer)
        assert result["success"] is False
        assert "cargo hold is full" in result["detail"].lower()
        mock_db_claim.assert_not_called()

        items = get_available_items_list()
        remaining = [i for i in items if i["id"] == don_result["donation"]["id"]]
        assert len(remaining) == 1
        assert remaining[0]["quantity"] == 1

        GAME_STORE.pop(donor.id, None)
        GAME_STORE.pop(claimer.id, None)

    def test_claim_item_partial_db_partial_branch(self) -> None:
        """claim_item_partial should leave the remainder available for partial claims."""
        from backend.multiplayer.database import (
            claim_item_partial,
            get_available_items,
            save_crossroads_item,
        )
        ci = CrossroadsItem(
            id="item-partial-1",
            donor_game_id="game-db-1",
            donor_name="DBTester",
            item_name="Partial Gem",
            quantity=3,
            claimed=False,
            created_at=datetime.now(UTC).isoformat(),
        )
        save_crossroads_item(ci)
        result = claim_item_partial("item-partial-1", "claimer", 1)
        assert result["quantity"] == 1
        assert result["remaining_quantity"] == 2
        assert result["claimed"] is False

        items = get_available_items()
        found = [i for i in items if i.id == "item-partial-1"]
        assert len(found) == 1
        assert found[0].quantity == 2

        result2 = claim_item_partial("item-partial-1", "claimer2", 2)
        assert result2["claimed"] is True
        assert result2["remaining_quantity"] == 0
        items_after = get_available_items()
        found_after = [i for i in items_after if i.id == "item-partial-1"]
        assert len(found_after) == 0

    def test_claim_item_partial_db_quantity_zero_or_not_found(self) -> None:
        """claim_item_partial should return None for a missing item or non-positive quantity."""
        from backend.multiplayer.database import (
            claim_item_partial,
            get_available_items,
            save_crossroads_item,
        )
        assert claim_item_partial("nonexistent", "c", 1) is None

        ci = CrossroadsItem(
            id="item-partial-2",
            donor_game_id="game-db-1",
            donor_name="DBTester",
            item_name="Zero Gem",
            quantity=2,
            claimed=False,
            created_at=datetime.now(UTC).isoformat(),
        )
        save_crossroads_item(ci)
        assert claim_item_partial("item-partial-2", "c", 0) is None

        items = get_available_items()
        found = [i for i in items if i.id == "item-partial-2"]
        assert len(found) == 1
        assert found[0].quantity == 2

    def test_claim_item_partial_db_exact_full_claim(self) -> None:
        """claim_item_partial should fully claim when the requested amount covers the row."""
        from backend.multiplayer.database import (
            claim_item_partial,
            get_available_items,
            save_crossroads_item,
        )
        ci = CrossroadsItem(
            id="item-partial-3",
            donor_game_id="game-db-1",
            donor_name="DBTester",
            item_name="Exact Gem",
            quantity=2,
            claimed=False,
            created_at=datetime.now(UTC).isoformat(),
        )
        save_crossroads_item(ci)
        result = claim_item_partial("item-partial-3", "c", 2)
        assert result["claimed"] is True
        assert result["remaining_quantity"] == 0
        items = get_available_items()
        assert len([i for i in items if i.id == "item-partial-3"]) == 0

        ci2 = CrossroadsItem(
            id="item-partial-4",
            donor_game_id="game-db-1",
            donor_name="DBTester",
            item_name="Overflow Gem",
            quantity=1,
            claimed=False,
            created_at=datetime.now(UTC).isoformat(),
        )
        save_crossroads_item(ci2)
        result2 = claim_item_partial("item-partial-4", "c", 99)
        assert result2["claimed"] is True
        assert result2["quantity"] == 1
        assert result2["remaining_quantity"] == 0
        items_after = get_available_items()
        assert len([i for i in items_after if i.id == "item-partial-4"]) == 0

    def test_claim_item_partial_db_race_rowcount_zero(self) -> None:
        """claim_item_partial should return None when another claimer wins the race."""
        from backend.multiplayer.database import claim_item_partial

        row = {
            "id": "item-race",
            "donor_game_id": "game-db-1",
            "donor_name": "DBTester",
            "item_name": "Race Gem",
            "quantity": 2,
            "value": 100,
            "message": None,
            "claimed": 0,
            "claimer_game_id": None,
            "created_at": "",
        }

        select_cursor = MagicMock()
        select_cursor.fetchone.return_value = row
        update_cursor = MagicMock()
        update_cursor.rowcount = 0
        mock_conn = MagicMock()
        mock_conn.execute.side_effect = [MagicMock(), select_cursor, update_cursor]

        with patch("backend.multiplayer.database.get_db_ctx") as mock_get_db_ctx:
            mock_get_db_ctx.return_value.__enter__.return_value = mock_conn
            result = claim_item_partial("item-race", "claimer", 5)
            assert result is None

        select_cursor2 = MagicMock()
        select_cursor2.fetchone.return_value = row
        update_cursor2 = MagicMock()
        update_cursor2.rowcount = 0
        mock_conn2 = MagicMock()
        mock_conn2.execute.side_effect = [MagicMock(), select_cursor2, update_cursor2]

        with patch("backend.multiplayer.database.get_db_ctx") as mock_get_db_ctx:
            mock_get_db_ctx.return_value.__enter__.return_value = mock_conn2
            result2 = claim_item_partial("item-race", "claimer", 1)
            assert result2 is None

    def test_claim_item_partial_zero_quantity_row_guard(self) -> None:
        """The defensive row_quantity guard must be exercised (row quantity <= 0)."""
        from backend.multiplayer.database import claim_item_partial

        row = {
            "id": "item-zero-qty",
            "donor_game_id": "game-db-1",
            "donor_name": "DBTester",
            "item_name": "Zero Qty Gem",
            "quantity": 0,
            "value": 100,
            "message": None,
            "claimed": 0,
            "claimer_game_id": None,
            "created_at": "",
        }

        select_cursor = MagicMock()
        select_cursor.fetchone.return_value = row
        update_cursor = MagicMock()
        update_cursor.rowcount = 1
        mock_conn = MagicMock()
        mock_conn.execute.side_effect = [MagicMock(), select_cursor, update_cursor]

        with patch("backend.multiplayer.database.get_db_ctx") as mock_get_db_ctx:
            mock_get_db_ctx.return_value.__enter__.return_value = mock_conn
            result = claim_item_partial("item-zero-qty", "claimer", 1)
            assert result is not None
            assert result["quantity"] == 0
            assert result["remaining_quantity"] == 0

    def test_claim_item_partial_concurrent_claims_never_exceed_donated_total(self) -> None:
        import concurrent.futures
        import threading

        from backend.multiplayer.database import (
            claim_item_partial,
            get_available_items,
            save_crossroads_item,
        )

        DONATED = 20
        ci = CrossroadsItem(
            id="item-concurrent-1",
            donor_game_id="game-db-1",
            donor_name="DBTester",
            item_name="Concurrent Gem",
            quantity=DONATED,
            claimed=False,
            created_at=datetime.now(UTC).isoformat(),
        )
        save_crossroads_item(ci)

        NUM_CLAIMERS = 8
        PER_CLAIM = 4
        barrier = threading.Barrier(NUM_CLAIMERS)

        def _worker(i: int):
            barrier.wait()
            return claim_item_partial("item-concurrent-1", f"claimer-{i}", PER_CLAIM)

        with concurrent.futures.ThreadPoolExecutor(max_workers=NUM_CLAIMERS) as executor:
            futures = [executor.submit(_worker, i) for i in range(NUM_CLAIMERS)]
            results = [f.result() for f in concurrent.futures.as_completed(futures)]

        total_claimed = sum(r["quantity"] for r in results if r is not None)
        assert total_claimed <= DONATED
        assert total_claimed == DONATED

        items = get_available_items()
        remaining_rows = [i for i in items if i.id == "item-concurrent-1"]
        db_remaining = remaining_rows[0].quantity if remaining_rows else 0
        assert total_claimed + db_remaining == DONATED

        for r in results:
            if r is not None:
                assert r["remaining_quantity"] >= 0

    def test_api_claim_item_full_hold_returns_400(self) -> None:
        donor_resp = client.post("/api/game/new", json={"shared_universe": True, "ship_name": "DonorFull"})
        assert donor_resp.status_code == 200
        donor_id = donor_resp.json()["game_id"]

        donor_state = GAME_STORE[donor_id]
        donor_state.discoveries.append(_make_discovery(name="Full Hold API Item"))
        game_save(donor_state)

        don_resp = client.post(
            "/api/crossroads/donate-item",
            json={"game_id": donor_id, "item_name": "Full Hold API Item", "quantity": 1},
        )
        assert don_resp.status_code == 200
        item_id = don_resp.json()["donation"]["id"]

        claimer_resp = client.post("/api/game/new", json={"shared_universe": True, "ship_name": "ClaimerFull"})
        assert claimer_resp.status_code == 200
        claimer_id = claimer_resp.json()["game_id"]

        claimer_state = GAME_STORE[claimer_id]
        claimer_state.ship.max_cargo = 0
        claimer_state.discoveries.clear()
        game_save(claimer_state)

        resp = client.post(
            f"/api/crossroads/claim-item/{item_id}",
            json={"game_id": claimer_id},
        )
        assert resp.status_code == 400


# ---------------------------------------------------------------------------
# TestMultiplayerTokenEnforcement
# ---------------------------------------------------------------------------

class TestMultiplayerTokenEnforcement:
    """Verify per-game token enforcement on mutating multiplayer endpoints."""

    def _new_game(self) -> tuple[str, str]:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        data = resp.json()
        return data["game_id"], data["token"]

    def test_leave_ghost_token_enforcement(self, monkeypatch) -> None:
        monkeypatch.setenv("STARFARER_REQUIRE_GAME_TOKEN", "1")
        monkeypatch.delenv("STARFARER_ALLOW_NO_AUTH", raising=False)
        game_id, token = self._new_game()
        try:
            resp = client.post(
                f"/api/game/{game_id}/leave-ghost", json={"message": "no token"}
            )
            assert resp.status_code == 403

            resp = client.post(
                f"/api/game/{game_id}/leave-ghost",
                json={"message": "wrong token"},
                headers={"X-Game-Token": "wrong"},
            )
            assert resp.status_code == 403

            resp = client.post(
                f"/api/game/{game_id}/leave-ghost",
                json={"message": "correct token"},
                headers={"X-Game-Token": token},
            )
            assert resp.status_code == 200
        finally:
            GAME_STORE.pop(game_id, None)

    def test_donate_item_token_enforcement(self, monkeypatch) -> None:
        monkeypatch.setenv("STARFARER_REQUIRE_GAME_TOKEN", "1")
        monkeypatch.delenv("STARFARER_ALLOW_NO_AUTH", raising=False)
        game_id, token = self._new_game()
        try:
            state = GAME_STORE[game_id]
            disc = _make_discovery(name="Token Donate Item")
            state.discoveries.append(disc)
            game_save(state)

            payload = {"game_id": game_id, "item_name": "Token Donate Item", "quantity": 1}
            resp = client.post("/api/crossroads/donate-item", json=payload)
            assert resp.status_code == 403

            resp = client.post(
                "/api/crossroads/donate-item",
                json=payload,
                headers={"X-Game-Token": "wrong"},
            )
            assert resp.status_code == 403

            resp = client.post(
                "/api/crossroads/donate-item",
                json=payload,
                headers={"X-Game-Token": token},
            )
            assert resp.status_code == 200
        finally:
            GAME_STORE.pop(game_id, None)

    def test_claim_item_token_enforcement(self, monkeypatch) -> None:
        monkeypatch.setenv("STARFARER_REQUIRE_GAME_TOKEN", "1")
        monkeypatch.delenv("STARFARER_ALLOW_NO_AUTH", raising=False)
        donor_id, donor_token = self._new_game()
        claimer_id, claimer_token = self._new_game()
        try:
            donor_state = GAME_STORE[donor_id]
            disc = _make_discovery(name="Token Claim Item")
            donor_state.discoveries.append(disc)
            game_save(donor_state)

            don_resp = client.post(
                "/api/crossroads/donate-item",
                json={"game_id": donor_id, "item_name": "Token Claim Item", "quantity": 1},
                headers={"X-Game-Token": donor_token},
            )
            assert don_resp.status_code == 200
            item_id = don_resp.json()["donation"]["id"]

            resp = client.post(
                f"/api/crossroads/claim-item/{item_id}", json={"game_id": claimer_id}
            )
            assert resp.status_code == 403

            resp = client.post(
                f"/api/crossroads/claim-item/{item_id}",
                json={"game_id": claimer_id},
                headers={"X-Game-Token": "wrong"},
            )
            assert resp.status_code == 403

            resp = client.post(
                f"/api/crossroads/claim-item/{item_id}",
                json={"game_id": claimer_id},
                headers={"X-Game-Token": claimer_token},
            )
            assert resp.status_code == 200
        finally:
            GAME_STORE.pop(donor_id, None)
            GAME_STORE.pop(claimer_id, None)

    def test_donate_lore_token_enforcement(self, monkeypatch) -> None:
        monkeypatch.setenv("STARFARER_REQUIRE_GAME_TOKEN", "1")
        monkeypatch.delenv("STARFARER_ALLOW_NO_AUTH", raising=False)
        game_id, token = self._new_game()
        try:
            state = GAME_STORE[game_id]
            lf = _make_lore_fragment("lore_token_donate", discovered=True)
            state.lore_fragments.append(lf)
            game_save(state)

            payload = {"game_id": game_id, "fragment_id": "lore_token_donate"}
            resp = client.post("/api/crossroads/donate-lore", json=payload)
            assert resp.status_code == 403

            resp = client.post(
                "/api/crossroads/donate-lore",
                json=payload,
                headers={"X-Game-Token": "wrong"},
            )
            assert resp.status_code == 403

            resp = client.post(
                "/api/crossroads/donate-lore",
                json=payload,
                headers={"X-Game-Token": token},
            )
            assert resp.status_code == 200
        finally:
            GAME_STORE.pop(game_id, None)

    def test_claim_lore_token_enforcement(self, monkeypatch) -> None:
        monkeypatch.setenv("STARFARER_REQUIRE_GAME_TOKEN", "1")
        monkeypatch.delenv("STARFARER_ALLOW_NO_AUTH", raising=False)
        donor_id, donor_token = self._new_game()
        claimer_id, claimer_token = self._new_game()
        try:
            donor_state = GAME_STORE[donor_id]
            lf = _make_lore_fragment("lore_token_claim", discovered=True)
            donor_state.lore_fragments.append(lf)
            game_save(donor_state)

            don_resp = client.post(
                "/api/crossroads/donate-lore",
                json={"game_id": donor_id, "fragment_id": "lore_token_claim"},
                headers={"X-Game-Token": donor_token},
            )
            assert don_resp.status_code == 200
            donation_id = don_resp.json()["donation"]["id"]

            claimer_state = GAME_STORE[claimer_id]
            clf = _make_lore_fragment("lore_token_claim", discovered=False)
            claimer_state.lore_fragments.append(clf)
            game_save(claimer_state)

            resp = client.post(
                f"/api/crossroads/claim-lore/{donation_id}",
                json={"game_id": claimer_id},
            )
            assert resp.status_code == 403

            resp = client.post(
                f"/api/crossroads/claim-lore/{donation_id}",
                json={"game_id": claimer_id},
                headers={"X-Game-Token": "wrong"},
            )
            assert resp.status_code == 403

            resp = client.post(
                f"/api/crossroads/claim-lore/{donation_id}",
                json={"game_id": claimer_id},
                headers={"X-Game-Token": claimer_token},
            )
            assert resp.status_code == 200
        finally:
            GAME_STORE.pop(donor_id, None)
            GAME_STORE.pop(claimer_id, None)

    def test_post_message_token_enforcement(self, monkeypatch) -> None:
        monkeypatch.setenv("STARFARER_REQUIRE_GAME_TOKEN", "1")
        monkeypatch.delenv("STARFARER_ALLOW_NO_AUTH", raising=False)
        game_id, token = self._new_game()
        try:
            payload = {"game_id": game_id, "text": "Token test message"}
            resp = client.post("/api/crossroads/post-message", json=payload)
            assert resp.status_code == 403

            resp = client.post(
                "/api/crossroads/post-message",
                json=payload,
                headers={"X-Game-Token": "wrong"},
            )
            assert resp.status_code == 403

            resp = client.post(
                "/api/crossroads/post-message",
                json=payload,
                headers={"X-Game-Token": token},
            )
            assert resp.status_code == 200
        finally:
            GAME_STORE.pop(game_id, None)

    def test_acknowledge_ripple_token_enforcement(self, monkeypatch) -> None:
        monkeypatch.setenv("STARFARER_REQUIRE_GAME_TOKEN", "1")
        monkeypatch.delenv("STARFARER_ALLOW_NO_AUTH", raising=False)
        game_id, token = self._new_game()
        try:
            import uuid

            from backend.multiplayer.database import save_ripple_event

            state = GAME_STORE[game_id]
            current_sys = state.get_current_system()
            ripple_id = str(uuid.uuid4())
            ripple = RippleEvent(
                id=ripple_id,
                source_game_id="other-game",
                source_player_name="OtherPilot",
                source_system_id="other-sys",
                target_system_id=current_sys.id,
                discovery_type="lore",
                discovery_name="Token Ack Ripple",
                created_at=datetime.now(UTC).isoformat(),
            )
            save_ripple_event(ripple)

            resp = client.post(
                f"/api/game/{game_id}/ripple/{ripple_id}/acknowledge"
            )
            assert resp.status_code == 403

            resp = client.post(
                f"/api/game/{game_id}/ripple/{ripple_id}/acknowledge",
                headers={"X-Game-Token": "wrong"},
            )
            assert resp.status_code == 403

            resp = client.post(
                f"/api/game/{game_id}/ripple/{ripple_id}/acknowledge",
                headers={"X-Game-Token": token},
            )
            assert resp.status_code == 200
        finally:
            GAME_STORE.pop(game_id, None)

    def test_enforcement_disabled_allows_no_token(self, monkeypatch) -> None:
        monkeypatch.setenv("STARFARER_ALLOW_NO_AUTH", "1")
        monkeypatch.delenv("STARFARER_REQUIRE_GAME_TOKEN", raising=False)
        game_id, _ = self._new_game()
        try:
            resp = client.post(
                "/api/crossroads/post-message",
                json={"game_id": game_id, "text": "No token needed"},
            )
            assert resp.status_code == 200
        finally:
            GAME_STORE.pop(game_id, None)


# ---------------------------------------------------------------------------
# TestCrossroadsReadTokenEnforcement
# ---------------------------------------------------------------------------

class TestCrossroadsReadTokenEnforcement:
    """Verify token enforcement on the read-only Crossroads endpoints."""

    def _new_game(self) -> tuple[str, str]:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        data = resp.json()
        return data["game_id"], data["token"]

    def test_crossroads_items_token_enforcement(self, monkeypatch) -> None:
        monkeypatch.setenv("STARFARER_REQUIRE_GAME_TOKEN", "1")
        monkeypatch.delenv("STARFARER_ALLOW_NO_AUTH", raising=False)
        game_id, token = self._new_game()
        try:
            resp = client.get(f"/api/crossroads/items?game_id={game_id}")
            assert resp.status_code == 403

            resp = client.get(
                f"/api/crossroads/items?game_id={game_id}",
                headers={"X-Game-Token": "wrong"},
            )
            assert resp.status_code == 403

            resp = client.get(
                f"/api/crossroads/items?game_id={game_id}",
                headers={"X-Game-Token": token},
            )
            assert resp.status_code == 200
        finally:
            GAME_STORE.pop(game_id, None)

    def test_crossroads_items_query_token_no_longer_authorizes(
        self, monkeypatch
    ) -> None:
        """A token passed as a URL query parameter must be rejected."""
        monkeypatch.setenv("STARFARER_REQUIRE_GAME_TOKEN", "1")
        monkeypatch.delenv("STARFARER_ALLOW_NO_AUTH", raising=False)
        game_id, token = self._new_game()
        try:
            resp = client.get(f"/api/crossroads/items?game_id={game_id}&token={token}")
            assert resp.status_code == 403

            # The header form still works.
            resp = client.get(
                f"/api/crossroads/items?game_id={game_id}",
                headers={"X-Game-Token": token},
            )
            assert resp.status_code == 200
        finally:
            GAME_STORE.pop(game_id, None)

    def test_crossroads_lore_token_enforcement(self, monkeypatch) -> None:
        monkeypatch.setenv("STARFARER_REQUIRE_GAME_TOKEN", "1")
        monkeypatch.delenv("STARFARER_ALLOW_NO_AUTH", raising=False)
        game_id, token = self._new_game()
        try:
            resp = client.get(f"/api/crossroads/lore?game_id={game_id}")
            assert resp.status_code == 403

            resp = client.get(
                f"/api/crossroads/lore?game_id={game_id}",
                headers={"X-Game-Token": "wrong"},
            )
            assert resp.status_code == 403

            resp = client.get(
                f"/api/crossroads/lore?game_id={game_id}",
                headers={"X-Game-Token": token},
            )
            assert resp.status_code == 200
        finally:
            GAME_STORE.pop(game_id, None)

    def test_crossroads_messages_token_enforcement(self, monkeypatch) -> None:
        monkeypatch.setenv("STARFARER_REQUIRE_GAME_TOKEN", "1")
        monkeypatch.delenv("STARFARER_ALLOW_NO_AUTH", raising=False)
        game_id, token = self._new_game()
        try:
            resp = client.get(f"/api/crossroads/messages?game_id={game_id}")
            assert resp.status_code == 403

            resp = client.get(
                f"/api/crossroads/messages?game_id={game_id}",
                headers={"X-Game-Token": "wrong"},
            )
            assert resp.status_code == 403

            resp = client.get(
                f"/api/crossroads/messages?game_id={game_id}",
                headers={"X-Game-Token": token},
            )
            assert resp.status_code == 200
        finally:
            GAME_STORE.pop(game_id, None)

    def test_crossroads_items_token_enforcement_game_not_found(self, monkeypatch) -> None:
        monkeypatch.setenv("STARFARER_REQUIRE_GAME_TOKEN", "1")
        monkeypatch.delenv("STARFARER_ALLOW_NO_AUTH", raising=False)
        assert client.get("/api/crossroads/items?game_id=nonexistent-game-xyz").status_code == 404
        assert client.get("/api/crossroads/lore?game_id=nonexistent-game-xyz").status_code == 404
        assert client.get("/api/crossroads/messages?game_id=nonexistent-game-xyz").status_code == 404

    def test_crossroads_read_enforcement_disabled_unknown_game_404(self, monkeypatch) -> None:
        monkeypatch.setenv("STARFARER_ALLOW_NO_AUTH", "1")
        monkeypatch.delenv("STARFARER_REQUIRE_GAME_TOKEN", raising=False)
        # Unknown game ids are rejected even when token enforcement is off.
        assert client.get("/api/crossroads/items?game_id=anything").status_code == 404
        assert client.get("/api/crossroads/lore?game_id=anything").status_code == 404
        assert client.get("/api/crossroads/messages?game_id=anything").status_code == 404
        # A real game is still served.
        game_id, _ = self._new_game()
        try:
            assert client.get(f"/api/crossroads/items?game_id={game_id}").status_code == 200
            assert client.get(f"/api/crossroads/lore?game_id={game_id}").status_code == 200
            assert client.get(f"/api/crossroads/messages?game_id={game_id}").status_code == 200
        finally:
            GAME_STORE.pop(game_id, None)


class TestCrossroadsReadGameExistence:
    """Lock in the fixed behavior: Crossroads read endpoints verify game existence.

    The three Crossroads GET endpoints (items, lore, messages) must fail
    closed with a 404 when the supplied ``game_id`` does not correspond to a
    real game, even when token enforcement is disabled.
    """

    def _new_game(self) -> tuple[str, str]:
        resp = client.post("/api/game/new", json={"shared_universe": True})
        assert resp.status_code == 200
        data = resp.json()
        return data["game_id"], data["token"]

    def test_unknown_game_returns_404_with_detail(self, monkeypatch) -> None:
        monkeypatch.setenv("STARFARER_ALLOW_NO_AUTH", "1")
        monkeypatch.delenv("STARFARER_REQUIRE_GAME_TOKEN", raising=False)
        for url in (
            "/api/crossroads/items?game_id=unknown-game-xyz",
            "/api/crossroads/lore?game_id=unknown-game-xyz",
            "/api/crossroads/messages?game_id=unknown-game-xyz",
        ):
            resp = client.get(url)
            assert resp.status_code == 404
            assert resp.json()["detail"] == "Game not found"

    def test_real_game_returns_200(self, monkeypatch) -> None:
        monkeypatch.setenv("STARFARER_ALLOW_NO_AUTH", "1")
        monkeypatch.delenv("STARFARER_REQUIRE_GAME_TOKEN", raising=False)
        game_id, _ = self._new_game()
        try:
            assert client.get(f"/api/crossroads/items?game_id={game_id}").status_code == 200
            assert client.get(f"/api/crossroads/lore?game_id={game_id}").status_code == 200
            assert client.get(f"/api/crossroads/messages?game_id={game_id}").status_code == 200
        finally:
            GAME_STORE.pop(game_id, None)

    def test_db_only_game_returns_200(self, monkeypatch) -> None:
        monkeypatch.setenv("STARFARER_ALLOW_NO_AUTH", "1")
        monkeypatch.delenv("STARFARER_REQUIRE_GAME_TOKEN", raising=False)
        game_id, _ = self._new_game()
        # Simulate a game that is only persisted in the DB, not in memory.
        GAME_STORE.pop(game_id, None)
        assert game_id not in GAME_STORE
        assert client.get(f"/api/crossroads/items?game_id={game_id}").status_code == 200
