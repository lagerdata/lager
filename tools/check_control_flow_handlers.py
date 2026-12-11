#!/usr/bin/env python3
# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
Fail on a `try` whose broad handler can swallow its own `ctx.exit()`.

`click.exceptions.Exit` and `Abort` subclass RuntimeError, so a bare
`except Exception` catches every deliberate `ctx.exit(N)` raised inside its own
try block. The exception is then reported as though it were a crash, and the
handler's own `ctx.exit(1)` overwrites the code the command asked for.

That is invisible in review: the handler looks like ordinary error handling and
the `ctx.exit()` looks like ordinary control flow. Only running the command
shows the traceback. It had reached eleven try blocks across seven files before
anyone noticed, including:

  * `lager update --check` exited 1 where it asked for 2, so the integration
    workflow could not tell "in sync" from "never reached the box" and had to
    parse the `Code:` line out of stdout instead.
  * `lager binaries remove <nonexistent>` printed "binary not found", had its
    `ctx.exit(1)` cancelled by `except Exception: pass`, and carried on into
    the removal.
  * `lager uart` retried an entire session because the `ctx.exit()` that ends
    it read as a connection error, then rewrote the session's code to 1. A
    `str(last_error) != "0"` comparison against `str(Exit(0))` had been added
    to paper over the clean-disconnect case.

The fix at each site is one handler, ordered before the broad one:

    except (Exit, Abort):
        raise

Ordering is what matters -- `except Exception` after it never sees control
flow. This check understands that ordering and only reports try blocks with no
such handler ahead of the broad one.
"""
import argparse
import ast
import pathlib
import sys

CONTROL_FLOW = {'Exit', 'Abort'}
DEFAULT_ROOTS = ['cli']


def _names(node):
    """Exception names a handler catches, ignoring the module it came from."""
    if isinstance(node, ast.Name):
        return [node.id]
    if isinstance(node, ast.Attribute):
        return [node.attr]
    if isinstance(node, ast.Tuple):
        return [n for e in node.elts for n in _names(e)]
    return []


_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)


def _walk_scope(nodes):
    """ast.walk over `nodes`, not descending into nested functions or classes:
    a `raise` in a `def` inside the handler does not run when it does."""
    stack = list(nodes)
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, _SCOPES):
            stack.extend(ast.iter_child_nodes(node))


def _passes_on(raise_node, bound):
    """True if this `raise` lets the caught control flow through: a bare
    `raise`, `raise <the name it was bound to>`, or a new Exit/Abort."""
    if raise_node.exc is None:
        return True
    if bound and isinstance(raise_node.exc, ast.Name) and raise_node.exc.id == bound:
        return True
    return _kind(raise_node) is not None


def reraises(handler):
    """True if the handler's own body can raise the control flow again.

    `except (Exit, Abort): pass` (or `return`) names the control flow but
    still cancels it, so only a handler that can raise again lets it through.
    `raise RuntimeError(...)` does not: it turns the exit into a crash.
    """
    return any(isinstance(n, ast.Raise) and _passes_on(n, handler.name)
               for n in _walk_scope(handler.body))


def catches_control_flow(handler):
    return bool(CONTROL_FLOW & set(_names(handler.type))) if handler.type else False


BROAD = {'Exception', 'BaseException', 'RuntimeError'}
_TRY_NODES = tuple(t for t in (ast.Try, getattr(ast, 'TryStar', None)) if t)


def is_broad(handler):
    """Bare `except`, or one whose types include Exception, BaseException or
    RuntimeError (the base of Exit and Abort) --
    alone or in a tuple such as `except (OSError, Exception)`."""
    return handler.type is None or bool(BROAD & set(_names(handler.type)))


def _is_context(node):
    """True for a click context receiver: a local named `ctx`, or a call to
    `get_current_context()` (bare or as `click.get_current_context()`)."""
    if isinstance(node, ast.Name):
        return node.id == 'ctx'
    return isinstance(node, ast.Call) and _names(node.func) == ['get_current_context']


def _kind(node):
    """'Exit'/'Abort' if `node` raises click control flow, else None."""
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr in ('exit', 'abort')
            and _is_context(node.func.value)):
        return 'Exit' if node.func.attr == 'exit' else 'Abort'
    if isinstance(node, ast.Raise) and node.exc is not None:
        exc = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
        n = _names(exc)
        if n in (['Abort'], ['Exit']):
            return n[0]
    return None


def _raises(body):
    module = ast.Module(body=body, type_ignores=[])
    return [(node.lineno, k) for node in ast.walk(module) if (k := _kind(node))]


def control_flow_lines(body):
    return sorted({ln for ln, _ in _raises(body)})


def findings(roots):
    out = []
    for root in roots:
        for path in sorted(pathlib.Path(root).rglob('*.py')):
            try:
                tree = ast.parse(path.read_text(encoding='utf-8'))
            except (SyntaxError, UnicodeDecodeError):
                continue  # compileall in the same job owns syntax
            for node in ast.walk(tree):
                # `except* Exception` (3.11+) catches Exit and Abort too.
                if not isinstance(node, _TRY_NODES):
                    continue
                broad = next((i for i, h in enumerate(node.handlers) if is_broad(h)), None)
                if broad is None:
                    continue
                reraised = {n for h in node.handlers[:broad]
                            if h.type is not None and reraises(h)
                            for n in _names(h.type)}
                lines = sorted({ln for ln, k in _raises(node.body) if k not in reraised})
                if lines:
                    h = node.handlers[broad]
                    shown = ('except' if h.type is None
                             else f'except {ast.unparse(h.type)}')
                    out.append((str(path), node.lineno, h.lineno, lines, shown))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument('roots', nargs='*', default=DEFAULT_ROOTS,
                    help=f'directories to scan (default: {" ".join(DEFAULT_ROOTS)})')
    args = ap.parse_args()

    # Path.rglob() yields nothing for a missing path or a file, so without
    # this a mistyped root -- or the default run from outside the repo root --
    # scanned no files and reported OK.
    missing = [r for r in args.roots if not pathlib.Path(r).is_dir()]
    if missing:
        for r in missing:
            print(f'error: {r} is not a directory', file=sys.stderr)
        return 2

    found = findings(args.roots)
    if not found:
        print(f'OK: no broad handler swallows its own control flow '
              f'({", ".join(args.roots)})')
        return 0

    print('FAIL: a broad `except` can swallow control flow raised in its own '
          'try block.\n', file=sys.stderr)
    for path, tryline, handler, lines, shown in found:
        pretty = ', '.join(f'{path}:{n}' for n in lines)
        print(f'  {path}:{tryline}: try -- `{shown}` at line {handler}\n'
              f'      swallows: {pretty}', file=sys.stderr)
    print('\n  Add this ahead of the broad handler (see cli/commands/box/ssh.py):\n'
          '\n      except (Exit, Abort):\n          raise\n'
          '\n  with `from click.exceptions import Abort, Exit` at the top of the '
          'file.\n  Order matters: a handler placed after the broad one '
          'never runs.', file=sys.stderr)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
