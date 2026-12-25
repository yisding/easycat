"""How many threads the smart-turn model gets on a machine or in a container."""

from __future__ import annotations

from pathlib import Path

import pytest

from easycat.smart_turn import _resources
from easycat.smart_turn._resources import _cgroup_cpu_count


@pytest.mark.parametrize(
    ("available", "expected"),
    [(1, 1), (2, 2), (4, 4), (8, 4)],
)
def test_intra_op_thread_count_respects_affinity_and_cap(
    available: int,
    expected: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        _resources.os,
        "sched_getaffinity",
        lambda _pid: set(range(available)),
        raising=False,
    )
    monkeypatch.setattr(_resources, "_cgroup_cpu_count", lambda: None)

    assert _resources._intra_op_thread_count() == expected


@pytest.mark.parametrize(
    ("quota", "expected"),
    [(1, 1), (2, 2), (8, 4), (None, 4)],
)
def test_intra_op_thread_count_respects_cgroup_quota(
    quota: int | None,
    expected: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        _resources.os,
        "sched_getaffinity",
        lambda _pid: set(range(16)),
        raising=False,
    )
    monkeypatch.setattr(_resources, "_cgroup_cpu_count", lambda: quota)

    assert _resources._intra_op_thread_count() == expected


def test_cgroup_cpu_count_reads_v2_quota(tmp_path: Path) -> None:
    (tmp_path / "cpu.max").write_text("150000 100000\n")

    assert _cgroup_cpu_count(tmp_path) == 2


def test_cgroup_cpu_count_reads_nested_v2_quota(tmp_path: Path) -> None:
    cgroup_file = tmp_path / "self.cgroup"
    cgroup_file.write_text("0::/system.slice/easycat.service\n")
    (tmp_path / "cpu.max").write_text("max 100000\n")
    service_root = tmp_path / "system.slice" / "easycat.service"
    service_root.mkdir(parents=True)
    (service_root / "cpu.max").write_text("50000 100000\n")

    assert _cgroup_cpu_count(tmp_path, cgroup_file) == 1


def test_cgroup_cpu_count_reads_v1_quota(tmp_path: Path) -> None:
    cpu_root = tmp_path / "cpu"
    cpu_root.mkdir()
    (cpu_root / "cpu.cfs_quota_us").write_text("250000\n")
    (cpu_root / "cpu.cfs_period_us").write_text("100000\n")

    assert _cgroup_cpu_count(tmp_path) == 3


def test_cgroup_cpu_count_reads_nested_v1_cpu_controller_quota(tmp_path: Path) -> None:
    cgroup_file = tmp_path / "self.cgroup"
    cgroup_file.write_text("7:cpu,cpuacct:/system.slice/easycat.service\n")
    service_root = tmp_path / "cpu,cpuacct" / "system.slice" / "easycat.service"
    service_root.mkdir(parents=True)
    (service_root / "cpu.cfs_quota_us").write_text("150000\n")
    (service_root / "cpu.cfs_period_us").write_text("100000\n")

    assert _cgroup_cpu_count(tmp_path, cgroup_file) == 2


def test_cgroup_cpu_count_uses_tightest_ancestor_quota(tmp_path: Path) -> None:
    cgroup_file = tmp_path / "self.cgroup"
    cgroup_file.write_text("0::/parent/child\n")
    parent = tmp_path / "parent"
    child = parent / "child"
    child.mkdir(parents=True)
    (parent / "cpu.max").write_text("100000 100000\n")
    (child / "cpu.max").write_text("400000 100000\n")

    assert _cgroup_cpu_count(tmp_path, cgroup_file) == 1


@pytest.mark.parametrize("quota", ["max 100000\n", "-1 100000\n", "invalid\n"])
def test_cgroup_cpu_count_ignores_unbounded_or_invalid_v2_quota(
    quota: str,
    tmp_path: Path,
) -> None:
    (tmp_path / "cpu.max").write_text(quota)

    assert _cgroup_cpu_count(tmp_path) is None
