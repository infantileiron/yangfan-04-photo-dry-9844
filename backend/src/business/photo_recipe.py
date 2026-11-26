"""Input checks and traceable feature construction for photo-paper trials."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date

import numpy as np


FEATURES = ("humidity_pct", "paper_c", "ink_cover_pct", "air_mps")
FEATURE_LABELS = ("相对湿度", "纸面温度", "墨覆盖率", "出风风速")
INK_INTERACTION = "湿度×墨覆盖率"
AIR_INTERACTION = "湿度×风速"
INTERACTION_SUBSETS = ((), (INK_INTERACTION,), (AIR_INTERACTION,), (INK_INTERACTION, AIR_INTERACTION))
HISTORY = "历史试纸"
CANDIDATE = "待试机"
CYCLE_LIMIT_S = 35


@dataclass(frozen=True)
class Trial:
    sample_id: str
    role: str
    day: date
    features: tuple[float, ...]
    measured_s: float | None
    booth_id: str | None = None
    registered_at: str | None = None


def parse_trials(rows: list[dict]) -> tuple[dict[date, list[Trial]], list[Trial]]:
    history = defaultdict(list)
    candidates = []
    for row in rows:
        sample_id = row["sample_id"]
        try:
            day = date.fromisoformat(row["trial_date"])
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{sample_id} 的试纸日期应使用 YYYY-MM-DD。") from exc
        if row["trial_date"] != day.isoformat():
            raise ValueError(f"{sample_id} 的试纸日期应使用 YYYY-MM-DD。")

        role = row["sample_role"]
        measured_s = row.get("dry_seconds")
        booth_id = row.get("booth_id") or row.get("booth") or row.get("亭号") or row.get("相亭编号")
        registered_at = row.get("first_registered_at") or row.get("registered_at") or row.get("首次登记时间")
        if role == HISTORY and measured_s is None:
            raise ValueError(f"{sample_id} 缺少历史干燥秒数。")
        if role == CANDIDATE and measured_s is not None:
            raise ValueError(f"{sample_id} 的待试机行应留空干燥秒数。")
        trial = Trial(
            sample_id, role, day, tuple(float(row[key]) for key in FEATURES), measured_s,
            booth_id=str(booth_id) if booth_id not in (None, "") else None,
            registered_at=str(registered_at) if registered_at not in (None, "") else None,
        )
        if role == HISTORY:
            history[day].append(trial)
        elif role == CANDIDATE:
            candidates.append(trial)
        else:
            raise ValueError(f"{sample_id} 的试纸用途应为历史试纸或待试机。")

    if len(history) < 10 or not candidates:
        raise ValueError("至少需要 10 个不同日期的历史试纸，以及 1 张待试机试纸。")
    if min(trial.day for trial in candidates) <= max(history):
        raise ValueError("待试机日期必须晚于所有历史试纸日期。")
    return history, candidates


def chronological_split(history: dict[date, list[Trial]]) -> tuple[list[Trial], ...]:
    days = sorted(history)
    train_end = len(days) * 3 // 5
    selection_end = len(days) * 4 // 5
    partitions = (days[:train_end], days[train_end:selection_end], days[selection_end:])
    train, selection, calibration = (
        [trial for day in group for trial in history[day]]
        for group in partitions
    )
    if len(train) < 16 or len(selection) < 8 or len(calibration) < 8:
        raise ValueError("按历史日期拆分后，训练、选型和校准至少需要 16、8、8 张试纸。")
    return train, selection, calibration


def design(trials: list[Trial], interactions: tuple[str, ...] = ()) -> np.ndarray:
    features = np.array([trial.features for trial in trials], dtype=float)
    if not interactions:
        return features
    humidity = features[:, 0] - 50
    ink_cover = (features[:, 2] - 50) / 100
    airflow = features[:, 3] - 1.2
    products = {INK_INTERACTION: humidity * ink_cover, AIR_INTERACTION: humidity * airflow}
    return np.column_stack((features, *(products[interaction] for interaction in interactions)))


def targets(trials: list[Trial]) -> np.ndarray:
    return np.array([trial.measured_s for trial in trials], dtype=float)


def retest_reason(trial: Trial, observed_min: np.ndarray, observed_max: np.ndarray,
                  recipe_seconds: int) -> tuple[str, str]:
    outside = [
        label for label, value, lower, upper in
        zip(FEATURE_LABELS, trial.features, observed_min, observed_max)
        if value < lower or value > upper
    ]
    if outside:
        return "优先返测", "超训练范围：" + "、".join(outside)
    if recipe_seconds > CYCLE_LIMIT_S:
        return "节拍复核", f"带余量计时超过 {CYCLE_LIMIT_S} 秒试机节拍"
    return "常规试机", "输入在训练范围内，进入试机验证"
