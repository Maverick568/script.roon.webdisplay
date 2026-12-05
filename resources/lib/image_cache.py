# -*- coding: utf-8 -*-
"""Asynchronous 1080p artwork & artist photo downloader with 16by7 -> 4by3 fallback."""

from dataclasses import dataclass
import hashlib
import os
import queue
import threading
import urllib.error
import urllib.request


@dataclass
class ArtistImageResult:
    """Resolved local paths for a 1080p artist photo and optional blurred backdrop."""

    image_key: str
    main_path: str
    blurred_path: str
    is_portrait_or_4by3: bool


class ImageCacheManager:
    """Downloads Roon Core images off the GUI thread with bounded local disk cache."""

    def __init__(self, cache_dir, max_files=36, timeout=10.0, logger=None):
        self.cache_dir = cache_dir
        self.max_files = max_files
        self.timeout = timeout
        self._log = logger or (lambda msg, level="debug": None)
        self._queue = queue.Queue()
        self._stop_event = threading.Event()
        self._inflight = set()
        self._lock = threading.Lock()
        self._thread = None

    def start(self):
        os.makedirs(self.cache_dir, exist_ok=True)
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._worker,
            name="RoonImageCache",
            daemon=True,
        )
        self._thread.start()

    def stop(self):
        self._stop_event.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _cache_path(self, key_tag, ext=".jpg"):
        digest = hashlib.sha1(key_tag.encode("utf-8")).hexdigest()[:20]
        return os.path.join(self.cache_dir, f"img_{digest}{ext}")

    def _download_url(self, url, dest_path):
        if os.path.isfile(dest_path) and os.path.getsize(dest_path) > 0:
            try:
                os.utime(dest_path, None)
            except OSError:
                pass
            return dest_path, 200

        req = urllib.request.Request(url, headers={"User-Agent": "Kodi-RoonWebDisplay/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                status = getattr(resp, "status", 200)
                data = resp.read()
                if not data:
                    return "", status
                os.makedirs(self.cache_dir, exist_ok=True)
                tmp_path = dest_path + ".tmp"
                with open(tmp_path, "wb") as fh:
                    fh.write(data)
                os.replace(tmp_path, dest_path)
                self._prune_cache()
                return dest_path, status
        except urllib.error.HTTPError as exc:
            code = exc.code
            try:
                exc.close()
            except Exception:
                pass
            return "", code
        except Exception as exc:
            self._log(f"Image download failed ({url}): {exc}", "debug")
            return "", 0

    def _prune_cache(self):
        try:
            entries = []
            for name in os.listdir(self.cache_dir):
                if not name.startswith("img_") or name.endswith(".tmp"):
                    continue
                full = os.path.join(self.cache_dir, name)
                try:
                    entries.append((os.path.getmtime(full), full))
                except OSError:
                    pass
            if len(entries) <= self.max_files:
                return
            entries.sort(key=lambda item: item[0])
            for _, path in entries[: len(entries) - self.max_files]:
                try:
                    os.remove(path)
                except OSError:
                    pass
        except OSError:
            pass

    def request_album_art(self, client, image_key, callback):
        """Fetch crisp square album cover + blurred 1080p background asynchronously."""
        if not image_key:
            callback(image_key, "", "")
            return

        job_id = f"album:{image_key}"
        with self._lock:
            if job_id in self._inflight:
                return
            self._inflight.add(job_id)

        def _task():
            try:
                cover_url = client.build_image_url(
                    image_key,
                    scale="fit",
                    width=640,
                    height=640,
                    format="image/jpeg",
                )
                bg_url = client.build_image_url(
                    image_key,
                    scale="fill",
                    blur=10,
                    width=960,
                    height=540,
                    format="image/jpeg",
                )
                cover_path, _ = self._download_url(
                    cover_url, self._cache_path(f"cover_{image_key}", ".jpg")
                )
                bg_path, _ = self._download_url(
                    bg_url, self._cache_path(f"bg_{image_key}", ".jpg")
                )
                if not self._stop_event.is_set():
                    callback(image_key, cover_path, bg_path)
            finally:
                with self._lock:
                    self._inflight.discard(job_id)

        self._queue.put(_task)

    def request_artist_art(self, client, image_key, callback):
        """Fetch 1080p artist photo trying aspect=16by7 first, then 4by3 + blurred backdrop."""
        if not image_key:
            callback(ArtistImageResult("", "", "", False))
            return

        job_id = f"artist:{image_key}"
        with self._lock:
            if job_id in self._inflight:
                return
            self._inflight.add(job_id)

        def _task():
            try:
                # 1. Try widescreen 16by7 banner (ideal for 1920x756 top area, aspect 2.54)
                url_wide = client.build_image_url(
                    image_key,
                    aspect="16by7",
                    scale="fit",
                    constrain_width=1920,
                    constrain_height=1080,
                    format="image/jpeg",
                )
                path_wide, status = self._download_url(
                    url_wide, self._cache_path(f"artist16x7_{image_key}", ".jpg")
                )
                if path_wide:
                    if not self._stop_event.is_set():
                        callback(ArtistImageResult(image_key, path_wide, "", False))
                    return

                # 2. Fallback to 4by3 (just like Roon display_ui.js on HTTP 404) + blurred backdrop
                url_4by3 = client.build_image_url(
                    image_key,
                    aspect="4by3",
                    scale="fit",
                    constrain_width=1440,
                    constrain_height=1080,
                    format="image/jpeg",
                )
                path_4by3, _ = self._download_url(
                    url_4by3, self._cache_path(f"artist4x3_{image_key}", ".jpg")
                )
                blur_path = ""
                if path_4by3:
                    url_blur = client.build_image_url(
                        image_key,
                        aspect="4by3",
                        scale="fill",
                        blur=10,
                        width=960,
                        height=380,
                        format="image/jpeg",
                    )
                    blur_path, _ = self._download_url(
                        url_blur, self._cache_path(f"artistblur_{image_key}", ".jpg")
                    )

                if not self._stop_event.is_set():
                    callback(ArtistImageResult(image_key, path_4by3, blur_path, bool(path_4by3)))
            finally:
                with self._lock:
                    self._inflight.discard(job_id)

        self._queue.put(_task)

    def _worker(self):
        while not self._stop_event.is_set():
            try:
                task = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if task is None:
                break
            try:
                task()
            except Exception as exc:
                self._log(f"Image cache task error: {exc}", "warning")
            finally:
                self._queue.task_done()
