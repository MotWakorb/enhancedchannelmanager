"""
Authentication module for ECM.

Provides password hashing, JWT tokens, and auth utilities.
"""
import logging

logger = logging.getLogger(__name__)

from .password import (
    hash_password,
    verify_password,
    validate_password,
    PasswordValidationResult,
)

__all__ = [
    # Password
    "hash_password",
    "verify_password",
    "validate_password",
    "PasswordValidationResult",
]

# Tokens will be imported when implemented
try:
    from .tokens import (
        create_access_token,
        create_refresh_token,
        decode_token,
        refresh_access_token,
        rotate_refresh_token,
        TokenExpiredError,
        InvalidTokenError,
        TokenRevokedError,
    )
    __all__.extend([
        "create_access_token",
        "create_refresh_token",
        "decode_token",
        "refresh_access_token",
        "rotate_refresh_token",
        "TokenExpiredError",
        "InvalidTokenError",
        "TokenRevokedError",
    ])
except ImportError as e:
    logger.debug("[AUTH] Suppressed token import error: %s", e)

# Settings imports
try:
    from .settings import (
        AuthSettings,
        JWTSettings,
        SessionSettings,
        LocalAuthSettings,
        DispatcharrAuthSettings,
        get_auth_settings,
        save_auth_settings,
        get_jwt_secret_key,
    )
    __all__.extend([
        "AuthSettings",
        "JWTSettings",
        "SessionSettings",
        "LocalAuthSettings",
        "DispatcharrAuthSettings",
        "get_auth_settings",
        "save_auth_settings",
        "get_jwt_secret_key",
    ])
except ImportError as e:
    logger.debug("[AUTH] Suppressed settings import error: %s", e)

# Dependencies imports
try:
    from .dependencies import (
        AuthenticationError,
        PermissionError,
        get_token_from_request,
        get_refresh_token_from_request,
        decode_token_safe,
        get_current_user,
        get_current_active_admin,
        instance_has_operator_identity,
        require_auth_if_enabled,
        RequireAuthIfEnabled,
        require_admin_if_enabled,
        RequireAdminIfEnabled,
        admin_only_refusal,
        require_admin_for,
        RequireHumanAdminIfEnabled,
        RequireHumanAdminForOutboundTest,
        RequireHumanAdminForServiceCredential,
        RequireHumanAdminForTLSMaterial,
        RequireHumanAdminForOutboundPolicy,
        RequireHumanAdminForNotificationCredential,
        RequireHumanAdminForStatisticsReset,
        RequireHumanAdminForOperatorDecision,
        resolve_is_admin_if_enabled,
        ResolveIsAdminIfEnabled,
        resolve_is_human_admin_if_enabled,
        ResolveIsHumanAdminIfEnabled,
        resolve_is_mcp_service_principal_if_enabled,
        ResolveIsMcpServicePrincipalIfEnabled,
        request_presents_mcp_service_credential,
    )
    __all__.extend([
        "AuthenticationError",
        "PermissionError",
        "get_token_from_request",
        "get_refresh_token_from_request",
        "decode_token_safe",
        "get_current_user",
        "get_current_active_admin",
        "instance_has_operator_identity",
        "require_auth_if_enabled",
        "RequireAuthIfEnabled",
        "require_admin_if_enabled",
        "RequireAdminIfEnabled",
        "admin_only_refusal",
        "require_admin_for",
        "RequireHumanAdminIfEnabled",
        "RequireHumanAdminForOutboundTest",
        "RequireHumanAdminForServiceCredential",
        "RequireHumanAdminForTLSMaterial",
        "RequireHumanAdminForOutboundPolicy",
        "RequireHumanAdminForNotificationCredential",
        "RequireHumanAdminForStatisticsReset",
        "RequireHumanAdminForOperatorDecision",
        "resolve_is_admin_if_enabled",
        "ResolveIsAdminIfEnabled",
        "resolve_is_human_admin_if_enabled",
        "ResolveIsHumanAdminIfEnabled",
        "resolve_is_mcp_service_principal_if_enabled",
        "ResolveIsMcpServicePrincipalIfEnabled",
        "request_presents_mcp_service_credential",
    ])
except ImportError as e:
    logger.debug("[AUTH] Suppressed dependencies import error: %s", e)

# Routes imports
try:
    from .routes import router as auth_router
    from .admin_routes import router as admin_router
    __all__.extend([
        "auth_router",
        "admin_router",
    ])
except ImportError as e:
    logger.debug("[AUTH] Suppressed routes import error: %s", e)
