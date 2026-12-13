"""Teaching task lifecycle business logic (V2-D01).

Sub-modules:
  * claim    - idempotent student claim (TrainingRun + TaskClaim + audit, one tx)
  * progress - REAL progress computation from append-only event rows

Design rule for this package
----------------------------
`progress.py` must NOT import `src.persistence`: the authoritative read path
(`src/persistence/repository.py`) imports the progress function, so importing
persistence back from here would create a cycle
(persistence/__init__ -> repository -> tasks.progress -> persistence.models).
Everything the pure function needs is passed in as plain values.
"""
