# Optional Gmail report delivery

Regular and preopen natural live reports can send the existing sealed brief
and HTML to the same Gmail account used for SMTP authentication. This feature
is disabled by default. It does not apply to research, one-shot, QC, or
NO_SEND execution and does not change Telegram authorization.

The existing launch configuration can specify `GMAIL_REPORT_CONFIG_FILE`,
an absolute path to an owner-only mode 0600 regular file. The file contains
`GMAIL_REPORT_ENABLED=true`, `GMAIL_REPORT_ADDRESS`, and
`GMAIL_REPORT_APP_PASSWORD`. A symlink or other permissions are rejected.
Without the path the feature stays disabled unless the existing Settings
environment explicitly provides the three values. The address is
both sender and sole recipient. Do not put credentials into Git, logs, result
archives, or chat. A Gmail app password may be unavailable for some accounts;
the connected ChatGPT Gmail tool is not assumed to be available to launchd.
No credential enrollment or live authorization is performed by this candidate.

Only a completed Telegram report proceeds to Gmail. Each Gmail generation has
its own intent and result journal, separate from Telegram. If the SMTP outcome
is uncertain, an existing intent blocks automated resend. Successful SMTP
acceptance is recorded; final inbox delivery is not asserted. Credential or
destination changes do not allow a second send for the same generation.
Gmail failure does not overwrite the saved terminal or Telegram receipts.

Production rollout requires verifying private configuration, the existing
recipient's authorization, both natural job paths, NO_SEND and QC blocking,
and a separately authorized one-time delivery check. Never disable NO_SEND
globally or repeat an uncertain attempt to test configuration.
