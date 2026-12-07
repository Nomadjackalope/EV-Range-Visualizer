"""EV range-risk map: the routing model and the local web server behind it.

Modules
  logs        timestamped startup lines and in-place progress
  strings     pickle-free string tables (road names)
  scenario    validates the settings the browser sends (all user input goes through here)
  tripsearch  numba kernels: energy per road, searches, color codes
  core        contracted "core" graph and the exact fill-in back to every road
  cch         customizable contraction hierarchy (fast exact searches on the core graph)
  model       loads the graph and computes / explains a scenario
  jobs        background computation jobs (one at a time; a new one cancels the old)
  web         HTTP handler: API, static files, security checks and headers

Run it with ``python server.py`` from the project folder.
"""
import os

# Explanations run parallel kernels while a computation may be running its own, from another thread.
# Numba's fallback "workqueue" threading layer aborts the whole process when that happens, so require
# a thread-safe layer (OpenMP or TBB). Set before any module imports numba.
os.environ.setdefault("NUMBA_THREADING_LAYER", "threadsafe")
