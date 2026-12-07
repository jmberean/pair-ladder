"""The plan's live maker (plan_v2.md sections 5 and 7), run under the $10 guard.

Second agreed exception to the gates (CLAUDE.md, 2026-12-06). Modules:
  params      section 9 parameters, from config/live_us.toml [live]
  index_feed  in-process BRTI proxy: 1 s prints, 20 ms nowcast, sigma, nowcast residuals
  (venue books: venues/pm_us/books.py, from the markets WebSocket, with staleness rules)
  fair        fair value (7.3): exact discrete grid, blended with the market
  quoter      quotes and the no-quote rules (7.4)
  exits       exit manager (7.5)
  risk        breakers and kill switches (7.6)
  app         the event loop that ties them to the venue (7.7)
"""
