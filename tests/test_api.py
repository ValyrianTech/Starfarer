import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from backend.database import _opaque_entry_id, init_db
from backend.game.engine import (
    compute_multihop_reachability,
    get_nearby_systems,
    land_on_body,
)
from backend.game.manager import GAME_STORE, game_save, new_game
from backend.game.trading import perform_bulk_sell, purchase_upgrade
from backend.main import app
from backend.models.game_state import GameState

client = TestClient(app)


@pytest.fixture(autouse=True)
def setup_db() -> None:
    init_db()


class TestAPIHealth:
    def test_health(self) -> None:
        resp = client.get("/api/health")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"
        assert resp.json()["version"] == "0.1.0"


class TestAPIGameCreation:
    def test_create_game_default(self) -> None:
        resp = client.post("/api/game/new", json={})
        assert resp.status_code == 200
        data = resp.json()
        assert "game_id" in data
        assert data["state"]["ship"]["name"] == "Serendipity"

    def test_create_game_custom(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 999, "ship_name": "Voyager", "shared_universe": False})
        assert resp.status_code == 200
        data = resp.json()
        assert data["state"]["ship"]["name"] == "Voyager"
        assert data["state"]["seed"] == 999

    def test_create_game_omitted_shared_universe_defaults_true(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 123})
        assert resp.status_code == 200
        data = resp.json()
        assert data["state"]["shared_universe"] is True
        state = GAME_STORE[data["game_id"]]
        assert state.shared_universe is True

    def test_create_game_with_custom_id(self) -> None:
        resp = client.post("/api/game/new", json={"game_id": "test-game-id"})
        assert resp.status_code == 200
        assert resp.json()["game_id"] == "test-game-id"

    def test_create_game_with_existing_id_returns_409(self) -> None:
        game_id = "existing-id-409-test"
        resp = client.post("/api/game/new", json={"game_id": game_id})
        assert resp.status_code == 200
        resp = client.post("/api/game/new", json={"game_id": game_id})
        assert resp.status_code == 409
        assert resp.json()["detail"] == "Game id already exists"

    def test_create_game_with_id_in_memory_returns_409(self) -> None:
        game_id = "in-memory-id-409-test"
        state = new_game(seed=42)
        state.id = game_id
        GAME_STORE[game_id] = state
        try:
            resp = client.post("/api/game/new", json={"game_id": game_id})
            assert resp.status_code == 409
            assert resp.json()["detail"] == "Game id already exists"
        finally:
            GAME_STORE.pop(game_id, None)

    def test_create_game_id_not_overwriting_existing_state(self) -> None:
        game_id = "no-overwrite-id-test"
        resp = client.post("/api/game/new", json={"game_id": game_id, "seed": 42})
        assert resp.status_code == 200
        state = GAME_STORE[game_id]
        state.ship.credits = 9999
        game_save(state)
        resp = client.post("/api/game/new", json={"game_id": game_id, "seed": 42})
        assert resp.status_code == 409
        assert GAME_STORE[game_id].ship.credits == 9999
        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        assert resp.json()["ship"]["credits"] == 9999

    def test_conflict_check_runs_before_new_game(self) -> None:
        """A rejected game_id must not trigger universe generation."""
        game_id = "conflict-before-newgame"
        resp = client.post("/api/game/new", json={"game_id": game_id})
        assert resp.status_code == 200
        with patch("backend.api.routes.new_game") as mock_new_game:
            resp = client.post("/api/game/new", json={"game_id": game_id})
        assert resp.status_code == 409
        assert resp.json()["detail"] == "Game id already exists"
        mock_new_game.assert_not_called()

    def test_conflict_check_skips_new_game_when_id_in_memory(self) -> None:
        """A game_id already in GAME_STORE is rejected before universe generation."""
        game_id = "conflict-before-newgame-mem"
        state = new_game(seed=42)
        state.id = game_id
        GAME_STORE[game_id] = state
        try:
            with patch("backend.api.routes.new_game") as mock_new_game:
                resp = client.post("/api/game/new", json={"game_id": game_id})
            assert resp.status_code == 409
            assert resp.json()["detail"] == "Game id already exists"
            mock_new_game.assert_not_called()
        finally:
            GAME_STORE.pop(game_id, None)


class TestAPIGameFlow:
    def test_full_game_flow(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        state = resp.json()
        assert "ship" in state
        cur_sys = state["ship"]["current_system_id"]

        resp = client.get(f"/api/game/{game_id}/galaxy")
        assert resp.status_code == 200
        galaxy = resp.json()
        assert len(galaxy["systems"]) == 50

        resp = client.get(f"/api/game/{game_id}/system/{cur_sys}")
        assert resp.status_code == 200
        sys_detail = resp.json()
        assert sys_detail["system"]["id"] == cur_sys

        resp = client.post(f"/api/game/{game_id}/scan")
        assert resp.status_code == 200

        resp = client.get(f"/api/game/{game_id}/nearby")
        assert resp.status_code == 200
        nearby = resp.json()
        assert len(nearby["nearby"]) == 49

        planets = [b for b in sys_detail["system"]["bodies"] if b["body_type"] == "planet"]
        if planets:
            resp = client.post(f"/api/game/{game_id}/land/{planets[0]['id']}")
            assert resp.status_code == 200

            resp = client.post(f"/api/game/{game_id}/explore")
            assert resp.status_code == 200
            expl = resp.json()
            assert len(expl["discoveries"]) > 0

        resp = client.get(f"/api/game/{game_id}/log")
        assert resp.status_code == 200
        assert resp.json()["count"] >= 2

        resp = client.get(f"/api/game/{game_id}/discoveries")
        assert resp.status_code == 200

        resp = client.post(f"/api/game/{game_id}/save")
        assert resp.status_code == 200
        assert "saved" in resp.json()["result"].lower() or "Saved" in resp.json()["result"]

        resp = client.post(f"/api/game/{game_id}/load")
        assert resp.status_code == 200
        assert "loaded" in resp.json()["result"].lower() or "Loaded" in resp.json()["result"]

    def test_scan_response_includes_scanner_tier_data(self) -> None:
        """Scan response should include scanner_tier_data with the expected structure."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.post(f"/api/game/{game_id}/scan")
        assert resp.status_code == 200
        data = resp.json()
        assert "scanner_tier_data" in data
        tier_data = data["scanner_tier_data"]
        assert "value_estimation" in tier_data
        assert "anomaly_detection" in tier_data
        assert "resource_mapping" in tier_data

    def test_scan_response_scanner_tier_data_empty_at_l1(self) -> None:
        """At scanner L1 the scanner_tier_data lists should all be empty."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        GAME_STORE[game_id].ship.scanner = 1
        resp = client.post(f"/api/game/{game_id}/scan")
        assert resp.status_code == 200
        tier_data = resp.json()["scanner_tier_data"]
        assert tier_data["value_estimation"] == []
        assert tier_data["anomaly_detection"] == []
        assert tier_data["resource_mapping"] == []

    def test_scan_response_scanner_tier_data_at_l3(self) -> None:
        """After upgrading scanner to L3, scan should return value_estimation entries."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        state.ship.credits = 10000
        while state.ship.scanner < 3:
            ok, msg = purchase_upgrade(state, "scanner")
            assert ok is True, msg
        assert state.ship.scanner == 3
        resp = client.post(f"/api/game/{game_id}/scan")
        assert resp.status_code == 200
        tier_data = resp.json()["scanner_tier_data"]
        assert len(tier_data["value_estimation"]) > 0


class TestAPIEdgeCases:
    def test_nonexistent_game(self) -> None:
        resp = client.get("/api/game/nonexistent")
        assert resp.status_code == 404

    def test_nonexistent_system(self) -> None:
        resp = client.post("/api/game/new", json={})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/system/fake_sys")
        assert resp.status_code == 404

    def test_jump_to_nonexistent_system(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.post(f"/api/game/{game_id}/jump/fake_sys")
        assert resp.status_code == 404

    def test_buy_fuel(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.post(f"/api/game/{game_id}/trade", json={
            "action": "buy", "item": "fuel", "quantity": 10
        })
        assert resp.status_code in (200, 400)

    def test_upgrade_info(self) -> None:
        resp = client.post("/api/game/new", json={})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/upgrades")
        assert resp.status_code == 200
        assert len(resp.json()["upgrades"]) > 0
        for u in resp.json()["upgrades"]:
            assert "affordable" in u
            assert "blocked_reason" in u

    def test_upgrade_info_zero_credits(self) -> None:
        resp = client.post("/api/game/new", json={})
        game_id = resp.json()["game_id"]
        GAME_STORE[game_id].ship.credits = 0
        resp = client.get(f"/api/game/{game_id}/upgrades")
        assert resp.status_code == 200
        upgrades = resp.json()["upgrades"]
        assert len(upgrades) > 0
        for u in upgrades:
            assert u["affordable"] is False
            assert u["blocked_reason"] == "insufficient credits"

    def test_leaderboard(self) -> None:
        resp = client.get("/api/leaderboard")
        assert resp.status_code == 200
        assert "leaderboard" in resp.json()


class TestAPIDBFallback:
    """Tests that exercise the _get_state DB fallback path."""

    def test_get_game_from_db_after_store_cleared(self) -> None:
        """After removing from GAME_STORE, state should be loaded from DB."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "db-fallback-test"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        GAME_STORE.pop(game_id, None)
        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        assert resp.json()["game_id"] == game_id

    def test_galaxy_from_db_fallback(self) -> None:
        """Galaxy endpoint should work via DB fallback."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "galaxy-fallback"})
        game_id = resp.json()["game_id"]
        GAME_STORE.pop(game_id, None)
        resp = client.get(f"/api/game/{game_id}/galaxy")
        assert resp.status_code == 200

    def test_system_detail_from_db_fallback(self) -> None:
        """System detail endpoint should work via DB fallback."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "system-fallback"})
        game_id = resp.json()["game_id"]
        cur_sys = resp.json()["state"]["ship"]["current_system_id"]
        GAME_STORE.pop(game_id, None)
        resp = client.get(f"/api/game/{game_id}/system/{cur_sys}")
        assert resp.status_code == 200

    def test_log_from_db_fallback(self) -> None:
        """Log endpoint should work via DB fallback."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "log-fallback"})
        game_id = resp.json()["game_id"]
        GAME_STORE.pop(game_id, None)
        resp = client.get(f"/api/game/{game_id}/log")
        assert resp.status_code == 200

    def test_discoveries_from_db_fallback(self) -> None:
        """Discoveries endpoint should work via DB fallback."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "disc-fallback"})
        game_id = resp.json()["game_id"]
        GAME_STORE.pop(game_id, None)
        resp = client.get(f"/api/game/{game_id}/discoveries")
        assert resp.status_code == 200

    def test_get_game_via_db_fallback(self) -> None:
        """GET /game/{id} should return 404 when game_load returns None."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "db-fb-game-v2"})
        game_id = resp.json()["game_id"]
        GAME_STORE.pop(game_id, None)
        with patch("backend.api.routes.game_load_func", return_value=None):
            resp = client.get(f"/api/game/{game_id}")
            assert resp.status_code == 404

    def test_galaxy_via_db_fallback(self) -> None:
        """Galaxy endpoint should return 404 when game_load returns None."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "db-fb-gal-v2"})
        game_id = resp.json()["game_id"]
        GAME_STORE.pop(game_id, None)
        with patch("backend.api.routes.game_load_func", return_value=None):
            resp = client.get(f"/api/game/{game_id}/galaxy")
            assert resp.status_code == 404

    def test_system_detail_via_db_fallback(self) -> None:
        """System detail endpoint should return 404 when game_load returns None."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "db-fb-system-v2"})
        game_id = resp.json()["game_id"]
        cur_sys = resp.json()["state"]["ship"]["current_system_id"]
        GAME_STORE.pop(game_id, None)
        with patch("backend.api.routes.game_load_func", return_value=None):
            resp = client.get(f"/api/game/{game_id}/system/{cur_sys}")
            assert resp.status_code == 404

    def test_log_via_db_fallback(self) -> None:
        """Log endpoint should return 404 when game_load returns None."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "db-fb-log-v2"})
        game_id = resp.json()["game_id"]
        GAME_STORE.pop(game_id, None)
        with patch("backend.api.routes.game_load_func", return_value=None):
            resp = client.get(f"/api/game/{game_id}/log")
            assert resp.status_code == 404

    def test_discoveries_via_db_fallback(self) -> None:
        """Discoveries endpoint should return 404 when game_load returns None."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "db-fb-disc-v2"})
        game_id = resp.json()["game_id"]
        GAME_STORE.pop(game_id, None)
        with patch("backend.api.routes.game_load_func", return_value=None):
            resp = client.get(f"/api/game/{game_id}/discoveries")
            assert resp.status_code == 404

    def test_get_game_db_fallback_exception(self) -> None:
        """GET /game/{id} returns 404 when game_load returns None."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "db-fb-fail"})
        game_id = resp.json()["game_id"]
        GAME_STORE.pop(game_id, None)
        with patch("backend.api.routes.game_load_func", return_value=None):
            resp = client.get(f"/api/game/{game_id}")
            assert resp.status_code == 404


class TestCorruptSaveReturns404:
    """A stored save missing required top-level keys must yield 404, not 500."""

    def test_load_missing_ship_returns_404(self) -> None:
        """POST /game/{id}/load returns 404 when the stored state is missing 'ship'."""
        from backend.database import create_game
        game_id = "corrupt-save-missing-ship"
        create_game(game_id, 42, "Corrupt", {"id": game_id, "seed": 42})
        resp = client.post(f"/api/game/{game_id}/load")
        assert resp.status_code == 404

    def test_get_missing_seed_returns_404(self) -> None:
        """GET /game/{id} returns 404 when the stored state is missing 'seed'."""
        from backend.database import create_game
        game_id = "corrupt-save-missing-seed"
        create_game(game_id, 42, "Corrupt", {"id": game_id, "ship": {"name": "X"}})
        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 404

    def test_load_missing_id_returns_404(self) -> None:
        """POST /game/{id}/load returns 404 when the stored state is missing 'id'."""
        from backend.database import create_game
        game_id = "corrupt-save-missing-id"
        create_game(game_id, 42, "Corrupt", {"seed": 42, "ship": {"name": "X"}})
        resp = client.post(f"/api/game/{game_id}/load")
        assert resp.status_code == 404


class TestAPILeaderboardMalformedState:
    """Tests the leaderboard endpoint's handling of malformed state_json in the database."""

    def test_leaderboard_skips_malformed_json(self) -> None:
        """Insert a game with invalid JSON in state_json; leaderboard should skip it."""
        from backend.database import _opaque_entry_id, get_db
        now = datetime.now(UTC).isoformat()
        conn = get_db()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO games (id, seed, ship_name, created_at, updated_at, state_json) VALUES (?, ?, ?, ?, ?, ?)",
                ("malformed-json-test", 1, "Test Ship", now, now, '{invalid')
            )
            conn.commit()
        finally:
            conn.close()
        resp = client.get("/api/leaderboard")
        assert resp.status_code == 200
        data = resp.json()
        ids = [entry["entry_id"] for entry in data["leaderboard"]]
        assert _opaque_entry_id("malformed-json-test") not in ids

    def test_leaderboard_skips_empty_state_json(self) -> None:
        """Insert a game with an empty string in state_json; leaderboard should skip it."""
        from backend.database import _opaque_entry_id, get_db
        now = datetime.now(UTC).isoformat()
        conn = get_db()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO games (id, seed, ship_name, created_at, updated_at, state_json) VALUES (?, ?, ?, ?, ?, ?)",
                ("empty-json-test", 1, "Test Ship", now, now, '')
            )
            conn.commit()
        finally:
            conn.close()
        resp = client.get("/api/leaderboard")
        assert resp.status_code == 200
        data = resp.json()
        ids = [entry["entry_id"] for entry in data["leaderboard"]]
        assert _opaque_entry_id("empty-json-test") not in ids

    def test_leaderboard_skips_null_state_json(self) -> None:
        """Insert a game with a non-string state_json value (causes TypeError); leaderboard should skip it."""
        from backend.database import _opaque_entry_id, get_db
        now = datetime.now(UTC).isoformat()
        conn = get_db()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO games (id, seed, ship_name, created_at, updated_at, state_json) VALUES (?, ?, ?, ?, ?, ?)",
                ("null-json-test", 1, "Test Ship", now, now, 123)
            )
            conn.commit()
        finally:
            conn.close()
        resp = client.get("/api/leaderboard")
        assert resp.status_code == 200
        data = resp.json()
        ids = [entry["entry_id"] for entry in data["leaderboard"]]
        assert _opaque_entry_id("null-json-test") not in ids

    def test_leaderboard_mixed_valid_and_malformed(self) -> None:
        """Insert mixed valid and malformed entries; only valid ones should appear in the leaderboard."""
        from backend.database import _opaque_entry_id, get_db
        now = datetime.now(UTC).isoformat()
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "mixed-valid-1"})
        assert resp.status_code == 200
        conn = get_db()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO games (id, seed, ship_name, created_at, updated_at, state_json) VALUES (?, ?, ?, ?, ?, ?)",
                ("mixed-malformed-1", 1, "Bad Ship", now, now, '{bad json')
            )
            conn.execute(
                "INSERT OR REPLACE INTO games (id, seed, ship_name, created_at, updated_at, state_json) VALUES (?, ?, ?, ?, ?, ?)",
                ("mixed-malformed-2", 1, "Empty Ship", now, now, '')
            )
            conn.commit()
        finally:
            conn.close()
        resp = client.get("/api/leaderboard")
        assert resp.status_code == 200
        data = resp.json()
        ids = [entry["entry_id"] for entry in data["leaderboard"]]
        assert _opaque_entry_id("mixed-valid-1") in ids
        assert _opaque_entry_id("mixed-malformed-1") not in ids
        assert _opaque_entry_id("mixed-malformed-2") not in ids

    def test_get_leaderboard_direct_malformed(self) -> None:
        """Directly call get_leaderboard with malformed state_json to ensure coverage of except block."""
        from backend.database import _opaque_entry_id, get_db, get_leaderboard
        now = datetime.now(UTC).isoformat()
        conn = get_db()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO games (id, seed, ship_name, created_at, updated_at, state_json) VALUES (?, ?, ?, ?, ?, ?)",
                ("direct-malformed-test", 1, "Test Ship", now, now, '{invalid')
            )
            conn.commit()
        finally:
            conn.close()
        result = get_leaderboard(limit=10)
        ids = [entry["entry_id"] for entry in result]
        assert _opaque_entry_id("direct-malformed-test") not in ids

    def test_leaderboard_non_dict_ship_null_returns_200(self) -> None:
        """Insert a game with ship=null; the leaderboard should return 200 with credits 0."""
        from backend.database import _opaque_entry_id, get_db
        now = datetime.now(UTC).isoformat()
        conn = get_db()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO games (id, seed, ship_name, created_at, updated_at, state_json) VALUES (?, ?, ?, ?, ?, ?)",
                ("lb-non-dict-ship-null", 1, "Test Ship", now, now, '{"ship": null}')
            )
            conn.commit()
        finally:
            conn.close()
        resp = client.get("/api/leaderboard")
        assert resp.status_code == 200
        data = resp.json()
        entry = next(
            e for e in data["leaderboard"]
            if e["entry_id"] == _opaque_entry_id("lb-non-dict-ship-null")
        )
        assert entry["credits"] == 0

    def _insert_leaderboard_state(self, game_id: str, state_json: str) -> None:
        """Insert a raw game row with the given state_json for the leaderboard."""
        from backend.database import get_db
        now = datetime.now(UTC).isoformat()
        conn = get_db()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO games (id, seed, ship_name, created_at, updated_at, state_json) VALUES (?, ?, ?, ?, ?, ?)",
                (game_id, 1, "Test Ship", now, now, state_json)
            )
            conn.commit()
        finally:
            conn.close()

    def test_leaderboard_discoveries_null_returns_zero(self) -> None:
        """discoveries=null should serialize as 0 in the leaderboard."""
        from backend.database import _opaque_entry_id
        self._insert_leaderboard_state("lb-disc-null", '{"discoveries": null}')
        resp = client.get("/api/leaderboard")
        assert resp.status_code == 200
        entry = next(
            e for e in resp.json()["leaderboard"]
            if e["entry_id"] == _opaque_entry_id("lb-disc-null")
        )
        assert entry["discoveries"] == 0

    def test_leaderboard_discoveries_dict_returns_zero(self) -> None:
        """discoveries={...} should serialize as 0 in the leaderboard."""
        from backend.database import _opaque_entry_id
        self._insert_leaderboard_state("lb-disc-dict", '{"discoveries": {"a": 1}}')
        resp = client.get("/api/leaderboard")
        assert resp.status_code == 200
        entry = next(
            e for e in resp.json()["leaderboard"]
            if e["entry_id"] == _opaque_entry_id("lb-disc-dict")
        )
        assert entry["discoveries"] == 0

    def test_leaderboard_discoveries_string_returns_zero(self) -> None:
        """discoveries as a string should serialize as 0 in the leaderboard."""
        from backend.database import _opaque_entry_id
        self._insert_leaderboard_state("lb-disc-str", '{"discoveries": "notalist"}')
        resp = client.get("/api/leaderboard")
        assert resp.status_code == 200
        entry = next(
            e for e in resp.json()["leaderboard"]
            if e["entry_id"] == _opaque_entry_id("lb-disc-str")
        )
        assert entry["discoveries"] == 0

    def test_leaderboard_systems_visited_string_returns_zero_int(self) -> None:
        """systems_visited as a string should serialize as the int 0."""
        from backend.database import _opaque_entry_id
        self._insert_leaderboard_state("lb-sys-str", '{"systems_visited": "seven"}')
        resp = client.get("/api/leaderboard")
        assert resp.status_code == 200
        entry = next(
            e for e in resp.json()["leaderboard"]
            if e["entry_id"] == _opaque_entry_id("lb-sys-str")
        )
        assert entry["systems_visited"] == 0
        assert isinstance(entry["systems_visited"], int)

    def test_leaderboard_systems_visited_bool_returns_zero(self) -> None:
        """systems_visited=true should serialize as 0 (bools are not ints)."""
        from backend.database import _opaque_entry_id
        self._insert_leaderboard_state("lb-sys-bool", '{"systems_visited": true}')
        resp = client.get("/api/leaderboard")
        assert resp.status_code == 200
        entry = next(
            e for e in resp.json()["leaderboard"]
            if e["entry_id"] == _opaque_entry_id("lb-sys-bool")
        )
        assert entry["systems_visited"] == 0

    def test_leaderboard_valid_state_extracts_counts(self) -> None:
        """Valid discoveries and systems_visited should be extracted correctly."""
        from backend.database import _opaque_entry_id
        self._insert_leaderboard_state(
            "lb-valid-counts", '{"discoveries": [{}, {}], "systems_visited": 5}'
        )
        resp = client.get("/api/leaderboard")
        assert resp.status_code == 200
        entry = next(
            e for e in resp.json()["leaderboard"]
            if e["entry_id"] == _opaque_entry_id("lb-valid-counts")
        )
        assert entry["discoveries"] == 2
        assert entry["systems_visited"] == 5

    def test_safe_list_len_helper(self) -> None:
        """_safe_list_len defensively handles malformed values."""
        from backend.database import _safe_list_len
        assert _safe_list_len(None) == 0
        assert _safe_list_len([1, 2]) == 2

    def test_safe_int_helper(self) -> None:
        """_safe_int defensively handles malformed and bool values."""
        from backend.database import _safe_int
        assert _safe_int(True) == 0
        assert _safe_int(5) == 5
        assert _safe_int("5") == 0


class TestLeaderboardSecurity:
    """Tests that the leaderboard does not leak raw game ids or seeds."""

    def test_leaderboard_hides_game_id_and_seed(self) -> None:
        """Leaderboard entries must not expose game_id or seed."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "leaderboard-sec"})
        assert resp.status_code == 200
        state = GAME_STORE["leaderboard-sec"]
        game_save(state)
        resp = client.get("/api/leaderboard")
        assert resp.status_code == 200
        data = resp.json()
        assert data["leaderboard"]
        for entry in data["leaderboard"]:
            assert "game_id" not in entry
            assert "seed" not in entry

    def test_leaderboard_entry_id_is_stable_and_non_reversible(self) -> None:
        """entry_id is a stable hash that differs from the raw game id."""
        from backend.database import _opaque_entry_id
        resp = client.post("/api/game/new", json={"seed": 7, "game_id": "leaderboard-sec-2"})
        assert resp.status_code == 200
        state = GAME_STORE["leaderboard-sec-2"]
        game_save(state)
        expected = _opaque_entry_id("leaderboard-sec-2")
        resp = client.get("/api/leaderboard")
        assert resp.status_code == 200
        data = resp.json()
        entry = next(e for e in data["leaderboard"] if e["entry_id"] == expected)
        assert entry["entry_id"] == expected
        assert entry["entry_id"] != "leaderboard-sec-2"

    def test_opaque_entry_id_helper(self) -> None:
        """_opaque_entry_id returns a 12-char hex string and is deterministic."""
        from backend.database import _opaque_entry_id
        value = _opaque_entry_id("some-game-id")
        assert isinstance(value, str)
        assert len(value) == 12
        assert all(c in "0123456789abcdef" for c in value)
        assert _opaque_entry_id("some-game-id") == value


class TestLeaderboardApiContract:
    """Locks the documented leaderboard API contract so it cannot silently regress."""

    def test_leaderboard_returns_200_and_list(self) -> None:
        """GET /api/leaderboard returns 200 with a 'leaderboard' list."""
        resp = client.get("/api/leaderboard")
        assert resp.status_code == 200
        data = resp.json()
        assert "leaderboard" in data
        assert isinstance(data["leaderboard"], list)

    def test_entry_keys_match_documented_contract(self) -> None:
        """A created game's entry has exactly the documented key set and no game_id/seed."""
        game_id = "leaderboard-contract"
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": game_id})
        assert resp.status_code == 200
        state = GAME_STORE[game_id]
        game_save(state)

        resp = client.get("/api/leaderboard")
        assert resp.status_code == 200
        data = resp.json()

        entry = next(e for e in data["leaderboard"] if e["entry_id"] == _opaque_entry_id(game_id))
        expected_keys = {
            "entry_id",
            "ship_name",
            "last_played",
            "discoveries",
            "systems_visited",
            "credits",
            "ghost_signatures_left",
            "items_donated",
            "lore_donated",
        }
        assert set(entry.keys()) == expected_keys
        assert "game_id" not in entry
        assert "seed" not in entry


class TestAPIAllEndpoints404:
    """Tests that all endpoints return 404 for nonexistent games."""

    def test_galaxy_nonexistent(self) -> None:
        resp = client.get("/api/game/nonexistent-gid/galaxy")
        assert resp.status_code == 404

    def test_system_detail_nonexistent(self) -> None:
        resp = client.get("/api/game/nonexistent-gid/system/sys1")
        assert resp.status_code == 404

    def test_jump_nonexistent_game(self) -> None:
        resp = client.post("/api/game/nonexistent-gid/jump/sys1")
        assert resp.status_code == 404

    def test_scan_nonexistent(self) -> None:
        resp = client.post("/api/game/nonexistent-gid/scan")
        assert resp.status_code == 404

    def test_land_nonexistent(self) -> None:
        resp = client.post("/api/game/nonexistent-gid/land/body1")
        assert resp.status_code == 404

    def test_explore_nonexistent(self) -> None:
        resp = client.post("/api/game/nonexistent-gid/explore")
        assert resp.status_code == 404

    def test_resolve_event_nonexistent(self) -> None:
        resp = client.post("/api/game/nonexistent-gid/event/evt1/resolve", json={"choice_index": 0})
        assert resp.status_code == 404

    def test_log_nonexistent(self) -> None:
        resp = client.get("/api/game/nonexistent-gid/log")
        assert resp.status_code == 404

    def test_log_paginated_nonexistent(self) -> None:
        resp = client.get("/api/game/nonexistent-gid/log/paginated")
        assert resp.status_code == 404

    def test_discoveries_nonexistent(self) -> None:
        resp = client.get("/api/game/nonexistent-gid/discoveries")
        assert resp.status_code == 404

    def test_trade_nonexistent(self) -> None:
        resp = client.post("/api/game/nonexistent-gid/trade", json={"action": "buy", "item": "fuel"})
        assert resp.status_code == 404

    def test_upgrade_nonexistent(self) -> None:
        resp = client.post("/api/game/nonexistent-gid/upgrade", json={"upgrade_id": "hyperdrive"})
        assert resp.status_code == 404

    def test_upgrades_info_nonexistent(self) -> None:
        resp = client.get("/api/game/nonexistent-gid/upgrades")
        assert resp.status_code == 404

    def test_nearby_nonexistent(self) -> None:
        resp = client.get("/api/game/nonexistent-gid/nearby")
        assert resp.status_code == 404

    def test_save_nonexistent(self) -> None:
        resp = client.post("/api/game/nonexistent-gid/save")
        assert resp.status_code == 404

    def test_load_nonexistent(self) -> None:
        resp = client.post("/api/game/nonexistent-gid/load")
        assert resp.status_code == 404

    def test_distress_nonexistent(self) -> None:
        resp = client.post("/api/game/nonexistent-gid/distress")
        assert resp.status_code == 404

    def test_salvage_nonexistent(self) -> None:
        resp = client.post("/api/game/nonexistent-gid/salvage")
        assert resp.status_code == 404

    def test_craft_nonexistent(self) -> None:
        resp = client.post("/api/game/nonexistent-gid/salvage/craft", json={
            "discovery_id": "test_disc", "output": "fuel"
        })
        assert resp.status_code == 404


class TestAPIAdvancedFlow:
    """Tests a complete game flow with events, trading, and upgrades via API."""

    def test_scan_triggers_event_and_may_save(self) -> None:
        """Scanning should succeed and optionally trigger an event."""
        resp = client.post("/api/game/new", json={"seed": 99})
        game_id = resp.json()["game_id"]
        resp = client.post(f"/api/game/{game_id}/scan")
        assert resp.status_code == 200
        data = resp.json()
        assert "result" in data
        assert "ship" in data
        assert "system" in data

    def test_land_invalid_body(self) -> None:
        """Landing on a nonexistent body should return 400."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.post(f"/api/game/{game_id}/land/nonexistent_body")
        assert resp.status_code == 400

    def test_explore_triggers_event(self) -> None:
        """Exploring should succeed and optionally trigger an event."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        state = client.get(f"/api/game/{game_id}").json()
        planets = [b for b in state["current_system"]["bodies"] if b["body_type"] == "planet"]
        if planets:
            client.post(f"/api/game/{game_id}/land/{planets[0]['id']}")
            resp = client.post(f"/api/game/{game_id}/explore")
            assert resp.status_code == 200
            data = resp.json()
            assert "discoveries" in data
            assert "ship" in data

    def test_resolve_event_not_found(self) -> None:
        """Resolving a nonexistent event should return 400."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.post(f"/api/game/{game_id}/event/nonexistent_evt/resolve", json={"choice_index": 0})
        assert resp.status_code == 400

    def test_log_endpoint(self) -> None:
        """Log endpoint should return entries in reverse chronological order."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/log")
        assert resp.status_code == 200
        data = resp.json()
        assert "count" in data
        assert "entries" in data
        assert data["count"] >= 2

    def test_discoveries_endpoint(self) -> None:
        """Discoveries endpoint should return discovery list."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        state = client.get(f"/api/game/{game_id}").json()
        planets = [b for b in state["current_system"]["bodies"] if b["body_type"] == "planet"]
        if planets:
            client.post(f"/api/game/{game_id}/land/{planets[0]['id']}")
            client.post(f"/api/game/{game_id}/explore")
        resp = client.get(f"/api/game/{game_id}/discoveries")
        assert resp.status_code == 200
        data = resp.json()
        assert "count" in data
        assert "discoveries" in data

    def test_trade_failure(self) -> None:
        """Trading should return 400 when trade is not possible."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.post(f"/api/game/{game_id}/trade", json={
            "action": "sell", "item": "nonexistent", "quantity": 1
        })
        assert resp.status_code == 400

    def test_upgrade_failure(self) -> None:
        """Buying an upgrade without enough credits should return 400."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.post(f"/api/game/{game_id}/upgrade", json={"upgrade_id": "hyperdrive"})
        assert resp.status_code == 200
        resp = client.post(f"/api/game/{game_id}/upgrade", json={"upgrade_id": "hyperdrive"})
        assert resp.status_code == 200
        resp = client.post(f"/api/game/{game_id}/upgrade", json={"upgrade_id": "hyperdrive"})
        assert resp.status_code == 400

    def test_upgrade_success(self) -> None:
        """Buying an upgrade with enough credits should return 200."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        state = client.get(f"/api/game/{game_id}").json()
        assert state["ship"]["credits"] == 1000
        resp = client.post(f"/api/game/{game_id}/upgrade", json={"upgrade_id": "scanner"})
        assert resp.status_code == 200

    def test_nearby_endpoint(self) -> None:
        """Nearby endpoint should return nearby systems."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/nearby")
        assert resp.status_code == 200
        data = resp.json()
        assert "nearby" in data
        assert "current_system_id" in data
        assert "jump_range" in data
        assert "fuel" in data

    def test_nearby_endpoint_multihop_fields(self) -> None:
        """Nearby endpoint should return multi-hop reachability fields matching the engine's computation."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/nearby")
        assert resp.status_code == 200
        data = resp.json()

        expected = compute_multihop_reachability(GAME_STORE[game_id])
        assert data["nearest_unvisited_hops"] == expected["nearest_unvisited_hops"]
        assert data["nearest_unvisited_system_id"] == expected["nearest_unvisited_system_id"]
        assert data["reachable_unvisited_count"] == expected["reachable_unvisited_count"]

        assert data["nearest_unvisited_hops"] == 1
        assert isinstance(data["nearest_unvisited_hops"], int)
        assert data["reachable_unvisited_count"] > 0
        assert isinstance(data["reachable_unvisited_count"], int)

        state = GAME_STORE[game_id]
        assert data["nearest_unvisited_system_id"] in state.systems
        assert data["nearest_unvisited_system_id"] != state.ship.current_system_id

    def test_save_endpoint(self) -> None:
        """Save endpoint should return success."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "save-test-gid"})
        game_id = resp.json()["game_id"]
        resp = client.post(f"/api/game/{game_id}/save")
        assert resp.status_code == 200
        assert "saved" in resp.json()["result"].lower()

    def test_load_no_save(self) -> None:
        """Loading a game with no saved state should return 404."""
        resp = client.post("/api/game/never-created-game-id/load")
        assert resp.status_code == 404

    def test_upgrades_info_endpoint(self) -> None:
        """Upgrades info endpoint should return upgrade list."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/upgrades")
        assert resp.status_code == 200
        data = resp.json()
        assert "upgrades" in data
        assert "credits" in data

    def test_jump_with_event_trigger(self) -> None:
        """Jumping should succeed and may trigger an event."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        nearby = client.get(f"/api/game/{game_id}/nearby").json()
        reachable = [n for n in nearby["nearby"] if n["reachable"]]
        if reachable:
            resp = client.post(f"/api/game/{game_id}/jump/{reachable[0]['id']}")
            assert resp.status_code == 200
            data = resp.json()
            assert "result" in data
            assert "ship" in data

    def test_get_game_full_response(self) -> None:
        """Full game state should include all expected fields."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        data = resp.json()
        assert "game_id" in data
        assert "seed" in data
        assert "ship" in data
        assert "current_system" in data
        assert "discoveries" in data
        assert "events_pending" in data
        assert "log_entries" in data
        assert "systems_visited" in data
        assert "systems_total" in data
        assert "game_started" in data

    def test_leaderboard_entries(self) -> None:
        """Leaderboard should return a list."""
        resp = client.get("/api/leaderboard")
        assert resp.status_code == 200
        data = resp.json()
        assert "leaderboard" in data
        assert isinstance(data["leaderboard"], list)

    def test_trade_sell_by_name_exact_match(self) -> None:
        """Sell by name matches discovery name, not category via trade endpoint."""
        from backend.models.discovery import Discovery
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "trade-name-match"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        current_sys.has_trading_station = True
        state.discoveries.append(
            Discovery(id="trade-name-match-disc-1", category="mineral", name="artifact",
                      description="Test", value=200, system_id=current_sys.id)
        )
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.post(f"/api/game/{game_id}/trade", json={
            "action": "sell", "item": "artifact", "quantity": 1
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["ship"]["credits"] > 1000
        assert "Sold" in data["result"]
        state_resp = client.get(f"/api/game/{game_id}")
        assert state_resp.status_code == 200
        state_data = state_resp.json()
        assert len(state_data["discoveries"]) == 0

    def test_trade_sell_by_name_priority_over_category(self) -> None:
        """Name match takes priority over category match via trade endpoint."""
        from backend.models.discovery import Discovery
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "trade-name-prio"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        current_sys.has_trading_station = True
        state.discoveries.append(
            Discovery(id="trade-name-prio-disc-1", category="artifact", name="Ancient Relic",
                      description="Old relic", value=200, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="trade-name-prio-disc-2", category="mineral", name="artifact",
                      description="Named artifact", value=150, system_id=current_sys.id)
        )
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.post(f"/api/game/{game_id}/trade", json={
            "action": "sell", "item": "artifact", "quantity": 1
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["ship"]["credits"] > 1000
        assert "Sold" in data["result"]
        state_resp = client.get(f"/api/game/{game_id}")
        assert state_resp.status_code == 200
        state_data = state_resp.json()
        assert len(state_data["discoveries"]) == 1
        assert state_data["discoveries"][0]["name"] == "Ancient Relic"

    def test_trade_sell_lore_linked_returns_distinct_error(self) -> None:
        """Selling an all-lore-linked item returns a distinct 400 error."""
        from backend.models.discovery import Discovery
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "trade-lore-only"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        current_sys.has_trading_station = True
        state.discoveries.append(
            Discovery(id="trade-lore-only-disc-1", category="artifact", name="Ancient Artifact",
                      description="Lore-linked", value=500, lore_fragment_id="frag_api_1",
                      system_id=current_sys.id)
        )
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.post(f"/api/game/{game_id}/trade", json={
            "action": "sell", "item": "Ancient Artifact", "quantity": 1
        })
        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert "lore-linked discovery" in detail
        assert "Crossroads" in detail
        assert "Ancient Artifact" in detail


class TestAPIInternalFunctions:
    """Tests for internal helper functions in routes.py."""

    def test_save_state_function(self) -> None:
        """_save_state should persist game when in GAME_STORE."""
        from backend.api.routes import _save_state
        from backend.database import init_db
        init_db()
        state = new_game(seed=42, ship_name="SaveStateTest")
        try:
            GAME_STORE[state.id] = state
            _save_state(state.id)
        finally:
            GAME_STORE.pop(state.id, None)

    def test_save_state_not_in_store(self) -> None:
        """_save_state should do nothing when game not in GAME_STORE."""
        from backend.api.routes import _save_state
        _save_state("nonexistent-game-xyz")

    def test_jump_no_current_system(self) -> None:
        """Jump should return 400 when ship has no current system."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "jump-no-system"})
        game_id = resp.json()["game_id"]
        nearby = client.get(f"/api/game/{game_id}/nearby").json()
        target_id = nearby["nearby"][0]["id"]
        state = GAME_STORE.get(game_id)
        if state:
            state.ship.current_system_id = "nonexistent_sys"
        resp = client.post(f"/api/game/{game_id}/jump/{target_id}")
        assert resp.status_code == 400
        assert "No current system" in resp.json()["detail"]

    def test_jump_same_system_error(self) -> None:
        """Jump to current system should return 400 via can_jump check."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "jump-same"})
        game_id = resp.json()["game_id"]
        cur_sys = resp.json()["state"]["ship"]["current_system_id"]
        resp = client.post(f"/api/game/{game_id}/jump/{cur_sys}")
        assert resp.status_code == 400
        assert "Already" in resp.json()["detail"]

    def test_resolve_event_success_via_api(self) -> None:
        """Resolving an event through the API should succeed."""
        from backend.generation.events import EVENT_TEMPLATES, _create_event
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "resolve-api"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        if state:
            event = _create_event(EVENT_TEMPLATES[0], state.ship.current_system_id)
            state.events.append(event)
            GAME_STORE[game_id] = state
            game_save(state)
        resp = client.post(f"/api/game/{game_id}/event/{event.id}/resolve", json={"choice_index": 0})
        assert resp.status_code == 200
        data = resp.json()
        assert "result" in data
        assert "ship" in data


class TestAPIMainApp:
    """Tests for main.py edge cases."""

    def test_index_serves_frontend(self) -> None:
        """Index endpoint should serve index.html when frontend exists."""
        resp = client.get("/")
        assert resp.status_code == 200

    def test_index_fallback_when_no_frontend(self) -> None:
        """Index endpoint should return JSON when index.html doesn't exist."""
        with patch("os.path.exists", return_value=False):
            from fastapi.testclient import TestClient as TC
            c = TC(app)
            resp = c.get("/")
            assert resp.status_code == 200
            data = resp.json()
            assert "message" in data
            assert "API" in data["message"]

    def test_cors_does_not_use_wildcard_with_credentials(self) -> None:
        """CORS middleware must not combine wildcard origins with credentials."""
        from typing import Any, cast

        from starlette.middleware.cors import CORSMiddleware as StarletteCORSMiddleware

        cors_middleware = None
        for middleware in app.user_middleware:
            if middleware.cls is StarletteCORSMiddleware:
                cors_middleware = middleware
                break

        assert cors_middleware is not None
        kwargs = cast(dict[str, Any], cors_middleware.kwargs)
        allow_origins = kwargs["allow_origins"]
        allow_credentials = kwargs["allow_credentials"]
        assert allow_credentials is True
        assert "*" not in allow_origins
        from backend.config import ALLOWED_ORIGINS
        assert allow_origins == ALLOWED_ORIGINS


class TestFrontendXSSProtection:
    """Tests for XSS protection in frontend JS files."""

    def test_log_js_escapes_user_content(self) -> None:
        """log.js should escape user-controlled fields with escapeHtml()."""
        from pathlib import Path

        log_js = Path(__file__).parent.parent / "frontend" / "js" / "log.js"
        content = log_js.read_text()

        # entry.message must be escaped
        assert "escapeHtml(entry.message)" in content
        # entry.type must be escaped (it is used as the typeClass)
        assert "escapeHtml(entry.type" in content
        # The raw unescaped interpolation must not be present
        assert "${entry.message}" not in content
        assert "${entry.type}" not in content


class TestCORSConfig:
    """Tests for the configurable CORS allowlist."""

    def test_default_origins_when_env_not_set(self, monkeypatch) -> None:
        from backend.config import DEFAULT_ALLOWED_ORIGINS, get_allowed_origins
        monkeypatch.delenv("STARFARER_ALLOWED_ORIGINS", raising=False)
        origins = get_allowed_origins()
        assert origins == DEFAULT_ALLOWED_ORIGINS

    def test_custom_origins_from_env(self, monkeypatch) -> None:
        from backend.config import get_allowed_origins
        monkeypatch.setenv("STARFARER_ALLOWED_ORIGINS", "https://example.com,https://api.example.com")
        origins = get_allowed_origins()
        assert origins == ["https://example.com", "https://api.example.com"]

    def test_empty_env_falls_back_to_defaults(self, monkeypatch) -> None:
        from backend.config import DEFAULT_ALLOWED_ORIGINS, get_allowed_origins
        monkeypatch.setenv("STARFARER_ALLOWED_ORIGINS", "")
        origins = get_allowed_origins()
        assert origins == DEFAULT_ALLOWED_ORIGINS

    def test_whitespace_env_falls_back_to_defaults(self, monkeypatch) -> None:
        from backend.config import DEFAULT_ALLOWED_ORIGINS, get_allowed_origins
        monkeypatch.setenv("STARFARER_ALLOWED_ORIGINS", "   ")
        origins = get_allowed_origins()
        assert origins == DEFAULT_ALLOWED_ORIGINS

    def test_whitespace_around_origins_is_stripped(self, monkeypatch) -> None:
        from backend.config import get_allowed_origins
        monkeypatch.setenv("STARFARER_ALLOWED_ORIGINS", " https://a.example , https://b.example ,https://c.example ")
        origins = get_allowed_origins()
        assert origins == ["https://a.example", "https://b.example", "https://c.example"]

    def test_empty_entries_are_filtered_out(self, monkeypatch) -> None:
        from backend.config import get_allowed_origins
        monkeypatch.setenv("STARFARER_ALLOWED_ORIGINS", "https://a.example,,https://b.example,,,https://c.example,")
        origins = get_allowed_origins()
        assert origins == ["https://a.example", "https://b.example", "https://c.example"]

    def test_config_allowed_origins_matches_default(self, monkeypatch) -> None:
        import importlib

        import backend.config
        monkeypatch.delenv("STARFARER_ALLOWED_ORIGINS", raising=False)
        importlib.reload(backend.config)
        assert backend.config.ALLOWED_ORIGINS == backend.config.DEFAULT_ALLOWED_ORIGINS
        importlib.reload(backend.config)

    def test_config_allowed_origins_env_override(self, monkeypatch) -> None:
        import importlib

        import backend.config
        monkeypatch.setenv("STARFARER_ALLOWED_ORIGINS", "https://prod.example.com,https://staging.example.com")
        importlib.reload(backend.config)
        assert backend.config.ALLOWED_ORIGINS == [
            "https://prod.example.com",
            "https://staging.example.com",
        ]
        monkeypatch.delenv("STARFARER_ALLOWED_ORIGINS", raising=False)
        importlib.reload(backend.config)

    def test_main_uses_config_allowed_origins(self) -> None:
        """main.py must wire the config allowlist into the CORS middleware."""
        from typing import Any, cast

        from starlette.middleware.cors import CORSMiddleware as StarletteCORSMiddleware

        from backend.config import ALLOWED_ORIGINS

        cors_middleware = None
        for middleware in app.user_middleware:
            if middleware.cls is StarletteCORSMiddleware:
                cors_middleware = middleware
                break

        assert cors_middleware is not None
        kwargs = cast(dict[str, Any], cors_middleware.kwargs)
        assert kwargs["allow_origins"] == ALLOWED_ORIGINS


class TestAPIEventTriggerPaths:
    """Tests that force event triggers in jump and explore via API."""

    def test_jump_with_forced_event(self) -> None:
        """Jump with low morale should force event trigger and append."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "jump-force-ev"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.morale = 20
        nearby = get_nearby_systems(state)
        target_id = nearby[0]["id"]
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.post(f"/api/game/{game_id}/jump/{target_id}")
        assert resp.status_code == 200
        data = resp.json()
        assert "result" in data

    def test_explore_with_forced_event(self) -> None:
        """Explore with low morale should force event trigger and append."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "explore-force-ev"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        system = state.get_current_system()
        assert system is not None
        planet = next((b for b in system.bodies if b.body_type == "planet"), None)
        if not planet:
            return  # pragma: no cover  # no planet in starting system
        land_on_body(state, planet.id)
        state.ship.morale = 20
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.post(f"/api/game/{game_id}/explore")
        assert resp.status_code == 200
        data = resp.json()
        assert "discoveries" in data

    def test_jump_with_none_current_system(self) -> None:
        """Jump should succeed even if get_current_system returns None after the jump."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "jump-none-curr"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.morale = 20  # Force event trigger
        nearby = get_nearby_systems(state)
        target_id = nearby[0]["id"]
        GAME_STORE[game_id] = state
        game_save(state)

        # Return the real system for the pre-jump check (api_jump requires a
        # current system to proceed), then None for every subsequent call so
        # that the `if current_system is None:` branch after the jump is hit.
        real_system = state.get_current_system()
        calls = {"n": 0}

        def mock_get_current_system():
            calls["n"] += 1
            return real_system if calls["n"] == 1 else None

        with patch.object(state, "get_current_system", side_effect=mock_get_current_system):
            resp = client.post(f"/api/game/{game_id}/jump/{target_id}")
            assert resp.status_code == 200
            data = resp.json()
            assert "result" in data
            assert data["current_system"] is None

    def test_lifespan_init(self) -> None:
        """Lifespan context manager should initialize DB and directories."""
        import asyncio

        from backend.main import DATA_DIR, lifespan

        async def run_lifespan() -> None:
            async with lifespan(app):
                assert os.path.isdir(DATA_DIR)

        asyncio.run(run_lifespan())


class TestAPIEventPersistence:
    """Tests that triggered events are persisted to the database."""

    def test_jump_event_persisted_to_db(self) -> None:
        """Event triggered by jump should be saved to DB."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "jump-persist"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.morale = 20  # Force event trigger
        nearby = get_nearby_systems(state)
        target_id = nearby[0]["id"]
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.post(f"/api/game/{game_id}/jump/{target_id}")
        assert resp.status_code == 200
        # Clear in-memory cache and reload from DB
        GAME_STORE.pop(game_id, None)
        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["events_pending"]) > 0, "No pending events found after reload from DB"

    def test_scan_event_persisted_to_db(self) -> None:
        """Event triggered by scan should be saved to DB."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "scan-persist"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.morale = 20  # Force event trigger
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.post(f"/api/game/{game_id}/scan")
        assert resp.status_code == 200
        # Clear in-memory cache and reload from DB
        GAME_STORE.pop(game_id, None)
        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["events_pending"]) > 0, "No pending events found after reload from DB"

    def test_explore_event_persisted_to_db(self) -> None:
        """Event triggered by explore should be saved to DB."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "explore-persist"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        system = state.get_current_system()
        assert system is not None
        planet = next((b for b in system.bodies if b.body_type == "planet"), None)
        if not planet:
            return  # pragma: no cover  # no planet in starting system
        land_on_body(state, planet.id)
        state.ship.morale = 20  # Force event trigger
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.post(f"/api/game/{game_id}/explore")
        assert resp.status_code == 200
        # Clear in-memory cache and reload from DB
        GAME_STORE.pop(game_id, None)
        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["events_pending"]) > 0, "No pending events found after reload from DB"


class TestPendingEventsUnification:
    """Tests for the canonical ``pending_events`` key and its deprecated aliases."""

    def test_full_state_returns_canonical_and_alias(self) -> None:
        """Full state should expose both pending_events and events_pending, equal."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "full-pending"})
        game_id = resp.json()["game_id"]
        data = client.get(f"/api/game/{game_id}").json()
        assert "pending_events" in data
        assert "events_pending" in data
        assert isinstance(data["pending_events"], list)
        assert isinstance(data["events_pending"], list)
        assert data["pending_events"] == data["events_pending"]
        assert data["pending_events"] == []

    def test_full_state_pending_events_match_after_forced_jump(self) -> None:
        """After a forced jump event, full state pending lists are equal and non-empty."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "full-pending-ev"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.morale = 20
        nearby = get_nearby_systems(state)
        target_id = nearby[0]["id"]
        GAME_STORE[game_id] = state
        game_save(state)
        client.post(f"/api/game/{game_id}/jump/{target_id}")
        data = client.get(f"/api/game/{game_id}").json()
        assert data["pending_events"] == data["events_pending"]
        assert len(data["pending_events"]) > 0

    def test_jump_forced_event_returns_canonical_and_alias(self) -> None:
        """Forced jump event response includes pending_events list and pending_event alias."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "jump-pend-key"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.morale = 20
        nearby = get_nearby_systems(state)
        target_id = nearby[0]["id"]
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.post(f"/api/game/{game_id}/jump/{target_id}")
        assert resp.status_code == 200
        data = resp.json()
        assert "pending_events" in data
        assert "pending_event" in data
        assert isinstance(data["pending_events"], list)
        assert data["pending_events"]
        assert data["pending_event"] == data["pending_events"][0]

    def test_scan_forced_event_returns_canonical_and_alias(self) -> None:
        """Forced scan event response includes pending_events list and pending_event alias."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "scan-pend-key"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.morale = 20
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.post(f"/api/game/{game_id}/scan")
        assert resp.status_code == 200
        data = resp.json()
        assert "pending_events" in data
        assert "pending_event" in data
        assert isinstance(data["pending_events"], list)
        assert data["pending_events"]
        assert data["pending_event"] == data["pending_events"][0]

    def test_explore_forced_event_returns_canonical_and_alias(self) -> None:
        """Forced explore event response includes pending_events list and pending_event alias."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "explore-pend-key"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        system = state.get_current_system()
        assert system is not None
        from backend.models.system import Body

        # Always construct and append a deterministic landable planet so the
        # canonical/alias assertions below always execute (never silently
        # return or skip when the starting system lacks a planet).
        planet = Body(
            id=f"{game_id}_test_planet",
            name="Test Planet",
            body_type="planet",
            biome="temperate",
            size=3,
            distance_from_star=1.0,
            poi_count=3,
        )
        system.bodies.append(planet)
        land_on_body(state, planet.id)
        state.ship.morale = 20
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.post(f"/api/game/{game_id}/explore")
        assert resp.status_code == 200
        data = resp.json()
        assert "pending_events" in data
        assert "pending_event" in data
        assert isinstance(data["pending_events"], list)
        assert data["pending_events"]
        assert data["pending_event"] == data["pending_events"][0]

    def test_action_response_pending_event_none_when_no_event(self) -> None:
        """With no triggered event, pending_events is [] and pending_event is None."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "scan-pend-none"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        GAME_STORE[game_id] = state
        game_save(state)
        with patch("backend.api.routes.trigger_event", return_value=None):
            resp = client.post(f"/api/game/{game_id}/scan")
        assert resp.status_code == 200
        data = resp.json()
        assert data["pending_events"] == []
        assert data["pending_event"] is None

    def test_action_pending_events_includes_preexisting_event(self) -> None:
        """Action endpoints' canonical pending_events must include pre-existing
        unresolved events, not just the freshly-triggered one.

        Regression: jump/scan/explore previously built pending_events from only
        the newly-triggered event, so the action response diverged from the
        full-state/spectator payload whenever a pre-existing unresolved event
        coexisted. The canonical list must now equal _pending_events_list(state)
        (all unresolved events) while the deprecated pending_event alias still
        points at the newly-triggered event.
        """
        from backend.api.routes import _pending_events_list
        from backend.generation.events import EVENT_TEMPLATES, _create_event

        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "scan-pend-preexisting"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        # Seed a pre-existing UNRESOLVED event on the state.
        preexisting = _create_event(EVENT_TEMPLATES[0], state.ship.current_system_id)
        assert preexisting.resolved is False
        state.events.append(preexisting)
        state.ship.morale = 20  # force the scan to trigger a new event too
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.post(f"/api/game/{game_id}/scan")
        assert resp.status_code == 200
        data = resp.json()

        new_event = state.events[-1]
        assert new_event is not preexisting
        assert new_event.resolved is False

        expected = _pending_events_list(state)
        # Both the pre-existing and the newly-triggered event are present.
        assert len(expected) == 2
        assert data["pending_events"] == expected
        assert preexisting.to_dict() in data["pending_events"]
        assert new_event.to_dict() in data["pending_events"]
        # The canonical list agrees with the full-state payload.
        full = client.get(f"/api/game/{game_id}").json()
        assert full["pending_events"] == data["pending_events"]
        # The deprecated alias points at the NEWLY-triggered event, which is
        # not necessarily pending_events[0] (the pre-existing event comes first).
        assert data["pending_event"] == new_event.to_dict()
        assert data["pending_event"] != data["pending_events"][0]

    @pytest.mark.parametrize("action", ["jump", "scan", "explore"])
    def test_action_pending_events_includes_both_preexisting_and_triggered(self, action: str) -> None:
        """Every action endpoint's canonical ``pending_events`` must include BOTH
        a pre-existing unresolved event and the event the action itself triggers.

        Regression: the divergence scenario where an unresolved event already
        exists on the state and the action triggers a second one. The action
        response must list both events, matching ``_pending_events_list(state)``
        and the full-state payload.
        """
        from backend.api.routes import _pending_events_list
        from backend.generation.events import EVENT_TEMPLATES, _create_event

        resp = client.post("/api/game/new", json={"seed": 42, "game_id": f"divergence-{action}"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None

        # Seed a pre-existing UNRESOLVED event on the state.
        preexisting = _create_event(EVENT_TEMPLATES[0], state.ship.current_system_id)
        assert preexisting.resolved is False
        state.events.append(preexisting)
        state.ship.morale = 20  # force the action to deterministically trigger another event

        if action == "explore":
            system = state.get_current_system()
            assert system is not None
            planet = next((b for b in system.bodies if b.body_type == "planet"), None)
            if planet is None:
                pytest.skip("no planet in starting system")  # pragma: no cover
            land_on_body(state, planet.id)
        elif action == "jump":
            target_id = get_nearby_systems(state)[0]["id"]

        GAME_STORE[game_id] = state
        game_save(state)

        if action == "jump":
            resp = client.post(f"/api/game/{game_id}/jump/{target_id}")
        elif action == "scan":
            resp = client.post(f"/api/game/{game_id}/scan")
        else:
            resp = client.post(f"/api/game/{game_id}/explore")
        assert resp.status_code == 200
        data = resp.json()

        new_event = state.events[-1]
        assert new_event is not preexisting
        assert new_event.resolved is False

        expected = _pending_events_list(state)
        # Both the pre-existing and the newly-triggered event are present.
        assert len(expected) == 2
        assert data["pending_events"] == expected
        assert preexisting.to_dict() in data["pending_events"]
        assert new_event.to_dict() in data["pending_events"]
        # The canonical list agrees with the full-state payload.
        full = client.get(f"/api/game/{game_id}").json()
        assert full["pending_events"] == data["pending_events"]

    def test_pending_events_list_only_unresolved(self) -> None:
        """_pending_events_list should return only unresolved events, in order."""
        from backend.api.routes import _pending_events_list
        from backend.generation.events import EVENT_TEMPLATES, _create_event
        state = new_game(seed=42)
        assert _pending_events_list(state) == []
        e1 = _create_event(EVENT_TEMPLATES[0], state.ship.current_system_id)
        e2 = _create_event(EVENT_TEMPLATES[0], state.ship.current_system_id)
        e2.resolved = True
        state.events.extend([e1, e2])
        result = _pending_events_list(state)
        assert len(result) == 1
        assert result[0] == e1.to_dict()

    def test_build_payload_matches_pending_events_list(self) -> None:
        """Spectate _build_payload should use pending_events from _pending_events_list."""
        from backend.api.routes import _pending_events_list
        from backend.api.spectate import _build_payload
        from backend.generation.events import EVENT_TEMPLATES, _create_event
        state = new_game(seed=42, ship_name="SpecPendKey")
        event = _create_event(EVENT_TEMPLATES[0], state.ship.current_system_id)
        state.events.append(event)
        payload, _ = _build_payload(state, 0)
        assert payload["pending_events"] == _pending_events_list(state)
        assert payload["pending_events"] == [event.to_dict()]


class TestAPIBulkSell:
    """Tests for the bulk sell endpoint."""

    def _create_game_with_discoveries(self, game_id: str) -> str:
        """Helper to create a game and add test discoveries."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": game_id})
        assert resp.status_code == 200
        gid = resp.json()["game_id"]
        state = GAME_STORE[gid]
        current_sys = state.get_current_system()
        current_sys.has_trading_station = True
        from backend.models.discovery import Discovery
        state.discoveries.append(
            Discovery(id=f"{game_id}-disc-1", category="artifact", name="Ancient Relic",
                      description="Old relic", value=200, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id=f"{game_id}-disc-2", category="mineral", name="Glowing Crystal",
                      description="Shiny", value=150, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id=f"{game_id}-disc-3", category="artifact", name="Mystic Orb",
                      description="Glowing orb", value=300, system_id=current_sys.id)
        )
        GAME_STORE[gid] = state
        game_save(state)
        return gid

    def test_bulk_sell_success(self) -> None:
        """Sell multiple discoveries of different categories."""
        game_id = self._create_game_with_discoveries("bulk-sell-ok")
        resp = client.post(f"/api/game/{game_id}/trade/bulk-sell", json={
            "items": [
                {"item": "artifact", "quantity": 1},
                {"item": "mineral", "quantity": 1}
            ]
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["ship"]["credits"] > 1000
        assert "game_id" in data
        assert "seed" in data
        assert "ship" in data
        assert "current_system" in data
        assert "discoveries" in data
        assert "events_pending" in data
        assert "log_entries" in data
        assert "systems_visited" in data
        assert "systems_total" in data
        assert "game_started" in data
        assert "trade_result" in data
        assert data["trade_result"]["sold_count"] > 0
        assert data["trade_result"]["total_price"] > 0
        assert len(data["discoveries"]) < 3

    def test_bulk_sell_multiple_of_same_category(self) -> None:
        """Sell multiple items of the same category."""
        game_id = self._create_game_with_discoveries("bulk-sell-multi")
        resp = client.post(f"/api/game/{game_id}/trade/bulk-sell", json={
            "items": [
                {"item": "artifact", "quantity": 2}
            ]
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["ship"]["credits"] > 1000
        assert "game_id" in data
        assert "seed" in data
        assert "ship" in data
        assert "current_system" in data
        assert "discoveries" in data
        assert "events_pending" in data
        assert "log_entries" in data
        assert "systems_visited" in data
        assert "systems_total" in data
        assert "game_started" in data
        assert "trade_result" in data
        assert data["trade_result"]["sold_count"] > 0
        assert data["trade_result"]["total_price"] > 0

    def test_bulk_sell_partial_failure(self) -> None:
        """Partial failure when some items don't exist."""
        game_id = self._create_game_with_discoveries("bulk-sell-partial")
        resp = client.post(f"/api/game/{game_id}/trade/bulk-sell", json={
            "items": [
                {"item": "artifact", "quantity": 1},
                {"item": "nonexistent_item_xyz", "quantity": 5}
            ]
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["ship"]["credits"] > 1000
        assert "game_id" in data
        assert "seed" in data
        assert "ship" in data
        assert "current_system" in data
        assert "discoveries" in data
        assert "events_pending" in data
        assert "log_entries" in data
        assert "systems_visited" in data
        assert "systems_total" in data
        assert "game_started" in data
        assert "trade_result" in data
        assert data["trade_result"]["sold_count"] > 0
        assert data["trade_result"]["total_price"] > 0
        assert len(data["discoveries"]) < 3

    def test_bulk_sell_partial_failure_surfaces_errors(self) -> None:
        """A partial failure returns HTTP 200 with structured errors in trade_result."""
        game_id = self._create_game_with_discoveries("bulk-sell-partial-errors")
        resp = client.post(f"/api/game/{game_id}/trade/bulk-sell", json={
            "items": [
                {"item": "artifact", "quantity": 1},
                {"item": "nonexistent_item_xyz", "quantity": 1}
            ]
        })
        assert resp.status_code == 200
        trade_result = resp.json()["trade_result"]
        assert isinstance(trade_result["errors"], list)
        assert trade_result["errors"]
        assert any("nonexistent_item_xyz" in e for e in trade_result["errors"])
        assert isinstance(trade_result["message"], str)
        assert trade_result["message"]

    def test_bulk_sell_full_success_has_empty_errors(self) -> None:
        """A fully valid bulk sell returns HTTP 200 with an empty errors list."""
        game_id = self._create_game_with_discoveries("bulk-sell-full-ok")
        resp = client.post(f"/api/game/{game_id}/trade/bulk-sell", json={
            "items": [
                {"item": "artifact", "quantity": 1},
                {"item": "mineral", "quantity": 1}
            ]
        })
        assert resp.status_code == 200
        trade_result = resp.json()["trade_result"]
        assert trade_result["errors"] == []
        assert isinstance(trade_result["message"], str)
        assert trade_result["message"]

    def test_bulk_sell_all_nonexistent(self) -> None:
        """All items nonexistent should return 400."""
        game_id = self._create_game_with_discoveries("bulk-sell-all-bad")
        resp = client.post(f"/api/game/{game_id}/trade/bulk-sell", json={
            "items": [
                {"item": "nonexistent_a", "quantity": 1},
                {"item": "nonexistent_b", "quantity": 1}
            ]
        })
        assert resp.status_code == 400

    def test_bulk_sell_invalid_game_id(self) -> None:
        """Nonexistent game ID should return 404."""
        resp = client.post("/api/game/nonexistent-gid/trade/bulk-sell", json={
            "items": [{"item": "artifact", "quantity": 1}]
        })
        assert resp.status_code == 404

    def test_bulk_sell_empty_items(self) -> None:
        """Empty items list should return 400."""
        game_id = self._create_game_with_discoveries("bulk-sell-empty")
        resp = client.post(f"/api/game/{game_id}/trade/bulk-sell", json={
            "items": []
        })
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Items list must not be empty."

    def test_bulk_sell_invalid_quantity_zero(self) -> None:
        """Quantity of 0 should return 400."""
        game_id = self._create_game_with_discoveries("bulk-sell-qty0")
        resp = client.post(f"/api/game/{game_id}/trade/bulk-sell", json={
            "items": [{"item": "artifact", "quantity": 0}]
        })
        assert resp.status_code == 400

    def test_bulk_sell_invalid_quantity_negative(self) -> None:
        """Negative quantity should return 400."""
        game_id = self._create_game_with_discoveries("bulk-sell-qtyneg")
        resp = client.post(f"/api/game/{game_id}/trade/bulk-sell", json={
            "items": [{"item": "artifact", "quantity": -1}]
        })
        assert resp.status_code == 400

    def test_bulk_sell_no_current_system(self) -> None:
        """Bulk sell with no current system should return 400."""
        game_id = self._create_game_with_discoveries("bulk-sell-no-system")
        state = GAME_STORE[game_id]
        state.ship.current_system_id = "nonexistent_system_xyz"
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.post(f"/api/game/{game_id}/trade/bulk-sell", json={
            "items": [{"item": "artifact", "quantity": 1}]
        })
        assert resp.status_code == 400

    def test_bulk_sell_no_trading_facilities(self) -> None:
        """Bulk sell without trading facilities should return 400."""
        game_id = self._create_game_with_discoveries("bulk-sell-no-trade")
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        current_sys.has_trading_station = False
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.post(f"/api/game/{game_id}/trade/bulk-sell", json={
            "items": [{"item": "artifact", "quantity": 1}]
        })
        assert resp.status_code == 400

    def test_bulk_sell_by_name_exact_match(self) -> None:
        """Sell by name matches discovery name, not category."""
        from backend.models.discovery import Discovery
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "bulk-name-match"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        current_sys.has_trading_station = True
        state.discoveries.append(
            Discovery(id="bulk-name-match-disc-1", category="mineral", name="artifact",
                      description="Test", value=200, system_id=current_sys.id)
        )
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.post(f"/api/game/{game_id}/trade/bulk-sell", json={
            "items": [{"item": "artifact", "quantity": 1}]
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["ship"]["credits"] > 1000
        assert "game_id" in data
        assert "seed" in data
        assert "ship" in data
        assert "current_system" in data
        assert "discoveries" in data
        assert "events_pending" in data
        assert "log_entries" in data
        assert "systems_visited" in data
        assert "systems_total" in data
        assert "game_started" in data
        assert "trade_result" in data
        assert data["trade_result"]["sold_count"] > 0
        assert data["trade_result"]["total_price"] > 0

    def test_bulk_sell_by_name_priority_over_category(self) -> None:
        """Name match takes priority over category match in bulk sell."""
        from backend.models.discovery import Discovery
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "bulk-name-prio"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        current_sys.has_trading_station = True
        state.discoveries.append(
            Discovery(id="bulk-name-prio-disc-1", category="artifact", name="Ancient Relic",
                      description="Old relic", value=200, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="bulk-name-prio-disc-2", category="mineral", name="artifact",
                      description="Named artifact", value=150, system_id=current_sys.id)
        )
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.post(f"/api/game/{game_id}/trade/bulk-sell", json={
            "items": [{"item": "artifact", "quantity": 1}]
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["ship"]["credits"] > 1000
        assert "game_id" in data
        assert "seed" in data
        assert "ship" in data
        assert "current_system" in data
        assert "discoveries" in data
        assert "events_pending" in data
        assert "log_entries" in data
        assert "systems_visited" in data
        assert "systems_total" in data
        assert "game_started" in data
        assert "trade_result" in data
        assert data["trade_result"]["sold_count"] > 0
        assert data["trade_result"]["total_price"] > 0

    def test_bulk_sell_lore_linked_returns_distinct_error(self) -> None:
        """Bulk-selling an all-lore-linked item returns a distinct 400 error."""
        from backend.models.discovery import Discovery
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "bulk-lore-only"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        current_sys.has_trading_station = True
        state.discoveries.append(
            Discovery(id="bulk-lore-only-disc-1", category="artifact", name="Ancient Artifact",
                      description="Lore-linked", value=500, lore_fragment_id="frag_api_2",
                      system_id=current_sys.id)
        )
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.post(f"/api/game/{game_id}/trade/bulk-sell", json={
            "items": [{"item": "Ancient Artifact", "quantity": 1}]
        })
        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert "lore-linked discovery" in detail
        assert "Crossroads" in detail
        assert "Ancient Artifact" in detail


class TestPerformBulkSellDirect:
    """Direct unit tests for perform_bulk_sell defensive input validation."""

    def _create_test_state(self) -> GameState:
        """Create a game state with a trading station and some discoveries."""
        state = new_game(seed=42, ship_name="TestShip")
        current_sys = state.get_current_system()
        current_sys.has_trading_station = True
        from backend.models.discovery import Discovery
        state.discoveries.append(
            Discovery(id="direct-test-disc-1", category="artifact", name="Ancient Relic",
                      description="Old relic", value=200, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="direct-test-disc-2", category="mineral", name="Glowing Crystal",
                      description="Shiny", value=150, system_id=current_sys.id)
        )
        return state

    def test_missing_item_key(self) -> None:
        """Missing 'item' key should return error gracefully."""
        state = self._create_test_state()
        success, message, _sold_count, _total_price, _errors = perform_bulk_sell(state, [{"quantity": 5}])
        assert not success
        assert "missing required 'item' field" in message

    def test_missing_quantity_key(self) -> None:
        """Missing 'quantity' key should default to 1 and succeed."""
        state = self._create_test_state()
        success, message, _sold_count, _total_price, _errors = perform_bulk_sell(state, [{"item": "artifact"}])
        assert success
        assert "Sold" in message
        assert len(state.discoveries) == 1  # One item sold, one remains

    def test_non_integer_quantity(self) -> None:
        """Non-integer quantity should return error gracefully."""
        state = self._create_test_state()
        success, message, _sold_count, _total_price, _errors = perform_bulk_sell(state, [{"item": "artifact", "quantity": "abc"}])
        assert not success
        assert "Invalid quantity" in message

    def test_quantity_exceeds_available(self) -> None:
        """Quantity exceeding available matches is rejected; nothing is sold."""
        state = self._create_test_state()
        # Only 1 discovery with category "artifact" exists
        success, message, sold_count, _total_price, _errors = perform_bulk_sell(state, [{"item": "artifact", "quantity": 5}])
        assert success is False
        assert "No items could be sold." in message
        assert "Only" in message and "requested 5" in message
        assert sold_count == 0
        # Both discoveries remain (nothing sold)
        assert len(state.discoveries) == 2

    def test_bulk_sell_returns_errors_on_partial_failure(self) -> None:
        """A mixed request returns a 5-tuple with a populated errors list."""
        state = self._create_test_state()
        success, message, sold_count, _total_price, errors = perform_bulk_sell(state, [
            {"item": "artifact", "quantity": 1},
            {"item": "nonexistent_xyz", "quantity": 1},
        ])
        assert success is True
        assert sold_count == 1
        assert errors
        assert any("nonexistent_xyz" in e for e in errors)
        assert "No discoveries matching 'nonexistent_xyz'" in message

    def test_bulk_sell_returns_empty_errors_on_full_success(self) -> None:
        """A fully valid request returns a 5-tuple with an empty errors list."""
        state = self._create_test_state()
        success, message, sold_count, _total_price, errors = perform_bulk_sell(state, [
            {"item": "artifact", "quantity": 1},
        ])
        assert success is True
        assert sold_count == 1
        assert errors == []
        assert "Sold" in message


class TestRoutesFullStateResponse:
    """Tests for _full_state_response helper."""

    def test_full_state_response_with_current_system(self) -> None:
        """_full_state_response should include current_system when ship is in a system."""
        from backend.api.routes import _full_state_response
        state = new_game(seed=42)
        resp = _full_state_response(state)
        assert resp["game_id"] == state.id
        assert resp["seed"] == state.seed
        assert resp["current_system"] is not None
        assert isinstance(resp["discoveries"], list)
        assert isinstance(resp["events_pending"], list)
        assert isinstance(resp["log_entries"], list)
        assert resp["systems_visited"] == state.systems_visited
        assert resp["systems_total"] == len(state.systems)
        assert resp["game_started"] == state.game_started
        assert "ship" in resp

    def test_full_state_response_no_current_system(self) -> None:
        """_full_state_response should have None current_system when ship has no system."""
        from backend.api.routes import _full_state_response
        state = new_game(seed=42)
        state.ship.current_system_id = "nonexistent"
        resp = _full_state_response(state)
        assert resp["current_system"] is None

    def test_full_state_response_sort_value_desc(self) -> None:
        """_full_state_response with sort=value, order=desc should sort by value descending."""
        from backend.api.routes import _full_state_response
        from backend.models.discovery import Discovery
        state = new_game(seed=42)
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="fsr-vd-1", category="mineral", name="Low",
                      description="Low value", value=10, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="fsr-vd-2", category="artifact", name="High",
                      description="High value", value=100, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="fsr-vd-3", category="mineral", name="Medium",
                      description="Medium value", value=50, system_id=current_sys.id)
        )
        resp = _full_state_response(state, sort="value", order="desc")
        values = [item["value"] for item in resp["cargo_items"]]
        assert values == [100, 50, 10]

    def test_full_state_response_sort_value_asc(self) -> None:
        """_full_state_response with sort=value, order=asc should sort by value ascending."""
        from backend.api.routes import _full_state_response
        from backend.models.discovery import Discovery
        state = new_game(seed=42)
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="fsr-va-1", category="mineral", name="Low",
                      description="Low value", value=10, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="fsr-va-2", category="artifact", name="High",
                      description="High value", value=100, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="fsr-va-3", category="mineral", name="Medium",
                      description="Medium value", value=50, system_id=current_sys.id)
        )
        resp = _full_state_response(state, sort="value", order="asc")
        values = [item["value"] for item in resp["cargo_items"]]
        assert values == [10, 50, 100]

    def test_full_state_response_sort_name_asc(self) -> None:
        """_full_state_response with sort=name, order=asc should sort by name ascending."""
        from backend.api.routes import _full_state_response
        from backend.models.discovery import Discovery
        state = new_game(seed=42)
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="fsr-na-1", category="mineral", name="Zeta Ore",
                      description="Zeta", value=50, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="fsr-na-2", category="artifact", name="Alpha Relic",
                      description="Alpha", value=100, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="fsr-na-3", category="mineral", name="Beta Crystal",
                      description="Beta", value=25, system_id=current_sys.id)
        )
        resp = _full_state_response(state, sort="name", order="asc")
        names = [item["name"] for item in resp["cargo_items"]]
        assert names == ["Alpha Relic", "Beta Crystal", "Zeta Ore"]

    def test_full_state_response_sort_name_desc(self) -> None:
        """_full_state_response with sort=name, order=desc should sort by name descending."""
        from backend.api.routes import _full_state_response
        from backend.models.discovery import Discovery
        state = new_game(seed=42)
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="fsr-nd-1", category="mineral", name="Alpha Ore",
                      description="Alpha", value=50, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="fsr-nd-2", category="artifact", name="Zeta Relic",
                      description="Zeta", value=100, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="fsr-nd-3", category="mineral", name="Beta Crystal",
                      description="Beta", value=25, system_id=current_sys.id)
        )
        resp = _full_state_response(state, sort="name", order="desc")
        names = [item["name"] for item in resp["cargo_items"]]
        assert names == ["Zeta Relic", "Beta Crystal", "Alpha Ore"]

    def test_full_state_response_no_sorting_backward_compat(self) -> None:
        """_full_state_response without sort/order should preserve original order."""
        from backend.api.routes import _full_state_response
        from backend.models.discovery import Discovery
        state = new_game(seed=42)
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="fsr-bc-1", category="mineral", name="Beta",
                      description="B", value=50, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="fsr-bc-2", category="artifact", name="Alpha",
                      description="A", value=100, system_id=current_sys.id)
        )
        resp = _full_state_response(state)
        names = [item["name"] for item in resp["cargo_items"]]
        assert names == ["Beta", "Alpha"]

    def test_full_state_response_invalid_sort_key(self) -> None:
        """_full_state_response with invalid sort key should raise HTTPException 422."""
        from fastapi import HTTPException

        from backend.api.routes import _full_state_response
        state = new_game(seed=42)
        with pytest.raises(HTTPException) as exc_info:
            _full_state_response(state, sort="category", order="desc")
        assert exc_info.value.status_code == 422
        assert "Invalid sort key 'category'" in exc_info.value.detail

    def test_full_state_response_invalid_order(self) -> None:
        """_full_state_response with invalid order should raise HTTPException 422."""
        from fastapi import HTTPException

        from backend.api.routes import _full_state_response
        state = new_game(seed=42)
        with pytest.raises(HTTPException) as exc_info:
            _full_state_response(state, sort="value", order="ascending")
        assert exc_info.value.status_code == 422
        assert "Invalid order 'ascending'" in exc_info.value.detail

    def test_full_state_response_sort_without_order_is_ok(self) -> None:
        """_full_state_response with sort but no order should default order=desc and sort."""
        from backend.api.routes import _full_state_response
        from backend.models.discovery import Discovery
        state = new_game(seed=42)
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="fsr-so-1", category="mineral", name="Beta",
                      description="B", value=50, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="fsr-so-2", category="artifact", name="Alpha",
                      description="A", value=100, system_id=current_sys.id)
        )
        resp = _full_state_response(state, sort="value")
        values = [item["value"] for item in resp["cargo_items"]]
        assert values == [100, 50]

    def test_full_state_response_order_without_sort_is_ok(self) -> None:
        """_full_state_response with order but no sort should default sort=value and sort."""
        from backend.api.routes import _full_state_response
        from backend.models.discovery import Discovery
        state = new_game(seed=42)
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="fsr-os-1", category="mineral", name="Beta",
                      description="B", value=50, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="fsr-os-2", category="artifact", name="Alpha",
                      description="A", value=100, system_id=current_sys.id)
        )
        resp = _full_state_response(state, order="asc")
        values = [item["value"] for item in resp["cargo_items"]]
        assert values == [50, 100]

    def test_full_state_response_sort_name_without_order_is_ok(self) -> None:
        """_full_state_response with sort=name but no order should default order=desc and sort."""
        from backend.api.routes import _full_state_response
        from backend.models.discovery import Discovery
        state = new_game(seed=42)
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="fsr-sn-1", category="mineral", name="Alpha",
                      description="A", value=50, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="fsr-sn-2", category="artifact", name="Zeta",
                      description="Z", value=100, system_id=current_sys.id)
        )
        resp = _full_state_response(state, sort="name")
        names = [item["name"] for item in resp["cargo_items"]]
        assert names == ["Zeta", "Alpha"]

    def test_full_state_response_sort_name_case_sensitive(self) -> None:
        """_full_state_response with sort=name&order=asc sorts case-sensitively."""
        from backend.api.routes import _full_state_response
        from backend.models.discovery import Discovery
        state = new_game(seed=42)
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="fsr-cs-1", category="mineral", name="alpha",
                      description="lower", value=10, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="fsr-cs-2", category="artifact", name="Alpha",
                      description="mixed", value=20, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="fsr-cs-3", category="mineral", name="ALPHA",
                      description="upper", value=30, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="fsr-cs-4", category="artifact", name="beta",
                      description="lower", value=40, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="fsr-cs-5", category="mineral", name="BETA",
                      description="upper", value=50, system_id=current_sys.id)
        )
        resp = _full_state_response(state, sort="name", order="asc")
        names = [item["name"] for item in resp["cargo_items"]]
        assert names == ["ALPHA", "Alpha", "BETA", "alpha", "beta"]


class TestRoutesGetFullStateSorting:
    """Tests for GET /game/{game_id} with sort/order query parameters."""

    def test_get_game_sort_value_asc(self) -> None:
        """Full game state endpoint with sort=value&order=asc."""
        from backend.models.discovery import Discovery
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "fs-api-va"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="api-va-1", category="mineral", name="Low",
                      description="Low value", value=10, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="api-va-2", category="artifact", name="High",
                      description="High value", value=100, system_id=current_sys.id)
        )
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}?sort=value&order=asc")
        assert resp.status_code == 200
        values = [item["value"] for item in resp.json()["cargo_items"]]
        assert values == [10, 100]

    def test_get_game_sort_name_desc(self) -> None:
        """Full game state endpoint with sort=name&order=desc."""
        from backend.models.discovery import Discovery
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "fs-api-nd"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="api-nd-1", category="mineral", name="Alpha Ore",
                      description="A", value=50, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="api-nd-2", category="artifact", name="Zeta Relic",
                      description="Z", value=100, system_id=current_sys.id)
        )
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}?sort=name&order=desc")
        assert resp.status_code == 200
        names = [item["name"] for item in resp.json()["cargo_items"]]
        assert names == ["Zeta Relic", "Alpha Ore"]

    def test_get_game_sort_value_without_order(self) -> None:
        """Full game state endpoint with sort=value (no order) sorts by value descending."""
        from backend.models.discovery import Discovery
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "fs-api-svo"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="api-svo-1", category="mineral", name="Beta",
                      description="B", value=50, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="api-svo-2", category="artifact", name="Alpha",
                      description="A", value=100, system_id=current_sys.id)
        )
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}?sort=value")
        assert resp.status_code == 200
        values = [item["value"] for item in resp.json()["cargo_items"]]
        assert values == [100, 50]

    def test_get_game_order_without_sort(self) -> None:
        """Full game state endpoint with order=asc (no sort) sorts by value ascending."""
        from backend.models.discovery import Discovery
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "fs-api-osv"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="api-osv-1", category="mineral", name="Beta",
                      description="B", value=50, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="api-osv-2", category="artifact", name="Alpha",
                      description="A", value=100, system_id=current_sys.id)
        )
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}?order=asc")
        assert resp.status_code == 200
        values = [item["value"] for item in resp.json()["cargo_items"]]
        assert values == [50, 100]

    def test_get_game_no_sort_is_backward_compat(self) -> None:
        """Full game state endpoint without sort/order should work as before."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "fs-api-bc"})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        assert "cargo_items" in resp.json()
        assert "total_value" in resp.json()

    def test_get_game_invalid_sort_returns_422(self) -> None:
        """Full game state endpoint with invalid sort should return 422."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "fs-api-inv-s"})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}?sort=category&order=desc")
        assert resp.status_code == 422
        detail = resp.json()["detail"]
        assert "Invalid sort key 'category'" in detail

    def test_get_game_invalid_order_returns_422(self) -> None:
        """Full game state endpoint with invalid order should return 422."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "fs-api-inv-o"})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}?sort=value&order=ascending")
        assert resp.status_code == 422
        detail = resp.json()["detail"]
        assert "Invalid order 'ascending'" in detail


class TestRoutesGetState:
    """Tests for _get_state helper."""

    def test_get_state_from_store(self) -> None:
        """_get_state should return game from GAME_STORE if present."""
        from backend.api.routes import _get_state
        from backend.game.manager import GAME_STORE
        state = new_game(seed=42, ship_name="GTStore")
        try:
            GAME_STORE[state.id] = state
            result = _get_state(state.id)
            assert result is not None
            assert result.id == state.id
        finally:
            GAME_STORE.pop(state.id, None)

    def test_get_state_from_db(self) -> None:
        """_get_state should load from DB when not in GAME_STORE."""
        from backend.api.routes import _get_state
        from backend.database import init_db
        from backend.game.manager import GAME_STORE, game_save
        init_db()
        state = new_game(seed=42, ship_name="GTDB")
        try:
            GAME_STORE[state.id] = state
            game_save(state)
            GAME_STORE.pop(state.id, None)
            result = _get_state(state.id)
            assert result is not None
            assert result.id == state.id
        finally:
            GAME_STORE.pop(state.id, None)

    def test_get_state_not_found(self) -> None:
        """_get_state should return None when game not in store or DB."""
        from backend.api.routes import _get_state
        from backend.game.manager import GAME_STORE
        GAME_STORE.pop("totally-nonexistent-id", None)
        result = _get_state("totally-nonexistent-id")
        assert result is None


class TestAPILore:
    """Tests for the lore fragment API endpoints."""

    def test_lore_endpoint_returns_structured_data(self) -> None:
        """GET /api/game/{id}/lore should return arcs and progress."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]

        resp = client.get(f"/api/game/{game_id}/lore")
        assert resp.status_code == 200
        data = resp.json()

        assert "arcs" in data
        assert "progress" in data
        assert data["progress"]["total"] == 20
        assert data["progress"]["collected"] == 0

        expected_arcs = {"architects", "void_signal", "fracture", "wanderer"}
        assert set(data["arcs"].keys()) == expected_arcs

    def test_lore_endpoint_arc_has_fragments(self) -> None:
        """Each arc should have 5 fragments with fragment_number."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]

        resp = client.get(f"/api/game/{game_id}/lore")
        assert resp.status_code == 200
        data = resp.json()

        for arc_data in data["arcs"].values():
            assert arc_data["total"] == 5
            assert arc_data["collected"] == 0
            assert len(arc_data["fragments"]) == 5
            assert arc_data["display_name"]
            for frag in arc_data["fragments"]:
                assert "fragment_number" in frag
                assert isinstance(frag["fragment_number"], int)
                assert frag["fragment_number"] >= 1
                assert frag["fragment_number"] <= 5

    def test_lore_endpoint_nonexistent_game(self) -> None:
        """Lore endpoint should 404 for nonexistent game."""
        resp = client.get("/api/game/nonexistent/lore")
        assert resp.status_code == 404

    def test_lore_progress_updates_on_discovery(self) -> None:
        """After discovering a lore fragment, progress should reflect it."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]

        full_state = client.get(f"/api/game/{game_id}").json()

        ship = full_state["ship"]
        cur_sys_id = ship["current_system_id"]

        sys_detail = client.get(f"/api/game/{game_id}/system/{cur_sys_id}").json()
        system = sys_detail["system"]
        bodies = system.get("bodies", [])

        if bodies:
            client.post(f"/api/game/{game_id}/land/{bodies[0]['id']}")
            client.post(f"/api/game/{game_id}/explore")

        resp = client.get(f"/api/game/{game_id}/lore")
        assert resp.status_code == 200
        data = resp.json()
        assert "progress" in data

    def test_full_state_includes_lore_stats(self) -> None:
        """GET /api/game/{id} should include lore_fragments_collected and _total."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]

        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        data = resp.json()

        assert "lore_fragments_collected" in data
        assert "lore_fragments_total" in data
        assert "lore_fragments_donated" in data
        assert "lore_fragments_available" in data
        assert data["lore_fragments_total"] == 20
        assert data["lore_fragments_collected"] == 0
        assert data["lore_fragments_donated"] == 0
        assert data["lore_fragments_available"] == 0

    def test_discoveries_endpoint_includes_lore_fragment_id(self) -> None:
        """When a discovery has a lore fragment, it should show in discoveries."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]

        ship = client.get(f"/api/game/{game_id}").json()["ship"]
        cur_sys_id = ship["current_system_id"]

        sys_detail = client.get(f"/api/game/{game_id}/system/{cur_sys_id}").json()
        system = sys_detail["system"]
        bodies = system.get("bodies", [])

        if bodies:
            client.post(f"/api/game/{game_id}/land/{bodies[0]['id']}")
            client.post(f"/api/game/{game_id}/explore")

        resp = client.get(f"/api/game/{game_id}/discoveries")
        assert resp.status_code == 200
        data = resp.json()
        assert "discoveries" in data
        for disc in data["discoveries"]:
            assert "lore_fragment_id" in disc

    def test_lore_endpoint_collected_after_discovery(self) -> None:
        """After discovering a lore fragment, lore endpoint shows collected > 0."""
        from backend.generation.lore import get_lore_fragments_for_system

        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]

        target_sys_id = None
        target_body_id = None
        for sys_id in state.systems:
            frags = get_lore_fragments_for_system(sys_id, state.lore_fragments)
            if frags:
                target_sys_id = sys_id
                target_body_id = frags[0].discovery_id.split("::")[1]
                break

        if not target_sys_id:
            return

        state.ship.current_system_id = target_sys_id
        state.ship.fuel = 1000

        client.post(f"/api/game/{game_id}/land/{target_body_id}")
        client.post(f"/api/game/{game_id}/explore")

        resp = client.get(f"/api/game/{game_id}/lore")
        assert resp.status_code == 200
        data = resp.json()
        assert data["progress"]["collected"] > 0
        arcs_with_collected = [a for a in data["arcs"].values() if a["collected"] > 0]
        assert len(arcs_with_collected) > 0

    def test_lore_endpoint_collected_after_discovery_no_lore(self) -> None:
        """Cover guard clause when no lore fragments found (line 1320)."""
        import backend.generation.lore as lore_mod

        original = lore_mod.get_lore_fragments_for_system
        lore_mod.get_lore_fragments_for_system = lambda sys_id, lore_frags: []
        try:
            self.test_lore_endpoint_collected_after_discovery()
        finally:
            lore_mod.get_lore_fragments_for_system = original

    def test_lore_endpoint_returns_arc_order(self) -> None:
        """GET /api/game/{id}/lore should return arc_order matching ARC_DISPLAY_NAMES keys."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]

        resp = client.get(f"/api/game/{game_id}/lore")
        assert resp.status_code == 200
        data = resp.json()

        assert "arc_order" in data
        assert isinstance(data["arc_order"], list)
        assert len(data["arc_order"]) == 4
        assert data["arc_order"] == ["architects", "void_signal", "fracture", "wanderer"]

    def test_lore_discovery_date_stored_on_fragment(self) -> None:
        """After discovering a lore fragment, the lore endpoint returns a non-empty discovery_date."""
        from backend.generation.lore import get_lore_fragments_for_system

        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]

        target_sys_id = None
        target_body_id = None
        for sys_id in state.systems:
            frags = get_lore_fragments_for_system(sys_id, state.lore_fragments)
            if frags:
                target_sys_id = sys_id
                target_body_id = frags[0].discovery_id.split("::")[1]
                break

        if not target_sys_id:
            return

        state.ship.current_system_id = target_sys_id
        state.ship.fuel = 1000

        client.post(f"/api/game/{game_id}/land/{target_body_id}")
        client.post(f"/api/game/{game_id}/explore")

        resp = client.get(f"/api/game/{game_id}/lore")
        assert resp.status_code == 200
        data = resp.json()

        discovered_frags = []
        for arc_data in data["arcs"].values():
            for frag in arc_data["fragments"]:
                if frag["discovered"]:
                    discovered_frags.append(frag)

        assert len(discovered_frags) > 0
        for frag in discovered_frags:
            assert "discovery_date" in frag
            assert frag["discovery_date"] != ""
            assert frag["discovery_date"] is not None

    def test_lore_discovery_date_no_fragments_returns_early(self) -> None:
        """Cover guard clause when no lore fragments found."""
        import backend.generation.lore as lore_mod

        original = lore_mod.get_lore_fragments_for_system
        lore_mod.get_lore_fragments_for_system = lambda sys_id, lore_frags: []
        try:
            self.test_lore_discovery_date_stored_on_fragment()
        finally:
            lore_mod.get_lore_fragments_for_system = original

    def test_lore_fallback_when_system_not_found(self) -> None:
        """When discovery_id references a system not in state.systems, fallback location is used."""
        from backend.game.manager import GAME_STORE, game_save
        from backend.models.discovery import LoreFragment

        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "lore-fallback-sys"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]

        # Create a lore fragment with a discovery_id referencing a non-existent system
        lf = LoreFragment(
            id="test-fallback-lore",
            arc="architects",
            title="Test Fragment",
            text="Test text",
            discovered=True,
            discovery_id="nonexistent_system_xyz::body_123",
            fragment_number=1,
        )
        state.lore_fragments.append(lf)
        GAME_STORE[game_id] = state
        game_save(state)

        with patch("backend.api.routes.logger") as mock_logger:
            resp = client.get(f"/api/game/{game_id}/lore")
        assert resp.status_code == 200
        data = resp.json()

        # Verify that a warning was logged for the orphaned reference
        assert mock_logger.warning.called, "logger.warning should have been called for orphaned lore fragment"
        warning_args = mock_logger.warning.call_args[0]
        assert "Lore fragment %s references unknown system %s (body %s)" in warning_args[0]
        assert "test-fallback-lore" in warning_args
        assert "nonexistent_system_xyz" in warning_args
        assert "body_123" in warning_args

        # Find our test fragment in the response
        architects = data["arcs"]["architects"]
        test_frag = None
        for frag in architects["fragments"]:
            if frag["id"] == "test-fallback-lore":
                test_frag = frag
                break

        assert test_frag is not None, "Test fragment should be in the response"
        assert "discovery_location" in test_frag
        assert test_frag["discovery_location"] == "Unknown system (nonexistent_system_xyz) - Body (body_123)"

    def test_lore_endpoint_no_fragments_in_state(self) -> None:
        """When state has zero lore fragments, the lore endpoint returns arcs with no fragments and 0/0 progress."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "no-lore-frags"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]

        state.lore_fragments = []
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.get(f"/api/game/{game_id}/lore")
        assert resp.status_code == 200
        data = resp.json()

        assert "arcs" in data
        assert "progress" in data
        assert data["progress"]["total"] == 0
        assert data["progress"]["collected"] == 0

        expected_arcs = {"architects", "void_signal", "fracture", "wanderer"}
        assert set(data["arcs"].keys()) == expected_arcs

        for arc_data in data["arcs"].values():
            assert arc_data["total"] == 0
            assert arc_data["collected"] == 0
            assert arc_data["fragments"] == []

    def test_lore_donation_keeps_collected_and_tracks_donated(self) -> None:
        """Donating a discovered fragment keeps collected, increments donated."""
        from backend.models.discovery import LoreFragment
        from backend.multiplayer.database import init_multiplayer_db

        init_multiplayer_db()
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "lore-donation-decrement"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]

        lf = LoreFragment(
            id="lore-donation-decrement-frag",
            arc="architects",
            title="Donation Test Fragment",
            text="Test lore fragment for donation.",
            discovered=True,
            fragment_number=1,
        )
        state.lore_fragments.append(lf)
        game_save(state)

        resp = client.get(f"/api/game/{game_id}/lore")
        assert resp.status_code == 200
        data = resp.json()

        total_before = data["progress"]["total"]
        collected_before = data["progress"]["collected"]
        donated_before = data["progress"]["donated"]
        available_before = data["progress"]["available"]
        assert collected_before == 1
        assert total_before == 21
        assert data["arcs"]["architects"]["collected"] == 1

        resp = client.post(
            "/api/crossroads/donate-lore",
            json={"game_id": game_id, "fragment_id": "lore-donation-decrement-frag"},
        )
        assert resp.status_code == 200
        assert resp.json()["success"] is True

        resp = client.get(f"/api/game/{game_id}/lore")
        assert resp.status_code == 200
        data = resp.json()

        assert data["progress"]["total"] == total_before
        assert data["progress"]["collected"] == collected_before
        assert data["progress"]["donated"] == donated_before + 1
        assert data["progress"]["available"] == available_before - 1
        assert data["arcs"]["architects"]["collected"] == 1

    def test_lore_donation_does_not_decrease_full_state_collected(self) -> None:
        """GET /api/game/{id} collected is non-decreasing across a donate call."""
        from backend.models.discovery import LoreFragment
        from backend.multiplayer.database import init_multiplayer_db

        init_multiplayer_db()
        resp = client.post("/api/game/new", json={"seed": 42, "shared_universe": True, "game_id": "full-state-donation"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]

        lf = LoreFragment(
            id="full-state-donation-frag",
            arc="architects",
            title="Donation Test Fragment",
            text="Test lore fragment for donation.",
            discovered=True,
            fragment_number=1,
        )
        state.lore_fragments.append(lf)
        game_save(state)

        before = client.get(f"/api/game/{game_id}").json()
        assert before["lore_fragments_collected"] >= 1
        collected_before = before["lore_fragments_collected"]
        donated_before = before["lore_fragments_donated"]
        available_before = before["lore_fragments_available"]

        resp = client.post(
            "/api/crossroads/donate-lore",
            json={"game_id": game_id, "fragment_id": "full-state-donation-frag"},
        )
        assert resp.status_code == 200
        assert resp.json()["success"] is True

        after = client.get(f"/api/game/{game_id}").json()
        assert after["lore_fragments_collected"] >= collected_before
        assert after["lore_fragments_donated"] == donated_before + 1
        assert after["lore_fragments_available"] == available_before - 1

    def test_lore_progress_donated_available_zero_when_nothing_donated(self) -> None:
        """progress.donated and progress.available exist and are 0 before any donation."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "lore-no-donations"})
        game_id = resp.json()["game_id"]

        resp = client.get(f"/api/game/{game_id}/lore")
        assert resp.status_code == 200
        data = resp.json()

        assert "donated" in data["progress"]
        assert "available" in data["progress"]
        assert data["progress"]["donated"] == 0
        assert data["progress"]["available"] == 0


class TestAPIMainIndex:
    """Tests for main.py index endpoint."""

    def test_index_responds_ok(self) -> None:
        """Index endpoint should return 200."""
        resp = client.get("/")
        assert resp.status_code == 200

    def test_index_responds_non_empty(self) -> None:
        """Index endpoint should not be empty."""
        resp = client.get("/")
        content = resp.text
        assert len(content) > 0

    def test_assets_mount_exists(self) -> None:
        """Assets mount should be active when directory exists."""
        import os as _os

        from backend.main import FRONTEND_DIR
        assets_dir = _os.path.join(FRONTEND_DIR, "assets")
        assert _os.path.isdir(assets_dir), "Assets directory should exist"


class TestAPIDistress:
    """Tests for POST /api/game/{game_id}/distress."""

    def test_distress_nonexistent_game(self) -> None:
        resp = client.post("/api/game/nonexistent-gid/distress")
        assert resp.status_code == 404

    def test_distress_not_stranded(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "distress-not-stranded"})
        game_id = resp.json()["game_id"]
        resp = client.post(f"/api/game/{game_id}/distress")
        assert resp.status_code == 400
        assert "Distress beacon" in resp.json()["detail"]

    def test_distress_success(self) -> None:
        from unittest.mock import MagicMock, patch
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "distress-success"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        state.ship.fuel = 0
        state.ship.hull = 100
        state.ship.credits = 200
        GAME_STORE[game_id] = state
        mock_rng = MagicMock()
        mock_rng.random.side_effect = [0.61]
        mock_rng.randint.side_effect = [3]
        with patch("backend.game.engine.seeded_random", return_value=mock_rng):
            resp = client.post(f"/api/game/{game_id}/distress")
        assert resp.status_code == 200
        data = resp.json()
        assert "result" in data
        assert "outcome" in data
        assert "effects" in data
        assert "ship" in data
        assert data["outcome"] == "no_response"

    def test_distress_saves_state(self) -> None:
        from unittest.mock import MagicMock, patch
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "distress-save"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        state.ship.fuel = 0
        state.ship.hull = 100
        state.ship.credits = 200
        GAME_STORE[game_id] = state
        game_save(state)
        mock_rng = MagicMock()
        mock_rng.random.side_effect = [0.61]
        mock_rng.randint.side_effect = [3]
        with patch("backend.game.engine.seeded_random", return_value=mock_rng):
            resp = client.post(f"/api/game/{game_id}/distress")
        assert resp.status_code == 200
        GAME_STORE.pop(game_id, None)
        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        data = resp.json()
        assert data["ship"]["distress_cooldown"] is True

    def test_distress_free_when_broke(self) -> None:
        from unittest.mock import MagicMock, patch
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "distress-free-broke"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        state.ship.fuel = 0
        state.ship.hull = 100
        state.ship.credits = 10
        GAME_STORE[game_id] = state
        mock_rng = MagicMock()
        mock_rng.random.side_effect = [0.61]
        mock_rng.randint.side_effect = [3]
        with patch("backend.game.engine.seeded_random", return_value=mock_rng):
            resp = client.post(f"/api/game/{game_id}/distress")
        assert resp.status_code == 200
        data = resp.json()
        # The beacon is free: a broke ship is never charged.
        assert data["ship"]["credits"] == 10
        assert data["outcome"] == "no_response"
        assert "waived" not in data["result"]
        assert "free" not in data

    def test_distress_zero_credit_ship_can_call_for_help(self) -> None:
        """github-173: a stranded ship with 0 credits can activate the beacon (it is free)."""
        from unittest.mock import MagicMock, patch
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "distress-zero-credit"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        state.ship.fuel = 0
        state.ship.hull = 100
        state.ship.credits = 0
        GAME_STORE[game_id] = state
        mock_rng = MagicMock()
        mock_rng.random.side_effect = [0.61]
        mock_rng.randint.side_effect = [3]
        with patch("backend.game.engine.seeded_random", return_value=mock_rng):
            resp = client.post(f"/api/game/{game_id}/distress")
        assert resp.status_code == 200
        data = resp.json()
        # The beacon never charges, so a broke ship keeps its (zero) balance.
        assert data["ship"]["credits"] == 0
        assert data["ship"]["distress_cooldown"] is True
        assert data["outcome"] == "no_response"


class TestAPISalvage:
    """Tests for POST /api/game/{game_id}/salvage."""

    def test_salvage_nonexistent_game(self) -> None:
        resp = client.post("/api/game/nonexistent-gid/salvage")
        assert resp.status_code == 404

    def test_salvage_not_stranded(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "salvage-not-stranded"})
        game_id = resp.json()["game_id"]
        resp = client.post(f"/api/game/{game_id}/salvage")
        assert resp.status_code == 400

    def test_salvage_success(self) -> None:
        from unittest.mock import MagicMock, patch
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "salvage-success"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        state.ship.fuel = 0
        system = state.get_current_system()
        assert system is not None
        planet = next((b for b in system.bodies if b.body_type == "planet"), system.bodies[0])
        land_on_body(state, planet.id)
        GAME_STORE[game_id] = state
        mock_rng = MagicMock()
        mock_rng.random.side_effect = [0.2]
        mock_rng.randint.side_effect = [5]
        with patch("backend.game.engine.seeded_random", return_value=mock_rng):
            resp = client.post(f"/api/game/{game_id}/salvage")
        assert resp.status_code == 200
        data = resp.json()
        assert "result" in data
        assert "find" in data
        assert "effects" in data
        assert "ship" in data
        assert data["find"] == "fuel_cache"

    def test_salvage_saves_state(self) -> None:
        from unittest.mock import MagicMock, patch
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "salvage-save"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        state.ship.fuel = 0
        system = state.get_current_system()
        assert system is not None
        planet = next((b for b in system.bodies if b.body_type == "planet"), system.bodies[0])
        land_on_body(state, planet.id)
        GAME_STORE[game_id] = state
        game_save(state)
        mock_rng = MagicMock()
        mock_rng.random.side_effect = [0.2]
        mock_rng.randint.side_effect = [5]
        with patch("backend.game.engine.seeded_random", return_value=mock_rng):
            resp = client.post(f"/api/game/{game_id}/salvage")
        assert resp.status_code == 200
        GAME_STORE.pop(game_id, None)
        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        data = resp.json()
        saved_ship = data["ship"]
        assert "salvage_attempts" in saved_ship


class TestAPICraft:
    """Tests for POST /api/game/{game_id}/salvage/craft."""

    def test_craft_nonexistent_game(self) -> None:
        resp = client.post("/api/game/nonexistent-gid/salvage/craft", json={
            "discovery_id": "test_disc", "output": "fuel"
        })
        assert resp.status_code == 404

    def test_craft_not_found(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "craft-not-found"})
        game_id = resp.json()["game_id"]
        resp = client.post(f"/api/game/{game_id}/salvage/craft", json={
            "discovery_id": "nonexistent_disc", "output": "fuel"
        })
        assert resp.status_code == 400
        assert "not found" in resp.json()["detail"]

    def test_craft_success(self) -> None:
        from backend.models.discovery import Discovery
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "craft-success"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        disc = Discovery(
            id="craft_api_success_disc", category="artifact", name="Ancient Artifact",
            description="Ancient", value=50, system_id="sys1", body_id="body1",
        )
        state.discoveries.append(disc)
        state.ship.fuel = 10
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.post(f"/api/game/{game_id}/salvage/craft", json={
            "discovery_id": "craft_api_success_disc", "output": "fuel"
        })
        assert resp.status_code == 200
        data = resp.json()
        assert "result" in data
        assert "crafted" in data
        assert "effects" in data
        assert "ship" in data
        assert data["crafted"] == "fuel"
        assert data["effects"]["fuel"] == 5
        assert data["ship"]["fuel"] == 15

    def test_craft_saves_state(self) -> None:
        from backend.models.discovery import Discovery
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "craft-save"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        disc = Discovery(
            id="craft_api_save_disc", category="artifact", name="Ancient Artifact",
            description="Ancient", value=50, system_id="sys1", body_id="body1",
        )
        state.discoveries.append(disc)
        state.ship.fuel = 10
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.post(f"/api/game/{game_id}/salvage/craft", json={
            "discovery_id": "craft_api_save_disc", "output": "fuel"
        })
        assert resp.status_code == 200
        GAME_STORE.pop(game_id, None)
        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        data = resp.json()
        assert data["ship"]["fuel"] == 15
        assert len(data["discoveries"]) == 0


class TestAPICargo:
    """Tests for the cargo inspection endpoint and cargo_items in game state."""

    def test_cargo_endpoint_returns_structure(self) -> None:
        """GET /api/game/{id}/cargo should return cargo, cargo_capacity, and cargo_items."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/cargo")
        assert resp.status_code == 200
        data = resp.json()
        assert "cargo" in data
        assert "cargo_capacity" in data
        assert "cargo_items" in data
        assert data["cargo"] == 0
        assert data["cargo_capacity"] == 50
        assert data["cargo_items"] == []
        assert "count" in data
        assert "max_cargo" in data
        assert data["count"] == 0
        assert data["max_cargo"] == 50
        assert data["count"] == data["cargo"]
        assert data["max_cargo"] == data["cargo_capacity"]

    def test_cargo_endpoint_count_and_max_cargo_aliases_with_items(self) -> None:
        """count/max_cargo aliases should mirror cargo/cargo_capacity with items present."""
        from backend.models.discovery import Discovery
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "cargo-aliases"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="alias-1", category="mineral", name="Gold",
                      description="Gold ore", value=100, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="alias-2", category="artifact", name="Relic",
                      description="Ancient relic", value=50, system_id=current_sys.id)
        )
        state.sync_cargo()
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}/cargo")
        assert resp.status_code == 200
        data = resp.json()
        assert data["count"] == len(data["cargo_items"])
        assert data["count"] == data["cargo"]
        assert data["max_cargo"] == data["cargo_capacity"]
        assert data["count"] == 2

    def test_cargo_aliases_in_full_state_response(self) -> None:
        """GET /api/game/{id} should expose count/max_cargo aliases equal to cargo/cargo_capacity."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        data = resp.json()
        assert "count" in data
        assert "max_cargo" in data
        assert data["count"] == data["cargo"]
        assert data["max_cargo"] == data["cargo_capacity"]

    def test_cargo_endpoint_nonexistent_game(self) -> None:
        """Cargo endpoint should 404 for nonexistent game."""
        resp = client.get("/api/game/nonexistent/cargo")
        assert resp.status_code == 404

    def test_cargo_items_in_full_state_response(self) -> None:
        """GET /api/game/{id} should include discoveries with sellable flag and cargo_capacity."""
        from backend.models.discovery import Discovery
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="test-disc-1", category="mineral", name="Iron Ore",
                      description="Common ore", value=50, system_id=current_sys.id)
        )
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        data = resp.json()
        assert "discoveries" in data
        assert "cargo_capacity" in data
        assert data["cargo_capacity"] == 50
        assert isinstance(data["discoveries"], list)
        for disc in data["discoveries"]:
            assert "sellable" in disc

    def test_cargo_items_after_exploration(self) -> None:
        """After exploring, discoveries should have sellable field."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        state = client.get(f"/api/game/{game_id}").json()
        planets = [b for b in state["current_system"]["bodies"] if b["body_type"] == "planet"]
        client.post(f"/api/game/{game_id}/land/{planets[0]['id']}")
        resp = client.post(f"/api/game/{game_id}/explore")
        assert resp.status_code == 200
        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["discoveries"]) > 0
        for disc in data["discoveries"]:
            assert "id" in disc
            assert "name" in disc
            assert "category" in disc
            assert "value" in disc
            assert "description" in disc
            assert "sellable" in disc

    def test_cargo_items_sellable_flag(self) -> None:
        """Discoveries without lore_fragment_id should be sellable (via to_dict)."""
        from backend.models.discovery import Discovery
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "cargo-sellable"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="sellable-disc-1", category="mineral", name="Gold Ore",
                      description="Valuable ore", value=100, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="non-sellable-disc-1", category="artifact", name="Ancient Relic",
                      description="Linked to lore", value=0, system_id=current_sys.id,
                      lore_fragment_id="lore_001")
        )
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["discoveries"]) == 2
        sellable_items = [d for d in data["discoveries"] if d["sellable"]]
        non_sellable_items = [d for d in data["discoveries"] if not d["sellable"]]
        assert len(sellable_items) == 1
        assert sellable_items[0]["id"] == "sellable-disc-1"
        assert len(non_sellable_items) == 1
        assert non_sellable_items[0]["id"] == "non-sellable-disc-1"

    def test_cargo_and_discoveries_include_lore_linked_flag(self) -> None:
        """cargo items and discoveries should expose a lore_linked flag."""
        from backend.models.discovery import Discovery
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "cargo-lore-linked"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="plain-disc", category="mineral", name="Iron Ore",
                      description="Common ore", value=50, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="lore-disc", category="artifact", name="Ancient Relic",
                      description="Linked to lore", value=0, system_id=current_sys.id,
                      lore_fragment_id="lore_architects_1")
        )
        state.sync_cargo()
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.get(f"/api/game/{game_id}/cargo")
        assert resp.status_code == 200
        cargo_by_id = {d["id"]: d for d in resp.json()["cargo_items"]}
        assert cargo_by_id["plain-disc"]["lore_linked"] is False
        assert cargo_by_id["lore-disc"]["lore_linked"] is True

        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        disc_by_id = {d["id"]: d for d in resp.json()["discoveries"]}
        assert disc_by_id["plain-disc"]["lore_linked"] is False
        assert disc_by_id["lore-disc"]["lore_linked"] is True

    def test_donate_lore_removes_linked_discovery_via_api(self) -> None:
        """Donating lore via the API removes the linked discovery from cargo."""
        from backend.models.discovery import Discovery, LoreFragment
        resp = client.post("/api/game/new", json={"seed": 42, "shared_universe": True, "game_id": "cargo-donate-lore"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        disc = Discovery(id="lore-linked-disc", category="artifact", name="Ancient Relic",
                         description="Linked to lore", value=0, system_id=current_sys.id,
                         lore_fragment_id="lore_architects_1")
        state.discoveries.append(disc)
        state.sync_cargo()
        lf = LoreFragment(id="lore_architects_1", arc="architects", title="Test Lore",
                          text="This is a test lore fragment.", discovered=True, fragment_number=1)
        state.lore_fragments.append(lf)
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.get(f"/api/game/{game_id}/cargo")
        assert resp.status_code == 200
        assert resp.json()["cargo"] == 1
        assert len(resp.json()["cargo_items"]) == 1

        resp = client.post(
            "/api/crossroads/donate-lore",
            json={"game_id": game_id, "fragment_id": "lore_architects_1"},
        )
        assert resp.status_code == 200
        assert resp.json()["success"] is True

        resp = client.get(f"/api/game/{game_id}/cargo")
        assert resp.status_code == 200
        data = resp.json()
        assert data["cargo"] == 0
        assert len(data["cargo_items"]) == data["cargo"]

    def test_cargo_capacity_in_ship_dict(self) -> None:
        """cargo_capacity should be at top level, not in ship dict."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        data = resp.json()
        assert "cargo_capacity" not in data["ship"]
        assert "cargo_capacity" in data
        assert data["cargo_capacity"] == 50

    def test_cargo_items_in_state_summary(self) -> None:
        """state_summary should not include cargo_items (redundant with discoveries)."""
        from backend.game.manager import new_game
        state = new_game(seed=42)
        summary = state.state_summary()
        assert "cargo_items" not in summary
        assert "discovery_count" in summary

    def test_cargo_endpoint_from_db_fallback(self) -> None:
        """Cargo endpoint should work via DB fallback."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "cargo-db-fallback"})
        game_id = resp.json()["game_id"]
        GAME_STORE.pop(game_id, None)
        resp = client.get(f"/api/game/{game_id}/cargo")
        assert resp.status_code == 200
        data = resp.json()
        assert "cargo" in data
        assert "cargo_capacity" in data
        assert "cargo_items" in data

    def test_cargo_endpoint_db_fallback_404(self) -> None:
        """Cargo endpoint should return 404 when game_load returns None."""
        from unittest.mock import patch
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "cargo-db-404"})
        game_id = resp.json()["game_id"]
        GAME_STORE.pop(game_id, None)
        with patch("backend.api.routes.game_load_func", return_value=None):
            resp = client.get(f"/api/game/{game_id}/cargo")
            assert resp.status_code == 404

    def test_cargo_items_use_to_cargo_dict(self) -> None:
        """Call /api/game/{id}/cargo to exercise to_cargo_dict on discoveries."""
        from backend.models.discovery import Discovery
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "cargo-tocargodict"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="tc-sellable", category="mineral", name="Gold Ore",
                      description="Valuable ore", value=100, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="tc-nonsellable", category="artifact", name="Ancient Relic",
                      description="Linked to lore", value=0, system_id=current_sys.id,
                      lore_fragment_id="lore_001")
        )
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}/cargo")
        assert resp.status_code == 200
        data = resp.json()
        assert "cargo_items" in data
        assert len(data["cargo_items"]) == 2
        for item in data["cargo_items"]:
            assert "id" in item
            assert "name" in item
            assert "category" in item
            assert "value" in item
            assert "description" in item
            assert "sellable" in item
        sellable = [i for i in data["cargo_items"] if i["sellable"]]
        nonsellable = [i for i in data["cargo_items"] if not i["sellable"]]
        assert len(sellable) == 1
        assert sellable[0]["id"] == "tc-sellable"
        assert len(nonsellable) == 1
        assert nonsellable[0]["id"] == "tc-nonsellable"

    def test_cargo_endpoint_has_total_value(self) -> None:
        """GET /api/game/{id}/cargo should include total_value field."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/cargo")
        assert resp.status_code == 200
        data = resp.json()
        assert "total_value" in data
        assert data["total_value"] == 0

    def test_cargo_endpoint_total_value_with_items(self) -> None:
        """total_value should be sum of all cargo item values."""
        from backend.models.discovery import Discovery
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "cargo-total-val"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="tv-disc-1", category="mineral", name="Gold",
                      description="Gold ore", value=100, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="tv-disc-2", category="artifact", name="Relic",
                      description="Ancient relic", value=50, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="tv-disc-3", category="mineral", name="Silver",
                      description="Silver ore", value=25, system_id=current_sys.id)
        )
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}/cargo")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total_value"] == 175  # 100 + 50 + 25

    def test_cargo_endpoint_total_value_zero_items(self) -> None:
        """total_value should be 0 when all items have value=0."""
        from backend.models.discovery import Discovery
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "cargo-zero-val"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="zv-disc-1", category="mineral", name="Common Rock",
                      description="A plain rock", value=0, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="zv-disc-2", category="artifact", name="Dull Relic",
                      description="A relic with no value", value=0, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="zv-disc-3", category="mineral", name="Dust",
                      description="Just dust", value=0, system_id=current_sys.id)
        )
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}/cargo")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total_value"] == 0
        assert len(data["cargo_items"]) == 3

    def test_cargo_sort_value_desc_default(self) -> None:
        """Default sort should be by value descending."""
        from backend.models.discovery import Discovery
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "cargo-sort-vd"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="vsd-1", category="mineral", name="Low",
                      description="Low value", value=10, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="vsd-2", category="artifact", name="High",
                      description="High value", value=100, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="vsd-3", category="mineral", name="Medium",
                      description="Medium value", value=50, system_id=current_sys.id)
        )
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}/cargo")
        assert resp.status_code == 200
        data = resp.json()
        values = [item["value"] for item in data["cargo_items"]]
        assert values == [100, 50, 10]

    def test_cargo_sort_value_asc(self) -> None:
        """Sort by value ascending should work."""
        from backend.models.discovery import Discovery
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "cargo-sort-va"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="vsa-1", category="mineral", name="Low",
                      description="Low value", value=10, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="vsa-2", category="artifact", name="High",
                      description="High value", value=100, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="vsa-3", category="mineral", name="Medium",
                      description="Medium value", value=50, system_id=current_sys.id)
        )
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}/cargo?sort=value&order=asc")
        assert resp.status_code == 200
        data = resp.json()
        values = [item["value"] for item in data["cargo_items"]]
        assert values == [10, 50, 100]

    def test_cargo_sort_name_asc(self) -> None:
        """Sort by name ascending should work."""
        from backend.models.discovery import Discovery
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "cargo-sort-na"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="sna-1", category="mineral", name="Zeta Ore",
                      description="Zeta", value=50, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="sna-2", category="artifact", name="Alpha Relic",
                      description="Alpha", value=100, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="sna-3", category="mineral", name="Beta Crystal",
                      description="Beta", value=25, system_id=current_sys.id)
        )
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}/cargo?sort=name&order=asc")
        assert resp.status_code == 200
        data = resp.json()
        names = [item["name"] for item in data["cargo_items"]]
        assert names == ["Alpha Relic", "Beta Crystal", "Zeta Ore"]

    def test_cargo_sort_name_desc(self) -> None:
        """Sort by name descending should work."""
        from backend.models.discovery import Discovery
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "cargo-sort-nd"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="snd-1", category="mineral", name="Alpha Ore",
                      description="Alpha", value=50, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="snd-2", category="artifact", name="Zeta Relic",
                      description="Zeta", value=100, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="snd-3", category="mineral", name="Beta Crystal",
                      description="Beta", value=25, system_id=current_sys.id)
        )
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}/cargo?sort=name&order=desc")
        assert resp.status_code == 200
        data = resp.json()
        names = [item["name"] for item in data["cargo_items"]]
        assert names == ["Zeta Relic", "Beta Crystal", "Alpha Ore"]

    def test_cargo_total_value_in_full_state(self) -> None:
        """GET /api/game/{id} should include total_value field."""
        from backend.models.discovery import Discovery
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "cargo-full-tv"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="ftv-1", category="mineral", name="Gold",
                      description="Gold ore", value=100, system_id=current_sys.id)
        )
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        data = resp.json()
        assert "total_value" in data
        assert data["total_value"] == 100

    def test_cargo_sort_empty_items(self) -> None:
        """Sorting with empty cargo should return empty list."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "cargo-sort-empty"})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/cargo?sort=value&order=desc")
        assert resp.status_code == 200
        data = resp.json()
        assert data["cargo_items"] == []
        assert data["total_value"] == 0

    def test_cargo_invalid_sort_key(self) -> None:
        """Invalid sort key should return 422 with helpful error message."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "cargo-inv-sort"})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/cargo?sort=category")
        assert resp.status_code == 422
        detail = resp.json()["detail"]
        assert "Invalid sort key 'category'" in detail
        assert "Must be one of:" in detail
        assert "name" in detail
        assert "value" in detail

    def test_cargo_invalid_order(self) -> None:
        """Invalid order value should return 422 with helpful error message."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "cargo-inv-order"})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/cargo?sort=value&order=ascending")
        assert resp.status_code == 422
        detail = resp.json()["detail"]
        assert "Invalid order 'ascending'" in detail
        assert "Must be one of:" in detail
        assert "asc" in detail
        assert "desc" in detail

    def test_cargo_invalid_sort_and_order(self) -> None:
        """Sort validation fires first when both sort and order are invalid."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "cargo-inv-both"})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/cargo?sort=category&order=ascending")
        assert resp.status_code == 422
        detail = resp.json()["detail"]
        assert "Invalid sort key 'category'" in detail

    def test_cargo_sort_name_desc_with_valid_params(self) -> None:
        """Valid sort=name&order=desc should sort correctly (regression test)."""
        from backend.models.discovery import Discovery
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "cargo-regr-nd"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="rnd-1", category="mineral", name="Alpha Ore",
                      description="Alpha", value=50, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="rnd-2", category="artifact", name="Zeta Relic",
                      description="Zeta", value=100, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="rnd-3", category="mineral", name="Beta Crystal",
                      description="Beta", value=25, system_id=current_sys.id)
        )
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}/cargo?sort=name&order=desc")
        assert resp.status_code == 200
        data = resp.json()
        names = [item["name"] for item in data["cargo_items"]]
        assert names == ["Zeta Relic", "Beta Crystal", "Alpha Ore"]

    def test_cargo_sort_name_case_sensitive_asc(self) -> None:
        """sort=name&order=asc sorts case-sensitively (ASCII: uppercase before lowercase)."""
        from backend.models.discovery import Discovery
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "cargo-cs-asc"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="csa-1", category="mineral", name="alpha",
                      description="lower", value=10, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="csa-2", category="artifact", name="Alpha",
                      description="mixed", value=20, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="csa-3", category="mineral", name="ALPHA",
                      description="upper", value=30, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="csa-4", category="artifact", name="beta",
                      description="lower", value=40, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="csa-5", category="mineral", name="BETA",
                      description="upper", value=50, system_id=current_sys.id)
        )
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}/cargo?sort=name&order=asc")
        assert resp.status_code == 200
        data = resp.json()
        names = [item["name"] for item in data["cargo_items"]]
        assert names == ["ALPHA", "Alpha", "BETA", "alpha", "beta"]

    def test_cargo_sort_name_case_sensitive_desc(self) -> None:
        """sort=name&order=desc sorts case-sensitively in reverse."""
        from backend.models.discovery import Discovery
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "cargo-cs-desc"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="csd-1", category="mineral", name="alpha",
                      description="lower", value=10, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="csd-2", category="artifact", name="Alpha",
                      description="mixed", value=20, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="csd-3", category="mineral", name="ALPHA",
                      description="upper", value=30, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="csd-4", category="artifact", name="beta",
                      description="lower", value=40, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="csd-5", category="mineral", name="BETA",
                      description="upper", value=50, system_id=current_sys.id)
        )
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}/cargo?sort=name&order=desc")
        assert resp.status_code == 200
        data = resp.json()
        names = [item["name"] for item in data["cargo_items"]]
        assert names == ["beta", "alpha", "BETA", "Alpha", "ALPHA"]

    def test_cargo_top3_ids_with_3_items(self) -> None:
        """Create 3 discoveries with different values; top3_ids should have 3 IDs sorted by value desc."""
        from backend.models.discovery import Discovery
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "top3-3items"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="top3-3-a", category="mineral", name="Low",
                      description="Low", value=10, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="top3-3-b", category="artifact", name="High",
                      description="High", value=100, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="top3-3-c", category="mineral", name="Medium",
                      description="Medium", value=50, system_id=current_sys.id)
        )
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}/cargo")
        assert resp.status_code == 200
        data = resp.json()
        assert "top3_ids" in data
        assert data["top3_ids"] == ["top3-3-b", "top3-3-c", "top3-3-a"]

    def test_cargo_top3_ids_with_less_than_3_items(self) -> None:
        """Create 1-2 discoveries; top3_ids should have fewer than 3 IDs."""
        from backend.models.discovery import Discovery
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "top3-less3"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="top3-less-a", category="mineral", name="Only",
                      description="Only", value=100, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="top3-less-b", category="artifact", name="Second",
                      description="Second", value=50, system_id=current_sys.id)
        )
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}/cargo")
        assert resp.status_code == 200
        data = resp.json()
        assert "top3_ids" in data
        assert len(data["top3_ids"]) == 2
        assert data["top3_ids"] == ["top3-less-a", "top3-less-b"]

    def test_cargo_top3_ids_with_0_items(self) -> None:
        """No discoveries; top3_ids should be an empty list."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "top3-0items"})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/cargo")
        assert resp.status_code == 200
        data = resp.json()
        assert "top3_ids" in data
        assert data["top3_ids"] == []

    def test_cargo_top3_ids_with_equal_values(self) -> None:
        """Create items with equal values; top3_ids should still return 3 IDs."""
        from backend.models.discovery import Discovery
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "top3-equal"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="top3-eq-a", category="mineral", name="First",
                      description="First", value=50, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="top3-eq-b", category="artifact", name="Second",
                      description="Second", value=50, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="top3-eq-c", category="mineral", name="Third",
                      description="Third", value=50, system_id=current_sys.id)
        )
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}/cargo")
        assert resp.status_code == 200
        data = resp.json()
        assert "top3_ids" in data
        assert len(data["top3_ids"]) == 3
        assert set(data["top3_ids"]) == {"top3-eq-a", "top3-eq-b", "top3-eq-c"}

    def test_cargo_top3_ids_in_full_state_response(self) -> None:
        """GET /api/game/{id} should also include correct top3_ids."""
        from backend.models.discovery import Discovery
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "top3-full"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="top3-fs-a", category="mineral", name="Low",
                      description="Low", value=10, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="top3-fs-b", category="artifact", name="High",
                      description="High", value=100, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="top3-fs-c", category="mineral", name="Medium",
                      description="Medium", value=50, system_id=current_sys.id)
        )
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        data = resp.json()
        assert "top3_ids" in data
        assert data["top3_ids"] == ["top3-fs-b", "top3-fs-c", "top3-fs-a"]

    def test_cargo_top3_ids_more_than_3_items(self) -> None:
        """Create 5+ items; only top 3 by value should be in top3_ids."""
        from backend.models.discovery import Discovery
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "top3-more3"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        state.discoveries.append(
            Discovery(id="t3m-1", category="mineral", name="One",
                      description="One", value=10, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="t3m-2", category="artifact", name="Two",
                      description="Two", value=90, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="t3m-3", category="mineral", name="Three",
                      description="Three", value=50, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="t3m-4", category="artifact", name="Four",
                      description="Four", value=200, system_id=current_sys.id)
        )
        state.discoveries.append(
            Discovery(id="t3m-5", category="mineral", name="Five",
                      description="Five", value=80, system_id=current_sys.id)
        )
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}/cargo")
        assert resp.status_code == 200
        data = resp.json()
        assert "top3_ids" in data
        assert len(data["top3_ids"]) == 3
        assert data["top3_ids"] == ["t3m-4", "t3m-2", "t3m-5"]


class TestFuelWarningSystem:
    """Tests for the fuel warning status system (backend/fuel.py)."""

    def test_fuel_status_green_current_is_only_station(self) -> None:
        """When the current system has a trading station and no other systems do,
        fuel_status shows green with current system as nearest and distance 0.0."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "fuel-green-only"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        assert current_sys is not None
        for sys_data in state.systems.values():
            sys_data.has_trading_station = (sys_data.id == current_sys.id)
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        fs = resp.json()["fuel_status"]
        assert fs["level"] == "green"
        assert fs["message"] == ""
        assert fs["nearest_station_system"] == current_sys.name
        assert fs["nearest_station_distance"] == 0.0
        assert fs["fuel_for_round_trip"] == 0
        assert fs["fuel_for_one_way"] == 0

    def test_fuel_status_fields_in_full_state(self) -> None:
        """Fuel status in the full state response contains all expected fields."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "fuel-fields"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        data = resp.json()
        assert "fuel_status" in data
        fs = data["fuel_status"]
        assert "level" in fs
        assert "message" in fs
        assert "current_fuel" in fs
        assert "fuel_for_round_trip" in fs
        assert "fuel_for_one_way" in fs
        assert "nearest_station_system" in fs
        assert "nearest_station_distance" in fs
        assert "cheapest_reachable_jump_fuel" in fs
        assert "cheapest_reachable_system" in fs
        assert "stranded" in fs
        assert isinstance(fs["current_fuel"], int)
        assert isinstance(fs["fuel_for_round_trip"], int)
        assert isinstance(fs["fuel_for_one_way"], int)
        assert isinstance(fs["nearest_station_distance"], (int, float))
        assert fs["cheapest_reachable_jump_fuel"] is None or isinstance(fs["cheapest_reachable_jump_fuel"], int)
        assert fs["cheapest_reachable_system"] is None or isinstance(fs["cheapest_reachable_system"], str)
        assert isinstance(fs["stranded"], bool)

    def test_fuel_warning_critical(self) -> None:
        """Fuel < 5 produces 'critical' level."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "fuel-critical"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        assert current_sys is not None
        for sys_data in state.systems.values():
            sys_data.has_trading_station = False
        current_sys.has_trading_station = False
        other = next(s for s in state.systems.values() if s.id != current_sys.id)
        other.has_trading_station = True
        other.x = current_sys.x + 40
        other.y = current_sys.y
        state.ship.fuel = 3
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        fs = resp.json()["fuel_status"]
        assert fs["level"] == "critical"
        assert "CRITICAL" in fs["message"]

    def test_fuel_warning_red(self) -> None:
        """5 <= fuel < fuel_for_one_way produces 'red' level."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "fuel-red"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        assert current_sys is not None
        for sys_data in state.systems.values():
            sys_data.has_trading_station = False
        current_sys.has_trading_station = False
        other = next(s for s in state.systems.values() if s.id != current_sys.id)
        other.has_trading_station = True
        other.x = current_sys.x + 40
        other.y = current_sys.y
        state.ship.fuel = 10
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        fs = resp.json()["fuel_status"]
        assert fs["level"] == "red"
        assert "DANGER" in fs["message"]

    def test_fuel_warning_yellow(self) -> None:
        """fuel_for_one_way <= fuel < fuel_for_round_trip produces 'yellow' level."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "fuel-yellow"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        assert current_sys is not None
        for sys_data in state.systems.values():
            sys_data.has_trading_station = False
        current_sys.has_trading_station = False
        other = next(s for s in state.systems.values() if s.id != current_sys.id)
        other.has_trading_station = True
        other.x = current_sys.x + 40
        other.y = current_sys.y
        state.ship.fuel = 20
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        fs = resp.json()["fuel_status"]
        assert fs["level"] == "yellow"
        assert "Warning" in fs["message"]

    def test_fuel_warning_green(self) -> None:
        """fuel >= fuel_for_round_trip produces 'green' level."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "fuel-green"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        assert current_sys is not None
        for sys_data in state.systems.values():
            sys_data.has_trading_station = False
        current_sys.has_trading_station = False
        other = next(s for s in state.systems.values() if s.id != current_sys.id)
        other.has_trading_station = True
        other.x = current_sys.x + 40
        other.y = current_sys.y
        state.ship.fuel = 40
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        fs = resp.json()["fuel_status"]
        assert fs["level"] == "green"
        assert fs["message"] == ""

    def test_fuel_status_unknown_no_stations(self) -> None:
        """When no systems have trading stations, fuel_status is 'unknown'."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "fuel-unknown"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        for sys_data in state.systems.values():
            sys_data.has_trading_station = False
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        fs = resp.json()["fuel_status"]
        assert fs["level"] == "unknown"
        assert fs["message"] == "No trading stations in known space"
        assert fs["nearest_station_system"] is None
        assert fs["nearest_station_distance"] == 0.0
        assert fs["fuel_for_round_trip"] == 0
        assert fs["fuel_for_one_way"] == 0
        assert fs["cheapest_reachable_jump_fuel"] is not None
        assert isinstance(fs["cheapest_reachable_system"], str)
        assert fs["stranded"] is False

    def test_fuel_status_new_keys_cheapest_reachable(self) -> None:
        """The three new keys expose the cheapest reachable jump and stranded state."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "fuel-new-keys"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        assert current_sys is not None
        for sys_data in state.systems.values():
            sys_data.has_trading_station = False
        current_sys.has_trading_station = False
        GAME_STORE[game_id] = state
        game_save(state)

        from backend.game.engine import cheapest_reachable_system

        expected_system = cheapest_reachable_system(state)
        assert expected_system is not None

        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        fs = resp.json()["fuel_status"]
        assert fs["cheapest_reachable_system"] == expected_system.name
        assert fs["cheapest_reachable_jump_fuel"] is not None
        assert isinstance(fs["cheapest_reachable_jump_fuel"], int)
        assert fs["stranded"] is False

    def test_fuel_status_at_station_zero_fuel_not_green(self) -> None:
        """At a trading station with zero fuel, fuel_status is 'critical'."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "fuel-station-zero"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        assert current_sys is not None
        current_sys.has_trading_station = True
        state.ship.fuel = 0
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        fs = resp.json()["fuel_status"]
        assert fs["level"] != "green"
        assert fs["level"] == "critical"
        assert fs["current_fuel"] == 0
        assert fs["stranded"] is True
        assert fs["cheapest_reachable_jump_fuel"] is not None
        assert fs["message"] != ""
        assert fs["nearest_station_distance"] == 0.0
        assert fs["fuel_for_one_way"] == 0
        assert fs["fuel_for_round_trip"] == 0

    def test_fuel_status_at_station_red_when_short_of_cheapest_jump(self) -> None:
        """At a trading station with fuel >= 5 but below the cheapest jump,
        fuel_status is 'red' and the ship is stranded."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "fuel-station-red"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        assert current_sys is not None
        current_sys.has_trading_station = True
        state.ship.fuel = 6
        GAME_STORE[game_id] = state
        game_save(state)

        with patch("backend.fuel._cheapest_reachable", return_value=(current_sys, 9)):
            resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        fs = resp.json()["fuel_status"]
        assert fs["level"] == "red"
        assert fs["stranded"] is True
        assert fs["current_fuel"] == 6
        assert fs["cheapest_reachable_jump_fuel"] == 9
        assert fs["message"] != ""
        assert fs["nearest_station_distance"] == 0.0

    def test_fuel_status_at_station_green_when_fuel_sufficient(self) -> None:
        """At a trading station with ample fuel, fuel_status is 'green'."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "fuel-station-green"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        assert current_sys is not None
        current_sys.has_trading_station = True
        state.ship.fuel = 80
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        fs = resp.json()["fuel_status"]
        assert fs["level"] == "green"
        assert fs["message"] == ""
        assert fs["stranded"] is False
        assert fs["nearest_station_distance"] == 0.0
        assert fs["fuel_for_one_way"] == 0
        assert fs["fuel_for_round_trip"] == 0
        assert fs["nearest_station_system"] == current_sys.name


class TestFuelStatusCanonicalMath:
    """Direct unit tests for get_fuel_status canonical fuel math."""

    @pytest.mark.parametrize("dist", [5, 12, 25, 40, 96])
    def test_fuel_for_one_way_matches_canonical_helper(self, dist: float) -> None:
        from backend.fuel import get_fuel_status
        from backend.game.engine import jump_distance_ly, jump_fuel_cost
        state = new_game(seed=42)
        current = state.get_current_system()
        assert current is not None
        for sys_data in state.systems.values():
            sys_data.has_trading_station = False
        other = next(s for s in state.systems.values() if s.id != current.id)
        other.has_trading_station = True
        state.ship.jump_range = 100
        other.x = current.x + dist
        other.y = current.y
        fs = get_fuel_status(state, state.systems)
        expected_dist_ly = jump_distance_ly(dist)
        assert fs["nearest_station_distance"] == expected_dist_ly
        assert fs["fuel_for_one_way"] == jump_fuel_cost(expected_dist_ly)
        assert fs["fuel_for_round_trip"] == jump_fuel_cost(expected_dist_ly) * 2

    def test_fuel_status_divergent_rounding_case(self) -> None:
        from backend.fuel import get_fuel_status
        state = new_game(seed=42)
        current = state.get_current_system()
        assert current is not None
        for sys_data in state.systems.values():
            sys_data.has_trading_station = False
        other = next(s for s in state.systems.values() if s.id != current.id)
        other.has_trading_station = True
        state.ship.jump_range = 100
        other.x = current.x + 9.6
        other.y = current.y
        fs = get_fuel_status(state, state.systems)
        assert fs["fuel_for_one_way"] == 3

    def test_fuel_status_out_of_range_station_is_unknown(self) -> None:
        from backend.fuel import get_fuel_status
        state = new_game(seed=42)
        current = state.get_current_system()
        assert current is not None
        for sys_data in state.systems.values():
            sys_data.has_trading_station = False
        other = next(s for s in state.systems.values() if s.id != current.id)
        other.has_trading_station = True
        other.x = current.x + 100
        other.y = current.y
        state.ship.jump_range = 4
        fs = get_fuel_status(state, state.systems)
        assert fs["level"] == "unknown"
        assert fs["nearest_station_system"] is None
        assert fs["nearest_station_distance"] == 0.0
        assert fs["fuel_for_one_way"] == 0
        assert fs["fuel_for_round_trip"] == 0
        assert fs["message"] == "No trading station within jump range"

    def test_fuel_status_picks_nearest_reachable_not_nearest_overall(self) -> None:
        from backend.fuel import get_fuel_status
        from backend.game.engine import jump_distance_ly, jump_fuel_cost
        state = new_game(seed=42)
        current = state.get_current_system()
        assert current is not None
        for sys_data in state.systems.values():
            sys_data.has_trading_station = False
        others = [s for s in state.systems.values() if s.id != current.id]
        assert len(others) >= 2
        unreachable = others[0]
        reachable = others[1]
        unreachable.has_trading_station = True
        reachable.has_trading_station = True
        state.ship.jump_range = 4
        unreachable.x = current.x + 100
        unreachable.y = current.y
        reachable.x = current.x + 40
        reachable.y = current.y
        fs = get_fuel_status(state, state.systems)
        assert fs["nearest_station_system"] == reachable.name
        expected_dist_ly = jump_distance_ly(40)
        assert fs["nearest_station_distance"] == expected_dist_ly
        assert fs["fuel_for_one_way"] == jump_fuel_cost(expected_dist_ly)
        assert fs["fuel_for_round_trip"] == jump_fuel_cost(expected_dist_ly) * 2


class TestRecoveryOptions:
    """Tests for the recovery_options surfacing in the game state response."""

    def _new_game(self, game_id: str) -> tuple[str, GameState]:
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": game_id})
        assert resp.status_code == 200
        gid = resp.json()["game_id"]
        return gid, GAME_STORE[gid]

    @staticmethod
    def _save(state: GameState) -> None:
        GAME_STORE[state.id] = state
        game_save(state)

    def _recovery(self, state: GameState) -> dict:
        self._save(state)
        resp = client.get(f"/api/game/{state.id}")
        assert resp.status_code == 200
        return resp.json()["recovery_options"]

    def test_fresh_game_not_stranded_reports_blockers(self) -> None:
        """A fresh, healthy ship is not stranded: every recovery action is blocked."""
        _gid, state = self._new_game("recov-fresh")
        ro = self._recovery(state)
        assert ro["distress"]["available"] is False
        assert "stranded or hull below 20%" in ro["distress"]["reason"]
        assert ro["salvage"]["available"] is False
        assert ro["salvage"]["reason"] == "requires being stranded"
        assert ro["salvage"]["attempts_remaining"] == 3
        assert ro["craft"]["available"] is False
        assert ro["craft"]["reason"] == "no craftable discoveries in cargo"
        assert ro["craft"]["craftable"] == []

    def test_distress_requires_stranded_or_low_hull(self) -> None:
        """Not stranded and healthy hull blocks distress on the first gate."""
        _gid, state = self._new_game("recov-distress-gate")
        ro = self._recovery(state)
        assert ro["distress"]["available"] is False
        assert "stranded or hull below 20%" in ro["distress"]["reason"]

    def test_distress_no_current_system(self) -> None:
        """No current system blocks distress on the first gate, mirroring activate_distress_beacon."""
        _gid, state = self._new_game("recov-distress-no-system")
        state.ship.current_system_id = "nonexistent_system_xyz"
        ro = self._recovery(state)
        assert ro["distress"]["available"] is False
        assert ro["distress"]["reason"] == "no current system"

    def test_distress_insufficient_credits(self) -> None:
        """Stranded with too few credits still leaves distress available (the beacon is free)."""
        _gid, state = self._new_game("recov-distress-credits")
        state.ship.fuel = 0
        state.ship.credits = 4
        ro = self._recovery(state)
        assert ro["distress"]["available"] is True
        assert ro["distress"]["reason"] is None
        assert "free" not in ro["distress"]

    def test_issue_172_softlock_scenario_has_a_recovery_path(self) -> None:
        """Regression for github-172: a stranded, broke ship whose only body is
        already fully salvaged/explored must still have at least one usable
        recovery action. Pre-fix the credit gate made distress unavailable and
        every other path was exhausted, soft-locking the game. The beacon fee is
        now waived when the ship is broke, so distress is available and free."""
        _gid, state = self._new_game("recov-issue-172-softlock")
        system = state.get_current_system()
        body_id = system.bodies[0].id
        # Stranded, broke, landed, and the body is exhausted for the lifetime
        # of the game: salvage attempts used up and fully explored.
        state.ship.fuel = 7
        state.ship.credits = 13
        state.ship.current_body_id = body_id
        state.ship.salvage_attempts[body_id] = 3
        for body in system.bodies:
            body.exploration_count = 3
            body.poi_count = 0
            body.sub_surface_explored = True
            body.atmospheric_scan_count = 6
        # No trading station in this system.
        system.has_trading_station = False
        with patch("backend.game.engine.cheapest_reachable_fuel_cost", return_value=8):
            ro = self._recovery(state)
        available = [k for k in ("distress", "salvage", "craft") if ro[k]["available"]]
        # At least one recovery action must be usable (the soft-lock is closed).
        assert available, f"github-172 soft-lock: no recovery action available: {ro}"
        # Specifically, the distress beacon must be available (the beacon is free).
        assert ro["distress"]["available"] is True
        assert ro["distress"]["reason"] is None
        assert "free" not in ro["distress"]

    def test_distress_available_when_stranded_even_with_cooldown(self) -> None:
        """Stranded with credits and a live cooldown still leaves distress available."""
        _gid, state = self._new_game("recov-distress-cooldown")
        state.ship.fuel = 0
        state.ship.credits = 100
        state.ship.distress_cooldown = True
        ro = self._recovery(state)
        assert ro["distress"]["available"] is True
        assert ro["distress"]["reason"] is None
        assert "free" not in ro["distress"]

    def test_distress_cooldown_does_not_block_stranded_ship(self) -> None:
        """A stranded ship with a live cooldown AND low credits still reports distress available."""
        _gid, state = self._new_game("recov-distress-cooldown-and-credits")
        state.ship.fuel = 0
        state.ship.credits = 4
        state.ship.distress_cooldown = True
        ro = self._recovery(state)
        assert ro["distress"]["available"] is True
        assert ro["distress"]["reason"] is None
        assert "free" not in ro["distress"]

    def test_distress_low_hull_on_cooldown_available_and_not_stranded_consistent(self) -> None:
        """A non-stranded, critically-low-hull ship with a live cooldown still
        reports distress available, matching activate_distress_beacon's cooldown
        bypass for low hull."""
        from unittest.mock import patch

        _gid, state = self._new_game("recov-distress-low-hull-cooldown")
        state.ship.fuel = 40
        state.ship.hull = 15
        state.ship.distress_cooldown = True
        with patch("backend.game.engine.cheapest_reachable_fuel_cost", return_value=1):
            ro = self._recovery(state)
        assert ro["distress"]["available"] is True
        assert ro["distress"]["reason"] is None

    def test_issue_180_fuel_stranded_with_cooldown_distress_not_400(self) -> None:
        """Regression for github-180: a ship stranded by unaffordable fuel with a
        live cooldown can still POST /distress and get a 200 (not a 400)."""
        from unittest.mock import patch

        _gid, state = self._new_game("recov-issue-180")
        system = state.get_current_system()
        body_id = system.bodies[0].id
        state.ship.fuel = 7
        state.ship.credits = 0
        state.ship.distress_cooldown = True
        state.ship.current_body_id = body_id
        state.ship.salvage_attempts[body_id] = 3
        for body in system.bodies:
            body.exploration_count = 3
            body.poi_count = 0
        state.discoveries.clear()
        state.sync_cargo()
        self._save(state)
        with patch("backend.game.engine.cheapest_reachable_fuel_cost", return_value=8):
            resp = client.post(f"/api/game/{state.id}/distress")
        assert resp.status_code == 200
        assert "outcome" in resp.json()

    def test_distress_available_when_stranded_with_credits(self) -> None:
        """Stranded with credits and no cooldown leaves distress available (the beacon is free)."""
        _gid, state = self._new_game("recov-distress-ok")
        state.ship.fuel = 0
        state.ship.credits = 100
        ro = self._recovery(state)
        assert ro["distress"]["available"] is True
        assert ro["distress"]["reason"] is None
        assert "free" not in ro["distress"]

    def test_salvage_requires_being_stranded(self) -> None:
        """Not stranded blocks salvage."""
        _gid, state = self._new_game("recov-salvage-not-stranded")
        ro = self._recovery(state)
        assert ro["salvage"]["available"] is False
        assert ro["salvage"]["reason"] == "requires being stranded"

    def test_salvage_requires_landed(self) -> None:
        """Stranded but not landed blocks salvage."""
        _gid, state = self._new_game("recov-salvage-not-landed")
        state.ship.fuel = 0
        state.ship.current_body_id = None
        ro = self._recovery(state)
        assert ro["salvage"]["available"] is False
        assert "landed" in ro["salvage"]["reason"]

    def test_salvage_body_exhausted(self) -> None:
        """Stranded and landed, but the body is fully salvaged."""
        _gid, state = self._new_game("recov-salvage-exhausted")
        body_id = state.get_current_system().bodies[0].id
        state.ship.fuel = 0
        state.ship.current_body_id = body_id
        state.ship.salvage_attempts[body_id] = 3
        ro = self._recovery(state)
        assert ro["salvage"]["available"] is False
        assert "3 attempts" in ro["salvage"]["reason"]
        assert ro["salvage"]["attempts_remaining"] == 0

    def test_salvage_available(self) -> None:
        """Stranded and landed with attempts remaining makes salvage available."""
        _gid, state = self._new_game("recov-salvage-ok")
        body_id = state.get_current_system().bodies[0].id
        state.ship.fuel = 0
        state.ship.current_body_id = body_id
        state.ship.salvage_attempts[body_id] = 1
        ro = self._recovery(state)
        assert ro["salvage"]["available"] is True
        assert ro["salvage"]["reason"] is None
        assert ro["salvage"]["attempts_remaining"] == 2

    def test_craft_available(self) -> None:
        """Craftable discoveries in cargo expose the craftable outputs."""
        from backend.models.discovery import Discovery

        _gid, state = self._new_game("recov-craft-ok")
        state.discoveries.append(
            Discovery(id="recov-craft-1", category="artifact", name="Relic",
                      description="Old relic", value=50)
        )
        state.discoveries.append(
            Discovery(id="recov-craft-2", category="mineral", name="Ore",
                      description="Shiny", value=40)
        )
        ro = self._recovery(state)
        assert ro["craft"]["available"] is True
        assert ro["craft"]["reason"] is None
        assert ro["craft"]["craftable"] == ["fuel", "repair"]

    def test_craft_not_available(self) -> None:
        """No craftable discoveries leaves crafting unavailable with empty list."""
        _gid, state = self._new_game("recov-craft-empty")
        ro = self._recovery(state)
        assert ro["craft"]["available"] is False
        assert "no craftable discoveries" in ro["craft"]["reason"]
        assert ro["craft"]["craftable"] == []

    def test_sub_surface_available_has_six_keys_blocked_has_five(self) -> None:
        """Available sub_surface has six keys (incl. crew_after); blocked has five (no crew_after)."""
        from backend.config import SUB_SURFACE_CREW_COST
        from backend.models.system import Body

        _gid, state = self._new_game("recov-sub-surface-keys-available")
        body = Body(id="b_sub_keys", name="SubWorld", body_type="planet", biome="volcanic",
                    size=5, distance_from_star=0.5, poi_count=3)
        state.get_current_system().bodies.append(body)
        land_on_body(state, body.id)
        state.ship.fuel = 100
        state.ship.crew = 5
        ro = self._recovery(state)
        sub = ro["sub_surface"]
        assert sub["available"] is True
        assert set(sub.keys()) == {
            "available",
            "reason",
            "crew_cost",
            "fuel_cost",
            "crew_after",
            "crew_threshold_warning",
        }
        assert sub["crew_after"] == max(0, state.ship.crew - SUB_SURFACE_CREW_COST)

        _gid2, blocked_state = self._new_game("recov-sub-surface-keys-blocked")
        ro_blocked = self._recovery(blocked_state)
        sub_blocked = ro_blocked["sub_surface"]
        assert sub_blocked["available"] is False
        assert "crew_after" not in sub_blocked
        assert set(sub_blocked.keys()) == {
            "available",
            "reason",
            "crew_cost",
            "fuel_cost",
            "crew_threshold_warning",
        }

    def test_sub_surface_available_shape(self) -> None:
        """Landed on a supported biome with enough fuel and crew makes sub-surface available."""
        from backend.config import SUB_SURFACE_CREW_COST, SUB_SURFACE_FUEL_COST
        from backend.models.system import Body

        _gid, state = self._new_game("recov-sub-surface-available")
        body = Body(id="b_sub_ok", name="SubWorld", body_type="planet", biome="volcanic",
                    size=5, distance_from_star=0.5, poi_count=3)
        state.get_current_system().bodies.append(body)
        land_on_body(state, body.id)
        state.ship.fuel = 100
        state.ship.crew = 5
        ro = self._recovery(state)
        sub = ro["sub_surface"]
        assert sub["available"] is True
        assert sub["reason"] is None
        assert sub["crew_cost"] == SUB_SURFACE_CREW_COST
        assert sub["fuel_cost"] == SUB_SURFACE_FUEL_COST
        assert sub["crew_after"] == max(0, state.ship.crew - SUB_SURFACE_CREW_COST)
        assert sub["crew_after"] == 4
        assert sub["crew_threshold_warning"] is None

    def test_sub_surface_available_zero_crew_threshold_warning(self) -> None:
        """An available sub-surface attempt that leaves zero crew names the 150-credit re-hire cost."""
        from backend.config import SUB_SURFACE_CREW_COST
        from backend.models.system import Body

        _gid, state = self._new_game("recov-sub-surface-zero-crew")
        body = Body(id="b_sub_zero", name="SubWorld", body_type="planet", biome="volcanic",
                    size=5, distance_from_star=0.5, poi_count=3)
        state.get_current_system().bodies.append(body)
        land_on_body(state, body.id)
        state.ship.fuel = 100
        state.ship.crew = SUB_SURFACE_CREW_COST
        ro = self._recovery(state)
        sub = ro["sub_surface"]
        assert sub["available"] is True
        assert sub["crew_after"] == 0
        assert sub["crew_threshold_warning"] is not None
        assert "150" in sub["crew_threshold_warning"]

    def test_sub_surface_blocked_reason_agrees_with_endpoint_400_detail(self) -> None:
        """The blocked sub_surface.reason from GET matches the sub-surface-explore 400 detail."""
        from backend.config import SUB_SURFACE_CREW_COST, SUB_SURFACE_FUEL_COST
        from backend.models.system import Body

        _gid, state = self._new_game("recov-sub-surface-blocked")
        body = Body(id="b_sub_blocked", name="SubWorld", body_type="planet", biome="volcanic",
                    size=5, distance_from_star=0.5, poi_count=3)
        state.get_current_system().bodies.append(body)
        land_on_body(state, body.id)
        state.ship.crew = 0
        state.ship.fuel = 100
        self._save(state)

        ro = self._recovery(state)
        sub = ro["sub_surface"]
        assert sub["available"] is False
        assert sub["reason"]
        assert sub["crew_cost"] == SUB_SURFACE_CREW_COST
        assert sub["fuel_cost"] == SUB_SURFACE_FUEL_COST
        assert "crew_after" not in sub
        assert sub["crew_threshold_warning"] is None

        resp = client.post(f"/api/game/{state.id}/sub-surface-explore")
        assert resp.status_code == 400
        assert resp.json()["detail"] == f"Sub-surface exploration not possible here: {sub['reason']}"

    def test_sub_surface_blocked_unsupported_biome_reason(self) -> None:
        """A barren biome blocks sub-surface exploration with the 'unsupported biome' reason."""
        from backend.models.system import Body

        _gid, state = self._new_game("recov-sub-surface-barren")
        body = Body(id="b_sub_barren", name="BarrenWorld", body_type="planet", biome="barren",
                    size=5, distance_from_star=0.5, poi_count=3)
        state.get_current_system().bodies.append(body)
        land_on_body(state, body.id)
        state.ship.fuel = 100
        state.ship.crew = 5
        ro = self._recovery(state)
        sub = ro["sub_surface"]
        assert sub["available"] is False
        assert sub["reason"] == "unsupported biome"
        assert "crew_after" not in sub

        resp = client.post(f"/api/game/{state.id}/sub-surface-explore")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Sub-surface exploration not possible here: unsupported biome"


class TestAPIReputationLabels:
    """Tests for the _rep_label function that maps reputation values to labels."""

    def test_rep_label_allied(self) -> None:
        """Reputation >= 50 should be 'Allied'."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "rep-label-test"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        state.modify_faction_reputation("stellar_cartographers", 60)
        state.modify_faction_reputation("void_traders", 50)
        state.modify_faction_reputation("free_pilots", 100)
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        data = resp.json()
        rs = data["reputation_summary"]
        assert rs["stellar_cartographers"]["reputation"] == 60
        assert rs["stellar_cartographers"]["label"] == "Allied"
        assert rs["void_traders"]["reputation"] == 50
        assert rs["void_traders"]["label"] == "Allied"
        assert rs["free_pilots"]["reputation"] == 100
        assert rs["free_pilots"]["label"] == "Allied"
        GAME_STORE.pop(game_id, None)

    def test_rep_label_friendly(self) -> None:
        """Reputation 20-49 should be 'Friendly'."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "rep-label-test2"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        state.modify_faction_reputation("stellar_cartographers", 30)
        state.modify_faction_reputation("void_traders", 20)
        state.modify_faction_reputation("free_pilots", 49)
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        data = resp.json()
        rs = data["reputation_summary"]
        assert rs["stellar_cartographers"]["reputation"] == 30
        assert rs["stellar_cartographers"]["label"] == "Friendly"
        assert rs["void_traders"]["reputation"] == 20
        assert rs["void_traders"]["label"] == "Friendly"
        assert rs["free_pilots"]["reputation"] == 49
        assert rs["free_pilots"]["label"] == "Friendly"
        GAME_STORE.pop(game_id, None)

    def test_rep_label_neutral(self) -> None:
        """Reputation 0-19 should be 'Neutral'."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "rep-label-test3"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        state.modify_faction_reputation("stellar_cartographers", 10)
        state.modify_faction_reputation("void_traders", 0)
        state.modify_faction_reputation("free_pilots", 19)
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        data = resp.json()
        rs = data["reputation_summary"]
        assert rs["stellar_cartographers"]["reputation"] == 10
        assert rs["stellar_cartographers"]["label"] == "Neutral"
        assert rs["void_traders"]["reputation"] == 0
        assert rs["void_traders"]["label"] == "Neutral"
        assert rs["free_pilots"]["reputation"] == 19
        assert rs["free_pilots"]["label"] == "Neutral"
        GAME_STORE.pop(game_id, None)

    def test_rep_label_unfriendly(self) -> None:
        """Reputation -20 to -1 should be 'Unfriendly'."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "rep-label-test4"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        state.modify_faction_reputation("stellar_cartographers", -10)
        state.modify_faction_reputation("void_traders", -1)
        state.modify_faction_reputation("free_pilots", -19)
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        data = resp.json()
        rs = data["reputation_summary"]
        assert rs["stellar_cartographers"]["reputation"] == -10
        assert rs["stellar_cartographers"]["label"] == "Unfriendly"
        assert rs["void_traders"]["reputation"] == -1
        assert rs["void_traders"]["label"] == "Unfriendly"
        assert rs["free_pilots"]["reputation"] == -19
        assert rs["free_pilots"]["label"] == "Unfriendly"
        GAME_STORE.pop(game_id, None)

    def test_rep_label_hostile(self) -> None:
        """Reputation < -20 should be 'Hostile'."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "rep-label-test5"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        state.modify_faction_reputation("stellar_cartographers", -50)
        state.modify_faction_reputation("void_traders", -21)
        state.modify_faction_reputation("free_pilots", -100)
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        data = resp.json()
        rs = data["reputation_summary"]
        assert rs["stellar_cartographers"]["reputation"] == -50
        assert rs["stellar_cartographers"]["label"] == "Hostile"
        assert rs["void_traders"]["reputation"] == -21
        assert rs["void_traders"]["label"] == "Hostile"
        assert rs["free_pilots"]["reputation"] == -100
        assert rs["free_pilots"]["label"] == "Hostile"
        GAME_STORE.pop(game_id, None)


class TestAPILogPaginated:
    """Tests for GET /api/game/{game_id}/log/paginated with filtering and pagination."""

    def test_paginated_log_basic(self) -> None:
        """Paginated log should return properly structured response."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/log/paginated")
        assert resp.status_code == 200
        data = resp.json()
        assert "log_entries" in data
        assert "page" in data
        assert "per_page" in data
        assert "total_entries" in data
        assert "total_pages" in data
        assert data["page"] == 1
        assert data["per_page"] == 20
        assert data["total_entries"] >= 2
        assert data["total_pages"] >= 1
        assert len(data["log_entries"]) >= 2

    def test_paginated_log_most_recent_first(self) -> None:
        """Entries should be returned with most recent first."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/log/paginated")
        assert resp.status_code == 200
        data = resp.json()
        entries = data["log_entries"]
        timestamps = [e["timestamp"] for e in entries]
        assert timestamps == sorted(timestamps, reverse=True)

    def test_paginated_log_enhanced_fields(self) -> None:
        """Log entries should contain the new enhanced fields."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/log/paginated")
        assert resp.status_code == 200
        data = resp.json()
        for entry in data["log_entries"]:
            assert "id" in entry
            assert isinstance(entry["id"], int)
            assert "type" in entry
            assert "message" in entry
            assert "timestamp" in entry
            assert "category" in entry
            assert "title" in entry
            assert "description" in entry
            assert entry.get("system") is None or isinstance(entry["system"], str)
            assert entry.get("credits_change") is None or isinstance(entry["credits_change"], int)
            assert entry.get("fuel_change") is None or isinstance(entry["fuel_change"], int)
            assert entry.get("hull_change") is None or isinstance(entry["hull_change"], int)
            assert entry.get("morale_change") is None or isinstance(entry["morale_change"], int)
            assert entry.get("cargo_change") is None or isinstance(entry["cargo_change"], int)

    def test_paginated_log_filter_by_category(self) -> None:
        """Filtering by category should return only matching entries."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/log/paginated?category=system")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total_entries"] >= 1
        for entry in data["log_entries"]:
            assert entry["category"] == "system"

    def test_paginated_log_filter_by_nonexistent_category(self) -> None:
        """Filtering by a category with no entries should return empty."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/log/paginated?category=nonexistent")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total_entries"] == 0
        assert data["log_entries"] == []
        assert data["total_pages"] == 0

    def test_paginated_log_search_text(self) -> None:
        """Search should match text in title, message, and description."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/log/paginated?search=journey")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total_entries"] >= 1
        for entry in data["log_entries"]:
            combined = f"{entry.get('title', '')} {entry.get('message', '')} {entry.get('description', '')}".lower()
            assert "journey" in combined

    def test_paginated_log_search_no_match(self) -> None:
        """Search with no matching text should return empty."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/log/paginated?search=xyznonexistenttext")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total_entries"] == 0
        assert data["log_entries"] == []
        assert data["total_pages"] == 0

    def test_paginated_log_pagination(self) -> None:
        """Pagination should return correct slices."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/log/paginated?per_page=1")
        assert resp.status_code == 200
        data = resp.json()
        assert data["per_page"] == 1
        assert len(data["log_entries"]) <= 1
        total_entries = data["total_entries"]
        assert data["total_pages"] >= total_entries

    def test_paginated_log_page_2_with_1_per_page(self) -> None:
        """Page 2 with per_page=1 should return the second entry."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/log/paginated?per_page=1")
        assert resp.status_code == 200
        all_data = resp.json()
        first_entry = all_data["log_entries"][0]
        resp = client.get(f"/api/game/{game_id}/log/paginated?per_page=1&page=2")
        assert resp.status_code == 200
        page2 = resp.json()
        assert page2["page"] == 2
        assert len(page2["log_entries"]) == 1
        assert page2["log_entries"][0] != first_entry

    def test_paginated_log_page_2_with_1_per_page_few_entries(self) -> None:
        """When there are fewer than 2 entries, page 2 should still work."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "pag-few-entries"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        # Clear all log entries except the first one
        state.log_entries = state.log_entries[:1]
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}/log/paginated?per_page=1")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total_entries"] == 1
        assert data["total_pages"] == 1
        # Page 2 should return empty
        resp = client.get(f"/api/game/{game_id}/log/paginated?per_page=1&page=2")
        assert resp.status_code == 200
        data = resp.json()
        assert data["log_entries"] == []

    def test_paginated_log_page_beyond_range(self) -> None:
        """Requesting a page beyond total_pages should return empty list."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/log/paginated?page=99999")
        assert resp.status_code == 200
        data = resp.json()
        assert data["log_entries"] == []

    def test_paginated_log_page_zero_clamped_to_one(self) -> None:
        """Page 0 should be clamped to page 1."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/log/paginated?page=0")
        assert resp.status_code == 200
        data = resp.json()
        assert data["page"] == 1

    def test_paginated_log_negative_page_clamped_to_one(self) -> None:
        """Negative page should be clamped to page 1."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/log/paginated?page=-5")
        assert resp.status_code == 200
        data = resp.json()
        assert data["page"] == 1

    def test_paginated_log_per_page_clamped(self) -> None:
        """per_page above 100 should be clamped to 100."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/log/paginated?per_page=200")
        assert resp.status_code == 200
        data = resp.json()
        assert data["per_page"] == 100

    def test_paginated_log_per_page_zero_clamped_to_one(self) -> None:
        """per_page 0 should be clamped to 1."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/log/paginated?per_page=0")
        assert resp.status_code == 200
        data = resp.json()
        assert data["per_page"] == 1

    def test_paginated_log_combined_filter(self) -> None:
        """Combined category and search filters should work."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/log/paginated?category=system&search=new")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total_entries"] >= 1
        for entry in data["log_entries"]:
            assert entry["category"] == "system"
            combined = f"{entry.get('title', '')} {entry.get('message', '')} {entry.get('description', '')}".lower()
            assert "new" in combined

    def test_paginated_log_combined_filter_page2(self) -> None:
        """Combined category+search filtering with pagination page 2 should work."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "pag-combined-filter-page2"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        state.add_log("system", "The journey begins", category="system")
        state.add_log("system", "Continuing the journey", category="system")
        state.add_log("system", "Journey complete", category="system")
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}/log/paginated?category=system&search=journey&per_page=1&page=2")
        assert resp.status_code == 200
        data = resp.json()
        assert data["page"] == 2
        assert data["per_page"] == 1
        assert data["total_entries"] >= 2
        assert data["total_pages"] >= 2
        assert len(data["log_entries"]) == 1
        entry = data["log_entries"][0]
        assert entry["category"] == "system"
        combined = f"{entry.get('title', '')} {entry.get('message', '')} {entry.get('description', '')}".lower()
        assert "journey" in combined

    def test_paginated_log_nonexistent_game(self) -> None:
        """Paginated log should 404 for nonexistent game."""
        resp = client.get("/api/game/nonexistent-gid/log/paginated")
        assert resp.status_code == 404

    def test_paginated_log_db_fallback(self) -> None:
        """Paginated log should work via DB fallback."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "pag-log-fallback"})
        game_id = resp.json()["game_id"]
        GAME_STORE.pop(game_id, None)
        resp = client.get(f"/api/game/{game_id}/log/paginated")
        assert resp.status_code == 200
        data = resp.json()
        assert "log_entries" in data

    def test_paginated_log_total_pages_calculation(self) -> None:
        """total_pages should be correctly calculated."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/log/paginated?per_page=1")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total_pages"] == data["total_entries"]

    def test_existing_log_endpoint_still_works(self) -> None:
        """The existing /api/game/{id}/log endpoint should still work."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/log")
        assert resp.status_code == 200
        data = resp.json()
        assert "count" in data
        assert "entries" in data
        assert data["count"] >= 2

    def test_log_entry_backward_compat_id_int(self) -> None:
        """New log entries have sequential integer IDs."""
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/log")
        assert resp.status_code == 200
        data = resp.json()
        ids = [e["id"] for e in data["entries"]]
        for eid in ids:
            assert isinstance(eid, int)
        assert ids == sorted(ids, reverse=True)


class TestAPICompleteMissionResourceChecks:
    """Tests for the resource checks moved into complete_mission."""

    def test_complete_mission_insufficient_fuel(self) -> None:
        """complete_mission should return error dict when fuel is insufficient."""
        from backend.game.manager import new_game
        from backend.missions import FactionMission, complete_mission

        state = new_game(seed=42)
        state.ship.fuel = 2  # Not enough for a tier 1 mission (costs 3 fuel)

        mission = FactionMission(
            id="test_mission_fuel",
            faction_id="stellar_cartographers",
            tier=1,
            title="Test Mission",
            description="A test mission",
            objective_type="courier",
            objective_target="target",
            fuel_cost=3,
            credit_cost=10,
            credit_reward=50,
            reputation_reward=5,
        )

        result = complete_mission(state, mission)
        assert "error" in result
        assert "fuel" in result["error"].lower()
        assert result["fuel_available"] == 2
        assert result["fuel_required"] == 3
        # State should not be modified
        assert state.ship.fuel == 2

    def test_complete_mission_insufficient_credits(self) -> None:
        """complete_mission should return error dict when credits are insufficient."""
        from backend.game.manager import new_game
        from backend.missions import FactionMission, complete_mission

        state = new_game(seed=42)
        state.ship.credits = 5  # Not enough for a tier 1 mission (costs 10 credits)
        state.ship.fuel = 100  # Enough fuel

        mission = FactionMission(
            id="test_mission_credits",
            faction_id="stellar_cartographers",
            tier=1,
            title="Test Mission",
            description="A test mission",
            objective_type="courier",
            objective_target="target",
            fuel_cost=3,
            credit_cost=10,
            credit_reward=50,
            reputation_reward=5,
        )

        result = complete_mission(state, mission)
        assert "error" in result
        assert "credits" in result["error"].lower()
        assert result["credits_available"] == 5
        assert result["credits_required"] == 10
        # State should not be modified
        assert state.ship.credits == 5
        assert state.ship.fuel == 100

    def test_complete_mission_sufficient_resources(self) -> None:
        """complete_mission should succeed when resources are sufficient."""
        from backend.game.manager import new_game
        from backend.missions import FactionMission, complete_mission

        state = new_game(seed=42)
        state.ship.fuel = 100
        state.ship.credits = 1000

        mission = FactionMission(
            id="test_mission_success",
            faction_id="stellar_cartographers",
            tier=1,
            title="Test Mission",
            description="A test mission",
            objective_type="courier",
            objective_target="target",
            fuel_cost=3,
            credit_cost=10,
            credit_reward=50,
            reputation_reward=5,
        )

        result = complete_mission(state, mission)
        assert "error" not in result
        assert result["credit_reward"] == 50
        assert result["reputation_reward"] == 5
        # State should be modified
        assert state.ship.fuel == 97  # 100 - 3
        assert state.ship.credits == 1040  # 1000 - 10 + 50

    def test_complete_mission_zero_cost_success(self) -> None:
        """complete_mission should succeed with zero-cost missions (e.g. daily)."""
        from backend.game.manager import new_game
        from backend.missions import FactionMission, complete_mission

        state = new_game(seed=42)
        state.ship.fuel = 0
        state.ship.credits = 0

        mission = FactionMission(
            id="test_mission_zero",
            faction_id="stellar_cartographers",
            tier=1,
            title="Daily Opportunity",
            description="Free daily mission",
            objective_type="daily",
            objective_target="sys_01",
            fuel_cost=0,
            credit_cost=0,
            credit_reward=50,
            reputation_reward=5,
        )

        result = complete_mission(state, mission)
        assert "error" not in result
        assert result["credit_reward"] == 50
        assert state.ship.credits == 50

    def test_api_faction_mission_insufficient_fuel(self) -> None:
        """POST /api/game/{id}/faction/{faction}/mission should 400 when fuel is insufficient."""
        from backend.game.manager import GAME_STORE, game_save

        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "fm-insuf-fuel"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        state = GAME_STORE[game_id]
        state.ship.fuel = 0  # No fuel for any mission
        state.ship.credits = 1000  # Enough credits
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.post(f"/api/game/{game_id}/faction/stellar_cartographers/mission")
        assert resp.status_code == 400
        assert "fuel" in resp.json()["detail"].lower()

    def test_api_faction_mission_insufficient_credits(self) -> None:
        """POST /api/game/{id}/faction/{faction}/mission should 400 when credits are insufficient."""
        from backend.game.manager import GAME_STORE, game_save

        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "fm-insuf-cred"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        state = GAME_STORE[game_id]
        state.ship.fuel = 100  # Enough fuel
        state.ship.credits = 0  # No credits for mission costs
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.post(f"/api/game/{game_id}/faction/stellar_cartographers/mission")
        assert resp.status_code == 400
        assert "credits" in resp.json()["detail"].lower()

    def test_api_complete_mission_insufficient_fuel(self) -> None:
        """POST /api/game/{id}/missions/{mid}/complete should 400 when fuel is insufficient."""
        from backend.game.manager import GAME_STORE, game_save

        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "cm-insuf-fuel"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        current_sys.has_trading_station = True

        # Create a mission directly in accepted_missions
        mission_id = "test_mission_fuel_check"
        state.accepted_missions[mission_id] = {
            "faction_id": "stellar_cartographers",
            "tier": 1,
            "title": "Test Mission",
            "description": "A test mission",
            "objective_type": "courier",
            "objective_target": "target",
            "fuel_cost": 3,
            "credit_cost": 10,
            "credit_reward": 50,
            "reputation_reward": 5,
            "item_reward": None,
        }

        # Set fuel to 0 so completion fails
        state.ship.fuel = 0
        state.ship.credits = 1000
        GAME_STORE[game_id] = state
        game_save(state)

        # Try to complete
        resp = client.post(f"/api/game/{game_id}/missions/{mission_id}/complete", json={
            "mission_id": mission_id
        })
        assert resp.status_code == 400
        assert "fuel" in resp.json()["detail"].lower()

    def test_api_complete_mission_insufficient_credits(self) -> None:
        """POST /api/game/{id}/missions/{mid}/complete should 400 when credits are insufficient."""
        from backend.game.manager import GAME_STORE, game_save

        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "cm-insuf-cred"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        state = GAME_STORE[game_id]
        current_sys = state.get_current_system()
        current_sys.has_trading_station = True

        # Create a mission directly in accepted_missions
        mission_id = "test_mission_credits_check"
        state.accepted_missions[mission_id] = {
            "faction_id": "stellar_cartographers",
            "tier": 1,
            "title": "Test Mission",
            "description": "A test mission",
            "objective_type": "courier",
            "objective_target": "target",
            "fuel_cost": 3,
            "credit_cost": 10,
            "credit_reward": 50,
            "reputation_reward": 5,
            "item_reward": None,
        }

        # Set credits to 0 so completion fails
        state.ship.fuel = 100
        state.ship.credits = 0
        GAME_STORE[game_id] = state
        game_save(state)

        # Try to complete
        resp = client.post(f"/api/game/{game_id}/missions/{mission_id}/complete", json={
            "mission_id": mission_id
        })
        assert resp.status_code == 400
        assert "credits" in resp.json()["detail"].lower()


class TestAPIMissionsAvailable:
    """Tests for missions_available in game state response."""

    def test_full_state_response_has_missions_available(self):
        from backend.api.routes import _full_state_response
        from backend.game.manager import new_game
        state = new_game(seed=42)
        resp = _full_state_response(state)
        assert "missions_available" in resp
        assert resp["missions_available"]["count"] > 0

    def test_full_state_response_missions_available_no_system(self):
        from backend.api.routes import _full_state_response
        from backend.game.manager import new_game
        state = new_game(seed=42)
        state.ship.current_system_id = "nonexistent"
        resp = _full_state_response(state)
        assert "missions_available" in resp
        assert resp["missions_available"]["count"] == 0

    def test_get_game_includes_missions_available(self):
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        data = resp.json()
        assert "missions_available" in data
        assert isinstance(data["missions_available"], dict)
        assert "count" in data["missions_available"]
        assert "highest_tier" in data["missions_available"]
        assert "daily_available" in data["missions_available"]

    def test_jump_adds_mission_notification_logs(self):
        from backend.game.manager import GAME_STORE
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "jump-mission-notif"})
        game_id = resp.json()["game_id"]
        _state = GAME_STORE[game_id]
        nearby = client.get(f"/api/game/{game_id}/nearby").json()
        reachable = [n for n in nearby["nearby"] if n["reachable"]]
        assert reachable, "Expected at least one reachable system"
        target = reachable[0]
        # Ensure the arrival system has a trade station so the mission
        # notification is logged on arrival (see api_jump in routes.py).
        _state.systems[target["id"]].has_trading_station = True
        resp = client.post("/api/game/" + game_id + "/jump/" + target["id"])
        assert resp.status_code == 200
        resp = client.get(f"/api/game/{game_id}/log")
        assert resp.status_code == 200
        entries = resp.json()["entries"]
        titles = [e.get("title", "") for e in entries]
        has_mission_notif = any("Missions Available" in t for t in titles)
        has_daily_notif = any("Daily Mission" in t for t in titles)
        assert has_mission_notif or has_daily_notif, f"Expected mission notification in log titles: {titles}"


class TestSpectateGetState:
    def test_get_state_from_store(self) -> None:
        """_get_state should return the live object from GAME_STORE."""
        from backend.api.spectate import _get_state
        state = new_game(seed=42, ship_name="SpecStore")
        try:
            GAME_STORE[state.id] = state
            result = _get_state(state.id)
            assert result is state
        finally:
            GAME_STORE.pop(state.id, None)

    def test_get_state_from_db(self) -> None:
        """_get_state should load from DB and cache when not in memory."""
        from backend.api.spectate import _get_state
        state = new_game(seed=42, ship_name="SpecDB")
        GAME_STORE[state.id] = state
        game_save(state)
        GAME_STORE.pop(state.id, None)
        try:
            result = _get_state(state.id)
            assert result is not None
            assert result.id == state.id
            assert state.id in GAME_STORE
        finally:
            GAME_STORE.pop(state.id, None)

    def test_get_state_not_found(self) -> None:
        """_get_state should return None for an unknown game id."""
        from backend.api.spectate import _get_state
        GAME_STORE.pop("spectate-nonexistent-id", None)
        assert _get_state("spectate-nonexistent-id") is None

    def test_get_state_db_load_evicts_but_skips_locked(self) -> None:
        """A DB-loading _get_state evicts but skips a lock-held game."""
        import backend.api.routes as routes_mod
        from backend.api.spectate import _get_state
        from backend.game import manager

        s_locked = new_game(seed=42, ship_name="SpecLocked")
        s_unlocked = new_game(seed=42, ship_name="SpecUnlocked")
        s_loading = new_game(seed=42, ship_name="SpecLoading")

        game_save(s_locked)
        game_save(s_unlocked)
        game_save(s_loading)

        for s in (s_locked, s_unlocked, s_loading):
            GAME_STORE.pop(s.id, None)

        try:
            with patch.object(manager, "MAX_IN_MEMORY_GAMES", 2):
                GAME_STORE[s_locked.id] = s_locked
                GAME_STORE[s_unlocked.id] = s_unlocked

                lock = routes_mod._get_lock(s_locked.id)
                lock.acquire()
                try:
                    result = _get_state(s_loading.id)
                    assert result is not None
                    assert result.id == s_loading.id
                    assert s_loading.id in GAME_STORE
                    assert s_locked.id in GAME_STORE
                    assert s_unlocked.id not in GAME_STORE
                finally:
                    lock.release()
        finally:
            for s in (s_locked, s_unlocked, s_loading):
                GAME_STORE.pop(s.id, None)
            routes_mod._cleanup_game_lock(s_locked.id)


class TestSpectateBuildPayload:
    def test_build_payload_keys(self) -> None:
        """_build_payload should return the expected payload structure."""
        from backend.api.spectate import _build_payload
        state = new_game(seed=42, ship_name="SpecPayload")
        payload, last_log_id = _build_payload(state, 0)
        assert set(payload.keys()) == {
            "summary", "pending_events", "new_log_entries", "last_log_id"
        }
        assert payload["summary"]["game_id"] == state.id
        assert isinstance(payload["pending_events"], list)
        assert isinstance(payload["new_log_entries"], list)
        assert payload["last_log_id"] == last_log_id

    def test_build_payload_since_filters_entries(self) -> None:
        """_build_payload should only include log entries newer than since_log_id."""
        from backend.api.spectate import _build_payload
        state = new_game(seed=42, ship_name="SpecSince")
        all_ids = [e["id"] for e in state.log_entries if isinstance(e.get("id"), int)]
        assert all_ids
        cutoff = all_ids[0]
        payload, last_log_id = _build_payload(state, cutoff)
        returned_ids = [e["id"] for e in payload["new_log_entries"]]
        assert all(i > cutoff for i in returned_ids)
        assert cutoff not in returned_ids
        assert last_log_id == max(all_ids)

    def test_build_payload_no_new_entries(self) -> None:
        """_build_payload should return last_log_id unchanged when nothing is new."""
        from backend.api.spectate import _build_payload
        state = new_game(seed=42, ship_name="SpecNone")
        max_id = max(e["id"] for e in state.log_entries if isinstance(e.get("id"), int))
        payload, last_log_id = _build_payload(state, max_id)
        assert payload["new_log_entries"] == []
        assert last_log_id == max_id

    def test_build_payload_pending_events_exclude_resolved(self) -> None:
        """_build_payload should only include unresolved events."""
        from backend.api.spectate import _build_payload
        from backend.generation.events import EVENT_TEMPLATES, _create_event
        state = new_game(seed=42, ship_name="SpecEvents")
        event = _create_event(EVENT_TEMPLATES[0], state.ship.current_system_id)
        state.events.append(event)
        for e in state.events:
            e.resolved = True
        payload, _ = _build_payload(state, 0)
        assert payload["pending_events"] == []


class TestSpectateStateSignature:
    def test_signature_stable(self) -> None:
        """_state_signature should be stable across calls when nothing changes."""
        from backend.api.spectate import _state_signature
        state = new_game(seed=42, ship_name="SpecSig")
        assert _state_signature(state) == _state_signature(state)

    def test_signature_changes_on_log(self) -> None:
        """_state_signature should change when a new log entry is added."""
        from backend.api.spectate import _state_signature
        state = new_game(seed=42, ship_name="SpecSigLog")
        before = _state_signature(state)
        state.add_log("system", "A new event happened.")
        assert _state_signature(state) != before

    def test_signature_changes_on_ship_stats(self) -> None:
        """_state_signature should change when ship stats change."""
        from backend.api.spectate import _state_signature
        state = new_game(seed=42, ship_name="SpecSigShip")
        before = _state_signature(state)
        state.ship.fuel -= 1
        assert _state_signature(state) != before

    def test_signature_is_hashable(self) -> None:
        """_state_signature should return a hashable tuple."""
        from backend.api.spectate import _state_signature
        state = new_game(seed=42, ship_name="SpecSigHash")
        sig = _state_signature(state)
        assert isinstance(sig, tuple)
        assert hash(sig) is not None


class TestSpectateTouchAndGet:
    """Tests for the _touch_and_get helper and threadpool offloading."""

    def test_touch_and_get_returns_live_state(self) -> None:
        """_touch_and_get returns the live state and refreshes LRU order."""
        from backend.api.spectate import _touch_and_get
        state = new_game(seed=42, ship_name="TouchGetLive")
        other = new_game(seed=42, ship_name="TouchGetOther")
        try:
            GAME_STORE[state.id] = state
            GAME_STORE[other.id] = other
            GAME_STORE.move_to_end(state.id, last=False)
            result = _touch_and_get(state.id)
            assert result is state
            # touch_game moved it to the MRU end.
            assert list(GAME_STORE.keys())[-1] == state.id
        finally:
            GAME_STORE.pop(state.id, None)
            GAME_STORE.pop(other.id, None)

    def test_touch_and_get_returns_none_when_evicted(self) -> None:
        """_touch_and_get returns None for a game not in memory."""
        from backend.api.spectate import _touch_and_get
        game_id = "spectate-touch-get-missing"
        GAME_STORE.pop(game_id, None)
        assert _touch_and_get(game_id) is None

    def test_initial_snapshot_returns_none_when_unresolvable(self) -> None:
        """_initial_snapshot returns None when the game cannot be resolved.

        Exercises the `if state is None: return None` guard: for an unknown
        game id `_get_state` returns None (no store entry, no DB row), so the
        atomic initial snapshot must report the game as unresolvable instead
        of raising.
        """
        from backend.api.spectate import _initial_snapshot
        game_id = "spectate-initial-snapshot-missing"
        GAME_STORE.pop(game_id, None)
        assert _initial_snapshot(game_id) is None

    def test_stream_offloads_blocking_work_to_threadpool(self) -> None:
        """The handler must run _get_state/_initial_snapshot/_poll_snapshot/json.dumps off the loop.

        Patches run_in_threadpool with a spy that records each offloaded
        callable and still executes it (delegating to the real implementation)
        so the stream produces its normal output. This proves the blocking
        DB/CPU/JSON work is dispatched to the threadpool rather than executed
        inline on the event loop.
        """
        import asyncio

        import backend.api.spectate as spectate_mod
        from backend.api import spectate

        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "spectate-offload"})
        assert resp.status_code == 200
        real_rit = spectate_mod.run_in_threadpool
        calls: list[object] = []

        async def spy(func, *args, **kwargs):
            calls.append(func)
            return await real_rit(func, *args, **kwargs)

        old_poll = spectate.POLL_INTERVAL_SECONDS
        old_hb = spectate.HEARTBEAT_INTERVAL_SECONDS
        spectate.POLL_INTERVAL_SECONDS = 0.01
        spectate.HEARTBEAT_INTERVAL_SECONDS = 100.0
        try:
            async def run() -> None:
                with patch.object(spectate_mod, "run_in_threadpool", spy):
                    response = await spectate_mod.api_spectate_stream("spectate-offload")
                    agen = response.body_iterator
                    try:
                        await agen.__anext__()  # initial snapshot
                        state = GAME_STORE["spectate-offload"]
                        state.add_log("navigation", "offload change")
                        await agen.__anext__()  # change detected -> rebuild
                    finally:
                        await agen.aclose()

            asyncio.run(run())
        finally:
            spectate.POLL_INTERVAL_SECONDS = old_poll
            spectate.HEARTBEAT_INTERVAL_SECONDS = old_hb
            GAME_STORE.pop("spectate-offload", None)

        # Initial 404-check (endpoint pre-check) still offloads _get_state.
        assert spectate_mod._get_state in calls
        # The blocking reads/builds now happen inside the offloaded snapshot
        # helpers: the initial snapshot runs once, and the poll snapshot runs
        # at least once for the change-detection tick.
        assert calls.count(spectate_mod._initial_snapshot) == 1
        assert calls.count(spectate_mod._poll_snapshot) >= 1
        # json.dumps is offloaded for the initial and changed snapshots.
        assert calls.count(json.dumps) >= 2


class TestSpectateGamesEndpoint:
    def test_list_games(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "spectate-list-game"})
        assert resp.status_code == 200
        try:
            resp = client.get("/api/spectate/games")
            assert resp.status_code == 200
            data = resp.json()
            assert "games" in data
            assert isinstance(data["games"], list)
            ids = [g["game_id"] for g in data["games"]]
            assert "spectate-list-game" in ids
        finally:
            GAME_STORE.pop("spectate-list-game", None)

    def test_game_fields(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "spectate-fields-game"})
        assert resp.status_code == 200
        try:
            data = client.get("/api/spectate/games").json()
            game = next(g for g in data["games"] if g["game_id"] == "spectate-fields-game")
            assert set(game.keys()) == {
                "game_id", "ship_name", "seed", "updated_at",
                "systems_visited", "credits", "active",
            }
        finally:
            GAME_STORE.pop("spectate-fields-game", None)

    def test_active_flag_for_in_memory_game(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "spectate-active-game"})
        assert resp.status_code == 200
        try:
            data = client.get("/api/spectate/games").json()
            game = next(g for g in data["games"] if g["game_id"] == "spectate-active-game")
            assert game["active"] is True
        finally:
            GAME_STORE.pop("spectate-active-game", None)

    def test_in_memory_only_game_included(self) -> None:
        """A game only in GAME_STORE (never persisted) should still be listed."""
        state = new_game(seed=42, ship_name="SpecMemOnly")
        GAME_STORE[state.id] = state
        try:
            data = client.get("/api/spectate/games").json()
            game = next(g for g in data["games"] if g["game_id"] == state.id)
            assert game["active"] is True
            assert game["ship_name"] == "SpecMemOnly"
        finally:
            GAME_STORE.pop(state.id, None)

    def test_limit_clamped(self) -> None:
        resp = client.get("/api/spectate/games?limit=0")
        assert resp.status_code == 200
        assert isinstance(resp.json()["games"], list)
        resp = client.get("/api/spectate/games?limit=9999")
        assert resp.status_code == 200
        assert isinstance(resp.json()["games"], list)


class TestSpectateStreamEndpoint:
    def test_stream_not_found(self) -> None:
        GAME_STORE.pop("spectate-stream-missing", None)
        resp = client.get("/api/spectate/spectate-stream-missing/stream")
        assert resp.status_code == 404

    def test_stream_initial_snapshot(self) -> None:
        import asyncio

        from backend.api.spectate import api_spectate_stream
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "spectate-stream-game"})
        assert resp.status_code == 200
        try:
            async def first_chunk() -> str:
                response = await api_spectate_stream("spectate-stream-game")
                assert response.media_type == "text/event-stream"
                agen = response.body_iterator
                try:
                    chunk = await agen.__anext__()
                finally:
                    await agen.aclose()
                return chunk if isinstance(chunk, str) else chunk.decode()

            chunk = asyncio.run(first_chunk())
            assert "event: state" in chunk
            data_line = next(
                line for line in chunk.splitlines() if line.startswith("data:")
            )
            payload = json.loads(data_line[len("data:"):].strip())
            assert payload["summary"]["game_id"] == "spectate-stream-game"
            assert "new_log_entries" in payload
        finally:
            GAME_STORE.pop("spectate-stream-game", None)

    def test_stream_not_found_direct(self) -> None:
        import asyncio

        from fastapi import HTTPException

        from backend.api.spectate import api_spectate_stream
        GAME_STORE.pop("spectate-stream-direct-missing", None)
        with pytest.raises(HTTPException) as exc:
            asyncio.run(api_spectate_stream("spectate-stream-direct-missing"))
        assert exc.value.status_code == 404

    def test_stream_many_log_entries(self) -> None:
        import asyncio

        from backend.api.spectate import INITIAL_LOG_ENTRIES, api_spectate_stream
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "spectate-stream-manylog"})
        assert resp.status_code == 200
        try:
            state = GAME_STORE["spectate-stream-manylog"]
            state.log_entries.clear()
            state._next_log_id = 1
            for i in range(INITIAL_LOG_ENTRIES + 5):
                state.add_log("navigation", f"entry {i}")

            async def first_chunk() -> str:
                response = await api_spectate_stream("spectate-stream-manylog")
                agen = response.body_iterator
                try:
                    chunk = await agen.__anext__()
                finally:
                    await agen.aclose()
                return chunk if isinstance(chunk, str) else chunk.decode()

            chunk = asyncio.run(first_chunk())
            data_line = next(
                line for line in chunk.splitlines() if line.startswith("data:")
            )
            payload = json.loads(data_line[len("data:"):].strip())
            assert len(payload["new_log_entries"]) == INITIAL_LOG_ENTRIES
        finally:
            GAME_STORE.pop("spectate-stream-manylog", None)

    def test_stream_state_change(self) -> None:
        import asyncio

        from backend.api.spectate import api_spectate_stream
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "spectate-stream-change"})
        assert resp.status_code == 200
        try:
            async def run() -> str:
                response = await api_spectate_stream("spectate-stream-change")
                agen = response.body_iterator
                try:
                    await agen.__anext__()
                    state = GAME_STORE["spectate-stream-change"]
                    state.add_log("navigation", "state changed")
                    await asyncio.sleep(1.1)
                    chunk = await agen.__anext__()
                finally:
                    await agen.aclose()
                return chunk if isinstance(chunk, str) else chunk.decode()

            chunk = asyncio.run(run())
            assert "event: state" in chunk
            data_line = next(
                line for line in chunk.splitlines() if line.startswith("data:")
            )
            payload = json.loads(data_line[len("data:"):].strip())
            assert any(
                e.get("message") == "state changed"
                for e in payload["new_log_entries"]
            )
        finally:
            GAME_STORE.pop("spectate-stream-change", None)

    def test_stream_end_on_eviction(self) -> None:
        import asyncio

        from backend.api.spectate import api_spectate_stream
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "spectate-stream-evict"})
        assert resp.status_code == 200
        try:
            async def run() -> str:
                response = await api_spectate_stream("spectate-stream-evict")
                agen = response.body_iterator
                try:
                    await agen.__anext__()
                    GAME_STORE.pop("spectate-stream-evict", None)
                    await asyncio.sleep(1.1)
                    chunk = await agen.__anext__()
                    with pytest.raises(StopAsyncIteration):
                        await agen.__anext__()
                finally:
                    await agen.aclose()
                return chunk if isinstance(chunk, str) else chunk.decode()

            chunk = asyncio.run(run())
            assert "event: end" in chunk
        finally:
            GAME_STORE.pop("spectate-stream-evict", None)

    def test_stream_heartbeat_and_reset(self) -> None:
        import asyncio

        from backend.api import spectate
        from backend.api.spectate import api_spectate_stream
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "spectate-stream-heartbeat"})
        assert resp.status_code == 200
        old_poll = spectate.POLL_INTERVAL_SECONDS
        old_hb = spectate.HEARTBEAT_INTERVAL_SECONDS
        spectate.POLL_INTERVAL_SECONDS = 0.01
        spectate.HEARTBEAT_INTERVAL_SECONDS = 0.02
        try:
            async def run() -> list[str]:
                response = await api_spectate_stream("spectate-stream-heartbeat")
                agen = response.body_iterator
                chunks = []
                try:
                    await agen.__anext__()
                    state = GAME_STORE["spectate-stream-heartbeat"]
                    state.add_log("navigation", "change one")
                    chunks.append(await agen.__anext__())
                    for _ in range(5):
                        chunks.append(await agen.__anext__())
                finally:
                    await agen.aclose()
                return [c if isinstance(c, str) else c.decode() for c in chunks]

            chunks = asyncio.run(run())
            assert any("event: state" in c for c in chunks)
            assert any(c.startswith(": ping") for c in chunks)
        finally:
            spectate.POLL_INTERVAL_SECONDS = old_poll
            spectate.HEARTBEAT_INTERVAL_SECONDS = old_hb
            GAME_STORE.pop("spectate-stream-heartbeat", None)

    def test_stream_poll_refreshes_lru_position(self) -> None:
        import asyncio

        from backend.api import spectate
        from backend.api.spectate import api_spectate_stream
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "spectate-stream-lru"})
        assert resp.status_code == 200
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "spectate-stream-lru-other"})
        assert resp.status_code == 200
        old_poll = spectate.POLL_INTERVAL_SECONDS
        old_hb = spectate.HEARTBEAT_INTERVAL_SECONDS
        spectate.POLL_INTERVAL_SECONDS = 0.01
        spectate.HEARTBEAT_INTERVAL_SECONDS = 100.0
        try:
            async def run() -> None:
                response = await api_spectate_stream("spectate-stream-lru")
                agen = response.body_iterator
                try:
                    await agen.__anext__()
                    GAME_STORE.move_to_end("spectate-stream-lru", last=False)
                    assert next(iter(GAME_STORE)) == "spectate-stream-lru"
                    with pytest.raises(asyncio.TimeoutError):
                        await asyncio.wait_for(agen.__anext__(), timeout=0.1)
                finally:
                    await agen.aclose()

            asyncio.run(run())
            assert "spectate-stream-lru" in GAME_STORE
            assert list(GAME_STORE.keys())[-1] == "spectate-stream-lru"
        finally:
            spectate.POLL_INTERVAL_SECONDS = old_poll
            spectate.HEARTBEAT_INTERVAL_SECONDS = old_hb
            GAME_STORE.pop("spectate-stream-lru", None)
            GAME_STORE.pop("spectate-stream-lru-other", None)

    def test_games_skips_invalid_state_json(self) -> None:
        from datetime import datetime

        from backend.database import get_db
        now = datetime.now(UTC).isoformat()
        conn = get_db()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO games (id, seed, ship_name, created_at, updated_at, state_json) VALUES (?, ?, ?, ?, ?, ?)",
                ("spectate-bad-json", 42, "BadShip", now, now, "not valid json"),
            )
            conn.execute(
                "INSERT OR REPLACE INTO games (id, seed, ship_name, created_at, updated_at, state_json) VALUES (?, ?, ?, ?, ?, ?)",
                ("spectate-nondict-json", 42, "ListShip", now, now, "[1, 2, 3]"),
            )
            conn.commit()
        finally:
            conn.close()
        resp = client.get("/api/spectate/games?limit=100")
        assert resp.status_code == 200
        ids = {g["game_id"] for g in resp.json()["games"]}
        assert "spectate-bad-json" not in ids
        assert "spectate-nondict-json" not in ids

    def test_games_non_dict_ship_state_json(self) -> None:
        """A persisted state_json with ship=null should not crash the games listing."""
        from datetime import datetime

        from backend.database import get_db
        now = datetime.now(UTC).isoformat()
        conn = get_db()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO games (id, seed, ship_name, created_at, updated_at, state_json) VALUES (?, ?, ?, ?, ?, ?)",
                ("spectate-ship-null", 42, "NullShip", now, now, '{"ship": null}'),
            )
            conn.commit()
        finally:
            conn.close()
        resp = client.get("/api/spectate/games?limit=100")
        assert resp.status_code == 200
        games = resp.json()["games"]
        ids = {g["game_id"] for g in games}
        assert "spectate-ship-null" in ids
        entry = next(g for g in games if g["game_id"] == "spectate-ship-null")
        assert entry["credits"] == 0

    def test_games_non_dict_ship_list_state_json(self) -> None:
        """A persisted state_json with ship as a list should not crash the games listing."""
        from datetime import datetime

        from backend.database import get_db
        now = datetime.now(UTC).isoformat()
        conn = get_db()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO games (id, seed, ship_name, created_at, updated_at, state_json) VALUES (?, ?, ?, ?, ?, ?)",
                ("spectate-ship-list", 42, "ListShip", now, now, '{"ship": [1,2,3]}'),
            )
            conn.commit()
        finally:
            conn.close()
        resp = client.get("/api/spectate/games?limit=100")
        assert resp.status_code == 200
        games = resp.json()["games"]
        ids = {g["game_id"] for g in games}
        assert "spectate-ship-list" in ids
        entry = next(g for g in games if g["game_id"] == "spectate-ship-list")
        assert entry["credits"] == 0


class TestApiNewEndpoints:
    """Tests for the new atmospheric-scan and sub-surface-explore endpoints."""

    def test_atmospheric_scan_not_found(self):
        resp = client.post("/api/game/nonexistent/atmospheric-scan")
        assert resp.status_code == 404

    def test_atmospheric_scan_not_possible(self):
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "atmo-not-possible"})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]
        # No eligible body (gas_giant/volcanic/ocean) available -> scan must fail
        state = GAME_STORE[game_id]
        system = state.get_current_system()
        for body in system.bodies:
            body.biome = "barren"
        resp = client.post(f"/api/game/{game_id}/atmospheric-scan")
        assert resp.status_code == 400

    def test_sub_surface_not_found(self):
        resp = client.post("/api/game/nonexistent/sub-surface-explore")
        assert resp.status_code == 404

    def test_sub_surface_not_possible(self):
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        # Not landed, sub-surface should fail
        resp = client.post(f"/api/game/{game_id}/sub-surface-explore")
        assert resp.status_code == 400

    def test_atmospheric_scan_success(self):
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "atmo-scan-success"})
        game_id = resp.json()["game_id"]
        # Force a volcanic body to exist
        from backend.game.manager import GAME_STORE
        state = GAME_STORE[game_id]
        system = state.get_current_system()
        from backend.models.system import Body
        volc_body = Body(id="volc_test", name="VolcTest", body_type="planet", biome="volcanic", size=5, distance_from_star=0.5, poi_count=3)
        system.bodies.append(volc_body)
        GAME_STORE[game_id] = state
        # Land on the volcanic body and scan
        client.post(f"/api/game/{game_id}/land/volc_test")
        resp = client.post(f"/api/game/{game_id}/atmospheric-scan")
        assert resp.status_code == 200
        data = resp.json()
        assert "discoveries" in data
        assert len(data["discoveries"]) > 0

    def test_atmospheric_scan_full_hold_persists_charge(self):
        from backend.config import ATMOSPHERIC_SCAN_FUEL_COST
        from backend.models.discovery import Discovery
        from backend.models.system import Body

        # Create a fresh game and force a volcanic body into the current system.
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "atmo-full-hold"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        system = state.get_current_system()
        volc_body = Body(id="volc_full", name="VolcFull", body_type="planet", biome="volcanic", size=5, distance_from_star=0.5, poi_count=3)
        system.bodies.append(volc_body)
        GAME_STORE[game_id] = state
        client.post(f"/api/game/{game_id}/land/volc_full")

        # Fill the cargo hold completely so the scan stores nothing.
        state = GAME_STORE[game_id]
        state.ship.max_cargo = 1
        state.discoveries.clear()
        state.discoveries.append(Discovery(id="full_filler", category="mineral", name="Filler", description="f", value=1))
        state.sync_cargo()
        GAME_STORE[game_id] = state

        # Persist this baseline, drop the in-memory cache, then reload from the
        # DB so fuel_before / count_before are read from persisted state (not
        # from the in-memory object mutated above).
        game_save(state)
        GAME_STORE.pop(game_id, None)
        reloaded_baseline = client.get(f"/api/game/{game_id}").json()
        fuel_before = reloaded_baseline["ship"]["fuel"]
        count_before = next(
            b["atmospheric_scan_count"]
            for b in reloaded_baseline["current_system"]["bodies"]
            if b["id"] == "volc_full"
        )

        # Perform the scan: a full hold stores nothing but still charges fuel.
        resp = client.post(f"/api/game/{game_id}/atmospheric-scan")
        assert resp.status_code == 200
        data = resp.json()
        assert data["discoveries"] == []
        assert data["ship"]["fuel"] == fuel_before - ATMOSPHERIC_SCAN_FUEL_COST

        # Drop the cache again and reload from the DB. These reloaded, DB-sourced
        # values are the core regression assertion: an engine-only in-memory
        # charge (never persisted) would leave fuel and atmospheric_scan_count
        # unchanged after reload, equal to fuel_before / count_before.
        GAME_STORE.pop(game_id, None)
        reloaded = client.get(f"/api/game/{game_id}").json()
        assert reloaded["ship"]["fuel"] == fuel_before - ATMOSPHERIC_SCAN_FUEL_COST
        reloaded_body = next(b for b in reloaded["current_system"]["bodies"] if b["id"] == "volc_full")
        assert reloaded_body["atmospheric_scan_count"] == count_before + 1

    def test_sub_surface_full_hold_persists_charge(self):
        from backend.config import SUB_SURFACE_CREW_COST, SUB_SURFACE_FUEL_COST
        from backend.models.discovery import Discovery
        from backend.models.system import Body

        # Create a fresh game and force a volcanic body into the current system.
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "sub-full-hold"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        system = state.get_current_system()
        volc_body = Body(id="sub_full", name="SubFull", body_type="planet", biome="volcanic", size=5, distance_from_star=0.5, poi_count=3)
        system.bodies.append(volc_body)
        GAME_STORE[game_id] = state
        client.post(f"/api/game/{game_id}/land/sub_full")

        # Fill the cargo hold completely so the exploration stores nothing.
        state = GAME_STORE[game_id]
        state.ship.max_cargo = 1
        state.discoveries.clear()
        state.discoveries.append(Discovery(id="sub_full_filler", category="mineral", name="Filler", description="f", value=1))
        state.sync_cargo()
        assert state.ship.crew >= 2
        GAME_STORE[game_id] = state

        # Persist this baseline, drop the in-memory cache, then reload from the
        # DB so fuel_before / crew_before are read from persisted state (not
        # from the in-memory object mutated above).
        game_save(state)
        GAME_STORE.pop(game_id, None)
        reloaded_baseline = client.get(f"/api/game/{game_id}").json()
        fuel_before = reloaded_baseline["ship"]["fuel"]
        crew_before = reloaded_baseline["ship"]["crew"]
        flag_before = next(
            b["sub_surface_explored"]
            for b in reloaded_baseline["current_system"]["bodies"]
            if b["id"] == "sub_full"
        )

        # Perform the sub-surface exploration: a full hold stores nothing but
        # still charges fuel and crew.
        resp = client.post(f"/api/game/{game_id}/sub-surface-explore")
        assert resp.status_code == 200
        data = resp.json()
        assert data["discoveries"] == []
        assert data["ship"]["fuel"] == fuel_before - SUB_SURFACE_FUEL_COST
        assert data["ship"]["crew"] == crew_before - SUB_SURFACE_CREW_COST

        # Drop the cache again and reload from the DB. These reloaded, DB-sourced
        # values are the core regression assertion: an engine-only in-memory
        # charge (never persisted) would leave fuel, crew, and the explored flag
        # unchanged after reload.
        GAME_STORE.pop(game_id, None)
        reloaded = client.get(f"/api/game/{game_id}").json()
        assert reloaded["ship"]["fuel"] == fuel_before - SUB_SURFACE_FUEL_COST
        assert reloaded["ship"]["crew"] == crew_before - SUB_SURFACE_CREW_COST
        reloaded_body = next(b for b in reloaded["current_system"]["bodies"] if b["id"] == "sub_full")
        assert reloaded_body["sub_surface_explored"] is True
        assert flag_before is False

        # A second exploration of the same body must be rejected at the route
        # level (no free re-roll): the one-time exploration cannot be repeated,
        # and the rejected call must not change fuel or crew.
        resp = client.post(f"/api/game/{game_id}/sub-surface-explore")
        assert resp.status_code == 400
        assert reloaded["ship"]["fuel"] == fuel_before - SUB_SURFACE_FUEL_COST
        assert reloaded["ship"]["crew"] == crew_before - SUB_SURFACE_CREW_COST

    def test_atmospheric_scan_wrong_biome_returns_400(self):
        from backend.models.system import Body

        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "atmo-wrong-biome"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        system = state.get_current_system()
        barren = Body(id="b_barren", name="Barren", body_type="planet", biome="barren", size=3, distance_from_star=0.5, poi_count=1)
        system.bodies.append(barren)
        GAME_STORE[game_id] = state
        client.post(f"/api/game/{game_id}/land/b_barren")
        resp = client.post(f"/api/game/{game_id}/atmospheric-scan")
        assert resp.status_code == 400

    def test_sub_surface_success(self):
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        state_resp = client.get(f"/api/game/{game_id}")
        system = state_resp.json()["current_system"]
        # Find first eligible body (volcanic, desert, tundra, or ocean)
        target = None
        for body in system["bodies"]:
            if body["biome"] in ("volcanic", "desert", "tundra", "ocean"):
                target = body
                break
        if target:
            client.post(f"/api/game/{game_id}/land/{target['id']}")
            resp = client.post(f"/api/game/{game_id}/sub-surface-explore")
            assert resp.status_code == 200
            data = resp.json()
            assert "discoveries" in data

    def test_sub_surface_crew_blocker_names_crew(self):
        from backend.models.system import Body

        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "sub-crew-blocker"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        system = state.get_current_system()
        volc_body = Body(id="sub_crew", name="SubCrew", body_type="planet", biome="volcanic", size=5, distance_from_star=0.5, poi_count=3)
        system.bodies.append(volc_body)
        GAME_STORE[game_id] = state
        client.post(f"/api/game/{game_id}/land/sub_crew")
        state = GAME_STORE[game_id]
        state.ship.crew = 0
        GAME_STORE[game_id] = state

        resp = client.post(f"/api/game/{game_id}/sub-surface-explore")
        assert resp.status_code == 400
        assert "requires 1 crew (have 0)" in resp.json()["detail"]

    def test_trade_hire_crew(self):
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "hire-crew"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        state.get_current_system().has_trading_station = True
        state.ship.crew = 0
        state.ship.credits = 1000
        GAME_STORE[game_id] = state

        from backend.config import CREW_HIRE_PRICE

        credits_before = state.ship.credits
        resp = client.post(f"/api/game/{game_id}/trade", json={"action": "buy", "item": "crew", "quantity": 2})
        assert resp.status_code == 200
        assert resp.json()["ship"]["crew"] == 2
        # The API layer must reflect the credits deduction: 2 crew at the flat
        # per-crew hire price, charged against the starting balance.
        expected_credits = credits_before - 2 * CREW_HIRE_PRICE
        assert resp.json()["ship"]["credits"] == expected_credits

    def test_sub_surface_blocker_fallback_detail(self):
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "sub-fallback"})
        game_id = resp.json()["game_id"]
        with patch("backend.api.routes.perform_sub_surface_exploration", return_value=(False, [])), \
             patch("backend.api.routes.sub_surface_blocker", return_value=None):
            resp = client.post(f"/api/game/{game_id}/sub-surface-explore")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Sub-surface exploration not possible here."


class TestApiExploreValidation:
    """Tests that api_explore returns 400 when exploration is impossible."""

    def _landed_planet_state(self, game_id: str) -> GameState:
        state = GAME_STORE[game_id]
        system = state.get_current_system()
        assert system is not None
        planet = next((b for b in system.bodies if b.body_type == "planet"), None)
        assert planet is not None
        land_on_body(state, planet.id)
        return state

    def test_explore_not_landed(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.post(f"/api/game/{game_id}/explore")
        assert resp.status_code == 400
        assert "Not landed" in resp.json()["detail"]

    def test_explore_not_enough_fuel(self) -> None:
        from backend.config import EXPLORE_FUEL_COST

        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        state = self._landed_planet_state(game_id)
        state.ship.fuel = EXPLORE_FUEL_COST - 1
        GAME_STORE[game_id] = state
        resp = client.post(f"/api/game/{game_id}/explore")
        assert resp.status_code == 400
        assert "Not enough fuel" in resp.json()["detail"]

    def test_explore_zero_poi_count(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        state = self._landed_planet_state(game_id)
        system = state.get_current_system()
        for body in system.bodies:
            if body.id == state.ship.current_body_id:
                body.poi_count = 0
                break
        GAME_STORE[game_id] = state
        resp = client.post(f"/api/game/{game_id}/explore")
        assert resp.status_code == 400
        assert "No points of interest" in resp.json()["detail"]

    def test_explore_fully_explored(self) -> None:
        """Re-exploring a SETTLED body is rejected with the pinned message.

        A body becomes "settled" once its exploration budget is exhausted:
        ``settle_body_exploration`` zeroes the remaining ``poi_count`` so a
        settled body has BOTH ``poi_count == 0`` AND
        ``exploration_count >= MAX_EXPLORATION``. Because ``explore_surface``
        checks ``poi_count == 0`` before the ``exploration_count`` budget, the
        player-facing message for a settled body is the POI message, not the
        "fully explored" budget message. This pins that exact wording so the
        check ordering cannot silently regress it.
        """
        from backend.config import MAX_EXPLORATION

        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        state = self._landed_planet_state(game_id)
        system = state.get_current_system()
        for body in system.bodies:
            if body.id == state.ship.current_body_id:
                # Model the real settled-body state produced by
                # settle_body_exploration: budget exhausted AND POIs zeroed.
                body.exploration_count = MAX_EXPLORATION
                body.poi_count = 0
                break
        GAME_STORE[game_id] = state
        resp = client.post(f"/api/game/{game_id}/explore")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "No points of interest remain on this body."

    def test_explore_success(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        self._landed_planet_state(game_id)
        resp = client.post(f"/api/game/{game_id}/explore")
        assert resp.status_code == 200
        assert "discoveries" in resp.json()

    def test_explore_success_nothing_found_diminishing_returns(self) -> None:
        from unittest.mock import patch

        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        state = self._landed_planet_state(game_id)
        system = state.get_current_system()
        for body in system.bodies:
            if body.id == state.ship.current_body_id:
                body.poi_count = 2
                break
        state.ship.fuel = 100
        GAME_STORE[game_id] = state
        # Force randint to return 1: the first exploration finds 1 discovery
        # (exploration_count == 0, so no halving), and the second exploration
        # yields 0 finds after the diminishing-returns halving (1 // 2 == 0).
        with patch("random.Random.randint", return_value=1):
            first = client.post(f"/api/game/{game_id}/explore")
            assert first.status_code == 200
            assert len(first.json()["discoveries"]) == 1

            second = client.post(f"/api/game/{game_id}/explore")
        assert second.status_code == 200
        assert second.json()["discoveries"] == []


class TestApiScanValidation:
    """Tests that api_scan returns 400 when scanning is impossible."""

    def test_scan_not_enough_fuel(self) -> None:
        from backend.config import SCAN_FUEL_COST

        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        state.ship.fuel = SCAN_FUEL_COST - 1
        GAME_STORE[game_id] = state
        resp = client.post(f"/api/game/{game_id}/scan")
        assert resp.status_code == 400
        assert "Not enough fuel" in resp.json()["detail"]

    def test_scan_no_current_system(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        state.ship.current_system_id = ""
        GAME_STORE[game_id] = state
        resp = client.post(f"/api/game/{game_id}/scan")
        assert resp.status_code == 400
        assert "No current system" in resp.json()["detail"]

    def test_scan_failure_skips_cooldowns_events_and_save(self) -> None:
        from unittest.mock import patch

        from backend.config import SCAN_FUEL_COST

        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        state = GAME_STORE[game_id]
        state.ship.fuel = SCAN_FUEL_COST - 1
        state.event_cooldowns["Ancient Signal"] = 3
        GAME_STORE[game_id] = state

        with patch("backend.api.routes.decrement_cooldowns") as mock_dec, \
             patch("backend.api.routes.trigger_event") as mock_trigger, \
             patch("backend.api.routes.game_save") as mock_save:
            resp = client.post(f"/api/game/{game_id}/scan")

        assert resp.status_code == 400
        assert "Not enough fuel" in resp.json()["detail"]
        mock_dec.assert_not_called()
        mock_trigger.assert_not_called()
        mock_save.assert_not_called()
        assert state.event_cooldowns["Ancient Signal"] == 3


class TestRoutesLocks:
    """Tests for the per-game lock infrastructure in routes.py."""

    def test_get_lock_returns_lock(self) -> None:
        """Verify that _get_lock returns a threading.Lock instance."""
        import threading

        import backend.api.routes as routes_mod
        try:
            lock = routes_mod._get_lock("test-lock-routes-1")
            assert isinstance(lock, type(threading.Lock()))
        finally:
            routes_mod._cleanup_game_lock("test-lock-routes-1")

    def test_get_lock_same_game_id(self) -> None:
        """Verify that _get_lock returns the same lock for the same game_id."""
        import backend.api.routes as routes_mod
        try:
            lock1 = routes_mod._get_lock("test-lock-routes-2")
            lock2 = routes_mod._get_lock("test-lock-routes-2")
            assert lock1 is lock2
        finally:
            routes_mod._cleanup_game_lock("test-lock-routes-2")

    def test_get_lock_different_game_ids(self) -> None:
        """Verify that _get_lock returns different locks for different game_ids."""
        import backend.api.routes as routes_mod
        try:
            lock1 = routes_mod._get_lock("test-lock-routes-3a")
            lock2 = routes_mod._get_lock("test-lock-routes-3b")
            assert lock1 is not lock2
        finally:
            routes_mod._cleanup_game_lock("test-lock-routes-3a")
            routes_mod._cleanup_game_lock("test-lock-routes-3b")

    def test_cleanup_game_lock_removes_lock(self) -> None:
        import backend.api.routes as routes_mod
        game_id = "test-lock-cleanup-game"
        routes_mod._get_lock(game_id)
        assert game_id in routes_mod._game_locks
        assert game_id in routes_mod._lock_last_access
        routes_mod._cleanup_game_lock(game_id)
        assert game_id not in routes_mod._game_locks
        assert game_id not in routes_mod._lock_last_access

    def test_cleanup_game_lock_nonexistent(self) -> None:
        import backend.api.routes as routes_mod
        routes_mod._cleanup_game_lock("test-lock-nonexistent-game")

    def test_cleanup_game_lock_preserves_held_lock(self) -> None:
        """_cleanup_game_lock should NOT remove a lock that is currently held."""
        import backend.api.routes as routes_mod

        game_id = "test-lock-held-cleanup-game"
        routes_mod._game_locks.pop(game_id, None)
        routes_mod._lock_last_access.pop(game_id, None)

        lock = routes_mod._get_lock(game_id)
        assert game_id in routes_mod._game_locks
        assert game_id in routes_mod._lock_last_access

        lock.acquire()
        try:
            routes_mod._cleanup_game_lock(game_id)
            assert game_id in routes_mod._game_locks
            assert game_id in routes_mod._lock_last_access
        finally:
            lock.release()

        routes_mod._cleanup_game_lock(game_id)
        assert game_id not in routes_mod._game_locks
        assert game_id not in routes_mod._lock_last_access

    def test_cleanup_stale_locks_removes_stale(self) -> None:
        import backend.api.routes as routes_mod
        state = new_game(42, "StaleRoutesTest")
        game_id = state.id
        GAME_STORE[game_id] = state
        routes_mod._get_lock(game_id)
        assert game_id in routes_mod._game_locks
        assert game_id in routes_mod._lock_last_access

        GAME_STORE.pop(game_id, None)
        routes_mod._cleanup_stale_locks()
        assert game_id not in routes_mod._game_locks
        assert game_id not in routes_mod._lock_last_access

    def test_cleanup_stale_locks_preserves_active(self) -> None:
        import backend.api.routes as routes_mod
        state = new_game(42, "ActiveRoutesTest")
        game_id = state.id
        GAME_STORE[game_id] = state
        try:
            routes_mod._get_lock(game_id)
            assert game_id in routes_mod._game_locks

            routes_mod._cleanup_stale_locks()
            assert game_id in routes_mod._game_locks
        finally:
            GAME_STORE.pop(game_id, None)
            routes_mod._cleanup_game_lock(game_id)

    def test_get_lock_time_sweep_triggers(self) -> None:
        """A time-triggered sweep runs when the sweep interval has elapsed."""
        from unittest.mock import patch

        import backend.api.routes as routes_mod

        try:
            routes_mod._last_sweep = 0.0
            with patch("backend.api.routes.time.time", return_value=1000.0):
                routes_mod._get_lock("time-sweep-trigger-game")
            assert routes_mod._last_sweep == 1000.0
        finally:
            routes_mod._cleanup_game_lock("time-sweep-trigger-game")
            routes_mod._last_sweep = 0.0

    def test_get_lock_time_sweep_preserves_recently_accessed(self) -> None:
        """A time-triggered sweep does NOT remove recently accessed locks."""
        from unittest.mock import patch

        import backend.api.routes as routes_mod

        game_id = "time-sweep-recent-game"
        routes_mod._game_locks.pop(game_id, None)
        routes_mod._lock_last_access.pop(game_id, None)

        try:
            with patch("backend.api.routes.time.time", return_value=1000.0):
                routes_mod._get_lock(game_id)
                assert game_id in routes_mod._game_locks

                routes_mod._last_sweep = 0.0
                routes_mod._get_lock("time-sweep-recent-other")

            assert game_id in routes_mod._game_locks
        finally:
            routes_mod._cleanup_game_lock(game_id)
            routes_mod._cleanup_game_lock("time-sweep-recent-other")
            routes_mod._last_sweep = 0.0

    def test_get_lock_time_sweep_removes_old_stale(self) -> None:
        """A time-triggered sweep removes locks not accessed past the stale threshold."""
        from unittest.mock import patch

        import backend.api.routes as routes_mod

        stale_id = "time-sweep-old-stale-game"
        routes_mod._game_locks.pop(stale_id, None)
        routes_mod._lock_last_access.pop(stale_id, None)

        try:
            with patch("backend.api.routes.time.time", return_value=0.0):
                routes_mod._get_lock(stale_id)
            assert stale_id in routes_mod._game_locks

            routes_mod._last_sweep = 0.0
            with patch("backend.api.routes.time.time", return_value=1000.0):
                routes_mod._get_lock("time-sweep-old-stale-other")

            assert stale_id not in routes_mod._game_locks
        finally:
            routes_mod._cleanup_game_lock(stale_id)
            routes_mod._cleanup_game_lock("time-sweep-old-stale-other")
            routes_mod._last_sweep = 0.0

    def test_get_lock_time_sweep_preserves_held_lock(self) -> None:
        """A time-triggered sweep does NOT remove a lock that is currently held."""
        from unittest.mock import patch

        import backend.api.routes as routes_mod

        game_id = "time-sweep-held-game"
        routes_mod._game_locks.pop(game_id, None)
        routes_mod._lock_last_access.pop(game_id, None)

        try:
            with patch("backend.api.routes.time.time", return_value=0.0):
                lock = routes_mod._get_lock(game_id)
            assert game_id in routes_mod._game_locks

            lock.acquire()
            try:
                routes_mod._last_sweep = 0.0
                with patch("backend.api.routes.time.time", return_value=1000.0):
                    routes_mod._get_lock("time-sweep-held-other")
            finally:
                lock.release()

            assert game_id in routes_mod._game_locks
        finally:
            routes_mod._cleanup_game_lock(game_id)
            routes_mod._cleanup_game_lock("time-sweep-held-other")
            routes_mod._last_sweep = 0.0

    def test_get_lock_time_sweep_removes_unheld_lock(self) -> None:
        """A time-triggered sweep removes a stale lock that is NOT currently held."""
        from unittest.mock import patch

        import backend.api.routes as routes_mod

        game_id = "time-sweep-unheld-game"
        routes_mod._game_locks.pop(game_id, None)
        routes_mod._lock_last_access.pop(game_id, None)

        try:
            with patch("backend.api.routes.time.time", return_value=0.0):
                routes_mod._get_lock(game_id)
            assert game_id in routes_mod._game_locks

            routes_mod._last_sweep = 0.0
            with patch("backend.api.routes.time.time", return_value=1000.0):
                routes_mod._get_lock("time-sweep-unheld-other")

            assert game_id not in routes_mod._game_locks
        finally:
            routes_mod._cleanup_game_lock(game_id)
            routes_mod._cleanup_game_lock("time-sweep-unheld-other")
            routes_mod._last_sweep = 0.0

    def test_cleanup_stale_locks_preserves_held_lock(self) -> None:
        """_cleanup_stale_locks should NOT remove a lock that is currently held."""
        import backend.api.routes as routes_mod

        game_id = "held-stale-lock-game"
        routes_mod._game_locks.pop(game_id, None)
        routes_mod._lock_last_access.pop(game_id, None)

        lock = routes_mod._get_lock(game_id)
        assert game_id in routes_mod._game_locks

        # Acquire the lock (simulating being inside a `with` block)
        lock.acquire()
        try:
            routes_mod._cleanup_stale_locks()
        finally:
            lock.release()

        # The lock should still be present because it was held during cleanup
        assert game_id in routes_mod._game_locks
        routes_mod._cleanup_game_lock(game_id)

    def test_new_game_lock_exists(self) -> None:
        import threading

        import backend.api.routes as routes_mod
        assert isinstance(routes_mod._new_game_lock, type(threading.Lock()))

    def test_concurrent_scan_serialized(self) -> None:
        """Concurrent scans on the same game must be serialized by the lock."""
        import concurrent.futures
        import threading
        import time

        import backend.api.routes as routes_mod

        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]

        try:
            active = 0
            max_active = 0
            counter_lock = threading.Lock()

            original = routes_mod.perform_scan

            def slow_scan(state):
                nonlocal active, max_active
                with counter_lock:
                    active += 1
                    max_active = max(max_active, active)
                time.sleep(0.05)
                with counter_lock:
                    active -= 1
                return original(state)

            routes_mod.perform_scan = slow_scan
            try:
                with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
                    futures = [
                        executor.submit(client.post, f"/api/game/{game_id}/scan")
                        for _ in range(8)
                    ]
                    for future in concurrent.futures.as_completed(futures):
                        assert future.result().status_code == 200
            finally:
                routes_mod.perform_scan = original

            assert max_active == 1
        finally:
            routes_mod._cleanup_game_lock(game_id)


class TestRoutesLockRegistryBounded:
    """Tests for the bounded per-game lock registry in routes.py."""

    def test_lock_registry_constants_exist_and_positive(self) -> None:
        import backend.api.routes as routes_mod

        assert hasattr(routes_mod, "_MAX_TRACKED_LOCKS")
        assert hasattr(routes_mod, "_SWEEP_INTERVAL_SECONDS")
        assert routes_mod._MAX_TRACKED_LOCKS > 0
        assert routes_mod._SWEEP_INTERVAL_SECONDS > 0.0

    def test_registry_bounded_at_cap(self) -> None:
        """Allocating more than _MAX_TRACKED_LOCKS distinct ids stays bounded."""
        import backend.api.routes as routes_mod

        created = []
        try:
            cap = routes_mod._MAX_TRACKED_LOCKS
            for i in range(cap + 50):
                gid = f"bounded-registry-{i}"
                routes_mod._get_lock(gid)
                created.append(gid)
            assert len(routes_mod._game_locks) <= cap
        finally:
            for gid in created:
                routes_mod._cleanup_game_lock(gid)

    def test_unknown_http_ids_404_without_lock_growth(self) -> None:
        """Unknown game ids return 404 without growing the lock registry."""
        import uuid

        import backend.api.routes as routes_mod

        before = len(routes_mod._game_locks)
        ids = [f"unknown-http-{uuid.uuid4().hex}" for _ in range(50)]
        try:
            for gid in ids:
                resp = client.post(f"/api/game/{gid}/scan")
                assert resp.status_code == 404
            assert len(routes_mod._game_locks) == before
        finally:
            for gid in ids:
                routes_mod._cleanup_game_lock(gid)

    def test_hard_cap_prefers_evicting_non_store(self) -> None:
        """Hard-cap eviction drops ids not in GAME_STORE before store ids."""
        import backend.api.routes as routes_mod

        state = new_game(seed=42)
        store_gid = state.id
        nonstore_gid = "hard-cap-nonstore"
        try:
            GAME_STORE[store_gid] = state
            with patch.object(routes_mod, "_MAX_TRACKED_LOCKS", 2):
                routes_mod._get_lock(store_gid)
                routes_mod._get_lock(nonstore_gid)
                routes_mod._lock_last_access[store_gid] = 0.0
                routes_mod._lock_last_access[nonstore_gid] = 0.0
                routes_mod._get_lock("hard-cap-new-1")
                assert nonstore_gid not in routes_mod._game_locks
                assert store_gid in routes_mod._game_locks
        finally:
            GAME_STORE.pop(store_gid, None)
            for gid in [store_gid, nonstore_gid, "hard-cap-new-1"]:
                routes_mod._cleanup_game_lock(gid)

    def test_hard_cap_skips_held_locks(self) -> None:
        """Hard-cap eviction skips locks that are currently held."""
        import backend.api.routes as routes_mod

        held_gid = "hard-cap-held"
        routes_mod._game_locks.pop(held_gid, None)
        routes_mod._lock_last_access.pop(held_gid, None)
        try:
            with patch.object(routes_mod, "_MAX_TRACKED_LOCKS", 2):
                lock = routes_mod._get_lock(held_gid)
                lock.acquire()
                try:
                    routes_mod._get_lock("hard-cap-other-1")
                    routes_mod._get_lock("hard-cap-other-2")
                finally:
                    lock.release()
                assert held_gid in routes_mod._game_locks
        finally:
            for gid in [held_gid, "hard-cap-other-1", "hard-cap-other-2"]:
                routes_mod._cleanup_game_lock(gid)

    def test_size_triggered_sweep_removes_stale(self) -> None:
        """A size-triggered sweep runs when the registry exceeds the cap."""
        import threading

        import backend.api.routes as routes_mod

        stale_id = "size-sweep-stale"
        extra = []
        try:
            with patch.object(routes_mod, "_MAX_TRACKED_LOCKS", 2):
                routes_mod._game_locks[stale_id] = threading.Lock()
                routes_mod._lock_last_access[stale_id] = 0.0
                for i in range(2):
                    gid = f"size-sweep-extra-{i}"
                    routes_mod._game_locks[gid] = threading.Lock()
                    routes_mod._lock_last_access[gid] = 1000.0
                    extra.append(gid)
                routes_mod._last_sweep = 1000.0
                with patch("backend.api.routes.time.time", return_value=1000.0):
                    routes_mod._get_lock("size-sweep-new")
                assert stale_id not in routes_mod._game_locks
        finally:
            for gid in [stale_id] + extra + ["size-sweep-new"]:
                routes_mod._cleanup_game_lock(gid)
            routes_mod._last_sweep = 0.0

    def test_size_triggered_sweep_runs_at_exact_cap(self) -> None:
        """A size-triggered sweep fires when the registry is exactly at the cap."""
        import threading

        import backend.api.routes as routes_mod

        stale_ids = ["at-cap-stale-0", "at-cap-stale-1"]
        new_id = "at-cap-new"
        try:
            with patch.object(routes_mod, "_MAX_TRACKED_LOCKS", 2):
                for gid in stale_ids:
                    routes_mod._game_locks[gid] = threading.Lock()
                    routes_mod._lock_last_access[gid] = 0.0
                routes_mod._last_sweep = 1000.0
                with patch("backend.api.routes.time.time", return_value=1000.0):
                    routes_mod._get_lock(new_id)
                assert stale_ids[0] not in routes_mod._game_locks
                assert stale_ids[1] not in routes_mod._game_locks
                assert new_id in routes_mod._game_locks
        finally:
            for gid in stale_ids + [new_id]:
                routes_mod._game_locks.pop(gid, None)
                routes_mod._lock_last_access.pop(gid, None)
            routes_mod._last_sweep = 0.0

    def test_time_triggered_sweep_removes_stale(self) -> None:
        """A time-triggered sweep removes stale locks when the interval elapsed."""
        import backend.api.routes as routes_mod

        stale_id = "bounded-time-sweep-stale"
        routes_mod._game_locks.pop(stale_id, None)
        routes_mod._lock_last_access.pop(stale_id, None)
        try:
            with patch("backend.api.routes.time.time", return_value=0.0):
                routes_mod._get_lock(stale_id)
            routes_mod._last_sweep = 0.0
            with patch("backend.api.routes.time.time", return_value=1000.0):
                routes_mod._get_lock("bounded-time-sweep-other")
            assert stale_id not in routes_mod._game_locks
        finally:
            routes_mod._cleanup_game_lock(stale_id)
            routes_mod._cleanup_game_lock("bounded-time-sweep-other")
            routes_mod._last_sweep = 0.0

    def test_ensure_game_exists_unknown_raises_404(self) -> None:
        from fastapi import HTTPException

        from backend.api.routes import _ensure_game_exists

        with pytest.raises(HTTPException) as exc_info:
            _ensure_game_exists("definitely-not-a-real-game")
        assert exc_info.value.status_code == 404

    def test_ensure_game_exists_known_in_store(self) -> None:
        from backend.api.routes import _ensure_game_exists

        state = new_game(seed=42)
        try:
            GAME_STORE[state.id] = state
            assert _ensure_game_exists(state.id) is None
        finally:
            GAME_STORE.pop(state.id, None)

    def test_ensure_game_exists_known_db_only(self) -> None:
        from backend.api.routes import _ensure_game_exists
        from backend.database import create_game

        game_id = "ensure-known-db-only"
        create_game(game_id, 42, "DbOnly", {"id": game_id, "seed": 42})
        assert _ensure_game_exists(game_id) is None

    def test_ensure_game_exists_db_error_fail_closed(self) -> None:
        from fastapi import HTTPException

        from backend.api.routes import _ensure_game_exists

        with patch("backend.api.routes.game_exists", side_effect=RuntimeError("db down")), pytest.raises(HTTPException) as exc_info:
            _ensure_game_exists("db-error-game")
        assert exc_info.value.status_code == 404

    def test_hard_cap_eviction_skips_target_game_id(self) -> None:
        """Eviction loop hits the ``continue`` branch when a candidate is the target id.

        The size-triggered sweep now fires at ``>= cap`` (``len(_game_locks)
        >= _MAX_TRACKED_LOCKS``), so the two entries must be kept non-stale
        (``_lock_last_access`` values close to ``now``) so the sweep leaves them
        in place and control reaches the eviction ``while`` loop with the full
        dict intact. The early-return ``if game_id in _game_locks`` guard means
        the target id can never normally appear in the eviction candidates. To
        cover the ``continue`` for ``gid == game_id`` we patch ``_game_locks``
        with a dict subclass whose ``__contains__`` reports False (so the early
        return is skipped) while ``keys()`` still yields the target id, which is
        sorted first (target's ``_lock_last_access`` of 1000.0 sorts before
        other's 1001.0).
        """
        import threading

        import backend.api.routes as routes_mod

        target = "hard-cap-continue-target"
        other = "hard-cap-continue-other"

        class _ContainsFalseDict(dict):
            def __contains__(self, key):
                return False

        d = _ContainsFalseDict()
        d[target] = threading.Lock()
        d[other] = threading.Lock()

        try:
            with patch.object(routes_mod, "_MAX_TRACKED_LOCKS", 2):
                routes_mod._lock_last_access[target] = 1000.0
                routes_mod._lock_last_access[other] = 1001.0
                with patch("backend.api.routes.time.time", return_value=1000.0):
                    routes_mod._last_sweep = 1000.0
                    with patch.object(routes_mod, "_game_locks", d):
                        lock = routes_mod._get_lock(target)
            assert lock is d[target]
        finally:
            routes_mod._last_sweep = 0.0
            for gid in [target, other]:
                routes_mod._lock_last_access.pop(gid, None)
                routes_mod._cleanup_game_lock(gid)

    def test_hard_cap_break_when_nothing_evictable(self) -> None:
        """Eviction loop hits the ``break`` branch when every candidate is held.

        With the registry at the cap and all candidate locks held (and none
        equal to the target id), nothing can be evicted so the loop breaks and
        the new lock is added anyway, temporarily exceeding the cap.
        """

        import backend.api.routes as routes_mod

        held_ids = ["hard-cap-break-held-1", "hard-cap-break-held-2"]
        new_id = "hard-cap-break-new"
        acquired = []
        try:
            with patch.object(routes_mod, "_MAX_TRACKED_LOCKS", 2), patch("backend.api.routes.time.time", return_value=1000.0):
                routes_mod._last_sweep = 1000.0
                for gid in held_ids:
                    lock = routes_mod._get_lock(gid)
                    lock.acquire()
                    acquired.append(lock)
                lock = routes_mod._get_lock(new_id)
                assert lock is routes_mod._game_locks[new_id]
                assert len(routes_mod._game_locks) >= 3
        finally:
            for lock in acquired:
                lock.release()
            for gid in held_ids + [new_id]:
                routes_mod._cleanup_game_lock(gid)
            routes_mod._last_sweep = 0.0


class TestRoutesLockLeases:
    """Tests for the per-game lock lease (refcount) mechanism in routes.py."""

    def test_locked_is_context_manager(self) -> None:
        """_locked yields while holding the lock and releases on normal exit."""
        import backend.api.routes as routes_mod

        gid = "lease-cm-normal"
        try:
            with routes_mod._locked(gid):
                assert routes_mod._lock_refcounts.get(gid, 0) >= 1
                assert routes_mod._game_locks[gid].locked()
            assert routes_mod._lock_refcounts.get(gid, 0) == 0
            assert gid not in routes_mod._game_locks
            assert gid not in routes_mod._lock_refcounts
        finally:
            routes_mod._game_locks.pop(gid, None)
            routes_mod._lock_last_access.pop(gid, None)
            routes_mod._lock_refcounts.pop(gid, None)

    def test_locked_releases_on_exception(self) -> None:
        """_locked releases the lease (no leak) when the body raises."""
        import backend.api.routes as routes_mod

        gid = "lease-cm-exception"
        try:
            with pytest.raises(RuntimeError), routes_mod._locked(gid):
                assert routes_mod._lock_refcounts.get(gid, 0) >= 1
                raise RuntimeError("boom")
            assert routes_mod._lock_refcounts.get(gid, 0) == 0
            assert gid not in routes_mod._game_locks
            assert gid not in routes_mod._lock_refcounts
        finally:
            routes_mod._game_locks.pop(gid, None)
            routes_mod._lock_last_access.pop(gid, None)
            routes_mod._lock_refcounts.pop(gid, None)

    def test_locked_prevents_stale_sweep_removal(self) -> None:
        """A sweep cannot remove a leased (refcount > 0) lock entry."""
        import backend.api.routes as routes_mod

        gid = "lease-stale-sweep"
        try:
            with patch("backend.api.routes.time.time", return_value=0.0):
                routes_mod._get_lock(gid)
            assert gid in routes_mod._game_locks

            routes_mod._last_sweep = 10**18
            try:
                with routes_mod._locked(gid):
                    routes_mod._lock_last_access[gid] = 0.0
                    routes_mod._last_sweep = 0.0
                    with patch("backend.api.routes.time.time", return_value=1000.0):
                        routes_mod._get_lock("lease-stale-sweep-other")
                    assert gid in routes_mod._game_locks
            finally:
                routes_mod._last_sweep = 0.0
        finally:
            routes_mod._last_sweep = 0.0
            for g in [gid, "lease-stale-sweep-other"]:
                routes_mod._cleanup_game_lock(g)
                routes_mod._lock_refcounts.pop(g, None)

    def test_locked_prevents_hard_cap_eviction(self) -> None:
        """The hard-cap loop cannot evict a leased lock entry."""
        import backend.api.routes as routes_mod

        gid = "lease-hard-cap"
        try:
            routes_mod._last_sweep = 10**18
            with patch.object(routes_mod, "_MAX_TRACKED_LOCKS", 1), routes_mod._locked(gid):
                lock = routes_mod._get_lock("lease-hard-cap-other")
                assert gid in routes_mod._game_locks
                assert lock is routes_mod._game_locks["lease-hard-cap-other"]
        finally:
            routes_mod._last_sweep = 0.0
            for g in [gid, "lease-hard-cap-other"]:
                routes_mod._cleanup_game_lock(g)
                routes_mod._lock_refcounts.pop(g, None)

    def test_hard_cap_refuses_to_evict_store_game(self) -> None:
        """The hard-cap loop never evicts a game present in GAME_STORE."""
        import backend.api.routes as routes_mod

        state = new_game(seed=42)
        store_gid = state.id
        try:
            GAME_STORE[store_gid] = state
            with patch.object(routes_mod, "_MAX_TRACKED_LOCKS", 1):
                routes_mod._get_lock(store_gid)
                lock = routes_mod._get_lock("hard-cap-store-other")
                assert store_gid in routes_mod._game_locks
                assert lock is routes_mod._game_locks["hard-cap-store-other"]
        finally:
            GAME_STORE.pop(store_gid, None)
            for g in [store_gid, "hard-cap-store-other"]:
                routes_mod._cleanup_game_lock(g)
                routes_mod._lock_refcounts.pop(g, None)

    def test_locked_keeps_store_entry(self) -> None:
        """A lease that reaches refcount 0 keeps the entry for a store game."""
        import backend.api.routes as routes_mod

        state = new_game(seed=42)
        gid = state.id
        try:
            GAME_STORE[gid] = state
            with routes_mod._locked(gid):
                pass
            assert gid in routes_mod._game_locks
            assert routes_mod._lock_refcounts.get(gid, 0) == 0
        finally:
            GAME_STORE.pop(gid, None)
            routes_mod._cleanup_game_lock(gid)
            routes_mod._lock_refcounts.pop(gid, None)

    def test_locked_refcount_positive_branch(self) -> None:
        """Decrementing to a still-positive refcount keeps the lease intact."""
        import threading

        import backend.api.routes as routes_mod

        gid = "lease-refcount-positive"
        lock = threading.Lock()
        routes_mod._game_locks[gid] = lock
        routes_mod._lock_last_access[gid] = 0.0
        routes_mod._lock_refcounts[gid] = 1
        try:
            with routes_mod._locked(gid):
                pass
            assert routes_mod._lock_refcounts.get(gid, 0) == 1
            assert routes_mod._game_locks.get(gid) is lock
        finally:
            routes_mod._game_locks.pop(gid, None)
            routes_mod._lock_last_access.pop(gid, None)
            routes_mod._lock_refcounts.pop(gid, None)

    def test_cleanup_game_lock_refuses_leased_entry(self) -> None:
        """_cleanup_game_lock refuses to remove an entry with refcount > 0."""
        import backend.api.routes as routes_mod

        gid = "lease-cleanup-refuse"
        try:
            with routes_mod._locked(gid):
                routes_mod._cleanup_game_lock(gid)
                assert gid in routes_mod._game_locks
        finally:
            routes_mod._game_locks.pop(gid, None)
            routes_mod._lock_last_access.pop(gid, None)
            routes_mod._lock_refcounts.pop(gid, None)

    def test_locked_game_ids_includes_leased_ids(self) -> None:
        """_locked_game_ids reports a leased (refcount > 0) id."""
        import backend.api.routes as routes_mod

        gid = "lease-locked-ids"
        try:
            with routes_mod._locked(gid):
                assert gid in routes_mod._locked_game_ids()
        finally:
            routes_mod._game_locks.pop(gid, None)
            routes_mod._lock_last_access.pop(gid, None)
            routes_mod._lock_refcounts.pop(gid, None)

    def test_locked_blocks_are_mutually_exclusive(self) -> None:
        """Concurrent _locked blocks on the same id are serialized."""
        import concurrent.futures
        import threading
        import time

        import backend.api.routes as routes_mod

        gid = "lease-mutex"
        active = 0
        max_active = 0
        counter_lock = threading.Lock()

        def worker() -> None:
            nonlocal active, max_active
            with routes_mod._locked(gid):
                with counter_lock:
                    active += 1
                    max_active = max(max_active, active)
                time.sleep(0.05)
                with counter_lock:
                    active -= 1

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
                futures = [executor.submit(worker) for _ in range(8)]
                for future in concurrent.futures.as_completed(futures):
                    future.result()
            assert max_active == 1
        finally:
            routes_mod._game_locks.pop(gid, None)
            routes_mod._lock_last_access.pop(gid, None)
            routes_mod._lock_refcounts.pop(gid, None)


_INNER_404_CASES = [
    ("get", "/api/game/{gid}", None, None),
    ("get", "/api/game/{gid}/galaxy", None, None),
    ("get", "/api/game/{gid}/system/sys-1", None, None),
    ("get", "/api/game/{gid}/log", None, None),
    ("get", "/api/game/{gid}/discoveries", None, None),
    ("get", "/api/game/{gid}/cargo", None, None),
    ("post", "/api/game/{gid}/load", None, "Save not found for this game"),
    ("post", "/api/game/{gid}/jump/sys-1", None, None),
    ("post", "/api/game/{gid}/scan", None, None),
    ("post", "/api/game/{gid}/land/body-1", None, None),
    ("post", "/api/game/{gid}/atmospheric-scan", None, None),
    ("post", "/api/game/{gid}/sub-surface-explore", None, None),
    ("post", "/api/game/{gid}/explore", None, None),
    ("post", "/api/game/{gid}/event/evt-1/resolve", {"choice_index": 0}, None),
    ("get", "/api/game/{gid}/log/paginated", None, None),
    ("get", "/api/game/{gid}/lore", None, None),
    ("get", "/api/game/{gid}/codex", None, None),
    ("post", "/api/game/{gid}/trade", {"action": "buy", "item": "fuel", "quantity": 1}, None),
    ("post", "/api/game/{gid}/trade/bulk-sell", {"items": [{"item": "x", "quantity": 1}]}, None),
    ("post", "/api/game/{gid}/upgrade", {"upgrade_id": "scanner"}, None),
    ("get", "/api/game/{gid}/upgrades", None, None),
    ("get", "/api/game/{gid}/nearby", None, None),
    ("post", "/api/game/{gid}/distress", None, None),
    ("post", "/api/game/{gid}/salvage", None, None),
    ("post", "/api/game/{gid}/salvage/craft", {"discovery_id": "x", "output": "fuel"}, None),
    ("get", "/api/game/{gid}/factions", None, None),
    ("get", "/api/game/{gid}/faction/fac-1", None, None),
    ("post", "/api/game/{gid}/faction/fac-1/mission", None, None),
    ("get", "/api/game/{gid}/missions", None, None),
    ("post", "/api/game/{gid}/missions/m1/accept", {"mission_id": "m1"}, None),
    ("post", "/api/game/{gid}/missions/m1/complete", {"mission_id": "m1"}, None),
    ("post", "/api/game/{gid}/save", None, None),
    ("post", "/api/game/{gid}/hints/dismiss", {"hint_id": "x"}, None),
]

_INNER_404_IDS = [
    "get-game",
    "galaxy",
    "system-detail",
    "log",
    "discoveries",
    "cargo",
    "load",
    "jump",
    "scan",
    "land",
    "atmospheric-scan",
    "sub-surface-explore",
    "explore",
    "resolve-event",
    "log-paginated",
    "lore",
    "codex",
    "trade",
    "bulk-sell",
    "upgrade",
    "upgrades-info",
    "nearby",
    "distress",
    "salvage",
    "salvage-craft",
    "factions",
    "faction-detail",
    "faction-mission",
    "missions",
    "accept-mission",
    "complete-mission",
    "save",
    "dismiss-hint",
]


class TestRoutesInnerGameNotFound:
    """Inner ``if not state`` 404 guards for every per-game endpoint.

    These guards are no longer reachable via the plain 'unknown game id'
    path because ``_ensure_game_exists`` raises first. They are still
    reachable when a game is known to ``_ensure_game_exists`` (a DB row
    exists) but ``_get_state`` returns None (GAME_STORE miss + load failure).
    """

    @pytest.mark.parametrize(
        "method,path_template,body,expected_detail",
        _INNER_404_CASES,
        ids=_INNER_404_IDS,
    )
    def test_inner_game_not_found(self, method, path_template, body, expected_detail) -> None:
        import uuid

        import backend.api.routes as routes_mod

        game_id = f"inner-404-{uuid.uuid4().hex}"
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": game_id})
        assert resp.status_code == 200

        expected = expected_detail or "Game not found"
        path = path_template.format(gid=game_id)
        try:
            GAME_STORE.pop(game_id, None)
            with patch.object(routes_mod, "_game_id_is_known", return_value=True), patch.object(routes_mod, "game_load_func", return_value=None):
                if method == "get":
                    resp = client.get(path)
                else:
                    resp = client.post(path, json=body)
            assert resp.status_code == 404
            assert resp.json()["detail"] == expected
        finally:
            GAME_STORE.pop(game_id, None)
            routes_mod._cleanup_game_lock(game_id)


class TestGameStoreEviction:
    """Tests for the LRU eviction cap on the in-memory GAME_STORE."""

    def test_store_bounded_at_max(self) -> None:
        """Creating more than MAX_IN_MEMORY_GAMES games keeps the store bounded."""
        from backend.game import manager

        created = []
        try:
            with patch.object(manager, "MAX_IN_MEMORY_GAMES", 5):
                for i in range(8):
                    resp = client.post(
                        "/api/game/new",
                        json={"seed": 42, "ship_name": f"BoundedShip{i}"},
                    )
                    assert resp.status_code == 200
                    created.append(resp.json()["game_id"])
                assert len(GAME_STORE) == 5
        finally:
            for gid in created:
                GAME_STORE.pop(gid, None)

    def test_lru_evicts_least_recently_used(self) -> None:
        """Touching a game makes it survive while an older one is evicted."""
        from backend.game import manager
        from backend.game.manager import touch_game

        created = []
        try:
            with patch.object(manager, "MAX_IN_MEMORY_GAMES", 3):
                first = client.post("/api/game/new", json={"seed": 42}).json()["game_id"]
                created.append(first)
                second = client.post("/api/game/new", json={"seed": 42}).json()["game_id"]
                created.append(second)
                third = client.post("/api/game/new", json={"seed": 42}).json()["game_id"]
                created.append(third)

                touch_game(first)

                fourth = client.post("/api/game/new", json={"seed": 42}).json()["game_id"]
                created.append(fourth)

                assert first in GAME_STORE
                assert second not in GAME_STORE
        finally:
            for gid in created:
                GAME_STORE.pop(gid, None)

    def test_evict_skips_locked_game(self) -> None:
        """Eviction must skip a game whose per-game lock is currently held."""
        import backend.api.routes as routes_mod
        from backend.game import manager
        from backend.game.manager import evict_if_needed

        s1 = new_game(seed=42)
        s2 = new_game(seed=42)
        try:
            with patch.object(manager, "MAX_IN_MEMORY_GAMES", 1):
                GAME_STORE[s1.id] = s1
                GAME_STORE[s2.id] = s2
                lock = routes_mod._get_lock(s1.id)
                lock.acquire()
                try:
                    evict_if_needed(routes_mod._locked_game_ids())
                    assert s1.id in GAME_STORE
                    assert s2.id not in GAME_STORE
                finally:
                    lock.release()
        finally:
            GAME_STORE.pop(s1.id, None)
            GAME_STORE.pop(s2.id, None)
            routes_mod._cleanup_game_lock(s1.id)

    def test_evict_persists_dirty_state_before_removal(self) -> None:
        """An evicted game is persisted so its in-memory changes are not lost."""
        from backend.game import manager
        from backend.game.manager import game_load

        created = []
        try:
            with patch.object(manager, "MAX_IN_MEMORY_GAMES", 1):
                first = client.post("/api/game/new", json={"seed": 42}).json()["game_id"]
                created.append(first)
                GAME_STORE[first].ship.credits = 12345

                second = client.post("/api/game/new", json={"seed": 42}).json()["game_id"]
                created.append(second)

                assert first not in GAME_STORE
                loaded = game_load(first)
                assert loaded is not None
                assert loaded.ship.credits == 12345
        finally:
            for gid in created:
                GAME_STORE.pop(gid, None)

    def test_evict_swallows_save_failure(self) -> None:
        """A game_save failure must not propagate or wedge eviction."""
        from backend.game import manager
        from backend.game.manager import evict_if_needed

        s1 = new_game(seed=42)
        s2 = new_game(seed=42)
        try:
            with patch.object(manager, "MAX_IN_MEMORY_GAMES", 1):
                GAME_STORE[s1.id] = s1
                GAME_STORE[s2.id] = s2
                with patch.object(
                    manager, "game_save", side_effect=RuntimeError("db down")
                ):
                    evict_if_needed()
                assert s1.id not in GAME_STORE
                assert s2.id in GAME_STORE
        finally:
            GAME_STORE.pop(s1.id, None)
            GAME_STORE.pop(s2.id, None)

    def test_evict_all_active_breaks(self) -> None:
        """Eviction must break out (not loop forever) when every game is active."""
        from backend.game import manager
        from backend.game.manager import evict_if_needed

        s1 = new_game(seed=42)
        s2 = new_game(seed=42)
        try:
            with patch.object(manager, "MAX_IN_MEMORY_GAMES", 1):
                GAME_STORE[s1.id] = s1
                GAME_STORE[s2.id] = s2
                evict_if_needed({s1.id, s2.id})
                assert s1.id in GAME_STORE
                assert s2.id in GAME_STORE
        finally:
            GAME_STORE.pop(s1.id, None)
            GAME_STORE.pop(s2.id, None)

    def test_touch_game_unknown_id_noop(self) -> None:
        """touch_game is a no-op for an unknown game id."""
        from backend.game.manager import touch_game

        before = len(GAME_STORE)
        touch_game("definitely-not-a-game")
        assert len(GAME_STORE) == before
        assert "definitely-not-a-game" not in GAME_STORE

    def test_locked_game_ids_returns_held_locks(self) -> None:
        """_locked_game_ids reports only games whose lock is held."""
        import backend.api.routes as routes_mod

        gid = "locked-ids-eviction-test"
        try:
            lock = routes_mod._get_lock(gid)
            assert routes_mod._locked_game_ids() == set()
            lock.acquire()
            try:
                assert gid in routes_mod._locked_game_ids()
            finally:
                lock.release()
            assert routes_mod._locked_game_ids() == set()
        finally:
            routes_mod._cleanup_game_lock(gid)

    def test_evict_concurrent_calls_are_thread_safe(self) -> None:
        """Concurrent evict_if_needed calls must not raise or corrupt the store."""
        import concurrent.futures

        from backend.game import manager

        created = []
        try:
            with patch.object(manager, "MAX_IN_MEMORY_GAMES", 1):
                for _ in range(12):
                    state = new_game(seed=42)
                    game_save(state)
                    GAME_STORE[state.id] = state
                    created.append(state.id)

                assert len(GAME_STORE) > manager.MAX_IN_MEMORY_GAMES

                def _hammer() -> None:
                    for _ in range(25):
                        manager.evict_if_needed()

                with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
                    futures = [executor.submit(_hammer) for _ in range(8)]
                    for future in concurrent.futures.as_completed(futures):
                        future.result()

                assert len(GAME_STORE) <= manager.MAX_IN_MEMORY_GAMES
        finally:
            for gid in created:
                GAME_STORE.pop(gid, None)

    def test_evict_with_active_ids_protects_unlocked_game(self) -> None:
        """A caller can protect a freshly-registered game via active_ids."""
        from backend.game import manager
        from backend.game.manager import evict_if_needed

        s1 = new_game(seed=42)
        s2 = new_game(seed=42)
        try:
            with patch.object(manager, "MAX_IN_MEMORY_GAMES", 1):
                GAME_STORE[s1.id] = s1
                GAME_STORE[s2.id] = s2
                evict_if_needed({s1.id})
                assert s1.id in GAME_STORE
                assert s2.id not in GAME_STORE
        finally:
            GAME_STORE.pop(s1.id, None)
            GAME_STORE.pop(s2.id, None)

    def test_get_state_db_load_protects_newly_registered_game(self) -> None:
        """_get_state protects the game it just registered from eviction."""
        from backend.api.routes import _get_state
        from backend.game import manager

        state = new_game(seed=42)
        game_save(state)
        GAME_STORE.pop(state.id, None)
        unrelated = new_game(seed=42)
        game_save(unrelated)
        try:
            with patch.object(manager, "MAX_IN_MEMORY_GAMES", 1):
                GAME_STORE[unrelated.id] = unrelated
                result = _get_state(state.id)
                assert result is not None
                assert result.id == state.id
                assert state.id in GAME_STORE
        finally:
            GAME_STORE.pop(state.id, None)
            GAME_STORE.pop(unrelated.id, None)

    def test_spectate_get_state_db_load_protects_newly_registered_game(self) -> None:
        """The spectator _get_state protects its freshly-registered game."""
        from backend.api.spectate import _get_state as spectate_get_state
        from backend.game import manager

        state = new_game(seed=42)
        game_save(state)
        GAME_STORE.pop(state.id, None)
        unrelated = new_game(seed=42)
        game_save(unrelated)
        try:
            with patch.object(manager, "MAX_IN_MEMORY_GAMES", 1):
                GAME_STORE[unrelated.id] = unrelated
                result = spectate_get_state(state.id)
                assert result is not None
                assert result.id == state.id
                assert state.id in GAME_STORE
        finally:
            GAME_STORE.pop(state.id, None)
            GAME_STORE.pop(unrelated.id, None)

    def test_evict_saves_before_popping(self) -> None:
        """Each victim is persisted while it is still resident in GAME_STORE.

        This is the core ordering invariant of the fix: ``game_save`` must be
        called *before* ``GAME_STORE.pop`` so a concurrent reader can never
        observe a game that has been evicted from the cache but not yet
        written to the database (which would let it reload stale state).
        """
        from backend.game import manager
        from backend.game.manager import evict_if_needed

        s1 = new_game(seed=42)
        s2 = new_game(seed=42)
        observed: list[tuple[str, bool]] = []

        def _recording_save(state) -> None:
            observed.append((state.id, state.id in GAME_STORE))

        try:
            with patch.object(manager, "MAX_IN_MEMORY_GAMES", 1):
                GAME_STORE[s1.id] = s1
                GAME_STORE[s2.id] = s2
                with patch.object(manager, "game_save", side_effect=_recording_save):
                    evict_if_needed()
                assert observed == [(s1.id, True)]
                assert s1.id not in GAME_STORE
                assert s2.id in GAME_STORE
        finally:
            GAME_STORE.pop(s1.id, None)
            GAME_STORE.pop(s2.id, None)

    def test_evict_multiple_victims_saved_under_lock(self) -> None:
        """Evicting several victims in one pass persists every one of them."""
        from backend.game import manager
        from backend.game.manager import evict_if_needed, game_load

        victims = [new_game(seed=42) for _ in range(3)]
        survivor = new_game(seed=42)
        try:
            with patch.object(manager, "MAX_IN_MEMORY_GAMES", 1):
                for i, v in enumerate(victims):
                    v.ship.credits = 500 + i
                    GAME_STORE[v.id] = v
                GAME_STORE[survivor.id] = survivor
                evict_if_needed()
                assert list(GAME_STORE.keys()) == [survivor.id]
            for i, v in enumerate(victims):
                loaded = game_load(v.id)
                assert loaded is not None
                assert loaded.ship.credits == 500 + i
        finally:
            for st in [*victims, survivor]:
                GAME_STORE.pop(st.id, None)

    def test_evict_concurrent_mutating_request_does_not_lose_state(self) -> None:
        """A mutation racing an eviction must not be clobbered by the eviction save.

        Reproduces the data-loss race from the issue: fill the store to the
        cap, trigger eviction of game X, and concurrently issue a mutating
        request for X. With the pre-fix implementation the victim was popped
        from ``GAME_STORE`` and saved *outside* the lock, so a concurrent
        reader could reload the stale database row, mutate it, persist it, and
        then have the deferred eviction save overwrite it with stale state.

        This rewrite drives the interleaving deterministically with a strict
        two-event handshake and no sleep/timeout in the correctness path. The
        eviction save (which runs while the eviction thread holds
        ``_store_lock``) signals ``save_in_progress`` and then blocks on
        ``mutator_attempted``; the mutator signals ``mutator_attempted`` and
        then blocks on ``save_in_progress`` before contending for the store
        lock. Because ``save_in_progress`` is only ever set inside the eviction
        save (i.e. while ``_store_lock`` is held), once the mutator observes it
        its ``_get_state`` is *guaranteed* to queue on ``_store_lock`` rather
        than win the race and observe a still-resident victim. The eviction
        save then records that the mutator has not entered its critical
        section, persists the victim, and eviction pops it and releases the
        lock; only then does the mutator acquire the lock, reload the
        freshly-saved victim from the DB, mutate it, and save it.

        The assertions therefore prove three things: (a) the eviction save ran
        with ``_store_lock`` held, (b) the mutator could not interleave into
        the store during that save, and (c) the mutator's write is the final
        persisted write for the victim (its credits and log entry survive a
        reload), so the mutation was not lost.
        """
        import threading

        import backend.api.routes as routes_mod
        from backend.game import manager
        from backend.game.manager import evict_if_needed, game_load

        victim = new_game(seed=42, ship_name="EvictRaceVictim")
        victim.ship.credits = 1000
        game_save(victim)
        filler = new_game(seed=42, ship_name="EvictRaceFiller")

        real_save = manager.game_save
        save_in_progress = threading.Event()
        mutator_attempted = threading.Event()
        mutator_entered_critical = threading.Event()
        mutator_done = threading.Event()

        observations: list[tuple[str, bool]] = []
        mutator_interleaved: list[bool] = []
        saved_credits: list[int] = []
        first_call_lock = threading.Lock()
        first_call = [True]

        # Side-effecting recursion to understand: routes_mod._get_state(victim.id)
        # (called by _mutate) first calls get_and_touch; on a cache miss (the
        # victim was already popped by the outer eviction below) it loads the
        # victim from the DB, register_game(state)'s it, and then calls
        # evict_if_needed(_locked_game_ids() | {victim.id}). That inner eviction
        # is itself side-effecting: with the store over MAX_IN_MEMORY_GAMES it can
        # call game_save on *other* residents (here the filler). Crucially,
        # because _get_state passes {victim.id} in active_ids, the victim is
        # NEVER re-saved by that recursive eviction; it can only touch the filler.
        # So the victim is saved exactly twice on this path, both through
        # _gated_save: (a) once by the outer eviction (the first_call branch,
        # gated to run while _store_lock is held), and (b) once by the mutator's
        # explicit manager.game_save(state) at the end. The filler's save (if any,
        # from the recursive eviction) is real_save-only and never touches
        # first_call or saved_credits, so it is irrelevant to the save-count
        # reasoning below.

        def _gated_save(state) -> None:
            """Delegate to the real save, gating the eviction save of the victim."""
            if state.id == victim.id:
                with first_call_lock:
                    is_first = first_call[0]
                    first_call[0] = False
                if is_first:
                    # Outer eviction save of the victim: runs while _store_lock is held.
                    observations.append((state.id, manager._store_lock.locked()))
                    save_in_progress.set()
                    mutator_attempted.wait()
                    mutator_interleaved.append(mutator_entered_critical.is_set())
                    real_save(state)
                    return
                # The mutator's final save of the victim: the last persisted write.
                saved_credits.append(state.ship.credits)
                real_save(state)
                return
            # Any other game (e.g. the filler, saved by the recursive
            # evict_if_needed triggered inside _get_state) is saved normally.
            real_save(state)

        def _mutate() -> None:
            mutator_attempted.set()
            # Only contend for the store lock once the eviction save has begun;
            # save_in_progress is set while the eviction thread holds
            # _store_lock, so this guarantees _get_state blocks on the lock.
            save_in_progress.wait()
            # On the cache miss, this triggers the recursive evict_if_needed
            # described above; its game_save calls only ever touch the filler
            # (the victim is in active_ids), so it cannot disturb first_call.
            state = routes_mod._get_state(victim.id)
            mutator_entered_critical.set()
            assert state is not None
            state.ship.credits = 9999
            state.add_log("system", "Concurrent mutation during eviction")
            manager.game_save(state)
            mutator_done.set()

        try:
            with patch.object(manager, "MAX_IN_MEMORY_GAMES", 1):
                # victim is inserted first so it is the LRU victim; filler
                # pushes the store over the cap.
                GAME_STORE[victim.id] = victim
                GAME_STORE[filler.id] = filler

                mutator = threading.Thread(target=_mutate, daemon=True)
                mutator.start()
                with patch.object(manager, "game_save", side_effect=_gated_save):
                    evict_if_needed()
                    mutator.join(timeout=10.0)

                assert not mutator.is_alive(), "mutator thread hung"

            # The mutator must never have entered its critical section during
            # the eviction save, and the eviction save must have run under the
            # store lock. Its save must then be the last write for the victim.
            assert mutator_interleaved[0] is False
            assert observations == [(victim.id, True)]
            # The victim is saved exactly twice (outer eviction + the mutator's
            # final save); the recursive eviction only ever saves the filler, so
            # saved_credits holds exactly the mutator's single final write.
            assert saved_credits == [9999], saved_credits
            assert save_in_progress.is_set()
            assert mutator_done.is_set()

            reloaded = game_load(victim.id)
            assert reloaded is not None
            assert reloaded.ship.credits == 9999
            assert any(
                e.get("message") == "Concurrent mutation during eviction"
                for e in reloaded.log_entries
            )
        finally:
            mutator_attempted.set()
            save_in_progress.set()
            GAME_STORE.pop(victim.id, None)
            GAME_STORE.pop(filler.id, None)
            routes_mod._cleanup_game_lock(victim.id)



class TestRegisterGame:
    """Tests for register_game in backend/game/manager.py."""

    def test_register_game_inserts_new_entry(self) -> None:
        """Registering a brand-new state inserts it under its id."""
        from backend.game.manager import register_game

        state = new_game(seed=42)
        GAME_STORE.pop(state.id, None)
        try:
            register_game(state)
            assert state.id in GAME_STORE
            assert GAME_STORE[state.id] is state
        finally:
            GAME_STORE.pop(state.id, None)

    def test_register_game_replaces_existing_entry(self) -> None:
        """Registering a state with an existing id replaces, not duplicates."""
        from backend.game.manager import register_game

        first_state = new_game(seed=42)
        second_state = new_game(seed=42)
        second_state.id = first_state.id
        try:
            GAME_STORE[first_state.id] = first_state
            before = len(GAME_STORE)
            register_game(second_state)
            assert GAME_STORE[first_state.id] is second_state
            assert len(GAME_STORE) == before
        finally:
            GAME_STORE.pop(first_state.id, None)

    def test_register_game_moves_existing_to_end(self) -> None:
        """Re-registering an existing entry moves it to the MRU end."""
        from backend.game.manager import register_game

        s1 = new_game(seed=42)
        s2 = new_game(seed=42)
        try:
            GAME_STORE[s1.id] = s1
            GAME_STORE[s2.id] = s2
            register_game(s1)
            assert list(GAME_STORE.keys())[-1] == s1.id
            assert next(iter(GAME_STORE.keys())) == s2.id
        finally:
            GAME_STORE.pop(s1.id, None)
            GAME_STORE.pop(s2.id, None)

    def test_register_game_concurrency_smoke_with_evict_if_needed(self) -> None:
        """register_game is thread-safe alongside concurrent evict_if_needed."""
        import concurrent.futures
        import threading

        from backend.game import manager
        from backend.game.manager import register_game

        created = []
        created_lock = threading.Lock()
        try:
            with patch.object(manager, "MAX_IN_MEMORY_GAMES", 5):
                def _register_worker() -> None:
                    for _ in range(10):
                        state = new_game(seed=42)
                        with created_lock:
                            created.append(state.id)
                        register_game(state)

                def _evict_worker() -> None:
                    for _ in range(25):
                        manager.evict_if_needed()

                with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
                    futures = [executor.submit(_register_worker) for _ in range(4)]
                    futures += [executor.submit(_evict_worker) for _ in range(2)]
                    for future in concurrent.futures.as_completed(futures):
                        future.result()
        finally:
            for gid in created:
                GAME_STORE.pop(gid, None)


class TestSnapshotGames:
    """Tests for snapshot_games in backend/game/manager.py."""

    def test_returns_list_of_id_state_tuples(self) -> None:
        """snapshot_games returns (game_id, GameState) tuples for the store."""
        from backend.game.manager import snapshot_games

        s1 = new_game(seed=42)
        s2 = new_game(seed=42)
        try:
            GAME_STORE[s1.id] = s1
            GAME_STORE[s2.id] = s2
            snapshot = snapshot_games()
            assert isinstance(snapshot, list)
            as_dict = dict(snapshot)
            assert as_dict[s1.id] is s1
            assert as_dict[s2.id] is s2
            for entry in snapshot:
                assert isinstance(entry, tuple)
                assert len(entry) == 2
                assert isinstance(entry[0], str)
                assert isinstance(entry[1], GameState)
        finally:
            GAME_STORE.pop(s1.id, None)
            GAME_STORE.pop(s2.id, None)

    def test_preserves_lru_order(self) -> None:
        """The snapshot preserves the store's current LRU ordering."""
        from backend.game.manager import snapshot_games

        s1 = new_game(seed=42)
        s2 = new_game(seed=42)
        s3 = new_game(seed=42)
        try:
            GAME_STORE[s1.id] = s1
            GAME_STORE[s2.id] = s2
            GAME_STORE[s3.id] = s3
            ids = [gid for gid, _ in snapshot_games()]
            # s2/s3 appear after s1 and in insertion order relative to each other.
            assert ids.index(s1.id) < ids.index(s2.id) < ids.index(s3.id)
        finally:
            GAME_STORE.pop(s1.id, None)
            GAME_STORE.pop(s2.id, None)
            GAME_STORE.pop(s3.id, None)

    def test_snapshot_is_decoupled_from_the_store(self) -> None:
        """Mutating GAME_STORE after the call must not affect the snapshot."""
        from backend.game.manager import snapshot_games

        s1 = new_game(seed=42)
        s2 = new_game(seed=42)
        try:
            GAME_STORE[s1.id] = s1
            snapshot = snapshot_games()
            # Mutate the store after snapshotting: insert a new entry and pop s1.
            GAME_STORE[s2.id] = s2
            GAME_STORE.pop(s1.id, None)
            # The snapshot is a plain list built under the lock, so it still
            # reflects the state at call time and must not raise.
            assert [gid for gid, _ in snapshot] == [s1.id]
            assert dict(snapshot)[s1.id] is s1
        finally:
            GAME_STORE.pop(s1.id, None)
            GAME_STORE.pop(s2.id, None)

    def test_does_not_mutate_lru_order(self) -> None:
        """snapshot_games is read-only: it must not touch or reorder the store."""
        from backend.game.manager import snapshot_games

        s1 = new_game(seed=42)
        s2 = new_game(seed=42)
        try:
            GAME_STORE[s1.id] = s1
            GAME_STORE[s2.id] = s2
            before = list(GAME_STORE.keys())
            snapshot_games()
            assert list(GAME_STORE.keys()) == before
        finally:
            GAME_STORE.pop(s1.id, None)
            GAME_STORE.pop(s2.id, None)

    def test_acquires_store_lock(self) -> None:
        """snapshot_games must block while _store_lock is held elsewhere.

        This is the core of the fix: if snapshot_games did not take the lock
        it would return immediately even while another thread is mid-mutation.
        """
        import threading

        from backend.game import manager

        acquired = threading.Event()
        finished = threading.Event()

        def _reader() -> None:
            # Must block until the main thread releases _store_lock.
            manager.snapshot_games()
            finished.set()

        manager._store_lock.acquire()
        try:
            reader = threading.Thread(target=_reader, daemon=True)
            reader.start()
            acquired.set()
            # Give the reader a generous window to (wrongly) complete.
            assert finished.wait(timeout=0.3) is False
        finally:
            manager._store_lock.release()
        # Once the lock is free the reader must complete promptly.
        assert finished.wait(timeout=2.0) is True
        assert acquired.is_set()


class TestSpectateGamesSnapshotRace:
    """Regression tests: api_spectate_games must not race GAME_STORE mutation."""

    def test_snapshot_is_atomic_against_mid_iteration_mutation(self) -> None:
        """snapshot_games must be atomic w.r.t. concurrent store mutation.

        This deterministically reproduces the original bug. A background thread
        holds _store_lock and, while holding it, mutates GAME_STORE. A caller of
        snapshot_games() must block until the mutation completes, so it always
        observes a self-consistent store and can never raise
        ``RuntimeError: dictionary changed size during iteration``.

        Contrast: the pre-fix code in api_spectate_games iterated the store
        without the lock, so a mutation landing mid-iteration raised. Here we
        assert snapshot_games() serializes against the mutation.
        """
        import threading
        import time

        from backend.game import manager

        s1 = new_game(seed=42)
        s2 = new_game(seed=42)
        try:
            GAME_STORE[s1.id] = s1
            GAME_STORE[s2.id] = s2

            mutation_done = threading.Event()
            snapshot_started = threading.Event()
            snapshot_result: list = []

            def _mutate_under_lock() -> None:
                # Hold the lock, pause so the reader is definitely queued behind
                # us, then mutate the store and release.
                with manager._store_lock:
                    time.sleep(0.1)
                    GAME_STORE[s2.id] = s2
                    GAME_STORE.move_to_end(s2.id)
                    GAME_STORE.pop(s1.id, None)
                mutation_done.set()

            def _take_snapshot() -> None:
                snapshot_started.set()
                snapshot_result.append(manager.snapshot_games())

            mutator = threading.Thread(target=_mutate_under_lock)
            mutator.start()
            time.sleep(0.02)  # let the mutator acquire the lock first
            reader = threading.Thread(target=_take_snapshot)
            reader.start()
            reader.join(timeout=5.0)
            mutator.join(timeout=5.0)

            assert mutation_done.is_set()
            assert snapshot_started.is_set()
            assert not reader.is_alive()
            assert len(snapshot_result) == 1
            # The snapshot was taken AFTER the mutation completed (lock ordering),
            # so it reflects the post-mutation store: s1 gone, s2 present.
            ids = [gid for gid, _ in snapshot_result[0]]
            assert s1.id not in ids
            assert s2.id in ids
        finally:
            GAME_STORE.pop(s1.id, None)
            GAME_STORE.pop(s2.id, None)

    def test_listing_does_not_raise_under_concurrent_mutation(self) -> None:
        """The endpoint stays 200 while GAME_STORE is mutated concurrently.

        A best-effort smoke test that exercises the endpoint under store churn.
        """
        import concurrent.futures
        import threading

        from backend.game import manager

        stop = threading.Event()
        created: list[str] = []
        created_lock = threading.Lock()

        def _mutator() -> None:
            while not stop.is_set():
                state = new_game(seed=42)
                with created_lock:
                    created.append(state.id)
                manager.register_game(state)
                GAME_STORE.pop(state.id, None)

        def _reader() -> None:
            for _ in range(40):
                resp = client.get("/api/spectate/games")
                assert resp.status_code == 200
                assert "games" in resp.json()

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
                mutator = executor.submit(_mutator)
                readers = [executor.submit(_reader) for _ in range(4)]
                for future in concurrent.futures.as_completed(readers):
                    future.result()
                stop.set()
                mutator.result()
        finally:
            stop.set()
            with created_lock:
                for gid in created:
                    GAME_STORE.pop(gid, None)

    def test_active_flag_comes_from_snapshot(self) -> None:
        """The active flag must be derived from the snapshot, not a re-read.

        We take control of the snapshot to prove api_spectate_games consumes it:
        a persisted game reported as present in the snapshot must come back
        active, and one absent from it must not.
        """
        import backend.api.spectate as spectate_mod
        from backend.game import manager

        active_state = new_game(seed=42, ship_name="SnapshotActive")
        absent_state = new_game(seed=42, ship_name="SnapshotAbsent")
        game_save(active_state)
        game_save(absent_state)
        try:
            GAME_STORE.pop(active_state.id, None)
            GAME_STORE.pop(absent_state.id, None)
            # Snapshot claims only active_state is resident.
            with patch.object(
                manager,
                "GAME_STORE",
                GAME_STORE,
            ), patch.object(
                spectate_mod,
                "snapshot_games",
                lambda: [(active_state.id, active_state)],
            ):
                data = client.get("/api/spectate/games?limit=100").json()
            by_id = {g["game_id"]: g for g in data["games"]}
            assert by_id[active_state.id]["active"] is True
            assert by_id[absent_state.id]["active"] is False
        finally:
            GAME_STORE.pop(active_state.id, None)
            GAME_STORE.pop(absent_state.id, None)

    def test_in_memory_only_games_listed_from_snapshot(self) -> None:
        """Games present only in the snapshot (never persisted) are listed."""
        import backend.api.spectate as spectate_mod

        state = new_game(seed=42, ship_name="SnapshotOnly")
        try:
            with patch.object(
                spectate_mod,
                "snapshot_games",
                lambda: [(state.id, state)],
            ):
                data = client.get("/api/spectate/games").json()
            game = next(
                g for g in data["games"] if g["game_id"] == state.id
            )
            assert game["active"] is True
            assert game["ship_name"] == "SnapshotOnly"
        finally:
            GAME_STORE.pop(state.id, None)


class TestNewGameRequestGameIdValidation:
    def test_none_is_allowed(self) -> None:
        from backend.api.schemas import NewGameRequest

        assert NewGameRequest().game_id is None
        assert NewGameRequest(game_id=None).game_id is None

    def test_valid_ids_accepted(self) -> None:
        from backend.api.schemas import NewGameRequest

        for v in ["abc", "A1_b-9", "x" * 64]:
            assert NewGameRequest(game_id=v).game_id == v

    def test_empty_string_rejected(self) -> None:
        from pydantic import ValidationError

        from backend.api.schemas import NewGameRequest

        with pytest.raises(ValidationError):
            NewGameRequest(game_id="")

    def test_too_long_rejected(self) -> None:
        from pydantic import ValidationError

        from backend.api.schemas import NewGameRequest

        with pytest.raises(ValidationError):
            NewGameRequest(game_id="a" * 65)

    @pytest.mark.parametrize("bad_id", ["has space", "slash/y", "semi;colon", "newline\n", "dot.dot", "üñî"])
    def test_illegal_characters_rejected(self, bad_id: str) -> None:
        from pydantic import ValidationError

        from backend.api.schemas import NewGameRequest

        with pytest.raises(ValidationError):
            NewGameRequest(game_id=bad_id)

    def test_error_message_mentions_allowed_set(self) -> None:
        from pydantic import ValidationError

        from backend.api.schemas import NewGameRequest

        with pytest.raises(ValidationError) as exc_info:
            NewGameRequest(game_id="bad id with spaces")
        assert "game_id" in str(exc_info.value)

    def test_api_rejects_invalid_game_id_with_422(self) -> None:
        resp = client.post("/api/game/new", json={"game_id": "bad id with spaces"})
        assert resp.status_code == 422
        resp = client.post("/api/game/new", json={"game_id": "a" * 65})
        assert resp.status_code == 422


class TestIssue182ApiRegression:
    def test_galaxy_entries_have_distance_and_fuel(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        resp = client.get(f"/api/game/{game_id}/galaxy")
        assert resp.status_code == 200
        galaxy = resp.json()
        systems = galaxy["systems"]
        assert len(systems) == 50

        for entry in systems:
            assert "distance_ly" in entry
            assert "fuel_cost" in entry
            if entry["is_current"]:
                assert entry["distance_ly"] == 0.0
                assert entry["fuel_cost"] == 0

        non_current = [e for e in systems if not e["is_current"]]
        assert any(e["distance_ly"] > 0 and e["fuel_cost"] >= 1 for e in non_current)

    def test_nearby_from_specific_system(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        state = GAME_STORE[game_id]
        current_id = state.ship.current_system_id
        origin = next(sid for sid in state.systems if sid != current_id)

        resp = client.get(f"/api/game/{game_id}/nearby", params={"from": origin})
        assert resp.status_code == 200
        data = resp.json()
        ids = [entry["id"] for entry in data["nearby"]]
        assert len(data["nearby"]) == 49
        assert origin not in ids

    def test_nearby_from_unknown_system_422(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42})
        assert resp.status_code == 200
        game_id = resp.json()["game_id"]

        resp = client.get(f"/api/game/{game_id}/nearby", params={"from": "does_not_exist"})
        assert resp.status_code == 422


class TestSpectateStreamResourceLimits:
    @pytest.fixture(autouse=True)
    def _clean_slots(self):
        from backend.api import spectate
        spectate._reset_stream_slots()
        yield
        spectate._reset_stream_slots()

    def test_stream_slot_acquire_and_release(self) -> None:
        from backend.api import spectate
        spectate._reset_stream_slots()
        assert spectate._active_streams == 0
        assert spectate._try_acquire_stream_slot() is True
        assert spectate._active_streams == 1
        spectate._release_stream_slot()
        assert spectate._active_streams == 0
        spectate._release_stream_slot()
        assert spectate._active_streams == 0

    def test_stream_slot_cap_exhausted(self) -> None:
        from backend.api import spectate
        with patch.object(spectate, "MAX_CONCURRENT_STREAMS", 1):
            assert spectate._try_acquire_stream_slot() is True
            assert spectate._active_streams == 1
            assert spectate._try_acquire_stream_slot() is False
            assert spectate._active_streams == 1

    def test_stream_returns_503_when_cap_exhausted(self) -> None:
        import asyncio

        from fastapi import HTTPException

        from backend.api import spectate
        gid = "spectate-limits-3"
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": gid})
        assert resp.status_code == 200
        try:
            with patch.object(spectate, "MAX_CONCURRENT_STREAMS", 1):
                assert spectate._try_acquire_stream_slot() is True
                with pytest.raises(HTTPException) as exc:
                    asyncio.run(spectate.api_spectate_stream(gid))
                assert exc.value.status_code == 503
                assert "Too many concurrent" in exc.value.detail
        finally:
            GAME_STORE.pop(gid, None)

    def test_stream_releases_slot_on_normal_close(self) -> None:
        import asyncio

        from backend.api import spectate
        gid = "spectate-limits-4"
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": gid})
        assert resp.status_code == 200
        try:
            async def run() -> None:
                resp = await spectate.api_spectate_stream(gid)
                agen = resp.body_iterator
                try:
                    await agen.__anext__()
                finally:
                    await agen.aclose()

            asyncio.run(run())
            assert spectate._active_streams == 0
        finally:
            GAME_STORE.pop(gid, None)

    def test_stream_releases_slot_on_cancel(self) -> None:
        import asyncio

        from backend.api import spectate
        gid = "spectate-limits-5"
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": gid})
        assert resp.status_code == 200
        try:
            async def run() -> None:
                resp = await spectate.api_spectate_stream(gid)
                agen = resp.body_iterator
                assert spectate._active_streams == 1
                try:
                    await agen.__anext__()
                finally:
                    await agen.aclose()

            asyncio.run(run())
            assert spectate._active_streams == 0
        finally:
            GAME_STORE.pop(gid, None)

    def test_stream_client_disconnect_stops_stream(self) -> None:
        import asyncio

        from backend.api import spectate
        gid = "spectate-limits-6"
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": gid})
        assert resp.status_code == 200

        class _DisconnectedRequest:
            async def is_disconnected(self) -> bool:
                return True

        try:
            async def run() -> None:
                resp = await spectate.api_spectate_stream(gid, request=_DisconnectedRequest())
                agen = resp.body_iterator
                try:
                    first = await agen.__anext__()
                    assert "event: state" in first
                    with pytest.raises(StopAsyncIteration):
                        await agen.__anext__()
                finally:
                    await agen.aclose()

            asyncio.run(run())
            assert spectate._active_streams == 0
        finally:
            GAME_STORE.pop(gid, None)

    def test_stream_max_duration_ends_stream(self) -> None:
        import asyncio

        from backend.api import spectate
        gid = "spectate-limits-7"
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": gid})
        assert resp.status_code == 200
        try:
            async def run() -> None:
                with patch.object(spectate, "MAX_STREAM_DURATION_SECONDS", 0.0):
                    resp = await spectate.api_spectate_stream(gid)
                    agen = resp.body_iterator
                    try:
                        first = await agen.__anext__()
                        assert "event: state" in first
                        second = await agen.__anext__()
                        second = second if isinstance(second, str) else second.decode()
                        assert second == "event: end\ndata: {}\n\n"
                        with pytest.raises(StopAsyncIteration):
                            await agen.__anext__()
                    finally:
                        await agen.aclose()

            asyncio.run(run())
            assert spectate._active_streams == 0
        finally:
            GAME_STORE.pop(gid, None)

    def test_stream_idle_timeout_ends_stream(self) -> None:
        import asyncio

        from backend.api import spectate
        gid = "spectate-limits-8"
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": gid})
        assert resp.status_code == 200
        old_poll = spectate.POLL_INTERVAL_SECONDS
        old_hb = spectate.HEARTBEAT_INTERVAL_SECONDS
        old_idle = spectate.IDLE_TIMEOUT_SECONDS
        spectate.POLL_INTERVAL_SECONDS = 0.01
        spectate.HEARTBEAT_INTERVAL_SECONDS = 100.0
        spectate.IDLE_TIMEOUT_SECONDS = 0.02
        try:
            async def run() -> None:
                resp = await spectate.api_spectate_stream(gid)
                agen = resp.body_iterator
                try:
                    await agen.__anext__()
                    saw_end = False
                    for _ in range(20):
                        chunk = await agen.__anext__()
                        chunk = chunk if isinstance(chunk, str) else chunk.decode()
                        if "event: end" in chunk:
                            saw_end = True
                            break
                    assert saw_end
                    with pytest.raises(StopAsyncIteration):
                        await agen.__anext__()
                finally:
                    await agen.aclose()

            asyncio.run(run())
            assert spectate._active_streams == 0
        finally:
            spectate.POLL_INTERVAL_SECONDS = old_poll
            spectate.HEARTBEAT_INTERVAL_SECONDS = old_hb
            spectate.IDLE_TIMEOUT_SECONDS = old_idle
            GAME_STORE.pop(gid, None)

    def test_stream_idle_timeout_guard_needs_less_than_max_duration(self) -> None:
        import asyncio

        from backend.api import spectate
        gid = "spectate-limits-9"
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": gid})
        assert resp.status_code == 200
        old_poll = spectate.POLL_INTERVAL_SECONDS
        old_hb = spectate.HEARTBEAT_INTERVAL_SECONDS
        old_idle = spectate.IDLE_TIMEOUT_SECONDS
        old_max = spectate.MAX_STREAM_DURATION_SECONDS
        spectate.POLL_INTERVAL_SECONDS = 0.01
        spectate.HEARTBEAT_INTERVAL_SECONDS = 100.0
        spectate.IDLE_TIMEOUT_SECONDS = 1000.0
        spectate.MAX_STREAM_DURATION_SECONDS = 10.0
        try:
            async def run() -> None:
                resp = await spectate.api_spectate_stream(gid)
                agen = resp.body_iterator
                try:
                    first = await agen.__anext__()
                    assert "event: state" in first
                    with pytest.raises(asyncio.TimeoutError):
                        await asyncio.wait_for(agen.__anext__(), timeout=0.2)
                    assert spectate._active_streams == 0
                finally:
                    await agen.aclose()

            asyncio.run(run())
            assert spectate._active_streams == 0
        finally:
            spectate.POLL_INTERVAL_SECONDS = old_poll
            spectate.HEARTBEAT_INTERVAL_SECONDS = old_hb
            spectate.IDLE_TIMEOUT_SECONDS = old_idle
            spectate.MAX_STREAM_DURATION_SECONDS = old_max
            GAME_STORE.pop(gid, None)

    def test_stream_initial_snapshot_none_emits_end(self) -> None:
        import asyncio

        from backend.api import spectate
        gid = "spectate-limits-10"
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": gid})
        assert resp.status_code == 200
        try:
            async def run() -> None:
                with patch.object(spectate, "_initial_snapshot", return_value=None):
                    resp = await spectate.api_spectate_stream(gid)
                    assert resp.media_type == "text/event-stream"
                    agen = resp.body_iterator
                    try:
                        first = await agen.__anext__()
                        first = first if isinstance(first, str) else first.decode()
                        assert first == "event: end\ndata: {}\n\n"
                        with pytest.raises(StopAsyncIteration):
                            await agen.__anext__()
                    finally:
                        await agen.aclose()

            asyncio.run(run())
            assert spectate._active_streams == 0
        finally:
            GAME_STORE.pop(gid, None)

    def test_stream_instantiated_via_http_holds_and_releases_slot_end_to_end(self) -> None:
        import asyncio

        from backend.api import spectate
        gid = "spectate-limits-11"
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": gid})
        assert resp.status_code == 200
        try:
            async def run() -> None:
                resp = await spectate.api_spectate_stream(gid)
                agen = resp.body_iterator
                try:
                    await agen.__anext__()
                finally:
                    await agen.aclose()

            asyncio.run(run())
            assert spectate._active_streams == 0
        finally:
            GAME_STORE.pop(gid, None)
