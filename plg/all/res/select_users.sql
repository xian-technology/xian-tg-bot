SELECT user_id FROM wallets WHERE user_id IS NOT ?1
UNION
SELECT user_id FROM accounts WHERE user_id IS NOT ?1
