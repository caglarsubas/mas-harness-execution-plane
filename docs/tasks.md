# Tasks: what runs today

Two programs over one PostgreSQL (16 or newer). Each reads `settings.json` in the folder that `PLANEON_SETTINGS_DIR` names.

- `services/orchestration-api/app.py`: `POST /runtime/v1/tasks` puts a task in, `GET /runtime/v1/tasks/{taskId}` shows it
  to the person who asked, through the caller that put it in; for anyone else it is not there. The same key and body again give
  the first reply again, SUBMITTED, also when the task has ended. An ANSWERED task never gets 304, since its text goes without a
  new version. A question has 1 to 2,000 characters, counted as Unicode code points as they were sent; one
  with a NUL or half of a surrogate pair is refused.
- `services/orchestration-worker/app.py`: carries tasks out, one at a time, step by step, and ends what is
  past its deadline. It takes no calls and listens for health alone. One at a time is a known limit: a task's time runs from its
  intake, also while it waits, so several of the longest questions at once can end without an answer.
  **Run exactly one worker, also during an update.** By the word of the model service's author, that
  service answers one question at a time, says 429 to a second, and ends a call whose connection is closed. The worker does not wait
  after a 429: that task ends at once, NOT_ANSWERED with MODEL_UNAVAILABLE, retryable. One worker can meet that too: if its machine or
  the network is gone without closing the connection, the model service goes on with the old call, for 180 seconds at most, and every
  question that is taken meanwhile ends so.
- `migrations/orchestration/001_tasks.sql`: run once, by a login that may make roles, owns the database and is no superuser. It takes the
  right to make temporary objects (TEMPORARY) in this database from PUBLIC. If it cannot, it ends, and the server's administrator does that
  first. Nobody may give that right back, to PUBLIC or to one of the logins; no program looks at it later.
- Both answer `GET /health/live` and `GET /health/ready` on a port of its own, without TLS, and nothing else there. Ready means that
  the database answers and the login may take its role; at the worker also that both of its loops run and the last round of each
  came to no fault. The words for a no: DATABASE_UNAVAILABLE, LOOP_FAULT. The database is asked once a second at most, by one caller at a
  time; everyone else gets the last word, as old as it is, and DATABASE_UNAVAILABLE once the running question has taken more than
  10 seconds. If that question never ends, the port says so until its connection ends, also when the database is well again for others.
- At the stop health has no word for it. The api ends at once: a call that had begun gets no reply, and the same key asks again. The
  worker ends the step that it is in and begins no other; until then it goes on looking at deadlines and at answers whose time is over.
  With an answer that can take 195 seconds (search 9, model 180, last check 6) and a few for the database: whoever stops it should wait
  210 before killing it. A worker that is killed earlier counts as lost: the next one waits for the lease and runs the step a second time.
- A start that is refused ends with 64 (a setting) or 65 (a port that cannot be had).
- Any variable that begins with PG ends the start, since libpq would follow it. In a cluster a Service named pg... makes such
  variables; `enableServiceLinks: false` keeps them away.

## Who can be reached, and how
- Calls come in on `callPort`. On 127.0.0.1 they may be without TLS; on any other address the program does not start without its
  certificate and key. TLS is 1.3 and nothing older. The files are read once: a new certificate needs a new start.
- One request for each connection. Handshake, head and body have 10 seconds together, the work and the reply 30 more. A head
  may have 65,536 bytes in all; a longer one gets 431, as do more than 100 lines, and a first line that alone is longer gets 414.
- Each port has 64 places; who is over that is cut off. So 64 silent callers shut out all others for 10 seconds, and may come again:
  only a closed network holds against that. Each connection that breaks can write one line, REQUEST_BROKEN; nothing limits their number.
- Calls go out to `https://NAME:PORT` with TLS 1.3. The certificate comes from the CA in `trustedCaFile` and carries that name as a
  subjectAltName. Plain http goes to 127.0.0.1 alone. A certificate that is refused is said as NEIGHBOUR_NOT_TRUSTED, and the step
  goes on as if the service were away. No redirect is followed, no proxy asked.
- PostgreSQL: with `authorityFile`, TLS 1.3 with the CA and the name checked. Without it, 127.0.0.1 or this machine's socket alone.
  A server that is gone without closing the connection is noticed after about 11 seconds. Tests show that the system is told so, not
  that it happens: that takes two machines. A server that still confirms what it gets and never answers is not noticed so.
- The server must keep what it has confirmed: `synchronous_commit` on, as it is by default, and no failover that loses commits. The
  programs neither set nor ask for that. Otherwise a task can be lost after its reply, and the same key then makes a new one;
  or an answer that was already shown is lost, and its step runs again and gives other words.
- **The two sides are not mutually authenticated.** The caller shows a token and no certificate; see below.

## What holds
- A step is written down before it runs. Its output, its outcome and the checkpoint are one transaction.
- A worker holds a task by a lease and a fence number, and each of its writes asks for the worker and the fence. If the worker is
  lost, the lease runs out and the next worker goes on after the last finished step. The step that was running is marked
  OUTCOME_UNKNOWN and is run once more, as a new try.
  **So a step can run twice.** Only steps that change nothing outside may be carried until that is solved.
- A value that the database can never take (a NUL, a broken rule) fails the step and the task. Any other fault of the database
  leaves the task alone: its lease runs out and the step is tried again, up to `lossLimit` times.
- A task that loses its worker `lossLimit` times in a row without a new checkpoint is parked and ends at its deadline.
- The worker looks for deadlines once a second, so a result can still be stored up to about a second after one. If the database's
  clock jumps forward over a deadline, the task ends, and the worker stays with the model's call for up to 180 seconds.
- When a task ends, its texts are deleted, but an answer's text. That is shown until one second before its show time is over, and
  deleted by a worker's next round after it (about a second). While no worker runs it stays stored and is not shown. Backups are
  not covered. If the database's clock is set back, an answer can be shown for longer, by 30 seconds at most each
  time: one with more than 30 left is deleted. That too is the worker's round; without one the text can come up again when its time comes
  by once more. If it is set back between the last check and the store, by so much that more than 30 seconds would be left, the ending
  is NOT_ANSWERED with LAST_CHECK_UNAVAILABLE, retryable. That holds only for a step back that is smaller than the task's age. After a larger
  one the database refuses the task's end, the worker says LOOP_FAULT, and the step runs again when the clock has passed the task's intake.
- If the database's clock is set back, tasks that were already waiting are not taken until it has passed their intake again. No word
  says so: the worker stays ready, and new tasks run. Leases and deadlines wait as long, and so does the deletion of
  their questions.
- An Idempotency-Key is known by a digest made with the digest key. With a new digest key the same Idempotency-Key makes a new task.
- The row rules keep an organization apart from a program that names the wrong one. They do not hold against a program that was
  taken over: each role may name any organization.

## The two kinds of steps
- `ANSWER` (route `answer.general`): asks the knowledge service for at most five passages, the model for an answer from them, reads
  which passages the answer names, and has the knowledge service make the last check (`answers:check`) of every passage that
  the model was given, named or not; it also says for how many seconds the answer may be shown. A no to one of them holds the
  answer back. The ending is ANSWERED with the named passages (reference and text; the gateway checks one against the
  other and hands on the reference alone), NOT_ANSWERED with a reason, or WITHHELD_AT_LAST_CHECK.
  The reasons and the last check follow CON-RETRIEVAL-001 of mas-harness-contracts. Three differences from it are known, beside the later
  deletion told above; the rules are RT14 and RT37 of docs/retrieval-api.md, as CON-RETRIEVAL-001 brings it.
  RT14: if the last check says that a passage was superseded, that contract has the delivering service search once more, the first time,
  under a new operation id. This worker ends at once with NOT_ANSWERED and PASSAGE_SUPERSEDED, retryable.
  RT37: an answer with less than one second left when it is to be stored ends there with NOT_ANSWERED and LAST_CHECK_UNAVAILABLE. Here it is
  stored as ANSWERED if any time is left, and its text is not shown.
  Also RT37: that contract has the ending's `showForSeconds` lessened by the time since the last check was asked for. Here it is the last
  check's own number, shown with the time of that request.
  Without a passage the model is not asked. The model has 180 seconds, or what the task has left before its deadline without the 6 of the
  last check, if that is less. If that is under 10 seconds the model is not asked, and the ending is NOT_ANSWERED with MODEL_UNAVAILABLE,
  retryable; so a task of less than 16 seconds never gets an answer. An answer that names no passage, or one that was cut off, or one
  whose square brackets cannot be read, does not go out. A name says which passage the model named, and is no proof of what it says.
  A passage whose own text imitates the prompt's form, such as a line [2], can bring a wrong name about; that is not caught.
  NO_MATCH stands for two things: the search found nothing, or the model named no passage.
- Which names are read: `[1]`, `[1, 2]` and `[1][2]`, with spaces inside or not. Held back with ANSWER_SOURCES_UNREADABLE: any other
  `[`, `【` or `［` with a number before its end, such as `[2-3]`, `[1; 2]`, `[p. 2]`, `[14 days]` or an open `[2`, and a number
  that no passage has. It is not retryable, since the same question will probably bring the same answer. Passed over in silence: brackets without a
  number (`[note]`) and every other sign (`(2)`, `{2}`, `<2>`, `source 2`). Then the list of sources can be too short, but no text gets out
  by it: the last check has said yes to every passage that the model was given, named or not.
- `FIXED` with `PASS_ON` hands the text on. It is no answer, and such a task ends without one.

## What is missing, and must come before a release
- The agent's signed permission before each step. The database's full role check. The limit on open tasks (429).
- Mutual TLS: a caller is known by a compared token alone. And the person is believed as the caller states them.
- `Planeon-Time-Left-Ms` from the caller.
- A passing run on Linux. This page claims none, there or in a cluster.

The first release does without three things: cancelling a running question, more than one organization in one installation, and input, that
is a task that asks the person for more while it runs. A question ends by itself at its deadline, each installation serves one
organization, and on its path a person puts one question and gets one answer.

## Settings
Both: `organizationId`, `database` (`host`, `port`, `name`, `user`; `passwordFile`; `authorityFile` for any host but this
machine), `workflowsFile`, `digestKeyFile` (32 bytes or more), `healthPort`; `listenAddress` may be left out and is then 127.0.0.1.
The api also: `callPort`, `callers` (id to token file), `maxTaskSeconds`; `tlsCertificateFile` and `tlsKeyFile`, both or neither.
The worker also: `leaseSeconds`, `lossLimit`, `knowledge` (`address`, `tokenFile`) and `model` (the same and `name`);
`trustedCaFile` for https addresses. A file's name counts from the settings' folder. A file with a secret (key, token,
password) is refused if its group may write it or others may do anything with it: 0400, 0440, 0600 and 0640 start.
A token has 32 to 512 visible ASCII characters. A member that is not named here is refused.

## Tests
`python -I -B -m unittest discover -s tests/orchestration` needs the standard library alone and opens no port: settings, workflows,
prompt, the answering step, requests and the worker's loops. `tests/orchestration_live`, run the same way, needs psycopg 3.3.4,
typing-extensions 4.16.0 and libpq: the store, the crash, both programs, HTTP and TLS. It listens on 127.0.0.1 and makes
a throw-away PostgreSQL (`PLANEON_TEST_PG_BIN` names its folder of programs) and certificates with openssl 3; without them
they are skipped, and that is no pass.
A `PLANEON_TEST_PG_BIN` that is wrong is a failure.
