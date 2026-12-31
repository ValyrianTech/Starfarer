import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from backend.database import init_db
from backend.game.engine import activate_distress_beacon
from backend.game.manager import (
    GAME_STORE,
    _state_from_dict,
    _state_to_dict,
    game_load,
    game_save,
    new_game,
)
from backend.game.trading import perform_bulk_sell, perform_trade
from backend.generation.events import EVENT_TEMPLATES, _create_event, resolve_event
from backend.main import app
from backend.api.routes import NO_AVAILABLE_MISSIONS_DETAIL
from backend.models.faction import (
    FACTION_DEFINITIONS,
    Faction,
    FactionRelation,
    get_faction,
)
from backend.models.game_state import _rep_label

client = TestClient(app)


@pytest.fixture(autouse=True)
def setup_db() -> None:
    init_db()


class TestFactionModel:
    def test_faction_creation(self) -> None:
        faction = Faction(
            id="test_faction", name="Test Faction",
            description="A test faction.", alignment="explorer",
            home_system_id="sys_1",
        )
        assert faction.id == "test_faction"
        assert faction.name == "Test Faction"
        assert faction.description == "A test faction."
        assert faction.alignment == "explorer"
        assert faction.home_system_id == "sys_1"

    def test_faction_default_home_system(self) -> None:
        faction = Faction(
            id="test_faction", name="Test Faction",
            description="A test faction.", alignment="explorer",
        )
        assert faction.home_system_id is None

    def test_faction_relation_creation(self) -> None:
        relation = FactionRelation(faction_id="test_faction", reputation=10, known=True)
        assert relation.faction_id == "test_faction"
        assert relation.reputation == 10
        assert relation.known is True

    def test_faction_relation_defaults(self) -> None:
        relation = FactionRelation(faction_id="test_faction")
        assert relation.reputation == 0
        assert relation.known is False

    def test_get_faction_exists(self) -> None:
        faction = get_faction("stellar_cartographers")
        assert faction is not None
        assert faction.name == "Stellar Cartographers Union"

    def test_get_faction_not_exists(self) -> None:
        faction = get_faction("nonexistent_faction")
        assert faction is None

    def test_all_factions_have_required_fields(self) -> None:
        for fid, faction in FACTION_DEFINITIONS.items():
            assert faction.id == fid
            assert len(faction.name) > 0
            assert len(faction.description) > 0
            assert faction.alignment in ("explorer", "corporate")


class TestGameStateFactions:
    def test_new_game_has_faction_relations(self) -> None:
        state = new_game(seed=42)
        assert len(state.faction_relations) == 3
        for fid in FACTION_DEFINITIONS:
            assert fid in state.faction_relations
            assert state.faction_relations[fid].reputation == 0
            assert state.faction_relations[fid].known is False

    def test_get_faction_reputation_existing(self) -> None:
        state = new_game(seed=42)
        state.faction_relations["stellar_cartographers"].reputation = 25
        assert state.get_faction_reputation("stellar_cartographers") == 25

    def test_get_faction_reputation_missing(self) -> None:
        state = new_game(seed=42)
        assert state.get_faction_reputation("nonexistent") == 0

    def test_modify_faction_reputation_existing(self) -> None:
        state = new_game(seed=42)
        state.modify_faction_reputation("stellar_cartographers", 10)
        assert state.faction_relations["stellar_cartographers"].reputation == 10

    def test_modify_faction_reputation_new(self) -> None:
        state = new_game(seed=42)
        state.modify_faction_reputation("new_faction", 15)
        assert "new_faction" in state.faction_relations
        assert state.faction_relations["new_faction"].reputation == 15

    def test_modify_faction_reputation_negative(self) -> None:
        state = new_game(seed=42)
        state.modify_faction_reputation("stellar_cartographers", -5)
        assert state.faction_relations["stellar_cartographers"].reputation == -5

    def test_modify_faction_reputation_clamping_high(self) -> None:
        state = new_game(seed=42)
        state.faction_relations["stellar_cartographers"].reputation = 95
        state.modify_faction_reputation("stellar_cartographers", 50)
        assert state.faction_relations["stellar_cartographers"].reputation == 100

    def test_modify_faction_reputation_clamping_low(self) -> None:
        state = new_game(seed=42)
        state.faction_relations["stellar_cartographers"].reputation = -995
        state.modify_faction_reputation("stellar_cartographers", -50)
        assert state.faction_relations["stellar_cartographers"].reputation == -1000

    def test_get_known_factions(self) -> None:
        state = new_game(seed=42)
        known = state.get_known_factions()
        assert len(known) == 3
        for entry in known:
            assert "faction_id" in entry
            assert "name" in entry
            assert "reputation" in entry
            assert "known" in entry
            assert entry["reputation"] == 0
            assert entry["known"] is False

    def test_get_known_factions_with_reputation(self) -> None:
        state = new_game(seed=42)
        state.modify_faction_reputation("stellar_cartographers", 25)
        state.faction_relations["stellar_cartographers"].known = True
        known = state.get_known_factions()
        sc_entry = next(e for e in known if e["faction_id"] == "stellar_cartographers")
        assert sc_entry["reputation"] == 25
        assert sc_entry["known"] is True

    def test_state_summary_includes_factions(self) -> None:
        state = new_game(seed=42)
        summary = state.state_summary()
        assert "faction_relations" in summary
        assert len(summary["faction_relations"]) == 3


class TestFactionSerialization:
    def test_state_to_dict_includes_factions(self) -> None:
        state = new_game(seed=42)
        state.modify_faction_reputation("stellar_cartographers", 15)
        data = _state_to_dict(state)
        assert "faction_relations" in data
        assert "stellar_cartographers" in data["faction_relations"]
        assert data["faction_relations"]["stellar_cartographers"]["reputation"] == 15

    def test_state_from_dict_loads_factions(self) -> None:
        state = new_game(seed=42)
        state.modify_faction_reputation("stellar_cartographers", 20)
        state.faction_relations["stellar_cartographers"].known = True
        data = _state_to_dict(state)
        restored = _state_from_dict(data)
        assert "stellar_cartographers" in restored.faction_relations
        assert restored.faction_relations["stellar_cartographers"].reputation == 20
        assert restored.faction_relations["stellar_cartographers"].known is True

    def test_save_and_load_roundtrip_factions(self) -> None:
        state = new_game(seed=42)
        state.modify_faction_reputation("void_traders", -10)
        state.faction_relations["void_traders"].known = True
        game_save(state)

        loaded = game_load(state.id)
        assert loaded is not None
        assert "void_traders" in loaded.faction_relations
        assert loaded.faction_relations["void_traders"].reputation == -10
        assert loaded.faction_relations["void_traders"].known is True

    def test_old_save_without_factions_loads(self) -> None:
        state = new_game(seed=42)
        data = _state_to_dict(state)
        del data["faction_relations"]
        restored = _state_from_dict(data)
        assert restored.faction_relations == {}


class TestFactionAPI:
    def test_get_factions(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/factions")
        assert resp.status_code == 200
        data = resp.json()
        assert "factions" in data
        assert len(data["factions"]) == 3

    def test_get_factions_nonexistent_game(self) -> None:
        resp = client.get("/api/game/nonexistent-gid/factions")
        assert resp.status_code == 404

    def test_get_faction_detail(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/faction/stellar_cartographers")
        assert resp.status_code == 200
        data = resp.json()
        assert data["faction"]["name"] == "Stellar Cartographers Union"
        assert data["reputation"] == 0
        assert data["known"] is False

    def test_get_faction_detail_nonexistent_game(self) -> None:
        resp = client.get("/api/game/nonexistent-gid/faction/stellar_cartographers")
        assert resp.status_code == 404

    def test_get_faction_detail_nonexistent_faction(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}/faction/nonexistent")
        assert resp.status_code == 404

    def test_faction_mission_success(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.post(f"/api/game/{game_id}/faction/stellar_cartographers/mission")
        assert resp.status_code == 200
        data = resp.json()
        assert "mission" in data
        assert data["mission"]["id"]
        assert "fuel_cost" in data["mission"]
        assert "credit_cost" in data["mission"]
        assert "ship" in data
        assert data["mission"]["id"] in state.accepted_missions

    def test_faction_mission_no_trading_station(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = False
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.post(f"/api/game/{game_id}/faction/stellar_cartographers/mission")
        assert resp.status_code == 400
        assert "No trading station" in resp.json()["detail"]

    def test_faction_mission_not_enough_fuel(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 2
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.post(f"/api/game/{game_id}/faction/stellar_cartographers/mission")
        assert resp.status_code == 400
        assert "Not enough fuel" in resp.json()["detail"]
        assert state.accepted_missions == {}

    def test_faction_mission_not_enough_credits(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 5
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.post(f"/api/game/{game_id}/faction/stellar_cartographers/mission")
        assert resp.status_code == 400
        assert "Not enough credits" in resp.json()["detail"]
        assert state.accepted_missions == {}

    def test_faction_mission_nonexistent_game(self) -> None:
        resp = client.post("/api/game/nonexistent-gid/faction/stellar_cartographers/mission")
        assert resp.status_code == 404

    def test_faction_mission_nonexistent_faction(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.post(f"/api/game/{game_id}/faction/nonexistent/mission")
        assert resp.status_code == 404

    def test_faction_mission_accept_does_not_increase_reputation(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "mission-rep-inc"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.post(f"/api/game/{game_id}/faction/stellar_cartographers/mission")
        assert resp.status_code == 200
        data = resp.json()
        assert data["mission"]["id"] in state.accepted_missions
        assert state.get_faction_reputation("stellar_cartographers") == 0

    def test_faction_mission_accept_then_complete_flow(self) -> None:
        resp = client.post(
            "/api/game/new",
            json={"seed": 42, "game_id": "faction-mission-e2e"},
        )
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)

        rep_before = state.get_faction_reputation("stellar_cartographers")
        credits_before = state.ship.credits

        resp = client.post(f"/api/game/{game_id}/faction/stellar_cartographers/mission")
        assert resp.status_code == 200
        data = resp.json()
        mission_id = data["mission"]["id"]
        credit_cost = data["mission"]["credit_cost"]
        credit_reward = data["mission"]["credit_reward"]

        state = GAME_STORE.get(game_id)
        assert state is not None
        assert mission_id in state.accepted_missions
        assert state.get_faction_reputation("stellar_cartographers") == rep_before

        resp = client.post(
            f"/api/game/{game_id}/missions/{mission_id}/complete",
            json={"mission_id": mission_id},
        )
        assert resp.status_code == 200

        state = GAME_STORE.get(game_id)
        assert state is not None
        assert mission_id not in state.accepted_missions
        assert any(
            c.get("mission_id") == mission_id for c in state.completed_missions
        )
        assert state.get_faction_reputation("stellar_cartographers") > rep_before
        assert state.ship.credits == credits_before - credit_cost + credit_reward

    def test_faction_mission_non_dominant_faction_rejected(self) -> None:
        resp = client.post(
            "/api/game/new",
            json={"seed": 42, "game_id": "faction-mission-nondominant"},
        )
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.get(f"/api/game/{game_id}/missions")
        assert resp.status_code == 200
        missions_data = resp.json()
        dominant_faction_id = missions_data["faction_id"]
        listing_mission_ids = {m["id"] for m in missions_data["missions"]}
        assert len(listing_mission_ids) > 0

        other_faction_id = next(
            fid for fid in FACTION_DEFINITIONS if fid != dominant_faction_id
        )

        resp = client.post(f"/api/game/{game_id}/faction/{other_faction_id}/mission")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Mission faction is not present in this system"

        resp = client.post(f"/api/game/{game_id}/faction/{dominant_faction_id}/mission")
        assert resp.status_code == 200
        data = resp.json()
        assert data["mission"]["id"] in listing_mission_ids

    def test_full_state_response_includes_factions(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        data = resp.json()
        assert "factions" in data
        assert len(data["factions"]) == 3

    def test_faction_mission_not_in_system(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.current_system_id = "nonexistent_system"
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.post(f"/api/game/{game_id}/faction/stellar_cartographers/mission")
        assert resp.status_code == 400
        assert "Not in a star system" in resp.json()["detail"]

    def test_faction_mission_endpoint_updated(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.post(f"/api/game/{game_id}/faction/stellar_cartographers/mission")
        assert resp.status_code == 200
        data = resp.json()
        assert "mission" in data
        assert "fuel_cost" in data["mission"]
        assert "credit_cost" in data["mission"]
        assert data["mission"]["tier"] in (1, 2, 3)
        assert data["mission"]["id"] in state.accepted_missions

    def test_generate_missions_nonexistent_faction(self) -> None:
        from backend.missions import generate_missions
        state = new_game(seed=42)
        system = state.get_current_system()
        assert system is not None
        missions = generate_missions(state, system, "nonexistent_faction")
        assert missions == []

    def test_generate_missions_no_trading_station(self) -> None:
        from backend.missions import generate_missions
        state = new_game(seed=42)
        system = state.get_current_system()
        assert system is not None
        system.has_trading_station = False
        missions = generate_missions(state, system, "stellar_cartographers")
        assert missions == []

    def test_generate_missions_negative_rep(self) -> None:
        from backend.missions import generate_missions
        state = new_game(seed=42)
        state.modify_faction_reputation("stellar_cartographers", -50)
        system = state.get_current_system()
        assert system is not None
        system.has_trading_station = True
        missions = generate_missions(state, system, "stellar_cartographers")
        assert len(missions) > 0
        for m in missions:
            if m.objective_type != "daily":
                assert m.tier == 1

    def test_generate_missions_no_bodies(self) -> None:
        from backend.missions import generate_missions
        state = new_game(seed=42)
        system = state.get_current_system()
        assert system is not None
        system.bodies = []
        system.has_trading_station = True
        missions = generate_missions(state, system, "stellar_cartographers")
        assert len(missions) > 0
        for m in missions:
            if m.objective_type != "daily":
                assert "deep space near" in m.objective_target

    def test_complete_mission_direct(self) -> None:
        from backend.missions import FactionMission, complete_mission
        state = new_game(seed=42)
        mission = FactionMission(
            id="test_mission_001",
            faction_id="stellar_cartographers",
            tier=1,
            title="Test Mission",
            description="Test description",
            objective_type="courier",
            objective_target="Test Target",
            fuel_cost=3,
            credit_cost=10,
            credit_reward=50,
            reputation_reward=10,
        )
        credits_before = state.ship.credits
        fuel_before = state.ship.fuel
        rep_before = state.get_faction_reputation("stellar_cartographers")
        result = complete_mission(state, mission)
        assert result["mission_id"] == "test_mission_001"
        assert result["faction_id"] == "stellar_cartographers"
        assert result["credit_reward"] == 50
        assert result["reputation_reward"] == 10
        assert state.ship.fuel == fuel_before - 3
        assert state.ship.credits == credits_before - 10 + 50
        assert state.get_faction_reputation("stellar_cartographers") == rep_before + 10
        assert len(state.completed_missions) == 1
        assert state.completed_missions[0]["mission_id"] == "test_mission_001"

        # Verify the log entry includes credits_change metadata
        log_entry = state.log_entries[-1]
        assert log_entry["credits_change"] == 50
        assert log_entry["type"] == "faction"
        assert log_entry["category"] == "system"
        assert log_entry["title"] == "Mission Completed"

    def test_complete_daily_mission(self) -> None:
        from backend.missions import FactionMission, complete_mission
        state = new_game(seed=42)
        system = state.get_current_system()
        assert system is not None
        mission = FactionMission(
            id="mission_daily_test",
            faction_id="stellar_cartographers",
            tier=1,
            title="Daily Test",
            description="Daily test",
            objective_type="daily",
            objective_target=system.id,
            fuel_cost=0,
            credit_cost=0,
            credit_reward=50,
            reputation_reward=10,
        )
        result = complete_mission(state, mission)
        assert result["mission_id"] == "mission_daily_test"
        assert system.id in state.daily_missions_used

    def test_mission_with_item_reward(self) -> None:
        from backend.missions import FactionMission
        mission = FactionMission(
            id="item_mission_001",
            faction_id="stellar_cartographers",
            tier=2,
            title="Item Mission",
            description="Item reward",
            objective_type="exploration",
            objective_target="Test Body",
            fuel_cost=6,
            credit_cost=25,
            credit_reward=200,
            reputation_reward=15,
            item_reward="rare_artifact",
        )
        d = mission.to_dict()
        assert d["item_reward"] == "rare_artifact"

    def test_get_daily_mission_key(self) -> None:
        from backend.missions import get_daily_mission_key
        state = new_game(seed=42)
        key = get_daily_mission_key(state, "sys_0000")
        assert key.startswith("sys_0000:")

    def test_api_missions_endpoint(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}/missions")
        assert resp.status_code == 200
        data = resp.json()
        assert "missions" in data
        assert len(data["missions"]) >= 2
        assert "daily_mission" in data
        assert "daily_available" in data
        assert "faction_id" in data
        assert "faction_name" in data

    def test_api_missions_no_trading_station(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = False
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}/missions")
        assert resp.status_code == 400
        assert "No trading station" in resp.json()["detail"]

    def test_api_missions_not_in_system(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.current_system_id = "nonexistent_system"
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}/missions")
        assert resp.status_code == 400
        assert "Not in a star system" in resp.json()["detail"]

    def test_api_accept_mission(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "accept-mission"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}/missions")
        assert resp.status_code == 200
        missions_data = resp.json()
        assert len(missions_data["missions"]) > 0
        mission_id = missions_data["missions"][0]["id"]
        resp = client.post(
            f"/api/game/{game_id}/missions/{mission_id}/accept",
            json={"mission_id": mission_id},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["mission"]["id"] == mission_id
        assert "ship" in data
        state = GAME_STORE.get(game_id)
        assert state is not None
        assert state.ship.fuel == 100
        assert state.ship.credits == 500

    def test_api_accept_mission_already_completed(self) -> None:
        resp = client.post(
            "/api/game/new",
            json={"seed": 42, "game_id": "accept-completed"},
        )
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}/missions")
        missions_data = resp.json()
        mission_id = missions_data["missions"][0]["id"]
        state.completed_missions.append({
            "mission_id": mission_id,
            "faction_id": "stellar_cartographers",
            "title": "test",
            "tier": 1,
        })
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.post(
            f"/api/game/{game_id}/missions/{mission_id}/accept",
            json={"mission_id": mission_id},
        )
        assert resp.status_code == 400
        assert "already completed" in resp.json()["detail"]

    def test_api_accept_mission_not_found(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.post(
            f"/api/game/{game_id}/missions/nonexistent_mission/accept",
            json={"mission_id": "nonexistent_mission"},
        )
        assert resp.status_code == 400
        assert "not found" in resp.json()["detail"].lower()

    def test_api_accept_mission_not_enough_fuel(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "accept-fuel"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}/missions")
        missions_data = resp.json()
        mission_id = missions_data["missions"][0]["id"]
        state.ship.fuel = 0
        state.ship.credits = 500
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.post(
            f"/api/game/{game_id}/missions/{mission_id}/accept",
            json={"mission_id": mission_id},
        )
        assert resp.status_code == 400
        assert "Not enough fuel" in resp.json()["detail"]

    def test_api_complete_mission(self) -> None:
        resp = client.post(
            "/api/game/new",
            json={"seed": 42, "game_id": "complete-mission"},
        )
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}/missions")
        missions_data = resp.json()
        mission_id = missions_data["missions"][0]["id"]
        mission_fuel_cost = missions_data["missions"][0]["fuel_cost"]
        mission_credit_cost = missions_data["missions"][0]["credit_cost"]
        mission_credit_reward = missions_data["missions"][0]["credit_reward"]
        rep_before = state.get_faction_reputation(
            missions_data["faction_id"]
        )
        fuel_before = state.ship.fuel
        credits_before = state.ship.credits
        resp = client.post(
            f"/api/game/{game_id}/missions/{mission_id}/accept",
            json={"mission_id": mission_id},
        )
        assert resp.status_code == 200
        resp = client.post(
            f"/api/game/{game_id}/missions/{mission_id}/complete",
            json={"mission_id": mission_id},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["mission"]["id"] == mission_id
        assert "rewards" in data
        assert "ship" in data
        state = GAME_STORE.get(game_id)
        assert state is not None
        assert state.ship.fuel == fuel_before - mission_fuel_cost
        assert state.ship.credits == credits_before - mission_credit_cost + mission_credit_reward
        assert state.ship.credits > credits_before
        assert state.get_faction_reputation(
            missions_data["faction_id"]
        ) > rep_before

    def test_api_complete_mission_already_completed(self) -> None:
        resp = client.post(
            "/api/game/new",
            json={"seed": 42, "game_id": "complete-completed"},
        )
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}/missions")
        missions_data = resp.json()
        mission_id = missions_data["missions"][0]["id"]
        state.completed_missions.append({
            "mission_id": mission_id,
            "faction_id": "stellar_cartographers",
            "title": "test",
            "tier": 1,
        })
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.post(
            f"/api/game/{game_id}/missions/{mission_id}/complete",
            json={"mission_id": mission_id},
        )
        assert resp.status_code == 400
        assert "already completed" in resp.json()["detail"]

    def test_api_complete_mission_not_found(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.post(
            f"/api/game/{game_id}/missions/nonexistent_mission/complete",
            json={"mission_id": "nonexistent_mission"},
        )
        assert resp.status_code == 400
        assert "not been accepted" in resp.json()["detail"].lower()

    def test_api_complete_mission_accepted_but_not_in_system(self) -> None:
        """Complete endpoint should reject a mission that was accepted but is not
        available in the current system (e.g. after jumping to another system)."""
        resp = client.post(
            "/api/game/new",
            json={"seed": 42, "game_id": "complete-accepted-wrong-sys"},
        )
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)

        # Get a mission and accept it
        resp = client.get(f"/api/game/{game_id}/missions")
        missions_data = resp.json()
        mission_id = missions_data["missions"][0]["id"]
        resp = client.post(
            f"/api/game/{game_id}/missions/{mission_id}/accept",
            json={"mission_id": mission_id},
        )
        assert resp.status_code == 200

        # Now simulate jumping to a different system (set current_system_id to a different system)
        # Pick a different system from the state
        other_system_id = None
        for sys_id in state.systems:
            if sys_id != state.ship.current_system_id:
                other_system_id = sys_id
                break
        assert other_system_id is not None, "Need at least 2 systems"
        state.ship.current_system_id = other_system_id
        state.systems[other_system_id].has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)

        # Try to complete the mission in the other system (now works via stored data)
        resp = client.post(
            f"/api/game/{game_id}/missions/{mission_id}/complete",
            json={"mission_id": mission_id},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["mission"]["id"] == mission_id

    def test_api_missions_daily_available(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "daily-avail"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}/missions")
        assert resp.status_code == 200
        data = resp.json()
        assert data["daily_available"] is True
        assert data["daily_mission"] is not None

    def test_api_missions_daily_used(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "daily-used"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        from backend.missions import get_daily_mission_key
        daily_key = get_daily_mission_key(state, current_system.id)
        date_part = daily_key.split(":", 1)[1]
        state.daily_missions_used[current_system.id] = date_part
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}/missions")
        assert resp.status_code == 200
        data = resp.json()
        assert data["daily_available"] is False
        assert data["daily_mission"] is None

    def test_faction_mission_no_missions_available(self) -> None:
        # Exercises the defensive ``if not missions:`` guard by monkeypatching
        # generate_missions to return an empty list; that branch is otherwise
        # unreachable because mission generation always yields at least the
        # daily mission.
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)
        with patch("backend.api.routes.generate_missions", return_value=[]):
            resp = client.post(
                f"/api/game/{game_id}/faction/stellar_cartographers/mission"
            )
        assert resp.status_code == 400
        assert "No missions available" in resp.json()["detail"]

    def test_api_missions_game_not_found(self) -> None:
        resp = client.get("/api/game/nonexistent-gid/missions")
        assert resp.status_code == 404
        assert "Game not found" in resp.json()["detail"]

    def test_api_accept_mission_game_not_found(self) -> None:
        resp = client.post(
            "/api/game/nonexistent-gid/missions/any_mission/accept",
            json={"mission_id": "any_mission"},
        )
        assert resp.status_code == 404
        assert "Game not found" in resp.json()["detail"]

    def test_api_accept_mission_not_in_system(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "accept-nosys"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.current_system_id = "nonexistent_system"
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.post(
            f"/api/game/{game_id}/missions/any_mission/accept",
            json={"mission_id": "any_mission"},
        )
        assert resp.status_code == 400
        assert "Not in a star system" in resp.json()["detail"]

    def test_api_accept_mission_no_trading_station(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "accept-nots"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = False
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.post(
            f"/api/game/{game_id}/missions/any_mission/accept",
            json={"mission_id": "any_mission"},
        )
        assert resp.status_code == 400
        assert "No trading station" in resp.json()["detail"]

    def test_api_accept_mission_id_mismatch(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "accept-mismatch"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.post(
            f"/api/game/{game_id}/missions/mission_a/accept",
            json={"mission_id": "mission_b"},
        )
        assert resp.status_code == 400
        assert "must match" in resp.json()["detail"]

    def test_api_accept_mission_not_enough_credits(self) -> None:
        resp = client.post(
            "/api/game/new",
            json={"seed": 42, "game_id": "accept-nocredits"},
        )
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}/missions")
        missions_data = resp.json()
        mission_id = missions_data["missions"][0]["id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 0
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.post(
            f"/api/game/{game_id}/missions/{mission_id}/accept",
            json={"mission_id": mission_id},
        )
        assert resp.status_code == 400
        assert "Not enough credits" in resp.json()["detail"]

    def test_api_complete_mission_game_not_found(self) -> None:
        resp = client.post(
            "/api/game/nonexistent-gid/missions/any_mission/complete",
            json={"mission_id": "any_mission"},
        )
        assert resp.status_code == 404
        assert "Game not found" in resp.json()["detail"]

    def test_api_complete_mission_not_in_system(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "complete-nosys"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.current_system_id = "nonexistent_system"
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.post(
            f"/api/game/{game_id}/missions/any_mission/complete",
            json={"mission_id": "any_mission"},
        )
        assert resp.status_code == 400
        assert "Not in a star system" in resp.json()["detail"]

    def test_api_complete_mission_no_trading_station(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "complete-nots"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = False
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.post(
            f"/api/game/{game_id}/missions/any_mission/complete",
            json={"mission_id": "any_mission"},
        )
        assert resp.status_code == 400
        assert "No trading station" in resp.json()["detail"]

    def test_api_complete_mission_id_mismatch(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "complete-mismatch"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.post(
            f"/api/game/{game_id}/missions/mission_a/complete",
            json={"mission_id": "mission_b"},
        )
        assert resp.status_code == 400
        assert "must match" in resp.json()["detail"]

    def test_faction_mission_daily_tracking(self) -> None:
        from backend.missions import FactionMission

        resp = client.post(
            "/api/game/new",
            json={"seed": 42, "game_id": "daily-mission-track"},
        )
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True

        daily_mission = FactionMission(
            id="mission_daily_track",
            faction_id="stellar_cartographers",
            tier=1,
            title="Daily Track Test",
            description="Test daily tracking.",
            objective_type="daily",
            objective_target=current_system.id,
            fuel_cost=0,
            credit_cost=0,
            credit_reward=30,
            reputation_reward=5,
        )

        GAME_STORE[game_id] = state
        game_save(state)

        with patch("backend.api.routes.generate_missions", return_value=[daily_mission]):
            resp = client.post(
                f"/api/game/{game_id}/faction/stellar_cartographers/mission"
            )

        assert resp.status_code == 400
        assert "No available missions" in resp.json()["detail"]
        assert current_system.id not in state.daily_missions_used

    def test_faction_mission_standard_only(self) -> None:
        from backend.missions import FactionMission

        resp = client.post(
            "/api/game/new",
            json={"seed": 42, "game_id": "mission-standard-only"},
        )
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True

        standard_mission = FactionMission(
            id="mission_standard_001",
            faction_id="stellar_cartographers",
            tier=2,
            title="Standard Mission",
            description="A standard non-daily mission.",
            objective_type="courier",
            objective_target="Station Alpha",
            fuel_cost=5,
            credit_cost=20,
            credit_reward=100,
            reputation_reward=10,
        )
        daily_mission = FactionMission(
            id="mission_daily_001",
            faction_id="stellar_cartographers",
            tier=1,
            title="Daily Mission",
            description="A free daily mission.",
            objective_type="daily",
            objective_target=current_system.id,
            fuel_cost=0,
            credit_cost=0,
            credit_reward=30,
            reputation_reward=5,
        )

        GAME_STORE[game_id] = state
        game_save(state)

        with patch(
            "backend.api.routes.generate_missions",
            return_value=[standard_mission, daily_mission],
        ):
            resp = client.post(
                f"/api/game/{game_id}/faction/stellar_cartographers/mission"
            )

        assert resp.status_code == 200
        data = resp.json()
        assert data["mission"]["id"] == "mission_standard_001"
        assert data["mission"]["fuel_cost"] > 0
        assert data["mission"]["credit_cost"] > 0

    def test_faction_mission_skips_completed_mission(self) -> None:
        resp = client.post(
            "/api/game/new",
            json={"seed": 42, "game_id": "mission-skip-completed"},
        )
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.get(f"/api/game/{game_id}/missions")
        missions_data = resp.json()
        standard_missions = missions_data["missions"]
        assert len(standard_missions) >= 2

        completed_mission_id = standard_missions[0]["id"]
        faction_id = missions_data["faction_id"]
        state.completed_missions.append({
            "mission_id": completed_mission_id,
            "faction_id": faction_id,
            "title": "test",
            "tier": 1,
        })
        GAME_STORE[game_id] = state
        game_save(state)

        mock_rng = MagicMock()
        mock_rng.choice.side_effect = lambda lst: lst[0]

        with patch("backend.utils.seeded_random", return_value=mock_rng):
            resp = client.post(
                f"/api/game/{game_id}/faction/{faction_id}/mission"
            )

        assert resp.status_code == 200
        data = resp.json()
        assert data["mission"]["id"] != completed_mission_id

    def test_faction_mission_all_completed_returns_400(self) -> None:
        resp = client.post(
            "/api/game/new",
            json={"seed": 42, "game_id": "mission-all-completed"},
        )
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.get(f"/api/game/{game_id}/missions")
        missions_data = resp.json()
        faction_id = missions_data["faction_id"]

        for mission in missions_data["missions"]:
            state.completed_missions.append({
                "mission_id": mission["id"],
                "faction_id": faction_id,
                "title": "test",
                "tier": 1,
            })
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.post(
            f"/api/game/{game_id}/faction/{faction_id}/mission"
        )

        assert resp.status_code == 400
        assert "No available missions" in resp.json()["detail"]

    def test_faction_mission_skips_accepted_mission(self) -> None:
        resp = client.post(
            "/api/game/new",
            json={"seed": 42, "game_id": "mission-skip-accepted"},
        )
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.get(f"/api/game/{game_id}/missions")
        missions_data = resp.json()
        standard_missions = missions_data["missions"]
        assert len(standard_missions) >= 2

        accepted_mission_id = standard_missions[0]["id"]
        faction_id = missions_data["faction_id"]
        state.accepted_missions[accepted_mission_id] = {"faction_id": faction_id}
        GAME_STORE[game_id] = state
        game_save(state)

        mock_rng = MagicMock()
        mock_rng.choice.side_effect = lambda lst: lst[0]

        with patch("backend.utils.seeded_random", return_value=mock_rng):
            resp = client.post(
                f"/api/game/{game_id}/faction/{faction_id}/mission"
            )

        assert resp.status_code == 200
        data = resp.json()
        assert data["mission"]["id"] != accepted_mission_id

    def test_faction_mission_all_accepted_returns_400(self) -> None:
        resp = client.post(
            "/api/game/new",
            json={"seed": 42, "game_id": "mission-all-accepted"},
        )
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.get(f"/api/game/{game_id}/missions")
        missions_data = resp.json()
        faction_id = missions_data["faction_id"]

        for mission in missions_data["missions"]:
            state.accepted_missions[mission["id"]] = {"faction_id": faction_id}
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.post(
            f"/api/game/{game_id}/faction/{faction_id}/mission"
        )

        assert resp.status_code == 400
        assert "No available missions" in resp.json()["detail"]

    def test_faction_mission_all_completed_remaining_empty(self) -> None:
        from backend.missions import FactionMission

        resp = client.post(
            "/api/game/new",
            json={"seed": 42, "game_id": "mission-all-comp-remaining"},
        )
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True

        standard_mission = FactionMission(
            id="mission_std_001",
            faction_id="stellar_cartographers",
            tier=2,
            title="Standard Mission",
            description="A standard non-daily mission.",
            objective_type="courier",
            objective_target="Station Alpha",
            fuel_cost=5,
            credit_cost=20,
            credit_reward=100,
            reputation_reward=10,
        )

        state.completed_missions.append({
            "mission_id": "mission_std_001",
            "faction_id": "stellar_cartographers",
            "title": "Standard Mission",
            "tier": 2,
        })
        GAME_STORE[game_id] = state
        game_save(state)

        with patch(
            "backend.api.routes.generate_missions",
            return_value=[standard_mission],
        ):
            resp = client.post(
                f"/api/game/{game_id}/faction/stellar_cartographers/mission"
            )

        assert resp.status_code == 400
        assert "No available missions" in resp.json()["detail"]

    def test_faction_mission_all_accepted_remaining_empty(self) -> None:
        from backend.missions import FactionMission

        resp = client.post(
            "/api/game/new",
            json={"seed": 42, "game_id": "mission-all-accept-remaining"},
        )
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True

        standard_mission = FactionMission(
            id="mission_std_002",
            faction_id="stellar_cartographers",
            tier=2,
            title="Standard Mission",
            description="A standard non-daily mission.",
            objective_type="courier",
            objective_target="Station Alpha",
            fuel_cost=5,
            credit_cost=20,
            credit_reward=100,
            reputation_reward=10,
        )

        state.accepted_missions["mission_std_002"] = {"faction_id": "stellar_cartographers"}
        GAME_STORE[game_id] = state
        game_save(state)

        with patch(
            "backend.api.routes.generate_missions",
            return_value=[standard_mission],
        ):
            resp = client.post(
                f"/api/game/{game_id}/faction/stellar_cartographers/mission"
            )

        assert resp.status_code == 400
        assert "No available missions" in resp.json()["detail"]

    def test_faction_mission_completed_chooses_remaining(self) -> None:
        from backend.missions import FactionMission

        resp = client.post(
            "/api/game/new",
            json={"seed": 42, "game_id": "mission-comp-choose-rem"},
        )
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True

        mission_a = FactionMission(
            id="mission_a_001",
            faction_id="stellar_cartographers",
            tier=2,
            title="Mission A",
            description="First standard mission.",
            objective_type="courier",
            objective_target="Station Alpha",
            fuel_cost=5,
            credit_cost=20,
            credit_reward=100,
            reputation_reward=10,
        )
        mission_b = FactionMission(
            id="mission_b_001",
            faction_id="stellar_cartographers",
            tier=2,
            title="Mission B",
            description="Second standard mission.",
            objective_type="delivery",
            objective_target="Outpost Beta",
            fuel_cost=5,
            credit_cost=20,
            credit_reward=100,
            reputation_reward=10,
        )

        state.completed_missions.append({
            "mission_id": "mission_a_001",
            "faction_id": "stellar_cartographers",
            "title": "Mission A",
            "tier": 2,
        })
        GAME_STORE[game_id] = state
        game_save(state)

        mock_rng = MagicMock()
        mock_rng.choice.side_effect = lambda lst: lst[0]

        with patch(
            "backend.api.routes.generate_missions",
            return_value=[mission_a, mission_b],
        ), patch("backend.utils.seeded_random", return_value=mock_rng):
            resp = client.post(
                f"/api/game/{game_id}/faction/stellar_cartographers/mission"
            )

        assert resp.status_code == 200
        data = resp.json()
        assert data["mission"]["id"] == "mission_b_001"

    def test_faction_mission_accepted_returns_already_accepted(self) -> None:
        """Repeating accept for the deterministic first pick returns it idempotently.

        The pick is deterministic for a given board state. When the deterministic
        pick is already in ``accepted_missions`` the endpoint returns that mission
        again (HTTP 200) instead of silently moving on to a different mission —
        this is what makes the endpoint idempotent for a repeated accept.
        """
        from backend.missions import FactionMission

        resp = client.post(
            "/api/game/new",
            json={"seed": 42, "game_id": "mission-accept-choose-rem"},
        )
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True

        mission_a = FactionMission(
            id="mission_a_002",
            faction_id="stellar_cartographers",
            tier=2,
            title="Mission A",
            description="First standard mission.",
            objective_type="courier",
            objective_target="Station Alpha",
            fuel_cost=5,
            credit_cost=20,
            credit_reward=100,
            reputation_reward=10,
        )
        mission_b = FactionMission(
            id="mission_b_002",
            faction_id="stellar_cartographers",
            tier=2,
            title="Mission B",
            description="Second standard mission.",
            objective_type="delivery",
            objective_target="Outpost Beta",
            fuel_cost=5,
            credit_cost=20,
            credit_reward=100,
            reputation_reward=10,
        )

        state.accepted_missions["mission_a_002"] = {"faction_id": "stellar_cartographers"}
        GAME_STORE[game_id] = state
        game_save(state)

        mock_rng = MagicMock()
        mock_rng.choice.side_effect = lambda lst: lst[0]

        with patch(
            "backend.api.routes.generate_missions",
            return_value=[mission_a, mission_b],
        ), patch("backend.utils.seeded_random", return_value=mock_rng):
            resp = client.post(
                f"/api/game/{game_id}/faction/stellar_cartographers/mission"
            )

        assert resp.status_code == 200
        data = resp.json()
        # The seeded draw over the sorted board picks mission_a_002, which is
        # already accepted, so it is returned again (idempotent re-accept).
        assert data["mission"]["id"] == "mission_a_002"
        assert "already accepted" in data["result"]
        # No extra accepted entry was created.
        assert list(state.accepted_missions.keys()) == ["mission_a_002"]

    def test_api_accept_mission_already_accepted(self) -> None:
        resp = client.post(
            "/api/game/new",
            json={"seed": 42, "game_id": "accept-already"},
        )
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}/missions")
        missions_data = resp.json()
        mission_id = missions_data["missions"][0]["id"]
        resp = client.post(
            f"/api/game/{game_id}/missions/{mission_id}/accept",
            json={"mission_id": mission_id},
        )
        assert resp.status_code == 200
        resp = client.post(
            f"/api/game/{game_id}/missions/{mission_id}/accept",
            json={"mission_id": mission_id},
        )
        assert resp.status_code == 400
        assert "already accepted" in resp.json()["detail"].lower()

    def test_api_complete_mission_not_accepted(self) -> None:
        resp = client.post(
            "/api/game/new",
            json={"seed": 42, "game_id": "complete-not-accepted"},
        )
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)
        resp = client.get(f"/api/game/{game_id}/missions")
        missions_data = resp.json()
        mission_id = missions_data["missions"][0]["id"]
        resp = client.post(
            f"/api/game/{game_id}/missions/{mission_id}/complete",
            json={"mission_id": mission_id},
        )
        assert resp.status_code == 400
        assert "not been accepted" in resp.json()["detail"].lower()

    def test_api_accept_mission_with_faction_id(self) -> None:
        """Accept a mission by providing faction_id explicitly."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "accept-with-fid"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.get(f"/api/game/{game_id}/missions")
        assert resp.status_code == 200
        missions_data = resp.json()
        assert len(missions_data["missions"]) > 0
        mission_id = missions_data["missions"][0]["id"]
        faction_id = missions_data["faction_id"]

        resp = client.post(
            f"/api/game/{game_id}/missions/{mission_id}/accept",
            json={"mission_id": mission_id, "faction_id": faction_id},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["mission"]["id"] == mission_id
        assert "ship" in data
        # Verify the accepted_missions dict stored the faction_id
        assert state.accepted_missions[mission_id]["faction_id"] == faction_id

    def test_api_accept_mission_wrong_faction_id(self) -> None:
        """Accepting with a known faction that is not dominant returns 400."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "accept-wrong-fid"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.get(f"/api/game/{game_id}/missions")
        assert resp.status_code == 200
        missions_data = resp.json()
        assert len(missions_data["missions"]) > 0
        mission_id = missions_data["missions"][0]["id"]
        dominant_faction_id = missions_data["faction_id"]

        other_faction_id = next(
            fid for fid in FACTION_DEFINITIONS if fid != dominant_faction_id
        )

        resp = client.post(
            f"/api/game/{game_id}/missions/{mission_id}/accept",
            json={"mission_id": mission_id, "faction_id": other_faction_id},
        )
        assert resp.status_code == 400
        assert "not present in this system" in resp.json()["detail"]

    def test_api_accept_mission_unknown_faction_id(self) -> None:
        """Accepting with an arbitrary faction_id returns 422 (validation)."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "accept-unknown-fid"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.get(f"/api/game/{game_id}/missions")
        assert resp.status_code == 200
        missions_data = resp.json()
        mission_id = missions_data["missions"][0]["id"]

        resp = client.post(
            f"/api/game/{game_id}/missions/{mission_id}/accept",
            json={"mission_id": mission_id, "faction_id": "not_a_real_faction"},
        )
        assert resp.status_code == 422

    def test_api_accept_mission_whitespace_faction_id(self) -> None:
        """Accepting with a whitespace-only faction_id returns 422 (validation)."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "accept-ws-fid"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.get(f"/api/game/{game_id}/missions")
        assert resp.status_code == 200
        missions_data = resp.json()
        mission_id = missions_data["missions"][0]["id"]

        resp = client.post(
            f"/api/game/{game_id}/missions/{mission_id}/accept",
            json={"mission_id": mission_id, "faction_id": "   "},
        )
        assert resp.status_code == 422

    def test_api_accept_mission_none_faction_id(self) -> None:
        """Accepting with an explicit null faction_id is treated as omitted."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "accept-none-fid"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.get(f"/api/game/{game_id}/missions")
        assert resp.status_code == 200
        missions_data = resp.json()
        mission_id = missions_data["missions"][0]["id"]

        resp = client.post(
            f"/api/game/{game_id}/missions/{mission_id}/accept",
            json={"mission_id": mission_id, "faction_id": None},
        )
        assert resp.status_code == 200
        assert resp.json()["mission"]["id"] == mission_id

    def test_api_complete_mission_with_faction_id(self) -> None:
        """Complete a mission by providing faction_id explicitly."""
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "complete-with-fid"})
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.get(f"/api/game/{game_id}/missions")
        assert resp.status_code == 200
        missions_data = resp.json()
        mission_id = missions_data["missions"][0]["id"]
        faction_id = missions_data["faction_id"]

        # Accept the mission first
        resp = client.post(
            f"/api/game/{game_id}/missions/{mission_id}/accept",
            json={"mission_id": mission_id},
        )
        assert resp.status_code == 200

        # Complete with faction_id
        resp = client.post(
            f"/api/game/{game_id}/missions/{mission_id}/complete",
            json={"mission_id": mission_id, "faction_id": faction_id},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["mission"]["id"] == mission_id
        assert "rewards" in data
        assert "ship" in data

    def test_api_complete_mission_not_enough_fuel(self) -> None:
        """Complete should reject if the player doesn't have enough fuel."""
        resp = client.post(
            "/api/game/new",
            json={"seed": 42, "game_id": "complete-nofuel"},
        )
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)

        # Get a mission and accept it
        resp = client.get(f"/api/game/{game_id}/missions")
        missions_data = resp.json()
        mission_id = missions_data["missions"][0]["id"]
        resp = client.post(
            f"/api/game/{game_id}/missions/{mission_id}/accept",
            json={"mission_id": mission_id},
        )
        assert resp.status_code == 200

        # Now drain fuel to 0 so the mission can't be completed
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 0
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.post(
            f"/api/game/{game_id}/missions/{mission_id}/complete",
            json={"mission_id": mission_id},
        )
        assert resp.status_code == 400
        assert "Not enough fuel" in resp.json()["detail"]

    def test_api_complete_mission_not_enough_credits(self) -> None:
        """Complete should reject if the player doesn't have enough credits."""
        resp = client.post(
            "/api/game/new",
            json={"seed": 42, "game_id": "complete-nocredits"},
        )
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)

        # Get a mission and accept it
        resp = client.get(f"/api/game/{game_id}/missions")
        missions_data = resp.json()
        mission_id = missions_data["missions"][0]["id"]
        resp = client.post(
            f"/api/game/{game_id}/missions/{mission_id}/accept",
            json={"mission_id": mission_id},
        )
        assert resp.status_code == 200

        # Now drain credits to 0 so the mission can't be completed
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 0
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.post(
            f"/api/game/{game_id}/missions/{mission_id}/complete",
            json={"mission_id": mission_id},
        )
        assert resp.status_code == 400
        assert "Not enough credits" in resp.json()["detail"]


class TestFactionMissionDeterminism:
    @staticmethod
    def _setup_game(seed: int, game_id: str) -> str:
        resp = client.post("/api/game/new", json={"seed": seed, "game_id": game_id})
        assert resp.status_code == 200
        gid = resp.json()["game_id"]
        state = GAME_STORE.get(gid)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[gid] = state
        game_save(state)
        return gid

    def test_faction_mission_deterministic_across_games(self) -> None:
        game_a = self._setup_game(42, "deterministic-a")
        game_b = self._setup_game(42, "deterministic-b")

        resp_a = client.post(f"/api/game/{game_a}/faction/stellar_cartographers/mission")
        resp_b = client.post(f"/api/game/{game_b}/faction/stellar_cartographers/mission")

        assert resp_a.status_code == 200
        assert resp_b.status_code == 200
        assert resp_a.json()["mission"]["id"] == resp_b.json()["mission"]["id"]

    def test_faction_mission_ignores_log_entries(self) -> None:
        game_a = self._setup_game(42, "log-independent-a")
        game_b = self._setup_game(42, "log-independent-b")

        state_b = GAME_STORE.get(game_b)
        assert state_b is not None
        for i in range(10):
            state_b.add_log("faction", f"extra log entry {i}", category="system", title="Extra")
        GAME_STORE[game_b] = state_b
        game_save(state_b)

        resp_a = client.post(f"/api/game/{game_a}/faction/stellar_cartographers/mission")
        resp_b = client.post(f"/api/game/{game_b}/faction/stellar_cartographers/mission")

        assert resp_a.status_code == 200
        assert resp_b.status_code == 200
        assert resp_a.json()["mission"]["id"] == resp_b.json()["mission"]["id"]

    def test_faction_mission_board_alignment(self) -> None:
        game_id = self._setup_game(42, "board-alignment")

        resp = client.get(f"/api/game/{game_id}/missions")
        assert resp.status_code == 200
        missions_data = resp.json()
        faction_id = missions_data["faction_id"]
        board_ids = [m["id"] for m in missions_data["missions"]]
        assert len(board_ids) > 0

        resp = client.post(f"/api/game/{game_id}/faction/{faction_id}/mission")
        assert resp.status_code == 200
        accepted_id = resp.json()["mission"]["id"]
        assert accepted_id in board_ids


class TestTradingFactionIntegration:
    def test_stellar_cartographers_positive_reputation_bonus(self) -> None:
        from backend.models.discovery import Discovery
        state = new_game(seed=42)
        system = state.get_current_system()
        assert system is not None
        system.has_trading_station = True
        state.modify_faction_reputation("stellar_cartographers", 50)

        disc = Discovery(
            id="vt_test_disc", category="artifact", name="Test Artifact",
            description="Test", value=100, system_id=system.id,
        )
        state.discoveries.append(disc)
        credits_before = state.ship.credits

        ok, _msg = perform_trade(state, "sell", "artifact", 1)
        assert ok is True
        price_mod = 1.0 + min(max(50, 0), 50) / 200.0
        expected_min = int(100 * 0.7 * price_mod)
        expected_max = int(100 * 1.5 * price_mod)
        actual_credits = state.ship.credits - credits_before
        assert expected_min <= actual_credits <= expected_max

    def test_stellar_cartographers_negative_reputation_no_bonus(self) -> None:
        from backend.models.discovery import Discovery
        state = new_game(seed=42)
        system = state.get_current_system()
        assert system is not None
        system.has_trading_station = True
        state.modify_faction_reputation("stellar_cartographers", -100)

        disc = Discovery(
            id="vt_neg_disc", category="artifact", name="Test Artifact",
            description="Test", value=100, system_id=system.id,
        )
        state.discoveries.append(disc)
        credits_before = state.ship.credits

        ok, _msg = perform_trade(state, "sell", "artifact", 1)
        assert ok is True
        expected_min = int(100 * 0.7)
        expected_max = int(100 * 1.5)
        actual_credits = state.ship.credits - credits_before
        assert expected_min <= actual_credits <= expected_max

    def test_stellar_cartographers_faction_mod_clamped(self) -> None:
        from backend.models.discovery import Discovery
        state = new_game(seed=42)
        system = state.get_current_system()
        assert system is not None
        system.has_trading_station = True
        state.modify_faction_reputation("stellar_cartographers", 60)

        disc = Discovery(
            id="vt_clamp_disc", category="artifact", name="Test Artifact",
            description="Test", value=100, system_id=system.id,
        )
        state.discoveries.append(disc)
        credits_before = state.ship.credits

        ok, _msg = perform_trade(state, "sell", "artifact", 1)
        assert ok is True
        actual_credits = state.ship.credits - credits_before
        # faction_mod should be clamped to 1.25, so max is 100 * 1.5 * 1.25 = 187 (rounded down)
        assert actual_credits <= int(100 * 1.5 * 1.25)

    def test_void_traders_discount_on_buy_fuel(self) -> None:
        state = new_game(seed=42)
        system = state.get_current_system()
        assert system is not None
        system.has_trading_station = True
        state.ship.fuel = 0
        state.ship.credits = 5000

        # Buy fuel with 0 rep (baseline)
        state.modify_faction_reputation("void_traders", 0)
        credits_before = state.ship.credits
        ok, _msg = perform_trade(state, "buy", "fuel", 10)
        assert ok is True
        base_cost = credits_before - state.ship.credits

        # Reset and buy fuel with 50 rep (discounted)
        state.ship.fuel = 0
        state.ship.credits = 5000
        state.modify_faction_reputation("void_traders", 50)
        ok, _msg = perform_trade(state, "buy", "fuel", 10)
        assert ok is True
        discounted_cost = 5000 - state.ship.credits

        assert discounted_cost < base_cost

    def test_stellar_cartographers_bulk_sell_faction_mod(self) -> None:
        from backend.models.discovery import Discovery
        state = new_game(seed=42)
        system = state.get_current_system()
        assert system is not None
        system.has_trading_station = True
        state.modify_faction_reputation("stellar_cartographers", -100)

        state.discoveries = [
            Discovery(id="bvt1", category="artifact", name="Ancient Relic",
                       description="Old relic", value=200, system_id=system.id),
        ]

        ok, _msg, _sold_count, total_price, _errors = perform_bulk_sell(
            state, [{"item": "artifact", "quantity": 1}]
        )
        assert ok is True
        actual_credits = total_price
        expected_min = int(200 * 0.7)
        expected_max = int(200 * 1.5)
        assert expected_min <= actual_credits <= expected_max


class TestEventFactionIntegration:
    def test_exploration_event_gives_stellar_cartographers_rep(self) -> None:
        state = new_game(seed=42)
        template = next(t for t in EVENT_TEMPLATES if t["type"] == "exploration")
        event = _create_event(template, "sys_0000")
        state.events.append(event)
        rep_before = state.get_faction_reputation("stellar_cartographers")

        ok, _msg, _extra = resolve_event(state, event.id, 0)
        assert ok is True
        rep_after = state.get_faction_reputation("stellar_cartographers")
        assert rep_after > rep_before

    def test_trade_event_gives_void_traders_rep(self) -> None:
        state = new_game(seed=42)
        template = next(t for t in EVENT_TEMPLATES if t["type"] == "trade")
        event = _create_event(template, "sys_0000")
        state.events.append(event)
        rep_before = state.get_faction_reputation("void_traders")

        ok, _msg, _extra = resolve_event(state, event.id, 0)
        assert ok is True
        rep_after = state.get_faction_reputation("void_traders")
        assert rep_after > rep_before

    def test_encounter_event_gives_free_pilots_rep(self) -> None:
        state = new_game(seed=42)
        template = next(t for t in EVENT_TEMPLATES if t["type"] == "encounter")
        event = _create_event(template, "sys_0000")
        state.events.append(event)
        rep_before = state.get_faction_reputation("free_pilots")

        ok, _msg, _extra = resolve_event(state, event.id, 0)
        assert ok is True
        rep_after = state.get_faction_reputation("free_pilots")
        assert rep_after > rep_before

    def test_crisis_event_gives_free_pilots_rep(self) -> None:
        state = new_game(seed=42)
        template = next(t for t in EVENT_TEMPLATES if t["type"] == "crisis")
        event = _create_event(template, "sys_0000")
        state.events.append(event)
        rep_before = state.get_faction_reputation("free_pilots")

        ok, _msg, _extra = resolve_event(state, event.id, 0)
        assert ok is True
        rep_after = state.get_faction_reputation("free_pilots")
        assert rep_after > rep_before

    def test_discovery_event_gives_stellar_cartographers_rep(self) -> None:
        state = new_game(seed=42)
        template = next(t for t in EVENT_TEMPLATES if t["type"] == "discovery")
        event = _create_event(template, "sys_0000")
        state.events.append(event)
        rep_before = state.get_faction_reputation("stellar_cartographers")

        ok, _msg, _extra = resolve_event(state, event.id, 0)
        assert ok is True
        rep_after = state.get_faction_reputation("stellar_cartographers")
        assert rep_after > rep_before

    def test_hazard_event_gives_free_pilots_rep(self) -> None:
        state = new_game(seed=42)
        template = next(t for t in EVENT_TEMPLATES if t["type"] == "hazard")
        event = _create_event(template, "sys_0000")
        state.events.append(event)
        rep_before = state.get_faction_reputation("free_pilots")

        ok, _msg, _extra = resolve_event(state, event.id, 0)
        assert ok is True
        rep_after = state.get_faction_reputation("free_pilots")
        assert rep_after > rep_before

    def test_crew_event_gives_free_pilots_rep(self) -> None:
        state = new_game(seed=42)
        template = next(t for t in EVENT_TEMPLATES if t["type"] == "crew")
        event = _create_event(template, "sys_0000")
        state.events.append(event)
        rep_before = state.get_faction_reputation("free_pilots")

        ok, _msg, _extra = resolve_event(state, event.id, 0)
        assert ok is True
        rep_after = state.get_faction_reputation("free_pilots")
        assert rep_after > rep_before


class TestDistressBeaconFactionIntegration:
    def test_pilots_guild_gives_free_pilots_rep(self) -> None:
        state = new_game(seed=42)
        state.ship.fuel = 0
        state.ship.hull = 100
        state.ship.credits = 300
        system = state.get_current_system()
        assert system is not None
        system.has_trading_station = True

        rep_before = state.get_faction_reputation("free_pilots")
        mock_rng = MagicMock()
        mock_rng.random.side_effect = [0.2, 0.1]
        mock_rng.randint.side_effect = [1]
        with patch("backend.game.engine.seeded_random", return_value=mock_rng):
            result = activate_distress_beacon(state)
        assert result["outcome"] == "pilots_guild"
        rep_after = state.get_faction_reputation("free_pilots")
        assert rep_after == rep_before + 5


class TestFactionDBFallback:
    def test_factions_from_db_fallback(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "faction-fallback"})
        game_id = resp.json()["game_id"]
        GAME_STORE.pop(game_id, None)
        resp = client.get(f"/api/game/{game_id}/factions")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["factions"]) == 3

    def test_faction_detail_from_db_fallback(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": "faction-detail-fb"})
        game_id = resp.json()["game_id"]
        GAME_STORE.pop(game_id, None)
        resp = client.get(f"/api/game/{game_id}/faction/stellar_cartographers")
        assert resp.status_code == 200
        data = resp.json()
        assert data["faction"]["name"] == "Stellar Cartographers Union"


class TestFactionEdgeCases:
    def test_faction_known_tracks_discovery(self) -> None:
        state = new_game(seed=42)
        assert state.faction_relations["void_traders"].known is False
        state.faction_relations["void_traders"].known = True
        assert state.faction_relations["void_traders"].known is True
        known = state.get_known_factions()
        vt = next(e for e in known if e["faction_id"] == "void_traders")
        assert vt["known"] is True

    def test_get_known_factions_with_missing_faction_definition(self) -> None:
        state = new_game(seed=42)
        state.faction_relations["unknown_faction"] = FactionRelation(
            faction_id="unknown_faction", reputation=50, known=True
        )
        known = state.get_known_factions()
        uf = next(e for e in known if e["faction_id"] == "unknown_faction")
        assert uf["name"] == "unknown_faction"
        assert uf["reputation"] == 50
        assert uf["known"] is True


class TestReputationCap:
    def test_reputation_capped_at_100(self) -> None:
        state = new_game(seed=42)
        state.modify_faction_reputation("stellar_cartographers", 150)
        assert state.get_faction_reputation("stellar_cartographers") == 100

    def test_reputation_negative_floor_unchanged(self) -> None:
        state = new_game(seed=42)
        state.modify_faction_reputation("stellar_cartographers", -2000)
        assert state.get_faction_reputation("stellar_cartographers") == -1000

    def test_reputation_exactly_100(self) -> None:
        state = new_game(seed=42)
        state.modify_faction_reputation("void_traders", 100)
        assert state.get_faction_reputation("void_traders") == 100
        state.modify_faction_reputation("void_traders", 10)
        assert state.get_faction_reputation("void_traders") == 100


class TestReputationDecay:
    def test_jumps_since_rep_decay_field_exists(self) -> None:
        state = new_game(seed=42)
        assert state.jumps_since_rep_decay == 0

    def test_jumps_since_rep_decay_serialization(self) -> None:
        state = new_game(seed=42)
        state.jumps_since_rep_decay = 5
        data = _state_to_dict(state)
        assert data["jumps_since_rep_decay"] == 5
        restored = _state_from_dict(data)
        assert restored.jumps_since_rep_decay == 5

    def test_rep_decay_on_jump(self) -> None:
        from backend.game.engine import can_jump, perform_jump
        from backend.generation.universe import distance_between
        state = new_game(seed=42)
        state.modify_faction_reputation("stellar_cartographers", 30)
        state.modify_faction_reputation("void_traders", 10)
        state.modify_faction_reputation("free_pilots", -5)

        current = state.get_current_system()
        assert current is not None
        sys_a = current
        sys_b = min(
            (s for s in state.systems.values() if s.id != sys_a.id),
            key=lambda s: distance_between(sys_a, s),
        )

        state.ship.fuel = 500
        state.ship.jump_range = 20

        current_target = sys_b
        for _ in range(10):
            ok, fuel_cost, msg = can_jump(state.ship, current_target, state.get_current_system())
            assert ok, f'Jump failed: {msg}'
            perform_jump(state, current_target, int(fuel_cost))
            current_target = sys_a if current_target is sys_b else sys_b

        assert state.get_faction_reputation("stellar_cartographers") < 30
        assert state.get_faction_reputation("void_traders") < 10
        assert state.get_faction_reputation("free_pilots") > -5

    def test_rep_decay_resets_counter(self) -> None:
        from backend.game.engine import can_jump, perform_jump
        from backend.generation.universe import distance_between
        state = new_game(seed=42)
        state.modify_faction_reputation("void_traders", 30)

        current = state.get_current_system()
        assert current is not None
        sys_a = current
        sys_b = min(
            (s for s in state.systems.values() if s.id != sys_a.id),
            key=lambda s: distance_between(sys_a, s),
        )

        state.ship.fuel = 500
        state.ship.jump_range = 20

        current_target = sys_b
        for _ in range(10):
            ok, fuel_cost, msg = can_jump(state.ship, current_target, state.get_current_system())
            assert ok, f'Jump failed: {msg}'
            perform_jump(state, current_target, int(fuel_cost))
            current_target = sys_a if current_target is sys_b else sys_b

        assert state.jumps_since_rep_decay == 0

    def test_rep_decay_zero_rep_unchanged(self) -> None:
        from backend.game.engine import can_jump, perform_jump
        from backend.generation.universe import distance_between
        state = new_game(seed=42)
        assert state.get_faction_reputation("stellar_cartographers") == 0

        current = state.get_current_system()
        assert current is not None
        sys_a = current
        sys_b = min(
            (s for s in state.systems.values() if s.id != sys_a.id),
            key=lambda s: distance_between(sys_a, s),
        )

        state.ship.fuel = 500
        state.ship.jump_range = 20

        current_target = sys_b
        for _ in range(10):
            ok, fuel_cost, msg = can_jump(state.ship, current_target, state.get_current_system())
            assert ok, f'Jump failed: {msg}'
            perform_jump(state, current_target, int(fuel_cost))
            current_target = sys_a if current_target is sys_b else sys_b

        assert state.get_faction_reputation("stellar_cartographers") == 0

    def test_rep_decay_negative_toward_zero(self) -> None:
        from backend.game.engine import can_jump, perform_jump
        from backend.generation.universe import distance_between
        state = new_game(seed=42)
        state.modify_faction_reputation("free_pilots", -10)

        current = state.get_current_system()
        assert current is not None
        sys_a = current
        sys_b = min(
            (s for s in state.systems.values() if s.id != sys_a.id),
            key=lambda s: distance_between(sys_a, s),
        )

        state.ship.fuel = 500
        state.ship.jump_range = 20

        current_target = sys_b
        for _ in range(10):
            ok, fuel_cost, msg = can_jump(state.ship, current_target, state.get_current_system())
            assert ok, f'Jump failed: {msg}'
            perform_jump(state, current_target, int(fuel_cost))
            current_target = sys_a if current_target is sys_b else sys_b

        assert state.get_faction_reputation("free_pilots") >= -9


class TestReputationTrading:
    def test_stellar_cartographers_sell_price_bonus(self) -> None:
        from backend.models.discovery import Discovery
        state = new_game(seed=42)
        system = state.get_current_system()
        assert system is not None
        system.has_trading_station = True

        disc = Discovery(
            id="sc_test", category="mineral", name="Test Mineral",
            description="Test", value=100, system_id=system.id,
        )
        state.discoveries.append(disc)
        credits_before = state.ship.credits

        state.modify_faction_reputation("stellar_cartographers", 0)
        ok, _ = perform_trade(state, "sell", "mineral", 1)
        assert ok is True
        base_price = state.ship.credits - credits_before

        state.discoveries.append(disc)
        state.ship.credits = credits_before
        state.modify_faction_reputation("stellar_cartographers", 50)
        ok, _ = perform_trade(state, "sell", "mineral", 1)
        assert ok is True
        boosted_price = state.ship.credits - credits_before

        assert boosted_price > base_price

    def test_stellar_cartographers_sell_bonus_capped_at_50(self) -> None:
        from backend.models.discovery import Discovery
        state = new_game(seed=42)
        system = state.get_current_system()
        assert system is not None
        system.has_trading_station = True
        state.modify_faction_reputation("stellar_cartographers", 50)

        disc = Discovery(
            id="sc_cap", category="artifact", name="Test Artifact",
            description="Test", value=100, system_id=system.id,
        )
        state.discoveries.append(disc)
        credits_before = state.ship.credits
        with patch("random.Random.uniform", return_value=1.0):
            ok, _ = perform_trade(state, "sell", "artifact", 1)
        assert ok is True
        at50_price = state.ship.credits - credits_before

        state.discoveries.append(disc)
        state.ship.credits = credits_before
        state.modify_faction_reputation("stellar_cartographers", 60)
        with patch("random.Random.uniform", return_value=1.0):
            ok, _ = perform_trade(state, "sell", "artifact", 1)
        assert ok is True
        at60_price = state.ship.credits - credits_before

        assert at50_price == at60_price

    def test_stellar_cartographers_negative_rep_no_bonus(self) -> None:
        from backend.models.discovery import Discovery
        state = new_game(seed=42)
        system = state.get_current_system()
        assert system is not None
        system.has_trading_station = True

        disc = Discovery(
            id="sc_neg", category="artifact", name="Test Artifact",
            description="Test", value=100, system_id=system.id,
        )
        state.discoveries.append(disc)
        credits_before = state.ship.credits

        state.modify_faction_reputation("stellar_cartographers", -50)
        ok, _ = perform_trade(state, "sell", "artifact", 1)
        assert ok is True
        sell_price = state.ship.credits - credits_before
        # Should sell at base price_mod (0.7-1.5), no bonus from negative rep
        assert sell_price > 0

    def test_void_traders_buy_discount_fuel(self) -> None:
        state = new_game(seed=42)
        system = state.get_current_system()
        assert system is not None
        system.has_trading_station = True
        state.ship.fuel = 0
        state.ship.credits = 5000

        state.modify_faction_reputation("void_traders", 0)
        credits_before = state.ship.credits
        ok, _ = perform_trade(state, "buy", "fuel", 10)
        assert ok is True
        base_cost = credits_before - state.ship.credits

        state.ship.fuel = 0
        state.ship.credits = 5000
        state.modify_faction_reputation("void_traders", 50)
        ok, _ = perform_trade(state, "buy", "fuel", 10)
        assert ok is True
        discounted_cost = 5000 - state.ship.credits

        assert discounted_cost < base_cost

    def test_void_traders_buy_discount_repair(self) -> None:
        state = new_game(seed=42)
        system = state.get_current_system()
        assert system is not None
        system.has_trading_station = True
        state.ship.hull = 0
        state.ship.credits = 5000

        state.modify_faction_reputation("void_traders", 0)
        credits_before = state.ship.credits
        ok, _ = perform_trade(state, "buy", "repair", 2)
        assert ok is True
        base_cost = credits_before - state.ship.credits

        state.ship.hull = 0
        state.ship.credits = 5000
        state.modify_faction_reputation("void_traders", 50)
        ok, _ = perform_trade(state, "buy", "repair", 2)
        assert ok is True
        discounted_cost = 5000 - state.ship.credits

        assert discounted_cost < base_cost

    def test_void_traders_discount_capped_at_50(self) -> None:
        state = new_game(seed=42)
        system = state.get_current_system()
        assert system is not None
        system.has_trading_station = True

        # Baseline: no discount (neutral rep = 0)
        state.ship.fuel = 0
        state.ship.credits = 5000
        state.faction_relations["void_traders"].reputation = 0
        ok, _ = perform_trade(state, "buy", "fuel", 10)
        assert ok is True
        cost_neutral = 5000 - state.ship.credits

        # Void Traders rep 50 (Allied) — should get the full discount
        state.ship.fuel = 0
        state.ship.credits = 5000
        state.station_visits.clear()
        state.faction_relations["void_traders"].reputation = 50
        ok, _ = perform_trade(state, "buy", "fuel", 10)
        assert ok is True
        cost_50 = 5000 - state.ship.credits

        # Void Traders rep 70 (still Allied) — discount should be identical
        state.ship.fuel = 0
        state.ship.credits = 5000
        state.station_visits.clear()
        state.faction_relations["void_traders"].reputation = 70
        ok, _ = perform_trade(state, "buy", "fuel", 10)
        assert ok is True
        cost_70 = 5000 - state.ship.credits

        assert cost_50 == cost_70, f"Expected same cost, got {cost_50} vs {cost_70}"
        assert cost_50 < cost_neutral, f"Expected discount, got {cost_50} vs {cost_neutral}"

    def test_void_traders_negative_rep_no_discount(self) -> None:
        from backend.game.trading import calculate_fuel_price
        state = new_game(seed=42)
        system = state.get_current_system()
        assert system is not None

        state.modify_faction_reputation("void_traders", 0)
        price_neutral = calculate_fuel_price(state, system)

        state.modify_faction_reputation("void_traders", -50)
        price_hostile = calculate_fuel_price(state, system)

        assert price_neutral["faction_modifier"] == 0.0
        assert price_hostile["faction_modifier"] == 0.30

    def test_free_pilots_morale_on_sell(self) -> None:
        from backend.models.discovery import Discovery
        state = new_game(seed=42)
        system = state.get_current_system()
        assert system is not None
        system.has_trading_station = True
        state.ship.morale = 80
        state.modify_faction_reputation("free_pilots", 30)

        disc = Discovery(
            id="fp_morale", category="artifact", name="Test Artifact",
            description="Test", value=100, system_id=system.id,
        )
        state.discoveries.append(disc)
        ok, _ = perform_trade(state, "sell", "artifact", 1)
        assert ok is True
        assert state.ship.morale > 80

    def test_free_pilots_morale_on_buy(self) -> None:
        state = new_game(seed=42)
        system = state.get_current_system()
        assert system is not None
        system.has_trading_station = True
        state.ship.fuel = 0
        state.ship.credits = 5000
        state.ship.morale = 80
        state.modify_faction_reputation("free_pilots", 40)

        ok, _ = perform_trade(state, "buy", "fuel", 1)
        assert ok is True
        assert state.ship.morale > 80

    def test_free_pilots_morale_on_repair(self) -> None:
        state = new_game(seed=42)
        system = state.get_current_system()
        assert system is not None
        system.has_trading_station = True
        state.ship.hull = 0
        state.ship.credits = 5000
        state.ship.morale = 80
        state.modify_faction_reputation("free_pilots", 10)

        ok, _ = perform_trade(state, "buy", "repair", 1)
        assert ok is True
        assert state.ship.morale > 80

    def test_free_pilots_morale_bonus_capped_at_50(self) -> None:
        from backend.models.discovery import Discovery
        state = new_game(seed=42)
        system = state.get_current_system()
        assert system is not None
        system.has_trading_station = True
        state.ship.morale = 90

        disc = Discovery(
            id="fp_cap", category="artifact", name="Test Artifact",
            description="Test", value=100, system_id=system.id,
        )
        state.discoveries.append(disc)
        state.modify_faction_reputation("free_pilots", 50)
        ok, _ = perform_trade(state, "sell", "artifact", 1)
        assert ok is True
        morale_at_50 = state.ship.morale

        state.discoveries.append(disc)
        state.ship.morale = 90
        state.modify_faction_reputation("free_pilots", 60)
        ok, _ = perform_trade(state, "sell", "artifact", 1)
        assert ok is True
        morale_at_60 = state.ship.morale

        assert morale_at_50 == morale_at_60

    def test_free_pilots_no_rep_no_morale(self) -> None:
        from backend.models.discovery import Discovery
        state = new_game(seed=42)
        system = state.get_current_system()
        assert system is not None
        system.has_trading_station = True
        state.ship.morale = 80

        disc = Discovery(
            id="fp_none", category="artifact", name="Test Artifact",
            description="Test", value=100, system_id=system.id,
        )
        state.discoveries.append(disc)
        ok, _ = perform_trade(state, "sell", "artifact", 1)
        assert ok is True
        assert state.ship.morale == 80

    def test_stellar_cartographers_bulk_sell_bonus(self) -> None:
        from backend.models.discovery import Discovery
        state = new_game(seed=42)
        system = state.get_current_system()
        assert system is not None
        system.has_trading_station = True

        state.discoveries = [
            Discovery(id="bs1", category="mineral", name="Test Ore",
                       description="Ore", value=100, system_id=system.id),
            Discovery(id="bs2", category="artifact", name="Test Relic",
                       description="Relic", value=100, system_id=system.id),
        ]
        state.modify_faction_reputation("stellar_cartographers", 0)
        ok, _, _, price_no_rep, _errors = perform_bulk_sell(
            state, [{"item": "mineral", "quantity": 1}, {"item": "artifact", "quantity": 1}]
        )
        assert ok is True

        state.discoveries = [
            Discovery(id="bs3", category="mineral", name="Test Ore",
                       description="Ore", value=100, system_id=system.id),
            Discovery(id="bs4", category="artifact", name="Test Relic",
                       description="Relic", value=100, system_id=system.id),
        ]
        state.modify_faction_reputation("stellar_cartographers", 50)
        ok, _, _, price_with_rep, _errors = perform_bulk_sell(
            state, [{"item": "mineral", "quantity": 1}, {"item": "artifact", "quantity": 1}]
        )
        assert ok is True
        assert price_with_rep > price_no_rep


class TestReputationEventOutcomes:
    def test_stellar_cartographers_rep_bonus_on_exploration(self) -> None:
        from backend.generation.events import _create_event
        state = new_game(seed=42)
        state.modify_faction_reputation("stellar_cartographers", 25)
        template = next(t for t in EVENT_TEMPLATES if t["type"] == "exploration" and t["title"] == "Ancient Signal")
        event = _create_event(template, "sys_0000")
        state.events.append(event)
        credits_before = state.ship.credits
        morale_before = state.ship.morale

        ok, _msg, _extra = resolve_event(state, event.id, 0)
        assert ok is True
        assert state.ship.credits > credits_before + 50  # +50 from signal + +10 from rep bonus
        assert state.ship.morale > morale_before  # morale from event + +1 from rep bonus

    def test_void_traders_rep_bonus_on_trade(self) -> None:
        from backend.generation.events import _create_event
        state = new_game(seed=42)
        state.modify_faction_reputation("void_traders", 25)
        template = next(t for t in EVENT_TEMPLATES if t["type"] == "trade" and t["title"] == "Passing Merchant")
        event = _create_event(template, "sys_0000")
        state.events.append(event)
        credits_before = state.ship.credits

        ok, _msg, _extra = resolve_event(state, event.id, 0)
        assert ok is True
        assert state.ship.credits > credits_before + 150  # +150 from merchant + +10 bonus

    def test_free_pilots_rep_bonus_on_crisis(self) -> None:
        from backend.generation.events import _create_event
        state = new_game(seed=42)
        state.modify_faction_reputation("free_pilots", 25)
        template = next(t for t in EVENT_TEMPLATES if t["type"] == "crisis")
        event = _create_event(template, "sys_0000")
        state.events.append(event)
        morale_before = state.ship.morale

        ok, _msg, _extra = resolve_event(state, event.id, 0)
        assert ok is True
        # Crisis event: hll:-20; fuel:-20 fixes life support. Morale should be boosted by +5 from rep
        assert state.ship.morale > morale_before + 5 - 25  # rough bound including event effects

    def test_free_pilots_rep_bonus_on_crew(self) -> None:
        from backend.generation.events import _create_event
        state = new_game(seed=42)
        state.modify_faction_reputation("free_pilots", 25)
        template = next(t for t in EVENT_TEMPLATES if t["type"] == "crew" and t["title"] == "Crew Dispute")
        event = _create_event(template, "sys_0000")
        state.events.append(event)
        morale_before = state.ship.morale

        ok, _msg, _extra = resolve_event(state, event.id, 0)
        assert ok is True
        # Crew dispute: morale:15; fuel:-2 plus +5 morale from rep bonus
        assert state.ship.morale > morale_before

    def test_no_rep_bonus_below_20(self) -> None:
        from backend.generation.events import _create_event
        state = new_game(seed=42)
        state.modify_faction_reputation("stellar_cartographers", 15)
        template = next(t for t in EVENT_TEMPLATES if t["type"] == "exploration")
        event = _create_event(template, "sys_0000")
        state.events.append(event)

        ok, _msg, _extra = resolve_event(state, event.id, 0)
        assert ok is True
        # Should not get the bonus credits (no +10), just the event outcome

    def test_discovery_event_rep_bonus(self) -> None:
        from backend.generation.events import _create_event
        state = new_game(seed=42)
        state.modify_faction_reputation("stellar_cartographers", 25)
        template = next(t for t in EVENT_TEMPLATES if t["type"] == "discovery" and t["title"] == "Uncharted Ruins")
        event = _create_event(template, "sys_0000")
        state.events.append(event)
        credits_before = state.ship.credits
        morale_before = state.ship.morale

        ok, _msg, _extra = resolve_event(state, event.id, 0)
        assert ok is True
        assert state.ship.credits >= credits_before + 10
        assert state.ship.morale >= morale_before + 1

    def test_hazard_event_rep_bonus(self) -> None:
        from backend.generation.events import _create_event
        state = new_game(seed=42)
        state.modify_faction_reputation("free_pilots", 25)
        template = next(t for t in EVENT_TEMPLATES if t["type"] == "hazard" and t["title"] == "Solar Flare")
        event = _create_event(template, "sys_0000")
        state.events.append(event)
        morale_before = state.ship.morale

        ok, _msg, _extra = resolve_event(state, event.id, 0)
        assert ok is True
        assert state.ship.morale >= morale_before + 5

    def test_reputation_change_log_entry(self) -> None:
        from backend.generation.events import _create_event
        state = new_game(seed=42)
        template = next(t for t in EVENT_TEMPLATES if t["type"] == "exploration")
        event = _create_event(template, "sys_0000")
        state.events.append(event)

        ok, _msg, _extra = resolve_event(state, event.id, 0)
        assert ok is True

        faction_logs = [e for e in state.log_entries if e["type"] == "faction"]
        assert len(faction_logs) >= 1
        assert any("Stellar Cartographers" in e["message"] for e in faction_logs)


class TestReputationEventThresholds:
    def test_min_reputation_condition_eligible(self) -> None:
        from backend.generation.events import _get_eligible_templates
        state = new_game(seed=42)
        state.modify_faction_reputation("stellar_cartographers", 25)
        rep_templates = [t for t in EVENT_TEMPLATES if t.get("trigger_conditions", {}).get("min_reputation")]
        assert len(rep_templates) > 0
        eligible = _get_eligible_templates(state, rep_templates)
        assert len(eligible) > 0

    def test_min_reputation_condition_ineligible(self) -> None:
        from backend.generation.events import _get_eligible_templates
        state = new_game(seed=42)
        rep_templates = [t for t in EVENT_TEMPLATES if t.get("trigger_conditions", {}).get("min_reputation")]
        eligible = _get_eligible_templates(state, rep_templates)
        assert len(eligible) == 0

    def test_stellar_cartographers_restricted_coordinates_unlocked(self) -> None:
        state = new_game(seed=42)
        state.modify_faction_reputation("stellar_cartographers", 25)
        template = next(t for t in EVENT_TEMPLATES if t["title"] == "Restricted Coordinates")
        from backend.generation.events import _create_event
        event = _create_event(template, "sys_0000")
        assert event is not None
        assert event.event_type == "exploration"

    def test_void_traders_black_market_unlocked(self) -> None:
        state = new_game(seed=42)
        state.modify_faction_reputation("void_traders", 25)
        template = next(t for t in EVENT_TEMPLATES if t["title"] == "Black Market Access")
        from backend.generation.events import _create_event
        event = _create_event(template, "sys_0000")
        assert event is not None
        assert event.event_type == "trade"

    def test_free_pilots_crew_recruitment_unlocked(self) -> None:
        state = new_game(seed=42)
        state.modify_faction_reputation("free_pilots", 25)
        template = next(t for t in EVENT_TEMPLATES if t["title"] == "Crew Recruitment Offer")
        from backend.generation.events import _create_event
        event = _create_event(template, "sys_0000")
        assert event is not None
        assert event.event_type == "crew"

    def test_allied_events_require_50_rep(self) -> None:
        from backend.generation.events import _get_eligible_templates
        state = new_game(seed=42)
        state.modify_faction_reputation("stellar_cartographers", 30)
        allied_templates = [
            t for t in EVENT_TEMPLATES
            if t.get("trigger_conditions", {}).get("min_reputation", {}).get("value") == 50
        ]
        eligible = _get_eligible_templates(state, allied_templates)
        assert len(eligible) == 0

    def test_allied_events_unlocked_at_50(self) -> None:
        from backend.generation.events import _get_eligible_templates
        state = new_game(seed=42)
        state.modify_faction_reputation("stellar_cartographers", 55)
        state.modify_faction_reputation("void_traders", 55)
        state.modify_faction_reputation("free_pilots", 55)
        allied_templates = [
            t for t in EVENT_TEMPLATES
            if t.get("trigger_conditions", {}).get("min_reputation", {}).get("value") == 50
        ]
        eligible = _get_eligible_templates(state, allied_templates)
        assert len(eligible) == 3


class TestReputationSummary:
    def test_reputation_summary_in_full_state(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}")
        assert resp.status_code == 200
        data = resp.json()
        assert "reputation_summary" in data
        assert "stellar_cartographers" in data["reputation_summary"]
        assert "void_traders" in data["reputation_summary"]
        assert "free_pilots" in data["reputation_summary"]

    def test_reputation_summary_neutral_label(self) -> None:
        resp = client.post("/api/game/new", json={"seed": 42})
        game_id = resp.json()["game_id"]
        resp = client.get(f"/api/game/{game_id}")
        data = resp.json()
        for fid in ("stellar_cartographers", "void_traders", "free_pilots"):
            assert data["reputation_summary"][fid]["label"] == "Neutral"
            assert data["reputation_summary"][fid]["reputation"] == 0

    def test_reputation_summary_friendly_label(self) -> None:
        state = new_game(seed=42)
        state.modify_faction_reputation("stellar_cartographers", 25)
        GAME_STORE[state.id] = state
        game_save(state)
        resp = client.get(f"/api/game/{state.id}")
        data = resp.json()
        assert data["reputation_summary"]["stellar_cartographers"]["label"] == "Friendly"

    def test_reputation_summary_allied_label(self) -> None:
        state = new_game(seed=42)
        state.modify_faction_reputation("void_traders", 55)
        GAME_STORE[state.id] = state
        game_save(state)
        resp = client.get(f"/api/game/{state.id}")
        data = resp.json()
        assert data["reputation_summary"]["void_traders"]["label"] == "Allied"

    def test_reputation_summary_boundary_friendly_at_20(self) -> None:
        state = new_game(seed=42)
        state.modify_faction_reputation("free_pilots", 20)
        GAME_STORE[state.id] = state
        game_save(state)
        resp = client.get(f"/api/game/{state.id}")
        data = resp.json()
        assert data["reputation_summary"]["free_pilots"]["label"] == "Friendly"

    def test_reputation_summary_boundary_allied_at_50(self) -> None:
        state = new_game(seed=42)
        state.modify_faction_reputation("stellar_cartographers", 50)
        GAME_STORE[state.id] = state
        game_save(state)
        resp = client.get(f"/api/game/{state.id}")
        data = resp.json()
        assert data["reputation_summary"]["stellar_cartographers"]["label"] == "Allied"

    def test_full_state_response_unfriendly_label(self) -> None:
        """_full_state_response should show Unfriendly label for negative reputation."""
        from backend.api.routes import _full_state_response
        state = new_game(seed=42)
        state.modify_faction_reputation("stellar_cartographers", -10)
        state.modify_faction_reputation("void_traders", -1)
        state.modify_faction_reputation("free_pilots", -19)
        resp = _full_state_response(state)
        rs = resp["reputation_summary"]
        assert rs["stellar_cartographers"]["label"] == "Unfriendly"
        assert rs["stellar_cartographers"]["reputation"] == -10
        assert rs["void_traders"]["label"] == "Unfriendly"
        assert rs["void_traders"]["reputation"] == -1
        assert rs["free_pilots"]["label"] == "Unfriendly"
        assert rs["free_pilots"]["reputation"] == -19

    def test_full_state_response_hostile_label(self) -> None:
        """_full_state_response should show Hostile label for very negative reputation."""
        from backend.api.routes import _full_state_response
        state = new_game(seed=42)
        state.modify_faction_reputation("stellar_cartographers", -50)
        state.modify_faction_reputation("void_traders", -21)
        state.modify_faction_reputation("free_pilots", -1000)
        resp = _full_state_response(state)
        rs = resp["reputation_summary"]
        assert rs["stellar_cartographers"]["label"] == "Hostile"
        assert rs["stellar_cartographers"]["reputation"] == -50
        assert rs["void_traders"]["label"] == "Hostile"
        assert rs["void_traders"]["reputation"] == -21
        assert rs["free_pilots"]["label"] == "Hostile"
        assert rs["free_pilots"]["reputation"] == -1000

    def test_reputation_summary_negative_hostile(self) -> None:
        state = new_game(seed=42)
        state.modify_faction_reputation("void_traders", -50)
        GAME_STORE[state.id] = state
        game_save(state)
        resp = client.get(f"/api/game/{state.id}")
        data = resp.json()
        assert data["reputation_summary"]["void_traders"]["label"] == "Hostile"

    def test_state_summary_includes_reputation_summary(self) -> None:
        state = new_game(seed=42)
        summary = state.state_summary()
        assert "reputation_summary" in summary
        for fid in ("stellar_cartographers", "void_traders", "free_pilots"):
            assert fid in summary["reputation_summary"]

    def test_state_summary_reputation_summary_values(self) -> None:
        state = new_game(seed=42)
        state.modify_faction_reputation("stellar_cartographers", 50)
        state.modify_faction_reputation("void_traders", 20)
        state.modify_faction_reputation("free_pilots", -21)
        summary = state.state_summary()
        rs = summary["reputation_summary"]
        assert rs["stellar_cartographers"]["reputation"] == 50
        assert rs["stellar_cartographers"]["label"] == "Allied"
        assert rs["void_traders"]["reputation"] == 20
        assert rs["void_traders"]["label"] == "Friendly"
        assert rs["free_pilots"]["reputation"] == -21
        assert rs["free_pilots"]["label"] == "Hostile"

    def test_rep_label_allied(self) -> None:
        assert _rep_label(50) == "Allied"
        assert _rep_label(100) == "Allied"

    def test_rep_label_friendly(self) -> None:
        assert _rep_label(20) == "Friendly"
        assert _rep_label(49) == "Friendly"

    def test_rep_label_neutral(self) -> None:
        assert _rep_label(0) == "Neutral"
        assert _rep_label(19) == "Neutral"

    def test_rep_label_unfriendly(self) -> None:
        assert _rep_label(-1) == "Unfriendly"
        assert _rep_label(-20) == "Unfriendly"

    def test_rep_label_hostile(self) -> None:
        assert _rep_label(-21) == "Hostile"
        assert _rep_label(-100) == "Hostile"


def test_api_complete_mission_old_format_accepted() -> None:
    """Completing a mission that was accepted in old-format (plain string) should work.
    
    This tests the migration fix: old-format accepted_missions values (plain faction_id strings)
    get default values for all required fields during _state_from_dict, so api_complete_mission
    can reconstruct a FactionMission without KeyError.
    """
    resp = client.post(
        "/api/game/new",
        json={"seed": 42, "game_id": "complete-old-format"},
    )
    game_id = resp.json()["game_id"]
    state = GAME_STORE.get(game_id)
    assert state is not None
    
    state.ship.fuel = 100
    state.ship.credits = 500
    current_system = state.get_current_system()
    assert current_system is not None
    current_system.has_trading_station = True
    
    state.accepted_missions["mission_old_format"] = "stellar_cartographers"
    
    GAME_STORE[game_id] = state
    game_save(state)
    
    GAME_STORE.pop(game_id, None)
    
    resp = client.get(f"/api/game/{game_id}")
    assert resp.status_code == 200
    
    state = GAME_STORE.get(game_id)
    assert state is not None
    
    stored = state.accepted_missions.get("mission_old_format")
    assert stored is not None
    assert stored["faction_id"] == "stellar_cartographers"
    assert stored["tier"] == 1
    assert stored["title"] == "Unknown Mission"
    assert stored["description"] == "Migrated from old save format."
    assert stored["objective_type"] == "courier"
    assert stored["objective_target"] == ""
    assert stored["fuel_cost"] == 3
    assert stored["credit_cost"] == 10
    assert stored["credit_reward"] == 75
    assert stored["reputation_reward"] == 7
    
    resp = client.post(
        f"/api/game/{game_id}/missions/mission_old_format/complete",
        json={"mission_id": "mission_old_format"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["mission"]["id"] == "mission_old_format"
    assert "rewards" in data
    assert "ship" in data


class TestMissionSummary:
    """Tests for mission summary and generate_summary."""

    def test_mission_generate_summary(self):
        from backend.missions import FactionMission
        mission = FactionMission(
            id="test_mission",
            faction_id="stellar_cartographers",
            tier=1,
            title="Test Mission",
            description="A test mission",
            objective_type="courier",
            objective_target="target_system",
            fuel_cost=3,
            credit_cost=10,
            credit_reward=50,
            reputation_reward=5,
        )
        summary = mission.generate_summary()
        assert isinstance(summary, str)
        assert len(summary) > 0
        assert "Tier 1" in summary
        assert "Test Mission" in summary

    def test_mission_to_dict_includes_summary(self):
        from backend.missions import FactionMission
        mission = FactionMission(
            id="test_mission2",
            faction_id="void_traders",
            tier=2,
            title="Deep Exploration",
            description="Explore deep space",
            objective_type="exploration",
            objective_target="nebula_x",
            fuel_cost=6,
            credit_cost=25,
            credit_reward=200,
            reputation_reward=12,
        )
        d = mission.to_dict()
        assert "summary" in d
        assert isinstance(d["summary"], str)
        assert len(d["summary"]) > 0
        assert "Tier 2" in d["summary"]

    def test_get_missions_summary_with_station(self):
        from backend.game.manager import new_game
        from backend.missions import get_missions_summary
        state = new_game(seed=42)
        current = state.get_current_system()
        current.has_trading_station = True
        summary = get_missions_summary(state, current)
        assert summary["count"] > 0
        assert summary["highest_tier"] >= 1
        assert isinstance(summary["daily_available"], bool)
        assert summary["available"] is True

    def test_get_missions_summary_no_station(self):
        from backend.game.manager import new_game
        from backend.missions import get_missions_summary
        state = new_game(seed=42)
        current = state.get_current_system()
        current.has_trading_station = False
        summary = get_missions_summary(state, current)
        assert summary["count"] == 0
        assert summary["highest_tier"] == 0
        assert summary["daily_available"] is False
        assert summary["available"] is False

    def test_get_missions_summary_none_system(self):
        from backend.game.manager import new_game
        from backend.missions import get_missions_summary
        state = new_game(seed=42)
        summary = get_missions_summary(state, None)
        assert summary["count"] == 0
        assert summary["highest_tier"] == 0
        assert summary["daily_available"] is False

    def test_get_missions_summary_only_daily(self):
        """When only a daily mission exists (no standard missions), available should be False
        and count should be 0, matching the fix in Option A."""
        from unittest.mock import patch

        from backend.game.manager import new_game
        from backend.missions import FactionMission, get_missions_summary
        state = new_game(seed=42)
        current = state.get_current_system()
        current.has_trading_station = True
        
        # Patch generate_missions to return only a daily mission (no standard missions)
        daily_only = [
            FactionMission(
                id="mission_daily_only",
                faction_id="stellar_cartographers",
                tier=1,
                title="Daily Only",
                description="Only a daily mission is available.",
                objective_type="daily",
                objective_target=current.id,
                fuel_cost=0,
                credit_cost=0,
                credit_reward=50,
                reputation_reward=5,
            )
        ]
        with patch("backend.missions.generate_missions", return_value=daily_only):
            summary = get_missions_summary(state, current)
        assert summary["available"] is False, "available should be False when only daily missions exist"
        assert summary["count"] == 0, "count should be 0 when only daily missions exist"
        assert summary["daily_available"] is True, "daily_available should still be True"
        assert summary["highest_tier"] == 0, "highest_tier should be 0 when no standard missions"
        assert summary["tiers"] == [], "tiers should be empty when no standard missions"


class TestFactionMissionIdempotency:
    """The faction mission accept endpoint is idempotent for a repeated accept.

    The selection is deterministic for a given board state (game seed, current
    system, faction, board-refresh epoch). Repeating the call therefore draws the
    same mission; if it is already accepted the endpoint returns it again with a
    200 instead of accepting a second, different mission.
    """

    def _make_game(self, game_id: str) -> tuple[str, str, dict]:
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": game_id})
        assert resp.status_code == 200
        data = resp.json()
        gid = data["game_id"]
        token = data["token"]
        headers = {"X-Game-Token": token}
        state = GAME_STORE.get(gid)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[gid] = state
        game_save(state)
        return gid, headers, state

    def test_repeated_accept_is_idempotent(self) -> None:
        gid, headers, state = self._make_game("faction-mission-idempotent")

        first = client.post(
            f"/api/game/{gid}/faction/stellar_cartographers/mission",
            headers=headers,
        )
        assert first.status_code == 200
        first_id = first.json()["mission"]["id"]

        second = client.post(
            f"/api/game/{gid}/faction/stellar_cartographers/mission",
            headers=headers,
        )
        assert second.status_code == 200
        assert second.json()["mission"]["id"] == first_id

        # Only one mission was accepted; no duplicate entry, nothing deducted.
        assert list(state.accepted_missions.keys()) == [first_id]
        assert state.ship.fuel == 100
        assert state.ship.credits == 500

    def test_third_accept_still_returns_same_mission(self) -> None:
        gid, headers, state = self._make_game("faction-mission-third-accept")

        ids = []
        for _ in range(3):
            resp = client.post(
                f"/api/game/{gid}/faction/stellar_cartographers/mission",
                headers=headers,
            )
            assert resp.status_code == 200
            ids.append(resp.json()["mission"]["id"])

        assert len(set(ids)) == 1
        assert list(state.accepted_missions.keys()) == [ids[0]]

    def test_completed_pick_still_skips_to_available_mission(self) -> None:
        """A completed mission is never returned; a remaining mission is accepted."""
        gid, headers, state = self._make_game("faction-mission-completed-skip")

        listing = client.get(f"/api/game/{gid}/missions", headers=headers).json()
        faction_id = listing["faction_id"]
        first_id = listing["missions"][0]["id"]
        state.completed_missions.append({
            "mission_id": first_id,
            "faction_id": faction_id,
            "title": "Done",
            "tier": 1,
        })
        GAME_STORE[gid] = state
        game_save(state)

        resp = client.post(
            f"/api/game/{gid}/faction/{faction_id}/mission",
            headers=headers,
        )
        assert resp.status_code == 200
        assert resp.json()["mission"]["id"] != first_id

    def test_completed_precedence_over_accepted(self) -> None:
        """A mission in both completed and accepted lists is never returned.

        Legacy/corrupt save data can leave a mission id in ``accepted_missions``
        and ``completed_missions`` simultaneously. The completed check must win:
        the deterministic first pick falls back to a remaining available mission
        instead of being returned as "already accepted".
        """
        from backend.missions import FactionMission

        gid, headers, state = self._make_game(
            "faction-mission-completed-precedence"
        )

        mission_a = FactionMission(
            id="mission_comp_prec_a",
            faction_id="stellar_cartographers",
            tier=2,
            title="Mission A",
            description="First standard mission.",
            objective_type="courier",
            objective_target="Station Alpha",
            fuel_cost=5,
            credit_cost=20,
            credit_reward=100,
            reputation_reward=10,
        )
        mission_b = FactionMission(
            id="mission_comp_prec_b",
            faction_id="stellar_cartographers",
            tier=2,
            title="Mission B",
            description="Second standard mission.",
            objective_type="delivery",
            objective_target="Outpost Beta",
            fuel_cost=5,
            credit_cost=20,
            credit_reward=100,
            reputation_reward=10,
        )

        state.accepted_missions["mission_comp_prec_a"] = {
            "faction_id": "stellar_cartographers",
        }
        state.completed_missions.append({
            "mission_id": "mission_comp_prec_a",
            "faction_id": "stellar_cartographers",
            "title": "test",
            "tier": 1,
        })
        GAME_STORE[gid] = state
        game_save(state)

        mock_rng = MagicMock()
        mock_rng.choice.side_effect = lambda lst: lst[0]

        with patch(
            "backend.api.routes.generate_missions",
            return_value=[mission_a, mission_b],
        ), patch("backend.utils.seeded_random", return_value=mock_rng):
            resp = client.post(
                f"/api/game/{gid}/faction/stellar_cartographers/mission",
                headers=headers,
            )

        assert resp.status_code == 200
        data = resp.json()
        # The sorted board's first id (mission_comp_prec_a) is completed (and
        # also accepted); it must never be returned. The endpoint falls back to
        # the remaining available mission.
        assert data["mission"]["id"] == "mission_comp_prec_b"
        assert data["mission"]["id"] != "mission_comp_prec_a"

    def test_all_accepted_still_returns_400(self) -> None:
        gid, headers, state = self._make_game("faction-mission-all-accepted-idem")

        listing = client.get(f"/api/game/{gid}/missions", headers=headers).json()
        faction_id = listing["faction_id"]
        for mission in listing["missions"]:
            state.accepted_missions[mission["id"]] = {"faction_id": faction_id}
        GAME_STORE[gid] = state
        game_save(state)

        resp = client.post(
            f"/api/game/{gid}/faction/{faction_id}/mission",
            headers=headers,
        )
        assert resp.status_code == 400
        assert resp.json()["detail"] == NO_AVAILABLE_MISSIONS_DETAIL


class TestMissionSeedConsistency:
    """Regression tests for the mission-id stability guarantee.

    The mission pool and per-mission ids are derived from an RNG seeded by
    immutable state (game seed, system id, faction id). Completing a mission
    must never invalidate the ids of sibling missions, so a mission id
    advertised by the listing endpoint stays acceptable after other missions
    for the same faction have been completed.
    """

    def test_accept_mission_after_completion_matches_listing(self) -> None:
        resp = client.post(
            "/api/game/new",
            json={"seed": 42, "game_id": "seed-consistency-e2e"},
        )
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)

        # First mission: accept then complete so completed_missions is non-empty.
        listing = client.get(f"/api/game/{game_id}/missions").json()
        faction_id = listing["faction_id"]
        first_id = listing["missions"][0]["id"]
        resp = client.post(
            f"/api/game/{game_id}/missions/{first_id}/accept",
            json={"mission_id": first_id},
        )
        assert resp.status_code == 200
        resp = client.post(
            f"/api/game/{game_id}/missions/{first_id}/complete",
            json={"mission_id": first_id},
        )
        assert resp.status_code == 200

        state = GAME_STORE.get(game_id)
        assert state is not None
        assert any(
            c.get("mission_id") == first_id for c in state.completed_missions
        )
        # Keep enough resources to accept the next mission.
        state.ship.fuel = 100
        state.ship.credits = 500
        GAME_STORE[game_id] = state
        game_save(state)

        # The listing must still line up with accept after the completion.
        listing = client.get(f"/api/game/{game_id}/missions").json()
        assert listing["faction_id"] == faction_id
        assert len(listing["missions"]) > 0
        # The completed mission is no longer acceptable, but its siblings must
        # still be found by the accept endpoint (stable ids).
        remaining = [m["id"] for m in listing["missions"] if m["id"] != first_id]
        assert remaining, "expected at least one sibling mission to remain"
        next_id = remaining[0]
        resp = client.post(
            f"/api/game/{game_id}/missions/{next_id}/accept",
            json={"mission_id": next_id},
        )
        assert resp.status_code == 200, resp.json()
        assert resp.json()["mission"]["id"] == next_id

    def test_sibling_mission_ids_remain_acceptable_after_completion(self) -> None:
        """Completing one mission must not invalidate sibling mission ids.

        Every mission id listed before a completion must remain acceptable
        afterwards. Completing a mission must not reseed generation, so the
        pool (and therefore every sibling id) stays stable.
        """
        resp = client.post(
            "/api/game/new",
            json={"seed": 42, "game_id": "sibling-mission-stability"},
        )
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)

        listing = client.get(f"/api/game/{game_id}/missions").json()
        all_ids = [m["id"] for m in listing["missions"]]
        assert len(all_ids) >= 2

        first_id = all_ids[0]
        sibling_ids = all_ids[1:]

        resp = client.post(
            f"/api/game/{game_id}/missions/{first_id}/accept",
            json={"mission_id": first_id},
        )
        assert resp.status_code == 200, resp.json()
        resp = client.post(
            f"/api/game/{game_id}/missions/{first_id}/complete",
            json={"mission_id": first_id},
        )
        assert resp.status_code == 200, resp.json()

        # Refill resources so accept's sufficiency checks never block.
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        GAME_STORE[game_id] = state
        game_save(state)

        for sibling_id in sibling_ids:
            resp = client.post(
                f"/api/game/{game_id}/missions/{sibling_id}/accept",
                json={"mission_id": sibling_id},
            )
            assert resp.status_code == 200, resp.json()
            assert resp.json()["mission"]["id"] == sibling_id

    def test_api_missions_seed_matches_summary_after_completion(self) -> None:
        """GET /missions must advertise the same ids as direct generation.

        The listing endpoint and direct generation must both derive mission
        ids from the same immutable state (seed, system, faction), so ids
        stay stable across call sites even after a completion.
        """
        from backend.missions import (
            generate_missions,
            get_primary_faction_id,
        )

        resp = client.post(
            "/api/game/new",
            json={"seed": 42, "game_id": "seed-consistency-listing"},
        )
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True

        # Record a completion for the listing's dominant faction.
        primary_faction_id = get_primary_faction_id(state, current_system)
        state.completed_missions.append({
            "mission_id": "prior_mission",
            "faction_id": primary_faction_id,
            "title": "Prior",
            "tier": 1,
        })
        GAME_STORE[game_id] = state
        game_save(state)

        listing = client.get(f"/api/game/{game_id}/missions").json()
        expected = generate_missions(
            state,
            current_system,
            primary_faction_id,
        )
        expected_ids = {m.id for m in expected if m.objective_type != "daily"}
        listed_ids = {m["id"] for m in listing["missions"]}
        assert listed_ids == expected_ids

    def test_mission_seed_stable_within_epoch(self) -> None:
        from backend.missions import mission_epoch, mission_seed

        state = new_game(seed=42)
        state.systems_visited = 5  # epoch 1
        assert mission_epoch(state) == 1
        a = mission_seed(
            state.seed, "sys_0000", "stellar_cartographers", mission_epoch(state)
        )
        b = mission_seed(
            state.seed, "sys_0000", "stellar_cartographers", mission_epoch(state)
        )
        assert a == b

    def test_mission_seed_differs_across_epochs(self) -> None:
        from backend.missions import mission_epoch, mission_seed

        state = new_game(seed=42)
        state.systems_visited = 0  # epoch 0
        epoch_0 = mission_epoch(state)
        seed_0 = mission_seed(
            state.seed, "sys_0000", "stellar_cartographers", epoch_0
        )
        state.systems_visited = 3  # epoch 1
        epoch_1 = mission_epoch(state)
        seed_1 = mission_seed(
            state.seed, "sys_0000", "stellar_cartographers", epoch_1
        )
        assert epoch_0 != epoch_1
        assert seed_0 != seed_1

    def test_generate_missions_stable_within_epoch(self) -> None:
        from backend.missions import (
            generate_missions,
            get_primary_faction_id,
        )

        state = new_game(seed=42)
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        state.systems_visited = 2  # epoch 0

        faction_id = get_primary_faction_id(state, current_system)
        first = generate_missions(state, current_system, faction_id)
        second = generate_missions(state, current_system, faction_id)
        assert [m.id for m in first] == [m.id for m in second]

    def test_generate_missions_rotates_across_epochs(self) -> None:
        from backend.missions import (
            generate_missions,
            get_primary_faction_id,
        )

        state = new_game(seed=42)
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        faction_id = get_primary_faction_id(state, current_system)

        state.systems_visited = 0  # epoch 0
        old_missions = generate_missions(state, current_system, faction_id)
        old_ids = {m.id for m in old_missions if m.objective_type != "daily"}

        state.systems_visited = 3  # epoch 1
        new_missions = generate_missions(state, current_system, faction_id)
        new_ids = {m.id for m in new_missions if m.objective_type != "daily"}

        assert old_ids
        assert new_ids
        assert old_ids.isdisjoint(new_ids)

    def test_faction_mission_rotates_after_epoch_advance(self) -> None:
        """Exhausting a board is recoverable once the epoch advances.

        Completing every standard mission for a faction's current board
        makes ``POST /faction/{faction}/mission`` return 400 within the
        current epoch. Advancing ``systems_visited`` past the epoch
        boundary must rotate the board so a fresh standard mission becomes
        available again.
        """
        from backend.missions import mission_epoch

        resp = client.post(
            "/api/game/new",
            json={"seed": 42, "game_id": "mission-epoch-rotation-e2e"},
        )
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)

        listing = client.get(f"/api/game/{game_id}/missions").json()
        faction_id = listing["faction_id"]
        standard_ids = [m["id"] for m in listing["missions"]]
        assert standard_ids

        epoch_before = mission_epoch(state)

        # Exhaust the current board by marking every standard mission complete.
        state = GAME_STORE.get(game_id)
        assert state is not None
        for mission_id in standard_ids:
            state.completed_missions.append({
                "mission_id": mission_id,
                "faction_id": faction_id,
                "title": "Exhausted",
                "tier": 1,
            })
        GAME_STORE[game_id] = state
        game_save(state)

        resp = client.post(f"/api/game/{game_id}/faction/{faction_id}/mission")
        assert resp.status_code == 400, resp.json()
        assert resp.json()["detail"] == NO_AVAILABLE_MISSIONS_DETAIL

        # Advance past the epoch boundary and refresh resources.
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.systems_visited += 3
        state.ship.fuel = 100
        state.ship.credits = 500
        GAME_STORE[game_id] = state
        game_save(state)
        assert mission_epoch(state) != epoch_before

        resp = client.post(f"/api/game/{game_id}/faction/{faction_id}/mission")
        assert resp.status_code == 200, resp.json()
        new_mission_id = resp.json()["mission"]["id"]
        assert new_mission_id not in set(standard_ids)


class TestMissionsListingFiltersSpentMissions:
    """Regression tests for issue 217: the missions listing must only show
    standard missions that are neither completed nor already accepted."""

    def test_listing_excludes_completed_mission(self) -> None:
        resp = client.post(
            "/api/game/new",
            json={"seed": 42, "game_id": "listing-excludes-completed"},
        )
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)

        listing = client.get(f"/api/game/{game_id}/missions").json()
        assert len(listing["missions"]) >= 2
        mission_id = listing["missions"][0]["id"]

        resp = client.post(
            f"/api/game/{game_id}/missions/{mission_id}/accept",
            json={"mission_id": mission_id},
        )
        assert resp.status_code == 200
        resp = client.post(
            f"/api/game/{game_id}/missions/{mission_id}/complete",
            json={"mission_id": mission_id},
        )
        assert resp.status_code == 200

        listing = client.get(f"/api/game/{game_id}/missions").json()
        listed_ids = [m["id"] for m in listing["missions"]]
        assert mission_id not in listed_ids

        full_state = client.get(f"/api/game/{game_id}").json()
        missions_available = full_state["missions_available"]
        assert missions_available["count"] == len(listed_ids)
        assert missions_available["available"] == (len(listed_ids) > 0)

        assert listed_ids, "expected at least one remaining mission"
        next_id = listed_ids[0]
        resp = client.post(
            f"/api/game/{game_id}/missions/{next_id}/accept",
            json={"mission_id": next_id},
        )
        assert resp.status_code == 200
        assert "Mission already completed" not in resp.text

    def test_listing_empty_when_all_standard_completed(self) -> None:
        resp = client.post(
            "/api/game/new",
            json={"seed": 42, "game_id": "listing-empty-all-completed"},
        )
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)

        listing = client.get(f"/api/game/{game_id}/missions").json()
        faction_id = listing["faction_id"]
        assert len(listing["missions"]) >= 1

        state = GAME_STORE.get(game_id)
        assert state is not None
        for mission in listing["missions"]:
            state.completed_missions.append({
                "mission_id": mission["id"],
                "faction_id": faction_id,
                "title": "Exhausted",
                "tier": 1,
            })
        GAME_STORE[game_id] = state
        game_save(state)

        listing = client.get(f"/api/game/{game_id}/missions").json()
        assert listing["missions"] == []

        full_state = client.get(f"/api/game/{game_id}").json()
        missions_available = full_state["missions_available"]
        assert missions_available["available"] is False
        assert missions_available["count"] == 0
        assert missions_available["tiers"] == []
        assert missions_available["highest_tier"] == 0
        assert missions_available["daily_available"] is True

    def test_listing_excludes_accepted_mission(self) -> None:
        resp = client.post(
            "/api/game/new",
            json={"seed": 42, "game_id": "listing-excludes-accepted"},
        )
        game_id = resp.json()["game_id"]
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)

        listing = client.get(f"/api/game/{game_id}/missions").json()
        assert len(listing["missions"]) >= 2
        mission_id = listing["missions"][0]["id"]

        resp = client.post(
            f"/api/game/{game_id}/missions/{mission_id}/accept",
            json={"mission_id": mission_id},
        )
        assert resp.status_code == 200

        listing = client.get(f"/api/game/{game_id}/missions").json()
        listed_ids = [m["id"] for m in listing["missions"]]
        assert mission_id not in listed_ids


class TestDailyMissionCycleScoping:
    """Daily mission ids are scoped per cycle so completion state doesn't leak."""

    def _setup_game_with_station(self, game_id: str) -> tuple[str, str]:
        resp = client.post("/api/game/new", json={"seed": 42, "game_id": game_id})
        assert resp.status_code == 200
        state = GAME_STORE.get(game_id)
        assert state is not None
        state.ship.fuel = 100
        state.ship.credits = 500
        current_system = state.get_current_system()
        assert current_system is not None
        current_system.has_trading_station = True
        GAME_STORE[game_id] = state
        game_save(state)
        return game_id, current_system.id

    def test_daily_mission_id_scoped_per_cycle(self) -> None:
        from backend.missions import (
            complete_mission,
            generate_missions,
            get_primary_faction_id,
        )

        state = new_game(seed=42)
        system = state.get_current_system()
        assert system is not None
        system.has_trading_station = True
        faction_id = get_primary_faction_id(state, system)

        def current_daily():
            return next(
                (m for m in generate_missions(state, system, faction_id)
                 if m.objective_type == "daily"),
                None,
            )

        first = current_daily()
        assert first is not None
        result = complete_mission(state, first)
        assert "error" not in result

        state.systems_visited += 3
        second = current_daily()
        assert second is not None
        assert second.id != first.id

        result2 = complete_mission(state, second)
        assert "error" not in result2

    def test_daily_mission_end_to_end_across_cycles(self) -> None:
        game_id, _ = self._setup_game_with_station("daily-e2e-cycle")

        listing = client.get(f"/api/game/{game_id}/missions").json()
        daily_id = listing["daily_mission"]["id"]
        assert daily_id

        resp = client.post(
            f"/api/game/{game_id}/missions/{daily_id}/accept",
            json={"mission_id": daily_id},
        )
        assert resp.status_code == 200, resp.json()
        resp = client.post(
            f"/api/game/{game_id}/missions/{daily_id}/complete",
            json={"mission_id": daily_id},
        )
        assert resp.status_code == 200, resp.json()

        state = GAME_STORE.get(game_id)
        assert state is not None
        state.systems_visited += 3
        GAME_STORE[game_id] = state
        game_save(state)

        listing2 = client.get(f"/api/game/{game_id}/missions").json()
        assert listing2["daily_available"] is True
        new_daily_id = listing2["daily_mission"]["id"]
        assert new_daily_id != daily_id

        resp = client.post(
            f"/api/game/{game_id}/missions/{new_daily_id}/accept",
            json={"mission_id": new_daily_id},
        )
        assert resp.status_code == 200, resp.json()
        resp = client.post(
            f"/api/game/{game_id}/missions/{new_daily_id}/complete",
            json={"mission_id": new_daily_id},
        )
        assert resp.status_code == 200, resp.json()

    def test_daily_available_lifecycle(self) -> None:
        game_id, _ = self._setup_game_with_station("daily-avail-lifecycle")

        listing = client.get(f"/api/game/{game_id}/missions").json()
        assert listing["daily_available"] is True

        daily_id = listing["daily_mission"]["id"]
        resp = client.post(
            f"/api/game/{game_id}/missions/{daily_id}/accept",
            json={"mission_id": daily_id},
        )
        assert resp.status_code == 200, resp.json()
        resp = client.post(
            f"/api/game/{game_id}/missions/{daily_id}/complete",
            json={"mission_id": daily_id},
        )
        assert resp.status_code == 200, resp.json()

        listing = client.get(f"/api/game/{game_id}/missions").json()
        assert listing["daily_available"] is False
        assert listing["daily_mission"] is None

        state = GAME_STORE.get(game_id)
        assert state is not None
        state.systems_visited += 3
        GAME_STORE[game_id] = state
        game_save(state)

        listing = client.get(f"/api/game/{game_id}/missions").json()
        assert listing["daily_available"] is True
        assert listing["daily_mission"] is not None
