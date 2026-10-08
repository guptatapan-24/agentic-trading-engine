# NFO ingestion runner

Separate process, run on the machine that has NetBird, TWS and a Python 3.10 venv. It makes **outbound HTTPS calls
only** to the backend, opens no port, and performs one hard-coded workflow. Contract: `docs/ingestion_agent_contract.md`.

```
python -m venv .venv-runner
.venv-runner/Scripts/activate            # Windows;  source .venv-runner/bin/activate  on macOS/Linux
pip install -r ingestion_runner/requirements.txt
copy ingestion_runner\.env.example ingestion_runner\.env   # then edit; cp on macOS/Linux
```

Run everything from the **repository root** (the package records `git rev-parse HEAD` of the working directory):

| Command | What it does |
|---|---|
| `python -m ingestion_runner --check-only` | Prints every check, latest DB date, Dropbox newest date and pending dates. Needs no backend. Exit 0 only if all checks are green. |
| `python -m ingestion_runner` | Heartbeat every 10 s, polls for a requested run every 3 s. |
| `python -m ingestion_runner --once` | Same, but exits after performing one run (`--idle-timeout N` gives up after N s without one). |
| `python -m ingestion_runner --discard-scratch --yes` | MOVES a retained scratch Parquet into quarantine. Never deletes. Operator use only. |

`nfo_pipeline/` is an unmodified snapshot of the working package. Do not edit it.

Tests (no network, no ibapi needed): `cd ingestion_runner && python -m pytest`.
