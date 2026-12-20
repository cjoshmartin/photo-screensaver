-- The photo screensaver keeps showing over the lock screen. 1 means drawn above it only: every key,
-- click and fingerprint still goes to the lock screen. (2 would let it take input; don't.)
hl.layer_rule({ match = { namespace = "^photo-screensaver$" }, above_lock = 1, no_anim = true })
