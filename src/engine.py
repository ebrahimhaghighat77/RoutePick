import argparse
import base64
import configparser
import ctypes
import json
import logging
import os
import re
import shutil
import socket
import statistics
import subprocess
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes
from pathlib import Path

import obsws

APPDATA = Path(os.environ.get("APPDATA", ""))
CONFIG_PATH = APPDATA / "RoutePick" / "config.json"
LOG_PATH = Path(os.environ.get("LOCALAPPDATA", ""), "RoutePick", "routepick.log")
log = logging.getLogger("routepick")
DEFAULT_CONFIG = {
    "names": {},
    "wifi": None,
    "local_ping": None,
    "intl_ping": "8.8.8.8",
    "speed_servers": [],
}
# Extra game score (≈ ms) worth accepting to keep the game off the stream's link.
SEPARATE_MARGIN = 25
IDLE_PINGS = 15
UPLOAD_SECONDS = 10
DOWNLOAD_SECONDS = 6
STREAMS = 4
UPLOAD_STREAMS = 4
UPLOAD_CHUNK = 524288
WINDOW = 3
SKIP_ADAPTERS = re.compile(r"Wintun|TAP|WireSock|MultiPath|Virtual|Loopback", re.I)
NO_WINDOW = 0x08000000
UA = "User-Agent: Mozilla/5.0\r\nAccept: */*\r\n"

PS_LINKS = r"""
Get-NetIPConfiguration | Where-Object { $_.NetAdapter.Status -eq 'Up' -and $_.IPv4DefaultGateway } | ForEach-Object {
  $m = (Get-NetIPInterface -InterfaceIndex $_.InterfaceIndex -AddressFamily IPv4).InterfaceMetric
  $g = @($_.IPv4DefaultGateway)[0]
  [pscustomobject]@{ alias = $_.InterfaceAlias; desc = $_.InterfaceDescription; ip = @($_.IPv4Address)[0].IPAddress; gw = $g.NextHop; metric = $m + $g.RouteMetric }
} | ConvertTo-Json -Compress
"""


def run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", creationflags=NO_WINDOW).stdout


def setup_log():
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(LOG_PATH, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)


def load_config():
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError):
        log.exception("Can't read %s", CONFIG_PATH)
        data = {}
    return {**DEFAULT_CONFIG, **data}


def save_config(cfg):
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(CONFIG_PATH)


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi(data, protect):
    blob_in = _Blob(len(data), ctypes.cast(ctypes.create_string_buffer(data, len(data)), ctypes.POINTER(ctypes.c_char)))
    blob_out = _Blob()
    fn = ctypes.windll.crypt32.CryptProtectData if protect else ctypes.windll.crypt32.CryptUnprotectData
    if not fn(ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)):
        raise OSError("DPAPI failed")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def protect(text):
    return base64.b64encode(_dpapi(text.encode(), True)).decode()


def unprotect(token):
    return _dpapi(base64.b64decode(token), False).decode()


def stats(samples, sent):
    if not samples:
        return {"avg": None, "jitter": None, "max": None, "loss": 100.0}
    jitter = statistics.mean(abs(a - b) for a, b in zip(samples, samples[1:])) if len(samples) > 1 else 0.0
    return {"avg": statistics.mean(samples), "jitter": jitter, "max": max(samples), "loss": 100.0 * (sent - len(samples)) / sent}


def links():
    out = run(["powershell", "-NoProfile", "-Command", PS_LINKS]).strip()
    if not out:
        return []
    data = json.loads(out)
    data = data if isinstance(data, list) else [data]
    return [d for d in data if d["ip"] and not SKIP_ADAPTERS.search(d["desc"] or "")]


def link_info(link, cfg):
    wifi = link["alias"].lower().startswith("wi-fi")
    kind = "usb" if "NDIS" in (link["desc"] or "") else ("wifi" if wifi else "cable")
    # Remember the SSID seen while this link was tested; Wi-Fi moves on to other networks afterwards.
    if wifi and "ssid" not in link:
        link["ssid"] = wifi_ssid()
    ssid = link.get("ssid") if wifi else None
    named = cfg["names"].get(link["gw"]) or {}
    default = {"usb": f"USB modem {link['gw']}", "cable": f"Ethernet {link['gw']}", "wifi": f"Wi-Fi {ssid or link['gw']}"}[kind]
    return {"name": named.get("name") or default, "isp": named.get("isp", ""), "kind": kind, "ssid": ssid}


def link_label(link, cfg):
    info = link_info(link, cfg)
    kind = {"usb": "USB", "cable": "cable"}.get(info["kind"], f"Wi-Fi {info['ssid'] or ''}".strip())
    return f"{info['name']} [{kind}]"


def ping(src, host, count, timeout_ms=1000):
    out = run(["ping", "-n", str(count), "-w", str(timeout_ms), "-S", src, host])
    times = [0.0 if op == "<" else float(t) for op, t in re.findall(r"time([=<])(\d+)ms", out)]
    return stats(times, count)


def tcp_rtt(src, host, port, tries=8):
    try:
        addr = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)[0][4]
    except OSError:
        return None
    samples = []
    for _ in range(tries):
        start = time.perf_counter()
        try:
            with socket.create_connection(addr, timeout=3, source_address=(src, 0)):
                samples.append((time.perf_counter() - start) * 1000)
        except OSError:
            pass
        time.sleep(0.2)
    return stats(samples, tries)


def parse_hostport(text, default_port=8080):
    host, _, port = text.rpartition(":")
    return (host, int(port)) if host and port.isdigit() else (text, default_port)


BROWSER = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.speedtest.net/",
}
SERVER_LISTS = ["https://www.speedtest.net/api/js/servers?engine=js&limit=6", "https://c.speedtest.net/speedtest-servers-static.php"]


# speedtest.net answers 403 to requests that don't look like a browser.
def discover_speed_servers():
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for url in SERVER_LISTS:
        try:
            text = opener.open(urllib.request.Request(url, headers=BROWSER), timeout=10).read().decode("utf-8", "replace")
        except OSError:
            log.exception("Server list %s failed", url)
            continue
        hosts = [a or b for a, b in re.findall(r'"host"\s*:\s*"([^"]+)"|host="([^"]+)"', text)][:6]
        if hosts:
            log.info("Speed servers from %s: %s", url, hosts)
            return hosts
    return []


def answers_ping(host):
    return "TTL=" in run(["ping", "-n", "1", "-w", "1500", host])


def pick_speed_server(src, servers):
    for host, port in servers:
        try:
            addr = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)[0][4]
            with socket.create_connection(addr, timeout=3, source_address=(src, 0)):
                return host, addr
        except OSError:
            continue
    return None, None


def read_response(s):
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = s.recv(4096)
        if not chunk:
            raise OSError("closed")
        data += chunk
    head, _, rest = data.partition(b"\r\n\r\n")
    m = re.search(rb"(?i)content-length:\s*(\d+)", head)
    need = int(m.group(1)) if m else 0
    while len(rest) < need:
        chunk = s.recv(4096)
        if not chunk:
            break
        rest += chunk
    return head.split(b"\r\n", 1)[0], not re.search(rb"(?i)connection:\s*close", head)


# Counts only chunks the server confirmed: modems report bytes as sent long before they leave the PC.
def upload(src, host, addr, seconds):
    body = os.urandom(UPLOAD_CHUNK)
    confirmed, lock = [], threading.Lock()
    start = time.perf_counter()
    stop = start + seconds

    def worker(i):
        s, n, size = None, 0, 65536
        while time.perf_counter() < stop:
            try:
                if s is None:
                    s = socket.create_connection(addr, timeout=5, source_address=(src, 0))
                    s.settimeout(15)
                sent_at = time.perf_counter()
                s.sendall(f"POST /upload?r={i}-{n} HTTP/1.1\r\nHost: {host}:{addr[1]}\r\n{UA}Content-Length: {size}\r\nConnection: keep-alive\r\n\r\n".encode() + body[:size])
                status, keep = read_response(s)
                if b" 200 " not in status:
                    raise OSError(status)
                now = time.perf_counter()
                with lock:
                    confirmed.append((now - start, size))
                n += 1
                # Aim for ~0.6 s per request so a 3 s window never falls between two big chunks.
                size = int(min(UPLOAD_CHUNK, max(32768, size * 0.6 / max(now - sent_at, 0.05))))
                if not keep:
                    s.close()
                    s = None
            except OSError:
                if s:
                    s.close()
                s = None
        if s:
            s.close()

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(UPLOAD_STREAMS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=seconds + 16)
    return upload_stats(confirmed, seconds)


# Both figures skip the first second of ramp-up, so steady (the worst 3 s) can never exceed the average.
def upload_stats(confirmed, seconds):
    windows = [sum(b for ts, b in confirmed if t0 <= ts < t0 + WINDOW) * 8 / 1e6 / WINDOW for t0 in range(1, seconds - WINDOW + 1)]
    avg = sum(b for ts, b in confirmed if 1 <= ts < seconds) * 8 / 1e6 / (seconds - 1)
    return {"avg": avg, "min": min(min(windows), avg) if windows else 0.0}


def download(src, host, addr, seconds):
    counts = [0] * STREAMS
    stop = time.perf_counter() + seconds

    def worker(i):
        try:
            s = socket.create_connection(addr, timeout=5, source_address=(src, 0))
        except OSError:
            return
        s.settimeout(3)
        try:
            s.sendall(f"GET /download?size=500000000&r={i} HTTP/1.1\r\nHost: {host}:{addr[1]}\r\n{UA}Connection: close\r\n\r\n".encode())
            while time.perf_counter() < stop:
                data = s.recv(65536)
                if not data:
                    break
                counts[i] += len(data)
        except OSError:
            pass
        finally:
            s.close()

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(STREAMS)]
    for t in threads:
        t.start()
    samples, prev = [], 0
    while time.perf_counter() < stop:
        time.sleep(1)
        cur = sum(counts)
        samples.append((cur - prev) * 8 / 1e6)
        prev = cur
    for t in threads:
        t.join(timeout=4)
    steady = samples[2:] or samples or [0.0]
    return {"avg": statistics.mean(steady), "min": min(steady)}


def fconnect_servers():
    try:
        profiles = json.loads((APPDATA / "FConnect" / "data.json").read_text(encoding="utf-8"))["profiles"]
    except (OSError, ValueError, KeyError):
        return []
    servers = []
    for p in profiles:
        host, _, port = str(p.get("address", "")).rpartition(":")
        if host and port.isdigit():
            servers.append((p.get("name", host), host.strip("[]"), int(port)))
    return servers


def read_ini(path):
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    cp.optionxform = str
    try:
        cp.read_string(path.read_text(encoding="utf-8-sig"))
    except OSError:
        pass
    return cp


def obs_profile_dir():
    root = APPDATA / "obs-studio"
    profile = read_ini(root / "user.ini").get("Basic", "ProfileDir", fallback=None) or read_ini(root / "global.ini").get("Basic", "ProfileDir", fallback=None)
    return root / "basic" / "profiles" / profile if profile else None


def obs_settings():
    pdir = obs_profile_dir()
    if not pdir or not (pdir / "basic.ini").is_file():
        return None
    basic = read_ini(pdir / "basic.ini")
    if basic.get("Output", "Mode", fallback="Simple") == "Advanced":
        try:
            video = int(json.loads((pdir / "streamEncoder.json").read_text(encoding="utf-8")).get("bitrate", 2500))
        except (OSError, ValueError):
            video = 2500
        audio = basic.getint("AdvOut", "Track1Bitrate", fallback=160)
    else:
        video = basic.getint("SimpleOutput", "VBitrate", fallback=2500)
        audio = basic.getint("SimpleOutput", "ABitrate", fallback=160)
    ingest = None
    try:
        server = json.loads((pdir / "service.json").read_text(encoding="utf-8"))["settings"]["server"]
        m = re.match(r"rtmps?://([^/:]+)(?::(\d+))?", server)
        if m:
            ingest = (m.group(1), int(m.group(2) or (443 if server.startswith("rtmps") else 1935)))
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {"profile": pdir.name, "video": video, "audio": audio, "bind_ip": basic.get("Output", "BindIP", fallback="default"), "ingest": ingest}


def obs_running():
    return "obs64.exe" in run(["tasklist", "/FI", "IMAGENAME eq obs64.exe", "/NH"]).lower()


def obs_ws_settings():
    try:
        cfg = json.loads((APPDATA / "obs-studio" / "plugin_config" / "obs-websocket" / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"enabled": False, "port": 4455, "auth": False}
    return {"enabled": bool(cfg.get("server_enabled")), "port": int(cfg.get("server_port", 4455)), "auth": bool(cfg.get("auth_required"))}


def write_bind_ip(ip):
    path = obs_profile_dir() / "basic.ini"
    raw = path.read_bytes()
    text = raw.decode("utf-8-sig")
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.split(nl)
    start = next((i for i, l in enumerate(lines) if l.strip() == "[Output]"), None)
    if start is None:
        lines += ["[Output]", f"BindIP={ip}"]
    else:
        end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("[")), len(lines))
        hit = next((i for i in range(start + 1, end) if lines[i].startswith("BindIP=")), None)
        if hit is None:
            lines.insert(start + 1, f"BindIP={ip}")
        else:
            lines[hit] = f"BindIP={ip}"
    shutil.copy2(path, path.with_name("basic.ini.routepick-backup"))
    tmp = path.with_name("basic.ini.routepick-tmp")
    tmp.write_bytes((b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b"") + nl.join(lines).encode("utf-8"))
    tmp.replace(path)


def apply_bind_ip(ip, password=None, remember=False):
    if obs_profile_dir() is None:
        return {"ok": False, "reason": "no_obs"}
    if not obs_running():
        write_bind_ip(ip)
        return {"ok": True, "via": "file"}
    ws = obs_ws_settings()
    if not ws["enabled"]:
        return {"ok": False, "reason": "ws_off"}
    cfg = load_config()
    saved = cfg.get("obs_ws_password")
    if not password and saved:
        try:
            password = unprotect(saved)
        except OSError:
            password = None
    try:
        obsws.request(ws["port"], password, "SetProfileParameter", {"parameterCategory": "Output", "parameterName": "BindIP", "parameterValue": ip})
    except obsws.NeedPassword:
        return {"ok": False, "reason": "need_password"}
    except obsws.BadPassword:
        if saved:
            cfg.pop("obs_ws_password", None)
            save_config(cfg)
        return {"ok": False, "reason": "bad_password"}
    except (OSError, obsws.OBSError) as e:
        return {"ok": False, "reason": "ws_error", "detail": str(e)}
    if password and remember:
        cfg["obs_ws_password"] = protect(password)
        save_config(cfg)
    return {"ok": True, "via": "websocket"}


class _ShellExecuteInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD), ("fMask", ctypes.c_ulong), ("hwnd", wintypes.HWND), ("lpVerb", wintypes.LPCWSTR),
        ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR), ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int),
        ("hInstApp", wintypes.HINSTANCE), ("lpIDList", ctypes.c_void_p), ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
        ("dwHotKey", wintypes.DWORD), ("hIcon", wintypes.HANDLE), ("hProcess", wintypes.HANDLE),
    ]


def run_powershell(script, elevated):
    params = f'-NoProfile -NonInteractive -WindowStyle Hidden -Command "try {{ {script} -ErrorAction Stop; exit 0 }} catch {{ exit 1 }}"'
    info = _ShellExecuteInfo(cbSize=ctypes.sizeof(_ShellExecuteInfo), fMask=0x40, lpVerb="runas" if elevated else "open", lpFile="powershell.exe", lpParameters=params, nShow=0)
    if not ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(info)):
        return "cancelled" if ctypes.GetLastError() == 1223 else "failed"
    try:
        ctypes.windll.kernel32.WaitForSingleObject(info.hProcess, 60000)
        code = wintypes.DWORD()
        ctypes.windll.kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(code))
    finally:
        ctypes.windll.kernel32.CloseHandle(info.hProcess)
    return "ok" if code.value == 0 else "failed"


def adapter_aliases():
    return set(json.loads(run(["powershell", "-NoProfile", "-Command", "Get-NetAdapter | Select-Object -ExpandProperty Name | ConvertTo-Json -Compress"]) or "[]") or [])


def apply_game_route(alias, ssid=None, gw=None):
    if alias not in adapter_aliases():
        return {"ok": False, "reason": "no_adapter"}
    if ssid and wifi_ssid() != ssid:
        profiles = wifi_profiles()
        if ssid not in profiles:
            return {"ok": False, "reason": "no_profile"}
        _, err = wifi_join(ssid, profiles[ssid], gw)
        if err:
            return {"ok": False, "reason": "wifi_" + err}
    quoted = alias.replace("'", "''")
    result = run_powershell(f"Set-NetIPInterface -InterfaceAlias '{quoted}' -AddressFamily IPv4 -InterfaceMetric 5", elevated=True)
    if result != "ok":
        return {"ok": False, "reason": result}
    up = links()
    best = min(up, key=lambda l: l["metric"]) if up else None
    log.info("Game route set to %s; default route is now %s", alias, best and best["alias"])
    return {"ok": bool(best and best["alias"] == alias), "reason": None if best and best["alias"] == alias else "not_default"}


def reset_game_route(alias):
    if alias not in adapter_aliases():
        return {"ok": False, "reason": "no_adapter"}
    quoted = alias.replace("'", "''")
    result = run_powershell(f"Set-NetIPInterface -InterfaceAlias '{quoted}' -AddressFamily IPv4 -AutomaticMetric Enabled", elevated=True)
    return {"ok": result == "ok", "reason": None if result == "ok" else result}


def wifi_ssid():
    out = run(["netsh", "wlan", "show", "interfaces"])
    if not re.search(r"^\s*State\s*:\s*connected", out, re.M):
        return None
    m = re.search(r"^\s*SSID\s*:\s*(.+?)\s*$", out, re.M)
    return m.group(1) if m else None


def wifi_scan():
    wlan = ctypes.windll.wlanapi
    handle, ver = ctypes.c_void_p(), ctypes.c_ulong()
    if wlan.WlanOpenHandle(2, None, ctypes.byref(ver), ctypes.byref(handle)):
        return
    try:
        plist = ctypes.c_void_p()
        if wlan.WlanEnumInterfaces(handle, None, ctypes.byref(plist)):
            return
        # WLAN_INTERFACE_INFO_LIST: 8-byte header, then 532-byte entries starting with the interface GUID.
        for i in range(ctypes.c_ulong.from_address(plist.value).value):
            wlan.WlanScan(handle, ctypes.byref((ctypes.c_byte * 16).from_address(plist.value + 8 + i * 532)), None, None, None)
        wlan.WlanFreeMemory(plist)
    finally:
        wlan.WlanCloseHandle(handle, None)
    time.sleep(5)


def wifi_visible():
    return re.findall(r"^SSID \d+ : (.+?)\s*$", run(["netsh", "wlan", "show", "networks"]), re.M)


def wifi_profiles():
    names = re.findall(r"All User Profile\s*:\s*(.+?)\s*$", run(["netsh", "wlan", "show", "profiles"]), re.M)
    by_ssid = {}
    for name in names:
        m = re.search(r'SSID name\s*:\s*"(.+?)"', run(["netsh", "wlan", "show", "profile", f"name={name}"]))
        if m:
            by_ssid.setdefault(m.group(1), []).append(name)
    return by_ssid


def wifi_link(ssid, want_gw=None):
    if wifi_ssid() != ssid:
        return None
    for link in links():
        if link["alias"].lower().startswith("wi-fi") and (want_gw is None or link["gw"] == want_gw):
            return link
    return None


def wifi_join(ssid, profiles, want_gw=None, wait=25):
    for profile in profiles:
        out = run(["netsh", "wlan", "connect", f"name={profile}", f"ssid={ssid}", "interface=Wi-Fi"])
        if "location" in out.lower():
            return None, "location"
        deadline, retried = time.time() + wait, False
        while time.time() < deadline:
            time.sleep(2)
            if wifi_ssid() != ssid:
                if not retried and time.time() > deadline - wait / 2:
                    run(["netsh", "wlan", "connect", f"name={profile}", f"ssid={ssid}", "interface=Wi-Fi"])
                    retried = True
                continue
            link = wifi_link(ssid, want_gw)
            if link:
                time.sleep(2)
                return link, None
    return None, "connect"


def test_link(link, plan, vpn_servers, ensure=None):
    src = link["ip"]
    with ThreadPoolExecutor(max_workers=4 + len(vpn_servers)) as pool:
        f_gw = pool.submit(ping, src, link["gw"], IDLE_PINGS)
        f_dom = pool.submit(ping, src, plan["local_ping"], IDLE_PINGS)
        f_intl = pool.submit(ping, src, plan["intl_ping"], IDLE_PINGS)
        f_ing = pool.submit(tcp_rtt, src, *plan["ingest"]) if plan["ingest"] else None
        f_vpn = [pool.submit(tcp_rtt, src, host, port) for _, host, port in vpn_servers]
        res = {"gw": f_gw.result(), "dom": f_dom.result(), "intl": f_intl.result(), "ingest": f_ing.result() if f_ing else None}
        vpn = [(name, f.result()) for (name, _, _), f in zip(vpn_servers, f_vpn)]
    vpn = [(n, s) for n, s in vpn if s and s["avg"] is not None]
    res["vpn"] = min(vpn, key=lambda v: v[1]["avg"] + 2 * v[1]["jitter"]) if vpn else None
    host, addr = pick_speed_server(src, plan["speed_servers"])
    if host:
        if ensure:
            ensure()
        res["down"] = download(src, host, addr, DOWNLOAD_SECONDS)
        if ensure:
            ensure()
        with ThreadPoolExecutor(max_workers=1) as pool:
            loaded = pool.submit(ping, src, plan["local_ping"], UPLOAD_SECONDS - 1)
            res["up"] = upload(src, host, addr, UPLOAD_SECONDS)
            res["loaded"] = loaded.result()
    else:
        res["up"] = res["down"] = {"avg": 0.0, "min": 0.0}
        res["loaded"] = stats([], 1)
    return res


def game_score(p):
    if not p or p["avg"] is None:
        return float("inf")
    return p["avg"] + 2 * p["jitter"] + 20 * p["loss"]


def fmt_ping(p):
    if not p or p["avg"] is None:
        return "fail"
    return f"{p['avg']:.0f}/{p['jitter']:.0f}/{p['loss']:.0f}%"


def loaded_delta(r):
    if r["loaded"]["avg"] is None or r["dom"]["avg"] is None:
        return None
    return r["loaded"]["avg"] - r["dom"]["avg"]


def link_payload(label, link, r, cfg):
    return {
        "ip": link["ip"], "gw": link["gw"], "alias": link["alias"], "label": label, **link_info(link, cfg),
        "down": r["down"], "up": r["up"], "dom": r["dom"], "intl": r["intl"], "gwping": r["gw"], "ingest": r["ingest"],
        "vpn": {"name": r["vpn"][0], **r["vpn"][1]} if r["vpn"] else None, "loaded": loaded_delta(r),
    }


def make_plan(cfg, obs):
    servers = cfg["speed_servers"]
    if not servers:
        servers = discover_speed_servers()
        if servers:
            cfg["speed_servers"] = servers
            save_config(cfg)
    servers = [parse_hostport(s) for s in servers]
    local = cfg["local_ping"] or next((h for h, _ in servers if answers_ping(h)), servers[0][0] if servers else "1.1.1.1")
    return {"speed_servers": servers, "local_ping": local, "intl_ping": cfg["intl_ping"], "ingest": obs["ingest"] if obs else None}


def collect(current_only, emit):
    cfg = load_config()
    obs = obs_settings()
    plan = make_plan(cfg, obs)
    log.info("Plan: local ping %s, %d speed servers, ingest %s", plan["local_ping"], len(plan["speed_servers"]), plan["ingest"])
    vpn_servers = fconnect_servers()
    results, notes = [], []
    if not plan["speed_servers"]:
        notes.append({"error": "no_speed_server"})
        emit("note", {"error": "no_speed_server"})
    current = links()
    original_ssid = wifi_ssid()

    def measure(link, ensure=None):
        link_info(link, cfg)
        label = link_label(link, cfg)
        emit("testing", {"label": label, "ip": link["ip"], "gw": link["gw"], **link_info(link, cfg)})
        r = test_link(link, plan, vpn_servers, ensure)
        results.append((label, link, r))
        emit("tested", link_payload(label, link, r, cfg))

    for link in current:
        measure(link)

    if not current_only:
        covered = {link["gw"] for link in current}
        profiles = wifi_profiles()
        wifi_scan()
        known = cfg["wifi"] or {}
        candidates = list(known) if cfg["wifi"] else [s for s in wifi_visible() if s in profiles]
        for ssid in candidates:
            gw = known.get(ssid)
            if (gw and gw in covered) or ssid not in profiles or ssid == original_ssid:
                continue
            emit("switching", {"ssid": ssid})
            link, err = wifi_join(ssid, profiles[ssid], gw)
            if err:
                notes.append({"ssid": ssid, "error": err})
                emit("note", {"ssid": ssid, "error": err})
                if err == "location":
                    break
                continue
            if link["gw"] in covered:
                continue
            gw = link["gw"]
            covered.add(gw)

            # Windows drops a Wi-Fi it was switched to ~30 s after joining while a cable is up, so rejoin fresh between phases.
            joined = {"at": time.time()}

            def ensure(ssid=ssid, gw=gw, joined=joined):
                if not wifi_link(ssid, gw) or time.time() - joined["at"] > 15:
                    run(["netsh", "wlan", "disconnect", "interface=Wi-Fi"])
                    time.sleep(1)
                    wifi_join(ssid, profiles[ssid], gw)
                    joined["at"] = time.time()

            measure(link, ensure)
        if original_ssid and wifi_ssid() != original_ssid and original_ssid in profiles:
            emit("switching", {"ssid": original_ssid, "back": True})
            wifi_join(original_ssid, profiles[original_ssid], wait=15)
    return cfg, obs, results, current, notes


def analyze(obs, results, current):
    audio = obs["audio"] if obs else 160
    need = (obs["video"] + obs["audio"]) / 1000 if obs else 3.0
    score = lambda x: game_score(x[2]["dom"])
    reachable = lambda x: x[2]["ingest"] is None or x[2]["ingest"]["avg"] is not None
    stream_ok = [x for x in results if x[2]["up"]["min"] >= need * 1.3 and reachable(x) and x[2]["dom"]["loss"] <= 2]
    stream = max(stream_ok, key=lambda x: x[2]["up"]["min"]) if stream_ok else None
    game = min(results, key=score)
    others = [x for x in results if stream and x[1]["ip"] != stream[1]["ip"]]
    if stream and game is stream and others and score(min(others, key=score)) <= score(game) + SEPARATE_MARGIN:
        game = min(others, key=score)
    vpn_game = min(results, key=lambda x: game_score(x[2]["vpn"][1]) if x[2]["vpn"] else float("inf"))
    out = {"need": need, "game": game, "vpn_game": vpn_game if vpn_game[2]["vpn"] else None, "stream": stream, "safe": None, "bloat": None, "obs_state": None, "default": None}
    if stream:
        out["safe"] = max(0, min(6000, int(stream[2]["up"]["min"] * 1000 * 0.7) - audio))
        if stream[1]["ip"] == game[1]["ip"]:
            out["bloat"] = loaded_delta(stream[2])
        if obs:
            ips = {l["ip"] for _, l, _ in results}
            out["obs_state"] = "ok" if obs["bind_ip"] == stream[1]["ip"] else ("missing" if obs["bind_ip"] not in ips and obs["bind_ip"] != "default" else "change")
    default = min(current, key=lambda l: l["metric"]) if current else None
    if default and default["ip"] != game[1]["ip"]:
        out["default"] = default
    return out


def verdict_payload(cfg, obs, results, current, notes):
    a = analyze(obs, results, current)
    pick = lambda x: {"label": x[0], "ip": x[1]["ip"], "gw": x[1]["gw"], **link_info(x[1], cfg)} if x else None
    game_info = link_info(a["game"][1], cfg)
    join = game_info["ssid"] if game_info["kind"] == "wifi" and game_info["ssid"] != wifi_ssid() else None
    return {
        "join_ssid": join,
        "game_alias": a["game"][1]["alias"],
        "game_gw": a["game"][1]["gw"],
        "need": a["need"], "safe": a["safe"], "bloat": a["bloat"], "obs_state": a["obs_state"], "bind_ip": obs["bind_ip"] if obs else None,
        "game": {**pick(a["game"]), "dom": a["game"][2]["dom"]},
        "vpn_game": {**pick(a["vpn_game"]), "vpn": {"name": a["vpn_game"][2]["vpn"][0], **a["vpn_game"][2]["vpn"][1]}} if a["vpn_game"] else None,
        "stream": {**pick(a["stream"]), "up": a["stream"][2]["up"]} if a["stream"] else None,
        "default": {"label": link_label(a["default"], cfg), "ip": a["default"]["ip"], "gw": a["default"]["gw"], **link_info(a["default"], cfg)} if a["default"] else None,
        "metric_cmd": f"Set-NetIPInterface -InterfaceAlias \"{a['game'][1]['alias']}\" -InterfaceMetric 5" if a["default"] or join else None,
        "notes": notes,
    }


def main():
    ap = argparse.ArgumentParser(description="Check every internet connection before a stream and pick the best for gaming and streaming.")
    ap.add_argument("--current-only", action="store_true", help="test only the connections that are up now; don't switch Wi-Fi")
    args = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    def emit(kind, data):
        if kind == "testing":
            print(f"Testing {data['label']} ...", flush=True)
        elif kind == "switching" and not data.get("back"):
            print(f"Switching Wi-Fi to {data['ssid']} ...", flush=True)

    cfg, obs, results, current, notes = collect(args.current_only, emit)
    if not results:
        print("No working internet connection found.")
        return
    w = max(len(label) for label, _, _ in results) + 2
    print(f"\n{'Connection':<{w}}{'IP':<16}{'Down':>6}{'Up min/avg':>13}  {'Ping':<12}{'Intl':<12}{'VPN':<12}{'Ingest':<9}{'Loaded':<9}")
    for label, link, r in results:
        vpn = fmt_ping(r["vpn"][1]) if r["vpn"] else "-"
        ingest = "-" if r["ingest"] is None else (f"{r['ingest']['avg']:.0f}ms" if r["ingest"]["avg"] is not None else "fail")
        loaded = f"{loaded_delta(r):+.0f}ms" if loaded_delta(r) is not None else "fail"
        up = f"{r['up']['min']:.1f}/{r['up']['avg']:.1f}"
        print(f"{label:<{w}}{link['ip']:<16}{r['down']['avg']:>6.1f}{up:>13}  {fmt_ping(r['dom']):<12}{fmt_ping(r['intl']):<12}{vpn:<12}{ingest:<9}{loaded:<9}")
    v = verdict_payload(cfg, obs, results, current, notes)
    print(f"\nPlay on:   {v['game']['label']}")
    print(f"Stream on: {v['stream']['label']}  (Bind to IP {v['stream']['ip']})" if v["stream"] else "Stream on: no connection has enough steady upload")


if __name__ == "__main__":
    main()
