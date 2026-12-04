from __future__ import annotations
import getpass
import json
import os
import re
import sys
import threading
import time
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional
from types import SimpleNamespace

_HOOKS_DIR = Path(__file__).resolve().parent.parent
if str(_HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(_HOOKS_DIR))
from _lib import redact as _redact
from _lib import runtime_paths as _runtime_paths
from _lib.filelock import FileLock, FileLockTimeout
from _lib._audit_emit_parts import replay as _streaming

try:
    from _lib.audit_rotation import rotate_if_needed as _shared_rotate_if_needed

    _ROTATION_AVAILABLE = True
except Exception:
    _shared_rotate_if_needed = None
    _ROTATION_AVAILABLE = False
try:
    from _lib import audit_hmac as _audit_hmac

    _HMAC_AVAILABLE = True
except Exception:
    _audit_hmac = None
    _HMAC_AVAILABLE = False
try:
    from _lib import spool_writer as _spool_writer

    _SPOOL_WRITER_AVAILABLE = True
except Exception:
    _spool_writer = None
    _SPOOL_WRITER_AVAILABLE = False

_KNOWN_ACTIONS = {
    "action_required_held",
    "action_required_rejected",
    "action_required_resumed",
    "adequacy_gate_flag",
    "admin_key_lifecycle_event",
    "adversary_review_flagged",
    "advisory_dampened",
    "agent_spawn",
    "anthropic_429_observed",
    "anti_ceo_overhead_block",
    "anti_ceo_overhead_override_used",
    "audit_flush_dropped_count",
    "audit_producer_path_pollution_detected",
    "audit_spool_duplicate_tuple_rejected",
    "audit_spool_intentionally_deleted",
    "audit_spool_partial_line_discarded",
    "audit_spool_stale_recovered",
    "audit_spool_tamper_detected",
    "audit_spool_unexpected_skip",
    "audit_tokens_emitted",
    "audit_tokens_key_dropped",
    "audit_tokens_timeout",
    "bash_canonical_bypass_invoked",
    "bash_input_rewritten",
    "batch_dispatched",
    "benchmark_run",
    "breaker_closed",
    "breaker_opened",
    "budget_bypass_used",
    "budget_exceeded",
    "cache_discipline_alerted",
    "canonical_edit_attempted",
    "canonical_edit_blocked",
    "canonical_edit_completed",
    "capability_rollout_complete",
    "ceo_boot_check_skipped",
    "ceo_boot_emitted",
    "ceo_boot_persona_coverage_score",
    "ceo_boot_task_candidate_emitted",
    "ceremony_lint_unlock_used",
    "chain_reset_marker",
    "claim_emitted",
    "codex-reply",
    "codex_egress_redacted",
    "codex_invoke_dispatched",
    "codex_review_disabled",
    "codex_review_invoked",
    "codex_review_verdict",
    "codex_tool_recorded",
    "codex_turn_ended",
    "compaction_context_reinjected",
    "compaction_continuity_snapshot",
    "confidence_gate",
    "confidence_gate_baseline_emitted",
    "confidence_gate_blocked",
    "confidence_gate_fp_drift_detected",
    "confidence_gate_verdict",
    "config_change_forbidden_key",
    "config_change_observed",
    "context_auto_compact_suppressed",
    "context_auto_compacted",
    "context_middle_out_degrade_failed",
    "context_middle_out_degraded",
    "context_pressure_observed",
    "contextual_recommendation_emitted",
    "cookbook_pattern_advised",
    "cost_envelope_capped",
    "council_lane_invoked",
    "credential_blocked_due_to_age",
    "credential_emergency_override_used",
    "credential_override_late_set_ignored",
    "credential_rotation_due",
    "debate_event",
    "directory_added_recorded",
    "dispatcher_route",
    "distiller_run_completed",
    "egress_destination_detected",
    "env_var_hijack_blocked",
    "escalation_baseline_recorded",
    "escalation_detected",
    "escalation_dispatched",
    "escalation_suppressed",
    "estimate_calibrator_pipeline_run",
    "estimate_drift_detected",
    "estimate_drift_systematic_bias",
    "estimate_refined",
    "eval_task_completed",
    "execution_context_signed",
    "execution_context_validation_failed",
    "fact_gate_activation_changed",
    "fanout_recommended",
    "federation_audit_event_pushed",
    "federation_audit_event_pushed_batch",
    "federation_audit_log_backpressure",
    "federation_autonomous_call_blocked",
    "federation_cert_expiry_warned",
    "federation_cert_revoked",
    "federation_cert_rotated",
    "federation_cert_validity_window_too_large",
    "federation_connection_accepted",
    "federation_connection_rejected",
    "federation_connection_replay_suspected",
    "federation_enable_sentinel_invalid",
    "federation_event_action_blocked",
    "federation_hmac_secret_rotated",
    "federation_key_floor_rejected",
    "federation_key_floor_stale",
    "federation_lan_bind_denied",
    "federation_message_storm_detected",
    "federation_peer_invalid_no_fingerprint",
    "federation_peer_list_reloaded",
    "federation_peer_registered",
    "federation_peer_registered_collision",
    "federation_peer_revoked_remote",
    "federation_pin_legacy_used",
    "federation_scope_denied",
    "federation_spki_fingerprint_mismatch",
    "federation_tamper_detected",
    "federation_write_attempt_blocked",
    "federation_write_disabled_sentinel_invalid",
    "federation_write_endpoint_denied",
    "first_run_wizard_completed",
    "first_run_wizard_dispatched",
    "fluency_nudge",
    "git_hook_bypass_blocked",
    "git_index_lock_retry",
    "goap_cycle_detected",
    "goap_depth_exceeded",
    "goap_disabled_by_env",
    "goap_edge_explored",
    "goap_recommendation_accepted",
    "goap_recommendation_overridden",
    "goap_recommendation_rendered",
    "goap_replan_exhausted",
    "goap_replan_triggered",
    "goap_search_aborted",
    "goap_search_summary",
    "gpg_signed",
    "gpg_verified",
    "grok_tool_recorded",
    "grok_turn_ended",
    "hint_provenance_recorded",
    "injection_flag",
    "invisible_unicode_blocked",
    "kernel_extension_landed",
    "kill_switch_invoked",
    "learning_rail_disabled",
    "ledger_checkpoint_recorded",
    "ledger_checkpoint_skipped",
    "ledger_entry_rejected",
    "lesson_approved",
    "lesson_archived",
    "lesson_boot_render_dropped",
    "lesson_candidate_written",
    "lesson_evolve_run",
    "lesson_expired",
    "lesson_integrity_flag",
    "lesson_outcome",
    "lesson_outcome_undone",
    "lesson_quarantined",
    "lesson_read",
    "lesson_restored",
    "lesson_write",
    "live_adapter_blocked",
    "live_adapter_call_failed",
    "live_adapter_call_started",
    "live_adapter_call_succeeded",
    "mcp_bearer_friction_observed",
    "mcp_bearer_replay_rejected",
    "mcp_canonical_guard_allowed",
    "mcp_canonical_guard_blocked",
    "mcp_canonical_guard_internal_error",
    "mcp_cross_tenant_denied",
    "mcp_handler_denied",
    "mcp_handler_invoked",
    "mcp_injection_finding",
    "mcp_non_loopback_rejected",
    "mcp_route_advised",
    "mcp_server_disabled_by_kill_switch",
    "mcp_server_started",
    "mcp_soak_fpr_breach",
    "model_choice_recommended",
    "model_refusal_observed",
    "model_routing_advised",
    "model_routing_enforced",
    "model_routing_eval_error",
    "night_mode_toggled",
    "notification_lifecycle",
    "optimizer_route_recommended",
    "otel_export_dropped",
    "output_safety_flag",
    "output_scan_finding",
    "output_scan_finding_suppressed",
    "pair_rail_case",
    "pair_rail_codex_injection_detected",
    "pair_rail_codex_unavailable",
    "pair_rail_codex_violation",
    "pair_rail_outgoing_redaction_applied",
    "pair_rail_phase_advanced",
    "pair_rail_promotion",
    "pair_rail_review_expected",
    "pair_rail_review_passed",
    "pair_rail_sentinel_bypass",
    "pattern_evicted",
    "pattern_queried",
    "pattern_stored",
    "persistent_instructions_blocked",
    "persona_auto_decision_emitted",
    "persona_auto_rate_capped",
    "persona_coverage_synthesized",
    "persona_demand_matched",
    "persona_demand_opened",
    "persona_demand_unmet",
    "persona_demand_waived",
    "phase_c_enforcing_flipped",
    "pii_redacted_outgoing",
    "plan_transition",
    "policy_denied",
    "policy_error",
    "policy_evaluated",
    "prediction_queried",
    "prompt_injection_detected",
    "prompt_submitted",
    "protocol_edit_missing_amend_paired",
    "quota_exhausted",
    "rag_auto_wire_skipped_sidecar_down",
    "rag_context_recommended",
    "rag_false_large_demoted",
    "rag_hit_rate_degraded",
    "rag_index_redacted",
    "rag_profile_recommended",
    "rag_query_fallback",
    "rag_query_issued",
    "rag_query_redacted",
    "rag_query_returned",
    "rag_query_routed",
    "reality_ledger_finding",
    "reality_ledger_key_dropped",
    "replay_capture_completed",
    "replay_capture_started",
    "replay_completed",
    "replay_diff_produced",
    "replay_started",
    "repo_profile_confirmed",
    "salt_rotation_registered",
    "secret_leak_detected",
    "sentinel_created",
    "sentinel_signer_expiry_warned",
    "sentinel_signer_quorum_attempted",
    "sentinel_signer_quorum_failed",
    "sentinel_signer_revoked",
    "sentinel_signer_rotated",
    "sentinel_verified",
    "session_end",
    "session_memory_delta_observed",
    "session_start",
    "session_stop",
    "settings_tamper_detected",
    "skill_bootstrap_post_hash",
    "skill_bootstrap_used",
    "skill_cache_stats",
    "skill_patch_applied",
    "skill_reference_never_read",
    "skill_reference_read_mismatch",
    "skill_reference_read_stale",
    "smart_loading_resolved",
    "spawn_confidence_advisory",
    "spawn_depth_or_overlap_blocked",
    "spawn_file_assignment_recorded",
    "spawn_prompt_defense_gate",
    "spawn_tool_scope_violation",
    "spec_context_sanitized",
    "squad_imported",
    "state_store_pruned",
    "state_store_read",
    "state_store_write",
    "statusline_sidecar_write",
    "stdlib_violation",
    "streaming_rate_capped",
    "streaming_token_yielded",
    "subagent_findings_partial_drop",
    "subagent_lifecycle_observed",
    "supply_chain_advisory_emitted",
    "swarm_aborted_error",
    "swarm_finalize_committed",
    "swarm_finalize_grouped",
    "swarm_halted_budget",
    "swarm_halted_convergence",
    "swarm_halted_kill",
    "swarm_iteration",
    "swarm_killed",
    "swarm_layer_3_4_blocked",
    "swarm_paused_owner_absent",
    "swarm_runaway_suspected",
    "swarm_started",
    "swarm_tournament_selected",
    "task_route_advised",
    "task_route_ground_truth_label",
    "task_route_key_dropped",
    "thinking_budget_set",
    "threat_model_freshness_breach",
    "threat_model_promoted",
    "tier_policy_adopter_override_respected",
    "tier_policy_demote_requested",
    "tier_policy_derived",
    "tier_policy_dry_run_complete",
    "tier_policy_hmac_verify_failed",
    "tier_policy_killswitch_triggered",
    "tier_policy_loader_fallback_observed",
    "tier_policy_misrouting_advised",
    "tier_policy_promote_applied",
    "tier_policy_promote_cost_gated",
    "tier_policy_rejected",
    "token_budget_guard_paused",
    "tool_call_lifecycle_recorded",
    "tournament_aborted",
    "tournament_budget_exceeded",
    "tournament_budget_projected",
    "tournament_fixture_rejected",
    "tournament_judge_hijack_suspected",
    "tournament_run_completed",
    "tournament_run_started",
    "tournament_task_scored",
    "trading_kill_switch_disabled",
    "trading_kill_switch_invoked",
    "trading_write_override_used",
    "value_dashboard_summarized",
    "verify_after_edit_finding",
    "veto_triggered",
    "wave_artifact_written",
    "wave_readonly_violation",
}

EVENT_SCHEMA_V2 = "v2"


def iter_events(*args: Any, **kwargs: Any) -> Any:
    return _streaming.iter_events(*args, **kwargs)


def emit_credential_rotation_due(
    provider: str,
    age_days: int,
    warn_threshold_days: int = 75,
    max_threshold_days: int = 90,
    session_id: str = "",
    project: str = "",
) -> None:
    """Emit a credential_rotation_due event (ADR-040 §4).

    Fired on every live call once the active API key is older than
    ``warn_threshold_days`` (default 75). The event does not block the
    call — it surfaces in the dashboard so the operator rotates before
    the 90-day hard cap. Credential value is NEVER in any field.
    """
    event: Dict[str, Any] = {
        "action": "credential_rotation_due",
        "provider": provider,
        "age_days": int(age_days),
        "warn_threshold_days": int(warn_threshold_days),
        "max_threshold_days": int(max_threshold_days),
        "session_id": session_id,
        "project": project,
    }
    _write_event(event)


# GOV-01 STATUS: OPEN -- NOT RESOLVED IN THIS FILE (comment-only change, no behaviour change).
# This facade contains no ``re.compile`` call and no ``os.fsync`` call, so neither profiled
# cost can be removed here. The import cost comes from the eager imports above (``_lib.redact``,
# ``audit_hmac``, ``audit_rotation``, ``spool_writer``) and the ``_install_parts`` call below.
# The stdlib imports at the top look unused but must stay: the parts appear to resolve them
# through this namespace (``install(globals(), ...)``).
# Hooks that only need ``emit_generic`` should import ``_lib.audit_emit_dispatch`` (lazy facade).
from _lib._audit_emit_parts import install as _install_parts

_install_parts(
    globals(),
    (
        "writer",
        "streaming",
        "boot_schemas",
        "optimizer",
        "federation_schemas",
        "governance",
        "workflow",
        "resource_events",
        "adapters",
        "security",
        "planning",
        "replay",
        "lifecycle_schemas",
        "harness_schemas",
        "compaction",
        "context_pressure",
        "tokens_boot",
        "harness",
        "lifecycle",
        "defense",
        "routing",
        "pair_rail",
        "rate_limits",
        "operations",
        "orchestration",
        "federation_persona",
        "confidence",
        "finalization",
        "generic_dispatch_01",
        "generic_dispatch_02",
        "generic_dispatch_03",
        "generic_dispatch_04",
        "generic_dispatch_05",
    ),
)


# ``install`` has just bound replay.iter_events to this facade namespace, so
# keep that bound implementation behind the stable streaming delegation API.
_streaming = SimpleNamespace(iter_events=iter_events)


def iter_events(*args: Any, **kwargs: Any) -> Any:
    return _streaming.iter_events(*args, **kwargs)


_GENERIC_DISPATCH_HANDLERS = (
    _apply_generic_group_01,
    _apply_generic_group_02,
    _apply_generic_group_03,
    _apply_generic_group_04,
    _apply_generic_group_05,
)


def emit_generic(action: str, **kwargs: Any) -> None:
    if action == "tool_call_lifecycle_recorded":
        _dispatch_generic(action, kwargs)
        return
    if action == "settings_tamper_detected":
        _dispatch_generic(action, kwargs)
        return
    _dispatch_generic(action, kwargs)


_PLAN088_RATE_LOCK = threading.Lock()
_PLAN090_BUCKET_LOCK = threading.Lock()

if _SPOOL_WRITER_AVAILABLE and _spool_writer is not None:
    try:
        _spool_writer.set_forensic_emitter(
            lambda _action, _fields: emit_generic(_action, **_fields)
        )
    except Exception:
        pass
    try:
        _spool_writer.install_exit_handlers()
    except Exception:
        pass
