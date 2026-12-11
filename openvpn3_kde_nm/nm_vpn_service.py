"""NetworkManager VPN Service Plugin (`org.freedesktop.NetworkManager.openvpn`) backed by OpenVPN 3."""

import argparse
import datetime
import json
import os
import pwd
import re
import signal
import socket
import struct
import subprocess
import sys
import traceback
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import dbus
from dbus.mainloop.glib import DBusGMainLoop
import gi
import openvpn3
from openvpn3.constants import StatusMajor, StatusMinor

gi.require_version("NM", "1.0")
from gi.repository import Gio, GLib, NM  # noqa: E402

from openvpn3_kde_nm.config_sync import (  # noqa: E402
    DEFAULT_VPN_TIMEOUT,
    claim_webauth_url,
    ensure_openvpn3_config,
    open_user_dbus_system_bus,
)
from openvpn3_kde_nm.ovpn_parser import reconstruct_ovpn_from_nm_vpn_data  # noqa: E402


LOG_FILE = Path("/tmp/openvpn3-kde-nm.log")
ROOT_LOG_FILE = Path("/run/nm-openvpn3-service.log")
PLUGIN_TIMEOUT_GRACE_SECS = 15
QUIT_TIMER_SECS = 180

VPN_PLUGIN_INTROSPECTION_XML = """
<node>
  <interface name="org.freedesktop.NetworkManager.VPN.Plugin">
    <method name="Connect">
      <arg name="connection" type="a{sa{sv}}" direction="in"/>
    </method>
    <method name="ConnectInteractive">
      <arg name="connection" type="a{sa{sv}}" direction="in"/>
      <arg name="details" type="a{sv}" direction="in"/>
    </method>
    <method name="NeedSecrets">
      <arg name="settings" type="a{sa{sv}}" direction="in"/>
      <arg name="setting_name" type="s" direction="out"/>
    </method>
    <method name="NewSecrets">
      <arg name="connection" type="a{sa{sv}}" direction="in"/>
    </method>
    <method name="Disconnect"/>
    <method name="SetConfig">
      <arg name="config" type="a{sv}" direction="in"/>
    </method>
    <method name="SetIp4Config">
      <arg name="config" type="a{sv}" direction="in"/>
    </method>
    <method name="SetIp6Config">
      <arg name="config" type="a{sv}" direction="in"/>
    </method>
    <method name="SetFailure">
      <arg name="reason" type="s" direction="in"/>
    </method>
    <property name="State" type="u" access="read"/>
    <signal name="StateChanged">
      <arg name="state" type="u"/>
    </signal>
    <signal name="SecretsRequired">
      <arg name="message" type="s"/>
      <arg name="secrets" type="as"/>
    </signal>
    <signal name="Config">
      <arg name="config" type="a{sv}"/>
    </signal>
    <signal name="Ip4Config">
      <arg name="ip4config" type="a{sv}"/>
    </signal>
    <signal name="Ip6Config">
      <arg name="ip6config" type="a{sv}"/>
    </signal>
    <signal name="LoginBanner">
      <arg name="banner" type="s"/>
    </signal>
    <signal name="Failure">
      <arg name="reason" type="u"/>
    </signal>
  </interface>
</node>
"""


def _variant_dict_to_map(variant: GLib.Variant) -> Dict[str, GLib.Variant]:
    """Convert a GLib.Variant('a{sv}') into a dict preserving each value's GLib.Variant type."""
    out: Dict[str, GLib.Variant] = {}
    for i in range(variant.n_children()):
        entry = variant.get_child_value(i)
        key = entry.get_child_value(0).get_string()
        out[key] = entry.get_child_value(1).get_variant()
    return out


def log_msg(msg: str) -> None:
    """Append a timestamped log entry to log file and stderr."""
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    line = f"[{ts}] [nm-openvpn3-service] {msg}\n"
    sys.stderr.write(line)
    sys.stderr.flush()
    target_log = ROOT_LOG_FILE if os.getuid() == 0 else LOG_FILE
    try:
        with target_log.open("a", encoding="utf-8") as f:
            f.write(line)
        if os.getuid() == 0:
            os.chmod(target_log, 0o644)
    except Exception:
        pass


def ip_to_u32(ip_str: str) -> int:
    """Convert IPv4 string to NetworkManager uint32 (in_addr_t in host uint32)."""
    return struct.unpack("=I", socket.inet_aton(ip_str))[0]


def resolve_host_ipv4(host: str) -> Optional[str]:
    """Resolve a hostname or IP string to an IPv4 address string."""
    try:
        socket.inet_aton(host)
        return host
    except OSError:
        try:
            infos = socket.getaddrinfo(host, None, socket.AF_INET)
            if infos:
                return str(infos[0][4][0])
        except Exception:
            pass
    return None


def get_tun_network_details(dev_name: str) -> Dict[str, object]:
    """Read IPv4 address, prefix, MTU, internal gateway, and DNS from a live tun interface."""
    details: Dict[str, object] = {
        "address": None,
        "prefix": 24,
        "mtu": 1500,
        "internal_gateway": None,
        "dns": [],
        "domains": [],
    }

    # 1. ip -j addr show dev <dev_name>
    try:
        proc = subprocess.run(
            ["ip", "-j", "addr", "show", "dev", dev_name],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            data = json.loads(proc.stdout)
            if data:
                iface = data[0]
                details["mtu"] = int(iface.get("mtu", 1500))
                for addr in iface.get("addr_info", []):
                    if addr.get("family") == "inet" and addr.get("local"):
                        details["address"] = str(addr["local"])
                        details["prefix"] = int(addr.get("prefixlen", 24))
                        break
    except Exception as exc:
        log_msg(f"Error reading ip addr for {dev_name}: {exc}")

    # 2. ip -j route show dev <dev_name>
    try:
        proc = subprocess.run(
            ["ip", "-j", "route", "show", "dev", dev_name],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            routes = json.loads(proc.stdout)
            for r in routes:
                gw = r.get("gateway")
                if gw and resolve_host_ipv4(str(gw)):
                    details["internal_gateway"] = str(gw)
                    break
    except Exception as exc:
        log_msg(f"Error reading ip route for {dev_name}: {exc}")

    # 3. resolvectl dns <dev_name>
    try:
        proc = subprocess.run(
            ["resolvectl", "dns", dev_name],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if proc.returncode == 0 and ":" in proc.stdout:
            rhs = proc.stdout.split(":", 1)[1].strip()
            dns_list = []
            for tok in rhs.split():
                if resolve_host_ipv4(tok):
                    dns_list.append(tok)
            details["dns"] = dns_list
    except Exception:
        pass

    return details


def _open_user_session_bus(target_uid: int = 1000) -> dbus.bus.BusConnection:
    """Connect to the desktop user's session D-Bus (/run/user/<uid>/bus)."""
    pw = pwd.getpwuid(target_uid)
    dbus_addr = f"unix:path=/run/user/{target_uid}/bus"
    if os.getuid() == 0 and target_uid != 0:
        orig_euid = os.geteuid()
        orig_egid = os.getegid()
        try:
            os.setegid(pw.pw_gid)
            os.seteuid(pw.pw_uid)
            return dbus.bus.BusConnection(dbus_addr)
        finally:
            os.seteuid(orig_euid)
            os.setegid(orig_egid)
    return dbus.bus.BusConnection(dbus_addr)


def open_user_browser(url: str, target_uid: int = 1000) -> None:
    """
    Open a WebAuth URL in the desktop user's browser and send a KDE notification.
    Uses the user's session D-Bus and systemd --user / xdg-desktop-portal so that
    the browser runs outside NetworkManager.service's ProtectHome=read-only sandbox.
    """
    if not claim_webauth_url(url, target_uid=target_uid):
        log_msg(f"WebAuth URL already claimed by user sync daemon; skipping duplicate open: {url}")
        return

    log_msg(f"WebAuth required! Opening URL for UID {target_uid}: {url}")
    try:
        pw = pwd.getpwuid(target_uid)
        runtime_dir = f"/run/user/{target_uid}"
        dbus_addr = f"unix:path={runtime_dir}/bus"

        # 1. Send KDE notification directly via user's session D-Bus
        sbus = None
        try:
            sbus = _open_user_session_bus(target_uid)
            notif_obj = sbus.get_object(
                "org.freedesktop.Notifications", "/org/freedesktop/Notifications"
            )
            notify = notif_obj.get_dbus_method("Notify", "org.freedesktop.Notifications")
            notify(
                "OpenVPN 3 (KDE Connection Manager)",
                0,
                "network-vpn",
                "OpenVPN 3 Web Authentication Required",
                f"Opening browser to complete authentication:\n{url}",
                [],
                {},
                8000,
            )
        except Exception as n_exc:
            log_msg(f"Session D-Bus notification note: {n_exc}")

        # 2. Launch browser via systemd --user (escapes NetworkManager's ProtectHome=read-only namespace)
        env = {
            "HOME": pw.pw_dir,
            "USER": pw.pw_name,
            "LOGNAME": pw.pw_name,
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "DISPLAY": os.environ.get("DISPLAY", ":0"),
            "XDG_RUNTIME_DIR": runtime_dir,
            "DBUS_SESSION_BUS_ADDRESS": dbus_addr,
        }
        xauth = Path(pw.pw_dir) / ".Xauthority"
        if xauth.is_file():
            env["XAUTHORITY"] = str(xauth)

        run_kwargs = {}
        if os.getuid() == 0 and target_uid != 0:
            run_kwargs["user"] = pw.pw_uid
            run_kwargs["group"] = pw.pw_gid

        proc = subprocess.run(
            ["systemd-run", "--user", "--collect", "-p", "KillMode=process", "xdg-open", url],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
            **run_kwargs,
        )
        if proc.returncode == 0:
            log_msg(f"Launched WebAuth browser via systemd --user: {proc.stderr.strip()}")
            return

        log_msg(f"systemd-run --user returned {proc.returncode} ({proc.stderr.strip()}); trying portal OpenURI")
        if sbus is None:
            sbus = _open_user_session_bus(target_uid)
        portal_obj = sbus.get_object(
            "org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop"
        )
        open_uri = portal_obj.get_dbus_method("OpenURI", "org.freedesktop.portal.OpenURI")
        open_uri("", url, dbus.Dictionary({}, signature="sv"))
        log_msg("Launched WebAuth browser via org.freedesktop.portal.OpenURI")
    except Exception as exc:
        log_msg(f"Failed to launch browser for WebAuth: {exc}")


class OpenVpn3NmPlugin:
    """
    NetworkManager VPN Service Plugin bridging KDE Connection Manager to OpenVPN 3.

    Implemented directly over Gio.DBus instead of subclassing NM.VpnServicePlugin so
    libnm's hardcoded 60-second connect_timer does not abort interactive WebAuth logins.
    """

    def __init__(
        self,
        service_name: str,
        watch_peer: bool = True,
        target_uid: int = 1000,
        on_quit: Optional[Callable[[], None]] = None,
    ):
        self.service_name = service_name
        self.watch_peer = watch_peer
        self.target_uid = target_uid
        self._on_quit = on_quit

        self._dbus_conn: Optional[Gio.DBusConnection] = None
        self._reg_id: int = 0
        self._state: NM.VpnServiceState = NM.VpnServiceState.INIT
        self._peer_watch_id: int = 0
        self._connect_timer_id: Optional[int] = None
        self._connect_timeout_secs: int = DEFAULT_VPN_TIMEOUT + PLUGIN_TIMEOUT_GRACE_SECS
        self._quit_timer_id: Optional[int] = None
        self._quit_emitted: bool = False

        self._got_config: bool = False
        self._has_ip4: bool = False
        self._got_ip4: bool = False
        self._has_ip6: bool = False
        self._got_ip6: bool = False
        self._cached_config: Dict[str, GLib.Variant] = {}

        self._user_bus: Optional[dbus.SystemBus] = None
        self._sessmgr: Optional[openvpn3.SessionManager] = None
        self._cfgmgr: Optional[openvpn3.ConfigurationManager] = None
        self._session: Optional[openvpn3.Session] = None
        self._session_path: Optional[str] = None
        self._profile_name: Optional[str] = None
        self._vpn_data: Dict[str, str] = {}
        self._connected_reported = False
        self._disconnecting = False
        self._poll_timer_id: Optional[int] = None

    def init(self, bus: Optional[Gio.DBusConnection] = None) -> None:
        """Export the VPN.Plugin D-Bus object and claim self.service_name."""
        self._dbus_conn = bus if bus is not None else Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        node_info = Gio.DBusNodeInfo.new_for_xml(VPN_PLUGIN_INTROSPECTION_XML)
        iface_info = node_info.lookup_interface(NM.VPN_DBUS_PLUGIN_INTERFACE)
        if iface_info is None:
            raise RuntimeError(f"Missing introspection interface {NM.VPN_DBUS_PLUGIN_INTERFACE}")

        self._reg_id = self._dbus_conn.register_object(
            NM.VPN_DBUS_PLUGIN_PATH,
            iface_info,
            self._on_method_call,
            self._on_get_property,
            None,
        )
        if self._reg_id == 0:
            raise RuntimeError(f"Failed to register D-Bus object at {NM.VPN_DBUS_PLUGIN_PATH}")

        self._state = NM.VpnServiceState.INIT

        ret = self._dbus_conn.call_sync(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "RequestName",
            GLib.Variant("(su)", (self.service_name, 0)),
            GLib.VariantType("(u)"),
            Gio.DBusCallFlags.NONE,
            -1,
            None,
        )
        reply_code = ret.unpack()[0]
        if reply_code not in (1, 4):  # PRIMARY_OWNER or ALREADY_OWNER
            raise RuntimeError(
                f"Failed to acquire D-Bus service name '{self.service_name}' (reply={reply_code})"
            )

    @staticmethod
    def _resolve_connect_timeout(vpn_timeout: int) -> int:
        base = vpn_timeout if vpn_timeout > 0 else DEFAULT_VPN_TIMEOUT
        return base + PLUGIN_TIMEOUT_GRACE_SECS

    def _start_connect_timer(self, timeout_secs: int) -> None:
        self._stop_connect_timer()
        self._connect_timeout_secs = timeout_secs
        self._connect_timer_id = GLib.timeout_add_seconds(
            timeout_secs, self._on_connect_timer_expired
        )

    def _stop_connect_timer(self) -> None:
        if self._connect_timer_id is not None:
            GLib.source_remove(self._connect_timer_id)
            self._connect_timer_id = None

    def _on_connect_timer_expired(self) -> bool:
        self._connect_timer_id = None
        log_msg(
            f"Plugin connect timer expired after {self._connect_timeout_secs}s "
            f"for '{self._profile_name}'; disconnecting"
        )
        self._disconnect_internal(emit_failure_if_starting=True)
        return False

    def _schedule_quit_timer(self) -> None:
        self._stop_quit_timer()
        self._quit_timer_id = GLib.timeout_add_seconds(QUIT_TIMER_SECS, self._on_quit_timer_expired)

    def _stop_quit_timer(self) -> None:
        if self._quit_timer_id is not None:
            GLib.source_remove(self._quit_timer_id)
            self._quit_timer_id = None

    def _on_quit_timer_expired(self) -> bool:
        self._quit_timer_id = None
        self._emit_quit()
        return False

    def _emit_quit(self) -> bool:
        if not self._quit_emitted:
            self._quit_emitted = True
            if self._on_quit is not None:
                self._on_quit()
        return False

    def _unwatch_peer(self) -> None:
        if self._peer_watch_id and self._dbus_conn is not None:
            self._dbus_conn.signal_unsubscribe(self._peer_watch_id)
            self._peer_watch_id = 0

    def _watch_peer_owner(self, sender: Optional[str]) -> None:
        self._unwatch_peer()
        if not sender or self._dbus_conn is None:
            return
        self._peer_watch_id = self._dbus_conn.signal_subscribe(
            "org.freedesktop.DBus",
            "org.freedesktop.DBus",
            "NameOwnerChanged",
            "/org/freedesktop/DBus",
            sender,
            Gio.DBusSignalFlags.NONE,
            self._on_peer_name_owner_changed,
            None,
        )

    def _on_peer_name_owner_changed(
        self,
        _conn: Gio.DBusConnection,
        _sender: str,
        _obj_path: str,
        _iface: str,
        _signal_name: str,
        parameters: GLib.Variant,
        _user_data: Any,
    ) -> None:
        _name, _old_owner, new_owner = parameters.unpack()
        if not new_owner:
            log_msg("D-Bus caller vanished; disconnecting VPN plugin")
            self._disconnect_internal(emit_failure_if_starting=False)

    def _emit_dbus_signal(self, signal_name: str, parameters: GLib.Variant) -> None:
        if self._dbus_conn is None:
            return
        self._dbus_conn.emit_signal(
            None,
            NM.VPN_DBUS_PLUGIN_PATH,
            NM.VPN_DBUS_PLUGIN_INTERFACE,
            signal_name,
            parameters,
        )

    def _set_state(self, state: NM.VpnServiceState) -> None:
        if self._state == state:
            return
        self._state = state
        self._emit_dbus_signal("StateChanged", GLib.Variant("(u)", (int(state),)))
        if self._dbus_conn is not None:
            self._dbus_conn.emit_signal(
                None,
                NM.VPN_DBUS_PLUGIN_PATH,
                "org.freedesktop.DBus.Properties",
                "PropertiesChanged",
                GLib.Variant(
                    "(sa{sv}as)",
                    (
                        NM.VPN_DBUS_PLUGIN_INTERFACE,
                        {"State": GLib.Variant("u", int(state))},
                        [],
                    ),
                ),
            )

        if state == NM.VpnServiceState.STARTING:
            self._stop_quit_timer()
        elif state == NM.VpnServiceState.STARTED:
            self._stop_connect_timer()
            self._stop_quit_timer()
        elif state == NM.VpnServiceState.STOPPED:
            self._stop_connect_timer()
            self._unwatch_peer()
            if self.watch_peer:
                GLib.idle_add(self._emit_quit)
            else:
                self._schedule_quit_timer()
        else:
            self._stop_connect_timer()
            self._stop_quit_timer()

    def _on_get_property(
        self,
        _conn: Gio.DBusConnection,
        _sender: str,
        _obj_path: str,
        _iface: str,
        property_name: str,
    ) -> Optional[GLib.Variant]:
        if property_name == "State":
            return GLib.Variant("u", int(self._state))
        return None

    def _on_method_call(
        self,
        _conn: Gio.DBusConnection,
        sender: Optional[str],
        _obj_path: str,
        _iface: str,
        method_name: str,
        parameters: GLib.Variant,
        invocation: Gio.DBusMethodInvocation,
    ) -> None:
        try:
            if method_name == "NeedSecrets":
                invocation.return_value(GLib.Variant("(s)", ("",)))
                return

            if method_name in ("Connect", "ConnectInteractive"):
                if self._state not in (NM.VpnServiceState.INIT, NM.VpnServiceState.STOPPED):
                    invocation.return_dbus_error(
                        "org.freedesktop.NetworkManager.VPN.Error.WrongState",
                        f"Could not start connection: wrong plugin state {int(self._state)}",
                    )
                    return

                conn_dict = parameters.get_child_value(0).unpack()
                conn_setting = conn_dict.get("connection", {})
                conn_id = str(conn_setting.get("id", ""))
                vpn_setting = conn_dict.get("vpn", {})
                raw_data = vpn_setting.get("data") or {}
                vpn_data = {str(k): str(v) for k, v in raw_data.items() if v is not None}
                vpn_timeout = int(vpn_setting.get("timeout", 0) or 0)

                self._got_config = False
                self._has_ip4 = False
                self._got_ip4 = False
                self._has_ip6 = False
                self._got_ip6 = False
                self._cached_config = {}

                if self.watch_peer:
                    self._watch_peer_owner(sender)

                ok = self._initiate_connection(conn_id, vpn_data, vpn_timeout)
                if not ok:
                    invocation.return_dbus_error(
                        "org.freedesktop.NetworkManager.VPN.Error.LaunchFailed",
                        f"Failed to initiate OpenVPN 3 connection '{conn_id}'",
                    )
                    self._set_state(NM.VpnServiceState.STOPPED)
                    return

                self._set_state(NM.VpnServiceState.STARTING)
                invocation.return_value(None)
                self._start_connect_timer(self._resolve_connect_timeout(vpn_timeout))
                return

            if method_name == "NewSecrets":
                invocation.return_dbus_error(
                    "org.freedesktop.NetworkManager.VPN.Error.InteractiveNotSupported",
                    "Plugin does not use NetworkManager interactive secrets",
                )
                return

            if method_name == "Disconnect":
                if self._state == NM.VpnServiceState.STOPPING:
                    invocation.return_dbus_error(
                        "org.freedesktop.NetworkManager.VPN.Error.StoppingInProgress",
                        "Could not process the request because the VPN connection is already being stopped.",
                    )
                    return
                if self._state == NM.VpnServiceState.STOPPED:
                    invocation.return_dbus_error(
                        "org.freedesktop.NetworkManager.VPN.Error.AlreadyStopped",
                        "Could not process the request because no VPN connection was active.",
                    )
                    return
                self._disconnect_internal(emit_failure_if_starting=False)
                invocation.return_value(None)
                return

            if method_name == "SetConfig":
                self.set_config(_variant_dict_to_map(parameters.get_child_value(0)))
                invocation.return_value(None)
                return

            if method_name == "SetIp4Config":
                self.set_ip4_config(_variant_dict_to_map(parameters.get_child_value(0)))
                invocation.return_value(None)
                return

            if method_name == "SetIp6Config":
                self.set_ip6_config(_variant_dict_to_map(parameters.get_child_value(0)))
                invocation.return_value(None)
                return

            if method_name == "SetFailure":
                self.failure(NM.VpnPluginFailure.BAD_IP_CONFIG)
                invocation.return_value(None)
                return

            invocation.return_dbus_error(
                "org.freedesktop.DBus.Error.UnknownMethod",
                f"Unknown method: {method_name}",
            )
        except Exception as exc:
            log_msg(f"Unhandled error in D-Bus method {method_name}: {exc}\n{traceback.format_exc()}")
            invocation.return_dbus_error(
                "org.freedesktop.NetworkManager.VPN.Error.General",
                str(exc),
            )

    def _maybe_mark_started(self) -> None:
        if self._has_ip4 == self._got_ip4 and self._has_ip6 == self._got_ip6:
            self._set_state(NM.VpnServiceState.STARTED)

    def set_config(self, config: Dict[str, GLib.Variant] | GLib.Variant) -> None:
        """Emit generic VPN configuration and cache fields copied into IPv4 config."""
        cfg_map = _variant_dict_to_map(config) if isinstance(config, GLib.Variant) else dict(config)
        self._got_config = True

        if NM.VPN_PLUGIN_CONFIG_HAS_IP4 in cfg_map:
            self._has_ip4 = bool(cfg_map[NM.VPN_PLUGIN_CONFIG_HAS_IP4].get_boolean())
        if NM.VPN_PLUGIN_CONFIG_HAS_IP6 in cfg_map:
            self._has_ip6 = bool(cfg_map[NM.VPN_PLUGIN_CONFIG_HAS_IP6].get_boolean())

        for key in (
            NM.VPN_PLUGIN_CONFIG_BANNER,
            NM.VPN_PLUGIN_CONFIG_TUNDEV,
            NM.VPN_PLUGIN_CONFIG_EXT_GATEWAY,
            NM.VPN_PLUGIN_CONFIG_MTU,
        ):
            if key in cfg_map:
                self._cached_config[key] = cfg_map[key]

        self._emit_dbus_signal("Config", GLib.Variant("(a{sv})", (cfg_map,)))
        self._maybe_mark_started()

    def set_ip4_config(self, ip4_config: Dict[str, GLib.Variant] | GLib.Variant) -> None:
        """Emit IPv4 VPN configuration (merging cached generic fields) and mark STARTED."""
        ip4_map = (
            _variant_dict_to_map(ip4_config)
            if isinstance(ip4_config, GLib.Variant)
            else dict(ip4_config)
        )
        self._got_ip4 = True
        if not self._got_config:
            self._has_ip4 = True

        combined = dict(ip4_map)
        for key, val in self._cached_config.items():
            combined.setdefault(key, val)

        self._emit_dbus_signal("Ip4Config", GLib.Variant("(a{sv})", (combined,)))
        self._maybe_mark_started()

    def set_ip6_config(self, ip6_config: Dict[str, GLib.Variant] | GLib.Variant) -> None:
        """Emit IPv6 VPN configuration and mark STARTED when all expected configs arrive."""
        ip6_map = (
            _variant_dict_to_map(ip6_config)
            if isinstance(ip6_config, GLib.Variant)
            else dict(ip6_config)
        )
        self._got_ip6 = True
        self._emit_dbus_signal("Ip6Config", GLib.Variant("(a{sv})", (ip6_map,)))
        self._maybe_mark_started()

    def failure(self, reason: NM.VpnPluginFailure) -> None:
        """Emit Failure signal and disconnect the active VPN session."""
        self._emit_dbus_signal("Failure", GLib.Variant("(u)", (int(reason),)))
        self._disconnect_internal(emit_failure_if_starting=False)

    def disconnect(self) -> None:
        """Disconnect internally when the OpenVPN 3 session ends."""
        self._disconnect_internal(emit_failure_if_starting=True)

    def _disconnect_internal(self, emit_failure_if_starting: bool) -> None:
        self._stop_connect_timer()
        if self._state in (NM.VpnServiceState.STOPPING, NM.VpnServiceState.STOPPED):
            return
        if self._state == NM.VpnServiceState.INIT:
            self._set_state(NM.VpnServiceState.STOPPED)
            return
        if self._state == NM.VpnServiceState.STARTING and emit_failure_if_starting:
            self._emit_dbus_signal(
                "Failure", GLib.Variant("(u)", (int(NM.VpnPluginFailure.CONNECT_FAILED),))
            )

        self._set_state(NM.VpnServiceState.STOPPING)
        try:
            self.do_disconnect()
        finally:
            self._set_state(NM.VpnServiceState.STOPPED)

    def shutdown(self) -> None:
        """Stop all timers, disconnect any active session, and unregister from D-Bus."""
        self._stop_connect_timer()
        self._stop_quit_timer()
        self._stop_status_poll()

        if self._state in (NM.VpnServiceState.STARTING, NM.VpnServiceState.STARTED):
            self._disconnect_internal(emit_failure_if_starting=False)

        self._unwatch_peer()
        if self._dbus_conn is not None:
            if self._reg_id:
                self._dbus_conn.unregister_object(self._reg_id)
                self._reg_id = 0
            try:
                self._dbus_conn.flush_sync(None)
            except Exception:
                pass

    def _ensure_dbus(self) -> None:
        if self._user_bus is None:
            DBusGMainLoop(set_as_default=True)
            self._user_bus = open_user_dbus_system_bus(self.target_uid)
            self._sessmgr = openvpn3.SessionManager(self._user_bus)
            self._cfgmgr = openvpn3.ConfigurationManager(self._user_bus)

    def _initiate_connection(
        self, conn_id: str, vpn_data: Dict[str, str], vpn_timeout: int = 0
    ) -> bool:
        self._vpn_data = vpn_data
        self._profile_name = vpn_data.get("openvpn3-profile") or conn_id
        self._connected_reported = False
        self._disconnecting = False

        effective_timeout = self._resolve_connect_timeout(vpn_timeout)
        log_msg(
            f"Connect requested from KDE/NetworkManager for '{conn_id}' "
            f"(profile='{self._profile_name}', nm_timeout={vpn_timeout}s, "
            f"plugin_timeout={effective_timeout}s)"
        )
        GLib.idle_add(self._async_start_openvpn3, conn_id, vpn_data)
        return True

    def _find_existing_session(self, profile_name: str) -> Optional[openvpn3.Session]:
        """Find an already-running OpenVPN 3 session matching profile_name."""
        assert self._sessmgr is not None
        try:
            paths = self._sessmgr.LookupConfigName(profile_name)
            for p in paths:
                sess = self._sessmgr.Retrieve(p)
                st = sess.GetStatus()
                if st["major"] == StatusMajor.CONNECTION and st["minor"] in (
                    StatusMinor.CONN_CONNECTED,
                    StatusMinor.CONN_CONNECTING,
                    StatusMinor.CONN_RECONNECTING,
                ):
                    return sess
        except Exception as exc:
            log_msg(f"LookupConfigName('{profile_name}') note: {exc}")

        try:
            for sess in self._sessmgr.FetchAvailableSessions():
                cname = str(sess.GetProperty("config_name"))
                if cname == profile_name:
                    return sess
        except Exception as exc:
            log_msg(f"FetchAvailableSessions note: {exc}")

        return None

    def _async_start_openvpn3(self, conn_id: str, vpn_data: Dict[str, str]) -> bool:
        profile_name = self._profile_name or conn_id
        try:
            self._ensure_dbus()
            assert self._sessmgr is not None
            assert self._cfgmgr is not None

            # 1. Check if session is already running (e.g. started via `openvpn3 session-start`)
            existing_sess = self._find_existing_session(profile_name)
            if existing_sess is not None:
                self._session = existing_sess
                self._session_path = str(existing_sess.GetPath())
                log_msg(f"Attaching to existing OpenVPN 3 session {self._session_path} for '{profile_name}'")
                self._subscribe_session_callbacks(existing_sess)
                st = existing_sess.GetStatus()
                if st["major"] == StatusMajor.CONNECTION and st["minor"] == StatusMinor.CONN_CONNECTED:
                    GLib.timeout_add(100, self._report_connected_to_nm)
                    return False
                self._start_status_poll()
                return False

            # 2. Ensure configuration exists in OpenVPN 3
            cfg_paths = self._cfgmgr.LookupConfigName(profile_name)
            if not cfg_paths:
                log_msg(f"Config '{profile_name}' not found in openvpn3; reconstructing from NM settings")
                ovpn_text = reconstruct_ovpn_from_nm_vpn_data(conn_id, vpn_data, uid=self.target_uid)
                cfg_path = ensure_openvpn3_config(profile_name, ovpn_text, target_uid=self.target_uid)
                cfg = self._cfgmgr.Retrieve(cfg_path)
            else:
                cfg = self._cfgmgr.Retrieve(cfg_paths[0])
                try:
                    cfg.AccessGrant(0)
                    cfg.SetOwnershipTransfer(True)
                except Exception:
                    pass

            # 3. Create and start new OpenVPN 3 session
            log_msg(f"Creating new OpenVPN 3 tunnel for config '{profile_name}' ({cfg.GetPath()})")
            sess = self._sessmgr.NewTunnel(cfg)
            self._session = sess
            self._session_path = str(sess.GetPath())
            log_msg(f"Created OpenVPN 3 session: {self._session_path}")

            self._subscribe_session_callbacks(sess)
            sess.Ready()
            sess.Connect()
            log_msg(f"Called Connect() on session {self._session_path}")
            self._start_status_poll()

        except Exception as exc:
            log_msg(f"Error starting OpenVPN 3 session for '{profile_name}': {exc}\n{traceback.format_exc()}")
            self.failure(NM.VpnPluginFailure.CONNECT_FAILED)

        return False

    def _subscribe_session_callbacks(self, sess: openvpn3.Session) -> None:
        try:
            sess.StatusChangeCallback(self._on_status_change)
        except Exception as exc:
            log_msg(f"Note subscribing StatusChangeCallback: {exc}")
        try:
            sess.LogCallback(self._on_log)
        except Exception as exc:
            log_msg(f"Note subscribing LogCallback: {exc}")

    def _start_status_poll(self) -> None:
        if self._poll_timer_id is None:
            self._poll_timer_id = GLib.timeout_add(1000, self._poll_session_status)

    def _stop_status_poll(self) -> None:
        if self._poll_timer_id is not None:
            GLib.source_remove(self._poll_timer_id)
            self._poll_timer_id = None

    def _poll_session_status(self) -> bool:
        """Periodic check in case a D-Bus StatusChange signal was missed or session closed via CLI."""
        if self._disconnecting or self._session is None:
            self._poll_timer_id = None
            return False

        try:
            st = self._session.GetStatus()
            maj = st["major"]
            min_st = st["minor"]
            msg = st["message"]

            if maj == StatusMajor.CONNECTION and min_st == StatusMinor.CONN_CONNECTED:
                if not self._connected_reported:
                    self._report_connected_to_nm()
            elif (maj == StatusMajor.CONNECTION and min_st in (
                StatusMinor.CONN_DISCONNECTED,
                StatusMinor.CONN_FAILED,
                StatusMinor.CONN_AUTH_FAILED,
            )) or (maj == StatusMajor.SESSION and min_st == StatusMinor.PROC_STOPPED):
                log_msg(f"Session {self._session_path} ended ({maj.name}, {min_st.name}: {msg})")
                self._poll_timer_id = None
                self.disconnect()
                return False
        except Exception as exc:
            # Session object removed from D-Bus (e.g. `openvpn3 session-manage --disconnect` run in CLI)
            log_msg(f"Session {self._session_path} no longer present on D-Bus ({exc}); notifying NM")
            self._poll_timer_id = None
            self.disconnect()
            return False

        return True

    def _on_log(self, group: int, category: int, message: str) -> None:
        for line in message.splitlines():
            if line.strip():
                log_msg(f"[O3-LOG:{ self._profile_name }] {line.strip()}")

    def _on_status_change(self, major: int, minor: int, message: str) -> None:
        try:
            maj = StatusMajor(major)
            min_st = StatusMinor(minor)
        except Exception:
            log_msg(f"StatusChange raw ({major}, {minor}): {message}")
            return

        log_msg(f"StatusChange ({maj.name}, {min_st.name}): {message}")

        if maj == StatusMajor.SESSION and min_st == StatusMinor.SESS_AUTH_URL:
            open_user_browser(message, target_uid=self.target_uid)
            return

        if maj == StatusMajor.CONNECTION:
            if min_st == StatusMinor.CONN_CONNECTED:
                if not self._connected_reported:
                    GLib.timeout_add(250, self._report_connected_to_nm)
            elif min_st in (StatusMinor.CONN_AUTH_FAILED, StatusMinor.CONN_FAILED):
                self._stop_status_poll()
                self.failure(NM.VpnPluginFailure.CONNECT_FAILED)
            elif min_st == StatusMinor.CONN_DISCONNECTED:
                self._stop_status_poll()
                if not self._disconnecting:
                    self.disconnect()
        elif maj == StatusMajor.SESSION and min_st == StatusMinor.PROC_STOPPED:
            self._stop_status_poll()
            if not self._disconnecting:
                self.disconnect()

    def _report_connected_to_nm(self) -> bool:
        if self._connected_reported or self._session is None:
            return False

        try:
            dev_name = str(self._session.GetProperty("device_name"))
            if not dev_name:
                return True  # Wait until device_name is populated
        except Exception as exc:
            log_msg(f"Waiting for device_name property: {exc}")
            return True

        net_details = get_tun_network_details(dev_name)
        local_ip = net_details.get("address")
        if not local_ip:
            log_msg(f"Waiting for IPv4 address on {dev_name}...")
            return True

        # Determine external gateway IP
        ext_gw_ip = None
        try:
            conn_to = self._session.GetProperty("connected_to")
            if conn_to and len(conn_to) >= 2:
                ext_gw_ip = resolve_host_ipv4(str(conn_to[1]))
        except Exception:
            pass

        if not ext_gw_ip:
            remote_str = self._vpn_data.get("remote", "")
            first_remote = remote_str.split(",")[0].strip().split(":")[0] if remote_str else ""
            ext_gw_ip = resolve_host_ipv4(first_remote) or str(local_ip)

        prefix = int(net_details.get("prefix", 24))  # type: ignore
        mtu = int(net_details.get("mtu", 1500))  # type: ignore
        int_gw = net_details.get("internal_gateway")
        dns_list: List[str] = net_details.get("dns", [])  # type: ignore

        config_dict: Dict[str, GLib.Variant] = {
            NM.VPN_PLUGIN_CONFIG_TUNDEV: GLib.Variant("s", dev_name),
            NM.VPN_PLUGIN_CONFIG_EXT_GATEWAY: GLib.Variant("u", ip_to_u32(ext_gw_ip)),
            NM.VPN_PLUGIN_CONFIG_MTU: GLib.Variant("u", mtu),
            NM.VPN_PLUGIN_CONFIG_HAS_IP4: GLib.Variant("b", True),
            NM.VPN_PLUGIN_CONFIG_HAS_IP6: GLib.Variant("b", False),
            NM.VPN_PLUGIN_CAN_PERSIST: GLib.Variant("b", True),
        }

        ip4_dict: Dict[str, GLib.Variant] = {
            NM.VPN_PLUGIN_IP4_CONFIG_ADDRESS: GLib.Variant("u", ip_to_u32(str(local_ip))),
            NM.VPN_PLUGIN_IP4_CONFIG_PREFIX: GLib.Variant("u", prefix),
            NM.VPN_PLUGIN_IP4_CONFIG_PTP: GLib.Variant("u", ip_to_u32(str(int_gw or local_ip))),
            NM.VPN_PLUGIN_IP4_CONFIG_NEVER_DEFAULT: GLib.Variant("b", True),
            NM.VPN_PLUGIN_IP4_CONFIG_PRESERVE_ROUTES: GLib.Variant("b", True),
        }
        if int_gw:
            ip4_dict[NM.VPN_PLUGIN_IP4_CONFIG_INT_GATEWAY] = GLib.Variant("u", ip_to_u32(str(int_gw)))
        if dns_list:
            ip4_dict[NM.VPN_PLUGIN_IP4_CONFIG_DNS] = GLib.Variant(
                "au", [ip_to_u32(d) for d in dns_list]
            )

        log_msg(
            f"Reporting CONNECTED to NetworkManager: dev={dev_name}, ip={local_ip}/{prefix}, "
            f"ext_gw={ext_gw_ip}, int_gw={int_gw}, dns={dns_list}"
        )
        self._connected_reported = True
        self.set_config(GLib.Variant("a{sv}", config_dict))
        self.set_ip4_config(GLib.Variant("a{sv}", ip4_dict))
        return False

    def do_disconnect(self) -> bool:
        log_msg(f"Disconnect requested from KDE/NetworkManager for '{self._profile_name}' ({self._session_path})")
        self._disconnecting = True
        self._stop_status_poll()

        if self._session is not None:
            sess = self._session
            self._session = None
            try:
                sess.StatusChangeCallback(None)
            except Exception:
                pass
            try:
                sess.LogCallback(None)
            except Exception:
                pass
            try:
                sess.Disconnect()
                log_msg(f"Disconnected OpenVPN 3 session {self._session_path}")
            except Exception as exc:
                log_msg(f"Session already disconnected or closed: {exc}")

        self._connected_reported = False
        return True


def main() -> int:
    parser = argparse.ArgumentParser(description="OpenVPN 3 NetworkManager VPN Service Plugin")
    parser.add_argument(
        "--bus-name",
        default="org.freedesktop.NetworkManager.openvpn",
        help="D-Bus service name for this instance",
    )
    parser.add_argument("--persist", action="store_true", help="Do not quit when VPN terminates")
    parser.add_argument("--debug", action="store_true", help="Enable verbose debug logging")
    args, _ = parser.parse_known_args()

    log_msg(f"Starting OpenVpn3NmPlugin (bus_name={args.bus_name}, persist={args.persist}, uid={os.getuid()})")

    loop = GLib.MainLoop()
    plugin = OpenVpn3NmPlugin(
        service_name=args.bus_name,
        watch_peer=not args.persist,
        target_uid=1000,
        on_quit=loop.quit,
    )
    plugin.init()

    def _on_unix_signal() -> bool:
        log_msg(f"Received termination signal (bus_name={args.bus_name})")
        plugin.shutdown()
        loop.quit()
        return False

    for sig in (signal.SIGTERM, signal.SIGINT):
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, _on_unix_signal)

    try:
        loop.run()
    except KeyboardInterrupt:
        pass
    finally:
        plugin.shutdown()
    log_msg(f"Exiting OpenVpn3NmPlugin (bus_name={args.bus_name})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
