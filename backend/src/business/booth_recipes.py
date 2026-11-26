from .shift_recipes import *  # noqa: F401,F403
from . import shift_recipes as rules

BoothRecipeService = rules.RecipeBoard
RecipeService = rules.RecipeBoard
create_booth_recipe = rules.plan_booth_recipe
calculate_booth_recipe = rules.plan_booth_recipe
