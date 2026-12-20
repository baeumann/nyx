#!/usr/bin/env python3
"""Tiny load generator (keep-alive connections, one process):  python tests/bench.py http://127.0.0.1:8000/ [seconds] [connections]
It is itself written in Python, so on a small machine it is the bottleneck as much as the server is."""
import asyncio, sys, time
from urllib.parse import urlsplit

url = urlsplit(sys.argv[1])
secs = float(sys.argv[2]) if len(sys.argv) > 2 else 5
conns = int(sys.argv[3]) if len(sys.argv) > 3 else 32
req = ("GET %s%s HTTP/1.1\r\nHost: %s\r\n\r\n" % (url.path or "/", "?" + url.query if url.query else "", url.netloc)).encode()


async def worker(stop, counts):
    r, w = await asyncio.open_connection(url.hostname, url.port or 80)
    while time.time() < stop:
        w.write(req)
        head = await r.readuntil(b"\r\n\r\n")
        n = int(head.lower().split(b"content-length:")[1].split(b"\r\n")[0])
        await r.readexactly(n)
        counts[0] += 1
        if not head.startswith(b"HTTP/1.1 200"):
            counts[1] += 1
    w.close()


async def main():
    counts = [0, 0]
    stop = time.time() + secs
    await asyncio.gather(*(worker(stop, counts) for _ in range(conns)))
    print("%d requests in %.1fs = %d req/s  (%d non-200)" % (counts[0], secs, counts[0] / secs, counts[1]))

asyncio.run(main())
