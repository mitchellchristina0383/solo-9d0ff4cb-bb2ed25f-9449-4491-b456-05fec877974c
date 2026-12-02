#!/usr/bin/env python3
"""Live self-check against a running instance (default http://127.0.0.1:8000).

Usage: python3 scripts/self_check.py [base_url]
Requires only the Python standard library.

Checks, in order:
1. mid-image sync insertion + limit change still delivers the original;
2. repeated submissions of identical bytes get their own image ids, queue
   independently and all deliver, while only one payload copy is held;
3. a mid-transfer query reports only the segments actually received;
4. ``reset`` reclaims the round's payloads.
"""

from __future__ import annotations

import base64
import hashlib
import json
import sys
import urllib.request

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8000"


def call(method: str, path: str, body: dict | None = None) -> dict:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data else {},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def payload_store_stats(state: dict) -> dict:
    """Payload-store counters exposed in /state (absent in older builds)."""
    return state.get("payload_store", {})


def payload_bytes(store: dict) -> int:
    return int(store.get("payload_bytes_held", 0))


def payload_count(store: dict) -> int:
    return int(store.get("unique_payloads", 0))


def main() -> int:
    image = "".join(
        f"PATROL-CAM line={i:03d} {'ABCDEFGHIJ' * (i % 3 + 1)}\n"
        for i in range(1, 9)
    ).encode()
    sha = hashlib.sha256(image).hexdigest()
    checks: dict[str, object] = {}

    call("POST", "/reset")
    call("POST", "/segment-limit", {"limit": 22})
    img = call("POST", "/images", {"content_base64": b64(image), "name": "self-check"})

    mid = call("POST", "/advance", {"ms": 33})
    in_flight = mid["state"]["in_flight_frame"]
    print(f"t=33ms  in-flight segment #{in_flight['frame_id']} "
          f"wire={in_flight['wire_bytes']} sent={in_flight['bytes_received']}")

    sync = call("POST", "/sync", {
        "content_base64": b64(b"TCX-SYNC clock=33ms"),
        "note": "inserted mid-image",
    })
    print(f"sync queued at t={sync['clock_ms']}ms, position={sync['queued_position']}, "
          f"wire={sync['wire_bytes']}B")

    limit = call("POST", "/segment-limit", {"limit": 40})
    print(f"limit 22 -> 40 applied={limit['applied']}, "
          f"effective_from={limit['effective_from']}")
    rejected = call("POST", "/segment-limit", {"limit": 2})
    print(f"limit 2 rejected={not rejected['applied']}, reason={rejected['reason']}, "
          f"limit still {rejected['current_limit']}")
    checks["invalid_limit_rejected"] = not rejected["applied"]
    checks["limit_unchanged_after_reject"] = rejected["current_limit"] == 40

    # ---- query in the middle of the transfer.  At t=33ms the link is inside
    # segment #2 (22 of its 22 wire bytes sent by t=44): the queued 19-byte
    # sync frame runs 44..63, so after another 11 ms the image has two
    # complete segments (20 + 20 data bytes) and #2 is 11/22 on the wire.
    partial = call("POST", "/advance", {"ms": 11})
    mid_detail = call("GET", f"/images/{img['image_id']}")
    completed = mid_detail["segments_completed"]
    expected_data = sum(
        s["content_bytes"]
        for s in mid_detail["segments"]
        if s["completed_ms"] is not None
    )
    expected_prefix = image[:expected_data]
    checks["mid_query_only_received_segments"] = (
        mid_detail["status"] == "transmitting"
        and mid_detail["data_bytes_assembled"] == expected_data
        and expected_data == 20 + 20  # both finished segments, none of the partial one
    )
    checks["mid_query_digest_is_received_prefix"] = (
        mid_detail["received_sha256"] == hashlib.sha256(expected_prefix).hexdigest()
        and mid_detail["received_sha256"] != sha
    )
    checks["mid_query_withholds_content"] = mid_detail["content_base64"] is None
    print(f"mid-query at t={partial['state']['clock_ms']}ms: status={mid_detail['status']} "
          f"segments_completed={completed} data={mid_detail['data_bytes_assembled']}B "
          f"digest={str(mid_detail['received_sha256'])[:16]}...")

    tail = call("POST", "/advance", {"ms": 2000})

    detail = call("GET", f"/images/{img['image_id']}")
    checks["delivered"] = detail["status"] == "delivered"
    checks["sha256_matches"] = detail["received_sha256"] == sha
    checks["bytes_match"] = detail["data_bytes_assembled"] == len(image)

    received = call("GET", "/received")
    sync_frames = [f for f in received["frames"] if f["kind"] == "sync"]
    image_frames = [f for f in received["frames"] if f["kind"] == "image"]
    checks["sync_sent_before_image_finished"] = (
        sync_frames[0]["started_ms"] < detail["delivered_ms"]
    )
    checks["sync_payload_intact"] = (
        base64.b64decode(sync_frames[0]["payload_base64"]) == b"TCX-SYNC clock=33ms"
    )
    checks["every_segment_has_header"] = all(
        f["header_bytes"] == 2 for f in image_frames
    )
    checks["no_segment_over_limit"] = max(f["wire_bytes"] for f in image_frames) <= 40
    checks["wire_bytes_accounted"] = (
        sum(f["wire_bytes"] for f in received["frames"])
        == received["total_bytes_received"]
    )

    print("\nsegment timeline (wire bytes / content bytes / start..end ms):")
    for f in image_frames:
        print(f"  frame {f['frame_id']:>2} seq={f['segment_seq']:>2} "
              f"wire={f['wire_bytes']:>2} data={f['content_bytes']:>2} "
              f"{f['started_ms']}..{f['completed_ms']}"
              f"{'  LAST' if f['last_segment'] else ''}")
    print(f"\nsync frame {sync_frames[0]['frame_id']}: "
          f"{sync_frames[0]['started_ms']}..{sync_frames[0]['completed_ms']} ms, "
          f"note={sync_frames[0]['note']}")
    print(f"image delivered at {detail['delivered_ms']} ms "
          f"({detail['original_bytes']}B image + "
          f"{sum(f['wire_bytes'] for f in received['frames']) - detail['original_bytes']}B "
          f"headers+sync)")
    print(f"idle after delivery: {tail['idle_ms']} ms")

    # ------------------------------------------------- duplicate submissions
    print("\nrepeated identical image submission:")
    call("POST", "/reset")
    call("POST", "/segment-limit", {"limit": 100})
    repeats = 4
    dup_ids = []
    for index in range(repeats):
        dup = call("POST", "/images", {
            "content_base64": b64(image),
            "name": f"repeat-{index + 1}",
        })
        dup_ids.append(dup["image_id"])
    submit_state = call("GET", "/state")
    store = payload_store_stats(submit_state)
    checks["repeat_ids_distinct"] = len(set(dup_ids)) == repeats
    checks["one_payload_after_submit"] = payload_count(store) == 1
    checks["payload_bytes_after_submit"] = payload_bytes(store) == len(image)

    dup_frames = call("POST", "/advance", {"ms": 2000})
    details = [call("GET", f"/images/{i}") for i in dup_ids]
    checks["all_duplicates_delivered"] = all(
        d["status"] == "delivered" and d["verified"] for d in details
    )
    checks["duplicates_share_payload_key"] = (
        len({d["payload_shared"] for d in details}) == 1
        and {d["payload_shared"] for d in details} == {sha}
    )
    checks["duplicate_segments_independent"] = all(
        [s["segment_seq"] for s in d["segments"]] == list(range(len(d["segments"])))
        for d in details
    )
    checks["duplicates_delivered_individually"] = (
        len({d["delivered_ms"] for d in details}) == repeats
        and dup_frames["state"]["counts"]["images_delivered"] == repeats
    )
    end_state = call("GET", "/state")
    end_store = payload_store_stats(end_state)
    checks["one_payload_after_delivery"] = (
        payload_count(end_store) == 1
        and payload_bytes(end_store) == len(image)
    )
    print(f"  ids={dup_ids} statuses={[d['status'] for d in details]}")
    print(f"  delivered_ms={[d['delivered_ms'] for d in details]}")
    print(f"  payload store after delivery: {end_store}")

    # ---------------------------------------------------------------- reset
    call("POST", "/reset")
    reset_state = call("GET", "/state")
    reset_store = payload_store_stats(reset_state)
    checks["reset_reclaims_payloads"] = (
        payload_count(reset_store) == 0 and payload_bytes(reset_store) == 0
    )
    checks["reset_reclaims_images"] = call("GET", "/images") == []
    print(f"  payload store after reset: {reset_store}")

    print()
    failed = [k for k, v in checks.items() if not v]
    for key, value in checks.items():
        print(f"  [{'PASS' if value else 'FAIL'}] {key}")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())

