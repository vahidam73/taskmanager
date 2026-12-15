# Persian Bale Feedback Bot

A FastAPI and PostgreSQL modular monolith for collecting feedback and managing development work in private Bale chats. The bot uses Persian menus and messages, Solar Hijri dates in Tehran time, and tracking numbers such as `F-000001`.

## Start the service

1. Copy `.env.example` to `.env`. Set the Bale token from BotFather and generate a random URL-safe webhook secret of at least 32 characters. Use the same random database password in `POSTGRES_PASSWORD` and `DATABASE_URL`. Keep the environment file private.
2. Run `docker compose up -d --build`. The migration service applies the Alembic revision before the backend starts. Check `docker compose ps` and `http://127.0.0.1:8000/health`.
3. From a trusted deployment shell, run `docker compose exec backend python -m app.cli provision-owner <verified-bale-user-id>`. Verify the ID independently with the intended Owner. The command consumes the migration-seeded bootstrap record in the same transaction as the role assignment and audit event.
4. For webhooks, configure an HTTPS reverse proxy on port 443 or 88 that forwards requests to the loopback backend. Disable access logging for `/webhook/` at the proxy so its credential stays private. Register with `docker compose exec backend python -m app.cli set-webhook https://bot.example.org`.
5. The Owner sends `/start` in a private chat, creates the first project from «راهنمای مدیریت», then approves sign-ups in «کاربران». Assign a Technical Lead and Deputy there. Both are singleton roles and each may be vacant during setup or after an Owner removes the assignment. The Owner can hold the Technical Lead role simultaneously.

For a single-instance polling deployment, run `docker compose exec backend python -m app.cli delete-webhook`, set `UPDATE_MODE=polling`, and recreate the backend. Switch back by setting `UPDATE_MODE=webhook`, recreating the backend and registering its HTTPS URL.

## Bot workflows

- Reporters select a project, optional center and category, then enter a title. They can skip the description and choose whether to add up to five files. After reviewing the preview and confirming, they receive a tracking number. Opening the main menu keeps the feedback draft available to resume. Use «فیدبک‌های من» or send `پیگیری F-000001` to open a request. A reply via «افزودن اطلاعات» returns a request awaiting information to review.
- Operators review and prioritize feedback, add internal comments, link duplicates in the same project, and convert approved feedback to one task. For manual intake, select «ثبت فیدبک دستی» and enter the registered reporter’s user-list ID and the source.
- Operators assign a task to an active developer. After the developer submits it for testing, the operator uses the same assignment button to hand the task to another active user. That user opens it from their own task list and records a technical note with either a pass or a request for changes. A request for changes returns the task to the original developer. A pass sends it to the operator's final approval queue. Final approval resolves linked feedback and notifies the reporter.
- Reports give status counts for all work, by project, or by developer. The bot hides developer assignment details from reporters by default. The Owner can change this in «راهنمای مدیریت».
- The Deputy can perform normal operations at all times. The Owner can schedule a delegation window for archiving and catalog management, or preconfigure the permitted emergency actions and their maximum duration. Authorization checks the time window directly. Removing or replacing the Deputy ends the period. Every action records the actual actor.

## Implementation and operations

- `app/bale.py` isolates the documented Bale update, callback, message and file formats. Bale documents a URL-only `setWebhook` configuration, so the registered route carries a deployment-generated credential. Polling uses `getUpdates`. The bot acknowledges supported callbacks and sends fresh menus. Bale also documents `editMessageText`. Uploaded photos, documents and videos are fetched through `getFile` with a 20 MB ceiling and relayed as documents from private storage after authorization. [Bale Bot API](https://docs.bale.ai/)
- The database generates ticket IDs through its primary-key sequence, and the bot formats each ID as a ticket number. The PostgreSQL partial unique index enforces one assignment per privileged role. Bot writes lock the singleton system row before resolving authorization and processing updates, appropriate for the intended team size. An update ID, its changes, its audit events and its notification requests commit together. With an ambiguous delivery failure, retry may send a notification twice.
- Keep the attachment volume private. A failed process or a canceled draft can leave files without a submitted record. During a maintenance window, inspect detached attachment rows and files whose keys do not appear in the database before removing them. The backend caps incoming update bodies and attachment size. Apply hosting-level request and storage limits to match expected volume.
- Configure backup retention in the Owner’s policy command. Schedule the documented maintenance procedure using trusted host tooling if recurring backups are needed. Stop the backend with `docker compose stop backend`, run `python scripts/backup.py <private-backup-directory>`, then run `docker compose start backend`. The script saves a paired PostgreSQL dump and attachment archive and prunes complete pairs older than the configured period. Preserve an encrypted off-host copy. Rehearse restoring a matched pair into fresh volumes with the backend stopped. Restore the database with `pg_restore` and extract the attachment archive into `/data/files` with ownership writable by UID 10001.
- If the Owner loses access, an authorized infrastructure operator should stop the backend and snapshot both volumes. Verify the replacement Bale account out of band and ensure its Bale ID is unused. In a reviewed PostgreSQL transaction, lock `system_state`, update the existing Owner user’s `bale_id`, clear temporary delegation and emergency configuration, and append an `owner_recovered` audit event with the retained Owner row ID and an external incident reference. Keep the bootstrap marked consumed. Rotate the bot token and webhook secret if exposed, restart the backend, and verify the replacement account. If the replacement account already has an application record, review identity collisions and task history before changing either record.

## Verification

Run the suite from the repository root with Python 3.12 or newer.

```sh
python -m pip install -r requirements-dev.txt
python -m pytest -q
```

Set `TEST_DATABASE_URL` to a disposable PostgreSQL database URL for the production-dialect checks. The integration fixtures create and drop a fresh schema per test. With the variable unset, they use temporary SQLite databases. Tests simulate Bale with HTTPX mocks. A live acceptance test requires a BotFather token and a reachable HTTPS origin.
