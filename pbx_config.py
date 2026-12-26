"""Private PBX policy. No Hermes, SIP or WebSocket dependencies."""
import ipaddress
import json
import os
import re
import ssl
from dataclasses import dataclass, field
from pathlib import Path

INSTANCE = re.compile(r"[a-zA-Z0-9_-]{1,64}")
TOKEN = re.compile(r"[0-9a-f]{64}")
NUMBER = re.compile(r"(?:\+|00)?([1-9][0-9]{1,14})")


def require(condition):
    if not condition:
        raise ValueError("Invalid shared PBX configuration")  # never echo configuration or secrets


def private_ip(host):
    address = ipaddress.IPv4Address(str(host))
    require(any(address in ipaddress.ip_network(net) for net in
                ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
    return str(address)


@dataclass
class Config:
    bind: str
    port: int
    audiosocket_port: int
    tls: ssl.SSLContext
    caller_id: str
    tokens: dict = field(default_factory=dict, repr=False)
    homes: dict = field(default_factory=dict)
    routes: dict[str, tuple[str, ...]] = field(default_factory=dict)
    domestic: dict[str, str] = field(default_factory=dict)
    labels: dict[str, str] = field(default_factory=dict)
    menu_voice: Path | None = None

    def matches(self, caller):
        match = NUMBER.fullmatch(caller)
        if not match:
            return ()
        return self.routes.get(self.domestic.get(caller, match[1]), ())


def unique_keys(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


def load_config(path: Path) -> Config:
    data = json.loads(path.read_text(), object_pairs_hook=unique_keys)
    require(isinstance(data, dict))
    caller_id = data.pop("caller_id", None)
    if caller_id is not None:
        require(isinstance(caller_id, str) and re.fullmatch(r"[0-9]{2,17}", caller_id))
    voice = None
    if "menu_voice" in data:
        model_path = data.pop("menu_voice")
        require(isinstance(model_path, str) and Path(model_path).is_absolute() and model_path.endswith(".onnx"))
        voice = Path(model_path)
    require(data.keys() == {"bind", "port", "audiosocket_port", "cert", "key", "instances"})
    for key in ("port", "audiosocket_port"):
        require(type(data[key]) is int and 1 <= data[key] <= 65535)
    require(data["port"] != data["audiosocket_port"])
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    for key in ("cert", "key"):
        require(isinstance(data[key], str) and Path(data[key]).is_absolute())
    tls.load_cert_chain(data["cert"], data["key"], password=b"")
    config = Config(private_ip(data["bind"]), data["port"], data["audiosocket_port"], tls, caller_id or "",
                    menu_voice=voice)
    require(isinstance(data["instances"], dict) and data["instances"])
    # Keypad order depends only on the authorized IDs, never JSON order or who is online.
    for name, entry in sorted(data["instances"].items()):
        require(INSTANCE.fullmatch(name))
        token = os.environ.get("PBX_TOKEN_" + name.replace("-", "_"), "")
        require(TOKEN.fullmatch(token) and token not in config.tokens.values())
        config.tokens[name] = token
        require(isinstance(entry, dict) and entry.keys() <= {"allowed_callers", "home_number", "menu_label"})
        if "menu_label" in entry:
            label = entry["menu_label"]
            require(isinstance(label, str) and len(label) <= 40
                    and all(part.isalpha() for part in re.split("[ -]", label)))
            config.labels[name] = label
        callers = entry.get("allowed_callers")
        require(isinstance(callers, list) and callers)
        for caller in callers:
            require(isinstance(caller, str) and (match := NUMBER.fullmatch(caller)))
            number = match[1]
            choices = config.routes.get(number, ())
            require(number not in config.domestic and name not in choices and len(choices) < 9)
            config.routes[number] = (*choices, name)
            # Odorik also presents Czech callers without +420. Never match arbitrary suffixes.
            if number.startswith("420") and len(number) == 12:
                require(number[3:] not in config.routes)
                config.domestic[number[3:]] = number
        if "home_number" in entry:
            home = entry["home_number"]
            require(isinstance(home, str) and home.isascii() and home.isdigit() and name in config.matches(home))
            config.homes[name] = home
    for choices in set(config.routes.values()):
        if len(choices) > 1:
            require(voice and all(name in config.labels for name in choices))
            require(len({config.labels[name].casefold().replace("-", " ") for name in choices}) == len(choices))
    return config
