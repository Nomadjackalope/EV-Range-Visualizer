"""Background computation jobs. A new job cancels any unfinished one, and only one runs at a time."""
import itertools
import threading
import time
import traceback

from .logs import log
from .model import Cancelled
from .scenario import ScenarioError

KEEP_JOBS = 8          # finished jobs kept so the browser can fetch their results


class Job:
    """One scenario computation: its stage text and percent for the progress bar, and its result."""

    _ids = itertools.count(1)

    def __init__(self, sc):
        self.id = next(self._ids)
        self.sc = sc                          # validated scenario (see scenario.validate)
        self.stage = "Queued"
        self.base, self.span = 0.0, 0.0      # pct range of the current stage
        self.progs = []                       # numba progress arrays feeding the current stage
        self.prog_total = 1
        self.progs_arrays = ()                # every progress array of the job (cancel flags live here)
        self.done = False
        self.error = None
        self.result = None
        self.preview = None
        self.cancel = False
        self.timing = []
        self._t = None

    def set_stage(self, name, base, span, progs=(), total=1):
        """Start a new stage covering pct base..base+span, optionally fed by numba progress counters."""
        now = time.time()
        if self._t is not None:
            self.timing.append(f"{self.stage[:18]} {now - self._t:.2f}s")
        self._t = now
        self.stage, self.base, self.span = name, base, span
        self.progs, self.prog_total = list(progs), max(total, 1)

    def pct(self):
        """Overall progress in percent."""
        if self.done:
            return 100.0
        f = 0.0
        if self.progs:
            f = min(1.0, sum(min(float(p[0]), self.prog_total) for p in self.progs) / (len(self.progs) * self.prog_total))
        return round(self.base + self.span * f, 1)

    def check(self):
        """Stop here if a newer job cancelled this one."""
        if self.cancel:
            raise Cancelled()

    def status(self):
        """JSON-ready progress for /api/progress."""
        return dict(stage=self.stage, pct=self.pct(), done=self.done, error=self.error,
                    preview=self.preview is not None)


class Jobs:
    """Starts jobs on the model and keeps the last few for the browser to poll."""

    def __init__(self, model):
        self.model = model
        self.jobs = {}
        self.lock = threading.Lock()

    def get(self, job_id):
        with self.lock:
            return self.jobs.get(job_id)

    def start(self, sc):
        """Cancel unfinished jobs and run the validated scenario sc in a background thread."""
        job = Job(sc)
        with self.lock:
            for old in self.jobs.values():
                if not old.done:
                    old.cancel = True
                    for p in old.progs_arrays:
                        p[1] = 1            # tells running numba searches to stop
            self.jobs[job.id] = job
            for k in sorted(self.jobs)[:-KEEP_JOBS]:
                del self.jobs[k]
        threading.Thread(target=self._run, args=(job,), daemon=True).start()
        return job

    def _run(self, job):
        model = self.model
        with model.compute_lock:
            try:
                job.check()
                job.result = model.compute(job)
            except Cancelled:
                job.error = "cancelled"
            except ScenarioError as e:                   # expected, user-facing message
                job.error = str(e)
            except Exception:
                traceback.print_exc()
                log(f"job {job.id} failed (error above)")
                job.error = "internal error; see the server window"
            finally:
                job.done = True
        if job.error is None:
            model.prepare_previews()
