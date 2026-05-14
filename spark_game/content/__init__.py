"""Curated target databases for the 20Q game (companies, animals, foods).

Each submodule contains a `*_FACTS` dict (used by `prompts.py` to render
the [FACTS] block injected into the judge's system prompt) and a
`pick_*` function (used by `app.py` to choose a random target).
"""

from .animals import ANIMAL_FACTS, ANIMALS, pick_animal
from .companies import (
    INFERACT_PROBABILITY,
    TECH_COMPANIES,
    TECH_COMPANY_FACTS,
    TECH_PRODUCT_FEATURES,
    pick_tech_company,
)
from .foods import FOOD_FACTS, FOODS, pick_food

__all__ = [
    "ANIMAL_FACTS",
    "ANIMALS",
    "FOOD_FACTS",
    "FOODS",
    "INFERACT_PROBABILITY",
    "TECH_COMPANIES",
    "TECH_COMPANY_FACTS",
    "TECH_PRODUCT_FEATURES",
    "pick_animal",
    "pick_food",
    "pick_tech_company",
]
