"""Pure-Python learned value heuristic trained on verified Replay Oracle trajectories."""
import argparse
import json
from pathlib import Path


FEATURE_NAMES = (
    "bias",
    "hp_ratio",
    "atk_gain",
    "def_gain",
    "ward_gain",
    "keys_total",
    "gold_scaled",
    "progress",
)


def extract_step_features(step: dict, initial: dict, step_index: int, total_steps: int) -> list[float]:
    """Extract normalized state features from a Replay Oracle trajectory step."""
    init_hp = max(1.0, float(initial.get("hp", 100)))
    init_atk = float(initial.get("attack", 0))
    init_def = float(initial.get("defense", 0))
    init_ward = float(initial.get("ward", 0))
    keys = step.get("钥匙") or ()
    return [
        1.0,
        float(step.get("HP", 0)) / init_hp,
        (float(step.get("攻", init_atk)) - init_atk) / 20.0,
        (float(step.get("防", init_def)) - init_def) / 20.0,
        (float(step.get("魔防", init_ward)) - init_ward) / 20.0,
        float(sum(keys)) / 10.0,
        float(step.get("金币", 0) or 0) / 100.0,
        float(step_index) / max(1.0, float(total_steps)),
    ]


def _solve_linear_system(matrix: list[list[float]], rhs: list[float]) -> list[float]:
    """Solve A x = b via Gaussian elimination with partial pivoting."""
    n = len(rhs)
    aug = [row[:] + [rhs[i]] for i, row in enumerate(matrix)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(aug[r][col]))
        aug[col], aug[pivot] = aug[pivot], aug[col]
        diag = aug[col][col]
        if abs(diag) < 1e-12:
            continue
        inv = 1.0 / diag
        for j in range(col, n + 1):
            aug[col][j] *= inv
        for r in range(n):
            if r == col:
                continue
            factor = aug[r][col]
            if factor == 0.0:
                continue
            for j in range(col, n + 1):
                aug[r][j] -= factor * aug[col][j]
    return [aug[i][n] for i in range(n)]


class LearnedValueHeuristic:
    """Linear ridge-regression value function compatible with bucketed_beam_search(priority_fn=...)."""

    def __init__(self, weights: list[float] | None = None, *, base_weight: float = 0.7):
        if weights is None:
            # Sensible default prior before training
            self.weights = [0.0, 1.0, 0.6, 0.5, 0.2, 0.3, 0.15, 0.4]
        else:
            self.weights = [float(w) for w in weights]
        self.base_weight = float(base_weight)

    def fit_from_records(self, records: list[dict], *, ridge: float = 1.0) -> dict:
        """Fit weights to predict final_hp / initial_hp from Replay Oracle trajectory records."""
        d = len(FEATURE_NAMES)
        xtx = [[ridge if i == j else 0.0 for j in range(d)] for i in range(d)]
        xty = [0.0] * d
        samples = 0

        for rec in records:
            initial = rec.get("tower", {}).get("initial", {})
            label = rec.get("label", {})
            route = label.get("route", [])
            if not route:
                continue
            init_hp = max(1.0, float(initial.get("hp", 100)))
            target = float(label.get("final_hp", 0)) / init_hp
            total = len(route)
            for idx, step in enumerate(route, 1):
                feats = extract_step_features(step, initial, idx, total)
                for i in range(d):
                    fi = feats[i]
                    xty[i] += fi * target
                    for j in range(d):
                        xtx[i][j] += fi * feats[j]
                samples += 1

        if samples == 0:
            raise ValueError("No trajectory steps available for training")
        self.weights = _solve_linear_system(xtx, xty)
        return {"samples": samples, "weights": dict(zip(FEATURE_NAMES, [round(w, 6) for w in self.weights]))}

    def fit_from_jsonl(self, paths, *, ridge: float = 1.0) -> dict:
        records = []
        for p in paths:
            for line in Path(p).read_text(encoding="utf-8").splitlines():
                if line.strip():
                    records.append(json.loads(line))
        return self.fit_from_records(records, ridge=ridge)

    def predict(self, features: list[float]) -> float:
        return sum(w * f for w, f in zip(self.weights, features))

    def __call__(self, node, analysis) -> float:
        """Priority function hook for mota.static_solver.bucketed_beam_search."""
        st = node.state
        tower = analysis.tower
        init = tower.initial
        init_hp = max(1.0, float(init.hp))
        total_events = max(1.0, float(len(tower.events)))
        feats = [
            1.0,
            float(st.hp) / init_hp,
            (float(st.attack) - float(init.attack)) / 20.0,
            (float(st.defense) - float(init.defense)) / 20.0,
            (float(st.ward) - float(init.ward)) / 20.0,
            float(sum(st.keys)) / 10.0,
            float(getattr(st, "gold", 0)) / 100.0,
            float(st.done.bit_count()) / total_events,
        ]
        learned_hp = self.predict(feats) * init_hp
        return self.base_weight * float(st.hp) + (1.0 - self.base_weight) * learned_hp

    def save(self, path) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": 1,
            "features": list(FEATURE_NAMES),
            "weights": self.weights,
            "base_weight": self.base_weight,
        }
        p.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    @classmethod
    def load(cls, path) -> "LearnedValueHeuristic":
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(payload["weights"], base_weight=payload.get("base_weight", 0.7))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--train", action="append", required=True, type=Path, help="Input JSONL trajectory file(s)")
    parser.add_argument("--out", required=True, type=Path, help="Output JSON weights file")
    parser.add_argument("--ridge", type=float, default=1.0)
    args = parser.parse_args(argv)

    model = LearnedValueHeuristic()
    stats = model.fit_from_jsonl(args.train, ridge=args.ridge)
    model.save(args.out)
    print(json.dumps(stats, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
