SELECT origin, address, seed
FROM accounts
WHERE chain_id = ? AND user_id = ?
ORDER BY origin = 'new' DESC
LIMIT 1
