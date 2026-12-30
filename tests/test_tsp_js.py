import json
import random
import subprocess
from pathlib import Path

import pytest

from bili_foodie.tsp import compute_path_cost, solve_tsp


def test_js_tsp_matches_python_shared_vectors_and_asymmetric_costs() -> None:
    tsp_js = Path(__file__).resolve().parent.parent / "src" / "bili_foodie" / "assets" / "tsp.js"
    fixtures_path = Path(__file__).parent / "fixtures" / "tsp_vectors.json"
    vectors = json.loads(fixtures_path.read_text(encoding="utf-8"))["vectors"]

    # Add 10 random 15-node asymmetric matrices (>13)
    rng = random.Random(123)
    random_cases = []
    for idx in range(10):
        n = 15
        dur = [[0.0 if i == j else float(rng.randint(60, 2000)) for j in range(n)] for i in range(n)]
        dist = [[0.0 if i == j else float(rng.randint(200, 12000)) for j in range(n)] for i in range(n)]
        random_cases.append({"name": f"rand_{idx}", "durations": dur, "distances": dist, "start_idx": None})

    script = f"""
    const fs = require('fs');
    const vm = require('vm');
    const sandbox = {{ module: {{ exports: {{}} }}, exports: {{}} }};
    vm.runInNewContext(fs.readFileSync({json.dumps(str(tsp_js))}, 'utf8'), sandbox);
    const {{ solveTsp, computePathCost }} = sandbox.module.exports;
    const input = JSON.parse(fs.readFileSync(0, 'utf8'));
    const out = input.map(c => {{
      const sol = solveTsp(c.durations, c.distances, c.start_idx, 13);
      const re = computePathCost(sol.order, c.durations, c.distances);
      return {{ name: c.name, sol, re }};
    }});
    process.stdout.write(JSON.stringify(out));
    """
    proc = subprocess.run(
        ["node", "-e", script],
        input=json.dumps(vectors + random_cases),
        text=True,
        capture_output=True,
        check=True,
    )
    results = json.loads(proc.stdout)

    # Check exact vectors agree identically with Python solver
    for vec, res in zip(vectors, results[: len(vectors)]):
        py_sol = solve_tsp(vec["durations"], vec["distances"], start_idx=vec["start_idx"], exact_limit=13)
        js_sol = res["sol"]
        assert js_sol["exact"] is py_sol.exact
        assert js_sol["order"] == py_sol.order, vec["name"]
        assert js_sol["totalDurationSec"] == pytest.approx(py_sol.total_duration_sec)
        assert js_sol["totalDistanceM"] == pytest.approx(py_sol.total_distance_m)
        assert res["re"][0] == pytest.approx(js_sol["totalDurationSec"])
        assert res["re"][1] == pytest.approx(js_sol["totalDistanceM"])

    # Check random asymmetric 15-node matrices have exact recomputed directed cost
    for rc, res in zip(random_cases, results[len(vectors) :]):
        js_sol = res["sol"]
        assert js_sol["exact"] is False
        assert sorted(js_sol["order"]) == list(range(15))
        py_dur, py_dist = compute_path_cost(js_sol["order"], rc["durations"], rc["distances"])
        assert js_sol["totalDurationSec"] == pytest.approx(py_dur)
        assert js_sol["totalDistanceM"] == pytest.approx(py_dist)
