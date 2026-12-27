CREATE TABLE IF NOT EXISTS accounts (
	chain_id TEXT NOT NULL,
	user_id INTEGER NOT NULL,
	origin TEXT NOT NULL CHECK (origin IN ('new', 'upgrade')),
	address TEXT NOT NULL,
	seed TEXT NOT NULL,
	date_time DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (chain_id, user_id, origin)
)
