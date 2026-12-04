/*
 * The admin panel's live "Needs Attention" bell.
 *
 * The server draws the bell when a page loads; this script keeps it current afterwards, so a
 * customer's reservation shows up without anyone refreshing. Every few seconds it asks the
 * live feed (api/notifications/, see arabela_admin/notifications.py) what needs attention. When
 * something changed it swaps the fresh HTML into the bell, and for anything NEW it plays a
 * chime, shows a toast, flags the tab title and -- if switched on -- raises a desktop pop-up.
 *
 * CLICKING a notification (in the bell, in "View all", on a toast or on a desktop pop-up) saves it as read for this account and then opens
 * its page, so it is already gone there. "Mark all as read" saves every one listed (a second press confirms).
 *
 * What it relies on (all in templates/arabela_admin/partials/notifications.html):
 *   - #arabela-notifier             the bell's root; its data-notif-* attributes are the settings
 *   - [data-notif-region="..."]     badge, chip, list, footer, modal: the parts that get swapped
 *   - li[data-key][data-alert]      every notification row (stable identity + whether it alerts); its link opens the page
 *   - [name="csrfmiddlewaretoken"]  in the bell: needed to save a click (data-notif-read is where it is saved)
 *   - [data-notif-action] / [data-notif-filter]   the buttons inside the swapped HTML
 *
 * What each person has already seen/heard (the "New" pill, the chime) lives in their own browser (localStorage). What they CLICKED is saved
 * on the server, so it is gone on every page and device they use.
 */
(function () {
  'use strict';

  var root = document.getElementById('arabela-notifier');
  if (!root || window.ArabelaNotifier) { return; }

  var cfg = {
    feed: root.getAttribute('data-notif-feed'),
    read: root.getAttribute('data-notif-read'),
    login: root.getAttribute('data-notif-login'),
    user: root.getAttribute('data-notif-user') || '0',
    sound: root.getAttribute('data-notif-sound'),
    icon: root.getAttribute('data-notif-icon')
  };

  var VISIBLE_ROWS = 6;              // rows the dropdown shows (the rest are in "View all")
  var FIRST_POLL_MS = 10000;         // the page was just drawn by the server, so no rush
  var POLL_VISIBLE_MS = 15000;       // how often to check while you are looking at the page
  var POLL_HIDDEN_MS = 30000;        // ...and while the tab is in the background
  var MAX_BACKOFF_MS = 120000;       // when the server is slow or unreachable
  var MIN_GAP_MS = 3000;             // never poll more often than this, whatever fires
  var QUIET_POLLS = 4;               // this many checks in a row with nothing new and nobody at the page: check half as often (each one costs the server real work)
  var REQUEST_TIMEOUT_MS = 12000;
  var TOAST_MS = 9000;
  var MAX_TOASTS = 3;
  var ANNOUNCED_TTL_MS = 6 * 60 * 60 * 1000;
  var SAVE_WAIT_MS = 2500;           // a click waits this long, at most, to be saved before its page opens
  var CONFIRM_MS = 4000;             // "Mark all as read": the second press has this long

  // ------------------------------------------------------------------ storage (per browser)
  var NS = 'arabela.notif.';
  var SEEN_KEY = 'seen2.' + cfg.user;           // keys of the notifications this person has looked at
  var ANNOUNCED_KEY = 'announced.' + cfg.user;  // what has already been heard / toasted (shared by tabs)
  var PREFS_KEY = 'prefs';                      // { sound, desktop } -- per browser

  function load(name, fallback) {
    try {
      var raw = window.localStorage.getItem(NS + name);
      return raw === null ? fallback : JSON.parse(raw);
    } catch (e) { return fallback; }
  }
  function save(name, value) {
    try { window.localStorage.setItem(NS + name, JSON.stringify(value)); } catch (e) { /* private mode: carry on without saving */ }
  }

  var prefs = readPrefs();
  function readPrefs() {
    var stored = load(PREFS_KEY, {});
    return { sound: stored.sound !== false, desktop: stored.desktop === true };
  }

  // ------------------------------------------------------------------ state
  var initialKeys = [];
  try {
    var keysEl = document.getElementById('arabela-notif-keys');
    initialKeys = keysEl ? JSON.parse(keysEl.textContent || '[]') : [];
  } catch (e) { initialKeys = []; }

  var version = root.getAttribute('data-notif-version') || '';
  var known = new Set(initialKeys);   // keys already on screen -- a key not in here is NEW
  var seen = (function () {
    var stored = load(SEEN_KEY, null);
    if (stored === null) {              // first time on this browser: whatever is waiting now isn't "new"
      save(SEEN_KEY, initialKeys);
      return new Set(initialKeys);
    }
    return new Set(stored);
  })();
  var visibleNew = new Set();           // rows to keep marked "New" while the bell is open
  var filter = 'all';                   // the "View all" window's current tab
  var pendingHtml = null;               // a swap held back while you are pointing at the list
  var isOpen = { dropdown: false, modal: false };

  // ------------------------------------------------------------------ small DOM helpers
  function region(name) { return root.querySelector('[data-notif-region="' + name + '"]'); }
  function modalList() { return root.querySelector('[data-notif-modal-list]'); }
  function rowsOf(ul) {
    return ul ? Array.prototype.filter.call(ul.children, function (el) {
      return el.tagName === 'LI' && el.hasAttribute('data-key');
    }) : [];
  }
  function keyOf(li) { return li.getAttribute('data-key'); }
  function findRow(container, key) {
    var rows = container ? container.querySelectorAll('li[data-key]') : [];
    for (var i = 0; i < rows.length; i++) { if (keyOf(rows[i]) === key) { return rows[i]; } }
    return null;
  }
  function openBell() { window.dispatchEvent(new CustomEvent('arabela-open-bell')); }
  function bellButton() { return root.querySelector('button[aria-label="Notifications"]'); }

  // ------------------------------------------------------------------ "New" marks and pinning
  // A notification is NEW to you when it is one that alerts (not something staff caused
  // themselves) and you have not looked at it yet -- i.e. it was not in the list the last time
  // you opened the bell. New rows are pinned to the top and tagged, so a customer who just
  // reserved is never buried under older overdue / pick-up items.
  function isFresh(li) {
    var key = keyOf(li);
    return li.getAttribute('data-alert') === '1' && (visibleNew.has(key) || !seen.has(key));
  }

  function decorate() {
    [region('list'), modalList()].forEach(function (ul, which) {
      if (!ul) { return; }
      var rows = rowsOf(ul), fresh = [], rest = [];
      rows.forEach(function (li) {
        if (isFresh(li)) { li.setAttribute('data-new', '1'); fresh.push(li); }
        else { li.removeAttribute('data-new'); rest.push(li); }
      });
      var ordered = fresh.concat(rest);
      var moved = ordered.some(function (li, i) { return rows[i] !== li; });
      if (moved) { ordered.forEach(function (li) { ul.appendChild(li); }); }
      if (which === 0) {   // the dropdown shows the first few, after pinning
        ordered.forEach(function (li, i) { li.hidden = i >= VISIBLE_ROWS; });
      }
    });
  }

  function currentKeys() {
    return new Set(rowsOf(modalList()).map(keyOf));
  }

  function commitSeen(keys) {
    var present = currentKeys();
    var next = new Set();
    seen.forEach(function (k) { if (present.has(k)) { next.add(k); } });
    keys.forEach(function (k) { next.add(k); });
    seen = next;
    save(SEEN_KEY, Array.from(seen));
  }

  function shownKeys(which) {
    var ul = which === 'dropdown' ? region('list') : modalList();
    return rowsOf(ul).filter(function (li) { return !li.hidden; }).map(keyOf);
  }

  function bellOpen() { return isOpen.dropdown || isOpen.modal; }

  // The drop-down hangs from the bell. Where that would put part of it off the screen (a phone), it is moved back inside and kept short enough
  // for its foot ("View all", "Mark all as read") to stay in view.
  var EDGE = 8;
  function fitDropdown() {
    var box = root.querySelector('.anf-dropdown');
    if (!box || !isOpen.dropdown) { return; }
    box.style.marginRight = '';
    box.style.maxHeight = '';
    box.style.maxWidth = '';
    var width = document.documentElement.clientWidth;
    box.style.maxWidth = (width - 2 * EDGE) + 'px';
    var rect = box.getBoundingClientRect();
    if (!rect.width) { return; }
    var shift = rect.right > width - EDGE ? rect.right - (width - EDGE) : (rect.left < EDGE ? rect.left - EDGE : 0);
    if (shift) { box.style.marginRight = shift + 'px'; }
    rect = box.getBoundingClientRect();
    var room = window.innerHeight - rect.top - EDGE;
    if (room > 220 && rect.height > room) { box.style.maxHeight = room + 'px'; }
  }
  window.addEventListener('resize', function () { fitDropdown(); });

  // Called by the bell (Alpine $watch) whenever the dropdown or the "View all" window opens/closes.
  function onToggle(which, open) {
    isOpen[which] = !!open;
    if (open) {
      dismissToasts();   // you are looking at the list now; the toasts would only sit on top of it
      applyPending();
      var ul = which === 'dropdown' ? region('list') : modalList();
      visibleNew = new Set(rowsOf(ul).filter(function (li) { return !li.hidden && isFresh(li); }).map(keyOf));
      commitSeen(shownKeys(which));
      if (which === 'dropdown') { window.setTimeout(fitDropdown, 0); }       // after it is shown, so it can be measured
    } else {
      visibleNew = new Set();
      applyPending();
    }
    decorate();
  }

  function hasFresh() {
    return rowsOf(region('list')).some(isFresh);
  }

  // ------------------------------------------------------------------ the "View all" filter tabs
  function applyFilter() {
    var ul = modalList();
    if (!ul) { return; }
    var tabs = root.querySelectorAll('[data-notif-filter]');
    var exists = Array.prototype.some.call(tabs, function (t) { return t.getAttribute('data-notif-filter') === filter; });
    if (!exists) { filter = 'all'; }
    rowsOf(ul).forEach(function (li) {
      li.hidden = filter !== 'all' && li.getAttribute('data-group') !== filter;
    });
    Array.prototype.forEach.call(tabs, function (t) {
      t.setAttribute('aria-pressed', t.getAttribute('data-notif-filter') === filter ? 'true' : 'false');
    });
  }

  // ------------------------------------------------------------------ swapping in fresh HTML
  function interacting() {
    // Don't move rows under a pointer that is about to click one.
    var dropdown = root.querySelector('.anf-dropdown');
    var body = region('modal');
    return !!((dropdown && dropdown.matches(':hover')) || (body && body.matches(':hover')));
  }

  function setHtml(html, name) {
    var el = region(name);
    if (el && typeof html[name] === 'string') { el.innerHTML = html[name]; }
  }

  function swapRegions(html) {
    setHtml(html, 'badge');
    setHtml(html, 'chip');
    if (interacting() && !swapNow) { pendingHtml = html; return; }
    swapNow = false;
    pendingHtml = null;
    var list = region('list');
    var modalScroll = root.querySelector('.anf-modal-scroll');
    var listTop = list ? list.scrollTop : 0;
    var modalTop = modalScroll ? modalScroll.scrollTop : 0;
    ['list', 'footer', 'modal'].forEach(function (name) { setHtml(html, name); });
    dropRows(dismissed);            // an answer asked for before a click was saved must not bring the row back
    decorate();
    applyFilter();
    fitDropdown();
    if (list) { list.scrollTop = listTop; }
    modalScroll = root.querySelector('.anf-modal-scroll');
    if (modalScroll) { modalScroll.scrollTop = modalTop; }
  }

  function applyPending() {
    if (pendingHtml && !interacting()) { var html = pendingHtml; pendingHtml = null; swapRegions(html); }
  }
  root.addEventListener('mouseleave', function () { setTimeout(applyPending, 0); }, true);

  // On a phone the bell sits behind the "..." button, so that button gets a dot while anything needs you.
  var dotHost = document.querySelector('header button.z-99999.lg\\:hidden');
  function updateDot() {
    if (!dotHost) { return; }
    var count = parseInt(root.getAttribute('data-notif-count'), 10) || 0;
    var dot = dotHost.querySelector('.anf-dot');
    if (!count) { if (dot) { dot.remove(); } return; }
    if (!dot) {
      dot = document.createElement('span');
      dot.className = 'anf-dot';
      dot.setAttribute('aria-hidden', 'true');
      if (window.getComputedStyle(dotHost).position === 'static') { dotHost.style.position = 'relative'; }
      dotHost.appendChild(dot);
    }
    dot.setAttribute('data-urgent', (parseInt(root.getAttribute('data-notif-urgent'), 10) || 0) > 0 ? '1' : '0');
  }

  function ring() {
    var button = bellButton();
    if (!button) { return; }
    button.classList.remove('anf-ring');
    void button.offsetWidth;   // restart the animation
    button.classList.add('anf-ring');
    setTimeout(function () { button.classList.remove('anf-ring'); }, 1300);
  }

  // ------------------------------------------------------------------ clicked notifications leave this account's bell
  var dismissed = new Set();        // clicked here and not yet gone from the server's answers
  var swapNow = false;              // the next answer redraws the list even under the pointer (after "Mark all as read")
  var again = false;                // a fresh check was asked for while one was running

  function csrfToken() {
    var match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
    if (match) { return decodeURIComponent(match[1]); }
    var input = root.querySelector('input[name="csrfmiddlewaretoken"]');
    return input ? input.value : '';
  }

  function dropRows(keys) {
    if (!keys.size) { return; }
    Array.prototype.forEach.call(root.querySelectorAll('li[data-key]'), function (li) {
      if (keys.has(keyOf(li))) { li.parentNode.removeChild(li); }
    });
  }
  // ... and the dropdown's next row moves up into view.
  function removeRows(keys) { dropRows(keys); decorate(); applyFilter(); }

  // Saves the keys as read. Resolves true when the server saved them. `keepalive`: it still arrives when the page is being left.
  function markRead(keys) {
    keys.forEach(function (key) { dismissed.add(key); });
    return fetch(cfg.read, {
      method: 'POST', credentials: 'same-origin',
      keepalive: keys.length < 100,          // the browser limits how much a request that outlives its page may carry; a click is one key
      headers: { 'Content-Type': 'application/json', 'Accept': 'application/json', 'X-CSRFToken': csrfToken() },
      body: JSON.stringify({ keys: keys })
    }).then(function (res) {
      if (res.status === 401 || res.status === 403) { throw new Error('signed out'); }
      if (!res.ok) { throw new Error('http ' + res.status); }
      return true;
    }).catch(function () {
      keys.forEach(function (key) { dismissed.delete(key); });      // not saved: the next check shows it again
      return false;
    });
  }

  // Asks the feed again at once (the version is forgotten, so the whole bell is drawn afresh).
  function refreshBell() {
    version = '';
    if (inFlight) { again = true; return; }       // asked again as soon as the running check ends
    lastPoll = 0;
    schedule(0);
  }

  // Save the click first, then open the page -- so the notification is already gone on the page it opens. Never stuck: after a moment the
  // page opens anyway.
  function openNotification(key, href) {
    var gone = false;
    function go() { if (!gone) { gone = true; window.location.assign(href); } }
    var timer = setTimeout(go, SAVE_WAIT_MS);
    markRead([key]).then(function () { clearTimeout(timer); removeRows(new Set([key])); go(); });
  }

  // A click on a notification's link, wherever it is. A new-tab click (Ctrl, Shift, middle button) is left to the browser.
  function linkClicked(e, key, href) {
    if (e.defaultPrevented) { return; }
    var newTab = e.button === 1 || e.ctrlKey || e.metaKey || e.shiftKey;
    if (newTab) { markRead([key]).then(function (ok) { if (ok) { removeRows(new Set([key])); refreshBell(); } }); return; }
    if (e.button !== 0 || e.altKey) { return; }
    e.preventDefault();
    openNotification(key, href);
  }

  function rowLink(target) {
    var link = target && target.closest ? target.closest('li[data-key] > a') : null;
    return link && root.contains(link) ? link : null;
  }

  // "Mark all as read": the first press asks "press again", the second saves every notification listed now.
  var armTimer = null;
  function disarm() {
    clearTimeout(armTimer);
    Array.prototype.forEach.call(root.querySelectorAll('[data-notif-action="read-all"]'), function (b) {
      b.removeAttribute('data-armed');
      b.disabled = false;
      b.textContent = 'Mark all as read';
    });
  }
  function readAll(button) {
    var keys = rowsOf(modalList()).map(keyOf);
    if (!keys.length) { return; }
    if (!button.hasAttribute('data-armed')) {
      disarm();
      button.setAttribute('data-armed', '1');
      button.textContent = 'Press again to clear all ' + keys.length;
      armTimer = setTimeout(disarm, CONFIRM_MS);
      return;
    }
    clearTimeout(armTimer);
    button.disabled = true;
    button.textContent = 'Clearing...';
    markRead(keys).then(function (ok) {
      disarm();
      // a pop-up: it shows over the "View all" window too
      if (!ok) { toast({ kicker: 'Notifications', text: 'That could not be saved. Please try again.' }); return; }
      dismissToasts();
      pendingHtml = null;
      swapNow = true;
      removeRows(new Set(keys));
      refreshBell();
    });
  }

  // ------------------------------------------------------------------ sound
  var audio = null, unlocked = false, unlocking = null, soundBlocked = false, blockedNoted = false;

  function getAudio() {
    if (!audio) {
      audio = new Audio(cfg.sound);
      audio.preload = 'auto';
      audio.volume = 0.75;
    }
    return audio;
  }

  // Browsers refuse to play sound on a page until you have clicked or typed on it once. The
  // first such gesture quietly "primes" the audio so every later chime is allowed.
  function unlock() {
    if (unlocked || unlocking) { return; }
    var a = getAudio(), p;
    a.muted = true;
    try { p = a.play(); } catch (e) { a.muted = false; return; }
    unlocking = Promise.resolve(p).then(function () { return true; }, function () { return false; }).then(function (ok) {
      try { a.pause(); a.currentTime = 0; } catch (e) { /* nothing to undo */ }
      a.muted = false;
      unlocking = null;
      if (ok) { unlocked = true; soundBlocked = false; detachUnlock(); }
    });
  }
  var UNLOCK_EVENTS = ['pointerdown', 'keydown', 'touchend'];
  function detachUnlock() { UNLOCK_EVENTS.forEach(function (ev) { document.removeEventListener(ev, unlock, true); }); }
  UNLOCK_EVENTS.forEach(function (ev) { document.addEventListener(ev, unlock, true); });

  // Resolves true once the chime actually started, false if the browser refused.
  function playChime() {
    var go = function () {
      try {
        var a = getAudio();
        a.muted = false;
        a.currentTime = 0;
        return Promise.resolve(a.play()).then(function () {
          unlocked = true; soundBlocked = false;
          return true;
        }, function (err) {
          if (err && err.name === 'NotAllowedError') { soundBlocked = true; }
          return false;
        });
      } catch (e) { return Promise.resolve(false); }
    };
    return unlocking ? unlocking.then(go) : go();
  }

  // ------------------------------------------------------------------ toasts
  var toastWrap = null;
  function wrap() {
    if (!toastWrap) {
      toastWrap = document.createElement('div');
      toastWrap.className = 'anf-toast-wrap';
      toastWrap.setAttribute('role', 'region');
      toastWrap.setAttribute('aria-live', 'polite');
      toastWrap.setAttribute('aria-label', 'New notifications');
      document.body.appendChild(toastWrap);
    }
    return toastWrap;
  }

  // opts: kicker, text, chip (a node), note, href + hrefLabel, onAction + actionLabel, sticky.
  // Everything is set with textContent, so nothing a customer typed can ever become markup.
  function toast(opts) {
    var el = document.createElement('div');
    el.className = 'anf-toast';
    el.setAttribute('role', 'status');
    if (opts.sticky) { el.setAttribute('data-sticky', '1'); }
    if (opts.chip) { el.appendChild(opts.chip); }

    var body = document.createElement('div');
    body.className = 'anf-toast-body';
    var kicker = document.createElement('div');
    kicker.className = 'anf-toast-kicker';
    kicker.textContent = opts.kicker;
    body.appendChild(kicker);
    var text = document.createElement('div');
    text.className = 'anf-toast-text';
    text.textContent = opts.text;
    body.appendChild(text);
    if (opts.note) {
      var note = document.createElement('div');
      note.className = 'anf-toast-note';
      note.textContent = opts.note;
      body.appendChild(note);
    }
    var timer = null;
    function close() {
      clearTimeout(timer);
      if (el.parentNode) { el.parentNode.removeChild(el); }
    }
    if (opts.href || opts.onAction) {
      var actions = document.createElement('div');
      actions.className = 'anf-toast-actions';
      if (opts.href) {
        var link = document.createElement('a');
        link.className = 'anf-toast-btn';
        link.href = opts.href;
        link.textContent = opts.hrefLabel || 'View';
        if (opts.key) {
          var clicked = function (e) { linkClicked(e, opts.key, link.href); if (e.defaultPrevented || e.button === 1) { close(); } };
          link.addEventListener('click', clicked);
          link.addEventListener('auxclick', function (e) { if (e.button === 1) { clicked(e); } });
        }
        actions.appendChild(link);
      }
      if (opts.onAction) {
        var button = document.createElement('button');
        button.type = 'button';
        button.className = 'anf-toast-btn';
        button.textContent = opts.actionLabel || 'Open';
        button.addEventListener('click', function () { opts.onAction(); close(); });
        actions.appendChild(button);
      }
      body.appendChild(actions);
    }
    el.appendChild(body);

    var x = document.createElement('button');
    x.type = 'button';
    x.className = 'anf-toast-x';
    x.setAttribute('aria-label', 'Dismiss');
    x.textContent = '×';
    x.addEventListener('click', close);
    el.appendChild(x);

    function arm(ms) { clearTimeout(timer); if (!opts.sticky) { timer = setTimeout(close, ms); } }
    el.addEventListener('mouseenter', function () { clearTimeout(timer); });
    el.addEventListener('mouseleave', function () { arm(3000); });

    var container = wrap();
    container.appendChild(el);
    while (container.children.length > MAX_TOASTS) { container.removeChild(container.firstChild); }
    arm(TOAST_MS);
    return el;
  }

  function dismissToasts() {
    if (!toastWrap) { return; }
    Array.prototype.slice.call(toastWrap.children).forEach(function (el) {
      if (!el.hasAttribute('data-sticky')) { toastWrap.removeChild(el); }   // "signed out" stays until you act
    });
  }

  var lastHtml = null;
  function chipFor(key) {
    var row = findRow(root, key);
    if (!row && lastHtml && typeof lastHtml.modal === 'string') {   // the row's swap is being held back
      var holder = document.createElement('div');
      holder.innerHTML = lastHtml.modal;
      row = findRow(holder, key);
    }
    var chip = row ? row.querySelector('.anf-chip') : null;
    return chip ? chip.cloneNode(true) : null;
  }

  function showFresh(items) {
    var note = '';
    if (prefs.sound && soundBlocked && !blockedNoted) {
      note = 'Sound is blocked by your browser until you click on this page once.';
      blockedNoted = true;
    }
    if (items.length <= 2) {
      items.forEach(function (item, i) {
        toast({ kicker: item.module, text: item.title, chip: chipFor(item.key), href: item.url, key: item.key, hrefLabel: 'View', note: i === 0 ? note : '' });
      });
    } else {
      toast({ kicker: 'New notifications', text: items.length + ' new things need your attention.', onAction: openBell, actionLabel: 'Open', note: note });
    }
  }

  // A short message INSIDE the dropdown (for the two switches), so it never lands on top of the
  // very controls you just used. Falls back to a toast if the dropdown has no status line.
  var statusTimer = null;
  function status(text) {
    var el = root.querySelector('[data-notif-status]');
    if (!el) { toast({ kicker: 'Notifications', text: text }); return; }
    el.textContent = text;
    el.hidden = false;
    clearTimeout(statusTimer);
    statusTimer = setTimeout(function () { el.hidden = true; }, 8000);
  }

  // ------------------------------------------------------------------ tab title + desktop pop-up
  var baseTitle = document.title, titleCount = 0;
  function bumpTitle(n) { titleCount += n; document.title = '(' + titleCount + ' new) ' + baseTitle; }
  function restoreTitle() { if (titleCount) { titleCount = 0; document.title = baseTitle; } }

  function desktopNotify(items) {
    if (!prefs.desktop || !('Notification' in window) || Notification.permission !== 'granted') { return; }
    if (document.visibilityState === 'visible' && document.hasFocus()) { return; }   // you're looking at it
    try {
      var one = items.length === 1;
      var n = new Notification(one ? items[0].module : items.length + ' new notifications', {
        body: one ? items[0].title : items.slice(0, 3).map(function (i) { return i.title; }).join('\n'),
        icon: cfg.icon,
        // The same tag from two tabs replaces instead of doubling up.
        tag: 'arabela-' + items.map(function (i) { return i.key; }).sort().join(',')
      });
      n.onclick = function () {
        try { window.focus(); } catch (e) { /* ignore */ }
        if (one) { openNotification(items[0].key, items[0].url); } else { openBell(); }
        n.close();
      };
    } catch (e) { /* some browsers only allow pop-ups from a service worker */ }
  }

  // ------------------------------------------------------------------ announcing what's new
  // Several tabs may notice the same new reservation. Whichever gets the lock first records it in
  // localStorage; the others see it was already announced and stay quiet -- one chime, one toast.
  // A tab only counts as having played the chime if the browser really let it play, so a
  // background tab that is not allowed to make noise never steals the chime from the tab you are using.
  function withLock(fn) {
    if (window.navigator.locks && window.navigator.locks.request) {
      return window.navigator.locks.request('arabela-notif-announce', fn);
    }
    return Promise.resolve().then(fn);
  }
  function readAnnounced() {
    var store = load(ANNOUNCED_KEY, {}), now = Date.now();
    Object.keys(store).forEach(function (k) { if (!store[k] || now - store[k].ts > ANNOUNCED_TTL_MS) { delete store[k]; } });
    return store;
  }
  function entry(store, key) {
    if (!store[key]) { store[key] = { ts: Date.now(), s: 0, t: 0 }; }
    return store[key];
  }

  function announce(fresh) {
    var visible = document.visibilityState === 'visible';
    return withLock(function () {
      var store = readAnnounced();
      var needSound = fresh.filter(function (i) { return !(store[i.key] && store[i.key].s); });
      var needToast = visible ? fresh.filter(function (i) { return !(store[i.key] && store[i.key].t); }) : [];
      var sound = prefs.sound && needSound.length ? playChime() : Promise.resolve(false);
      return sound.then(function (played) {
        if (played) { needSound.forEach(function (i) { entry(store, i.key).s = 1; }); }
        needToast.forEach(function (i) { entry(store, i.key).t = 1; });
        save(ANNOUNCED_KEY, store);
        return needToast;
      });
    }).then(function (toasts) {
      if (toasts && toasts.length && !bellOpen()) { showFresh(toasts); }
      if (visible) { ring(); } else { bumpTitle(fresh.length); }
      desktopNotify(fresh);
    });
  }

  // ------------------------------------------------------------------ polling
  var timer = null, inFlight = false, failures = 0, lastPoll = 0, stopped = false;
  var restored = false, coverTimer = null;   // restored: this page just came back from the browser's history
  var quiet = 0;                             // checks in a row that brought nothing new; any press, key or touch on the page (or something new) starts over
  ['pointerdown', 'keydown', 'touchstart'].forEach(function (type) {
    document.addEventListener(type, function () { quiet = 0; }, { capture: true, passive: true });
  });

  function nextDelay() {
    var base = document.hidden ? POLL_HIDDEN_MS : POLL_VISIBLE_MS;
    if (quiet >= QUIET_POLLS) { base *= 2; }
    var wait = failures ? Math.min(MAX_BACKOFF_MS, base * Math.pow(2, failures)) : base;
    return wait * (0.9 + Math.random() * 0.2);   // a little jitter so open tabs don't all fire together
  }
  function schedule(ms) {
    clearTimeout(timer);
    if (!stopped) { timer = setTimeout(poll, ms); }
  }

  // ------------------------------------------------------------------ a page that comes back from the browser's history
  // After "Sign out" the Back button can bring the old page back from the browser's own copy without asking the server, so the
  // panel would sit there looking signed in until the first click. A page that comes back that way is covered until the server
  // has confirmed that the sign-in still counts; if it does not, the browser goes straight to the sign-in page.
  var COVER_MAX_MS = 6000;           // never leave a blank page behind if the check cannot finish (offline, slow server)

  function coverPage() {
    document.documentElement.style.visibility = 'hidden';
    clearTimeout(coverTimer);
    coverTimer = setTimeout(uncoverPage, COVER_MAX_MS);
  }
  function uncoverPage() {
    clearTimeout(coverTimer);
    document.documentElement.style.visibility = '';
  }
  function verifySignIn() {
    restored = true;
    coverPage();
    stopped = false;
    inFlight = false;
    failures = 0;
    poll(true);
  }
  function cameBackFromHistory() {
    try {
      var nav = window.performance && performance.getEntriesByType ? performance.getEntriesByType('navigation')[0] : null;
      return !!(nav && nav.type === 'back_forward');
    } catch (e) { return false; }
  }
  window.addEventListener('pageshow', function (e) { if (e.persisted) { verifySignIn(); } });

  function sessionEnded() {
    stopped = true;
    if (restored) { window.location.replace(cfg.login); return; }   // came back from history while signed out: straight to sign-in
    toast({
      kicker: 'Signed out', text: 'Your session has ended. Sign in again to keep getting live alerts.',
      href: cfg.login, hrefLabel: 'Sign in', sticky: true
    });
  }

  function handle(data) {
    if (data.unchanged) { version = data.version || version; quiet += 1; return; }
    lastHtml = data.html || {};
    root.setAttribute('data-notif-count', String(data.count || 0));
    root.setAttribute('data-notif-urgent', String(data.urgent || 0));
    swapRegions(lastHtml);
    updateDot();
    version = data.version || version;   // only once the swap worked, so a failed one is retried
    var items = data.items || [];
    var fresh = items.filter(function (i) { return i.alert && !known.has(i.key) && !dismissed.has(i.key); });
    // a clicked one the server no longer lists is done with
    var listed = new Set(items.map(function (i) { return i.key; }));
    dismissed.forEach(function (key) { if (!listed.has(key)) { dismissed.delete(key); } });
    // Something came or went (not just "5 min ago" ticking over): tell the page, so the lists and numbers it shows are refreshed too.
    var changed = items.length !== known.size || items.some(function (i) { return !known.has(i.key); });
    known = new Set(items.map(function (i) { return i.key; }));   // a key that left and comes back counts as new again
    quiet = changed || fresh.length ? 0 : quiet + 1;               // only the "5 min ago" wording ticked over: still quiet
    if (changed) {
      try { window.dispatchEvent(new CustomEvent('arabela-feed-changed', { detail: { fresh: fresh.length } })); } catch (e) { /* old browser */ }
    }
    if (fresh.length) {
      announce(fresh).catch(function (err) { report('could not announce', err); });
    }
  }

  function report(what, err) {
    if (window.console && console.error) { console.error('Notification bell: ' + what, err); }
  }

  function poll(force) {
    if (inFlight || stopped) { return Promise.resolve(); }
    if (!force && Date.now() - lastPoll < MIN_GAP_MS) { schedule(nextDelay()); return Promise.resolve(); }
    inFlight = true;
    again = false;
    lastPoll = Date.now();
    var controller = window.AbortController ? new AbortController() : null;
    var abort = setTimeout(function () { if (controller) { controller.abort(); } }, REQUEST_TIMEOUT_MS);
    return fetch(cfg.feed + '?v=' + encodeURIComponent(version), {
      credentials: 'same-origin', cache: 'no-store', headers: { 'Accept': 'application/json' },
      signal: controller ? controller.signal : undefined
    }).then(function (res) {
      if (res.status === 401 || res.status === 403) { sessionEnded(); return null; }
      if (!res.ok) { throw new Error('http ' + res.status); }
      if ((res.headers.get('content-type') || '').indexOf('json') === -1) { throw new Error('not json'); }
      return res.json();
    }).then(function (data) {
      if (!data) { return; }
      if (restored) { restored = false; uncoverPage(); }   // the server confirmed the sign-in: show the page
      failures = 0;
      try { handle(data); } catch (err) { report('could not update the bell', err); }
    }).catch(function () {
      failures += 1;   // slow or offline: say nothing, try again a little later
    }).then(function () {
      clearTimeout(abort);
      inFlight = false;
      if (again) { again = false; version = ''; lastPoll = 0; schedule(250); return; }
      schedule(nextDelay());
    });
  }

  document.addEventListener('visibilitychange', function () {
    if (document.visibilityState === 'visible') {
      restoreTitle();
      if (hasFresh()) { ring(); }
      if (Date.now() - lastPoll > 4000) { schedule(250); return; }   // you're back: catch up now
    }
    schedule(nextDelay());
  });
  window.addEventListener('online', function () { failures = 0; lastPoll = 0; schedule(250); });   // reconnected: catch up now

  // Other tabs change what has been seen / the switches; follow along.
  window.addEventListener('storage', function (e) {
    if (e.key === NS + SEEN_KEY) { var stored = load(SEEN_KEY, null); if (stored) { seen = new Set(stored); decorate(); } }
    if (e.key === NS + PREFS_KEY) { prefs = readPrefs(); syncSwitches(); }
  });

  // ------------------------------------------------------------------ the two switches in the dropdown
  function syncSwitches() {
    var sound = root.querySelector('[data-notif-action="toggle-sound"]');
    if (sound) {
      sound.setAttribute('aria-pressed', prefs.sound ? 'true' : 'false');
      sound.title = 'Notification sound: ' + (prefs.sound ? 'on' : 'off');
    }
    var desktop = root.querySelector('[data-notif-action="toggle-desktop"]');
    if (desktop) {
      var supported = 'Notification' in window;
      var on = supported && prefs.desktop && Notification.permission === 'granted';
      desktop.hidden = !supported;
      desktop.setAttribute('aria-pressed', on ? 'true' : 'false');
      desktop.title = 'Desktop alerts: ' + (on ? 'on' : 'off');
    }
  }

  function toggleSound() {
    prefs.sound = !prefs.sound;
    save(PREFS_KEY, prefs);
    syncSwitches();
    status(prefs.sound ? 'Sound is on.' : 'Sound is off. New notifications will still show here.');
    if (prefs.sound) { playChime(); }   // the click is a gesture: you hear what you just switched on
  }

  function askPermission() {
    try {
      var result = Notification.requestPermission();
      if (result && result.then) { return result; }
    } catch (e) { /* fall through to the old callback style */ }
    return new Promise(function (resolve) { Notification.requestPermission(resolve); });
  }

  function toggleDesktop() {
    if (!('Notification' in window)) { return; }
    if (prefs.desktop) {
      prefs.desktop = false; save(PREFS_KEY, prefs); syncSwitches();
      status('Desktop alerts are off.');
      return;
    }
    var ask = Notification.permission === 'default' ? askPermission() : Promise.resolve(Notification.permission);
    ask.then(function (permission) {
      prefs.desktop = permission === 'granted';
      save(PREFS_KEY, prefs);
      syncSwitches();
      if (prefs.desktop) {
        status('Desktop alerts are on. You will get a pop-up when something new needs you while this tab is in the background.');
      } else {
        status('Desktop alerts are blocked. Allow notifications for this site in your browser (the padlock next to the address bar), then try again.');
      }
    });
  }

  root.addEventListener('click', function (e) {
    var link = rowLink(e.target);
    if (link) { linkClicked(e, keyOf(link.parentNode), link.href); return; }
    var el = e.target && e.target.closest ? e.target.closest('[data-notif-action],[data-notif-filter]') : null;
    if (!el || !root.contains(el)) { return; }
    var action = el.getAttribute('data-notif-action');
    if (action === 'read-all') { readAll(el); }
    else if (action === 'open-all') { window.dispatchEvent(new CustomEvent('arabela-open-all')); }
    else if (action === 'toggle-sound') { toggleSound(); }
    else if (action === 'toggle-desktop') { toggleDesktop(); }
    else if (el.hasAttribute('data-notif-filter')) { filter = el.getAttribute('data-notif-filter'); applyFilter(); }
  });

  root.addEventListener('auxclick', function (e) {          // the middle button opens a new tab
    var link = e.button === 1 ? rowLink(e.target) : null;
    if (link) { linkClicked(e, keyOf(link.parentNode), link.href); }
  });

  // ------------------------------------------------------------------ go
  window.ArabelaNotifier = {
    onToggle: onToggle,
    pollNow: function () { return poll(true); }
  };
  getAudio();          // start fetching the chime now so it is ready when needed
  syncSwitches();
  decorate();
  applyFilter();
  updateDot();
  schedule(FIRST_POLL_MS);
  if (cameBackFromHistory()) { verifySignIn(); }
})();
