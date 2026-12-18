-- Instagram: a job every 12 minutes at most (was 15), so 120 a day, to clear bulk pastes faster. 104 post loads in a
-- day were fine and about 175 got the account rate limited on 16 Dec 2026. If crawls start getting 429 again, put it
-- back to 900. Only the gap is set, so a paused Instagram stays paused
INSERT INTO site_limits (site, max_running, min_gap_seconds) VALUES ('instagram.com', 3, 720)
    ON CONFLICT (site) DO UPDATE SET min_gap_seconds = 720;
