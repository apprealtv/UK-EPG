"""
Validate all channels in hugftre.json.
- Removes channels whose streamUrl fails the check.
- Keeps working channels in their original order.
- ALWAYS keeps any channel whose streamUrl contains "bobtv" (never checked, never removed).
- Channels without a streamUrl are left untouched.
- Stores removed entries in known_dead.json so they can be re-added if they recover.
"""
import json
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urljoin

import requests

CHANNELS_FILE  = Path("hugftre.json")
DEAD_FILE      = Path("known_dead.json")
TIMEOUT        = 15
MAX_WORKERS    = 15
PROTECTED_TOKEN = "bobtv"   # any streamUrl containing this is never checked or removed

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/122.0 Safari/537.36"
)


def is_protected(channel: dict) -> bool:
    """True if streamUrl contains the protected token (e.g. bobtv)."""
    return PROTECTED_TOKEN in str(channel.get("streamUrl", "")).lower()


def is_stream_alive(url: str) -> bool:
    headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    try:
        r = requests.get(url, headers=headers, timeout=TIMEOUT, stream=True)
        if r.status_code != 200:
            return False

        chunk = next(r.iter_content(chunk_size=2048), b"")
        content_type = r.headers.get("Content-Type", "").lower()
        r.close()

        if not chunk:
            return False

        text = chunk.decode("utf-8", errors="ignore").lstrip("\ufeff")

        if text.startswith("#EXTM3U"):
            if "#EXT-X-STREAM-INF" in text:
                for line in text.splitlines():
                    line = line.strip()
                    if line and not line.startswith("#"):
                        variant_url = urljoin(url, line)
                        try:
                            vr = requests.get(
                                variant_url, headers=headers,
                                timeout=TIMEOUT, stream=True,
                            )
                            ok = vr.status_code == 200
                            vr.close()
                            return ok
                        except Exception:
                            return False
            return "#EXTINF" in text or "#EXT-X-TARGETDURATION" in text

        if "mpegts" in content_type or "mp2t" in content_type:
            return True

        return False
    except Exception:
        return False


def check_channel(channel: dict) -> tuple[dict, bool]:
    url = channel.get("streamUrl", "")
    if not url:
        return channel, False
    return channel, is_stream_alive(url)


def load_json_list(path: Path) -> list:
    if not path.exists():
        return []
    try:
        return json.load(path.open(encoding="utf-8"))
    except Exception:
        return []


def save_json_list(path: Path, data: list) -> None:
    path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def main() -> int:
    if not CHANNELS_FILE.exists():
        print(f"ERROR: {CHANNELS_FILE} not found", file=sys.stderr)
        return 1

    channels = load_json_list(CHANNELS_FILE)

    protected = [c for c in channels if is_protected(c)]
    no_url    = [c for c in channels if not is_protected(c) and not c.get("streamUrl")]

    # One check per unique URL, even if several channels share it
    unique_to_check = {}
    for c in channels:
        if not is_protected(c) and c.get("streamUrl"):
            unique_to_check.setdefault(c["streamUrl"], c)

    print(f"Total channels:                      {len(channels)}")
    print(f"  Protected (bobtv, never checked):  {len(protected)}")
    print(f"  No streamUrl (untouched):          {len(no_url)}")
    print(f"  Will be checked (unique URLs):     {len(unique_to_check)}")

    if not unique_to_check:
        print("Nothing to check.")
        return 0

    # --- 1. Check all current channels ---
    alive_urls, dead_by_url = set(), {}
    print(f"\nChecking {len(unique_to_check)} streams with {MAX_WORKERS} workers...")
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {pool.submit(check_channel, ch): ch for ch in unique_to_check.values()}
        for i, fut in enumerate(as_completed(futures), 1):
            ch, ok = fut.result()
            url = ch["streamUrl"]
            print(f"[{i:>4}/{len(unique_to_check)}] {'OK  ' if ok else 'DEAD'} {ch.get('name', '?')}")
            if ok:
                alive_urls.add(url)
            else:
                dead_by_url[url] = ch

    # --- 2. Merge with previously dead entries (never protected) ---
    existing_dead = load_json_list(DEAD_FILE)
    merged_dead = {
        c["streamUrl"]: c
        for c in existing_dead
        if not is_protected(c) and "streamUrl" in c
    }
    merged_dead.update(dead_by_url)

    # --- 3. Re-check previously dead streams not already checked this run ---
    candidates = [c for url, c in merged_dead.items() if url not in unique_to_check]

    recovered, still_dead = [], []
    if candidates:
        print(f"\nRe-checking {len(candidates)} previously dead channels...")
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            futures = {pool.submit(check_channel, ch): ch for ch in candidates}
            for fut in as_completed(futures):
                ch, ok = fut.result()
                (recovered if ok else still_dead).append(ch)
        for ch in recovered:
            print(f"RECOVERED: {ch.get('name', '?')}")

    # --- 4. Rebuild hugftre.json preserving original order ---
    kept_urls = alive_urls | {c["streamUrl"] for c in recovered}
    final_channels, seen = [], set()

    for c in channels:
        url = c.get("streamUrl")
        if is_protected(c) or not url:
            final_channels.append(c)           # protected or no URL: untouched
        elif url in kept_urls and url not in seen:
            final_channels.append(c)
            seen.add(url)
        # else: dead or duplicate, dropped

    # Append recovered channels not already present
    for c in recovered:
        if c["streamUrl"] not in seen:
            final_channels.append(c)
            seen.add(c["streamUrl"])

    # --- 5. Persist ---
    save_json_list(CHANNELS_FILE, final_channels)
    save_json_list(DEAD_FILE, still_dead + list(dead_by_url.values()))
    # Note: dead_by_url entries are stored in known_dead.json; still_dead holds
    # the re-checked older entries that remain dead.

    print(
        f"\nDone: {len(alive_urls)} kept, {len(dead_by_url)} removed, "
        f"{len(recovered)} recovered, {len(protected)} protected (bobtv)."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
