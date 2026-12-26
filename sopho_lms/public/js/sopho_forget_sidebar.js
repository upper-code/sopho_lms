// SPDX-FileCopyrightText: 2026 Egor Surov
// SPDX-License-Identifier: AGPL-3.0-or-later

// On the sign-in pages (public_access.add_sign_in_script): forget the LMS SPA's stored copy of its
// sidebar settings. frappe-ui keeps a resource's answer in IndexedDB (idb-keyval's database
// "keyval-store", store "keyval") under the resource's cache key, the same for a guest and a
// signed-in user, and LMS reads it there before it asks the server again: a guest's sidebar hides
// links (public_access.guest_sidebar) that the person signing in must see. A database that is not
// there is not made.
(function () {
	var KEY = JSON.stringify(['Sidebar Settings'])
	try {
		var request = window.indexedDB.open('keyval-store')
		request.onupgradeneeded = function () {
			// No such database yet: nothing stored, and none is made here.
			request.transaction.abort()
		}
		request.onerror = function (event) {
			// The abort above, or storage the browser refuses: nothing to forget.
			event.preventDefault()
		}
		request.onsuccess = function () {
			var db = request.result
			try {
				if (db.objectStoreNames.contains('keyval')) {
					var tx = db.transaction('keyval', 'readwrite')
					tx.objectStore('keyval').delete(KEY)
					tx.oncomplete = tx.onerror = tx.onabort = function () {
						db.close()
					}
					return
				}
			} catch (e) {}
			db.close()
		}
	} catch (e) {}
})()
