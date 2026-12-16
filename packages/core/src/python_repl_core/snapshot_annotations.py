"""Preserve CPython 3.14 deferred function annotations without calling the user's annotation code."""
from __future__ import annotations

import gc
import pickle
import sys
from contextlib import contextmanager
from types import FunctionType


SUPPORTED = sys.implementation.name == "cpython" and sys.version_info[:2] == (3, 14)


def compiler_annotations(function):
    if type(function) is not FunctionType or function.__module__ != "__main__":
        return False
    annotate = function.__annotate__
    if type(annotate) is not FunctionType or annotate.__code__.co_name != "__annotate__":
        return False
    # functools.wraps copies the producer from __wrapped__. Only accept the same
    # producer along that chain, not an arbitrary callable supplied by the user.
    seen = set()
    while type(function) is FunctionType and function.__annotate__ is annotate and id(function) not in seen:
        body, producer = function.__code__, annotate.__code__
        if annotate.__qualname__ == body.co_qualname + ".__annotate__":
            return True
        # Earlier 3.14 releases name the producer in the enclosing scope. Match
        # its definition line to the body, including any preceding decorators.
        scope, dot, _ = body.co_qualname.rpartition(".")
        if (
            annotate.__qualname__ == producer.co_qualname == scope + dot + "__annotate__"
            and annotate.__globals__ is function.__globals__
            and producer.co_filename == body.co_filename
            and body.co_firstlineno <= producer.co_firstlineno
            and any(line is not None and line >= producer.co_firstlineno for _, _, line in body.co_lines())
        ):
            return True
        seen.add(id(function))
        function = vars(function).get("__wrapped__")
    return False


def _cached_annotations(function):
    # The Python getter calls the producer when uncached. CPython traverses the cached
    # dict directly; count references so aliases to any other function slot still work.
    known = (function.__globals__, function.__builtins__, function.__dict__, function.__kwdefaults__, function.__doc__)
    dictionaries = sum(issubclass(type(item), dict) for item in gc.get_referents(function))
    if dictionaries > sum(issubclass(type(item), dict) for item in known):
        return function.__annotations__
    return None


def _cache_annotations(function, cached):
    # Either setter clears the other slot. While CPython obtains VALUE, install
    # the real producer, then let the getter cache the already-materialized dict.
    annotate = function.__annotate__

    def materialized(format):
        function.__annotate__ = annotate
        return cached

    function.__annotate__ = materialized
    _ = function.__annotations__


def _needs_writer(function, scopes, nestedglobals):
    # dill recursively collects globals before memoizing an ordinary function. If
    # the unannotated half of a mutually recursive pair is the root, recognize its
    # annotated dependency first. Follow only functions actually used by the body.
    pending = [function]
    seen = set()
    while pending:
        current = pending.pop()
        if type(current) is not FunctionType or current.__module__ != "__main__" or id(current) in seen:
            continue
        seen.add(id(current))
        if current.__annotate__ is not None:
            if compiler_annotations(current):
                return True
            continue
        if id(current.__globals__) in scopes:
            return True
        pending.extend(current.__globals__.get(name) for name in nestedglobals(current.__code__))
        for cell in current.__closure__ or ():
            try:
                pending.append(cell.cell_contents)
            except ValueError:
                pass  # an empty closure cell
    return False


@contextmanager
def function_writer(pickler):
    if not SUPPORTED:
        yield
        return
    from dill import _dill
    from dill.detect import nestedglobals

    dispatch = pickler.dispatch
    scopes = {}

    def save_function(writer, function):
        globals_ = function.__globals__
        if not _needs_writer(function, scopes, nestedglobals):
            return dispatch[FunctionType](writer, function)
        # The body and its producer need the same globals, including late bindings.
        # Each function contributes its direct dependencies after dill has memoized
        # it, so recursive functions and their closure cells can refer to one another.
        namespace = scopes.setdefault(id(globals_), {"__name__": function.__module__})
        dependencies = {name: globals_[name] for name in nestedglobals(function.__code__) if name in globals_}
        args = (function.__code__, namespace, function.__name__, None, function.__closure__)
        slots = {name: getattr(function, name) for name in (
            "__qualname__", "__module__", "__doc__", "__dict__", "__defaults__", "__kwdefaults__", "__type_params__",
            "__annotate__")}
        cached = _cached_annotations(function)
        if cached is not None and function.__annotate__ is None:
            slots["__annotations__"] = cached
        reduction = (_dill._create_function, args, (None, slots))
        _dill._save_with_postproc(writer, reduction, obj=function, postproc_list=[(dict.update, (namespace, dependencies))])
        if cached is not None and function.__annotate__ is not None:
            # A six-item pickle reduction re-saves the function for its state setter.
            # Its persistent ID could select an earlier record's function instead.
            # GET the newly constructed function from this record's own memo.
            writer.save(_cache_annotations)
            writer.write(pickle.MARK + writer.get(writer.memo[id(function)][0]))
            writer.save(cached)
            writer.write(pickle.TUPLE + pickle.REDUCE + pickle.POP)

    # Preserve dill's metaclass-aware dispatch and limit this rule to this record.
    pickler.dispatch = type(dispatch)(dispatch)
    pickler.dispatch[FunctionType] = save_function
    try:
        yield
    finally:
        pickler.dispatch = dispatch


def revive_function(original, function, namespace, backfill, memo):
    # Prime reads VALUE while rebinding. Only the decoded, uncached function needs
    # staging. Delegate the actual closure, global, default and alias walk to Prime.
    annotate = function.__annotate__
    cached = _cached_annotations(function)
    if cached is None:
        function.__annotate__ = None
    try:
        rebound = original(function, namespace, backfill, memo)
    finally:
        if cached is None:
            function.__annotate__ = annotate
    rebound.__annotate__ = original(annotate, namespace, backfill, memo)
    if cached is not None:
        _cache_annotations(rebound, original(cached, namespace, backfill, memo))
    return rebound
