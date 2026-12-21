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

The existing Stock OHLCV login service is the sole recovery owner. TM
scheduled jobs, Stock Daily and the single Consumer check the Lane before
proceeding. The manual service retains its own pre-send check. Only the
operator's pinned declaration for this Mac, account and participant set can
authorize automatic recovery. It cannot measure remote account activity.
After any scope or policy change, revalidate the binding through the existing
operator path. Do not reuse a historical one-time confirmation.

Keep the worker lock while verifying the queue. An unclaimed waiting
request may remain queued. An active dispatch, existing run directory for
a queued execution, unknown state or unresolved send blocks recovery. A
current-boot NO_OP does not exercise that admission path. Check it separately
without invoking the mutation. An incomplete automatic activation still
requires review after another reboot. Keep existing operator recovery for
exceptional cases. No new service, grant, calendar or automatic retry of
a failed analysis is introduced.
