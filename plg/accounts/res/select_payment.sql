SELECT id, address, amount, balance_before, sender, nonce, tx, tx_hash, status
FROM payments
WHERE chain_id = ? AND user_id = ? AND status IN ('sent', 'paid')
