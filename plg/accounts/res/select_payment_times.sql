SELECT created FROM payments WHERE status IS NOT 'void' AND created > ?
