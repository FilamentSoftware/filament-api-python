"""Base class for tracking which properties were explicitly specified."""
# NOTE: this module deliberately does NOT use ``from __future__ import
# annotations``.  The ``InitVar`` pseudo-field below must stay a real
# ``InitVar`` object rather than the string ``"InitVar[...]"``: on Python 3.10
# ``typing.get_type_hints`` evaluates such a string and rejects the result with
# ``TypeError: Forward references must evaluate to types``.  Python 3.11
# relaxed that check, so re-adding the import here breaks 3.10 only.  Forward
# references in this module must therefore be quoted explicitly.

from collections.abc import Iterable, Mapping
from dataclasses import InitVar, dataclass, field, fields
from typing import Any, Optional

# Private, non-field instance attributes holding the tracking state.  They are
# always written with ``object.__setattr__`` and read through ``__dict__`` so
# that neither ``__getattr__`` nor the mypy plugin is involved, and they never
# appear in ``fields()``, ``repr`` or equality.
_CONSTRUCTING = "_filament_constructing"
_ASSIGNED = "_filament_assigned"
_READ_PROPERTIES = "_filament_read_properties"


@dataclass(kw_only=True)
class SpecifiedPropertiesBase:
    """Base class that tracks which properties are specified on an entity.

    Works with ``@dataclass(kw_only=True)`` subclasses.  ``specified_properties``
    names the fields (and dynamic ``udp_*`` attributes) that ``to_dict()`` in
    ``_serialization.py`` serializes.  ``id`` is always included (the client
    generates UUIDs the server needs).  It is built up in three ways:

    * **Constructor keyword arguments.**  Only the keyword arguments the caller
      passed (plus ``id`` and the names in ``_user_defined_properties``) are
      recorded; defaulted fields are not.
    * **Assignments after construction.**  Assigning any dataclass field or
      ``udp_*`` attribute after construction records it, including assigning
      ``None``.  The names assigned this way are also kept separately (see
      :func:`assigned_properties`).  Assignments made while the object is
      being built (the dataclass ``__init__`` and ``__post_init__``) are not
      counted.  A subclass that overrides ``__post_init__`` must call
      ``super().__post_init__(...)``; field assignments it makes before that
      call are not tracked, assignments after it are.
    * **Decoding a read.**  ``from_dict`` calls :func:`mark_read_back`, which
      sets ``specified_properties`` to ``id`` plus the keys the read actually
      returned and starts a fresh assignment record.  A property the read
      withheld is therefore never sent back as ``null``.

    Mutating a field in place (``entity.tags.append(...)``) is not detected:
    reassign the field for the change to count.  ``dataclasses.replace()``
    rebuilds the entity from every init field, so the copy is a caller-built
    entity with every field specified, even when the original was read back.
    ``copy.copy``, ``copy.deepcopy`` and ``pickle`` keep the tracking state.
    """

    specified_properties: Optional[list[str]] = field(
        init=False, repr=False, compare=False,
    )
    # Reads of this name are deliberately left unguarded: they resolve to the
    # residual ``None`` class attribute.  ``dataclasses.replace()`` reads every
    # defaulted ``InitVar`` with ``getattr()`` to rebuild the instance, so any
    # guard that raises on read -- a ``__getattribute__`` hook or a data
    # descriptor -- breaks ``replace()`` for every entity on all supported
    # Python versions.  ``__setattr__`` still rejects assignment.
    _user_defined_properties: InitVar[Optional[Mapping[str, Any]]] = None

    def __new__(cls, **kwargs: Any) -> "SpecifiedPropertiesBase":
        instance = super().__new__(cls)
        specified = [
            name for name in kwargs if name != "_user_defined_properties"
        ]
        if "id" not in specified:
            specified.insert(0, "id")
        object.__setattr__(instance, "specified_properties", specified)
        # Switched off again at the end of __post_init__, once the dataclass
        # __init__ has assigned every field.
        object.__setattr__(instance, _CONSTRUCTING, True)
        return instance

    def __post_init__(
        self, _user_defined_properties: Optional[Mapping[str, Any]],
    ) -> None:
        """Install constructor-only user-defined values, then start tracking."""
        if _user_defined_properties is not None:
            if not isinstance(_user_defined_properties, Mapping):
                raise TypeError("_user_defined_properties must be a mapping")
            for name, value in _user_defined_properties.items():
                if not isinstance(name, str) or not name.startswith("udp_"):
                    raise ValueError(
                        "User-defined property names must be strings beginning with 'udp_'"
                    )
                object.__setattr__(self, name, value)
                _add_specified(self, name)
        self.__dict__.pop(_CONSTRUCTING, None)

    def __setattr__(self, name: str, value: Any) -> None:
        """Record assignments to fields and ``udp_*`` attributes after construction."""
        if name == "_user_defined_properties":
            raise AttributeError(
                "_user_defined_properties is a constructor-only input"
            )
        object.__setattr__(self, name, value)
        state = self.__dict__
        if state.get(_CONSTRUCTING, False):
            return
        if not (name.startswith("udp_") or name in _tracked_field_names(type(self))):
            return
        _add_specified(self, name)
        assigned: tuple[str, ...] = state.get(_ASSIGNED, ())
        if name not in assigned:
            object.__setattr__(self, _ASSIGNED, (*assigned, name))

    def __setstate__(self, state: Any) -> None:
        """Restore a copied or unpickled instance with tracking switched on.

        ``copy`` and ``pickle`` create the instance with ``__new__``, which
        switches tracking off until construction completes; there is no
        ``__post_init__`` call to switch it back on, so do it here.
        """
        self.__dict__.pop(_CONSTRUCTING, None)
        dict_state, slot_state = state if isinstance(state, tuple) else (state, None)
        if dict_state:
            self.__dict__.update(dict_state)
        if slot_state:
            for key, value in slot_state.items():
                object.__setattr__(self, key, value)

    def __getattr__(self, name: str) -> Any:
        """Provide the mypy plugin a hook point while preserving normal runtime errors."""
        raise AttributeError(
            f"{type(self).__name__!r} object has no attribute {name!r}"
        )


def _add_specified(entity: SpecifiedPropertiesBase, name: str) -> None:
    """Add *name* to ``specified_properties``.

    The list is replaced rather than appended to: a shallow copy shares it
    with the original, whose tracking must not change.  ``None`` (every field
    is serialized) is left alone.
    """
    specified: Optional[list[str]] = entity.__dict__.get("specified_properties")
    if specified is not None and name not in specified:
        object.__setattr__(entity, "specified_properties", [*specified, name])


_TRACKED_FIELD_NAMES: dict[type, frozenset[str]] = {}


def _tracked_field_names(cls: type) -> frozenset[str]:
    """Dataclass field names of *cls* whose assignment counts as a change."""
    names = _TRACKED_FIELD_NAMES.get(cls)
    if names is None:
        names = frozenset(
            f.name for f in fields(cls) if f.name != "specified_properties"
        )
        _TRACKED_FIELD_NAMES[cls] = names
    return names


def mark_read_back(
    entity: SpecifiedPropertiesBase, read_properties: Iterable[str],
) -> None:
    """Record *entity* as decoded from a read that returned *read_properties*.

    *read_properties* are Python names (fields, then ``udp_*`` attributes) in
    the order to serialize them.  ``specified_properties`` becomes ``id`` plus
    those names, and the assignment record starts empty.
    """
    specified = ["id"]
    for name in read_properties:
        if name not in specified:
            specified.append(name)
    object.__setattr__(entity, "specified_properties", specified)
    object.__setattr__(entity, _READ_PROPERTIES, frozenset(specified))
    object.__setattr__(entity, _ASSIGNED, ())


def read_back_properties(entity: object) -> Optional[frozenset[str]]:
    """The names the read returned for *entity*, or ``None`` if the caller built it."""
    state = getattr(entity, "__dict__", None)
    if state is None:
        return None
    result: Optional[frozenset[str]] = state.get(_READ_PROPERTIES)
    return result


def assigned_properties(entity: object) -> tuple[str, ...]:
    """Field and ``udp_*`` names assigned on *entity* after construction or decoding."""
    state = getattr(entity, "__dict__", None)
    if state is None:
        return ()
    result: tuple[str, ...] = state.get(_ASSIGNED, ())
    return result
