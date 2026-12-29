/**
 * Typed-confirmation phrases the backend also enforces
 * (bead enhancedchannelmanager-04c0u.12.1).
 *
 * `PUT /api/auth/admin/settings` (turning Require Authentication off) and
 * `DELETE /api/settings/mcp-api-key` refuse with 400 unless the request body
 * carries `confirm` equal to these exact strings; the backend copies live in
 * `backend/auth/confirmations.py`. They are kept in their own module, not in
 * `services/api.ts`, because component tests mock the api module wholesale
 * and a constant exported from there would be undefined under the mock.
 *
 * Other typed confirmations in the UI (MCP key rotation included) remain
 * UI-only and keep their phrases inline.
 */
export const DISABLE_AUTH_CONFIRMATION = 'DISABLE AUTHENTICATION';
export const REVOKE_MCP_KEY_CONFIRMATION = 'REVOKE MCP KEY';
