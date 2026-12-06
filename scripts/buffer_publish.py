#!/usr/bin/env python3
"""
Buffer GraphQL Multi-Platform Auto-Scheduler.

Connects to Buffer's official GraphQL API (https://api.buffer.com) using BUFFER_API_KEY,
discovers connected TikTok / Instagram / YouTube channels, respects Buffer Free's
10-queued-posts-per-channel limit (or Essentials higher queues) plus YouTube's
9/rolling-24h cap, and schedules verified GitHub Release MP4 clips cleanly.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

from socialclaw_publish import (
    DEFAULT_DAILY_CAP,
    DEFAULT_SPACING_MINUTES,
    _ensure_shorts_suffix,
    compute_next_slot,
    provider_daily_cap,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
STATE_FILE = REPO_ROOT / "output" / "buffer_state.json"
BUFFER_API_URL = "https://api.buffer.com"
DEFAULT_MAX_QUEUE = 10  # Buffer Free plan caps concurrent queued posts at 10 per channel
BUFFER_DEFAULT_SPACING_MINUTES = 180  # Space future posts 3h apart so each clip gets organic reach
BUFFER_PROVIDER_DAILY_CAPS = {
    "youtube": 2,   # Buffer enforces max 2 YouTube posts per day
    "tiktok": 4,    # 4 top clips/day avoids spam throttling on TikTok
    "instagram": 6, # 6 top Reels/day avoids repost-bot throttling vs 35/day
}


def buffer_daily_cap(provider: str, fallback_cap: int = DEFAULT_DAILY_CAP) -> int:
    cap = BUFFER_PROVIDER_DAILY_CAPS.get(provider, provider_daily_cap(provider, fallback_cap))
    return min(fallback_cap, cap) if fallback_cap > 0 else cap


def _load_env() -> None:
    env_path = REPO_ROOT / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _api_key() -> str:
    _load_env()
    key = (os.environ.get("BUFFER_API_KEY") or "").strip()
    if not key:
        raise RuntimeError("BUFFER_API_KEY is not set in environment or .env.")
    return key


class BufferRateLimitError(RuntimeError):
    def __init__(self, reset_epoch: int, message: str) -> None:
        super().__init__(message)
        self.reset_epoch = reset_epoch


def _key_fingerprint(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:12]


def _gql(
    session: requests.Session,
    api_key: str,
    query: str,
    variables: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"query": query}
    if variables:
        payload["variables"] = variables
    resp = session.post(
        BUFFER_API_URL,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json=payload,
        timeout=45,
    )
    if resp.status_code == 429:
        now_ep = int(time.time())
        try:
            reset_ep = int(resp.headers.get("x-ratelimit-reset") or 0)
        except ValueError:
            reset_ep = 0
        if reset_ep <= now_ep:
            try:
                retry_s = int(resp.headers.get("Retry-After") or 3600)
            except ValueError:
                retry_s = 3600
            reset_ep = now_ep + max(60, retry_s)
        raise BufferRateLimitError(reset_ep, f"Buffer 429 Too Many Requests (resets at {reset_ep}): {resp.text[:250]}")
    resp.raise_for_status()
    data = resp.json()
    if data.get("errors"):
        raise RuntimeError(f"Buffer GraphQL error: {json.dumps(data['errors'])[:400]}")
    return data.get("data") or {}


def _load_state() -> dict[str, Any]:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"scheduled": {}}


def _save_state(state: dict[str, Any]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


def _normalize_service(service: str | None) -> str:
    s = (service or "").strip().lower()
    if "tiktok" in s:
        return "tiktok"
    if "instagram" in s:
        return "instagram"
    if "youtube" in s:
        return "youtube"
    return s


def fetch_buffer_channels(session: requests.Session, api_key: str) -> list[dict[str, Any]]:
    orgs = _gql(
        session,
        api_key,
        "query { account { organizations { id name } } }",
    ).get("account", {}).get("organizations", [])
    channels: list[dict[str, Any]] = []
    for org in orgs:
        org_id = str(org["id"]).replace('"', "")
        res = _gql(
            session,
            api_key,
            f'query {{ channels(input: {{ organizationId: "{org_id}" }}) {{ id name displayName service isQueuePaused }} }}',
        )
        for ch in res.get("channels", []):
            ch["organizationId"] = org_id
            ch["provider"] = _normalize_service(ch.get("service"))
            channels.append(ch)
    return channels


def build_buffer_create_input(
    provider: str,
    channel_id: str,
    item: dict[str, Any],
    video_url: str,
    due_at_iso: str,
) -> dict[str, Any]:
    base_caption = str(item.get("caption") or item.get("title") or "").strip()
    if provider == "tiktok":
        text = str(item.get("tiktokCaption") or base_caption).strip()[:2200]
        metadata = {"tiktok": {"isAiGenerated": False}}
    elif provider == "instagram":
        text = str(item.get("instagramCaption") or base_caption).strip()[:2200]
        metadata = {"instagram": {"type": "reel", "shouldShareToFeed": True, "isAiGenerated": False}}
    elif provider == "youtube":
        raw_title = str(item.get("youtubeTitle") or item.get("title") or "GTA 6 Highlight")
        yt_title = _ensure_shorts_suffix(raw_title, max_len=100)
        text = base_caption[:5000]
        metadata = {
            "youtube": {
                "title": yt_title,
                "type": "short",
                "categoryId": "20",
                "privacy": "public",
                "madeForKids": False,
                "isAiGenerated": False,
                "notifySubscribers": True,
                "embeddable": True,
            }
        }
    else:
        text = base_caption[:2000]
        metadata = {}

    return {
        "channelId": channel_id,
        "text": text,
        "schedulingType": "automatic",
        "mode": "customScheduled",
        "needsApproval": False,
        "dueAt": due_at_iso,
        "assets": [
            {
                "video": {
                    "url": video_url,
                    "metadata": {"thumbnailOffset": 1500},
                }
            }
        ],
        "metadata": metadata,
    }


def _create_buffer_post(session: requests.Session, api_key: str, post_input: dict[str, Any]) -> dict[str, Any]:
    mutation = """
    mutation CreateVideoPost($input: CreatePostInput!) {
      createPost(input: $input) {
        __typename
        ... on PostActionSuccess {
          post { id dueAt status }
        }
        ... on MutationError {
          message
        }
      }
    }
    """
    data = _gql(session, api_key, mutation, variables={"input": post_input})
    res = data.get("createPost") or {}
    if res.get("__typename") == "MutationError" or res.get("message"):
        raise RuntimeError(f"Buffer createPost error: {res.get('message')}")
    return res.get("post") or res


def _load_socialclaw_context() -> tuple[set[tuple[str, str]], dict[str, list[datetime]]]:
    """Return SocialClaw scheduled {(clip, provider)} pairs and recent/future publish timestamps."""
    sc_state = REPO_ROOT / "output" / "socialclaw_state.json"
    if not sc_state.exists():
        return set(), {}
    try:
        scheduled = json.loads(sc_state.read_text(encoding="utf-8")).get("scheduled", {})
        dupes: set[tuple[str, str]] = set()
        times_by_prov: dict[str, list[datetime]] = {}
        for key, rec in scheduled.items():
            parts = str(key).split(":")
            if len(parts) >= 3:
                prov = parts[2]
                dupes.add((parts[1], prov))
                raw_pub = str((rec or {}).get("publishAt") or "")
                if raw_pub:
                    try:
                        dt = datetime.fromisoformat(raw_pub.replace("Z", "+00:00")).astimezone(timezone.utc)
                        times_by_prov.setdefault(prov, []).append(dt)
                    except ValueError:
                        pass
        return dupes, times_by_prov
    except Exception:
        return set(), {}


def _fetch_live_scheduled_by_provider(
    session: requests.Session,
    api_key: str,
    channels: list[dict[str, Any]],
) -> dict[str, list[datetime]]:
    """Query Buffer live scheduled queue per channel so slot counts stay accurate."""
    out: dict[str, list[datetime]] = {}
    q = """
    query GetScheduledPosts($input: PostsInput!) {
      posts(input: $input) {
        edges { node { id channelId dueAt status } }
      }
    }
    """
    for ch in channels:
        ch_id = ch.get("id")
        org_id = ch.get("organizationId")
        prov = ch.get("provider")
        if not ch_id or not org_id or not prov:
            continue
        try:
            data = _gql(
                session,
                api_key,
                q,
                {"input": {"organizationId": str(org_id), "filter": {"status": ["scheduled"], "channelIds": [str(ch_id)]}}},
            )
        except BufferRateLimitError:
            raise
        except Exception:
            continue
        for edge in data.get("posts", {}).get("edges", []):
            node = edge.get("node") or {}
            raw_due = str(node.get("dueAt") or "")
            if not raw_due:
                continue
            try:
                dt = datetime.fromisoformat(raw_due.replace("Z", "+00:00")).astimezone(timezone.utc)
                out.setdefault(prov, []).append(dt)
            except ValueError:
                continue
    return out


def _get_channels_cached(
    session: requests.Session,
    api_key: str,
    state: dict[str, Any],
    ttl_seconds: int = 86400,
) -> list[dict[str, Any]]:
    fp = _key_fingerprint(api_key)
    if state.get("key_fp") != fp:
        state["key_fp"] = fp
        state.pop("rate_limited_until", None)
        state.pop("cached_channels", None)
        state.pop("cached_channels_at", None)
    now_ep = int(time.time())
    cached = state.get("cached_channels")
    cached_at = int(state.get("cached_channels_at") or 0)
    if isinstance(cached, list) and cached and (now_ep - cached_at) < ttl_seconds:
        return cached
    channels = fetch_buffer_channels(session, api_key)
    state["cached_channels"] = channels
    state["cached_channels_at"] = now_ep
    _save_state(state)
    return channels


def publish_to_buffer(
    manifest_items: list[tuple[str, dict[str, Any], str]],
    max_queue_per_channel: int = DEFAULT_MAX_QUEUE,
    daily_cap: int = DEFAULT_DAILY_CAP,
    spacing_minutes: int = BUFFER_DEFAULT_SPACING_MINUTES,
    skip_socialclaw_dupes: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Schedule clip entries [(batch_key, item, public_mp4_url)] across connected Buffer channels."""
    api_key = _api_key()
    state = _load_state()
    fp = _key_fingerprint(api_key)
    now_ep = int(time.time())
    now_utc = datetime.now(timezone.utc)

    # Clear old rate-limit lock automatically if API key changed
    if state.get("key_fp") == fp and int(state.get("rate_limited_until") or 0) > now_ep:
        until_iso = datetime.fromtimestamp(int(state["rate_limited_until"]), tz=timezone.utc).isoformat()
        print(f"[Buffer] Skipping run: rate limited until {until_iso}")
        return {"ok": False, "rate_limited_until": until_iso, "scheduled_count": 0, "posts": []}

    # Local fast-path: if cached channels exist and all show >= max_queue future slots in state, avoid polling GraphQL
    if (
        max_queue_per_channel > 0
        and state.get("key_fp") == fp
        and isinstance(state.get("cached_channels"), list)
        and state["cached_channels"]
    ):
        local_future: dict[str, int] = {}
        for _, rec in state.get("scheduled", {}).items():
            p = rec.get("provider")
            raw_d = str(rec.get("dueAt") or "")
            if not p or not raw_d:
                continue
            try:
                if datetime.fromisoformat(raw_d.replace("Z", "+00:00")).astimezone(timezone.utc) > now_utc:
                    local_future[p] = local_future.get(p, 0) + 1
            except ValueError:
                continue
        cached_provs = [
            c.get("provider") for c in state["cached_channels"] if c.get("provider") in ("tiktok", "instagram", "youtube")
        ]
        if cached_provs and all(local_future.get(p, 0) >= max_queue_per_channel for p in cached_provs):
            return {"ok": True, "channels": cached_provs, "scheduled_count": 0, "skipped_full_local": True, "posts": []}

    session = requests.Session()
    try:
        channels = _get_channels_cached(session, api_key, state)
        live_scheduled = _fetch_live_scheduled_by_provider(session, api_key, channels)
    except BufferRateLimitError as exc:
        state["key_fp"] = fp
        state["rate_limited_until"] = exc.reset_epoch
        _save_state(state)
        until_iso = datetime.fromtimestamp(exc.reset_epoch, tz=timezone.utc).isoformat()
        print(f"[Buffer] Rate limit hit; cooling down until {until_iso}")
        return {"ok": False, "rate_limited_until": until_iso, "scheduled_count": 0, "posts": []}

    by_provider = {
        ch["provider"]: ch for ch in channels if ch.get("provider") in ("tiktok", "instagram", "youtube")
    }
    sc_dupes, sc_times_by_prov = _load_socialclaw_context() if skip_socialclaw_dupes else (set(), {})

    # Track active future scheduled timestamps per provider from Buffer live queue + local state
    future_by_prov: dict[str, list[datetime]] = {p: list(dts) for p, dts in live_scheduled.items()}
    all_times_by_prov: dict[str, list[datetime]] = {
        p: list(sc_times_by_prov.get(p, [])) + list(live_scheduled.get(p, []))
        for p in set(sc_times_by_prov) | set(live_scheduled)
    }
    for _, rec in state.get("scheduled", {}).items():
        prov = rec.get("provider")
        raw_due = rec.get("dueAt", "")
        if not prov or not raw_due:
            continue
        try:
            dt = datetime.fromisoformat(raw_due.replace("Z", "+00:00")).astimezone(timezone.utc)
        except ValueError:
            continue
        if dt not in all_times_by_prov.get(prov, []):
            all_times_by_prov.setdefault(prov, []).append(dt)
        if dt > now_utc and not live_scheduled.get(prov):
            future_by_prov.setdefault(prov, []).append(dt)

    full_providers: set[str] = set()
    out: dict[str, Any] = {"ok": True, "channels": list(by_provider.keys()), "scheduled_count": 0, "posts": []}
    for batch_key, item, mp4_url in manifest_items:
        clip_name = str(item.get("clip") or "").strip()
        if not clip_name or item.get("qaPassed") is False:
            continue

        for prov, ch in by_provider.items():
            if prov in full_providers:
                continue
            dedup_key = f"{batch_key}:{clip_name}:{prov}"
            if dedup_key in state.get("scheduled", {}) or (clip_name, prov) in sc_dupes:
                continue
            queued_now = future_by_prov.setdefault(prov, [])
            if max_queue_per_channel > 0 and len(queued_now) >= max_queue_per_channel:
                full_providers.add(prov)
                continue

            prov_times = all_times_by_prov.setdefault(prov, [])
            slot_dt = compute_next_slot(
                prov_times,
                now_utc=now_utc,
                spacing_minutes=spacing_minutes,
                daily_cap=buffer_daily_cap(prov, daily_cap),
            )
            slot_iso = slot_dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")
            post_input = build_buffer_create_input(prov, ch["id"], item, mp4_url, slot_iso)
            if dry_run:
                out["posts"].append({"provider": prov, "clip": clip_name, "dueAt": slot_iso, "dry_run": True})
                prov_times.append(slot_dt)
                queued_now.append(slot_dt)
                continue

            try:
                created = _create_buffer_post(session, api_key, post_input)
            except BufferRateLimitError as exc:
                state["key_fp"] = fp
                state["rate_limited_until"] = exc.reset_epoch
                _save_state(state)
                until_iso = datetime.fromtimestamp(exc.reset_epoch, tz=timezone.utc).isoformat()
                print(f"[Buffer] Rate limit hit during createPost; cooling down until {until_iso}")
                out["ok"] = False
                out["rate_limited_until"] = until_iso
                return out
            except Exception as exc:
                msg = str(exc)
                print(f"[Buffer] WARN {prov}/{clip_name}: {msg}")
                out["posts"].append({"provider": prov, "clip": clip_name, "error": msg})
                if "Scheduled posts limit reached" in msg:
                    full_providers.add(prov)
                continue

            state.setdefault("scheduled", {})[dedup_key] = {
                "provider": prov,
                "channelId": ch["id"],
                "postId": created.get("id"),
                "dueAt": created.get("dueAt") or slot_iso,
                "videoUrl": mp4_url,
            }
            _save_state(state)
            prov_times.append(slot_dt)
            queued_now.append(slot_dt)
            out["scheduled_count"] += 1
            out["posts"].append({"provider": prov, "clip": clip_name, "dueAt": slot_iso, "status": "scheduled"})
            print(f"[Buffer] Scheduled {prov} | {clip_name} @ {slot_iso}")

    return out


def _collect_from_hub_config() -> list[tuple[str, dict[str, Any], str]]:
    """Collect auto-batch clips round-robin across streamer folders for diverse Buffer queues."""
    cfg_path = REPO_ROOT / "manifests" / "hub_config.json"
    if not cfg_path.exists():
        return []
    folders = json.loads(cfg_path.read_text(encoding="utf-8"))
    per_folder: list[list[tuple[str, dict[str, Any], str]]] = []
    for folder in folders:
        bucket: list[tuple[str, dict[str, Any], str]] = []
        for batch in folder.get("batches", []):
            base_url = str(batch.get("baseUrl") or "").rstrip("/")
            mf = REPO_ROOT / str(batch.get("manifest") or "")
            if not base_url or not mf.exists() or ("-auto-" not in mf.stem and "_auto_" not in mf.stem):
                continue
            bkey = mf.stem
            items = json.loads(mf.read_text(encoding="utf-8"))
            for item in items:
                clip = str(item.get("clip") or "").strip()
                if clip:
                    bucket.append((bkey, item, f"{base_url}/{clip}"))
        if bucket:
            per_folder.append(bucket)

    collected: list[tuple[str, dict[str, Any], str]] = []
    idx = 0
    while True:
        added = False
        for bucket in per_folder:
            if idx < len(bucket):
                collected.append(bucket[idx])
                added = True
        if not added:
            break
        idx += 1
    return collected


def main() -> None:
    parser = argparse.ArgumentParser(description="Schedule verified clips across Buffer connected channels.")
    parser.add_argument("--check", action="store_true", help="Verify Buffer API auth and list connected channels.")
    parser.add_argument("--manifest", "-m", type=Path, help="Manifest JSON to schedule.")
    parser.add_argument("--release-base-url", default="", help="Public HTTPS base URL hosting the MP4s.")
    parser.add_argument("--refill-from-hub", action="store_true", help="Top up open Buffer slots from manifests/hub_config.json.")
    parser.add_argument("--max-queue", type=int, default=DEFAULT_MAX_QUEUE, help="Max concurrent future queued posts per channel (10 on Buffer Free, 0=unlimited).")
    parser.add_argument("--daily-cap", type=int, default=DEFAULT_DAILY_CAP)
    parser.add_argument("--spacing-minutes", type=int, default=BUFFER_DEFAULT_SPACING_MINUTES)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if args.check:
        api_key = _api_key()
        channels = fetch_buffer_channels(requests.Session(), api_key)
        print(json.dumps({"ok": True, "channels": channels}, indent=2))
        return

    entries: list[tuple[str, dict[str, Any], str]] = []
    if args.refill_from_hub:
        entries = _collect_from_hub_config()
    elif args.manifest:
        if not args.release_base_url:
            raise SystemExit("--release-base-url is required with --manifest for Buffer.")
        bkey = args.manifest.stem
        for item in json.loads(args.manifest.read_text(encoding="utf-8")):
            clip = str(item.get("clip") or "").strip()
            if clip:
                entries.append((bkey, item, f"{args.release_base_url.rstrip('/')}/{clip}"))
    else:
        raise SystemExit("Pass --check, --refill-from-hub, or --manifest + --release-base-url.")

    res = publish_to_buffer(
        entries,
        max_queue_per_channel=args.max_queue,
        daily_cap=args.daily_cap,
        spacing_minutes=args.spacing_minutes,
        dry_run=args.dry_run,
    )
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
