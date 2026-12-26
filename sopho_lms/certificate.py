# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Certificates: none for a course whose required Sopho exams the member has not passed, and the
Sopho scores for a certificate template to print."""

import frappe
from frappe import _
from frappe.utils import flt

from sopho_lms.gate import (
	SophoCertificateBlocked,
	any_sopho_requirement,
	passed_requirements,
	required_placements_in_course,
)
from sopho_lms.results import merged_summary, summaries

IDENTITY_FIELDS = ("member", "course", "batch_name")


def guard_certificate(doc, method=None):
	"""LMS Certificate before_validate. Checked when a certificate is issued or re-homed, as LMS
	checks its own criteria (LMSCertificate.validate), so editing an issued one never fails.

	Every way LMS issues one goes through here: the learner's create_certificate, the course
	dashboard, the evaluator's save_certificate_details, batch certificates, the evaluation
	mapping and the desk. A course certificate checks that course; a batch certificate without a
	course checks every course of the batch.
	"""
	if not doc.member or not any_sopho_requirement():
		return
	if not doc.is_new():
		before = doc.get_doc_before_save()
		if before and all(before.get(field) == doc.get(field) for field in IDENTITY_FIELDS):
			return

	if doc.course:
		courses = [doc.course]
	elif doc.batch_name:
		courses = frappe.get_all(
			"Batch Course", filters={"parent": doc.batch_name, "parenttype": "LMS Batch"}, pluck="course"
		)
	else:
		return

	missing = []
	for course in courses:
		placements = required_placements_in_course(course)
		# Only a pass scored in this course counts (gate.passed_placements), of any countable issue of
		# the exam (gate.passed_requirements: the group rule).
		passed = passed_requirements(doc.member, [row.name for row in placements], course)
		missing += [row.title or row.name for row in placements if row.name not in passed]
	if missing:
		frappe.throw(
			_("{0} has not passed the Sopho exams this certificate requires: {1}").format(
				doc.member, ", ".join(missing)
			),
			SophoCertificateBlocked,
		)


def sopho_course_summary(member: str, course: str) -> dict:
	"""For a certificate print format: {{ sopho_course_summary(doc.member, doc.course) }}.

	items: one per required exam of the course (its current issue: a reissued exam's issues are one
	item -- the group rule, reissue.py), from the member's results scored in this course (a result
	belongs to the course it was scored in) of the exam's countable issues, with the current and the
	best score in percent -- None when there is none, or when the current result carried no score
	(current_scored false); passed: a pass of any of them; average_best: the mean of the best
	scores, the course's Sopho total."""
	from sopho_lms.reissue import countable_members, ranks

	placements = required_placements_in_course(course)
	groups = countable_members([row.name for row in placements])
	names = sorted({name for members in groups.values() for name in members})
	found = {row.placement: row for row in summaries(member=member, course=course, placements=names)} if names else {}
	rank = ranks(names)
	items = []
	for row in placements:
		result = merged_summary([found.get(name) for name in groups.get(row.name, [row.name])], rank)
		current = result.current if result else None
		items.append(
			frappe._dict(
				title=row.title,
				passed=bool(result and result.passed),
				current_percent=flt(current.percent, 1) if current and current.percent is not None else None,
				current_scored=bool(current and current.percent is not None),
				best_percent=flt(result.best, 1) if result and result.best is not None else None,
			)
		)
	scored = [item.best_percent for item in items if item.best_percent is not None]
	return frappe._dict(
		items=items,
		all_passed=bool(items) and all(item.passed for item in items),
		average_best=flt(sum(scored) / len(scored), 1) if scored else None,
	)

