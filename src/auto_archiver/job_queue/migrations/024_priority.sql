-- A row whose status the user set to Priority (see specs/priority.md): claim_job takes priority jobs first, then the
-- usual order. Stays set through retries and site pauses
ALTER TABLE jobs ADD COLUMN priority boolean NOT NULL DEFAULT false;
