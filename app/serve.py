"""Start the API. Run with: python -m app.serve"""
import os
import tempfile

import uvicorn


def main() -> None:
    # Must be set before any worker process imports prometheus_client.
    with tempfile.TemporaryDirectory(prefix="seatlock-metrics-") as folder:
        os.environ["PROMETHEUS_MULTIPROC_DIR"] = folder
        uvicorn.run(
            "app.main:app",
            host=os.getenv("HOST", "127.0.0.1"),
            port=int(os.getenv("PORT", "8000")),
            workers=int(os.getenv("API_WORKERS", "4")),
            access_log=False,
        )


if __name__ == "__main__":
    main()
