from __future__ import annotations

import asyncio
import base64
import binascii
import json
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Header, HTTPException, WebSocket, WebSocketDisconnect, status

from app.live_scoring import ScoreboardResult, compute_scoreboard
from app.services.live_commentary_context import build_live_commentary_context
from app.schemas import (
    LiveEvent,
    ThrowCorrection,
    ThrowObservation,
    TrackingPlayersUpdate,
    TrackingCompanionSessionRead,
    TrackingScoreboard,
    TrackingSessionCreate,
    TrackingSessionJoin,
    TrackingSessionRead,
)


router = APIRouter(tags=["tracking"])

DEFAULT_LIVE_SESSION_ID = "demo-session"
MAX_EVENT_HISTORY = 200
CALIBRATION_PROTOCOL_VERSION = 1
MAX_CALIBRATION_MESSAGE_CHARS = 2_800_000
MAX_CALIBRATION_JPEG_BYTES = 1_500_000
MAX_CALIBRATION_PIN_DECK_JPEG_BYTES = 450_000
MAX_CALIBRATION_TELE_JPEG_BYTES = 450_000
MAX_CALIBRATION_IMAGE_EDGE = 2048
MAX_CALIBRATION_IMAGE_PIXELS = 4_000_000
# A session is dropped once it has gone this long without any activity (throws, roster
# changes, or a live client connecting). Expiry is evaluated lazily on the next access.
SESSION_TTL = timedelta(hours=10)
CALIBRATION_REQUEST_TTL = timedelta(seconds=30)
MAX_CALIBRATION_REQUESTS = 50
COMPANION_COMMANDS = {"calibrate", "accept-lane", "mark-pins", "clear-track", "set-zoom", "status"}


@dataclass
class CalibrationRequest:
    requester: WebSocket
    companion: WebSocket
    created_at: datetime
    kind: str
    screenshot_id: str | None
    applied: bool = False


class LiveSession:
    def __init__(self, session_id: str, pairing_token: str, payload: TrackingSessionCreate) -> None:
        self.session_id = session_id
        self.pairing_token = pairing_token
        self.companion_token = secrets.token_urlsafe(32)
        self.created_at = datetime.now(timezone.utc)
        self.last_active_at = self.created_at
        names = [name.strip() for name in payload.player_names if name.strip()]
        self.player_names = names
        self.player_count = max(1, len(names))
        self.location = payload.location
        # The single source of truth: every throw the companion has ever reported, in order.
        # The score table is *derived* from this by replaying it through the scoring engine,
        # so changing the player count just re-runs the replay — no mutable game state to drift.
        self.throw_log: list[dict[str, Any]] = []
        self.live_clients: set[WebSocket] = set()
        self.companion_clients: set[WebSocket] = set()
        self.companion_replacement_in_progress = False
        self.calibration_requests: dict[str, CalibrationRequest] = {}
        # Keep only the editable frame ID, never its image, for each connected viewer.
        self.calibration_frames: dict[WebSocket, tuple[WebSocket, str]] = {}
        self.events: list[LiveEvent] = []
        self.seen_client_event_ids: set[str] = set()
        self.revision = 0
        self._next_throw_id = 1

    def touch(self) -> None:
        """Mark the session active so the inactivity timer restarts."""
        self.last_active_at = datetime.now(timezone.utc)

    def is_expired(self, now: datetime | None = None) -> bool:
        now = now or datetime.now(timezone.utc)
        return now - self.last_active_at > SESSION_TTL

    def reset(self) -> None:
        """Start a fresh game: wipe the throw log while keeping the roster and pairing."""
        self.throw_log.clear()
        self.events.clear()
        self.seen_client_event_ids.clear()
        self.revision += 1
        self.touch()

    def new_throw_id(self) -> str:
        throw_id = f"{self.session_id}:throw-{self._next_throw_id}"
        self._next_throw_id += 1
        return throw_id

    def scoreboard(self) -> ScoreboardResult:
        normalized_log = self._normalized_throw_log()
        return compute_scoreboard(
            [throw.get("pinsKnockedDown") for throw in normalized_log],
            self.player_count,
            self.player_names,
        )

    def _inject_fallen_pins(self, board: ScoreboardResult, throw_log: list[dict[str, Any]]) -> None:
        """Attach each frame's per-ball fallen pins from the throw log, keyed by the scoring engine's
        assignment of throws to (player, frame). Deriving it from the assignments keeps the pin data
        aligned even after manual corrections shuffle the log."""
        grouped: dict[tuple[int, int], list[list[int]]] = {}
        speeds: dict[tuple[int, int], list[float | None]] = {}
        for index, assignment in enumerate(board.assignments):
            if index >= len(throw_log):
                break
            fallen = throw_log[index].get("fallenPins")
            grouped.setdefault((assignment.player_index, assignment.frame - 1), []).append(fallen)
            speeds.setdefault((assignment.player_index, assignment.frame - 1), []).append(throw_log[index].get("ballSpeedKmh"))
        for player_index, player in enumerate(board.players):
            for frame_index, frame in enumerate(player["frames"]):
                frame["fallenPins"] = grouped.get((player_index, frame_index), [])
                frame["ballSpeedKmh"] = speeds.get((player_index, frame_index), [])

    def _logged_throws(
        self, board: ScoreboardResult, throw_log: list[dict[str, Any]],
        contexts: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Expose the current replay log with the same player/frame assignment used for scoring."""
        rows: list[dict[str, Any]] = []
        for index, throw in enumerate(throw_log):
            assignment = board.assignments[index] if index < len(board.assignments) else None
            if assignment is not None and board.players:
                player = board.players[assignment.player_index]["name"]
                frame = assignment.frame
                throw_in_frame = assignment.throw_in_frame
            else:
                player = "—"
                frame = 10
                throw_in_frame = 1
            rows.append(
                {
                    "index": index,
                    "throwId": throw.get("throwId") or f"{self.session_id}:legacy-{index}",
                    "player": player,
                    "frame": frame,
                    "throw": throw_in_frame,
                    "pinsKnockedDown": throw.get("pinsKnockedDown"),
                    "fallenPins": throw.get("fallenPins"),
                    "observedFallenPins": throw.get("observedFallenPins"),
                    "alreadyDownPins": throw.get("alreadyDownPins"),
                    "capturedAt": throw.get("capturedAt"),
                    "manual": bool(throw.get("manual")),
                    "manualCorrection": bool(throw.get("manualCorrection")),
                    "lowConfidence": bool(throw.get("lowConfidence")),
                    "ballSpeedKmh": throw.get("ballSpeedKmh"),
                    "playerIndex": assignment.player_index if assignment is not None else None,
                    "commentaryContext": contexts[index] if contexts and index < len(contexts) else None,
                }
            )
        return rows

    def _fallen_pins_for_throw(
        self,
        board: ScoreboardResult,
        throw_log: list[dict[str, Any]],
        player_index: int,
        frame: int,
        throw_in_frame: int,
    ) -> set[int] | None:
        for index, assignment in enumerate(board.assignments):
            if index >= len(throw_log):
                break
            if (
                assignment.player_index == player_index
                and assignment.frame == frame
                and assignment.throw_in_frame == throw_in_frame
            ):
                fallen = throw_log[index].get("fallenPins")
                if fallen is None:
                    return None
                return {pin for pin in fallen if 1 <= pin <= 10}
        return set()

    def _already_down_pins_for_next_throw(self, board: ScoreboardResult, throw_log: list[dict[str, Any]]) -> set[int] | None:
        """Pins already down on the *same physical rack* before the next throw.

        The companion reports all pins currently down after a delivery. For a second ball, that
        includes pins knocked down by the first ball of the same player/frame. Bowling resets the
        rack on a new frame, on strikes, and on 10th-frame bonus balls after a spare/strike, so only
        same-rack prior throws should be subtracted.
        """
        player_index = board.current_player_index
        frame = board.current_frame
        throw_in_frame = board.current_throw
        if throw_in_frame <= 1 or not board.players:
            return set()

        player = board.players[player_index]
        frames = player.get("frames", [])
        if frame - 1 >= len(frames):
            return set()
        frame_throws = frames[frame - 1].get("throws", [])

        if frame < 10:
            return self._fallen_pins_for_throw(board, throw_log, player_index, frame, 1) if throw_in_frame == 2 else set()

        if throw_in_frame == 2:
            first = frame_throws[0] if len(frame_throws) >= 1 else 0
            return set() if first >= 10 else self._fallen_pins_for_throw(board, throw_log, player_index, frame, 1)

        if throw_in_frame == 3:
            first = frame_throws[0] if len(frame_throws) >= 1 else 0
            second = frame_throws[1] if len(frame_throws) >= 2 else 0
            # First strike: second ball starts a fresh rack. If it was not a strike, the third ball
            # continues that rack. Otherwise the rack resets again.
            if first >= 10:
                return set() if second >= 10 else self._fallen_pins_for_throw(board, throw_log, player_index, frame, 2)
            # First two balls made a spare: bonus ball gets a fresh rack.
            return set()

        return set()

    def _normalize_observed_throw(
        self,
        metrics: dict[str, Any],
        board_before: ScoreboardResult,
        normalized_log_before: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Convert companion-observed fallen pins into newly knocked pins for scoring."""
        observed_source = metrics.get("observedFallenPins") if "observedFallenPins" in metrics else metrics.get("fallenPins")
        if observed_source is None:
            metrics["observedFallenPins"] = None
            metrics["alreadyDownPins"] = None
            return metrics
        observed = sorted({pin for pin in observed_source if 1 <= pin <= 10})
        metrics["observedFallenPins"] = observed
        metrics["observedPinsKnockedDown"] = metrics.get("pinsKnockedDown")
        if not observed:
            metrics["alreadyDownPins"] = []
            return metrics

        already_down = self._already_down_pins_for_next_throw(board_before, normalized_log_before)
        if already_down is None:
            # A count-only/manual prior throw does not justify inventing an empty rack.
            metrics["alreadyDownPins"] = None
            metrics["fallenPins"] = None
            return metrics
        actual = sorted(set(observed) - already_down)
        metrics["fallenPins"] = actual
        metrics["pinsKnockedDown"] = len(actual)
        # Expose the complete pre-delivery rack state. The UI uses this to render and lock every
        # pin that was already down, not merely the subset redundantly observed by the companion.
        metrics["alreadyDownPins"] = sorted(already_down)
        return metrics

    def _normalized_throw_log(self) -> list[dict[str, Any]]:
        """Replay raw companion observations into a normalized log of newly knocked pins.

        This keeps later throws correct even after an earlier false throw is deleted or edited.
        """
        normalized: list[dict[str, Any]] = []
        for raw in self.throw_log:
            entry = dict(raw)
            board_before = compute_scoreboard(
                [throw.get("pinsKnockedDown") for throw in normalized],
                self.player_count,
                self.player_names,
            )
            if entry.get("manual") or entry.get("manualCorrection") or (
                entry.get("observedFallenPins") is None and entry.get("fallenPins") is None
            ):
                if entry.get("observedFallenPins") is not None or entry.get("fallenPins") is not None:
                    prior_rack = self._already_down_pins_for_next_throw(board_before, normalized)
                    entry["alreadyDownPins"] = sorted(prior_rack) if prior_rack is not None else None
                normalized.append(entry)
                continue
            normalized.append(self._normalize_observed_throw(entry, board_before, normalized))
        return normalized

    def snapshot(self) -> TrackingSessionRead:
        normalized_log = self._normalized_throw_log()
        board = compute_scoreboard(
            [throw.get("pinsKnockedDown") for throw in normalized_log],
            self.player_count,
            self.player_names,
        )
        self._inject_fallen_pins(board, normalized_log)
        current_index = board.current_player_index
        current_name = board.players[current_index]["name"] if board.players else None
        contexts = build_live_commentary_context(normalized_log, self.player_count, self.player_names, self.revision)
        scoreboard_model = TrackingScoreboard.model_validate(
            {
                "playerCount": self.player_count,
                "players": board.players,
                "throwCount": len(self.throw_log),
                "throws": self._logged_throws(board, normalized_log, contexts),
                "isFinished": board.is_finished,
                "revision": self.revision,
                "commentaryContext": contexts[-1] if contexts else None,
            }
        )
        return TrackingSessionRead(
            sessionId=self.session_id,
            pairingToken=self.pairing_token,
            createdAt=self.created_at,
            playerNames=[player["name"] for player in board.players],
            playerCount=self.player_count,
            currentPlayer=current_name,
            currentPlayerIndex=current_index,
            currentFrame=board.current_frame,
            currentThrow=board.current_throw,
            companionConnected=bool(self.companion_clients),
            liveClientCount=len(self.live_clients),
            scoreboard=scoreboard_model,
            location=self.location,
            revision=self.revision,
        )

    def companion_snapshot(self) -> TrackingCompanionSessionRead:
        return TrackingCompanionSessionRead(
            **self.snapshot().model_dump(by_alias=True),
            companionToken=self.companion_token,
        )

    def rotate_companion_token(self) -> None:
        self.companion_token = secrets.token_urlsafe(32)
        self.touch()


sessions: dict[str, LiveSession] = {}
sessions_lock = asyncio.Lock()


def _new_pairing_token() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def _remove_expired_sessions_locked() -> None:
    now = datetime.now(timezone.utc)
    for session_id, session in list(sessions.items()):
        if session.is_expired(now):
            del sessions[session_id]


def _unique_pairing_token_locked() -> str:
    active_tokens = {session.pairing_token for session in sessions.values()}
    while True:
        token = _new_pairing_token()
        if token not in active_tokens:
            return token


def _new_event(event_type: str, payload: dict[str, Any]) -> LiveEvent:
    return LiveEvent(
        eventId=secrets.token_urlsafe(10),
        type=event_type,
        payload=payload,
        createdAt=datetime.now(timezone.utc),
    )


async def _get_session(session_id: str) -> LiveSession:
    async with sessions_lock:
        _remove_expired_sessions_locked()
        session = sessions.get(session_id)
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Live-Session nicht gefunden.")
    return session


async def _ensure_session(session_id: str, payload: TrackingSessionCreate | None = None) -> LiveSession:
    async with sessions_lock:
        _remove_expired_sessions_locked()
        session = sessions.get(session_id)
        if session is not None:
            return session

        session = LiveSession(session_id, _unique_pairing_token_locked(), payload or TrackingSessionCreate())
        sessions[session_id] = session
        return session


async def _create_session(payload: TrackingSessionCreate) -> LiveSession:
    async with sessions_lock:
        _remove_expired_sessions_locked()
        if payload.session_id is not None:
            if payload.session_id in sessions:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Live-Session-ID ist bereits vergeben.")
            session_id = payload.session_id
        else:
            session_id = secrets.token_urlsafe(8)
            while session_id in sessions:
                session_id = secrets.token_urlsafe(8)

        session = LiveSession(session_id, _unique_pairing_token_locked(), payload)
        sessions[session_id] = session
        return session


async def _resolve_pairing_token(pairing_token: str) -> LiveSession:
    async with sessions_lock:
        _remove_expired_sessions_locked()
        session = next((candidate for candidate in sessions.values() if candidate.pairing_token == pairing_token), None)
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Pairing-Code nicht gefunden.")
    return session


def _require_companion_token(session: LiveSession, companion_token: str | None) -> None:
    if companion_token is None or not secrets.compare_digest(companion_token, session.companion_token):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Companion-Berechtigung ist ungültig oder abgelaufen.")


async def _replace_companion_lease(session: LiveSession) -> None:
    session.rotate_companion_token()
    for older_companion in list(session.companion_clients):
        session.companion_clients.discard(older_companion)
        try:
            await older_companion.close(4001, "Companion lease replaced")
        except (WebSocketDisconnect, RuntimeError):
            pass


async def _append_and_broadcast(session: LiveSession, event: LiveEvent) -> None:
    if event.revision != session.revision:
        event = event.model_copy(update={"revision": session.revision})
    session.events.append(event)
    del session.events[:-MAX_EVENT_HISTORY]

    event_payload = event.model_dump(mode="json", by_alias=True)
    stale_clients: list[WebSocket] = []
    for websocket in session.live_clients:
        try:
            await websocket.send_json(event_payload)
        except (WebSocketDisconnect, RuntimeError):
            stale_clients.append(websocket)

    for websocket in stale_clients:
        session.live_clients.discard(websocket)
        session.calibration_frames.pop(websocket, None)


def _speed_from_trajectory(observation: ThrowObservation) -> float | None:
    if observation.ball_speed_kmh is not None:
        return round(observation.ball_speed_kmh, 2)
    if len(observation.trajectory) < 2:
        return None

    first = observation.trajectory[0]
    last = observation.trajectory[-1]
    elapsed_seconds = (last.timestamp_ms - first.timestamp_ms) / 1000
    if elapsed_seconds <= 0:
        return None

    return round(((last.distance_m - first.distance_m) / elapsed_seconds) * 3.6, 2)


def _analysis_metrics(session: LiveSession, observation: ThrowObservation) -> dict[str, Any]:
    """Everything the camera measured about a throw — but NOT whose turn it is.

    Player / frame / throw-in-frame are assigned later by the scoring engine, which is the
    only thing that knows the game state. This keeps the stored throw log replayable.
    """
    trajectory = observation.trajectory
    impact_board = observation.impact_board
    if impact_board is None and trajectory:
        impact_board = trajectory[-1].board

    confidence_values = [
        value
        for value in [observation.confidence, observation.tracking_confidence, observation.calibration_confidence]
        if value is not None
    ]
    confidence = round(sum(confidence_values) / len(confidence_values), 3) if confidence_values else None

    # Hook size: trust the companion's reconstructed value, else derive from raw samples.
    curve_boards = observation.curve_deviation_boards
    if curve_boards is None and len(trajectory) >= 2:
        curve_boards = abs(trajectory[-1].board - trajectory[0].board)

    return {
        "sessionId": session.session_id,
        "clientEventId": observation.client_event_id,
        "capturedAt": observation.captured_at.isoformat(),
        "pinsKnockedDown": observation.pins_knocked_down,
        "fallenPins": (
            sorted({pin for pin in observation.fallen_pins if 1 <= pin <= 10})
            if observation.fallen_pins is not None else None
        ),
        "ballSpeedKmh": _speed_from_trajectory(observation),
        "impactBoard": round(impact_board, 2) if impact_board is not None else None,
        "launchBoard": observation.launch_board if observation.launch_board is not None else (trajectory[0].board if trajectory else None),
        "breakpointBoard": observation.breakpoint_board,
        "entryAngleDeg": observation.entry_angle_deg,
        "curveBoards": round(curve_boards, 2) if curve_boards is not None else None,
        "isCurve": observation.is_curve,
        "trackedPoints": observation.tracked_points if observation.tracked_points is not None else len(trajectory),
        "isLikelyRatShot": observation.is_likely_rat_shot,
        "confidence": confidence,
        "lowConfidence": confidence is not None and confidence < 0.7,
        "trajectory": [sample.model_dump(mode="json", by_alias=True) for sample in trajectory],
        # Smoothed reconstruction the UI can draw directly.
        "curve": observation.curve.model_dump(mode="json", by_alias=True) if observation.curve else None,
        "path": [point.model_dump(mode="json", by_alias=True) for point in observation.path],
    }


def _manual_throw(session: LiveSession, pins: int) -> dict[str, Any]:
    """A minimal throw-log entry for an operator-inserted (missed-by-camera) throw. Only the pin
    count drives scoring; no ball metrics exist for a manual entry."""
    return {
        "throwId": session.new_throw_id(),
        "sessionId": session.session_id,
        "clientEventId": None,
        "capturedAt": datetime.now(timezone.utc).isoformat(),
        "pinsKnockedDown": pins,
        "fallenPins": None,
        "observedFallenPins": None,
        "alreadyDownPins": None,
        "manual": True,
    }


async def _ingest_throw(session: LiveSession, observation: ThrowObservation) -> LiveEvent:
    session.touch()
    if observation.client_event_id and observation.client_event_id in session.seen_client_event_ids:
        existing = next(
            (event for event in reversed(session.events) if event.payload.get("clientEventId") == observation.client_event_id),
            None,
        )
        if existing is not None:
            return existing

    if observation.client_event_id:
        session.seen_client_event_ids.add(observation.client_event_id)

    metrics = _analysis_metrics(session, observation)
    metrics["throwId"] = session.new_throw_id()
    session.throw_log.append(metrics)
    session.revision += 1

    # Replay the full log so this throw gets assigned to the right player / frame / ball.
    normalized_log = session._normalized_throw_log()
    board = compute_scoreboard(
        [throw.get("pinsKnockedDown") for throw in normalized_log],
        session.player_count,
        session.player_names,
    )
    metrics = normalized_log[-1] if normalized_log else metrics
    assignment = board.assignments[-1] if board.assignments else None
    if assignment is not None and board.players:
        player_name = board.players[assignment.player_index]["name"]
        frame = assignment.frame
        throw_in_frame = assignment.throw_in_frame
    else:
        player_name, frame, throw_in_frame = "Spieler 1", 1, 1

    contexts = build_live_commentary_context(normalized_log, session.player_count, session.player_names, session.revision)
    payload = {
        **metrics, "player": player_name, "frame": frame, "throw": throw_in_frame,
        "playerIndex": assignment.player_index if assignment is not None else None,
        "commentaryContext": contexts[-1] if contexts else None,
    }
    event = _new_event("throw_analyzed", payload)
    await _append_and_broadcast(session, event)

    if metrics["lowConfidence"]:
        await _append_and_broadcast(session, _new_event("low_confidence_detection", payload))

    await _append_and_broadcast(
        session,
        _new_event("score_updated", {"session": session.snapshot().model_dump(mode="json", by_alias=True)}),
    )
    return event


@router.post("/tracking/sessions", response_model=TrackingCompanionSessionRead, status_code=status.HTTP_201_CREATED)
async def create_tracking_session(payload: TrackingSessionCreate) -> TrackingCompanionSessionRead:
    session = await _create_session(payload)
    event = _new_event("session_created", {"session": session.snapshot().model_dump(mode="json", by_alias=True)})
    await _append_and_broadcast(session, event)
    return session.companion_snapshot()


@router.post("/tracking/sessions/join", response_model=TrackingSessionRead)
async def join_tracking_session(payload: TrackingSessionJoin) -> TrackingSessionRead:
    session = await _resolve_pairing_token(payload.pairing_token)
    return session.snapshot()


@router.post("/tracking/sessions/takeover", response_model=TrackingCompanionSessionRead)
async def takeover_tracking_session(payload: TrackingSessionJoin) -> TrackingCompanionSessionRead:
    session = await _resolve_pairing_token(payload.pairing_token)
    await _replace_companion_lease(session)
    return session.companion_snapshot()


@router.get("/tracking/sessions/{session_id}", response_model=TrackingSessionRead)
async def get_tracking_session(session_id: str) -> TrackingSessionRead:
    session = await _get_session(session_id)
    return session.snapshot()


@router.get("/tracking/sessions/{session_id}/companion", response_model=TrackingCompanionSessionRead)
async def validate_companion_session(
    session_id: str,
    x_companion_token: str | None = Header(default=None),
) -> TrackingCompanionSessionRead:
    session = await _get_session(session_id)
    _require_companion_token(session, x_companion_token)
    return session.companion_snapshot()


@router.post("/tracking/sessions/{session_id}/join-companion")
async def join_companion(session_id: str) -> dict[str, bool]:
    session = await _get_session(session_id)
    return {"connected": bool(session.companion_clients)}


@router.post("/tracking/sessions/{session_id}/players", response_model=TrackingSessionRead)
async def set_players(session_id: str, payload: TrackingPlayersUpdate) -> TrackingSessionRead:
    session = await _get_session(session_id)
    session.touch()
    session.player_count = payload.player_count
    if payload.player_names:
        # Preserve roster positions: an empty name at index N should fall back to "Spieler N",
        # not shift later players left.
        session.player_names = [name.strip() for name in payload.player_names[: payload.player_count]]
    session.revision += 1
    # The score table is rebuilt from the throw log on snapshot(), so just rebroadcast it.
    await _append_and_broadcast(
        session,
        _new_event("score_updated", {"session": session.snapshot().model_dump(mode="json", by_alias=True)}),
    )
    return session.snapshot()


@router.post("/tracking/sessions/{session_id}/reset", response_model=TrackingSessionRead)
async def reset_tracking_session(session_id: str) -> TrackingSessionRead:
    """Start a new game on an existing session: clear the throw log, keep the roster."""
    session = await _get_session(session_id)
    session.reset()
    await _append_and_broadcast(session, _new_event("session_reset", {"sessionId": session.session_id}))
    await _append_and_broadcast(
        session,
        _new_event("score_updated", {"session": session.snapshot().model_dump(mode="json", by_alias=True)}),
    )
    return session.snapshot()


@router.post("/tracking/sessions/{session_id}/throws", response_model=LiveEvent, status_code=status.HTTP_202_ACCEPTED)
async def ingest_throw(
    session_id: str,
    observation: ThrowObservation,
    x_companion_token: str | None = Header(default=None),
) -> LiveEvent:
    session = await _get_session(session_id)
    _require_companion_token(session, x_companion_token)
    return await _ingest_throw(session, observation)


@router.post("/tracking/sessions/{session_id}/throws/correct", response_model=TrackingSessionRead)
async def correct_throw(session_id: str, payload: ThrowCorrection) -> TrackingSessionRead:
    """Fix the ordered throw log by hand when the camera missed or mis-scored a throw.

    - ``insert_at_end`` registers a throw the camera missed right now (advances the turn normally).
    - ``insert_before_last`` adds a missed throw just before the latest one, which shifts the latest
      (and everything after) to the right player/frame — for when a later throw already misaligned.
    - ``edit_last`` corrects the pin count of the most recent throw.
    - ``delete_last`` removes a false/duplicate detection.
    - ``delete_at`` removes a specific false detection from the replay log.
    - ``edit_at_pattern`` overrides the exact pin pattern of a specific throw.
    Everything downstream (player/frame/ball, score) is re-derived from the log automatically.
    """
    session = await _get_session(session_id)
    session.touch()
    log = session.throw_log
    changed = False
    if payload.action == "delete_last":
        if log:
            log.pop()
            changed = True
    elif payload.action == "delete_at":
        if payload.throw_index is None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="throwIndex fehlt.")
        if payload.throw_index >= len(log):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Wurf nicht gefunden.")
        log.pop(payload.throw_index)
        changed = True
    elif payload.action == "edit_at_pattern":
        if payload.throw_index is None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="throwIndex fehlt.")
        if payload.throw_index >= len(log):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Wurf nicht gefunden.")
        if payload.fallen_pins is None:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                                detail="edit_at_pattern benötigt ausdrücklich fallenPins (auch [] ist gültig).")
        pattern = payload.fallen_pins
        log[payload.throw_index] = {
            **log[payload.throw_index],
            "pinsKnockedDown": len(pattern),
            "fallenPins": pattern,
            "observedFallenPins": [],
            "alreadyDownPins": [],
            "manualCorrection": True,
        }
        changed = True
    elif payload.action == "edit_last":
        if log and payload.pins_knocked_down is not None:
            log[-1] = {
                **log[-1],
                "pinsKnockedDown": payload.pins_knocked_down,
                "fallenPins": None,
                "observedFallenPins": None,
                "alreadyDownPins": None,
                "manualCorrection": True,
            }
            changed = True
    elif payload.action == "insert_before_last":
        if payload.pins_knocked_down is None:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Für das Einfügen ist eine bekannte Pinzahl erforderlich.")
        log.insert(max(0, len(log) - 1), _manual_throw(session, payload.pins_knocked_down))
        changed = True
    elif payload.action == "insert_at_end":
        if payload.pins_knocked_down is None:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Für das Einfügen ist eine bekannte Pinzahl erforderlich.")
        log.append(_manual_throw(session, payload.pins_knocked_down))
        changed = True

    if changed:
        session.revision += 1

    await _append_and_broadcast(
        session,
        _new_event("throw_corrected", {"action": payload.action, "throwIndex": payload.throw_index, "throwCount": len(log)}),
    )
    await _append_and_broadcast(
        session,
        _new_event("score_updated", {"session": session.snapshot().model_dump(mode="json", by_alias=True)}),
    )
    return session.snapshot()


@router.post("/tracking/mock-throws", response_model=LiveEvent, status_code=status.HTTP_202_ACCEPTED)
async def ingest_mock_throw(observation: ThrowObservation) -> LiveEvent:
    session = await _ensure_session(observation.session_id or DEFAULT_LIVE_SESSION_ID)
    return await _ingest_throw(session, observation)


@router.get("/tracking/sessions/{session_id}/events", response_model=list[LiveEvent])
async def list_events(session_id: str) -> list[LiveEvent]:
    session = await _get_session(session_id)
    return session.events


@router.websocket("/tracking/sessions/{session_id}/ws")
async def tracking_websocket(websocket: WebSocket, session_id: str) -> None:
    await websocket.accept()
    try:
        session = await _get_session(session_id)
    except HTTPException:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Live session not found")
        return
    session.touch()
    session.live_clients.add(websocket)
    try:
        snapshot_event = _new_event(
                "session_snapshot",
                {
                    "session": session.snapshot().model_dump(mode="json", by_alias=True),
                    "events": [event.model_dump(mode="json", by_alias=True) for event in session.events],
                },
            ).model_copy(update={"revision": session.revision})
        await websocket.send_json(snapshot_event.model_dump(mode="json", by_alias=True))
        await _append_and_broadcast(session, _new_event("live_client_connected", {"liveClientCount": len(session.live_clients)}))
        while True:
            raw_message = await websocket.receive_text()
            await _handle_browser_calibration_message(session, websocket, raw_message)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        session.live_clients.discard(websocket)
        session.calibration_frames.pop(websocket, None)
        for request_id, request in list(session.calibration_requests.items()):
            if request.requester is websocket:
                session.calibration_requests.pop(request_id, None)
        await _append_and_broadcast(session, _new_event("live_client_disconnected", {"liveClientCount": len(session.live_clients)}))


def _lane_envelope(message_type: str, session_id: str, request_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "protocolVersion": CALIBRATION_PROTOCOL_VERSION,
        "type": message_type,
        "sessionId": session_id,
        "requestId": request_id,
        "payload": payload,
    }


def _parse_lane_message(raw_message: str, session_id: str) -> dict[str, Any]:
    if len(raw_message) > MAX_CALIBRATION_MESSAGE_CHARS:
        raise ValueError("Kalibrierungsnachricht ist zu groß.")
    try:
        message = json.loads(raw_message)
    except json.JSONDecodeError as exc:
        raise ValueError("Ungültiges JSON.") from exc
    if not isinstance(message, dict):
        raise ValueError("Nachricht muss ein Objekt sein.")
    if message.get("protocolVersion") != CALIBRATION_PROTOCOL_VERSION:
        raise ValueError("Nicht unterstützte Protokollversion.")
    if message.get("sessionId") != session_id:
        raise ValueError("Session stimmt nicht mit dem WebSocket-Pfad überein.")
    request_id = message.get("requestId")
    if not isinstance(request_id, str) or not request_id or len(request_id) > 128:
        raise ValueError("requestId fehlt oder ist ungültig.")
    if not isinstance(message.get("payload"), dict):
        raise ValueError("payload muss ein Objekt sein.")
    return message


def _validate_corners(corners: Any) -> None:
    if not isinstance(corners, dict) or set(corners) != {"topLeft", "topRight", "bottomRight", "bottomLeft"}:
        raise ValueError("Vier benannte Eckpunkte sind erforderlich.")
    for point in corners.values():
        _validate_lane_point(point)


def _is_normalized(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 1


def _validate_lane_point(point: Any) -> None:
    if not isinstance(point, dict) or set(point) != {"x", "y"} or not all(map(_is_normalized, point.values())):
        raise ValueError("Jeder Bahnpunkt benötigt x und y zwischen 0 und 1.")


def _validate_browser_lane_message(message: dict[str, Any]) -> None:
    message_type = message.get("type")
    payload = message["payload"]
    if message_type == "lane.screenshot.request":
        if payload:
            raise ValueError("Screenshot-Anfrage erwartet ein leeres payload.")
        return
    if message_type in {"lane.quad.apply", "lane.tele.apply"}:
        if not isinstance(payload.get("screenshotId"), str) or not payload["screenshotId"]:
            raise ValueError("screenshotId fehlt.")
        _validate_corners(payload.get("corners"))
        if message_type == "lane.tele.apply":
            line = payload.get("wideNear")
            if not isinstance(line, list) or len(line) != 2:
                raise ValueError("Die gemeinsame Querlinie benötigt zwei Main-Bahnpunkte.")
            for point in line:
                _validate_lane_point(point)
            if line[0]["x"] >= line[1]["x"]:
                raise ValueError("Die Main-Querlinie muss von links nach rechts markiert sein.")
            # Tele's narrow lane area is checked in native pixels by TeleBallGeometry.
            return
        points = [payload["corners"][name] for name in ("topLeft", "topRight", "bottomRight", "bottomLeft")]
        tl, tr, br, bl = points
        if tl["x"] >= tr["x"] or bl["x"] >= br["x"] or tl["y"] >= bl["y"] or tr["y"] >= br["y"]:
            raise ValueError("Reihenfolge der Bahnecken ist ungültig.")
        twice_area = 0.0
        for i, a in enumerate(points):
            b, c = points[(i + 1) % 4], points[(i + 2) % 4]
            if (b["x"] - a["x"]) * (c["y"] - b["y"]) <= (b["y"] - a["y"]) * (c["x"] - b["x"]):
                raise ValueError("Bahnecken bilden keine konvexe Fläche.")
            twice_area += a["x"] * b["y"] - a["y"] * b["x"]
        if twice_area <= 0.01:
            raise ValueError("Bahnfläche ist zu klein.")
        return
    if message_type == "companion.command":
        command = payload.get("command")
        if command not in COMPANION_COMMANDS:
            raise ValueError("Unbekannter Companion-Befehl.")
        allowed_keys = {"command", "zoom"} if command == "set-zoom" else {"command"}
        if set(payload) - allowed_keys:
            raise ValueError("Companion-Befehl enthält unerlaubte Felder.")
        if command == "set-zoom":
            zoom = payload.get("zoom")
            if not isinstance(zoom, (int, float)) or isinstance(zoom, bool) or not 0 <= zoom <= 1:
                raise ValueError("Zoom muss zwischen 0 und 1 liegen.")
        return
    raise ValueError("Diese Nachrichtenrichtung ist für Browser nicht erlaubt.")


def _validate_companion_lane_message(message: dict[str, Any]) -> None:
    message_type = message.get("type")
    payload = message["payload"]
    if message_type == "lane.screenshot":
        if not isinstance(payload.get("screenshotId"), str) or not payload["screenshotId"]:
            raise ValueError("screenshotId fehlt.")
        _validate_calibration_image(payload.get("image"), MAX_CALIBRATION_JPEG_BYTES)
        if not isinstance(payload.get("reason"), str) or not payload["reason"]:
            raise ValueError("Screenshot-Grund fehlt.")
        if not isinstance(payload.get("capturedAt"), str) or not payload["capturedAt"]:
            raise ValueError("Aufnahmezeit fehlt.")
        if payload.get("corners") is not None:
            _validate_corners(payload["corners"])
        dual = payload.get("dual")
        if dual is not None:
            if not isinstance(dual, dict) or not isinstance(dual.get("teleBallCalibrated"), bool):
                raise ValueError("Dual-Rear-Kalibrierungsstatus ist ungültig.")
            if dual.get("teleImage") is not None:
                _validate_calibration_image(dual["teleImage"], MAX_CALIBRATION_TELE_JPEG_BYTES)
            window = dual.get("wideWindow")
            if window is not None and (
                not isinstance(window, list) or len(window) != 4 or not all(map(_is_normalized, window))
                or window[0] >= window[2] or window[1] >= window[3] or payload.get("corners") is None
            ):
                raise ValueError("Main-Bildausschnitt für die Querlinie ist ungültig.")
        _validate_lane_debug(payload.get("debug"))
        return
    if message_type in {"lane.quad.applied", "lane.tele.applied"}:
        if not isinstance(payload.get("screenshotId"), str) or not payload["screenshotId"]:
            raise ValueError("screenshotId fehlt.")
        return
    if message_type == "lane.error":
        if not isinstance(payload.get("message"), str) or not payload["message"]:
            raise ValueError("Fehlermeldung fehlt.")
        return
    if message_type == "companion.status":
        required = {"batteryPercent", "charging", "dimmed", "zoom", "laneLocked", "pinsMarked", "ready"}
        if set(payload) != required:
            raise ValueError("Companion-Status ist unvollständig.")
        battery = payload.get("batteryPercent")
        if battery is not None and (not isinstance(battery, int) or isinstance(battery, bool) or not 0 <= battery <= 100):
            raise ValueError("Akkustand ist ungültig.")
        zoom = payload.get("zoom")
        if not isinstance(zoom, (int, float)) or isinstance(zoom, bool) or not 0 <= zoom <= 1:
            raise ValueError("Zoom ist ungültig.")
        if any(not isinstance(payload.get(key), bool) for key in ("charging", "dimmed", "laneLocked", "pinsMarked", "ready")):
            raise ValueError("Companion-Status ist ungültig.")
        return
    if message_type in {"companion.command.applied", "companion.command.rejected"}:
        if payload.get("command") not in COMPANION_COMMANDS:
            raise ValueError("Companion-Antwort enthält einen unbekannten Befehl.")
        if message_type == "companion.command.rejected" and (not isinstance(payload.get("message"), str) or not payload["message"]):
            raise ValueError("Ablehnungsgrund fehlt.")
        return
    raise ValueError("Diese Nachrichtenrichtung ist für Companion nicht erlaubt.")


def _validate_calibration_image(image: Any, max_bytes: int) -> None:
    if not isinstance(image, dict) or image.get("mimeType") != "image/jpeg":
        raise ValueError("Nur JPEG-Screenshots werden akzeptiert.")
    if any(type(image.get(key)) is not int or image[key] <= 0 for key in ("width", "height")):
        raise ValueError("Bildabmessungen sind ungültig.")
    if image["width"] > MAX_CALIBRATION_IMAGE_EDGE or image["height"] > MAX_CALIBRATION_IMAGE_EDGE or image["width"] * image["height"] > MAX_CALIBRATION_IMAGE_PIXELS:
        raise ValueError("Bildabmessungen überschreiten das erlaubte Limit.")
    encoded = image.get("jpegBase64")
    if not isinstance(encoded, str) or not encoded or len(encoded) > ((max_bytes + 2) // 3) * 4:
        raise ValueError("Screenshot fehlt oder ist zu groß.")
    try:
        decoded_size = len(base64.b64decode(encoded, validate=True))
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Screenshot enthält ungültiges Base64.") from exc
    if decoded_size > max_bytes:
        raise ValueError("Screenshot ist zu groß.")


def _validate_lane_debug(debug: Any) -> None:
    if debug is None:
        return
    if not isinstance(debug, dict):
        raise ValueError("Debug-Metadaten sind ungültig.")
    pin_deck = debug.get("pinDeck")
    if pin_deck is not None:
        if not isinstance(pin_deck, dict) or pin_deck.get("mimeType") != "image/jpeg":
            raise ValueError("Pin-Deck muss ein JPEG sein.")
        if any(not isinstance(pin_deck.get(key), int) or pin_deck[key] <= 0 for key in ("width", "height")):
            raise ValueError("Pin-Deck-Abmessungen sind ungültig.")
        if pin_deck["width"] > 1024 or pin_deck["height"] > 1024 or pin_deck["width"] * pin_deck["height"] > 1_000_000:
            raise ValueError("Pin-Deck-Abmessungen überschreiten das erlaubte Limit.")
        encoded_deck = pin_deck.get("jpegBase64")
        if not isinstance(encoded_deck, str) or len(encoded_deck) > ((MAX_CALIBRATION_PIN_DECK_JPEG_BYTES + 2) // 3) * 4:
            raise ValueError("Pin-Deck ist zu groß.")
        try:
            if len(base64.b64decode(encoded_deck, validate=True)) > MAX_CALIBRATION_PIN_DECK_JPEG_BYTES:
                raise ValueError("Pin-Deck ist zu groß.")
        except (binascii.Error, ValueError) as exc:
            raise ValueError("Pin-Deck enthält ungültiges Base64.") from exc
        line = pin_deck.get("laneEndLine")
        if line is not None and (not isinstance(line, list) or len(line) != 4 or any(not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 <= value <= 1 for value in line)):
            raise ValueError("Linie im Pin-Deck ist ungültig.")
    pin_status = debug.get("pinStatus")
    if pin_status is not None:
        if not isinstance(pin_status, dict):
            raise ValueError("Pin-Status ist ungültig.")
        for key in ("standing", "total", "down"):
            if not isinstance(pin_status.get(key), int) or not 0 <= pin_status[key] <= 10:
                raise ValueError("Pin-Zähler ist ungültig.")
        if pin_status["standing"] > pin_status["total"] or pin_status["down"] != pin_status["total"] - pin_status["standing"]:
            raise ValueError("Pin-Zähler sind nicht konsistent.")
        for key in ("referenceAvailable", "pinCountingArmed", "deckSettled", "autoReferenceReady"):
            if not isinstance(pin_status.get(key), bool):
                raise ValueError("Pin-Status ist ungültig.")
        if not isinstance(pin_status.get("autoReferenceStatus"), str) or len(pin_status["autoReferenceStatus"]) > 160:
            raise ValueError("Auto-Referenzstatus ist ungültig.")


async def _send_lane_error(websocket: WebSocket, session_id: str, request_id: str, message: str) -> None:
    await websocket.send_json(_lane_envelope("lane.error", session_id, request_id or "invalid", {"message": message}))


async def _relay_ephemeral(clients: set[WebSocket], message: dict[str, Any]) -> None:
    stale_clients: list[WebSocket] = []
    for client in clients.copy():
        try:
            await client.send_json(message)
        except (WebSocketDisconnect, RuntimeError):
            stale_clients.append(client)
    for client in stale_clients:
        clients.discard(client)


async def _cleanup_calibration_requests(session: LiveSession) -> None:
    cutoff = datetime.now(timezone.utc) - CALIBRATION_REQUEST_TTL
    expired = [
        (request_id, request)
        for request_id, request in session.calibration_requests.items()
        if request.created_at <= cutoff
    ]
    for request_id, request in expired:
        session.calibration_requests.pop(request_id, None)
        await _relay_ephemeral(
            {request.requester},
            _lane_envelope("lane.error", session.session_id, request_id, {"message": "Kalibrierungsanfrage ist abgelaufen."}),
        )


async def _remove_companion_requests(session: LiveSession, companion: WebSocket) -> None:
    for browser, (owner, _) in list(session.calibration_frames.items()):
        if owner is companion:
            session.calibration_frames.pop(browser)
    tied_requests = [
        (request_id, request)
        for request_id, request in session.calibration_requests.items()
        if request.companion is companion
    ]
    for request_id, request in tied_requests:
        session.calibration_requests.pop(request_id, None)
        await _relay_ephemeral(
            {request.requester},
            _lane_envelope("lane.error", session.session_id, request_id, {"message": "Companion ist nicht verbunden."}),
        )


async def _handle_browser_calibration_message(session: LiveSession, websocket: WebSocket, raw_message: str) -> None:
    request_id = "invalid"
    try:
        message = _parse_lane_message(raw_message, session.session_id)
        request_id = message["requestId"]
        _validate_browser_lane_message(message)
        await _cleanup_calibration_requests(session)
        companion = next(iter(session.companion_clients), None)
        if companion is None:
            raise ValueError("Companion ist nicht verbunden.")
        if request_id in session.calibration_requests:
            raise ValueError("requestId ist bereits in Verwendung.")
        kind = message["type"]
        screenshot_id = message["payload"].get("screenshotId")
        if kind in {"lane.quad.apply", "lane.tele.apply"} and session.calibration_frames.get(websocket) != (companion, screenshot_id):
            raise ValueError("Kamerabild ist nicht mehr aktuell. Bitte neu anfordern.")
        if kind == "lane.screenshot.request":
            for old_id, old in list(session.calibration_requests.items()):
                if old.requester is websocket and old.kind != "companion.command":
                    session.calibration_requests.pop(old_id)
        if len(session.calibration_requests) >= MAX_CALIBRATION_REQUESTS:
            raise ValueError("Zu viele offene Kalibrierungsanfragen.")
        if kind != "companion.command":
            session.calibration_frames.pop(websocket, None)
        session.calibration_requests[request_id] = CalibrationRequest(
            requester=websocket,
            companion=companion,
            created_at=datetime.now(timezone.utc),
            kind=kind,
            screenshot_id=screenshot_id,
        )
        await _relay_ephemeral({companion}, message)
    except ValueError as exc:
        await _send_lane_error(websocket, session.session_id, request_id, str(exc))


@router.websocket("/tracking/sessions/{session_id}/companion-ws")
async def companion_tracking_websocket(websocket: WebSocket, session_id: str) -> None:
    await websocket.accept()
    try:
        session = await _get_session(session_id)
    except HTTPException:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Live session not found")
        return
    companion_token = websocket.headers.get("x-companion-token")
    if companion_token is None or not secrets.compare_digest(companion_token, session.companion_token):
        await websocket.close(code=4003, reason="Companion lease invalid")
        return
    session.touch()
    was_disconnected = not session.companion_clients
    session.companion_replacement_in_progress = bool(session.companion_clients)
    for older_companion in list(session.companion_clients):
        session.companion_clients.discard(older_companion)
        try:
            await older_companion.close(4001, "Companion lease replaced")
        except (WebSocketDisconnect, RuntimeError):
            pass
    session.companion_clients.add(websocket)
    session.companion_replacement_in_progress = False
    if was_disconnected:
        await _append_and_broadcast(session, _new_event("companion_connected", {"sessionId": session.session_id}))
    try:
        while True:
            raw_message = await websocket.receive_text()
            if websocket not in session.companion_clients:
                break
            request_id = "invalid"
            try:
                message = _parse_lane_message(raw_message, session.session_id)
                request_id = message["requestId"]
                _validate_companion_lane_message(message)
                await _cleanup_calibration_requests(session)
                if message["type"] == "companion.status":
                    await _relay_ephemeral(session.live_clients, message)
                    continue
                request = session.calibration_requests.get(request_id)
                target = request.requester if request is not None and request.companion is websocket else None
                if target is None or request is None:
                    continue
                if message["type"] == "lane.screenshot":
                    if request.kind != "lane.screenshot.request" and not request.applied:
                        continue
                    session.calibration_frames[target] = (websocket, message["payload"]["screenshotId"])
                elif message["type"] in {"lane.quad.applied", "lane.tele.applied"}:
                    expected_ack = {"lane.quad.apply": "lane.quad.applied", "lane.tele.apply": "lane.tele.applied"}.get(request.kind)
                    if message["type"] != expected_ack or request.screenshot_id != message["payload"]["screenshotId"]:
                        continue
                    request.applied = True
                elif message["type"] != "lane.error" and request.kind != "companion.command":
                    continue
                if message["type"] in {"lane.screenshot", "lane.error", "companion.command.applied", "companion.command.rejected"}:
                    session.calibration_requests.pop(request_id, None)
                await _relay_ephemeral({target}, message)
            except ValueError as exc:
                error_message = _lane_envelope("lane.error", session.session_id, request_id, {"message": str(exc)})
                request = session.calibration_requests.get(request_id)
                target = request.requester if request is not None and request.companion is websocket else None
                if target is not None:
                    session.calibration_requests.pop(request_id, None)
                if target is not None:
                    await _relay_ephemeral({target}, error_message)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        session.companion_clients.discard(websocket)
        await _remove_companion_requests(session, websocket)
        if not session.companion_clients and not session.companion_replacement_in_progress:
            await _append_and_broadcast(session, _new_event("companion_disconnected", {"sessionId": session.session_id}))
