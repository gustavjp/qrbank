from pathlib import Path

from fastapi.templating import Jinja2Templates


templates = Jinja2Templates(directory=str(Path(__file__).with_name("templates")))


_ACTION_CATEGORY_LABELS = {
    "general": "General",
    "behavior_positive": "Positive Behavior",
    "behavior_negative": "Negative Behavior",
}


def action_category_label(kind: str) -> str:
    return _ACTION_CATEGORY_LABELS.get(kind, kind.replace("_", " ").title())


templates.env.filters["action_category_label"] = action_category_label
