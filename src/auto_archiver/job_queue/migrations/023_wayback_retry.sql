-- For job_queue/wayback_retry.py, which sends Wayback's Save Page Now the URL again when it failed in the job for a
-- reason that may pass (IA unreachable, a 5xx, 429 or 401, or the save job failing). NULL for every other job.
-- wayback_retry_url: the URL the enricher sent (cleaned, with a punycode hostname), as it can differ from jobs.url
-- wayback_retries_left: nights left, set to 3 by the worker, NULL once IA has accepted it, 0 once it has given up
-- wayback_retried_at: when the script last tried it, for the morning report and dashboard
ALTER TABLE jobs
    ADD COLUMN wayback_retry_url text,
    ADD COLUMN wayback_retries_left smallint,
    ADD COLUMN wayback_retried_at timestamptz;
