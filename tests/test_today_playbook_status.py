from unittest.mock import Mock

from quant_system.core.config import load_config
from quant_system.live.playbook import build_action_playbook


def test_playbook_distinguishes_empty_scan_from_failed_candidate_read(tmp_path):
    cfg = load_config("config/default.yaml").model_copy(deep=True)
    cfg.system.data_dir = str(tmp_path)
    ledger = Mock()
    ledger.list_positions.return_value = []
    ledger.list_scan_jobs.side_effect = RuntimeError("unavailable")

    complete = build_action_playbook(cfg, Mock(), ledger, latest_scan={"entry_signals": []})
    assert complete["candidates_available"] is True
    assert complete["top_new_candidates"] == []
    ledger.list_scan_jobs.assert_not_called()

    fallback = build_action_playbook(cfg, Mock(), ledger)
    assert fallback["candidates_available"] is False
    assert fallback["top_new_candidates"] == []
    assert fallback["must_exit"] == []
