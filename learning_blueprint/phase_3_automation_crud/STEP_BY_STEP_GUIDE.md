# Phase 3 — Automation Management CRUD, Lifecycle & Billing Quotas

> **Goal:** Build the full customer-facing Automation Management module: create drafts, list/filter, inspect, update, activate (with real-time capability checks + atomic `ig.automations_active` quota locking), pause, and soft-delete—with full tenant isolation and RBAC.
>
> **Important:** Complete **Phase 2** first (Phase 3 imports `enums.py`, `capabilities.py`, `templates/`, `template_repository.py`, and `template_service.py`). Nothing in this folder is auto-wired into `app/`.

---

## Lifecycle State Machine & Safety Guarantees

```text
                POST /automations
                       |
                       v
                    [draft]  ----------DELETE---------->  [archived] (deleted_at set)
                       |                                       ^
        POST /activate |  (validates config + IG scopes +      |
                       |   atomic ig.automations_active lock)  |
                       v                                       |
                   [active]  ----------DELETE------------------+
                     |   ^                                     |
        POST /pause  |   |  POST /activate                     |
                     v   |                                     |
                   [paused]  ----------DELETE------------------+
                       ^
                       | (after review/fix)
                  [disabled] ----------DELETE------------------+
```

### Key Production Rules Implemented Here
1. **Drafts don't consume quota; Activation does**: Creating an automation always starts as `draft`. Only `POST /api/v1/automations/{id}/activate` acquires the transactional PostgreSQL advisory lock (`entitlement_service.enforce_static_limit_in_tx`) and verifies `active_count + 1 <= limit` (`ig.automations_active`).
2. **Concurrent activation race prevention**: If an admin clicks "Activate" on 5 automations at once while their plan allows 2, `pg_advisory_xact_lock(org_id, "ig.automations_active")` serializes them inside PostgreSQL so **at most 2** become `active` and the remaining 3 cleanly receive `403 QUOTA_EXCEEDED`.
3. **Zero client trust**: `org_id` always comes from `current_user.org_id`; `platform` always comes from the verified `connected_accounts` row; `extra="forbid"` rejects any forged fields.
4. **Live safety on active edits**: Editing `config` on an already-`active` automation re-runs both Pydantic validation AND `PlatformPolicyEvaluator` so a customer can't enable an action (like Public Reply) their account lacks scopes for.

---

## Step-by-Step Implementation Order

| Step | Reference File (Read Here) | Real Target Path (Add Manually Here) | Purpose |
|---|---|---|---|
| **1** | `01_automations_policies.py` | `app/modules/automations/policies.py` | Allowed lifecycle transitions + platform -> active-automation billing feature mapping |
| **2** | `02_automations_schemas.py` | `app/modules/automations/schemas.py` | Pydantic request/response DTOs (`extra="forbid"` on writes) |
| **3** | `03_automations_repository.py` | `app/modules/automations/repository.py` | Parameterized raw SQL CRUD, `FOR UPDATE` locking, safe explicit `config` JSONB parsing, authoritative active counter |
| **4** | `04_automations_service.py` | `app/modules/automations/service.py` | Full business logic: draft creation, updates, transactional activation with capability + billing quota checks, pause, soft delete |
| **5** | `05_automations_router.py` | `app/modules/automations/router.py` | All `/api/v1/automations/*` endpoints (`GET /templates` BEFORE `/{automation_id}`!) |
| **6** | *(2-line router mount below)* | `app/api/v1/router.py` | Include `automations_router` in `api_router_v1` |
| **7** | `06_test_phase_3_automation_crud_and_quotas.py` | `tests/api/test_automations_crud_and_security.py` | Full API, RBAC, tenant-isolation, capability-gate & concurrent-activation tests |

### Step 6: Mount `automations_router` in `app/api/v1/router.py`

Add these two lines to `app/api/v1/router.py`:
```python
from app.modules.automations.router import router as automations_router
...
api_router_v1.include_router(automations_router)
```

---

## Verification Checklist After Implementing Phase 3

1. **Check OpenAPI shows all 8 automation endpoints**:
   ```powershell
   $env:META_API_VERSION='v22.0'
   .\.venv\Scripts\python.exe -c "from app.main import app; print('\n'.join(f'{list(m.keys())} {p}' for p, m in sorted(app.openapi()['paths'].items()) if 'automations' in p))"
   ```
   Expected routes:
   - `GET /api/v1/automations/templates`
   - `GET /api/v1/automations`
   - `POST /api/v1/automations`
   - `GET /api/v1/automations/{automation_id}`
   - `PATCH /api/v1/automations/{automation_id}`
   - `DELETE /api/v1/automations/{automation_id}`
   - `POST /api/v1/automations/{automation_id}/activate`
   - `POST /api/v1/automations/{automation_id}/pause`

2. **Run the entire test suite (billing + Phase 1 DB constraints + Phase 2 unit + Phase 3 CRUD/concurrency/security)**:
   ```powershell
   .\.venv\Scripts\python.exe -m pytest tests -v
   ```

Once everything is green, let me know and we will deliver **Phase 4 (Shared Execution Engine)** and **Phase 5 (Instagram Comment-to-DM End-to-End)**!
