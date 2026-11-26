from fastapi import APIRouter, Depends, Request

from src.routes.dependencies import current_account, reviewer
from src.services import booth_workflow

router = APIRouter(dependencies=[Depends(current_account)])


def staff(account=Depends(current_account)):
    if account.role not in {"analyst", "reviewer"}:
        from fastapi import HTTPException
        raise HTTPException(403, "仅分析员或复核员可以登记、更正和试算。")
    return account


async def json_body(request: Request) -> dict:
    if not request.headers.get("content-type", "").startswith("application/json"):
        return {}
    try:
        body = await request.json()
    except Exception:
        return {}
    return body if isinstance(body, dict) else {"items": body}


@router.get("/booth-workspace")
def workspace_state():
    return booth_workflow.snapshot()


@router.get("/retests")
def list_retests():
    return booth_workflow.list_collection("measurements")


@router.post("/retests", status_code=201)
async def create_retest(request: Request, account=Depends(staff)):
    body = await json_body(request)
    if isinstance(body, dict) and isinstance(body.get("items"), list):
        return [booth_workflow.register_retest(item, account.email) for item in body["items"]]
    return booth_workflow.register_retest(body, account.email)


@router.get("/shifts")
def list_shifts():
    return booth_workflow.list_collection("shifts")


@router.post("/shifts", status_code=201)
async def create_shift(request: Request, account=Depends(staff)):
    return booth_workflow.add_shift(await json_body(request), account.email)


@router.post("/calibrations")
async def calibrate(request: Request, account=Depends(staff)):
    return booth_workflow.calibration(await json_body(request))


@router.post("/shift-calibration")
async def shift_calibration(request: Request, account=Depends(staff)):
    return booth_workflow.calibration(await json_body(request))


@router.post("/recipes/plan")
@router.post("/booth-recipes/plan")
@router.post("/booth/recipes/plan")
async def plan_recipe(request: Request, account=Depends(staff)):
    return booth_workflow.plan(await json_body(request))


@router.get("/recipes")
@router.get("/booth-recipes")
@router.get("/booth/recipes")
def list_recipes(booth_id: str | None = None):
    return booth_workflow.list_recipes(booth_id)


@router.post("/recipes", status_code=201)
@router.post("/booth-recipes", status_code=201)
@router.post("/booth/recipes", status_code=201)
async def create_recipe(request: Request, account=Depends(staff)):
    return booth_workflow.create_recipe(await json_body(request), account.email)


@router.get("/recipes/{recipe_id}")
@router.get("/booth-recipes/{recipe_id}")
@router.get("/booth/recipes/{recipe_id}")
def get_recipe(recipe_id: str):
    return booth_workflow.get_recipe(recipe_id)


@router.get("/corrections")
def list_corrections():
    return booth_workflow.snapshot().get("corrections", [])


@router.post("/corrections", status_code=201)
async def correct(request: Request, account=Depends(staff)):
    return booth_workflow.correct(await json_body(request), account.email)


@router.post("/retests/{ref}/correct", status_code=201)
@router.post("/measurements/{ref}/correct", status_code=201)
async def correct_by_ref(ref: str, request: Request, account=Depends(staff)):
    body = await json_body(request)
    body.setdefault("ref", ref)
    return booth_workflow.correct(body, account.email)


@router.post("/samples/{sample_id}/correction", status_code=201)
async def correct_sample(sample_id: str, request: Request, account=Depends(staff)):
    body = await json_body(request)
    body.setdefault("sample_id", sample_id)
    return booth_workflow.correct(body, account.email)


@router.post("/recipes/{recipe_id}/correct", status_code=201)
@router.post("/recipes/{recipe_id}/corrections", status_code=201)
@router.post("/booth-recipes/{recipe_id}/correct", status_code=201)
@router.post("/booth/recipes/{recipe_id}/correct", status_code=201)
async def correct_recipe(recipe_id: str, request: Request, account=Depends(staff)):
    body = await json_body(request)
    recipe = booth_workflow.get_recipe(recipe_id)
    body.setdefault("booth_id", recipe.get("booth_id"))
    if not body.get("sample_id") and not body.get("ref"):
        dependencies = recipe.get("used_measurements") or recipe.get("basis", {}).get("used_measurements", {})
        if len(dependencies) == 1:
            body["sample_id"] = next(iter(dependencies))
    return booth_workflow.correct(body, account.email)


@router.post("/commit")
@router.post("/booth/commit")
@router.post("/recipes/commit")
@router.post("/reviews/commit")
@router.post("/handoff/commit")
@router.post("/recipes/review-batch")
async def commit_batch(request: Request, account=Depends(staff)):
    body = await json_body(request)
    return booth_workflow.commit(body, account.email)


@router.post("/recipes/{recipe_id}/sign")
@router.post("/recipes/{recipe_id}/issue")
@router.post("/booth-recipes/{recipe_id}/sign")
@router.post("/booth/recipes/{recipe_id}/sign")
async def sign_recipe(recipe_id: str, request: Request, account=Depends(reviewer)):
    return booth_workflow.sign(recipe_id, await json_body(request), account.email)


@router.post("/recipes/{recipe_id}/review")
@router.post("/booth-recipes/{recipe_id}/review")
@router.post("/booth/recipes/{recipe_id}/review")
async def review_recipe(recipe_id: str, request: Request, account=Depends(reviewer)):
    return booth_workflow.review(recipe_id, await json_body(request), account.email)
