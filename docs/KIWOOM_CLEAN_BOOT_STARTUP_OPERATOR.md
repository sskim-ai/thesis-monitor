# Shared Kiwoom clean-boot startup

The startup hook belongs to the existing trusted local operator, not to
`configured_lane()`, a connector handler, the Stock scheduled worker, or a
Thesis Monitor analysis job. Those consumers keep the same immutable Lane
implementation, file protocol, and lock. Do not register a second recovery
job or lease. All consumers must wait for the existing common operator
to clear the existing pre-collection gates.

The single owner can call `reconcile_clean_boot_on_operator_startup` before
admitting collection. A current, clean boot requires no new approval and
never creates a journal. A different boot requires that owner's existing
admission context to get the existing Worker, Stock and pair exclusions,
exclude manual sends through the existing ledger transaction, check the
reserved schedule and in-flight/unknown sends, and bind proof of account
exclusion for this boot. It must keep those exclusions until return. It must
refuse a real STOP rather than clearing it. The hook rechecks its snapshot
inside the context and calls `acknowledge_clean_boot_restart` exactly as the
local operator does, on the original Lane flock. It will not reinterpret a
partially committed epoch without its existing operator journal.

The currently installed launchd starts the Stock OHLCV service at login,
uses a PathState-triggered single Thesis Monitor Consumer, and starts
scheduled collectors from their unchanged calendar definitions. The
Consumer's readiness marker and host policy bind the engine, DB, lease and
schedule, not off-host account exclusion. The Stock standing grant binds its
slots and usage, not off-host account exclusion either. The local operator
flow has a time-limited confirmation for current account use. A historical
confirmation, a locally idle lock, or an environment variable alone cannot
authorize future unattended recovery.

Do not enable the hook in production until the current trusted owner can
supply that existing admission (including account exclusion) at each boot.
Do not make the latest recovery receipt or current confirmation a standing
approval. The current-boot readback can be run without admission. The
existing explicit operator recovery remains available for a clean prior boot
in the meantime, before any affected normal slot is due.
