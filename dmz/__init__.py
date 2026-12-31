"""Pluggable Tier-1 DMZ Channel Architecture for GlassReef.

Provides the narrow `Tier1ChannelAdapter` interface, shared security/HITL engine,
and adapter registry so any social or group-chat server can sit in front of the
private GlassReef Control Plane under identical deterministic guardrails.
"""

from dmz.base import (
    DmzChannelCapabilities,
    InboundDmzMessage,
    OutboundDmzMessage,
    Tier1ChannelAdapter,
)
from dmz.engine import (
    VALID_DMZ_REPLY_MODES,
    VALID_MATRIX_REPLY_MODES,
    CommonsFlagInvariantError,
    approve_dmz_draft,
    assert_distribution_transition_authorized,
    attach_internal_flag,
    check_bot_loop_guard,
    check_rate_limit,
    generate_dmz_agent_draft,
    get_dmz_channel_status,
    get_federation_mode,
    get_matrix_reply_mode,
    get_profile_reply_mode,
    get_reply_mode,
    ingest_dmz_message,
    is_dmz_profile_enabled,
    is_domain_allowed,
    maybe_auto_reply_dmz_draft,
    reject_dmz_draft,
    reset_dmz_guard_state,
    send_dmz_message,
    sync_dmz_channel,
)
from dmz.registry import (
    get_dmz_adapter,
    list_dmz_adapters,
    load_extra_dmz_adapters,
    register_dmz_adapter,
    unregister_dmz_adapter,
)

__all__ = [
    "VALID_DMZ_REPLY_MODES",
    "VALID_MATRIX_REPLY_MODES",
    "CommonsFlagInvariantError",
    "DmzChannelCapabilities",
    "InboundDmzMessage",
    "OutboundDmzMessage",
    "Tier1ChannelAdapter",
    "approve_dmz_draft",
    "assert_distribution_transition_authorized",
    "attach_internal_flag",
    "check_bot_loop_guard",
    "check_rate_limit",
    "generate_dmz_agent_draft",
    "get_dmz_adapter",
    "get_dmz_channel_status",
    "get_federation_mode",
    "get_matrix_reply_mode",
    "get_profile_reply_mode",
    "get_reply_mode",
    "ingest_dmz_message",
    "is_dmz_profile_enabled",
    "is_domain_allowed",
    "list_dmz_adapters",
    "load_extra_dmz_adapters",
    "maybe_auto_reply_dmz_draft",
    "register_dmz_adapter",
    "reject_dmz_draft",
    "reset_dmz_guard_state",
    "send_dmz_message",
    "sync_dmz_channel",
    "unregister_dmz_adapter",
]
