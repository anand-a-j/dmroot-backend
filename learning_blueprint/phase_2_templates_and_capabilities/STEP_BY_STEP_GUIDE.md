# Phase 2 — Template Foundation, Capability System & Instagram Policy

> **Goal:** Build the reusable, platform-agnostic **Template Registry** and **Capability / Policy Engine**, register DMRoot's first template (**Instagram Comment-to-DM v1**), and expose `GET /api/v1/automations/templates` so the frontend can render dynamic template configuration forms.
>
> **Important:** Nothing in this folder is auto-wired. Read each numbered file in order, understand the `WHERE / WHAT / WHY` comments, and manually add it to `app/` and `tests/`.

---

## Mental Model: How Phase 2 Separates Shared Core from Platform Plugins

```text
app/modules/automations/          (SHARED CORE — knows NOTHING about Meta or Telegram!)
  enums.py                        Shared statuses & types
  capabilities.py                 Abstract PlatformPolicyEvaluator + PlatformPolicyRegistry
  templates/
    base.py                       BaseAutomationTemplate + CompiledWorkflowPlan + CompiledStep
    registry.py                   TemplateRegistry keyed by (platform, slug)
  template_schemas.py             Frontend template discovery DTOs
  template_repository.py          Raw SQL reading `automation_templates`
  template_service.py             Combines DB metadata + Python JSON Schema + live account eligibility

app/modules/instagram/            (INSTAGRAM PLUGIN — registers into the shared core at startup!)
  capabilities.py                 Official IG capabilities, permission maps, & unsupported notices
  policy.py                       InstagramPolicyEvaluator (token, scopes, webhooks, 7-day window)
  templates/
    comment_to_dm.py              CommentToDmConfigV1 (Pydantic) + compile_plan()
  bootstrap.py                    Calls registry.register(...) once at FastAPI & Celery startup
```

### Why This Architecture Matters
1. **Zero circular imports**: `automations` defines abstract interfaces (`BaseAutomationTemplate`, `PlatformPolicyEvaluator`). `instagram` imports `automations` and registers itself at startup (`bootstrap.py`). `automations` NEVER imports `instagram`!
2. **Adding WhatsApp or Telegram later** means adding `app/modules/whatsapp/bootstrap.py` and registering its policy + templates—zero changes to `app/modules/automations/`.
3. **No arbitrary code/eval from DB**: `automation_templates` stores metadata and availability (`is_enabled`); trusted Pydantic schemas and `compile_plan()` live strictly in Python.

---

## Step-by-Step Implementation Order

| Step | Reference File (Read Here) | Real Target Path (Create Manually Here) | Purpose |
|---|---|---|---|
| **0** | *(Small helper in `02_automations_capabilities.py` header)* | `app/modules/connected_accounts/repository.py` | Add `get_capability_context()` (reads scopes, auth_flow, expiry, webhook status — NEVER token ciphertext!) |
| **1** | `01_automations_enums.py` | `app/modules/automations/enums.py` | Shared `StrEnum` definitions (also create empty `__init__.py` files in `automations/`, `automations/templates/`, `instagram/`, `instagram/templates/`) |
| **2** | `02_automations_capabilities.py` | `app/modules/automations/capabilities.py` | `AccountCapabilityContext`, `CapabilityRequirement`, `EligibilityCheckResult`, `PlatformPolicyEvaluator` ABC, `PlatformPolicyRegistry` |
| **3** | `03_templates_base.py` | `app/modules/automations/templates/base.py` | `CompiledStep`, `CompiledWorkflowPlan`, `TemplateMetadata`, `BaseAutomationTemplate` ABC |
| **4** | `04_templates_registry.py` | `app/modules/automations/templates/registry.py` | `TemplateRegistry` keyed by `(platform, slug)` |
| **5** | `05_instagram_capabilities.py` | `app/modules/instagram/capabilities.py` | Official IG capability catalog, `instagram_login` vs `unified` permission map, explicit Follow Gate restriction |
| **6** | `06_instagram_policy.py` | `app/modules/instagram/policy.py` | `InstagramPolicyEvaluator` (account active, token expiry, scopes, webhook subscription, 7-day private reply window) |
| **7** | `07_instagram_comment_to_dm_template.py` | `app/modules/instagram/templates/comment_to_dm.py` | `CommentToDmConfigV1` Pydantic validation + `compile_plan()` |
| **8** | `08_instagram_bootstrap.py` | `app/modules/instagram/bootstrap.py` (+ call in `app/main.py` & `app/workers/runtime.py`) | Registers Instagram policy & templates cleanly at startup |
| **9** | `09_template_schemas.py` | `app/modules/automations/template_schemas.py` | Frontend discovery response models (JSON Schema + capabilities + eligibility) |
| **10** | `10_template_repository.py` | `app/modules/automations/template_repository.py` | Parameterized raw SQL queries on `automation_templates` |
| **11** | `11_template_service.py` | `app/modules/automations/template_service.py` | Merges DB catalog + Python registry + optional live account eligibility check |
| **12** | `12_test_phase_2_templates_and_capabilities.py` | `tests/unit/test_automation_templates_and_policy.py` | Unit tests verifying schema validation, XSS/URL blocking, `compile_plan`, and IG policy rules |

> **Note on Router Mounting:** The HTTP route `GET /api/v1/automations/templates` is included right at the top of `app/modules/automations/router.py` in **Phase 3** (so you create `router.py` once without editing it twice).

---

## Verification Checklist After Implementing Phase 2

1. **Run the Phase 2 unit tests** (no database needed!):
   ```powershell
   .\.venv\Scripts\python.exe -m pytest tests/unit/test_automation_templates_and_policy.py -v
   ```
2. **Verify startup bootstrap registers Instagram cleanly**:
   ```powershell
   $env:META_API_VERSION='v22.0'
   .\.venv\Scripts\python.exe -c "from app.modules.instagram.bootstrap import register_instagram_plugin; register_instagram_plugin(); from app.modules.automations.templates.registry import template_registry; from app.modules.automations.capabilities import platform_policy_registry; print('templates:', [(t.metadata.platform, t.metadata.slug) for t in template_registry.list_all()]); print('policies:', platform_policy_registry.list_platforms())"
   ```
   Expected output:
   `templates: [('instagram', 'comment_to_dm')]`
   `policies: ['instagram']`
