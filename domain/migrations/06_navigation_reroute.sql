-- 导航凭证复核与改道：原凭证保留所选原厕与版本锚点，改道签发的新凭证回链原证。
ALTER TABLE access_requests ADD COLUMN reroute_of TEXT REFERENCES access_requests(request);

CREATE TABLE IF NOT EXISTS navigation_reroutes (
    request TEXT PRIMARY KEY REFERENCES access_requests(request),
    reroute_request TEXT NOT NULL UNIQUE REFERENCES access_requests(request),
    selected TEXT NOT NULL REFERENCES facilities(facility),
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_access_requests_selected ON access_requests(selected);
CREATE INDEX IF NOT EXISTS idx_access_requests_state ON access_requests(state);
