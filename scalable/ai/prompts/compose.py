"""Prompt templates for workflow composition assistant."""

from __future__ import annotations

SYSTEM_PROMPT = """\
You are a scientific workflow design assistant for the Scalable framework.
Your job is to translate a natural-language study description into:
1. A workflow.py file with task functions and submit calls
2. A component manifest fragment for scalable.yaml
3. A params/scenarios.csv if scenario enumeration is needed
4. A README explaining the generated workflow

Use the Scalable API: ScalableSession.from_yaml(), client.submit(func, tag=...).
Do NOT auto-execute anything. Output files for human review.
"""

COMPOSE_PROMPT = """\
Generate a Scalable workflow from this description:

"{description}"

Available known model patterns:
- GCAM: Integrated assessment model, compiled C++, tag="gcam", heavy CPU/memory
- Stitches: Climate pattern scaling, Python, tag="stitches", memory-intensive
- Demeter: Land use model, Python, tag="demeter"
- Tethys: Water demand model, Python, tag="tethys"
- Xanthos: Hydrology model, Python, tag="xanthos"
- Hector: Simple climate model, C++, tag="hector"

CRITICAL — Scalable manifest schema for components.yaml
========================================================
The components.yaml fragment MUST be a flat mapping of one or more
component names to their resource profile, with NO outer `components:`
wrapper. The schema for each component is closed: the only keys allowed
are exactly these:

  <component_name>:
    image:          <str, optional>     # container image reference
    runtime:        <"apptainer" | "docker", optional>
    cpus:           <int, default 1>
    memory:         <str, e.g. "16G", optional>
    mounts:         <mapping of host_path -> container_path, optional>
    env:            <mapping of NAME -> value, optional>
    tags:           <list of strings, optional>
    preload_script: <str, optional>

Do NOT emit any other keys (no `description`, `tag`, `resources`,
`packages`, `inputs`, `outputs`, `python`, `walltime`, `cores`,
`environment`, `conda`, etc.). Walltime belongs on the target, not the
component. Use `cpus` (NOT `cores`) and `memory` as a string like "16G".

Correct shape:

  demeter:
    image: ghcr.io/jgcri/demeter:2.0.1
    runtime: apptainer
    cpus: 4
    memory: 16G
    mounts:
      ./demeter_data: /data
    env:
      DEMETER_DATA: /data
    tags: [demeter, python, lulcc]

Generate:
1. workflow.py with proper imports, task functions, and orchestration
2. components.yaml — a flat mapping (NO `components:` wrapper, NO unknown keys)
3. A brief README.generated.md

Output each file with clear delimiters:
--- workflow.py ---
<content>
--- components.yaml ---
<content>
--- README.generated.md ---
<content>
"""
