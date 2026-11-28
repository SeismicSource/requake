# -*- coding: utf8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Shared fixtures for the unit tests.

:copyright:
    2021-2026 Claudio Satriano <satriano@ipgp.fr>
:license:
    GNU General Public License v3.0 or later
    (https://www.gnu.org/licenses/gpl-3.0-standalone.html)
"""
import pytest

from requake.database.pairs import close_pair_write_connection


@pytest.fixture(autouse=True)
def _release_db_handles():
    """Close cached database handles so temp directories can be removed."""
    yield
    close_pair_write_connection()
