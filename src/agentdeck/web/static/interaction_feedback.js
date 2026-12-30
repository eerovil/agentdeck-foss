(function () {
  'use strict';

  var SEND_RETRY_DELAYS = [800, 1600, 3200];
  var IMAGE_TYPES = /^(?:image\/png|image\/jpeg|image\/webp|image\/gif)$/;

  function timing() { return window.AgentDeckActionTiming; }

  function cloneFormData(source) {
    var copy = new FormData();
    if (source && source.forEach) source.forEach(function (value, key) {
      copy.append(key, value);
    });
    return copy;
  }

  function statusLabel(row, value) {
    var label = row && row.querySelector('.message-state');
    if (label) label.textContent = value;
  }

  function secretName(message) {
    var match = /^\s*\/secret(?:\s|$)/.test(message) &&
      /^\s*\/secret\s+([A-Za-z_][A-Za-z0-9_]*)/.exec(message);
    return match ? match[1] : null;
  }

  function isSecretCommand(message) {
    return /^\s*\/secret(?:\s|$)/.test(message);
  }

  // Whether a send may be kept in memory for a replay. One rule for every send form — the
  // chat composer and the Work page's message box (#2218) — so no copy of a temporary
  // secret outlives its request anywhere: a secret that failed is typed again.
  function retryBufferable(form, record) {
    if (record && record.secret) return false;
    var input = form && form.querySelector('textarea[name="message"]');
    return !(input && isSecretCommand(input.value));
  }
  // What a send's bubble shows in place of a secret's text; null for ordinary text.
  function secretLabel(message) {
    if (!isSecretCommand(message)) return null;
    var name = secretName(message);
    return name ? 'Temporary secret ' + name + ' submitted securely' :
      'Temporary secret command submitted securely';
  }
  window.AgentDeckSendRetry = {
    bufferable: retryBufferable, isSecretCommand: isSecretCommand, secretLabel: secretLabel, secretName: secretName
  };

  // The line the server sends in place of an empty box (`_attachment_only_text`, #3790).
  function attachmentOnlyText(files) {
    var images = files.every(function (file) { return IMAGE_TYPES.test(file.type); });
    return 'See the attached ' + (images ? 'image' : 'file') + (files.length > 1 ? 's' : '') + '.';
  }

  function optimisticMessage(form, record) {
    var transcript = document.querySelector('.transcript');
    var input = form.querySelector('textarea[name="message"]');
    var fileInput = form.querySelector('input[type="file"][name="images"]');
    var files = Array.from((fileInput && fileInput.files) || []);
    if (!transcript || !input || (!input.value.trim() && !files.length)) return null;
    var row = document.createElement('div');
    row.className = 'ev user pending-message optimistic-message sending';
    row.dataset.pendingMessage = '';
    row.dataset.clientActionId = record.id;

    var head = document.createElement('div');
    head.className = 'ev-head';
    var role = document.createElement('span');
    role.className = 'ev-role';
    role.textContent = 'user';
    var state = document.createElement('span');
    state.className = 'message-state';
    state.textContent = 'Sending';
    head.appendChild(role);
    head.appendChild(state);

    var text = document.createElement('div');
    text.className = 'ev-text';
    text.textContent = secretLabel(input.value)
      || (input.value.trim() || attachmentOnlyText(files));
    row.appendChild(head);
    row.appendChild(text);
    if (files.length) {
      var attachments = document.createElement('div');
      attachments.className = 'ev-images';
      attachments.setAttribute('aria-label', fileInput.files.length +
        (fileInput.files.length === 1 ? ' attached file' : ' attached files'));
      Array.from(fileInput.files).forEach(function (file, index) {
        if (IMAGE_TYPES.test(file.type)) {
          var image = document.createElement('img');
          var url = URL.createObjectURL(file);
          image.className = 'ev-image';
          image.src = url;
          image.alt = 'Attached image ' + (index + 1);
          image.addEventListener('load', function () { URL.revokeObjectURL(url); }, {once: true});
          image.addEventListener('error', function () { URL.revokeObjectURL(url); }, {once: true});
          attachments.appendChild(image);
        } else {
          var label = document.createElement('span');
          label.className = 'ev-file';
          label.textContent = file.name || 'attachment';
          attachments.appendChild(label);
        }
      });
      row.appendChild(attachments);
    }
    transcript.appendChild(row);
    form._agentdeckOptimisticMessage = row;
    document.body.dispatchEvent(new CustomEvent('agentdeck:optimistic-send'));
    return row;
  }

  function immediateFeedback(form, record, submitter) {
    if (!record || record.marks.acknowledged !== undefined) return;
    if (record.action === 'send' || record.action === 'steer') {
      optimisticMessage(form, record);
    } else if (record.action === 'stop') {
      var stop = submitter || document.querySelector('.stop-button');
      if (stop) {
        stop._agentdeckOriginalText = stop.textContent;
        // Short, so it fits Stop's fixed spot (#3545); the spinner below says the rest.
        stop.textContent = 'Stop…';
        stop.disabled = true;
        form._agentdeckSubmitter = stop;
      }
    } else if (record.action === 'interaction') {
      var earlier = form.querySelector('[data-interaction-unknown]');
      if (earlier) earlier.remove();  // a new try answers the last one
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

  // The server refuses a send with a sentence meant for the person who typed it.
  // Showing only "Failed" hides it, and #1171 is what that costs: a refused
  // /secret looked identical to a network failure. Secret refusals are written
  // without the value, so this is safe to render verbatim.
  function failureReason(xhr) {
    if (!xhr || !xhr.responseText) return '';
    var detail = '';
    try {
      var parsed = JSON.parse(xhr.responseText);
      if (parsed && typeof parsed.detail === 'string') detail = parsed.detail;
    } catch (error) {
      detail = '';
    }
    return detail.trim();
  }

  function showFailureReason(row, reason) {
    if (!reason) return;
    var note = row.querySelector('.message-error');
    if (!note) {
      note = document.createElement('div');
      note.className = 'message-error';
      row.appendChild(note);
    }
    note.textContent = reason;
  }

  function restoreFailure(form, record, xhr) {
    if (record.action === 'send' || record.action === 'steer') {
      var row = form._agentdeckOptimisticMessage;
      if (row) {
        row.classList.remove('sending');
        row.classList.add('failed');
        // A secret is never kept in the retry buffer or the saved draft, so
        // "retry" would be an empty promise — the value has to be typed again.
        // A lost answer may hide a delivered secret; a re-entry carries a new id.
        statusLabel(row, record.secret ? (xhr && uncertainSendFailure(record, xhr) ?
          'Delivery unknown · check the transcript before re-entering the secret' :
          'Failed · re-enter the secret') : 'Failed · retry');
        showFailureReason(row, failureReason(xhr));
      }
    } else if (record.action === 'stop') {
      var stop = form._agentdeckSubmitter;
      if (stop && stop.isConnected) {
        stop.textContent = stop._agentdeckOriginalText || 'Stop';
        stop.disabled = false;
      }
    } else if (record.action === 'interaction') {
      if (form._agentdeckSubmittingNote) form._agentdeckSubmittingNote.remove();
      if (form._agentdeckDecisionCarrier) {
        form._agentdeckDecisionCarrier.remove();
        form._agentdeckDecisionCarrier = null;
      }
      form.querySelectorAll('button[type="submit"]').forEach(function (button) {
        button.disabled = false;
      });
      // Scoped boxes (row, Work page) get their note from inbox_rows.js.
      var code = xhr && typeof xhr.status === 'number' ? xhr.status : -1;
      var refused = code >= 400 && code < 500 && failureReason(xhr);
      if ((refused || code === 0 || code === 504) && form.closest('#pending-interaction')) {
        var unknown = form.querySelector('[data-interaction-unknown]');
        if (!unknown) {
          unknown = document.createElement('div');
          unknown.className = 'interaction-submitting';
          unknown.setAttribute('role', 'status');
          unknown.setAttribute('data-interaction-unknown', '');
          // Keep the instructions above the sticky composer on small screens.
          form.insertBefore(unknown, form.querySelector(':scope > button[type="submit"]'));
        }
        unknown.textContent = failureReason(xhr) ||
          'Delivery unknown — check the chat before answering again';
      }
    } else if (record.action === 'new_session') {
      var result = document.querySelector('#new-session-result');
      if (result) {
        result.className = 'inject-result failed optimistic-action-status';
        result.textContent = 'Failed to start chat. Retry.';
      }
    }
  }

  function transientSendFailure(record, xhr) {
    if (record.action !== 'send' && record.action !== 'steer') return false;
    if (!xhr || typeof xhr.status !== 'number') return false;
    // Tailscale Serve answers 502 when the web process is unavailable, as in a deploy,
    // so this one is replayed by itself, always under its first id. Any other lost or
    // failed answer is uncertain — the write may have landed — and must stay manual
    // under the deck's at-most-once delivery rule.
    return xhr.status === 502;
  }

  function scheduleSendRetry(form, record) {
    var attempt = form._agentdeckSendRetryAttempt || 0;
    if (attempt >= SEND_RETRY_DELAYS.length) return false;
    var row = form._agentdeckOptimisticMessage;
    if (!row || !row.isConnected) return false;
    form._agentdeckSendRetryAttempt = attempt + 1;
    form._agentdeckAutoRetryRecord = record;
    row.classList.add('sending');
    row.classList.remove('failed');
    statusLabel(row, 'Auto-retrying…');
    if (!form._agentdeckRetryDisabledButtons) {
      form._agentdeckRetryDisabledButtons = Array.from(
        form.querySelectorAll('button[type="submit"]')
      ).filter(function (button) { return !button.disabled; });
    }
    form._agentdeckRetryDisabledButtons.forEach(function (button) { button.disabled = true; });
    clearTimeout(form._agentdeckSendRetryTimer);
    form._agentdeckSendRetryTimer = setTimeout(function () {
      form._agentdeckSendRetryTimer = null;
      if (!form.isConnected) return;
      // The uncertain first request may have landed even though its HTTP
      // response did not. SSE reconciliation removes the optimistic row; that
      // is success evidence, so cancel the retry and release the composer.
      if (!row.isConnected) {
        clearSendRetry(form);
        return;
      }
      statusLabel(row, 'Retrying…');
      if (!timing().retryForm(form, record, form._agentdeckSendRetryPayload)) {
        clearSendRetry(form);
        restoreFailure(form, record, null);
      }
    }, SEND_RETRY_DELAYS[attempt]);
    return true;
  }

  function clearSendRetry(form) {
    clearTimeout(form._agentdeckSendRetryTimer);
    form._agentdeckSendRetryTimer = null;
    form._agentdeckSendRetryAttempt = 0;
    (form._agentdeckRetryDisabledButtons || []).forEach(function (button) {
      if (button.isConnected) button.disabled = false;
    });
    form._agentdeckRetryDisabledButtons = null;
    form._agentdeckAutoRetryRecord = null;
    form._agentdeckSendRetryPayload = null;
  }

  function formTarget(form) {
    return form.getAttribute('hx-post') || form.action || '';
  }

  // No answer, or a server error, may hide an accepted write (#5362, #6688). Only a 4xx is
  // a refusal. As for the side chat and the Work page's box.
  function uncertainSendFailure(record, xhr) {
    if (record.action !== 'send' && record.action !== 'steer') return false;
    var status = xhr && typeof xhr.status === 'number' ? xhr.status : 0;
    return status === 0 || status >= 500;
  }

  function observedInTranscript(actionId) {
    return Array.from(document.querySelectorAll('[data-observed-action-id]')).some(function (line) {
      return (line.dataset.observedActionId || '').split(/\s+/).indexOf(actionId) !== -1;
    });
  }

  // An unanswered send keeps its row with a Retry that replays it under its first id
  // (#5362), until the transcript shows it, its answer arrives, or the person sends
  // something new. It is not handed back as a draft: resending that would carry a new id.
  // A secret is never kept, so it gets no Retry (restoreFailure words its row).
  function holdUncertain(form, record, payload, reason) {
    // A Work page's message box keeps its own retry (work_list.js): one owner per send.
    if (form.hasAttribute('data-work-message')) return false;
    var row = form._agentdeckOptimisticMessage;
    var pending = form._agentdeckUncertain;
    if (!pending) {
      if (!payload || record.secret || !row) return false;
      pending = form._agentdeckUncertain = {
        record: record, payload: payload, row: row, target: formTarget(form)
      };
    }
    pending.inFlight = false;
    row = pending.row;
    row.classList.remove('sending');
    row.classList.add('failed');
    statusLabel(row, 'Delivery unknown');
    showFailureReason(row, reason ||
      'The answer was lost, so this message may already have arrived. ' +
      'Retry sends it again under the same ID, so it cannot arrive twice.');
    var retry = row.querySelector('.send-retry');
    if (!retry) {
      retry = document.createElement('button');
      retry.type = 'button';
      retry.className = 'send-retry';
      retry.textContent = 'Retry';
      retry.addEventListener('click', function () { retryUncertain(form); });
      (row.querySelector('.ev-head') || row).appendChild(retry);
    }
    retry.disabled = false;
    return true;
  }

  // A refused or lost replay cannot prove the first request never landed, so the
  // server's "wasn't queued" for this replay is not shown as the first send's fate.
  function replayReason(xhr) {
    return xhr && xhr.status >= 400 && xhr.status < 500 ?
      'The retry was not accepted. The first send may still have arrived: ' +
      'watch the transcript, or retry later.' : failureReason(xhr);
  }

  function retryUncertain(form) {
    var pending = form._agentdeckUncertain;
    if (!pending || pending.inFlight) return;
    if (!form.isConnected || formTarget(form) !== pending.target) {
      showFailureReason(pending.row, 'This chat changed, so the message was not sent again.');
      return;
    }
    pending.inFlight = true;
    var retry = pending.row.querySelector('.send-retry');
    if (retry) retry.disabled = true;
    pending.row.classList.add('sending');
    statusLabel(pending.row, 'Retrying…');
    if (!timing().retryForm(form, pending.record, pending.payload)) {
      holdUncertain(form, pending.record, null, '');
    }
  }

  function releaseUncertain(form, keepNote) {
    var pending = form._agentdeckUncertain;
    if (!pending) return;
    delete form._agentdeckUncertain;
    var retry = pending.row.querySelector('.send-retry');
    if (retry) retry.remove();
    var note = pending.row.querySelector('.message-error');
    if (note && !keepNote) note.remove();
  }

  // The transcript naming a send's id settles it, even before its answer arrives; a late
  // answer for it is then ignored.
  function confirmObservedSends() {
    document.querySelectorAll('form[data-agentdeck-action]').forEach(function (form) {
      var record = form._agentdeckActionTiming;
      if (!record || record.confirmed || record.marks.request_start === undefined) return;
      if (record.action !== 'send' && record.action !== 'steer') return;
      var pending = form._agentdeckUncertain;
      if (record.marks.response !== undefined && !pending && !form._agentdeckAutoRetryRecord) return;
      if (!observedInTranscript(record.id)) {
        // A redrawn transcript must not take the only Retry with it.
        var transcript = document.querySelector('.transcript');
        if (pending && !pending.row.isConnected && transcript) transcript.appendChild(pending.row);
        return;
      }
      record.confirmed = true;
      var row = form._agentdeckOptimisticMessage;
      if (row) row.remove();
      clearSendRetry(form);
      releaseUncertain(form);
    });
  }
  document.body.addEventListener('htmx:sseMessage', confirmObservedSends);
  document.body.addEventListener('htmx:afterSettle', confirmObservedSends);

  function accept(form, record, xhr) {
    if (record.action !== 'send' && record.action !== 'steer') return;
    clearSendRetry(form);
    releaseUncertain(form);
    var row = form._agentdeckOptimisticMessage;
    if (!row) return;
    row.classList.remove('sending');
    row.classList.add('accepted');
    var receipt = xhr && xhr.getResponseHeader &&
      xhr.getResponseHeader('X-AgentDeck-Action-State');
    // A send held while the runtime restarts (#2847) is drawn by the held list
    // below the transcript, which the response has just redrawn.
    if (receipt === 'held') {
      row.remove();
      return;
    }
    var queued = receipt === 'queued' ||
      (!receipt && xhr && /inject-result queued/.test(xhr.responseText || ''));
    statusLabel(row, queued ? 'Queued behind active turn' : 'Accepted');
  }

  document.addEventListener('submit', function (event) {
    var form = event.target;
    if (!form.matches('form[data-agentdeck-action]')) return;
    // A click or Enter during backoff must not bypass the stable retry ID with
    // a second user submission. The scheduled replay uses htmx.ajax directly,
    // so it never passes through this submit event.
    if (form._agentdeckAutoRetryRecord) {
      event.preventDefault();
      return;
    }
    // Sending something new is the person's choice: the unanswered row keeps its warning
    // but gives up its Retry, which only the old record could replay.
    if (form._agentdeckUncertain) releaseUncertain(form, true);
    var record = timing().prepareForm(form);
    var input = form.querySelector('textarea[name="message"]');
    record.secret = Boolean(input && isSecretCommand(input.value));
    immediateFeedback(form, record, event.submitter);
  }, true);

  document.body.addEventListener('htmx:configRequest', function (event) {
    var form = event.detail && event.detail.elt;
    if (!form || !form.matches || !form.matches('form[data-agentdeck-action]')) return;
    var record = form._agentdeckActionTiming;
    if (!record || (record.action !== 'send' && record.action !== 'steer')) return;
    // A temporary secret is deliberately not copied into the retry buffer. A
    // failed request must be re-entered instead of leaving the value in a
    // long-lived FormData object.
    if (!retryBufferable(form, record)) return;
    if (!form._agentdeckSendRetryPayload) {
      form._agentdeckSendRetryPayload = cloneFormData(event.detail.formData);
    }
  });

  document.body.addEventListener('htmx:confirm', function (event) {
    var form = event.detail && event.detail.elt;
    if (form && form._agentdeckAutoRetryRecord && !form._agentdeckRetryDispatching) {
      event.preventDefault();
    }
  });

  // The slot survives step redraws, the submitting form need not. Keep only the
  // identities and outcomes here, never the answers. Independent questions can
  // enter or leave a dismissible box while a request is away.
  function stepKey(form, field) {
    var target = Array.from(form.querySelectorAll('[name="epic_target"]'), el => el.value);
    var fixed = form.elements.namedItem('box_content');
    return JSON.stringify([target, fixed && fixed.value, field.dataset.stepKey]);
  }

  function showStepOutcomes(slot) {
    if (!slot._stepOutcomes) return;
    slot.querySelectorAll('[data-step-box] form').forEach(function (form) {
      var notes = new Set();
      var available = false;
      form.querySelectorAll('[data-step-key]').forEach(function (field) {
        var state = slot._stepOutcomes.get(stepKey(form, field));
        if (state) notes.add(state.text);
        field.disabled = !!(state && state.locked);
        if (!field.disabled) available = true;
        var dismiss = field.querySelector('.interaction-dismiss');
        if (dismiss) dismiss.disabled = field.disabled;
      });
      var send = form.querySelector('button[value="accept"]');
      if (send) send.disabled = !available;
      var note = form.querySelector('[data-step-outcome]');
      if (note) note.remove();
      if (!notes.size) return;
      note = document.createElement('div');
      note.className = 'interaction-submitting';
      note.setAttribute('role', 'status');
      note.dataset.stepOutcome = '';
      note.textContent = Array.from(notes).join(' ');
      form.appendChild(note);
    });
  }

  document.body.addEventListener('htmx:sseMessage', function (event) {
    if (event.target.id === 'step-questions-slot') showStepOutcomes(event.target);
  });

  document.body.addEventListener('htmx:beforeSend', function (event) {
    var form = event.detail.elt;
    var slot = form.closest && form.closest('#step-questions-slot');
    if (!slot || !form.matches('form[data-question-drafts]')) return;
    var xhr = event.detail.xhr;
    var wrapper = form.closest('[data-step-box]');
    var decision = new FormData(form).get('decision') || '';
    var state = {locked: true, text: 'Submitting…'};
    var outcomes = slot._stepOutcomes || (slot._stepOutcomes = new Map());
    var fields = Array.from(form.querySelectorAll('[data-step-key]:enabled'));
    var selected = fields.filter(function (field) {
      var dismiss = field.querySelector('.interaction-dismiss');
      if (decision.startsWith('dismiss:')) return dismiss && dismiss.value === decision;
      return Array.from(field.querySelectorAll('input')).some(function (el) {
        return el.type === 'text' ? el.value.trim() : el.checked;
      });
    });
    // An empty submission still needs somewhere to show the validation error.
    (selected.length ? selected : fields).forEach(function (field) {
      outcomes.set(stepKey(form, field), state);
    });
    if (form._agentdeckSubmittingNote) form._agentdeckSubmittingNote.remove();
    showStepOutcomes(slot);
    xhr.addEventListener('loadend', function () {
      if (!slot.isConnected) return;
      if (form._agentdeckDecisionCarrier) form._agentdeckDecisionCarrier.remove();
      var success = xhr.status >= 200 && xhr.status < 300;
      state.locked = success || !xhr.status || xhr.status === 504;
      state.text = success ? 'Submitted' : failureReason(xhr) ||
        (state.locked ? 'Delivery unknown — check the child chat before answering again' : 'Not sent');
      showStepOutcomes(slot);
      if (xhr.status === 409 || (success && !wrapper.isConnected)) {
        htmx.reconnectSSE(slot.closest('[sse-connect]'), true);
      }
    });
  });

  document.body.addEventListener('htmx:afterRequest', function (event) {
    var form = event.detail && event.detail.elt;
    if (!form || !form.matches || !form.matches('form[data-agentdeck-action]')) return;
    var record = form._agentdeckActionTiming;
    if (!record) return;
    var xhr = event.detail.xhr;
    var pending = form._agentdeckUncertain;
    if (record.confirmed) {
      // The transcript already showed it; whatever this late answer says is moot.
      clearSendRetry(form);
      releaseUncertain(form);
    } else if (event.detail.successful) accept(form, record, xhr);
    else if (pending && pending.record === record) {
      holdUncertain(form, record, null, replayReason(xhr));
    } else if (transientSendFailure(record, xhr) && scheduleSendRetry(form, record)) return;
    else {
      var payload = form._agentdeckSendRetryPayload;
      // A refused replay says nothing of the try before it, which had no answer.
      var replayed = form._agentdeckSendRetryAttempt > 0;
      clearSendRetry(form);
      // Judged from the send itself: the box may hold a newer draft by now.
      if ((replayed || uncertainSendFailure(record, xhr)) &&
          holdUncertain(form, record, payload, replayReason(xhr))) return;
      restoreFailure(form, record, xhr);
    }
  });
})();
