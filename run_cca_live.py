"""Run the realtime CCA analysis window from the project root."""
import os

for variable in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ[variable] = "1"

if __name__ == "__main__":
    from cca_live.app import main

    raise SystemExit(main())
