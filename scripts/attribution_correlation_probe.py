#!/usr/bin/env python3
"""One-shot, privacy-preserving observational probe for the deployed gateway.

Run on the gateway host with its deployed venv, as an account able to read
its bearer token and reach CDP. Report and private directory must be outside
this repository. Never run twice with the same key.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import secrets
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

UUID = re.compile(r"(?i)\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b")


def digest(salt: bytes, identifier: str) -> str:
    return hashlib.sha256(salt + identifier.lower().encode()).hexdigest()


def uuid_paths(value, salt, path=""):
    """Return all UUID occurrences in a decoded payload, including duplicates."""
    found = []
    if isinstance(value, list):
        for i, child in enumerate(value):
            found.extend(uuid_paths(child, salt, f"{path}[{i}]"))
    elif isinstance(value, dict):
        # Dictionary keys can themselves contain secrets; use no raw key names.
        for i, child in enumerate(value.values()):
            found.extend(uuid_paths(child, salt, f"{path}[value:{i}]"))
    elif isinstance(value, str):
        for match in UUID.finditer(value):
            found.append({"path": path, "hash": digest(salt, match.group())})
    return found


def response_candidates(body: bytes, salt: bytes):
    found, malformed = [], 0
    for line in body.decode("utf-8", "replace").splitlines():
        try:
            rows = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rows, list):
            continue
        for row in rows:
            if isinstance(row, list) and len(row) >= 3 and row[:2] == ["wrb.fr", "vrrFtb"]:
                try:
                    payload = json.loads(row[2])
                except (TypeError, ValueError):
                    malformed += 1
                    continue
                found.extend(uuid_paths(payload, salt))
    return found, malformed


def correlate(candidates, tiles, baseline):
    return [dict(candidate, strategy=entry["strategy"], ready_at=entry["ready_at"],
                 fetchable_at=entry["fetchable_at"], bytes_sha256=entry["bytes_sha256"])
            for candidate in candidates for entry in tiles
            if candidate["hash"] == entry["hash"] and entry["hash"] not in baseline
            and entry.get("ready_at") and entry.get("fetchable_at")]


def targets(port):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=3) as response:
        return json.load(response)


def private_write(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(data)


# Return raw values only to this process, never to the report. Scope identity
# extraction to a tile's descendants to avoid associating adjacent cards.
SNAPSHOT = r'''JSON.stringify([...document.querySelectorAll('flow-image-tile')].map(t => {
 const result=[]; const add=(strategy,value)=>{if(value) result.push({strategy,value})};
 for (const e of [t,...t.querySelectorAll('*')]) {
  for(const a of e.attributes) if(a.name.startsWith('data-')) add('data_attribute',a.value);
  add('aria_label',e.getAttribute('aria-label'));
 }
 const img=t.querySelector('img'); const src=img && (img.currentSrc||img.src)||'';
 add('image_src_path',src.split('?')[0]);
 return {identities:result,src,ready:!!(img && img.complete && img.naturalWidth>0),
         has_image:!!img};
}))'''


async def main(args):
    import httpx2
    import websockets
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from flow_gateway_independent.flow_driver import WebSocketCdpLink, _fetch_bytes_via_browser, _verify_image_evidence

    salt = secrets.token_bytes(32)
    private_write(args.private_dir / "salt", salt.hex())
    key = "correlation-" + str(uuid.uuid4())
    private_write(args.private_dir / "key", key)
    report = {"initialized_at": None, "submitted_at": None, "finished_at": None,
              "snapshots": [], "candidates": [], "matches": [], "counters": {"responses": 0, "malformed": 0, "attach_errors": 0},
              "outcome": {}}
    baseline, entries, candidates, links = set(), {}, [], {}
    baselined_targets = set()
    start_targets = {x["id"] for x in targets(args.port)}
    submitted = asyncio.Event()
    done = asyncio.Event()

    async def watch():
        while not done.is_set():
            try:
                pages = targets(args.port)
                for page in pages:
                    tid = page.get("id")
                    if page.get("type") != "page" or tid in start_targets or tid in links or not page.get("webSocketDebuggerUrl"):
                        continue
                    ws = await websockets.connect(page["webSocketDebuggerUrl"], max_size=64*1024*1024)
                    link = WebSocketCdpLink(ws, target_id=tid, debug_port=args.port)
                    # Observe all batchexecute POSTs with f.req method tokens.
                    original = link._capture_event
                    async def capture(message, link=link, original=original):
                        p = message.get("params", {})
                        if message.get("method") == "Network.requestWillBeSent":
                            req = p.get("request", {})
                            url = urllib.parse.urlsplit(req.get("url", ""))
                            if req.get("method") == "POST" and url.path.endswith('/batchexecute'):
                                for data in urllib.parse.parse_qs(req.get("postData", "")).get("f.req", []):
                                    try:
                                        batch = json.loads(data)
                                        methods = [row[0] for group in batch if isinstance(group, list) for row in group if isinstance(row, list) and row and isinstance(row[0], str) and re.fullmatch(r'[A-Za-z0-9]{6}', row[0])]
                                    except (ValueError, TypeError, IndexError):
                                        methods = []
                                    if methods:
                                        if "vrrFtb" in methods and not submitted.is_set():
                                            report["observed_submit_at"] = time.time()
                                            submitted.set()
                                        link._capture_requests[p.get("requestId")] = {"buffer": b"", "chunks": []}
                        await original(message)
                    link._capture_event = capture
                    link.arm_create_capture()
                    await link._send("Network.enable")
                    links[tid] = link
                for tid, link in list(links.items()):
                    try:
                        sample = json.loads(await link.evaluate(SNAPSHOT))
                        now = time.time()
                        snapshot = {"timestamp": now, "tile_count": len(sample), "ready_count": sum(bool(t["ready"]) for t in sample), "tiles": []}
                        report["snapshots"].append(snapshot)
                        for tile in sample:
                            tile_sample = {"ready_count": int(bool(tile["ready"])), "image_count": int(bool(tile["has_image"])), "identities": []}
                            snapshot["tiles"].append(tile_sample)
                            for ident in tile["identities"]:
                                for match in UUID.finditer(ident["value"]):
                                    h = digest(salt, match.group())
                                    tile_sample["identities"].append({"hash": h, "strategy": ident["strategy"]})
                                    if not submitted.is_set() or tid not in baselined_targets:
                                        baseline.add(h)
                                    e = entries.setdefault((h, ident["strategy"]), {"hash": h, "strategy": ident["strategy"], "first_seen_at": now})
                                    if tile["ready"]:
                                        e.setdefault("ready_at", now)
                                        if tile["src"] and "fetchable_at" not in e:
                                            try:
                                                ct, data = await _fetch_bytes_via_browser(link, tile["src"])
                                                _verify_image_evidence(ct, data)
                                                e["fetchable_at"] = time.time()
                                                e["bytes_sha256"] = hashlib.sha256(data).hexdigest()
                                            except Exception:
                                                pass
                        baselined_targets.add(tid)
                    except Exception:
                        report["counters"]["attach_errors"] += 1
                await asyncio.sleep(1)
            except Exception:
                report["counters"]["attach_errors"] += 1
                await asyncio.sleep(1)
        for link in links.values():
            for reply in link._capture_requests.values():
                if reply.get("response_seen"):
                    report["counters"]["responses"] += 1
                    found, malformed = response_candidates(reply["buffer"] + b"".join(reply["chunks"]), salt)
                    candidates.extend(found)
                    report["counters"]["malformed"] += malformed
            # Do NOT call link.close(): it closes the service-owned tab.
            await link._ws.close()

    try:
        token = args.token_file.read_text().strip()
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=360.0) as client:
            async with streamable_http_client(args.endpoint, http_client=client) as (read, write):
                async with ClientSession(read, write, read_timeout_seconds=360) as session:
                    await session.initialize()
                    await session.send_ping()
                    ping = await session.call_tool("ping", {})
                    if ping.is_error:
                        raise RuntimeError("read-only ping tool failed")
                    report["initialized_at"] = time.time()
                    task = asyncio.create_task(watch())
                    await asyncio.sleep(1)
                    report["submitted_at"] = time.time()
                    try:
                        result = await session.call_tool("submit_billable_operation", {"idempotency_key": key, "payload": {"kind": "flow_image", "prompt": "a red apple on a plain white background", "count": 1}})
                        report["outcome"]["is_error"] = bool(result.is_error)
                        for block in result.content:
                            if hasattr(block, "text"):
                                try:
                                    data = json.loads(block.text)
                                    status = str(data.get("status", "")).lower()
                                    if status in {"succeeded", "failed", "unknown"}:
                                        report["outcome"]["status_code"] = {"succeeded": 1, "failed": 2, "unknown": 3}[status]
                                except (ValueError, TypeError):
                                    pass
                    finally:
                        await asyncio.sleep(3)
                        done.set()
                        await task
    finally:
        report["finished_at"] = time.time()
        report["candidates"] = candidates
        report["tiles"] = list(entries.values())
        report["matches"] = correlate(candidates, report["tiles"], baseline)
        report["counters"]["baseline"] = len(baseline)
        try:
            private_write(args.report, json.dumps(report, indent=2))
        finally:
            (args.private_dir / "salt").unlink(missing_ok=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--private-dir", type=Path, required=True)
    p.add_argument("--report", type=Path, required=True)
    p.add_argument("--token-file", type=Path, required=True)
    p.add_argument("--endpoint", default="https://flow.mice.zone/mcp")
    p.add_argument("--port", type=int, default=9319)
    args = p.parse_args()
    asyncio.run(main(args))
