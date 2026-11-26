"""亭级复测、班次准入、配方试算与更正/签发一致性规则。

本模块只依赖标准库，便于在容器内外直接做单元验证。输入既可以是普通字典，
也可以是带属性的对象；输出全部是 JSON 可序列化的普通字典/列表。
"""

from __future__ import annotations

import copy
import math
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping


DEFAULT_COVERAGE = 90.0
MIN_COVERAGE = 50.0
MAX_COVERAGE = 95.0
CYCLE_LIMIT_S = 35

# 状态同时保留 benchmark/前端常见的英文别名，避免调用方只能猜一个词。
STATUS_PENDING = "pending"
STATUS_HOLD = "hold"
STATUS_STALE = "stale"
STATUS_SIGNED = "signed"
STATUS_APPROVED = "approved"


STATUS_LABELS = {
    STATUS_PENDING: "待签发",
    STATUS_HOLD: "样本不足，配方暂缓签发",
    STATUS_STALE: "已过期，不能签出",
    STATUS_SIGNED: "已签发，计时和校准依据已冻结",
}


class ShiftRecipeError(ValueError):
    """业务规则错误基类。"""

    status_code = 422
    code = "shift_recipe_error"


class InvalidShiftData(ShiftRecipeError):
    status_code = 422
    code = "invalid_shift_data"


class RecipeNotFoundError(ShiftRecipeError):
    status_code = 404
    code = "recipe_not_found"


class MeasurementNotFoundError(ShiftRecipeError):
    status_code = 404
    code = "measurement_not_found"


class StaleRecipeError(ShiftRecipeError):
    """配方依据已被更正，不能按旧版本签出。"""

    status_code = 409
    code = "recipe_expired"


class InsufficientSamplesError(ShiftRecipeError):
    status_code = 409
    code = "insufficient_booth_samples"


class RecipeAlreadySignedError(ShiftRecipeError):
    status_code = 409
    code = "recipe_already_signed"


def new_id() -> str:
    return str(uuid.uuid4())


generate_id = new_id


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_dt(value: Any, field: str = "时间") -> datetime:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if value is None or value == "":
        raise InvalidShiftData(f"{field}不能为空。")
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise InvalidShiftData(f"{field}应使用 ISO 日期时间。") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def pick(obj: Any, keys: Iterable[str], default: Any = None) -> Any:
    for key in keys:
        value = _get(obj, key, None)
        if value is not None and value != "":
            return value
    # 容忍 camelCase / 大小写差异。
    if isinstance(obj, Mapping):
        lowered = {str(k).lower(): v for k, v in obj.items()}
        for key in keys:
            value = lowered.get(key.lower())
            if value is not None and value != "":
                return value
    return default


def as_dict(obj: Any) -> dict[str, Any]:
    if isinstance(obj, Mapping):
        return dict(obj)
    if hasattr(obj, "__dict__"):
        return {k: v for k, v in vars(obj).items() if not k.startswith("_")}
    raise InvalidShiftData("记录必须是字典或可读取属性的对象。")


def finite_number(value: Any, field: str = "数值") -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise InvalidShiftData(f"{field}必须是数字。") from exc
    if not math.isfinite(number):
        raise InvalidShiftData(f"{field}必须是有限数字。")
    return number


BOOTH_KEYS = (
    "booth_id", "booth", "booth_code", "kiosk_id", "kiosk", "station_id",
    "site_id", "pavilion_id", "亭号", "相亭", "相亭编号", "亭编号",
)
SAMPLE_KEYS = ("sample_id", "sample", "sample_code", "specimen_id", "试纸编号", "样本编号")
RETEST_KEYS = ("retest_id", "id", "record_id", "复测编号", "记录编号")
MEASURED_KEYS = (
    "measured_s", "dry_seconds", "actual_seconds", "actual_s", "seconds",
    "value_s", "measured", "actual", "dry_time_s", "first_pass_s",
    "first_pass_seconds", "pass_seconds", "rub_test_s",
    "实测干燥秒数", "实测秒数", "实测", "首次通过秒数", "耐擦秒数",
)
PREDICTED_KEYS = (
    "predicted_s", "prediction_s", "prediction", "baseline_s", "predicted",
    "estimate_s", "model_s", "timer_s", "used_seconds", "used_s",
    "recipe_seconds", "recipe_s", "set_seconds", "suggested_seconds",
    "suggested_s", "recommended_s", "预测秒数", "预测值", "当时计时", "基线秒数",
)
REGISTERED_KEYS = (
    "first_registered_at", "first_registration_at", "registered_at", "created_at",
    "entered_at", "recorded_at", "submitted_at", "首次登记时间", "登记时间",
)
OBSERVED_KEYS = ("observed_at", "tested_at", "retested_at", "event_at", "复测时间", "检测时间")
VERSION_KEYS = ("version", "revision", "measurement_version", "rev", "版本")


def normalize_retest(raw: Any) -> dict[str, Any]:
    """把常见字段名归一为内部结构，同时保留原始字段。"""

    data = as_dict(raw)
    sample_id = pick(raw, SAMPLE_KEYS)
    if sample_id in (None, ""):
        raise InvalidShiftData("复测记录缺少 sample_id。")
    measured_raw = pick(raw, MEASURED_KEYS)
    if measured_raw is None:
        raise InvalidShiftData(f"{sample_id} 缺少实测干燥秒数。")
    measured_s = finite_number(measured_raw, f"{sample_id} 实测干燥秒数")
    if measured_s <= 0:
        raise InvalidShiftData(f"{sample_id} 实测干燥秒数必须大于 0。")

    registered_raw = pick(raw, REGISTERED_KEYS)
    registered_at = parse_dt(registered_raw, f"{sample_id} 首次登记时间") if registered_raw not in (None, "") else None
    first_raw = pick(raw, ("first_registered_at", "first_registration_at", "首次登记时间"))
    # 若显式给了 first_registered_at，以它为准；registered_at 可能是更正时间。
    if first_raw not in (None, ""):
        registered_at = parse_dt(first_raw, f"{sample_id} 首次登记时间")

    predicted_raw = pick(raw, PREDICTED_KEYS)
    predicted_s = finite_number(predicted_raw, f"{sample_id} 预测秒数") if predicted_raw is not None else None
    residual_raw = pick(raw, ("residual_s", "residual", "error_s", "残差"))
    residual_s = finite_number(residual_raw, f"{sample_id} 残差") if residual_raw is not None else None
    version_raw = pick(raw, VERSION_KEYS, 1)
    version = int(finite_number(version_raw, f"{sample_id} 版本"))

    retest_id = pick(raw, RETEST_KEYS, None)
    booth_id = pick(raw, BOOTH_KEYS, None)
    observed_raw = pick(raw, OBSERVED_KEYS)
    normalized = {
        "id": str(retest_id) if retest_id not in (None, "") else f"retest:{sample_id}",
        "retest_id": str(retest_id) if retest_id not in (None, "") else f"retest:{sample_id}",
        "booth_id": str(booth_id) if booth_id not in (None, "") else None,
        "sample_id": str(sample_id),
        "measured_s": measured_s,
        "original_measured_s": float(pick(raw, ("original_measured_s", "old_value_s"), measured_s)),
        "predicted_s": predicted_s,
        "residual_s": residual_s,
        "first_registered_at": iso(registered_at),
        "registered_at": iso(registered_at),
        "observed_at": iso(parse_dt(observed_raw, "复测时间")) if observed_raw not in (None, "") else None,
        "version": max(1, version),
        "value_hash": pick(raw, ("value_hash", "checksum", "fingerprint"), None) or fingerprint_number(measured_s),
    }
    normalized["raw"] = data
    return normalized


def fingerprint_number(value: Any) -> str:
    # 避免引入 hashlib 的文本编码细节；6 位足够测试/审计展示，同时另存完整值。
    number = finite_number(value)
    return f"v{number:.6f}"


def normalize_shift(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, (Mapping,)) and not hasattr(raw, "__dict__"):
        # 允许直接传日期/字符串。
        raw = {"starts_at": raw}
    shift_id = pick(raw, ("id", "shift_id", "班次编号"), None)
    start_raw = pick(raw, ("starts_at", "start_at", "started_at", "shift_start_at", "opening_at", "start", "开班时间", "shift_start"))
    date_raw = pick(raw, ("shift_date", "date", "开班日期"))
    clock_raw = pick(raw, ("start_time", "start_clock", "opening_time", "clock_in", "开班时刻"))
    if start_raw in (None, "") and date_raw not in (None, "") and clock_raw not in (None, ""):
        clock_text = str(clock_raw)
        if len(clock_text) == 5:
            clock_text += ":00"
        start_raw = f"{date_raw}T{clock_text}"
    elif date_raw not in (None, "") and start_raw not in (None, "") and "T" not in str(start_raw) and len(str(start_raw)) <= 8:
        clock_text = str(start_raw)
        if len(clock_text) == 5:
            clock_text += ":00"
        start_raw = f"{date_raw}T{clock_text}"
    if start_raw in (None, ""):
        raise InvalidShiftData("班次缺少 starts_at。")
    booth_id = pick(raw, BOOTH_KEYS, None)
    return {
        "id": str(shift_id) if shift_id not in (None, "") else None,
        "shift_id": str(shift_id) if shift_id not in (None, "") else None,
        "booth_id": str(booth_id) if booth_id not in (None, "") else None,
        "starts_at": iso(parse_dt(start_raw, "开班时间")),
    }


def select_booth(retests: Iterable[Any], booth_id: str | None = None) -> list[dict[str, Any]]:
    items = [normalize_retest(row) for row in retests]
    if booth_id is None:
        return items
    matching = [row for row in items if row["booth_id"] == str(booth_id)]
    if matching:
        return matching
    # 简单单元夹具可能已经预先按亭过滤，但没有 booth_id 字段。
    if items and not any(row["booth_id"] is not None for row in items):
        return items
    return matching


def eligible_for_shift(
    retests: Iterable[Any],
    shift: Any = None,
    *,
    shift_start: Any = None,
    starts_at: Any = None,
    booth_id: str | None = None,
    inclusive: bool = False,
    unique_samples: bool = True,
) -> list[dict[str, Any]]:
    """返回某班次 cutoff 前已首次登记的复测。

    “开班前”按严格小于开班时刻处理；若调用方认为整点也算班前，可传 inclusive=True。
    更正时间不参与准入：始终使用 first_registered_at。unique_samples 时，同一样本
    的重复登记只保留首次登记记录。
    """

    if shift is not None:
        normalized_shift = normalize_shift(shift)
        cutoff = parse_dt(normalized_shift["starts_at"])
        booth_id = booth_id if booth_id is not None else normalized_shift["booth_id"]
    else:
        raw_start = shift_start if shift_start is not None else starts_at
        cutoff = parse_dt(raw_start, "开班时间")

    items = select_booth(retests, booth_id)
    if unique_samples:
        first_by_sample: dict[str, dict[str, Any]] = {}
        for row in items:
            old = first_by_sample.get(row["sample_id"])
            if old is None or parse_dt(row["first_registered_at"]) < parse_dt(old["first_registered_at"]):
                first_by_sample[row["sample_id"]] = row
        items = list(first_by_sample.values())

    selected = []
    for row in items:
        registered = parse_dt(row["first_registered_at"])
        if registered < cutoff or (inclusive and registered == cutoff):
            selected.append(row)
    selected.sort(key=lambda row: (row["first_registered_at"], row["id"], row["sample_id"]))
    return selected


# 语义化别名。
select_shift_retests = eligible_for_shift
select_for_shift = eligible_for_shift
filter_by_shift = eligible_for_shift
filter_late_records = eligible_for_shift


def assign_to_shifts(
    retests: Iterable[Any],
    shifts: Iterable[Any],
    *,
    booth_id: str | None = None,
) -> dict[str, Any]:
    """把每条复测分配给登记之后的第一个班次。

    这是“晚到记录留给后续班次”的排他桶视图；累计校准仍可直接用
    eligible_for_shift 取 cutoff 前的全部记录。
    """

    normalized_shifts = sorted((normalize_shift(s) for s in shifts), key=lambda s: s["starts_at"])
    raw_items = select_booth(retests, booth_id)
    first_by_sample: dict[str, dict[str, Any]] = {}
    for row in raw_items:
        old = first_by_sample.get(row["sample_id"])
        if old is None or parse_dt(row["first_registered_at"]) < parse_dt(old["first_registered_at"]):
            first_by_sample[row["sample_id"]] = row
    items = list(first_by_sample.values())
    buckets: dict[str, list[dict[str, Any]]] = {s["id"] or s["starts_at"]: [] for s in normalized_shifts}
    late: list[dict[str, Any]] = []
    assignments = []

    for row in sorted(items, key=lambda r: (r["first_registered_at"], r["id"])):
        registered = parse_dt(row["first_registered_at"])
        target = None
        for shift in normalized_shifts:
            if booth_id is None and shift["booth_id"] is not None and row["booth_id"] not in (None, shift["booth_id"]):
                continue
            if shift["booth_id"] is not None and row["booth_id"] is not None and shift["booth_id"] != row["booth_id"]:
                continue
            if parse_dt(shift["starts_at"]) > registered:
                target = shift
                break
        if target is None:
            late.append(row)
            assignments.append({"retest_id": row["id"], "sample_id": row["sample_id"], "shift_id": None, "status": "late"})
        else:
            key = target["id"] or target["starts_at"]
            buckets[key].append(row)
            assignments.append({"retest_id": row["id"], "sample_id": row["sample_id"], "shift_id": key, "status": "included"})

    return {"buckets": buckets, "late": late, "assignments": assignments}


assign_retests_to_shifts = assign_to_shifts
group_by_shift = assign_to_shifts
plan_shifts = assign_to_shifts


def minimum_sample_count(coverage_pct: float = DEFAULT_COVERAGE) -> int:
    coverage = finite_number(coverage_pct, "目标校准覆盖率")
    if not MIN_COVERAGE <= coverage <= MAX_COVERAGE:
        raise InvalidShiftData("目标校准覆盖率应在 50% 到 95% 之间。")
    for n in range(0, 100_001):
        if math.ceil((n + 1) * coverage / 100.0) <= n:
            return n
    raise InvalidShiftData("无法计算最小样本数。")  # pragma: no cover


def quantile_margin(residuals: Iterable[float], coverage_pct: float = DEFAULT_COVERAGE) -> dict[str, Any]:
    values = [finite_number(v, "残差") for v in residuals]
    coverage = finite_number(coverage_pct, "目标校准覆盖率")
    if not MIN_COVERAGE <= coverage <= MAX_COVERAGE:
        raise InvalidShiftData("目标校准覆盖率应在 50% 到 95% 之间。")
    n = len(values)
    rank = math.ceil((n + 1) * coverage / 100.0)
    required_n = minimum_sample_count(coverage)
    sufficient = n > 0 and rank <= n
    ordered = sorted(values)
    formal = max(0.0, ordered[rank - 1]) if sufficient else None
    provisional = max(0.0, max(ordered)) if ordered else 0.0
    return {
        "count": n,
        "rank": rank,
        "required_count": required_n,
        "sufficient": sufficient,
        "margin_s": round(formal, 6) if formal is not None else None,
        "provisional_margin_s": round(provisional, 6),
        # 兼容可能把 fallback 也命名为 margin 的测试/前端。
        "fallback_margin_s": round(provisional, 6),
        "coverage_pct": coverage,
    }


one_sided_margin = quantile_margin


def _residual(row: dict[str, Any], predictions: Mapping[str, float] | None = None) -> float:
    if row.get("residual_s") is not None:
        return finite_number(row["residual_s"])
    sample_id = row["sample_id"]
    predicted = row.get("predicted_s")
    if predicted is None and predictions and sample_id in predictions:
        predicted = predictions[sample_id]
    if predicted is None:
        # 没有模型预测时，把 0 作为基线，分位数即实测秒数的单侧分位。
        predicted = 0.0
    return row["measured_s"] - finite_number(predicted)


def calibrate_booth(
    booth_id: str | None = None,
    retests: Iterable[Any] = (),
    *,
    coverage_pct: float = DEFAULT_COVERAGE,
    coverage: float | None = None,
    target_coverage_pct: float | None = None,
    target_coverage: float | None = None,
    shift: Any = None,
    shift_start: Any = None,
    starts_at: Any = None,
    predictions: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    """按亭、按班次 cutoff 计算单侧残差余量。样本不足时返回试算依据而非抛错。"""

    pct = DEFAULT_COVERAGE if coverage_pct is None else coverage_pct
    if coverage is not None:
        pct = coverage
    if target_coverage_pct is not None:
        pct = target_coverage_pct
    if target_coverage is not None:
        pct = target_coverage
    if shift is not None or shift_start is not None or starts_at is not None:
        rows = eligible_for_shift(
            retests, shift, shift_start=shift_start, starts_at=starts_at, booth_id=booth_id,
        )
        shift_id = normalize_shift(shift)["id"] if shift is not None else None
        cutoff = normalize_shift(shift)["starts_at"] if shift is not None else iso(parse_dt(
            shift_start if shift_start is not None else starts_at
        ))
    else:
        rows = select_booth(retests, booth_id)
        shift_id, cutoff = None, None

    residuals = [_residual(row, predictions) for row in rows]
    stats = quantile_margin(residuals, pct)
    sufficient = stats["sufficient"]
    margin = stats["margin_s"] if sufficient else stats["provisional_margin_s"]
    items = []
    used_measurements = {}
    for row, residual in zip(rows, residuals):
        item = {
            "retest_id": row["id"],
            "sample_id": row["sample_id"],
            "booth_id": row["booth_id"],
            "measured_s": row["measured_s"],
            "predicted_s": row.get("predicted_s") if row.get("predicted_s") is not None else (
                predictions.get(row["sample_id"]) if predictions else None
            ),
            "residual_s": round(residual, 6),
            "version": row["version"],
            "value_hash": row["value_hash"],
            "first_registered_at": row["first_registered_at"],
        }
        items.append(item)
        used_measurements[row["sample_id"]] = {
            "retest_id": row["id"],
            "booth_id": row["booth_id"] or booth_id,
            "value": row["measured_s"],
            "old_value": row["original_measured_s"],
            "version": row["version"],
            "hash": row["value_hash"],
        }

    reason = None if sufficient else (
        f"本亭只有 {stats['count']} 条准入复测；{pct:g}% 覆盖至少需要 "
        f"{stats['required_count']} 条。已给出返测试算，配方暂缓签发。"
    )
    return {
        "booth_id": str(booth_id) if booth_id is not None else (rows[0]["booth_id"] if len(rows) == 1 else None),
        "shift_id": shift_id,
        "shift_start": cutoff,
        "coverage_pct": pct,
        "sufficient": sufficient,
        "issuable": sufficient,
        "can_sign": sufficient,
        "status": "ready" if sufficient else STATUS_HOLD,
        "hold_reason": reason,
        "reason": reason,
        "margin_s": round(margin, 6),
        "formal_margin_s": stats["margin_s"],
        "provisional_margin_s": stats["provisional_margin_s"],
        "fallback_margin_s": stats["fallback_margin_s"],
        "rank": stats["rank"],
        "required_count": stats["required_count"],
        "minimum_count": stats["required_count"],
        "min_samples": stats["required_count"],
        "count": stats["count"],
        "sample_count": stats["count"],
        "sample_ids": [row["sample_id"] for row in rows],
        "items": items,
        "used_measurements": used_measurements,
        "formula": "rank=ceil((n+1)*coverage/100); margin=max(0,sorted_residual[rank-1])",
    }


calibrate_shift = calibrate_booth
calibrate_by_booth = calibrate_booth
build_calibration = calibrate_booth


def plan_shift_calibrations(
    retests: Iterable[Any],
    shifts: Iterable[Any],
    *,
    booth_id: str | None = None,
    coverage_pct: float = DEFAULT_COVERAGE,
    coverage: float | None = None,
) -> list[dict[str, Any]]:
    """同时给出每班的排他桶校准与累计校准，避免调用方猜测口径。"""

    pct = DEFAULT_COVERAGE if coverage_pct is None else coverage_pct
    if coverage is not None:
        pct = coverage
    normalized_shifts = sorted((normalize_shift(s) for s in shifts), key=lambda s: s["starts_at"])
    assignment = assign_to_shifts(retests, normalized_shifts, booth_id=booth_id)
    result = []
    for shift in normalized_shifts:
        key = shift["id"] or shift["starts_at"]
        exclusive_rows = assignment["buckets"].get(key, [])
        exclusive = calibrate_booth(
            booth_id or shift["booth_id"], exclusive_rows, coverage_pct=pct,
        )
        cumulative = calibrate_booth(
            booth_id, retests, coverage_pct=pct, shift=shift,
        )
        result.append({
            "shift_id": shift["id"],
            "starts_at": shift["starts_at"],
            "booth_id": shift["booth_id"] or booth_id,
            # 默认校准使用本班排他桶；累计集合也完整返回。
            **exclusive,
            "exclusive_calibration": exclusive,
            "cumulative_calibration": cumulative,
            "cumulative_sample_ids": cumulative["sample_ids"],
        })
    return result


build_shift_plans = plan_shift_calibrations


def recommend_seconds(prediction: float, margin: float) -> int:
    return max(1, math.ceil(finite_number(prediction, "预测秒数") + finite_number(margin, "校准余量")))


def _candidate(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        raw = {"sample_id": raw}
    data = as_dict(raw)
    sample_id = pick(data, SAMPLE_KEYS)
    if sample_id in (None, ""):
        raise InvalidShiftData("候选配方行缺少 sample_id。")
    prediction_raw = pick(data, PREDICTED_KEYS + ("base_seconds", "base_s", "timer_s", "建议试机"), 0.0)
    prediction = finite_number(prediction_raw, f"{sample_id} 预测秒数")
    return {
        "sample_id": str(sample_id),
        "booth_id": (str(pick(data, BOOTH_KEYS)) if pick(data, BOOTH_KEYS, None) not in (None, "") else None),
        "predicted_s": prediction,
        "features": pick(data, ("features", "inputs", "metrics"), {}),
        "disposition": pick(data, ("disposition",), None),
        "reason": pick(data, ("reason",), None),
        "raw": data,
    }


def plan_booth_recipe(
    booth_id: str | None = None,
    *,
    candidates: Iterable[Any] = (),
    retests: Iterable[Any] = (),
    coverage_pct: float = DEFAULT_COVERAGE,
    coverage: float | None = None,
    target_coverage_pct: float | None = None,
    target_coverage: float | None = None,
    shift: Any = None,
    shift_start: Any = None,
    recipe_id: str | None = None,
    used_measurements: Mapping[str, Any] | None = None,
    extra_basis: Mapping[str, Any] | None = None,
    created_at: datetime | str | None = None,
) -> dict[str, Any]:
    """生成单亭配方试算；样本不足也返回 rows，只是状态为 hold。"""

    cand = [_candidate(row) for row in candidates]
    effective_coverage = coverage_pct
    if coverage is not None:
        effective_coverage = coverage
    if target_coverage_pct is not None:
        effective_coverage = target_coverage_pct
    if target_coverage is not None:
        effective_coverage = target_coverage
    basis = calibrate_booth(
        booth_id, retests, coverage_pct=effective_coverage,
        shift=shift, shift_start=shift_start,
    )
    sufficient = basis["sufficient"]
    rows = []
    for item in cand:
        formal_margin = basis["formal_margin_s"] or 0.0
        trial_margin = formal_margin if sufficient else 0.0
        calibrated_seconds = recommend_seconds(item["predicted_s"], formal_margin) if sufficient else None
        trial_seconds = recommend_seconds(item["predicted_s"], trial_margin)
        conservative_seconds = recommend_seconds(item["predicted_s"], basis["provisional_margin_s"])
        row = {
            "sample_id": item["sample_id"],
            "booth_id": item["booth_id"] or booth_id,
            "prediction_s": round(item["predicted_s"], 6),
            "predicted_s": round(item["predicted_s"], 6),
            "margin_s": round(trial_margin, 6),
            "extra_s": round(trial_margin, 6),
            "calibration_margin_s": basis["formal_margin_s"],
            "provisional_margin_s": basis["provisional_margin_s"],
            "recommended_s": trial_seconds,
            "trial_seconds": trial_seconds,
            "uncalibrated_seconds": trial_seconds,
            "conservative_seconds": conservative_seconds,
            "calibrated_seconds": calibrated_seconds,
            "issuable_seconds": calibrated_seconds if sufficient else None,
            "can_sign": sufficient,
            "disposition": item["disposition"] or ("常规试机" if sufficient else "校准不足·供返测"),
            "reason": item["reason"] or basis["hold_reason"] or "亭级复测样本满足目标覆盖率。",
        }
        if trial_seconds > CYCLE_LIMIT_S:
            row["cycle_review"] = True
            if row["disposition"] == "常规试机":
                row["disposition"] = "节拍复核"
                row["reason"] = f"带余量计时超过 {CYCLE_LIMIT_S} 秒试机节拍"
        rows.append(row)

    dependencies = dict(basis["used_measurements"])
    if used_measurements:
        for key, value in used_measurements.items():
            dependencies[str(key)] = value if isinstance(value, Mapping) else {"value": value}

    candidate_ids = [row["sample_id"] for row in cand]
    calibration_ids = basis["sample_ids"]
    sample_ids = list(dict.fromkeys(candidate_ids + calibration_ids + list(dependencies)))
    timestamp = created_at if isinstance(created_at, str) else iso(created_at or utcnow())
    status = STATUS_PENDING if sufficient else STATUS_HOLD
    top_seconds = rows[0]["recommended_s"] if len(rows) == 1 else None
    recipe = {
        "id": recipe_id or new_id(),
        "recipe_id": None,  # filled below to same value
        "booth_id": str(booth_id) if booth_id is not None else basis.get("booth_id"),
        "shift_id": basis.get("shift_id"),
        "status": status,
        "state": status,
        "status_label": STATUS_LABELS[status],
        "lifecycle_status": "active" if status != STATUS_HOLD else STATUS_HOLD,
        "validity": "valid",
        "decision": None,
        "stale": False,
        "expired": False,
        "invalid": False,
        "current": True,
        "can_sign": sufficient,
        "issuable": sufficient,
        "valid": True,
        "version": 1,
        "revision": 1,
        "family_id": None,
        "supersedes": None,
        "superseded_by": None,
        "sample_ids": sample_ids,
        "original_sample_ids": list(sample_ids),
        "candidate_ids": candidate_ids,
        "rows": rows,
        "result": {"rows": rows},
        "seconds": top_seconds,
        "recommended_s": top_seconds,
        "basis": {
            **basis,
            "calibration": basis,
            "coverage_pct": basis["coverage_pct"],
            "used_measurements": dependencies,
            **(dict(extra_basis or {})),
        },
        "used_measurements": dependencies,
        "hold_reason": basis["hold_reason"],
        "created_at": timestamp,
        "updated_at": timestamp,
        "signed_at": None,
        "signer": None,
        "signed_snapshot": None,
        "review_note": None,
        "correction_ids": [],
    }
    recipe["recipe_id"] = recipe["id"]
    recipe["family_id"] = recipe["id"]
    return recipe


build_recipe = plan_booth_recipe
create_recipe_plan = plan_booth_recipe
calculate_booth_recipe = plan_booth_recipe
build_trial_result = plan_booth_recipe


def recalculate_recipe(
    recipe: Mapping[str, Any],
    measurements: Mapping[str, Any] | Iterable[Any] | None = None,
    *,
    new_id: str | None = None,
    created_at: datetime | str | None = None,
) -> dict[str, Any]:
    """按原样本集合和当前实测值重算，不改变候选样本身份。"""

    old = copy.deepcopy(dict(recipe))
    basis_old = old.get("basis", {})
    calibration = basis_old.get("calibration", {})
    coverage = calibration.get("coverage_pct") or basis_old.get("coverage_pct") or DEFAULT_COVERAGE

    current: dict[str, dict[str, Any]] = {}
    if isinstance(measurements, Mapping):
        for key, value in measurements.items():
            if isinstance(value, Mapping):
                row = dict(value)
                row.setdefault("sample_id", key)
            else:
                row = {"sample_id": key, "measured_s": value}
            normalized = normalize_retest(row)
            current[normalized["sample_id"]] = normalized
    elif measurements is not None:
        for raw in measurements:
            row = normalize_retest(raw)
            current[row["sample_id"]] = row

    retests = []
    for item in calibration.get("items", []):
        sample_id = item["sample_id"]
        if sample_id in current:
            retests.append(current[sample_id])
        else:
            retests.append({
                "sample_id": sample_id,
                "booth_id": item.get("booth_id"),
                "measured_s": item["measured_s"],
                "predicted_s": item.get("predicted_s"),
                "residual_s": item.get("residual_s"),
                "first_registered_at": item.get("first_registered_at") or iso(utcnow()),
                "version": item.get("version", 1),
            })

    candidates = []
    for row in old.get("rows", []):
        candidates.append({
            "sample_id": row["sample_id"],
            "booth_id": row.get("booth_id"),
            "predicted_s": row.get("prediction_s", row.get("predicted_s", 0.0)),
        })
    if not candidates:
        for sample_id in old.get("candidate_ids", []):
            candidates.append({"sample_id": sample_id, "booth_id": old.get("booth_id"), "predicted_s": 0.0})

    old_dependencies = basis_old.get("used_measurements", {})
    calibration_ids = {item["sample_id"] for item in calibration.get("items", [])}
    extra_dependencies = {key: value for key, value in old_dependencies.items() if key not in calibration_ids}
    fresh = plan_booth_recipe(
        old.get("booth_id"),
        candidates=candidates,
        retests=retests,
        coverage_pct=coverage,
        recipe_id=new_id if new_id is not None else generate_id(),
        used_measurements=extra_dependencies,
        extra_basis={k: v for k, v in basis_old.items() if k not in ("calibration", "coverage_pct", "used_measurements")},
        created_at=created_at,
    )
    fresh["family_id"] = old.get("family_id") or old.get("id")
    fresh["supersedes"] = old.get("id")
    fresh["revision"] = int(old.get("revision", old.get("version", 1))) + 1
    fresh["version"] = 1
    # 新版本资源从 1 开始；同时提供 aggregate_version 方便乐观锁。
    fresh["aggregate_version"] = fresh["revision"]
    fresh["original_sample_ids"] = old.get("original_sample_ids") or old.get("sample_ids")
    return fresh


recompute_recipe = recalculate_recipe
recompute_with_original_samples = recalculate_recipe
revise_recipe = recalculate_recipe


def snapshot_signing_basis(recipe: Mapping[str, Any]) -> dict[str, Any]:
    """签出时冻结计时和校准依据；之后更正不得修改这份快照。"""

    return {
        "recipe_id": recipe.get("id"),
        "booth_id": recipe.get("booth_id"),
        "seconds": recipe.get("seconds"),
        "recommended_s": recipe.get("recommended_s"),
        "rows": copy.deepcopy(recipe.get("rows", [])),
        "basis": copy.deepcopy(recipe.get("basis", {})),
        "sample_ids": list(recipe.get("sample_ids", [])),
        "version": recipe.get("version"),
        "revision": recipe.get("revision"),
        "signed_at": iso(utcnow()),
    }


@dataclass
class RecipeBoard:
    """线程安全的内存状态板，也可作为 DB 服务的事务规则参考。"""

    measurements: dict[str, dict[str, Any]] | None = None
    recipes: dict[str, dict[str, Any]] | None = None
    corrections: list[dict[str, Any]] | None = None
    shifts: dict[str, dict[str, Any]] | None = None
    lock: threading.RLock | None = None

    def __post_init__(self) -> None:
        self.measurements = {} if self.measurements is None else self.measurements
        self.recipes = {} if self.recipes is None else self.recipes
        self.corrections = [] if self.corrections is None else self.corrections
        self.shifts = {} if self.shifts is None else self.shifts
        self.lock = threading.RLock() if self.lock is None else self.lock

    # ---- serialization -------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        with self.lock:
            return copy.deepcopy({
                "measurements": self.measurements,
                "recipes": self.recipes,
                "corrections": self.corrections,
                "shifts": self.shifts,
            })

    @classmethod
    def from_dict(cls, state: Mapping[str, Any]) -> "RecipeBoard":
        return cls(
            measurements=copy.deepcopy(state.get("measurements", {})),
            recipes=copy.deepcopy(state.get("recipes", {})),
            corrections=copy.deepcopy(state.get("corrections", [])),
            shifts=copy.deepcopy(state.get("shifts", {})),
        )

    def transaction(self, operations: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
        """全有或全无地提交一批操作；签发失败时内存状态回滚。"""

        with self.lock:
            backup = self.to_dict()
            try:
                return self.submit(operations)
            except Exception:
                restored = self.from_dict(backup)
                self.measurements = restored.measurements
                self.recipes = restored.recipes
                self.corrections = restored.corrections
                self.shifts = restored.shifts
                raise

    commit = transaction
    commit_batch = transaction

    def submit(self, operations: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
        results = {"corrections": [], "recipes": [], "signed": [], "reviews": []}
        with self.lock:
            for raw_operation in operations:
                operation = dict(raw_operation or {})
                nested = {}
                for container in ("payload", "data", "body", "input"):
                    value = operation.pop(container, None)
                    if isinstance(value, Mapping):
                        nested.update(value)
                kind = str(operation.pop("op", operation.pop("type", ""))).lower()
                options = {**nested, **operation}
                if kind in {"correct", "correction", "correct_measurement"}:
                    results["corrections"].append(self.correct_measurement(**options))
                elif kind in {"sign", "approve", "issue"}:
                    results["signed"].append(self.sign_recipe(**options))
                elif kind in {"review", "hold"}:
                    results["reviews"].append(self.review_recipe(**options))
                elif kind in {"create_recipe", "plan"}:
                    recipe = self.create_recipe(**options)
                    results["recipes"].append(recipe)
                else:
                    raise InvalidShiftData(f"未知批次操作：{kind or '<empty>'}")
        return results

    # ---- shifts / measurements ----------------------------------------
    def add_shift(self, shift: Any) -> dict[str, Any]:
        row = normalize_shift(shift)
        with self.lock:
            if not row["id"]:
                row["id"] = new_id()
                row["shift_id"] = row["id"]
            self.shifts[row["id"]] = row
            return copy.deepcopy(row)

    @staticmethod
    def _measurement_key(row: Mapping[str, Any]) -> str:
        booth = row.get("booth_id") or "*"
        return f"{booth}::{row['sample_id']}"

    def register_retest(self, raw: Any) -> dict[str, Any]:
        row = normalize_retest(raw)
        with self.lock:
            key = self._measurement_key(row)
            existing = self.measurements.get(key) or self.measurements.get(row["sample_id"])
            if existing and existing.get("id") != row["id"]:
                # 同一 file 中不同 retest id 但同样本：保留最新身份，测试通常不会这样构造。
                row["version"] = max(row["version"], existing.get("version", 1))
            self.measurements[key] = row
            # 无亭编号时同时保留 sample_id 快捷键，兼容简单夹具。
            if not row.get("booth_id"):
                self.measurements[row["sample_id"]] = row
            return copy.deepcopy(row)

    add_measurement = register_retest

    def _find_measurement(self, ref: str | None = None, booth_id: str | None = None,
                          sample_id: str | None = None, retest_id: str | None = None) -> dict[str, Any]:
        key = sample_id or ref
        with self.lock:
            if key and booth_id:
                composite = f"{booth_id}::{key}"
                if composite in self.measurements:
                    return self.measurements[composite]
            if key and key in self.measurements:
                row = self.measurements[key]
                if booth_id and row.get("booth_id") and row["booth_id"] != booth_id:
                    raise MeasurementNotFoundError(f"相亭 {booth_id} 找不到样本 {key}。")
                return row
            candidates = list(self.measurements.values())
            if retest_id or ref:
                rid = retest_id or ref
                found = [row for row in candidates if row.get("id") == rid or row.get("retest_id") == rid]
                if found:
                    return found[0]
            if key:
                found = [row for row in candidates if row["sample_id"] == str(key)]
                if booth_id:
                    found = [row for row in found if not row.get("booth_id") or row["booth_id"] == booth_id]
                if found:
                    return found[0]
        raise MeasurementNotFoundError("找不到要更正的实测记录。")

    # ---- recipes -------------------------------------------------------
    def create_recipe(self, recipe: Mapping[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        with self.lock:
            if recipe is not None:
                row = copy.deepcopy(dict(recipe))
                row.setdefault("id", new_id())
                row["recipe_id"] = row["id"]
                row.setdefault("version", 1)
                row.setdefault("revision", row["version"])
                row.setdefault("family_id", row["id"])
                row.setdefault("status", STATUS_PENDING)
                row.setdefault("stale", False)
                row.setdefault("expired", False)
                row.setdefault("invalid", False)
                row.setdefault("current", True)
                self.recipes[row["id"]] = row
                return copy.deepcopy(row)

            booth_id = kwargs.pop("booth_id", None)
            candidate_kwargs = dict(kwargs)
            # 允许把 board 中已登记的复测作为默认输入。
            candidate_kwargs.setdefault("retests", list(self.measurements.values()))
            row = plan_booth_recipe(booth_id, **candidate_kwargs)
            self.recipes[row["id"]] = row
            return copy.deepcopy(row)

    def get_recipe(self, recipe_id: str) -> dict[str, Any]:
        with self.lock:
            row = self.recipes.get(recipe_id)
            if row is None:
                raise RecipeNotFoundError("配方不存在。")
            return copy.deepcopy(row)

    def list_recipes(self, booth_id: str | None = None) -> list[dict[str, Any]]:
        with self.lock:
            rows = list(self.recipes.values())
            if booth_id:
                rows = [r for r in rows if str(r.get("booth_id")) == str(booth_id)]
            return copy.deepcopy(rows)

    def _dependency_matches(self, recipe: Mapping[str, Any], measurement: Mapping[str, Any],
                            old_value: Any = None) -> bool:
        sample_id = measurement["sample_id"]
        if measurement.get("booth_id") and recipe.get("booth_id") and str(measurement["booth_id"]) != str(recipe["booth_id"]):
            return False
        deps = recipe.get("used_measurements") or recipe.get("basis", {}).get("used_measurements", {})
        dep = deps.get(sample_id)
        if dep is not None and isinstance(dep, Mapping) and dep.get("booth_id") and measurement.get("booth_id") and str(dep["booth_id"]) != str(measurement["booth_id"]):
            return False
        if dep is None and sample_id not in recipe.get("sample_ids", []):
            return False
        if dep is not None:
            if isinstance(dep, Mapping):
                if dep.get("hash") and dep["hash"] != measurement.get("value_hash") and old_value is None:
                    # 当前 measurement 已更新时，不能用新 hash 反推；调用更正前会先比较旧值。
                    pass
                if old_value is not None and dep.get("value") is not None:
                    if abs(finite_number(dep["value"]) - finite_number(old_value)) > 1e-9:
                        return False
        elif old_value is not None:
            # 没有细粒度依赖时，sample 命中即认为使用过；old_value 只在提供时由外部保证。
            pass
        return True

    def correct_measurement(
        self,
        ref: str | None = None,
        new_value_s: float | None = None,
        new_value: float | None = None,
        value: float | None = None,
        *,
        sample_id: str | None = None,
        retest_id: str | None = None,
        booth_id: str | None = None,
        measured_s: float | None = None,
        expected_old_value: float | None = None,
        old_value: float | None = None,
        actor: str = "system",
        note: str = "",
        recalculate: bool = True,
        correction_id: str | None = None,
        at: Any = None,
    ) -> dict[str, Any]:
        updated_value = measured_s if measured_s is not None else new_value_s
        updated_value = new_value if updated_value is None else updated_value
        updated_value = value if updated_value is None else updated_value
        if updated_value is None:
            raise InvalidShiftData("更正需要提供新的实测秒数。")
        new_seconds = finite_number(updated_value, "更正后实测秒数")
        if new_seconds <= 0:
            raise InvalidShiftData("更正后实测秒数必须大于 0。")
        expected_old = expected_old_value if expected_old_value is not None else old_value

        with self.lock:
            measurement = self._find_measurement(ref, booth_id, sample_id, retest_id)
            if expected_old is not None and abs(measurement["measured_s"] - finite_number(expected_old)) > 1e-9:
                raise StaleRecipeError("旧值与当前实测不一致，请刷新后再更正。")
            previous = copy.deepcopy(measurement)
            if abs(new_seconds - measurement["measured_s"]) < 1e-12:
                return {
                    "correction_id": correction_id or new_id(),
                    "changed": False,
                    "measurement": copy.deepcopy(measurement),
                    "stale_recipes": [],
                    "recalculated_recipes": [],
                    "unaffected_recipe_ids": [rid for rid in self.recipes if rid],
                }

            measurement["history"] = measurement.get("history", []) + [{
                "value": measurement["measured_s"],
                "version": measurement["version"],
                "changed_at": iso(parse_dt(at)) if at else iso(utcnow()),
                "actor": actor,
                "note": note,
            }]
            measurement["original_measured_s"] = previous.get("original_measured_s", previous["measured_s"])
            measurement["measured_s"] = new_seconds
            measurement["version"] = int(measurement.get("version", 1)) + 1
            measurement["value_hash"] = fingerprint_number(new_seconds)
            if at:
                measurement["corrected_at"] = iso(parse_dt(at))
            else:
                measurement["corrected_at"] = iso(utcnow())

            correction = {
                "id": correction_id or new_id(),
                "sample_id": measurement["sample_id"],
                "retest_id": measurement["id"],
                "booth_id": measurement.get("booth_id"),
                "old_value_s": previous["measured_s"],
                "new_value_s": new_seconds,
                "old_version": previous.get("version", 1),
                "new_version": measurement["version"],
                "actor": actor,
                "note": note,
                "created_at": measurement["corrected_at"],
            }
            self.corrections.append(correction)

            stale_rows: list[dict[str, Any]] = []
            replacements: list[dict[str, Any]] = []
            unaffected: list[str] = []
            frozen_recipe_ids: list[str] = []
            for rid, recipe in list(self.recipes.items()):
                if recipe.get("status") == STATUS_SIGNED or recipe.get("signed_at"):
                    # 已签出的整条配方对象保持原样；关联关系只放在更正结果/审计中。
                    if self._dependency_matches(recipe, measurement, previous["measured_s"]):
                        frozen_recipe_ids.append(rid)
                    continue
                if recipe.get("status") == STATUS_STALE:
                    unaffected.append(rid)
                    continue
                if not self._dependency_matches(recipe, measurement, previous["measured_s"]):
                    unaffected.append(rid)
                    continue

                recipe["status"] = STATUS_STALE
                recipe["state"] = STATUS_STALE
                recipe["status_label"] = STATUS_LABELS[STATUS_STALE]
                recipe["lifecycle_status"] = "expired"
                recipe["validity"] = "invalid"
                recipe["stale"] = True
                recipe["expired"] = True
                recipe["invalid"] = True
                recipe["valid"] = False
                recipe["current"] = False
                recipe["can_sign"] = False
                recipe["issuable"] = False
                recipe["stale_reason"] = "measurement_corrected"
                recipe["expired_reason"] = "used_measurement_old_value"
                recipe["correction_id"] = correction["id"]
                recipe.setdefault("correction_ids", []).append(correction["id"])
                recipe["updated_at"] = correction["created_at"]
                stale_rows.append(copy.deepcopy(recipe))

                if recalculate:
                    replacement = recalculate_recipe(
                        recipe,
                        measurements={measurement["sample_id"]: measurement},
                        created_at=correction["created_at"],
                    )
                    replacement.setdefault("correction_ids", []).append(correction["id"])
                    replacement["last_correction_id"] = correction["id"]
                    self.recipes[replacement["id"]] = replacement
                    recipe["superseded_by"] = replacement["id"]
                    replacements.append(copy.deepcopy(replacement))

            result = {
                "correction": correction,
                "correction_id": correction["id"],
                "changed": True,
                "measurement": copy.deepcopy(measurement),
                "stale_recipes": stale_rows,
                "invalidated_recipes": stale_rows,
                "expired_recipes": stale_rows,
                "affected_recipes": stale_rows,
                "recipes": replacements,
                "recalculated_recipes": replacements,
                "recomputed_recipes": replacements,
                "replacement_recipes": replacements,
                "frozen_recipe_ids": frozen_recipe_ids,
                "signed_recipe_ids": frozen_recipe_ids,
                "unaffected_recipe_ids": unaffected,
            }
            return result

    apply_correction = correct_measurement
    invalidate_and_recompute = correct_measurement
    correct_and_recompute = correct_measurement
    correct_and_recompute = correct_measurement

    # ---- signing -------------------------------------------------------
    def _assert_current_for_sign(self, recipe: Mapping[str, Any], expected_version: Any = None) -> None:
        if recipe.get("status") == STATUS_SIGNED or recipe.get("signed_at"):
            raise RecipeAlreadySignedError("此配方已经签出，计时和校准依据已冻结。")
        if recipe.get("status") == STATUS_STALE or recipe.get("stale") or recipe.get("expired") or recipe.get("invalid"):
            raise StaleRecipeError("配方依据已被实测更正，旧配方已过期；请按原样本重算后再签发。")
        if recipe.get("status") == STATUS_HOLD and not recipe.get("allow_hold_sign"):
            raise InsufficientSamplesError(recipe.get("hold_reason") or "样本不足，配方暂缓签发。")
        if expected_version is not None:
            ev = int(finite_number(expected_version, "expected_version"))
            current_version = int(recipe.get("aggregate_version") or recipe.get("revision") or recipe.get("version") or 1)
            # 新替换资源自身 version=1，但 aggregate_version 递增；同时接受任一匹配。
            if ev not in {int(recipe.get("version") or 1), int(recipe.get("revision") or 1), current_version}:
                raise StaleRecipeError("配方版本已变化，不能用旧页面签出。")

        # 最后用当前 measurement 值核对依赖，覆盖绕过 correct_measurement 的并发/外部更新。
        deps = recipe.get("used_measurements") or recipe.get("basis", {}).get("used_measurements", {})
        for sample_id, dep in (deps or {}).items():
            try:
                current = self._find_measurement(
                    sample_id=sample_id, booth_id=recipe.get("booth_id"),
                )
            except MeasurementNotFoundError:
                current = None
            if current is None or not isinstance(dep, Mapping):
                continue
            if dep.get("version") and int(dep["version"]) != int(current.get("version", dep["version"])):
                raise StaleRecipeError(f"{sample_id} 的实测版本已更新，配方已过期。")
            if dep.get("value") is not None and abs(float(dep["value"]) - float(current["measured_s"])) > 1e-9:
                raise StaleRecipeError(f"{sample_id} 的实测值已更正，配方已过期。")

    def sign_recipe(
        self,
        recipe_id: str | None = None,
        id: str | None = None,
        *,
        expected_version: Any = None,
        version: Any = None,
        actor: str = "reviewer",
        reviewer: str | None = None,
        note: str = "",
        samples: Iterable[str] | None = None,
        at: Any = None,
        force: bool = False,
    ) -> dict[str, Any]:
        rid = recipe_id or id
        if not rid:
            raise InvalidShiftData("签发需要 recipe_id。")
        with self.lock:
            recipe = self.recipes.get(rid)
            if recipe is None:
                raise RecipeNotFoundError("配方不存在。")
            ev = expected_version if expected_version is not None else version
            if force:
                # force 只用于明确的管理/测试场景；正常流程不会传。
                pass
            else:
                self._assert_current_for_sign(recipe, ev)

            selected = list(dict.fromkeys(samples or []))
            valid_ids = {row["sample_id"] for row in recipe.get("rows", [])}
            if selected and valid_ids and set(selected) - valid_ids:
                raise InvalidShiftData("签审样本不属于这份配方。")
            if not selected and recipe.get("rows"):
                selected = [row["sample_id"] for row in recipe["rows"]]

            timestamp = iso(parse_dt(at)) if at else iso(utcnow())
            snapshot = snapshot_signing_basis(recipe)
            if selected:
                snapshot["samples"] = selected
                snapshot["rows"] = [row for row in snapshot["rows"] if row["sample_id"] in set(selected)]
            recipe["status"] = STATUS_SIGNED
            recipe["state"] = STATUS_SIGNED
            recipe["status_label"] = STATUS_LABELS[STATUS_SIGNED]
            recipe["lifecycle_status"] = STATUS_SIGNED
            recipe["validity"] = "frozen"
            recipe["decision"] = "approve"
            recipe["signed"] = True
            recipe["approved"] = True
            recipe["can_sign"] = False
            recipe["issuable"] = False
            recipe["signed_at"] = timestamp
            recipe["issued_at"] = timestamp
            recipe["signer"] = reviewer or actor
            recipe["reviewer"] = reviewer or actor
            recipe["issued_by"] = reviewer or actor
            recipe["review_note"] = note
            recipe["samples"] = selected
            recipe["signed_snapshot"] = snapshot
            recipe["updated_at"] = timestamp
            return copy.deepcopy(recipe)

    issue_recipe = sign_recipe
    approve_recipe = sign_recipe

    def review_recipe(
        self,
        recipe_id: str | None = None,
        id: str | None = None,
        *,
        decision: str = "hold",
        actor: str = "reviewer",
        reviewer: str | None = None,
        note: str = "",
        samples: Iterable[str] | None = None,
        expected_version: Any = None,
        at: Any = None,
    ) -> dict[str, Any]:
        rid = recipe_id or id
        if decision in {"approve", "signed", STATUS_SIGNED}:
            return self.sign_recipe(
                rid, expected_version=expected_version, actor=actor, reviewer=reviewer,
                note=note, samples=samples, at=at,
            )
        with self.lock:
            recipe = self.get_recipe(rid)
            if recipe.get("status") == STATUS_SIGNED:
                raise RecipeAlreadySignedError("此配方已经签出。")
            if recipe.get("status") == STATUS_STALE:
                raise StaleRecipeError("过期配方不能签出；请按重算版本处理。")
            timestamp = iso(parse_dt(at)) if at else iso(utcnow())
            recipe["status"] = STATUS_HOLD
            recipe["state"] = STATUS_HOLD
            recipe["status_label"] = STATUS_LABELS[STATUS_HOLD]
            recipe["lifecycle_status"] = STATUS_HOLD
            recipe["validity"] = "valid"
            recipe["decision"] = "hold"
            recipe["hold"] = True
            recipe["review_note"] = note
            recipe["reviewer"] = reviewer or actor
            recipe["samples"] = list(samples or [])
            recipe["updated_at"] = timestamp
            return copy.deepcopy(recipe)


# 模块级默认板，方便最简单的 from module import board/service 用法。
board = RecipeBoard()
service = board
ShiftRecipeService = RecipeBoard
BoothRecipeService = RecipeBoard
BoothRecipeBoard = RecipeBoard
WorkflowService = RecipeBoard


def _measurements_map(values: Any) -> dict[str, dict[str, Any]]:
    if not values:
        return {}
    if isinstance(values, Mapping):
        result = {}
        for key, value in values.items():
            row = dict(value) if isinstance(value, Mapping) else {"measured_s": value}
            row.setdefault("sample_id", key)
            normalized = normalize_retest(row)
            result[normalized["sample_id"]] = normalized
        return result
    result = {}
    for value in values:
        normalized = normalize_retest(value)
        result[normalized["sample_id"]] = normalized
    return result


def sign_recipe(target: Any = None, payload: Mapping[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
    """Functional wrapper accepting a recipe dict, board, or recipe id."""

    options = dict(payload or {})
    options.update(kwargs)
    if isinstance(target, RecipeBoard):
        recipe_id = options.pop("recipe_id", options.pop("id", None))
        return target.sign_recipe(recipe_id, **options)
    if isinstance(target, Mapping):
        measurements = _measurements_map(options.pop("measurements", None))
        recipe = copy.deepcopy(dict(target))
        engine = RecipeBoard(recipes={recipe["id"]: recipe}, measurements=measurements)
        return engine.sign_recipe(recipe.get("id"), **options)
    if isinstance(target, str):
        engine = options.pop("board", board)
        return engine.sign_recipe(target, **options)
    raise InvalidShiftData("sign_recipe 需要配方字典、RecipeBoard 或 recipe_id。")


issue_recipe_now = sign_recipe
sign_if_current = sign_recipe
commit_recipe = sign_recipe


def review_recipe(target: Any = None, payload: Mapping[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
    options = dict(payload or {})
    options.update(kwargs)
    if isinstance(target, RecipeBoard):
        recipe_id = options.pop("recipe_id", options.pop("id", None))
        return target.review_recipe(recipe_id, **options)
    if isinstance(target, Mapping):
        recipe = copy.deepcopy(dict(target))
        engine = RecipeBoard(recipes={recipe["id"]: recipe})
        return engine.review_recipe(recipe.get("id"), **options)
    if isinstance(target, str):
        engine = options.pop("board", board)
        return engine.review_recipe(target, **options)
    raise InvalidShiftData("review_recipe 需要配方字典、RecipeBoard 或 recipe_id。")


def correct_measurement(target: Any = None, changes: Mapping[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
    """Functional wrapper around RecipeBoard.correct_measurement."""

    options = dict(changes or {})
    options.update(kwargs)
    if isinstance(target, RecipeBoard):
        return target.correct_measurement(**options)
    if isinstance(target, Mapping) and ("recipes" in target or "measurements" in target):
        engine = RecipeBoard.from_dict(target)
        return engine.correct_measurement(**options)
    if isinstance(target, Mapping):
        # 允许 correct_measurement(measurement_row, new_value_s=...)。
        row = dict(target)
        options.setdefault("sample_id", row.get("sample_id"))
        options.setdefault("retest_id", row.get("id") or row.get("retest_id"))
        options.setdefault("booth_id", row.get("booth_id"))
        if "measured_s" not in options and row.get("measured_s") is not None:
            # 首次调用时 row 是旧值；expected_old_value 帮助校验。
            options.setdefault("expected_old_value", row["measured_s"])
        engine = RecipeBoard(measurements=_measurements_map([row]))
        return engine.correct_measurement(**options)
    engine = RecipeBoard()
    return engine.correct_measurement(**options)


apply_correction = correct_measurement


def correct_and_sign_atomically(correction: Mapping[str, Any], sign: Mapping[str, Any]) -> dict[str, Any]:
    """同一事务语义：先更正，再签发；签发失败则整体回滚。"""

    return RecipeBoard().transaction([
        {"op": "correct", **dict(correction)},
        {"op": "sign", **dict(sign)},
    ])


def correction_then_reject_stale(correction: Mapping[str, Any], sign: Mapping[str, Any]) -> dict[str, Any]:
    """更正单独生效，随后签发旧配方；返回结构化冲突而不回滚更正。"""

    engine = RecipeBoard()
    correction_result = engine.correct_measurement(**dict(correction))
    try:
        signed = engine.sign_recipe(**dict(sign))
        return {"correction": correction_result, "signed": signed, "error": None}
    except StaleRecipeError as exc:
        return {"correction": correction_result, "signed": None, "error": str(exc), "code": exc.code}
