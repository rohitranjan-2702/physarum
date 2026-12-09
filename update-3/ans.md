
# J1: Judging "depends_on + scan every minute", against E1

The AI's idea is fine. A dependency field plus a "ready" check is the right primitive, and a periodic scan is a good safety net. The answer is incomplete because it ignores concurrency, failure and what "done" means. It should be event-driven, with an atomic claim per task and a sweep that only looks at waiting rows.

**Problems**

1. **The scan gets slower over time.** It reads every task ever created, not just waiting ones.
2. **Two scans can start the same task.** Both check, both see "A is done", both start B. That gives two agents and two PRs.
3. **"COMPLETED" can mean a broken A.** In this repo, a task can be `COMPLETED` with a failed build. And a PR that's open isn't merged, and merged isn't accepted.
4. **Nothing handles failure.** If A fails or is cancelled, B waits forever.

**How we fix it**

1. Start B when A finishes (an event), not by scanning everything. Keep a slow scan only as a backup, and make it look only at waiting tasks.
2. Before starting B, claim it with one atomic write ("waiting → releasing"). If another process already claimed it, stop. The repo already does this in `orchestration-release.ts`.
3. Define "done" clearly: A completed, build green, code changed. Then B starts from A's branch.
4. If A fails or is cancelled, mark B `skipped`. Add a deadline so B can't wait forever.

## Three tests I'd ask for

1. **Concurrency.** Two scans (or two event deliveries) see A done at the same time. B starts exactly once.
2. **State meaning.** With A's PR open, B only starts if the rule allows it. With A failed or cancelled, B is skipped and not left pending.
3. **Crash recovery.** The process dies between claim and create. The sweep recovers it with no duplicate and no stuck task.

## Verdict

- **Keep:** the dependency field and the periodic reconciliation.
- **Change:** add atomic claims, make events the main trigger, query only waiting tasks, define the completion state, and handle failure, cancel and timeout.

---

# J2: Shared admin key, model-built URL, stored token, logged headers

The core flaw is that the tool has one all-powerful credential and trusts the model to decide what to fetch. Fix it by taking identity from the verified user token. The model supplies only an ID, and the server builds the URL and applies the owner filter, using a narrow read-only credential from a secrets manager.

**Problems, worst first**

1. **Shared admin key.** If it leaks, or the model is tricked, every customer's data is exposed. You can't tell who did what.
2. **Key in a `.env` in the repo.** It can be committed, copied into images and seen by anyone with repo access.
3. **URL built from model input.** The model can slip in `../`, a full URL or extra parameters. With an admin key, that can read anything.
4. **User token stored in the task record.** Secrets end up in the database and backups.
5. **Headers logged on failure.** The logs then contain the token and the key.

**How we fix it**

1. **Use the user's identity.** Take it from the verified token, not from the model.
2. **Use a small read-only credential.** Keep it in a secrets manager, not in the repo.
3. **Let the model give only an ID.** The server builds the URL from a fixed base, checks the ID format and adds the owner filter. Another user's record then looks like "not found".
4. **Don't store tokens.** Keep them in memory for one request and store only a user or task ID.
5. **Log safely.** Record a hashed caller ID, the resource ID and the outcome, never headers or tokens.