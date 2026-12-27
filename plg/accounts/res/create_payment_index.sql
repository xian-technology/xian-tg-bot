CREATE UNIQUE INDEX IF NOT EXISTS one_payment_per_user
ON payments (chain_id, user_id)
WHERE status IN ('sent', 'paid')
