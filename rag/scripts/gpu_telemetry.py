"""Owned nvidia-smi sampling; whole-card measurements, explicit missing data."""
import csv
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import math
import statistics
import subprocess
import sys
import threading
import time

FIELDS = ('index', 'uuid', 'memory.total', 'memory.used', 'utilization.gpu',
          'utilization.memory', 'temperature.gpu', 'clocks.current.graphics',
          'clocks.current.memory', 'power.draw', 'pstate')
KEYS = ('gpu_index', 'gpu_uuid', 'memory_total_mib', 'memory_used_mib', 'gpu_percent',
        'memory_controller_percent', 'temperature_c', 'graphics_mhz', 'memory_mhz',
        'power_watts', 'pstate')
METRICS = KEYS[2:-1]


@contextmanager
def keep_awake(set_state=None):
    """Hold a Windows thread execution request for this operation, then restore it."""
    if set_state is None:
        if sys.platform != 'win32':
            yield False
            return
        import ctypes
        set_state = ctypes.WinDLL('kernel32', use_last_error=True).SetThreadExecutionState
        set_state.argtypes = [ctypes.c_uint]
        set_state.restype = ctypes.c_uint
    continuous = 0x80000000
    previous = set_state(continuous | 0x00000001)
    if not previous:
        raise OSError('Windows system execution request failed')
    try:
        yield True
    finally:
        if not set_state(previous | continuous):
            raise OSError('Windows execution state restoration failed')


def parse_sample(line):
    values = next(csv.reader([line]))
    if len(values) != len(KEYS):
        raise ValueError('unexpected nvidia-smi column count')
    row = {}
    for key, value in zip(KEYS, values):
        value = value.strip()
        if key in ('gpu_uuid', 'pstate'):
            row[key] = value
        elif value.startswith('[') or value in ('N/A', ''):
            row[key] = None
        else:
            number = float(value)
            if not math.isfinite(number):
                raise ValueError('nonfinite GPU measurement')
            row[key] = number
    return row


def summarize(samples, start, end, max_gap=2):
    """Left-held readings clipped to a window; long missing gaps are excluded."""
    samples = sorted(samples, key=lambda r: r['monotonic'])
    result = {'window_seconds': end-start, 'readings_in_window': sum(
        start <= r['monotonic'] <= end for r in samples)}
    for field in METRICS:
        values, weighted, covered = [], 0.0, 0.0
        for i, row in enumerate(samples):
            t = row['monotonic']
            next_t = samples[i+1]['monotonic'] if i+1 < len(samples) else end
            dt = max(0, min(end, next_t, t+max_gap)-max(start, t))
            value = row.get(field)
            if dt and value is not None:
                values.append(value)
                weighted += value*dt
                covered += dt
        result[field] = {'time_weighted_mean': weighted/covered if covered else None,
                         'sample_peak': max(values) if values else None,
                         'covered_seconds': covered}
    return result


class GpuSampler:
    def __init__(self, path, interval_ms=200, gpu_index=0, command=None):
        if type(interval_ms) is not int or interval_ms < 100:
            raise ValueError('GPU interval must be an integer of at least 100ms')
        self.path = path
        self.interval_ms = interval_ms
        self.command = command or ['nvidia-smi', f'--id={gpu_index}',
            '--query-gpu='+','.join(FIELDS), '--format=csv,noheader,nounits',
            f'--loop-ms={interval_ms}']
        self.samples = []
        self.errors = []
        self.first = threading.Event()
        self.process = self.reader = self.output = self.stderr = None

    def _read(self):
        try:
            for line in self.process.stdout:
                try:
                    row = parse_sample(line)
                    row.update(monotonic=time.monotonic(), utc=datetime.now(timezone.utc).isoformat())
                    self.output.write(json.dumps(row, separators=(',', ':'))+'\n')
                    self.output.flush()
                    self.samples.append(row)
                    self.first.set()
                except (ValueError, OSError) as error:
                    self.errors.append(type(error).__name__+': '+str(error))
        finally:
            self.first.set()

    def __enter__(self):
        try:
            self.output = self.path.open('x', encoding='utf-8', newline='\n')
            self.stderr = self.path.with_suffix('.stderr.log').open('xb')
            self.process = subprocess.Popen(self.command, stdout=subprocess.PIPE, stderr=self.stderr,
                text=True, encoding='utf-8', creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0)
            self.reader = threading.Thread(target=self._read, name='gpu-sampler')
            self.reader.start()
            if not self.first.wait(10) or not self.samples:
                raise RuntimeError('GPU sampler did not produce a valid reading')
            self.check()
            return self
        except BaseException:
            self.close()
            raise

    def check(self):
        if self.errors or self.process.poll() is not None:
            raise RuntimeError('GPU telemetry failed; see sampler logs')

    def close(self):
        if self.process:
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=5)
            if self.reader:
                self.reader.join(timeout=5)
                if self.reader.is_alive():
                    raise RuntimeError('GPU reader did not stop')
            if self.process.stdout:
                self.process.stdout.close()
        for stream in (self.output, self.stderr):
            if stream:
                stream.close()

    def __exit__(self, *_):
        self.close()


def describe(values):
    values = [v for v in values if v is not None]
    return {'n': len(values), 'median': statistics.median(values) if values else None,
            'minimum': min(values) if values else None, 'maximum': max(values) if values else None}
