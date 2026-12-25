"""Copy playlists to an Android phone over adb (USB or WiFi)."""
from __future__ import annotations

import re
import shlex
import subprocess
import threading
import time
from pathlib import Path, PurePosixPath

PART_NAME = ".ndpl-part"
MAX_NAME_BYTES = 255
WIFI_PORT = 5555
SPACE_MARGIN = 64 * 1024 * 1024


class PhoneError(Exception):
    pass


class Cancelled(Exception):
    pass


def part_path(target: str) -> str:
    # A fixed name: appending a suffix could push a long name past the 255-byte limit.
    return str(PurePosixPath(target).with_name(PART_NAME))


class Adb:
    def __init__(self, executable: str = "adb"):
        self.executable = executable

    def run(self, *args: str, serial: str | None = None, data: bytes | None = None, timeout: float = 120, cancel: threading.Event | None = None) -> bytes:
        command = [self.executable, *(["-s", serial] if serial else []), *args]
        try:
            process = subprocess.Popen(command, stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError as exc:
            raise PhoneError("adbを実行できません。インストールと config.toml の [phone] adb を確認してください") from exc
        deadline = time.monotonic() + timeout
        while True:
            try:
                out, err = process.communicate(data, timeout=0.3)
                break
            except subprocess.TimeoutExpired:
                data = None  # communicate() keeps the original input across retries
                cancelled = cancel is not None and cancel.is_set()
                if cancelled or time.monotonic() > deadline:
                    process.kill()
                    process.communicate()
                    if cancelled:
                        raise Cancelled() from None
                    raise PhoneError("adbの応答がありません") from None
        if process.returncode:
            message = (err or out).decode("utf-8", "replace").strip()
            raise PhoneError(message.splitlines()[-1] if message else "adbが失敗しました")
        return out

    def shell(self, serial: str, script: str, **kwargs) -> bytes:
        return self.run("shell", script, serial=serial, **kwargs)

    def devices(self) -> list[dict]:
        result = []
        for line in self.run("devices", "-l").decode("utf-8", "replace").splitlines():
            parts = line.split()
            if len(parts) < 2 or line.startswith(("List of", "*")):
                continue
            info = dict(part.split(":", 1) for part in parts[2:] if ":" in part)
            result.append({"serial": parts[0], "state": parts[1], "model": info.get("model", parts[0]).replace("_", " "), "wifi": "usb" not in info and (":" in parts[0] or "._tcp" in parts[0])})
        return result

    def storages(self, serial: str) -> list[dict]:
        script = 'for d in /storage/emulated/0 /storage/*-*; do [ -d "$d" ] && [ -w "$d" ] && echo "$d|$(df -k "$d" | tail -n 1)"; done; true'
        result = []
        for line in self.shell(serial, script).decode("utf-8", "replace").splitlines():
            path, _, usage = line.strip().partition("|")
            fields = usage.split()
            if len(fields) >= 4 and fields[3].isdigit():
                result.append({"path": path, "label": "内蔵ストレージ" if path.startswith("/storage/emulated") else "SDカード", "free": int(fields[3]) * 1024})
        return result

    def files(self, serial: str, directory: str) -> set[str]:
        quoted = shlex.quote(directory)
        out = self.shell(serial, f"if [ -d {quoted} ]; then cd {quoted} && find . -type f -print0; fi")
        return {name.removeprefix("./") for name in out.decode("utf-8", "surrogateescape").split("\0") if name}

    def push(self, serial: str, source: Path, target: str, cancel: threading.Event):
        part = part_path(target)
        try:
            self.run("push", str(source), part, serial=serial, timeout=3600, cancel=cancel)
            self.shell(serial, f"mv -f {shlex.quote(part)} {shlex.quote(target)}")
        except (PhoneError, Cancelled):
            try:
                self.shell(serial, f"rm -f {shlex.quote(part)}", timeout=10)
            except PhoneError:
                pass
            raise

    def write(self, serial: str, target: str, data: bytes):
        part, parent = shlex.quote(part_path(target)), shlex.quote(str(PurePosixPath(target).parent))
        self.shell(serial, f"mkdir -p {parent} && cat > {part} && mv -f {part} {shlex.quote(target)}", data=data)

    def scan(self, serial: str, storage: str):
        """Ask Android to index new files. Players with their own scanner do not need it."""
        sdk = int(self.shell(serial, "getprop ro.build.version.sdk").strip() or 0)
        if sdk >= 29:
            volume = "external_primary" if storage.startswith("/storage/emulated") else PurePosixPath(storage).name.lower()
            self.shell(serial, f"content call --uri content://media --method scan_volume --arg {shlex.quote(volume)}", timeout=600)
        else:
            self.shell(serial, "am startservice -n com.android.providers.media/.MediaScannerService --es volume external")

    def enable_wifi(self, serial: str) -> str:
        found = re.search(rb"inet (\d+\.\d+\.\d+\.\d+)", self.shell(serial, "ip -4 -o addr show wlan0"))
        if not found:
            raise PhoneError("スマホがWiFiに接続されていません")
        address = f"{found[1].decode()}:{WIFI_PORT}"
        self.run("tcpip", str(WIFI_PORT), serial=serial)
        for _ in range(10):
            time.sleep(1)
            # adb connect exits 0 even when it fails, so check the device list.
            self.run("connect", address, timeout=15)
            if any(d["serial"] == address and d["state"] == "device" for d in self.devices()):
                return address
        raise PhoneError("WiFiで接続できませんでした。PCと同じネットワークか確認してください")

    def disable_wifi(self, serial: str):
        self.run("usb", serial=serial)
        try:
            self.run("disconnect", serial, timeout=15)
        except PhoneError:
            pass  # the connection may already be gone after switching to USB


def safe_name(name: str) -> str:
    """Make one path component valid on exFAT/FAT32 as well as Android storage."""
    return re.sub(r'[\x00-\x1f\\/:*?"<>|]', "_", name).rstrip(". ") or "_"


def safe_path(path: str) -> str:
    return "/".join(safe_name(part) for part in path.split("/") if part not in {"", ".", ".."})


def m3u8(tracks: list[tuple[dict, str]]) -> bytes:
    lines = ["#EXTM3U"]
    for track, path in tracks:
        title = " - ".join(str(track[key]) for key in ("artist", "title") if track.get(key))
        lines.append(f"#EXTINF:{round(float(track.get('duration') or 0))},{' '.join(title.split())}")
        lines.append(f"../Music/{path}")
    return ("\n".join(lines) + "\n").encode("utf-8")


class PhoneSync:
    def __init__(self, library, music_dir: str = "", adb: Adb | None = None):
        self.library = library
        self.music_dir = music_dir
        self.adb = adb or Adb()
        self.lock = threading.Lock()
        self.cancel_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.state: dict = {"state": "idle"}

    def devices(self) -> list[dict]:
        devices = self.adb.devices()
        for device in devices:
            device["storages"] = self.adb.storages(device["serial"]) if device["state"] == "device" else []
        return devices

    def _source(self, track: dict) -> Path:
        root = Path(str(track.get("libraryPath") or ""))
        if not root.is_absolute():
            if not self.music_dir:
                raise ValueError("config.toml の [phone] music_dir にNavidromeの音楽フォルダーを設定してください")
            root = Path(self.music_dir).expanduser()
        return root / str(track.get("path") or "")

    def _plan(self, options) -> dict:
        if not isinstance(options, dict):
            raise ValueError("JSONオブジェクトが必要です")
        serial, storage, folder, ids = (options.get(key) for key in ("serial", "storage", "folder", "playlistIds"))
        if not isinstance(ids, list) or not ids:
            raise ValueError("プレイリストを選択してください")
        if not isinstance(folder or "", str) or ".." in (folder or "").split("/"):
            raise ValueError("保存先フォルダーが不正です")
        if not any(d["serial"] == serial and d["state"] == "device" for d in self.adb.devices()):
            raise ValueError("スマホが接続されていません")
        target = next((s for s in self.adb.storages(serial) if s["path"] == storage), None)
        if target is None:
            raise ValueError("保存先が見つからないか、書き込めません")
        base = "/".join(filter(None, [storage, safe_path(folder or "")]))
        known = {str(p["id"]): str(p.get("name", "")) for p in self.library.playlists}
        # Android storage is case-insensitive, so names are compared case-folded.
        on_phone = {name.casefold() for name in self.adb.files(serial, f"{base}/Music")}
        sources: dict[str, tuple[Path, str]] = {}
        transfers, playlists, names = [], [], set()
        missing: set[str] = set()
        references = 0
        for playlist_id in dict.fromkeys(str(item) for item in ids):
            if playlist_id not in known:
                raise ValueError("unknown playlist id")
            entries = []
            for track in self.library.client.playlist_tracks(playlist_id):
                references += 1
                source, path = self._source(track), safe_path(str(track.get("path") or ""))
                key = path.casefold()
                if key not in sources:
                    if key not in on_phone:
                        if not source.is_file():
                            missing.add(str(track.get("path") or track.get("title")))
                            continue
                        transfers.append((source, path, source.stat().st_size))
                    sources[key] = (source, path)
                elif sources[key][0] != source:
                    raise ValueError(f"スマホ上で同じファイル名になる曲があります: {path}")
                entries.append((track, sources[key][1]))
            # Leave room for " (n)" and ".m3u8".
            stem = name = safe_name(known[playlist_id].encode("utf-8")[:MAX_NAME_BYTES - 15].decode("utf-8", "ignore"))
            number = 2
            while name.casefold() in names:
                name, number = f"{stem} ({number})", number + 1
            names.add(name.casefold())
            playlists.append((name, entries))
        return {"serial": serial, "storage": storage, "base": base, "free": target["free"], "references": references, "unique": len(sources), "transfers": transfers, "playlists": playlists, "missing": sorted(missing)}

    @staticmethod
    def _summary(plan: dict) -> dict:
        size = sum(item[2] for item in plan["transfers"])
        return {"base": plan["base"], "playlists": len(plan["playlists"]), "references": plan["references"], "unique": plan["unique"], "existing": plan["unique"] - len(plan["transfers"]), "transfer": len(plan["transfers"]), "transferBytes": size, "freeBytes": plan["free"], "fits": size + SPACE_MARGIN <= plan["free"], "missing": plan["missing"]}

    def plan(self, options) -> dict:
        return self._summary(self._plan(options))

    def start(self, options) -> dict:
        with self.lock:
            if self.thread and self.thread.is_alive():
                raise ValueError("転送はすでに実行中です")
            plan = self._plan(options)
            summary = self._summary(plan)
            if not summary["fits"]:
                raise ValueError("保存先の空き容量が足りません")
            self.cancel_event.clear()
            self.state = {"state": "running", "done": 0, "total": summary["transfer"], "doneBytes": 0, "totalBytes": summary["transferBytes"], "current": "", "failed": [], "existing": summary["existing"], "missing": summary["missing"], "playlists": 0, "message": ""}
            self.thread = threading.Thread(target=self._work, args=(plan,), daemon=True)
            self.thread.start()
            return dict(self.state)

    def status(self) -> dict:
        return dict(self.state)

    def cancel(self) -> dict:
        self.cancel_event.set()
        return self.status()

    def _work(self, plan: dict):
        try:
            self._transfer(plan)
            self.state["state"] = "done"
        except Cancelled:
            self.state["state"] = "cancelled"
        except Exception as exc:
            self.state.update(state="error", message=str(exc) if isinstance(exc, PhoneError) else "転送中に内部エラーが発生しました")

    def _require_connection(self, serial: str):
        """Failures of single files are skipped; only a lost phone ends the transfer."""
        if not any(d["serial"] == serial and d["state"] == "device" for d in self.adb.devices()):
            raise PhoneError("スマホとの接続が切れました。再接続して転送を開始すると、続きから再開します")

    def _transfer(self, plan: dict):
        serial, base, state = plan["serial"], plan["base"], self.state
        failed: set[str] = set()
        for source, path, size in plan["transfers"]:
            if self.cancel_event.is_set():
                raise Cancelled()
            state["current"] = path
            try:
                self.adb.push(serial, source, f"{base}/Music/{path}", self.cancel_event)
                state["done"] += 1
                state["doneBytes"] += size
            except PhoneError:
                failed.add(path)
                state["failed"] = sorted(failed)
                self._require_connection(serial)
        state["current"] = ""
        messages: list[str] = []
        for name, entries in plan["playlists"]:
            if self.cancel_event.is_set():
                raise Cancelled()
            try:
                self.adb.write(serial, f"{base}/Playlists/{name}.m3u8", m3u8([entry for entry in entries if entry[1] not in failed]))
                state["playlists"] += 1
            except PhoneError:
                messages.append(f"プレイリストを書き込めませんでした: {name}")
                state["message"] = "\n".join(messages)
                self._require_connection(serial)
        try:
            self.adb.scan(serial, plan["storage"])
        except (PhoneError, ValueError):
            messages.append("Androidのメディアスキャンを開始できませんでした。再生アプリ側で再スキャンしてください")
            state["message"] = "\n".join(messages)

    def wifi(self, options) -> dict:
        if not isinstance(options, dict):
            raise ValueError("JSONオブジェクトが必要です")
        with self.lock:
            if self.thread and self.thread.is_alive():
                raise ValueError("転送中は接続を切り替えられません")
            device = next((d for d in self.adb.devices() if d["serial"] == options.get("serial") and d["state"] == "device"), None)
            if device is None:
                raise ValueError("スマホが接続されていません")
            if options.get("enable"):
                return {"serial": device["serial"] if device["wifi"] else self.adb.enable_wifi(device["serial"])}
            self.adb.disable_wifi(device["serial"])
            return {"serial": ""}
