# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Utility functions for Requake.

:copyright:
    2021-2026 Claudio Satriano <satriano@ipgp.fr>
:license:
    GNU General Public License v3.0 or later
    (https://www.gnu.org/licenses/gpl-3.0-standalone.html)
"""
import logging
import os
import sys
import locale
import shutil
import hashlib
import threading
import multiprocessing
from datetime import datetime
from ..terminal import (
    ansi_enabled, error, frame, hyperlink, style, truncate_to_width,
)
from .configobj import ConfigObj, ParseError
from .configobj.validate import Validator
locale.setlocale(locale.LC_ALL, '')


_seen_msgs = set()
_LEVEL_NUMBERS = {}


def log_once(logger, level, msg, *args, **kwargs):
    """
    Log a message only once.

    A message that the logger would drop is not even formatted: the
    callers use this for conditions that repeat for every pair of a
    scan, where hashing the text costs more than the pair itself.

    :param logger: Logger object.
    :type logger: logging.Logger
    :param level: Log level.
    :type level: str
    :param msg: Message to log.
    :type msg: str
    :param args: Arguments for the message.
    :param kwargs: Keyword arguments for the message.
    """
    level_number = _LEVEL_NUMBERS.get(level)
    if level_number is None:
        if getattr(logger, level, None) is None:
            raise ValueError(f'Invalid log level: {level}')
        level_number = logging.getLevelName(level.upper())
        _LEVEL_NUMBERS[level] = level_number
    if not logger.isEnabledFor(level_number):
        return
    text = str(msg)
    digest = hashlib.blake2b(
        text.encode('utf-8'),
        digest_size=8,
    ).digest()
    if digest in _seen_msgs:
        return
    _seen_msgs.add(digest)
    getattr(logger, level)(text, *args, **kwargs)


def err_exit(msg):
    """
    Exit with error message.

    :param msg: Error message.
    :type msg: str
    """
    sys.stderr.write(error(msg, stream=sys.stderr) + '\n')
    sys.exit(1)


def parse_configspec():
    """
    Parse configuration specification file.

    :return: Configuration specification object.
    :rtype: configobj.ConfigObj
    """
    curdir = os.path.dirname(__file__)
    configspec_file = os.path.join(curdir, 'configspec.conf')
    return read_config(configspec_file)


def confirm_action(prompt, default=False):
    """
    Ask for yes/no confirmation and return True for yes.

    :param prompt: Prompt shown to the user.
    :type prompt: str
    :param default: Default answer when user provides empty input.
    :type default: bool
    :return: True if user confirms, False otherwise.
    :rtype: bool
    """
    suffix = style('[Y/n] ', 'dim') if default else style('[y/N] ', 'dim')
    answer = input(f'{style(prompt, "bold")} {suffix}').strip()
    return answer.lower() in {'y', 'yes'} if answer else default


def write_ok(filepath, force=False):
    """
    Check if a file can be written.

    :param filepath: File path.
    :type filepath: str
    :param force: Force writing.
    :type force: bool

    :return: True if file can be written, False otherwise.
    :rtype: bool
    """
    if force:
        return True
    if os.path.exists(filepath):
        return confirm_action(
            f'"{filepath}" already exists. Do you want to overwrite it?'
        )
    return True


def relative_path(path):
    """
    Return *path* relative to the current directory, when it is inside it.

    Paths outside the current directory, or on another drive (on
    Windows), are returned unchanged, so that messages are not
    cluttered with ``..`` components.

    :param path: path to convert
    :type path: str or os.PathLike

    :return: path relative to the current directory, or *path*
    :rtype: str
    """
    path = os.fspath(path)
    try:
        cwd = os.path.realpath(os.getcwd())
        absolute = os.path.realpath(os.path.abspath(path))
        relative = os.path.relpath(absolute, cwd)
    except ValueError:
        return path
    if relative == os.pardir or relative.startswith(os.pardir + os.sep):
        return path
    return relative


def format_duration(seconds):
    """
    Return a duration in seconds, with a human-readable conversion.

    Durations shorter than one minute are left as they are.
    Longer durations also show the equivalent hours, minutes and
    seconds, e.g. ``1553.1s (25m 53s)``.

    :param seconds: duration in seconds
    :type seconds: float

    :return: duration with a human-readable conversion
    :rtype: str
    """
    seconds = max(float(seconds), 0.0)
    if seconds < 60:
        return f'{seconds:.1f}s'
    minutes, secs = divmod(int(round(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    human = f'{minutes}m {secs}s'
    if hours:
        human = f'{hours}h {human}'
    return f'{seconds:.1f}s ({human})'


def write_sample_config(configspec, progname):
    """
    Write a sample configuration file.

    :param configspec: Configuration specification file.
    :type configspec: str
    :param progname: Program name.
    :type progname: str
    """
    c = ConfigObj(configspec=configspec, default_encoding='utf8')
    val = Validator()
    c.validate(val)
    c.defaults = []
    c.initial_comment = configspec.initial_comment
    c.comments = configspec.comments
    configfile = f'{progname}.conf'
    if write_ok(configfile):
        with open(configfile, 'wb') as fp:
            c.write(fp)
        print(style(f'Sample config file written to: "{configfile}"', 'green'))


def read_config(config_file, configspec=None):
    """
    Read a configuration file.

    :param config_file: Configuration file.
    :type config_file: str
    :param configspec: Configuration specification file.
    :type configspec: str
    :return: Configuration object.
    :rtype: configobj.ConfigObj
    """
    kwargs = {
        'configspec': configspec,
        'file_error': True,
        'default_encoding': 'utf8'
    }
    if configspec is None:
        kwargs.update({
            'interpolation': False,
            'list_values': False,
            '_inspec': True
        })
    try:
        config_obj = ConfigObj(config_file, **kwargs)
    except IOError as err:
        err_exit(err)
    except ParseError as err:
        msg = f'Unable to read "{config_file}": {err}'
        err_exit(msg)
    return config_obj


def validate_config(config_obj):
    """
    Validate a configuration object.

    :param config_obj: Configuration object.
    :type config_obj: configobj.ConfigObj
    """
    val = Validator()
    test = config_obj.validate(val)
    if isinstance(test, dict):
        for entry in test:
            if not test[entry]:
                sys.stderr.write(
                    f'Invalid value for "{entry}": "{config_obj[entry]}"\n')
        sys.exit(1)
    if not test:
        err_exit('No configuration value present!')


def update_config_file(config_file, configspec):
    """
    Update a configuration file to the latest version.

    :param config_file: Configuration file.
    :type config_file: str
    :param configspec: Configuration specification file.
    :type configspec: str
    """
    config_obj = read_config(config_file, configspec)
    val = Validator()
    config_obj.validate(val)
    mod_time = datetime.fromtimestamp(os.path.getmtime(config_file))
    mod_time_str = mod_time.strftime('%Y%m%d_%H%M%S')
    config_file_old = f'{config_file}.{mod_time_str}'
    should_update = confirm_action(
        f'Ok to update {config_file}?\n'
        f'(Old file will be saved as {config_file_old})'
    )
    if not should_update:
        sys.exit(0)
    config_new = ConfigObj(configspec=configspec, default_encoding='utf8')
    config_new = read_config(None, configspec)
    config_new.validate(val)
    config_new.defaults = []
    config_new.comments = configspec.comments
    config_new.initial_comment = config_obj.initial_comment
    config_new.final_comment = configspec.final_comment
    for k, v in config_obj.items():
        if k not in config_new:
            continue
        # Fix for force_list(default=None)
        if v == ['None', ]:
            v = None
        config_new[k] = v
    migrate_options = {
        # 'old_option': 'new_option',
        'waveform_data_path': 'sds_data_path',
    }
    for old_opt, new_opt in migrate_options.items():
        if old_opt in config_obj and config_obj[old_opt] != 'None':
            config_new[new_opt] = config_obj[old_opt]
    shutil.copyfile(config_file, config_file_old)
    with open(config_file, 'wb') as fp:
        config_new.write(fp)
        print(style(f'{config_file}: updated', 'green'))


def manage_uncaught_exception(exception):
    """
    Manage an uncaught exception.

    :param exception: Exception object.
    :type exception: Exception
    """
    # pylint: disable=import-outside-toplevel
    from .. import __version__
    import traceback
    import numpy as np
    import scipy as sp
    import obspy
    import matplotlib
    import pygments
    from pygments.lexers.python import PythonLexer
    from pygments.formatters.terminal import TerminalFormatter
    tb_str = ''.join(
        traceback.format_exception(
            type(exception), exception, exception.__traceback__))
    colored_tb = pygments.highlight(tb_str, PythonLexer(), TerminalFormatter())
    bug_header = style(
        "Congratulations, you've found a bug in Requake!", 'bold', 'red'
    )
    report_header = style(
        'Include the following information in your report:', 'bold'
    )
    issues_url = 'https://github.com/SeismicSource/requake/issues'
    email = 'satriano@ipgp.fr'
    issues_link = hyperlink(issues_url, stream=sys.stderr)
    email_link = hyperlink(f'mailto:{email}', email, stream=sys.stderr)
    bug_message = frame(
        f'{bug_header} 🐞\n\n'
        f'Please report it on {issues_link}\n'
        f'or by email to {email_link}.',
        stream=sys.stderr,
    )
    sys.stderr.write(
        f'\n# BEGIN TRACEBACK {"#" * 62}\n'
        f'\n{colored_tb}'
        f'\n# END TRACEBACK {"#" * 62}\n\n'
        f'{bug_message}\n\n'
        f'{report_header}\n\n'
        f'  Requake version: {__version__}\n'
        f'  Python version: {sys.version}\n'
        f'  NumPy version: {np.__version__}\n'
        f'  SciPy version: {sp.__version__}\n'
        f'  ObsPy version: {obspy.__version__}\n'
        f'  Matplotlib version: {matplotlib.__version__}\n'
        f'  Platform: {sys.platform}\n'
        f'  Command line: {" ".join(sys.argv)}\n'
        f'  Error message: {str(exception)}\n'
        '\n'
        'Also, please copy and paste the traceback above in your report.\n\n'
        'Thank you for your help!\n\n'
    )
    sys.exit(1)


# ---------------------------------------------------------------------------
#  Terminal progress utilities
# ---------------------------------------------------------------------------

_SPINNER_FRAMES = ('⠋', '⠙', '⠹', '⠸', '⠼', '⠴', '⠦', '⠧', '⠇', '⠏')


def status(msg):
    """Print a progress message to stderr."""
    print(style(msg, 'dim', stream=sys.stderr), file=sys.stderr)
    sys.stderr.flush()


# Maximum time (in seconds) to wait for an aborted operation to stop, so
# that it can release its resources (e.g. close its database connection)
# before the process exits.
ABORT_JOIN_TIMEOUT_S = 5.0

_abort_requested = False


def request_abort(abort=True):
    """
    Request (or clear) a pending abort.

    Long-running operations poll this flag — including through a SQLite
    progress handler — and stop as soon as possible. Note that the flag
    is global: while it is set, every running database query is
    interrupted, so callers that abort a single operation must clear it
    once that operation has stopped (see :func:`abort_operation`).

    :param abort: whether an abort is requested
    :type abort: bool
    """
    global _abort_requested  # pylint: disable=global-statement
    _abort_requested = abort


def abort_requested():
    """
    Return True when an abort has been requested.

    :return: whether an abort is pending
    :rtype: bool
    """
    return _abort_requested


def abort_operation(thread):
    """
    Request the operation running in *thread* to stop and wait for it.

    Waiting gives the operation the chance to release its resources
    (e.g. close its database connection, so that no ``-wal``/``-shm``
    files are left behind). The abort request is cleared before
    returning, since the process might keep running (e.g. after a pager
    popup has been cancelled).

    :param thread: the thread running the operation to abort
    :type thread: threading.Thread
    """
    request_abort()
    thread.join(timeout=ABORT_JOIN_TIMEOUT_S)
    request_abort(False)


def _terminal_columns(stream=None):
    """
    Return the number of columns of the terminal running *stream*.

    :param stream: stream to query (defaults to ``sys.stderr``)
    :type stream: io.TextIOBase

    :return: number of columns, or None when it cannot be determined
    :rtype: int or None
    """
    stream = sys.stderr if stream is None else stream
    try:
        return os.get_terminal_size(stream.fileno()).columns
    except (AttributeError, ValueError, OSError):
        return None


def _clear_spinner_line(stream, erase_line):
    """Clear the current spinner line on *stream*."""
    if erase_line:
        print('\r' + erase_line, file=stream, end='')
    else:
        print('\r  \r', file=stream, end='')
    stream.flush()


def _stderr_is_terminal():
    """Return whether stderr is an interactive terminal."""
    try:
        return bool(sys.stderr.isatty())
    except (AttributeError, ValueError):
        return False


def _spinner_label(message):
    """
    Return *message*, truncated to the width of the terminal on stderr.

    :param message: message to display
    :type message: str

    :return: the message, truncated if the terminal width is known
    :rtype: str
    """
    columns = _terminal_columns()
    if columns is not None and columns > 1:
        return truncate_to_width(message, columns - 1)
    return message


def _print_spinner_message(message):
    """Print the spinner message on its own line, on stderr."""
    print(
        style(_spinner_label(message), 'dim', stream=sys.stderr),
        file=sys.stderr,
    )
    sys.stderr.flush()


def run_with_spinner(message, func):
    r"""Run *func* in a thread, showing a braille spinner on stderr.

    *message* is printed on its own line, truncated to the terminal
    width, and the spinner animates on the line below it.  A spinner
    line holding only a braille frame cannot be wrapped by the
    terminal, so resizing the terminal while the operation runs cannot
    leave copies of old frames on the screen.  The terminal cursor is
    hidden while the spinner runs, so that it does not sit right after
    the braille frame.  When the operation completes both lines are
    cleared, unless the terminal was resized: in that case the message
    line may have been rewrapped and is left in place.  ``Ctrl+C`` is
    handled so the terminal is left in a clean state.

    The spinner is animated only in the main process and only when
    stderr is an interactive terminal.  Otherwise *message* is printed
    once and *func* is run in place: no spinner frames are written to
    the output file of a batch scheduler, or to the terminal output of
    the parallel workers.
    """
    if multiprocessing.current_process().name != 'MainProcess':
        return func()
    if not _stderr_is_terminal():
        _print_spinner_message(message)
        return func()
    done = threading.Event()
    errors = [None]
    result = [None]

    def _target():
        try:
            result[0] = func()
        except Exception as exc:  # pylint: disable=broad-except
            errors[0] = exc
        finally:
            done.set()

    thread = threading.Thread(target=_target, daemon=True)
    thread.start()

    # Print the message on its own line, so that the animated line only
    # holds the braille frame. Truncate to one column less than the
    # terminal width, so that the message always occupies a known
    # number of rows (one).
    columns = _terminal_columns()
    _print_spinner_message(message)

    erase_line = (
        '\x1b[2K' if ansi_enabled(sys.stderr) else None
    )
    hide_cursor = '\x1b[?25l' if erase_line else None
    show_cursor = '\x1b[?25h' if erase_line else None
    if hide_cursor:
        print(hide_cursor, file=sys.stderr, end='')
        sys.stderr.flush()
    resized = False
    i = 0
    try:
        while not done.wait(0.1):
            if _terminal_columns() != columns:
                resized = True
            frame = style(_SPINNER_FRAMES[i % len(_SPINNER_FRAMES)],
                          'cyan', stream=sys.stderr)
            prefix = '\r' + erase_line if erase_line else '\r'
            print(f'{prefix}{frame} ', file=sys.stderr, end='')
            sys.stderr.flush()
            i += 1
        # Clear the spinner line.
        _clear_spinner_line(sys.stderr, erase_line)
        if erase_line and not resized:
            # Remove the message line too, restoring the terminal as it
            # was before the spinner. Skip this when the terminal was
            # resized: the message line may have been rewrapped, so its
            # row count is no longer known and erasing blindly could
            # remove other output.
            print('\x1b[1A' + erase_line, file=sys.stderr, end='')
            sys.stderr.flush()
    except (KeyboardInterrupt, SystemExit):
        # Clear the spinner line, then leave a clean line and stop the
        # running operation, waiting for it to release its resources.
        abort_operation(thread)
        _clear_spinner_line(sys.stderr, erase_line)
        print(file=sys.stderr)
        sys.stderr.flush()
        raise
    finally:
        if show_cursor:
            print(show_cursor, file=sys.stderr, end='')
            sys.stderr.flush()

    if errors[0] is not None:
        raise errors[0]
    return result[0]
