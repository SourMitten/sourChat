#!/usr/bin/env python3
"""
sourChat v2 - simple LAN chat. Stdlib only. No pip installs at runtime.

One file, three modes: host, client, discover.
Run it with no arguments for the GUI. Use --cli for the old terminal mode.

    python sourchat.py                          # GUI
    python sourchat.py --cli --dev host   --port 5000 --username Alice
    python sourchat.py --cli --dev client --port 5000 --username Bob --target 192.168.1.100
    python sourchat.py --cli --dev discover --port 5000

Build a standalone binary with PyInstaller (build-time only):
    pyinstaller --onefile --windowed --name sourChat sourchat.py
"""

import argparse
import json
import logging
import os
import queue
import re
import socket
import struct
import subprocess
import sys
import threading
from datetime import datetime

DEFAULT_PORT = 5000
APP_NAME = "sourChat"


def timestamp():
    return datetime.now().strftime("%H:%M:%S")


def sys_text(msg):
    return f"[{timestamp()}] *** {msg} ***"


# --------------------------------------------------------------------------
# Wire protocol: newline-delimited JSON over TCP.
#
# The old version rebuilt its receive buffer on every call and lost data
# when messages were split/coalesced by TCP. Here every connection owns a
# buffered file object, so readline() handles both cases correctly.
# --------------------------------------------------------------------------

class Connection:
    def __init__(self, sock):
        self.sock = sock
        self._file = sock.makefile("r", encoding="utf-8", newline="\n")
        self._send_lock = threading.Lock()

    def send(self, data):
        try:
            with self._send_lock:
                self.sock.sendall((json.dumps(data) + "\n").encode("utf-8"))
            return True
        except OSError:
            return False

    def recv(self):
        """Return one decoded message, or None when the peer is gone."""
        try:
            line = self._file.readline()
        except (OSError, ValueError):
            return None
        if not line:
            return None
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            return None

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


# --------------------------------------------------------------------------
# Discovery: UDP broadcast on the chat port.
# --------------------------------------------------------------------------

def discovery_responder(port, username, stop_event):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("", port))
    except OSError:
        return
    sock.settimeout(0.5)
    try:
        while not stop_event.is_set():
            try:
                data, addr = sock.recvfrom(1024)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                req = json.loads(data.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                continue
            if req.get("type") == "discover":
                resp = json.dumps({
                    "type": "discover_response",
                    "username": username,
                    "port": port,
                })
                try:
                    sock.sendto(resp.encode("utf-8"), addr)
                except OSError:
                    pass
    finally:
        sock.close()


def local_ipv4_addresses():
    """This machine's non-loopback IPv4 addresses, best effort, stdlib only."""
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127."):
                ips.add(ip)
    except OSError:
        pass
    try:
        # No packet is sent: connect() on a UDP socket just picks the
        # interface the OS would use, which reveals the primary LAN address
        # even when the hostname does not resolve to it.
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.connect(("8.8.8.8", 80))
        ips.add(probe.getsockname()[0])
        probe.close()
    except OSError:
        pass
    return sorted(ips)


def broadcast_addresses():
    """Every broadcast address worth shouting on, best effort, stdlib only.

    Starts with the global broadcast and a /24 guess per local address,
    then adds each interface's *real* broadcast address. The real one
    matters on subnets that are not /24: on a /21, for example, the
    broadcast is x.x.7.255, and the /24 guess is just a random host.
    """
    targets = {"255.255.255.255"}
    for ip in local_ipv4_addresses():
        targets.add(ip.rsplit(".", 1)[0] + ".255")
    if sys.platform.startswith("linux"):
        try:
            import fcntl
            for iface in os.listdir("/sys/class/net"):
                probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                try:
                    # SIOCGIFBRDADDR
                    res = fcntl.ioctl(probe.fileno(), 0x8919,
                                      struct.pack("256s", iface.encode()[:15]))
                    bcast = socket.inet_ntoa(res[20:24])
                    if bcast != "0.0.0.0":
                        targets.add(bcast)
                except OSError:
                    pass
                finally:
                    probe.close()
        except (ImportError, OSError):
            pass
    elif os.name == "nt":
        try:
            out = subprocess.run(["ipconfig"], capture_output=True, text=True,
                                 timeout=5,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
                                 ).stdout
            ips = re.findall(r"IPv4 Address[ .]*: (\d+\.\d+\.\d+\.\d+)", out)
            masks = re.findall(r"Subnet Mask[ .]*: (\d+\.\d+\.\d+\.\d+)", out)
            for ip, mask in zip(ips, masks):
                bcast = ".".join(str(int(a) | (255 - int(m)))
                                 for a, m in zip(ip.split("."), mask.split(".")))
                targets.add(bcast)
        except (OSError, subprocess.SubprocessError):
            pass
    return sorted(targets)


def discover_hosts(port, timeout=3.0):
    """Return a list of {'username', 'ip', 'port'} dicts found on the LAN."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.settimeout(0.5)
    found, seen = [], set()
    targets = broadcast_addresses()
    try:
        try:
            for target in targets:
                sock.sendto(json.dumps({"type": "discover"}).encode("utf-8"),
                            (target, port))
        except OSError:
            return []  # broadcast blocked by the OS / network policy
        deadline = datetime.now().timestamp() + timeout
        while datetime.now().timestamp() < deadline:
            try:
                data, addr = sock.recvfrom(1024)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                resp = json.loads(data.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                continue
            if resp.get("type") == "discover_response" and addr[0] not in seen:
                seen.add(addr[0])
                found.append({
                    "username": resp.get("username", "Unknown"),
                    "ip": addr[0],
                    "port": resp.get("port", port),
                })
    finally:
        sock.close()
    return found


# --------------------------------------------------------------------------
# Server
# --------------------------------------------------------------------------

class ChatServer:
    def __init__(self, port, password, host_username):
        self.port = port
        self.password = password or None
        self.host_username = host_username
        self.clients = []  # [{'conn': Connection, 'username': str}]
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.ready = threading.Event()
        self.bind_error = None
        self.server_sock = None

    def usernames(self):
        with self.lock:
            return sorted(c["username"] for c in self.clients)

    def broadcast(self, data, sender=None):
        with self.lock:
            targets = [c for c in self.clients if c is not sender]
        for client in targets:
            client["conn"].send(data)

    def broadcast_users(self):
        self.broadcast({"type": "users", "users": self.usernames()})

    def _handle_client(self, client):
        conn, username = client["conn"], client["username"]
        joined = sys_text(f"{username} joined")
        logging.info(joined)
        self.broadcast({"type": "sys", "msg": joined})
        self.broadcast_users()
        try:
            while not self.stop_event.is_set():
                data = conn.recv()
                if not data:
                    break
                kind = data.get("type")
                if kind == "msg":
                    text = str(data.get("msg", "")).strip()
                    if not text:
                        continue
                    msg = f"[{timestamp()}] {username}: {text}"
                    logging.info(msg)
                    self.broadcast({"type": "msg", "msg": msg}, sender=client)
                elif kind == "exit":
                    break
        finally:
            with self.lock:
                if client in self.clients:
                    self.clients.remove(client)
            conn.close()
            left = sys_text(f"{username} left")
            logging.info(left)
            self.broadcast({"type": "sys", "msg": left})
            self.broadcast_users()

    def serve_forever(self):
        threading.Thread(
            target=discovery_responder,
            args=(self.port, self.host_username, self.stop_event),
            daemon=True,
        ).start()

        self.server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self.server_sock.bind(("0.0.0.0", self.port))
            self.server_sock.listen(10)
        except OSError as e:
            self.bind_error = e
            self.ready.set()
            return
        self.server_sock.settimeout(0.5)
        self.ready.set()
        logging.info(sys_text(f"Host '{self.host_username}' listening on port {self.port}"))

        try:
            while not self.stop_event.is_set():
                try:
                    sock, _addr = self.server_sock.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                conn = Connection(sock)
                try:
                    auth = conn.recv()
                    if not auth or auth.get("type") != "auth":
                        conn.close()
                        continue
                    username = str(auth.get("username", "")).strip()
                    if not username:
                        conn.send({"type": "auth_fail", "msg": "Invalid username"})
                        conn.close()
                        continue
                    if self.password and auth.get("password") != self.password:
                        conn.send({"type": "auth_fail", "msg": "Auth failed"})
                        conn.close()
                        continue
                    if username in self.usernames():
                        conn.send({"type": "auth_fail", "msg": "Username already in use"})
                        conn.close()
                        continue
                    client = {"conn": conn, "username": username}
                    with self.lock:
                        self.clients.append(client)
                    conn.send({"type": "auth_ok", "users": self.usernames()})
                    threading.Thread(target=self._handle_client, args=(client,),
                                     daemon=True).start()
                except Exception:
                    conn.close()
        finally:
            self.stop()

    def stop(self):
        self.stop_event.set()
        if self.server_sock is not None:
            try:
                self.server_sock.close()
            except OSError:
                pass
        with self.lock:
            clients, self.clients = list(self.clients), []
        for client in clients:
            client["conn"].close()


# --------------------------------------------------------------------------
# Client core (shared by GUI and CLI)
# --------------------------------------------------------------------------

class ChatClient:
    """on_message(dict) is called from a background thread."""

    def __init__(self, target, port, username, password, on_message, on_disconnect):
        self.username = username
        self.on_message = on_message
        self.on_disconnect = on_disconnect
        self.conn = None
        self._target, self._port = target, port
        self._password = password

    def connect(self):
        """Return (True, '') on success, (False, reason) otherwise."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(10)
        try:
            sock.connect((self._target, self._port))
        except OSError as e:
            return False, f"Connection failed: {e}"
        sock.settimeout(None)
        self.conn = Connection(sock)
        self.conn.send({"type": "auth", "username": self.username,
                        "password": self._password})
        reply = self.conn.recv()
        if not reply:
            self.conn.close()
            return False, "Server closed the connection"
        if reply.get("type") == "auth_fail":
            reason = reply.get("msg", "Auth failed")
            self.conn.close()
            return False, reason
        if reply.get("type") != "auth_ok":
            self.conn.close()
            return False, "Unexpected reply from server"
        threading.Thread(target=self._receive_loop, daemon=True).start()
        return True, ""

    def _receive_loop(self):
        try:
            while True:
                data = self.conn.recv()
                if not data:
                    break
                self.on_message(data)
        finally:
            self.on_disconnect()

    def send_message(self, text):
        if self.conn:
            self.conn.send({"type": "msg", "msg": text})

    def close(self):
        if self.conn:
            self.conn.send({"type": "exit"})
            self.conn.close()
            self.conn = None


# --------------------------------------------------------------------------
# CLI mode (also how the networking gets tested without a display)
# --------------------------------------------------------------------------

def run_host_cli(port, password, username):
    logging.basicConfig(filename="sourchat.log", level=logging.INFO,
                        format="%(asctime)s %(message)s")
    server = ChatServer(port, password, username)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    server.ready.wait(timeout=5)
    if server.bind_error is not None:
        print(f"Could not start host on port {port}: {server.bind_error}")
        return
    print(f"[{timestamp()}] Host '{username}' listening on port {port}")
    # The host joins its own server as a normal client, so it can chat too.
    run_client_cli("127.0.0.1", port, username, password, server=server)


def run_client_cli(target, port, username, password, server=None):
    def on_message(data):
        if data.get("type") in ("msg", "sys"):
            print(data.get("msg", ""))
        elif data.get("type") == "users":
            print(sys_text("Online: " + ", ".join(data.get("users", []))))

    disconnected = threading.Event()
    client = ChatClient(target, port, username, password,
                        on_message, disconnected.set)
    ok, reason = client.connect()
    if not ok:
        print(reason)
        if server:
            server.stop()
        return
    print(f"Connected as {username}. Type /quit to exit.")
    try:
        while not disconnected.is_set():
            try:
                line = input("> ")
            except EOFError:
                break
            text = line.strip()
            if not text:
                continue
            if text == "/quit":
                break
            # Echo locally: the server broadcasts to everyone *except* us.
            print(f"[{timestamp()}] {username}: {text}")
            client.send_message(text)
    except KeyboardInterrupt:
        pass
    finally:
        client.close()
        if server:
            server.stop()
        print("Disconnected.")


def run_discover_cli(port):
    print(f"Searching for sourChat sessions on port {port}...")
    hosts = discover_hosts(port)
    if not hosts:
        print("No sourChat sessions found.")
    for h in hosts:
        print(f" -> Found: {h['username']} @ {h['ip']}:{h['port']}")


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------

def run_gui(prefill=None):
    import tkinter as tk
    from tkinter import messagebox, scrolledtext

    prefill = prefill or {}
    events = queue.Queue()

    root = tk.Tk()
    root.title(APP_NAME)
    # Modest default size so the whole window fits smaller laptop screens
    # (1024x600 / 1366x768) without needing to fullscreen first. It can
    # still be resized/maximised freely; the chat area grows with it.
    root.geometry("620x420")
    root.minsize(460, 320)

    state = {"client": None, "server": None, "username": "", "unfocused_msgs": 0}

    # ---- connect screen ----
    connect_frame = tk.Frame(root, padx=16, pady=16)
    connect_frame.pack(fill="both", expand=True)

    tk.Label(connect_frame, text=APP_NAME, font=("TkDefaultFont", 16, "bold")).grid(
        row=0, column=0, columnspan=3, sticky="w", pady=(0, 12))

    def field(row, label, default=""):
        tk.Label(connect_frame, text=label).grid(row=row, column=0, sticky="e", pady=3)
        var = tk.StringVar(value=default)
        tk.Entry(connect_frame, textvariable=var, width=32).grid(
            row=row, column=1, sticky="w", pady=3)
        return var

    name_var = field(1, "Your name:", prefill.get("username", ""))
    target_var = field(2, "Host IP (join only):", prefill.get("target", ""))
    port_var = field(3, "Port:", str(prefill.get("port", DEFAULT_PORT)))
    password_var = tk.StringVar(value=prefill.get("password", "") or "")
    tk.Label(connect_frame, text="Password (optional):").grid(row=4, column=0, sticky="e", pady=3)
    tk.Entry(connect_frame, textvariable=password_var, width=32, show="*").grid(
        row=4, column=1, sticky="w", pady=3)

    status_var = tk.StringVar(value="")
    tk.Label(connect_frame, textvariable=status_var, fg="#b00").grid(
        row=7, column=0, columnspan=3, sticky="w", pady=(8, 0))

    # Show this machine's IPv4 address(es) up front: if discovery finds
    # nothing, the other person can type this straight into Host IP.
    _ips = local_ipv4_addresses()
    _ip_text = (f"This computer's IPv4: {', '.join(_ips)}"
                if _ips else "No IPv4 address found on this computer")
    tk.Label(connect_frame, text=_ip_text, fg="#555").grid(
        row=8, column=0, columnspan=3, sticky="w", pady=(2, 0))

    tk.Label(connect_frame, text="Discovered hosts:").grid(
        row=5, column=0, sticky="ne", pady=3)
    discover_list = tk.Listbox(connect_frame, width=48, height=5)
    discover_list.grid(row=5, column=1, sticky="w", pady=3)

    def on_discover_pick(_event=None):
        sel = discover_list.curselection()
        if sel:
            target_var.set(discover_list.get(sel[0]).rsplit("@", 1)[-1].strip().split(":")[0])

    discover_list.bind("<<ListboxSelect>>", on_discover_pick)
    discover_list.bind("<Double-Button-1>", lambda e: (on_discover_pick(), start_client()))

    # ---- chat screen ----
    # Simple pack layout, no PanedWindow: its sash position is not reliable
    # across Tk builds and can collapse the history pane entirely.
    # The history font is set explicitly to TkDefaultFont: the Text widget's
    # usual TkTextFont can resolve to a missing font on sparse Linux installs
    # (endless fontconfig warnings, invisible text), while TkDefaultFont is
    # what the entry and listboxes use, and those render fine there.
    chat_frame = tk.Frame(root, padx=8, pady=8)
    # Layout, top to bottom: the message box (with the user list beside it),
    # then the input box and Send button in a row underneath that spans the
    # full width of the window. The bottom row is packed first so pack
    # reserves its strip before the message area fills what is left.
    bottom = tk.Frame(chat_frame)
    bottom.pack(side="bottom", fill="x", pady=(6, 0))
    mid = tk.Frame(chat_frame)
    mid.pack(side="top", fill="both", expand=True)
    # Right-hand column: user list on top, Leave button cut into its bottom.
    side_col = tk.Frame(mid)
    side_col.pack(side="right", fill="y", padx=(6, 0))
    leave_btn = tk.Button(side_col, text="Leave chat")
    leave_btn.pack(side="bottom", fill="x", pady=(6, 0))
    users_box = tk.Listbox(side_col, width=18)
    users_box.pack(side="top", fill="both", expand=True)
    history = scrolledtext.ScrolledText(mid, state="disabled", wrap="word",
                                        width=48, height=14,
                                        font="TkDefaultFont",
                                        background="white", foreground="black",
                                        insertbackground="black")
    history.pack(side="left", fill="both", expand=True)
    entry_var = tk.StringVar()
    entry = tk.Entry(bottom, textvariable=entry_var)
    entry.pack(side="left", fill="x", expand=True)

    def append_history(text):
        history.configure(state="normal")
        history.insert("end", text + "\n")
        history.see("end")
        history.configure(state="disabled")

    def start_session(client, server=None):
        state["client"], state["server"] = client, server
        state["username"] = client.username
        connect_frame.pack_forget()
        chat_frame.pack(fill="both", expand=True)
        root.title(f"{APP_NAME} - {client.username}")
        append_history(sys_text(f"Connected as {client.username}"))
        entry.focus_set()

    def fail(reason):
        status_var.set(reason)

    def get_port():
        try:
            port = int(port_var.get())
            if not (1 <= port <= 65535):
                raise ValueError
            return port
        except ValueError:
            fail("Port must be a number between 1 and 65535")
            return None

    def start_host():
        port, name = get_port(), name_var.get().strip()
        if port is None:
            return
        if not name:
            return fail("Enter your name first")
        logging.basicConfig(filename="sourchat.log", level=logging.INFO,
                            format="%(asctime)s %(message)s")
        server = ChatServer(port, password_var.get() or None, name)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        def wait_ready():
            if not server.ready.is_set():
                root.after(50, wait_ready)
            elif server.bind_error is not None:
                fail(f"Could not host on port {port}: {server.bind_error}")
            else:
                join("127.0.0.1", port, name, server)
        wait_ready()

    def start_client():
        port, name = get_port(), name_var.get().strip()
        target = target_var.get().strip()
        if port is None:
            return
        if not name:
            return fail("Enter your name first")
        if not target:
            return fail("Enter a host IP, or pick a discovered host")
        join(target, port, name, None)

    def join(target, port, name, server):
        client = ChatClient(target, port, name, password_var.get() or None,
                            lambda d: events.put(("msg", d)),
                            lambda: events.put(("disconnected", None)))
        ok, reason = client.connect()
        if not ok:
            if server:
                server.stop()
            return fail(reason if server is None else
                        f"Host started but local join failed: {reason}")
        start_session(client, server)
        if server is not None:
            ips = local_ipv4_addresses()
            if ips:
                append_history(sys_text(
                    f"Hosting on {', '.join(ips)} port {port} - "
                    "if Discover finds nothing, type that address into Host IP"))

    def do_discover():
        port = get_port()
        if port is None:
            return
        status_var.set("Searching...")
        def work():
            hosts = discover_hosts(port)
            events.put(("discovered", hosts))
        threading.Thread(target=work, daemon=True).start()

    btns = tk.Frame(connect_frame)
    btns.grid(row=6, column=0, columnspan=3, sticky="w", pady=(10, 0))
    tk.Button(btns, text="Host a chat", command=start_host).pack(side="left", padx=(0, 6))
    tk.Button(btns, text="Join a chat", command=start_client).pack(side="left", padx=(0, 6))
    tk.Button(btns, text="Discover hosts", command=do_discover).pack(side="left")

    def send_current():
        text = entry_var.get().strip()
        if not text or not state["client"]:
            return
        entry_var.set("")
        if text == "/quit":
            root.destroy()
            return
        append_history(f"[{timestamp()}] {state['username']}: {text}")
        state["client"].send_message(text)

    tk.Button(bottom, text="Send", command=send_current).pack(side="right", padx=(6, 0))
    entry.bind("<Return>", lambda e: send_current())

    def leave_chat():
        # Disconnect (and stop the server if we are hosting), clear the
        # chat screen, and go back to the start menu. The connect form
        # keeps whatever was typed in it, so rejoining is one click.
        if state["client"]:
            state["client"].close()
            state["client"] = None
        if state["server"]:
            state["server"].stop()
            state["server"] = None
        state["username"] = ""
        state["unfocused_msgs"] = 0
        users_box.delete(0, "end")
        history.configure(state="normal")
        history.delete("1.0", "end")
        history.configure(state="disabled")
        entry_var.set("")
        chat_frame.pack_forget()
        connect_frame.pack(fill="both", expand=True)
        root.title(APP_NAME)
        status_var.set("Left the chat.")

    leave_btn.configure(command=leave_chat)

    def on_focus(_event=None):
        state["unfocused_msgs"] = 0
        root.title(f"{APP_NAME} - {state['username']}" if state["username"] else APP_NAME)

    root.bind("<FocusIn>", on_focus)

    def poll_events():
        try:
            while True:
                kind, payload = events.get_nowait()
                if kind == "msg":
                    if payload.get("type") in ("msg", "sys"):
                        append_history(payload.get("msg", ""))
                        if payload.get("type") == "msg" and root.focus_get() is None:
                            # No win11toast, no external notifier: bell + title.
                            state["unfocused_msgs"] += 1
                            root.bell()
                            root.title(f"({state['unfocused_msgs']}) {APP_NAME} - {state['username']}")
                    elif payload.get("type") == "users":
                        users_box.delete(0, "end")
                        for u in payload.get("users", []):
                            users_box.insert("end", u)
                elif kind == "discovered":
                    discover_list.delete(0, "end")
                    if not payload:
                        status_var.set("No sourChat sessions found.")
                    else:
                        status_var.set("")
                        for h in payload:
                            discover_list.insert("end", f"{h['username']} @ {h['ip']}:{h['port']}")
                elif kind == "disconnected":
                    if state["client"] is not None:
                        append_history(sys_text("Disconnected from server"))
                        state["client"] = None
        except queue.Empty:
            pass
        root.after(50, poll_events)

    def on_close():
        if state["client"]:
            state["client"].close()
        if state["server"]:
            state["server"].stop()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    poll_events()
    name_entry_focus = connect_frame.grid_slaves(row=1, column=1)
    if name_entry_focus:
        name_entry_focus[0].focus_set()
    root.mainloop()


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(description="sourChat - simple LAN chat")
    parser.add_argument("--cli", action="store_true",
                        help="Terminal mode instead of the GUI")
    parser.add_argument("--dev", choices=["host", "client", "discover"],
                        help="Mode (required with --cli)")
    parser.add_argument("--target", help="Host IP (client mode)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--username", help="Username (host/client modes)")
    parser.add_argument("--password", default=None)
    args = parser.parse_args(argv)

    if not args.cli:
        run_gui({"username": args.username, "target": args.target,
                 "port": args.port, "password": args.password})
        return

    if not args.dev:
        parser.error("--cli requires --dev host|client|discover")
    if args.dev in ("host", "client") and not args.username:
        parser.error("--username is required for host/client")
    if args.dev == "host":
        run_host_cli(args.port, args.password, args.username.strip())
    elif args.dev == "client":
        if not args.target:
            parser.error("Client mode requires --target")
        run_client_cli(args.target, args.port, args.username.strip(), args.password)
    elif args.dev == "discover":
        run_discover_cli(args.port)


if __name__ == "__main__":
    main()
