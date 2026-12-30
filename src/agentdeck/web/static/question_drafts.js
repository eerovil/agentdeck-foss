// Keeps what the person picked and typed in a chat's open questions (#3451).
//
// The question box is redrawn whenever a question is added, answered or dismissed, and a
// redraw would otherwise wipe the answers half given to the questions still open. Each
// change is saved per chat in sessionStorage and put back whenever the box is drawn again.
// A secret answer is never saved.
(function () {
  'use strict';

  var PREFIX = 'agentdeck:question-draft:';
  var FIELD = /^(answer|other)__/;

  function storageKey(form) { return PREFIX + form.dataset.questionDrafts; }

  function read(form) {
    try {
      return JSON.parse(sessionStorage.getItem(storageKey(form)) || '{}') || {};
    } catch (_) { return {}; }
  }

  function write(form, saved) {
    try {
      if (Object.keys(saved).length) {
        sessionStorage.setItem(storageKey(form), JSON.stringify(saved));
      } else sessionStorage.removeItem(storageKey(form));
    } catch (_) {}
  }

  // A secret question's controls, its choices too (#5341 review), are never kept.
  function hidden(el) { return el.type === 'password' || Boolean(el.closest('[data-secret]')); }

  function fields(form) {
    return Array.from(form.elements).filter(function (el) {
      return el.name && FIELD.test(el.name) && !hidden(el);
    });
  }

  // A secret is never kept (#4610), and one an older page saved is never put back.
  function isSecret(value) { return /^\s*\/secret(?:\s|$)/.test(value); }

  function draftName(el) {
    var step = el.closest('[data-step-key]');
    return step ? step.dataset.stepKey + '|' + el.name : el.name;
  }

  function save(form) {
    var saved = {};
    fields(form).forEach(function (el) {
      if (el.type === 'radio' || el.type === 'checkbox') {
        if (!el.checked) return;
        (saved[draftName(el)] = saved[draftName(el)] || []).push(el.value);
      } else if (el.value && !isSecret(el.value)) saved[draftName(el)] = el.value;
    });
    write(form, saved);
  }

  function restore(form) {
    var saved = read(form);
    var names = Object.keys(saved);
    var secretNames = {};
    Array.from(form.elements).forEach(function (el) {
      if (el.name && hidden(el)) secretNames[el.name] = true;
    });
    names.filter(function (name) {
      return secretNames[name] || (typeof saved[name] === 'string' && isSecret(saved[name]));
    }).forEach(function (name) { delete saved[name]; });
    if (Object.keys(saved).length < names.length) write(form, saved);
    fields(form).forEach(function (el) {
      if (!(draftName(el) in saved)) return;
      var value = saved[draftName(el)];
      if (el.type === 'radio' || el.type === 'checkbox') {
        if (Array.isArray(value) && value.indexOf(el.value) !== -1) el.checked = true;
      } else if (!el.value && typeof value === 'string') el.value = value;
    });
    remember(form);
  }

  function restoreWithin(root) {
    if (!root || !root.querySelectorAll) return;
    var forms = root.matches && root.matches('form[data-question-drafts]')
      ? [root] : Array.from(root.querySelectorAll('form[data-question-drafts]'));
    forms.forEach(restore);
  }

  // A half-given answer whose question goes away with nothing sent from here, answered on
  // another device say, is said once with the answer in it (#6688). Kept on the slot, so a
  // chat left for another says nothing. A secret question is left out whole.
  function slotOf(el) { return el.closest('#pending-interaction-slot, #step-questions-slot'); }

  function questionId(set) {
    var el = set.querySelector('[name^="answer__"], [name^="other__"]');
    if (!el) return '';
    // Only the open questions keep their names from one box to the next.
    var box = set.querySelector('.interaction-dismiss') || set.dataset.stepKey ? '' :
      set.form.elements.interaction_id.value + '|';
    return box + draftName(el).replace(FIELD, '').replace(/\|(answer|other)__/, '|');
  }

  function remember(form, typed) {
    var slot = slotOf(form);
    if (!slot) return;
    var half = slot._halfAnswers = slot._halfAnswers || {};
    form.querySelectorAll('fieldset:not([data-secret])').forEach(function (set) {
      var id = questionId(set);
      var names = [];
      var given = fields(form).filter(function (el) {
        if (!set.contains(el)) return false;
        names.push(draftName(el));
        return el.type === 'radio' || el.type === 'checkbox' ? el.checked : el.value.trim();
      });
      if (!id || (!typed && half[id])) return;
      if (!given.length || given.some(function (el) { return isSecret(el.value); })) {
        delete half[id];
        return;
      }
      half[id] = {
        key: storageKey(form), names: names,
        asked: set.querySelector('.interaction-prompt').textContent.trim(),
        answer: given.map(function (el) { return el.value.trim(); }).join(', ')
      };
    });
  }

  function sayGone() {
    document.querySelectorAll('#pending-interaction-slot, #step-questions-slot').forEach(function (slot) {
      var half = slot._halfAnswers || {};
      var shown = Array.from(slot.querySelectorAll('fieldset')).map(questionId);
      Object.keys(half).forEach(function (id) {
        var one = half[id];
        if (shown.indexOf(id) !== -1 || one.sending) return;
        delete half[id];
        var form = {dataset: {questionDrafts: one.key.slice(PREFIX.length)}};
        var saved = read(form);
        one.names.forEach(function (name) { delete saved[name]; });
        write(form, saved);
        if (one.sent) return;
        var note = document.createElement('div');
        note.className = 'question-gone';
        note.setAttribute('role', 'status');
        var words = document.createElement('p');
        words.textContent = 'This question is no longer shown: “' + one.asked + '” ' +
          (one.unsure ? 'It is not known whether your answer arrived: “' : 'Your answer was not sent: “') +
          one.answer + '”';
        var close = document.createElement('button');
        close.type = 'button';
        close.className = 'chip';
        close.textContent = 'Close';
        close.addEventListener('click', function () { note.remove(); });
        note.append(words, close);
        slot.after(note);
      });
    });
  }

  // What this page itself sends or dismisses waits for its answer before anything is said.
  function sendingHalf(form, decision, change) {
    var slot = slotOf(form) || form._draftSlot;
    var half = (slot && slot._halfAnswers) || {};
    form._draftSlot = slot;
    form.querySelectorAll('fieldset').forEach(function (set) {
      var one = half[questionId(set)];
      var dismiss = set.querySelector('.interaction-dismiss');
      if (one && (!/^dismiss:/.test(decision) || (dismiss && dismiss.value === decision))) change(one);
    });
  }

  function draftForm(target) {
    return target && target.closest ? target.closest('form[data-question-drafts]') : null;
  }

  document.addEventListener('input', function (event) {
    var form = draftForm(event.target);
    if (form) { save(form); remember(form, true); }
  });
  document.addEventListener('change', function (event) {
    var form = draftForm(event.target);
    if (form) { save(form); remember(form, true); }
  });
  // Enter in a text field presses the form's first submit button, which in an open-questions
  // box is the first question's Dismiss: the answer typed was thrown away (#3749). It sends
  // the answer instead by clicking Submit answer: the form's own checks still run, and htmx
  // takes the decision from the button last clicked, not from requestSubmit's submitter.
  // htmx wires a box the live update just swapped in only when the swap settles, a few
  // milliseconds later; a click before that was a plain browser submit, a GET that put the
  // typed answer in the page address (#4192). htmx.process wires it now, and does nothing
  // to a form it already wired.
  document.addEventListener('keydown', function (event) {
    if (event.key !== 'Enter' || event.shiftKey || event.isComposing) return;
    var input = event.target;
    if (!input.matches || !input.matches('input.interaction-other')) return;
    var form = input.form;
    if (!form || !form.matches('form[data-agentdeck-action="interaction"]')) return;
    var submit = form.querySelector('button[name="decision"][value="accept"]');
    if (!submit) return;
    event.preventDefault();
    if (window.htmx) window.htmx.process(form);
    submit.click();
  });
  // Any redraw of the box: the page's own submit swaps it, the live update pushes it as an
  // SSE message (which fires no htmx:load). Only empty fields are filled, so a repeat is
  // harmless.
  document.addEventListener('htmx:load', function (event) { restoreWithin(event.target); });
  document.addEventListener('htmx:afterSwap', function (event) {
    restoreWithin(event.target);
    sayGone();
  });
  // A sibling answer or changed recommendation redraws the step panel.
  var focused;
  document.addEventListener('htmx:sseBeforeMessage', function (event) {
    if (event.target.id !== 'step-questions-slot') return;
    var el = document.activeElement;
    focused = null;
    if (!el || !event.target.contains(el) || !el.form) return;
    focused = {box: storageKey(el.form), field: draftName(el), value: el.value,
               start: el.selectionStart, end: el.selectionEnd};
  });
  document.addEventListener('htmx:sseMessage', function (event) {
    restoreWithin(document);
    sayGone();
    if (!focused || event.target.id !== 'step-questions-slot') return;
    var match = Array.from(event.target.querySelectorAll('input,button')).find(function (el) {
      return el.form && storageKey(el.form) === focused.box && draftName(el) === focused.field &&
        (el.type === 'text' || el.value === focused.value);
    });
    if (match) {
      match.focus({preventScroll: true});
      if (focused.start !== null) match.setSelectionRange(focused.start, focused.end);
    }
    focused = null;
  });
  // A submit that went through: what it answered or dismissed is gone for good, so only
  // the questions the answer leaves in the box keep their saved answers.
  // An answer that replaced its whole box took the form out of the page, and htmx then
  // tells the nearest part still in it, not the form (#5341): the request's form is kept here.
  var sending = new WeakMap();
  document.addEventListener('htmx:beforeRequest', function (event) {
    var form = draftForm(event.detail && event.detail.elt);
    if (!form) return;
    form._draftWrap = form.closest('[data-fr-box]');
    if (event.detail.xhr) sending.set(event.detail.xhr, form);
    form._draftDecision = String((event.detail.requestConfig.parameters || {}).decision || '');
    sendingHalf(form, form._draftDecision, function (one) { one.sending = true; });
  });
  document.addEventListener('htmx:afterRequest', function (event) {
    var xhr = event.detail && event.detail.xhr;
    var form = draftForm(event.detail && event.detail.elt) || (xhr && sending.get(xhr));
    if (!form) return;
    sendingHalf(form, form._draftDecision || '', function (one) {
      one.sending = false;
      one.sent = event.detail.successful;
      one.unsure = !xhr || !xhr.status || xhr.status >= 500;
    });
    sayGone();
    if (!event.detail.successful) return;
    var saved = read(form);
    var key = storageKey(form);
    // The box the answer left: an opened front-page row draws it with no page-wide id, in a
    // wrapper that outlives the swap (#5341); the chat page's has the id.
    var wrap = form._draftWrap;
    if (wrap && !wrap.isConnected && wrap.hasAttribute('data-step-box')) return;
    var box = wrap ? wrap.querySelector('.pending-interaction') : document.getElementById('pending-interaction');
    var open = {};
    if (box) {
      box.querySelectorAll('[name]').forEach(function (el) { open[draftName(el)] = true; });
    }
    Object.keys(saved).forEach(function (name) { if (!open[name]) delete saved[name]; });
    try {
      if (Object.keys(saved).length) sessionStorage.setItem(key, JSON.stringify(saved));
      else sessionStorage.removeItem(key);
    } catch (_) {}
  });
  // An opened front-page row draws its box from a fetch, which fires no htmx:load: it puts
  // the answers back itself, before it decides whether Send is on (#5341).
  window.AgentDeckQuestionDrafts = {restoreWithin: restoreWithin};
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', function () { restoreWithin(document); });
  } else restoreWithin(document);
})();
