"""Compare first-step timing with and without the optional dsh skill catalog.

Run in a quiet installed Linux checkout. This uses fresh, synthetic projects,
the real dsh runtime and a loopback model for every trial. No provider traffic.
"""

import json
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory

from forgecode_dsh.eval_cases import CASES
from forgecode_dsh.runtime import AgentRuntime
from forgecode_dsh.workflow import _first_step


def measure(skip_skills):
    case = CASES["cache-ttl"]
    with TemporaryDirectory(prefix="fc-skills-") as tmp:
        root = Path(tmp)
        work, home, external = root / "work", root / "home", root / "external"
        work.mkdir()
        external.mkdir()
        case.create(work, external)
        with AgentRuntime(
            work,
            home,
            timeout=60,
            demo=True,
            eval_model="script-reference",
            block_handler=case.handler("script-reference"),
            skip_skills=skip_skills,
        ) as agent:
            run = agent.run(
                case.task, [case.target], tests=["tests/test_public.py"], new_test=case.new_test
            )
        timing = _first_step(home)
        if run["finish_reason"] != "completed" or not timing:
            raise RuntimeError("Missing first-step evidence or incomplete scripted turn.")
        return {"skip_skills": skip_skills, **timing}


def main():
    rows = [measure(skip) for skip in (False, True, True, False) * 3]
    results = {}
    for skip, key in ((False, "default"), (True, "skip_skills")):
        selected = [r for r in rows if r["skip_skills"] == skip]
        results[key] = {
            field: median(r[field] for r in selected) for field in ("engine_ms", "pre_step_hook_ms")
        }
    print(
        json.dumps(
            {"mode": "scripted", "case": "cache-ttl", "median_ms": results, "rows": rows}, indent=2
        )
    )


if __name__ == "__main__":
    main()
