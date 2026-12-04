# QRBank: first Windows pilot

Do the rehearsal with synthetic students and a separate PostgreSQL database.
A successful rehearsal does not authorize production changes or live student
data. The existing development preview task is not a production runner.

## Before anyone depends on it

- Pin an approved release commit, record the previous running version, and test
  dependency installation and schema migration on a disposable database. Never
  run the CI downgrade-to-base exercise against a database you intend to keep.
- Verify the Caddy HTTPS route on the intended hostname. Keep Uvicorn and
  PostgreSQL on loopback. Confirm production mode, secure cookies and an HTTPS
  public URL. Avoid logging auth tokens in URL query strings. Disable public
  registration while verifying the deployment.
- Keep database/SMTP secrets out of logs and commits. Verify the actual
  scheduled identity can read only the secrets it needs, and confirm restart
  after reboot in the safe environment.
- Run the configuration preflight and check the health and readiness URLs.
  Check the scheduled local/offsite backups and alerts separately. Restore
  a recent dump into a separate database and run the integrity audit on it.
- Configure authenticated TLS SMTP and verify actual messages in a controlled
  HTTPS rehearsal: registration, email verification, resend and password
  reset. Account recovery must work with registration disabled. Keep public
  signup closed for the pilot, except during a controlled account-setup window.
  Before public signup, confirm abuse controls for sign-in and email requests.
  The offline rehearsal in `tests/test_release_email_rehearsal.py` uses
  fictional addresses and intercepts SMTP. It is not proof of provider login,
  DNS authentication, or inbox delivery. In a separate approved rehearsal,
  use a controlled inbox and the intended public hostname; verify sender and
  arrival, open both emailed links, and check that recovery still works after
  closing registration. Record pass/fail without recording passwords or links.
- With two dummy teachers, confirm each can see only their own classes. With
  dummy students, test starting balance, scan, duplicate submission, a
  reversal, reward purchase/refund, and exported balance versus ledger history.
  Check Android/iOS camera behavior over HTTPS; USB/manual input is the fallback.
- If promising automated wages or allowances for the pilot, install and
  monitor an external scheduler for `python -m app.tasks.weekly_payments`.
  Use `--check-only` first to see how many active classrooms have each job enabled,
  confirm a due payment, and retry it
  against the test database without double-posting. Keep unverified schedules
  disabled. Do not run the scheduler with test settings on live classrooms.
- Keep optional features out of the pilot claims. Before positioning this
  as the full first release, resolve the remaining SPEC success criteria,
  and confirm the teacher's intended archive and roster workflows in rehearsal.

## Go/no-go and rollback

Capture the test results and obtain approval before the first live deployment or
opening registration. Before storing real student data, confirm the school's
authorization and use minimal identifiers. If a gate fails, keep enrollment
closed and use the setup only for dummy data.

If launch validation fails, stop routing traffic to the candidate and pause
new payment jobs before changing application versions. Restore the previous
application/configuration only if compatible with the current schema. If
database recovery is necessary, preserve the current database, rehearse
restoring the verified pre-release backup to a separate database, and explicitly
account for writes since that backup. Do not overwrite live data as an
automatic rollback step.
