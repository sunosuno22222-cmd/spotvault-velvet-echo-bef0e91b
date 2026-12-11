#!/usr/bin/env python3
"""
SpotVault Full-Audio & ZIP Builder
Executa dentro do GitHub Actions para baixar TODAS as faixas completas (sem limite de 30s),
gravar tags ID3 com a foto individual de cada música e compactar tudo em um ZIP oficial.
"""

import json
import re
import shutil
import sys
import time
import urllib.parse
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests
from mutagen.id3 import APIC, ID3, TALB, TIT2, TPE1, TPE2, TRCK, error as ID3Error
from mutagen.mp3 import MP3
import yt_dlp


TRACKS_DIR = Path("tracks")
ARCHIVE_DIR = Path("archive")
ZIP_FILENAME = "spotvault-velvet-echo-bef0e91b.zip"
HAS_NODE = shutil.which("node") is not None


def sanitize_filename(value: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "", value)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:85] or "track"


def simplify_title(title: str) -> str:
    cleaned = re.sub(r"\s*[\(\[](?:feat\.?|ft\.?|with|remaster(?:ed)?|radio edit|explicit|bonus).*?[\)\]]", "", title, flags=re.I)
    cleaned = re.sub(r"\s+-\s+(?:remaster(?:ed)?|radio edit|single version|mono|stereo).*$", "", cleaned, flags=re.I)
    return re.sub(r"\s+", " ", cleaned).strip() or title


def cleanup_temp_files(base_name: str) -> None:
    for p in TRACKS_DIR.glob(f"{base_name}.*"):
        if p.suffix.lower() != ".mp3":
            try:
                p.unlink()
            except OSError:
                pass


def score_candidate(entry: dict, target_sec: float, source_tag: str) -> float:
    duration = entry.get("duration")
    title = (entry.get("title") or "").lower()
    uploader = (entry.get("channel") or entry.get("uploader") or "").lower()

    # Some flat extractors omit duration; give neutral penalty instead of dropping
    if duration is None or duration <= 0:
        base_score = 180.0
    else:
        dur = float(duration)
        if target_sec >= 60 and (dur < 45 or dur < target_sec * 0.45):
            return 999999.0
        # SoundCloud Go+ previews are typically ~30s
        if source_tag == "soundcloud" and target_sec >= 50 and dur <= 35:
            return 999999.0
        base_score = abs(dur - target_sec)

    penalty = 0.0
    for bad_word in ("#shorts", "shorts", "teaser", "preview", "snippet", "slowed", "reverb", "8d audio", "karaoke", "nightcore", "sped up"):
        if bad_word in title:
            penalty += 250.0
    if "live" in title and "live" not in uploader:
        penalty += 45.0
    if "official audio" in title or "topic" in uploader or source_tag == "ytmusic":
        penalty -= 8.0
    return base_score + penalty


def normalize_entry_url(entry: dict, source_tag: str) -> str | None:
    url = entry.get("webpage_url") or entry.get("url")
    if not url:
        vid = entry.get("id")
        if vid and source_tag in ("ytmusic", "youtube"):
            return f"https://www.youtube.com/watch?v={vid}"
        return None
    url_str = str(url)
    if not url_str.startswith("http") and source_tag in ("ytmusic", "youtube"):
        return f"https://www.youtube.com/watch?v={url_str}"
    return url_str


def collect_candidates(artist: str, title: str, target_sec: float, broad: bool = False) -> list[tuple[str, str]]:
    first_artist = artist.split(",")[0].strip()
    clean_title = simplify_title(title)

    queries: list[tuple[str, str]] = [
        (f"ytmsearch5:{first_artist} {clean_title}", "ytmusic"),
        (f"ytsearch6:{artist} - {title}", "youtube"),
        (f"scsearch5:{first_artist} {clean_title}", "soundcloud"),
    ]
    if broad or clean_title.lower() != title.lower():
        queries.append((f"ytsearch6:{first_artist} {clean_title} audio", "youtube"))
        queries.append((f"ytsearch5:{clean_title} {first_artist}", "youtube"))

    search_opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "extract_flat": True,
        "ignoreerrors": True,
        "socket_timeout": 15,
    }
    if HAS_NODE:
        search_opts["js_runtimes"] = {"node": {}}

    scored: list[tuple[float, str, str]] = []
    seen_urls: set[str] = set()

    for search_expr, source_tag in queries:
        try:
            with yt_dlp.YoutubeDL(search_opts) as ydl:
                info = ydl.extract_info(search_expr, download=False)
            entries = [e for e in (info or {}).get("entries", []) if isinstance(e, dict)]
            for entry in entries:
                sc = score_candidate(entry, target_sec, source_tag)
                if sc >= 500000.0:
                    continue
                url = normalize_entry_url(entry, source_tag)
                if url and url not in seen_urls:
                    seen_urls.add(url)
                    scored.append((sc, url, source_tag))
        except Exception as exc:
            print(f"[warn] Busca ({source_tag}) falhou para '{artist} - {title}': {exc}")

    scored.sort(key=lambda item: item[0])
    candidates = [(url, src) for _, url, src in scored[:7]]

    # Always keep direct search fallbacks at the end
    candidates.append((f"ytsearch1:{first_artist} {clean_title}", "youtube-direct"))
    candidates.append((f"scsearch1:{first_artist} {clean_title}", "soundcloud-direct"))
    return candidates


def fetch_track_cover_bytes(track: dict, cache: dict[str, bytes]) -> bytes | None:
    urls_to_try: list[str] = []
    raw_cover = (track.get("coverUrl") or "").strip()
    if raw_cover:
        urls_to_try.append(raw_cover)
        if "ab67616d0000b273" in raw_cover:
            urls_to_try.append(raw_cover.replace("ab67616d0000b273", "ab67616d00001e02"))

    # Backup lookup via Spotify oEmbed for this specific track
    spotify_url = (track.get("spotifyUrl") or "").strip()
    if spotify_url and "/track/" in spotify_url:
        try:
            oe = requests.get(
                f"https://open.spotify.com/oembed?url={urllib.parse.quote(spotify_url, safe='')}",
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=10,
            )
            if oe.ok:
                thumb = (oe.json().get("thumbnail_url") or "").strip()
                if thumb:
                    hd = thumb.replace("ab67616d00001e02", "ab67616d0000b273")
                    if hd not in urls_to_try:
                        urls_to_try.append(hd)
                    if thumb not in urls_to_try:
                        urls_to_try.append(thumb)
        except Exception:
            pass

    for u in urls_to_try:
        if u in cache:
            return cache[u]
        try:
            resp = requests.get(u, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
            if resp.ok and len(resp.content) > 512:
                cache[u] = resp.content
                return resp.content
        except Exception:
            continue
    return None


def detect_image_mime(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"RIFF") and b"WEBP" in data[:16]:
        return "image/webp"
    return "image/jpeg"


def embed_id3_tags(mp3_path: Path, track: dict, cover_bytes: bytes | None) -> float | None:
    try:
        audio = MP3(str(mp3_path))
        duration_sec = round(float(audio.info.length), 2)
    except Exception:
        duration_sec = None

    try:
        try:
            tags = ID3(str(mp3_path))
        except ID3Error:
            tags = ID3()

        tags["TIT2"] = TIT2(encoding=3, text=track["title"])
        tags["TPE1"] = TPE1(encoding=3, text=track["artist"])
        tags["TPE2"] = TPE2(encoding=3, text=track["artist"].split(",")[0].strip())
        tags["TALB"] = TALB(encoding=3, text=track.get("album") or track["title"])
        tags["TRCK"] = TRCK(encoding=3, text=str(track["index"]))
        if cover_bytes:
            tags.delall("APIC")
            tags["APIC"] = APIC(
                encoding=3,
                mime=detect_image_mime(cover_bytes),
                type=3,
                desc="Cover",
                data=cover_bytes,
            )
        tags.save(str(mp3_path), v2_version=3)
    except Exception as exc:
        print(f"[warn] Falha ao gravar tags ID3 em {mp3_path.name}: {exc}")

    return duration_sec


def download_track(track: dict, cover_cache: dict[str, bytes], broad: bool = False) -> dict:
    idx = int(track["index"])
    title = track["title"]
    artist = track["artist"]
    duration_ms = int(track.get("durationMs") or 0)
    target_sec = duration_ms / 1000.0 if duration_ms > 0 else 180.0

    safe_artist = sanitize_filename(artist.split(",")[0])
    safe_title = sanitize_filename(title)
    base_name = f"{idx:03d} - {safe_artist} - {safe_title}"
    out_template = str(TRACKS_DIR / f"{base_name}.%(ext)s")
    final_mp3 = TRACKS_DIR / f"{base_name}.mp3"

    if final_mp3.exists() and final_mp3.stat().st_size > 20000:
        cover_bytes = fetch_track_cover_bytes(track, cover_cache)
        actual_sec = embed_id3_tags(final_mp3, track, cover_bytes)
        if actual_sec and (target_sec < 60 or actual_sec >= 45):
            return {
                "index": idx,
                "title": title,
                "artist": artist,
                "expectedDurationMs": duration_ms,
                "actualDurationSec": actual_sec,
                "source": "cached",
                "status": "downloaded",
                "filename": final_mp3.name,
                "sizeBytes": final_mp3.stat().st_size,
            }

    candidates = collect_candidates(artist, title, target_sec, broad=broad)

    ydl_opts = {
        "format": "bestaudio/best",
        "outtmpl": out_template,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "retries": 3,
        "fragment_retries": 3,
        "socket_timeout": 20,
        "geo_bypass": True,
        "nocheckcertificate": True,
        "overwrites": True,
        "extractor_args": {"youtube": {"player_client": ["android_vr", "tv", "mweb", "web"]}},
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "0",
            }
        ],
    }
    if HAS_NODE:
        ydl_opts["js_runtimes"] = {"node": {}}

    last_err = ""
    for attempt_idx, (source_url, source_name) in enumerate(candidates):
        cleanup_temp_files(base_name)
        if final_mp3.exists():
            try:
                final_mp3.unlink()
            except OSError:
                pass
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([source_url])
            cleanup_temp_files(base_name)

            if final_mp3.exists() and final_mp3.stat().st_size > 20000:
                cover_bytes = fetch_track_cover_bytes(track, cover_cache)
                actual_sec = embed_id3_tags(final_mp3, track, cover_bytes)
                # Reject 30s previews / shorts if full song is >= 60s
                if target_sec >= 60 and actual_sec is not None and actual_sec < 45:
                    last_err = f"Áudio descartado por ter apenas {actual_sec}s (prévia curta)"
                    final_mp3.unlink(missing_ok=True)
                    continue

                return {
                    "index": idx,
                    "title": title,
                    "artist": artist,
                    "expectedDurationMs": duration_ms,
                    "actualDurationSec": actual_sec,
                    "source": source_name,
                    "status": "downloaded",
                    "filename": final_mp3.name,
                    "sizeBytes": final_mp3.stat().st_size,
                }
        except Exception as exc:
            last_err = str(exc)
            cleanup_temp_files(base_name)
            time.sleep(1.0 if attempt_idx < 2 else 1.5)

    return {
        "index": idx,
        "title": title,
        "artist": artist,
        "expectedDurationMs": duration_ms,
        "actualDurationSec": None,
        "source": candidates[-1][1] if candidates else "none",
        "status": "failed",
        "error": last_err or "Nenhuma fonte retornou o áudio completo válido.",
    }


def main() -> int:
    TRACKS_DIR.mkdir(parents=True, exist_ok=True)
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)

    manifest = json.loads(Path("tracks.json").read_text(encoding="utf-8"))
    tracks = manifest.get("tracks", [])
    if not tracks:
        print("Nenhuma faixa encontrada em tracks.json")
        return 1

    cover_cache: dict[str, bytes] = {}
    results_by_index: dict[int, dict] = {}

    print(f"Iniciando download completo de {len(tracks)} faixas (Node JS runtime={HAS_NODE})...")
    with ThreadPoolExecutor(max_workers=3) as pool:
        future_map = {pool.submit(download_track, t, cover_cache, False): t for t in tracks}
        for future in as_completed(future_map):
            t = future_map[future]
            idx = int(t["index"])
            try:
                res = future.result()
            except Exception as exc:
                res = {
                    "index": idx,
                    "title": t["title"],
                    "artist": t["artist"],
                    "expectedDurationMs": int(t.get("durationMs") or 0),
                    "actualDurationSec": None,
                    "source": "error",
                    "status": "failed",
                    "error": str(exc),
                }
            results_by_index[idx] = res
            print(f"[{idx}/{len(tracks)}] {t['artist']} - {t['title']} -> {res['status']} ({res['source']}, {res.get('actualDurationSec')}s)")

    # Second-pass recovery for any track that failed in pass 1
    failed_tracks = [t for t in tracks if results_by_index[int(t["index"])]["status"] != "downloaded"]
    if failed_tracks:
        print(f"\nReprocessando {len(failed_tracks)} faixa(s) com busca ampliada...")
        for t in failed_tracks:
            idx = int(t["index"])
            res = download_track(t, cover_cache, broad=True)
            results_by_index[idx] = res
            print(f"[Recuperação {idx}] {t['artist']} - {t['title']} -> {res['status']} ({res['source']}, {res.get('actualDurationSec')}s)")

    results = [results_by_index[int(t["index"])] for t in tracks]
    downloaded = [r for r in results if r["status"] == "downloaded"]
    failed = [r for r in results if r["status"] != "downloaded"]

    zip_path = ARCHIVE_DIR / ZIP_FILENAME
    mp3_files = sorted(TRACKS_DIR.glob("*.mp3"))
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for mp3_file in mp3_files:
            zf.write(mp3_file, arcname=f"tracks/{mp3_file.name}")
        zf.write("tracks.json", arcname="tracks.json")
        zf.write("README.md", arcname="README.md")

    report = {
        "totalTracks": len(tracks),
        "downloadedCount": len(downloaded),
        "failedCount": len(failed),
        "mp3FilesInZip": len(mp3_files),
        "zipFilename": ZIP_FILENAME,
        "zipSizeBytes": zip_path.stat().st_size,
        "tracks": results,
    }
    Path("sync-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    with zipfile.ZipFile(zip_path, "a", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.write("sync-report.json", arcname="sync-report.json")

    with zipfile.ZipFile(zip_path, "r") as zf:
        bad = zf.testzip()
        if bad is not None:
            raise RuntimeError(f"Arquivo ZIP corrompido em {bad}")

    report["zipSizeBytes"] = zip_path.stat().st_size
    Path("sync-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\nConcluído: {len(downloaded)}/{len(tracks)} faixas no ZIP ({len(mp3_files)} MP3s). ZIP: {zip_path} ({report['zipSizeBytes']} bytes)")
    return 0 if len(downloaded) > 0 else 1


if __name__ == "__main__":
    sys.exit(main())
