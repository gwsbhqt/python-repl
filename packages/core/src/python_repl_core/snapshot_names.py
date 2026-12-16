"""Preserve user bindings and shared object identity in Prime's independent snapshot records."""
from __future__ import annotations

import builtins
import io
import pickle
import sys
from contextvars import ContextVar
from importlib import import_module
from itertools import chain
from pathlib import Path, PosixPath, PurePosixPath, PureWindowsPath, WindowsPath
from types import FunctionType, ModuleType
from typing import Any

from . import snapshot_annotations
from .recovery_copies import ReadCopyResult
from .snapshot_errors import snapshot_error_reader
from .snapshot_resources import dimension_type, save_with_dimensions, snapshot_resource_reader

_installed = False

_LEGACY_PREFIX = "dsh_user_"
_IMMUTABLE_ATOM_TYPES = (str, bytes, int, float, bool, complex, type(None))
_IMMUTABLE_PATH_TYPES = (PosixPath, WindowsPath, PurePosixPath, PureWindowsPath)
_SNAPSHOT_BLOB_CACHE: dict[int, tuple[int, Any, bytes]] = {}


def _is_snapshot_cacheable(value: Any) -> bool:
    cls = type(value)
    if any(cls is t for t in _IMMUTABLE_ATOM_TYPES) or any(cls is t for t in _IMMUTABLE_PATH_TYPES):
        return True
    if cls is tuple and len(value) <= 256:
        return all(any(type(item) is t for t in _IMMUTABLE_ATOM_TYPES) for item in value)
    return False


class _TeeWriter:
    def __init__(self, primary: Any, mirror: io.BytesIO) -> None:
        self._primary = primary
        self._mirror = mirror

    def write(self, data: bytes | bytearray | memoryview) -> int:
        written = self._primary.write(data)
        self._mirror.write(data)
        return written


class _SnapshotName(str):
    """Prime tests startswith("_") for eligibility, then encodes the record name separately from JSON."""

    def startswith(self, prefix, *bounds):
        if prefix == "_" and not bounds:
            return False  # Only eligible user bindings enter this view.
        return super().startswith(prefix, *bounds)

    def encode(self, encoding="utf-8", errors="strict"):
        # Old writers never emitted double-underscore record names. The manifest still uses the literal name.
        name = "__" + self if str.startswith(self, _LEGACY_PREFIX) else self
        return str.encode(name, encoding, errors)


class _NamedRootToken(int):
    """Old readers require an exact int. Text pickle cannot decimal-format very long binding names."""

    def __reduce_ex__(self, protocol):
        if protocol < 2:
            return int, (format(self, "x"), 16)
        return int, (int(self),)


def _named_token(name: str) -> int:
    # Negative keys are disjoint from v1 sequence numbers. The leading byte preserves every UTF-8 byte.
    return -int.from_bytes(b"\x01" + str.encode(name, "utf-8", "surrogatepass"), "big")


class _NamedRecords(dict):
    """Prime iterates (name, blob) pairs. The detached reader requests each blob by name."""

    def items(self):
        state = _restoring.get()
        for name, blob in super().items():
            state.current_name = name
            yield name, blob

    def __getitem__(self, name):
        _restoring.get().current_name = name
        return super().__getitem__(name)


def _decode_record_names(records, legacy_names: set[str] | None):
    decoded = _NamedRecords()
    for name, blob in records.items():
        if isinstance(name, str):
            if name.startswith("__" + _LEGACY_PREFIX):
                name = name[2:]
            elif legacy_names is not None and name.startswith(_LEGACY_PREFIX):
                # Legacy snapshots stored only this key, even on a collision. Keep its historical binding.
                legacy_names.add(name)
                name = "_" + name[len(_LEGACY_PREFIX):]
        if name in decoded:
            raise ValueError(f"duplicate snapshot binding: {name!r}")
        decoded[name] = blob
    return decoded


# Walk only storage owned by built-in containers, including the plugin's
# dict/list views. Their subclasses may override iteration, keys or __class__.
_ATOMS = {id(t) for t in (type(None), bool, int, float, complex, str, bytes, range,
                          type(Ellipsis), type(NotImplemented))}
_REFERENCE_TAG = "dsh.shared.v1"


class _CopyFunctionScope:
    """Identity token stored only on functions reconstructed from an explicit copy."""


class _RestoreReferences:
    def __init__(self, legacy_underscore_aliases: bool):
        self.legacy_names = set() if legacy_underscore_aliases else None
        self.current_name = None
        self.loaded_names = set()
        self.legacy_copy_values = []
        self.legacy_functions = []
        self.copy_scope_warning = None
        self.scopes_checked = False
        self.reading_header = True  # A legacy snapshot's first unpickle is its outer record dictionary.
        self.values = {}       # wire token -> canonical object from a successfully loaded record
        self.by_root = {}      # staged root identity -> shared object identities in that record
        self.revived = {}      # shared object identity -> value rebound to the live namespace


_restoring: ContextVar[_RestoreReferences | None] = ContextVar("dsh_restoring_references", default=None)
_REFCOUNT = (getattr(sys, "getrefcount", None) if sys.implementation.name == "cpython"
             and getattr(sys, "_is_gil_enabled", lambda: True)() else None)


def _dict_children(value):
    return chain(dict.keys(value), dict.values(value))


_CHILDREN = {id(dict): _dict_children, id(list): list.__iter__, id(tuple): tuple.__iter__,
             id(set): set.__iter__, id(frozenset): frozenset.__iter__}


def _immutable_contents(value) -> bool:
    """An exact tuple/frozenset shared by two names matters only if it reaches mutable data."""
    stack = [iter(value)]
    seen = {id(value)}
    while stack:
        for item in stack[-1]:
            cls = type(item)
            if id(cls) in _ATOMS:
                continue
            if cls is not tuple and cls is not frozenset:
                return False
            if id(item) not in seen:
                seen.add(id(item))
                stack.append(iter(item))
                break
        else:
            stack.pop()
    return True


class _PickleReferences(dict):
    """Targets to recognize during normal pickle traversal of roots with custom state."""

    def __init__(self):
        super().__init__()
        self.custom_roots: set[str] = set()


def shared_references(roots: dict, namespace: dict, candidates=None, *, for_pickle=None) -> tuple[set[str], dict]:
    """Return confirmed sharing. Only the writer also tracks names its pickler may encounter in custom state."""
    shared_names: set[str] = set()
    references: dict = {}
    if candidates is not None and all(id(type(roots[n])) in _ATOMS for n in candidates):
        return shared_names, references
    roots = {n: v for n, v in roots.items() if v is not namespace and id(type(v)) not in _ATOMS}
    if len(roots) < 2:
        return shared_names, references
    owners: dict = {}
    immutable: set[int] = set()
    walkers = _CHILDREN.copy()
    for name, root in roots.items():
        stack = [iter((root,))]
        while stack:
            for value in stack[-1]:
                cls = type(value)
                kind = id(cls)
                if kind in _ATOMS or value is namespace or (cls is tuple and not value):
                    continue
                # With the GIL, a single incoming reference plus the loop local
                # and getrefcount's argument cannot be shared. Avoid retaining
                # an identity table entry for every ordinary row of a large list.
                if _REFCOUNT is None or _REFCOUNT(value) > 3:
                    identity = id(value)
                    first = owners.get(identity)
                    if first is not None:
                        if identity in immutable:
                            continue
                        if (cls is tuple or cls is frozenset) and identity not in references and _immutable_contents(value):
                            immutable.add(identity)
                            continue
                        if identity not in references:
                            references[identity] = (_REFERENCE_TAG, len(references), value)
                        if first[0] != name:
                            shared_names.update((first[0], name))
                            if for_pickle is not None:
                                for_pickle[identity] = references[identity]
                        continue
                    owners[identity] = (name, value)
                if for_pickle is not None and kind not in _CHILDREN:
                    for_pickle.custom_roots.add(name)
                if (cls is FunctionType and value.__dict__.get(_CopyFunctionScope) is value
                        and value.__globals__ is not namespace):
                    # The copied function may be serialized before the receipt that owns the same data.
                    stack.append((dep for key, dep in value.__globals__.items() if key != "__builtins__"))
                    break
                if kind not in walkers:
                    mro = type.__dict__["__mro__"].__get__(cls)
                    walkers[kind] = next((_CHILDREN[id(t)] for t in mro if id(t) in _CHILDREN), None)
                children = walkers[kind]
                if children is not None:
                    stack.append(children(value))
                    break
            else:
                stack.pop()
    if for_pickle is not None and for_pickle.custom_roots:
        # Ordinary records carry their names in the frame. Only another record that visits the value needs a tag.
        for name, value in roots.items():
            identity = id(value)
            if identity in for_pickle or (type(value) is tuple and not value):
                continue
            known = references.get(identity) if name in shared_names else None
            if known is None:
                known = (_REFERENCE_TAG, _NamedRootToken(_named_token(name)), value)
            for_pickle[identity] = known
    return shared_names, references


class _SharedRoot:
    def __init__(self, value, references, dimension_cls, *, confirmed=True):
        self.dimension_cls = dimension_cls
        self.value = value
        self.references = references
        self.confirmed = confirmed


def _save_root_value(pickler, root):
    with snapshot_annotations.function_writer(pickler):
        save_with_dimensions(pickler, root.value, root.dimension_cls)


def _save_shared_root(pickler, root):
    # Each record includes its own ordinary value, so it can load even if a
    # different record containing the same object was skipped or fails to load.
    # The pickle memo encodes repeat visits (including cycles) within a record.
    if root.references is None:
        _save_root_value(pickler, root)
        return
    inline = None

    def persistent_id(value):
        nonlocal inline
        if value is inline:
            inline = None
            return None
        reference = root.references.get(id(value))
        if reference is None or (value is root.value and reference[1] < 0):
            return None  # The root's name is already in its own frame.
        pickler.bin = True  # Text-mode persistent ids would format the user value with str().
        if id(reference) not in pickler.memo:
            inline = value  # the value inside this persistent id uses its ordinary reducer once
        return reference

    previous = pickler.persistent_id
    binary = pickler.bin
    if root.confirmed:
        # Retain the established v1 encoding. An unconfirmed record keeps its exact bytes until a reference occurs.
        pickler.bin = True
    pickler.persistent_id = persistent_id
    try:
        _save_root_value(pickler, root)
    finally:
        pickler.persistent_id = previous
        pickler.bin = binary


class _TableRoot(_SharedRoot):
    pass


class _RowBatch:
    _BATCHSIZE = 16

    def __init__(self, pickler):
        self.pickler = pickler

    def __getattr__(self, name):
        return getattr(self.pickler, name)


def _save_table_root(pickler, root):
    previous = pickler._batch_setitems
    if getattr(previous, "__func__", None) is not pickle._Pickler._batch_setitems:
        return _save_shared_root(pickler, root)
    row = _RowBatch(pickler)
    limit = min(row._BATCHSIZE, pickler._BATCHSIZE)
    dict_items = type({}.items())

    def batch(items, obj):
        # 3.14's batched() preallocates the full batch even for a two-field row.
        # Both sizes emit a single identical batch. Nested objects still use the real pickler.
        if type(obj) is dict and type(items) is dict_items and len(items) < limit:
            return previous.__func__(row, items, obj)
        return previous(items, obj)

    pickler._batch_setitems = batch
    try:
        _save_shared_root(pickler, root)
    finally:
        del pickler._batch_setitems


class _SnapshotNames:
    """A read-through view. Prime's optional committed prune still acts on the live name."""

    def __init__(self, ns, roots, shared_names, references, for_pickle):
        self.ns = ns
        self.roots = roots
        self.shared_names = shared_names
        self.references = references | for_pickle if for_pickle.custom_roots else references
        self.for_pickle = for_pickle
        self.dimension_cls = dimension_type()

    def keys(self):
        return (_SnapshotName(name) if name.startswith(("_", _LEGACY_PREFIX)) else name for name in self.roots)

    def get(self, name, default):
        value = self.ns.get(name, default)
        table = (sys.implementation.name == "cpython" and sys.version_info[:2] == (3, 14)
                 and type(value) is list and len(value) >= 1000)
        wrapper = _TableRoot if table else _SharedRoot
        if name in self.shared_names and value is not default:
            return wrapper(value, self.references, self.dimension_cls)
        if name in self.for_pickle.custom_roots and value is not default:
            return wrapper(value, self.for_pickle, self.dimension_cls, confirmed=False)
        if table or ((snapshot_annotations.SUPPORTED or self.dimension_cls is not None)
                     and value is not default and id(type(value)) not in _ATOMS):
            return wrapper(value, None, self.dimension_cls, confirmed=False)
        return value

    def __contains__(self, name):
        return name in self.ns

    def pop(self, name, default):
        return self.ns.pop(name, default)


def _legacy_function(value):
    return (type(value) is FunctionType and value.__module__ == "__main__"
            and value.__dict__.get(_CopyFunctionScope) is not value)


def _same_input(value, other):
    # Mutable equality proves no origin. Separately pickled scalar literals can compare as builtins.
    return value is other or (type(value) is type(other) and id(type(value)) in _ATOMS and value == other)


def _copy_values(value):
    if type(value) is not dict or len(value) != 3 or any(type(key) is not str for key in value):
        return None
    if type(value.get("failed")) is list and type(value.get("skipped")) is list:
        values = value.get("values")
        if type(values) is dict:
            return values
    return None


def _restore_copy_scopes(state, copy_session):
    # Every record has now loaded. A plain dictionary alone identifies neither a receipt nor a copy ID.
    suspects = {}
    for owner, values, typed in state.legacy_copy_values:
        if type(values) is not dict:
            continue
        for name, fn in values.items():
            if type(name) is not str or not _legacy_function(fn):
                continue
            for key, dep in fn.__globals__.items():
                if type(key) is not str or not any(type(dep) is cls for cls in (list, dict, set, bytearray)):
                    continue
                live = state.values.get(_named_token(key))
                witness = values.get(key) is dep and live is not dep
                if witness and (typed or (key in state.loaded_names and fn is not state.values.get(_named_token(fn.__name__))
                                          and any(id(live) in linked for linked in state.by_root.values()))):
                    # The function shares this exact mutable object with the saved values. For a plain
                    # dict also require that the wire linked a different object to the live binding.
                    fn.__dict__[_CopyFunctionScope] = fn
                    break
            else:
                suspects[id(fn)] = (f"{owner[:48]}['values'][{name[:48]!r}]", fn, typed)
    for name, fn in state.legacy_functions:
        suspects.setdefault(id(fn), (name[:64], fn, False))

    uncertain = []
    for label, fn, typed in suspects.values():
        if not _legacy_function(fn):
            continue
        live_fn = state.values.get(_named_token(fn.__name__)) if fn.__name__ in state.loaded_names else None
        if fn is live_fn:
            continue
        if type(live_fn) is FunctionType:
            a, b = fn.__code__, live_fn.__code__
            if (a.co_filename, a.co_firstlineno, a.co_code) != (b.co_filename, b.co_firstlineno, b.co_code):
                continue
        elif not typed:
            continue
        # A distinct same-definition function with different captured data is suspicious even if
        # its receipt was discarded. Equal scalars, or an ordinary alias of a live function, are not.
        for key, dep in fn.__globals__.items():
            if type(key) is not str or key.startswith("__"):
                continue
            token = _named_token(key)
            if key not in state.loaded_names:
                continue
            live = state.values[token]
            if type(live_fn) is FunctionType and not _same_input(live_fn.__globals__.get(key), live):
                continue
            if not _same_input(dep, live):
                uncertain.append((label, key))
                break
    if uncertain:
        sample = ", ".join(label for label, _ in uncertain[:5])
        if len(uncertain) > 5:
            sample += f" (+{len(uncertain) - 5} more)"
        key = uncertain[0][1]
        inspect = f"globals()[{key!r}]" if len(key) <= 64 else "the current kernel globals"
        warning = (f"Could not link the saved inputs of {sample} to their original data. "
                   f"These functions now use live kernel globals. Before calling them, check {inspect} "
                   "against the intended input or rebuild the function.")
        if copy_session:
            from .recovery_copies import completed_copy_ids
            try:
                if next(completed_copy_ids(copy_session), None):
                    warning += (" This snapshot has no source ID for these functions. await repl.list_copies() "
                                "lists available IDs. If you know the matching copy_id, await repl.read_copy(copy_id) "
                                "reads the on-disk values. Reapply later edits separately.")
            except (OSError, ValueError):
                pass  # Optional recovery guidance must not turn a readable snapshot into a failure.
        state.copy_scope_warning = warning


def read_snapshot_values(stream, saved_names: list[str]) -> tuple[dict, list[dict]]:
    """Load a new framed snapshot without rebinding its functions or classes to the live main module."""
    import io
    import types

    import dill
    import rlm.repl as repl

    if stream.read(len(repl._SNAPSHOT_MAGIC)) != repl._SNAPSHOT_MAGIC:
        raise ValueError("invalid recovery copy payload")
    token = _restoring.set(_RestoreReferences(legacy_underscore_aliases=False))
    try:
        records = repl._read_snapshot_records(
            stream, repl.DEFAULT_SNAPSHOT_MAX_BYTES, repl.DEFAULT_SNAPSHOT_MAX_VARIABLE_BYTES,
        )
        if set(records) != set(saved_names):
            raise ValueError("recovery copy records do not match its manifest")
        detached_main = types.ModuleType("__main__")
        create_function = dill._dill._create_function
        created_functions = []

        def create_copy_function(*args):
            function = create_function(*args)
            created_functions.append(function)
            return function

        class CopyUnpickler(repl._snapshot_unpickler(dill)):
            def find_class(self, module, name):
                if module == "__main__" or (module, name) == ("__builtin__", "__main__"):
                    raise pickle.UnpicklingError("copy contains a reference to the live __main__ namespace")
                target = super().find_class(module, name)
                return create_copy_function if target is create_function else target

        values = {}
        failed = []
        for name in saved_names:
            try:
                # dill otherwise reconnects an instance to a same-named class in the running __main__.
                reader = CopyUnpickler(io.BytesIO(records[name]), ignore=True)
                reader._main = detached_main
                values[name] = reader.load()
                # Pickle can replace a function's entire __dict__ after constructing it.
                for function in created_functions:
                    function.__dict__[_CopyFunctionScope] = function
            except Exception as exc:
                failed.append({"name": name, "reason": f"{type(exc).__name__}: {repl._safe_str(exc)[:200]}"})
            finally:
                created_functions.clear()
        return values, failed
    finally:
        _restoring.reset(token)


def module_by_name(module: ModuleType) -> bool:
    """Only reimport a module registered with its own import specification and loader."""
    fields = vars(module)
    name = fields.get("__name__")
    spec = fields.get("__spec__")
    loader = fields.get("__loader__")
    return (type(name) is str and name != "__main__" and not name.startswith("__runtime__")
            and sys.modules.get(name) is module and loader is not None and getattr(spec, "loader", None) is loader
            and sys.modules.get(getattr(spec, "name", None)) is module)


def install_snapshot_names(dill_impl: Any, *, legacy_underscore_aliases: bool, copy_result_type=ReadCopyResult,
                           copy_session=None, module_importer=import_module, dill_module_fallback=False) -> None:
    """Keep user underscore names and cross-record identities in Prime's framed snapshot."""
    import rlm.repl as repl

    global _installed
    if _installed:
        return

    original_snapshot = repl._snapshot_state
    original_restore = repl._restore_state
    original_revive = repl._revive_with_live_globals
    original_read_records = repl._read_snapshot_records
    guarded_unpickler = repl._snapshot_unpickler
    original_module = dill_impl.Pickler.dispatch[ModuleType]

    def save_module(pickler, module):
        if module_by_name(module):
            pickler.save_reduce(module_importer, (module.__name__,), obj=module)
        elif dill_module_fallback or module is sys.modules["__main__"]:
            original_module(pickler, module)
        else:
            # dill can import an unrelated module with this name and silently drop the user's state.
            raise pickle.PicklingError(f"module {module.__name__!r} has no stable import identity")

    dill_impl.Pickler.dispatch[ModuleType] = save_module
    dill_impl.Pickler.dispatch[_SharedRoot] = _save_shared_root
    dill_impl.Pickler.dispatch[_TableRoot] = _save_table_root

    def user_name(name: object) -> bool:
        return type(name) is str and name != "_" and not name.startswith("__") and name not in repl._ALWAYS_SKIP

    def list_names(ns: dict[str, Any]) -> list[str]:
        return sorted(name for name in ns if user_name(name))

    def snapshot(ns, path, manifest_path, max_bytes, max_variable_bytes, prune_oversized, committed=None):
        from . import snapshot_store

        pair = snapshot_store.managed_pair(path)
        managed = pair is not None
        if managed and pair.manifest != Path(manifest_path).absolute():
            return {"error": "write failed: incorrect manifest for this session snapshot"}
        roots = {name: value for name, value in ns.copy().items() if user_name(name)}
        for_pickle = _PickleReferences()
        names, refs = shared_references(roots, ns, for_pickle=for_pickle)
        # Prime may remove pruned names once its *private* files are ready. Defer those removals to publication.
        view = _SnapshotNames(ns.copy() if managed and prune_oversized else ns, roots, names, refs, for_pickle)

        def write_pair(data, manifest):
            import dill

            real_dump = dill.dump
            protocol = dill.settings["protocol"]
            seen_cache_keys: set[int] = set()

            def cached_dump(obj, file, *args, **kwargs):
                if args or kwargs or not _is_snapshot_cacheable(obj):
                    return real_dump(obj, file, *args, **kwargs)
                key = id(obj)
                seen_cache_keys.add(key)
                cached = _SNAPSHOT_BLOB_CACHE.get(key)
                if cached is not None and cached[0] == protocol and cached[1] is obj:
                    file.write(cached[2])
                    return None
                mirror = io.BytesIO()
                dumped = real_dump(obj, _TeeWriter(file, mirror))
                blob = mirror.getvalue()
                if len(blob) >= 1024:
                    _SNAPSHOT_BLOB_CACHE[key] = (protocol, obj, blob)
                else:
                    _SNAPSHOT_BLOB_CACHE.pop(key, None)
                return dumped

            dill.dump = cached_dump
            try:
                result = original_snapshot(view, str(data), str(manifest), max_bytes, max_variable_bytes,
                                           prune_oversized, None if managed else committed)
            finally:
                dill.dump = real_dump
                for stale_key in [k for k in _SNAPSHOT_BLOB_CACHE if k not in seen_cache_keys]:
                    _SNAPSHOT_BLOB_CACHE.pop(stale_key, None)
            if "saved" in result:
                for field in ("saved", "pruned"):
                    result[field] = list(map(str, result[field]))
                for item in result["skipped"]:
                    item["name"] = str(item["name"])
            return result

        if not managed:
            return write_pair(path, manifest_path)

        def finish(result):
            for name in result["pruned"]:
                ns.pop(name, None)
            if committed is not None:
                committed.append(result)

        try:
            return snapshot_store.publish_snapshot(pair, write_pair, finish)
        except OSError as exc:
            return {"error": f"write failed: {exc}"}

    def read_records(*args, **kwargs):
        records = original_read_records(*args, **kwargs)
        state = _restoring.get()
        if state is None:
            return records
        state.reading_header = False
        return _decode_record_names(records, state.legacy_names)

    def unpickler(dill):
        resources = snapshot_resource_reader(guarded_unpickler(dill), dill_impl, repl._RestoredFileStub)
        base = snapshot_error_reader(resources, dill)
        state = _restoring.get()
        if state is None:
            return base

        class Unpickler(base):
            def load(self):
                self.pending = {}
                name = state.current_name
                value = super().load()
                if state.reading_header:
                    state.reading_header = False
                    if isinstance(value, dict):
                        value = _decode_record_names(value, state.legacy_names)
                elif type(name) is str:
                    value = state.values.setdefault(_named_token(name), value)
                    state.loaded_names.add(name)
                    if ((type(value) is ReadCopyResult or type(value) is copy_result_type)
                            and not getattr(value, "_copy_scopes_saved", False)):
                        state.legacy_copy_values.append((name, dict.get(value, "values"), True))
                        value._copy_scopes_saved = True
                    elif state.legacy_names is not None and (values := _copy_values(value)) is not None:
                        state.legacy_copy_values.append((name, values, False))
                    elif _legacy_function(value) and name != value.__name__:
                        state.legacy_functions.append((name, value))
                if self.pending:  # a failed record must leave no partial objects behind
                    state.values.update(self.pending)
                    state.by_root.setdefault(id(value), set()).update(id(item) for item in self.pending.values())
                return value

            def persistent_load(self, ref):
                if (type(ref) is not tuple or len(ref) != 3 or type(ref[0]) is not str
                        or ref[0] != _REFERENCE_TAG or type(ref[1]) is not int):
                    raise pickle.UnpicklingError("unknown shared reference in snapshot")
                _, key, fallback = ref
                return self.pending.setdefault(key, state.values.get(key, fallback))

        return Unpickler

    def revive_one(value, ns, backfill, memo):
        if snapshot_annotations.SUPPORTED and id(value) not in memo and snapshot_annotations.compiler_annotations(value):
            return snapshot_annotations.revive_function(original_revive, value, ns, backfill, memo)
        return original_revive(value, ns, backfill, memo)

    def revive(value, ns, backfill=None, memo=None):
        state = _restoring.get() if memo is None else None
        if state is not None and not state.scopes_checked:
            state.scopes_checked = True
            _restore_copy_scopes(state, copy_session)
        if type(value) is FunctionType and (
            value.__globals__ is ns or value.__dict__.get(_CopyFunctionScope) is value
        ):
            # An earlier record can already have rebound this function inside a shared mutable container.
            return value
        # Prime rebuilds functions and some immutable containers. A shared
        # pickle object must also map to one rebound object across records.
        if memo is not None:
            return revive_one(value, ns, backfill, memo)
        linked = state.by_root.get(id(value)) if state is not None else None
        if linked:
            memo = {i: state.revived[i] for i in linked if i in state.revived}
            result = revive_one(value, ns, backfill, memo)
            state.revived.update((i, memo[i]) for i in linked if i in memo)
        else:
            result = revive_one(value, ns, backfill, {})
        if backfill and state is not None:
            # dill includes referenced builtins in a function's globals. They already resolve
            # through builtins; explicit user assignments have their own snapshot records.
            live_builtins = ns.get("__builtins__", builtins)
            builtin_names = vars(live_builtins) if type(live_builtins) is ModuleType else live_builtins
            if type(builtin_names) is not dict:
                builtin_names = {}
            legacy_names = state.legacy_names or ()
            backfill[:] = [(name, dep) for name, dep in backfill if name not in legacy_names
                           and not (name in builtin_names and dep is builtin_names[name])]
        return result

    def restore(ns, path, committed=None, max_bytes=None, max_variable_bytes=None):
        from . import snapshot_store

        token = _restoring.set(_RestoreReferences(legacy_underscore_aliases))
        pair = snapshot_store.managed_pair(path)
        result = {}
        try:
            if pair is None:
                result = original_restore(ns, path, committed, max_bytes, max_variable_bytes)
                return result
            with snapshot_store.open_snapshot(pair.payload, pair.manifest) as selected:
                if selected is None:
                    result = {"restored": [], "failed": [], "reason": "snapshot not found"}
                else:
                    metadata = snapshot_store.read_manifest(selected)
                    items = metadata.get("skipped")
                    skipped = ([item["name"] for item in items
                                if isinstance(item, dict) and isinstance(item.get("name"), str)]
                               if isinstance(items, list) else [])
                    applied = []
                    try:
                        result = original_restore(ns, str(selected.payload), applied, max_bytes, max_variable_bytes)
                    finally:
                        if applied:
                            applied[0].update(snapshot_manifest=metadata, snapshot_skipped=skipped)
                            if committed is not None:
                                committed.append(applied[0])
                    result.update(snapshot_manifest=metadata, snapshot_skipped=skipped)
            return result
        except OSError as exc:
            result = {"error": f"could not read saved snapshot: {exc}"}
            return result
        finally:
            if warning := _restoring.get().copy_scope_warning:
                result["copy_scope_warning"] = warning
            _restoring.reset(token)
            if pair is not None and ("restored" not in result or result.get("failed") or result.get("reason")):
                target = repl._last_snapshot_target
                if target is not None and snapshot_store.managed_pair(target["path"]) == pair:
                    repl._last_snapshot_target = None

    repl._read_snapshot_records = read_records
    repl._snapshot_state = snapshot
    repl._restore_state = restore
    repl._snapshot_unpickler = unpickler
    repl._revive_with_live_globals = revive
    repl._list_names = list_names
    _installed = True
