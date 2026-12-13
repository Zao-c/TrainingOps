'''Round 10 / A4: pin the LangGraph and checkpoint-postgres compatibility.

Why a test and not a comment
-----------------------------
langgraph/checkpoint/postgres/base.py emits a DeprecationWarning saying the
two packages are incompatible whenever the installed langgraph has major
version 0 and minor version below 5. Round 9 shipped langgraph 0.2.76, so
every PostgreSQL run printed that warning and nobody could tell a real
incompatibility from noise. Round 10 upgraded to 0.5.4 and it disappeared.

A comment would rot silently: the next requirement bump could bring the
warning back and a reader would again have to guess. These tests make the
version relationship EXECUTABLE, so a regression fails the suite instead.
'''
import importlib.metadata as md
import warnings

import pytest


def _v(pkg):
    return md.version(pkg)


def _major_minor(version):
    parts = version.split('.')
    return int(parts[0]), int(parts[1])


def test_A4a_langgraph_is_out_of_the_warned_range():
    '''checkpoint-postgres warns for langgraph 0.x with x smaller than 5.'''
    major, minor = _major_minor(_v('langgraph'))
    assert (major, minor) >= (0, 5), (
        'langgraph %s is back inside the version range that makes '
        'langgraph-checkpoint-postgres print a false incompatibility warning'
        % _v('langgraph'))


def test_A4b_importing_the_pg_checkpointer_is_warning_free():
    '''The regression this pins: importing the saver must not warn.'''
    pytest.importorskip('langgraph.checkpoint.postgres')
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always')
        import importlib
        import langgraph.checkpoint.postgres.base as base
        importlib.reload(base)
    bad = [w for w in caught
           if issubclass(w.category, DeprecationWarning)
           and 'incompatible versions of langgraph' in str(w.message)]
    assert bad == [], [str(w.message) for w in bad]


def test_A4c_postgres_saver_still_importable_and_constructible():
    '''Upgrading langgraph must not have broken the saver API we call.'''
    postgres = pytest.importorskip(
        'langgraph.checkpoint.postgres',
        reason='langgraph-checkpoint-postgres not installed')
    assert hasattr(postgres, 'PostgresSaver')
    # from_conn_string is what src/agent/checkpointer.py wraps
    assert hasattr(postgres.PostgresSaver, 'from_conn_string')


def test_A4d_declared_requirements_are_compatible_not_guessed():
    '''The installed pair must satisfy the DECLARED requirement, from METADATA.

    This is the difference between the warning going away and the packages
    actually declaring each other as compatible.
    '''
    from packaging.requirements import Requirement

    meta = md.metadata('langgraph-checkpoint-postgres')
    requires = [Requirement(r) for r in (meta.get_all('Requires-Dist') or [])]
    lg_cp = [r for r in requires if r.name == 'langgraph-checkpoint']
    assert lg_cp, 'checkpoint-postgres no longer declares a checkpoint requirement'
    spec = lg_cp[0].specifier
    installed = _v('langgraph-checkpoint')
    assert spec.contains(installed, prereleases=True), (
        'langgraph-checkpoint %s does not satisfy %s' % (installed, spec))


def test_A4e_no_unpinned_surprise_in_requirements():
    '''Every direct runtime dependency in requirements.txt must be pinned.

    Round 9 installed psycopg and alembic and forgot to pin them, so a fresh
    venv could not run the PostgreSQL or migration paths at all. Pinning is
    checked here so it cannot silently happen again.
    '''
    import os
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    path = os.path.join(root, 'requirements.txt')
    with open(path, 'r', encoding='utf-8') as fh:
        lines = [l.strip() for l in fh if l.strip() and not l.strip().startswith('#')]
    assert lines, 'requirements.txt is empty'
    unpinned = [l for l in lines if '==' not in l]
    assert unpinned == [], unpinned
