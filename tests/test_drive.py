import asyncio
import threading

import pytest

from tgscout import drive
from tgscout.drive import DriveStuck, guarded


def test_hung_drive_calls_never_starve_the_default_pool():
    async def main():
        release = threading.Event()
        # pile up hung calls, far more than the drive pool can hold
        for _ in range(10):
            with pytest.raises(DriveStuck):
                await guarded(release.wait, timeout=0.05)
        assert drive.hung() == drive.MAX_HUNG
        # the event loop's own pool (DNS lookups, to_thread) still works
        assert await asyncio.wait_for(asyncio.to_thread(lambda: 42), 1) == 42
        await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo("localhost", 80), 2)
        # once the drive comes back, the hung threads return and calls work again
        release.set()
        for _ in range(50):
            if drive.hung() == 0:
                break
            await asyncio.sleep(0.02)
        assert drive.hung() == 0
        assert await guarded(lambda: "ok") == "ok"
    asyncio.run(main())
