- An FTDI gpio channel whose outputs could not be restored after a power cycle,
  because another process held it, was marked as set up anyway. Every later
  command then skipped the restore and left its pins floating HIGH. The open
  now fails, so the next one restores the outputs.
