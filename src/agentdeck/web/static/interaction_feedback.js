// Existing HTMX forms, including the Work page, own their presses and retries.
(function () {
  'use strict';

  var lastPresenceReportAt = -Infinity;
  var presenceReportIntervalMs = 30000;
  function uuid() {
    if (window.crypto && typeof window.crypto.randomUUID === 'function') {
      return window.crypto.randomUUID();
    }
    var bytes = new Uint8Array(16);
    window.crypto.getRandomValues(bytes);
    return Array.from(bytes, function (value) {
      return value.toString(16).padStart(2, '0');
    }).join('');
  }

  function pathName(path) {
    try { return new URL(path, location.href).pathname; } catch (_) { return path; }
  }

  function actionPath(form) {
    return form.getAttribute('hx-post') || form.action || '';
  }

  function sessionKey(path) {
    var match = pathName(path).match(/^\/sessions\/([^/]+)(?:\/|$)/);
    return match ? decodeURIComponent(match[1]) : null;
  }

  // The form owns its id and its completion even when measurement is switched off.
  function mark(record, phase) {
    if (record.marks[phase] !== undefined) return;
    record.marks[phase] = performance.now();
    record.epochMarks[phase] = Date.now();
    document.dispatchEvent(new CustomEvent('agentdeck:form-phase', {detail: {record, phase}}));
  }

  function hiddenId(form, value) {
    var input = form.querySelector('input[name="client_action_id"]');
    if (!input) {
      input = document.createElement('input');
      input.type = 'hidden';
      input.name = 'client_action_id';
      form.appendChild(input);
    }
    input.value = value;
  }

  function prepare(form) {
    if (!form || !form.matches('form[data-agentdeck-action]')) return null;
    var current = form._agentdeckActionTiming;
    if (current && current.marks.response === undefined) return current;
    var path = actionPath(form);
    var record = {
      id: uuid(),
      action: form.dataset.agentdeckAction,
      path: pathName(path),
      sessionKey: sessionKey(path),
      marks: {},
      epochMarks: {},
      serverTiming: ''
    };
    form._agentdeckActionTiming = record;

    hiddenId(form, record.id);
    mark(record, 'interaction');
    return record;
  }

  function formFromEvent(event) {
    var elt = event.detail && event.detail.elt;
    if (elt && elt.matches && elt.matches('form')) return elt;
    return elt && elt.closest ? elt.closest('form') : null;
  }

  // Per document, including duplicated tabs. Navigation can replace a pane in place.
  var pageId = Array.from(crypto.getRandomValues(new Uint32Array(4))).join('-');
  var sequence = 0, shownWork = '', shownLeg = '', workUse = 0, chatUse = 0, heartbeat;

  function showPage(event) {
    var visible = document.visibilityState === 'visible' && event.type !== 'pagehide';
    var listOpen = document.body.classList.contains('mobile-list-open');
    var work = visible && document.querySelector('.work-main[data-work-id]:not([data-other-deck])');
    // On a phone the Work stays mounted behind its chat until Back reveals it.
    // The Work a chat is docked on (#6187) goes behind the list with it.
    if (work && work.closest(listOpen ? '.phone-work' : '.session-sidebar')) work = null;
    var chat = visible && !listOpen && document.querySelector('.session-detail[data-session-key]');
    var id = work && work.getClientRects().length ? work.dataset.workId : '';
    var leg = chat && chat.getClientRects().length ? chat.dataset.sessionKey : '';
    if (id === shownWork && leg === shownLeg) return;
    if (id !== shownWork) workUse = Date.now();
    if (leg !== shownLeg) chatUse = Date.now();
    shownWork = id;
    shownLeg = leg;
    postPresence(false);
  }

  function postPresence(input) {
    clearTimeout(heartbeat);
    var workIdle = Math.max(0, Date.now() - workUse) / 1000;
    var chatIdle = Math.max(0, Date.now() - chatUse) / 1000;
    if ((shownWork && workIdle < 300) || (shownLeg && chatIdle < 300)) {
      // Renew visibility, never the owner's last input. A lost exit expires in 50s.
      heartbeat = setTimeout(function () { postPresence(false); }, 20000);
    }
    fetch('/api/presence', {
      method: 'POST',
      credentials: 'same-origin',
      keepalive: true,
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({page: pageId, seq: ++sequence, input: input,
        work: shownWork, leg: shownLeg, work_idle: workIdle, chat_idle: chatIdle})
    }).catch(function () {});
  }

  function reportPresence(event) {
    var now = performance.now(), at = Date.now();
    var work = shownWork && event.target.closest?.('.work-main');
    var chat = shownLeg && event.target.closest?.('.session-detail');
    var returning = (work && at - workUse >= 280000) || (chat && at - chatUse >= 280000);
    if (work) workUse = at;
    if (chat) chatUse = at;
    var input = event.type === 'pointerdown' || event.type === 'keydown';
    var globalInput = input && now - lastPresenceReportAt >= presenceReportIntervalMs;
    if (globalInput) lastPresenceReportAt = now;
    if (returning || globalInput) postPresence(globalInput);
  }

  document.addEventListener('wheel', reportPresence, {capture: true, passive: true});
  document.addEventListener('input', reportPresence, true);
  document.addEventListener('agentdeck:session-navigation', showPage);
  document.addEventListener('agentdeck:work-shown', showPage);  // beside a chat already open (#6688)
  document.addEventListener('visibilitychange', showPage);
  window.addEventListener('pagehide', showPage);
  window.addEventListener('pageshow', showPage);
  window.addEventListener('resize', showPage);
  showPage({type: 'initial'});

  document.addEventListener('pointerdown', function (event) {
    reportPresence(event);
    var button = event.target.closest('button[type="submit"], input[type="submit"]');
    if (button && button.form) prepare(button.form);
  }, true);
  document.addEventListener('keydown', function (event) {
    reportPresence(event);
    if (event.key !== 'Enter' || event.shiftKey || event.isComposing) return;
    var form = event.target.form;
    if (form) prepare(form);
  }, true);
  document.addEventListener('submit', function (event) {
    prepare(event.target);
  }, true);

  document.body.addEventListener('htmx:configRequest', function (event) {
    var form = formFromEvent(event);
    var record = prepare(form);
    if (!record) return;
    event.detail.headers['X-AgentDeck-Action-ID'] = record.id;
    event.detail.headers['X-AgentDeck-Action'] = record.action;
    event.detail.parameters.client_action_id = record.id;
    mark(record, 'request_start');
  });

  document.body.addEventListener('htmx:afterRequest', function (event) {
    var form = formFromEvent(event);
    var record = form && form._agentdeckActionTiming;
    if (!record) return;
    var xhr = event.detail && event.detail.xhr;
    if (xhr && xhr.getResponseHeader) {
      record.serverTiming = xhr.getResponseHeader('Server-Timing') || '';
      record.status = xhr.status;
    }
    record.successful = Boolean(event.detail && event.detail.successful);
    mark(record, 'response');
  });


  window.AgentDeckForms = {prepareForm: prepare, mark: function (id, phase) {
    window.AgentDeckActionTiming?.mark(id, phase);
  }};
})();

(function () {
  'use strict';

  function timing() { return window.AgentDeckForms || window.AgentDeckActionTiming; }

  function immediateFeedback(form, record, submitter) {
    if (!record || record.marks.acknowledged !== undefined) return;
    if (record.action === 'interaction') {
      var note = document.createElement('div');
      note.className = 'interaction-submitting';
      note.setAttribute('role', 'status');
      note.textContent = 'Submitting…';
      form.appendChild(note);
      // Disabling the submit button drops its name/value from the form htmx is
      // about to serialize, which would lose the chosen decision (accept /
      // decline / cancel for approvals; accept for questions). Carry the clicked
      // submitter's value in a hidden field first so htmx still sends it.
      if (submitter && submitter.name) {
        var carrier = document.createElement('input');
        carrier.type = 'hidden';
        carrier.name = submitter.name;
        carrier.value = submitter.value;
        form.appendChild(carrier);
        form._agentdeckDecisionCarrier = carrier;
      }
      form.querySelectorAll('button[type="submit"]').forEach(function (button) {
        button.disabled = true;
      });
      form._agentdeckSubmittingNote = note;
    } else if (record.action === 'new_session') {
      var result = document.querySelector('#new-session-result');
      if (result) {
        result.className = 'inject-result running optimistic-action-status';
        result.textContent = 'Starting chat…';
      }
    }
    timing().mark(record.id, 'acknowledged');
  }

  // Why a box's answer was refused is said by `inbox_rows.js`.
  function restoreFailure(form, record) {
    if (record.action === 'interaction') {
      if (form._agentdeckSubmittingNote) form._agentdeckSubmittingNote.remove();
      if (form._agentdeckDecisionCarrier) {
        form._agentdeckDecisionCarrier.remove();
        form._agentdeckDecisionCarrier = null;
      }
      form.querySelectorAll('button[type="submit"]').forEach(function (button) {
        button.disabled = false;
      });
    } else if (record.action === 'new_session') {
      var result = document.querySelector('#new-session-result');
      if (result) {
        result.className = 'inject-result failed optimistic-action-status';
        result.textContent = 'Failed to start chat. Retry.';
      }
    }
  }

  document.addEventListener('submit', function (event) {
    var form = event.target;
    if (!form.matches('form[data-agentdeck-action]')) return;
    immediateFeedback(form, timing().prepareForm(form), event.submitter);
  }, true);

  document.body.addEventListener('htmx:afterRequest', function (event) {
    var form = event.detail && event.detail.elt;
    if (!form || !form.matches || !form.matches('form[data-agentdeck-action]')) return;
    var record = form._agentdeckActionTiming;
    if (record && !event.detail.successful) restoreFailure(form, record);
  });
})();
