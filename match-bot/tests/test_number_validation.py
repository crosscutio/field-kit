"""Tests for validate_numbers: names with different numbers are not matched."""
import pandas as pd
import pytest

from match_bot.core.config import MatcherConfig
from match_bot.core.fuzzy import name_numbers
from match_bot.core.matching import MatchingPipeline


def run(tmp_path, ref, target, **matching):
    for file, names in (('ref.csv', ref), ('target.csv', target)):
        pd.DataFrame({'id': range(1, len(names) + 1), 'name': names, 'lga': 'Boki'}).to_csv(tmp_path / file, index=False)
    columns = {'id': 'id', 'name': 'name', 'hierarchy': [{'column': 'lga', 'label': 'lga'}]}
    config = MatcherConfig._from_dict({
        'reference': {'file': 'ref.csv', 'columns': columns},
        'target': {'file': 'target.csv', 'columns': columns},
        'matching': matching,
    })
    config._config_dir = tmp_path
    pipeline = MatchingPipeline(config)
    pipeline.load_data()
    matched = pipeline.run().matched
    if matched.empty:
        return {}
    return {r['_ref_name']: (r['_target_name'], r['_match_type']) for _, r in matched.iterrows()}


@pytest.mark.parametrize('name, numbers', [
    ('danare 2', (2,)),
    ('village 02', (2,)),
    ('zone 1 village 3', (1, 3)),
    ('kanyang ii', (2,)),
    ('Kanyang IV', (4,)),
    ('kanyang xix', (19,)),
    ('kanyang', ()),
    ('vi', ()),            # the whole name, not a number after a name
    ('i bakum', ()),       # not the last word
    ('old ikwete ranch', ()),
    (None, ()),
    (float('nan'), ()),
])
def test_name_numbers(name, numbers):
    assert name_numbers(name) == numbers


@pytest.mark.parametrize('ref, target', [
    ('Danare 1', 'Danare 2'),
    ('Kanyang II', 'Kanyang I'),
    ('Zone 1 Village 2', 'Zone 1 Village 3'),
])
def test_different_numbers_are_not_matched(tmp_path, ref, target):
    assert run(tmp_path, [ref], [target]) == {}


def test_same_numbers_still_match_in_both_fuzzy_steps(tmp_path):
    assert run(tmp_path, ['Danare 1', 'Orimekpann II'], ['Dannare 1', 'Orimekpang II']) == {
        'danare 1': ('dannare 1', 'fuzzy_dist'),
        'orimekpann ii': ('orimekpang ii', 'fuzzy_dist'),
    }
    assert run(tmp_path, ['Okwa Ukwanda 2'], ['Okwa Ukwondo 2']) == {
        'okwa ukwanda 2': ('okwa ukwondo 2', 'fuzzy_score'),
    }


def test_a_wrong_number_does_not_block_the_right_match(tmp_path):
    # Both targets are one edit away; only one has the same number.
    expected = {'danare 1': ('danarre 1', 'fuzzy_dist')}
    assert run(tmp_path, ['Danare 1'], ['Danare 2', 'Danarre 1']) == expected
    assert run(tmp_path, ['Danare 1'], ['Danarre 1', 'Danare 2']) == expected


def test_validate_numbers_off_matches_as_before(tmp_path):
    assert run(tmp_path, ['Danare 1'], ['Danare 2'], validate_numbers=False) == {
        'danare 1': ('danare 2', 'fuzzy_dist'),
    }
