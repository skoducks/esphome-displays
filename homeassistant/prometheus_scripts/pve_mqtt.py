# This replaces the proxmoxVE custom integration I was previously using from HACS
## Separate automation calls this script
### Change prometheus.MYDOMAIN.COM to your own prometheus instance
#### 3 Clustered PVE hosts - Change proxmox host names from beeb, beec, and heep to your own 
import json, os, sys, urllib.parse, urllib.request

PROM = "https://prometheus.MYDOMAIN.COM/api/v1/query"
KNOWN = "/config/prometheus_scripts/pve_known.json"
NODES = "beeb|beec|heep"
EXPIRE = 180  # entities go unavailable if the sync stops for 3 min

# key: (entity name, unit, device_class, promql, label, decimals)
# promql None = computed in Python below
LXC = {
    "cpu": ("CPU", "%", None, 'pve_cpu_usage_ratio{id=~"(lxc|qemu)/.+"} * 100', "id", 1),
    "cpu_host": ("CPU of host", "%", None, None, None, 1),
    "mem": ("Memory", "%", None,
            'pve_memory_usage_bytes{id=~"(lxc|qemu)/.+"} / pve_memory_size_bytes{id=~"(lxc|qemu)/.+"} * 100',
            "id", 1),
    "rx": ("Net RX", "B/s", "data_rate", 'rate(pve_network_receive_bytes{id=~"(lxc|qemu)/.+"}[2m])', "id", 0),
    "tx": ("Net TX", "B/s", "data_rate", 'rate(pve_network_transmit_bytes{id=~"(lxc|qemu)/.+"}[2m])', "id", 0),
}
NODE = {
    "cpu": ("CPU", "%", None, 'pve_cpu_usage_ratio{id=~"node/.+"} * 100', "id", 1),
    "mem": ("Memory", "%", None,
            'pve_memory_usage_bytes{id=~"node/.+"} / pve_memory_size_bytes{id=~"node/.+"} * 100',
            "id", 1),
    "rx": ("Net RX", "B/s", "data_rate",
           f'rate(node_network_receive_bytes_total{{device="vmbr0",instance=~"{NODES}"}}[2m])',
           "instance", 0),
    "tx": ("Net TX", "B/s", "data_rate",
           f'rate(node_network_transmit_bytes_total{{device="vmbr0",instance=~"{NODES}"}}[2m])',
           "instance", 0),
    "temp": ("CPU temp", "°C", "temperature",
             f'node_hwmon_temp_celsius{{instance=~"{NODES}"}} * on(instance, chip, sensor) '
             f'group_left() node_hwmon_sensor_label{{label="Package id 0", instance=~"{NODES}"}}',
             "instance", 1),
    "uptime": ("Uptime", "s", "duration",
               f'time() - node_boot_time_seconds{{instance=~"{NODES}"}}', "instance", 0),
    "apt": ("Apt updates", None, None,
            f'sum by (instance) (apt_upgrades_pending{{instance=~"{NODES}"}}) '
            f'or sum by (instance) (up{{instance=~"{NODES}"}} * 0)',
            "instance", 0),
    "top": ("Top LXC", None, None, None, None, 0),
}

if sys.argv[1:] == ["commit"]:
    if os.path.exists(KNOWN + ".new"):
        os.replace(KNOWN + ".new", KNOWN)
    sys.exit(0)


def raw(expr):
    url = PROM + "?" + urllib.parse.urlencode({"query": expr})
    with urllib.request.urlopen(url, timeout=15) as r:
        return json.load(r)["data"]["result"]


def vec(expr, label):
    out = {}
    for m in raw(expr):
        v = float(m["value"][1])
        if v == v:  # skip NaN
            out[m["metric"][label].split("/")[-1]] = v
    return out


try:
    info = {m["metric"]["id"].split("/")[1]: m["metric"] for m in raw('pve_guest_info{type=~"lxc|qemu"}')}
    nodes = list(vec('pve_up{id=~"node/.+"}', "id"))
    lxc_data = {k: vec(s[3], s[4]) for k, s in LXC.items() if s[3]}
    node_data = {k: vec(s[3], s[4]) for k, s in NODE.items() if s[3]}
    lim = vec('pve_cpu_usage_limit{id=~"(lxc|qemu)/.+"}', "id")    # cores assigned per LXC
    nlim = vec('pve_cpu_usage_limit{id=~"node/.+"}', "id")  # logical cores per node
except Exception as e:
    print(f"error: {e}", file=sys.stderr)
    sys.exit(1)
if not info or not nodes:
    print("error: no guests or nodes returned", file=sys.stderr)
    sys.exit(1)

# CPU as a share of the whole host, plus the top LXC per node
lxc_data["cpu_host"] = {
    v: lxc_data["cpu"][v] * lim[v] / nlim[m["node"]]
    for v, m in info.items()
    if v in lxc_data["cpu"] and v in lim and nlim.get(m["node"])
}
top = {}
for n in nodes:
    c = [(lxc_data["cpu_host"][v], info[v]["name"])
         for v in info if info[v]["node"] == n and v in lxc_data["cpu_host"]]
    if c:
        pct, name = max(c)
        top[n] = (f"{name} ({pct:.0f}%)", name, round(pct))
node_data["top"] = top

want = {f"lxc:{v}": {"name": m["name"], "node": m["node"], "type": m["type"]} for v, m in info.items()}
want.update({f"node:{n}": {} for n in nodes})
known = json.load(open(KNOWN)) if os.path.exists(KNOWN) else {}

msgs = []


def pub(topic, payload, retain=False):
    msgs.append({"topic": topic, "payload": payload, "retain": retain})


def disc_topic(kind, ident, key):
    return f"homeassistant/sensor/pvemqtt_{kind}_{ident}/{key}/config"


def discover(kind, ident, spec, device):
    st = f"pve/{kind}/{ident}/state"
    for key, s in spec.items():
        cfg = {
            "name": s[0],
            "unique_id": f"pvemqtt_{kind}_{ident}_{key}",
            "state_topic": st,
            "value_template": "{{ value_json.%s }}" % key,
            "availability_topic": st,
            "availability_template": "{{ 'online' if value_json.%s is not none else 'offline' }}" % key,
            "expire_after": EXPIRE,
            "device": device,
        }
        if key == "top":
            cfg["icon"] = "mdi:trophy"
            cfg["json_attributes_topic"] = st
            cfg["json_attributes_template"] = (
                "{{ {'container_name': value_json.top_name, 'cpu_pct': value_json.top_pct} | tojson }}")
        else:
            cfg["state_class"] = "measurement"
        if s[1]:
            cfg["unit_of_measurement"] = s[1]
        if s[2]:
            cfg["device_class"] = s[2]
        pub(disc_topic(kind, ident, key), json.dumps(cfg), True)


def state(kind, ident, spec, data):
    p = {}
    for key, s in spec.items():
        v = data[key].get(ident)
        if key == "top":
            p["top"], p["top_name"], p["top_pct"] = v if v else (None, None, None)
        else:
            p[key] = None if v is None else (int(round(v)) if s[5] == 0 else round(v, s[5]))
    pub(f"pve/{kind}/{ident}/state", json.dumps(p))


# discovery: nodes first so via_device targets exist, then LXCs
for n in nodes:
    if f"node:{n}" not in known:
        discover("node", n, NODE, {"identifiers": [f"pve_node_{n}"], "name": f"PVE {n}",
                                    "manufacturer": "Proxmox VE", "model": "Node"})
for v, m in info.items():
    if known.get(f"lxc:{v}") != want[f"lxc:{v}"]:
        label = "LXC" if m["type"] == "lxc" else "VM"
        discover("lxc", v, LXC, {"identifiers": [f"pve_lxc_{v}"], "name": f"{label} {v} {m['name']}",
                                  "manufacturer": "Proxmox VE", "model": label,
                                  "via_device": f"pve_node_{m['node']}"})

# removals: an empty retained config deletes the entities and the device
for k in known:
    if k not in want:
        kind, ident = k.split(":")
        for key in (LXC if kind == "lxc" else NODE):
            pub(disc_topic(kind, ident, key), "", True)

for n in nodes:
    state("node", n, NODE, node_data)
for v in info:
    state("lxc", v, LXC, lxc_data)

with open(KNOWN + ".new", "w") as f:
    json.dump(want, f)
print(json.dumps(msgs))
