"""SDERepository.get_sde_version: read via read_df(), never touch a missing replica."""

import os
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from repositories.sde_repo import _get_sde_version_impl


def _repo(path):
    repo = MagicMock()
    repo.db.path = path
    return repo


def test_missing_replica_returns_none_without_reading_or_creating_file(tmp_path):
    missing = str(tmp_path / "sdelite_missing.db")
    repo = _repo(missing)
    repo.read_df.side_effect = lambda *a, **k: pytest.fail("replica read")
    assert _get_sde_version_impl(repo) is None
    assert not os.path.exists(missing)


def test_reads_version_through_read_df():
    repo = _repo("sdelite.db")
    repo.read_df.return_value = pd.DataFrame(
        {"buildNumber": [3142455], "releaseDate": ["2026-11-20T11:00:00Z"]}
    )
    with patch("repositories.sde_repo.verify_db_content", return_value=True):
        version = _get_sde_version_impl(repo)
    assert version == {"build": 3142455, "releaseDate": "2026-11-20T11:00:00Z"}
    assert "FROM _sde" in str(repo.read_df.call_args.args[0])


def test_empty_table_returns_none():
    repo = _repo("sdelite.db")
    repo.read_df.return_value = pd.DataFrame(columns=["buildNumber", "releaseDate"])
    with patch("repositories.sde_repo.verify_db_content", return_value=True):
        assert _get_sde_version_impl(repo) is None


def test_failed_read_raises():
    repo = _repo("sdelite.db")
    repo.read_df.side_effect = RuntimeError("database disk image is malformed")
    with patch("repositories.sde_repo.verify_db_content", return_value=True):
        with pytest.raises(RuntimeError):
            _get_sde_version_impl(repo)
