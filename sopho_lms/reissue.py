# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""An exam reissued: a new placement of the same lesson that replaces an earlier one once the tool
confirms it (docs/reissue-and-restore.md; docs/connector-interface.md, "Reissue").

A **group** is an exam's issues: its first placement (the root, `reissue_group` = its own name once
it is first reissued) and every placement made to replace a member (`replaces`, `reissue_group` =
the root). A placement never reissued is a group of its own (`reissue_group` empty).

- The **holder** is the member with neither `replaced_by` nor `reissue_state`: exactly one per
  group. It alone holds the lesson's requirement (active and required) and the gradebook's column,
  and only it is reissued.
- A **countable** member is one without `reissue_state`: the holder and the replaced ones. A pass
  of any countable member, scored in the lesson's course, meets the holder's requirement (gate.py,
  certificate.py, completion: "the group rule"). Pending members have no results (a learner gets no
  launch role), Unconfirmed and Cancelled ones count for nothing.
- A reissue (connector.create_placement with `replaces`) makes the new placement **Pending**:
  active, not required, the replaced one's rule and pass mark, the same lesson. The tool's notice
  of its first launch (connector.confirm_replacement) makes it the holder with the replaced one's
  active, required, rule and pass mark as they are then; the replaced one keeps `active` (a retake
  in an open window still counts), loses `required` and gets `replaced_by`; other Pending reissues
  of it become **Unconfirmed** (and inactive). An author may **cancel** a Pending reissue
  (inactive, `Cancelled`); a notice that comes after it wins (the cancel is undone).
- A holder an operator marked **lost** (the tool no longer has it after a restore: mark_lost) keeps
  the requirement and its passes (launching no one once the tool no longer has it -- lost_at_tool;
  the tool still decides for successor_lost); its author places the exam anew as the
  **next issue** -- a reissue the tool is not told about (an ordinary Deep Linking request), which
  becomes the holder at once.

Invariants, on every write path (SophoPlacement.validate: REST, desk, the connector): an ordinary
insert clears the group's fields -- only the operations here fill them (`flags.sopho_group_write`);
a save re-reads them from the database; a member's lesson never changes and no member is deleted;
the group is one course's (a member is made in the lesson's course, which is the replaced one's);
a non-holder's rule, pass mark, title and `required` are frozen, and of its `active` only a
replaced member's may change.

Locks (docs/concurrency.md): every write of a group (a reissue, a confirmation, a cancel, a
lost mark) takes the root's row, then the other members (exclusive, by the `reissue_group` index,
in name order) and decides on what it reads then -- two writers of one group meet on the root's
row. A result's writer reads its placement's holder with a shared lock after its own placement's
(locked_holder): a group's write, which locks every member, then waits for the result or is seen
whole."""

import frappe
from frappe import _
from frappe.utils import cint, flt, now_datetime

from sopho_lms.gate import PLACEMENT

PENDING, UNCONFIRMED, CANCELLED = "Pending", "Unconfirmed", "Cancelled"
STATES = (PENDING, UNCONFIRMED, CANCELLED)
LOST_AT_TOOL, SUCCESSOR_LOST = "lost_at_tool", "successor_lost"
LOST_REASONS = (LOST_AT_TOOL, SUCCESSOR_LOST)
# Written only by this module's operations; a form or a REST call never changes them.
GROUP_FIELDS = (
	"reissue_group",
	"replaces",
	"replaced_by",
	"replaced_at",
	"reissue_state",
	"lost_at",
	"lost_reason",
	"lost_note",
)
# The site config flag that turns reissuing on (off by default).
FLAG = "sopho_reissue"
# What a member's row carries for the decisions here.
ROW_FIELDS = (
	"name",
	"title",
	"lesson",
	"course",
	"active",
	"required",
	"completion_rule",
	"pass_percent",
	"creation",
	*GROUP_FIELDS,
)
# SQL: a member that is the holder / that counts.
HOLDER_SQL = "coalesce(`replaced_by`, '') = '' and coalesce(`reissue_state`, '') = ''"
COUNTABLE_SQL = "coalesce(`reissue_state`, '') = ''"


def enabled() -> bool:
	"""Whether reissuing is on for this site (the site config flag `sopho_reissue`)."""
	return bool(cint(frappe.conf.get(FLAG)))


def is_holder(row) -> bool:
	return not row.get("replaced_by") and not row.get("reissue_state")


def is_countable(row) -> bool:
	return not row.get("reissue_state")


def root_of(row) -> str:
	return row.get("reissue_group") or row.get("name")


# --- Reading -----------------------------------------------------------------------------------


def members(root: str, lock: bool = False) -> list[frappe._dict]:
	"""The group's members (the root and those naming it), in name order. lock: exclusive, the root's
	row first (by its primary key), then the others by the `reissue_group` index -- the order of
	every group write."""
	clause = " for update" if lock else ""
	fields = ", ".join(f"`{field}`" for field in ROW_FIELDS)
	found = frappe.db.sql(f"select {fields} from `tab{PLACEMENT}` where `name` = %s{clause}", (root,), as_dict=True)
	if lock and (not found or not found[0].reissue_group):
		# Not a group yet (its first reissue) or gone: no member names it -- only a group write, which
		# holds this row, gives a placement the root's name. No locking read of an empty range, whose gap
		# lock two first reissues of different placements could deadlock on with their writes.
		return found
	others = frappe.db.sql(
		f"select {fields} from `tab{PLACEMENT}`{_by_group()} where `reissue_group` = %s and `name` != %s "
		f"order by `name`{clause}",
		(root, root),
		as_dict=True,
	)
	return sorted(found + others, key=lambda row: row.name)


def _by_group() -> str:
	"""On MariaDB, the `reissue_group` index for the locking reads of a group: a plan that scanned the
	table would lock every placement's row it read."""
	return f" force index (`{GROUP_INDEX}`)" if frappe.db.db_type == "mariadb" else ""


# The name _by_group forces. Frappe names a search_index field's index after the field when it creates
# the table (a fresh site: `reissue_group`) and `<field>_index` when it adds the field to an existing
# table (a site migrated from before the field): ensure_group_index gives every site this one name.
GROUP_INDEX = "reissue_group_index"
GROUP_COLUMN = "reissue_group"


def ensure_group_index(table: str = f"tab{PLACEMENT}") -> None:
	"""Give the group's index the name _by_group forces (MariaDB; on other databases no hint is used):
	the first index of the column fit for the reads (on it alone, _unfit) renamed when it has another
	name -- one index, as before -- added when the column has none fit. Idempotent:
	nothing is changed (and no DDL commits the transaction) when the name is there. Run on install and
	every migrate (install.after_migrate) -- not a patch, which a fresh install marks done without
	running it. Raises when the index is still not right after it: without it every group read fails,
	so the install or migrate fails loudly rather than leaving the site's reissues broken."""
	if frappe.db.db_type != "mariadb":
		return
	if not _index_rows(table, GROUP_INDEX):
		existing = next((key for key in _column_indexes(table) if not _unfit(_index_rows(table, key))), None)
		try:
			if existing:
				frappe.db.sql_ddl(f"alter table `{table}` rename index `{existing}` to `{GROUP_INDEX}`")
			else:
				frappe.db.sql_ddl(f"alter table `{table}` add index `{GROUP_INDEX}` (`{GROUP_COLUMN}`)")
		except Exception:
			# Another migrate of the site may have made it meanwhile: only what is there now counts.
			if group_index_problems(table):
				raise
	problems = group_index_problems(table)
	if problems:
		raise RuntimeError("; ".join(problems))


def group_index_problems(table: str = f"tab{PLACEMENT}") -> list[str]:
	"""Whether the index _by_group forces is there and fit for the group's locking reads (MariaDB)."""
	if frappe.db.db_type != "mariadb":
		return []
	rows = _index_rows(table, GROUP_INDEX)
	if not rows:
		return [f"reissue: {table} has no index {GROUP_INDEX} -- every reissue would fail"]
	unfit = _unfit(rows)
	return [f"reissue: {table}'s index {GROUP_INDEX} {unfit}"] if unfit else []


def _unfit(rows: list) -> str | None:
	"""Why an index does not serve the group's locking reads, if it does not: on the group's column
	alone (a wider one reads a group in another order than the name order its locks are taken in), the
	whole value (a prefix would lock other groups' rows), not unique (members share the root's name),
	a B-tree, not ignored (a forced ignored index is an error)."""
	if [row.Column_name for row in rows] != [GROUP_COLUMN]:
		return f"is on {[row.Column_name for row in rows]}, not on {GROUP_COLUMN} alone"
	row = rows[0]
	if row.Sub_part is not None:
		return f"indexes a prefix ({row.Sub_part}) of {GROUP_COLUMN}"
	if not cint(row.Non_unique):
		return "is unique"
	if (row.Index_type or "").upper() != "BTREE":
		return f"is {row.Index_type}, not BTREE"
	if (row.get("Ignored") or "NO").upper() == "YES":
		return "is ignored"
	return None


def _column_indexes(table: str) -> list[str]:
	"""The indexes whose first column is the group's, in the table's order of its indexes."""
	rows = frappe.db.sql(
		f"show index from `{table}` where Column_name = %s and Seq_in_index = 1", (GROUP_COLUMN,), as_dict=True
	)
	return list(dict.fromkeys(row.Key_name for row in rows))


def _index_rows(table: str, index: str) -> list:
	rows = frappe.db.sql(f"show index from `{table}` where Key_name = %s", (index,), as_dict=True)
	return sorted(rows, key=lambda row: row.Seq_in_index)


def holder_of(placement: str) -> frappe._dict | None:
	"""The holder of the placement's group (a plain read); the placement itself when it is in no
	group; None for no such placement."""
	row = frappe.db.get_value(PLACEMENT, placement, ROW_FIELDS, as_dict=True) if placement else None
	if not row or not row.reissue_group:
		return row
	return next((member for member in members(row.reissue_group) if is_holder(member)), None)


def locked_holder(root: str) -> frappe._dict | None:
	"""The holder of the group, read with a shared lock (a result's writer and re-judging, after
	their own placement's shared lock): a group write, which locks every member exclusively, waits
	for it or is seen whole."""
	from sopho_lms.results import share_lock

	rows = frappe.db.sql(
		f"select `name`, `lesson`, `course`, `active`, `required` from `tab{PLACEMENT}`{_by_group()} "
		f"where `reissue_group` = %s and {HOLDER_SQL} {share_lock()}",
		(root,),
		as_dict=True,
	)
	return rows[0] if rows else None


def countable_members(placements: list[str], lock: bool = False) -> dict[str, list[str]]:
	"""placement -> the names of its group's countable members (itself first; itself alone outside a
	group). lock: the group members read with a shared lock (a completion after the member's User
	row: a confirmation committed after the snapshot is seen)."""
	from sopho_lms.results import share_lock

	if not placements:
		return {}
	if lock:
		# The placements' groups as committed now too: a first reissue (and its confirmation) committed
		# after the snapshot is seen.
		rows = frappe.db.sql(
			f"select `name`, `reissue_group` from `tab{PLACEMENT}` where `name` in %(names)s {share_lock()}",
			{"names": tuple(placements)},
			as_dict=True,
		)
	else:
		rows = frappe.get_all(PLACEMENT, filters={"name": ("in", list(placements))}, fields=["name", "reissue_group"])
	groups = sorted({row.reissue_group for row in rows if row.reissue_group})
	found = {}
	if groups:
		for name, group in frappe.db.sql(
			f"select `name`, `reissue_group` from `tab{PLACEMENT}`{_by_group()} where `reissue_group` in %(groups)s "
			f"and {COUNTABLE_SQL} order by `creation`, `name`{' ' + share_lock() if lock else ''}",
			{"groups": tuple(groups)},
		):
			found.setdefault(group, []).append(name)
	answer = {}
	for row in rows:
		names = [row.name]
		if row.reissue_group:
			names += [name for name in found.get(row.reissue_group, []) if name != row.name]
		answer[row.name] = names
	return answer


def ranks(names: list[str]) -> dict:
	"""placement -> (str(creation), name): which of two issues is the later one (results.merged_summary,
	the gradebook's current result at an equal timestamp)."""
	if not names:
		return {}
	return {
		row.name: (str(row.creation), row.name)
		for row in frappe.get_all(PLACEMENT, filters={"name": ("in", list(names))}, fields=["name", "creation"])
	}


# --- Group writes ------------------------------------------------------------------------------


class GroupRefused(Exception):
	"""A group write refused: args[0] is the connector's status."""


def _locked(placement: str) -> tuple[frappe._dict, list[frappe._dict]]:
	"""(the placement's row, its group's members), every member locked exclusively (members)."""
	from sopho_lms.results import share_lock

	if not _name(placement):
		raise GroupRefused("unknown_placement")
	# The root from a plain read: a group's root never changes once set, and a placement whose
	# snapshot shows no group is its own root (no existing placement ever joins another's group).
	row = frappe.db.get_value(PLACEMENT, placement, ["name", "reissue_group"], as_dict=True)
	if not row:
		# Inserted after this transaction's snapshot (a reissue committed since): a locking read sees
		# it -- a shared lock on it before the root's, the one place the root is not first (a deadlock
		# there MariaDB breaks).
		found = frappe.db.sql(
			f"select `name`, `reissue_group` from `tab{PLACEMENT}` where `name` = %s {share_lock()}",
			(placement,),
			as_dict=True,
		)
		row = found[0] if found else None
	if not row:
		raise GroupRefused("unknown_placement")
	group = members(root_of(row), lock=True)
	found = next((member for member in group if member.name == placement), None)
	if not found or root_of(found) != root_of(row):
		# Became a member of a group whose root is another placement since the plain read: a group's
		# root never changes once set, so this is a placement deleted meanwhile.
		raise GroupRefused("unknown_placement")
	return found, group


def lock_for_reissue(placement: str) -> tuple[frappe._dict, list[frappe._dict]]:
	"""The placement to reissue and its group, locked (members): it must be its group's holder.
	GroupRefused(unknown_placement | not_holder)."""
	target, group = _locked(placement)
	if not is_holder(target):
		raise GroupRefused("not_holder")
	return target, group


def successor_fields(target) -> dict:
	"""The fields of a reissue of `target` (the group's holder): its lesson, its rule and pass mark;
	Pending (active, not required) -- or, for a holder marked lost (the next issue, which the tool is
	not asked to confirm), the holder at once: active (the author places it to launch it) and required
	only when the lost one held the requirement -- required and switched on: a requirement its author
	switched off is not switched on again by the next issue."""
	fields = {
		"lesson": target.lesson,
		"completion_rule": target.completion_rule,
		"pass_percent": flt(target.pass_percent),
		"reissue_group": root_of(target),
		"replaces": target.name,
		"active": 1,
	}
	if target.lost_at:
		fields.update(required=cint(cint(target.required) and cint(target.active)), reissue_state="")
	else:
		fields.update(required=0, reissue_state=PENDING)
	return fields


def after_successor_insert(target, group: list, successor: str, modified_by: str | None = None):
	"""In the reissue's transaction, after the new placement's insert: the group's root marked (the
	first reissue), and for a next issue (the target lost) the target replaced at once."""
	if not target.reissue_group:
		frappe.db.set_value(PLACEMENT, target.name, "reissue_group", target.name, modified_by=modified_by)
	if target.lost_at:
		_replace(target, group, successor, modified_by)


def _replace(target, group: list, successor: str, modified_by: str | None):
	"""target replaced by successor: required no more (its active kept: a retake in an open window
	still counts); the other Pending reissues of it Unconfirmed and inactive."""
	frappe.db.set_value(
		PLACEMENT,
		target.name,
		{"replaced_by": successor, "replaced_at": now_datetime(), "required": 0},
		modified_by=modified_by,
	)
	for member in group:
		if member.name != successor and member.replaces == target.name and member.reissue_state == PENDING:
			frappe.db.set_value(
				PLACEMENT, member.name, {"reissue_state": UNCONFIRMED, "active": 0}, modified_by=modified_by
			)


def confirm(successor: str, predecessor: str) -> str:
	"""The tool confirmed that `successor` replaces `predecessor` (its first launch): confirmed |
	already (this very edge is on record -- checked before anything else) | predecessor_pending (the
	predecessor itself waits for its own confirmation, or was cancelled and its confirmation has not
	come yet) | mismatch (the site's history differs: another group, the successor was not made to
	replace it, the predecessor replaced by another or Unconfirmed) | unknown_placement.

	One transaction, placement rows only (the group's, locked as every group write locks them): the
	predecessor gets replaced_by, replaced_at, required 0 (its active stays); the successor becomes
	the holder with the predecessor's active, required, rule and pass mark as they are now; the
	other Pending reissues of the predecessor become Unconfirmed and inactive. A cancelled successor
	is confirmed all the same: the tool decides who launches."""
	from sopho_lms import rejudge

	if not _name(successor) or not _name(predecessor):
		return "unknown_placement"
	try:
		new, group = _locked(successor)
	except GroupRefused as refused:
		return refused.args[0]
	old = next((member for member in group if member.name == predecessor), None)
	if old is None:
		# Another exam's placement, or none: a locking read (a plain one could answer from a snapshot
		# older than the predecessor's insert).
		from sopho_lms.results import share_lock

		there = frappe.db.sql(f"select 1 from `tab{PLACEMENT}` where `name` = %s {share_lock()}", (predecessor,))
		return "mismatch" if there else "unknown_placement"
	if old.replaced_by == successor and new.replaces == predecessor:
		return "already"
	if new.replaces != predecessor or not new.reissue_group:
		return "mismatch"
	if old.reissue_state in (PENDING, CANCELLED):
		return "predecessor_pending"
	if old.reissue_state or old.replaced_by:
		return "mismatch"
	if new.reissue_state not in (PENDING, CANCELLED):
		return "mismatch"
	_replace(old, group, successor, None)
	before = frappe._dict(completion_rule=new.completion_rule, pass_percent=new.pass_percent)
	frappe.db.set_value(
		PLACEMENT,
		successor,
		{
			"reissue_state": "",
			"active": cint(old.active),
			"required": cint(old.required),
			"completion_rule": old.completion_rule,
			"pass_percent": flt(old.pass_percent),
		},
	)
	if _loosened(before, old):
		# A Pending reissue has no learner's results; whatever it has (a teacher's, one written while
		# this waited for the group's locks) is judged anew -- a run without results ends at once.
		rejudge.start(successor)
	return "confirmed"


def _loosened(before, after) -> bool:
	if before.completion_rule == "Passed" and after.completion_rule == "Attempted":
		return True
	return before.completion_rule == after.completion_rule == "Passed" and flt(after.pass_percent) < flt(
		before.pass_percent
	)


def cancel(placement: str) -> str:
	"""An author cancels a Pending reissue: Cancelled and inactive (no one launches it). cancelled |
	not_pending | unknown_placement."""
	try:
		row, _group = _locked(placement)
	except GroupRefused as refused:
		return refused.args[0]
	if row.reissue_state != PENDING:
		return "not_pending"
	frappe.db.set_value(PLACEMENT, placement, {"reissue_state": CANCELLED, "active": 0})
	return "cancelled"


def mark_lost(placement: str, reason: str, note: str | None = None) -> str:
	"""An operator's mark (docs/reissue-and-restore.md): the group's holder is lost at the tool -- it no
	longer has it (lost_at_tool: the tool's database was rolled back past it), or it replaced it with
	an issue this site lost in a restore (successor_lost). The holder keeps the requirement and its
	passes -- launches no one when the tool no longer has it (lost_at_tool; launch_context: `lost`),
	while the tool still decides for successor_lost (a retake in an open window) -- and its author
	places the exam anew as the next issue. A placement marked successor_lost may be marked lost_at_tool
	later (a later restore of the tool lost it too): the reason and the note change, with a comment of
	their own. marked | already (the same reason again, or lost_at_tool already) | not_holder |
	unknown_placement."""
	if reason not in LOST_REASONS:
		raise ValueError(f"reason must be one of {LOST_REASONS}")
	try:
		row, _group = _locked(placement)
	except GroupRefused as refused:
		return refused.args[0]
	if not is_holder(row):
		return "not_holder"
	note = (note or "")[:140] or None
	if row.lost_at and (row.lost_reason == reason or row.lost_reason == LOST_AT_TOOL):
		# The same decision again (or a placement the tool no longer has: nothing worse can follow).
		return "already"
	# Not marked yet, or successor_lost becoming lost_at_tool (a later restore of the tool lost the
	# placement itself): the new decision, with its own note and audit comment.
	frappe.db.set_value(PLACEMENT, placement, {"lost_at": now_datetime(), "lost_reason": reason, "lost_note": note})
	frappe.get_doc(PLACEMENT, placement).add_comment(
		"Info",
		_("Marked lost at the tool by {0} ({1}{2}).").format(
			frappe.session.user, reason, f": {note}" if note else ""
		),
	)
	return "marked"


def _name(value) -> bool:
	return isinstance(value, str) and bool(value)
