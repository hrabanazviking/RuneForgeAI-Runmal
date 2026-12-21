"""Fixture tests for scripts/memory_status_report.py (Strix Study F4b).

Synthetic /proc trees only -- no live Rúnmál process is started or
required. Runs anywhere with the repo's pytest convention:

    python3 -m pytest tests/test_memory_status_report.py
"""

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import memory_status_report as msr  # noqa: E402

BOOT_ID = "11111111-2222-3333-4444-555555555555"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _stat(pid: int, comm: str, ppid: int) -> str:
    # pid (comm) state ppid ... -- parser reads ppid after the last ')'
    return "%d (%s) S %d %d 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0\n" % (
        pid, comm, ppid, pid)


def build_proc(root: Path, with_backend: bool = True) -> Path:
    """Root 100 = runmal serve (listener on 8098 + optional established
    connection to Ollama on 11434); child 101 = a worker; sibling root
    102 = the webface (parent 1); 103 = runmal-wake.py (NOT an entry).
    """
    _write(root / "sys/kernel/random/boot_id", BOOT_ID + "\n")
    _write(root / "meminfo",
           "MemTotal:       1000000 kB\nMemAvailable:    500000 kB\n")
    _write(root / "pressure/memory",
           "some avg10=0.00 avg60=0.00 avg300=0.00 total=1234\n"
           "full avg10=0.00 avg60=0.00 avg300=0.00 total=567\n")
    _write(root / "uptime", "1000.00 900.00\n")
    tcp = ["  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode"]
    # listener on 8098 (0x1FA2), inode 1111
    tcp.append("   0: 0100007F:1FA2 00000000:0000 0A 00000000:00000000 "
               "00:00000000 00000000     0        0 1111 1 0000000000000000 100 0 0 10 0")
    if with_backend:
        # established 127.0.0.1:* -> 127.0.0.1:11434 (0x2CAA), inode 2222
        tcp.append("   1: 0100007F:C000 0100007F:2CAA 01 00000000:00000000 "
                   "00:00000000 00000000     0        0 2222 1 0000000000000000 100 0 0 10 0")
    _write(root / "net/tcp", "\n".join(tcp) + "\n")
    _write(root / "net/tcp6",
           "  sl  local_address                         remote_address                        st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n")

    for pid, comm, ppid, rss_kb, cmdline in (
        (100, "runmal", 1, 10240,
         "/home/x/runmal/.venv/bin/runmal\x00serve\x00--port\x008098\x00"),
        (101, "python3", 100, 20480,
         "/usr/bin/python3\x00-m\x00runmal.worker\x00"),
        (102, "python", 1, 5120,
         "/home/x/venv/bin/python\x00-m\x00runmal.webface\x00--port\x008195\x00"),
        (103, "python3", 1, 1024,
         "/usr/bin/python3\x00/home/x/.local/bin/runmal-wake.py\x00"),
    ):
        base = root / str(pid)
        _write(base / "status",
               "Name:\t%s\nVmRSS:\t%d kB\n" % (comm, rss_kb))
        _write(base / "stat", _stat(pid, comm, ppid))
        _write(base / "cmdline", cmdline)
        (base / "fdinfo").mkdir(parents=True, exist_ok=True)
        (base / "fd").mkdir(parents=True, exist_ok=True)
    _write(root / "100/task/100/children", "101\n")
    _write(root / "101/task/101/children", "")
    _write(root / "102/task/102/children", "")
    _write(root / "103/task/103/children", "")
    os.symlink("socket:[1111]", root / "100/fd/3")
    if with_backend:
        os.symlink("socket:[2222]", root / "100/fd/4")
    return root


@pytest.fixture()
def proc(tmp_path: Path) -> Path:
    return build_proc(tmp_path / "proc")


def test_shape_and_estimates(proc: Path) -> None:
    doc = msr.build_status(100, str(proc))
    assert doc["schema_version"] == "1.0"
    assert doc["producer"] == "runmal-memory-status-reporter"
    assert doc["snapshot_flags"] == ["approximate"]
    assert doc["boot_id"] == BOOT_ID
    assert doc["source_sequence"] == 1000000
    assert doc["root_pid"] == 100
    assert doc["tree_process_count"] == 2
    assert doc["child_count"] == 1
    # RSS labelled an estimate at every appearance, exact fixture bytes
    assert doc["resident_estimate_bytes"] == 10240 * 1024
    assert doc["resident_estimate_is_estimate"] is True
    assert doc["tree_resident_estimate_bytes"] == (10240 + 20480) * 1024
    for entry in doc["processes"]:
        assert entry["resident_estimate_is_estimate"] is True
    assert doc["processes"][0]["is_runmal_entry"] is True
    # platform observations carry sources
    assert doc["platform_observations"]["host_mem_available_bytes"] == 500000 * 1024
    assert "psi_memory_some_total" in doc["platform_observations"]


def test_field_count_bounded(proc: Path) -> None:
    doc = msr.build_status(100, str(proc))
    assert doc["field_count"] <= 64


def test_memory_subsystem_counters_absent_and_declared(proc: Path) -> None:
    doc = msr.build_status(100, str(proc))
    assert "memory_subsystem_counters" not in doc
    assert not any(k.startswith("document_count") for k in doc)
    assert any(a.startswith("memory_subsystem_counters")
               for a in doc["declared_absences"])
    assert any(a.startswith("token_budget_governor")
               for a in doc["declared_absences"])
    assert any(a.startswith("http_status_memory_counters")
               for a in doc["declared_absences"])


def test_refusals_honest_empty_form(proc: Path) -> None:
    doc = msr.build_status(100, str(proc))
    assert doc["refusals"] == []
    assert doc["refusal_capability"] == "absent_no_memory_admission"


def test_backend_observation_is_consumer_only(proc: Path) -> None:
    doc = msr.build_status(100, str(proc))
    assert doc["backend_relationship"] == "consumer"
    obs = doc["backend_observations"]
    # exactly one: the listener socket must NOT appear as a backend
    assert len(obs) == 1
    assert obs[0]["pid"] == 100
    assert obs[0]["remote_ip"] == "127.0.0.1"
    assert obs[0]["remote_port"] == 11434
    assert obs[0]["remote_service"] == "ollama_default"
    assert obs[0]["relationship"] == "consumer_observation"


def test_no_backend_observation_when_no_connection(tmp_path: Path) -> None:
    proc = build_proc(tmp_path / "proc", with_backend=False)
    doc = msr.build_status(100, str(proc))
    assert doc["backend_observations"] == []


def test_discovery_by_port(proc: Path) -> None:
    assert msr.discover_pid_by_port(str(proc), 8098) == 100
    assert msr.discover_pid_by_port(str(proc), 9999) is None


def test_discovery_by_cmdline_finds_engine_root(proc: Path) -> None:
    # 100 (engine) and 102 (webface) are both roots; smallest PID wins.
    # 103 (runmal-wake.py) is not an entry point at all.
    assert msr.discover_runmal_root(str(proc)) == 100
    assert msr._is_runmal_cmdline(["/usr/bin/python3",
                                   "/home/x/.local/bin/runmal-wake.py"]) is False


def test_webface_is_its_own_tree(proc: Path) -> None:
    doc = msr.build_status(102, str(proc))
    assert doc["root_pid"] == 102
    assert doc["tree_process_count"] == 1
    assert doc["resident_estimate_bytes"] == 5120 * 1024


def test_missing_process(proc: Path) -> None:
    with pytest.raises(LookupError):
        msr.build_status(999, str(proc))
    assert msr.main(["--pid", "999", "--proc-root", str(proc)]) == 2


def test_unknown_category_maps_to_state_error_reason_preserved() -> None:
    out = msr.classify_refusal({
        "schema_version": "1.0", "category": "brand_new_refusal",
        "reason": "engine_said_no_verbatim",
        "retry_category": "terminal", "policy_generation": 7})
    assert out["category"] == "state_error"
    assert out["reason"] == "engine_said_no_verbatim"
    assert out["policy_generation"] == 7


def test_known_category_passes_through() -> None:
    obj = {"schema_version": "1.0", "category": "op_rate",
           "reason": "op_rate_budget_exceeded",
           "retry_category": "retry_after_deadline",
           "policy_generation": 1, "retry_after_ms": 250,
           "unknown_future_field": "ignored"}
    assert msr.classify_refusal(obj) is obj


def test_unknown_major_version_rejected_never_downgraded() -> None:
    out = msr.classify_refusal({
        "schema_version": "2.0", "category": "op_rate",
        "reason": "op_rate_budget_exceeded"})
    assert out["category"] == "state_error"
    assert out["reason"] == "op_rate_budget_exceeded"
    assert out["rejected_schema_version"] == "2.0"
    assert msr.accepts_schema_version("1.0") is True
    assert msr.accepts_schema_version("1.7") is True
    assert msr.accepts_schema_version("2.0") is False
