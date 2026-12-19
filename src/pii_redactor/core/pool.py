"""Dual-ProcessPoolExecutor elastic worker pool with Win32 Job Object and idle TTL."""

from __future__ import annotations

import collections
import ctypes
import multiprocessing
import os
import sys
import threading
import time
from collections.abc import Sequence
from concurrent.futures import Future, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pii_redactor.config import PolicyConfig
from pii_redactor.core.worker import (
    execute_worker_task,
    get_worker_diagnostics,
    init_worker_process,
    warmup_worker_models,
)
from pii_redactor.types import CommitEnvelope, ModelPaths, WorkerTask

_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001


@dataclass(frozen=True)
class PoolStatus:
    """Snapshot of elastic worker pool activity for GUI LED derivation."""

    warm_alive: bool
    burst_workers: int
    in_flight_count: int
    last_error: str | None


if sys.platform == "win32":

    class _JobObjectBasicLimitInformation(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", ctypes.c_uint32),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", ctypes.c_uint32),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", ctypes.c_uint32),
            ("SchedulingClass", ctypes.c_uint32),
        ]

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JobObjectExtendedLimitInformation(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JobObjectBasicLimitInformation),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    _kernel32.CreateJobObjectW.restype = ctypes.c_void_p
    _kernel32.SetInformationJobObject.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
    ]
    _kernel32.SetInformationJobObject.restype = ctypes.c_int
    _kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    _kernel32.OpenProcess.restype = ctypes.c_void_p
    _kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _kernel32.AssignProcessToJobObject.restype = ctypes.c_int
    _kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    _kernel32.CloseHandle.restype = ctypes.c_int


class _Win32JobObject:
    """Win32 Job Object configured with KILL_ON_JOB_CLOSE to prevent orphan workers."""

    def __init__(self) -> None:
        self._handle: int | None = None
        if sys.platform != "win32":
            return
        handle = _kernel32.CreateJobObjectW(None, None)
        if not handle:
            return
        info = _JobObjectExtendedLimitInformation()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = _kernel32.SetInformationJobObject(
            handle,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            _kernel32.CloseHandle(handle)
            return
        self._handle = int(handle)

    def assign_pid(self, pid: int) -> bool:
        if sys.platform != "win32" or self._handle is None or pid <= 0:
            return False
        proc = _kernel32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, 0, pid)
        if not proc:
            return False
        try:
            return bool(_kernel32.AssignProcessToJobObject(self._handle, proc))
        finally:
            _kernel32.CloseHandle(proc)

    def close(self) -> None:
        if sys.platform == "win32" and self._handle is not None:
            _kernel32.CloseHandle(self._handle)
            self._handle = None


class ElasticWorkerPool:
    """Two-pool spawn executor: 1 warm C1 worker + up to 3 burst C2..C4 workers with TTL."""

    def __init__(
        self,
        *,
        model_paths: ModelPaths,
        config_dir: Path,
        cfg: PolicyConfig,
        vault_path: Path | None = None,
        max_workers: int | None = None,
        idle_ttl_s: float | None = None,
    ) -> None:
        self._model_paths = model_paths
        self._config_dir = config_dir
        self._cfg = cfg
        self._vault_path = vault_path

        logical_cpus = os.cpu_count() or 4
        requested_max = max_workers if max_workers is not None else cfg.max_workers
        effective_max = max(1, min(4, requested_max, max(1, logical_cpus // 2)))

        self._warm_intra_threads = min(4, max(1, logical_cpus // 2))
        self._burst_max_workers = max(0, min(3, effective_max - 1))
        self._burst_intra_threads = max(1, logical_cpus // 8)
        self._idle_ttl_s = idle_ttl_s if idle_ttl_s is not None else cfg.worker_idle_ttl_s
        self._warm_idle_ttl_s = float(cfg.warm_idle_ttl_s)

        self._mp_ctx = multiprocessing.get_context("spawn")
        self._lock = threading.Lock()
        self._warm_pool: ProcessPoolExecutor | None = None
        self._warm_generation: int = 0
        self._warm_idle_timer: threading.Timer | None = None
        self._burst_pool: ProcessPoolExecutor | None = None
        self._burst_generation: int = 0
        self._idle_timer: threading.Timer | None = None
        self._in_flight: int = 0
        self._burst_in_flight: int = 0
        self._warm_busy: int = 0
        self._burst_busy: int = 0
        self._pending_batch: collections.deque[tuple[WorkerTask, Future[CommitEnvelope]]] = (
            collections.deque()
        )
        self._warmup_in_flight: bool = False
        self._warmup_gen_done: int = -1
        self._last_error: str | None = None
        self._closed: bool = False
        self._job_object = _Win32JobObject()
        self._bound_pids: set[int] = set()

    @property
    def max_total_workers(self) -> int:
        return 1 + self._burst_max_workers

    def _bind_pool_processes_locked(self, pool: ProcessPoolExecutor | None) -> None:
        if pool is None:
            return
        procs = getattr(pool, "_processes", None)
        if not isinstance(procs, dict):
            return
        for pid in list(procs.keys()):
            if isinstance(pid, int) and pid not in self._bound_pids:
                if self._job_object.assign_pid(pid):
                    self._bound_pids.add(pid)

    def _ensure_warm_pool_locked(self) -> ProcessPoolExecutor:
        if self._warm_idle_timer is not None:
            self._warm_idle_timer.cancel()
            self._warm_idle_timer = None
        if self._warm_pool is None:
            self._warm_generation += 1
            self._warm_pool = ProcessPoolExecutor(
                max_workers=1,
                mp_context=self._mp_ctx,
                initializer=init_worker_process,
                initargs=(
                    self._model_paths,
                    self._config_dir,
                    self._cfg,
                    self._vault_path,
                    self._warm_intra_threads,
                    False,
                    True,
                ),
            )
        return self._warm_pool

    def _ensure_burst_pool_locked(self) -> ProcessPoolExecutor | None:
        if self._burst_max_workers <= 0:
            return None
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None
        if self._burst_pool is None:
            self._burst_generation += 1
            self._burst_pool = ProcessPoolExecutor(
                max_workers=self._burst_max_workers,
                mp_context=self._mp_ctx,
                initializer=init_worker_process,
                initargs=(
                    self._model_paths,
                    self._config_dir,
                    self._cfg,
                    self._vault_path,
                    self._burst_intra_threads,
                    True,
                    False,
                ),
            )
        return self._burst_pool

    def _schedule_burst_idle_locked(self) -> None:
        if self._closed or self._burst_pool is None or self._burst_in_flight > 0:
            return
        if self._idle_timer is not None:
            self._idle_timer.cancel()
        gen = self._burst_generation
        delay = max(0.05, float(self._idle_ttl_s))
        timer = threading.Timer(delay, self._on_burst_idle_timeout, args=(gen,))
        timer.daemon = True
        self._idle_timer = timer
        timer.start()

    def _on_burst_idle_timeout(self, expected_gen: int) -> None:
        pool_to_close: ProcessPoolExecutor | None = None
        with self._lock:
            if (
                self._closed
                or expected_gen != self._burst_generation
                or self._burst_in_flight > 0
                or self._burst_pool is None
            ):
                return
            pool_to_close = self._burst_pool
            self._burst_pool = None
            self._burst_generation += 1
            self._idle_timer = None
        if pool_to_close is not None:
            pool_to_close.shutdown(wait=False, cancel_futures=False)

    def _schedule_warm_idle_locked(self) -> None:
        if (
            self._closed
            or self._warm_pool is None
            or self._in_flight > 0
            or self._warm_idle_ttl_s <= 0
        ):
            return
        if self._warm_idle_timer is not None:
            self._warm_idle_timer.cancel()
        gen = self._warm_generation
        delay = max(1.0, float(self._warm_idle_ttl_s))
        timer = threading.Timer(delay, self._on_warm_idle_timeout, args=(gen,))
        timer.daemon = True
        self._warm_idle_timer = timer
        timer.start()

    def _on_warm_idle_timeout(self, expected_gen: int) -> None:
        pool_to_close: ProcessPoolExecutor | None = None
        with self._lock:
            if (
                self._closed
                or expected_gen != self._warm_generation
                or self._in_flight > 0
                or self._warm_pool is None
            ):
                return
            pool_to_close = self._warm_pool
            self._warm_pool = None
            self._warm_generation += 1
            self._warm_idle_timer = None
        if pool_to_close is not None:
            pool_to_close.shutdown(wait=False, cancel_futures=False)

    def release_idle_workers(self) -> bool:
        """Immediately recycle idle warm and burst workers to reclaim RAM."""
        warm_to_close: ProcessPoolExecutor | None = None
        burst_to_close: ProcessPoolExecutor | None = None
        with self._lock:
            if self._closed or self._in_flight > 0 or self._warmup_in_flight:
                return False
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None
            if self._warm_idle_timer is not None:
                self._warm_idle_timer.cancel()
                self._warm_idle_timer = None
            if self._burst_pool is not None:
                burst_to_close = self._burst_pool
                self._burst_pool = None
                self._burst_generation += 1
            if self._warm_pool is not None:
                warm_to_close = self._warm_pool
                self._warm_pool = None
                self._warm_generation += 1
        if burst_to_close is not None:
            burst_to_close.shutdown(wait=False, cancel_futures=False)
        if warm_to_close is not None:
            warm_to_close.shutdown(wait=False, cancel_futures=False)
        return (burst_to_close is not None) or (warm_to_close is not None)

    def _on_warmup_done(self, fut: Future[bool], expected_gen: int) -> None:
        broken = False
        ok = False
        if not fut.cancelled():
            exc = fut.exception()
            if isinstance(exc, BrokenProcessPool):
                broken = True
            elif exc is None:
                ok = bool(fut.result())

        with self._lock:
            self._warmup_in_flight = False
            if broken and expected_gen == self._warm_generation:
                self._warm_pool = None
                self._warm_generation += 1
            elif ok and expected_gen == self._warm_generation and self._warm_pool is not None:
                self._warmup_gen_done = expected_gen
            if self._in_flight == 0 and self._warm_pool is not None:
                self._schedule_warm_idle_locked()

    def warmup_async(self) -> Future[bool] | None:
        """Silently pre-warm C1 ONNX sessions in background without affecting UI in_flight LEDs."""
        with self._lock:
            if self._closed or self._in_flight > 0 or self._warmup_in_flight:
                return None
            if self._warm_pool is not None and self._warmup_gen_done == self._warm_generation:
                return None
            pool = self._ensure_warm_pool_locked()
            gen = self._warm_generation
            try:
                fut: Future[bool] = pool.submit(warmup_worker_models)
            except (BrokenProcessPool, RuntimeError):
                self._warm_pool = None
                pool = self._ensure_warm_pool_locked()
                gen = self._warm_generation
                fut = pool.submit(warmup_worker_models)
            self._bind_pool_processes_locked(pool)
            self._warmup_in_flight = True
            def _warmup_cb(f: Future[bool]) -> None:
                self._on_warmup_done(f, gen)

            fut.add_done_callback(_warmup_cb)
            return fut

    def _on_future_done(self, fut: Future[Any], *, is_burst: bool) -> None:
        broken = False
        if not fut.cancelled():
            exc = fut.exception()
            if isinstance(exc, BrokenProcessPool):
                broken = True

        with self._lock:
            self._in_flight = max(0, self._in_flight - 1)
            if is_burst:
                self._burst_in_flight = max(0, self._burst_in_flight - 1)
                self._burst_busy = max(0, self._burst_busy - 1)
            else:
                self._warm_busy = max(0, self._warm_busy - 1)

            if broken:
                self._last_error = "ERR_RUNTIME"
                if is_burst:
                    self._burst_pool = None
                    self._burst_generation += 1
                else:
                    self._warm_pool = None
                    self._warm_generation += 1

            self._drain_pending_locked()

            if is_burst and self._burst_in_flight == 0 and self._burst_pool is not None:
                self._schedule_burst_idle_locked()
            if self._in_flight == 0 and self._warm_pool is not None:
                self._schedule_warm_idle_locked()

    def _on_batch_item_done(
        self,
        inner_fut: Future[CommitEnvelope],
        outer_fut: Future[CommitEnvelope],
        *,
        is_burst: bool,
    ) -> None:
        cancelled = inner_fut.cancelled()
        exc: BaseException | None = None
        result: CommitEnvelope | None = None
        if not cancelled:
            exc = inner_fut.exception()
            if exc is None:
                result = inner_fut.result()

        with self._lock:
            self._in_flight = max(0, self._in_flight - 1)
            if is_burst:
                self._burst_in_flight = max(0, self._burst_in_flight - 1)
                self._burst_busy = max(0, self._burst_busy - 1)
            else:
                self._warm_busy = max(0, self._warm_busy - 1)

            if isinstance(exc, BrokenProcessPool):
                self._last_error = "ERR_RUNTIME"
                if is_burst:
                    self._burst_pool = None
                    self._burst_generation += 1
                else:
                    self._warm_pool = None
                    self._warm_generation += 1

            self._drain_pending_locked()

            if is_burst and self._burst_in_flight == 0 and self._burst_pool is not None:
                self._schedule_burst_idle_locked()
            if self._in_flight == 0 and self._warm_pool is not None:
                self._schedule_warm_idle_locked()

        if not outer_fut.done():
            if cancelled:
                outer_fut.cancel()
            elif exc is not None:
                outer_fut.set_exception(exc)
            elif result is not None:
                outer_fut.set_result(result)

    def _dispatch_batch_item_locked(
        self,
        task: WorkerTask,
        outer_fut: Future[CommitEnvelope],
        *,
        is_burst: bool,
    ) -> None:
        if is_burst:
            pool = self._ensure_burst_pool_locked()
            if pool is None:
                is_burst = False
                pool = self._ensure_warm_pool_locked()
        else:
            pool = self._ensure_warm_pool_locked()

        try:
            inner_fut: Future[CommitEnvelope] = pool.submit(execute_worker_task, task)
        except (BrokenProcessPool, RuntimeError):
            self._last_error = "ERR_RUNTIME"
            if is_burst:
                self._burst_pool = None
                self._burst_generation += 1
                pool = self._ensure_burst_pool_locked()
                if pool is None:
                    is_burst = False
                    pool = self._ensure_warm_pool_locked()
            else:
                self._warm_pool = None
                self._warm_generation += 1
                pool = self._ensure_warm_pool_locked()
            inner_fut = pool.submit(execute_worker_task, task)

        self._bind_pool_processes_locked(pool)
        if is_burst:
            self._burst_in_flight += 1
            self._burst_busy += 1
        else:
            self._warm_busy += 1

        def _batch_cb(f: Future[CommitEnvelope]) -> None:
            self._on_batch_item_done(f, outer_fut, is_burst=is_burst)

        inner_fut.add_done_callback(_batch_cb)

    def _drain_pending_locked(self) -> None:
        """Dynamically steal queued batch tasks onto whichever warm or burst slot is free."""
        while self._pending_batch and not self._closed:
            if self._warm_busy < 1:
                task, outer_fut = self._pending_batch.popleft()
                self._dispatch_batch_item_locked(task, outer_fut, is_burst=False)
            elif self._burst_max_workers > 0 and self._burst_busy < self._burst_max_workers:
                task, outer_fut = self._pending_batch.popleft()
                self._dispatch_batch_item_locked(task, outer_fut, is_burst=True)
            else:
                break

    def _submit_to_warm_locked(
        self, fn: Any, *args: Any
    ) -> Future[Any]:
        pool = self._ensure_warm_pool_locked()
        try:
            fut = pool.submit(fn, *args)
        except (BrokenProcessPool, RuntimeError):
            self._warm_pool = None
            self._last_error = "ERR_RUNTIME"
            pool = self._ensure_warm_pool_locked()
            fut = pool.submit(fn, *args)
        self._bind_pool_processes_locked(pool)
        self._in_flight += 1
        self._warm_busy += 1
        fut.add_done_callback(lambda f: self._on_future_done(f, is_burst=False))
        return fut

    def _submit_to_burst_locked(
        self, fn: Any, *args: Any
    ) -> Future[Any]:
        pool = self._ensure_burst_pool_locked()
        if pool is None:
            return self._submit_to_warm_locked(fn, *args)
        try:
            fut = pool.submit(fn, *args)
        except (BrokenProcessPool, RuntimeError):
            self._burst_pool = None
            self._burst_generation += 1
            self._last_error = "ERR_RUNTIME"
            pool = self._ensure_burst_pool_locked()
            if pool is None:
                return self._submit_to_warm_locked(fn, *args)
            fut = pool.submit(fn, *args)
        self._bind_pool_processes_locked(pool)
        self._in_flight += 1
        self._burst_in_flight += 1
        self._burst_busy += 1
        fut.add_done_callback(lambda f: self._on_future_done(f, is_burst=True))
        return fut

    def submit_single(self, task: WorkerTask) -> Future[CommitEnvelope]:
        """Submit one task to the warm C1 pool."""
        with self._lock:
            if self._closed:
                raise RuntimeError("ElasticWorkerPool has been shut down")
            return self._submit_to_warm_locked(execute_worker_task, task)

    def submit_batch(self, tasks: Sequence[WorkerTask]) -> list[Future[CommitEnvelope]]:
        """Submit a batch via dynamic work-stealing across warm C1 and burst C2..C4 pools."""
        if not tasks:
            return []
        outer_futures: list[Future[CommitEnvelope]] = []
        with self._lock:
            if self._closed:
                raise RuntimeError("ElasticWorkerPool has been shut down")
            for task in tasks:
                outer_fut: Future[CommitEnvelope] = Future()
                self._pending_batch.append((task, outer_fut))
                outer_futures.append(outer_fut)
            self._in_flight += len(tasks)
            self._drain_pending_locked()
        return outer_futures

    def submit_diagnostic(
        self, pool_kind: Literal["warm", "burst"] = "warm"
    ) -> Future[dict[str, int | bool]]:
        """Submit a non-sensitive diagnostic probe to warm or burst pool (for tests)."""
        with self._lock:
            if self._closed:
                raise RuntimeError("ElasticWorkerPool has been shut down")
            if pool_kind == "burst":
                return self._submit_to_burst_locked(get_worker_diagnostics)
            return self._submit_to_warm_locked(get_worker_diagnostics)

    def status_snapshot(self) -> PoolStatus:
        """Return current pool activity snapshot for GUI LED rendering."""
        with self._lock:
            return PoolStatus(
                warm_alive=self._warm_pool is not None,
                burst_workers=self._burst_max_workers if self._burst_pool is not None else 0,
                in_flight_count=self._in_flight,
                last_error=self._last_error,
            )

    def active_worker_pids(self) -> list[int]:
        """Return PIDs of currently alive worker child processes."""
        pids: list[int] = []
        with self._lock:
            for pool in (self._warm_pool, self._burst_pool):
                procs = getattr(pool, "_processes", None)
                if isinstance(procs, dict):
                    for pid, proc in procs.items():
                        if isinstance(pid, int) and proc.is_alive():
                            pids.append(pid)
        return sorted(set(pids))

    def shutdown(self, wait: bool = True, timeout_s: float = 1.0) -> None:
        """Gracefully or forcefully terminate all worker pools and release Job Object."""
        pools: list[ProcessPoolExecutor] = []
        pending_to_cancel: list[Future[CommitEnvelope]] = []
        with self._lock:
            self._closed = True
            while self._pending_batch:
                _, outer_fut = self._pending_batch.popleft()
                pending_to_cancel.append(outer_fut)
            self._in_flight = 0
            self._warm_busy = 0
            self._burst_busy = 0
            self._burst_in_flight = 0
            self._warmup_in_flight = False
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None
            if self._warm_idle_timer is not None:
                self._warm_idle_timer.cancel()
                self._warm_idle_timer = None
            if self._warm_pool is not None:
                pools.append(self._warm_pool)
                self._warm_pool = None
                self._warm_generation += 1
            if self._burst_pool is not None:
                pools.append(self._burst_pool)
                self._burst_pool = None
                self._burst_generation += 1

        for fut in pending_to_cancel:
            fut.cancel()

        procs_to_reap: list[Any] = []
        for pool in pools:
            proc_map = getattr(pool, "_processes", None)
            if isinstance(proc_map, dict):
                procs_to_reap.extend(proc_map.values())
            pool.shutdown(wait=wait, cancel_futures=not wait)

        if not wait and procs_to_reap:
            deadline = time.monotonic() + max(0.1, timeout_s)
            for proc in procs_to_reap:
                remaining = max(0.0, deadline - time.monotonic())
                proc.join(timeout=remaining)
            for proc in procs_to_reap:
                if proc.is_alive():
                    try:
                        proc.terminate()
                    except OSError:
                        pass
            for proc in procs_to_reap:
                proc.join(timeout=0.5)

        self._job_object.close()
