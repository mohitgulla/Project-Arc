"""Check the MCP answer content type/charset for tools/list and tools/call (E29.2)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from robinhood_spike_common import client  # noqa: E402

c, pin = client()
orig = c.http.post
seen = []


def spy(*a, **kw):
    r = orig(*a, **kw)
    method = (kw.get("json") or {}).get("method")
    raw = r.content
    seen.append(
        (
            method,
            r.headers.get("Content-Type"),
            r.encoding,
            b"\xc3\xa2\xc2\x80" in raw,
            b"\xe2\x80\x94" in raw,
            b"\\u00e2\\u0080" in raw,
            b"\\u2014" in raw,
        )
    )
    return r


c.http.post = spy
c.list_tools()
c.call("get_trade_approval_setting")
print("method, ctype, encoding, raw_double_utf8, raw_utf8_emdash, escaped_mojibake, escaped_emdash")
for s in seen:
    print(s)
