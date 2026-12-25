from __future__ import annotations

import threading
from pathlib import Path

import pytest

from navidrome_playlist.phone import MAX_NAME_BYTES, Adb, PhoneError, PhoneSync, safe_path

SD = "/storage/1234-5678"


class FakeAdb(Adb):
    def __init__(self):
        self.contents: dict[str, bytes] = {}
        self.pushed: list[str] = []
        self.free = 10**9
        self.broken: set[str] = set()

    def devices(self): return [{"serial": "X", "state": "device", "model": "Phone", "wifi": False}]
    def storages(self, serial): return [{"path": SD, "label": "SDカード", "free": self.free}]
    def files(self, serial, directory): return {p.removeprefix(directory + "/") for p in self.contents if p.startswith(directory + "/")}
    def push(self, serial, source, target, cancel):
        if source.name in self.broken: raise PhoneError("broken")
        self.pushed.append(target); self.contents[target] = source.read_bytes()
    def write(self, serial, target, data): self.contents[target] = data
    def scan(self, serial, storage): pass


class FakeLibrary:
    def __init__(self, tracks):
        self.tracks = tracks
        self.playlists = [{"id": pid, "name": f"List {pid}"} for pid in tracks]
        self.client = self
    def playlist_tracks(self, pid): return self.tracks[pid]


def track(path): return {"path": path, "libraryPath": "music", "title": path, "artist": "A", "duration": 1.6}


@pytest.fixture
def setup(tmp_path):
    for name in ("a.flac", "b.mp3", "c.m4a"): (tmp_path / name).write_bytes(name.encode())
    adb = FakeAdb()
    sync = PhoneSync(FakeLibrary({"1": [track("b.mp3"), track("a.flac")], "2": [track("a.flac"), track("c.m4a")]}), str(tmp_path), adb)
    return adb, sync


def run(sync, ids, folder=""):
    sync.start({"serial": "X", "storage": SD, "folder": folder, "playlistIds": ids}); sync.thread.join(5)
    return sync.status()


def test_shared_song_is_sent_once_and_existing_songs_are_skipped(setup):
    adb, sync = setup
    adb.contents[f"{SD}/Music/B.mp3"] = b"already here"
    status = run(sync, ["1", "2"])
    assert status["state"] == "done" and status["existing"] == 1
    assert adb.pushed == [f"{SD}/Music/a.flac", f"{SD}/Music/c.m4a"]
    assert adb.contents[f"{SD}/Music/B.mp3"] == b"already here"
    assert adb.contents[f"{SD}/Playlists/List 1.m3u8"].decode() == "#EXTM3U\n#EXTINF:2,A - b.mp3\n../Music/b.mp3\n#EXTINF:2,A - a.flac\n../Music/a.flac\n"
    assert "../Music/a.flac" in adb.contents[f"{SD}/Playlists/List 2.m3u8"].decode()
    adb.pushed.clear()
    assert run(sync, ["1", "2"])["total"] == 0 and adb.pushed == []


def test_folder_missing_failed_and_space(setup):
    adb, sync = setup
    sync.library.tracks["1"].append(track("gone.flac"))
    adb.broken.add("a.flac")
    status = run(sync, ["1"], "My/Folder")
    assert status["missing"] == ["gone.flac"] and status["failed"] == ["a.flac"]
    playlist = adb.contents[f"{SD}/My/Folder/Playlists/List 1.m3u8"].decode()
    assert "b.mp3" in playlist and "a.flac" not in playlist and "gone" not in playlist
    with pytest.raises(ValueError): run(sync, ["1"], "../x")
    adb.free = 10
    with pytest.raises(ValueError, match="空き容量"): run(sync, ["2"])


def test_safe_path_replaces_characters_exfat_rejects():
    assert safe_path("A: B?/../c. /d.flac") == "A_ B_/c/d.flac"


def test_device_list_distinguishes_usb_and_wifi(monkeypatch):
    adb = Adb()
    monkeypatch.setattr(adb, "run", lambda *a, **k: b"List of devices attached\nABC device usb:3-1 model:L_01K\n192.0.2.1:5555 device model:L_01K\nZ unauthorized usb:1-1\n\n")
    assert [(d["serial"], d["state"], d["wifi"]) for d in adb.devices()] == [("ABC", "device", False), ("192.0.2.1:5555", "device", True), ("Z", "unauthorized", False)]


def test_adb_input_survives_slow_commands(tmp_path):
    script = tmp_path / "adb"
    script.write_text("#!/bin/sh\nsleep 0.7\ncat\n"); script.chmod(0o755)
    assert Adb(str(script)).run(data=b"payload") == b"payload"


def test_long_names_stay_within_the_android_limit(setup, monkeypatch):
    commands = []
    adb = Adb()
    monkeypatch.setattr(adb, "run", lambda *a, **k: commands.append(a) or b"")
    target = f"{SD}/Music/{'あ' * 83}.flac"
    adb.push("X", Path("/x.flac"), target, threading.Event())
    assert commands[0][2] == f"{SD}/Music/.ndpl-part" and target in commands[1][1]
    fake, sync = setup
    sync.library.playlists[0]["name"] = "あ" * 200
    assert run(sync, ["1"])["state"] == "done"
    assert all(len(path.rsplit("/", 1)[1].encode()) <= MAX_NAME_BYTES for path in fake.contents)


def test_many_failures_do_not_stop_later_songs_or_playlists(setup, tmp_path, monkeypatch):
    adb, sync = setup
    names = [f"bad{i:02}.mp3" for i in range(30)]
    for name in names: (tmp_path / name).write_bytes(b"x")
    adb.broken.update(names)
    sync.library.tracks["1"] = [track(name) for name in names] + [track("b.mp3")]
    write = adb.write
    def flaky_write(serial, target, data):
        if "List 1" in target: raise PhoneError("broken")
        write(serial, target, data)
    monkeypatch.setattr(adb, "write", flaky_write)
    status = run(sync, ["1", "2"])
    assert status["state"] == "done" and len(status["failed"]) == 30 and status["done"] == 3
    assert status["playlists"] == 1 and "List 1" in status["message"]


def test_lost_connection_stops_the_transfer(setup, monkeypatch):
    adb, sync = setup
    def unplugged(*args):
        monkeypatch.setattr(adb, "devices", lambda: [])
        raise PhoneError("gone")
    monkeypatch.setattr(adb, "push", unplugged)
    status = run(sync, ["1", "2"])
    assert status["state"] == "error" and len(status["failed"]) == 1 and "接続が切れました" in status["message"]
