"""Cooperative execution stop at the existing local and outbound boundaries."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from threading import Condition, RLock
from time import monotonic


class ExecutionStopped(RuntimeError):
    def __init__(self, status: str, reason: str, write_dispatched: bool):
        self.status = status
        self.reason = reason
        self.write_dispatched = write_dispatched
        super().__init__({
            "cancelled": "توقف التنفيذ بطلب المستخدم." if reason == "cancelled" else "انقطع انتظار العميل وتوقفت الاستدعاءات اللاحقة.",
            "failed": "انتهت مهلة التنفيذ وتوقفت الاستدعاءات اللاحقة.",
            "inconclusive": "توقف إرسال طلبات جديدة. قد يكون طلب سابق وصل إلى الخدمة، والنتيجة غير محسومة.",
        }[status])


class ExecutionControl:
    def __init__(self):
        self.condition = Condition()
        self._stop: ExecutionStopped | None = None
        self._finished = False
        self._external = 0
        self._write_dispatched = False
        self._listeners = []
        self._deadlines: dict[object, float] = {}

    @property
    def write_dispatched(self) -> bool:
        with self.condition:
            return self._write_dispatched

    @property
    def is_stopped(self) -> bool:
        with self.condition:
            if self._stop is None and self._deadlines and monotonic() >= min(self._deadlines.values()):
                self.stop("timeout")
            return self._stop is not None

    @property
    def is_finished(self) -> bool:
        with self.condition:
            return self._finished

    def stop(self, reason="cancelled") -> ExecutionStopped | None:
        with self.condition:
            if self._finished:
                return None
            if self._stop is None:
                if self._deadlines and monotonic() >= min(self._deadlines.values()):
                    reason = "timeout"
                status = "inconclusive" if self._external or self._write_dispatched else (
                    "failed" if reason == "timeout" else "cancelled"
                )
                self._stop = ExecutionStopped(status, reason, self._write_dispatched)
                self.condition.notify_all()
                for notify in self._listeners:
                    notify()
            return self._stop

    @contextmanager
    def notify_on_stop(self, callback):
        with self.condition:
            self.check()
            self._listeners.append(callback)
        try:
            yield
        finally:
            with self.condition:
                self._listeners.remove(callback)

    def check(self):
        with self.condition:
            if self._stop is None and self._deadlines and monotonic() >= min(self._deadlines.values()):
                self.stop("timeout")
            if self._stop is not None:
                raise self._stop

    @contextmanager
    def tool_budget(self, timeout):
        key = object()
        deadline = monotonic() + timeout
        with self.condition:
            self.check()
            self._deadlines[key] = deadline
        try:
            yield deadline
        finally:
            with self.condition:
                del self._deadlines[key]

    def finish(self):
        with self.condition:
            self.check()
            self._finished = True

    def wait_for_tool(self, future, deadline):
        def wake(_):
            with self.condition:
                self.condition.notify_all()

        future.add_done_callback(wake)
        with self.condition:
            ready = self.condition.wait_for(
                lambda: self._stop is not None or future.done(), max(0, deadline - monotonic()),
            )
            if not ready:
                self.stop("timeout")
            self.check()
            return future.result()

    @contextmanager
    def admission(self, *, write=False):
        # Admission is synchronized with stop(). An admitted call may already have reached the server.
        with self.condition:
            self.check()
            self._external += 1
            self._write_dispatched |= write
        try:
            yield
        finally:
            with self.condition:
                try:
                    self.check()
                finally:
                    self._external -= 1


_current: ContextVar[ExecutionControl | None] = ContextVar("execution_control", default=None)
_active: dict[str, ExecutionControl] = {}
_active_lock = RLock()


@contextmanager
def execution_scope(operation_id=None):
    current = _current.get()
    if current is not None:
        yield current
        return
    control = ExecutionControl()
    if operation_id:
        with _active_lock:
            if operation_id in _active:
                raise ValueError("Operation is already running")
            _active[operation_id] = control
    token = _current.set(control)
    try:
        yield control
    finally:
        _current.reset(token)
        if operation_id:
            with _active_lock:
                _active.pop(operation_id, None)


def current_execution():
    return _current.get()


@contextmanager
def active_execution(operation_id):
    """Hold the registration stable while deciding whether to cancel."""
    with _active_lock:
        yield _active.get(operation_id)


def check_execution():
    control = _current.get()
    if control is not None:
        control.check()


def external_call(call, *args, write=False, **kwargs):
    control = _current.get()
    if control is None:
        return call(*args, **kwargs)
    with control.admission(write=write):
        return call(*args, **kwargs)


@contextmanager
def external_response(opener, *args, **kwargs):
    from contextlib import nullcontext

    control = _current.get()
    with (control.admission() if control else nullcontext()):
        with opener(*args, **kwargs) as response:
            yield response


async def await_execution(control, function, **kwargs):
    """Stop waiting promptly. A started thread keeps the same stopped control."""
    import asyncio

    loop = asyncio.get_running_loop()
    stopped = loop.create_future()

    def wake():
        def signal():
            if not stopped.done():
                stopped.set_result(None)
        loop.call_soon_threadsafe(signal)

    with control.notify_on_stop(wake):
        task = asyncio.create_task(asyncio.to_thread(function, **kwargs))
        try:
            await asyncio.wait((task, stopped), return_when=asyncio.FIRST_COMPLETED)
            control.check()
            return task.result()
        finally:
            stopped.cancel()
            if not task.done():
                task.cancel()
            elif not task.cancelled():
                task.exception()


def controlled_rpc_proxy(url, **kwargs):
    """The standard transport retries lost responses. Scoped calls get a single send."""
    import xmlrpc.client

    base = xmlrpc.client.SafeTransport if url.startswith("https://") else xmlrpc.client.Transport

    class ScopedTransport(base):
        def request(self, host, handler, request_body, verbose=False):
            if current_execution() is not None:
                check_execution()
                return self.single_request(host, handler, request_body, verbose)
            return super().request(host, handler, request_body, verbose)

    return xmlrpc.client.ServerProxy(url, transport=ScopedTransport(), **kwargs)
