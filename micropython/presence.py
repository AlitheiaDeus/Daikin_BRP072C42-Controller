# presence.py - Cooperative MicroPython Wi-Fi Presence Automation
try:
    import uasyncio as asyncio
except ImportError:
    import asyncio
import gc
import json
import select
import socket
import struct
import time

try:
    import machine
except ImportError:
    machine = None

import config


DEFAULT_PRESENCE_CONFIG = {
    "enabled": False,
    "quiet_enabled": True,
    "quiet_start": "22:30",
    "quiet_end": "08:00",
    "tz_offset_hours": 8,
    "rules": [],
}


def normalize_mac(mac):
    """Normalize MAC address to lowercase colon-separated aa:bb:cc:dd:ee:ff."""
    if not mac:
        return ""
    hex_chars = [c for c in str(mac).strip().lower() if c in "0123456789abcdef"]
    if len(hex_chars) != 12:
        return ""
    s = "".join(hex_chars)
    return ":".join(s[i:i + 2] for i in range(0, 12, 2))


def _parse_hhmm(hhmm, default_mins):
    try:
        parts = str(hhmm).strip().split(":")
        h = int(parts[0])
        m = int(parts[1])
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h * 60 + m
    except Exception:
        pass
    return default_mins


def is_in_quiet_hours(local_hhmm, quiet_start, quiet_end):
    """Return True if local_hhmm falls inside [quiet_start, quiet_end), handling midnight wrap."""
    now_m = _parse_hhmm(local_hhmm, -1)
    start_m = _parse_hhmm(quiet_start, 22 * 60 + 30)
    end_m = _parse_hhmm(quiet_end, 8 * 60)
    if now_m < 0 or start_m == end_m:
        return False
    if start_m < end_m:
        return start_m <= now_m < end_m
    return now_m >= start_m or now_m < end_m


def _sanitize_rule(raw, idx):
    rule_id = str(raw.get("id") or f"rule_{idx + 1}").strip()
    try:
        timeout_sec = max(60, min(7200, int(raw.get("away_timeout_sec", 900))))
    except Exception:
        timeout_sec = 900
    return {
        "id": rule_id,
        "name": str(raw.get("name") or f"Phone {idx + 1}").strip()[:40],
        "unit_id": str(raw.get("unit_id") or "").strip(),
        "ip": str(raw.get("ip") or "").strip(),
        "mac": normalize_mac(raw.get("mac") or ""),
        "hostname": str(raw.get("hostname") or "").strip(),
        "enabled": bool(raw.get("enabled", True)),
        "auto_on": bool(raw.get("auto_on", True)),
        "auto_off": bool(raw.get("auto_off", True)),
        "only_if_auto_owned": bool(raw.get("only_if_auto_owned", False)),
        "away_timeout_sec": timeout_sec,
    }


async def async_probe_ip(ip, ports=(62078, 5353), timeout=1.2):
    """Non-blocking raw socket probe with guaranteed sock.close() (zero lwIP PCB leak)."""
    if not ip:
        return False
    for port in ports:
        sock = None
        poller = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setblocking(False)
            try:
                sock.connect((ip, port))
                return True
            except OSError as exc:
                err_no = exc.args[0] if exc.args else None
                if err_no in (111, 104, 61, 10061, 10054):
                    return True
                # EINPROGRESS (115/119) or EWOULDBLOCK (11/10035/10036)
                if err_no not in (115, 119, 11, 10035, 10036):
                    continue

            poller = select.poll()
            poller.register(sock, select.POLLOUT | select.POLLERR | select.POLLHUP)
            steps = max(1, int(timeout / 0.05))
            for _ in range(steps):
                events = poller.poll(0)
                if events:
                    _, ev = events[0]
                    if ev & (select.POLLERR | select.POLLHUP):
                        # RST / error from target still proves host is on LAN
                        return True
                    if ev & select.POLLOUT:
                        return True
                await asyncio.sleep_ms(50)
        except Exception:
            pass
        finally:
            if poller is not None and sock is not None:
                try:
                    poller.unregister(sock)
                except Exception:
                    pass
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
    return False


def _build_mdns_query(hostname):
    clean = str(hostname).strip().rstrip(".")
    qname = b""
    for label in clean.split("."):
        enc = label.encode("utf-8")
        qname += bytes([len(enc)]) + enc
    qname += b"\x00"
    # Header: ID=0, Flags=0, QDCOUNT=1, AN=0, NS=0, AR=0 + QTYPE=A(1), QCLASS=IN(1)
    return b"\x00\x00\x00\x00\x00\x01\x00\x00\x00\x00\x00\x00" + qname + b"\x00\x01\x00\x01"


def _parse_mdns_a_record(data):
    """Extract first IPv4 A record from a DNS/mDNS response packet."""
    if not data or len(data) < 12:
        return ""
    qdcount = (data[4] << 8) | data[5]
    ancount = (data[6] << 8) | data[7]
    idx = 12

    def skip_name(pos):
        while pos < len(data):
            length = data[pos]
            if length == 0:
                return pos + 1
            if (length & 0xC0) == 0xC0:
                return pos + 2
            pos += 1 + length
        return len(data)

    for _ in range(qdcount):
        idx = skip_name(idx) + 4
        if idx > len(data):
            return ""

    for _ in range(ancount):
        idx = skip_name(idx)
        if idx + 10 > len(data):
            break
        rtype = (data[idx] << 8) | data[idx + 1]
        rdlen = (data[idx + 8] << 8) | data[idx + 9]
        idx += 10
        if rtype == 1 and rdlen == 4 and idx + 4 <= len(data):
            return "{}.{}.{}.{}".format(data[idx], data[idx + 1], data[idx + 2], data[idx + 3])
        idx += rdlen
    return ""


async def async_mdns_resolve(hostname, timeout=1.5):
    """Cooperative mDNS UDP query for <name>.local without blocking the event loop."""
    if not hostname:
        return ""
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setblocking(False)
        pkt = _build_mdns_query(hostname)
        sock.sendto(pkt, ("224.0.0.251", 5353))
        steps = max(1, int(timeout / 0.05))
        for _ in range(steps):
            try:
                data, _ = sock.recvfrom(512)
                ip = _parse_mdns_a_record(data)
                if ip:
                    return ip
            except OSError:
                pass
            await asyncio.sleep_ms(50)
    except Exception:
        pass
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
    return ""


async def async_sync_sntp(host="pool.ntp.org", timeout=2.0):
    """Cooperative 48-byte SNTP sync so Quiet Hours know wall-clock time without touching boot.py."""
    if machine is None or not hasattr(machine, "RTC"):
        return False
    sock = None
    try:
        addr = socket.getaddrinfo(host, 123)[0][-1]
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setblocking(False)
        pkt = bytearray(48)
        pkt[0] = 0x1B
        sock.sendto(pkt, addr)
        steps = max(1, int(timeout / 0.05))
        for _ in range(steps):
            try:
                msg, _ = sock.recvfrom(48)
                if len(msg) >= 48:
                    ntp_secs = struct.unpack("!I", msg[40:44])[0]
                    epoch_year = time.gmtime(0)[0]
                    ntp_delta = 3155673600 if epoch_year == 2000 else 2208988800
                    t = ntp_secs - ntp_delta
                    if t > 0:
                        tm = time.gmtime(t)
                        machine.RTC().datetime((tm[0], tm[1], tm[2], tm[6], tm[3], tm[4], tm[5], 0))
                        return True
            except OSError:
                pass
            await asyncio.sleep_ms(50)
    except Exception:
        pass
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
    return False


class PresenceManager:
    """Cooperative edge-triggered Wi-Fi presence manager for MicroPython."""

    def __init__(self, config_path=config.CONFIG_FILE, device_manager=None):
        self.config_path = config_path
        self.device_manager = device_manager
        self._config = dict(DEFAULT_PRESENCE_CONFIG)
        self._config["rules"] = []
        self._runtime = {}
        self.load_config()

    def _ensure_runtime(self, rule_id):
        if rule_id not in self._runtime:
            self._runtime[rule_id] = {
                "state": "unknown",
                "last_seen": 0,
                "auto_owned": False,
                "last_action": "",
                "resolved_ip": "",
            }
        return self._runtime[rule_id]

    def load_config(self):
        cfg = dict(DEFAULT_PRESENCE_CONFIG)
        cfg["rules"] = []
        try:
            with open(self.config_path, "r") as f:
                raw = json.load(f)
            p = raw.get("presence") if isinstance(raw, dict) else None
            if isinstance(p, dict):
                cfg["enabled"] = bool(p.get("enabled", False))
                cfg["quiet_enabled"] = bool(p.get("quiet_enabled", True))
                cfg["quiet_start"] = str(p.get("quiet_start") or "22:30")
                cfg["quiet_end"] = str(p.get("quiet_end") or "08:00")
                try:
                    cfg["tz_offset_hours"] = float(p.get("tz_offset_hours", 8))
                except Exception:
                    cfg["tz_offset_hours"] = 8
                rules_raw = p.get("rules", [])
                if isinstance(rules_raw, list):
                    cfg["rules"] = [
                        _sanitize_rule(r, i)
                        for i, r in enumerate(rules_raw)
                        if isinstance(r, dict)
                    ]
        except Exception:
            pass
        self._config = cfg
        for r in cfg["rules"]:
            self._ensure_runtime(r["id"])

    def save_config(self):
        existing = {}
        try:
            with open(self.config_path, "r") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    existing = loaded
        except Exception:
            pass
        existing["presence"] = self._config
        try:
            with open(self.config_path, "w") as f:
                json.dump(existing, f)
            return True
        except Exception as exc:
            print(f"[Presence Save Error] {exc}")
            return False

    def get_local_time_info(self):
        """Return (clock_synced, 'HH:MM') using system clock + tz_offset_hours."""
        now_utc = time.time()
        lt = time.localtime(now_utc)
        synced = lt[0] >= 2025
        offset_secs = int(self._config.get("tz_offset_hours", 8) * 3600)
        local_tm = time.localtime(int(now_utc) + offset_secs)
        hhmm = "{:02d}:{:02d}".format(local_tm[3], local_tm[4])
        return synced, hhmm

    def evaluate_rule(self, rule, is_present, now, local_hhmm, clock_synced):
        rt = self._ensure_runtime(rule["id"])
        state = rt["state"]

        if state == "unknown":
            if is_present:
                rt["state"] = "home"
                rt["last_seen"] = now
            else:
                rt["state"] = "away"
            return None

        if is_present:
            rt["last_seen"] = now
            if state == "away":
                rt["state"] = "home"
                if self._config.get("enabled") and rule.get("enabled") and rule.get("auto_on"):
                    return "on"
            return None

        if state == "home":
            timeout_sec = rule.get("away_timeout_sec", 900)
            if (now - rt["last_seen"]) >= timeout_sec:
                rt["state"] = "away"
                if self._config.get("enabled") and rule.get("enabled") and rule.get("auto_off"):
                    if self._config.get("quiet_enabled", True):
                        if not clock_synced or is_in_quiet_hours(
                            local_hhmm,
                            self._config.get("quiet_start", "22:30"),
                            self._config.get("quiet_end", "08:00"),
                        ):
                            rt["last_action"] = "Quiet guard (skipped OFF)"
                            return None
                    if rule.get("only_if_auto_owned") and not rt.get("auto_owned"):
                        rt["last_action"] = "Manual AC (skipped OFF)"
                        return None
                    return "off"
        return None

    async def async_probe_rule(self, rule):
        ip = rule.get("ip", "")
        if ip and await async_probe_ip(ip):
            self._ensure_runtime(rule["id"])["resolved_ip"] = ip
            return True
        hostname = rule.get("hostname", "")
        if hostname:
            resolved = await async_mdns_resolve(hostname)
            if resolved and await async_probe_ip(resolved):
                self._ensure_runtime(rule["id"])["resolved_ip"] = resolved
                return True
        return False

    async def async_poll_once(self, app_state=None):
        if not self._config.get("enabled"):
            return
        rules = [r for r in self._config.get("rules", []) if r.get("enabled")]
        if not rules:
            return

        clock_synced, local_hhmm = self.get_local_time_info()
        now = time.time()

        for rule in rules:
            present = await self.async_probe_rule(rule)
            action = self.evaluate_rule(rule, present, now, local_hhmm, clock_synced)
            rt = self._ensure_runtime(rule["id"])
            gc.collect()

            if not action or not self.device_manager:
                continue

            ctrl = self.device_manager.get_device(rule.get("unit_id", ""))
            if not ctrl or not ctrl.is_configured:
                continue

            desired_power = action == "on"
            cached = app_state["units"].get(ctrl.device_id) if app_state else ctrl.get_cached_state()
            if cached and cached.get("power") == desired_power:
                rt["auto_owned"] = desired_power
                rt["last_action"] = f"Already {'ON' if desired_power else 'OFF'}"
                continue

            try:
                res = await ctrl.update_settings(power=desired_power)
                if isinstance(res, dict) and "id" in res and "power" in res:
                    if app_state:
                        app_state["units"][ctrl.device_id] = res
                    rt["auto_owned"] = desired_power
                    rt["last_action"] = f"Auto {'ON' if desired_power else 'OFF'} at {local_hhmm}"
                elif isinstance(res, dict) and res.get("ret") == "OK":
                    rt["auto_owned"] = desired_power
                    rt["last_action"] = f"Auto {'ON' if desired_power else 'OFF'} at {local_hhmm}"
                else:
                    rt["last_action"] = f"AC cmd failed ({action})"
            except Exception as exc:
                rt["last_action"] = f"Error: {exc}"
            gc.collect()

    def notify_manual_power(self, unit_id):
        for r in self._config.get("rules", []):
            if r.get("unit_id") == unit_id:
                rt = self._ensure_runtime(r["id"])
                rt["auto_owned"] = False
                rt["last_action"] = "Manual override"

    def update_config(self, payload):
        if "enabled" in payload:
            self._config["enabled"] = bool(payload["enabled"])
        if "quiet_enabled" in payload:
            self._config["quiet_enabled"] = bool(payload["quiet_enabled"])
        if "quiet_start" in payload and payload["quiet_start"]:
            self._config["quiet_start"] = str(payload["quiet_start"]).strip()
        if "quiet_end" in payload and payload["quiet_end"]:
            self._config["quiet_end"] = str(payload["quiet_end"]).strip()
        if "tz_offset_hours" in payload:
            try:
                self._config["tz_offset_hours"] = float(payload["tz_offset_hours"])
            except Exception:
                pass
        if "rules" in payload and isinstance(payload["rules"], list):
            new_rules = [
                _sanitize_rule(r, i)
                for i, r in enumerate(payload["rules"])
                if isinstance(r, dict)
            ]
            self._config["rules"] = new_rules
            valid_ids = set(r["id"] for r in new_rules)
            for rid in list(self._runtime.keys()):
                if rid not in valid_ids:
                    del self._runtime[rid]
            for r in new_rules:
                self._ensure_runtime(r["id"])

        self.save_config()
        return self.get_status()

    def toggle(self, enabled=None, rule_id=None):
        if rule_id:
            for r in self._config["rules"]:
                if r["id"] == rule_id:
                    r["enabled"] = (not r["enabled"]) if enabled is None else bool(enabled)
                    break
        else:
            self._config["enabled"] = (
                (not self._config["enabled"]) if enabled is None else bool(enabled)
            )
        self.save_config()
        return self.get_status()

    def get_status(self):
        now = time.time()
        clock_synced, local_hhmm = self.get_local_time_info()
        rules_out = []
        for r in self._config.get("rules", []):
            rt = self._ensure_runtime(r["id"])
            last_seen = rt.get("last_seen", 0)
            ago = int(now - last_seen) if last_seen > 0 else None
            item = dict(r)
            item.update({
                "presence_state": rt.get("state", "unknown"),
                "last_seen_ago_sec": ago,
                "auto_owned": bool(rt.get("auto_owned", False)),
                "last_action": rt.get("last_action", ""),
                "resolved_ip": rt.get("resolved_ip", ""),
            })
            rules_out.append(item)
        return {
            "enabled": self._config.get("enabled", False),
            "quiet_enabled": self._config.get("quiet_enabled", True),
            "quiet_start": self._config.get("quiet_start", "22:30"),
            "quiet_end": self._config.get("quiet_end", "08:00"),
            "tz_offset_hours": self._config.get("tz_offset_hours", 8),
            "clock_synced": clock_synced,
            "local_time": local_hhmm,
            "arp_supported": False,
            "rules": rules_out,
        }
