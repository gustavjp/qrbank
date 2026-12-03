# Rehearse QRBank on Windows without changing public traffic

The rehearsal command runs temporarily on loopback port 8001 and shuts down
after checking health, database readiness, closed teacher registration, and
ledger integrity. It leaves the preview runner on port 8000 alone and makes no
changes to Caddy, DNS, Windows services, or scheduled tasks. It uses placeholder
SMTP configuration, never sends mail, and does not verify real inbox delivery
or phone cameras. Do not use a real student database.

1. In a separate release checkout, install the project's dependencies into
   the checkout's `.venv`. Ask the PostgreSQL administrator to create a new
   empty **qrbank_rehearsal_*** database and a dedicated login that can access
   only that rehearsal database. Keep the existing preview and real database
   unchanged.
2. In the same PowerShell process, set `QRBANK_DATABASE_URL` to the rehearsal
   database connection. Enter the password privately via a secure prompt;
   don't put connection strings with secrets in command history or chat.
   Use host `127.0.0.1` and the new database name. The command refuses other
   hosts, names, query options, fragments, and an occupied port 8001.
3. Run:

   ```powershell
   .\deploy\windows\rehearse_release.ps1 -ApplyMigrations
   ```

   Omit `-ApplyMigrations` to leave the schema unchanged and verify that it
   already matches the release. The command restores the prior in-process
   settings when it exits. Clear the temporary database URL or close that
   PowerShell process afterward.

A pass does not authorize deployment. Follow the private pilot checklist before
using a real SMTP provider, opening a site to testers, or storing student data.
