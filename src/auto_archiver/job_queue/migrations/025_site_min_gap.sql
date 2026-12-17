-- The least time between two of a site's jobs starting, so an account's requests are spread out rather than only
-- limited to so many at once. 0 is no gap
ALTER TABLE site_limits ADD COLUMN min_gap_seconds int NOT NULL DEFAULT 0;

-- When the job was last claimed, set on every claim (started_at is only the first), so a job claimed again after a
-- deploy or a lost worker counts toward its site's gap too
ALTER TABLE jobs ADD COLUMN claimed_at timestamptz;

-- Instagram: a job every 15 minutes at most, so 96 a day. Each job's WACZ crawl loads the page as the logged-in account,
-- and on 16 Dec 2026 about 175 post loads in a day (104 the day before) got that account's direct /p/ loads rate
-- limited. Only the gap is set, so a paused Instagram stays paused
INSERT INTO site_limits (site, max_running, min_gap_seconds) VALUES ('instagram.com', 3, 900)
    ON CONFLICT (site) DO UPDATE SET min_gap_seconds = 900;
