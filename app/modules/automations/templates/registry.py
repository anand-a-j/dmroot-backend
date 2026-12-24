# In-memory registry mapping `(platform, slug)` -> `BaseAutomationTemplate`.


# WHY IT EXISTS:
#     1. Matches the database constraint `UNIQUE (platform, slug)` on
#        `automation_templates`, so `('instagram', 'keyword_reply')` and
#        `('whatsapp', 'keyword_reply')` coexist cleanly with totally different
#        Pydantic schemas and compiled plans!
#     2. Prevents unregistered or injected template slugs from ever running.
#     3. Keeps template lookup O(1) with zero dynamic module imports or `eval`.


# WHY WE NEED IT:
#     1. Different platforms can have templates with the same name.
#        For example:
#            ('instagram', 'keyword_reply')
#            ('whatsapp', 'keyword_reply')

#        They are different templates and can have different configurations
#        and execution logic.

#     2. Only templates registered by our backend can be used.
#        If someone requests a template that doesn't exist, we reject it.

#     3. Python dictionaries make finding templates very fast.
#        We don't need to search through every template one by one.

#     4. We never load Python code or execute code based on user-provided
#        template names. We only use templates already registered in Python.

from __future__ import annotations

from app.core.exceptions import NotFoundException
from app.modules.automations.templates.base import BaseAutomationTemplate


class TemplateRegistry:
    def __init__(self) -> None:
        self._templates: dict[tuple[str, str], BaseAutomationTemplate] = {}

    def register(self, template: BaseAutomationTemplate) -> None:
        key = (
            template.metadata.platform.strip().lower(),
            template.metadata.slug.strip().lower(),
        )
        existing = self._templates.get(key)
        if existing is not None and type(existing) is not type(template):
            raise ValueError(
                f"Conflicting template already registered for {key[0]}/{key[1]}"
            )
        self._templates[key] = template

    def get(self, platform: str, slug: str) -> BaseAutomationTemplate:
        key = (platform.strip().lower(), slug.strip().lower())
        template = self._templates.get(key)
        if template is None:
            raise NotFoundException(
                f"Automation template '{platform}/{slug}' is not registered"
            )
        return template

    def find(self, platform: str, slug: str) -> BaseAutomationTemplate | None:
        return self._templates.get((platform.strip().lower(), slug.strip().lower()))

    def list_all(self, *, platform: str | None = None) -> list[BaseAutomationTemplate]:
        if platform is None:
            return list(self._templates.values())
        target = platform.strip().lower()
        return [t for (plat, _), t in self._templates.items() if plat == target]


template_registry = TemplateRegistry()
