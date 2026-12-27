CREATE TABLE IF NOT EXISTS payments (
	id INTEGER PRIMARY KEY AUTOINCREMENT,
	chain_id TEXT NOT NULL,
	user_id INTEGER NOT NULL,
	address TEXT NOT NULL,
	amount TEXT NOT NULL,
	balance_before TEXT NOT NULL,
	sender TEXT NOT NULL,
	nonce INTEGER NOT NULL,
	tx TEXT NOT NULL,
	tx_hash TEXT NOT NULL,
	status TEXT NOT NULL CHECK (status IN ('sent', 'paid', 'failed', 'void')),
	created REAL NOT NULL
)
