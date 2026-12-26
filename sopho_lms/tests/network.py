# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The network guard every test of the app runs under (NoNetwork): a test fails when the code under
test tries to reach anything but the bench's own services -- also when that code swallows the
failure. test_egress shows the guard catching LMS's own IP lookup."""

import errno
import ipaddress
import socket
import traceback
from unittest.mock import patch
from urllib.parse import urlsplit

import frappe


class NetworkGuard:
	"""socket.getaddrinfo and socket.socket.connect, patched for the whole process (threads too): a
	name other than the bench's own (localhost, the database, Redis and the web server of the site
	config) is refused (socket.gaierror), and so is a connection to an address other than loopback
	and those the bench's own names resolved to (ConnectionRefusedError) -- another host of a
	private network included; so is a datagram sent to such an address (sendto, sendmsg). Each refusal is
	recorded in `attempts`, with where it came from in `traces`. A module that bound getaddrinfo by
	name before the guard (`from socket import getaddrinfo`) is not covered."""

	def __init__(self):
		self.attempts = []
		hosts = {"localhost", frappe.conf.get("db_host"), frappe.conf.get("webserver_host")}
		for key in ("redis_cache", "redis_queue", "redis_socketio"):
			if frappe.conf.get(key):
				hosts.add(urlsplit(frappe.conf.get(key)).hostname)
		self.hosts = {host for host in hosts if host}
		self.addresses = set()
		self._getaddrinfo = socket.getaddrinfo
		self._connect = socket.socket.connect
		self._connect_ex = socket.socket.connect_ex
		self._sendto = socket.socket.sendto
		self._sendmsg = socket.socket.sendmsg
		# Where each refused attempt came from (the assertion's message).
		self.traces = []
		self._patches = []

	def __enter__(self):
		guard = self

		def getaddrinfo(host, *args, **kwargs):
			name = host.decode() if isinstance(host, bytes) else host
			if name is not None and not guard._local(name):
				guard.record(name)
				raise socket.gaierror(socket.EAI_NONAME, f"sopho_lms test: no outgoing call to {name}")
			answer = guard._getaddrinfo(host, *args, **kwargs)
			guard.addresses.update(str(entry[4][0]) for entry in answer)
			return answer

		def refused(sock, address) -> bool:
			if sock.family in (socket.AF_INET, socket.AF_INET6) and not guard._local(address[0]):
				guard.record(str(address[0]))
				return True
			return False

		def connect(sock, address):
			if refused(sock, address):
				raise ConnectionRefusedError(f"sopho_lms test: no outgoing call to {address[0]}")
			return guard._connect(sock, address)

		def sendto(sock, data, *args):
			address = args[-1]
			if refused(sock, address):
				raise ConnectionRefusedError(f"sopho_lms test: no outgoing datagram to {address[0]}")
			return guard._sendto(sock, data, *args)

		def sendmsg(sock, buffers, *args):
			# sendmsg(buffers[, ancdata[, flags[, address]]]): an address only for an unconnected socket.
			if len(args) >= 3 and args[2] is not None and refused(sock, args[2]):
				raise ConnectionRefusedError(f"sopho_lms test: no outgoing datagram to {args[2][0]}")
			return guard._sendmsg(sock, buffers, *args)

		def connect_ex(sock, address):
			if refused(sock, address):
				return errno.ECONNREFUSED
			return guard._connect_ex(sock, address)

		self._patches = [
			patch("socket.getaddrinfo", getaddrinfo),
			patch.object(socket.socket, "connect", connect),
			patch.object(socket.socket, "connect_ex", connect_ex),
			patch.object(socket.socket, "sendto", sendto),
			patch.object(socket.socket, "sendmsg", sendmsg),
		]
		for each in self._patches:
			each.start()
		return self

	def __exit__(self, *exc):
		for each in reversed(self._patches):
			each.stop()
		return False

	def record(self, where: str):
		self.attempts.append(where)
		self.traces.append(f"{where}:\n{''.join(traceback.format_stack(limit=8)[:-2])}")

	def _local(self, host: str) -> bool:
		if host in self.hosts or host in self.addresses:
			return True
		try:
			return ipaddress.ip_address(host.split("%")[0]).is_loopback
		except ValueError:
			return False


class NoNetwork:
	"""A test case mixin (first among the bases): each test -- setUp and tearDown included -- runs
	under a NetworkGuard (`self.network`) and fails if the code under it tried to call out; so do
	the class's setUpClass and tearDownClass (its fixtures). test_egress checks that every test class
	of the app has it first."""

	@classmethod
	def setUpClass(cls):
		cls._without_network(super().setUpClass, "setUpClass")

	@classmethod
	def tearDownClass(cls):
		cls._without_network(super().tearDownClass, "tearDownClass")

	@classmethod
	def _without_network(cls, run, where: str):
		guard = NetworkGuard().__enter__()
		try:
			run()
		finally:
			guard.__exit__(None, None, None)
		if guard.attempts:
			raise AssertionError(f"{cls.__name__}.{where} tried to call out:\n" + "\n".join(guard.traces))

	def setUp(self):
		# Removed by a cleanup, which runs also when setUp or tearDown fails; the cleanups run
		# after tearDown, last added first: the check, then the guard's removal.
		self.network = NetworkGuard().__enter__()
		self.addCleanup(self.network.__exit__, None, None, None)
		self.addCleanup(self._no_attempts)
		super().setUp()

	def _no_attempts(self):
		self.assertEqual(
			self.network.attempts, [], "the code under test tried to call out:\n" + "\n".join(self.network.traces)
		)


