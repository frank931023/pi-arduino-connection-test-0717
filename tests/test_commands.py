"""
The command catalogs (commands.py) against the carts' firmware command list: every cart
offers exactly its firmware's commands, with the documented limits.
"""
import re

import pytest

import commands


def offered(cart):
    """Every command name a cart's catalog can send (moves by their prefix)."""
    names = set()
    for g in commands.CARTS[cart]['groups']:
        names |= {a['cmd'] for a in g['actions']}
        names |= {g[kind]['prefix'] for kind in commands.MOVE_KINDS if kind in g}
    return names


def rail(axis):
    return {f'S{axis}{suffix}' for suffix in ('H', 'P', 'MA', 'MR')}


# From the firmware command list, minus the calibrate commands and EWC (custom command box
# only) and "?" (the rig-name query every Pi sends on its own for its status).
FIRMWARE = {
    'camera-lift': {'EGP', 'ESP', 'SXH', 'SXML', 'SXMR', 'SXP'},
    'ceiling': rail('X') | rail('Y') | rail('Z') | {'RH', 'RM', 'RP', 'ERC'},
    'dixie': {'RP', 'RT', 'RB', 'RH'} | rail('Y'),
    'hat': rail('X') | rail('Y') | rail('Z') | {'RH', 'RP', 'RM'},
    'table': {'TP', 'TO', 'TF', 'TH', 'ERC'} | rail('Y'),
}
CALIBRATE = {'SXC', 'SYC', 'SZC', 'RC', 'TC'}


def test_there_is_a_catalog_for_every_kind_of_cart():
    assert set(commands.CARTS) == set(FIRMWARE)


@pytest.mark.parametrize('cart', list(commands.CARTS))
def test_each_cart_offers_exactly_its_firmwares_commands(cart):
    assert offered(cart) == FIRMWARE[cart]


@pytest.mark.parametrize('cart', list(commands.CARTS))
def test_no_cart_has_a_calibrate_button(cart):
    actions = [a for g in commands.CARTS[cart]['groups'] for a in g['actions']]
    assert not {a['cmd'] for a in actions} & CALIBRATE
    assert not [a for a in actions if 'calibrat' in a['label'].lower()]


# The firmware's queries: they only answer. Every other button moves something, and the UIs
# ask before sending it, so a moving command must never be flagged as a query.
QUERIES = {'SXP', 'SYP', 'SZP', 'RP', 'EGP', 'TP', 'ERC'}


@pytest.mark.parametrize('cart', list(commands.CARTS))
def test_only_the_firmwares_queries_are_flagged_as_queries(cart):
    actions = [a for g in commands.CARTS[cart]['groups'] for a in g['actions']]
    assert {a['cmd'] for a in actions if a.get('query')} == offered(cart) & QUERIES


@pytest.mark.parametrize('cart', list(commands.CARTS))
def test_home_sequence_only_uses_commands_the_cart_has(cart):
    sequence = commands.CARTS[cart]['home_sequence']
    assert sequence and set(sequence) <= offered(cart)
    assert all(re.fullmatch(r'[A-Z]+H', cmd) for cmd in sequence)


@pytest.mark.parametrize('cart', list(commands.CARTS))
def test_no_command_is_offered_twice(cart):
    names = []
    for g in commands.CARTS[cart]['groups']:
        names += [a['cmd'] for a in g['actions']]
        names += [g[kind]['prefix'] for kind in commands.MOVE_KINDS if kind in g]
    assert len(names) == len(set(names))


def test_nothing_of_the_old_firmware_is_left():
    every = set().union(*(offered(c) for c in commands.CARTS))
    assert not every & {'SXM', 'SYM', 'SZM', 'TM', 'L0', 'L1', 'L2', 'L3', 'EWC'}


@pytest.mark.parametrize('prefix, low, high, unit', [
    ('ESP', 82, 182, 'cm'),
    ('TO', 725, 775, 'mm'),
    ('RM', -180, 180, '°'),
])
def test_documented_limits_are_on_the_moves(prefix, low, high, unit):
    moves = [g[k] for c in commands.CARTS.values() for g in c['groups'] for k in commands.MOVE_KINDS
             if k in g and g[k]['prefix'] == prefix]
    assert moves and all((m['min'], m['max'], m['unit']) == (low, high, unit) for m in moves)


def test_rails_have_an_absolute_and_a_relative_move():
    group = commands.rail('Z')
    assert group['move']['prefix'] == 'SZMA' and group['move_by']['prefix'] == 'SZMR'


def test_catalog_fills_in_every_timeout():
    body = commands.catalog('table', 130)
    entries = [a for g in body['groups'] for a in g['actions']]
    entries += [g[k] for g in body['groups'] for k in commands.MOVE_KINDS if k in g]
    assert all(e['timeout'] > 0 for e in entries)
    assert next(a for a in entries if a.get('cmd') == 'TP')['timeout'] == commands.QUERY_TIMEOUT
    assert next(a for a in entries if a.get('cmd') == 'TH')['timeout'] == 130


def test_catalog_does_not_change_the_shared_groups():
    commands.catalog('hat', 130)
    assert 'timeout' not in commands.CARTS['hat']['groups'][0]['move']
