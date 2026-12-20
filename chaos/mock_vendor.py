"""A fake search vendor: random latency, random failures, and an exact call count.

It counts what a real vendor would put on the bill, so the chaos test can
compare our ledger with the truth.

Also runs alone:  python chaos/mock_vendor.py 9000
"""

import asyncio
import json
import random
import sys
from collections import Counter

BODY = json.dumps(
    {"results": [{"url": "https://mock.example/1", "title": "Mock", "content": "A mock result."}]}
)


class MockVendor:
    def __init__(self, seed: int | None = None, latency: tuple[float, float] = (0.1, 0.6)):
        self.random = random.Random(seed)
        self.latency = latency
        self.calls = Counter()  # outcome → how many

    @property
    def billed(self) -> int:
        """Calls a vendor may charge for: all except the rejected ones (429)."""
        return self.calls.total() - self.calls["429"]

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode().lower()
            length = int(head.split("content-length:")[1].split("\r\n")[0])
            await reader.readexactly(length)
            outcome = self.random.choices(["200", "429", "500", "drop"], [88, 4, 4, 4])[0]
            self.calls[outcome] += 1  # billed on arrival, even if the caller dies now
            await asyncio.sleep(self.random.uniform(*self.latency))
            if outcome != "drop":  # drop = close without any answer
                body = BODY if outcome == "200" else '{"error": "mock"}'
                writer.write(
                    f"HTTP/1.1 {outcome} Mock\r\nContent-Type: application/json\r\n"
                    f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n{body}".encode()
                )
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass  # the worker was killed during its call
        finally:
            writer.close()

    async def start(self, host: str = "127.0.0.1", port: int = 0) -> asyncio.Server:
        return await asyncio.start_server(self.handle, host, port)


async def _main(port: int) -> None:
    server = await MockVendor().start("0.0.0.0", port)
    await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(_main(int(sys.argv[1])))
