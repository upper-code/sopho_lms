# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""What the realtime server tells a socket (docs/site-policy.md, "What a guest sees", "Realtime rooms").

Every socket of a site -- a guest's too (Frappe's realtime `connect` allows guests) -- joins the
room `website`, and every guest joins the one room `user:Guest`. Frappe 16's Discussion Reply
published each reply into `website`: the reply's card (the author's full name, photo, profile
link, the text), the topic (its owner's address, the course or batch it belongs to, its title)
and the reply's owner -- to anyone with a socket open, and a signed-in learner of one course saw
the discussions of every other. LMS 16.6 keeps its lessons' and batches' discussions in Discussion
Reply.

- DiscussionReply (hooks.override_doctype_class) publishes the same three events into `website`
  without anything in them: LMS's SPA only reloads its replies on them
  (lms.lms.utils.get_discussion_replies, which checks the reader's permission) and reads nothing
  of the message. Frappe's old web template "Discussions" (a Web Page's, which reads the message)
  no longer updates live: a company site has no such page.
- realtime_has_permission (hooks.override_whitelisted_methods): the realtime server asks
  `frappe.realtime.has_permission` before a socket joins a doctype's or a document's room; for a
  guest Frappe answered "not found" for a missing document and "not permitted" for an existing
  one -- whether any document of any doctype exists (a user by an address). A guest is refused
  alike, without a read. The room of a whole doctype (asked for without a document's name) is a
  System User's: its events name the account that saved a document. LMS's pages join none.

public_access.check() reports the override gone and any other publication into `website` in Frappe's,
LMS's or Payments' sources (public_access.WEBSITE_PUBLICATIONS), and every realtime event a guest may
send (public_access.REALTIME_GUEST_EVENTS).
"""

import inspect
import pathlib
import re

import frappe
from frappe import _
from frappe.permissions import is_system_user
from frappe.realtime import get_website_room
from frappe.website.doctype.discussion_reply.discussion_reply import DiscussionReply as FrappeDiscussionReply

DOCTYPE = "Discussion Reply"
# The events Frappe's Discussion Reply publishes into the website room.
EVENTS = {"on_update": "update_message", "after_insert": "publish_message", "after_delete": "delete_message"}
FRAPPE_HAS_PERMISSION = "frappe.realtime.has_permission"
# The handler of `doctype_subscribe` in the realtime servers' sources, asking about the doctype alone.
_ASKS_WITHOUT_A_NAME = re.compile(r"""["']doctype_subscribe["'](?:(?!_subscribe["']|_unsubscribe["']).)*?has_permission\(doctype\)""", re.S)


class DiscussionReply(FrappeDiscussionReply):
	"""Frappe's Discussion Reply, its realtime events carrying nothing (LMS's SPA reloads on them)."""

	def on_update(self):
		signal(EVENTS["on_update"])

	def after_insert(self):
		signal(EVENTS["after_insert"])

	def after_delete(self):
		signal(EVENTS["after_delete"])


def signal(event: str):
	frappe.publish_realtime(event=event, message={}, room=get_website_room(), after_commit=True)


@frappe.whitelist(allow_guest=True)
def realtime_has_permission(doctype: str, name: str, ptype: str = "read") -> bool:
	"""frappe.realtime.has_permission (the realtime server's check before a socket joins a room),
	answering a guest "not permitted" whatever the document: no document's existence learned. Without a
	document's name -- the room of a whole doctype -- anyone but a System User is answered so."""
	if frappe.session.user == "Guest" or (not name and not is_system_user()):
		frappe.flags.disable_traceback = True
		frappe.throw(_("Not permitted"), frappe.PermissionError)
	from frappe.realtime import has_permission

	return has_permission(doctype, name, ptype)


def check() -> list[str]:
	"""Whether the realtime servers' sources still hold the question about a doctype's room without a
	document's name (that they act on the answer: test_public, with a server), and the framework's check still takes what this one hands on (part of public_access.check)."""
	problems = []
	try:
		taken = inspect.signature(frappe.get_attr(FRAPPE_HAS_PERMISSION)).bind("doctype", "name", "ptype").arguments
		if any(parameter != value for parameter, value in taken.items()):
			problems.append(f"public: {FRAPPE_HAS_PERMISSION} takes its arguments in another order: {list(taken)}")
	except Exception as error:
		problems.append(f"public: {FRAPPE_HAS_PERMISSION} is no longer called so: {error!r}"[:300])
	package = pathlib.Path(frappe.get_app_path("frappe"))
	for source in (package.parent / "realtime" / "handlers.js", package / "realtime" / "handlers.py"):
		try:
			text = source.read_text(encoding="utf-8")
		except OSError as error:
			problems.append(f"public: the realtime server's {source.name} cannot be read: {error!r}"[:300])
			continue
		if not _ASKS_WITHOUT_A_NAME.search(text):
			problems.append(f"public: {source.name} no longer asks {FRAPPE_HAS_PERMISSION} before a doctype's room -- review discussions.py")
	return problems
