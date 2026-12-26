# One private line for several Hermes gateways

Optional. The normal [single-gateway installation](README.md#install) needs no changes. Use this instead when
several independent gateways share one SIP registration. A caller authorized on one gateway connects directly.
If several authorize that number, a [spoken keypad menu](#one-caller-on-several-gateways) offers only those
gateways. The selected gateway still asks for its own PIN.

```
Odorik ← outbound registration — Asterisk ─ loopback AudioSocket ─ pbx_server.py
                                                                    ↑ WSS /phone
                                           gateways A, B, … connect outbound only
```

The PBX is trusted: it handles phone audio and keypad tones, including PINs. It knows routes and outbound
numbers but **does not** run Hermes, check PINs, approve commands or store messages. Those stay in the individual
gateways. The phone network isn't encrypted. Keep wire debugging and SIP tracing off.

## Network and storage boundary

- Use a dedicated private host/VM or equivalent isolated network and filesystem namespaces. Give Asterisk a
  private IPv4 egress interface behind NAT. **No public interfaces, port publishing or forwarding.** Only the
  gateways need the WSS port. Restrict SIP/RTP to the provider and keep all other ingress closed. The broker
  accepts only loopback or RFC 1918 IPv4 binds. There is no cleartext WebSocket mode.
- Tenants must **not** be able to reach PBX loopback, SIP, RTP, Docker, the Asterisk CLI or the PBX files.
  Loopback alone isn't isolation between users on the same host. Do not run tenant workloads in the PBX network
  namespace. The Asterisk installer uses host networking *inside this boundary*. Don't give the service or the
  gateways the Docker socket. Run the installer from a trusted provisioning context.
- A standalone and any number of remote gateways can coexist on one host. Use separate private `HERMES_HOME`s
  and credentials. Only standalone needs local telephony ports, spool directories or Docker. Isolate untrusted
  tenants from that standalone AudioSocket too. A line must register in just one place.

## Provision the PBX

Example paths and ports below; change them consistently. Use the same 3310 revision on both sides. Use a
private dedicated account and `umask 077`. Install Python 3.11+, Docker and GNU `envsubst`. Without overlapping
callers the broker needs only `websockets` (tested with 15). The keypad menu adds local Piper and NumPy.
Neither setup needs Hermes, model API keys or plugins on the PBX.

```sh
cd /opt/hermes-3310
export HERMES_HOME=/var/lib/hermes-3310-pbx
python3 -m venv venv
venv/bin/python -m pip install 'websockets>=14,<17'
```

Under that dedicated `HERMES_HOME` (0700), provision three files (0600):

1. `.env`: `SIP_SERVER=sip.odorik.cz`, `SIP_USER` and `SIP_PASSWORD`, one per line. Same format and optional
   `SIP_IDENTIFY_EXTRA` as [standalone](README.md#settings). Only the installer reads this file.
2. `tokens.env`: one `PBX_TOKEN_alice` and one `PBX_TOKEN_bob` assignment. Generate **separate random 32-byte
   secrets** with a secret manager, encoded as 64 lowercase hex characters each. Use the same value only on
   the matching gateway. No tokens on command lines, in URLs, in Git or in JSON. Instance names are case-sensitive,
   1–64 ASCII letters, digits, `_` or `-`; replace `-` with `_` for the environment key. Colliding keys, missing
   or reused tokens prevent startup.
3. `pbx.json`, for example:

```json
{
  "bind": "10.1.0.2",
  "port": 9443,
  "cert": "/var/lib/hermes-3310-pbx/fullchain.pem",
  "key": "/var/lib/hermes-3310-pbx/privkey.pem",
  "audiosocket_port": 9094,
  "caller_id": "00420123456789",
  "instances": {
    "alice": {"allowed_callers": ["+420777000111"], "home_number": "00420777000111"},
    "bob": {"allowed_callers": ["00420777000222"]}
  }
}
```

Use a PEM TLS chain with a SAN for the gateway URL's hostname and a private, service-readable PEM key. Keep
its CA private key off the PBX. Use international numbers without separators. `+420…`, `00420…` and `420…`
are equivalent. A bare nine-digit domestic caller ID also matches the Czech `420` number (Odorik); no other
suffix matching. List the same international number on each authorized gateway, not twice on one gateway.
A separate nine-digit route colliding with a Czech domestic alias rejects the **entire config**, even if both
have menu labels. Unknown or malformed callers are hung up. The dialplan answers before routing, so rejected
calls may still be billed.

Optional `caller_id` is the shared line identity. Optional `home_number` enables outbound calling, must belong
to the same instance and must match its `PHONE_HOME_NUMBER` **exactly**, digits as dialled. Only server config
supplies numbers to the spool. The PBX permits six outbound attempts per instance per rolling hour, even after
client reconnects. A broker restart resets this in-memory count. Set a provider spending limit too.

### One caller on several gateways

Only when a number has multiple matches, install the following **on the PBX**. Provision the Czech voice once
(or copy an existing `.onnx` and its `.onnx.json` together). Use an absolute path readable by the service user.

```sh
venv/bin/python -m pip install 'piper-tts>=1.3,<2' numpy
venv/bin/python -m piper.download_voices cs_CZ-jirka-medium --download-dir "$HERMES_HOME/voices"
```

Add `menu_voice` at the top level and replace `instances` in the example above:

```json
{
  "menu_voice": "/var/lib/hermes-3310-pbx/voices/cs_CZ-jirka-medium.onnx",
  "instances": {
    "a": {"menu_label": "Vítek", "allowed_callers": ["+420777000111"], "home_number": "00420777000111"},
    "b": {"menu_label": "Ivet", "allowed_callers": ["00420777000111"], "home_number": "00420777000111"}
  }
}
```

- Give each instance its own token, gateway home and PIN. Either can independently call that same mobile.
  Outbound answers go straight to the initiating gateway's PIN, never to the menu. The hourly limit is per
  instance, **not** per destination.
- Use distinct, easy-to-hear `menu_label`s: 1–40 letters, optionally separated by single spaces or hyphens.
  Labels must differ within a menu, ignoring case and treating hyphens as spaces. **Labels are public before
  the PIN.** Anyone spoofing the caller ID could hear them. Never put secrets in them.
- The broker sorts only that caller's configured matches by case-sensitive ASCII instance ID and assigns keys
  `1` through `9` in order. Ten matches or missing labels are invalid. Here the caller hears “Vítek, stiskněte
  jedničku. Ivet, stiskněte dvojku.” Changing authorized IDs can change the keys; JSON order and availability
  cannot. A number authorized on only one gateway still skips the menu.
- You can press a key during playback or within ten seconds afterwards. Speech is discarded. The broker consumes
  the selection key, then the chosen gateway handles the PIN. Invalid keys, timeout, hangup or a selected gateway
  that was offline, disconnected or reconnected end the call. There is no fallback to another gateway.
- `--check` and startup synthesize distinct menus locally before listening. A missing dependency, unusable voice
  or invalid menu stops startup. No external speech service, downloads during calls or changes to Asterisk or
  the gateway transport are needed. Restart the broker after provisioning changes.

### Asterisk and the broker service

Render the existing Asterisk setup in shared mode. Run under the UID that owns the private directories and will
run the broker. `--render-only` does not use Docker. After checking the files, omit it to create or replace **only**
that named Asterisk container. Check registration as in the README, using the shared container name.

```sh
./install-asterisk.sh --shared --bind-ip 10.1.0.2 --name hermes-3310-shared-asterisk \
  --sip-port 5071 --rtp-range 16202-16402 --audiosocket-port 9094 --render-only
```

The private SIP and RTP interface must exist on this host. Asterisk reads `phone/asterisk`, hands off caller IDs
in `phone/calls` and takes call files from `phone/outgoing`; only Asterisk and the broker share these. Leave the
paths at their defaults. Only Asterisk accesses `127.0.0.1:9094`. The server chooses a fresh UUID per outbound
call; no client-supplied path, UUID, dial string, caller ID, AudioSocket command or DTMF reaches Asterisk.

Example `hermes-3310-pbx.service` (provision separately, adjust user and paths). The startup check validates
JSON, routes, tokens and TLS without opening listeners or dialling. Run the same `--check` command in the
service environment to validate changes before restarting.

```ini
[Unit]
Description=Hermes 3310 private PBX
After=network-online.target

[Service]
User=hermes-3310-pbx
UMask=0077
Environment=HERMES_HOME=/var/lib/hermes-3310-pbx
EnvironmentFile=/var/lib/hermes-3310-pbx/tokens.env
ExecStartPre=/opt/hermes-3310/venv/bin/python /opt/hermes-3310/pbx_server.py --config /var/lib/hermes-3310-pbx/pbx.json --check
ExecStart=/opt/hermes-3310/venv/bin/python /opt/hermes-3310/pbx_server.py --config /var/lib/hermes-3310-pbx/pbx.json
Restart=on-failure
RestartSec=5
NoNewPrivileges=yes

[Install]
WantedBy=multi-user.target
```

## Provision each remote gateway

Place the plugin checkout in `$HERMES_HOME/plugins/hermes-3310` and enable it (`plugins.enabled`); skip the
interactive standalone SIP installer. Use the same voice dependencies and settings as [standalone](README.md#voice),
plus `websockets>=14,<17` in the gateway's Python environment. Set `platforms.phone.enabled: true`. No SIP keys,
local Asterisk, calls/outgoing mounts, port setting or Docker required. In this **instance's** private `.env`, set
`PHONE_PIN`, `PHONE_PBX_TOKEN` (from the matching server token) and, for example:

```dotenv
PHONE_ALLOWED_CALLERS=420777000111
PHONE_HOME_NUMBER=00420777000111
PHONE_PBX_URL=wss://pbx.private.example:9443/phone
PHONE_PBX_INSTANCE=alice
PHONE_PBX_CA_FILE=/etc/phone/pbx-ca.pem
```

Omit `PHONE_HOME_NUMBER` for inbound only. Omit `PHONE_PBX_CA_FILE` to use the system trust store. TLS chain
and hostname verification are mandatory; redirects aren't followed. The first message authenticates the instance
inside TLS. Only one connection per instance is accepted. A partial remote configuration does **not** start a
local listener. Remove all `PHONE_PBX_*` settings to return to a separately provisioned standalone line.

Restart the gateway after changes. Restart the broker on TLS renewal, token rotation or route changes (drops
calls). Re-run the installer only for Asterisk changes. Lost sessions end active calls, withdraw approvals and
never resume media on a new connection. Gateways retry with backoff; check for `phone: connected to shared PBX`.
Cron deliveries while offline or refused by policy fail rather than dial locally. Accepted calls that go
unanswered or lose their connection before the PIN leave the message in the gateway's `phone/missed.json`.
A call already ringing at the provider may ring until the 20-second dialplan timeout; a late answer is dropped.

## Verify without SIP

Use the [development environment](README.md#development) with `openssl` and the optional `websockets` package.
`python -m pytest -q tests/test_pbx*.py` creates ephemeral TLS material, temporary homes and loopback ports,
runs the broker, simulates the Asterisk spool and exercises both transports with `tools/simulate_call.py`.
No Docker, real credentials or phone calls are involved.
