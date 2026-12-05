"""Site-4 visual direction and hero layout (pure, deterministic, model-free).

The direction is classified ONCE, at initial content generation, from the founder's own idea
text; both it and the hero layout are then pinned in the release's render_config (see
site_model). Nothing here runs again during a build retry, Arena re-render, improvement draft,
restore or rollback: those read the pins. All ids are repository-owned; an unknown id is an
error (`check_direction`, `check_layout`), never silently replaced.

Tie-break rule: the direction with strictly the most distinct keyword hits wins; a tie for the
top score, or no hit at all, is `neutral`.
"""

import re
import unicodedata

HOSPITALITY = "hospitality"
TECH = "tech"
SERVICES = "services"
NEUTRAL = "neutral"
DIRECTIONS = (HOSPITALITY, TECH, SERVICES, NEUTRAL)

SPLIT = "split"
CENTERED = "centered"
EDITORIAL = "editorial"
HERO_LAYOUTS = (SPLIT, CENTERED, EDITORIAL)

# Fixed default hero layout per direction. Chosen with the direction, then pinned.
DEFAULT_LAYOUT = {HOSPITALITY: EDITORIAL, TECH: SPLIT, SERVICES: CENTERED, NEUTRAL: CENTERED}

_KEYWORDS: dict[str, tuple[str, ...]] = {
    HOSPITALITY: (
        "food", "restaurant", "cafe", "bakery", "baker", "tiffin", "catering", "caterer",
        "kitchen", "meal", "homemade", "chef", "snack", "juice", "coffee", "tea", "sweet",
        "dessert", "cake", "pizza", "biryani", "thali", "dabba", "hotel", "homestay", "bar",
        "dining", "menu", "grocery", "farm", "organic", "pickle", "chocolate", "ice cream",
    ),
    TECH: (
        "app", "saas", "software", "platform", "ai", "api", "dashboard", "automation",
        "analytics", "cloud", "fintech", "chatbot", "plugin", "browser extension", "crm",
        "erp", "data", "machine learning", "no-code", "workflow", "online tool", "mobile app",
        "web app", "digital product", "devops", "cybersecurity", "startup tool",
    ),
    SERVICES: (
        "consulting", "consultant", "consultancy", "agency", "studio", "design", "freelance",
        "legal", "lawyer", "law firm", "accounting", "accountant", "coaching", "coach",
        "tutor", "tutoring", "training", "photography", "photographer", "architecture",
        "advisory", "marketing", "branding", "portfolio", "therapy", "counselling",
        "copywriting", "video production", "interior",
    ),
}  # fmt: skip


def _pattern(words: tuple[str, ...]) -> re.Pattern[str]:
    alternation = "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True))
    return re.compile(rf"(?<![a-z0-9])(?:{alternation})(?:s|es)?(?![a-z0-9])")


_PATTERNS = {direction: _pattern(words) for direction, words in _KEYWORDS.items()}


def _normalize(*texts: str | None) -> str:
    joined = " ".join(t for t in texts if t)
    return " ".join(unicodedata.normalize("NFKC", joined).casefold().split())


def classify_direction(idea_text: str | None, target_customer: str | None = None) -> str:
    """The visual direction for a business: deterministic, case-insensitive, normalized."""
    text = _normalize(idea_text, target_customer)
    scores = {d: len(set(_PATTERNS[d].findall(text))) for d in _PATTERNS}
    best = max(scores.values())
    winners = [d for d, s in scores.items() if s == best]
    return winners[0] if best > 0 and len(winners) == 1 else NEUTRAL


def layout_for(direction: str) -> str:
    """The hero layout chosen alongside a direction (fixed table, then pinned)."""
    return DEFAULT_LAYOUT[check_direction(direction)]


def check_direction(value: object) -> str:
    if not isinstance(value, str) or value not in DIRECTIONS:
        raise ValueError(f"visual_direction must be one of {', '.join(DIRECTIONS)}")
    return value


def check_layout(value: object) -> str:
    if not isinstance(value, str) or value not in HERO_LAYOUTS:
        raise ValueError(f"hero_layout must be one of {', '.join(HERO_LAYOUTS)}")
    return value
