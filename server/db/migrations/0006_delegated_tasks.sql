-- Tasks the coach hands off (delegate/). One row per task; the job `delegate.run` fills it.
--
-- status: queued -> running -> needs_approval (a draft waits for the phone) | needs_you
--         (the agent could not do it safely) | failed; then sent | discarded after the user
--         decides on a draft.
-- result: {"draft": {"draft_id", "to", "subject", "body", "thread_id"}, "steps": [...]}

CREATE TABLE IF NOT EXISTS delegated_tasks (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    task        text NOT NULL,
    kind        text NOT NULL,
    status      text NOT NULL DEFAULT 'queued' CHECK (status IN (
                    'queued', 'running', 'needs_approval', 'needs_you', 'failed',
                    'sent', 'discarded')),
    summary     text NOT NULL DEFAULT '',
    result      jsonb NOT NULL DEFAULT '{}'::jsonb,
    error       text,
    seen        boolean NOT NULL DEFAULT false  -- the coach has mentioned the outcome
);

CREATE INDEX IF NOT EXISTS delegated_tasks_created_idx ON delegated_tasks (created_at DESC);
