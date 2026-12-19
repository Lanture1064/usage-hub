"""Keep local service credentials out of test collection and execution."""
import os

# app.config loads the environment at import time, before fixtures run.
os.environ["USAGE_HUB_SKIP_DOTENV"] = "1"
