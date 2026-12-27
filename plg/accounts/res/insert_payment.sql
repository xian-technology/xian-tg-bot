INSERT INTO payments
(chain_id, user_id, address, amount, balance_before, sender, nonce, tx, tx_hash, status, created)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'sent', ?)
RETURNING id, address, amount, balance_before, sender, nonce, tx, tx_hash, status
