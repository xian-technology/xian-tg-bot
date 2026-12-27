INSERT INTO accounts (chain_id, user_id, origin, address, seed)
VALUES (?, ?, ?, ?, ?)
ON CONFLICT DO NOTHING
