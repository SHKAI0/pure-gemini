---
trigger: always_on
---
All monetary calculations in production modules must use `decimal.Decimal` with explicit `ROUND_HALF_UP` rounding rather than IEEE-754 `float`.
