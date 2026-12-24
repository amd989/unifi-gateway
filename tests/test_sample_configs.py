# -*- coding: utf-8 -*-
"""The sample configs have to work with every option switched on: the parser has no comments after a value."""
import configparser
import pathlib
import re

import pytest

SAMPLES = sorted((pathlib.Path(__file__).parent.parent / 'conf').glob('unifi-gateway*.sample.conf'))


def test_samples_found():
    assert len(SAMPLES) >= 3


@pytest.mark.parametrize('path', SAMPLES, ids=lambda p: p.name)
def test_no_comment_ends_up_in_a_value(path):
    text = re.sub(r'^# (\[\w+\]|\w+ =)', r'\1', path.read_text(encoding='utf-8'), flags=re.M)
    config = configparser.RawConfigParser()     # as unifi_gateway.py reads it
    config.read_string(text)
    values = {f'[{s}] {k}': v for s in config.sections() for k, v in config.items(s)}
    assert values
    assert {k: v for k, v in values.items() if re.search(r'(^|\s)[;#]', v)} == {}
