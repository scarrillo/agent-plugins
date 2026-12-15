---
mode: append    # default (combines with built-in defaults); use `replace` to ignore defaults
---

## Project-specific rules

- **Multi-tenant isolation** — flag queries on shared tables without
  an explicit tenant filter or verified RLS policy.
- **Migration safety** — flag schema changes on tables >1M rows
  without a backfill and locking plan.
