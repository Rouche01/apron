"""Tenant storage quotas → recording + workspace stores.

``Tenant.max_recording_bytes`` is one tenant field backing both the recording
journal and durable workspace byte quotas. Applying it only at boot left
provisioned/updated tenants unenforced until a gateway restart, so the app
attaches this sync to the tenant registry's change listener: every successful
tenant write (provisioning, key management, reload) re-applies the quotas.
"""

from __future__ import annotations

from recording import RecordingStore
from tenancy import TenantRegistry
from workspace import WorkspaceStore


def apply_tenant_quotas(
    registry: TenantRegistry,
    recordings: RecordingStore,
    workspaces: WorkspaceStore,
) -> None:
    """Mirror every tenant's ``max_recording_bytes`` into both quota stores.

    ``set_quota_bytes(tenant_id, None)`` removes a cleared/unset quota entry,
    so re-running this is idempotent and drops quotas that were cleared.
    """
    for tenant in registry.iter_tenants():
        limit = tenant.max_recording_bytes
        recordings.set_quota_bytes(tenant.id, limit)
        workspaces.set_quota_bytes(tenant.id, limit)


def attach_quota_sync(
    registry: TenantRegistry,
    recordings: RecordingStore,
    workspaces: WorkspaceStore,
) -> None:
    """Apply quotas now and after every later tenant write on ``registry``."""

    def _sync() -> None:
        apply_tenant_quotas(registry, recordings, workspaces)

    registry.add_change_listener(_sync)
    _sync()
