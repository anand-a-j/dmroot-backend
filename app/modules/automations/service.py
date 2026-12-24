# WHAT THIS CODE DOES:
#     Orchestrates all Automation CRUD & lifecycle business workflows:
#       - `create_automation`: verifies account ownership, enabled template,
#         platform compatibility, and strict Pydantic config validation; saves draft.
#       - `get_automation` / `list_automations`: tenant-isolated reads.
#       - `update_automation`: validates new config; if active, re-verifies
#         connected account capabilities before committing!
#       - `activate_automation`: inside ONE PostgreSQL transaction:
#           1. Locks automation row `FOR UPDATE`
#           2. Validates status transition (`draft`/`paused` -> `active`)
#           3. Re-validates config against template schema
#           4. Runs `PlatformPolicyEvaluator` (active account, valid token,
#              webhook subscribed, required OAuth scopes present!)
#           5. Atomically enforces billing static limit (`ig.automations_active`)
#              via `entitlement_service.enforce_static_limit_in_tx`
#              (uses `pg_advisory_xact_lock` so concurrent requests cannot race!)
#           6. Updates status to `active` and commits.
#       - `pause_automation` / `delete_automation`: transactional state transitions.

# WHY IT EXISTS:
#     Centralizes every authorization, validation, capability, and quota rule in
#     the service layer—routers remain thin HTTP adapters and never touch SQL!
