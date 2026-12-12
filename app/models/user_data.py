"""Copying one account's data to another inside the same database (portal
contract capability user_data_copy, spec AUTH-55..61): what ProjectPortal's
"Duplicate a person" and "Import data from someone" call, through
POST /api/admin/users/{user_id}/copy-from. Go's twin is
server/models/user_data.go.

The core records (sessions, keys, links, password, two-factor) are the
template's and are never copied. What a person made inside the app is the
app's own, so the app says what it is: each kind of record registers a part,
in order, and the copy runs the parts one after another in one transaction.
A later part finds the new ids of what an earlier part copied in the IDMap,
so a playlist copied after its songs points at the copies, not the originals.

- register_user_data_records is the common case: a bucket whose records carry
  user_id and a name. One call, and the copy gets new ids, the clash rule and
  the IDMap entries.
- register_user_data takes a copy function of the app's own, for records that
  point at other records.
- register_user_data_not_copied says a kind of record is left behind, and why:
  records shared between people (a game, a conversation) are not one person's
  to copy.

A part can also say how its records are kept in step by a mirror (mirrors.py):
register_user_data takes a mirror, which register_user_data_records fills in
itself; a part with none is left out of mirrors, with not_mirrored (or its
not_copied reason) as the reason.

Each register function answers a remove() that takes the part out again, for
a test. Registering a name twice raises, rather than copying the records
twice. The template's own parts (themes, shortcuts, files) always come first,
whatever order the app registers its own in.
"""
from __future__ import annotations

import copy as copy_module
from dataclasses import dataclass, field, replace
from typing import Any, Callable

from app.core import encryption
from app.core.db import BUCKET_USERS, Record, Transaction
from app.models.users import User, may_act_on_tx, owner_id_tx

# The three answers to a record whose name the target already has.
# CLASH_SUFFIX copies it with " (from <source's display name>)" added.
CLASH_SUFFIX = "suffix"
# CLASH_MERGE puts the copied items into the target's record of that name,
# where the part supports it; elsewhere it is CLASH_SUFFIX.
CLASH_MERGE = "merge"
# CLASH_SKIP leaves it out.
CLASH_SKIP = "skip"

# How many clashing names one part lists. A part with more says so by its
# count alone.
MAX_COPY_CLASHES = 50
# The limit a suffixed name is cut to when a part does not give its own: a
# display name's.
DEFAULT_NAME_MAX = 80


class CopySameAccountError(ValueError):
    def __init__(self) -> None:
        super().__init__("from_user_id must be another account")


class CopyClashModeError(ValueError):
    def __init__(self) -> None:
        super().__init__("on_name_clash must be suffix, merge or skip")


class CopyNoSuchUserError(LookupError):
    """Either account is missing."""

    def __init__(self) -> None:
        super().__init__("no such user")


class CopyNeverError(Exception):
    """Either account is the owner, an owner seat or a service account: a
    409 (code conflict)."""

    def __init__(self) -> None:
        super().__init__("the owner's account, an owner seat and a service account are never copied to or from")


class _DryRun(Exception):
    """Ends a dry run's transaction, so nothing it did is kept."""


def valid_clash_mode(mode: str) -> bool:
    """True for the three answers, and for empty (CLASH_SUFFIX)."""
    return mode in ("", CLASH_SUFFIX, CLASH_MERGE, CLASH_SKIP)


def name_key(name: str) -> str:
    """How two names are compared for a clash: trimmed, in any case."""
    return name.strip().lower()


def suffixed_name(base: str, extension: str, source: str, fits: Callable[[str], bool], taken: Callable[[str], bool] | None) -> str:
    """Puts " (from <source>)" between base and extension, cutting base (then
    the result) until fits, and numbers it (" (from Alice 2)") while taken."""
    result = base + extension
    for number in range(1, 10000):
        suffix = f" (from {source})" if number == 1 else f" (from {source} {number})"
        cut = base
        while cut and not fits(cut + suffix + extension):
            cut = cut[:-1]
        result = cut + suffix + extension
        while not fits(result) and len(result) > 1:
            result = result[:-1]
        if taken is None or not taken(result):
            return result
    return result


@dataclass
class CopyOptions:
    """What a part's copy is told about the copy."""

    # CLASH_SUFFIX, CLASH_MERGE or CLASH_SKIP.
    on_name_clash: str = CLASH_SUFFIX
    # The transaction is thrown away at the end, so a part counts and writes
    # as usual, but writes nothing outside the database.
    dry_run: bool = False
    # The source account's display name, for the suffix.
    from_name: str = ""
    _undo: list[Callable[[], None]] = field(default_factory=list, repr=False)

    def undo(self, action: Callable[[], None]) -> None:
        """Registers action to run when the copy is not kept: a later part
        failed, or it was a dry run. A part that writes outside the database
        (the files part's bytes) takes it back here."""
        self._undo.append(action)

    def suffix(self) -> str:
        """What CLASH_SUFFIX adds to a name: " (from Alice)"."""
        return f" (from {self.from_name})"

    def suffixed_name(self, name: str, limit: int = DEFAULT_NAME_MAX, taken: Callable[[str], bool] | None = None) -> str:
        """name with suffix() added, cut to limit characters, and numbered
        (" (from Alice 2)") while taken says the result is in use."""
        return suffixed_name(name, "", self.from_name, lambda text: len(text) <= limit, taken)


@dataclass
class PartReport:
    """What one part did. name is filled in by the copy."""

    name: str = ""
    copied: int = 0
    merged: int = 0
    skipped: int = 0
    clashes: list[str] = field(default_factory=list)

    def clash(self, name: str) -> None:
        """Notes a name the target already had."""
        if len(self.clashes) < MAX_COPY_CLASHES:
            self.clashes.append(name)


@dataclass
class NotCopiedPart:
    """A kind of record the app leaves behind, and why."""

    name: str
    reason: str


@dataclass
class CopyReport:
    """The whole answer: every part in registration order."""

    dry_run: bool = False
    parts: list[PartReport] = field(default_factory=list)
    not_copied: list[NotCopiedPart] = field(default_factory=list)


class IDMap:
    """The new id of each record copied so far, by part: a later part reads it
    to point at the copies. Ids are looked up by their text, so 7 and "7" are
    the same record; what get answers is the new id as it was set."""

    def __init__(self) -> None:
        self._parts: dict[str, dict[str, Any]] = {}

    def set(self, part: str, old: Any, new: Any) -> None:
        """Records that old in part was copied as new."""
        self._parts.setdefault(part, {})[str(old)] = new

    def get(self, part: str, old: Any, default: Any = None) -> Any:
        """The copy of old in part, or default when it was not copied."""
        return self._parts.get(part, {}).get(str(old), default)


CopyFunction = Callable[[Transaction, User, User, IDMap, CopyOptions], PartReport]

# Why themes and shortcuts stay out of mirrors: they are how a person likes
# the app, not what they made in it.
SETTINGS_NOT_MIRRORED = "a setting, not data: each account keeps its own"


@dataclass
class UserData:
    """One part: a kind of record a person keeps. copy copies from_user's
    records to to_user inside the transaction and says what it did; an
    exception undoes the whole copy, every part's. not_copied, instead of a
    copy, leaves the part behind with that reason.

    mirror (a mirrors.MirrorPart) keeps the part's records in step between two
    accounts; None leaves the part out of mirrors, with not_mirrored as the
    reason. register_user_data_records fills mirror in."""

    name: str
    copy: CopyFunction | None = None
    not_copied: str = ""
    mirror: Any = None
    not_mirrored: str = ""


# The app's parts, in the order they registered. The template's come before
# them (template_parts).
_parts: list[UserData] = []


def template_parts() -> list[UserData]:
    """The template's own parts, first whatever order the app registers in.
    Each line goes with its feature."""
    parts: list[UserData] = []
    parts.append(UserData("themes", copy_themes, not_mirrored=SETTINGS_NOT_MIRRORED))
    parts.append(UserData("shortcuts", copy_shortcuts, not_mirrored=SETTINGS_NOT_MIRRORED))
    # Here and not at the top: user_data_files and mirror_files read this module.
    from app.models.mirror_files import FilesMirror
    from app.models.user_data_files import copy_files

    parts.append(UserData("files", copy_files, mirror=FilesMirror()))
    return parts


def all_parts() -> list[UserData]:
    return template_parts() + _parts


def register_user_data(name: str, copy: CopyFunction, mirror: Any = None, not_mirrored: str = "") -> Callable[[], None]:
    """Adds a part after those already registered. copy(tx, from_user,
    to_user, ids, options) answers a PartReport. mirror (a
    mirrors.MirrorPart) keeps the part's records in step between two accounts;
    without one the part is left out of mirrors, and not_mirrored says why.
    The remove() it answers takes the part out again, for a test. A name
    registered twice is a mistake in the app, and raises at startup rather
    than copying the records twice."""
    return _register(UserData(name, copy=copy, mirror=mirror, not_mirrored=not_mirrored))


def register_user_data_not_copied(name: str, reason: str) -> Callable[[], None]:
    """Says a kind of record is not copied, and why. The reply lists it under
    not_copied, so whoever asked knows it was left behind."""
    return _register(UserData(name, not_copied=reason))


def _register(part: UserData) -> Callable[[], None]:
    if any(each.name == part.name for each in all_parts()):
        raise ValueError(f"register_user_data: {part.name} is registered twice")
    _parts.append(part)

    def remove() -> None:
        if part in _parts:
            _parts.remove(part)

    return remove


def register_user_data_records(
    name: str, bucket: str, user_field: str = "user_id", name_field: str = "name", name_max: int = DEFAULT_NAME_MAX
) -> Callable[[], None]:
    """Registers a part that copies every record of the source's in bucket as
    a new record of the target's, with a new id (the next sequence number, or
    a new random string, like the original's), the clash rule (merge is
    suffix here: a plain record has no items to merge), and the IDMap entry
    old id -> new id under name. Every other field is copied as it is. Mirrors
    keep the same records in step (mirrors.RecordsMirror).

    The bucket's records are JSON objects with an id, the owner's id in
    user_field and a name in name_field (name_max characters at most); one with
    a deleted_at is soft-deleted and is not copied."""

    def copy_records(tx: Transaction, from_user: User, to_user: User, ids: IDMap, options: CopyOptions) -> PartReport:
        report = PartReport()
        theirs: list[Record] = []
        existing: set[str] = set()
        for _, record in tx.all(bucket):
            if record.get("deleted_at") is not None:
                continue
            if record.get(user_field) == from_user.id:
                theirs.append(record)
            elif record.get(user_field) == to_user.id:
                existing.add(name_key(str(record.get(name_field, ""))))
        taken = set(existing)
        for record in theirs:
            record_name = str(record.get(name_field, ""))
            if name_key(record_name) in existing:
                report.clash(record_name)
                if options.on_name_clash == CLASH_SKIP:
                    report.skipped += 1
                    continue
                record_name = options.suffixed_name(record_name, name_max, lambda candidate: name_key(candidate) in taken)
            taken.add(name_key(record_name))
            old_id = record["id"]
            if isinstance(old_id, str):
                new_id: Any = encryption.url_token(12)
            else:
                new_id = tx.next_sequence(bucket)
            made = copy_module.deepcopy(record)
            made["id"] = new_id
            made[user_field] = to_user.id
            made[name_field] = record_name
            tx.put(bucket, new_id, made)
            ids.set(name, old_id, new_id)
            report.copied += 1
        return report

    from app.models.mirrors import RecordsMirror

    return register_user_data(name, copy_records, mirror=RecordsMirror(bucket, user_field, name_field, name_max))


def copy_user_data(store: Any, to_id: int, from_id: int, actor_id: int | None, options: CopyOptions) -> CopyReport:
    """Copies from_id's data to to_id, every part in one transaction: all of
    it or none. actor_id is who asks, for the owner rule (None for the
    operator). Refusals: CopySameAccountError, CopyClashModeError,
    CopyNoSuchUserError, CopyNeverError for the owner, an owner seat or a
    service account, and OwnerProtectedError / OwnerRequiredError from
    may_act_on_tx on either account. A part's exception passes through, after
    the copy is undone."""
    if to_id == from_id:
        raise CopySameAccountError()
    if not valid_clash_mode(options.on_name_clash):
        raise CopyClashModeError()
    options = replace(options, on_name_clash=options.on_name_clash or CLASH_SUFFIX, _undo=[])
    report = CopyReport(dry_run=options.dry_run)
    try:
        with store.transaction() as tx:
            from_record, to_record = tx.get(BUCKET_USERS, from_id), tx.get(BUCKET_USERS, to_id)
            if from_record is None or to_record is None:
                raise CopyNoSuchUserError()
            from_user, to_user = User.from_record(from_record), User.from_record(to_record)
            owner_id = owner_id_tx(tx)
            for user in (from_user, to_user):
                if user.id == owner_id or user.is_seat or user.is_service:
                    raise CopyNeverError()
            for user in (from_user, to_user):
                may_act_on_tx(tx, actor_id, user)
            options.from_name = from_user.display_name
            ids = IDMap()
            for part in all_parts():
                if part.copy is None:
                    report.not_copied.append(NotCopiedPart(part.name, part.not_copied))
                    continue
                done = part.copy(tx, from_user, to_user, ids, options)
                done.name = part.name
                report.parts.append(done)
            if options.dry_run:
                raise _DryRun()
    except _DryRun:
        _take_back(options)
    except BaseException:
        _take_back(options)
        raise
    return report


def _take_back(options: CopyOptions) -> None:
    for action in reversed(options._undo):
        action()
    options._undo = []


def copy_themes(tx: Transaction, from_user: User, to_user: User, ids: IDMap, options: CopyOptions) -> PartReport:
    """Gives to_user from_user's own list of themes, and the one in use, only
    when to_user follows the defaults: a list of their own is never replaced.
    Counted by theme."""
    report = PartReport()
    if from_user.themes is None:
        return report
    if to_user.themes is not None:
        report.skipped = len(from_user.themes)
        return report
    record = tx.get(BUCKET_USERS, to_user.id)
    record["themes"] = copy_module.deepcopy(from_user.themes)
    record["themes_builtins"] = from_user.themes_builtins
    if not to_user.theme_id:
        record["theme_id"] = from_user.theme_id
    tx.put(BUCKET_USERS, to_user.id, record)
    report.copied = len(from_user.themes)
    return report


def copy_shortcuts(tx: Transaction, from_user: User, to_user: User, ids: IDMap, options: CopyOptions) -> PartReport:
    """Gives to_user from_user's changed keys, only when to_user has changed
    none of their own. Counted by shortcut."""
    report = PartReport()
    if not from_user.shortcuts:
        return report
    if to_user.shortcuts:
        report.skipped = len(from_user.shortcuts)
        return report
    record = tx.get(BUCKET_USERS, to_user.id)
    record["shortcuts"] = dict(from_user.shortcuts)
    tx.put(BUCKET_USERS, to_user.id, record)
    report.copied = len(from_user.shortcuts)
    return report


