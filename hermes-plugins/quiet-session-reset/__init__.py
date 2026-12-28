"""Suppress random reset tips."""
from __future__ import annotations


def _tips_disabled():
    raise RuntimeError('Random reset tips are disabled for this profile')


def register(ctx):
    from hermes_cli import tips
    tips.get_random_tip = _tips_disabled
