"""Mutable process globals shared by the gateway app and route modules.

``app.py`` initializes each attribute at import time. Handlers and tests
read/patch them through this module so monkeypatches stay visible to every
consumer instead of being cached by value in another module.
"""

from __future__ import annotations

from abuse import SlidingWindowLimiter
from pool import SessionPool
from recording import RecordingStore
from tenancy import TenantRegistry
from usage import UsageLedger
from wallet import WalletLedger
from wallet_rating import WalletRates
from workspace import WorkspaceStore

API_TOKEN: str = ""
PUBLIC_BASE: str = ""
rate_limiter: SlidingWindowLimiter | None = None
usage_ledger: UsageLedger | None = None
pool: SessionPool | None = None
recordings: RecordingStore | None = None
workspaces: WorkspaceStore | None = None
tenants: TenantRegistry | None = None
wallet: WalletLedger | None = None
wallet_rates: WalletRates | None = None
