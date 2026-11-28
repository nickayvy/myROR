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


def test_link_ttl():
    svc = NowPlayingService(SimpleNamespace(hub=FakeHub(), settings=None), "off")
    svc.record_link("phone", "phone-1", 12.0, -3.0)
    assert [link.id for link in svc.client_links()] == ["phone-1"]
    link, _t = svc.links["phone-1"]
    svc.links["phone-1"] = (link, -1e9)
    assert svc.client_links() == []
