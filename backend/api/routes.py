"""
API route definitions for Starfarer: Echoes of the Void.

Defines all 19 REST API endpoints for game creation, state retrieval,
navigation, exploration, events, trading, upgrades, saving/loading,
and the leaderboard.
"""

import logging
import secrets
import time
from collections.abc import Generator
from contextlib import contextmanager
from threading import Lock

from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse

from backend.api.schemas import (
    AcceptMissionRequest,
    BulkSellRequest,
    CompleteMissionRequest,
    CraftRequest,
    DismissHintRequest,
    HealthResponse,
    NewGameRequest,
    ResolveEventRequest,
    TradeRequest,
    UpgradeRequest,
)
from backend.config import (
    get_max_stored_games,
    get_new_game_rate_limit,
    get_new_game_rate_window,
    get_require_game_token,
)
from backend.database import count_games, delete_game, game_exists, get_leaderboard
from backend.fuel import get_fuel_status
from backend.game.engine import (
    activate_distress_beacon,
    can_jump,
    compute_multihop_reachability,
    emergency_craft,
    explore_surface,
    get_nearby_systems,
    get_recovery_options,
    get_scanner_tier_data,
    land_on_body,
    perform_atmospheric_scan,
    perform_jump,
    perform_salvage,
    perform_scan,
    perform_sub_surface_exploration,
    sub_surface_blocker,
)
from backend.game.manager import (
    GAME_STORE,
    evict_if_needed,
    game_save,
    get_and_touch,
    get_galaxy,
    get_system_detail,
    new_game,
    register_game,
    remove_game,
)
from backend.game.manager import (
    game_load as game_load_func,
)
from backend.game.trading import (
    get_upgrade_info,
    perform_bulk_sell,
    perform_trade,
    purchase_upgrade,
)
from backend.generation.events import decrement_cooldowns, trigger_event
from backend.generation.events import resolve_event as resolve_event_func
from backend.generation.lore_content import ARC_DISPLAY_NAMES
from backend.hints import HINT_DEFINITIONS, get_contextual_hints
from backend.missions import (
    FactionMission,
    complete_mission,
    generate_missions,
    get_available_standard_missions,
    get_missions_summary,
    get_primary_faction_id,
    mission_epoch,
    mission_seed,
)
from backend.models.faction import get_faction
from backend.models.game_state import GameState, count_collected_lore_fragments
from backend.multiplayer.ghosts import record_traffic_trace
from backend.multiplayer.ripples import create_ripple
from backend.utils import seeded_random
from backend.version import HOWTOPLAY_PATH, resolve_commit_sha

logger = logging.getLogger(__name__)

START_TIME = time.time()

router = APIRouter(prefix="/api")

_game_locks: dict[str, Lock] = {}
_lock_last_access: dict[str, float] = {}
_lock_refcounts: dict[str, int] = {}
_lock_for_locks: Lock = Lock()
_new_game_lock = Lock()

_LOCK_STALE_THRESHOLD_SECONDS = 60.0
_MAX_TRACKED_LOCKS = 1024
_SWEEP_INTERVAL_SECONDS = 5.0
_last_sweep: float = 0.0

_new_game_rate_lock: Lock = Lock()
_new_game_rate_entries: dict[str, list[float]] = {}
_MAX_RATE_LIMIT_IPS = 4096

NO_AVAILABLE_MISSIONS_DETAIL = (
    "No available missions - all missions have been completed or are already accepted"
)


def _client_ip(request: Request) -> str:
    """Return the client IP address from the incoming request.

    :param request: The incoming HTTP request.
    :type request: Request
    :returns: The client host address, or ``"unknown"`` when unavailable.
    :rtype: str

    .. note::
        This returns the direct TCP peer address (``request.client.host``);
        it does **not** consult ``X-Forwarded-For``, ``Forwarded``, or any other
        proxy header. Behind a reverse proxy (nginx, Caddy, Traefik, a cloud
        load balancer, etc.), every request therefore appears to come from the
        proxy's own IP, so all clients share a single per-IP rate-limit bucket
        and can collectively exhaust ``STARFARER_NEW_GAME_RATE_LIMIT``.
        Operators should configure trusted client-IP handling at the ASGI
        server/proxy layer (e.g. run uvicorn with ``--forwarded-allow-ips`` or
        ``FORWARDED_ALLOW_IPS`` so its ``ProxyHeadersMiddleware`` rewrites
        ``request.client.host`` from ``X-Forwarded-For`` for trusted proxies)
        and should only trust forwarding headers from proxies they control.
    """
    if request.client is not None and request.client.host:
        return request.client.host
    return "unknown"


def reset_new_game_rate_limiter() -> None:
    """Clear all tracked per-IP new-game rate-limit state.

    Primarily used by tests to guarantee isolation between test cases.

    :returns: None
    :rtype: None
    """
    with _new_game_rate_lock:
        _new_game_rate_entries.clear()


def _evict_oldest_rate_limit_entry() -> None:
    """Evict the oldest per-IP rate-limit entry to bound tracked IP count.

    The caller must hold :data:`_new_game_rate_lock`. The entry with the
    earliest recorded request timestamp is removed so the in-memory table
    never exceeds :data:`_MAX_RATE_LIMIT_IPS` entries. Entries whose
    timestamp list is empty (no recorded requests) are considered the oldest
    and are evicted first, so an empty list never causes an error.

    :returns: None
    :rtype: None
    """
    oldest_ip = min(
        _new_game_rate_entries,
        key=lambda ip: (
            min(_new_game_rate_entries[ip])
            if _new_game_rate_entries[ip]
            else float("-inf")
        ),
    )
    del _new_game_rate_entries[oldest_ip]


def _check_new_game_rate_limit(ip: str) -> None:
    """Enforce the per-IP sliding-window rate limit for new-game creation.

    When ``get_new_game_rate_limit()`` is ``<= 0`` the limiter is disabled
    and this function returns immediately. Otherwise, expired timestamps for
    the given IP are pruned, and if the remaining count meets or exceeds the
    limit a ``429`` with a ``Retry-After`` header is raised. The per-IP table
    is capped at :data:`_MAX_RATE_LIMIT_IPS` entries; the oldest entry is
    evicted when the cap would be exceeded.

    :param ip: The client IP address to check.
    :type ip: str
    :raises HTTPException: 429 with a ``Retry-After`` header when the limit
        has been exceeded.
    """
    limit = get_new_game_rate_limit()
    if limit <= 0:
        return
    window = get_new_game_rate_window()
    now = time.time()
    with _new_game_rate_lock:
        if ip not in _new_game_rate_entries:
            if len(_new_game_rate_entries) >= _MAX_RATE_LIMIT_IPS:
                _evict_oldest_rate_limit_entry()
            _new_game_rate_entries[ip] = []
        timestamps = _new_game_rate_entries[ip]
        timestamps[:] = [t for t in timestamps if now - t <= window]
        if len(timestamps) >= limit:
            retry_after = max(1, int(window - (now - timestamps[0])) + 1)
            raise HTTPException(
                status_code=429,
                detail="Too many new-game requests. Please wait and retry.",
                headers={"Retry-After": str(retry_after)},
            )
        timestamps.append(now)


def _enforce_stored_game_cap() -> None:
    """Raise ``429`` when the number of stored games meets or exceeds the cap.

    When ``get_max_stored_games()`` is ``<= 0`` the cap is disabled and this
    function returns immediately. Otherwise the current ``games`` row count is
    compared against the configured maximum and an ``HTTPException`` is raised
    if it has been reached or exceeded.

    :raises HTTPException: 429 when the stored-game cap has been reached.
    """
    max_games = get_max_stored_games()
    if max_games <= 0:
        return
    if count_games() >= max_games:
        raise HTTPException(
            status_code=429,
            detail="New-game limit reached. Please try again later.",
        )


def _fetch_or_create_unlocked(game_id: str) -> Lock:
    """Fetch-or-create the per-game lock for ``game_id``.

    The caller must hold ``_lock_for_locks``. Runs the periodic sweep and,
    if needed, the hard-cap eviction, then returns the per-game lock for
    ``game_id``. This is the shared primitive underlying both
    :func:`_get_lock` (raw, no lease) and :func:`_locked` (leased).

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :returns: The per-game lock for ``game_id``.
    :rtype: Lock
    """
    global _last_sweep
    now = time.time()

    if (now - _last_sweep > _SWEEP_INTERVAL_SECONDS) or (
        len(_game_locks) >= _MAX_TRACKED_LOCKS
    ):
        _last_sweep = now
        for gid in list(_game_locks.keys()):
            if (
                gid not in GAME_STORE
                and _lock_refcounts.get(gid, 0) == 0
                and now - _lock_last_access.get(gid, 0) > _LOCK_STALE_THRESHOLD_SECONDS
            ):
                lock = _game_locks.get(gid)
                # Check-and-acquire: if we acquire it, no one else holds it
                # and no one can acquire it until we release it after removal.
                if lock is not None and lock.acquire(blocking=False):
                    _game_locks.pop(gid, None)
                    _lock_last_access.pop(gid, None)
                    _lock_refcounts.pop(gid, None)
                    lock.release()

    if game_id in _game_locks:
        lock = _game_locks.pop(game_id)
        _game_locks[game_id] = lock
        _lock_last_access[game_id] = now
        return lock

    while len(_game_locks) >= _MAX_TRACKED_LOCKS:
        evicted = False
        for gid in list(_game_locks.keys()):
            if gid == game_id or gid in GAME_STORE:
                continue
            if _lock_refcounts.get(gid, 0) > 0:
                continue
            lock = _game_locks.get(gid)
            if lock is not None and lock.acquire(blocking=False):
                _game_locks.pop(gid, None)
                _lock_last_access.pop(gid, None)
                _lock_refcounts.pop(gid, None)
                lock.release()
                evicted = True
                break
        if not evicted:
            break

    _game_locks[game_id] = Lock()
    _lock_last_access[game_id] = now
    return _game_locks[game_id]


def _get_lock(game_id: str) -> Lock:
    """Return a thread lock for the given game_id, creating one if needed.

    This is the raw fetch-or-create primitive: it returns the per-game lock
    for ``game_id`` without leasing it, and consecutive calls for the same
    id return the identical object. Handlers that mutate game state should
    use :func:`_locked` instead, which holds a lease (refcount) so the lock
    cannot be evicted between fetching and acquiring it.

    The lock registry is bounded so that unbounded distinct ``game_id``
    values cannot exhaust memory. A sweep (removing stale, unlocked entries
    for games no longer in ``GAME_STORE``) runs when either the sweep
    interval has elapsed or the registry is at or above the hard cap. When
    creating a new lock would exceed ``_MAX_TRACKED_LOCKS``, an unlocked
    entry with no outstanding lease that is not in ``GAME_STORE`` is evicted
    to make room.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :returns: The per-game lock for ``game_id``.
    :rtype: Lock
    """
    with _lock_for_locks:
        return _fetch_or_create_unlocked(game_id)


@contextmanager
def _locked(game_id: str) -> Generator[None, None, None]:
    """Context manager yielding while the per-game lock for ``game_id`` is held.

    Acquires ``_lock_for_locks``, fetch-or-creates the lock, increments its
    lease refcount, and only then releases ``_lock_for_locks``. The refcount
    guarantees the lock entry cannot be evicted between fetching and
    acquiring it, closing the get-then-acquire TOCTOU window that a bare
    :func:`_get_lock` caller could expose. Yields while holding the lock,
    and in a ``finally`` (after the lock is released) re-acquires
    ``_lock_for_locks`` and decrements the refcount, removing the entry
    entirely when it hits zero and the game is no longer in ``GAME_STORE``
    and the lock is not held.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    """
    with _lock_for_locks:
        lock = _fetch_or_create_unlocked(game_id)
        _lock_refcounts[game_id] = _lock_refcounts.get(game_id, 0) + 1
    try:
        with lock:
            yield
    finally:
        with _lock_for_locks:
            refcount = _lock_refcounts.get(game_id, 0) - 1
            if refcount > 0:
                _lock_refcounts[game_id] = refcount
            elif game_id not in GAME_STORE and not lock.locked():
                _game_locks.pop(game_id, None)
                _lock_last_access.pop(game_id, None)
                _lock_refcounts.pop(game_id, None)
            else:
                _lock_refcounts[game_id] = 0


def _game_id_is_known(game_id: str) -> bool:
    """Return True if the given game_id resolves to a known game.

    A game is known if it is present in the in-memory ``GAME_STORE`` or
    has a row in the ``games`` table. Any database error is treated as
    "unknown" (fail closed).

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :returns: True if the game is known, False otherwise.
    :rtype: bool
    """
    if game_id in GAME_STORE:
        return True
    try:
        return game_exists(game_id)
    except Exception:  # noqa: BLE001
        return False


def _ensure_game_exists(game_id: str) -> None:
    """Raise a 404 for a game_id that cannot be resolved to a known game.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :raises HTTPException: 404 if the game is not found.
    """
    if not _game_id_is_known(game_id):
        raise HTTPException(status_code=404, detail="Game not found")


def _cleanup_game_lock(game_id: str) -> None:
    """Remove the lock entry for the given game_id if it is not currently held.

    Refuses to remove an entry with an outstanding lease (refcount > 0) or
    one that is currently held. Uses the same atomic check-and-acquire
    pattern as ``_get_lock``'s periodic cleanup and ``_cleanup_stale_locks``:
    the lock is only removed from ``_game_locks`` when it can be acquired
    non-blocking, which proves no other thread currently holds it. If the
    lock is held, the entry is intentionally left in place so a holder cannot
    have its lock object dropped underneath it (which would let another
    thread create and acquire a fresh lock for the same game_id concurrently).
    """
    with _lock_for_locks:
        if _lock_refcounts.get(game_id, 0) > 0:
            return
        lock = _game_locks.get(game_id)
        if lock is not None and lock.acquire(blocking=False):
            _game_locks.pop(game_id, None)
            _lock_last_access.pop(game_id, None)
            _lock_refcounts.pop(game_id, None)
            lock.release()


def _cleanup_stale_locks() -> None:
    """Remove all locks for games no longer in GAME_STORE."""
    with _lock_for_locks:
        for gid in list(_game_locks.keys()):
            if gid not in GAME_STORE and _lock_refcounts.get(gid, 0) == 0:
                lock = _game_locks.get(gid)
                # Check-and-acquire: if we acquire it, no one else holds it
                # and no one can acquire it until we release it after removal.
                if lock is not None and lock.acquire(blocking=False):
                    _game_locks.pop(gid, None)
                    _lock_last_access.pop(gid, None)
                    _lock_refcounts.pop(gid, None)
                    lock.release()


def _locked_game_ids() -> set[str]:
    """Return the set of game IDs whose per-game lock is held or leased.

    Iterates the ``_game_locks`` registry and includes any game whose lock
    reports ``locked()`` or that has an outstanding lease (refcount > 0).
    This is a best-effort, non-blocking snapshot used by eviction to avoid
    removing in-use games.

    :returns: A set of game IDs with held or leased locks.
    :rtype: set[str]
    """
    with _lock_for_locks:
        return {
            gid
            for gid, lock in list(_game_locks.items())
            if lock.locked() or _lock_refcounts.get(gid, 0) > 0
        }


def _get_state(game_id: str) -> GameState | None:
    """Retrieve a game state from memory or the database.

    Looks up the game ID in the in-memory ``GAME_STORE`` first.
    If not found, attempts to load it from the database and caches
    the result.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :returns: The :class:`GameState` if found, or ``None``.
    :rtype: GameState | None
    """
    resident = get_and_touch(game_id)
    if resident is not None:
        return resident

    state = game_load_func(game_id)
    if state:
        register_game(state)
        evict_if_needed(_locked_game_ids() | {game_id})
        return state
    
    return None


def _save_state(game_id: str) -> None:
    """Persist an in-memory game state to the database.

    Writes the game state from ``GAME_STORE`` to SQLite if the
    game is currently loaded in memory.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    """
    if game_id in GAME_STORE:
        game_save(GAME_STORE[game_id])


def _authorize_game(game_id: str, token: str | None) -> None:
    """Enforce per-game token access control on endpoints that access a specific game.

    Enforcement is ON by default (secure baseline) so multi-user deployments
    are not vulnerable to IDOR. It can be disabled only by setting
    STARFARER_ALLOW_NO_AUTH to a truthy value (1/true/yes/on) for purely
    local, single-user play, or explicitly with STARFARER_REQUIRE_GAME_TOKEN
    set to a falsy value (0/no/false/off). When enforcement is enabled, a
    caller must present the token issued by POST /api/game/new. Raises HTTP
    403 for missing/invalid tokens. When enforcement is enabled and the game
    cannot be resolved, raises HTTP 404 (fail-closed) rather than silently
    allowing the request to proceed.

    :param game_id: The game being accessed.
    :type game_id: str
    :param token: The caller-supplied token (X-Game-Token header), or None.
    :type token: str | None
    :raises HTTPException: 403 if enforcement is on and the token is missing or invalid.
    :raises HTTPException: 404 if enforcement is on and the game cannot be resolved.
    """
    if not get_require_game_token():
        return
    if game_id not in GAME_STORE:
        loaded = game_load_func(game_id)
        if loaded:
            register_game(loaded)
            evict_if_needed(_locked_game_ids() | {game_id})
    state = GAME_STORE.get(game_id)
    if state is None:
        # Fail closed: the game cannot be resolved, so we cannot verify its
        # token. Raise 404 explicitly rather than silently returning a
        # fail-open path that future callers might inherit. This matches the
        # downstream _get_state -> 404 contract.
        raise HTTPException(status_code=404, detail="Game not found")
    expected = getattr(state, "token", "")
    if not expected:
        raise HTTPException(status_code=403, detail="Game token required")
    if not isinstance(token, str) or not secrets.compare_digest(token, expected):
        raise HTTPException(status_code=403, detail="Invalid game token")


@router.get("/health", response_model=HealthResponse)
def health() -> HealthResponse:
    """Health check endpoint.

    Returns the server status, version, uptime since startup, and the short
    git commit SHA of the deployed tree (``commit`` may be ``None`` when git
    is unavailable).

    :returns: A :class:`HealthResponse` with status ``"ok"``, the
        game version, uptime string, and commit SHA.
    :rtype: HealthResponse
    """
    uptime = round(time.time() - START_TIME, 1)
    return HealthResponse(
        status="ok",
        version="0.1.0",
        uptime=f"{uptime}s",
        commit=resolve_commit_sha(),
    )


@router.get("/howtoplay", include_in_schema=False)
def api_howtoplay() -> FileResponse:
    """Serve the HOWTOPLAY documentation that ships with the deployed code.

    This unauthenticated alias endpoint (reachable at ``/api/howtoplay``)
    returns the same ``HOWTOPLAY.md`` content as ``GET /HOWTOPLAY.md``,
    with ``Content-Type: text/markdown; charset=utf-8``. It performs no
    token/auth check because it serves static reference content.

    :returns: A file response with the ``HOWTOPLAY.md`` content.
    :rtype: FileResponse
    """
    return FileResponse(HOWTOPLAY_PATH, media_type="text/markdown; charset=utf-8")


@router.post("/game/new")
def api_new_game(request: Request, req: NewGameRequest) -> dict:
    """Create a new game session.

    Generates a procedurally created universe, initializes the ship,
    and persists the game state to the database. Before doing any work the
    per-IP new-game rate limit is enforced, and before building or
    registering the game the stored-game upper bound is enforced. The
    game_id conflict check is performed before universe generation so that
    a rejected id never triggers the expensive galaxy construction.

    :param request: The incoming HTTP request, used to derive the client IP
        for rate limiting.
    :type request: Request
    :param req: The new game request with optional seed, ship_name,
        and game_id.
    :type req: NewGameRequest
    :returns: A dictionary with ``result`` (a human-readable success
        message), ``game_id``, a ``state`` summary, and ``token``.
    :rtype: dict
    :raises HTTPException: 409 if the requested game_id already exists;
        429 if the per-IP rate limit or the stored-game cap is exceeded.
    """
    _check_new_game_rate_limit(_client_ip(request))
    with _new_game_lock:
        _enforce_stored_game_cap()
        if req.game_id and (game_exists(req.game_id) or req.game_id in GAME_STORE):
            raise HTTPException(status_code=409, detail="Game id already exists")
        state = new_game(seed=req.seed, ship_name=req.ship_name, shared_universe=req.shared_universe)
        if req.game_id:
            state.id = req.game_id
        register_game(state)
        evict_if_needed(_locked_game_ids() | {state.id})
        game_save(state)
        return {
            "result": "Game created.",
            "game_id": state.id,
            "state": state.state_summary(),
            "token": state.token,
        }


@router.get("/game/{game_id}")
def api_get_game(
    game_id: str,
    sort: str | None = None,
    order: str | None = None,
    x_game_token: str | None = Header(default=None),
) -> dict:
    """Retrieve the full game state for a given game ID.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param sort: Optional sort key for cargo items — ``"value"``
        or ``"name"``. Not applied when ``None``.
    :type sort: str or None
    :param order: Optional sort order for cargo items — ``"asc"``
        or ``"desc"``. Not applied when ``None``.
    :type order: str or None
    :returns: A dictionary with game_id, seed, ship, current system,
        discoveries, cargo_capacity, pending events, log entries,
        and stats.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found; 422 if
        ``sort`` or ``order`` is invalid.
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _get_state(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Game not found")
        return _full_state_response(state, sort=sort, order=order)


@router.delete("/game/{game_id}")
def api_delete_game(
    game_id: str,
    x_game_token: str | None = Header(default=None),
) -> dict:
    """Delete a game identified by ``game_id``.

    Authenticates the caller via the per-game token supplied in the
    ``X-Game-Token`` header, then removes the game from both the
    in-memory store and the database (the games row and, via the foreign
    key cascade, its saves rows). The per-game lock registry entry is
    released automatically by the ``_locked`` context manager.

    The in-memory cache entry is dropped before the authoritative
    database row so the game disappears immediately for concurrent
    requests serialized on the same per-game lock. If the database
    delete fails, the exception propagates (HTTP 500) but the
    authoritative row survives, so a retry can still complete the
    deletion.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with ``result`` message and ``game_id``.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found.
    :raises HTTPException: 403 if token enforcement is on and the token
        is missing or invalid.
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        # We deliberately drop the in-memory GAME_STORE entry first (under
        # the per-game lock) and then delete the authoritative database
        # row. The in-memory entry is a pure cache that can always be
        # repopulated from the database via _ensure_game_exists / _get_state
        # (register_game reloads it), so removing it first is safe and makes
        # the game disappear immediately for any concurrent request
        # serialized on the same per-game lock.
        #
        # Failure semantics: if delete_game raises (e.g. a database error),
        # the exception propagates and the request returns HTTP 500, but the
        # authoritative games row survives, so a client retry (which
        # reloads/authorizes from the DB) can still complete the deletion.
        # The in-memory cache entry being gone is harmless because it is
        # reloaded on next access.
        #
        # We do NOT delete the database row first: removing the authoritative
        # row before dropping the cache entry could, on failure of a later
        # step, leave a phantom in-memory game whose backing saves/games rows
        # are already gone, so subsequent requests would act on stale state
        # that can no longer be persisted/validated. Memory-first keeps the
        # failure mode a "cache miss that reloads from the still-present DB
        # row".
        remove_game(game_id)
        delete_game(game_id)
        return {"result": "Game deleted.", "game_id": game_id}


@router.get("/game/{game_id}/galaxy")
def api_galaxy(
    game_id: str,
    x_game_token: str | None = Header(default=None),
) -> dict:
    """Retrieve galaxy map data for a game.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :returns: A dictionary with ``current_system_id``, ``systems``
        (list of system summaries), and ``systems_visited`` count.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found.
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _get_state(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Game not found")
        return get_galaxy(state)


@router.get("/game/{game_id}/system/{sys_id}")
def api_system_detail(
    game_id: str,
    sys_id: str,
    x_game_token: str | None = Header(default=None),
) -> dict:
    """Retrieve detailed information for a specific star system.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param sys_id: The unique identifier of the star system.
    :type sys_id: str
    :returns: A dictionary with ``system``, ``is_current``, and
        ``nearby_systems``.
    :rtype: dict
    :raises HTTPException: 404 if the game or system is not found.
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _get_state(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Game not found")
        detail = get_system_detail(state, sys_id)
        if not detail:
            raise HTTPException(status_code=404, detail="System not found")
        return detail


@router.post("/game/{game_id}/jump/{sys_id}")
def api_jump(game_id: str, sys_id: str, x_game_token: str | None = Header(default=None)) -> dict:
    """Execute a hyperspace jump to the target star system.

    Validates jump feasibility, performs the jump, saves the game,
    and possibly triggers a procedural event.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param sys_id: The unique identifier of the target star system.
    :type sys_id: str
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with ``result`` message, ``current_system``,
        ``ship`` status, and ``pending_events`` (the full canonical list
        of all unresolved events on the game state, in order, possibly
        empty, shared with the full-state/spectator payload);
        ``pending_event`` is a deprecated single-event alias equal to
        the event newly triggered by this action (``None`` when no event
        was triggered), which may differ from ``pending_events[0]`` when
        a pre-existing unresolved event also exists.
    :rtype: dict
    :raises HTTPException: 404 if the game or target system is not
        found; 400 if the jump is not possible.
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _get_state(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Game not found")

        if sys_id not in state.systems:
            raise HTTPException(status_code=404, detail="Target system not found")

        target = state.systems[sys_id]
        current = state.get_current_system()
        if not current:
            raise HTTPException(status_code=400, detail="No current system")

        ok, fuel_cost, msg = can_jump(state.ship, target, current)
        if not ok:
            raise HTTPException(status_code=400, detail=f"Cannot jump to {target.name}: {msg}")

        if state.shared_universe:
            record_traffic_trace(state, current.id)

        result = perform_jump(state, target, fuel_cost)

        decrement_cooldowns(state)
        event = trigger_event(state)
        if event:
            state.events.append(event)

        current_system = state.get_current_system()
        missions_summary = get_missions_summary(state, current_system)
        if current_system is not None and current_system.has_trading_station:
            if missions_summary["available"] and missions_summary["count"] > 0:
                tier_note = (
                    f" (up to tier {missions_summary['highest_tier']})"
                    if missions_summary["highest_tier"] > 1 else ""
                )
                state.add_log(
                    "faction",
                    f"{missions_summary['count']} faction mission(s) available at "
                    f"{current_system.name}{tier_note}, offered by "
                    f"{missions_summary['faction_name']}.",
                    category="system", title="Missions Available",
                )
            if missions_summary["daily_available"]:
                state.add_log(
                    "faction",
                    f"A free daily opportunity awaits at {current_system.name}.",
                    category="system", title="Daily Mission",
                )

        game_save(state)

        pending_events = _pending_events_list(state)
        pending_event = event.to_dict() if event is not None else None
        return {
            "result": result,
            "current_system": current_system.to_dict() if current_system else None,
            "ship": state.ship.to_dict(),
            "pending_events": pending_events,          # canonical
            "pending_event": pending_event,  # deprecated alias
            "missions_available": missions_summary,
        }


@router.post("/game/{game_id}/scan")
def api_scan(game_id: str, x_game_token: str | None = Header(default=None)) -> dict:
    """Scan the current star system for orbital bodies.

    Deducts fuel and reveals the bodies in the current system. May
    trigger a procedural event.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with ``result``, ``system``, ``ship``
        status, and ``pending_events`` (the full canonical list of all
        unresolved events on the game state, in order, possibly empty,
        shared with the full-state/spectator payload); ``pending_event``
        is a deprecated single-event alias equal to the event newly
        triggered by this action (``None`` when no event was triggered),
        which may differ from ``pending_events[0]`` when a pre-existing
        unresolved event also exists.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found; 400 if the
        scan is not possible (insufficient fuel or no current system).
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _get_state(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Game not found")
        result = perform_scan(state)
        if result.startswith(("Not enough fuel", "No current system")):
            raise HTTPException(status_code=400, detail=result)

        decrement_cooldowns(state)
        event = trigger_event(state)
        if event:
            state.events.append(event)  # pragma: no cover  # probabilistic event trigger
        game_save(state)

        current = state.get_current_system()
        pending_events = _pending_events_list(state)
        pending_event = event.to_dict() if event is not None else None
        return {
            "result": result,
            "system": current.to_dict() if current else None,
            "ship": state.ship.to_dict(),
            "scanner_tier_data": get_scanner_tier_data(state, current) if current else None,
            "pending_events": pending_events,          # canonical
            "pending_event": pending_event,  # deprecated alias
        }


@router.post("/game/{game_id}/land/{body_id}")
def api_land(game_id: str, body_id: str, x_game_token: str | None = Header(default=None)) -> dict:
    """Land the ship on a specific celestial body.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param body_id: The unique identifier of the body to land on.
    :type body_id: str
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with ``result`` message, ``ship`` status,
        and ``current_body_id``.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found; 400 if
        landing is not possible.
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _get_state(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Game not found")
        ok, msg = land_on_body(state, body_id)
        if not ok:
            raise HTTPException(status_code=400, detail=msg)
        game_save(state)
        return {
            "result": msg,
            "ship": state.ship.to_dict(),
            "current_body_id": state.ship.current_body_id,
        }


@router.post("/game/{game_id}/atmospheric-scan")
def api_atmospheric_scan(game_id: str, x_game_token: str | None = Header(default=None)) -> dict:
    """Perform an atmospheric scan of the current body.

    Costs 1 fuel, no landing required. Works on gas giants, volcanic,
    and ocean biomes. Yields atmospheric phenomena discoveries.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with ``result`` message, ``discoveries``
        list, and ``ship`` status.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found; 400 if
        atmospheric scan is not possible.
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _get_state(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Game not found")
        ok, discoveries = perform_atmospheric_scan(state)
        if not ok:
            raise HTTPException(status_code=400, detail="Atmospheric scan not possible here.")
        if state.shared_universe and discoveries:
            for disc in discoveries:
                create_ripple(state, disc)
        game_save(state)
        return {
            "result": f"Atmospheric scan complete. Found {len(discoveries)} phenomena.",
            "discoveries": [d.to_dict() for d in discoveries],
            "ship": state.ship.to_dict(),
        }


@router.post("/game/{game_id}/sub-surface-explore")
def api_sub_surface_explore(game_id: str, x_game_token: str | None = Header(default=None)) -> dict:
    """Perform a sub-surface exploration of the current body.

    Costs 3 fuel + 1 crew. Works on volcanic, desert, tundra (cave systems)
    and ocean (ocean depths) biomes. Cannot be repeated on the same body.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with ``result`` message, ``discoveries``
        list, and ``ship`` status.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found; 400 if
        sub-surface exploration is not possible, with the ``detail``
        naming the specific blocker (e.g. ``"requires 1 crew (have 0)"``).
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _get_state(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Game not found")
        ok, discoveries = perform_sub_surface_exploration(state)
        if not ok:
            # perform_sub_surface_exploration does not mutate state when it
            # returns ok=False (every failure branch returns before charging
            # fuel/crew or setting the sub_surface_explored flag), so calling
            # sub_surface_blocker(state) here re-evaluates the exact same
            # preconditions the failed attempt just checked. The blocker
            # therefore reflects the same conditions the exploration failed
            # under; if that invariant were ever broken, the blocker could
            # report a stale or mismatched reason.
            blocker = sub_surface_blocker(state)
            detail = f"Sub-surface exploration not possible here: {blocker}" if blocker else "Sub-surface exploration not possible here."
            raise HTTPException(status_code=400, detail=detail)
        if state.shared_universe and discoveries:
            for disc in discoveries:
                create_ripple(state, disc)
        game_save(state)
        return {
            "result": f"Sub-surface exploration complete. Found {len(discoveries)} discoveries.",
            "discoveries": [d.to_dict() for d in discoveries],
            "ship": state.ship.to_dict(),
        }


@router.post("/game/{game_id}/explore")
def api_explore(game_id: str, x_game_token: str | None = Header(default=None)) -> dict:
    """Explore the surface of the currently landed-on body.

    Deducts fuel and generates discoveries based on the body's points
    of interest. May trigger a procedural event.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with ``result`` message, ``discoveries``
        list, ``ship`` status, ``lore_fragments_discovered``, and
        ``pending_events`` (the full canonical list of all unresolved
        events on the game state, in order, possibly empty, shared with
        the full-state/spectator payload); ``pending_event`` is a
        deprecated single-event alias equal to the event newly triggered
        by this action (``None`` when no event was triggered), which may
        differ from ``pending_events[0]`` when a pre-existing unresolved
        event also exists.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found; 400 if
        exploration is not possible.
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _get_state(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Game not found")
        ok, msg, discoveries = explore_surface(state)
        if not ok:
            raise HTTPException(status_code=400, detail=msg)
        if state.shared_universe and discoveries:
            for disc in discoveries:
                create_ripple(state, disc)

        lore_fragment_map = {lf.id: lf for lf in state.lore_fragments}
        lore_fragments_found = []
        for disc in discoveries:
            if disc.lore_fragment_id and disc.lore_fragment_id in lore_fragment_map:
                lf = lore_fragment_map[disc.lore_fragment_id]
                lore_fragments_found.append({
                    "id": lf.id,
                    "title": lf.title,
                    "arc": lf.arc,
                })

        decrement_cooldowns(state)
        event = trigger_event(state)
        if event:
            state.events.append(event)
        game_save(state)

        pending_events = _pending_events_list(state)
        pending_event = event.to_dict() if event is not None else None
        return {
            "result": f"Explored. Found {len(discoveries)} points of interest.",
            "discoveries": [d.to_dict() for d in discoveries],
            "ship": state.ship.to_dict(),
            "lore_fragments_discovered": lore_fragments_found,
            "pending_events": pending_events,          # canonical
            "pending_event": pending_event,  # deprecated alias
        }


@router.post("/game/{game_id}/event/{event_id}/resolve")
def api_resolve_event(game_id: str, event_id: str, req: ResolveEventRequest, x_game_token: str | None = Header(default=None)) -> dict:
    """Resolve a pending in-game event by choosing an outcome.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param event_id: The unique identifier of the event to resolve.
    :type event_id: str
    :param req: The resolve request containing the choice index.
    :type req: ResolveEventRequest
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with ``result`` message, ``event`` details,
        and ``ship`` status.
    :rtype: dict
    :raises HTTPException: 404 if the game or event is not found;
        400 if the event is already resolved or the choice index is
        invalid.
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _get_state(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Game not found")
        ok, msg, extra = resolve_event_func(state, event_id, req.choice_index)
        if not ok:
            raise HTTPException(status_code=400, detail=msg)
        game_save(state)
        return {
            "result": msg,
            "event": extra,
            "ship": state.ship.to_dict(),
        }


@router.get("/game/{game_id}/log")
def api_log(
    game_id: str,
    x_game_token: str | None = Header(default=None),
) -> dict:
    """Retrieve the ship's log entries in reverse chronological order.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :returns: A dictionary with ``count`` and ``entries`` (list of
        log entry dicts).
    :rtype: dict
    :raises HTTPException: 404 if the game is not found.
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _get_state(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Game not found")
        entries = list(reversed(state.log_entries))
        return {
            "count": len(entries),
            "entries": entries,
        }


@router.get("/game/{game_id}/log/paginated")
def api_log_paginated(
    game_id: str,
    page: int = 1,
    per_page: int = 20,
    category: str | None = None,
    search: str | None = None,
    x_game_token: str | None = Header(default=None),
) -> dict:
    """Retrieve paginated, filterable ship's log entries.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param page: Page number (1-based).
    :type page: int
    :param per_page: Number of entries per page (max 100).
    :type per_page: int
    :param category: Filter by log entry category.
    :type category: str | None
    :param search: Full-text search across log entry title,
        message, and description fields.
    :type search: str | None
    :returns: A dictionary with ``log_entries``, ``page``,
        ``per_page``, ``total_entries``, and ``total_pages``.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found.
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _get_state(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Game not found")

        page = max(1, page)
        per_page = max(1, min(per_page, 100))

        entries = list(reversed(state.log_entries))

        if category:
            entries = [e for e in entries if e.get("category") == category]

        if search:
            search_lower = search.lower()
            entries = [
                e for e in entries
                if search_lower in str(e.get("title", "")).lower()
                or search_lower in str(e.get("message", "")).lower()
                or search_lower in str(e.get("description", "")).lower()
            ]

        total_entries = len(entries)
        total_pages = (total_entries - 1) // per_page + 1 if total_entries > 0 else 0

        start = (page - 1) * per_page
        end = start + per_page
        page_entries = entries[start:end]

        return {
            "log_entries": page_entries,
            "page": page,
            "per_page": per_page,
            "total_entries": total_entries,
            "total_pages": total_pages,
        }


@router.get("/game/{game_id}/discoveries")
def api_discoveries(
    game_id: str,
    x_game_token: str | None = Header(default=None),
) -> dict:
    """Retrieve all discoveries made during the game.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :returns: A dictionary with ``count`` and ``discoveries`` (list of
        discovery dicts).
    :rtype: dict
    :raises HTTPException: 404 if the game is not found.
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _get_state(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Game not found")
        return {
            "count": len(state.discoveries),
            "discoveries": [d.to_dict() for d in state.discoveries],
        }


@router.get("/game/{game_id}/cargo")
def api_cargo(
    game_id: str,
    sort: str = "value",
    order: str = "desc",
    x_game_token: str | None = Header(default=None),
) -> dict:
    """Retrieve detailed cargo hold contents.

    Returns the current cargo count, cargo capacity, and a list of
    all discoveries held in the cargo hold with their details and
    sellability status. Lore-linked items are not sellable.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param sort: Sort key — ``"value"`` or ``"name"``.
    :type sort: str
    :param order: Sort order — ``"asc"`` or ``"desc"``.
    :type order: str
    :returns: A dictionary with ``cargo`` (an int count) and
        ``cargo_capacity``, their ``count``/``max_cargo`` aliases,
        a ``cargo_items`` list, ``total_value``, and ``top3_ids``.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found.
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _get_state(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Game not found")
        cargo_items = [d.to_cargo_dict() for d in state.discoveries]

        valid_sorts = {"value", "name"}
        valid_orders = {"asc", "desc"}

        if sort not in valid_sorts:
            raise HTTPException(
                status_code=422,
                detail=f"Invalid sort key '{sort}'. Must be one of: {', '.join(sorted(valid_sorts))}"
            )
        if order not in valid_orders:
            raise HTTPException(
                status_code=422,
                detail=f"Invalid order '{order}'. Must be one of: {', '.join(sorted(valid_orders))}"
            )

        total_value = sum(item["value"] for item in cargo_items)

        top3_ids = [item["id"] for item in sorted(cargo_items, key=lambda i: i.get("value", 0), reverse=True)[:3]]

        if sort == "value":
            reverse = order == "desc"
            cargo_items.sort(key=lambda i: i.get("value", 0), reverse=reverse)
        else:  # sort == "name"
            reverse = order == "desc"
            cargo_items.sort(key=lambda i: i.get("name", ""), reverse=reverse)

        return {
            "cargo": state.ship.cargo,
            "cargo_capacity": state.ship.max_cargo,
            "count": state.ship.cargo,
            "max_cargo": state.ship.max_cargo,
            "cargo_items": cargo_items,
            "total_value": total_value,
            "top3_ids": top3_ids,
        }


@router.get("/game/{game_id}/lore")
def api_lore(
    game_id: str,
    x_game_token: str | None = Header(default=None),
) -> dict:
    """Retrieve all lore fragments grouped by story arc.

    Returns lore fragments organized by arc with discovered/undiscovered
    status. Also includes overall collection progress. The ``collected``
    count reflects fragments that have been discovered (it never decreases
    when a fragment is donated); the ``donated`` count reflects fragments
    donated to the Crossroads, and ``available`` is the number of fragments
    that are discovered and not donated, i.e. the fragments still in hand.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :returns: A dictionary with ``arcs`` (dict of arc ID to arc data)
        and ``progress`` (collected/total/donated/available counts).
    :rtype: dict
    :raises HTTPException: 404 if the game is not found.
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _get_state(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Game not found")

        arcs: dict[str, dict] = {}
        for arc_id, display_name in ARC_DISPLAY_NAMES.items():
            arcs[arc_id] = {
                "arc_id": arc_id,
                "display_name": display_name,
                "fragments": [],
                "collected": 0,
                "total": 0,
            }

        arc_fragments: dict[str, list] = {}
        for lore in state.lore_fragments:
            arc = lore.arc
            if arc in arcs:
                frag_dict = lore.to_dict()

                if lore.discovered and lore.discovery_id:
                    parts = lore.discovery_id.split("::")
                    if len(parts) == 2:
                        sys_id, body_id = parts
                        system = state.systems.get(sys_id)
                        if system:
                            body = None
                            for b in system.bodies:
                                if b.id == body_id:
                                    body = b
                                    break
                            body_name = body.name if body else body_id
                            frag_dict["discovery_location"] = f"{system.name} - {body_name}"
                        else:
                            # Fallback: use raw IDs so the user at least sees something
                            logger.warning(
                                "Lore fragment %s references unknown system %s (body %s) - possible orphaned reference",
                                lore.id, sys_id, body_id,
                            )
                            frag_dict["discovery_location"] = f"Unknown system ({sys_id}) - Body ({body_id})"

                if lore.discovery_timestamp:
                    frag_dict["discovery_date"] = lore.discovery_timestamp

                arcs[arc]["fragments"].append(frag_dict)
                arcs[arc]["total"] += 1
                arc_fragments.setdefault(arc, []).append(lore)

        for arc_id, fragments in arc_fragments.items():
            arcs[arc_id]["collected"] = count_collected_lore_fragments(fragments)

        lore_collected = state.lore_fragments_collected
        lore_donated = state.lore_fragments_donated
        lore_total = len(state.lore_fragments)

        return {
            "arcs": arcs,
            "arc_order": list(ARC_DISPLAY_NAMES.keys()),
            "progress": {
                "collected": lore_collected,
                "total": lore_total,
                "donated": lore_donated,
                "available": state.lore_fragments_available,
            },
        }


@router.get("/game/{game_id}/codex")
def api_codex(
    game_id: str,
    x_game_token: str | None = Header(default=None),
) -> dict:
    """Retrieve the player's current biome codex.

    The codex tracks which biomes the player has encountered and
    progressively reveals information based on scanner level.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :returns: A dictionary with ``game_id`` and ``codex`` (list of
        biome entry dicts).
    :rtype: dict
    :raises HTTPException: 404 if the game is not found.
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _get_state(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Game not found")
        from backend.codex import get_codex
        return {
            "game_id": game_id,
            "codex": get_codex(state),
        }


@router.post("/game/{game_id}/trade")
def api_trade(game_id: str, req: TradeRequest, x_game_token: str | None = Header(default=None)) -> dict:
    """Perform a buy or sell trade action.

    Supports buying fuel, repairing hull, hiring crew (flat per-crew
    pricing, capped by the ship's maximum crew), or selling discoveries
    at trading stations in accessible systems.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param req: The trade request with action (buy/sell), item, and
        quantity.
    :type req: TradeRequest
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with ``result`` message and ``ship`` status.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found; 400 if the
        trade is not possible.
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _get_state(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Game not found")
        ok, msg = perform_trade(state, req.action, req.item, req.quantity)
        if not ok:
            raise HTTPException(status_code=400, detail=msg)
        game_save(state)
        return {
            "result": msg,
            "ship": state.ship.to_dict(),
        }


@router.post("/game/{game_id}/trade/bulk-sell")
def api_bulk_sell(game_id: str, req: BulkSellRequest, x_game_token: str | None = Header(default=None)) -> dict:
    """Sell multiple discoveries at once in a single transaction.

    Accepts a list of items with quantities. Items that don't exist
    in the ship's discoveries are reported as errors, but available
    items are still sold (partial failure mode).

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param req: The bulk sell request with a list of items.
    :type req: BulkSellRequest
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with the full game state (same format as
        ``GET /api/game/{game_id}``), plus a top-level ``result`` message
        (the human-readable bulk-sell summary), plus a ``trade_result``
        field with ``sold_count``, ``total_price``, ``message``
        (human-readable summary) and ``errors`` (list of per-entry error
        strings, empty on full success).
    :rtype: dict
    :raises HTTPException: 404 if the game is not found; 400 if the
        sell is not possible.
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _get_state(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Game not found")

        if not req.items:
            raise HTTPException(status_code=400, detail="Items list must not be empty.")

        items_dicts = [{"item": i.item, "quantity": i.quantity} for i in req.items]
        ok, msg, sold_count, total_price, errors = perform_bulk_sell(state, items_dicts)

        if not ok:
            raise HTTPException(status_code=400, detail=msg)

        game_save(state)
        response = _full_state_response(state)
        response["result"] = msg
        response["trade_result"] = {
            "sold_count": sold_count,
            "total_price": total_price,
            "message": msg,
            "errors": errors,
        }
        return response


@router.post("/game/{game_id}/upgrade")
def api_upgrade(game_id: str, req: UpgradeRequest, x_game_token: str | None = Header(default=None)) -> dict:
    """Purchase a ship upgrade.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param req: The upgrade request containing the upgrade_id to
        purchase.
    :type req: UpgradeRequest
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with ``result`` message and ``ship`` status.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found; 400 if the
        upgrade is not possible.
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _get_state(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Game not found")
        ok, msg = purchase_upgrade(state, req.upgrade_id)
        if not ok:
            raise HTTPException(status_code=400, detail=msg)
        game_save(state)
        return {
            "result": msg,
            "ship": state.ship.to_dict(),
        }


@router.get("/game/{game_id}/upgrades")
def api_upgrades_info(
    game_id: str,
    x_game_token: str | None = Header(default=None),
) -> dict:
    """Get information about all available ship upgrades.

    The ``upgrades`` list contains one dict per upgrade, each with the
    keys ``id``, ``name``, ``current_level``, ``max_level``, ``cost``,
    ``effect``, ``can_upgrade``, ``affordable``, and ``blocked_reason``.
    ``can_upgrade`` means "below max level" only; ``affordable`` means
    ``credits >= cost``; ``blocked_reason`` is ``null`` when the upgrade
    is purchasable right now, otherwise ``"max level"`` or
    ``"insufficient credits"``. ``purchase_upgrade`` remains the single
    source of truth for validation (credits and max level are enforced
    there).

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :returns: A dictionary with ``upgrades`` (list of upgrade info
        dicts) and ``credits``.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found.
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _get_state(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Game not found")
        return {
            "upgrades": get_upgrade_info(state.ship),
            "credits": state.ship.credits,
        }


@router.get("/game/{game_id}/nearby")
def api_nearby(
    game_id: str,
    x_game_token: str | None = Header(default=None),
    from_sys: str | None = Query(default=None, alias="from"),
) -> dict:
    """Get a list of nearby star systems within jump range.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param from_sys: Optional origin system ID to measure distances from;
        defaults to the ship's current system.
    :type from_sys: str | None
    :returns: A dictionary with ``nearby``, ``current_system_id``,
        ``jump_range``, and ``fuel``.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found; 422 if the
        requested origin system does not exist.
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _get_state(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Game not found")
        if from_sys is not None and from_sys not in state.systems:
            raise HTTPException(status_code=422, detail=f"Unknown origin system: {from_sys}")
        reach = compute_multihop_reachability(state, from_system_id=from_sys)
        return {
            "nearby": get_nearby_systems(state, from_system_id=from_sys),
            "current_system_id": state.ship.current_system_id,
            "jump_range": state.ship.jump_range,
            "fuel": state.ship.fuel,
            "nearest_unvisited_hops": reach["nearest_unvisited_hops"],
            "nearest_unvisited_system_id": reach["nearest_unvisited_system_id"],
            "reachable_unvisited_count": reach["reachable_unvisited_count"],
        }


@router.post("/game/{game_id}/distress")
def api_distress(game_id: str, x_game_token: str | None = Header(default=None)) -> dict:
    """Activate the distress beacon to call for help.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with ``result``, ``outcome``, ``effects``,
        and ``ship`` status.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found; 400 if the
        beacon cannot be activated.
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _get_state(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Game not found")
        result = activate_distress_beacon(state)
        if "error" in result:
            raise HTTPException(status_code=400, detail=result["error"])
        game_save(state)
        return {
            "result": result["result"],
            "outcome": result["outcome"],
            "effects": result["effects"],
            "ship": state.ship.to_dict(),
        }


@router.post("/game/{game_id}/salvage")
def api_salvage(game_id: str, x_game_token: str | None = Header(default=None)) -> dict:
    """Perform a salvage operation on the current body.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with ``result``, ``find``, ``effects``,
        and ``ship`` status.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found; 400 if
        salvage is not possible.
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _get_state(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Game not found")
        result = perform_salvage(state)
        if "error" in result:
            raise HTTPException(status_code=400, detail=result["error"])
        game_save(state)
        return {
            "result": result["result"],
            "find": result["find"],
            "effects": result["effects"],
            "ship": state.ship.to_dict(),
        }


@router.post("/game/{game_id}/salvage/craft")
def api_salvage_craft(game_id: str, req: CraftRequest, x_game_token: str | None = Header(default=None)) -> dict:
    """Emergency craft a discovery into resources.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param req: The craft request with discovery_id and output type.
    :type req: CraftRequest
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with ``result``, ``crafted``, ``effects``,
        and ``ship`` status.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found; 400 if
        crafting is not possible.
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _get_state(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Game not found")
        result = emergency_craft(state, req.discovery_id, req.output)
        if "error" in result:
            raise HTTPException(status_code=400, detail=result["error"])
        game_save(state)
        return {
            "result": result["result"],
            "crafted": result["crafted"],
            "effects": result["effects"],
            "ship": state.ship.to_dict(),
        }


@router.get("/game/{game_id}/factions")
def api_factions(
    game_id: str,
    x_game_token: str | None = Header(default=None),
) -> dict:
    """Retrieve all faction definitions and the player's reputation with each.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :returns: A dictionary with ``factions`` list of faction info dicts.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found.
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _get_state(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Game not found")
        return {"factions": state.get_known_factions()}


@router.get("/game/{game_id}/faction/{faction_id}")
def api_faction_detail(
    game_id: str,
    faction_id: str,
    x_game_token: str | None = Header(default=None),
) -> dict:
    """Retrieve detailed information about a specific faction.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param faction_id: The unique identifier of the faction.
    :type faction_id: str
    :returns: A dictionary with faction definition and reputation.
    :rtype: dict
    :raises HTTPException: 404 if the game or faction is not found.
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _get_state(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Game not found")
        faction = get_faction(faction_id)
        if not faction:
            raise HTTPException(status_code=404, detail="Faction not found")
        relation = state.faction_relations.get(faction_id)
        return {
            "faction": {
                "id": faction.id,
                "name": faction.name,
                "description": faction.description,
                "alignment": faction.alignment,
                "home_system_id": faction.home_system_id,
            },
            "reputation": relation.reputation if relation else 0,
            "known": relation.known if relation else False,
        }


@router.post("/game/{game_id}/faction/{faction_id}/mission")
def api_faction_mission(game_id: str, faction_id: str, x_game_token: str | None = Header(default=None)) -> dict:
    """Accept a faction mission to earn reputation with that faction.

    This endpoint is a convenience alias for the standard mission board:
    it accepts one of the standard missions offered by the faction's board
    at the current system. The ``faction_id`` MUST be the current system's
    dominant faction — the same faction advertised as ``faction_id`` by
    ``GET /api/game/{game_id}/missions``. A different known faction id is
    rejected with HTTP 400 ``Mission faction is not present in this
    system``, so the mission returned here always aligns with the mission
    board returned by ``GET /api/game/{game_id}/missions``. The pick is
    deterministic for a given board state — the same board (same game
    seed, current system, faction, and coarse board-refresh epoch) always
    yields the same first choice. The endpoint is idempotent for a
    repeated accept of the picked mission: calling it again for the same
    board returns the already-accepted mission (with a 200 response)
    instead of accepting a second mission, so no duplicate entry is added
    and nothing is deducted again. This idempotency holds only for a
    given board state: a reputation tier unlock or a mission-epoch
    rollover (the board-refresh epoch is ``systems_visited // 3``)
    regenerates the board with new mission ids, so a subsequent call
    accepts a fresh mission rather than replaying the already-accepted
    one. Completed missions are never returned.
    Clients that want to accept a specific mission should instead use
    ``POST /api/game/{game_id}/missions/{mission_id}/accept``.

    Costs and rewards scale with the player's reputation — higher
    reputation unlocks higher-tier missions with better payouts. The
    mission is accepted here; rewards are only applied later when the
    mission is completed via the mission-complete endpoint.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param faction_id: The unique identifier of the faction.
    :type faction_id: str
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with ``result`` message, ``mission`` details,
        and ``ship`` status.
    :rtype: dict
    :raises HTTPException: 404 if the game or faction is not found; 400 if
        the mission cannot be accepted or if ``faction_id`` is not the
        current system's dominant faction.
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _get_state(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Game not found")
        faction = get_faction(faction_id)
        if not faction:
            raise HTTPException(status_code=404, detail="Faction not found")

        current_system = state.get_current_system()
        if not current_system:
            raise HTTPException(status_code=400, detail="Not in a star system")
        if not current_system.has_trading_station:
            raise HTTPException(status_code=400, detail="No trading station in this system")

        primary_faction_id = get_primary_faction_id(state, current_system)
        if faction_id != primary_faction_id:
            raise HTTPException(
                status_code=400,
                detail="Mission faction is not present in this system",
            )

        missions = generate_missions(state, current_system, faction_id)
        if not missions:
            # Defensive guard: only reached if mission generation produced no
            # mission objects at all. Given the endpoint's earlier preconditions
            # (faction exists, current star system exists, trading station
            # exists, and faction_id equals the system's dominant faction),
            # generate_missions is expected to always return at least the daily
            # mission, so this branch is practically unreachable without
            # patching and exists only as a safeguard.
            raise HTTPException(status_code=400, detail="No missions available from this faction")

        available = get_available_standard_missions(state, missions)
        if not available:
            # Reachable 400 path: get_available_standard_missions returns an
            # empty list whenever every generated standard mission has already
            # been completed or accepted (the generated pool still contains the
            # daily mission, so ``missions`` is non-empty while ``available`` is
            # empty).
            raise HTTPException(status_code=400, detail=NO_AVAILABLE_MISSIONS_DETAIL)

        rng = seeded_random(
            mission_seed(state.seed, current_system.id, faction_id, mission_epoch(state)),
            "faction_mission",
        )

        # Draw over the *full* standard board, sorted by mission id, rather than
        # over the shrinking ``available`` list. The sorted board is a function of
        # the game seed, system, faction and epoch alone, so for a given board
        # state the seeded rng always draws the same first choice — the draw is
        # independent of which missions have already been accepted/completed.
        standard_board = sorted(
            (m for m in missions if m.objective_type != "daily"),
            key=lambda m: m.id,
        )
        drawn = rng.choice(standard_board)

        completed_ids = {c.get("mission_id") for c in state.completed_missions}
        if drawn.id in completed_ids:
            # A completed mission can never be re-accepted or returned; fall back
            # to drawing from the remaining unspent missions. This check is
            # evaluated before the accepted-mission check so that a mission
            # present in *both* lists (legacy/corrupt save data) is never
            # returned as accepted.
            mission = rng.choice(available)
        elif drawn.id in state.accepted_missions:
            # Idempotent re-accept: the deterministic first choice is already on
            # the player's accepted list, so return it as-is without inserting a
            # duplicate entry, logging, re-validating resources or saving.
            return {
                "result": f"Mission '{drawn.title}' is already accepted.",
                "mission": drawn.to_dict(),
                "ship": state.ship.to_dict(),
            }
        else:
            mission = drawn

        if state.ship.fuel < mission.fuel_cost:
            raise HTTPException(
                status_code=400,
                detail=f"Not enough fuel. Mission requires {mission.fuel_cost} fuel."
            )
        if state.ship.credits < mission.credit_cost:
            raise HTTPException(
                status_code=400,
                detail=f"Not enough credits. Mission requires {mission.credit_cost} credits."
            )

        state.accepted_missions[mission.id] = {
            "faction_id": mission.faction_id,
            "tier": mission.tier,
            "objective_type": mission.objective_type,
            "objective_target": mission.objective_target,
            "fuel_cost": mission.fuel_cost,
            "credit_cost": mission.credit_cost,
            "credit_reward": mission.credit_reward,
            "reputation_reward": mission.reputation_reward,
            "title": mission.title,
            "description": mission.description,
            "item_reward": mission.item_reward,
        }

        state.add_log(
            "faction",
            f"Accepted mission '{mission.title}' (Tier {mission.tier}).",
            category="system", title="Mission Accepted",
        )

        # Ensure the faction is marked as known
        if faction_id in state.faction_relations:
            state.faction_relations[faction_id].known = True

        game_save(state)

        return {
            "result": f"Mission '{mission.title}' accepted.",
            "mission": mission.to_dict(),
            "ship": state.ship.to_dict(),
        }


@router.get("/game/{game_id}/missions")
def api_missions(
    game_id: str,
    x_game_token: str | None = Header(default=None),
) -> dict:
    """Retrieve available tiered missions for the current system.

    Missions are generated procedurally based on the system type,
    the dominant faction present, and the player's reputation with
    that faction. Higher reputation unlocks higher-tier missions.

    Only standard (non-daily) missions that are neither completed nor
    already accepted are listed, so the listing always agrees with the
    accept endpoint: an accepted-but-not-completed mission is excluded
    (the accept endpoint would reject re-accepting it with a 400), and
    when every generated standard mission has been completed or accepted
    the endpoint returns an empty ``missions`` list.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :returns: A dictionary with ``system_id``, ``system_name``,
        ``faction_id``, ``faction_name``, ``missions`` list, and
        ``daily_available`` flag.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found; 400 if
        not in a system or no trading station.
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _get_state(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Game not found")

        current_system = state.get_current_system()
        if not current_system:
            raise HTTPException(status_code=400, detail="Not in a star system")
        if not current_system.has_trading_station:
            raise HTTPException(status_code=400, detail="No trading station in this system")

        primary_faction_id = get_primary_faction_id(state, current_system)

        missions = generate_missions(state, current_system, primary_faction_id)
        faction = get_faction(primary_faction_id)

        daily_available = any(m.objective_type == "daily" for m in missions)
        standard_missions = get_available_standard_missions(state, missions)

        return {
            "system_id": current_system.id,
            "system_name": current_system.name,
            "faction_id": primary_faction_id,
            "faction_name": faction.name if faction else primary_faction_id,
            "missions": [m.to_dict() for m in standard_missions],
            "daily_mission": next(
                (m.to_dict() for m in missions if m.objective_type == "daily"), None
            ),
            "daily_available": daily_available,
        }


@router.post("/game/{game_id}/missions/{mission_id}/accept")
def api_accept_mission(game_id: str, mission_id: str, req: AcceptMissionRequest, x_game_token: str | None = Header(default=None)) -> dict:
    """Accept a faction mission.

    The mission must exist in the current system and not have been
    completed already. Costs are NOT deducted until the mission is
    completed.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param mission_id: The unique identifier of the mission to accept.
    :type mission_id: str
    :param req: The accept mission request body.
    :type req: AcceptMissionRequest
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with ``result`` message, ``mission`` details,
        and ``ship`` status.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found; 400 if the
        mission cannot be accepted.
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _get_state(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Game not found")

        current_system = state.get_current_system()
        if not current_system:
            raise HTTPException(status_code=400, detail="Not in a star system")
        if not current_system.has_trading_station:
            raise HTTPException(status_code=400, detail="No trading station in this system")

        if mission_id != req.mission_id:
            raise HTTPException(status_code=400, detail="Mission ID in path and body must match")

        for completed in state.completed_missions:
            if completed.get("mission_id") == mission_id:
                raise HTTPException(status_code=400, detail="Mission already completed")

        if mission_id in state.accepted_missions:
            raise HTTPException(status_code=400, detail="Mission already accepted")

        primary_faction_id = get_primary_faction_id(state, current_system)
        if req.faction_id and req.faction_id != primary_faction_id:
            raise HTTPException(
                status_code=400,
                detail="Mission faction is not present in this system",
            )

        factions_to_check = [primary_faction_id]

        mission_found = None
        for fid in factions_to_check:
            missions = generate_missions(state, current_system, fid)
            for m in missions:
                if m.id == mission_id:
                    mission_found = m
                    break
            if mission_found:
                break

        if not mission_found:
            raise HTTPException(status_code=400, detail="Mission not found in current system")

        if state.ship.fuel < mission_found.fuel_cost:
            raise HTTPException(
                status_code=400,
                detail=f"Not enough fuel. Mission requires {mission_found.fuel_cost} fuel."
            )
        if state.ship.credits < mission_found.credit_cost:
            raise HTTPException(
                status_code=400,
                detail=f"Not enough credits. Mission requires {mission_found.credit_cost} credits."
            )

        state.accepted_missions[mission_id] = {
            "faction_id": mission_found.faction_id,
            "tier": mission_found.tier,
            "objective_type": mission_found.objective_type,
            "objective_target": mission_found.objective_target,
            "fuel_cost": mission_found.fuel_cost,
            "credit_cost": mission_found.credit_cost,
            "credit_reward": mission_found.credit_reward,
            "reputation_reward": mission_found.reputation_reward,
            "title": mission_found.title,
            "description": mission_found.description,
            "item_reward": mission_found.item_reward,
        }

        state.add_log(
            "faction",
            f"Accepted mission '{mission_found.title}' (Tier {mission_found.tier}).",
            category="system", title="Mission Accepted",
        )

        game_save(state)

        return {
            "result": f"Mission '{mission_found.title}' accepted.",
            "mission": mission_found.to_dict(),
            "ship": state.ship.to_dict(),
        }


@router.post("/game/{game_id}/missions/{mission_id}/complete")
def api_complete_mission(game_id: str, mission_id: str, req: CompleteMissionRequest, x_game_token: str | None = Header(default=None)) -> dict:
    """Complete an accepted faction mission and claim rewards.

    The mission must exist in the current system, not have been
    completed already. Rewards (credits and reputation) are applied.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param mission_id: The unique identifier of the mission to complete.
    :type mission_id: str
    :param req: The complete mission request body.
    :type req: CompleteMissionRequest
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with ``result`` message, ``mission`` details,
        ``rewards``, and ``ship`` status.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found; 400 if the
        mission cannot be completed.
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _get_state(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Game not found")

        current_system = state.get_current_system()
        if not current_system:
            raise HTTPException(status_code=400, detail="Not in a star system")
        if not current_system.has_trading_station:
            raise HTTPException(status_code=400, detail="No trading station in this system")

        if mission_id != req.mission_id:
            raise HTTPException(status_code=400, detail="Mission ID in path and body must match")

        for completed in state.completed_missions:
            if completed.get("mission_id") == mission_id:
                raise HTTPException(status_code=400, detail="Mission already completed")

        if mission_id not in state.accepted_missions:
            raise HTTPException(status_code=400, detail="Mission has not been accepted")

        stored = state.accepted_missions[mission_id]

        mission_found = FactionMission(
            id=mission_id,
            faction_id=stored["faction_id"],
            tier=stored["tier"],
            title=stored["title"],
            description=stored["description"],
            objective_type=stored["objective_type"],
            objective_target=stored["objective_target"],
            fuel_cost=stored["fuel_cost"],
            credit_cost=stored["credit_cost"],
            credit_reward=stored["credit_reward"],
            reputation_reward=stored["reputation_reward"],
            item_reward=stored.get("item_reward"),
        )

        completion_result = complete_mission(state, mission_found)
        if "error" in completion_result:
            raise HTTPException(status_code=400, detail=completion_result["error"])

        game_save(state)

        return {
            "result": f"Mission '{mission_found.title}' completed.",
            "mission": mission_found.to_dict(),
            "rewards": completion_result,
            "ship": state.ship.to_dict(),
        }


@router.post("/game/{game_id}/save")
def api_save(game_id: str, x_game_token: str | None = Header(default=None)) -> dict:
    """Save the current game state to the database.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with ``result`` message and ``game_id``.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found.
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _get_state(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Game not found")
        game_save(state)
        return {"result": "Game saved.", "game_id": game_id}


@router.post("/game/{game_id}/load")
def api_load(game_id: str, x_game_token: str | None = Header(default=None)) -> dict:
    """Load the most recently saved state for a game.

    Retrieves the saved state from the database and restores it
    into the in-memory game store.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with ``result`` message and ``state``
        summary.
    :rtype: dict
    :raises HTTPException: 404 if no save is found for the game.
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = game_load_func(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Save not found for this game")
        register_game(state)
        evict_if_needed(_locked_game_ids() | {game_id})
        return {
            "result": "Game loaded.",
            "state": state.state_summary(),
        }


@router.post("/game/{game_id}/hints/dismiss")
def api_dismiss_hint(game_id: str, req: DismissHintRequest, x_game_token: str | None = Header(default=None)) -> dict:
    """Dismiss a hint for the remainder of the session.

    :param game_id: The unique identifier of the game.
    :type game_id: str
    :param req: The dismiss request containing the hint_id to dismiss.
    :type req: DismissHintRequest
    :param x_game_token: The caller-supplied per-game token (X-Game-Token header).
    :type x_game_token: str | None
    :returns: A dictionary with ``result`` message.
    :rtype: dict
    :raises HTTPException: 404 if the game is not found; 400 if the hint is critical and cannot be dismissed.
    """
    _ensure_game_exists(game_id)
    with _locked(game_id):
        _authorize_game(game_id, x_game_token)
        state = _get_state(game_id)
        if not state:
            raise HTTPException(status_code=404, detail="Game not found")
        hint_defs = {h.id: h for h in HINT_DEFINITIONS}
        hint_def = hint_defs.get(req.hint_id)
        if hint_def and hint_def.severity == "critical":
            raise HTTPException(status_code=400, detail="Critical hints cannot be dismissed")
        state.dismissed_hints.add(req.hint_id)
        game_save(state)
        return {"result": f"Hint '{req.hint_id}' dismissed."}


@router.get("/leaderboard")
def api_leaderboard() -> dict:
    """Retrieve the top 10 players from the leaderboard.

    The leaderboard exposes player-chosen ship names and in-game wealth,
    which is cross-tenant identity-ish data. It is therefore disabled
    whenever per-game token enforcement is enabled (the secure default),
    mirroring the guard used by the spectator game listing. Operators who
    run a purely local, single-user deployment can opt back in via
    STARFARER_ALLOW_NO_AUTH.

    :returns: A dictionary with ``leaderboard`` (list of leaderboard
        entry dicts).
    :rtype: dict
    :raises HTTPException: 403 if STARFARER_REQUIRE_GAME_TOKEN enforcement
        is enabled (the leaderboard cannot be authoritatively scoped to a
        single caller, so it is disabled while enforcement is on).
    """
    if get_require_game_token():
        raise HTTPException(
            status_code=403,
            detail="Leaderboard disabled while game token enforcement is enabled",
        )
    return {
        "leaderboard": get_leaderboard(limit=10),
    }


def _pending_events_list(state: GameState) -> list[dict]:
    """Return serialized dicts for every unresolved event on ``state``.

    This is the single source of truth for the canonical ``pending_events``
    payload builder, shared by the full-state response and the spectator
    payload so the two never drift apart.

    :param state: The current game state.
    :type state: GameState
    :returns: A list of ``to_dict()``-serialized unresolved events.
    :rtype: list[dict]
    """
    return [e.to_dict() for e in state.events if not e.resolved]


def _full_state_response(state: GameState, sort: str | None = None, order: str | None = None) -> dict:
    """Build the full game state response dictionary.

    Serializes all relevant game state fields into a dictionary
    suitable for the ``GET /game/{game_id}`` endpoint, including
    ship data, current system, discoveries, the most recent log
    entries, and visit statistics.

    Unresolved events are exposed under the canonical ``pending_events``
    list, with ``events_pending`` retained as a deprecated alias of the
    same list for backward compatibility.

    Cargo items (``cargo_items``) are returned unsorted by default.
    Pass ``sort`` and/or ``order`` to sort them by ``"value"`` or
    ``"name"`` in ``"asc"`` or ``"desc"`` order. If only one of
    ``sort``/``order`` is supplied, the other defaults: a missing
    ``sort`` defaults to ``"value"`` and a missing ``order`` defaults
    to ``"desc"``. When either is supplied the cargo is sorted.

    :param state: The current game state.
    :type state: GameState
    :param sort: Optional sort key for cargo items — ``"value"``
        or ``"name"``. Defaults to ``"value"`` when ``order`` is
        supplied without ``sort``.
    :type sort: str or None
    :param order: Optional sort order for cargo items — ``"asc"``
        or ``"desc"``. Defaults to ``"desc"`` when ``sort`` is
        supplied without ``order``.
    :type order: str or None
    :returns: A dictionary with all game state fields, including
        ``cargo`` (an int count) and ``cargo_capacity`` together with
        their ``count``/``max_cargo`` aliases.
    :rtype: dict
    :raises HTTPException: 422 if ``sort`` or ``order`` is invalid.
    """
    current_system = state.get_current_system()
    cargo_items = [d.to_cargo_dict() for d in state.discoveries]
    pending_events = _pending_events_list(state)

    if sort is not None or order is not None:
        valid_sorts = {"value", "name"}
        valid_orders = {"asc", "desc"}

        if sort is None:
            sort = "value"
        if order is None:
            order = "desc"

        if sort not in valid_sorts:
            raise HTTPException(
                status_code=422,
                detail=f"Invalid sort key '{sort}'. Must be one of: {', '.join(sorted(valid_sorts))}"
            )
        if order not in valid_orders:
            raise HTTPException(
                status_code=422,
                detail=f"Invalid order '{order}'. Must be one of: {', '.join(sorted(valid_orders))}"
            )

        reverse = order == "desc"
        key = (lambda i: i.get("value", 0)) if sort == "value" else (lambda i: i.get("name", ""))
        cargo_items.sort(key=key, reverse=reverse)

    hints = get_contextual_hints(state, state.systems, state.dismissed_hints)

    return {
        "game_id": state.id,
        "seed": state.seed,
        "ship": state.ship.to_dict(),
        "current_system": current_system.to_dict() if current_system else None,
        "discoveries": [d.to_dict() for d in state.discoveries],
        "cargo_capacity": state.ship.max_cargo,
        "events_pending": pending_events,   # deprecated alias
        "pending_events": pending_events,   # canonical
        "log_entries": list(reversed(state.log_entries))[:20],
        "systems_visited": state.systems_visited,
        "systems_total": len(state.systems),
        "game_started": state.game_started,
        "lore_fragments_collected": state.lore_fragments_collected,
        "lore_fragments_donated": state.lore_fragments_donated,
        "lore_fragments_available": state.lore_fragments_available,
        "lore_fragments_total": len(state.lore_fragments),
        "factions": state.get_known_factions(),
        "reputation_summary": state.build_reputation_summary(),
        "cargo": state.ship.cargo,
        "cargo_items": cargo_items,
        "count": state.ship.cargo,
        "max_cargo": state.ship.max_cargo,
        "total_value": sum(item["value"] for item in cargo_items),
        "top3_ids": [item["id"] for item in sorted(cargo_items, key=lambda i: i.get("value", 0), reverse=True)[:3]],
        "fuel_status": get_fuel_status(state, state.systems),
        "recovery_options": get_recovery_options(state),
        "hints": hints,
        "missions_available": get_missions_summary(state, current_system),
        "biomes_visited": list(state.biomes_visited),
        "biomes_visited_count": len(state.biomes_visited),
        "shared_universe": state.shared_universe,
    }
