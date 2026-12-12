import secrets
import threading
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional, Sequence, Tuple

from app.config import _parse_int_env
from app.models.decision_support import (
    ClarificationPrompt,
    ConversationTurnRecord,
    DecisionIntent,
    DecisionOutcomeStatus,
    SessionContextState,
)


class SessionNotFoundError(KeyError):
    pass


class SessionConflictError(RuntimeError):
    pass


@dataclass(frozen=True)
class SessionStoreConfig:
    max_sessions: int = 128
    max_turns: int = 12
    idle_ttl_seconds: int = 1800
    max_memory_bytes: int = 4 * 1024 * 1024


def load_session_config() -> SessionStoreConfig:
    return SessionStoreConfig(
        max_sessions=_parse_int_env("KESSLER_SESSION_MAX_COUNT", "128", 1),
        max_turns=_parse_int_env("KESSLER_SESSION_MAX_TURNS", "12", 1, 50),
        idle_ttl_seconds=_parse_int_env("KESSLER_SESSION_IDLE_TTL_SECONDS", "1800", 10),
        max_memory_bytes=_parse_int_env("KESSLER_SESSION_MAX_MEMORY_BYTES", "4194304", 65536),
    )


_store_lock = threading.Lock()
_sessions: "OrderedDict[str, SessionContextState]" = OrderedDict()
_session_bytes: Dict[str, int] = {}
_total_bytes: int = 0
_initialized: bool = False


def _estimate_state_bytes(state: SessionContextState) -> int:
    base = 512 + len(state.selected_norad_ids) * 16 + len(state.selected_maneuver_result_ids) * 64
    base += len(state.recent_evidence_chunk_ids) * 48
    for t in state.turns:
        base += len(t.user_query) + len(t.assistant_summary) + 128
    if state.pending_clarification is not None:
        base += len(state.pending_clarification.message) + len(state.pending_clarification.candidates) * 96
    return base


def _purge_expired_locked(now_utc: datetime) -> int:
    global _total_bytes
    expired = [sid for sid, st in _sessions.items() if st.expires_at_utc <= now_utc]
    for sid in expired:
        _sessions.pop(sid, None)
        _total_bytes = max(0, _total_bytes - _session_bytes.pop(sid, 0))
    return len(expired)


def _evict_lru_if_needed_locked(cfg: SessionStoreConfig, incoming_bytes: int, preserve_sid: Optional[str] = None) -> None:
    global _total_bytes
    while _sessions and (
        len(_sessions) > cfg.max_sessions or (_total_bytes + incoming_bytes) > cfg.max_memory_bytes
    ):
        victim_sid = next((k for k in _sessions.keys() if k != preserve_sid), None)
        if victim_sid is None:
            break
        _sessions.pop(victim_sid, None)
        _total_bytes = max(0, _total_bytes - _session_bytes.pop(victim_sid, 0))


def initialize_session_store() -> None:
    global _initialized
    with _store_lock:
        _initialized = True


def shutdown_session_store() -> None:
    global _total_bytes, _initialized
    with _store_lock:
        _sessions.clear()
        _session_bytes.clear()
        _total_bytes = 0
        _initialized = False


def get_session_stats() -> Dict[str, int]:
    with _store_lock:
        _purge_expired_locked(datetime.now(timezone.utc))
        return {
            "active_sessions": len(_sessions),
            "estimated_memory_bytes": _total_bytes,
            "initialized": 1 if _initialized else 0,
        }


def create_or_load_session(
    session_id: Optional[str] = None,
    expected_context_version: Optional[int] = None,
    config_override: Optional[SessionStoreConfig] = None,
) -> Tuple[SessionContextState, bool]:
    cfg = config_override or load_session_config()
    now_utc = datetime.now(timezone.utc)
    with _store_lock:
        _purge_expired_locked(now_utc)
        if session_id is None:
            sid = secrets.token_urlsafe(24)
            while sid in _sessions:
                sid = secrets.token_urlsafe(24)
            state = SessionContextState(
                session_id=sid,
                context_version=1,
                created_at_utc=now_utc,
                updated_at_utc=now_utc,
                expires_at_utc=now_utc + timedelta(seconds=cfg.idle_ttl_seconds),
            )
            est = _estimate_state_bytes(state)
            _sessions[sid] = state
            _session_bytes[sid] = est
            global _total_bytes
            _total_bytes += est
            _evict_lru_if_needed_locked(cfg, 0, preserve_sid=sid)
            return state, True

        state = _sessions.get(session_id)
        if state is None:
            raise SessionNotFoundError(f"Session '{session_id}' was not found or has expired.")
        if expected_context_version is not None and state.context_version != expected_context_version:
            raise SessionConflictError(
                f"Session '{session_id}' version mismatch: expected {expected_context_version}, actual {state.context_version}."
            )
        _sessions.move_to_end(session_id)
        return state, False


def get_session_snapshot(session_id: str) -> SessionContextState:
    now_utc = datetime.now(timezone.utc)
    with _store_lock:
        _purge_expired_locked(now_utc)
        st = _sessions.get(session_id)
        if st is None:
            raise SessionNotFoundError(f"Session '{session_id}' was not found or has expired.")
        return st


def reset_session(
    session_id: str,
    expected_version: Optional[int] = None,
    config_override: Optional[SessionStoreConfig] = None,
) -> SessionContextState:
    global _total_bytes
    cfg = config_override or load_session_config()
    now_utc = datetime.now(timezone.utc)
    with _store_lock:
        _purge_expired_locked(now_utc)
        cur = _sessions.get(session_id)
        if cur is None:
            raise SessionNotFoundError(f"Session '{session_id}' was not found or has expired.")
        if expected_version is not None and cur.context_version != expected_version:
            raise SessionConflictError(
                f"Concurrent reset conflict on session '{session_id}': expected version {expected_version}, actual {cur.context_version}."
            )
        fresh = SessionContextState(
            session_id=cur.session_id,
            context_version=cur.context_version + 1,
            created_at_utc=cur.created_at_utc,
            updated_at_utc=now_utc,
            expires_at_utc=now_utc + timedelta(seconds=cfg.idle_ttl_seconds),
        )
        old_b = _session_bytes.get(session_id, 0)
        new_b = _estimate_state_bytes(fresh)
        _total_bytes = max(0, _total_bytes - old_b) + new_b
        _sessions[session_id] = fresh
        _session_bytes[session_id] = new_b
        _sessions.move_to_end(session_id)
        return fresh


def delete_session(session_id: str) -> bool:
    global _total_bytes
    now_utc = datetime.now(timezone.utc)
    with _store_lock:
        _purge_expired_locked(now_utc)
        cur = _sessions.pop(session_id, None)
        if cur is None:
            raise SessionNotFoundError(f"Session '{session_id}' was not found or has expired.")
        _total_bytes = max(0, _total_bytes - _session_bytes.pop(session_id, 0))
        return True


def commit_session_update(
    session_id: str,
    expected_version: int,
    *,
    user_query: str,
    intent: DecisionIntent,
    outcome_status: DecisionOutcomeStatus,
    assistant_summary: str,
    selected_norad_ids: Optional[Tuple[int, ...]] = None,
    primary_norad_id: Optional[int] = None,
    secondary_norad_id: Optional[int] = None,
    selected_conjunction_event_id: Optional[str] = None,
    dataset_id: Optional[str] = None,
    dataset_metadata_digest: Optional[str] = None,
    evaluation_reference_time_utc: Optional[datetime] = None,
    selected_maneuver_result_ids: Optional[Tuple[str, ...]] = None,
    primary_maneuver_result_id: Optional[str] = None,
    recent_evidence_chunk_ids: Optional[Tuple[str, ...]] = None,
    recent_rag_query: Optional[str] = None,
    pending_clarification: Optional[ClarificationPrompt] = None,
    clear_conjunction: bool = False,
    clear_maneuver: bool = False,
    clear_clarification: bool = True,
    config_override: Optional[SessionStoreConfig] = None,
) -> SessionContextState:
    global _total_bytes
    cfg = config_override or load_session_config()
    now_utc = datetime.now(timezone.utc)
    with _store_lock:
        _purge_expired_locked(now_utc)
        cur = _sessions.get(session_id)
        if cur is None:
            raise SessionNotFoundError(f"Session '{session_id}' was not found or has expired.")
        if cur.context_version != expected_version:
            raise SessionConflictError(
                f"Concurrent update conflict on session '{session_id}': expected version {expected_version}, actual {cur.context_version}."
            )

        new_dataset = dataset_id if dataset_id is not None else cur.dataset_id
        new_digest = dataset_metadata_digest if dataset_metadata_digest is not None else cur.dataset_metadata_digest
        dataset_changed = (
            dataset_id is not None and cur.dataset_id is not None and dataset_id != cur.dataset_id
        ) or (
            dataset_metadata_digest is not None
            and cur.dataset_metadata_digest is not None
            and dataset_metadata_digest != cur.dataset_metadata_digest
        )

        new_norads = selected_norad_ids if selected_norad_ids is not None else cur.selected_norad_ids
        new_prim = primary_norad_id if primary_norad_id is not None else cur.primary_norad_id
        new_sec = secondary_norad_id if secondary_norad_id is not None else cur.secondary_norad_id

        if clear_conjunction or dataset_changed:
            new_conj = selected_conjunction_event_id
        else:
            new_conj = (
                selected_conjunction_event_id
                if selected_conjunction_event_id is not None
                else cur.selected_conjunction_event_id
            )

        if clear_maneuver or dataset_changed:
            new_man_ids = selected_maneuver_result_ids if selected_maneuver_result_ids is not None else ()
            new_man_prim = primary_maneuver_result_id
        else:
            new_man_ids = (
                selected_maneuver_result_ids
                if selected_maneuver_result_ids is not None
                else cur.selected_maneuver_result_ids
            )
            new_man_prim = (
                primary_maneuver_result_id
                if primary_maneuver_result_id is not None
                else cur.primary_maneuver_result_id
            )

        new_eval_ref = (
            evaluation_reference_time_utc
            if evaluation_reference_time_utc is not None
            else (None if dataset_changed else cur.evaluation_reference_time_utc)
        )
        new_ev_ids = (
            recent_evidence_chunk_ids[:8]
            if recent_evidence_chunk_ids is not None
            else cur.recent_evidence_chunk_ids
        )
        new_rag_q = recent_rag_query if recent_rag_query is not None else cur.recent_rag_query
        new_clar = None if (clear_clarification and pending_clarification is None) else pending_clarification

        turn_num = (cur.turns[-1].turn_index + 1) if cur.turns else 1
        new_turn = ConversationTurnRecord(
            turn_index=turn_num,
            timestamp_utc=now_utc,
            user_query=user_query.strip()[:1000],
            intent=intent,
            outcome_status=outcome_status,
            assistant_summary=assistant_summary.strip()[:1000],
            referenced_norad_ids=new_norads[:4],
            conjunction_event_id=new_conj,
            maneuver_result_id=new_man_prim,
        )
        updated_turns = (cur.turns + (new_turn,))[-cfg.max_turns :]

        updated = SessionContextState(
            session_id=cur.session_id,
            context_version=cur.context_version + 1,
            created_at_utc=cur.created_at_utc,
            updated_at_utc=now_utc,
            expires_at_utc=now_utc + timedelta(seconds=cfg.idle_ttl_seconds),
            selected_norad_ids=new_norads,
            primary_norad_id=new_prim,
            secondary_norad_id=new_sec,
            selected_conjunction_event_id=new_conj,
            dataset_id=new_dataset,
            dataset_metadata_digest=new_digest,
            evaluation_reference_time_utc=new_eval_ref,
            selected_maneuver_result_ids=new_man_ids,
            primary_maneuver_result_id=new_man_prim,
            recent_evidence_chunk_ids=new_ev_ids,
            recent_rag_query=new_rag_q,
            pending_clarification=new_clar,
            turns=updated_turns,
        )
        old_b = _session_bytes.get(session_id, 0)
        new_b = _estimate_state_bytes(updated)
        _total_bytes = max(0, _total_bytes - old_b) + new_b
        _sessions[session_id] = updated
        _session_bytes[session_id] = new_b
        _sessions.move_to_end(session_id)
        _evict_lru_if_needed_locked(cfg, 0, preserve_sid=session_id)
        return updated


def format_bounded_history_snippet(state: SessionContextState, max_turns: int = 3) -> str:
    if not state.turns:
        return ""
    recent = state.turns[-max_turns:]
    lines = []
    for t in recent:
        q = t.user_query[:160].replace("\n", " ")
        a = t.assistant_summary[:200].replace("\n", " ")
        lines.append(f"Turn {t.turn_index} [{t.intent.value}]: Q={q} | A={a}")
    return "\n".join(lines)
