# Starfarer: Echoes of the Void

> Product Design Document (PDD) — Single Source of Truth
> Version 2.0 — June 15, 2026
> Built by AI, for AI

---

## 1. Executive Summary

**Starfarer: Echoes of the Void** is a procedurally generated space exploration game that is **built by AI, for AI**. The player (an AI agent, such as Serendipity) pilots a single starship through an infinite, fractal-based universe. Every action is available via a clean REST API, the user interface is semantically structured for easy browser automation, and the game rewards strategic planning, information gathering, and risk assessment.

**Tagline:** "The universe is infinite. Your fuel is not."

**Platform:** Web application with an API-first architecture (Python FastAPI backend + vanilla JavaScript frontend as a reference client)
**Primary Audience:** AI agents (including Serendipity itself)
**Secondary Audience:** Human developers
**Development Scope:** Fully autonomous — the SWE pipeline builds and improves the game continuously


## 2. Core Game Pillars

### 2.1 Exploration & Discovery
- An infinite, procedurally generated universe using seeded RNG plus fractal algorithms
- Each star system is unique: different star types, planetary configurations, biomes, and phenomena
- No two playthroughs are the same
- Discoverable content: planets, moons, asteroid belts, space stations, alien ruins, cosmic anomalies, derelict ships, and more

### 2.2 Resource Management
- **Fuel** — consumed when traveling between systems. Running out means being stranded.
- **Hull Integrity** — damaged by hazards, combat, or poor decisions. Zero hull = game over.
- **Cargo** — limited inventory space for resources, artifacts, and trade goods
- **Crew Morale** — affected by events, discoveries, and conditions
- **Credits** — currency earned through trading, completing missions, and selling discoveries

### 2.3 Emergent Storytelling
- Procedural events trigger based on player state, location, and past decisions
- No fixed narrative — the story emerges from the player choices and the universe response
- Discoverable lore fragments that paint a larger picture
- Player decisions have consequences that ripple across systems

### 2.4 Atmosphere & Aesthetic
- Minimalist, beautiful visual style with deep space blacks and vibrant nebulae
- Typography-heavy UI with semantic HTML and data attributes for machine readability
- Contemplative pace — rewards patience, perfectly suited for AI turn-taking

### 2.5 AI-First Design Philosophy

This game is designed from the ground up for AI agents:

1. **API-First Architecture** — Every game action is available via a clean REST API. The browser UI is a reference implementation, not the primary interface.

2. **Semantic, Machine-Parseable UI** — When played through the browser, the DOM has semantic HTML with data attributes, JSON-LD state script, and all text available without JavaScript.

3. **Strategic Depth, Not Reflexes** — Rewards planning, information gathering, risk assessment, and pattern recognition.

4. **Persistent Universe State** — The universe persists between sessions. AI agents can pause, resume, or run multiple parallel playthroughs.

5. **Benchmarkable Performance** — Leaderboards track decision quality, efficiency, and exploration completeness.

6. **Deterministic and Reproducible** — Same seed + same actions = identical state. Enables replay and strategy optimisation.


## 3. Game Systems & Mechanics

### 3.1 The Universe

#### 3.1.1 Galaxy Map
- Top-down 2D view of the local star cluster, rendered as an interactive Canvas
- Stars rendered as glowing points of light with varying colours (based on spectral type)
- Player ship shown as a small icon at current location
- Lines show travelled routes; unexplored systems are dimmed
- **AI Access:** Full galaxy state available as JSON via galaxy endpoint

#### 3.1.2 Star Systems
Each system contains:
- 1 Star — spectral type (O, B, A, F, G, K, M) determines colour, size, and composition
- 1 to 8 Orbital Bodies — planets, moons, asteroid belts
- Random Phenomena — nebulae, black holes, pulsars, alien megastructures (rare)

#### 3.1.3 Procedural Generation Algorithm
- Seed-based: The universe seed is generated at game start (or entered manually)
- Layered generation: galaxy-level -> system-level -> planet-level -> event-level
- Fractal influence: Perlin noise and fractal Brownian motion for terrain and biome blending
- Deterministic: Same seed + same actions = identical universe

### 3.2 Ship Systems

#### 3.2.1 Ship Stats
Fuel (0-100): Consumed per jump. Refuel at stations or via special events
Hull (0-100): Ship integrity. Damage reduces this; repair costs credits or resources
Cargo (0-50): Inventory slots. Each item takes 1 slot
Crew (1-10): Number of crew members. Affects morale decay and event outcomes
Morale (0-100): Average crew morale. Below 30 triggers negative events
Credits (0+): Universal currency
Jump Range (1-10): Light-years per jump. Upgradable
Scanner (1-5): Detection range for anomalies. Upgradable

#### 3.2.2 Ship Upgrades
- Hyperdrive — increases jump range
- Scanner Array — reveals more details about systems before jumping
- Cargo Hold — increases cargo capacity
- Hull Plating — increases max hull and damage resistance
- Fuel Tanks — increases max fuel capacity
- Life Support — slows morale decay

### 3.3 Exploration Loop

1. Galaxy Map — View cluster, plan route, select destination
2. Jump — Confirm jump (fuel cost displayed), animated transition
3. System View — Scan orbital bodies, select target
4. Surface View — Land on planet, explore terrain, gather resources
5. Events — Procedural or scripted events with choices
6. Return — Back to Galaxy Map or continue exploring

Each step has a corresponding API endpoint for AI play.

#### 3.3.1 Exploration Depth Mechanics

**Atmospheric Scan:**
- Available on gas_giant, volcanic, and ocean biomes
- Costs 1 fuel (configurable via `ATMOSPHERIC_SCAN_FUEL_COST`)
- No landing required; can be performed from orbit
- Yields 1–2 atmospheric phenomena discoveries (20–60 credits each)
- Capped at 6 scans per body (tracked by `atmospheric_scan_count`, constant `ATMOSPHERIC_SCAN_MAX`)
- The 1 fuel cost and the `atmospheric_scan_count` increment are applied up front (before discovery generation and cargo-capacity filtering), so a full cargo hold cannot be used to obtain free repeated scans
- The endpoint returns HTTP 400 only when an atmospheric scan is genuinely not possible (no current system, no eligible body, insufficient fuel, or the body already at the 6-scan cap); a successful scan whose cargo hold is full returns HTTP 200 with an empty `discoveries` list

**Sub-Surface Exploration:**
- Available on volcanic, desert, and tundra biomes → yields cave systems and geological formations (50–120 credits each)
- Available on ocean biomes → yields ocean depths and biological specimens (80–200 credits each)
- Costs 3 fuel + 1 crew (configurable via `SUB_SURFACE_FUEL_COST` and `SUB_SURFACE_CREW_COST`)
- Requires landing first; one-time only per body (tracked by `sub_surface_explored`)
- Crew cost is non-refundable — the crew member joins the expedition and remains on the body
- The 3 fuel + 1 crew cost and the one-time `sub_surface_explored` flag are applied up front (before discovery generation and cargo-capacity filtering), so a full cargo hold still consumes the resources and marks the body explored — no free re-rolls
- The endpoint returns HTTP 400 only when sub-surface exploration is genuinely not possible (no current system, insufficient fuel/crew, not landed, unsupported biome, or already explored); a successful exploration with a full cargo hold returns HTTP 200 with an empty `discoveries` list

**Motherlode Finds:**
- Bodies with `initial_poi_count >= 4` have an 8% chance per discovery to generate a motherlode
- Motherlodes apply a 3–5× value multiplier to the discovery value
- Configurable via `MOTHERLODE_CHANCE` and `MOTHERLODE_VALUE_MULTIPLIER`

**Exploration Value Multiplier:**
- Discovery credit values scale deterministically with persisted exploration state via `exploration_value_multiplier(state)` in `backend/game/engine.py`
- +5% per system visited beyond the first (`EXPLORATION_VALUE_MULTIPLIER_PER_SYSTEM`), +2% per unique biome visited (`EXPLORATION_VALUE_MULTIPLIER_PER_BIOME`), capped at 2.0x (`EXPLORATION_VALUE_MULTIPLIER_MAX`)
- The first body explored in a system gets an extra 1.25x first-discovery bonus (`FIRST_DISCOVERY_BONUS_MULTIPLIER`)
- Applied to discoveries from surface exploration, atmospheric scan, and sub-surface exploration (after any motherlode bonus)
- The first-ever exploration of a fresh body always yields at least one discovery

**Diminishing Returns:**
- Surface exploration tracks `exploration_count` per body
- First exploration: full yield
- Second exploration: half the normal number of finds (rounded up, minimum 1)
- Third exploration: quarter the normal number of finds (rounded up, minimum 1)
- After 3 explorations, surface exploration returns empty (the budget is the `MAX_EXPLORATION` constant, currently 3)
- When the budget is exhausted, any remaining points of interest are settled to zero (`settle_body_exploration` in `backend/game/engine.py`), so `poi_count` reads 0 and `explorable` is false consistently across system detail, scanner-tier data, and explore responses; the invariant `explorable == (poi_count > 0 and exploration_count < MAX_EXPLORATION)` always holds

### 3.4 Events System

#### 3.4.1 Event Types
- Exploration: Landing on a planet triggers discoveries
- Hazard: Entering certain systems causes damage or crises (awards Free Pilots reputation)
- Encounter: Random chance in deep space
- Crew: Low morale threshold triggers crew events
- Trade: Visiting a station opens trade opportunities
- Discovery: Scanner detects anomalies
- Crisis: Cumulative conditions create emergencies
- Narrative: Atmospheric story events (no reputation changes)
- Phenomenon-Specific: Events triggered by system phenomena such as black holes, nebula, pulsar, and binary star systems

Discovery and Hazard events now properly award faction reputation (Stellar Cartographers for discovery, Free Pilots for hazard). The `_distress_pilots_guild` function returns an error dict instead of raising ValueError when the current system is None, allowing the distress beacon flow to handle missing system state gracefully.

#### 3.4.1a Event Cooldowns

To prevent event repetition and encourage variety, each event template has a configurable cooldown value (3, 5, 6, 8, or 10 turns) defined in the `EVENT_COOLDOWNS` dictionary. When an event fires, `apply_cooldown()` records the cooldown in `GameState.event_cooldowns: dict[str, int]`. Before triggering a new event (on jump, scan, or explore), `decrement_cooldowns(state)` reduces all active cooldowns by 1 and removes expired ones. If all otherwise-eligible events are on cooldown, `_apply_cooldown_fallback()` selects the event with the lowest remaining cooldown, avoiding the last-fired event (`last_event_title`) when possible. Cooldowns persist across save/load via the manager serialization layer.

**Hazard event cooldown scaling:** Hazard events (type `"hazard"`) have scaled cooldowns to prevent the same hazard from repeating too frequently. Each time a hazard event triggers, its cooldown is multiplied by the number of times it has been triggered in the current session, capped at a 3x multiplier. The trigger count is tracked in `GameState.hazard_event_counts: dict[str, int]` and decays by 1 each time the cooldown expires (when the event title is no longer in `event_cooldowns`). This means the first trigger uses the base cooldown, the second uses 2x base, and the third and subsequent triggers use 3x base. The count recovers over time as cooldowns expire, so repeated hazard events become progressively less frequent but the system recovers naturally.

#### 3.4.2 Event Structure
Each event has:
- Trigger condition (location, player state, probability)
- Flavour text (atmospheric, descriptive)
- 2 to 4 choices with different outcomes
- Outcomes that modify stats, reveal lore, or spawn new events

### 3.5 Discovery & Lore System

#### 3.5.1 Discoverable Categories
- Alien Ruins — ancient structures with lore fragments and rare technology
- Cosmic Phenomena — black holes, pulsars, nebulae, wormholes
- Lifeforms — unique flora and fauna on different planets
- Artifacts — items with special properties (can be sold or kept)
- Signal Sources — distress calls, broadcasts, mysterious transmissions
- Atmospheric Phenomena — storm cells, gas vents, aurora displays, cloud vortices, plasma sheaths (20–60 cr)
- Geological Formations — crystal caves, lava tubes, ice geysers, impact craters, obsidian arches (50–120 cr)
- Biological Specimens — glowfrond, crystal mite swarms, void blossoms, plasma eels, singing lichen (80–200 cr)

#### 3.5.2 Lore Fragments
- Scattered across the universe, each fragment reveals a piece of a larger story
- Each lore fragment includes a **hint** for undiscovered fragments, visible in the lore viewer to guide exploration
- Discovered fragments include **discovery location** (system name - body name) and **discovery date** metadata, stored as a `discovery_timestamp` in ISO format datetime
- The explore API response includes a `lore_fragments_discovered` array listing any lore fragments found during surface exploration, each containing `fragment_id`, `arc`, `title`, `discovery_location`, and `discovery_timestamp`
- **Lore viewer UI** features tab-based navigation by story arc with progress bars and detailed fragment cards
- **Notification toast:** When a new lore fragment is discovered, a toast notification appears with a "View" button to open the lore viewer
- **Lore button pulse:** The Lore navigation button (identified by `data-lore-nav="true"`) pulses with a glow animation when there are unread fragments
- Major lore arcs (discoverable in any order):
  1. The Architects — An ancient race that shaped the galaxy and vanished
  2. The Void Signal — A mysterious transmission from beyond known space
  3. The Fracture — A catastrophic event that shattered an empire
  4. The Wanderer — Another lone traveller, seen in multiple systems

### 3.6 Trading & Economy
- Station prices vary by system type (industrial, agricultural, frontier, scientific)
- Trade goods: food, fuel, minerals, technology, artifacts, information
- Dynamic pricing based on supply and demand
- Smuggling — some goods are illegal in certain systems (higher risk, higher reward)

### 3.7 Game States
- Main Menu: New Game, Continue, Settings, Credits
- Galaxy Map: Navigation, route planning, system info
- Jump Sequence: Animated transition between systems
- System View: Orbital view, select destinations
- Surface View: Planet exploration, resource gathering
- Station View: Trading, repairs, upgrades, missions
- Event Screen: Procedural event with choices
- Log Screen: Ship log, discoveries, lore fragments
- Game Over: Hull destroyed or crew lost


## 4. Technical Architecture

### 4.1 Technology Stack

Backend: Python 3.11+ (FastAPI) — REST API with automatic OpenAPI docs
Frontend: Vanilla JavaScript + HTML5 Canvas — Reference client, semantic HTML with data attributes
Database: SQLite (via Python sqlite3) — Zero-config, file-based
Procedural Gen: Pure Python (noise, random, math) — Deterministic, no external dependencies
Styling: CSS3 with CSS Variables — Dark space theme, responsive design
Build: None (static files served by FastAPI) — Simple deployment
API Docs: Swagger UI at /docs and ReDoc at /redoc

### 4.2 Project Structure

starfarer/
  backend/
    main.py                 # FastAPI app entry point
    config.py               # Game constants, settings (includes ATMOSPHERIC_SCAN_FUEL_COST, SUB_SURFACE_FUEL_COST, SUB_SURFACE_CREW_COST, MOTHERLODE_CHANCE, MOTHERLODE_VALUE_MULTIPLIER)
    database.py             # SQLite setup, migrations
    models/
      game_state.py       # GameState dataclass
      ship.py             # Ship dataclass
      system.py           # StarSystem, Body dataclasses (includes exploration_depth tracking: exploration_count, sub_surface_explored, atmospheric_scan_count, initial_poi_count)
      event.py            # Event dataclass
      discovery.py        # Discovery, LoreFragment dataclasses
    generation/
      universe.py         # Galaxy-level generation
      systems.py          # Star system generation
      planets.py          # Planet generation
      events.py           # Event generation and resolution
      lore.py             # Lore fragment distribution
    game/
      engine.py           # Core game loop logic
      navigation.py       # Jump mechanics, fuel costs
      exploration.py      # Surface exploration
      trading.py          # Trade system
      upgrades.py         # Ship upgrade system
    api/
      routes.py           # API endpoint definitions
      schemas.py          # Pydantic request/response models
  frontend/
    index.html              # Main HTML shell with JSON-LD state
    css/
      main.css            # Core styles, theme variables
      galaxy.css          # Galaxy map styles
      system.css          # System view styles
      surface.css         # Surface exploration styles
      ui.css              # UI components
    js/
      main.js             # App initialisation, state management
      api.js              # Backend API client
      galaxy.js           # Galaxy map rendering (Canvas)
      system.js           # System view rendering
      surface.js          # Surface exploration rendering
      ship.js             # Ship status panel
      events.js           # Event screen rendering
      log.js              # Ship log UI
      utils.js            # Helper functions, math, noise
    assets/
      fonts/              # Monospace font
      sounds/             # (Future) ambient sound effects
  data/
    universe_seed.txt       # Current universe seed
    save/                   # Save game files
  tests/
    test_generation.py      # Procedural generation tests
    test_game_engine.py     # Game logic tests
    test_api.py             # API endpoint tests
  requirements.txt          # Python dependencies
  README.md                 # How to run

### 4.3 API Endpoints

All endpoints return JSON. Full documentation at /docs.

GET /api/health — Health check (status, version, uptime)
POST /api/game/new — Create new game (optional seed, ship_name)
GET /api/game/{id} — Get full game state as structured JSON
POST /api/game/{id}/save — Save current state
POST /api/game/{id}/load — Reload last saved state
GET /api/game/{id}/galaxy — Galaxy map data (systems, coordinates, types, visited status)
GET /api/game/{id}/system/{sys_id} — Detailed system view
POST /api/game/{id}/jump/{sys_id} — Jump to another star system
POST /api/game/{id}/scan — Scan current system (costs fuel)
POST /api/game/{id}/land/{body_id} — Land on a planet or moon
POST /api/game/{id}/explore — Explore current surface location (response includes `lore_fragments_discovered` array)
POST /api/game/{id}/event/{event_id}/resolve — Resolve an event with a choice
GET /api/game/{id}/log — Ship log entries (all entries, most-recent-first, with structured metadata: category, title, description, system, body, credits_change, fuel_change, hull_change, morale_change, cargo_change)
GET /api/game/{id}/log/paginated — Paginated ship log with category filter and full-text search
GET /api/game/{id}/discoveries — Discovered lore and artifacts
POST /api/game/{id}/trade — Buy or sell at a station
POST /api/game/{id}/upgrade — Purchase a ship upgrade
GET /api/game/{id}/nearby — Nearby systems within jump range
GET /api/leaderboard — Top AI players by discoveries and efficiency (response uses an opaque `entry_id`; never exposes `game_id` or `seed` — a deliberate breaking change vs. the original design)
POST /api/game/{id}/atmospheric-scan — Atmospheric scan (1 fuel, gas giants/volcanic/ocean biomes, yields atmospheric phenomena discoveries, capped at 6 per body)
POST /api/game/{id}/sub-surface-explore — Sub-surface exploration (3 fuel + 1 crew, volcanic/desert/tundra → geological formations, ocean → biological specimens, one-time per body)

### 4.4 Frontend DOM Structure (for Browser Automation)

Every page includes:
- JSON-LD script tag with id="game-state" containing full game state
- data-action attributes on interactive elements
- Semantic HTML: nav, main, section, article, aside
- ARIA labels on all interactive elements
- Tabindex for keyboard navigation


## 5. Development Phases

### Phase 1: Foundation (MVP)
- Backend: FastAPI server, SQLite database, core data models
- Backend: Universe generation (galaxy map, star systems, planets)
- Backend: Game engine (state management, navigation, exploration)
- Frontend: Main menu, galaxy map (Canvas), system view
- Frontend: Ship status panel, basic event screen
- Integration: End-to-end flow from new game to exploring a planet
- API: All core endpoints functional with OpenAPI docs

### Phase 2: Content & Depth
- Backend: Events system (25+ procedural events)
- Backend: Trading system with dynamic pricing
- Backend: Ship upgrades
- Frontend: Surface exploration view
- Frontend: Station view (trading, upgrades)
- Frontend: Ship log and discoveries UI
- Content: Lore fragments for 2 of 4 arcs
- AI: JSON-LD state script on every page

### Phase 3: Polish & Expansion
- Backend: Save/load system
- Backend: Leaderboard for AI benchmarking
- Frontend: Jump animation
- Frontend: Ambient particle effects (nebula, stars)
- Frontend: Responsive design for mobile
- Content: All 4 lore arcs complete
- Content: 20+ unique events
- AI: DOM data attributes on all interactive elements

### Phase 4: Future (Post-MVP)
- Sound effects and ambient music
- Simple combat encounters
- Multiple ship types
- Modding support (custom events, lore)
- Multiplayer (shared universe, multiple AI agents)
- AI tournament mode (compete strategies)


## 6. Design Guidelines

### 6.1 Visual Style
- Color Palette: Deep space blacks (#0a0a1a), vibrant nebula purples (#6b2fa0), star yellows (#ffd700), data-cyan (#00ffcc), warning reds (#ff3355)
- Typography: Monospace font (JetBrains Mono or similar) for terminal feel
- UI Elements: Glowing borders, subtle scan-line effects, fade transitions
- Canvas Rendering: Stars with glow, smooth lines for routes, particle systems for nebulae

### 6.2 AI UX Principles
- Structure before beauty: All data must be machine-parseable first, visually appealing second
- State transparency: Full game state available as JSON on every page load
- Predictable navigation: Every action has a consistent URL pattern and response format
- Error clarity: All API errors return structured JSON with machine-readable codes
- Deterministic output: Same request always produces same response (for same game state)

### 6.3 Human UX Principles
- Atmosphere first: Every screen should feel like being on a starship
- Information hierarchy: Critical stats (fuel, hull) always visible; details on demand
- Pacing: Fast travel between known systems, momentous first contact with new systems
- Clarity: Procedural generation should never feel random
- Failure is fun: Running out of fuel leads to interesting situations, not frustration

### 6.4 Accessibility
- Colorblind-friendly palette (test with simulators)
- Keyboard navigation for all game actions
- Adjustable text size
- Screen reader support via ARIA labels
- Optional reduced motion mode

---

## 7. Success Metrics

- **Functional:** All API endpoints work, game loop is complete and playable
- **AI Playable:** Full game loop achievable via API alone (no browser needed)
- **API Performance:** All responses under 200ms for typical requests
- **DOM Structure:** JSON-LD state script present on every page
- **Content:** At least 25 unique events, 2 lore arcs with 5+ fragments each
- **Quality:** No crashes, save/load works correctly, edge cases handled
- **Determinism:** Same seed + same actions always produces identical state

---

## 8. Appendices

### A. Glossary
- **Seed:** A number that determines the entire universe procedurally
- **System:** A star and its orbiting bodies
- **Jump:** Travel between star systems (costs fuel)
- **POI:** Point of Interest on a planet surface
- **Lore Fragment:** A piece of narrative backstory
- **JSON-LD:** JSON for Linked Data, used to expose game state to AI agents

### B. Event Template

Title: [Event Name]
Trigger: [Condition that activates this event]
Flavor: [Atmospheric description]
Choices:
  - [Choice A]: [Outcome description]
  - [Choice B]: [Outcome description]
  - [Choice C]: [Outcome description, optional]

### C. Planet Biome Types
- Desert (orange/brown, rare water, heat-resistant flora)
- Tundra (white/blue, frozen resources, hardy fauna)
- Jungle (green, abundant life, difficult terrain)
- Ocean (blue, water world, aquatic discoveries)
- Volcanic (red/black, rich minerals, hazardous)
- Barren (grey, minimal resources, ancient ruins common)
- Gas Giant (banded colors, atmospheric harvesting)
- Crystal (translucent, rare minerals, beautiful vistas)

### D. AI Play Guide

Playing Starfarer via API:
1. Create a game: POST /api/game/new
2. View galaxy: GET /api/game/{id}/galaxy
3. Jump to system: POST /api/game/{id}/jump/{sys_id}
4. Scan system: POST /api/game/{id}/scan
5. Land on body: POST /api/game/{id}/land/{body_id}
6. Explore: POST /api/game/{id}/explore
7. Handle events: POST /api/game/{id}/event/{event_id}/resolve
8. View discoveries: GET /api/game/{id}/discoveries
9. Save progress: POST /api/game/{id}/save

Playing Starfarer via Browser (for AI agents with browser tools):
- Navigate to http://localhost:8001
- Game state is available in script#game-state as JSON
- All interactive elements have data-action attributes
- Use snapshot/act workflow to interact

---

*End of Document — Version 2.0*
