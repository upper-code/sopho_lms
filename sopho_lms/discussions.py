# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""What the realtime server tells a socket that is not signed in (docs/site-policy.md, "What a guest sees").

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
  alike, without a read.

public_access.check() reports the override gone and any other publication into `website` in Frappe's,
LMS's or Payments' sources (public_access.WEBSITE_PUBLICATIONS), and every realtime event a guest may
send (public_access.REALTIME_GUEST_EVENTS).
"""

import frappe
from frappe import _
from frappe.realtime import get_website_room
from frappe.website.doctype.discussion_reply.discussion_reply import DiscussionReply as FrappeDiscussionReply

DOCTYPE = "Discussion Reply"
# The events Frappe's Discussion Reply publishes into the website room.
EVENTS = {"on_update": "update_message", "after_insert": "publish_message", "after_delete": "delete_message"}
FRAPPE_HAS_PERMISSION = "frappe.realtime.has_permission"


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
	answering a guest "not permitted" whatever the document: no document's existence learned."""
	if frappe.session.user == "Guest":
		frappe.flags.disable_traceback = True
		frappe.throw(_("Not permitted"), frappe.PermissionError)
	from frappe.realtime import has_permission

	return has_permission(doctype, name, ptype)
