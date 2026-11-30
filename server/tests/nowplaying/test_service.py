import asyncio
from types import SimpleNamespace

from nowplaying.service import NowPlayingService


class FakeHub:
    def __init__(self):
        self.sent = []

    @property
    def counts(self):
        return {"mirror": 1, "phone": 0}

    def subscribers(self, topic):
        return 1

    async def broadcast(self, type_, data=None, *, audience="all", topic=None):
        self.sent.append((type_, data))
        return 1


async def test_changes_in_one_turn_coalesce():
    hub = FakeHub()
    svc = NowPlayingService(SimpleNamespace(hub=hub, settings=None), "off")
    for _ in range(5):
        svc.changed()
    await asyncio.sleep(0.01)
    states = [d for t, d in hub.sent if t == "nowplaying.state"]
    assert len(states) == 1
    assert states[0]["version"] == 5
    svc.changed()
    await asyncio.sleep(0.01)
    assert len([1 for t, _ in hub.sent if t == "nowplaying.state"]) == 2
