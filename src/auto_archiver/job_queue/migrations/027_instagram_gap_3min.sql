-- Instagram: a job every 3 minutes at most (was 12), to clear bulk pastes faster. That allows up to 480 a day, above
-- the about 175 post loads that got the account rate limited on 16 Dec 2026, so the instagram_paused alert is the
-- guard: watch the daily crawl count and 429s, and put it back to 720 if crawls start getting 429 again. Only the gap
-- is set, so a paused Instagram stays paused
INSERT INTO site_limits (site, max_running, min_gap_seconds) VALUES ('instagram.com', 3, 180)
    ON CONFLICT (site) DO UPDATE SET min_gap_seconds = 180;
