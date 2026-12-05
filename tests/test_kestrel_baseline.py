"""Guard against fabricated or inverted performance baselines."""
import json
from pathlib import Path


def test_baseline_validity():
    p = Path(__file__).resolve().parents[1] / 'benchmark-live-existing.json'
    data = json.loads(p.read_text())
    assert len(data) == 2
    a, b = data
    assert a['http'] == b['http'] == 200
    assert a['answer'] == b['answer']
    assert a['seconds'] == 6.227
    assert b['seconds'] == 10.397
    assert b['seconds'] > a['seconds']
