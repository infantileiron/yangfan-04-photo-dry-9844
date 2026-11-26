"""Select a Ridge feature subset, then calibrate one-sided dry times."""

import copy
import math
from collections.abc import Mapping

import numpy as np
from sklearn.linear_model import Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from .photo_recipe import (
    INTERACTION_SUBSETS, chronological_split, design, parse_trials, retest_reason, targets,
)
from .shift_recipes import plan_booth_recipe


def apply_measurement_corrections(rows: list[dict], corrections: Mapping | list | None = None) -> list[dict]:
    """Return original sample rows with measured dry seconds corrected.

    The sample set and row order are preserved; only current values are replaced.
    Correction entries may be ``{sample_id: seconds}`` mappings or dictionaries.
    """

    corrected = copy.deepcopy(rows)
    by_sample = {str(row.get("sample_id")): row for row in corrected}
    if isinstance(corrections, Mapping):
        entries = [{"sample_id": key, "dry_seconds": value} for key, value in corrections.items()]
    else:
        entries = list(corrections or [])
    for entry in entries:
        sample_id = str(entry.get("sample_id") or entry.get("id"))
        if sample_id not in by_sample:
            raise ValueError(f"更正对象 {sample_id} 不属于原样本集合。")
        value = entry.get("dry_seconds", entry.get("measured_s", entry.get("new_value")))
        if value is None:
            raise ValueError(f"{sample_id} 的更正缺少新的实测干燥秒数。")
        by_sample[sample_id]["dry_seconds"] = float(value)
    return corrected


def reanalyze_original_samples(rows: list[dict], parameter: float, corrections=None) -> dict:
    return analyze(apply_measurement_corrections(rows, corrections), parameter)


def analyze(rows: list[dict], parameter: float) -> dict:
    if not 50 <= parameter <= 95:
        raise ValueError("目标校准覆盖率应在 50% 到 95% 之间。")
    history, candidates = parse_trials(rows)
    train, selection, calibration = chronological_split(history)
    train_actual = targets(train)
    selection_actual = targets(selection)

    variants = {}
    for interactions in INTERACTION_SUBSETS:
        model = make_pipeline(StandardScaler(), Ridge(alpha=2.0))
        model.fit(design(train, interactions), train_actual)
        predicted = model.predict(design(selection, interactions))
        mae = float(np.mean(np.abs(selection_actual - predicted)))
        variants[interactions] = (model, mae)

    baseline, baseline_mae = variants[()]
    kept = min(variants, key=lambda subset: (round(variants[subset][1], 6), len(subset)))
    selected, selected_mae = variants[kept]

    calibration_errors = targets(calibration) - selected.predict(
        design(calibration, kept)
    )
    rank = math.ceil((len(calibration_errors) + 1) * parameter / 100)
    if rank > len(calibration_errors):
        raise ValueError("校准试纸不足以计算当前覆盖率，请增加最近历史试纸或调低覆盖率。")
    margin = max(0.0, float(np.sort(calibration_errors)[rank - 1]))
    calibration_coverage = float(np.mean(calibration_errors <= margin))
    train_inputs = design(train)
    observed_min = train_inputs.min(axis=0)
    observed_max = train_inputs.max(axis=0)
    estimated = selected.predict(design(candidates, kept))
    baseline_estimated = baseline.predict(design(candidates))

    result_rows = []
    priority = {"优先返测": 0, "节拍复核": 1, "常规试机": 2}
    for trial, prediction, main_effects in zip(candidates, estimated, baseline_estimated):
        recipe_seconds = max(1, math.ceil(float(prediction) + margin))
        disposition, reason = retest_reason(trial, observed_min, observed_max, recipe_seconds)
        result_rows.append({
            "sample_id": trial.sample_id,
            "trial_date": trial.day.isoformat(),
            "baseline_s": round(float(main_effects), 2),
            "prediction_s": round(float(prediction), 2),
            "extra_s": round(margin, 2),
            "recommended_s": recipe_seconds,
            "disposition": disposition,
            "reason": reason,
        })
    result_rows.sort(key=lambda row: (priority[row["disposition"]], -row["recommended_s"], row["sample_id"]))
    needs_retest = sum(row["disposition"] != "常规试机" for row in result_rows)

    # 可选的亭级校准：CSV/调用方提供 booth_id 时，按亭汇总最近校准残差。
    # 样本不足不抛错，plan_booth_recipe 会保留试算行并把配方置为 hold。
    booth_recipes = []
    booth_ids = sorted({
        trial.booth_id for trial in (*calibration, *candidates) if trial.booth_id
    })
    prediction_by_sample = {
        trial.sample_id: float(prediction)
        for trial, prediction in zip(candidates, estimated)
    }
    for booth_id in booth_ids:
        booth_retests = [
            {
                "sample_id": trial.sample_id,
                "booth_id": booth_id,
                "residual_s": float(error),
                "measured_s": trial.measured_s,
                "predicted_s": float(trial.measured_s - error),
                "first_registered_at": trial.registered_at,
            }
            for trial, error in zip(calibration, calibration_errors)
            if trial.booth_id == booth_id
        ]
        booth_candidates = [
            {"sample_id": trial.sample_id, "booth_id": booth_id,
             "predicted_s": prediction_by_sample[trial.sample_id]}
            for trial in candidates if trial.booth_id == booth_id
        ]
        if booth_candidates:
            booth_recipes.append(plan_booth_recipe(
                booth_id,
                candidates=booth_candidates,
                retests=booth_retests,
                coverage_pct=parameter,
            ))

    winner = "二阶交叉岭回归" if kept else "主效应岭回归"
    kept_label = "、".join(kept) if kept else "无"

    return {
        "summary": f"按较晚日期的绝对误差选择了{winner}。{len(result_rows)} 张待试纸中有 {needs_retest} 张需先安排返测或节拍复核。",
        "metrics": [
            {"label": "主效应选型 MAE（秒）", "value": round(baseline_mae, 3)},
            {"label": "入选方案 MAE（秒）", "value": round(selected_mae, 3)},
            {"label": "入选交叉项", "value": kept_label},
            {"label": "单侧校准加时（秒）", "value": round(margin, 2)},
            {"label": "校准集覆盖率", "value": f"{calibration_coverage:.1%}"},
            {"label": "训练 / 选型 / 校准张数", "value": f"{len(train)} / {len(selection)} / {len(calibration)}"},
        ],
        "rows": result_rows,
        "booth_recipes": booth_recipes,
        "notes": [
            "同一天的历史试纸始终成组，按日期分入训练、选型和校准。各模型只用训练组确定缩放与回归系数。",
            "选型组各方案 MAE（秒）依次为" + "，".join(
                f"{'、'.join(subset) if subset else '主效应'} {mae:.3f}"
                for subset, (_, mae) in variants.items()
            ) + "。MAE 精确到 6 位小数并列时保留更少交叉项，交叉项数量相同则优先选湿度×墨覆盖率。",
            "校准加时取最近历史的实测减预测残差的单侧顺序统计量，低于零取零。湿热工况漂移时应重做校准。",
            "超出单变量训练范围的候选优先返测。建议秒数用于内部试机，带余量超过 35 秒时还需要站点负责人复核节拍。",
        ],
    }


recalculate_with_original_samples = reanalyze_original_samples
correct_and_reanalyze = reanalyze_original_samples
