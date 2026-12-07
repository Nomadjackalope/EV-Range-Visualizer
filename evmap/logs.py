"""Startup and status output: one timestamped line per step, and a progress line for big loads."""
import sys
import threading
import time

T0 = time.time()
LOCK = threading.Lock()


def log(msg):
    """Print a status line prefixed with the seconds since the server started."""
    with LOCK:
        print(f"[{time.time() - T0:6.1f}s] {msg}", flush=True)


class Progress:
    """One line that updates in place in a terminal (a few plain lines when the output is redirected)."""

    def __init__(self, label):
        self.label = label
        self.tty = sys.stdout.isatty()
        self.last = -1

    def update(self, frac, detail=""):
        """Show progress as a fraction 0..1, with an optional detail such as "2.1 of 5.6 GB"."""
        if self.tty:
            with LOCK:
                print(f"\r[{time.time() - T0:6.1f}s] {self.label}: {frac:4.0%} {detail}    ", end="", flush=True)
        elif int(frac * 4) > self.last:          # 0, 25, 50, 75, 100%
            self.last = int(frac * 4)
            log(f"{self.label}: {frac:.0%} {detail}")

    def done(self, msg):
        """Clear the progress line and print a final status line."""
        if self.tty:
            with LOCK:
                print("\r" + " " * 100 + "\r", end="", flush=True)
        log(msg)
