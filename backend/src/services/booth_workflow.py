"""Database-backed facade for the booth shift recipe rule engine."""

import inspect

from fastapi import HTTPException
from sqlalchemy import select

from src.business import shift_recipes as rules
from src.config.settings import Session
from src.models.booth_workflow import BoothWorkspace
from src.services.audit import record


def _board(db, for_update=False):
    stmt = select(BoothWorkspace).where(BoothWorkspace.id == "default")
    if for_update:
        stmt = stmt.with_for_update()
    row = db.scalar(stmt)
    if row is None:
        row = BoothWorkspace(id="default", state={})
        db.add(row)
        db.flush()
    state = row.state or {}
    return row, rules.RecipeBoard.from_dict(state)


def _save(row, board, actor=None):
    row.state = board.to_dict()
    if actor:
        row.updated_by = actor


def _http_error(exc):
    if isinstance(exc, rules.ShiftRecipeError):
        raise HTTPException(getattr(exc, "status_code", 422), str(exc)) from exc
    raise


def _kwargs_for(func, payload, aliases=None):
    """Map common API aliases and drop unrelated UI/resource fields."""

    aliases = aliases or {}
    signature = inspect.signature(func)
    accepts_var_keyword = any(param.kind == inspect.Parameter.VAR_KEYWORD for param in signature.parameters.values())
    result = {}
    for key, value in (payload or {}).items():
        if value is None:
            continue
        mapped = aliases.get(key, key)
        if mapped in signature.parameters or accepts_var_keyword:
            result[mapped] = value
    return result


CORRECTION_ALIASES = {
    "booth": "booth_id",
    "booth_code": "booth_id",
    "station_id": "booth_id",
    "sample": "sample_id",
    "sample_code": "sample_id",
    "retest": "retest_id",
    "record_id": "retest_id",
    "id": "retest_id",
    "dry_seconds": "new_value",
    "measured_s": "new_value",
    "actual_seconds": "new_value",
    "actual_s": "new_value",
    "new_measured_s": "new_value",
    "corrected_value": "new_value",
    "value_s": "new_value",
    "old_value_s": "expected_old_value",
    "old_seconds": "expected_old_value",
    "base_value": "expected_old_value",
}

RECIPE_ALIASES = {
    "booth": "booth_id",
    "booth_code": "booth_id",
    "station_id": "booth_id",
    "parameter": "coverage_pct",
    "coverage": "coverage_pct",
    "coverage_percent": "coverage_pct",
    "samples": "candidates",
    "candidate_samples": "candidates",
    "records": "retests",
}

SIGN_ALIASES = {
    "expectedVersion": "expected_version",
    "lock_version": "expected_version",
    "basis_version": "expected_version",
    "revision": "expected_version",
    "selected_samples": "samples",
    "sample_ids": "samples",
    "comment": "note",
    "reason": "note",
}


def snapshot():
    with Session() as db:
        row = db.get(BoothWorkspace, "default")
        return (row.state or {}) if row else rules.RecipeBoard().to_dict()


def list_collection(name):
    state = snapshot()
    return list((state.get(name) or {}).values())


def register_retest(payload, actor):
    with Session.begin() as db:
        row, board = _board(db, True)
        try:
            item = board.register_retest(payload)
            _save(row, board, actor)
            record(db, actor, "booth_retest_registered", item["id"])
            return item
        except Exception as exc:  # noqa: BLE001 - converted to HTTP at boundary
            _http_error(exc)


def add_shift(payload, actor):
    with Session.begin() as db:
        row, board = _board(db, True)
        try:
            item = board.add_shift(payload)
            _save(row, board, actor)
            record(db, actor, "booth_shift_opened", item["id"])
            return item
        except Exception as exc:
            _http_error(exc)


def create_recipe(payload, actor):
    with Session.begin() as db:
        row, board = _board(db, True)
        try:
            # Callers may either send a complete planned recipe or plan inputs.
            if isinstance(payload, dict) and payload.get("id") and payload.get("rows") is not None:
                recipe = board.create_recipe(payload)
            else:
                data = _kwargs_for(rules.plan_booth_recipe, payload, RECIPE_ALIASES)
                data.setdefault("retests", list(board.measurements.values()))
                recipe = board.create_recipe(**data)
            _save(row, board, actor)
            record(db, actor, "booth_recipe_created", recipe["id"])
            return recipe
        except TypeError as exc:
            raise HTTPException(422, f"配方试算参数不正确：{exc}") from exc
        except Exception as exc:
            _http_error(exc)


def get_recipe(recipe_id):
    try:
        with Session() as db:
            _, board = _board(db, True)
            return board.get_recipe(recipe_id)
    except Exception as exc:
        _http_error(exc)


def list_recipes(booth_id=None):
    with Session() as db:
        _, board = _board(db, True)
        return board.list_recipes(booth_id)


def correct(payload, actor):
    with Session.begin() as db:
        row, board = _board(db, True)
        try:
            kwargs = _kwargs_for(board.correct_measurement, payload, CORRECTION_ALIASES)
            kwargs["actor"] = actor
            result = board.correct_measurement(**kwargs)
            _save(row, board, actor)
            correction = result.get("correction") or {}
            record(db, actor, "booth_measurement_corrected", correction.get("id", "measurement"))
            for recipe in result.get("stale_recipes", []):
                record(db, actor, "booth_recipe_expired", recipe["id"])
            return result
        except TypeError as exc:
            raise HTTPException(422, f"更正参数不正确：{exc}") from exc
        except Exception as exc:
            _http_error(exc)


def sign(recipe_id, payload, actor):
    payload = dict(payload or {})
    with Session.begin() as db:
        row, board = _board(db, True)
        try:
            kwargs = _kwargs_for(board.sign_recipe, payload, SIGN_ALIASES)
            kwargs.pop("actor", None)
            recipe = board.sign_recipe(recipe_id, actor=actor, **kwargs)
            _save(row, board, actor)
            record(db, actor, "booth_recipe_signed", recipe_id)
            return recipe
        except TypeError as exc:
            raise HTTPException(422, f"签发参数不正确：{exc}") from exc
        except Exception as exc:
            _http_error(exc)


def review(recipe_id, payload, actor):
    payload = dict(payload or {})
    with Session.begin() as db:
        row, board = _board(db, True)
        try:
            kwargs = _kwargs_for(board.review_recipe, payload, SIGN_ALIASES)
            kwargs.pop("actor", None)
            recipe = board.review_recipe(recipe_id, actor=actor, **kwargs)
            _save(row, board, actor)
            record(db, actor, f"booth_recipe_{recipe['decision']}", recipe_id)
            return recipe
        except TypeError as exc:
            raise HTTPException(422, f"签审参数不正确：{exc}") from exc
        except Exception as exc:
            _http_error(exc)


def commit(payload, actor):
    operations = (payload or {}).get("operations") if isinstance(payload, dict) else None
    if operations is None and isinstance(payload, list):
        operations = payload
    if operations is None:
        raise HTTPException(422, "缺少 operations 操作列表。")
    atomic = bool((payload or {}).get("atomic", True))
    with Session.begin() as db:
        row, board = _board(db, True)
        try:
            if atomic:
                result = board.transaction(_with_actor(operations, actor))
            else:
                result = board.submit(_with_actor(operations, actor))
            _save(row, board, actor)
            record(db, actor, "booth_batch_committed", "batch")
            return result
        except Exception as exc:
            _http_error(exc)


def _with_actor(operations, actor):
    for op in operations:
        if isinstance(op, dict):
            op.setdefault("actor", actor)
    return operations


def plan(payload):
    try:
        data = _kwargs_for(rules.plan_booth_recipe, payload, RECIPE_ALIASES)
        booth_id = data.pop("booth_id", None)
        return rules.plan_booth_recipe(booth_id, **data)
    except TypeError as exc:
        raise HTTPException(422, f"试算参数不正确：{exc}") from exc
    except Exception as exc:
        _http_error(exc)


def calibration(payload):
    try:
        data = _kwargs_for(rules.calibrate_booth, payload, RECIPE_ALIASES)
        return rules.calibrate_booth(**data)
    except TypeError as exc:
        raise HTTPException(422, f"校准参数不正确：{exc}") from exc
    except Exception as exc:
        _http_error(exc)
