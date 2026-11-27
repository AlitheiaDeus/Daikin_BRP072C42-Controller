import datetime
import json
import os
import platform
import re
import socket
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional


DEFAULT_PRESENCE_CONFIG = {
    "enabled": False,
    "quiet_enabled": True,
    "quiet_start": "22:30",
    "quiet_end": "08:00",
    "tz_offset_hours": 8,
    "rules": [],
}

_MAC_RE = re.compile(
    r"(\d{1,3}(?:\.\d{1,3}){3})\s+(?:.*\s)?([0-9a-fA-F]{2}(?:[:-][0-9a-fA-F]{2}){5})"
)


def normalize_mac(mac: str) -> str:
    """Normalize MAC address to lowercase colon-separated aa:bb:cc:dd:ee:ff."""
    if not mac:
        return ""
    cleaned = re.sub(r"[^0-9a-fA-F]", "", mac.strip()).lower()
    if len(cleaned) != 12:
        return ""
    return ":".join(cleaned[i:i + 2] for i in range(0, 12, 2))


def parse_arp_output(text: str) -> List[Dict[str, str]]:
    """Parse Windows `arp -a`, macOS `arp -a`, or Linux `ip neigh` output."""
    entries: List[Dict[str, str]] = []
    seen_ips = set()
    for line in (text or "").splitlines():
        m = _MAC_RE.search(line)
        if not m:
            # Handle macOS `arp -a` style: `? (192.168.1.55) at aa:bb:cc:dd:ee:ff ...`
            m_bsd = re.search(
                r"\((\d{1,3}(?:\.\d{1,3}){3})\)\s+at\s+([0-9a-fA-F]{1,2}(?::[0-9a-fA-F]{1,2}){5})",
                line,
            )
            if not m_bsd:
                continue
            ip = m_bsd.group(1)
            parts = [p.zfill(2) for p in m_bsd.group(2).split(":")]
            mac = ":".join(parts).lower()
        else:
            ip = m.group(1)
            mac = normalize_mac(m.group(2))

        if not mac or mac == "ff:ff:ff:ff:ff:ff":
            continue
        if mac.startswith("01:00:5e:") or mac.startswith("33:33:"):
            continue
        if ip.endswith(".255") or ip == "255.255.255.255":
            continue
        if ip not in seen_ips:
            seen_ips.add(ip)
            entries.append({"ip": ip, "mac": mac})
    return entries


def _parse_hhmm(hhmm: str, default_mins: int) -> int:
    try:
        parts = str(hhmm).strip().split(":")
        h = int(parts[0])
        m = int(parts[1])
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h * 60 + m
    except Exception:
        pass
    return default_mins


def is_in_quiet_hours(local_hhmm: str, quiet_start: str, quiet_end: str) -> bool:
    """Return True if local_hhmm falls inside [quiet_start, quiet_end), handling midnight wrap."""
    now_m = _parse_hhmm(local_hhmm, -1)
    start_m = _parse_hhmm(quiet_start, 22 * 60 + 30)
    end_m = _parse_hhmm(quiet_end, 8 * 60)
    if now_m < 0 or start_m == end_m:
        return False
    if start_m < end_m:
        return start_m <= now_m < end_m
    return now_m >= start_m or now_m < end_m


def _sanitize_rule(raw: dict, idx: int) -> dict:
    rule_id = str(raw.get("id") or f"rule_{idx + 1}").strip()
    timeout_val = raw.get("away_timeout_sec", 900)
    try:
        timeout_sec = max(60, min(7200, int(timeout_val)))
    except (TypeError, ValueError):
        timeout_sec = 900
    return {
        "id": rule_id,
        "name": str(raw.get("name") or f"Phone {idx + 1}").strip()[:40],
        "unit_id": str(raw.get("unit_id") or "").strip(),
        "ip": str(raw.get("ip") or "").strip(),
        "mac": normalize_mac(str(raw.get("mac") or "")),
        "hostname": str(raw.get("hostname") or "").strip(),
        "enabled": bool(raw.get("enabled", True)),
        "auto_on": bool(raw.get("auto_on", True)),
        "auto_off": bool(raw.get("auto_off", True)),
        "only_if_auto_owned": bool(raw.get("only_if_auto_owned", False)),
        "away_timeout_sec": timeout_sec,
    }


def _run_quiet_cmd(cmd: List[str], timeout: float = 2.0) -> str:
    kwargs: Dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.DEVNULL,
        "text": True,
        "timeout": timeout,
    }
    if platform.system() == "Windows":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    try:
        res = subprocess.run(cmd, **kwargs)
        return res.stdout or ""
    except Exception:
        return ""


def _ping_once(ip: str, timeout_ms: int = 500) -> bool:
    if not ip:
        return False
    if platform.system() == "Windows":
        cmd = ["ping", "-n", "1", "-w", str(timeout_ms), ip]
    else:
        sec = max(1, int(round(timeout_ms / 1000.0)))
        cmd = ["ping", "-c", "1", "-W", str(sec), ip]
    kwargs: Dict[str, Any] = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "timeout": max(1.5, timeout_ms / 1000.0 + 1.0),
    }
    if platform.system() == "Windows":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    try:
        res = subprocess.run(cmd, **kwargs)
        return res.returncode == 0
    except Exception:
        return False


def _tcp_probe(ip: str, ports=(62078, 5353, 80, 443), timeout: float = 0.5) -> bool:
    """Probe common phone ports; ECONNREFUSED proves the phone's IP stack replied."""
    if not ip:
        return False
    for port in ports:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect((ip, port))
            return True
        except ConnectionRefusedError:
            return True
        except OSError as exc:
            if getattr(exc, "errno", None) in (111, 61, 10061, 104, 10054):
                return True
        finally:
            try:
                sock.close()
            except Exception:
                pass
    return False


class PresenceManager:
    """Edge-triggered Wi-Fi presence automation manager with Quiet Hours sleep protection."""

    def __init__(self, config_path: str, device_manager: Any = None):
        self.config_path = config_path
        self.device_manager = device_manager
        self._lock = threading.RLock()
        self._config: dict = dict(DEFAULT_PRESENCE_CONFIG)
        self._config["rules"] = []
        self._runtime: Dict[str, dict] = {}
        self.load_config()

    def _ensure_runtime(self, rule_id: str) -> dict:
        if rule_id not in self._runtime:
            self._runtime[rule_id] = {
                "state": "unknown",
                "last_seen": 0.0,
                "auto_owned": False,
                "last_action": "",
                "resolved_ip": "",
            }
        return self._runtime[rule_id]

    def load_config(self):
        with self._lock:
            cfg = dict(DEFAULT_PRESENCE_CONFIG)
            cfg["rules"] = []
            if os.path.exists(self.config_path):
                try:
                    with open(self.config_path, "r", encoding="utf-8") as f:
                        raw = json.load(f)
                    p = raw.get("presence") if isinstance(raw, dict) else None
                    if isinstance(p, dict):
                        cfg["enabled"] = bool(p.get("enabled", False))
                        cfg["quiet_enabled"] = bool(p.get("quiet_enabled", True))
                        cfg["quiet_start"] = str(p.get("quiet_start") or "22:30")
                        cfg["quiet_end"] = str(p.get("quiet_end") or "08:00")
                        try:
                            cfg["tz_offset_hours"] = float(p.get("tz_offset_hours", 8))
                        except (TypeError, ValueError):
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
        with self._lock:
            existing = {}
            if os.path.exists(self.config_path):
                try:
                    with open(self.config_path, "r", encoding="utf-8") as f:
                        loaded = json.load(f)
                        if isinstance(loaded, dict):
                            existing = loaded
                except Exception:
                    pass
            existing["presence"] = self._config
            with open(self.config_path, "w", encoding="utf-8") as f:
                json.dump(existing, f, indent=2)

    def lookup_arp_table(self) -> List[Dict[str, str]]:
        if platform.system() == "Linux":
            out = _run_quiet_cmd(["ip", "neigh"])
            if not out:
                out = _run_quiet_cmd(["arp", "-a"])
        else:
            out = _run_quiet_cmd(["arp", "-a"])
        return parse_arp_output(out)

    def lookup_mac_for_ip(self, ip: str) -> str:
        if not ip or ip in ("127.0.0.1", "::1"):
            return ""
        for entry in self.lookup_arp_table():
            if entry["ip"] == ip:
                return entry["mac"]
        _ping_once(ip, timeout_ms=400)
        for entry in self.lookup_arp_table():
            if entry["ip"] == ip:
                return entry["mac"]
        return ""

    def whoami(self, client_ip: str) -> dict:
        ip = (client_ip or "").strip()
        mac = self.lookup_mac_for_ip(ip)
        hostname = ""
        if ip and ip not in ("127.0.0.1", "::1"):
            try:
                host, _, _ = socket.gethostbyaddr(ip)
                if host and host != ip:
                    hostname = host
            except Exception:
                pass
        return {
            "ip": ip,
            "mac": mac,
            "hostname": hostname,
            "arp_supported": True,
        }

    def scan_lan_devices(self) -> List[Dict[str, str]]:
        entries = self.lookup_arp_table()
        results = []
        for entry in entries:
            hostname = ""
            try:
                host, _, _ = socket.gethostbyaddr(entry["ip"])
                if host and host != entry["ip"]:
                    hostname = host
            except Exception:
                pass
            results.append({
                "ip": entry["ip"],
                "mac": entry["mac"],
                "hostname": hostname,
            })
        return results

    def probe_rule(self, rule: dict, arp_map: Optional[Dict[str, str]] = None) -> bool:
        target_ip = rule.get("ip", "")
        mac = rule.get("mac", "")
        hostname = rule.get("hostname", "")

        if mac and arp_map and mac in arp_map:
            target_ip = arp_map[mac]
            self._ensure_runtime(rule["id"])["resolved_ip"] = target_ip

        if target_ip and (_tcp_probe(target_ip) or _ping_once(target_ip, timeout_ms=450)):
            self._ensure_runtime(rule["id"])["resolved_ip"] = target_ip
            return True

        if hostname:
            try:
                resolved = socket.gethostbyname(hostname)
                if resolved and (_tcp_probe(resolved) or _ping_once(resolved, timeout_ms=450)):
                    self._ensure_runtime(rule["id"])["resolved_ip"] = resolved
                    return True
            except Exception:
                pass
        return False

    def evaluate_rule(
        self,
        rule: dict,
        is_present: bool,
        now: float,
        local_hhmm: str,
        clock_synced: bool = True,
    ) -> Optional[str]:
        """Evaluate rise/fall transition for a single rule. Returns 'on', 'off', or None."""
        rt = self._ensure_runtime(rule["id"])
        state = rt["state"]

        # Boot initialization: establish baseline without sending AC commands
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

        # Phone not detected this cycle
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

    def _get_local_hhmm(self) -> str:
        return datetime.datetime.now().strftime("%H:%M")

    def poll_once(self):
        with self._lock:
            if not self._config.get("enabled"):
                return
            rules = [dict(r) for r in self._config.get("rules", []) if r.get("enabled")]

        if not rules:
            return

        arp_map: Dict[str, str] = {}
        if any(r.get("mac") for r in rules):
            for entry in self.lookup_arp_table():
                arp_map[entry["mac"]] = entry["ip"]

        now = time.time()
        local_hhmm = self._get_local_hhmm()

        for rule in rules:
            present = self.probe_rule(rule, arp_map=arp_map)
            with self._lock:
                action = self.evaluate_rule(rule, present, now, local_hhmm, clock_synced=True)
                rt = self._ensure_runtime(rule["id"])

            if not action or not self.device_manager:
                continue

            ctrl = self.device_manager.get_device(rule.get("unit_id", ""))
            if not ctrl or not ctrl.is_configured:
                continue

            cached = ctrl.get_cached_state()
            desired_power = action == "on"
            if cached and cached.get("power") == desired_power:
                with self._lock:
                    rt["auto_owned"] = desired_power
                    rt["last_action"] = f"Already {'ON' if desired_power else 'OFF'}"
                continue

            try:
                res = ctrl.update_settings(power=desired_power)
                ok = isinstance(res, dict) and (res.get("power") == desired_power or res.get("ret") == "OK")
                with self._lock:
                    if ok:
                        rt["auto_owned"] = desired_power
                        rt["last_action"] = f"Auto {'ON' if desired_power else 'OFF'} at {local_hhmm}"
                    else:
                        rt["last_action"] = f"AC cmd failed ({action})"
            except Exception as exc:
                with self._lock:
                    rt["last_action"] = f"Error: {exc}"

    def notify_manual_power(self, unit_id: str):
        with self._lock:
            for r in self._config.get("rules", []):
                if r.get("unit_id") == unit_id:
                    rt = self._ensure_runtime(r["id"])
                    rt["auto_owned"] = False
                    rt["last_action"] = "Manual override"

    def update_config(self, payload: dict) -> dict:
        with self._lock:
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
                except (TypeError, ValueError):
                    pass
            if "rules" in payload and isinstance(payload["rules"], list):
                new_rules = [
                    _sanitize_rule(r, i)
                    for i, r in enumerate(payload["rules"])
                    if isinstance(r, dict)
                ]
                self._config["rules"] = new_rules
                valid_ids = {r["id"] for r in new_rules}
                for rid in list(self._runtime.keys()):
                    if rid not in valid_ids:
                        del self._runtime[rid]
                for r in new_rules:
                    self._ensure_runtime(r["id"])

            self.save_config()
            return self.get_status()

    def toggle(self, enabled: Optional[bool] = None, rule_id: Optional[str] = None) -> dict:
        with self._lock:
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

    def get_status(self) -> dict:
        with self._lock:
            now = time.time()
            rules_out = []
            for r in self._config.get("rules", []):
                rt = self._ensure_runtime(r["id"])
                last_seen = rt.get("last_seen", 0.0)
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
                "clock_synced": True,
                "local_time": self._get_local_hhmm(),
                "arp_supported": True,
                "rules": rules_out,
            }
