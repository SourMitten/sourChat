# sourChat v2

Simple LAN chat between computers. One Python file, **standard library only** —
no pip installs, no admin rights, no `win11toast`.

Built to run on locked-down school computers (as a single Windows `.exe`)
and on a personal Linux laptop (as a single Linux binary), from the exact
same source. A Windows host and a Linux client (or vice versa) talk to each
other with no differences.

## Just use it

Download the binary for your OS from the GitHub Releases page:

- Windows: `sourChat.exe` — double-click it
- Linux: `sourChat` — `chmod +x sourChat && ./sourChat`

In the window that opens:

1. Type your name
2. **Host a chat** — you become the server (pick any port, default 5000,
   optional password), or
   **Join a chat** — type the host's IP, same port and password, or
   **Discover hosts** — find hosts on the LAN automatically and click one
3. Chat. The panel on the right shows who's online. `/quit` or closing the
   window leaves.

When a message arrives while the window isn't focused you get a bell and a
`(1) sourChat` title counter — no external notification library needed.

## Run from source

Needs Python 3 with tkinter (most installs have it; on Debian/Ubuntu:
`sudo apt install python3-tk` — once, on your own machine only).

```bash
python3 sourchat.py            # GUI
```

Terminal mode is still there:

```bash
python3 sourchat.py --cli --dev host     --port 5000 --username Alice
python3 sourchat.py --cli --dev client   --port 5000 --username Bob --target 192.168.1.100
python3 sourchat.py --cli --dev discover --port 5000
```

Add `--password secret` to host and client commands to password-protect a chat.

## Build the binaries yourself

PyInstaller is needed **only at build time** — the people running the
binaries need nothing installed.

- Windows: run `build-windows.bat` → `dist\sourChat.exe`
- Linux: run `./build-linux.sh` → `dist/sourChat`

Or don't build locally at all: every push to `main` makes GitHub Actions
build both binaries, downloadable from the Actions run. Push a tag
(`git tag v2.0.0 && git push --tags`) and they're also attached to a Release.
The workflow can also be run manually from the Actions tab.

## Notes / limits

- LAN only. Host and clients must be on the same network, and the host's
  firewall must allow inbound TCP on the chosen port.
- Discovery uses UDP broadcast. If a network blocks broadcast, discovery
  finds nothing — just type the host's IP manually, everything else works.
- Passwords are a shared room password, sent as-is on your local network
  (same as v1). This keeps strangers in the room out; it is not encryption.
- The host logs the chat to `sourchat.log` next to wherever it was run from.
- Duplicate usernames are rejected, as are wrong passwords.

## What changed from v1

- Real GUI (tkinter) instead of terminal-only
- `win11toast` dependency removed entirely — zero runtime dependencies
- Fixed the receive bug that lost messages when TCP split or merged packets
  (every connection now owns a buffered reader)
- The host is now a full chat participant, not just a silent relay
- Auth failures now tell the client *why* (wrong password / name taken)
  instead of just dropping the connection
- Online-user list, graceful host shutdown, port-in-use is reported cleanly
