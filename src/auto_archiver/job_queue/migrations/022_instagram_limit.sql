-- Instagram: 3 at once (was 2), to clear bulk pastes faster. Each job's WACZ crawl uses the logged-in profile.tar.gz,
-- so if crawls start coming back logged out, put it back to 2. Already set by hand on the live database on 7 Dec 2026
INSERT INTO site_limits (site, max_running) VALUES ('instagram.com', 3)
    ON CONFLICT (site) DO UPDATE SET max_running = 3;
