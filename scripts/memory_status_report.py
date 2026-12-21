#!/usr/bin/env python3
"""Read-only memory-status reporter for a Rúnmál process tree.

Third adopter of the cross-repo Memory Status + Refusal Schema v1.0
(Strix Study slice F4b; schema: MimirAlloc repo
``docs/MEMORY_STATUS_SCHEMA_v1.md``, slice F1; pattern: the HugrGate
reporter of slice F2 and the SnowFall reporter of slice F3, adapted to
Rúnmál's own surfaces -- not copied blindly). Rúnmál is a
CONSUMER/reporter in schema terms: it governs no memory admission,
keeps none of the seven accounting counters of schema section 2.4 as
counters, has no byte-class table, no pressure rung, no op-rate
budget, no GPU circuit, and issues no memory refusals. Concepts this
producer cannot supply are ABSENT (omitted and named in
``declared_absences``), never zero-filled into a lie -- except the
honest empty refusal form below.

Read-only by construction (the E2 evidence-adapter discipline): this
module only reads files under /proc and /sys and writes the single
JSON document to stdout. It opens nothing for writing, sends no
signal, never starts or restarts Rúnmál, and imports only the
standard library.

Rúnmál's actual surfaces (explored in this repo, slice F4b):
- Processes: the engine (``runmal serve``, FastAPI/uvicorn, default
  port 8098 per ``runmal.__main__:DEFAULT_PORT``), the webface
  (``runmal-webface`` / ``python -m runmal.webface``) and the launcher
  (``runmal-launcher``). Engine and webface are independent roots
  (siblings under the user systemd instance in the reference
  deployment, ``docs/systemd/runmal.service``), so the reporter
  observes ONE tree per run: pass the root PID, or let discovery find
  the engine by its port.
- The engine's own HTTP status surfaces carry no memory counters:
  ``GET /healthz`` returns {status, version} and the auth-gated
  ``GET /api/v1/status`` returns {status, version, auth}
  (``src/runmal/app.py``). There is nothing memory-shaped to read
  there; this reporter is /proc-only by necessity, not by preference.
- The memory subsystem (``src/runmal/memory/``: RAG service, sqlite-vec
  vector store, nucleus, graph, consolidation) keeps its counters
  in-process and in its SQLite data directory. No /proc, socket, or
  HTTP surface exposes document counts, index sizes, or cache sizes
  for a running engine, so ``memory_subsystem_counters`` is ABSENT --
  declared, never estimated. Data-directory file sizes are filesystem
  facts about files, not observations of the process, and config
  values are not observations; neither is emitted.
- The prompt budget governor (``src/runmal/prompt/governor.py``)
  budgets prompt TOKENS and trims prompt slots by declared policy. It
  is not byte memory and it is not admission; it has no schema
  surface and its counts are not emitted here.
- Inference backends (Ollama, Aesir, OpenAI-compatible endpoints) are
  external HTTP services Rúnmál consumes. The reporter observes only
  what the OS exposes: the tree's established outbound TCP
  connections, emitted as ``backend_observations`` with the
  relationship labelled ``consumer_observation``. No open connection
  -> no observation; a configured endpoint is never dressed up as a
  live one. Config files and process environments are NOT read
  (environments can carry tokens; configured endpoints are
  configuration, not observation).

Host-observable counters only:
- per-process RSS from /proc/<pid>/status, emitted as
  ``resident_estimate`` (schema state 4) and labelled an estimate --
  an observation of RSS is not a residency measurement of the kind
  the schema's counter semantics describe, and nothing here upgrades
  an estimate into a measurement;
- per-client DRM totals from /proc/<pid>/fdinfo where the driver
  itself attributes them to a client of that process (deduped by
  drm-client-id), labelled with their fdinfo source -- emitted only
  when a driver actually attributes clients (the reference host's
  engine has none);
- boot identity verbatim from /proc/sys/kernel/random/boot_id (a UUID
  string; the schema's uint64 ``boot_generation`` lease field is
  ABSENT for this producer -- no lease-carrying surface exists here,
  and a UUID is not fabricated into a uint64);
- host MemAvailable/MemTotal and memory PSI as platform observations,
  each with its source labelled.

Refusals: Rúnmál issues no memory refusals, so the reporter emits the
schema's honest empty form: ``refusals: []`` with
``refusal_capability: "absent_no_memory_admission"``. (Rúnmál DOES
have non-memory refusal-shaped surfaces -- the client-side Aesir
admission check in ``src/runmal/backends/aesir.py:check_admission``
bounds a chat payload against a consumed backend's context admission
and raises ``ContextOverflow`` in-process, and the token governor
trims slots -- but neither is this process's memory admission, neither
produces a schema refusal object, and neither is re-labelled as one
here. See the conformance note's Rúnmál-specific gaps.)

Usage:
    python3 scripts/memory_status_report.py [--pid PID] [--port 8098]
        [--proc-root /proc] [--pretty]

Without --pid, the root PID is discovered first as the process
listening on --port (default 8098, ``runmal.__main__:DEFAULT_PORT``)
by matching socket inodes in /proc/net/tcp* against /proc/<pid>/fd,
and failing that by scanning /proc cmdlines for Rúnmál's own entry
points (pyproject [project.scripts]: runmal / runmal-webface /
runmal-launcher, or the equivalent -m runmal.* module forms) and
taking a tree root (a matched process whose parent is not itself a
Rúnmál process; smallest PID wins ties -- engine and webface are
separate roots, so use --pid or --port to choose deliberately).
Both roads are read-only.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

SCHEMA_VERSION = "1.0"
PRODUCER = "runmal-memory-status-reporter"
MAX_PROCESSES = 32  # bounded: root + descendants, hard cap (schema 2.8 spirit)
MAX_CONNECTIONS = 16  # bounded per process

KNOWN_REFUSAL_CATEGORIES = (
    "stale_lease",
    "no_snapshot",
    "forecast_overflow",
    "exceeds_headroom",
    "byte_class_driver",
    "byte_class_system",
    "op_rate",
    "circuit_open",
    "retirement_refused",
    "generation_stale",
    "state_error",
)

# Rúnmál entry points (pyproject.toml [project.scripts]) and their
# module forms. Matched against whole cmdline tokens / token suffixes.
# "runmal-wake.py" (the wake helper) is deliberately NOT an entry
# point: it is not the hall.
ENTRY_TOKENS = (
    "runmal", "runmal-webface", "runmal-launcher",
    "runmal.__main__", "runmal.webface", "runmal.launcher.__main__",
)

# Well-known ports of services Rúnmál itself serves or consumes, for
# labelling observed connections only (never for inventing one).
# 8098: the engine (runmal.__main__:DEFAULT_PORT); 11434: Ollama's
# default (src/runmal/backends/ollama.py, embeddings.py).
KNOWN_REMOTE_PORTS = {
    8098: "runmal_engine",
    11434: "ollama_default",
}

DECLARED_ABSENCES = (
    "boot_generation_uint64: no lease-carrying surface; boot_id reported verbatim as a string instead",
    "controller_generation: no issuing controller/governor",
    "owner_scope_lease: no leases are issued; owner_scope names the observed tree only",
    "request_nonce: no lease requests",
    "freshness_window_ms: no admission freshness bound exists",
    "accounting_states_other_than_resident_estimate: Rúnmál keeps no seven-state counters (schema 2.4 subset declared: resident_estimate only, labelled an estimate)",
    "http_status_memory_counters: the engine's HTTP surfaces expose no memory data (/healthz returns status+version; /api/v1/status returns status+version+auth, src/runmal/app.py); this reporter is /proc-only by necessity",
    "memory_subsystem_counters: src/runmal/memory (RAG service, sqlite-vec vector store, nucleus, graph) keeps counters in-process and in its SQLite data directory; no /proc, socket, or HTTP surface exposes document counts, index sizes, or cache sizes for a running engine, and data-directory file sizes are filesystem facts, not process observations",
    "token_budget_governor: src/runmal/prompt/governor.py budgets prompt TOKENS and trims slots by policy; not byte memory, not admission, no schema surface",
    "pressure_rung: no pressure policy (schema 2.5 ABSENT for this producer class)",
    "byte_class_table: no byte classes, backends, or device GUID charges (schema 2.6 ABSENT); no grand total is computed or exposed",
    "reclaim_and_trim_counters: no pagepool (schema 2.7 ABSENT)",
    "fence_counters: no fence interface (schema 2.7 ABSENT)",
    "retirement_counters: no retirement ledger (schema 2.7 ABSENT)",
    "op_rate_counters: no operation-rate budget (schema 2.7 ABSENT)",
    "gpu_circuit_state: no GPU admission circuit (schema 2.7 ABSENT)",
    "backend_internals: Rúnmál consumes external inference backends (Ollama, Aesir, OpenAI-compatible) over HTTP; their memory state is theirs to report -- this reporter emits consumer observations (live connections) only",
    "refusal_object: Rúnmál issues no memory refusals; empty form emitted (refusals == []). The client-side Aesir admission check (src/runmal/backends/aesir.py check_admission -> ContextOverflow) bounds a payload against a consumed backend's context admission and the token governor trims slots; neither is this process's memory admission and neither is re-labelled as a schema refusal",
)


# --------------------------------------------------------------------------
# Refusal-object helpers (schema section 3, consumer side)
# --------------------------------------------------------------------------

def classify_refusal(obj):
    """Return a schema-conforming view of a refusal object.

    Unknown categories map to ``state_error`` with the original ``reason``
    preserved verbatim (schema section 1). An unrecognised major schema
    version is a ``state_error``, never a silent downgrade. Known objects
    pass through unchanged; unknown *fields* are ignored by callers, not
    treated as errors.
    """
    if not isinstance(obj, dict):
        return {"schema_version": SCHEMA_VERSION, "category": "state_error",
                "reason": "refusal_not_an_object", "retry_category": "terminal"}
    version = str(obj.get("schema_version", ""))
    major = version.split(".", 1)[0]
    if major != "1":
        return {"schema_version": SCHEMA_VERSION, "category": "state_error",
                "reason": str(obj.get("reason", "")),
                "retry_category": "terminal",
                "rejected_schema_version": version}
    if obj.get("category") not in KNOWN_REFUSAL_CATEGORIES:
        mapped = dict(obj)
        mapped["category"] = "state_error"
        return mapped
    return obj


def accepts_schema_version(version):
    """Admission-side check: only major version 1 is implemented."""
    return str(version).split(".", 1)[0] == "1"


# --------------------------------------------------------------------------
# /proc readers (all read-only; missing data -> None, never guessed)
# --------------------------------------------------------------------------

def _read_text(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return None


def _parse_kb(text, key):
    if text is None:
        return None
    for line in text.splitlines():
        if line.startswith(key + ":"):
            parts = line.split()
            try:
                return int(parts[1]) * 1024
            except (IndexError, ValueError):
                return None
    return None


def _cmdline_tokens(proc_root, pid):
    raw = _read_text(os.path.join(proc_root, str(pid), "cmdline"))
    if not raw:
        return []
    return [tok for tok in raw.split("\x00") if tok]


def _is_runmal_cmdline(tokens):
    for tok in tokens:
        base = tok.rsplit("/", 1)[-1]
        if base in ENTRY_TOKENS or tok in ENTRY_TOKENS:
            return True
    return False


def _ppid_of(proc_root, pid):
    stat = _read_text(os.path.join(proc_root, str(pid), "stat"))
    if stat is None:
        return None
    try:
        rparen = stat.rindex(")")
        return int(stat[rparen + 2:].split()[1])
    except (ValueError, IndexError):
        return None


def discover_runmal_root(proc_root):
    """Tree root of a running Rúnmál process, found by cmdline scan.

    A root is a Rúnmál-entry process whose parent is not itself a
    Rúnmál-entry process. Engine and webface are independent roots in
    the reference deployment; the smallest PID wins ties, so use
    --pid or --port when the choice matters. Returns None when no
    Rúnmál process is running.
    """
    try:
        pids = sorted(int(n) for n in os.listdir(proc_root) if n.isdigit())
    except OSError:
        return None
    runmal_pids = set()
    for pid in pids:
        if _is_runmal_cmdline(_cmdline_tokens(proc_root, pid)):
            runmal_pids.add(pid)
    for pid in sorted(runmal_pids):
        if _ppid_of(proc_root, pid) not in runmal_pids:
            return pid
    return None


def read_socket_table(proc_root):
    """inode -> (remote_ip, remote_port, state) from /proc/net/tcp{,6}."""
    table = {}
    for name, v6 in (("tcp", False), ("tcp6", True)):
        text = _read_text(os.path.join(proc_root, "net", name))
        if not text:
            continue
        for line in text.splitlines()[1:]:
            parts = line.split()
            if len(parts) <= 9:
                continue
            remote = parts[2]
            state = parts[3]
            inode = parts[9]
            try:
                addr_hex, port_hex = remote.rsplit(":", 1)
                port = int(port_hex, 16)
            except ValueError:
                continue
            table[inode] = (_decode_addr(addr_hex, v6), port, state)
    return table


def _decode_addr(addr_hex, v6):
    try:
        raw = bytes.fromhex(addr_hex)
    except ValueError:
        return addr_hex
    if not v6 and len(raw) == 4:
        return ".".join(str(b) for b in reversed(raw))
    if v6 and len(raw) == 16:
        # /proc prints four little-endian 32-bit words.
        words = [raw[i:i + 4][::-1] for i in range(0, 16, 4)]
        flat = b"".join(words)
        groups = [flat[i:i + 2].hex() for i in range(0, 16, 2)]
        return ":".join(groups)
    return addr_hex


def read_process_connections(proc_root, pid, socket_table):
    """Established outbound TCP connections of one process.

    Consumer observations only: the remote endpoint of a connection
    the process itself holds open, labelled with the well-known
    service where the port is one of Rúnmál's own known ports.
    Bounded at MAX_CONNECTIONS.
    """
    fd_dir = os.path.join(proc_root, str(pid), "fd")
    try:
        fds = sorted(os.listdir(fd_dir))
    except OSError:
        return []
    out = []
    seen = set()
    for fd in fds:
        try:
            target = os.readlink(os.path.join(fd_dir, fd))
        except OSError:
            continue
        if not (target.startswith("socket:[") and target.endswith("]")):
            continue
        inode = target[8:-1]
        if inode in seen:
            continue
        seen.add(inode)
        entry = socket_table.get(inode)
        if entry is None:
            continue
        remote_ip, remote_port, state = entry
        if state != "01":  # ESTABLISHED only; listeners are not backends
            continue
        obs = {
            "remote_ip": remote_ip,
            "remote_port": remote_port,
            "relationship": "consumer_observation",
            "source": "/proc/<pid>/fd + /proc/net/tcp*",
        }
        label = KNOWN_REMOTE_PORTS.get(remote_port)
        if label:
            obs["remote_service"] = label
        out.append(obs)
        if len(out) >= MAX_CONNECTIONS:
            break
    return out


def read_process(proc_root, pid, socket_table):
    """One process observation, or None if the process is gone."""
    base = os.path.join(proc_root, str(pid))
    status = _read_text(os.path.join(base, "status"))
    if status is None:
        return None
    stat = _read_text(os.path.join(base, "stat"))
    ppid = None
    comm = None
    if stat is not None:
        # comm is parenthesised and may contain spaces/parens: split on last ')'
        try:
            lparen = stat.index("(")
            rparen = stat.rindex(")")
            comm = stat[lparen + 1:rparen]
            ppid = int(stat[rparen + 2:].split()[1])
        except (ValueError, IndexError):
            pass
    name = None
    for line in status.splitlines():
        if line.startswith("Name:"):
            name = line.split(":", 1)[1].strip()
            break
    tokens = _cmdline_tokens(proc_root, pid)
    obs = {
        "pid": pid,
        "ppid": ppid,
        "comm": comm or name,
        "cmdline": " ".join(tokens) or None,
        "is_runmal_entry": _is_runmal_cmdline(tokens),
        "rss_bytes": _parse_kb(status, "VmRSS"),
        "rss_is_estimate": True,
        "rss_source": "/proc/<pid>/status VmRSS",
        "drm_clients": read_fdinfo_clients(base),
        "connections": read_process_connections(proc_root, pid, socket_table),
    }
    return obs


def read_fdinfo_clients(proc_pid_dir):
    """Per-client DRM totals the driver itself attributes to this process.

    fdinfo entries are deduped by drm-client-id (several fds can name the
    same client; summing them would double-count). Values keep the
    driver's own key names, converted KiB -> bytes where the unit is KiB.
    Returns a bounded list (at most 8 clients).
    """
    fdinfo_dir = os.path.join(proc_pid_dir, "fdinfo")
    try:
        names = sorted(os.listdir(fdinfo_dir))
    except OSError:
        return []
    clients = {}
    for name in names:
        text = _read_text(os.path.join(fdinfo_dir, name))
        if not text or "drm-client-id" not in text:
            continue
        fields = {}
        for line in text.splitlines():
            if ":" not in line:
                continue
            key, _, rest = line.partition(":")
            fields[key.strip()] = rest.strip()
        client_id = fields.get("drm-client-id")
        if client_id is None or client_id in clients:
            continue
        entry = {"client_id": client_id, "source": "/proc/<pid>/fdinfo"}
        if "drm-driver" in fields:
            entry["driver"] = fields["drm-driver"]
        if "drm-pdev" in fields:
            entry["pdev"] = fields["drm-pdev"]
        for key, value in fields.items():
            if key.startswith("drm-") and key not in (
                    "drm-driver", "drm-pdev", "drm-client-id"):
                parts = value.split()
                try:
                    number = int(parts[0])
                except (IndexError, ValueError):
                    continue
                if len(parts) > 1 and parts[1] == "KiB":
                    entry[key + "_bytes"] = number * 1024
                else:
                    entry[key] = number
            elif "-alloc" in key:  # e.g. amdxdna heap counters, "3082 MiB"
                parts = value.split()
                try:
                    number = int(parts[0])
                except (IndexError, ValueError):
                    continue
                if len(parts) > 1 and parts[1] == "KiB":
                    entry[key + "_bytes"] = number * 1024
                elif len(parts) > 1 and parts[1] == "MiB":
                    entry[key + "_bytes"] = number * 1024 * 1024
        clients[client_id] = entry
        if len(clients) >= 8:
            break
    return list(clients.values())


def discover_children(proc_root, pid):
    """Direct children via /proc/<pid>/task/*/children (read-only)."""
    children = set()
    task_dir = os.path.join(proc_root, str(pid), "task")
    try:
        tids = os.listdir(task_dir)
    except OSError:
        tids = []
    for tid in tids:
        text = _read_text(os.path.join(task_dir, tid, "children"))
        if text:
            for token in text.split():
                try:
                    children.add(int(token))
                except ValueError:
                    pass
    return sorted(children)


def collect_tree(proc_root, root_pid, socket_table):
    """Root + descendants, breadth-first, hard-capped at MAX_PROCESSES."""
    order = []
    seen = set()
    queue = [root_pid]
    while queue and len(order) < MAX_PROCESSES:
        pid = queue.pop(0)
        if pid in seen:
            continue
        seen.add(pid)
        obs = read_process(proc_root, pid, socket_table)
        if obs is None:
            continue
        order.append(obs)
        queue.extend(discover_children(proc_root, pid))
    return order


def discover_pid_by_port(proc_root, port):
    """PID listening on a TCP port, from /proc/net/tcp* + fd inode match."""
    port_hex = format(port, "04X")
    inodes = set()
    for name in ("tcp", "tcp6"):
        text = _read_text(os.path.join(proc_root, "net", name))
        if not text:
            continue
        for line in text.splitlines()[1:]:
            parts = line.split()
            if len(parts) > 9 and parts[3] == "0A":  # LISTEN
                if parts[1].rsplit(":", 1)[-1].upper() == port_hex:
                    inodes.add(parts[9])
    if not inodes:
        return None
    try:
        pids = [int(n) for n in os.listdir(proc_root) if n.isdigit()]
    except OSError:
        return None
    for pid in sorted(pids):
        fd_dir = os.path.join(proc_root, str(pid), "fd")
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        for fd in fds:
            try:
                target = os.readlink(os.path.join(fd_dir, fd))
            except OSError:
                continue
            if target.startswith("socket:[") and target[8:-1] in inodes:
                return pid
    return None


def read_meminfo(proc_root):
    text = _read_text(os.path.join(proc_root, "meminfo"))
    if text is None:
        return {}
    out = {}
    for key in ("MemTotal", "MemAvailable"):
        value = _parse_kb(text, key)
        if value is not None:
            out[key] = value
    return out


def read_psi_memory(proc_root):
    text = _read_text(os.path.join(proc_root, "pressure", "memory"))
    if text is None:
        return {}
    out = {}
    for line in text.splitlines():
        parts = line.split()
        if not parts:
            continue
        kind = parts[0]
        for token in parts[1:]:
            if "=" in token:
                key, _, value = token.partition("=")
                try:
                    out["psi_memory_%s_%s" % (kind, key)] = (
                        int(value) if key == "total" else float(value))
                except ValueError:
                    pass
    return out


def read_monotonic_ms(proc_root):
    text = _read_text(os.path.join(proc_root, "uptime"))
    if text:
        try:
            return int(float(text.split()[0]) * 1000)
        except (ValueError, IndexError):
            pass
    return None


# --------------------------------------------------------------------------
# Status builder
# --------------------------------------------------------------------------

def build_status(pid, proc_root="/proc"):
    socket_table = read_socket_table(proc_root)
    tree = collect_tree(proc_root, pid, socket_table)
    if not tree:
        raise LookupError("no such process: %d" % pid)
    root = tree[0]
    children = tree[1:]
    tree_rss = sum(o["rss_bytes"] or 0 for o in tree)

    meminfo = read_meminfo(proc_root)
    psi = read_psi_memory(proc_root)
    monotonic_ms = read_monotonic_ms(proc_root)
    boot_id = _read_text(os.path.join(
        proc_root, "sys", "kernel", "random", "boot_id"))

    processes = []
    backend_observations = []
    for index, obs in enumerate(tree):
        entry = {
            "pid": obs["pid"],
            "ppid": obs["ppid"],
            "role": "root" if index == 0 else "child",
            "comm": obs["comm"],
            "cmdline": obs["cmdline"],
            "is_runmal_entry": obs["is_runmal_entry"],
            "resident_estimate_bytes": obs["rss_bytes"],
            "resident_estimate_is_estimate": True,
            "resident_estimate_source": obs["rss_source"],
        }
        if obs["drm_clients"]:
            entry["drm_clients"] = obs["drm_clients"]
        processes.append(entry)
        for conn in obs["connections"]:
            backend_observations.append(dict(conn, pid=obs["pid"]))

    doc = {
        "schema_version": SCHEMA_VERSION,
        "producer": PRODUCER,
        # The reporter's source sequence is the host monotonic sample
        # instant: monotonically increasing across samples on one boot,
        # never a wall-clock age claim (schema 2.3).
        "source_sequence": monotonic_ms,
        "sampled_at_monotonic_ms": monotonic_ms,
        "snapshot_flags": ["approximate"],
        "owner_scope": "runmal-process-tree",
        "boot_id": boot_id.strip() if boot_id else None,
        "boot_id_source": "/proc/sys/kernel/random/boot_id",
        "root_pid": root["pid"],
        "resident_estimate_bytes": root["rss_bytes"],
        "resident_estimate_is_estimate": True,
        "tree_process_count": len(tree),
        "tree_resident_estimate_bytes": tree_rss,
        "tree_resident_estimate_is_estimate": True,
        "child_count": len(children),
        "processes": processes,
        # Consumer relationship to external backends (Ollama / Aesir /
        # OpenAI-compatible inference + embedding endpoints), observed
        # from live connections only. Empty when no backend connection
        # is open at sample time -- an honest absence, not a claim
        # that no backend is configured.
        "backend_relationship": "consumer",
        "backend_observations": backend_observations,
        "platform_observations": {
            "host_mem_total_bytes": meminfo.get("MemTotal"),
            "host_mem_available_bytes": meminfo.get("MemAvailable"),
            "host_mem_source": "/proc/meminfo",
            **psi,
            "psi_source": "/proc/pressure/memory",
        },
        "refusals": [],
        "refusal_capability": "absent_no_memory_admission",
        "declared_absences": list(DECLARED_ABSENCES),
    }
    # field_count: top-level scalar fields (schema 2.1) in this document.
    doc["field_count"] = sum(
        1 for value in doc.values()
        if isinstance(value, (str, int, float, bool)) or value is None) + 1
    return doc


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--pid", type=int, default=None,
                        help="Rúnmál root PID (default: discover)")
    parser.add_argument("--port", type=int, default=8098,
                        help="engine port for discovery (default 8098, "
                             "runmal.__main__:DEFAULT_PORT)")
    parser.add_argument("--proc-root", default="/proc")
    parser.add_argument("--pretty", action="store_true")
    args = parser.parse_args(argv)

    pid = args.pid
    if pid is None:
        pid = discover_pid_by_port(args.proc_root, args.port)
    if pid is None:
        pid = discover_runmal_root(args.proc_root)
    if pid is None:
        print("no Rúnmál process found (port %d listener or Rúnmál "
              "entry-point cmdline)" % args.port, file=sys.stderr)
        return 2
    try:
        doc = build_status(pid, args.proc_root)
    except LookupError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    json.dump(doc, sys.stdout, indent=2 if args.pretty else None,
              sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
