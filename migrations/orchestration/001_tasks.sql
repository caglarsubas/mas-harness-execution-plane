-- The store of tasks: the part that submit, one step, store and resume need.
BEGIN;

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = session_user AND (rolsuper OR rolbypassrls)) THEN
    RAISE EXCEPTION 'the set-up login must be no superuser and must not go round the row rule';
  END IF;
END $$;

-- PUBLIC and the programs' logins make no temporary objects in this database. Each function of this schema names its whole search path, pg_temp last.
DO $$
BEGIN
  BEGIN
    EXECUTE format('REVOKE TEMPORARY ON DATABASE %I FROM PUBLIC', current_database());
  EXCEPTION WHEN insufficient_privilege THEN NULL;  -- the next question tells
  END;
  IF has_database_privilege('public', current_database(), 'TEMPORARY') THEN
    RAISE EXCEPTION 'the server''s administrator has to do this first: %', format('REVOKE TEMPORARY ON DATABASE %I FROM PUBLIC', current_database());
  END IF;
END $$;

CREATE ROLE planeon_ex_orchestration_owner NOLOGIN;
CREATE ROLE planeon_ex_orchestration_api NOLOGIN;
CREATE ROLE planeon_ex_orchestration_worker NOLOGIN;
GRANT planeon_ex_orchestration_owner TO session_user WITH INHERIT FALSE, SET TRUE;
DO $$
BEGIN
  EXECUTE format('GRANT CREATE ON DATABASE %I TO planeon_ex_orchestration_owner', current_database());
END $$;

SET LOCAL ROLE planeon_ex_orchestration_owner;
CREATE SCHEMA orchestration;
REVOKE ALL ON SCHEMA orchestration FROM PUBLIC;
GRANT USAGE ON SCHEMA orchestration TO planeon_ex_orchestration_api, planeon_ex_orchestration_worker;

CREATE DOMAIN orchestration.id AS text
  CHECK (length(VALUE) <= 128 AND VALUE ~ '^[a-z][a-z0-9]*([.-][a-z0-9]+)+\Z');
CREATE DOMAIN orchestration.digest AS text CHECK (VALUE ~ '^sha256:[0-9a-f]{64}\Z');
CREATE DOMAIN orchestration.keyed_digest AS text CHECK (VALUE ~ '^hmac-sha256:[0-9a-f]{64}\Z');
CREATE DOMAIN orchestration.person AS text CHECK (VALUE ~ '^person\.[0-9a-f]{64}\Z');
CREATE DOMAIN orchestration.task_state AS text CHECK (VALUE IN (
  'TASK_STATE_SUBMITTED', 'TASK_STATE_WORKING', 'TASK_STATE_INPUT_REQUIRED', 'TASK_STATE_AUTH_REQUIRED',
  'TASK_STATE_COMPLETED', 'TASK_STATE_FAILED', 'TASK_STATE_CANCELED', 'TASK_STATE_REJECTED'));

CREATE TABLE orchestration.task (
  organization_id orchestration.id NOT NULL,
  task_id orchestration.id NOT NULL,
  state orchestration.task_state NOT NULL,
  version bigint NOT NULL CHECK (version >= 1),
  created_at timestamptz NOT NULL,
  updated_at timestamptz NOT NULL CHECK (updated_at >= created_at),
  PRIMARY KEY (organization_id, task_id));

CREATE TABLE orchestration.task_event (
  organization_id orchestration.id NOT NULL,
  task_id orchestration.id NOT NULL,
  sequence bigint NOT NULL CHECK (sequence >= 1),
  from_state orchestration.task_state,
  to_state orchestration.task_state NOT NULL,
  reason_code text NOT NULL CHECK (length(reason_code) <= 64 AND reason_code ~ '^[A-Z][A-Z0-9]*(_[A-Z0-9]+)*\Z'),
  occurred_at timestamptz NOT NULL,
  CHECK ((sequence = 1) = (from_state IS NULL)),
  PRIMARY KEY (organization_id, task_id, sequence),
  FOREIGN KEY (organization_id, task_id) REFERENCES orchestration.task);

CREATE TABLE orchestration.task_order (
  organization_id orchestration.id NOT NULL,
  task_id orchestration.id NOT NULL,
  route_id orchestration.id NOT NULL,
  workflow_id orchestration.id NOT NULL,
  workflow_version text NOT NULL CHECK (length(workflow_version) BETWEEN 1 AND 64),
  workflow_digest orchestration.digest NOT NULL,
  agent_id orchestration.id NOT NULL,
  asked_by orchestration.person NOT NULL,
  caller orchestration.id NOT NULL,
  correlation_id uuid NOT NULL,
  created_at timestamptz NOT NULL,
  deadline_at timestamptz NOT NULL CHECK (deadline_at > created_at AND deadline_at <= created_at + interval '24 hours'),
  PRIMARY KEY (organization_id, task_id),
  FOREIGN KEY (organization_id, task_id) REFERENCES orchestration.task);

CREATE TABLE orchestration.task_key (
  organization_id orchestration.id NOT NULL,
  key_digest orchestration.keyed_digest NOT NULL,
  operation text NOT NULL CHECK (operation = 'NEW'),
  body_digest orchestration.keyed_digest NOT NULL,
  task_id orchestration.id NOT NULL,
  reply_status integer NOT NULL CHECK (reply_status = 202),
  reply_state orchestration.task_state NOT NULL,
  created_at timestamptz NOT NULL,
  PRIMARY KEY (organization_id, key_digest),
  FOREIGN KEY (organization_id, task_id) REFERENCES orchestration.task);

CREATE TABLE orchestration.task_text (
  organization_id orchestration.id NOT NULL,
  task_id orchestration.id NOT NULL,
  text_id uuid NOT NULL,
  kind text NOT NULL CHECK (kind IN ('ASKED', 'OUTPUT', 'ANSWER')),
  body text NOT NULL CHECK (octet_length(body) <= 8388608),
  body_digest orchestration.keyed_digest NOT NULL,
  reference_list jsonb CHECK (jsonb_typeof(reference_list) = 'array' AND jsonb_array_length(reference_list) BETWEEN 1 AND 16),
  show_until timestamptz,
  created_at timestamptz NOT NULL,
  CHECK ((kind = 'ANSWER') = (reference_list IS NOT NULL) AND (kind = 'ANSWER') = (show_until IS NOT NULL)),
  PRIMARY KEY (organization_id, task_id, text_id),
  FOREIGN KEY (organization_id, task_id) REFERENCES orchestration.task);
CREATE UNIQUE INDEX task_text_one_asked ON orchestration.task_text (organization_id, task_id) WHERE kind = 'ASKED';

CREATE TABLE orchestration.task_work (
  organization_id orchestration.id NOT NULL,
  task_id orchestration.id NOT NULL,
  worker uuid,
  fence bigint NOT NULL CHECK (fence >= 0),
  lease_until timestamptz,
  losses integer NOT NULL CHECK (losses BETWEEN 0 AND 20),
  checkpoint integer NOT NULL CHECK (checkpoint BETWEEN 0 AND 64),
  next_at timestamptz NOT NULL,
  parked_at timestamptz,
  CHECK ((worker IS NULL) = (lease_until IS NULL)),
  PRIMARY KEY (organization_id, task_id),
  FOREIGN KEY (organization_id, task_id) REFERENCES orchestration.task);

CREATE TABLE orchestration.task_step (
  organization_id orchestration.id NOT NULL,
  task_id orchestration.id NOT NULL,
  step_id orchestration.id NOT NULL,
  step_name text NOT NULL CHECK (step_name ~ '^[a-z][a-z0-9-]{0,62}\Z'),
  place integer NOT NULL CHECK (place BETWEEN 1 AND 64),
  try integer NOT NULL CHECK (try BETWEEN 1 AND 101),
  kind text NOT NULL CHECK (kind ~ '^[A-Z][A-Z_]{0,63}\Z'),
  fence bigint NOT NULL,
  intended_at timestamptz NOT NULL,
  outcome text CHECK (outcome IN ('SUCCEEDED', 'FAILED', 'TIMED_OUT', 'OUTCOME_UNKNOWN', 'CANCELED')),
  output_text_id uuid,
  ended_at timestamptz,
  CHECK ((outcome IS NULL) = (ended_at IS NULL)),
  PRIMARY KEY (organization_id, task_id, step_id),
  UNIQUE (organization_id, task_id, place, try),
  FOREIGN KEY (organization_id, task_id) REFERENCES orchestration.task);

CREATE TABLE orchestration.task_ending (
  organization_id orchestration.id NOT NULL,
  task_id orchestration.id NOT NULL,
  word text NOT NULL CHECK (word IN ('ANSWERED', 'NOT_ANSWERED', 'WITHHELD_AT_LAST_CHECK')),
  operation_id uuid NOT NULL,
  retryable boolean NOT NULL,
  reason text,
  last_check_requested_at timestamptz,
  show_for_seconds integer CHECK (show_for_seconds BETWEEN 1 AND 30),
  answer_text_id uuid,
  ended_at timestamptz NOT NULL,
  CHECK ((word = 'NOT_ANSWERED') = (reason IS NOT NULL)),
  CHECK ((word = 'ANSWERED') = (last_check_requested_at IS NOT NULL)
     AND (word = 'ANSWERED') = (show_for_seconds IS NOT NULL)
     AND (word = 'ANSWERED') = (answer_text_id IS NOT NULL)),
  PRIMARY KEY (organization_id, task_id),
  FOREIGN KEY (organization_id, task_id) REFERENCES orchestration.task);

-- One row rule for each table. Without an organization in the transaction nobody sees or writes a row.
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['task', 'task_event', 'task_order', 'task_key', 'task_text', 'task_work', 'task_step', 'task_ending'] LOOP
    EXECUTE format('ALTER TABLE orchestration.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE orchestration.%I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('CREATE POLICY own_tenant ON orchestration.%I FOR ALL TO planeon_ex_orchestration_owner, '
      'planeon_ex_orchestration_api, planeon_ex_orchestration_worker '
      'USING (organization_id = current_setting(''planeon.organization_id'', true)) '
      'WITH CHECK (organization_id = current_setting(''planeon.organization_id'', true))', t);
  END LOOP;
END $$;

-- Texts by their kind: the api puts in what was asked and reads answers alone, the worker never puts in what was asked.
CREATE POLICY api_reads_answers ON orchestration.task_text AS RESTRICTIVE FOR SELECT TO planeon_ex_orchestration_api
  USING (kind = 'ANSWER');
CREATE POLICY api_puts_asked ON orchestration.task_text AS RESTRICTIVE FOR INSERT TO planeon_ex_orchestration_api
  WITH CHECK (kind = 'ASKED');
CREATE POLICY worker_puts_no_asked ON orchestration.task_text AS RESTRICTIVE FOR INSERT TO planeon_ex_orchestration_worker
  WITH CHECK (kind <> 'ASKED');

CREATE FUNCTION orchestration.task_guard() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.state <> 'TASK_STATE_SUBMITTED' OR NEW.version <> 1 THEN
      RAISE EXCEPTION 'a new task is SUBMITTED with version 1';
    END IF;
    RETURN NEW;
  END IF;
  IF OLD.state IN ('TASK_STATE_COMPLETED', 'TASK_STATE_FAILED', 'TASK_STATE_CANCELED', 'TASK_STATE_REJECTED') THEN
    RAISE EXCEPTION 'an ended task never changes';
  END IF;
  IF NEW.version <> OLD.version + 1 OR NEW.state = OLD.state THEN
    RAISE EXCEPTION 'each change of the state raises the version by one';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER task_guard BEFORE INSERT OR UPDATE ON orchestration.task
  FOR EACH ROW EXECUTE FUNCTION orchestration.task_guard();

CREATE FUNCTION orchestration.task_event_guard() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF (current_user = 'planeon_ex_orchestration_api') <> (NEW.sequence = 1) THEN
    RAISE EXCEPTION 'the api role writes the first event alone, the worker role all others';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER task_event_guard BEFORE INSERT ON orchestration.task_event
  FOR EACH ROW EXECUTE FUNCTION orchestration.task_event_guard();

CREATE FUNCTION orchestration.work_guard() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF NEW.fence < OLD.fence OR NEW.checkpoint < OLD.checkpoint THEN
    RAISE EXCEPTION 'fence and checkpoint never fall';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER work_guard BEFORE UPDATE ON orchestration.task_work
  FOR EACH ROW EXECUTE FUNCTION orchestration.work_guard();

CREATE FUNCTION orchestration.step_guard() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.outcome IS NOT NULL OR NEW.output_text_id IS NOT NULL THEN
      RAISE EXCEPTION 'a step is written before it runs, without an outcome';
    END IF;
  ELSIF OLD.outcome IS NOT NULL THEN
    RAISE EXCEPTION 'the outcome of a step is written once';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER step_guard BEFORE INSERT OR UPDATE ON orchestration.task_step
  FOR EACH ROW EXECUTE FUNCTION orchestration.step_guard();

-- The only way a text goes: the task has ended, and an answer's time is over. No answer has more than 30 seconds: if more are left,
-- the clock was set back, and the text would come up again when that time comes by once more.
CREATE FUNCTION orchestration.delete_task_texts(p_task_id text) RETURNS bigint
  LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE n pg_catalog.int8;
BEGIN
  IF NOT EXISTS (SELECT 1 FROM orchestration.task WHERE task_id = p_task_id AND state IN
      ('TASK_STATE_COMPLETED', 'TASK_STATE_FAILED', 'TASK_STATE_CANCELED', 'TASK_STATE_REJECTED')) THEN
    RAISE EXCEPTION 'the task has not ended';
  END IF;
  DELETE FROM orchestration.task_text
    WHERE task_id = p_task_id AND (kind <> 'ANSWER' OR show_until <= clock_timestamp()
      OR show_until > clock_timestamp() + interval '30 seconds');
  GET DIAGNOSTICS n = ROW_COUNT;
  RETURN n;
END $$;

REVOKE ALL ON ALL FUNCTIONS IN SCHEMA orchestration FROM PUBLIC;
GRANT EXECUTE ON FUNCTION orchestration.delete_task_texts(text) TO planeon_ex_orchestration_worker;

GRANT SELECT, INSERT ON orchestration.task, orchestration.task_event, orchestration.task_order, orchestration.task_key,
  orchestration.task_text TO planeon_ex_orchestration_api;
GRANT SELECT ON orchestration.task_ending TO planeon_ex_orchestration_api;

GRANT SELECT ON orchestration.task, orchestration.task_order TO planeon_ex_orchestration_worker;
GRANT UPDATE (state, version, updated_at) ON orchestration.task TO planeon_ex_orchestration_worker;
GRANT SELECT, INSERT ON orchestration.task_event, orchestration.task_text, orchestration.task_work,
  orchestration.task_step, orchestration.task_ending TO planeon_ex_orchestration_worker;
GRANT UPDATE (worker, fence, lease_until, losses, checkpoint, next_at, parked_at)
  ON orchestration.task_work TO planeon_ex_orchestration_worker;
GRANT UPDATE (outcome, output_text_id, ended_at) ON orchestration.task_step TO planeon_ex_orchestration_worker;

RESET ROLE;
DO $$
BEGIN
  EXECUTE format('REVOKE CREATE ON DATABASE %I FROM planeon_ex_orchestration_owner', current_database());
END $$;

COMMIT;
