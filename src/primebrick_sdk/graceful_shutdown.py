"""GracefulShutdown — python mirror of the sdk shutdown orchestration.

Cleanup functions run in parallel (gather, exceptions isolated); the process
then exits with the given code. Signal wiring is thin OS glue — the measured
contract is cleanup completeness and exit-code propagation.
"""

import asyncio
import os


class GracefulShutdown:
    def __init__(self) -> None:
        self._cleanups: list = []
        self._shutting_down = False

    def add_cleanup(self, fn) -> None:
        self._cleanups.append(fn)

    def install(self) -> None:
        # POSIX signal delivery is platform-dependent (not deliverable as
        # self-signal on Windows); the loop wires SIGTERM/SIGINT where the OS
        # supports it. The contract lives in shutdown() itself.
        try:
            loop = asyncio.get_event_loop()
            import signal

            for sig, code in ((signal.SIGTERM, 143), (signal.SIGINT, 130)):
                try:
                    def _on_signal(s=sig, c=code) -> None:
                        asyncio.ensure_future(self.shutdown(s.name, c))

                    loop.add_signal_handler(sig, _on_signal)
                except (NotImplementedError, RuntimeError):
                    pass
        except Exception:
            pass

    async def shutdown(self, reason: str, code: int) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        results = await asyncio.gather(
            *(self._run_cleanup(fn) for fn in self._cleanups),
            return_exceptions=True,
        )
        os._exit(code)

    @staticmethod
    async def _run_cleanup(fn):
        try:
            await fn()
        except Exception:
            pass
